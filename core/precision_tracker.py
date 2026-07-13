from __future__ import annotations

"""PumpXia v10 · Precision Tracker.

Resuelve los puntos 9 y 10 de la auditoría SMC:

9.  Secuencia TP/SL real: en vez de comparar el high/low agregado de la ventana
    de revisión (que genera AMBIGUOUS_TP_SL_DAY), se camina vela por vela en 1m
    y se registra el ORDEN de los toques. La ambigüedad queda reducida al caso
    extremo de TP y SL dentro de la MISMA vela 1m, y ahí se aplica una política
    explícita y auditable (por defecto: peor caso = SL primero).

10. PnL neto ponderado: parciales por TP según tp_close_percents, break even,
    trailing, fees taker y slippage. Devuelve % neto y múltiplo R.

Además calcula MFE/MAE (máxima excursión a favor / en contra) en % y en R,
que es la métrica que permite recalibrar objetivos y stops con evidencia.

Todo es puro (sin I/O): recibe dicts/candles y devuelve dicts. La integración
vive en app.py.
"""

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from core.models import Candle

# Política ante TP y SL dentro de la misma vela 1m.
POLICY_WORST_CASE = "WORST_CASE"        # SL primero (conservador, recomendado)
POLICY_BEST_CASE = "BEST_CASE"          # TP primero (optimista, solo para cotas)
POLICY_CANDLE_COLOR = "CANDLE_COLOR"    # heurística por color de vela


def _f(v: Any, default: float = 0.0) -> float:
    try:
        if v is None:
            return default
        return float(v)
    except Exception:
        return default


def _candle_ms(c: Candle) -> int:
    t = int(getattr(c, "time", 0) or 0)
    # Normaliza segundos → milisegundos si hace falta.
    return t * 1000 if 0 < t < 10_000_000_000 else t


@dataclass
class TouchEvent:
    event: str          # "TP1" | "TP2" | "TP3" | "SL"
    price: float        # nivel tocado
    candle_ms: int
    intra_candle_ambiguous: bool = False
    resolution: str = ""  # política aplicada si hubo ambigüedad intra-vela

    def to_dict(self) -> Dict[str, Any]:
        return {
            "event": self.event,
            "price": self.price,
            "candle_ms": self.candle_ms,
            "intra_candle_ambiguous": self.intra_candle_ambiguous,
            "resolution": self.resolution,
        }


def _touched(direction: str, c: Candle, level: float, kind: str) -> bool:
    if level <= 0:
        return False
    if kind == "SL":
        return c.high >= level if direction == "SHORT" else c.low <= level
    return c.low <= level if direction == "SHORT" else c.high >= level


def walk_touch_sequence(
    direction: str,
    candles: List[Candle],
    tps: Dict[str, float],
    sl: float,
    already_hit: Optional[Dict[str, bool]] = None,
    policy: str = POLICY_WORST_CASE,
) -> List[TouchEvent]:
    """Camina las velas en orden cronológico y devuelve los toques NUEVOS en orden.

    - ``tps``: {"tp1": precio, "tp2": precio, "tp3": precio} (0 = inexistente).
    - ``already_hit``: niveles ya tocados en evaluaciones previas (se saltean).
    - Si TP y SL se tocan en la MISMA vela, se aplica ``policy`` y el evento
      queda marcado ``intra_candle_ambiguous=True`` para auditoría.
    """
    direction = str(direction or "").upper()
    hit = dict(already_hit or {})
    hit.setdefault("sl", False)
    for k in ("tp1", "tp2", "tp3"):
        hit.setdefault(k, False)

    out: List[TouchEvent] = []
    for c in sorted(candles, key=_candle_ms):
        ms = _candle_ms(c)
        tp_touches = [
            k for k in ("tp1", "tp2", "tp3")
            if not hit[k] and _touched(direction, c, _f(tps.get(k)), "TP")
        ]
        sl_touch = (not hit["sl"]) and _touched(direction, c, sl, "SL")

        if tp_touches and sl_touch:
            # Ambigüedad real intra-vela: aplicar política explícita.
            if policy == POLICY_BEST_CASE:
                first_tp = True
            elif policy == POLICY_CANDLE_COLOR:
                # Heurística: vela a favor de la dirección → asumimos TP primero.
                bullish = c.close >= c.open
                first_tp = bullish if direction == "LONG" else not bullish
            else:
                first_tp = False  # WORST_CASE: SL primero.
            if first_tp:
                for k in tp_touches:
                    hit[k] = True
                    out.append(TouchEvent(k.upper(), _f(tps.get(k)), ms, True, policy))
                hit["sl"] = True
                out.append(TouchEvent("SL", sl, ms, True, policy))
            else:
                hit["sl"] = True
                out.append(TouchEvent("SL", sl, ms, True, policy))
                for k in tp_touches:
                    hit[k] = True
                    out.append(TouchEvent(k.upper(), _f(tps.get(k)), ms, True, policy))
        elif sl_touch:
            hit["sl"] = True
            out.append(TouchEvent("SL", sl, ms))
        elif tp_touches:
            # Varias TP en la misma vela: orden natural TP1→TP2→TP3.
            for k in ("tp1", "tp2", "tp3"):
                if k in tp_touches:
                    hit[k] = True
                    out.append(TouchEvent(k.upper(), _f(tps.get(k)), ms))
    return out


