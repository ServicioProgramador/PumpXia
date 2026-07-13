from __future__ import annotations

"""PumpXia Backtest · Runner principal.

Une todo: descarga histórico (con caché), reconstruye las señales de PumpXia
vela por vela SIN LOOKAHEAD reutilizando build_audit_row del propio proyecto,
simula cada trade con el walk-forward + precision_tracker, y reporta métricas.

La señal se reconstruye llamando a la MISMA función que usa el radar en vivo
(build_audit_row), garantizando que el backtest evalúa exactamente la lógica
de producción, no una reimplementación que podría divergir.

Uso:
    python -m backtest.runner --symbols BTCUSDT ETHUSDT SOLUSDT --interval 1m
    python -m backtest.runner --symbols BTCUSDT --interval 1m --risk 1.0 --account 8000
    python -m backtest.runner --preset majors --sizing RISK_BASED
    python -m backtest.runner --compare-sizing     # RISK_BASED vs MARGIN_BASED
"""

import argparse
import csv
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

from core.models import Candle
from backtest.history_downloader import HistoryDownloader
from backtest.walk_forward import BacktestConfig, WalkForwardBacktester, SimTrade
from backtest.metrics import compute_report, format_report

PRESETS = {
    "majors": ["BTCUSDT", "ETHUSDT", "SOLUSDT"],
    "sample": ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT",
               "DOGEUSDT", "ADAUSDT", "AVAXUSDT", "LINKUSDT", "1000PEPEUSDT",
               "WIFUSDT", "SUIUSDT", "NEARUSDT", "APTUSDT", "ARBUSDT"],
    # Mugres / small-caps: donde viven los pumps violentos que PumpXia caza.
    # Lista semilla de símbolos de baja capitalización históricamente volátiles.
    # Se puede ampliar con --discover-mugres que las trae dinámicas de Bitunix.
    "mugres": ["1000PEPEUSDT", "WIFUSDT", "POPCATUSDT", "MEWUSDT", "1000BONKUSDT",
               "1000FLOKIUSDT", "BRETTUSDT", "MOODENGUSDT", "PNUTUSDT", "GOATUSDT",
               "ACTUSDT", "NEIROUSDT", "TURBOUSDT", "MEMEUSDT", "DEGENUSDT",
               "PONKEUSDT", "CHILLGUYUSDT", "SLERFUSDT", "MYROUSDT", "1000RATSUSDT"],
}


def load_cfg() -> dict:
    for p in ("config.yaml", "config.yml"):
        if Path(p).exists():
            return yaml.safe_load(open(p, encoding="utf-8")) or {}
    return {}


def apply_backtest_overrides(cfg: dict, relax_execution_gates: bool = True) -> dict:
    """Ajusta gates que dependen de datos de ejecución en vivo (ausentes en backtest).

    En vivo, PumpXia valida spread, profundidad de order book y volumen 24h del
    ticker. En backtest histórico NO tenemos order book ni ticker, así que esos
    gates SIEMPRE fallarían (quote_volume_24h=0, etc.) y matarían toda señal —
    dando el falso '0 señales'. Estos gates son de EJECUTABILIDAD, no de calidad
    de la señal SMC. Al relajarlos, el backtest evalúa lo que debe evaluar: si la
    LÓGICA de señal tiene edge. Los gates de calidad SMC (alineación, quality,
    setup, estructura) quedan intactos.

    Lo que se relaja (y por qué es correcto en backtest):
    - quote_volume_24h mínimo → 0 (no hay ticker 24h histórico por vela)
    - depth/spread → ya neutralizados vía DepthStats sintético
    El volumen relativo 5m/15m (volume_ratio) SÍ se mantiene: se calcula desde
    las velas y es parte legítima de la señal.
    """
    import copy
    cfg = copy.deepcopy(cfg)
    if not relax_execution_gates:
        return cfg
    acfg = cfg.setdefault("alerts", {})
    acfg["technical_min_quote_volume_24h"] = 0
    acfg["technical_min_depth_usdt"] = 0
    acfg["technical_max_spread_percent"] = 100.0
    return cfg


