from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Dict, List, Optional, Tuple

from core.models import Candle


def _safe_pct(base: float, value: float) -> float:
    if base <= 0:
        return 0.0
    return (value - base) / base * 100.0


def _wick(c: Candle) -> tuple[float, float]:
    body_top = max(c.open, c.close)
    body_bottom = min(c.open, c.close)
    upper = (c.high - body_top) / body_top * 100.0 if body_top > 0 else 0.0
    lower = (body_bottom - c.low) / body_bottom * 100.0 if body_bottom > 0 else 0.0
    return max(0.0, upper), max(0.0, lower)


def _atr_pct(candles: List[Candle], period: int = 14) -> float:
    """ATR clásico (Wilder simplificado) expresado como % del último cierre.

    Normaliza tolerancias entre símbolos: un buffer fijo en % se comporta muy
    distinto en un símbolo que se mueve 0.3%/vela que en uno que se mueve 4%.
    """
    if len(candles) < 2:
        return 0.0
    window = candles[-(period + 1):]
    trs: list[float] = []
    for i in range(1, len(window)):
        c, p = window[i], window[i - 1]
        tr = max(c.high - c.low, abs(c.high - p.close), abs(c.low - p.close))
        trs.append(tr)
    if not trs:
        return 0.0
    atr = sum(trs) / len(trs)
    last_close = max(candles[-1].close, 1e-12)
    return atr / last_close * 100.0


def _confirmed_swings(
    candles: List[Candle],
    lookback: int,
    left: int,
    right: int,
    use_body: bool = False,
) -> tuple[list[tuple[int, float]], list[tuple[int, float]], list[Candle], int]:
    """Devuelve pivots confirmados. Los últimos ``right`` candles no pueden ser pivots aún.

    ``use_body=True`` usa los extremos del CUERPO (max/min de open-close) en vez
    de las mechas. Distinción clave de SMC v10: la ESTRUCTURA (HH/HL vs LH/LL)
    se clasifica por cuerpos —una mecha de sweep no es un higher-high real—
    mientras que la LIQUIDEZ (niveles, sweeps, EQH/EQL) se mide por mechas.
    """
    start = max(0, len(candles) - lookback)
    window = candles[start:]
    highs: list[tuple[int, float]] = []
    lows: list[tuple[int, float]] = []
    if len(window) < left + right + 3:
        return highs, lows, window, start

    def hi(c: Candle) -> float:
        return max(c.open, c.close) if use_body else c.high

    def lo(c: Candle) -> float:
        return min(c.open, c.close) if use_body else c.low

    for i in range(left, len(window) - right):
        h = hi(window[i])
        l = lo(window[i])
        left_slice = window[i - left : i]
        right_slice = window[i + 1 : i + right + 1]
        if all(h > hi(c) for c in left_slice) and all(h >= hi(c) for c in right_slice):
            highs.append((start + i, h))
        if all(l < lo(c) for c in left_slice) and all(l <= lo(c) for c in right_slice):
            lows.append((start + i, l))
    return highs, lows, window, start


def _last_before(points: list[tuple[int, float]], index: int) -> Optional[tuple[int, float]]:
    valid = [p for p in points if p[0] < index]
    return valid[-1] if valid else None


