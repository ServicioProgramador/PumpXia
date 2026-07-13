from __future__ import annotations

import argparse
import csv
import json
import time
import math
import html as html_lib
from dataclasses import asdict, fields
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from rich.console import Console
from rich.table import Table

from alerts.telegram_alert import TelegramAlert
from alerts.trader_settings import TraderSettingsStore, format_settings, settings_keyboard
from core.alert_engine import AlertEngine
from core.bitunix_client import BitunixClient
from core.config import load_config
from core.models import Ticker, Candle, DepthStats, PumpSignal
from core.scan_audit import AuditRow, ScanAudit
from core.technical_engine import TechnicalEngine
from core.smc_engine import SMCEngine
from core.entry_confirmation_engine import EntryConfirmationEngine
from core import precision_tracker
from core.pump_detector import PumpDetector
from core.symbol_scanner import SymbolScanner
from trade.autotrade_state import AutotradeStateStore, format_autotrade_state
from trade.structure_exit_engine import StructureExitEngine
from trade.objective_engine import ObjectiveEngine
from exchange.bitunix_private import BitunixPrivateClient
from trade.autotrade_engine import AutotradeEngine
from trade.order_builder import build_order_from_signal
from core.extreme_reversal_engine import ExtremeReversalEngine, append_history, load_json, save_json

console = Console()


_CALLBACK_CACHE_FILE = Path("data/telegram_callbacks_cache.json")
_CALLBACK_CACHE_TTL_SECONDS = 30 * 60


def _load_callback_cache() -> dict:
    try:
        if not _CALLBACK_CACHE_FILE.exists():
            return {}
        data = json.loads(_CALLBACK_CACHE_FILE.read_text(encoding="utf-8"))
        now = time.time()
        return {str(k): float(v) for k, v in data.items() if now - float(v) < _CALLBACK_CACHE_TTL_SECONDS}
    except Exception:
        return {}


def _mark_callback_once(key: str) -> bool:
    """Devuelve True si este callback/acción todavía no fue procesado.

    Telegram puede reenviar callbacks o el usuario puede tocar dos veces si
    answerCallbackQuery venció. Para órdenes reales, procesar dos veces el
    mismo confirm es peligroso; este guard lo evita.
    """
    key = str(key or "")
    if not key:
        return True
    cache = _load_callback_cache()
    if key in cache:
        return False
    cache[key] = time.time()
    try:
        _CALLBACK_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        _CALLBACK_CACHE_FILE.write_text(json.dumps(cache, indent=2), encoding="utf-8")
    except Exception:
        pass
    return True




def _ranking_paths(cfg: dict) -> dict[str, Path]:
    rcfg = cfg.get("ranking_context", {}) or {}
    root = Path(rcfg.get("data_dir", "data/ranking_context"))
    return {
        "root": root,
        "latest": root / "latest.json",
        "alerts": root / "alerts.json",
        "history": root / "history.csv",
        "state": root / "state.json",
        "symbols": root / "known_symbols.json",
        "refresh": Path("data/dashboard_refresh.json"),
    }


def _ranking_telegram_text(row: dict) -> str:
    icon = "🔴" if str(row.get("direction")) == "SHORT" else "🟢"
    scenario = "agotamiento de subida" if str(row.get("direction")) == "SHORT" else "agotamiento de caída"
    reasons = str(row.get("reasons") or "Sin confirmaciones suficientes").replace(" | ", "\n• ")
    return (
        "⚠️ <b>PumpXia Extreme Reversal</b>\n\n"
        f"📌 <b>{row.get('symbol')}.P</b> · #{row.get('rank')} {row.get('ranking_group')}\n"
        f"{icon} Posible {scenario} → <b>{row.get('direction')}</b>\n"
        f"📈 24h: <b>{float(row.get('change_24h') or 0):+.2f}%</b>\n"
        f"🎯 Reversal score: <b>{row.get('reversal_score')}/100</b>\n"
        f"📊 5m/15m/1h: {float(row.get('change_5m') or 0):+.2f}% / {float(row.get('change_15m') or 0):+.2f}% / {float(row.get('change_1h') or 0):+.2f}%\n"
        f"🧠 Estructura: {row.get('structure')}\n"
        f"🧩 Motivos:\n• {reasons}\n\n"
        "⚠️ Radar de oportunidad: esperar confirmación estructural antes de operar."
    )


def run_extreme_ranking_scan(cfg: dict, trigger: str = "scheduled") -> int:
    """Scan liviano de rankings en HH:00/20/40, paralelo al scanner horario.

    Usa tickers para ordenar todo el universo y sólo descarga velas/depth de los
    candidatos principales. No abre trades.
    """
    rcfg = cfg.get("ranking_context", {}) or {}
    if not bool(rcfg.get("enabled", True)):
        return 0
    paths = _ranking_paths(cfg)
    client = build_client(cfg)
    symbols = SymbolScanner(client, cfg).get_symbols()
    ticker_map = build_ticker_map(client, symbols)
    top_n = int(rcfg.get("top_n_per_group", 25))
    candidate_limit = int(rcfg.get("candidate_limit", 45))
    engine = ExtremeReversalEngine(rcfg)
    ranks = engine.rank_universe(ticker_map, top_n=top_n)

    known_payload = load_json(paths["symbols"], {})
    known = set(known_payload.get("symbols", [])) if isinstance(known_payload, dict) else set()
    first_bootstrap = not bool(known)
    current = set(symbols)
    new_symbols = set() if first_bootstrap else current - known
    save_json(paths["symbols"], {"updated_at_utc": datetime.utcnow().isoformat()+"Z", "symbols": sorted(current)})

    # Priorizamos gainers/losers; volumen y nuevos aportan contexto sin multiplicar requests.
    ordered: list[tuple[str, str, int]] = []
    seen: set[str] = set()
    for group in ("GAINERS", "LOSERS", "VOLUME"):
        for rank, symbol in enumerate(ranks.get(group, []), start=1):
            if symbol in seen:
                continue
            seen.add(symbol)
            ordered.append((symbol, group, rank))
    for symbol in sorted(new_symbols):
        if symbol not in seen:
            ordered.append((symbol, "NEW", 1))
    ordered = ordered[:candidate_limit]

    results: list[dict] = []
    candidate_rows: list[dict] = []
    bcfg = cfg.get("bitunix", {}) or {}
    delay = float(rcfg.get("request_delay_seconds", bcfg.get("request_delay_seconds", 0.12)))
    kline_limit = int(rcfg.get("kline_limit", 180))
    console.print(f"[bold magenta]Extreme Ranking Scan[/bold magenta] trigger={trigger} candidatos={len(ordered)}")
    for idx, (symbol, group, rank) in enumerate(ordered, start=1):
        try:
            candles = client.get_kline(symbol, interval=str(rcfg.get("kline_interval", "1m")), limit=kline_limit)
            row = engine.analyze(symbol, ticker_map.get(symbol), candles, group, rank, is_new_listing=symbol in new_symbols)
            payload = asdict(row)
            candidate_rows.append(payload)
            if int(payload.get("reversal_score", 0)) >= int(rcfg.get("panel_min_score", 65)):
                results.append(payload)
            if idx % 10 == 0:
                console.print(f"Ranking {idx}/{len(ordered)} | oportunidades={len(results)}")
            time.sleep(delay)
        except Exception as exc:  # noqa: BLE001
            console.print(f"[yellow]Ranking error {symbol}:[/yellow] {exc}")

    results.sort(key=lambda x: (int(x.get("reversal_score", 0)), abs(float(x.get("change_24h", 0)))), reverse=True)
    candidate_rows.sort(key=lambda x: (str(x.get("ranking_group", "")), int(x.get("rank", 9999))))
    now_utc = datetime.utcnow().isoformat() + "Z"
    latest = {
        "version": "9.0",
        "trigger": trigger,
        "completed_at_utc": now_utc,
        "total_symbols": len(symbols),
        "candidate_count": len(ordered),
        "opportunity_count": len(results),
        "rankings": ranks,
        "rows": results,
        "candidate_rows": candidate_rows,
    }
    save_json(paths["latest"], latest)
    append_history(paths["history"], results)

    state = load_json(paths["state"], {})
    if not isinstance(state, dict):
        state = {}
    last_sent = state.get("last_sent", {}) if isinstance(state.get("last_sent"), dict) else {}
    cooldown = int(rcfg.get("alert_cooldown_minutes", 40)) * 60
    alerts_existing = load_json(paths["alerts"], [])
    if not isinstance(alerts_existing, list):
        alerts_existing = []
    telegram = build_telegram(cfg)
    new_alerts = 0
    for row in results:
        if not bool(row.get("popup")):
            continue
        key = f"{row.get('symbol')}:{row.get('direction')}"
        prev = float(last_sent.get(key, 0) or 0)
        if time.time() - prev < cooldown:
            continue
        row["created_at_epoch"] = time.time()
        row["status"] = "PENDING"
        alerts_existing.insert(0, row)
        last_sent[key] = time.time()
        new_alerts += 1
        if bool(row.get("telegram")) and bool(rcfg.get("telegram_critical_enabled", True)):
            try:
                telegram.send_html(_ranking_telegram_text(row))
            except Exception as exc:  # noqa: BLE001
                console.print(f"[yellow]Extreme Telegram error {row.get('symbol')}:[/yellow] {exc}")
    # Mantener sólo alertas recientes para que el popup no acumule basura.
    cutoff = time.time() - int(rcfg.get("alert_retention_hours", 24)) * 3600
    alerts_existing = [a for a in alerts_existing if float(a.get("created_at_epoch", time.time())) >= cutoff][:200]
    save_json(paths["alerts"], alerts_existing)
    state["last_sent"] = last_sent
    state["last_completed_utc"] = now_utc
    state["last_trigger"] = trigger
    save_json(paths["state"], state)

    # Dispara rerun del dashboard al terminar este ciclo liviano.
    save_json(paths["refresh"], {
        "event": "ranking_complete",
        "cycle_id": f"ranking_{datetime.utcnow().strftime('%Y%m%d_%H%M%S')}",
        "completed_at_utc": now_utc,
        "audit_csv": str(paths["latest"]),
        "scanned_total": len(ordered),
        "confirmed": new_alerts,
        "errors": 0,
    })
    console.print(f"[bold magenta]Ranking finalizado.[/bold magenta] oportunidades={len(results)} popup_nuevos={new_alerts}")
    return len(results)