def make_signal_fn(cfg: dict, diagnostic: Optional[Dict[str, Any]] = None):
    """Crea la función que reconstruye la señal PumpXia para una ventana de velas.

    Si ``diagnostic`` es un dict, acumula un embudo: cuántas ventanas llegaron a
    cada etapa (dirección, casi-confirmada, bloqueos). Sirve para entender por
    qué el sistema no dispara sin cambiar la lógica.
    """
    import app
    from core.models import DepthStats

    def signal_fn(window: List[Candle], symbol: str) -> Optional[Dict[str, Any]]:
        if len(window) < 120:
            return None
        depth = DepthStats(spread_percent=0.0, total_depth_usdt=10**9)
        row = app.build_audit_row(
            cycle_id="bt", idx=0, total=1, symbol=symbol,
            candles=window, ticker=None, depth=depth, signal=None, cfg=cfg,
        )
        direction = str(getattr(row, "direction", "") or "").upper()
        entry_status = str(getattr(row, "entry_status", "") or "").upper()
        confirmed = entry_status in {"LONG_CONFIRMED", "SHORT_CONFIRMED"}

        if diagnostic is not None:
            diagnostic["total"] = diagnostic.get("total", 0) + 1
            if direction in {"LONG", "SHORT"}:
                diagnostic[f"dir_{direction}"] = diagnostic.get(f"dir_{direction}", 0) + 1
            diagnostic[f"status_{entry_status}"] = diagnostic.get(f"status_{entry_status}", 0) + 1
            if not confirmed:
                bl = str(getattr(row, "entry_blockers", "") or "")
                for part in bl.split("·"):
                    key = part.strip()
                    # Normalizar el bloqueo a su categoría (sin números).
                    cat = key.split(" ")[0][:24] if key else ""
                    if cat:
                        dk = f"block_{cat}"
                        diagnostic[dk] = diagnostic.get(dk, 0) + 1

        if not confirmed or direction not in {"LONG", "SHORT"}:
            return None

        tp1 = float(getattr(row, "obj1", 0) or 0)
        tp2 = float(getattr(row, "obj2", 0) or 0)
        tp3 = float(getattr(row, "obj3", 0) or 0)
        sl = float(getattr(row, "objective_sl", 0) or 0)
        entry = float(getattr(row, "last_price", 0) or window[-1].close)
        if sl <= 0:
            sl = entry * (1.02 if direction == "SHORT" else 0.98)
        if tp1 <= 0:
            return None

        return {
            "confirmed": True, "direction": direction, "entry": entry,
            "tp1": tp1, "tp2": tp2, "tp3": tp3, "sl": sl,
            "tp_close_percents": [25.0, 50.0, 100.0],
            "grade": str(getattr(row, "entry_grade", "") or ""),
            "entry_score": float(getattr(row, "entry_score", 0) or 0),
            "smc_setup": str(getattr(row, "smc_setup", "") or ""),
        }

    return signal_fn


def _print_funnel(diag: Dict[str, Any]) -> None:
    """Imprime el embudo: por qué las señales no confirman."""
    total = diag.get("total", 0)
    if not total:
        return
    print("\n" + "=" * 60)
    print("DIAGNÓSTICO · EMBUDO DE SEÑALES")
    print("=" * 60)
    print(f"Ventanas evaluadas: {total}")
    print(f"  con dirección LONG:  {diag.get('dir_LONG', 0)}")
    print(f"  con dirección SHORT: {diag.get('dir_SHORT', 0)}")
    print("\nEstados de entrada (top):")
    statuses = sorted(
        [(k[7:], v) for k, v in diag.items() if k.startswith("status_")],
        key=lambda x: -x[1],
    )
    for st, n in statuses[:10]:
        print(f"  {n:6d}  {st}")
    print("\nBloqueos más frecuentes (qué frena la confirmación):")
    blocks = sorted(
        [(k[6:], v) for k, v in diag.items() if k.startswith("block_")],
        key=lambda x: -x[1],
    )
    for cat, n in blocks[:12]:
        print(f"  {n:6d}  {cat}")
    print("=" * 60)
    confirmed = diag.get("status_LONG_CONFIRMED", 0) + diag.get("status_SHORT_CONFIRMED", 0)
    print(f"CONFIRMADAS: {confirmed} de {total} ventanas "
          f"({confirmed/total*100:.2f}%)")
    if confirmed == 0:
        print("\n→ 0 confirmadas. Mirá los bloqueos de arriba: si domina 'volumen'")
        print("  o 'SMC alineación/calidad', los gates son muy estrictos para 1m.")
        print("  Probá --interval 5m (más estructura por vela) o pedime que")
        print("  ajustemos los umbrales del perfil balanced con estos números.")
    print("=" * 60)