def compute_excursions(direction: str, entry: float, candles: List[Candle]) -> Dict[str, float]:
    """MFE/MAE de la ventana de velas dada, en % sobre la entrada.

    MFE = máxima excursión a favor; MAE = máxima excursión en contra.
    Ambas se devuelven como valores POSITIVOS (magnitudes).
    """
    if entry <= 0 or not candles:
        return {"mfe_pct": 0.0, "mae_pct": 0.0, "mfe_price": 0.0, "mae_price": 0.0}
    direction = str(direction or "").upper()
    high = max(float(c.high) for c in candles)
    low = min(float(c.low) for c in candles)
    if direction == "LONG":
        mfe_pct = max(0.0, (high - entry) / entry * 100.0)
        mae_pct = max(0.0, (entry - low) / entry * 100.0)
        return {"mfe_pct": mfe_pct, "mae_pct": mae_pct, "mfe_price": high, "mae_price": low}
    mfe_pct = max(0.0, (entry - low) / entry * 100.0)
    mae_pct = max(0.0, (high - entry) / entry * 100.0)
    return {"mfe_pct": mfe_pct, "mae_pct": mae_pct, "mfe_price": low, "mae_price": high}


def update_trade_excursions(trade: dict, new_candles: List[Candle]) -> dict:
    """Actualiza in-place los máximos históricos de MFE/MAE del trade.

    Guarda en el trade: mfe_pct, mae_pct, mfe_price, mae_price, mfe_r, mae_r.
    R se define contra la distancia entrada→SL inicial.
    """
    entry = _f(trade.get("entry"))
    direction = str(trade.get("direction", "")).upper()
    if entry <= 0 or not new_candles:
        return trade
    exc = compute_excursions(direction, entry, new_candles)
    prev_mfe = _f(trade.get("mfe_pct"))
    prev_mae = _f(trade.get("mae_pct"))
    if exc["mfe_pct"] > prev_mfe:
        trade["mfe_pct"] = round(exc["mfe_pct"], 4)
        trade["mfe_price"] = exc["mfe_price"]
    if exc["mae_pct"] > prev_mae:
        trade["mae_pct"] = round(exc["mae_pct"], 4)
        trade["mae_price"] = exc["mae_price"]
    sl = _f(trade.get("sl"))
    risk_pct = abs(entry - sl) / entry * 100.0 if sl > 0 else 0.0
    if risk_pct > 0:
        trade["mfe_r"] = round(_f(trade.get("mfe_pct")) / risk_pct, 3)
        trade["mae_r"] = round(_f(trade.get("mae_pct")) / risk_pct, 3)
    return trade


def append_touch_sequence(trade: dict, touches: List[TouchEvent]) -> dict:
    """Registra la secuencia de toques en el trade (acumulativa y auditable)."""
    if not touches:
        return trade
    seq = list(trade.get("touch_sequence") or [])
    for t in touches:
        seq.append(t.to_dict())
    trade["touch_sequence"] = seq
    if not trade.get("first_touch_event"):
        trade["first_touch_event"] = touches[0].event
        trade["first_touch_utc_ms"] = touches[0].candle_ms
        trade["first_touch_ambiguous"] = touches[0].intra_candle_ambiguous
    return trade


def resolve_daily_outcome(trade: dict) -> Dict[str, str]:
    """Resultado diario usando la secuencia registrada, sin ambigüedad de ventana.

    Devuelve {"final": ..., "note": ...}. Estados posibles:
    - CLOSED_TPn            → tocó TP sin SL.
    - CLOSED_SL             → SL primero (trade muerto antes de cualquier TP).
    - CLOSED_TPn_THEN_SL    → tomó parciales y luego barrió el stop.
    - AMBIGUOUS_TP_SL_DAY   → solo si no hay secuencia registrada (legacy) o el
                              primer toque fue intra-vela ambiguo.
    - EXPIRED_NO_HIT        → nada tocado.
    """
    highest_tp = str(trade.get("highest_tp_hit", "") or "")
    sl_hit = bool(trade.get("sl_hit", False))
    first = str(trade.get("first_touch_event", "") or "")
    first_ambiguous = bool(trade.get("first_touch_ambiguous", False))

    if not highest_tp and not sl_hit:
        return {"final": "EXPIRED_NO_HIT", "note": "No tocó TP ni SL antes del cierre ARG."}
    if highest_tp and not sl_hit:
        return {"final": f"CLOSED_{highest_tp}", "note": f"Tocó {highest_tp} sin barrer el stop."}
    if sl_hit and not highest_tp:
        return {"final": "CLOSED_SL", "note": "Tocó SL sin alcanzar ningún objetivo."}

    # Tocó ambos: la secuencia decide.
    if not first:
        return {
            "final": "AMBIGUOUS_TP_SL_DAY",
            "note": "Tocó TP y SL pero no hay secuencia registrada (trade previo a v10).",
        }
    if first == "SL":
        note = "SL primero según secuencia 1m; los TP posteriores no cuentan."
        if first_ambiguous:
            note += " (TP y SL en la misma vela 1m: política peor caso)"
        return {"final": "CLOSED_SL", "note": note}
    note = f"Secuencia 1m: {first} primero, SL después. Resultado parcial según gestión."
    if first_ambiguous:
        note += " (primer toque intra-vela ambiguo)"
    return {"final": f"CLOSED_{highest_tp}_THEN_SL", "note": note}


