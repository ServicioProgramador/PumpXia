from __future__ import annotations

from dataclasses import dataclass, asdict
from typing import Any, Dict, List, Optional


def _f(v: Any, default: float = 0.0) -> float:
    try:
        return float(v)
    except Exception:
        return default


@dataclass
class ObjectivePlan:
    model: str
    direction: str
    objective_count: int
    objectives: List[float]
    reasons: List[str]
    structural_sl: float
    structural_sl_pct: float
    auto_leverage: int
    volatility_pct: float
    atr_pct: float
    quality_score: int
    note: str

    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        for i in range(3):
            data[f"obj{i+1}"] = self.objectives[i] if i < len(self.objectives) else 0.0
            data[f"obj{i+1}_reason"] = self.reasons[i] if i < len(self.reasons) else ""
        return data


class ObjectiveEngine:
    """Calcula 1-3 objetivos reales a partir de pivots, FVG, liquidez y ATR.

    Los porcentajes de perfil NO crean objetivos. Los perfiles sólo controlan
    exposición (palanca/riesgo/SL máximo). Si no hay recorrido estructural
    suficiente, el motor puede devolver sólo OBJ1 o OBJ1+OBJ2.
    """

    def __init__(self, cfg: Optional[Dict[str, Any]] = None):
        cfg = cfg or {}
        self.enabled = bool(cfg.get("enabled", True))
        self.pivot_left = int(cfg.get("pivot_left", 2))
        self.pivot_right = int(cfg.get("pivot_right", 2))
        self.lookback = int(cfg.get("lookback", 120))
        self.min_gap_pct = float(cfg.get("min_objective_gap_pct", 0.35))
        self.max_gap_pct = float(cfg.get("max_normal_objective_gap_pct", 12.0))
        self.max_sl_pct = float(cfg.get("max_sl_pct", 2.0))
        self.mugre_max_sl_pct = float(cfg.get("mugre_max_sl_pct", 4.0))
        self.atr_period = int(cfg.get("atr_period", 14))
        # v11.1: piso de SL por ATR y ratio mínimo de TP1.
        self.sl_atr_mult = float(cfg.get("sl_atr_mult", 1.5))
        self.min_tp1_rr = float(cfg.get("min_tp1_rr", 1.5))
        # PRUEBA (Kevin): SL fijo por porcentaje en vez de estructural.
        # fixed_sl_enabled=True → SL siempre a fixed_sl_pct del entry (2% normal),
        # y fixed_sl_mugre_pct para símbolos mugre (4%). Reversible: poné
        # fixed_sl_enabled=false para volver al SL estructural por pivots+ATR.
        self.fixed_sl_enabled = bool(cfg.get("fixed_sl_enabled", False))
        self.fixed_sl_pct = float(cfg.get("fixed_sl_pct", 2.0))
        self.fixed_sl_mugre_pct = float(cfg.get("fixed_sl_mugre_pct", 4.0))
        self.min_rr = float(cfg.get("min_rr", 0.7))

    @staticmethod
    def _atr(candles: List[Any], period: int) -> float:
        if len(candles) < 2:
            return 0.0
        trs: List[float] = []
        for i in range(1, len(candles)):
            h = _f(getattr(candles[i], "high", 0))
            l = _f(getattr(candles[i], "low", 0))
            pc = _f(getattr(candles[i - 1], "close", 0))
            trs.append(max(h - l, abs(h - pc), abs(l - pc)))
        tail = trs[-max(1, period):]
        return sum(tail) / len(tail) if tail else 0.0

    def _pivots(self, candles: List[Any]) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        l, r = self.pivot_left, self.pivot_right
        for i in range(l, len(candles) - r):
            h = _f(getattr(candles[i], "high", 0))
            lo = _f(getattr(candles[i], "low", 0))
            left = candles[i-l:i]
            right = candles[i+1:i+1+r]
            if h > 0 and all(h >= _f(getattr(x, "high", 0)) for x in left + right):
                out.append({"price": h, "kind": "PIVOT_HIGH", "index": i, "score": 5})
            if lo > 0 and all(lo <= _f(getattr(x, "low", 10**18), 10**18) for x in left + right):
                out.append({"price": lo, "kind": "PIVOT_LOW", "index": i, "score": 5})
        return out

    @staticmethod
    def _fvg_candidates(candles: List[Any]) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for i in range(2, len(candles)):
            a, c = candles[i - 2], candles[i]
            a_high, a_low = _f(getattr(a, "high", 0)), _f(getattr(a, "low", 0))
            c_high, c_low = _f(getattr(c, "high", 0)), _f(getattr(c, "low", 0))
            if c_low > a_high > 0:
                out.append({"price": (c_low + a_high) / 2, "kind": "BULL_FVG", "index": i, "score": 4})
            if c_high < a_low and c_high > 0:
                out.append({"price": (c_high + a_low) / 2, "kind": "BEAR_FVG", "index": i, "score": 4})
        return out

    @staticmethod
    def _cluster_liquidity(pivots: List[Dict[str, Any]], entry: float) -> List[Dict[str, Any]]:
        if not pivots or entry <= 0:
            return []
        out: List[Dict[str, Any]] = []
        ordered = sorted(pivots, key=lambda x: x["price"])
        used = set()
        for i, p in enumerate(ordered):
            if i in used:
                continue
            cluster = [p]
            for j in range(i + 1, len(ordered)):
                q = ordered[j]
                if abs(q["price"] - p["price"]) / entry * 100 <= 0.25:
                    cluster.append(q); used.add(j)
            if len(cluster) >= 2:
                highs = sum(1 for x in cluster if x["kind"] == "PIVOT_HIGH")
                lows = sum(1 for x in cluster if x["kind"] == "PIVOT_LOW")
                out.append({
                    "price": sum(x["price"] for x in cluster) / len(cluster),
                    "kind": "BUYSIDE_LIQUIDITY" if highs >= lows else "SELLSIDE_LIQUIDITY",
                    "index": max(x["index"] for x in cluster),
                    "score": 7,
                })
        return out

    @staticmethod
    def _dedupe(candidates: List[Dict[str, Any]], entry: float) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for c in sorted(candidates, key=lambda x: x["price"]):
            if c["price"] <= 0:
                continue
            existing = next((x for x in out if abs(x["price"] - c["price"]) / entry * 100 <= 0.18), None)
            if existing:
                existing["score"] += c.get("score", 0)
                existing["kind"] += "+" + c.get("kind", "")
                existing["index"] = max(existing.get("index", 0), c.get("index", 0))
            else:
                out.append(dict(c))
        return out

    def _auto_leverage(self, atr_pct: float, spread_pct: float, depth_usdt: float, volume_ratio: float) -> int:
        # Volatilidad alta / liquidez baja => menor palanca.
        if atr_pct >= 2.5 or spread_pct >= 0.30 or depth_usdt < 25_000:
            lev = 2
        elif atr_pct >= 1.5 or spread_pct >= 0.15 or depth_usdt < 75_000:
            lev = 3
        elif atr_pct >= 0.9 or spread_pct >= 0.08:
            lev = 5
        elif atr_pct >= 0.45:
            lev = 7
        else:
            lev = 8
        if volume_ratio >= 3.0 and spread_pct < 0.08 and depth_usdt >= 100_000:
            lev += 1
        return max(2, min(10, lev))

    def analyze(self, candles: List[Any], direction: str, entry: float, context: Optional[Dict[str, Any]] = None) -> ObjectivePlan:
        context = context or {}
        direction = str(direction or "").upper()
        entry = _f(entry)
        if not self.enabled or direction not in {"LONG", "SHORT"} or entry <= 0 or len(candles) < 10:
            return ObjectivePlan("NONE", direction, 0, [], [], 0, 0, 2, 0, 0, 0, "datos insuficientes")
        candles = candles[-self.lookback:]
        atr = self._atr(candles, self.atr_period)
        atr_pct = atr / entry * 100 if entry else 0.0
        highs = [_f(getattr(c, "high", 0)) for c in candles[-30:]]
        lows = [_f(getattr(c, "low", 0)) for c in candles[-30:]]
        volatility_pct = ((max(highs) - min(lows)) / entry * 100) if highs and lows and entry else 0.0

        pivots = self._pivots(candles)
        candidates = pivots + self._fvg_candidates(candles) + self._cluster_liquidity(pivots, entry)
        # ATR fallback candidates: sólo sirven si faltan niveles estructurales.
        mults = [0.8, 1.5, 2.5]
        for idx, mult in enumerate(mults, start=1):
            px = entry + atr * mult if direction == "LONG" else entry - atr * mult
            candidates.append({"price": px, "kind": f"ATR_X{mult:g}", "index": len(candles) + idx, "score": 1})

        candidates = self._dedupe(candidates, entry)
        valid: List[Dict[str, Any]] = []
        for c in candidates:
            move_pct = ((c["price"] - entry) / entry * 100) if direction == "LONG" else ((entry - c["price"]) / entry * 100)
            if move_pct < self.min_gap_pct or move_pct > self.max_gap_pct:
                continue
            # Preferimos niveles estructurales recientes y confluentes.
            score = int(c.get("score", 0)) + (2 if c.get("index", 0) >= len(candles) - 45 else 0)
            if "LIQUIDITY" in c.get("kind", ""):
                score += 2
            if "FVG" in c.get("kind", ""):
                score += 1
            c["move_pct"] = move_pct
            c["score"] = score
            valid.append(c)

        valid.sort(key=lambda x: x["move_pct"])
        selected: List[Dict[str, Any]] = []
        last_move = 0.0
        for c in valid:
            if c["move_pct"] - last_move < max(self.min_gap_pct, atr_pct * 0.35) and selected:
                if c["score"] > selected[-1]["score"]:
                    selected[-1] = c
                continue
            selected.append(c)
            last_move = c["move_pct"]
            if len(selected) == 3:
                break

        # Si sólo hay niveles ATR y el tercero exige demasiado, reducimos cantidad.
        structural_count = sum(1 for x in selected if not x["kind"].startswith("ATR_"))
        if structural_count == 0 and selected:
            selected = selected[:1]
        elif structural_count == 1 and len(selected) > 2:
            selected = selected[:2]

        # PRUEBA (Kevin): SL fijo por porcentaje. Si fixed_sl_enabled, el stop va
        # SIEMPRE a fixed_sl_pct del entry (2%), o fixed_sl_mugre_pct en mugres
        # (4%), cortocircuitando pivots y ATR. Reversible: fixed_sl_enabled: false.
        if self.fixed_sl_enabled:
            is_mugre = bool(context.get("is_mugre")) or str(context.get("profile", "")).lower() == "mugre"
            sl_pct = self.fixed_sl_mugre_pct if is_mugre else self.fixed_sl_pct
            if direction == "LONG":
                structural_sl = entry * (1 - sl_pct / 100)
            else:
                structural_sl = entry * (1 + sl_pct / 100)
            min_sl_pct = sl_pct  # para que el filtro de RR use este riesgo
        else:
            # SL: último pivot contrario, con PISO por ATR y techo por max_sl_pct.
            # v11.1: el piso de ATR es clave. Antes el SL tomaba el pivot contrario
            # aunque estuviera a 0.3% — dentro del ruido normal del activo — y el
            # precio te barría antes de que la tesis se desarrollara (los datos
            # mostraban ganadores durando 240 velas y perdedores muriendo en 33: SL
            # demasiado ajustado). Un SL sano respeta la volatilidad: mínimo
            # sl_atr_mult × ATR de distancia. Así el stop está fuera del ruido.
            min_sl_pct = max(0.0, self.sl_atr_mult * atr_pct)
            if direction == "LONG":
                stops = [p["price"] for p in pivots if p["kind"] == "PIVOT_LOW" and p["price"] < entry]
                structural_sl = stops[-1] if stops else entry * (1 - self.max_sl_pct / 100)
                sl_pct = (entry - structural_sl) / entry * 100
                if sl_pct < min_sl_pct:  # pivot demasiado cerca: ampliar a piso ATR
                    sl_pct = min(min_sl_pct, self.max_sl_pct)
                    structural_sl = entry * (1 - sl_pct / 100)
                if sl_pct <= 0 or sl_pct > self.max_sl_pct:
                    structural_sl = entry * (1 - self.max_sl_pct / 100); sl_pct = self.max_sl_pct
            else:
                stops = [p["price"] for p in pivots if p["kind"] == "PIVOT_HIGH" and p["price"] > entry]
                structural_sl = stops[-1] if stops else entry * (1 + self.max_sl_pct / 100)
                sl_pct = (structural_sl - entry) / entry * 100
                if sl_pct < min_sl_pct:  # pivot demasiado cerca: ampliar a piso ATR
                    sl_pct = min(min_sl_pct, self.max_sl_pct)
                    structural_sl = entry * (1 + sl_pct / 100)
                if sl_pct <= 0 or sl_pct > self.max_sl_pct:
                    structural_sl = entry * (1 + self.max_sl_pct / 100); sl_pct = self.max_sl_pct

        # v11.1: filtro de RATIO riesgo/beneficio. TP1 debe ofrecer al menos
        # min_tp1_rr veces el riesgo. Si el primer objetivo estructural queda más
        # cerca que eso (ratio invertido, como el 0.68 que vimos), se descarta y
        # se reconstruye a min_tp1_rr × distancia-al-SL. No tiene sentido arriesgar
        # 0.62 para ganar 0.42.
        # v11.2 (fix): al empujar el TP1, los objetivos siguientes podían quedar
        # DETRÁS de él (el precio los tocaría antes que al primero), rompiendo la
        # secuencia y el tracking de parciales. Ahora se descartan los que quedan
        # por detrás y se reconstruyen escalonados a múltiplos crecientes de R.
        risk_dist = abs(entry - structural_sl)
        if risk_dist > 0 and selected:
            min_tp1_dist = self.min_tp1_rr * risk_dist
            first = selected[0]
            first_dist = abs(first["price"] - entry)
            if first_dist < min_tp1_dist:
                new_tp1 = entry + (min_tp1_dist if direction == "LONG" else -min_tp1_dist)
                selected[0] = {**first, "price": new_tp1, "kind": f"RR_{self.min_tp1_rr:g}R"}

                # Conservar sólo los objetivos que sigan estando MÁS LEJOS que el
                # nuevo TP1 (en la dirección del trade), y ordenarlos.
                kept = [selected[0]]
                for obj in selected[1:]:
                    dist = abs(obj["price"] - entry)
                    if dist > min_tp1_dist * 1.05:  # margen mínimo de separación
                        kept.append(obj)
                kept.sort(key=lambda x: abs(x["price"] - entry))

                # Si nos quedamos sin OBJ2/OBJ3, reconstruirlos por múltiplos de R
                # para no perder los parciales (2.5R y 4R son escalones sanos).
                target_count = min(3, len(selected))
                rr_steps = [self.min_tp1_rr, self.min_tp1_rr * 1.7, self.min_tp1_rr * 2.7]
                while len(kept) < target_count:
                    step = rr_steps[len(kept)]
                    dist = step * risk_dist
                    price = entry + (dist if direction == "LONG" else -dist)
                    kept.append({"price": price, "kind": f"RR_{step:.1f}R",
                                 "index": len(candles), "score": 1})
                selected = kept[:3]

        # Guardarraíl final: la secuencia de objetivos debe ser estrictamente
        # creciente en distancia desde la entrada. Si algo quedó desordenado
        # (por cualquier camino), se ordena y se eliminan duplicados cercanos.
        if selected:
            selected.sort(key=lambda x: abs(x["price"] - entry))
            deduped = [selected[0]]
            for obj in selected[1:]:
                prev_dist = abs(deduped[-1]["price"] - entry)
                cur_dist = abs(obj["price"] - entry)
                if cur_dist > prev_dist * 1.05:  # al menos 5% más lejos que el anterior
                    deduped.append(obj)
            selected = deduped

        reasons = [x["kind"].replace("_", " ") for x in selected]
        objectives = [x["price"] for x in selected]
        spread = _f(context.get("spread_percent"))
        depth = _f(context.get("depth_usdt"))
        ratio = _f(context.get("volume_ratio_5m"))
        auto_lev = self._auto_leverage(atr_pct, spread, depth, ratio)
        quality = min(100, sum(x["score"] for x in selected) * 8 + (10 if len(selected) >= 2 else 0))
        note = f"{len(objectives)} objetivo(s) real(es); ATR {atr_pct:.2f}% · volatilidad {volatility_pct:.2f}%"
        return ObjectivePlan("STRUCTURE_OBJECTIVES_V6_2", direction, len(objectives), objectives, reasons, structural_sl, sl_pct, auto_lev, volatility_pct, atr_pct, quality, note)