def run(
    symbols: List[str],
    interval: str,
    bt_cfg: BacktestConfig,
    max_requests: int,
    use_cache: bool,
    out_dir: Path,
    limit: int = 0,
    diag_mode: bool = False,
    no_relax: bool = False,
) -> None:
    cfg = load_cfg()
    cfg = apply_backtest_overrides(cfg, relax_execution_gates=not no_relax)
    diagnostic: Dict[str, Any] = {} if diag_mode else None
    signal_fn = make_signal_fn(cfg, diagnostic=diagnostic)
    dl = HistoryDownloader()
    bt = WalkForwardBacktester(bt_cfg, signal_fn)

    # Callback de progreso: imprime una barra simple por símbolo.
    import time as _time
    _state = {"t0": _time.time(), "last": ""}
    def _progress(sym: str, frac: float, ntrades: int) -> None:
        pct = int(frac * 100)
        elapsed = _time.time() - _state["t0"]
        eta = (elapsed / frac - elapsed) if frac > 0.02 else 0
        bar = "█" * (pct // 5) + "·" * (20 - pct // 5)
        line = f"\r    [{bar}] {pct:3d}% · {ntrades} señales · {elapsed:.0f}s transcurridos · ETA {eta:.0f}s   "
        print(line, end="", flush=True)
        if frac >= 1.0:
            print()  # newline al terminar
    bt.progress_cb = _progress

    all_trades: List[SimTrade] = []
    per_symbol: Dict[str, int] = {}
    for sym in symbols:
        candles = dl.download(sym, interval, max_requests=max_requests, use_cache=use_cache)
        if not candles:
            print(f"  ⚠️  {sym}: sin datos, salteado")
            continue
        if limit and len(candles) > limit:
            candles = candles[-limit:]  # solo las últimas N velas (más recientes)
        span_days = (candles[-1].time - candles[0].time) / (1000 * 60 * 60 * 24)
        print(f"  {sym}: {len(candles)} velas ({span_days:.0f}d) → simulando ...", flush=True)
        _state["t0"] = _time.time()
        trades = bt.run_symbol(sym, candles)
        per_symbol[sym] = len(trades)
        all_trades.extend(trades)
        print(f"    {len(trades)} señales confirmadas")

    if not all_trades:
        print("\nNo se generaron trades. Revisá que los gates de confirmación no sean")
        print("demasiado estrictos, o probá otra temporalidad/símbolos.")
        if diagnostic:
            _print_funnel(diagnostic)
        return

    if diagnostic:
        _print_funnel(diagnostic)

    rep = compute_report(all_trades, bt_cfg.account_usd)
    desc = (f"Símbolos: {len(symbols)} · Interval: {interval} · "
            f"Sizing: {bt_cfg.sizing_model} · Riesgo: {bt_cfg.risk_pct}% · "
            f"Cuenta: ${bt_cfg.account_usd:,.0f}")
    print("\n" + format_report(rep, desc))

    out_dir.mkdir(parents=True, exist_ok=True)
    trades_csv = out_dir / f"trades_{interval}_{bt_cfg.sizing_model}.csv"
    with trades_csv.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(all_trades[0].to_dict().keys()))
        w.writeheader()
        for t in all_trades:
            w.writerow(t.to_dict())
    print(f"\nTrades detallados: {trades_csv}")
    print("Símbolos:", ", ".join(f"{k}={v}" for k, v in per_symbol.items()))


