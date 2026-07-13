from __future__ import annotations

import csv
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Tuple

from trade.autotrade_state import AutotradeState


def _today_arg_prefix() -> str:
    # Suficiente para log local; el bot principal maneja horario ARG para señales.
    return datetime.now().strftime("%Y-%m-%d")


def count_today_orders(path: str | Path) -> int:
    p = Path(path)
    if not p.exists():
        return 0
    try:
        with p.open("r", newline="", encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
        prefix = _today_arg_prefix()
        return sum(1 for r in rows if str(r.get("created_at", "")).startswith(prefix) and str(r.get("status", "")).upper() in {"SENT", "PAPER"})
    except Exception:
        return 0


def validate_manual_trade(row: Dict[str, Any], settings: Any, cfg: Dict[str, Any], state: AutotradeState) -> Tuple[bool, str]:
    acfg = cfg.get("autotrade", {}) or {}
    if not bool(acfg.get("enabled", False)):
        return False, "autotrade.enabled=false"
    if not bool(acfg.get("allow_streamlit_manual", True)):
        return False, "allow_streamlit_manual=false"
    status = str(row.get("entry_status", "")).upper().strip().replace(" ", "_")
    allowed_status = set(str(x).upper() for x in acfg.get("allowed_entry_status", ["LONG_CONFIRMED", "SHORT_CONFIRMED"]))
    if status not in allowed_status:
        return False, f"estado no ejecutable: {status or 'N/D'}"
    if bool(acfg.get("require_conectarbot", True)) and not state.bot_connected:
        return False, "falta /conectarbot"
    if bool(acfg.get("require_liveguard", True)) and not state.liveguard_enabled:
        return False, "falta /liveguard on"
    if str(settings.mode).upper() != "LIVE_GUARDED":
        return False, "modo debe ser LIVE_GUARDED"
    max_lev = int(acfg.get("max_leverage_allowed", 10))
    if int(settings.leverage) > max_lev:
        return False, f"palanca {settings.leverage}x supera máximo {max_lev}x"
    max_risk = float(acfg.get("max_risk_percent_allowed", 2.0))
    if float(settings.risk_percent) > max_risk:
        return False, f"riesgo {settings.risk_percent:g}% supera máximo {max_risk:g}%"
    orders_file = acfg.get("orders_file", "data/autotrade_orders.csv")
    max_day = int(acfg.get("max_trades_per_day", 3))
    if count_today_orders(orders_file) >= max_day:
        return False, f"máximo diario alcanzado ({max_day})"
    return True, "OK"
