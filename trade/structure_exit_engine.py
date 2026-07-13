from __future__ import annotations

from dataclasses import dataclass, asdict
from typing import Any, Dict, List, Optional


def _f(v: Any, default: float = 0.0) -> float:
    try:
        return float(v)
    except Exception:
        return default


@dataclass
class SwingPoint:
    kind: str  # HIGH | LOW
    label: str  # HH | LH | HL | LL | H0 | L0
    index: int
    time_ms: int
    price: float


@dataclass
class StructureDecision:
    bias: str
    last_event: str
    events: List[str]
    swing_high: float
    swing_low: float
    last_hh: float
    last_hl: float
    last_lh: float
    last_ll: float
    structural_sl: float
    structural_sl_pct: float
    tp1_by_structure: bool
    tp2_by_structure: bool
    tp3_hold: bool
    invalidated: bool
    invalidation_reason: str
    action: str  # HOLD | TP1_STRUCTURE | TP2_STRUCTURE | CLOSE_INVALIDATION | STRUCT_SL
    note: str

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class StructureExitEngine:
    """Detector simple HH/HL/LH/LL para salidas estructurales post-entry.

    Diseñado para PumpXia v6_0: no reemplaza TP/SL fijo, agrega una capa
    de lectura de estructura para parciales, trailing SL e invalidación.
    """

    def __init__(self, cfg: Optional[Dict[str, Any]] = None):
        cfg = cfg or {}
        self.enabled = bool(cfg.get("enabled", True))
        self.swing_left = int(cfg.get("swing_left", 2))
        self.swing_right = int(cfg.get("swing_right", 2))
        self.min_swing_move_pct = float(cfg.get("min_swing_move_pct", 0.25))
        self.max_structural_sl_pct = float(cfg.get("max_structural_sl_pct", 2.0))
        self.break_buffer_pct = float(cfg.get("break_buffer_pct", 0.05))
        self.min_candles_after_entry = int(cfg.get("min_candles_after_entry", 3))

    @staticmethod
    def _time_ms(candle: Any) -> int:
        try:
            t = int(getattr(candle, "time", 0))
            if t < 10_000_000_000:
                t *= 1000
            return t
        except Exception:
            return 0

    def _is_far_enough(self, prev: float, current: float) -> bool:
        if prev <= 0:
            return True
        return abs(current - prev) / prev * 100.0 >= self.min_swing_move_pct

    def detect_swings(self, candles: List[Any]) -> List[SwingPoint]:
        n = len(candles or [])
        l = self.swing_left
        r = self.swing_right
        if n < l + r + 3:
            return []
        raw: List[tuple] = []
        for i in range(l, n - r):
            c = candles[i]
            high = _f(getattr(c, "high", 0.0))
            low = _f(getattr(c, "low", 0.0))
            left = candles[i - l:i]
            right = candles[i + 1:i + 1 + r]
            if high > 0 and all(high >= _f(getattr(x, "high", 0.0)) for x in left + right):
                raw.append((i, "HIGH", high, self._time_ms(c)))
            if low > 0 and all(low <= _f(getattr(x, "low", 0.0), 10**18) for x in left + right):
                raw.append((i, "LOW", low, self._time_ms(c)))
        raw.sort(key=lambda x: (x[0], 0 if x[1] == "HIGH" else 1))

        out: List[SwingPoint] = []
        last_high: Optional[float] = None
        last_low: Optional[float] = None
        for i, kind, price, tms in raw:
            if kind == "HIGH":
                if last_high is not None and not self._is_far_enough(last_high, price):
                    continue
                label = "H0" if last_high is None else ("HH" if price > last_high else "LH")
                last_high = price
            else:
                if last_low is not None and not self._is_far_enough(last_low, price):
                    continue
                label = "L0" if last_low is None else ("HL" if price > last_low else "LL")
                last_low = price
            out.append(SwingPoint(kind=kind, label=label, index=i, time_ms=tms, price=price))
        return out

    def analyze(self, candles: List[Any], direction: str, entry: float, entry_ms: int = 0) -> StructureDecision:
        direction = str(direction or "").upper()
        entry = _f(entry)
        swings_all = self.detect_swings(candles)
        if not self.enabled or entry <= 0 or direction not in {"LONG", "SHORT"}:
            return StructureDecision("NONE", "NONE", [], 0, 0, 0, 0, 0, 0, 0, 0, False, False, False, False, "", "HOLD", "estructura deshabilitada o datos insuficientes")

        if entry_ms > 0:
            post_entry_candles = [c for c in candles if self._time_ms(c) >= entry_ms]
            if len(post_entry_candles) < self.min_candles_after_entry:
                return StructureDecision("NONE", "NONE", [], 0, 0, 0, 0, 0, 0, 0, 0, False, False, False, False, "", "HOLD", "faltan velas post-entry para validar estructura")
            swings = [s for s in swings_all if s.time_ms >= entry_ms]
            # Nunca reutilizar swings anteriores a la entrada como si fueran
            # confirmaciones post-entry. Sin swings nuevos, se mantiene HOLD.
            if not swings:
                return StructureDecision("NONE", "NONE", [], 0, 0, 0, 0, 0, 0, 0, 0, False, False, False, False, "", "HOLD", "sin swings confirmados post-entry")
        else:
            swings = swings_all[-12:]

        events = [s.label for s in swings if s.label not in {"H0", "L0"}]
        last_event = events[-1] if events else "NONE"
        last_hh = next((s.price for s in reversed(swings) if s.label == "HH"), 0.0)
        last_hl = next((s.price for s in reversed(swings) if s.label == "HL"), 0.0)
        last_lh = next((s.price for s in reversed(swings) if s.label == "LH"), 0.0)
        last_ll = next((s.price for s in reversed(swings) if s.label == "LL"), 0.0)
        last_high = next((s.price for s in reversed(swings) if s.kind == "HIGH"), 0.0)
        last_low = next((s.price for s in reversed(swings) if s.kind == "LOW"), 0.0)
        latest = candles[-1] if candles else None
        close = _f(getattr(latest, "close", 0.0)) if latest else 0.0
        high = _f(getattr(latest, "high", 0.0)) if latest else 0.0
        low = _f(getattr(latest, "low", 0.0)) if latest else 0.0
        buffer = self.break_buffer_pct / 100.0

        structural_sl = 0.0
        structural_sl_pct = 0.0
        invalidated = False
        reason = ""
        action = "HOLD"
        note = "estructura neutra"

        if direction == "LONG":
            structural_sl = last_hl or last_low or 0.0
            if structural_sl > 0 and structural_sl < entry:
                structural_sl_pct = (entry - structural_sl) / entry * 100.0
                if structural_sl_pct > self.max_structural_sl_pct:
                    structural_sl = entry * (1 - self.max_structural_sl_pct / 100.0)
                    structural_sl_pct = self.max_structural_sl_pct
            labels = [s.label for s in swings if s.label not in {"H0", "L0"}]
            tp1 = bool(last_hh and close > entry)
            tp2 = bool(tp1 and len(labels) >= 2 and labels[-2:] in (["HH", "HL"], ["HL", "HH"]) and close > entry)
            tp3 = bool(tp2 and not invalidated)
            if last_lh and last_hl and low < last_hl * (1 - buffer):
                invalidated = True
                reason = f"LONG invalidado: aparece LH y rompe HL {last_hl:g}"
                action = "CLOSE_INVALIDATION"
            elif structural_sl and low <= structural_sl:
                invalidated = True
                reason = f"LONG toca SL estructural {structural_sl:g}"
                action = "STRUCT_SL"
            elif tp2:
                action = "TP2_STRUCTURE"
                note = "LONG confirma HH + HL; estructura sana para TP2/trailing"
            elif tp1:
                action = "TP1_STRUCTURE"
                note = "LONG hace primer HH post-entry; parcial temprano válido"
        else:
            structural_sl = last_lh or last_high or 0.0
            if structural_sl > entry:
                structural_sl_pct = (structural_sl - entry) / entry * 100.0
                if structural_sl_pct > self.max_structural_sl_pct:
                    structural_sl = entry * (1 + self.max_structural_sl_pct / 100.0)
                    structural_sl_pct = self.max_structural_sl_pct
            labels = [s.label for s in swings if s.label not in {"H0", "L0"}]
            tp1 = bool(last_ll and close < entry)
            tp2 = bool(tp1 and len(labels) >= 2 and labels[-2:] in (["LL", "LH"], ["LH", "LL"]) and close < entry)
            tp3 = bool(tp2 and not invalidated)
            if last_hl and last_lh and high > last_lh * (1 + buffer):
                invalidated = True
                reason = f"SHORT invalidado: aparece HL y rompe LH {last_lh:g}"
                action = "CLOSE_INVALIDATION"
            elif structural_sl and high >= structural_sl:
                invalidated = True
                reason = f"SHORT toca SL estructural {structural_sl:g}"
                action = "STRUCT_SL"
            elif tp2:
                action = "TP2_STRUCTURE"
                note = "SHORT confirma LL + LH; estructura sana para TP2/trailing"
            elif tp1:
                action = "TP1_STRUCTURE"
                note = "SHORT hace primer LL post-entry; parcial temprano válido"

        if invalidated:
            note = reason
        bias = "BULL" if events[-2:] in (["HH", "HL"], ["HL", "HH"]) else "BEAR" if events[-2:] in (["LL", "LH"], ["LH", "LL"]) else "RANGE"
        return StructureDecision(
            bias=bias,
            last_event=last_event,
            events=events[-8:],
            swing_high=last_high,
            swing_low=last_low,
            last_hh=last_hh,
            last_hl=last_hl,
            last_lh=last_lh,
            last_ll=last_ll,
            structural_sl=structural_sl,
            structural_sl_pct=structural_sl_pct,
            tp1_by_structure=tp1,
            tp2_by_structure=tp2,
            tp3_hold=tp3,
            invalidated=invalidated,
            invalidation_reason=reason,
            action=action,
            note=note,
        )