def compare_exits(symbols, interval, args, step, limit, out_dir: Path) -> None:
    """Corre todas las reglas de salida sobre los MISMOS trades y las rankea.

    Eficiencia: las señales (lo caro) se detectan una vez capturando el índice
    de entrada; después cada exit_mode solo re-resuelve el trade (lo barato).
    """
    from backtest.walk_forward import WalkForwardBacktester, SimTrade, _position_sizing
    cfg = load_cfg()
    cfg = apply_backtest_overrides(cfg, relax_execution_gates=not args.no_relax)
    signal_fn = make_signal_fn(cfg)
    dl = HistoryDownloader()

    modes = ["STATIC", "BE_AFTER_TP1", "BE_AT_1PCT", "TRAIL_ATR", "BE_PLUS_TRAIL"]
    print(f"\n{'#'*70}\n# COMPARADOR DE GESTIÓN DE SALIDA\n{'#'*70}")
    print(f"Símbolos: {', '.join(symbols)} · Interval: {interval}")
    print(f"Reglas a comparar: {', '.join(modes)}\n")

    # 1) Detectar entradas una sola vez por símbolo (guardar candles + idx).
    symbol_data = {}
    base_cfg = BacktestConfig(
        account_usd=args.account, risk_pct=args.risk, sizing_model=args.sizing,
        leverage=args.leverage, max_hold_candles=args.max_hold, warmup_step=step,
        exit_mode="STATIC",
    )
    detector = WalkForwardBacktester(base_cfg, signal_fn)
    for sym in symbols:
        candles = dl.download(sym, interval, max_requests=args.max_requests, use_cache=not args.no_cache)
        if not candles:
            continue
        if limit and len(candles) > limit:
            candles = candles[-limit:]
        print(f"  detectando señales en {sym} ...", flush=True)
        trades = detector.run_symbol(sym, candles)
        symbol_data[sym] = (candles, trades)
        print(f"    {len(trades)} señales")

    # 2) Para cada modo, re-resolver cada trade y medir.
    results = {}
    for mode in modes:
        mode_cfg = BacktestConfig(
            account_usd=args.account, risk_pct=args.risk, sizing_model=args.sizing,
            leverage=args.leverage, max_hold_candles=args.max_hold, warmup_step=step,
            exit_mode=mode,
        )
        bt = WalkForwardBacktester(mode_cfg, signal_fn)
        all_trades = []
        for sym, (candles, base_trades) in symbol_data.items():
            for bt_trade in base_trades:
                # Reconstruir el trade en el índice de entrada y re-resolver.
                t = SimTrade(
                    symbol=bt_trade.symbol, direction=bt_trade.direction,
                    entry_idx=bt_trade.entry_idx, entry_ms=bt_trade.entry_ms,
                    entry=bt_trade.entry, tps=dict(bt_trade.tps), sl=bt_trade.sl,
                    tp_close_percents=list(bt_trade.tp_close_percents),
                    grade=bt_trade.grade, entry_score=bt_trade.entry_score,
                    smc_setup=bt_trade.smc_setup,
                    risk_usd=bt_trade.risk_usd, notional_usd=bt_trade.notional_usd,
                )
                bt._resolve_trade(t, candles)
                all_trades.append(t)
        rep = compute_report(all_trades, args.account)
        results[mode] = rep

    # 3) Ranking por expectancy.
    print(f"\n{'='*70}\nRANKING DE ESTRATEGIAS DE SALIDA (por expectancy)\n{'='*70}")
    print(f"{'Modo':<16}{'Exp.R':>9}{'WinRate':>9}{'PF':>7}{'Cuenta $':>12}{'MaxDD%':>9}{'PeorRacha':>10}")
    print("-" * 72)
    ranking = sorted(results.items(), key=lambda kv: -kv[1].expectancy_r)
    for mode, rep in ranking:
        pf = rep.profit_factor if rep.profit_factor != float("inf") else 99.9
        print(f"{mode:<16}{rep.expectancy_r:>+9.3f}{rep.win_rate:>8.1f}%{pf:>7.2f}"
              f"${rep.final_equity_usd:>10,.0f}{rep.max_drawdown_pct:>8.1f}%{rep.max_consecutive_losses:>10}")
    print("=" * 72)
    best_mode, best_rep = ranking[0]
    print(f"\n🏆 MEJOR: {best_mode} · expectancy {best_rep.expectancy_r:+.3f}R · "
          f"cuenta final ${best_rep.final_equity_usd:,.0f}")
    print(f"\n{best_rep.verdict}")
    print("\nNota: sigue siendo 10 días de un solo régimen de mercado. El ranking")
    print("indica la DIRECCIÓN de mejora, no un resultado definitivo. Validar con")
    print("más histórico antes de conclusiones firmes.")