def estimate_net_pnl(
    trade: dict,
    taker_fee_pct: float = 0.06,
    slippage_pct: float = 0.03,
) -> Dict[str, float]:
    """PnL neto estimado ponderando parciales, BE/trailing, fees y slippage.

    Modelo (auditoría punto 10):
    - Cada TP tocado cierra el % de posición definido en settings.tp_close_percents
      (acumulativos: [25, 50, 100] = 25% en TP1, 25% más en TP2, 50% final en TP3).
    - Si después de tomar parciales se barre el stop, el remanente cierra en el
      stop activo (BE/trailing si estaba armado, SL inicial si no).
    - Fees taker en entrada y en cada cierre; slippage aplicado en contra.
    - Devuelve pnl_pct (sobre nocional, sin apalancar), pnl_r y closed_fraction.
    """
    entry = _f(trade.get("entry"))
    sl = _f(trade.get("sl"))
    direction = str(trade.get("direction", "")).upper()
    if entry <= 0 or direction not in {"LONG", "SHORT"}:
        return {"pnl_pct": 0.0, "pnl_r": 0.0, "closed_fraction": 0.0}

    settings = trade.get("settings") or {}
    close_percents = list(settings.get("tp_close_percents") or [25.0, 50.0, 100.0])
    while len(close_percents) < 3:
        close_percents.append(100.0)

    tp_hits = trade.get("tp_hits") or {}
    structure = trade.get("structure") or {}
    sign = 1.0 if direction == "LONG" else -1.0

    def leg_pnl_pct(exit_price: float) -> float:
        if exit_price <= 0:
            return 0.0
        slip = slippage_pct / 100.0
        adj_exit = exit_price * (1 - slip) if direction == "LONG" else exit_price * (1 + slip)
        gross = sign * (adj_exit - entry) / entry * 100.0
        return gross - 2 * taker_fee_pct  # fee de entrada + fee de salida por pierna.

    legs: list[tuple[float, float]] = []  # (fracción, pnl_pct de la pierna)
    closed = 0.0
    for idx, key in enumerate(("tp1", "tp2", "tp3")):
        if not tp_hits.get(key):
            continue
        target_cum = min(100.0, _f(close_percents[idx], 100.0))
        frac = max(0.0, target_cum - closed) / 100.0
        if frac <= 0:
            continue
        legs.append((frac, leg_pnl_pct(_f(trade.get(key)))))
        closed += frac * 100.0

    remainder = max(0.0, 1.0 - closed / 100.0)
    exit_reason = "OPEN"
    if remainder > 0:
        stop_mode = str(structure.get("stop_mode", "INITIAL"))
        be_hit = bool(structure.get("be_hit"))
        trail_hit = bool(structure.get("trail_hit"))
        sl_hit = bool(trade.get("sl_hit"))
        if stop_mode == "BREAK_EVEN_ACTIVE" and be_hit:
            legs.append((remainder, leg_pnl_pct(_f(structure.get("be_price")))))
            closed = 100.0
            exit_reason = "BE"
        elif stop_mode == "TRAIL_LAST_SWING" and trail_hit:
            legs.append((remainder, leg_pnl_pct(_f(structure.get("active_sl")))))
            closed = 100.0
            exit_reason = "TRAIL"
        elif sl_hit:
            # v10: si la secuencia dice SL PRIMERO, ningún TP posterior cuenta.
            first = str(trade.get("first_touch_event", "") or "")
            if first == "SL":
                legs = [(1.0, leg_pnl_pct(sl))]
                closed = 100.0
            else:
                legs.append((remainder, leg_pnl_pct(sl)))
                closed = 100.0
            exit_reason = "SL"

    if not legs:
        return {"pnl_pct": 0.0, "pnl_r": 0.0, "closed_fraction": 0.0}

    pnl_pct = sum(frac * p for frac, p in legs)
    risk_pct = abs(entry - sl) / entry * 100.0 if sl > 0 else 0.0
    pnl_r = pnl_pct / risk_pct if risk_pct > 0 else 0.0
    return {
        "pnl_pct": round(pnl_pct, 4),
        "pnl_r": round(pnl_r, 3),
        "closed_fraction": round(closed / 100.0 if closed <= 100 else 1.0, 3),
        "exit_reason_hint": exit_reason,
    }
