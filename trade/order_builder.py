from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List


def as_float(v: Any, default: float = 0.0) -> float:
    try:
        if v is None or str(v).lower() == "nan":
            return default
        return float(v)
    except Exception:
        return default


def clean_symbol(symbol: str) -> str:
    return str(symbol or "").upper().replace(".P", "").strip()


def fmt_decimal(value: float, precision: int = 8) -> str:
    if value <= 0:
        return "0"
    s = f"{value:.{precision}f}".rstrip("0").rstrip(".")
    return s or "0"


def floor_to_precision(value: float, precision: int) -> float:
    if precision < 0:
        return value
    factor = 10 ** precision
    return math.floor(value * factor) / factor


@dataclass
class BuiltOrder:
    symbol: str
    direction: str
    entry: float
    qty: float
    qty_str: str
    side: str
    trade_side: str
    payload: Dict[str, Any]
    tps: List[float]
    sl: float
    notional_usdt: float
    margin_usdt: float
    leverage: int
    client_id: str


def build_order_from_signal(row: Dict[str, Any], settings: Any, cfg: Dict[str, Any]) -> BuiltOrder:
    acfg = cfg.get("autotrade", {}) or {}
    symbol = clean_symbol(row.get("symbol", ""))
    direction = str(row.get("direction") or "").upper()
    if direction not in {"LONG", "SHORT"}:
        status = str(row.get("entry_status") or "").upper()
        direction = "LONG" if status.startswith("LONG") else "SHORT" if status.startswith("SHORT") else ""
    if direction not in {"LONG", "SHORT"}:
        raise RuntimeError(f"Dirección inválida para ejecutar: {row.get('direction')} / {row.get('entry_status')}")
    entry = as_float(row.get("last_price") or row.get("entry"), 0.0)
    if entry <= 0:
        raise RuntimeError("Entry/last_price inválido")
    leverage = int(settings.leverage)
    margin = float(settings.position_margin_usdt)
    notional = float(settings.notional_usdt)
    if notional <= 0:
        raise RuntimeError("Notional inválido. Revisá /risk y /balance")
    raw_qty = notional / entry
    qty_precision = int(acfg.get("default_qty_precision", 3))
    qty = floor_to_precision(raw_qty, qty_precision)
    if qty <= 0:
        raise RuntimeError("Qty calculada <= 0. Revisá precisión/capital")
    # v6.2: los objetivos provienen del mercado si están en la fila.
    tps = []
    for key in ("obj1", "obj2", "obj3"):
        try:
            value = float(row.get(key, 0.0) or 0.0)
        except Exception:
            value = 0.0
        if value > 0:
            tps.append(value)
    targets = settings.targets_for_long(entry) if direction == "LONG" else settings.targets_for_short(entry)
    if not tps:
        if bool(getattr(settings, "uses_dynamic_objectives", False)):
            raise RuntimeError("No hay OBJ estructural calculado para esta señal. Operación bloqueada en modo DEFAULT.")
        tps = [float(x) for x in targets.get("tps", []) if float(x or 0) > 0]
    try:
        sl = float(row.get("objective_sl", 0.0) or 0.0)
    except Exception:
        sl = 0.0
    if sl <= 0:
        sl = float(targets.get("sl", 0.0))
    side = "BUY" if direction == "LONG" else "SELL"
    client_id = f"{str(acfg.get('client_id_prefix', 'PumpXia'))}_{symbol}_{int(datetime.now(timezone.utc).timestamp())}"
    payload: Dict[str, Any] = {
        "symbol": symbol,
        "qty": fmt_decimal(qty, qty_precision),
        "side": side,
        "tradeSide": "OPEN",
        "orderType": str(acfg.get("order_type", "MARKET")).upper(),
        "clientId": client_id,
    }
    # TP/SL embebido conservador: TP3 como take profit final + SL. Parciales se trackean en PumpXia.
    if bool(acfg.get("use_embedded_tpsl", True)):
        final_tp = next((x for x in reversed(tps) if x > 0), 0.0)
        if final_tp > 0:
            payload.update({
                "tpPrice": fmt_decimal(final_tp, 10),
                "tpStopType": str(acfg.get("tpsl_stop_type", "MARK_PRICE")).upper(),
                "tpOrderType": str(acfg.get("tpsl_order_type", "MARKET")).upper(),
            })
        if sl > 0:
            payload.update({
                "slPrice": fmt_decimal(sl, 10),
                "slStopType": str(acfg.get("tpsl_stop_type", "MARK_PRICE")).upper(),
                "slOrderType": str(acfg.get("tpsl_order_type", "MARKET")).upper(),
            })
    return BuiltOrder(
        symbol=symbol,
        direction=direction,
        entry=entry,
        qty=qty,
        qty_str=payload["qty"],
        side=side,
        trade_side="OPEN",
        payload=payload,
        tps=tps,
        sl=sl,
        notional_usdt=notional,
        margin_usdt=margin,
        leverage=leverage,
        client_id=client_id,
    )