def compare_partials(symbols, interval, args, step, limit, out_dir: Path) -> None:
    """Prueba distintos repartos de cierre parcial sobre los mismos trades.

    El backtest v1.6 mostró win rate 48% pero expectancy negativa: los
    ganadores cerraban poco (25% en TP1) y los perdedores perdían completo.
    Este comparador busca el reparto que mejor captura cada ganador.
    """
    from backtest.walk_forward import WalkForwardBacktester, SimTrade
    cfg = load_cfg()
    cfg = apply_backtest_overrides(cfg, relax_execution_gates=not args.no_relax)
    signal_fn = make_signal_fn(cfg)
    dl = HistoryDownloader()

    repartos = {
        "[25,50,100] actual":   (25.0, 50.0, 100.0),
        "[40,70,100] balance":  (40.0, 70.0, 100.0),
        "[50,80,100] agresivo": (50.0, 80.0, 100.0),
        "[60,100] toma rápido": (60.0, 100.0, 100.0),
        "[100] todo en TP1":    (100.0, 100.0, 100.0),
    }
    print(f"\n{'#'*70}\n# COMPARADOR DE REPARTO DE CIERRE PARCIAL\n{'#'*70}")
    print(f"Salida fija: {args.exit_mode} · Símbolos: {', '.join(symbols)}\n")

    # Detectar señales una vez.
    symbol_data = {}
    base_cfg = BacktestConfig(
        account_usd=args.account, risk_pct=args.risk, sizing_model=args.sizing,
        leverage=args.leverage, max_hold_candles=args.max_hold, warmup_step=step,
        exit_mode=args.exit_mode,
    )
    detector = WalkForwardBacktester(base_cfg, signal_fn)
    for sym in symbols:
        candles = dl.download(sym, interval, max_requests=args.max_requests, use_cache=not args.no_cache)
        if not candles:
            continue
        if limit and len(candles) > limit:
            candles = candles[-limit:]
        print(f"  detectando señales en {sym} ...", flush=True)
        trades = detector.run_symbol(sym, candles)
        symbol_data[sym] = (candles, trades)
        print(f"    {len(trades)} señales")

    results = {}
    for nombre, reparto in repartos.items():
        mode_cfg = BacktestConfig(
            account_usd=args.account, risk_pct=args.risk, sizing_model=args.sizing,
            leverage=args.leverage, max_hold_candles=args.max_hold, warmup_step=step,
            exit_mode=args.exit_mode, tp_close_percents=reparto,
        )
        bt = WalkForwardBacktester(mode_cfg, signal_fn)
        all_trades = []
        for sym, (candles, base_trades) in symbol_data.items():
            for bt_trade in base_trades:
                t = SimTrade(
                    symbol=bt_trade.symbol, direction=bt_trade.direction,
                    entry_idx=bt_trade.entry_idx, entry_ms=bt_trade.entry_ms,
                    entry=bt_trade.entry, tps=dict(bt_trade.tps), sl=bt_trade.sl,
                    tp_close_percents=list(reparto),
                    grade=bt_trade.grade, entry_score=bt_trade.entry_score,
                    smc_setup=bt_trade.smc_setup, regime=bt_trade.regime,
                    risk_usd=bt_trade.risk_usd, notional_usd=bt_trade.notional_usd,
                )
                bt._resolve_trade(t, candles)
                all_trades.append(t)
        results[nombre] = compute_report(all_trades, args.account)

    print(f"\n{'='*72}\nRANKING DE REPARTOS (salida {args.exit_mode})\n{'='*72}")
    print(f"{'Reparto':<24}{'Exp.R':>9}{'WinRate':>9}{'PF':>7}{'Cuenta $':>12}{'MaxDD%':>9}")
    print("-" * 72)
    for nombre, rep in sorted(results.items(), key=lambda kv: -kv[1].expectancy_r):
        pf = rep.profit_factor if rep.profit_factor != float("inf") else 99.9
        print(f"{nombre:<24}{rep.expectancy_r:>+9.3f}{rep.win_rate:>8.1f}%{pf:>7.2f}"
              f"${rep.final_equity_usd:>10,.0f}{rep.max_drawdown_pct:>8.1f}%")
    print("=" * 72)
    best = max(results.items(), key=lambda kv: kv[1].expectancy_r)
    print(f"\n🏆 MEJOR REPARTO: {best[0]} · expectancy {best[1].expectancy_r:+.3f}R")
    print(f"\n{best[1].verdict}")