def _ranking_slot(now: datetime) -> tuple[str, int]:
    minute = (now.minute // 20) * 20
    return now.strftime("%Y%m%d%H"), minute


def chunked(items: List[str], size: int) -> List[List[str]]:
    return [items[i : i + size] for i in range(0, len(items), size)]


def build_client(cfg: dict) -> BitunixClient:
    bcfg = cfg.get("bitunix", {})
    return BitunixClient(
        base_url=bcfg.get("base_url", "https://fapi.bitunix.com"),
        timeout=int(bcfg.get("request_timeout_seconds", 10)),
        retries=int(bcfg.get("request_retries", 3)),
        retry_sleep=float(bcfg.get("retry_sleep_seconds", 0.35)),
    )


def build_ticker_map(client: BitunixClient, symbols: List[str]) -> Dict[str, Ticker]:
    out: Dict[str, Ticker] = {}
    for group in chunked(symbols, 80):
        for t in client.get_tickers(group):
            out[t.symbol] = t
        time.sleep(0.15)
    return out



def pct_change(old: float, new: float) -> float:
    if old <= 0:
        return 0.0
    return (new - old) / old * 100.0


def change_from_n(candles: List[Candle], n: int) -> float:
    if len(candles) <= n:
        return 0.0
    return pct_change(candles[-n - 1].close, candles[-1].close)


def volume_ratio(candles: List[Candle], recent_n: int, baseline_n: int) -> float:
    if len(candles) < recent_n + 5:
        return 0.0
    recent = candles[-recent_n:]
    baseline = candles[-baseline_n - recent_n : -recent_n] if len(candles) > baseline_n + recent_n else candles[:-recent_n]
    if not baseline:
        return 0.0
    recent_avg = sum(c.quote_vol for c in recent) / max(1, len(recent))
    baseline_avg = sum(c.quote_vol for c in baseline) / max(1, len(baseline))
    return recent_avg / baseline_avg if baseline_avg > 0 else 0.0


def build_audit_row(cycle_id: str, idx: int, total: int, symbol: str, candles: List[Candle], ticker: Optional[Ticker], depth: DepthStats, signal: Optional[PumpSignal], cfg: Optional[dict] = None, status: str = "OK", error: str = "") -> AuditRow:
    """Construye una fila auditable.

    v4.0: además del Technical Engine, agrega PumpXia SMC Engine y Entry Confirmation Engine.
    La idea es separar dirección técnica de calidad real de entrada.
    """
    cfg = cfg or {}
    tech = TechnicalEngine(cfg.get("technical_engine", {})).analyze(candles).to_dict() if candles else {}
    last_price = candles[-1].close if candles else (ticker.last_price if ticker else 0.0)
    changes = {
        "5m": change_from_n(candles, 5),
        "15m": change_from_n(candles, 15),
        "1h": change_from_n(candles, 60),
        "24h": pct_change(ticker.open_24h, ticker.last_price) if ticker else 0.0,
    }
    if signal:
        changes = signal.changes

    base_payload = {
        "timestamp_utc": datetime.utcnow().isoformat() + "Z",
        "cycle_id": cycle_id,
        "index": idx,
        "total": total,
        "symbol": symbol,
        "status": status,
        "last_price": last_price,
        "change_5m": changes.get("5m", 0.0),
        "change_15m": changes.get("15m", 0.0),
        "change_1h": changes.get("1h", 0.0),
        "change_24h": changes.get("24h", 0.0),
        "quote_volume_24h": ticker.quote_vol_24h if ticker else 0.0,
        "volume_ratio_5m": signal.volume_ratio_5m if signal else volume_ratio(candles, 5, 60),
        "volume_ratio_15m": signal.volume_ratio_15m if signal else volume_ratio(candles, 15, 120),
        "spread_percent": depth.spread_percent,
        "depth_usdt": depth.total_depth_usdt,
        "severity": signal.severity if signal else "NONE",
        "signal_type": signal.signal_type if signal else "NONE",
        "short_score": signal.short_score if signal else 0,
        "actionable": signal.is_actionable if signal else False,
        "blocked_reasons": " | ".join(signal.blocked_reasons) if signal else "",
        "error": error,
    }
    base_payload.update(tech)

    try:
        smc = SMCEngine(cfg.get("smc_engine", {})).analyze(candles, base_payload).to_dict() if candles else {}
    except Exception as exc:  # noqa: BLE001
        smc = {"smc_reason": f"SMC error: {exc}"}
    base_payload.update(smc)

    # v9.0: primero se calculan objetivos/SL y luego se confirma la entrada.
    # Así nunca se marca CONFIRMED una señal que no tenga destino o protección válidos.
    try:
        direction = str(base_payload.get("direction") or "").upper()
        if candles and direction in {"LONG", "SHORT"}:
            plan = ObjectiveEngine(cfg.get("objective_engine", {})).analyze(
                candles, direction, float(last_price or 0.0), base_payload
            )
            plan_dict = plan.to_dict()
            # El ObjectiveEngine expone 'structural_sl' pero el gate de
            # confirmación (entry_confirmation) y el tracking leen 'objective_sl'.
            # Sin este puente el SL nunca llega al gate y toda señal se rechaza
            # con "SL estructural inválido". Afecta también al scanner en vivo.
            plan_dict.setdefault("objective_sl", plan_dict.get("structural_sl", 0.0))
            plan_dict.setdefault("objective_sl_pct", plan_dict.get("structural_sl_pct", 0.0))
            plan_dict.setdefault("objective_count", plan_dict.get("objective_count", 0))
            base_payload.update(plan_dict)
    except Exception as exc:  # noqa: BLE001
        base_payload.update({
            "objective_model": "ERROR",
            "objective_count": 0,
            "objective_sl": 0.0,
            "objective_note": str(exc)[:180],
        })

    try:
        entry = EntryConfirmationEngine(cfg.get("entry_confirmation", {})).confirm(
            candles, base_payload, smc, btc_regime="NEUTRAL"
        ).to_dict() if candles else {}
    except Exception as exc:  # noqa: BLE001
        entry = {
            "entry_status": "WATCH",
            "entry_confirmed": False,
            "entry_score": 0,
            "entry_reason": f"Entry error: {exc}",
            "entry_blockers": str(exc),
        }
    base_payload.update(entry)

    # v6.4: tolerar campos auxiliares devueltos por motores técnicos/SMC
    # que todavía no forman parte del dataclass AuditRow (por ejemplo, "model").
    # Sin este filtro, cualquier clave adicional detiene todo el scanner.
    audit_fields = {f.name for f in fields(AuditRow)}
    audit_payload = {key: value for key, value in base_payload.items() if key in audit_fields}
    return AuditRow(**audit_payload)

def _parse_directions(raw) -> set[str]:
    if isinstance(raw, str):
        raw = [x.strip() for x in raw.replace(";", ",").split(",")]
    if not raw:
        raw = ["LONG", "SHORT"]
    return {str(x).strip().upper() for x in raw if str(x).strip()}


def _load_alert_state(path: str | Path) -> dict:
    p = Path(path)
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_alert_state(path: str | Path, state: dict) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def _fmt_usdt(value: float) -> str:
    try:
        value = float(value)
    except Exception:
        value = 0.0
    if value >= 1_000_000:
        return f"${value/1_000_000:.2f}M"
    if value >= 1_000:
        return f"${value/1_000:.2f}K"
    return f"${value:.2f}"


def _targets_for_direction(direction: str, entry: float, settings, row=None) -> dict:
    """Devuelve OBJ dinámicos y un SL siempre válido.

    Reglas v7.3:
    - Usa objective_sl sólo si está del lado correcto de la entrada.
    - Limita el SL estructural al máximo configurado por el perfil.
    - Si falta/vale 0, aplica fallback por porcentaje.
    - Nunca devuelve SL 0 para una entrada válida.
    """
    if entry <= 0 or settings.leverage <= 0:
        return {"tps": [], "sl": 0.0, "objective_count": 0, "dynamic": False}

    direction = str(direction or "").upper()
    max_sl_pct = float(getattr(settings, "sl_price_percent", 2.0) or 2.0)
    if max_sl_pct <= 0:
        max_sl_pct = 2.0

    fallback_sl = (
        entry * (1.0 - max_sl_pct / 100.0)
        if direction == "LONG"
        else entry * (1.0 + max_sl_pct / 100.0)
    )

    dynamic_tps = []
    dynamic_sl = 0.0
    if row is not None:
        getter = (lambda k, d=0.0: getattr(row, k, d)) if not isinstance(row, dict) else (lambda k, d=0.0: row.get(k, d))
        for key in ("obj1", "obj2", "obj3"):
            try:
                value = float(getter(key, 0.0) or 0.0)
            except Exception:
                value = 0.0
            if value > 0:
                dynamic_tps.append(value)
        try:
            dynamic_sl = float(getter("objective_sl", 0.0) or 0.0)
        except Exception:
            dynamic_sl = 0.0

    # Validar lado y distancia máxima del SL estructural.
    if direction == "LONG":
        structurally_valid = 0.0 < dynamic_sl < entry
        if structurally_valid:
            min_allowed = fallback_sl
            final_sl = max(dynamic_sl, min_allowed)
        else:
            final_sl = fallback_sl
    else:
        structurally_valid = dynamic_sl > entry
        if structurally_valid:
            max_allowed = fallback_sl
            final_sl = min(dynamic_sl, max_allowed)
        else:
            final_sl = fallback_sl

    if dynamic_tps:
        return {"tps": dynamic_tps, "sl": final_sl, "objective_count": len(dynamic_tps), "dynamic": True}

    if bool(getattr(settings, "uses_dynamic_objectives", False)):
        return {"tps": [], "sl": final_sl, "objective_count": 0, "dynamic": True}

    tps = []
    for price_pct in settings.tp_price_percents:
        if price_pct <= 0:
            continue
        tps.append(entry * (1 + price_pct / 100.0) if direction == "LONG" else entry * (1 - price_pct / 100.0))
    return {"tps": tps, "sl": final_sl, "objective_count": len(tps), "dynamic": False}



# -----------------------------
# Technical alert trade tracker
# -----------------------------

def _utcnow_iso() -> str:
    return datetime.utcnow().isoformat() + "Z"


def _arg_now() -> datetime:
    # Argentina no usa DST actualmente; UTC-3 es suficiente para agrupar reportes diarios.
    return datetime.utcnow() - timedelta(hours=3)


def _arg_date_from_utc_iso(raw: str) -> str:
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", ""))
    except Exception:
        dt = datetime.utcnow()
    return (dt - timedelta(hours=3)).strftime("%Y-%m-%d")


def _candle_time_ms(candle: Candle) -> int:
    try:
        t = int(candle.time)
        # Bitunix suele venir en milisegundos; si viene en segundos, normalizamos.
        if t < 10_000_000_000:
            t *= 1000
        return t
    except Exception:
        return 0


def _iso_to_ms(raw: str) -> int:
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", ""))
        return int(dt.timestamp() * 1000)
    except Exception:
        return 0


def _load_trade_state(path: str | Path) -> dict:
    p = Path(path)
    if not p.exists():
        return {"open": {}, "events": []}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if "open" not in data:
            data["open"] = {}
        if "events" not in data:
            data["events"] = []
        return data
    except Exception:
        return {"open": {}, "events": []}


def _save_trade_state(path: str | Path, state: dict) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def _append_trade_event_csv(path: str | Path, event: dict) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    fields = [
        "timestamp_utc", "trade_id", "symbol", "direction", "event", "price", "entry",
        "tp1", "tp2", "tp3", "sl", "confidence", "cycle_id", "note",
        "structure_action", "structure_events", "structure_sl", "structure_bias",
        "be_price", "be_armed", "be_hit", "active_sl", "stop_mode",
        # v10 precision tracker: excursiones, secuencia y PnL neto estimado.
        "mfe_pct", "mae_pct", "mfe_r", "mae_r",
        "first_touch_event", "pnl_pct", "pnl_r",
    ]
    exists = p.exists()
    # v6_0/v10: si el CSV viejo no tiene las columnas nuevas, migramos el header
    # sin perder las filas previas. Evita filas corridas en pandas/Excel.
    if exists:
        try:
            with p.open("r", encoding="utf-8", newline="") as rf:
                reader = csv.DictReader(rf)
                old_fields = list(reader.fieldnames or [])
                old_rows = list(reader)
            if old_fields != fields:
                backup = p.with_suffix(p.suffix + ".bak_v10")
                try:
                    p.replace(backup)
                except Exception:
                    backup = None
                with p.open("w", encoding="utf-8", newline="") as wf:
                    w = csv.DictWriter(wf, fieldnames=fields)
                    w.writeheader()
                    for r in old_rows:
                        w.writerow({k: r.get(k, "") for k in fields})
                exists = True
        except Exception:
            exists = p.exists()
    with p.open("a", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        if not exists:
            w.writeheader()
        w.writerow({k: event.get(k, "") for k in fields})


def _track_file_paths(cfg: dict) -> tuple[Path, Path]:
    acfg = cfg.get("alerts", {})
    state_path = Path(acfg.get("technical_trades_file", "data/technical_trades.json"))
    events_csv = Path(acfg.get("technical_trades_events_csv", "data/technical_trades_events.csv"))
    return state_path, events_csv


def _register_alert_trade(row: AuditRow, settings, cfg: dict) -> None:
    """Registra una señal enviada para auditar si luego tocó TP o SL.

    Esto NO abre orden real. Es tracking/paper-audit de la señal enviada por Telegram.
    """
    direction = str(row.direction or "WATCH").upper()
    if direction not in {"LONG", "SHORT"}:
        return
    entry = float(row.last_price or 0.0)
    if entry <= 0:
        return
    targets = _targets_for_direction(direction, entry, settings, row)
    state_path, events_csv = _track_file_paths(cfg)
    state = _load_trade_state(state_path)
    trade_id = f"{row.symbol}:{direction}:{row.cycle_id}"
    if trade_id in state.get("open", {}):
        return
    now_iso = _utcnow_iso()
    trade = {
        "trade_id": trade_id,
        "symbol": row.symbol,
        "tv_symbol": f"{row.symbol}.P",
        "direction": direction,
        "entry": entry,
        "tp1": float(targets["tps"][0]) if len(targets.get("tps", [])) > 0 else 0.0,
        "tp2": float(targets["tps"][1]) if len(targets.get("tps", [])) > 1 else 0.0,
        "tp3": float(targets["tps"][2]) if len(targets.get("tps", [])) > 2 else 0.0,
        "objective_count": int(targets.get("objective_count", len(targets.get("tps", [])))),
        "objective_dynamic": bool(targets.get("dynamic", False)),
        "objective_reasons": [getattr(row, "obj1_reason", ""), getattr(row, "obj2_reason", ""), getattr(row, "obj3_reason", "")],
        "sl": float(targets.get("sl", 0.0)),
        "tp_hits": {"tp1": False, "tp2": False, "tp3": False},
        "status": "OPEN",
        "confidence": int(float(row.confidence or 0)),
        "cycle_id": row.cycle_id,
        "sent_utc": now_iso,
        "sent_arg_date": _arg_date_from_utc_iso(now_iso),
        "daily_status": "PENDING_DAY_CLOSE",
        "first_tp_hit": "",
        "first_tp_hit_utc": "",
        "highest_tp_hit": "",
        "sl_hit": False,
        "sl_hit_utc": "",
        "last_checked_utc": now_iso,
        "last_checked_candle_ms": 0,
        "settings": {
            "leverage": settings.leverage,
            "risk_percent": settings.risk_percent,
            "tp_price_percents": list(settings.tp_price_percents),
            "tp_close_percents": list(getattr(settings, "tp_close_percents", [25.0, 50.0, 100.0])),
            "sl_price_percent": settings.sl_price_percent,
            "mode": settings.mode,
        },
        "reason": str(row.technical_reason or "")[:500],
        "structure": {
            "enabled": bool(cfg.get("structure_exit", {}).get("enabled", True)),
            "last_action": "HOLD",
            "last_events": [],
            "last_bias": "NONE",
            "structural_sl": 0.0,
            "structural_sl_pct": 0.0,
            "tp1_structure_hit": False,
            "tp2_structure_hit": False,
            "invalidated": False,
            "invalidation_utc": "",
            "stage": 0,
            "closed_percent": 0.0,
            "stop_mode": "INITIAL",
            "suggested_exit": "HOLD",
            "be_price": 0.0,
            "be_armed": False,
            "be_armed_utc": "",
            "be_armed_candle_ms": 0,
            "be_hit": False,
            "be_hit_utc": "",
            "active_sl": float(targets.get("sl", 0.0)),
            "management_closed": False,
        },
    }
    state["open"][trade_id] = trade
    event = {
        "timestamp_utc": now_iso,
        "trade_id": trade_id,
        "symbol": row.symbol,
        "direction": direction,
        "event": "ALERT_SENT",
        "price": entry,
        "entry": entry,
        "tp1": trade["tp1"], "tp2": trade["tp2"], "tp3": trade["tp3"], "sl": trade["sl"],
        "confidence": trade["confidence"],
        "cycle_id": row.cycle_id,
        "note": "Telegram technical alert registrada para seguimiento TP/SL",
    }
    state.setdefault("events", []).append(event)
    _append_trade_event_csv(events_csv, event)
    _save_trade_state(state_path, state)


def _trade_touch(direction: str, high: float, low: float, target: float, kind: str) -> bool:
    if target <= 0:
        return False
    direction = direction.upper()
    if kind == "SL":
        return high >= target if direction == "SHORT" else low <= target
    # TP
    return low <= target if direction == "SHORT" else high >= target


def _format_trade_event_message(trade: dict, event_name: str, price: float, note: str = "") -> str:
    direction = str(trade.get("direction", ""))
    icon = "🟢" if event_name.startswith("TP") else "🔴" if event_name == "SL" else "🟠"
    tv_symbol = trade.get("tv_symbol") or f"{trade.get('symbol','')}.P"
    status = trade.get("status", "OPEN")
    return (
        f"{icon} <b>PumpXia Seguimiento Señal</b>\n\n"
        f"📌 <b>{tv_symbol}</b> · <b>{direction}</b>\n"
        f"📍 Evento: <b>{event_name.replace('STRUCT_STAGE1_IMPULSE','ETAPA 1 · IMPULSO').replace('STRUCT_STAGE2_CONTINUATION','ETAPA 2 · CONTINUACIÓN').replace('STRUCT_INVALIDATION','INVALIDACIÓN · CERRAR RESTO').replace('BREAK_EVEN_ARMED','BE · ACTIVADO').replace('BREAK_EVEN_TOUCH','BE · TOCADO').replace('STRUCT_TRAIL_TOUCH','TRAIL · TOCADO')}</b>\n"
        f"💰 Precio toque: <code>{float(price):g}</code>\n"
        f"🎯 Entry: <code>{float(trade.get('entry', 0)):g}</code>\n"
        f"TP1: <code>{float(trade.get('tp1', 0)):g}</code> · TP2: <code>{float(trade.get('tp2', 0)):g}</code> · TP3: <code>{float(trade.get('tp3', 0)):g}</code>\n"
        f"🛑 SL: <code>{float(trade.get('sl', 0)):g}</code>\n"
        f"📌 Estado: <b>{status}</b>\n"
        f"{('⚠️ ' + note) if note else ''}"
    )




def _format_structure_event_message(trade: dict, decision: dict, event_name: str, price: float) -> str:
    direction = str(trade.get("direction", ""))
    tv_symbol = trade.get("tv_symbol") or f"{trade.get('symbol','')}.P"
    events = ", ".join(decision.get("events") or []) or "N/D"
    icon = "🧠" if not str(event_name).startswith("STRUCT_INVALID") else "⚠️"
    return (
        f"{icon} <b>PumpXia Gestión Estructural v6_2</b>\n\n"
        f"📌 <b>{tv_symbol}</b> · <b>{direction}</b>\n"
        f"📍 Evento: <b>{event_name.replace('STRUCT_STAGE1_IMPULSE','ETAPA 1 · IMPULSO').replace('STRUCT_STAGE2_CONTINUATION','ETAPA 2 · CONTINUACIÓN').replace('STRUCT_INVALIDATION','INVALIDACIÓN · CERRAR RESTO').replace('BREAK_EVEN_ARMED','BE · ACTIVADO').replace('BREAK_EVEN_TOUCH','BE · TOCADO').replace('STRUCT_TRAIL_TOUCH','TRAIL · TOCADO')}</b>\n"
        f"💰 Precio ref: <code>{float(price):g}</code>\n"
        f"🎯 Entry: <code>{float(trade.get('entry', 0)):g}</code>\n"
        f"🧩 Estructura: <b>{decision.get('bias','N/D')}</b> · {events}\n"
        f"🛡 SL estructural: <code>{float(decision.get('structural_sl') or 0):g}</code> "
        f"({float(decision.get('structural_sl_pct') or 0):.2f}%)\n"
        f"📝 Acción sugerida: <b>{decision.get('action','HOLD')}</b>\n"
        f"{decision.get('note','')}"
    )

def _evaluate_open_trades_for_symbol(symbol: str, candles: List[Candle], cfg: dict, telegram: TelegramAlert) -> int:
    """Evalúa señales abiertas del símbolo contra high/low de velas nuevas.

    Guarda eventos TP/SL y notifica Telegram. Si TP y SL se tocaron en la misma ventana
    de revisión, se marca como AMBIGUOUS_CLOSED porque con velas 1m no sabemos el orden.
    """
    if not candles:
        return 0
    state_path, events_csv = _track_file_paths(cfg)
    state = _load_trade_state(state_path)
    open_trades = state.get("open", {})
    targets = telegram.get_all_chat_ids()
    if not open_trades:
        return 0
    now_iso = _utcnow_iso()
    changed = 0
    latest_ms = max(_candle_time_ms(c) for c in candles)
    for trade_id, trade in list(open_trades.items()):
        if str(trade.get("symbol")) != symbol or str(trade.get("status")) != "OPEN":
            continue
        last_ms = int(trade.get("last_checked_candle_ms") or 0)
        if last_ms <= 0:
            last_ms = _iso_to_ms(trade.get("last_checked_utc", trade.get("sent_utc", "")))
        new_candles = [c for c in candles if _candle_time_ms(c) > last_ms]
        if not new_candles:
            continue
        high = max(float(c.high) for c in new_candles)
        low = min(float(c.low) for c in new_candles)
        close = float(new_candles[-1].close)
        direction = str(trade.get("direction", "")).upper()
        st_existing = trade.setdefault("structure", {})
        active_sl = float(st_existing.get("active_sl") or trade.get("sl", 0.0) or 0.0)

        # v10 Precision Tracker: MFE/MAE acumulados + secuencia de toques vela a
        # vela. Esto elimina la ambigüedad TP/SL de la ventana agregada: el orden
        # real queda registrado y el cierre diario lo usa para decidir.
        try:
            precision_tracker.update_trade_excursions(trade, new_candles)
            seq_touches = precision_tracker.walk_touch_sequence(
                direction=direction,
                candles=new_candles,
                tps={
                    "tp1": float(trade.get("tp1", 0) or 0),
                    "tp2": float(trade.get("tp2", 0) or 0),
                    "tp3": float(trade.get("tp3", 0) or 0),
                },
                sl=active_sl,
                already_hit={
                    "tp1": bool(trade.get("tp_hits", {}).get("tp1")),
                    "tp2": bool(trade.get("tp_hits", {}).get("tp2")),
                    "tp3": bool(trade.get("tp_hits", {}).get("tp3")),
                    "sl": bool(trade.get("sl_hit")),
                },
                policy=str(cfg.get("alerts", {}).get("intra_candle_policy", "WORST_CASE")),
            )
            precision_tracker.append_touch_sequence(trade, seq_touches)
        except Exception as exc:  # noqa: BLE001
            console.print(f"[red]Precision tracker error {symbol}:[/red] {exc}")

        stop_mode_existing = str(st_existing.get("stop_mode", "INITIAL"))
        stop_already_hit = bool(trade.get("sl_hit"))
        if stop_mode_existing == "BREAK_EVEN_ACTIVE":
            stop_already_hit = bool(st_existing.get("be_hit"))
        elif stop_mode_existing == "TRAIL_LAST_SWING":
            stop_already_hit = bool(st_existing.get("trail_hit"))
        touched_sl = (not stop_already_hit) and _trade_touch(direction, high, low, active_sl, "SL")
        touched_tps = []
        for key in ["tp1", "tp2", "tp3"]:
            if trade.get("tp_hits", {}).get(key):
                continue
            if _trade_touch(direction, high, low, float(trade.get(key, 0.0)), "TP"):
                touched_tps.append(key.upper())
        events_to_send = []
        acfg = cfg.get("alerts", {})
        daily_mode = bool(acfg.get("technical_trade_daily_review", True))
        intraday_notify = bool(acfg.get("technical_trade_intraday_telegram_enabled", False))

        # v6_0 Structure Exit Engine: HH/HL/LH/LL post-entry.
        # En modo MONITOR_ONLY registra eventos y sugiere parcial/cierre; no cierra posiciones reales.
        structure_decision = {}
        scfg = cfg.get("structure_exit", {}) or {}
        if bool(scfg.get("enabled", False)):
            try:
                entry_ms = _iso_to_ms(trade.get("sent_utc", ""))
                dec = StructureExitEngine(scfg).analyze(candles, direction, float(trade.get("entry", 0.0)), entry_ms=entry_ms)
                structure_decision = dec.to_dict()
                st = trade.setdefault("structure", {})
                st["last_action"] = dec.action
                st["last_events"] = dec.events
                st["last_bias"] = dec.bias
                st["structural_sl"] = dec.structural_sl
                st["structural_sl_pct"] = dec.structural_sl_pct

                # IMPORTANTE v6_1: los eventos estructurales NO equivalen a tocar
                # los precios TP1/TP2/TP3. Se registran por separado para evitar
                # falsos positivos en el balance visual y en el cierre diario.
                stage = int(st.get("stage", 0) or 0)
                if dec.action == "TP1_STRUCTURE" and stage == 0:
                    st["tp1_structure_hit"] = True
                    st["stage"] = 1
                    st["closed_percent"] = max(float(st.get("closed_percent", 0) or 0), 20.0)
                    fee_buffer_pct = float(scfg.get("break_even_buffer_pct", 0.12) or 0.12)
                    entry_price = float(trade.get("entry", 0.0) or 0.0)
                    be_price = entry_price * (1 + fee_buffer_pct / 100.0) if direction == "LONG" else entry_price * (1 - fee_buffer_pct / 100.0)
                    st["be_price"] = be_price
                    st["be_armed"] = True
                    st["be_armed_utc"] = now_iso
                    st["be_armed_candle_ms"] = latest_ms
                    st["be_hit"] = False
                    st["active_sl"] = be_price
                    st["stop_mode"] = "BREAK_EVEN_ACTIVE"
                    st["suggested_exit"] = "CLOSE_20_AND_MOVE_BE"
                    events_to_send.append(("STRUCT_STAGE1_IMPULSE", close, "ETAPA 1: cerrar 20% acumulado y activar Break Even técnico. " + dec.note))
                    events_to_send.append(("BREAK_EVEN_ARMED", be_price, f"Break Even técnico activado con buffer {fee_buffer_pct:g}% para cubrir fees/slippage."))
                elif dec.action == "TP2_STRUCTURE" and stage >= 1 and stage < 2:
                    st["tp2_structure_hit"] = True
                    st["stage"] = 2
                    st["closed_percent"] = max(float(st.get("closed_percent", 0) or 0), 50.0)
                    be_price = float(st.get("be_price", 0.0) or 0.0)
                    structural_sl = float(dec.structural_sl or 0.0)
                    if direction == "LONG":
                        protected_sl = max(be_price, structural_sl) if structural_sl > 0 else be_price
                    else:
                        candidates = [x for x in (be_price, structural_sl) if x > 0]
                        protected_sl = min(candidates) if candidates else 0.0
                    st["active_sl"] = protected_sl or be_price or float(trade.get("sl", 0.0) or 0.0)
                    st["stop_mode"] = "TRAIL_LAST_SWING"
                    st["trail_hit"] = False
                    st["suggested_exit"] = "CLOSE_TO_50_AND_TRAIL"
                    events_to_send.append(("STRUCT_STAGE2_CONTINUATION", close, "ETAPA 2: dejar 50% acumulado cerrado y trail estructural sobre último HL/LH. " + dec.note))
                elif dec.action in {"CLOSE_INVALIDATION", "STRUCT_SL"} and not st.get("invalidated"):
                    st["invalidated"] = True
                    st["invalidation_utc"] = now_iso
                    st["suggested_exit"] = "CLOSE_REMAINDER_100"
                    trade["daily_status"] = "STRUCTURE_INVALIDATION"
                    events_to_send.append(("STRUCT_INVALIDATION", close, "Cerrar 100% restante: agotamiento/reversión estructural. " + dec.note))
            except Exception as exc:  # noqa: BLE001
                structure_decision = {"action": "ERROR", "note": str(exc)[:200]}

        # En modo diario NO cerramos la señal intradía. Sólo registramos toques.
        # El resultado final se define al cierre del día ARG mediante _daily_finalize_trades().
        if touched_sl:
            st = trade.setdefault("structure", {})
            stop_mode = str(st.get("stop_mode", "INITIAL"))
            active_stop_price = float(st.get("active_sl") or trade.get("sl", close) or close)
            if stop_mode == "BREAK_EVEN_ACTIVE" and bool(st.get("be_armed")):
                armed_ms = int(st.get("be_armed_candle_ms", 0) or 0)
                later_candles = [c for c in new_candles if _candle_time_ms(c) > armed_ms]
                later_high = max((float(c.high) for c in later_candles), default=0.0)
                later_low = min((float(c.low) for c in later_candles), default=10**18)
                really_touched = bool(later_candles) and _trade_touch(direction, later_high, later_low, active_stop_price, "SL")
                if really_touched and not bool(st.get("be_hit")):
                    st["be_hit"] = True
                    st["be_hit_utc"] = now_iso
                    st["management_closed"] = True
                    st["suggested_exit"] = "CLOSE_REMAINDER_AT_BE"
                    events_to_send.append(("BREAK_EVEN_TOUCH", active_stop_price, "Retorno a Break Even técnico luego de ETAPA 1; en gestión beta se cerraría el remanente protegido."))
            elif stop_mode == "TRAIL_LAST_SWING":
                if not bool(st.get("trail_hit")):
                    st["trail_hit"] = True
                    st["management_closed"] = True
                    st["suggested_exit"] = "CLOSE_REMAINDER_TRAIL"
                    events_to_send.append(("STRUCT_TRAIL_TOUCH", active_stop_price, "Trailing estructural tocado después de ETAPA 2; cerrar remanente protegido."))
            else:
                trade["sl_hit"] = True
                trade["sl_hit_utc"] = trade.get("sl_hit_utc") or now_iso
                if daily_mode:
                    events_to_send.append(("SL_TOUCH", float(trade.get("sl", close)), "SL inicial tocado intradía. Resultado final se define al cierre diario ARG."))
                else:
                    trade["status"] = "CLOSED_SL"
                    events_to_send.append(("SL", float(trade.get("sl", close)), "Stop Loss inicial tocado según high/low de velas nuevas."))

        if touched_tps:
            order = {"TP1": 1, "TP2": 2, "TP3": 3}
            for tp_key in touched_tps:
                low_key = tp_key.lower()
                trade.setdefault("tp_hits", {})[low_key] = True
                if not trade.get("first_tp_hit"):
                    trade["first_tp_hit"] = tp_key
                    trade["first_tp_hit_utc"] = now_iso
                if order.get(tp_key, 0) >= order.get(str(trade.get("highest_tp_hit", "")), 0):
                    trade["highest_tp_hit"] = tp_key
                if daily_mode:
                    events_to_send.append((f"{tp_key}_TOUCH", float(trade.get(low_key, close)), "TP tocado intradía. Resultado final se define al cierre diario ARG."))
                else:
                    events_to_send.append((tp_key, float(trade.get(low_key, close)), "Take Profit tocado según high/low de velas nuevas."))
            if not daily_mode and trade.get("tp_hits", {}).get("tp3"):
                trade["status"] = "CLOSED_TP3"

        if daily_mode and (touched_sl or touched_tps):
            trade["status"] = "OPEN"
        trade["last_checked_utc"] = now_iso
        trade["last_checked_candle_ms"] = latest_ms
        for event_name, price, note in events_to_send:
            event = {
                "timestamp_utc": now_iso,
                "trade_id": trade_id,
                "symbol": symbol,
                "direction": direction,
                "event": event_name,
                "price": price,
                "entry": trade.get("entry", 0),
                "tp1": trade.get("tp1", 0), "tp2": trade.get("tp2", 0), "tp3": trade.get("tp3", 0), "sl": trade.get("sl", 0),
                "confidence": trade.get("confidence", 0),
                "cycle_id": trade.get("cycle_id", ""),
                "note": note,
                "structure_action": (structure_decision or {}).get("action", ""),
                "structure_events": ",".join((structure_decision or {}).get("events", []) or []),
                "structure_sl": (structure_decision or {}).get("structural_sl", ""),
                "structure_bias": (structure_decision or {}).get("bias", ""),
                "be_price": trade.get("structure", {}).get("be_price", ""),
                "be_armed": trade.get("structure", {}).get("be_armed", False),
                "be_hit": trade.get("structure", {}).get("be_hit", False),
                "active_sl": trade.get("structure", {}).get("active_sl", trade.get("sl", "")),
                "stop_mode": trade.get("structure", {}).get("stop_mode", "INITIAL"),
            }
            state.setdefault("events", []).append(event)
            _append_trade_event_csv(events_csv, event)
            if targets and bool(cfg.get("alerts", {}).get("technical_trade_tracking_telegram_enabled", True)):
                # En revisión diaria, los toques intradía se guardan pero no se spamea Telegram
                # salvo que technical_trade_intraday_telegram_enabled=true.
                is_touch = str(event_name).endswith("_TOUCH")
                is_structure = str(event_name).startswith("STRUCT_")
                if is_structure:
                    scfg = cfg.get("structure_exit", {}) or {}
                    if bool(scfg.get("telegram_enabled", True)) and bool(scfg.get("intraday_telegram_enabled", False)):
                        telegram.broadcast_text(_format_structure_event_message(trade, structure_decision or {}, event_name, price), targets)
                elif (not is_touch) or bool(cfg.get("alerts", {}).get("technical_trade_intraday_telegram_enabled", False)):
                    telegram.broadcast_text(_format_trade_event_message(trade, event_name, price, note), targets)
            console.print(f"[bold yellow]Trade tracking[/bold yellow] {symbol} {direction} {event_name} price={price:g} status={trade.get('status')}")
            changed += 1
        if str(trade.get("status")) != "OPEN":
            # Dejamos el trade en JSON para historial, pero ya no se evalúa.
            pass
    if changed:
        _save_trade_state(state_path, state)
    return changed


def _seconds_until_next_clock_boundary(minutes: int = 60) -> int:
    """Duerme hasta el próximo bloque horario real, con margen anti :59.

    Antes podía arrancar en HH:59:59 por redondeo/floor de segundos.
    Ahora usa ceil + margen de seguridad para iniciar en HH:00:02 aprox.
    """
    minutes = max(1, min(1440, int(minutes)))
    now = datetime.now()
    # Si minutes=60, apunta a HH:00. Si 15, a :00/:15/:30/:45.
    minute = (now.minute // minutes + 1) * minutes
    if minute >= 60:
        nxt = now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    else:
        nxt = now.replace(minute=minute, second=0, microsecond=0)
    safety_seconds = 2
    return max(1, int(math.ceil((nxt - now).total_seconds())) + safety_seconds)



def _cfg_float(acfg: dict, key: str, default: float) -> float:
    try:
        return float(acfg.get(key, default))
    except Exception:
        return float(default)


def _cfg_int(acfg: dict, key: str, default: int) -> int:
    try:
        return int(float(acfg.get(key, default)))
    except Exception:
        return int(default)


def _safe_float(value, default: float = 0.0) -> float:
    try:
        if value is None:
            return default
        return float(value)
    except Exception:
        return default


def _structure_is_bearish(label: str) -> bool:
    t = str(label or "").lower()
    return "lh/ll" in t or "bajista" in t


def _structure_is_bullish(label: str) -> bool:
    t = str(label or "").lower()
    return "hh/hl" in t or "alcista" in t


def _direction_quality_allowed(row: AuditRow, cfg: dict) -> tuple[bool, str]:
    """Filtros de calidad separados para LONG y SHORT.

    Objetivo v3.8: no tomar LONG flojos ni SHORT sin contexto/volumen.
    El confidence deja de ser suficiente por sí solo.
    """
    acfg = cfg.get("alerts", {})
    direction = str(row.direction or "WATCH").upper()
    rsi = _safe_float(row.rsi_14)
    ratio = _safe_float(row.volume_ratio_5m)
    ch5 = _safe_float(row.change_5m)
    ch15 = _safe_float(row.change_15m)
    ch1h = _safe_float(row.change_1h)
    pump_peak = abs(_safe_float(row.pump_peak_pct))
    long_votes = _cfg_int({"v": row.long_votes}, "v", 0)
    short_votes = _cfg_int({"v": row.short_votes}, "v", 0)
    label = str(row.structure_label or "")

    if direction == "LONG":
        min_conf = _cfg_int(acfg, "technical_long_min_confidence", _cfg_int(acfg, "technical_min_confidence", 90))
        if _safe_float(row.confidence) < min_conf:
            return False, f"LONG confidence < {min_conf}"
        min_ratio = _cfg_float(acfg, "technical_long_min_volume_ratio_5m", _cfg_float(acfg, "technical_min_volume_ratio_5m", 0.0))
        if ratio < min_ratio:
            return False, f"LONG ratio {ratio:.2f} < {min_ratio:.2f}"
        rsi_min = _cfg_float(acfg, "technical_long_rsi_min", 45)
        rsi_max = _cfg_float(acfg, "technical_long_rsi_max", 75)
        if not (rsi_min <= rsi <= rsi_max):
            return False, f"LONG RSI {rsi:.1f} fuera {rsi_min:g}-{rsi_max:g}"
        if bool(acfg.get("technical_long_require_positive_momentum", True)) and not (ch5 > 0 and ch15 > 0):
            return False, "LONG requiere momentum 5m/15m positivo"
        if bool(acfg.get("technical_long_block_bearish_structure", True)) and _structure_is_bearish(label):
            return False, f"LONG bloqueado por estructura {label}"
        min_votes = _cfg_int(acfg, "technical_long_min_votes", 7)
        if long_votes < min_votes:
            return False, f"LONG votes {long_votes} < {min_votes}"
        return True, "LONG quality OK"

    if direction == "SHORT":
        min_conf = _cfg_int(acfg, "technical_short_min_confidence", _cfg_int(acfg, "technical_min_confidence", 90))
        if _safe_float(row.confidence) < min_conf:
            return False, f"SHORT confidence < {min_conf}"
        min_ratio = _cfg_float(acfg, "technical_short_min_volume_ratio_5m", _cfg_float(acfg, "technical_min_volume_ratio_5m", 0.0))
        if ratio < min_ratio:
            return False, f"SHORT ratio {ratio:.2f} < {min_ratio:.2f}"
        rsi_min = _cfg_float(acfg, "technical_short_rsi_min", 25)
        rsi_max = _cfg_float(acfg, "technical_short_rsi_max", 70)
        if not (rsi_min <= rsi <= rsi_max):
            return False, f"SHORT RSI {rsi:.1f} fuera {rsi_min:g}-{rsi_max:g}"
        if bool(acfg.get("technical_short_require_momentum_5m_15m", True)) and not (ch5 < 0 and ch15 < 0):
            return False, "SHORT requiere momentum 5m/15m negativo"
        min_votes = _cfg_int(acfg, "technical_short_min_votes", 7)
        if short_votes < min_votes:
            return False, f"SHORT votes {short_votes} < {min_votes}"
        # Para shorts normales no exigimos pump fuerte, porque puede ser continuación bajista.
        # Para modo PumpXia extremo podés activar este filtro.
        if bool(acfg.get("technical_short_require_pump_context", False)):
            min_peak = _cfg_float(acfg, "technical_short_min_pump_peak_pct", 2.0)
            if pump_peak < min_peak:
                return False, f"SHORT pump_peak {pump_peak:.2f}% < {min_peak:.2f}%"
        return True, "SHORT quality OK"

    return False, "direction WATCH"

def _technical_cycle_candidate_allowed(row: AuditRow, cfg: dict) -> tuple[bool, str]:
    """Candidato técnico para conteo/dashboard: incluye WATCH/LATE/REJECTION.

    No implica Telegram. Telegram sigue exigiendo entry_status *_CONFIRMED
    dentro de _technical_alert_allowed().
    """
    acfg = cfg.get("alerts", {})
    direction = str(row.direction or "WATCH").upper()
    if direction not in ("LONG", "SHORT"):
        return False, "direction WATCH"
    if direction not in _parse_directions(acfg.get("technical_directions", ["LONG", "SHORT"])):
        return False, f"direction {direction} deshabilitada"
    confidence = int(float(row.confidence or 0))
    min_conf = int(acfg.get("technical_min_confidence", 80))
    if confidence < min_conf:
        return False, f"confidence {confidence} < {min_conf}"
    min_vol = float(acfg.get("technical_min_quote_volume_24h", 100000))
    if float(row.quote_volume_24h or 0.0) < min_vol:
        return False, "volumen 24h insuficiente"
    min_depth = float(acfg.get("technical_min_depth_usdt", 10000))
    if float(row.depth_usdt or 0.0) < min_depth:
        return False, "depth insuficiente"
    max_spread = float(acfg.get("technical_max_spread_percent", 1.0))
    if float(row.spread_percent or 0.0) > max_spread:
        return False, "spread alto"
    quality_ok, quality_reason = _direction_quality_allowed(row, cfg)
    if not quality_ok:
        return False, quality_reason
    return True, "candidate/watch OK"


def _technical_alert_allowed(row: AuditRow, cfg: dict, state: dict) -> tuple[bool, str]:
    acfg = cfg.get("alerts", {})
    if not bool(acfg.get("technical_telegram_enabled", True)):
        return False, "technical_telegram_enabled=false"
    direction = str(row.direction or "WATCH").upper()
    if direction not in _parse_directions(acfg.get("technical_directions", ["LONG", "SHORT"])):
        return False, f"direction {direction} deshabilitada"
    if direction == "WATCH":
        return False, "direction WATCH"
    confidence = int(float(row.confidence or 0))
    min_conf = int(acfg.get("technical_min_confidence", 80))
    if confidence < min_conf:
        return False, f"confidence {confidence} < {min_conf}"
    min_vol = float(acfg.get("technical_min_quote_volume_24h", 100000))
    if float(row.quote_volume_24h or 0.0) < min_vol:
        return False, "volumen 24h insuficiente"
    min_depth = float(acfg.get("technical_min_depth_usdt", 10000))
    if float(row.depth_usdt or 0.0) < min_depth:
        return False, "depth insuficiente"
    max_spread = float(acfg.get("technical_max_spread_percent", 1.0))
    if float(row.spread_percent or 0.0) > max_spread:
        return False, "spread alto"
    quality_ok, quality_reason = _direction_quality_allowed(row, cfg)
    if not quality_ok:
        return False, quality_reason

    ecfg = cfg.get("entry_confirmation", {})
    if bool(ecfg.get("enabled", True)) and bool(ecfg.get("send_only_confirmed", True)):
        entry_status = str(getattr(row, "entry_status", "WATCH") or "WATCH").upper()
        expected = f"{direction}_CONFIRMED"
        if entry_status != expected:
            reason = str(getattr(row, "entry_blockers", "") or getattr(row, "entry_reason", "") or "entrada no confirmada")
            return False, f"{entry_status}: {reason[:180]}"

    cooldown_min = int(acfg.get("technical_cooldown_minutes_per_symbol", 60))
    key = f"{row.symbol}:{direction}"
    now = datetime.utcnow()
    last_raw = state.get(key, {}).get("last_sent_utc") if isinstance(state.get(key), dict) else None
    if last_raw:
        try:
            last = datetime.fromisoformat(str(last_raw).replace("Z", ""))
            if now - last < timedelta(minutes=cooldown_min):
                return False, "cooldown"
        except Exception:
            pass
    return True, "OK"


def _format_technical_alert(row: AuditRow, settings) -> str:
    """Alerta v9.1: plan copiable + lectura narrativa trazable a los campos SMC."""
    esc = lambda value: html_lib.escape(str(value if value is not None else ""), quote=False)
    direction = str(row.direction or "WATCH").upper()
    entry_status = str(getattr(row, "entry_status", f"{direction}_CONFIRMED") or f"{direction}_CONFIRMED").upper()
    icon = "🟢" if direction == "LONG" else "🔴"
    side = "BUY / LONG" if direction == "LONG" else "SELL / SHORT"
    tv_symbol = f"{row.symbol}.P"
    last_price = float(row.last_price or 0.0)
    targets = _targets_for_direction(direction, last_price, settings, row)

    tps = []
    reasons_obj = [getattr(row, "obj1_reason", ""), getattr(row, "obj2_reason", ""), getattr(row, "obj3_reason", "")]
    for i, tp in enumerate(targets["tps"], start=1):
        if tp and tp > 0:
            move = ((tp-last_price)/last_price*100) if direction == "LONG" else ((last_price-tp)/last_price*100)
            roi = move * settings.leverage
            reason_obj = str(reasons_obj[i-1] if i-1 < len(reasons_obj) else "").strip()
            reason_txt = f" · {esc(reason_obj[:100])}" if reason_obj else ""
            tps.append(f"🎯 <b>OBJ{i}</b>: <code>{tp:g}</code> · {move:.2f}% precio · {roi:.2f}% ROI{reason_txt}")
    tps_txt = "\n".join(tps) if tps else "🎯 Objetivos: recorrido estructural insuficiente"

    sl = float(targets.get("sl", 0.0) or 0.0)
    sl_move = abs((sl-last_price) / last_price * 100.0) if last_price > 0 and sl > 0 else 0.0
    sl_roi = sl_move * settings.leverage

    grade = esc(str(getattr(row, "entry_grade", "D") or "D"))
    final_score = int(float(getattr(row, "entry_score", 0) or 0))
    smc_score = int(float(getattr(row, "entry_smc_score", 0) or 0))
    market_score = int(float(getattr(row, "entry_market_score", 0) or 0))
    penalty = int(float(getattr(row, "entry_risk_penalty", 0) or 0))
    quality = int(float(getattr(row, "smc_quality_score", 0) or 0))
    alignment = int(float(getattr(row, "smc_alignment_score", 0) or 0))

    trend = esc(str(getattr(row, "smc_trend", "RANGE") or "RANGE"))
    setup = esc(str(getattr(row, "smc_setup", "NONE") or "NONE"))
    zone = esc(str(getattr(row, "smc_zone", "MID") or "MID"))
    thesis_raw = str(getattr(row, "smc_thesis", "") or "").strip()
    thesis = esc(thesis_raw[:420] if thesis_raw else "La estructura todavía no aporta una tesis SMC dominante.")

    ph = float(getattr(row, "smc_protected_high", 0) or 0)
    pl = float(getattr(row, "smc_protected_low", 0) or 0)
    sh = float(getattr(row, "smc_last_swing_high", 0) or 0)
    slo = float(getattr(row, "smc_last_swing_low", 0) or 0)
    bos_level = float(getattr(row, "smc_bos_level", 0) or 0)
    choch_level = float(getattr(row, "smc_choch_level", 0) or 0)
    fvg_state = esc(str(getattr(row, "smc_fvg_state", "NONE") or "NONE"))
    fvg_distance = float(getattr(row, "smc_fvg_distance_pct", 0) or 0)
    fvg_age = int(float(getattr(row, "smc_fvg_age", 0) or 0))
    sweep = esc(str(getattr(row, "smc_sweep", "NONE") or "NONE"))
    sweep_strength = float(getattr(row, "smc_sweep_strength", 0) or 0)
    sweep_age = int(float(getattr(row, "smc_sweep_age", 0) or 0))
    sweep_reclaimed = bool(getattr(row, "smc_sweep_reclaimed", False))
    ob_dir = esc(str(getattr(row, "smc_ob_direction", "NONE") or "NONE"))
    ob_state = esc(str(getattr(row, "smc_ob_state", "NONE") or "NONE"))
    ob_low = float(getattr(row, "smc_ob_low", 0) or 0)
    ob_high = float(getattr(row, "smc_ob_high", 0) or 0)
    ob_dist = float(getattr(row, "smc_ob_distance_pct", 0) or 0)
    eqh = bool(getattr(row, "smc_eq_highs", False))
    eql = bool(getattr(row, "smc_eq_lows", False))
    eqh_level = float(getattr(row, "smc_eqh_level", 0) or 0)
    eql_level = float(getattr(row, "smc_eql_level", 0) or 0)

    def lvl(value: float) -> str:
        return f"{value:g}" if value > 0 else "N/D"

    def _first_below(px: float, *cands: float) -> float:
        for c in cands:
            if c and 0 < c < px:
                return c
        return 0.0

    def _first_above(px: float, *cands: float) -> float:
        for c in cands:
            if c and c > px:
                return c
        return 0.0

    # v10: niveles operables SIEMPRE del lado correcto del precio. Un LONG no
    # puede "invalidar" en un nivel que está por encima, ni un SHORT en uno que
    # ya quedó debajo. Primero se usan los niveles validados por el motor;
    # si faltan (fila legacy), se valida acá contra last_price.
    smc_invalid = float(getattr(row, "smc_invalidation_level", 0) or 0)
    smc_trigger = float(getattr(row, "smc_trigger_level", 0) or 0)
    if direction == "LONG":
        invalid = smc_invalid if 0 < smc_invalid < last_price else _first_below(last_price, pl, sl, slo)
        trigger = smc_trigger if smc_trigger > last_price else _first_above(last_price, choch_level, bos_level, sh)
    else:
        invalid = smc_invalid if smc_invalid > last_price else _first_above(last_price, ph, sl, sh)
        trigger = smc_trigger if 0 < smc_trigger < last_price else _first_below(last_price, choch_level, bos_level, slo)
    if direction == "LONG":
        condition = f"Mantener LONG mientras respete {lvl(invalid)}; confirmación fuerte sobre {lvl(trigger)} con retesteo."
    else:
        condition = f"Mantener SHORT mientras no recupere {lvl(invalid)}; confirmación fuerte bajo {lvl(trigger)} con retesteo fallido."

    entry_reason = esc(str(getattr(row, "entry_reason", "") or "Confirmación técnica PumpXia")[:260])
    blockers_raw = str(getattr(row, "entry_blockers", "") or "").strip()
    blockers = "Ninguno" if blockers_raw.lower() in {"", "nan", "none"} else esc(blockers_raw[:220])
    pump_note = esc(row.pump_peak_note or "PumpPeak: N/D")
    adx = float(getattr(row, "adx_14", 0) or 0)

    return (
        "🚨 <b>PumpXia v10 · Entrada confirmada</b>\n\n"
        f"📌 <b>{esc(tv_symbol)}</b>\n"
        f"{icon} <b>{direction}</b> · {side} · {entry_status}\n"
        f"🏅 Grado <b>{grade}</b> · Score {final_score}/100\n"
        f"🧮 SMC {smc_score} · Mercado {market_score} · Calidad {quality} · Alineación {alignment} · Riesgo -{abs(penalty)}\n\n"
        f"💰 <b>Entry</b>: <code>{last_price:g}</code>\n"
        f"{tps_txt}\n"
        f"🛑 <b>SL</b>: <code>{sl:g}</code> · {sl_move:.2f}% precio · {sl_roi:.2f}% ROI\n\n"
        f"🧠 <b>Lectura SMC</b>\n"
        f"Tendencia {trend} · Setup {setup} · Zona {zone}\n"
        f"BOS <code>{lvl(bos_level)}</code> · CHoCH <code>{lvl(choch_level)}</code>\n"
        f"Protected H/L: <code>{lvl(ph)}</code> / <code>{lvl(pl)}</code>\n"
        f"Swing H/L: <code>{lvl(sh)}</code> / <code>{lvl(slo)}</code>\n"
        f"FVG {fvg_state} · distancia {fvg_distance:.2f}% · edad {fvg_age}\n"
        + (f"Sweep {sweep} · fuerza {sweep_strength:.2f} · edad {sweep_age} · {'recuperado' if sweep_reclaimed else 'sin recuperar'}\n" if sweep != "NONE" else "Sweep NONE\n")
        + (f"OB {ob_dir} {ob_state} · zona <code>{lvl(ob_low)}</code>–<code>{lvl(ob_high)}</code> · dist {ob_dist:.2f}%\n" if ob_dir != "NONE" else "")
        + (f"Liquidez: {'EQH ' + lvl(eqh_level) if eqh else ''}{' · ' if eqh and eql else ''}{'EQL ' + lvl(eql_level) if eql else ''}\n" if (eqh or eql) else "")
        + "\n"
        f"📝 <b>Tesis PumpXia</b>\n{thesis}\n\n"
        f"✅ <b>Condición operativa</b>\n{esc(condition)}\n"
        f"⛔ <b>Bloqueos:</b> {blockers}\n\n"
        f"📈 5m/15m/1h/24h: {row.change_5m:+.2f}% / {row.change_15m:+.2f}% / {row.change_1h:+.2f}% / {row.change_24h:+.2f}%\n"
        f"📊 Vol {_fmt_usdt(row.quote_volume_24h)} · Ratio x{float(row.volume_ratio_5m or 0):.2f} · RSI {row.rsi_14:.1f} · ADX {adx:.1f}\n"
        f"⏰ {pump_note}\n\n"
        f"🔎 Confirmación: {entry_reason}\n"
        f"⚙️ Plan: {settings.leverage}x · riesgo {settings.risk_percent:g}% · modo {esc(settings.mode)}\n"
        "⚠️ Lectura algorítmica auditable; no garantiza ejecución ni resultado."
    )


def _telegram_trade_keyboard(row: AuditRow) -> dict:
    """Botón para abrir desde Telegram la señal confirmada enviada.

    El callback sólo lleva symbol+direction para mantenerse bajo el límite de
    Telegram (64 bytes). Al confirmar se reconstruye la fila desde el CSV de
    audit más reciente.
    """
    direction = str(getattr(row, "direction", "") or "").upper()
    status = str(getattr(row, "entry_status", "") or "").upper()
    if direction not in {"LONG", "SHORT"} or status not in {"LONG_CONFIRMED", "SHORT_CONFIRMED"}:
        return {}
    symbol = str(getattr(row, "symbol", "") or "").upper().replace(".P", "")
    if not symbol:
        return {}
    icon = "🟢" if direction == "LONG" else "🔴"
    return {
        "inline_keyboard": [[
            {"text": f"{icon} Abrir {direction} en Bitunix", "callback_data": f"pxtrade:open:{symbol}:{direction}"}
        ]]
    }


def _telegram_profile_keyboard(symbol: str, direction: str) -> dict:
    symbol = str(symbol).upper().replace(".P", "")
    direction = str(direction).upper()
    return {
        "inline_keyboard": [
            [
                {"text": "🤖 Default", "callback_data": f"pxtrade:profile:{symbol}:{direction}:default"},
                {"text": "🛡 Conservador", "callback_data": f"pxtrade:profile:{symbol}:{direction}:conservador"},
            ],
            [
                {"text": "⚖️ Equilibrado", "callback_data": f"pxtrade:profile:{symbol}:{direction}:equilibrado"},
            ],
            [
                {"text": "🔥 Agresivo", "callback_data": f"pxtrade:profile:{symbol}:{direction}:agresivo"},
                {"text": "💩 Mugre", "callback_data": f"pxtrade:profile:{symbol}:{direction}:mugre"},
            ],
            [{"text": "Cancelar", "callback_data": f"pxtrade:cancel:{symbol}:{direction}"}],
        ]
    }


def _telegram_confirm_keyboard(symbol: str, direction: str, profile: str) -> dict:
    symbol = str(symbol).upper().replace(".P", "")
    direction = str(direction).upper()
    profile = str(profile).lower()
    return {
        "inline_keyboard": [
            [{"text": "✅ CONFIRMAR BITUNIX", "callback_data": f"pxtrade:confirm:{symbol}:{direction}:{profile}"}],
            [{"text": "Cancelar", "callback_data": f"pxtrade:cancel:{symbol}:{direction}"}],
        ]
    }


def _find_latest_audit_row_for_trade(cfg: dict, symbol: str, direction: str) -> AuditRow | None:
    """Busca la última fila CONFIRMED del symbol/direction en data/scan_audit.

    Esto permite que un botón de Telegram abra exactamente la cripto enviada,
    aunque el callback no cargue toda la señal dentro de Telegram.
    """
    symbol = str(symbol or "").upper().replace(".P", "")
    direction = str(direction or "").upper()
    if direction not in {"LONG", "SHORT"} or not symbol:
        return None
    expected = f"{direction}_CONFIRMED"
    audit_dir = Path(cfg.get("audit", {}).get("dir", "data/scan_audit"))
    files = sorted(audit_dir.glob("*_scan.csv"), key=lambda x: x.stat().st_mtime if x.exists() else 0, reverse=True)
    for csv_path in files[:5]:
        try:
            with csv_path.open("r", newline="", encoding="utf-8") as f:
                rows = list(csv.DictReader(f))
        except Exception:
            continue
        for raw in reversed(rows):
            rsym = str(raw.get("symbol", "")).upper().replace(".P", "")
            rdir = str(raw.get("direction", "")).upper()
            rstatus = str(raw.get("entry_status", "")).upper()
            if rsym == symbol and rdir == direction and rstatus == expected:
                return _audit_row_from_csv(raw)
    return None


def _manual_profile_settings_text(cfg: dict, row: AuditRow, profile: str) -> str:
    engine = AutotradeEngine(cfg)
    settings = engine._settings_with_profile(engine.settings_store.load(), profile)
    row_dict = asdict(row)
    entry = float(row_dict.get("last_price") or row_dict.get("entry") or 0)
    direction = str(row_dict.get("direction") or "").upper()
    symbol = str(row_dict.get("symbol") or "").upper().replace(".P", "")
    tps = []
    for key in ("obj1", "obj2", "obj3"):
        try:
            value = float(row_dict.get(key, 0) or 0)
        except Exception:
            value = 0.0
        if value > 0:
            tps.append(value)
    tp_txt = []
    for i, price in enumerate(tps, start=1):
        move_pct = ((price - entry) / entry * 100.0) if direction == "LONG" else ((entry - price) / entry * 100.0)
        roi = move_pct * settings.leverage
        close = settings.tp_close_percents[i - 1]
        tp_txt.append(
            f"OBJ{i}: {price:g} · {move_pct:.2f}% precio · {roi:.2f}% ROI · cierre acumulado {close:g}%"
        )
    if not tp_txt:
        tp_txt.append("OBJ: sin niveles estructurales válidos; la orden quedará bloqueada")
    return (
        f"🧩 Perfil: {str(profile).upper()}\n"
        f"📌 {symbol}.P · {direction}\n"
        f"⚙️ {settings.leverage}x · riesgo {settings.risk_percent:g}% del balance disponible real\n"
        "💼 Balance, margen, notional y Qty: se consultan y calculan al confirmar\n"
        f"💰 Entry ref: {entry:g}\n"
        + "\n".join(tp_txt)
        + "\n"
        + f"🛑 SL: estructural/dinámico con tope {settings.sl_price_percent:g}% precio\n"
    )


def _handle_trade_callback(cfg: dict, telegram: TelegramAlert, data: str, cb_id: str, chat_id: str | int) -> bool:
    """Procesa botones de orden manual desde señales Telegram.

    Flujo:
    señal Telegram → Abrir LONG/SHORT → Perfil → CONFIRMAR BITUNIX.
    Valida igual que Streamlit: /conectarbot + /liveguard on + LIVE_GUARDED + CONFIRMED.
    """
    parts = str(data or "").split(":")
    # pxtrade:open:SYMBOL:DIRECTION
    # pxtrade:profile:SYMBOL:DIRECTION:perfil
    # pxtrade:confirm:SYMBOL:DIRECTION:perfil
    try:
        action = parts[1]
    except Exception:
        telegram.answer_callback(cb_id, "Callback inválido")
        return True

    if action == "cancel":
        telegram.answer_callback(cb_id, "Cancelado")
        telegram.send_text("🛑 Operación manual cancelada.", chat_id=str(chat_id))
        return True

    if len(parts) < 4:
        telegram.answer_callback(cb_id, "Callback incompleto")
        return True

    symbol = parts[2].upper().replace(".P", "")
    direction = parts[3].upper()
    row = _find_latest_audit_row_for_trade(cfg, symbol, direction)
    if row is None:
        telegram.answer_callback(cb_id, "No encontré señal vigente")
        telegram.send_text(f"❌ No encontré una señal {direction}_CONFIRMED vigente para {symbol}. Refrescá el scanner o reenviá la señal.", chat_id=str(chat_id))
        return True

    if action == "open":
        telegram.answer_callback(cb_id, "Elegí perfil")
        telegram.send_text(
            f"🚀 Abrir {direction} real en Bitunix para {symbol}.P\n\nElegí perfil de ejecución:",
            chat_id=str(chat_id),
            reply_markup=_telegram_profile_keyboard(symbol, direction),
        )
        return True

    if len(parts) < 5:
        telegram.answer_callback(cb_id, "Falta perfil")
        return True
    profile = parts[4].lower()

    if action == "profile":
        telegram.answer_callback(cb_id, f"Perfil {profile}")
        try:
            preview = _manual_profile_settings_text(cfg, row, profile)
        except Exception as exc:  # noqa: BLE001
            preview = f"No pude calcular preview: {exc}"
        telegram.send_text(
            "⚠️ Confirmá sólo si querés abrir orden REAL en Bitunix.\n\n" + preview,
            chat_id=str(chat_id),
            reply_markup=_telegram_confirm_keyboard(symbol, direction, profile),
        )
        return True

    if action == "confirm":
        telegram.answer_callback(cb_id, "Enviando a Bitunix...")
        try:
            engine = AutotradeEngine(cfg)
            res = engine.execute_from_row(asdict(row), source="TELEGRAM_MANUAL", profile=profile)
            built = res.get("built")
            result = res.get("result", {}) or {}
            order = result.get("order", {}) if isinstance(result, dict) else {}
            data_obj = order.get("data", {}) if isinstance(order, dict) else {}
            oid = data_obj.get("orderId", "N/D") if isinstance(data_obj, dict) else "N/D"
            client_id = getattr(built, "client_id", "") if built else ""
            account = res.get("account", {}) or {}
            msg = (
                "✅ PumpXia ORDEN TELEGRAM ENVIADA\n\n"
                f"📌 {symbol}.P\n"
                f"{'🟢' if direction == 'LONG' else '🔴'} {direction}\n"
                f"🧩 Perfil: {profile}\n"
                f"💼 Balance disponible consultado: {float(account.get('available', 0) or 0):.4f} USDT\n"
                f"📊 Riesgo aplicado: {float(account.get('riskPercent', 0) or 0):g}% = {float(account.get('riskMargin', 0) or 0):.4f} USDT\n"
                f"⚙️ Palanca: {getattr(built, 'leverage', 0)}x · Notional: {getattr(built, 'notional_usdt', 0):.4f} USDT\n"
                f"📦 Qty: {getattr(built, 'qty_str', 'N/D')}\n"
                f"💰 Entry ref: {getattr(built, 'entry', 0):g}\n"
                f"🎯 OBJ final: {(getattr(built, 'tps', []) or [0])[-1]:g}\n"
                f"🛑 SL: {getattr(built, 'sl', 0):g}\n"
                f"🧾 orderId: {oid}\n"
                f"🧾 clientId: {client_id}\n"
                "\nFuente: Telegram Manual LIVE_GUARDED · Balance consultado al confirmar"
            )
            telegram.send_text(msg, chat_id=str(chat_id))
        except Exception as exc:  # noqa: BLE001
            telegram.send_text(f"❌ Orden Telegram bloqueada/fallida para {symbol}.P {direction}\n\nMotivo: {exc}", chat_id=str(chat_id))
        return True

    telegram.answer_callback(cb_id, "Acción no reconocida")
    return True

def _maybe_send_technical_alert(row: AuditRow, cfg: dict, telegram: TelegramAlert, settings_store: TraderSettingsStore, state: dict, state_path: str | Path) -> bool:
    allowed, reason = _technical_alert_allowed(row, cfg, state)
    if not allowed:
        return False
    settings = settings_store.load()
    targets = telegram.get_all_chat_ids()
    if not targets:
        return False
    text = _format_technical_alert(row, settings)
    telegram.broadcast_html(text, targets, reply_markup=_telegram_trade_keyboard(row))
    key = f"{row.symbol}:{str(row.direction).upper()}"
    state[key] = {
        "last_sent_utc": datetime.utcnow().isoformat() + "Z",
        "symbol": row.symbol,
        "direction": str(row.direction).upper(),
        "confidence": int(row.confidence or 0),
        "cycle_id": row.cycle_id,
    }
    _save_alert_state(state_path, state)
    try:
        _register_alert_trade(row, settings, cfg)
    except Exception as exc:  # noqa: BLE001
        console.print(f"[red]Trade tracking register error {row.symbol}:[/red] {exc}")
    console.print(f"[bold magenta]Telegram technical alert[/bold magenta] {row.symbol} {row.direction} conf={row.confidence} | {reason}")
    return True



def _technical_rank_key(row: AuditRow) -> tuple:
    """Ranking para no spamear Telegram: primero certeza, luego votos, volumen y movimiento."""
    try:
        conf = int(float(row.confidence or 0))
    except Exception:
        conf = 0
    try:
        votes = max(int(row.long_votes or 0), int(row.short_votes or 0))
    except Exception:
        votes = 0
    try:
        ratio = float(row.volume_ratio_5m or 0.0)
    except Exception:
        ratio = 0.0
    try:
        move = max(abs(float(row.change_5m or 0.0)), abs(float(row.change_15m or 0.0)), abs(float(row.change_1h or 0.0)))
    except Exception:
        move = 0.0
    try:
        qvol = float(row.quote_volume_24h or 0.0)
    except Exception:
        qvol = 0.0
    try:
        pump_peak = abs(float(row.pump_peak_pct or 0.0))
    except Exception:
        pump_peak = 0.0
    return (conf, votes, ratio, pump_peak, move, qvol)



def _format_daily_trade_summary(date_arg: str, rows: list[dict]) -> str:
    total = len(rows)
    tp = [r for r in rows if str(r.get("daily_status", "")).startswith("CLOSED_TP")]
    sl = [r for r in rows if str(r.get("daily_status", "")) == "CLOSED_SL"]
    amb = [r for r in rows if "AMBIGUOUS" in str(r.get("daily_status", ""))]
    nohit = [r for r in rows if str(r.get("daily_status", "")) == "EXPIRED_NO_HIT"]
    lines = [
        f"📊 <b>PumpXia Balance Diario</b>",
        f"📅 Día ARG: <b>{date_arg}</b>",
        "",
        f"Total señales: <b>{total}</b>",
        f"🟢 TP: <b>{len(tp)}</b>",
        f"🔴 SL: <b>{len(sl)}</b>",
        f"🟠 Ambiguas: <b>{len(amb)}</b>",
        f"⚪ Sin toque: <b>{len(nohit)}</b>",
        "",
    ]
    for r in rows[:20]:
        sym = r.get("tv_symbol") or f"{r.get('symbol','')}.P"
        status = r.get("daily_status", "")
        direction = r.get("direction", "")
        conf = r.get("confidence", "")
        lines.append(f"• <b>{sym}</b> · {direction} · {status} · conf {conf}/100")
    if len(rows) > 20:
        lines.append(f"… y {len(rows)-20} más en data/technical_trades_events.csv")
    lines.append("\nRegistro: <code>data/technical_trades_events.csv</code>")
    return "\n".join(lines)


def _daily_finalize_trades(cfg: dict, telegram: TelegramAlert, force_date_arg: str | None = None) -> int:
    """Cierra estadísticamente señales al terminar el día ARG.

    No ejecuta órdenes. Toma los toques intradía registrados por _evaluate_open_trades_for_symbol
    y define resultado final por día: TP más alto, SL, ambiguo o sin toque.
    """
    acfg = cfg.get("alerts", {})
    if not bool(acfg.get("technical_trade_daily_review", True)):
        return 0
    state_path, events_csv = _track_file_paths(cfg)
    state = _load_trade_state(state_path)
    open_trades = state.get("open", {})
    if not open_trades:
        return 0
    today_arg = _arg_now().strftime("%Y-%m-%d")
    target_date = force_date_arg or (datetime.strptime(today_arg, "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")
    report_key = f"daily_report_sent:{target_date}"
    if not force_date_arg and state.get(report_key):
        return 0
    finalized = []
    now_iso = _utcnow_iso()
    for trade_id, trade in list(open_trades.items()):
        if str(trade.get("daily_status", "")).startswith("CLOSED") or str(trade.get("daily_status", "")).startswith("EXPIRED") or "AMBIGUOUS" in str(trade.get("daily_status", "")):
            continue
        if str(trade.get("sent_arg_date") or _arg_date_from_utc_iso(trade.get("sent_utc", ""))) != target_date:
            continue
        # v10: la secuencia de toques registrada vela a vela decide el resultado.
        # AMBIGUOUS_TP_SL_DAY sólo sobrevive para trades legacy sin secuencia o
        # primer toque intra-vela; el resto se resuelve determinísticamente.
        outcome = precision_tracker.resolve_daily_outcome(trade)
        final = outcome["final"]
        note = outcome["note"]
        try:
            pnl = precision_tracker.estimate_net_pnl(
                trade,
                taker_fee_pct=float(acfg.get("pnl_taker_fee_pct", 0.06)),
                slippage_pct=float(acfg.get("pnl_slippage_pct", 0.03)),
            )
            trade["pnl_pct"] = pnl.get("pnl_pct", 0.0)
            trade["pnl_r"] = pnl.get("pnl_r", 0.0)
            note += f" PnL neto est.: {pnl.get('pnl_pct', 0.0):+.2f}% ({pnl.get('pnl_r', 0.0):+.2f}R)."
        except Exception:
            pass
        trade["daily_status"] = final
        trade["status"] = final
        trade["finalized_utc"] = now_iso
        event = {
            "timestamp_utc": now_iso,
            "trade_id": trade_id,
            "symbol": trade.get("symbol", ""),
            "direction": trade.get("direction", ""),
            "event": f"DAILY_{final}",
            "price": "",
            "entry": trade.get("entry", 0),
            "tp1": trade.get("tp1", 0), "tp2": trade.get("tp2", 0), "tp3": trade.get("tp3", 0), "sl": trade.get("sl", 0),
            "confidence": trade.get("confidence", 0),
            "cycle_id": trade.get("cycle_id", ""),
            "note": note,
            "mfe_pct": trade.get("mfe_pct", ""),
            "mae_pct": trade.get("mae_pct", ""),
            "mfe_r": trade.get("mfe_r", ""),
            "mae_r": trade.get("mae_r", ""),
            "first_touch_event": trade.get("first_touch_event", ""),
            "pnl_pct": trade.get("pnl_pct", ""),
            "pnl_r": trade.get("pnl_r", ""),
        }
        state.setdefault("events", []).append(event)
        _append_trade_event_csv(events_csv, event)
        finalized.append(trade.copy())
    if finalized:
        targets = telegram.get_all_chat_ids()
        if targets and bool(acfg.get("technical_trade_daily_summary_telegram_enabled", True)):
            telegram.broadcast_text(_format_daily_trade_summary(target_date, finalized), targets)
        console.print(f"[bold green]Balance diario {target_date}:[/bold green] {len(finalized)} señales finalizadas")
    state[report_key] = True if finalized else state.get(report_key, False)
    _save_trade_state(state_path, state)
    return len(finalized)



def _parse_schedule_minutes(raw) -> list[int]:
    """Convierte config de minutos de envío en lista int. Ej: 0 o [0, 30]."""
    if raw is None:
        return [0]
    if isinstance(raw, int):
        return [max(0, min(59, raw))]
    if isinstance(raw, str):
        raw = [x.strip() for x in raw.replace(";", ",").split(",") if x.strip()]
    out = []
    try:
        for x in raw:
            out.append(max(0, min(59, int(float(x)))))
    except Exception:
        out = [0]
    return sorted(set(out)) or [0]


def _is_scheduled_technical_alert_time(cfg: dict, cycle_start_arg: datetime) -> tuple[bool, str]:
    """Permite envío normal de Telegram sólo cerca de los minutos configurados.

    Importante: se evalúa con la hora ARG de inicio del ciclo. Si el ciclo empieza a las
    19:00 y termina 19:05, la alerta se considera válida para las 19:00.
    """
    acfg = cfg.get("alerts", {})
    enabled = bool(acfg.get("technical_alert_schedule_enabled", True))
    if not enabled:
        return True, "schedule_disabled"
    minutes = _parse_schedule_minutes(acfg.get("technical_alert_schedule_minutes", [0]))
    window = int(acfg.get("technical_alert_schedule_window_minutes", 5))
    m = int(cycle_start_arg.minute)
    for target in minutes:
        delta = (m - target) % 60
        if 0 <= delta <= max(0, window):
            return True, f"scheduled ARG {cycle_start_arg.strftime('%H:%M')} target={target:02d} window={window}m"
    return False, f"fuera de horario ARG {cycle_start_arg.strftime('%H:%M')} targets={minutes} window={window}m"


def _is_high_pumpdump_immediate(row: AuditRow, cfg: dict) -> bool:
    """Excepción de emergencia: permite avisar fuera del horario si hay movimiento extremo real."""
    acfg = cfg.get("alerts", {})
    if not bool(acfg.get("technical_high_pumpdump_immediate_enabled", True)):
        return False
    direction = str(row.direction or "WATCH").upper()
    if direction == "WATCH":
        return False
    try:
        confidence = float(row.confidence or 0.0)
        ratio = float(row.volume_ratio_5m or 0.0)
        pump_peak = abs(float(row.pump_peak_pct or 0.0))
        abs_move = max(abs(float(row.change_5m or 0.0)), abs(float(row.change_15m or 0.0)), abs(float(row.change_1h or 0.0)))
    except Exception:
        return False
    min_conf = float(acfg.get("technical_high_pumpdump_min_confidence", 90))
    min_ratio = float(acfg.get("technical_high_pumpdump_min_volume_ratio_5m", 3.0))
    min_pump_peak = float(acfg.get("technical_high_pumpdump_min_pump_peak_pct", 8.0))
    min_abs_move = float(acfg.get("technical_high_pumpdump_min_abs_move_percent", 5.0))
    if confidence < min_conf:
        return False
    if ratio < min_ratio:
        return False
    return pump_peak >= min_pump_peak or abs_move >= min_abs_move


def _market_regime_from_row(row: Optional[AuditRow]) -> tuple[str, str]:
    """Regimen BTC/mercado: BULL, BEAR o NEUTRAL, con explicación corta."""
    if row is None:
        return "UNKNOWN", "BTC no disponible"
    ch5 = _safe_float(row.change_5m)
    ch15 = _safe_float(row.change_15m)
    ch1h = _safe_float(row.change_1h)
    price_vs_vwap = _safe_float(row.price_vs_vwap_pct)
    ema9 = _safe_float(row.ema_9)
    ema21 = _safe_float(row.ema_21)
    ema200 = _safe_float(row.ema_200)
    macd_hist = _safe_float(row.macd_hist)
    rsi = _safe_float(row.rsi_14)

    bull_votes = 0
    bear_votes = 0
    reasons = []

    if price_vs_vwap > 0:
        bull_votes += 1; reasons.append("BTC sobre VWAP")
    elif price_vs_vwap < 0:
        bear_votes += 1; reasons.append("BTC bajo VWAP")

    if ema9 > ema21:
        bull_votes += 1; reasons.append("EMA9>EMA21")
    elif ema9 < ema21:
        bear_votes += 1; reasons.append("EMA9<EMA21")

    if row.last_price and ema200:
        if _safe_float(row.last_price) > ema200:
            bull_votes += 1; reasons.append("BTC sobre EMA200")
        elif _safe_float(row.last_price) < ema200:
            bear_votes += 1; reasons.append("BTC bajo EMA200")

    if macd_hist > 0:
        bull_votes += 1; reasons.append("MACD+")
    elif macd_hist < 0:
        bear_votes += 1; reasons.append("MACD-")

    if ch5 > 0 and ch15 > 0:
        bull_votes += 1; reasons.append("5m/15m+")
    elif ch5 < 0 and ch15 < 0:
        bear_votes += 1; reasons.append("5m/15m-")

    if rsi >= 55:
        bull_votes += 1; reasons.append(f"RSI {rsi:.0f}")
    elif rsi <= 45:
        bear_votes += 1; reasons.append(f"RSI {rsi:.0f}")

    if bear_votes >= 4 and bear_votes > bull_votes:
        return "BEAR", f"BTC BEAR ({bear_votes}-{bull_votes}) · " + " · ".join(reasons[:5])
    if bull_votes >= 4 and bull_votes > bear_votes:
        return "BULL", f"BTC BULL ({bull_votes}-{bear_votes}) · " + " · ".join(reasons[:5])
    return "NEUTRAL", f"BTC NEUTRAL ({bull_votes}/{bear_votes}) · " + " · ".join(reasons[:5])


def _btc_context_allows(row: AuditRow, cfg: dict, btc_row: Optional[AuditRow]) -> tuple[bool, str]:
    """Filtro de mercado: evita LONG contra BTC bajista y SHORT contra BTC alcista.

    No reemplaza el análisis de cada cripto; sólo actúa como viento de fondo.
    """
    acfg = cfg.get("alerts", {})
    if not bool(acfg.get("technical_btc_context_enabled", True)):
        return True, "BTC context disabled"

    regime, reason = _market_regime_from_row(btc_row)
    direction = str(row.direction or "WATCH").upper()

    # Si no tenemos BTC, no bloqueamos para no perder señales por una falla puntual.
    if regime in ("UNKNOWN", "NEUTRAL"):
        if bool(acfg.get("technical_btc_neutral_allow", True)):
            return True, reason
        return False, reason

    countertrend_allowed = bool(acfg.get("technical_btc_countertrend_allowed", False))
    counter_min_conf = _cfg_int(acfg, "technical_btc_countertrend_min_confidence", 98)
    counter_min_ratio = _cfg_float(acfg, "technical_btc_countertrend_min_volume_ratio_5m", 5.0)
    counter_min_peak = _cfg_float(acfg, "technical_btc_countertrend_min_pump_peak_pct", 5.0)

    if direction == "LONG" and regime == "BEAR":
        if countertrend_allowed and _safe_float(row.confidence) >= counter_min_conf and _safe_float(row.volume_ratio_5m) >= counter_min_ratio and abs(_safe_float(row.pump_peak_pct)) >= counter_min_peak:
            return True, "LONG contra BTC BEAR permitido por señal extrema"
        return False, "LONG bloqueado por " + reason

    if direction == "SHORT" and regime == "BULL":
        if countertrend_allowed and _safe_float(row.confidence) >= counter_min_conf and _safe_float(row.volume_ratio_5m) >= counter_min_ratio and abs(_safe_float(row.pump_peak_pct)) >= counter_min_peak:
            return True, "SHORT contra BTC BULL permitido por señal extrema"
        return False, "SHORT bloqueado por " + reason

    return True, reason


def _select_technical_alerts(rows: List[AuditRow], cfg: dict, btc_row: Optional[AuditRow] = None) -> List[AuditRow]:
    """Selecciona sólo el ranking TOP_N del ciclo para Telegram.

    Antes v3.0 enviaba toda cripto que superaba confianza/filtros.
    En v3.1 se mandan sólo las mejores del ciclo para evitar spam.
    """
    acfg = cfg.get("alerts", {})
    max_per_cycle = int(acfg.get("technical_max_alerts_per_cycle", 5))
    if max_per_cycle <= 0:
        return []
    min_ratio = float(acfg.get("technical_min_volume_ratio_5m", 0.0))
    min_pump_peak = float(acfg.get("technical_min_pump_peak_pct", 0.0))
    min_abs_move = float(acfg.get("technical_min_abs_move_percent", 0.0))

    filtered: List[AuditRow] = []
    seen: set[str] = set()
    for row in rows:
        symbol = str(row.symbol or "")
        direction = str(row.direction or "WATCH").upper()
        key = f"{symbol}:{direction}"
        if key in seen:
            continue
        seen.add(key)
        try:
            ratio = float(row.volume_ratio_5m or 0.0)
            pump_peak = abs(float(row.pump_peak_pct or 0.0))
            abs_move = max(abs(float(row.change_5m or 0.0)), abs(float(row.change_15m or 0.0)), abs(float(row.change_1h or 0.0)))
        except Exception:
            ratio = pump_peak = abs_move = 0.0
        if ratio < min_ratio:
            continue
        if pump_peak < min_pump_peak:
            continue
        if abs_move < min_abs_move:
            continue
        btc_ok, btc_reason = _btc_context_allows(row, cfg, btc_row)
        if not btc_ok:
            continue
        # Guardamos una nota corta en blocked_reasons para auditoría interna del ranking.
        try:
            row.blocked_reasons = (str(row.blocked_reasons or "") + (" | " if row.blocked_reasons else "") + btc_reason)[:500]
        except Exception:
            pass
        filtered.append(row)

    filtered.sort(key=_technical_rank_key, reverse=True)
    return filtered[:max_per_cycle]

def scan_once(cfg: dict, show_summary: bool = True) -> int:
    app_cfg = cfg.get("app", {})
    bcfg = cfg.get("bitunix", {})
    client = build_client(cfg)
    scanner = SymbolScanner(client, cfg)
    detector = PumpDetector(cfg)
    alerts = AlertEngine(cfg)
    audit = ScanAudit(cfg.get("audit", {}).get("dir", "data/scan_audit"))
    tech_telegram = build_telegram(cfg)
    tech_settings_store = build_settings_store(cfg)
    tech_state_path = cfg.get("alerts", {}).get("technical_alerts_state_file", "data/technical_alerts_state.json")
    tech_alert_state = _load_alert_state(tech_state_path)
    technical_alerts_sent = 0
    technical_alert_candidates: List[AuditRow] = []  # Sólo CONFIRMED que pueden ir a Telegram
    technical_watch_candidates = 0  # WATCH + CONFIRMED para calibrar dashboard
    audit_rows: List[AuditRow] = []
    cycle_id = datetime.utcnow().strftime("%Y%m%d_%H%M%S")
    cycle_start_arg = _arg_now()

    symbols = scanner.get_symbols()
    detected_total = len(symbols)
    max_symbols = int(app_cfg.get("max_symbols_per_cycle", detected_total or 80))
    symbols = symbols[:max_symbols]
    total = len(symbols)
    request_delay = float(bcfg.get("request_delay_seconds", 0.12))
    if show_summary:
        console.print(f"[bold cyan]PumpXia[/bold cyan] escaneando {total} símbolos... detectados por scanner: {detected_total} | audit={cycle_id}")

    ticker_map = build_ticker_map(client, symbols)
    hits = 0
    observations = 0
    errors = 0
    for idx, symbol in enumerate(symbols, start=1):
        candles: List[Candle] = []
        depth = DepthStats()
        signal: Optional[PumpSignal] = None
        try:
            candles = client.get_kline(symbol, interval="1m", limit=int(bcfg.get("kline_limit", 120)))
            depth = client.get_depth_stats(symbol, limit=str(bcfg.get("depth_limit", "15")))
            signal = detector.analyze(symbol, candles, ticker_map.get(symbol), depth)
            row = build_audit_row(cycle_id, idx, total, symbol, candles, ticker_map.get(symbol), depth, signal, cfg=cfg)
            audit.append(row)
            audit_rows.append(row)
            try:
                _evaluate_open_trades_for_symbol(symbol, candles, cfg, tech_telegram)
            except Exception as exc:  # noqa: BLE001
                console.print(f"[red]Trade tracking eval error {symbol}:[/red] {exc}")
            try:
                watch_ok, _watch_why = _technical_cycle_candidate_allowed(row, cfg)
                if watch_ok:
                    technical_watch_candidates += 1
                allowed, _why = _technical_alert_allowed(row, cfg, tech_alert_state)
                if allowed:
                    technical_alert_candidates.append(row)
            except Exception as exc:  # noqa: BLE001
                console.print(f"[red]Telegram technical candidate error {symbol}:[/red] {exc}")
            if signal:
                observations += 1
                if signal.is_actionable:
                    hits += 1
                alerts.emit(signal)
            if show_summary and idx % 10 == 0:
                console.print(f"Procesados {idx}/{total} | observaciones: {observations} | actionable: {hits} | tech_watch: {technical_watch_candidates} | confirmed: {len(technical_alert_candidates)} | errores: {errors}")
            time.sleep(request_delay)
        except KeyboardInterrupt:
            raise
        except Exception as exc:  # noqa: BLE001
            errors += 1
            err = f"{type(exc).__name__}: {exc}"
            error_row = build_audit_row(cycle_id, idx, total, symbol, candles, ticker_map.get(symbol), depth, None, status="ERROR", error=err[:500])
            audit.append(error_row)
            audit_rows.append(error_row)
            console.print(f"[red]Error {symbol}:[/red] {err}")
            time.sleep(max(0.5, request_delay))
    # Enviar Telegram al final del ciclo, sólo TOP_N por ranking y sólo en horario permitido.
    btc_symbol = str(cfg.get("alerts", {}).get("technical_btc_context_symbol", "BTCUSDT")).upper()
    btc_row = next((r for r in audit_rows if str(r.symbol).upper() == btc_symbol), None)
    selected_technical_alerts = _select_technical_alerts(technical_alert_candidates, cfg, btc_row=btc_row)
    btc_regime, btc_reason = _market_regime_from_row(btc_row)
    if show_summary and bool(cfg.get("alerts", {}).get("technical_btc_context_enabled", True)):
        console.print(f"[cyan]Contexto mercado:[/cyan] {btc_reason}")
    scheduled_ok, schedule_reason = _is_scheduled_technical_alert_time(cfg, cycle_start_arg)
    emergency_only = False
    if not scheduled_ok:
        emergency_rows = [row for row in selected_technical_alerts if _is_high_pumpdump_immediate(row, cfg)]
        emergency_max = int(cfg.get("alerts", {}).get("technical_high_pumpdump_max_alerts_per_cycle", 3))
        selected_technical_alerts = emergency_rows[:max(0, emergency_max)]
        emergency_only = bool(selected_technical_alerts)
        if not emergency_only and show_summary:
            console.print(f"[yellow]Telegram técnico omitido:[/yellow] {schedule_reason}. Sin HIGH PUMPDUMP.")
    elif show_summary:
        console.print(f"[cyan]Telegram técnico habilitado:[/cyan] {schedule_reason}")

    for row in selected_technical_alerts:
        try:
            if _maybe_send_technical_alert(row, cfg, tech_telegram, tech_settings_store, tech_alert_state, tech_state_path):
                technical_alerts_sent += 1
        except Exception as exc:  # noqa: BLE001
            console.print(f"[red]Telegram technical alert error {row.symbol}:[/red] {exc}")

    summary = {
        "cycle_id": cycle_id,
        "timestamp_utc": datetime.utcnow().isoformat() + "Z",
        "detected_total": detected_total,
        "scanned_total": total,
        "observations": observations,
        "actionable": hits,
        "errors": errors,
        "technical_watch_candidates": technical_watch_candidates,
        "technical_confirmed_candidates": len(technical_alert_candidates),
        "technical_alerts_sent": technical_alerts_sent,
        "technical_alert_schedule_reason": schedule_reason,
        "technical_alert_emergency_only": emergency_only,
        "btc_regime": btc_regime,
        "btc_context": btc_reason,
        "cycle_start_arg": cycle_start_arg.isoformat(),
        "audit_csv": str(audit.csv_path()),
    }
    audit.write_summary(summary)

    # v7.5: marcador atómico de ciclo COMPLETO para que Streamlit refresque
    # sólo cuando terminó todo el scan (no durante las escrituras parciales del CSV).
    try:
        refresh_marker = Path("data/dashboard_refresh.json")
        refresh_marker.parent.mkdir(parents=True, exist_ok=True)
        marker_payload = {
            "cycle_id": cycle_id,
            "completed_at_utc": datetime.utcnow().isoformat() + "Z",
            "audit_csv": str(audit.csv_path()),
            "scanned_total": total,
            "confirmed": len(technical_alert_candidates),
            "errors": errors,
        }
        tmp_marker = refresh_marker.with_suffix(".json.tmp")
        tmp_marker.write_text(json.dumps(marker_payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp_marker.replace(refresh_marker)
    except Exception as refresh_err:
        if show_summary:
            console.print(f"[yellow]Aviso: no se pudo actualizar marcador del dashboard: {refresh_err}[/yellow]")

    if show_summary:
        console.print(f"[bold]Ciclo finalizado.[/bold] Observaciones: {observations} | Actionable: {hits} | Tech watch: {technical_watch_candidates} | Confirmed: {len(technical_alert_candidates)} | Tech alerts enviados: {technical_alerts_sent} | Errores: {errors}")
        console.print(f"[dim]Audit guardado en:[/dim] {summary['audit_csv']}")
    return hits

def show_symbols(cfg: dict) -> None:
    client = build_client(cfg)
    symbols = SymbolScanner(client, cfg).get_symbols()
    table = Table(title=f"PumpXia símbolos detectados: {len(symbols)}")
    table.add_column("#", justify="right")
    table.add_column("Symbol")
    for i, s in enumerate(symbols, start=1):
        table.add_row(str(i), s)
    console.print(table)


def build_telegram(cfg: dict) -> TelegramAlert:
    env = cfg.get("env", {})
    alerts_cfg = cfg.get("alerts", {})
    return TelegramAlert(
        token=env.get("TELEGRAM_BOT_TOKEN", ""),
        chat_id=env.get("TELEGRAM_CHAT_ID", ""),
        chat_ids=env.get("TELEGRAM_CHAT_IDS", []),
        enabled=True,
        subscribers_file=alerts_cfg.get("subscribers_file", "data/telegram_subscribers.json"),
        updates_state_file=alerts_cfg.get("updates_state_file", "data/telegram_updates_state.json"),
    )



def build_settings_store(cfg: dict) -> TraderSettingsStore:
    alerts_cfg = cfg.get("alerts", {})
    return TraderSettingsStore(alerts_cfg.get("trader_settings_file", "data/trader_settings.json"))


def build_autotrade_state_store(cfg: dict) -> AutotradeStateStore:
    return AutotradeStateStore(cfg.get("autotrade", {}).get("state_file", "data/autotrade_state.json"))


def show_telegram_settings(cfg: dict) -> None:
    telegram = build_telegram(cfg)
    store = build_settings_store(cfg)
    settings = store.load()
    targets = telegram.get_all_chat_ids()
    if not targets:
        console.print("[bold red]Telegram sin destinatarios.[/bold red] Primero ejecutá --sync-telegram-users o configurá TELEGRAM_CHAT_ID.")
        return
    telegram.send_settings_panel(settings, targets)
    console.print(f"[bold green]Settings enviados[/bold green] a {len(targets)} chat(s).")


def show_local_settings(cfg: dict) -> None:
    store = build_settings_store(cfg)
    console.print(format_settings(store.load()).replace("<b>", "").replace("</b>", ""))


def parse_float_list(parts: List[str], expected: int = 3) -> Optional[List[float]]:
    if len(parts) != expected:
        return None
    try:
        return [float(x.replace(",", ".")) for x in parts]
    except ValueError:
        return None


def parse_telegram_command(text: str) -> Tuple[str, List[str]]:
    clean = (text or "").strip()
    if not clean:
        return "", []
    parts = clean.split()
    cmd = parts[0].lower()
    if "@" in cmd:
        cmd = cmd.split("@", 1)[0]
    return cmd, parts[1:]


def command_help() -> str:
    return (
        "🧠 <b>PumpXia comandos rápidos</b>\n\n"
        "<code>/risk 1.5</code>  → riesgo % de cuenta\n"
        "<code>/palanca 20</code> → apalancamiento 20x\n"
        "<code>/tp default</code> → OBJ dinámicos calculados por mercado (recomendado)\n"
        "<code>/tp 0.8 1.5 2.5</code> → modo TP fijo/manual\n"
        "<code>/tpc 20 50 100</code> → cierres acumulados en OBJ1/OBJ2/OBJ3\n"
        "<code>/sl default</code> → SL máximo 2%\n"
        "<code>/sl 2</code> → SL 2% real de precio\n"
        "<code>/balance 500</code> → balance base manual\n"
        "<code>/mode signal</code> | <code>/mode paper</code> | <code>/mode live</code>\n"
        "<code>/autopilot on</code> | <code>/autopilot off</code>\n"
        "<code>/settings</code> → ver panel actual"
    )


def format_bitunix_balance_snapshot(snapshot) -> str:
    return (
        "💰 <b>PumpXia · Balance Bitunix Futures</b>\n\n"
        f"🟢 API privada conectada\n"
        f"💵 Disponible: <b>{snapshot.available:.4f} {snapshot.margin_coin}</b>\n"
        f"🧊 Bloqueado en órdenes: <b>{snapshot.frozen:.4f} {snapshot.margin_coin}</b>\n"
        f"📌 Margen en posiciones: <b>{snapshot.margin:.4f} {snapshot.margin_coin}</b>\n"
        f"📈 PnL no realizado: <b>{snapshot.unrealized_pnl:+.4f} {snapshot.margin_coin}</b>\n"
        f"🧮 Equity estimada: <b>{snapshot.equity_estimate:.4f} {snapshot.margin_coin}</b>\n"
        f"🎁 Bonus: <b>{snapshot.bonus:.4f} {snapshot.margin_coin}</b>\n\n"
        "ℹ️ Esta consulta no abre operaciones. Al confirmar un trade, PumpXia vuelve a consultar el balance real."
    )


def handle_text_command(text: str, store: TraderSettingsStore, cfg: Optional[dict] = None) -> Tuple[bool, str]:
    cmd, args = parse_telegram_command(text)
    if cmd in {"/help", "/ayuda", "/comandos"}:
        return True, command_help()
    if cmd in {"/start", "/settings", "settings", "config"}:
        return True, format_settings(store.load())

    # Autotrade guardado separado: no ejecuta órdenes por sí solo.
    # Sólo habilita/deshabilita permisos que usan Streamlit y futuros módulos.
    autostore = AutotradeStateStore("data/autotrade_state.json")
    if cmd == "/conectarbot":
        state = autostore.connect(updated_by="telegram")
        store.set_mode("live")
        return True, "✅ Bot conectado para operativa manual. Falta confirmar <code>/liveguard on</code> para permitir envíos LIVE.\n\n" + format_autotrade_state(state) + "\n\n" + format_settings(store.load())
    if cmd in {"/desconectarbot", "/disconnectbot"}:
        state = autostore.disconnect(updated_by="telegram")
        store.set_mode("signal")
        return True, "🛑 Bot desconectado. LIVE_GUARDED y Autopilot bloqueados.\n\n" + format_autotrade_state(state) + "\n\n" + format_settings(store.load())
    if cmd == "/liveguard":
        if len(args) != 1 or args[0].lower() not in {"on", "off", "1", "0", "true", "false"}:
            return True, "Uso: <code>/liveguard on</code> o <code>/liveguard off</code>"
        enabled = args[0].lower() in {"on", "1", "true"}
        state = autostore.set_liveguard(enabled, updated_by="telegram")
        if enabled:
            store.set_mode("live")
            return True, "🟢 LIVE_GUARDED confirmado. Streamlit puede ejecutar manualmente sólo señales CONFIRMED.\n\n" + format_autotrade_state(state) + "\n\n" + format_settings(store.load())
        store.set_mode("signal")
        return True, "🔴 LiveGuard apagado. Ejecución LIVE bloqueada.\n\n" + format_autotrade_state(state) + "\n\n" + format_settings(store.load())
    if cmd in {"/autotrade", "/autotrade_status"}:
        return True, format_autotrade_state(autostore.load()) + "\n\n" + format_settings(store.load())

    s = store.load()
    try:
        if cmd in {"/risk", "/riesgo"}:
            if len(args) != 1:
                return True, "Uso: <code>/risk 1.5</code>"
            value = float(args[0].replace(",", "."))
            store.set_risk(value)
            return True, "✅ Riesgo actualizado.\n\n" + format_settings(store.load())

        if cmd in {"/palanca", "/leverage", "/lev"}:
            if len(args) != 1:
                return True, "Uso: <code>/palanca 20</code>"
            value = int(float(args[0].replace(",", ".")))
            store.set_leverage(value)
            return True, "✅ Palanca actualizada.\n\n" + format_settings(store.load())

        if cmd == "/tp":
            if len(args) == 1 and str(args[0]).lower() in {"default", "auto", "dynamic", "dinamico", "dinámico"}:
                store.set_tp_dynamic()
                return True, "✅ TP DEFAULT/DINÁMICO activado. PumpXia usará únicamente OBJ reales calculados por el mercado.\n\n" + format_settings(store.load())
            vals = parse_float_list(args, 3)
            if vals is None:
                return True, "Uso: <code>/tp default</code> o modo manual <code>/tp 0.8 1.5 2.5</code>"
            if all(float(v) == 0.0 for v in vals):
                store.set_tp_dynamic()
                return True, "✅ Objetivos dinámicos activados.\n\n" + format_settings(store.load())
            store.set_tp_roi(vals)
            return True, "✅ Modo TP FIJO activado por precio real.\n\n" + format_settings(store.load())

        if cmd == "/tpc":
            if len(args) == 1 and str(args[0]).lower() in {"default", "auto"}:
                store.set_tp_close_default()
                return True, "✅ Cierres acumulados restaurados a 20/50/100.\n\n" + format_settings(store.load())
            vals = parse_float_list(args, 3)
            if vals is None:
                return True, "Uso: <code>/tpc default</code> o <code>/tpc 20 50 100</code>"
            store.patch_tp_close(vals)
            return True, "✅ Cierres acumulados actualizados.\n\n" + format_settings(store.load())

        if cmd == "/sl":
            if len(args) != 1:
                return True, "Uso: <code>/sl default</code> o <code>/sl 2</code>"
            if str(args[0]).lower() in {"default", "auto"}:
                store.set_sl_default()
                return True, "✅ SL DEFAULT/ESTRUCTURAL activado. Tope máximo: 2% de precio.\n\n" + format_settings(store.load())
            value = float(args[0].replace(",", "."))
            store.set_sl_roi(value)
            return True, "✅ Stop Loss máximo por precio real actualizado.\n\n" + format_settings(store.load())

        if cmd in {"/balance", "/capital"}:
            if len(args) == 0:
                client = BitunixPrivateClient.from_env(
                    base_url=((cfg or {}).get("bitunix", {}) or {}).get("private_base_url", "https://fapi.bitunix.com"),
                    timeout=int(((cfg or {}).get("bitunix", {}) or {}).get("private_timeout", 10)),
                )
                snapshot = client.get_account_snapshot("USDT")
                return True, format_bitunix_balance_snapshot(snapshot)
            if len(args) != 1:
                return True, "Uso: <code>/balance</code> para consultar Bitunix o <code>/balance 500</code> para cambiar la base PAPER"
            value = float(args[0].replace(",", "."))
            store.set_balance(value)
            return True, "✅ Balance base PAPER actualizado.\n\n" + format_settings(store.load())

        if cmd == "/mode":
            if len(args) != 1:
                return True, "Uso: <code>/mode signal</code>, <code>/mode paper</code> o <code>/mode live</code>"
            store.set_mode(args[0])
            return True, "✅ Modo actualizado.\n\n" + format_settings(store.load())

        if cmd == "/autopilot":
            if len(args) != 1 or args[0].lower() not in {"on", "off", "1", "0", "true", "false"}:
                return True, "Uso: <code>/autopilot on</code> o <code>/autopilot off</code>"
            enabled = args[0].lower() in {"on", "1", "true"}
            auto_store = AutotradeStateStore("data/autotrade_state.json")
            state = auto_store.load()
            if enabled and (not state.bot_connected or not state.liveguard_enabled):
                return True, "❌ Autopilot bloqueado. Primero: <code>/conectarbot</code> y luego <code>/liveguard on</code>."
            store.set_autopilot(enabled)
            auto_store.set_autopilot(enabled, updated_by="telegram")
            return True, "✅ Autopilot actualizado.\n\n" + format_autotrade_state(auto_store.load()) + "\n\n" + format_settings(store.load())
    except ValueError as exc:
        return True, f"❌ Valor inválido: {exc}"

    return False, ""


def poll_telegram_settings(cfg: dict, once: bool = False) -> None:
    telegram = build_telegram(cfg)
    store = build_settings_store(cfg)
    console.print("[bold cyan]PumpXia Telegram Settings listener v9.0 iniciado.[/bold cyan] Ctrl+C para salir.")
    console.print("[green]Soporta /balance, /tp default, /sl default, objetivos dinámicos y valores copiables.[/green]")
    while True:
        updates = telegram.get_updates(timeout=2, allowed_updates=["message", "callback_query"])
        subscribers = {s.chat_id: s for s in telegram.load_subscribers()}
        changed = 0
        for upd in updates:
            msg = upd.get("message") or {}
            if msg:
                chat = msg.get("chat") or {}
                cid = chat.get("id")
                raw_text = str(msg.get("text", "") or "").strip()
                if cid is not None:
                    from alerts.telegram_alert import TelegramSubscriber
                    subscribers[str(cid)] = TelegramSubscriber(
                        chat_id=str(cid),
                        chat_type=str(chat.get("type", "private")),
                        username=str(chat.get("username", "") or ""),
                        first_name=str(chat.get("first_name", "") or ""),
                        last_name=str(chat.get("last_name", "") or ""),
                    )
                if cid is not None and raw_text:
                    # Telegram puede mandar varios comandos pegados en un solo mensaje.
                    # Los procesamos línea por línea para que /risk, /palanca, /tp, /tpc funcionen juntos.
                    lines = [line.strip() for line in raw_text.splitlines() if line.strip()]
                    any_handled = False
                    replies = []
                    for line in lines:
                        handled, reply = handle_text_command(line, store, cfg)
                        if handled:
                            any_handled = True
                            if line.lower() not in {"/start", "/settings", "settings", "config"}:
                                replies.append(reply.split("\n\n", 1)[0])
                            console.print(f"[cyan]Comando[/cyan] {line} | chat={cid} | OK")
                    if any_handled:
                        last_cmd = lines[-1].lower() if lines else ""
                        want_panel = last_cmd in {"/start", "/settings", "settings", "config"} or len(lines) > 1
                        if want_panel:
                            prefix = "" if not replies else "\n".join(replies) + "\n\n"
                            telegram.send_text(prefix + format_settings(store.load()), chat_id=str(cid), reply_markup={"inline_keyboard": settings_keyboard()})
                        elif replies:
                            telegram.send_text(replies[-1] + "\n\n" + format_settings(store.load()), chat_id=str(cid))
                        changed += 1

            cb = upd.get("callback_query") or {}
            if cb:
                data = str(cb.get("data", "") or "")
                cb_id = str(cb.get("id", "") or "")
                message = cb.get("message") or {}
                chat = message.get("chat") or {}
                from_user = cb.get("from") or {}
                # En algunos clientes/grupos Telegram no devuelve message.chat como esperamos.
                # Para botones inline usamos fallback al usuario que hizo click.
                cid = chat.get("id") or from_user.get("id")
                mid = message.get("message_id")
                console.print(f"[magenta]Callback[/magenta] data={data} | chat={cid} | from={from_user.get('id')} | msg={mid}")
                if data.startswith("pxtrade:"):
                    if cid is None:
                        telegram.answer_callback(cb_id, "No pude identificar chat")
                        console.print("[red]Callback pxtrade sin chat/from id[/red]")
                    else:
                        try:
                            _handle_trade_callback(cfg, telegram, data, cb_id, str(cid))
                        except Exception as exc:  # noqa: BLE001
                            console.print(f"[red]Error callback pxtrade:[/red] {exc}")
                            try:
                                telegram.answer_callback(cb_id, "Error procesando botón")
                                telegram.send_text(f"❌ Error procesando botón PumpXia:\n{exc}", chat_id=str(cid))
                            except Exception:
                                pass
                    changed += 1
                    continue

                if data.startswith("px:") and cid is not None:
                    action = data.split(":", 1)[1]
                    if action == "balance_real":
                        try:
                            client = BitunixPrivateClient.from_env(
                                base_url=(cfg.get("bitunix", {}) or {}).get("private_base_url", "https://fapi.bitunix.com"),
                                timeout=int((cfg.get("bitunix", {}) or {}).get("private_timeout", 10)),
                            )
                            snapshot = client.get_account_snapshot("USDT")
                            telegram.send_text(format_bitunix_balance_snapshot(snapshot), chat_id=str(cid))
                            telegram.answer_callback(cb_id, "Balance actualizado")
                        except Exception as exc:  # noqa: BLE001
                            telegram.send_text(f"❌ No pude consultar el balance real de Bitunix:\n{exc}", chat_id=str(cid))
                            telegram.answer_callback(cb_id, "Error consultando balance")
                        changed += 1
                        continue
                    before = store.load()
                    settings = store.apply_action(action)
                    settings = store.load()  # verificación real desde disco

                    # Primero editamos el panel. answerCallbackQuery es opcional y puede vencer en segundos;
                    # si falla no debe bloquear el guardado ni la actualización visual.
                    edited = False
                    if mid is not None:
                        edited = telegram.edit_text(
                            str(cid),
                            int(mid),
                            format_settings(settings),
                            reply_markup={"inline_keyboard": settings_keyboard()},
                        )
                    if not edited:
                        telegram.send_text(
                            format_settings(settings),
                            chat_id=str(cid),
                            reply_markup={"inline_keyboard": settings_keyboard()},
                        )
                    telegram.answer_callback(cb_id, "Settings actualizado")
                    console.print(
                        f"[cyan]Callback[/cyan] {action} | chat={cid} msg={mid} | "
                        f"lev {before.leverage}->{settings.leverage} | "
                        f"risk {before.risk_percent:g}->{settings.risk_percent:g} | "
                        f"mode {before.mode}->{settings.mode} | edit={'OK' if edited else 'NUEVO'}"
                    )
                    changed += 1
        if subscribers:
            telegram.save_subscribers(list(subscribers.values()))
        if changed:
            console.print(f"[green]Telegram settings procesados:[/green] {changed}")
        if once:
            return

def clear_telegram_updates(cfg: dict) -> None:
    telegram = build_telegram(cfg)
    n = telegram.clear_pending_updates()
    console.print(f"[bold green]Telegram updates viejos descartados:[/bold green] {n}")


def test_telegram(cfg: dict) -> None:
    telegram = build_telegram(cfg)
    msg = (
        "✅ <b>PumpXia conectado correctamente</b>\n\n"
        "Bitunix: modo lectura pública\n"
        "Telegram: OK\n"
        f"Modo: {cfg.get('app', {}).get('mode', 'ALERT_ONLY')}\n\n"
        "Este es un mensaje de prueba."
    )
    targets = telegram.get_all_chat_ids()
    if not targets:
        console.print("[bold red]Telegram sin destinatarios.[/bold red] Agregá TELEGRAM_CHAT_ID, TELEGRAM_CHAT_IDS o ejecutá --sync-telegram-users después de que los usuarios manden /start.")
        return
    if telegram.broadcast_text(msg, targets):
        console.print(f"[bold green]Telegram OK:[/bold green] mensaje de prueba enviado a {len(targets)} chat(s).")
    else:
        console.print("[bold red]Telegram no está habilitado.[/bold red] Revisá TELEGRAM_BOT_TOKEN en .env")


def sync_telegram_users(cfg: dict, reset_offset: bool = False) -> None:
    telegram = build_telegram(cfg)
    subscribers = telegram.sync_subscribers(reset_offset=reset_offset)
    console.print(f"[bold green]Telegram subscribers sincronizados:[/bold green] {len(subscribers)}")
    if not subscribers:
        console.print("[yellow]No apareció ningún usuario nuevo.[/yellow] Pedile al otro usuario que mande /start o cualquier mensaje al bot y ejecutá este comando otra vez.")
        return
    table = Table(title="PumpXia Telegram subscribers")
    table.add_column("#", justify="right")
    table.add_column("Chat ID")
    table.add_column("Tipo")
    table.add_column("Usuario")
    for i, sub in enumerate(subscribers, start=1):
        table.add_row(str(i), sub.chat_id, sub.chat_type, sub.label)
    console.print(table)


def list_telegram_users(cfg: dict) -> None:
    telegram = build_telegram(cfg)
    subscribers = telegram.load_subscribers()
    static_ids = telegram.static_chat_ids
    table = Table(title=f"PumpXia Telegram destinos: {len(telegram.get_all_chat_ids())}")
    table.add_column("Origen")
    table.add_column("Chat ID")
    table.add_column("Usuario")
    for cid in static_ids:
        table.add_row(".env", cid, "manual")
    for sub in subscribers:
        table.add_row("subscribers", sub.chat_id, sub.label)
    console.print(table)


def debug_symbol(cfg: dict, symbol: str) -> None:
    symbol = symbol.upper().strip()
    bcfg = cfg.get("bitunix", {})
    client = build_client(cfg)
    detector = PumpDetector(cfg)
    ticker_map = build_ticker_map(client, [symbol])
    candles = client.get_kline(symbol, interval="1m", limit=int(bcfg.get("kline_limit", 120)))
    depth = client.get_depth_stats(symbol, limit=str(bcfg.get("depth_limit", "15")))
    signal = detector.analyze(symbol, candles, ticker_map.get(symbol), depth)
    tech = TechnicalEngine().analyze(candles)

    table = Table(title=f"PumpXia debug {symbol}")
    table.add_column("Campo")
    table.add_column("Valor")

    ticker = ticker_map.get(symbol)
    table.add_row("Precio", f"{candles[-1].close:g}" if candles else "N/A")
    table.add_row("Vol 24h", f"{ticker.quote_vol_24h:,.0f} USDT" if ticker else "N/A")
    table.add_row("Spread", f"{depth.spread_percent:.4f}%")
    table.add_row("Depth", f"{depth.total_depth_usdt:,.0f} USDT")
    table.add_row("Dirección técnica", f"{tech.direction} {tech.confidence}/100")
    table.add_row("RSI 14", f"{tech.rsi_14:.2f}")
    table.add_row("MACD hist", f"{tech.macd_hist:.8f}")
    table.add_row("EMA 9/21/200", f"{tech.ema_9:g} / {tech.ema_21:g} / {tech.ema_200:g}")
    table.add_row("VWAP", f"{tech.vwap:g}")
    table.add_row("SMC", f"{tech.structure_label} | BOS BULL {tech.bos_bullish} | BOS BEAR {tech.bos_bearish} | CHoCH BULL {tech.choch_bullish} | CHoCH BEAR {tech.choch_bearish}")
    table.add_row("Razón técnica", tech.technical_reason[:240])

    if not signal:
        table.add_row("Resultado", "Sin pump según reglas actuales")
        console.print(table)
        console.print("[yellow]Tip:[/yellow] Bajá temporalmente min_change_5m/min_change_15m/min_change_1h para calibrar el radar.")
        return

    table.add_row("Severidad", signal.severity)
    table.add_row("Tipo", signal.signal_type)
    table.add_row("Short Score", f"{signal.short_score}/100")
    table.add_row("5m", f"{signal.changes.get('5m', 0):+.2f}%")
    table.add_row("15m", f"{signal.changes.get('15m', 0):+.2f}%")
    table.add_row("1h", f"{signal.changes.get('1h', 0):+.2f}%")
    table.add_row("24h", f"{signal.changes.get('24h', 0):+.2f}%")
    table.add_row("Vol Rel 5m", f"x{signal.volume_ratio_5m:.2f}")
    table.add_row("Vol Rel 15m", f"x{signal.volume_ratio_15m:.2f}")
    table.add_row("Pullback high", f"{signal.pullback_from_high_percent:.2f}%")
    table.add_row("Mecha sup", f"{signal.upper_wick_percent:.2f}%")
    table.add_row("Rojas post-high", str(signal.red_candles_after_pump))
    table.add_row("Actionable", "SI" if signal.is_actionable else "NO")
    if signal.blocked_reasons:
        table.add_row("Bloqueos", "\n".join(signal.blocked_reasons))
    if signal.reasons:
        table.add_row("Motivos", "\n".join(signal.reasons))
    console.print(table)



def show_audit_summary(cfg: dict) -> None:
    audit = ScanAudit(cfg.get("audit", {}).get("dir", "data/scan_audit"))
    summary = audit.read_summary()
    if not summary:
        console.print("[yellow]Todavía no hay last_scan_summary.json. Ejecutá python app.py --once.[/yellow]")
        return
    table = Table(title="PumpXia último ciclo")
    table.add_column("Campo")
    table.add_column("Valor")
    for k, v in summary.items():
        table.add_row(str(k), str(v))
    console.print(table)


def show_audit_tail(cfg: dict, n: int = 20) -> None:
    audit = ScanAudit(cfg.get("audit", {}).get("dir", "data/scan_audit"))
    rows = audit.tail(n)
    if not rows:
        console.print("[yellow]No hay audit CSV de hoy. Ejecutá python app.py --once.[/yellow]")
        return
    table = Table(title=f"PumpXia audit tail últimos {len(rows)}")
    for col in ["index", "symbol", "status", "last_price", "change_5m", "change_15m", "change_1h", "severity", "short_score", "signal_type", "error"]:
        table.add_column(col)
    for r in rows:
        table.add_row(*(str(r.get(col, ""))[:45] for col in ["index", "symbol", "status", "last_price", "change_5m", "change_15m", "change_1h", "severity", "short_score", "signal_type", "error"]))
    console.print(table)


def _bool_from_csv(v) -> bool:
    return str(v).strip().lower() in {"true", "1", "yes", "si", "sí", "y"}


def _audit_row_from_csv(row: dict) -> AuditRow:
    """Reconstruye AuditRow desde data/scan_audit/*.csv para reenvíos."""
    kwargs = {}
    for f in fields(AuditRow):
        raw = row.get(f.name, f.default)
        default = f.default
        try:
            if isinstance(default, bool):
                val = _bool_from_csv(raw)
            elif isinstance(default, int) and not isinstance(default, bool):
                val = int(float(raw or 0))
            elif isinstance(default, float):
                val = float(raw or 0.0)
            else:
                val = "" if raw is None else str(raw)
        except Exception:
            val = default
        kwargs[f.name] = val
    return AuditRow(**kwargs)


def _read_existing_alert_keys(cfg: dict) -> set[tuple[str, str, str]]:
    """Devuelve (cycle_id, symbol, direction) ya registrados en technical_trades_events.csv."""
    _state_path, events_csv = _track_file_paths(cfg)
    keys: set[tuple[str, str, str]] = set()
    p = Path(events_csv)
    if not p.exists():
        return keys
    try:
        with p.open("r", newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                if str(r.get("event", "")).upper() == "ALERT_SENT":
                    keys.add((str(r.get("cycle_id", "")), str(r.get("symbol", "")).upper(), str(r.get("direction", "")).upper()))
    except Exception:
        return keys
    return keys


def resend_confirmed_alerts(cfg: dict, date_arg: str | None = None, cycle_id: str | None = None, max_rows: int = 10, include_sent: bool = False) -> None:
    """Reenvía confirmadas desde el audit CSV, sin depender del horario HH:00.

    Uso pensado para recuperar señales que fueron detectadas pero fallaron en Telegram
    por formato/red. Por defecto usa el último ciclo del CSV del día y saltea las que
    ya figuran como ALERT_SENT en technical_trades_events.csv.
    """
    audit_dir = Path(cfg.get("audit", {}).get("dir", "data/scan_audit"))
    if date_arg:
        csv_path = audit_dir / f"{date_arg}_scan.csv"
    else:
        csv_path = audit_dir / f"{datetime.utcnow().strftime('%Y-%m-%d')}_scan.csv"
    if not csv_path.exists():
        console.print(f"[red]No existe audit CSV:[/red] {csv_path}")
        return
    with csv_path.open("r", newline="", encoding="utf-8") as f:
        raw_rows = list(csv.DictReader(f))
    if not raw_rows:
        console.print("[yellow]Audit CSV vacío.[/yellow]")
        return

    if not cycle_id or str(cycle_id).lower() in {"latest", "ultimo", "último"}:
        cycle_id = str(raw_rows[-1].get("cycle_id", ""))
    elif str(cycle_id).lower() in {"all", "todo", "todos"}:
        cycle_id = "ALL"

    candidates = []
    for r in raw_rows:
        if cycle_id != "ALL" and str(r.get("cycle_id", "")) != str(cycle_id):
            continue
        status = str(r.get("entry_status", "")).upper()
        confirmed = _bool_from_csv(r.get("entry_confirmed", "")) or status in {"LONG_CONFIRMED", "SHORT_CONFIRMED"}
        if confirmed:
            candidates.append(_audit_row_from_csv(r))

    if not candidates:
        console.print(f"[yellow]No hay confirmadas en {csv_path.name} ciclo={cycle_id}.[/yellow]")
        return

    existing = _read_existing_alert_keys(cfg)
    to_send = []
    for row in candidates:
        key = (str(row.cycle_id), str(row.symbol).upper(), str(row.direction).upper())
        if include_sent or key not in existing:
            to_send.append(row)
    to_send = sorted(to_send, key=_technical_rank_key, reverse=True)[:max(1, int(max_rows))]

    if not to_send:
        console.print(f"[green]Todas las confirmadas de ciclo={cycle_id} ya estaban registradas/enviadas.[/green]")
        return

    telegram = build_telegram(cfg)
    settings_store = TraderSettingsStore(cfg.get("alerts", {}).get("trader_settings_file", "data/trader_settings.json"))
    settings = settings_store.load()
    targets = telegram.get_all_chat_ids()
    if not targets:
        console.print("[red]No hay destinos Telegram.[/red]")
        return

    sent = 0
    for row in to_send:
        text = "♻️ Reenvío de señal confirmada\n\n" + _format_technical_alert(row, settings)
        try:
            telegram.broadcast_html(text, targets, reply_markup=_telegram_trade_keyboard(row))
            _register_alert_trade(row, settings, cfg)
            sent += 1
            console.print(f"[bold magenta]Reenvío OK[/bold magenta] {row.symbol} {row.direction} {row.entry_status} conf={row.confidence}")
        except Exception as exc:  # noqa: BLE001
            console.print(f"[red]Reenvío error {row.symbol}:[/red] {exc}")
    console.print(f"Reenvío finalizado: {sent}/{len(to_send)} enviadas desde {csv_path.name} ciclo={cycle_id}")

def test_bitunix_private(cfg: dict, symbol: str = "BTCUSDT") -> None:
    bcfg = cfg.get("bitunix", {}) or {}
    try:
        client = BitunixPrivateClient.from_env(
            base_url=bcfg.get("base_url", "https://fapi.bitunix.com"),
            timeout=int(bcfg.get("request_timeout_seconds", 10)),
        )
        payload = client.private_self_test(symbol=symbol, margin_coin="USDT")
        account = payload.get("account", {})
        lev = payload.get("leverage_margin_mode", {})
        console.print("[bold green]✅ Bitunix private OK[/bold green]")
        console.print(f"API key detectada: {client.api_key[:4]}***{client.api_key[-4:] if len(client.api_key) >= 4 else ''}")
        console.print(f"Símbolo test: {payload.get('symbol')}")
        console.print(f"Cuenta: {account}")
        console.print(f"Leverage/Margin: {lev}")
        console.print("[yellow]Este test NO abrió órdenes. Sólo validó firma, permisos y endpoint privado.[/yellow]")
    except Exception as exc:  # noqa: BLE001
        msg = str(exc)
        console.print("[bold red]❌ Bitunix private FAIL[/bold red]")
        console.print(msg)
        if "Faltan BITUNIX" in msg:
            console.print("Revisá .env: BITUNIX_API_KEY y BITUNIX_API_SECRET")
        elif "IP" in msg.upper():
            console.print("Puede ser IP whitelist: autorizá tu IP actual en Bitunix o quitá whitelist para test.")
        elif "signature" in msg.lower() or "sign" in msg.lower():
            console.print("Puede ser firma/API Secret incorrecto. Regenerá key/secret si hace falta.")
        raise SystemExit(1)

def main() -> None:
    parser = argparse.ArgumentParser(description="PumpXia v9.0 - SMC audited engine + rankings")
    parser.add_argument("--config", default="config.yaml", help="Ruta a config.yaml")
    parser.add_argument("--once", action="store_true", help="Ejecuta un solo ciclo")
    parser.add_argument("--symbols", action="store_true", help="Lista símbolos detectados")
    parser.add_argument("--test-telegram", action="store_true", help="Envía mensaje de prueba a todos los destinos de Telegram")
    parser.add_argument("--test-bitunix-private", action="store_true", help="Valida API privada Bitunix sin abrir órdenes")
    parser.add_argument("--test-bitunix-symbol", default="BTCUSDT", help="Símbolo para test privado Bitunix")
    parser.add_argument("--sync-telegram-users", action="store_true", help="Guarda usuarios/chats que mandaron /start al bot")
    parser.add_argument("--reset-telegram-offset", action="store_true", help="Relee updates disponibles de Telegram al sincronizar")
    parser.add_argument("--list-telegram-users", action="store_true", help="Lista destinos Telegram guardados")
    parser.add_argument("--debug-symbol", help="Diagnóstico detallado de un símbolo, ej: MEGAUSDT")
    parser.add_argument("--telegram-settings", action="store_true", help="Envía panel de settings con botones a Telegram")
    parser.add_argument("--show-settings", action="store_true", help="Muestra settings locales de trading")
    parser.add_argument("--poll-telegram", action="store_true", help="Escucha /settings y botones de Telegram")
    parser.add_argument("--clear-telegram-updates", action="store_true", help="Descarta callbacks/mensajes viejos antes de iniciar el listener")
    parser.add_argument("--poll-once", action="store_true", help="Procesa una sola tanda de updates de Telegram")
    parser.add_argument("--audit-summary", action="store_true", help="Muestra resumen del último ciclo escaneado")
    parser.add_argument("--audit-tail", type=int, default=0, help="Muestra las últimas N filas del audit CSV de hoy")
    parser.add_argument("--daily-trade-report", nargs="?", const="auto", default=None, help="Procesa/reporta balance diario de señales. Uso: --daily-trade-report o --daily-trade-report 2026-06-15")
    parser.add_argument("--resend-confirmed", action="store_true", help="Reenvía confirmadas desde data/scan_audit sin esperar HH:00")
    parser.add_argument("--resend-date", default=None, help="Fecha audit a reenviar, ej: 2026-06-17. Default: hoy UTC")
    parser.add_argument("--resend-cycle", default="latest", help="Ciclo a reenviar: latest o ALL o cycle_id exacto")
    parser.add_argument("--resend-max", type=int, default=10, help="Máximo de confirmadas a reenviar")
    parser.add_argument("--resend-include-sent", action="store_true", help="Incluye señales ya registradas como ALERT_SENT")
    parser.add_argument("--ranking-once", action="store_true", help="Ejecuta sólo el radar de rankings/agotar/reversión")
    args = parser.parse_args()

    cfg = load_config(args.config)
    if args.symbols:
        show_symbols(cfg)
        return
    if args.test_bitunix_private:
        test_bitunix_private(cfg, symbol=args.test_bitunix_symbol)
        return
    if args.test_telegram:
        test_telegram(cfg)
        return
    if args.sync_telegram_users:
        sync_telegram_users(cfg, reset_offset=args.reset_telegram_offset)
        return
    if args.list_telegram_users:
        list_telegram_users(cfg)
        return
    if args.debug_symbol:
        debug_symbol(cfg, args.debug_symbol)
        return
    if args.telegram_settings:
        show_telegram_settings(cfg)
        return
    if args.show_settings:
        show_local_settings(cfg)
        return
    if args.clear_telegram_updates:
        clear_telegram_updates(cfg)
        return
    if args.poll_telegram:
        poll_telegram_settings(cfg, once=False)
        return
    if args.poll_once:
        poll_telegram_settings(cfg, once=True)
        return
    if args.audit_summary:
        show_audit_summary(cfg)
        return
    if args.audit_tail:
        show_audit_tail(cfg, args.audit_tail)
        return
    if args.daily_trade_report:
        telegram = build_telegram(cfg)
        day = None if args.daily_trade_report == "auto" else args.daily_trade_report
        n = _daily_finalize_trades(cfg, telegram, force_date_arg=day)
        console.print(f"Balance diario procesado: {n} señales")
        return
    if args.resend_confirmed:
        resend_confirmed_alerts(cfg, date_arg=args.resend_date, cycle_id=args.resend_cycle, max_rows=args.resend_max, include_sent=args.resend_include_sent)
        return
    if args.ranking_once:
        run_extreme_ranking_scan(cfg, trigger="manual")
        return
    if args.once:
        scan_once(cfg)
        run_extreme_ranking_scan(cfg, trigger="full_once")
        return

    app_cfg = cfg.get("app", {})
    scan_on_startup = bool(app_cfg.get("scan_on_startup", True))
    scheduler_poll = int((cfg.get("ranking_context", {}) or {}).get("scheduler_poll_seconds", 5))
    last_full_key = ""
    last_rank_key = ""
    console.print("[bold cyan]PumpXia v9.0 iniciado.[/bold cyan] Scanner completo HH:00 + Extreme Ranking HH:00/20/40 ARG. Ctrl+C para salir.")
    try:
        if scan_on_startup:
            console.print("[cyan]Scan inicial forzado activo.[/cyan] Ejecutando scanner completo y ranking ahora.\n")
            try:
                _daily_finalize_trades(cfg, build_telegram(cfg))
            except Exception as exc:  # noqa: BLE001
                console.print(f"[red]Daily trade report error:[/red] {exc}")
            scan_once(cfg)
            run_extreme_ranking_scan(cfg, trigger="startup_full")
            now = _arg_now()
            last_full_key = now.strftime("%Y%m%d%H")
            hour_key, minute_slot = _ranking_slot(now)
            last_rank_key = f"{hour_key}:{minute_slot:02d}"
        while True:
            now = _arg_now()
            hour_key = now.strftime("%Y%m%d%H")
            rank_hour, rank_minute = _ranking_slot(now)
            rank_key = f"{rank_hour}:{rank_minute:02d}"
            # HH:00: scanner completo; al finalizar ejecuta ranking del mismo slot.
            if now.minute <= 2 and hour_key != last_full_key:
                try:
                    _daily_finalize_trades(cfg, build_telegram(cfg))
                except Exception as exc:  # noqa: BLE001
                    console.print(f"[red]Daily trade report error:[/red] {exc}")
                scan_once(cfg)
                run_extreme_ranking_scan(cfg, trigger="hourly_full")
                last_full_key = hour_key
                last_rank_key = f"{hour_key}:00"
                continue
            # HH:20 y HH:40: sólo ranking liviano. Tolerancia de 2 minutos.
            if rank_minute in {20, 40} and now.minute - rank_minute <= 2 and rank_key != last_rank_key:
                run_extreme_ranking_scan(cfg, trigger=f"scheduled_{rank_minute:02d}")
                last_rank_key = rank_key
                continue
            time.sleep(max(2, scheduler_poll))
    except KeyboardInterrupt:
        console.print("\n[bold yellow]PumpXia detenido por usuario.[/bold yellow]")
        return


if __name__ == "__main__":
    main()