def _dedupe(parts: list[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for part in parts:
        key = part.strip().lower()
        if part and key not in seen:
            seen.add(key)
            out.append(part)
    return out


@dataclass
class SMCResult:
    # Campos históricos, se conservan por compatibilidad.
    smc_structure: str = "RANGO"
    smc_bos: str = "NONE"
    smc_choch: str = "NONE"
    smc_fvg: str = "NONE"
    smc_sweep: str = "NONE"
    smc_zone: str = "MID"
    smc_near_resistance: bool = False
    smc_near_support: bool = False
    smc_late_entry: bool = False
    smc_rejection_risk: bool = False
    smc_resistance_distance_pct: float = 0.0
    smc_support_distance_pct: float = 0.0
    smc_premium_discount_pct: float = 50.0
    smc_reason: str = "SMC sin señal fuerte"

    # v9.0: estructura auditable.
    smc_trend: str = "RANGE"
    smc_setup: str = "NONE"
    smc_quality_score: int = 0
    smc_alignment_score: int = 0
    smc_protected_high: float = 0.0
    smc_protected_low: float = 0.0
    smc_last_swing_high: float = 0.0
    smc_last_swing_low: float = 0.0
    smc_bos_level: float = 0.0
    smc_choch_level: float = 0.0
    smc_fvg_state: str = "NONE"
    smc_fvg_low: float = 0.0
    smc_fvg_high: float = 0.0
    smc_fvg_distance_pct: float = 0.0
    smc_fvg_age: int = 0
    smc_sweep_strength: float = 0.0
    smc_thesis: str = "Sin tesis SMC confirmada"

    # v10: ATR, sweep multi-vela, order blocks, EQH/EQL, displacement,
    # niveles operables validados contra el lado correcto del precio.
    smc_atr_pct: float = 0.0
    smc_sweep_age: int = 0
    smc_sweep_reclaimed: bool = False
    smc_displacement: str = "NONE"
    smc_displacement_strength: float = 0.0
    smc_ob_direction: str = "NONE"
    smc_ob_low: float = 0.0
    smc_ob_high: float = 0.0
    smc_ob_state: str = "NONE"
    smc_ob_distance_pct: float = 0.0
    smc_ob_age: int = 0
    smc_eq_highs: bool = False
    smc_eq_lows: bool = False
    smc_eqh_level: float = 0.0
    smc_eql_level: float = 0.0
    smc_invalidation_level: float = 0.0
    smc_trigger_level: float = 0.0

    def to_dict(self) -> Dict[str, object]:
        return asdict(self)


class SMCEngine:
    """Motor SMC v10.

    Cambios sobre v9:
    - Tolerancias normalizadas por ATR: buffers de ruptura, penetración de sweep
      y agrupación de niveles se calculan como máx(config %, mult * ATR%).
    - Sweep multi-vela: se detecta dentro de una ventana (no solo la última vela),
      con edad y confirmación de recuperación por cierre. Los setups sweep→retesteo
      dejan de "parpadear" entre scans.
    - Order Blocks: última vela contraria antes de un desplazamiento, con zona,
      estado (OPEN/PARTIAL/MITIGATED), distancia y edad.
    - Displacement: velas de cuerpo dominante medidas en múltiplos de ATR.
    - EQH/EQL: liquidez por dobles techos/pisos casi iguales (tolerancia ATR).
    - Niveles operables (invalidación y trigger) validados del lado correcto del
      precio; el dashboard y Telegram ya no pueden citar un nivel absurdo.
    - Quality/alignment recalibrados con OB, displacement y sweep recuperado.
    """

    def __init__(self, cfg: dict | None = None):
        self.cfg = cfg or {}
        self.swing_lookback = int(self.cfg.get("swing_lookback", 120))
        self.swing_left = int(self.cfg.get("swing_left", 3))
        self.swing_right = int(self.cfg.get("swing_right", 3))
        self.break_buffer_pct = float(self.cfg.get("break_buffer_pct", 0.08))
        self.break_buffer_atr_mult = float(self.cfg.get("break_buffer_atr_mult", 0.15))
        self.sweep_min_penetration_pct = float(self.cfg.get("sweep_min_penetration_pct", 0.05))
        self.sweep_penetration_atr_mult = float(self.cfg.get("sweep_penetration_atr_mult", 0.20))
        self.sweep_lookback_candles = int(self.cfg.get("sweep_lookback_candles", 8))
        self.sweep_max_age = int(self.cfg.get("sweep_max_age", 12))
        self.near_level_pct = float(self.cfg.get("near_level_pct", 0.7))
        self.fvg_lookback = int(self.cfg.get("fvg_lookback", 80))
        self.fvg_min_gap_pct = float(self.cfg.get("fvg_min_gap_pct", 0.08))
        self.rejection_wick_pct = float(self.cfg.get("rejection_wick_pct", 1.5))
        self.late_distance_from_vwap_pct = float(self.cfg.get("late_distance_from_vwap_pct", 2.0))
        self.atr_period = int(self.cfg.get("atr_period", 14))
        self.ob_lookback = int(self.cfg.get("ob_lookback", 60))
        self.ob_displacement_atr_mult = float(self.cfg.get("ob_displacement_atr_mult", 1.6))
        self.ob_max_distance_pct = float(self.cfg.get("ob_max_distance_pct", 6.0))
        self.eq_tolerance_atr_mult = float(self.cfg.get("eq_tolerance_atr_mult", 0.25))

    # ---------------------------------------------------------------- helpers

    @staticmethod
    def _structure_from_swings(
        highs: list[tuple[int, float]], lows: list[tuple[int, float]]
    ) -> tuple[str, str]:
        if len(highs) < 2 or len(lows) < 2:
            return "RANGO", "RANGE"
        h1, h2 = highs[-2][1], highs[-1][1]
        l1, l2 = lows[-2][1], lows[-1][1]
        if h2 > h1 and l2 > l1:
            return "HH/HL alcista", "BULLISH"
        if h2 < h1 and l2 < l1:
            return "LH/LL bajista", "BEARISH"
        if h2 > h1 and l2 < l1:
            return "EXPANSIÓN / rango amplio", "RANGE"
        return "COMPRESIÓN / rango", "RANGE"

    def _find_active_fvg(self, candles: List[Candle], price: float) -> dict[str, Any]:
        start = max(2, len(candles) - self.fvg_lookback)
        candidates: list[dict[str, Any]] = []
        for i in range(start, len(candles)):
            a = candles[i - 2]
            c = candles[i]
            if c.low > a.high:
                low, high, direction = a.high, c.low, "BULL"
            elif c.high < a.low:
                low, high, direction = c.high, a.low, "BEAR"
            else:
                continue
            gap_pct = (high - low) / max(low, 1e-12) * 100.0
            if gap_pct < self.fvg_min_gap_pct:
                continue
            later = candles[i + 1 :]
            if direction == "BULL":
                fully_mitigated = any(x.low <= low for x in later)
                touched = any(x.low <= high for x in later)
            else:
                fully_mitigated = any(x.high >= high for x in later)
                touched = any(x.high >= low for x in later)
            state = "MITIGATED" if fully_mitigated else "PARTIAL" if touched else "OPEN"
            if state == "MITIGATED":
                continue
            mid = (low + high) / 2.0
            candidates.append(
                {
                    "direction": direction,
                    "low": low,
                    "high": high,
                    "state": state,
                    "age": len(candles) - 1 - i,
                    "distance": abs(price - mid) / max(price, 1e-12) * 100.0,
                }
            )
        if not candidates:
            return {"direction": "NONE", "low": 0.0, "high": 0.0, "state": "NONE", "age": 0, "distance": 0.0}
        return min(candidates, key=lambda x: (x["distance"], x["age"]))

    def _find_sweep(
        self,
        candles: List[Candle],
        highs: list[tuple[int, float]],
        lows: list[tuple[int, float]],
        min_penetration_pct: float,
    ) -> dict[str, Any]:
        """Sweep multi-vela: penetración del swing PREVIO + recuperación por cierre.

        Correcciones sobre v9:
        - v9 sólo miraba la última vela: un sweep de hace 2-3 velas desaparecía y
          los setups sweep→retesteo (los mejores) se perdían.
        - Cada vela se compara contra el último pivot confirmado ANTERIOR a ella,
          no contra el pivot global más reciente: la mecha del propio sweep se
          confirma como pivot 3 velas después y "auto-borraba" el sweep.
        """
        n = len(candles)
        window_start = max(0, n - self.sweep_lookback_candles)
        best: dict[str, Any] = {
            "side": "NONE", "strength": 0.0, "age": 0, "reclaimed": False,
        }
        for i in range(window_start, n):
            c = candles[i]
            age = n - 1 - i
            prev_high = _last_before(highs, i)
            prev_low = _last_before(lows, i)
            # Buy-side sweep: mecha por encima del swing high previo, cierre debajo.
            if prev_high is not None:
                high_lvl = prev_high[1]
                if c.high > high_lvl and c.close < high_lvl:
                    strength = (c.high - high_lvl) / max(high_lvl, 1e-12) * 100.0
                    if strength >= min_penetration_pct:
                        reclaimed = all(x.close < high_lvl for x in candles[i + 1 :]) if i < n - 1 else True
                        if strength >= best["strength"] or best["side"] == "NONE":
                            best = {"side": "BUYSIDE", "strength": strength, "age": age, "reclaimed": reclaimed}
            # Sell-side sweep: mecha por debajo del swing low previo, cierre arriba.
            if prev_low is not None:
                low_lvl = prev_low[1]
                if c.low < low_lvl and c.close > low_lvl:
                    strength = (low_lvl - c.low) / max(low_lvl, 1e-12) * 100.0
                    if strength >= min_penetration_pct:
                        reclaimed = all(x.close > low_lvl for x in candles[i + 1 :]) if i < n - 1 else True
                        if strength >= best["strength"] or best["side"] == "NONE":
                            best = {"side": "SELLSIDE", "strength": strength, "age": age, "reclaimed": reclaimed}
        if best["age"] > self.sweep_max_age:
            return {"side": "NONE", "strength": 0.0, "age": 0, "reclaimed": False}
        return best

    def _find_displacement(self, candles: List[Candle], atr_pct: float) -> tuple[str, float]:
        """Vela de desplazamiento reciente: cuerpo >= mult * ATR."""
        if atr_pct <= 0 or len(candles) < 3:
            return "NONE", 0.0
        for c in reversed(candles[-5:]):
            body_pct = abs(c.close - c.open) / max(c.open, 1e-12) * 100.0
            if body_pct >= self.ob_displacement_atr_mult * atr_pct:
                side = "BULL" if c.close > c.open else "BEAR"
                return side, round(body_pct / max(atr_pct, 1e-9), 2)
        return "NONE", 0.0

    def _find_order_block(self, candles: List[Candle], price: float, atr_pct: float) -> dict[str, Any]:
        """Order block: última vela contraria antes de un desplazamiento.

        Un OB alcista es la última vela roja antes de un impulso alcista fuerte;
        uno bajista, la última vela verde antes del impulso bajista. Se reporta el
        más cercano no mitigado, con estado, distancia y edad.
        """
        empty = {"direction": "NONE", "low": 0.0, "high": 0.0, "state": "NONE", "distance": 0.0, "age": 0}
        n = len(candles)
        if atr_pct <= 0 or n < 10:
            return empty
        start = max(1, n - self.ob_lookback)
        candidates: list[dict[str, Any]] = []
        for i in range(start, n):
            c = candles[i]
            body_pct = abs(c.close - c.open) / max(c.open, 1e-12) * 100.0
            if body_pct < self.ob_displacement_atr_mult * atr_pct:
                continue
            disp_dir = "BULL" if c.close > c.open else "BEAR"
            # Buscar la última vela contraria inmediatamente anterior.
            j = i - 1
            while j >= max(0, i - 4):
                prev = candles[j]
                is_opposite = (prev.close < prev.open) if disp_dir == "BULL" else (prev.close > prev.open)
                if is_opposite:
                    break
                j -= 1
            else:
                continue
            prev = candles[j]
            is_opposite = (prev.close < prev.open) if disp_dir == "BULL" else (prev.close > prev.open)
            if not is_opposite:
                continue
            ob_low, ob_high = prev.low, prev.high
            later = candles[i:]
            if disp_dir == "BULL":
                mitigated = any(x.close < ob_low for x in later)
                touched = any(x.low <= ob_high for x in later[1:])
            else:
                mitigated = any(x.close > ob_high for x in later)
                touched = any(x.high >= ob_low for x in later[1:])
            if mitigated:
                continue
            mid = (ob_low + ob_high) / 2.0
            distance = abs(price - mid) / max(price, 1e-12) * 100.0
            if distance > self.ob_max_distance_pct:
                continue
            candidates.append(
                {
                    "direction": disp_dir,
                    "low": ob_low,
                    "high": ob_high,
                    "state": "PARTIAL" if touched else "OPEN",
                    "distance": distance,
                    "age": n - 1 - j,
                }
            )
        if not candidates:
            return empty
        return min(candidates, key=lambda x: (x["distance"], x["age"]))

    def _find_equal_levels(
        self,
        highs: list[tuple[int, float]],
        lows: list[tuple[int, float]],
        atr_pct: float,
        price: float,
    ) -> dict[str, Any]:
        """EQH/EQL: dos swings consecutivos casi iguales = pool de liquidez."""
        tol_pct = max(0.02, self.eq_tolerance_atr_mult * atr_pct)
        out = {"eqh": False, "eql": False, "eqh_level": 0.0, "eql_level": 0.0}
        if len(highs) >= 2:
            a, b = highs[-2][1], highs[-1][1]
            if a > 0 and abs(a - b) / a * 100.0 <= tol_pct:
                out["eqh"] = True
                out["eqh_level"] = max(a, b)
        if len(lows) >= 2:
            a, b = lows[-2][1], lows[-1][1]
            if a > 0 and abs(a - b) / a * 100.0 <= tol_pct:
                out["eql"] = True
                out["eql_level"] = min(a, b)
        return out

    @staticmethod
    def _valid_level_above(price: float, *candidates: float) -> float:
        """Primer candidato válido POR ENCIMA del precio (o 0)."""
        for level in candidates:
            if level and level > price:
                return level
        return 0.0

    @staticmethod
    def _valid_level_below(price: float, *candidates: float) -> float:
        """Primer candidato válido POR DEBAJO del precio (o 0)."""
        for level in candidates:
            if level and 0 < level < price:
                return level
        return 0.0

    # ---------------------------------------------------------------- analyze

    def analyze(self, candles: List[Candle], technical: Dict[str, Any] | None = None) -> SMCResult:
        technical = technical or {}
        if len(candles) < max(30, self.swing_left + self.swing_right + 10):
            return SMCResult(smc_reason="SMC: histórico insuficiente", smc_thesis="Histórico insuficiente")

        last = candles[-1]
        price = float(last.close)
        direction = str(technical.get("direction", "WATCH") or "WATCH").upper()

        atr_pct = _atr_pct(candles, self.atr_period)
        break_buffer = max(self.break_buffer_pct, self.break_buffer_atr_mult * atr_pct)
        sweep_min_pen = max(self.sweep_min_penetration_pct, self.sweep_penetration_atr_mult * atr_pct)

        # Liquidez por MECHAS (niveles reales de stops), estructura por CUERPOS
        # (una mecha de sweep no constituye un higher-high estructural).
        highs, lows, _, _ = _confirmed_swings(
            candles, self.swing_lookback, self.swing_left, self.swing_right
        )
        body_highs, body_lows, _, _ = _confirmed_swings(
            candles, self.swing_lookback, self.swing_left, self.swing_right, use_body=True
        )
        structure, trend = self._structure_from_swings(body_highs or highs, body_lows or lows)

        last_high = highs[-1] if highs else (len(candles) - 2, max(c.high for c in candles[-30:-1]))
        last_low = lows[-1] if lows else (len(candles) - 2, min(c.low for c in candles[-30:-1]))
        prev_high = highs[-2] if len(highs) >= 2 else last_high
        prev_low = lows[-2] if len(lows) >= 2 else last_low

        protected_low = last_low[1] if trend == "BULLISH" else prev_low[1]
        protected_high = last_high[1] if trend == "BEARISH" else prev_high[1]

        bull_break_level = last_high[1]
        bear_break_level = last_low[1]
        bull_break = price > bull_break_level * (1.0 + break_buffer / 100.0)
        bear_break = price < bear_break_level * (1.0 - break_buffer / 100.0)

        bos = "NONE"
        choch = "NONE"
        bos_level = 0.0
        choch_level = 0.0
        setup = "NONE"
        if trend == "BULLISH":
            if bull_break:
                bos, bos_level, setup = "BULL", bull_break_level, "CONTINUATION"
            elif price < protected_low * (1.0 - break_buffer / 100.0):
                choch, choch_level, setup = "BEAR", protected_low, "REVERSAL"
        elif trend == "BEARISH":
            if bear_break:
                bos, bos_level, setup = "BEAR", bear_break_level, "CONTINUATION"
            elif price > protected_high * (1.0 + break_buffer / 100.0):
                choch, choch_level, setup = "BULL", protected_high, "REVERSAL"
        else:
            if bull_break:
                bos, bos_level, setup = "BULL", bull_break_level, "BREAKOUT"
            elif bear_break:
                bos, bos_level, setup = "BEAR", bear_break_level, "BREAKOUT"

        # Sweep multi-vela con edad y recuperación, contra pivots previos.
        sweep_info = self._find_sweep(candles, highs, lows, sweep_min_pen)
        sweep = sweep_info["side"]
        sweep_strength = float(sweep_info["strength"])
        sweep_age = int(sweep_info["age"])
        sweep_reclaimed = bool(sweep_info["reclaimed"])
        if sweep != "NONE" and sweep_reclaimed:
            setup = "REVERSAL" if setup in {"NONE", "BREAKOUT"} else setup
            if choch != "NONE":
                setup = "CHOCH_SWEEP"

        # Displacement y Order Block.
        displacement, displacement_strength = self._find_displacement(candles, atr_pct)
        ob = self._find_order_block(candles, price, atr_pct)
        ob_direction = str(ob["direction"])

        # EQH/EQL liquidez.
        eq = self._find_equal_levels(highs, lows, atr_pct, price)

        # Dealing range estructural validado.
        range_high = max(last_high[1], last_low[1])
        range_low = min(last_high[1], last_low[1])
        if range_high <= range_low or range_high <= 0:
            recent = candles[-60:]
            range_high = max(c.high for c in recent)
            range_low = min(c.low for c in recent)
        span = max(range_high - range_low, 1e-12)
        premium_pct = max(0.0, min(100.0, (price - range_low) / span * 100.0))
        zone = "DISCOUNT" if premium_pct <= 35 else "PREMIUM" if premium_pct >= 65 else "EQUILIBRIUM"

        resistance_dist = (last_high[1] - price) / max(price, 1e-12) * 100.0
        support_dist = (price - last_low[1]) / max(price, 1e-12) * 100.0
        near_res = 0 <= resistance_dist <= self.near_level_pct
        near_sup = 0 <= support_dist <= self.near_level_pct

        fvg = self._find_active_fvg(candles, price)
        fvg_direction = str(fvg["direction"])
        upper_wick, lower_wick = _wick(last)
        price_vs_vwap = float(technical.get("price_vs_vwap_pct", 0.0) or 0.0)

        # Niveles operables validados: la invalidación SIEMPRE del lado correcto.
        # LONG: invalida abajo, dispara arriba. SHORT: invalida arriba, dispara abajo.
        invalidation_level = 0.0
        trigger_level = 0.0
        if direction == "LONG":
            invalidation_level = self._valid_level_below(
                price, protected_low, last_low[1], prev_low[1], eq["eql_level"]
            )
            trigger_level = self._valid_level_above(
                price, choch_level if choch == "BULL" else 0.0, last_high[1], prev_high[1]
            )
        elif direction == "SHORT":
            invalidation_level = self._valid_level_above(
                price, protected_high, last_high[1], prev_high[1], eq["eqh_level"]
            )
            trigger_level = self._valid_level_below(
                price, choch_level if choch == "BEAR" else 0.0, last_low[1], prev_low[1]
            )

        # ------------------------------------------------------------ quality
        # Calidad estructural del contexto SMC, independiente de la dirección.
        quality = 0
        quality += 18 if trend != "RANGE" else 4
        quality += 16 if bos != "NONE" else 0
        quality += 20 if choch != "NONE" else 0
        quality += 14 if sweep != "NONE" and sweep_reclaimed else 6 if sweep != "NONE" else 0
        quality += 10 if fvg_direction != "NONE" else 0
        quality += 10 if ob_direction != "NONE" else 0
        quality += 6 if displacement != "NONE" else 0
        quality += 4 if zone != "EQUILIBRIUM" else 0
        quality += 2 if (eq["eqh"] or eq["eql"]) else 0
        quality = min(100, quality)

        # ---------------------------------------------------------- alignment
        alignment = 0
        thesis_parts: list[str] = []
        risk_parts: list[str] = []
        if direction == "LONG":
            if trend == "BULLISH": alignment += 20; thesis_parts.append("estructura HH/HL")
            if bos == "BULL": alignment += 18; thesis_parts.append("BOS alcista por cierre")
            if choch == "BULL": alignment += 24; thesis_parts.append("CHoCH alcista")
            if sweep == "SELLSIDE" and sweep_reclaimed: alignment += 18; thesis_parts.append(f"sweep sell-side recuperado ({sweep_age} velas)")
            elif sweep == "SELLSIDE": alignment += 8; thesis_parts.append("sweep sell-side sin recuperar")
            if ob_direction == "BULL":
                inside_ob = ob["low"] <= price <= ob["high"]
                alignment += 14 if inside_ob else 8
                thesis_parts.append("dentro de OB alcista" if inside_ob else f"OB alcista a {ob['distance']:.2f}%")
            if displacement == "BULL": alignment += 8; thesis_parts.append(f"desplazamiento alcista x{displacement_strength:.1f} ATR")
            if fvg_direction == "BULL": alignment += 8; thesis_parts.append(f"FVG bull {fvg['state'].lower()}")
            if zone == "DISCOUNT": alignment += 10; thesis_parts.append("precio en discount")
            if eq["eql"] and sweep == "SELLSIDE": alignment += 6; thesis_parts.append("EQL barrida (liquidez tomada)")
            if trend == "BEARISH" and choch != "BULL": risk_parts.append("LONG contra estructura bajista")
            if sweep == "BUYSIDE" or upper_wick >= self.rejection_wick_pct: risk_parts.append("rechazo superior / buy-side")
            if eq["eqh"] and price < eq["eqh_level"]: risk_parts.append("EQH intacto encima (imán de liquidez)")
            if near_res: risk_parts.append("resistencia estructural cercana")
            if price_vs_vwap > self.late_distance_from_vwap_pct: risk_parts.append("extendido sobre VWAP")
            if zone == "PREMIUM": risk_parts.append("LONG en premium")
            if invalidation_level <= 0: risk_parts.append("sin invalidación válida bajo el precio")
        elif direction == "SHORT":
            if trend == "BEARISH": alignment += 20; thesis_parts.append("estructura LH/LL")
            if bos == "BEAR": alignment += 18; thesis_parts.append("BOS bajista por cierre")
            if choch == "BEAR": alignment += 24; thesis_parts.append("CHoCH bajista")
            if sweep == "BUYSIDE" and sweep_reclaimed: alignment += 18; thesis_parts.append(f"sweep buy-side rechazado ({sweep_age} velas)")
            elif sweep == "BUYSIDE": alignment += 8; thesis_parts.append("sweep buy-side sin rechazo confirmado")
            if ob_direction == "BEAR":
                inside_ob = ob["low"] <= price <= ob["high"]
                alignment += 14 if inside_ob else 8
                thesis_parts.append("dentro de OB bajista" if inside_ob else f"OB bajista a {ob['distance']:.2f}%")
            if displacement == "BEAR": alignment += 8; thesis_parts.append(f"desplazamiento bajista x{displacement_strength:.1f} ATR")
            if fvg_direction == "BEAR": alignment += 8; thesis_parts.append(f"FVG bear {fvg['state'].lower()}")
            if zone == "PREMIUM": alignment += 10; thesis_parts.append("precio en premium")
            if eq["eqh"] and sweep == "BUYSIDE": alignment += 6; thesis_parts.append("EQH barrido (liquidez tomada)")
            if trend == "BULLISH" and choch != "BEAR": risk_parts.append("SHORT contra estructura alcista")
            if sweep == "SELLSIDE" or lower_wick >= self.rejection_wick_pct: risk_parts.append("rechazo inferior / sell-side")
            if eq["eql"] and price > eq["eql_level"]: risk_parts.append("EQL intacta debajo (imán de liquidez)")
            if near_sup: risk_parts.append("soporte estructural cercano")
            if price_vs_vwap < -self.late_distance_from_vwap_pct: risk_parts.append("extendido bajo VWAP")
            if zone == "DISCOUNT": risk_parts.append("SHORT en discount")
            if invalidation_level <= 0: risk_parts.append("sin invalidación válida sobre el precio")
        alignment = min(100, alignment)

        # Setup refinado: nombra la confluencia dominante.
        if setup == "REVERSAL" and choch != "NONE" and fvg_direction != "NONE":
            setup = "CHOCH_FVG"
        elif setup == "REVERSAL" and sweep != "NONE" and ob_direction != "NONE":
            setup = "SWEEP_OB"
        elif setup == "CONTINUATION" and fvg_direction != "NONE":
            setup = "BOS_FVG"

        late = any("extendido" in x or "cercan" in x for x in risk_parts)
        rejection = any("rechazo" in x for x in risk_parts)
        thesis_parts = _dedupe(thesis_parts)
        risk_parts = _dedupe(risk_parts)
        if thesis_parts:
            side = "LONG" if direction == "LONG" else "SHORT" if direction == "SHORT" else "SMC"
            thesis = f"{side}: " + " + ".join(thesis_parts[:5])
        else:
            thesis = "Sin confluencia SMC suficiente"
        reason = " · ".join(risk_parts) if risk_parts else "SMC sin bloqueo estructural"

        return SMCResult(
            smc_structure=structure,
            smc_bos=bos,
            smc_choch=choch,
            smc_fvg=fvg_direction,
            smc_sweep=sweep,
            smc_zone=zone,
            smc_near_resistance=near_res,
            smc_near_support=near_sup,
            smc_late_entry=late,
            smc_rejection_risk=rejection,
            smc_resistance_distance_pct=round(resistance_dist, 4),
            smc_support_distance_pct=round(support_dist, 4),
            smc_premium_discount_pct=round(premium_pct, 2),
            smc_reason=reason,
            smc_trend=trend,
            smc_setup=setup,
            smc_quality_score=int(quality),
            smc_alignment_score=int(alignment),
            smc_protected_high=round(protected_high, 12),
            smc_protected_low=round(protected_low, 12),
            smc_last_swing_high=round(last_high[1], 12),
            smc_last_swing_low=round(last_low[1], 12),
            smc_bos_level=round(bos_level, 12),
            smc_choch_level=round(choch_level, 12),
            smc_fvg_state=str(fvg["state"]),
            smc_fvg_low=round(float(fvg["low"]), 12),
            smc_fvg_high=round(float(fvg["high"]), 12),
            smc_fvg_distance_pct=round(float(fvg["distance"]), 4),
            smc_fvg_age=int(fvg["age"]),
            smc_sweep_strength=round(sweep_strength, 4),
            smc_thesis=thesis,
            smc_atr_pct=round(atr_pct, 4),
            smc_sweep_age=sweep_age,
            smc_sweep_reclaimed=sweep_reclaimed,
            smc_displacement=displacement,
            smc_displacement_strength=round(displacement_strength, 2),
            smc_ob_direction=ob_direction,
            smc_ob_low=round(float(ob["low"]), 12),
            smc_ob_high=round(float(ob["high"]), 12),
            smc_ob_state=str(ob["state"]),
            smc_ob_distance_pct=round(float(ob["distance"]), 4),
            smc_ob_age=int(ob["age"]),
            smc_eq_highs=bool(eq["eqh"]),
            smc_eq_lows=bool(eq["eql"]),
            smc_eqh_level=round(float(eq["eqh_level"]), 12),
            smc_eql_level=round(float(eq["eql_level"]), 12),
            smc_invalidation_level=round(invalidation_level, 12),
            smc_trigger_level=round(trigger_level, 12),
        )