def compare_scalp(symbols, interval, args, step, limit, out_dir: Path) -> None:
    """Barre distintos targets de scalp (R) para encontrar el óptimo.

    Hipótesis: el 47% de los perdedores llegó a +0.5R antes de revertir. Salir
    rápido a un R fijo puede convertir esas reversiones en positivos. El trade-off:
    ganadores más chicos. El backtest dice si la expectancy NETA queda positiva.
    """
    from backtest.walk_forward import WalkForwardBacktester, SimTrade
    cfg = load_cfg()
    cfg = apply_backtest_overrides(cfg, relax_execution_gates=not args.no_relax)
    signal_fn = make_signal_fn(cfg)
    dl = HistoryDownloader()
    slippage = 0.15 if args.mugre_slippage else 0.03

    targets = [0.3, 0.5, 0.75, 1.0, 1.5]
    print(f"\n{'#'*70}\n# COMPARADOR DE SCALP (salida a R fijo + BE agresivo)\n{'#'*70}")
    print(f"Símbolos: {len(symbols)} · Interval: {interval} · Slippage: {slippage}%")
    print(f"BE se activa a {0.3}R de MFE. Targets probados: {targets}\n")

    # Detectar señales una vez.
    symbol_data = {}
    base_cfg = BacktestConfig(
        account_usd=args.account, risk_pct=args.risk, sizing_model=args.sizing,
        leverage=args.leverage, max_hold_candles=args.max_hold, warmup_step=step,
        exit_mode="STATIC", slippage_pct=slippage,
    )
    detector = WalkForwardBacktester(base_cfg, signal_fn)
    for sym in symbols:
        candles = dl.download(sym, interval, max_requests=args.max_requests, use_cache=not args.no_cache)
        if not candles:
            continue
        if limit and len(candles) > limit:
            candles = candles[-limit:]
        print(f"  detectando señales en {sym} ...", flush=True)
        trades = detector.run_symbol(sym, candles)
        symbol_data[sym] = (candles, trades)
        print(f"    {len(trades)} señales")

    results = {}
    for tgt in targets:
        mode_cfg = BacktestConfig(
            account_usd=args.account, risk_pct=args.risk, sizing_model=args.sizing,
            leverage=args.leverage, max_hold_candles=args.max_hold, warmup_step=step,
            exit_mode="SCALP_R", scalp_target_r=tgt, scalp_be_at_r=0.3, slippage_pct=slippage,
        )
        bt = WalkForwardBacktester(mode_cfg, signal_fn)
        all_trades = []
        for sym, (candles, base_trades) in symbol_data.items():
            for bt_trade in base_trades:
                t = SimTrade(
                    symbol=bt_trade.symbol, direction=bt_trade.direction,
                    entry_idx=bt_trade.entry_idx, entry_ms=bt_trade.entry_ms,
                    entry=bt_trade.entry, tps=dict(bt_trade.tps), sl=bt_trade.sl,
                    tp_close_percents=[100.0, 100.0, 100.0],
                    grade=bt_trade.grade, entry_score=bt_trade.entry_score,
                    smc_setup=bt_trade.smc_setup, regime=bt_trade.regime,
                    risk_usd=bt_trade.risk_usd, notional_usd=bt_trade.notional_usd,
                )
                bt._resolve_trade(t, candles)
                all_trades.append(t)
        results[f"{tgt}R"] = compute_report(all_trades, args.account)

    print(f"\n{'='*72}\nRANKING DE TARGETS DE SCALP\n{'='*72}")
    print(f"{'Target':<10}{'Exp.R':>9}{'WinRate':>9}{'PF':>7}{'Cuenta $':>12}{'MaxDD%':>9}")
    print("-" * 72)
    for nombre, rep in sorted(results.items(), key=lambda kv: -kv[1].expectancy_r):
        pf = rep.profit_factor if rep.profit_factor != float("inf") else 99.9
        print(f"{nombre:<10}{rep.expectancy_r:>+9.3f}{rep.win_rate:>8.1f}%{pf:>7.2f}"
              f"${rep.final_equity_usd:>10,.0f}{rep.max_drawdown_pct:>8.1f}%")
    print("=" * 72)
    best = max(results.items(), key=lambda kv: kv[1].expectancy_r)
    print(f"\n🏆 MEJOR TARGET: {best[0]} · expectancy {best[1].expectancy_r:+.3f}R")
    print(f"\n{best[1].verdict}")
    print("\nRecordá: si el mejor da POSITIVO por poco, el slippage real puede")
    print("comérselo. Buscamos margen amplio, no un +0.02R frágil.")


