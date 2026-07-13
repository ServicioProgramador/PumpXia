from __future__ import annotations

import csv
import json
from copy import deepcopy
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

from exchange.bitunix_private import BitunixPrivateClient
from trade.autotrade_state import AutotradeStateStore
from trade.order_builder import build_order_from_signal
from trade.risk_guard import validate_manual_trade
from alerts.trader_settings import TraderSettings, TraderSettingsStore


class AutotradeEngine:
    def __init__(self, cfg: Dict[str, Any]):
        self.cfg = cfg
        acfg = cfg.get("autotrade", {}) or {}
        self.state_store = AutotradeStateStore(acfg.get("state_file", "data/autotrade_state.json"))
        self.settings_store = TraderSettingsStore(cfg.get("alerts", {}).get("trader_settings_file", "data/trader_settings.json"))
        self.orders_file = Path(acfg.get("orders_file", "data/autotrade_orders.csv"))
        self.orders_file.parent.mkdir(parents=True, exist_ok=True)

    def _settings_with_profile(self, settings: TraderSettings, profile: Optional[str]) -> TraderSettings:
        if not profile:
            return settings
        acfg = self.cfg.get("autotrade", {}) or {}
        profiles = acfg.get("manual_profiles", {}) or {}
        p = profiles.get(str(profile).lower()) or profiles.get(str(profile)) or {}
        if not p:
            return settings
        raw = asdict(settings)
        if str(profile).lower() == "default":
            # La fila ya trae la palanca sugerida por volatilidad/liquidez.
            raw["leverage"] = int(max(2, min(10, float(p.get("leverage", 0) or 0)))) if p.get("leverage") else int(raw.get("leverage", 5))
        elif "leverage" in p:
            raw["leverage"] = int(p["leverage"])
        if "risk_percent" in p:
            raw["risk_percent"] = float(p["risk_percent"])
        if "tp_close_percents" in p:
            raw["tp_close_percents"] = list(p["tp_close_percents"])
        if "sl_price_percent" in p:
            raw["sl_roi_percent"] = float(p["sl_price_percent"])
        elif "sl_roi_percent" in p:
            raw["sl_roi_percent"] = float(p["sl_roi_percent"])
        return TraderSettings(**raw)

    def execute_from_row(self, row: Dict[str, Any], source: str = "STREAMLIT_MANUAL", dry_run: bool = False, profile: Optional[str] = None) -> Dict[str, Any]:
        settings = self._settings_with_profile(self.settings_store.load(), profile)
        if str(profile or "").lower() == "default":
            try:
                auto_lev = int(float(row.get("objective_auto_leverage", 0) or 0))
                if auto_lev > 0:
                    raw = asdict(settings)
                    raw["leverage"] = max(2, min(10, auto_lev))
                    settings = TraderSettings(**raw)
            except Exception:
                pass

        state = self.state_store.load()
        ok, reason = validate_manual_trade(row, settings, self.cfg, state)
        if not ok:
            self._log_order(row, None, source, "BLOCKED", reason, {}, profile=profile)
            raise RuntimeError(reason)

        acfg = self.cfg.get("autotrade", {}) or {}
        is_paper = dry_run or str(acfg.get("execution_backend", "BITUNIX")).upper() == "PAPER"
        account_snapshot = None
        client = None

        if not is_paper:
            bcfg = self.cfg.get("bitunix", {}) or {}
            client = BitunixPrivateClient.from_env(
                base_url=bcfg.get("base_url", "https://fapi.bitunix.com"),
                timeout=int(bcfg.get("request_timeout_seconds", 10)),
            )
            margin_coin = str(acfg.get("margin_coin", "USDT"))
            # v7.0: el saldo real se consulta exactamente al confirmar la orden.
            account_snapshot = client.get_account_snapshot(margin_coin)
            if account_snapshot.available <= 0:
                raise RuntimeError(f"Balance disponible insuficiente en Bitunix: {account_snapshot.available:g} {margin_coin}")

            reserve = float(acfg.get("live_balance_reserve_usdt", 0.0) or 0.0)
            risk_base = max(0.0, account_snapshot.available - reserve)
            if risk_base <= 0:
                raise RuntimeError(
                    f"Balance operable insuficiente: disponible {account_snapshot.available:g} - reserva {reserve:g} {margin_coin}"
                )
            raw = asdict(settings)
            raw["account_balance_usdt"] = risk_base
            settings = TraderSettings(**raw)

        built = build_order_from_signal(row, settings, self.cfg)

        # v7.3: una orden LIVE/PAPER nunca puede continuar sin SL válido.
        try:
            entry = float(getattr(built, "entry", 0.0) or 0.0)
            sl = float(getattr(built, "sl", 0.0) or 0.0)
            direction = str(row.get("direction", "")).upper()
            sl_side_ok = (direction == "LONG" and 0 < sl < entry) or (direction == "SHORT" and sl > entry)
        except Exception:
            sl_side_ok = False
        if not sl_side_ok:
            reason = f"SL inválido para {direction}: entry={entry:g} sl={sl:g}. Operación bloqueada."
            self._log_order(row, built, source, "BLOCKED", reason, {}, profile=profile, account_snapshot=account_snapshot)
            raise RuntimeError(reason)

        if is_paper:
            result = {"paper": True, "payload": built.payload, "clientId": built.client_id, "profile": profile}
            self._log_order(row, built, source, "PAPER", "paper/dry-run", result, profile=profile)
            return {"ok": True, "status": "PAPER", "built": built, "result": result, "profile": profile}

        if built.margin_usdt <= 0 or built.margin_usdt > account_snapshot.available:
            raise RuntimeError(
                f"Margen calculado inválido: {built.margin_usdt:.4f} USDT con disponible {account_snapshot.available:.4f} USDT"
            )

        preflight = {
            "account": {
                "marginCoin": account_snapshot.margin_coin,
                "available": account_snapshot.available,
                "frozen": account_snapshot.frozen,
                "margin": account_snapshot.margin,
                "unrealizedPNL": account_snapshot.unrealized_pnl,
                "equityEstimate": account_snapshot.equity_estimate,
                "riskBase": settings.account_balance_usdt,
                "riskPercent": settings.risk_percent,
                "riskMargin": built.margin_usdt,
            }
        }
        if bool(acfg.get("set_leverage_before_order", True)):
            preflight["change_leverage"] = client.change_leverage(built.symbol, built.leverage, str(acfg.get("margin_coin", "USDT")))
            preflight["leverage_margin_mode"] = client.get_leverage_margin_mode(built.symbol, str(acfg.get("margin_coin", "USDT")))
        result = client.place_order(built.payload)
        wrapped = {"order": result, "preflight": preflight, "profile": profile, "payload": built.payload}
        self._log_order(row, built, source, "SENT", "OK", wrapped, profile=profile, account_snapshot=account_snapshot)
        return {
            "ok": True,
            "status": "SENT",
            "built": built,
            "result": wrapped,
            "profile": profile,
            "account": preflight["account"],
        }

    def _log_order(self, row: Dict[str, Any], built: Any, source: str, status: str, note: str, result: Dict[str, Any], profile: Optional[str] = None, account_snapshot: Any = None) -> None:
        payload = {
            "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "source": source,
            "profile": str(profile or ""),
            "status": status,
            "note": note,
            "symbol": str(row.get("symbol", "")),
            "direction": str(row.get("direction", "")),
            "entry_status": str(row.get("entry_status", "")),
            "confidence": str(row.get("confidence", "")),
            "entry_score": str(row.get("entry_score", "")),
            "entry": str(row.get("last_price", "")),
            "qty": getattr(built, "qty_str", "") if built else "",
            "leverage": str(getattr(built, "leverage", "")) if built else "",
            "margin_usdt": str(getattr(built, "margin_usdt", "")) if built else "",
            "notional_usdt": str(getattr(built, "notional_usdt", "")) if built else "",
            "tp1": str(getattr(built, "tps", [""])[0]) if built and getattr(built, "tps", []) else "",
            "tp2": str(getattr(built, "tps", ["", ""])[1]) if built and len(getattr(built, "tps", [])) > 1 else "",
            "tp3": str(getattr(built, "tps", ["", "", ""])[2]) if built and len(getattr(built, "tps", [])) > 2 else "",
            "sl": str(getattr(built, "sl", "")) if built else "",
            "client_id": getattr(built, "client_id", "") if built else "",
            "balance_source": "BITUNIX_LIVE_CONFIRM" if account_snapshot is not None else "SETTINGS/PAPER",
            "balance_available_before": str(getattr(account_snapshot, "available", "")) if account_snapshot is not None else "",
            "balance_frozen_before": str(getattr(account_snapshot, "frozen", "")) if account_snapshot is not None else "",
            "balance_margin_before": str(getattr(account_snapshot, "margin", "")) if account_snapshot is not None else "",
            "unrealized_pnl_before": str(getattr(account_snapshot, "unrealized_pnl", "")) if account_snapshot is not None else "",
            "risk_amount_usdt": str(getattr(built, "margin_usdt", "")) if built else "",
            "bitunix_response": json.dumps(result, ensure_ascii=False)[:2000],
        }
        fieldnames = list(payload.keys())
        exists = self.orders_file.exists() and self.orders_file.stat().st_size > 0
        if exists:
            try:
                with self.orders_file.open("r", newline="", encoding="utf-8") as f:
                    reader = csv.DictReader(f)
                    old_fields = list(reader.fieldnames or [])
                    old_rows = list(reader)
                if old_fields != fieldnames:
                    merged_fields = old_fields + [name for name in fieldnames if name not in old_fields]
                    tmp = self.orders_file.with_suffix(self.orders_file.suffix + ".tmp")
                    with tmp.open("w", newline="", encoding="utf-8") as f:
                        writer = csv.DictWriter(f, fieldnames=merged_fields)
                        writer.writeheader()
                        for old_row in old_rows:
                            writer.writerow({name: old_row.get(name, "") for name in merged_fields})
                    tmp.replace(self.orders_file)
                    fieldnames = merged_fields
            except Exception:
                # Si el histórico está dañado, no bloqueamos una orden ya enviada;
                # generamos un archivo de recuperación separado.
                self.orders_file = self.orders_file.with_name(self.orders_file.stem + "_v7_recovery.csv")
                exists = self.orders_file.exists() and self.orders_file.stat().st_size > 0
        with self.orders_file.open("a", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=fieldnames)
            if not exists:
                w.writeheader()
            w.writerow({name: payload.get(name, "") for name in fieldnames})