def main() -> int:
    p = argparse.ArgumentParser(description="PumpXia Backtester")
    p.add_argument("--symbols", nargs="+", help="Símbolos (o usar --preset)")
    p.add_argument("--preset", choices=list(PRESETS), help="Lista predefinida")
    p.add_argument("--interval", default="1m")
    p.add_argument("--account", type=float, default=8000.0)
    p.add_argument("--risk", type=float, default=1.0, help="%% de cuenta por trade")
    p.add_argument("--leverage", type=int, default=10)
    p.add_argument("--sizing", choices=["RISK_BASED", "MARGIN_BASED"], default="RISK_BASED")
    p.add_argument("--max-requests", type=int, default=300)
    p.add_argument("--no-cache", action="store_true")
    p.add_argument("--max-hold", type=int, default=240, help="velas máx por trade")
    p.add_argument("--step", type=int, default=3,
                   help="evaluar cada N velas (1=todas/lento, 5=rápido). Default 3.")
    p.add_argument("--limit", type=int, default=0,
                   help="usar solo las últimas N velas (0=todas). Ej: 10000 para prueba rápida.")
    p.add_argument("--fast", action="store_true",
                   help="atajo: step=5 y limit=15000 para una primera corrida veloz.")
    p.add_argument("--diag", action="store_true",
                   help="modo diagnóstico: muestra el embudo de por qué no confirma.")
    p.add_argument("--no-relax", action="store_true",
                   help="NO relajar gates de ejecución (spread/depth/vol24h). Solo para debug.")
    p.add_argument("--exit-mode", default="STATIC",
                   choices=["STATIC", "BE_AFTER_TP1", "BE_AT_1PCT", "TRAIL_ATR", "BE_PLUS_TRAIL"],
                   help="regla de gestión de salida (SL móvil).")
    p.add_argument("--compare-exits", action="store_true",
                   help="corre TODAS las reglas de salida y las rankea por expectancy.")
    p.add_argument("--compare-partials", action="store_true",
                   help="corre distintos repartos de cierre parcial y los rankea.")
    p.add_argument("--compare-scalp", action="store_true",
                   help="barre targets de scalp (0.3-1.5R) con BE agresivo y los rankea.")
    p.add_argument("--mugre-slippage", action="store_true",
                   help="usa slippage realista de mugres (0.15%%) en vez de 0.03%%. Úsalo con --preset mugres.")
    p.add_argument("--out", default="data/backtest_results")
    p.add_argument("--compare-sizing", action="store_true",
                   help="Corre RISK_BASED y MARGIN_BASED para comparar drawdown")
    args = p.parse_args()

    symbols = args.symbols or (PRESETS[args.preset] if args.preset else PRESETS["majors"])
    out_dir = Path(args.out)

    step = args.step
    limit = args.limit
    if args.fast:
        step = 5
        limit = 15000

    if args.compare_sizing:
        for model in ("RISK_BASED", "MARGIN_BASED"):
            print(f"\n{'#'*70}\n# MODELO DE SIZING: {model}\n{'#'*70}")
            bt_cfg = BacktestConfig(
                account_usd=args.account, risk_pct=args.risk, sizing_model=model,
                leverage=args.leverage, max_hold_candles=args.max_hold, warmup_step=step,
            )
            run(symbols, args.interval, bt_cfg, args.max_requests, not args.no_cache, out_dir, limit, args.diag, args.no_relax)
        return 0

    if args.compare_exits:
        compare_exits(symbols, args.interval, args, step, limit, out_dir)
        return 0

    if args.compare_partials:
        compare_partials(symbols, args.interval, args, step, limit, out_dir)
        return 0

    if args.compare_scalp:
        compare_scalp(symbols, args.interval, args, step, limit, out_dir)
        return 0

    slippage = 0.15 if args.mugre_slippage else 0.03
    if args.mugre_slippage:
        print("\n⚠️  Slippage de mugres activado (0.15%/pierna). Aún así, en símbolos")
        print("   muy ilíquidos el slippage REAL puede ser peor. Leé con cautela.\n")
    bt_cfg = BacktestConfig(
        account_usd=args.account, risk_pct=args.risk, sizing_model=args.sizing,
        leverage=args.leverage, max_hold_candles=args.max_hold, warmup_step=step,
        exit_mode=args.exit_mode, slippage_pct=slippage,
    )
    run(symbols, args.interval, bt_cfg, args.max_requests, not args.no_cache, out_dir, limit, args.diag, args.no_relax)
    return 0


if __name__ == "__main__":
    sys.exit(main())
