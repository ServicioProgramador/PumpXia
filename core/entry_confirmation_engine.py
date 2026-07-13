from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Dict, List

from core.models import Candle


def _f(v: Any, default: float = 0.0) -> float:
    try:
        if v is None:
            return default
        return float(v)
    except Exception:
        return default


def _b(v: Any) -> bool:
    if isinstance(v, bool):
        return v
    return str(v or "").strip().lower() in {"1", "true", "yes", "si", "sí"}


def _unique(items: List[str]) -> List[str]:
    out: List[str] = []
    seen: set[str] = set()
    for item in items:
        key = str(item).strip().lower()
        if item and key not in seen:
            seen.add(key)
            out.append(str(item))
    return out


@dataclass
class EntryConfirmation:
    entry_status: str = "WATCH"
    entry_confirmed: bool = False
    entry_score: int = 0
    entry_reason: str = "sin confirmación de entrada"
    entry_blockers: str = ""
    entry_grade: str = "D"
    entry_smc_score: int = 0
    entry_market_score: int = 0
    entry_risk_penalty: int = 0

    def to_dict(self) -> Dict[str, object]:
        return asdict(self)


class EntryConfirmationEngine:
    """Confirmación v9.0: score no saturado, lados separados y gates SMC reales."""

    def __init__(self, cfg: dict | None = None):
        self.cfg = cfg or {}
        mode = str(self.cfg.get("mode", "balanced") or "balanced").lower().strip()
        profiles = self.cfg.get("profiles", {}) if isinstance(self.cfg.get("profiles", {}), dict) else {}
        if mode in profiles and isinstance(profiles[mode], dict):
            merged = dict(self.cfg)
            for key, value in profiles[mode].items():
                if isinstance(value, dict) and isinstance(merged.get(key), dict):
                    side = dict(merged.get(key, {})); side.update(value); merged[key] = side
                else:
                    merged[key] = value
            self.cfg = merged
        self.mode = mode
        self.enabled = bool(self.cfg.get("enabled", True))

    def confirm(
        self,
        candles: List[Candle],
        row_like: Dict[str, Any],
        smc: Dict[str, Any],
        btc_regime: str = "NEUTRAL",
    ) -> EntryConfirmation:
        if not self.enabled:
            direction = str(row_like.get("direction", "WATCH")).upper()
            return EntryConfirmation(
                entry_status=f"{direction}_CONFIRMED",
                entry_confirmed=direction in {"LONG", "SHORT"},
                entry_score=100,
                entry_grade="A+",
                entry_reason="entry_confirmation disabled",
            )
        if len(candles) < 30:
            return EntryConfirmation(entry_reason="histórico insuficiente")

        direction = str(row_like.get("direction", "WATCH") or "WATCH").upper()
        if direction not in {"LONG", "SHORT"}:
            return EntryConfirmation(entry_reason="sin dirección técnica")

        side = self.cfg.get("long" if direction == "LONG" else "short", {}) or {}
        reasons: List[str] = []
        blockers: List[str] = []
        market_score = 0
        smc_score = 0
        penalty = 0

        price = _f(row_like.get("last_price"), candles[-1].close)
        rsi = _f(row_like.get("rsi_14"), 50)
        ratio = _f(row_like.get("volume_ratio_5m"), 0)
        macd = _f(row_like.get("macd_hist"), 0)
        ch5 = _f(row_like.get("change_5m"), 0)
        ch15 = _f(row_like.get("change_15m"), 0)
        ch1h = _f(row_like.get("change_1h"), 0)
        vwap = _f(row_like.get("vwap"), 0)
        ema10 = _f(row_like.get("ema_10"), 0)
        ema55 = _f(row_like.get("ema_55"), 0)
        adx = _f(row_like.get("adx_14"), 0)
        pump_peak = _f(row_like.get("pump_peak_pct"), 0)

        smc_trend = str(smc.get("smc_trend", "RANGE") or "RANGE").upper()
        smc_bos = str(smc.get("smc_bos", "NONE") or "NONE").upper()
        smc_choch = str(smc.get("smc_choch", "NONE") or "NONE").upper()
        smc_sweep = str(smc.get("smc_sweep", "NONE") or "NONE").upper()
        smc_fvg = str(smc.get("smc_fvg", "NONE") or "NONE").upper()
        smc_alignment = int(_f(smc.get("smc_alignment_score"), 0))
        smc_quality = int(_f(smc.get("smc_quality_score"), 0))

        # Volumen 0-10: escala gradual, no todo/nada.
        min_ratio = _f(side.get("min_volume_ratio_5m", 1.5), 1.5)
        if direction == "SHORT" and pump_peak >= _f(side.get("post_pump_min_pump_peak_pct", 8), 8):
            min_ratio = min(min_ratio, _f(side.get("post_pump_min_volume_ratio_5m", 1), 1))
        volume_points = min(10, int(10 * ratio / max(min_ratio, 0.01)))
        market_score += volume_points
        if ratio >= min_ratio:
            reasons.append(f"volumen x{ratio:.2f}")
        elif _b(side.get("require_volume_confirmation", True)):
            blockers.append(f"volumen x{ratio:.2f} < {min_ratio:g}")

        # ADX 0-8.
        min_adx = _f(self.cfg.get("min_adx_for_trend", 18), 18)
        adx_points = min(8, int(8 * adx / max(min_adx, 1)))
        market_score += adx_points
        if adx >= min_adx:
            reasons.append(f"ADX {adx:.1f}")
        elif _b(side.get("use_adx_filter", True)):
            penalty += 5

        expected_btc = {"LONG": {"BULL", "NEUTRAL", "UNKNOWN"}, "SHORT": {"BEAR", "NEUTRAL", "UNKNOWN"}}
        if btc_regime in expected_btc[direction]:
            market_score += 8; reasons.append(f"BTC {btc_regime}")
        else:
            blockers.append(f"BTC {btc_regime} contra {direction}")

        if direction == "LONG":
            if price > vwap > 0: market_score += 8; reasons.append("sobre VWAP")
            elif _b(side.get("require_price_above_vwap", True)): blockers.append("precio bajo VWAP")
            if ema10 > ema55: market_score += 10; reasons.append("EMA10>EMA55")
            elif _b(side.get("require_ema10_above_ema55", True)): blockers.append("EMA10<=EMA55")
            if macd > 0: market_score += 7; reasons.append("MACD+")
            elif _b(side.get("require_macd_positive", True)): penalty += 7
            momentum_hits = sum([ch5 > 0, ch15 > 0, ch1h > 0])
            market_score += (0, 4, 8, 12)[momentum_hits]
            if momentum_hits >= 2: reasons.append(f"momentum {momentum_hits}/3 alcista")
            else: blockers.append("momentum LONG insuficiente")
            min_rsi, max_rsi = _f(side.get("min_rsi", 48), 48), _f(side.get("max_rsi", 70), 70)
            if min_rsi <= rsi <= max_rsi: market_score += 7; reasons.append(f"RSI {rsi:.1f}")
            else: penalty += 6
        else:
            if price < vwap and vwap > 0: market_score += 8; reasons.append("bajo VWAP")
            elif _b(side.get("require_price_below_vwap", True)): blockers.append("precio sobre VWAP")
            if ema10 < ema55: market_score += 10; reasons.append("EMA10<EMA55")
            elif _b(side.get("require_ema10_below_ema55", True)): blockers.append("EMA10>=EMA55")
            if macd < 0: market_score += 7; reasons.append("MACD-")
            elif _b(side.get("require_macd_negative", True)): penalty += 7
            momentum_hits = sum([ch5 < 0, ch15 < 0, ch1h < 0])
            market_score += (0, 4, 8, 12)[momentum_hits]
            if momentum_hits >= 2: reasons.append(f"momentum {momentum_hits}/3 bajista")
            else: blockers.append("momentum SHORT insuficiente")
            min_rsi, max_rsi = _f(side.get("min_rsi", 28), 28), _f(side.get("max_rsi", 68), 68)
            if pump_peak >= _f(side.get("post_pump_min_pump_peak_pct", 8), 8):
                min_rsi = min(min_rsi, _f(side.get("post_pump_min_rsi", 20), 20))
                max_rsi = max(max_rsi, _f(side.get("post_pump_max_rsi", 82), 82))
            if min_rsi <= rsi <= max_rsi: market_score += 7; reasons.append(f"RSI {rsi:.1f}")
            else: penalty += 5

        # SMC aporta hasta 30 puntos, pero sólo si hay estructura real.
        smc_score += min(18, int(round(smc_alignment * 0.18)))
        smc_score += min(8, int(round(smc_quality * 0.08)))
        aligned_bos = smc_bos == ("BULL" if direction == "LONG" else "BEAR")
        aligned_choch = smc_choch == ("BULL" if direction == "LONG" else "BEAR")
        aligned_sweep = smc_sweep == ("SELLSIDE" if direction == "LONG" else "BUYSIDE")
        aligned_fvg = smc_fvg == ("BULL" if direction == "LONG" else "BEAR")
        if aligned_bos: smc_score += 5; reasons.append(f"BOS {smc_bos}")
        if aligned_choch: smc_score += 7; reasons.append(f"CHoCH {smc_choch}")
        if aligned_sweep: smc_score += 5; reasons.append(f"sweep {smc_sweep}")
        if aligned_fvg: smc_score += 3; reasons.append(f"FVG {smc_fvg}")
        smc_score = min(30, smc_score)

        opposite_trend = (direction == "LONG" and smc_trend == "BEARISH") or (direction == "SHORT" and smc_trend == "BULLISH")
        has_reversal = aligned_choch or aligned_sweep
        if opposite_trend and not has_reversal:
            blockers.append(f"{direction} contra estructura {smc_trend}")
        if _b(smc.get("smc_rejection_risk")):
            blockers.append(str(smc.get("smc_reason") or "riesgo de rechazo"))
        if _b(smc.get("smc_late_entry")):
            penalty += 10

        # Objetivos y SL: desde v9 app calcula ObjectiveEngine antes de confirmar.
        objective_count = int(_f(row_like.get("objective_count"), 0))
        objective_sl = _f(row_like.get("objective_sl"), 0)
        objective_quality = int(_f(row_like.get("objective_quality"), 0))
        if objective_count >= 1:
            market_score += min(5, max(1, objective_quality // 20)); reasons.append(f"{objective_count} OBJ válidos")
        elif _b(side.get("require_valid_objective", True)):
            blockers.append("sin objetivo estructural válido")
        sl_correct = objective_sl > price if direction == "SHORT" else 0 < objective_sl < price
        if not sl_correct and _b(side.get("require_valid_sl", True)):
            blockers.append("SL estructural inválido")

        raw_score = max(0, min(100, market_score + smc_score - penalty))
        min_score = int(side.get("min_entry_score", self.cfg.get("min_entry_score", 70)))
        # v11: LONG y SHORT ahora exigen la MISMA calidad SMC. Antes el SHORT
        # pedía menos alineación (25 vs 40), lo que sesgaba el sistema a shortear
        # setups estructuralmente flojos (se veían señales con SMC 16 confirmadas).
        # El piso se sube: por debajo de ~35 de alineación la estructura Smart
        # Money no respalda la entrada, sin importar el score de mercado.
        min_smc_alignment = int(side.get("min_smc_alignment", self.cfg.get("min_smc_alignment", 35)))
        min_smc_quality = int(side.get("min_smc_quality", self.cfg.get("min_smc_quality", 28)))
        if smc_alignment < min_smc_alignment:
            blockers.append(f"SMC alineación {smc_alignment} < {min_smc_alignment}")
        if smc_quality < min_smc_quality:
            blockers.append(f"SMC calidad {smc_quality} < {min_smc_quality}")

        # v11.1: COHERENCIA DE ZONA (regla SMC de manual, corregida).
        # Se short-ea desde PREMIUM/EQUILIBRIUM y se long-uea desde
        # DISCOUNT/EQUILIBRIUM. Un SHORT en discount profundo es pelearse con el
        # smart money — y OJO: un CHoCH bajista en discount NO lo rescata, es
        # justamente la trampa (ruptura bajista para cazar liquidez antes de
        # subir). El CHoCH válido para short nace en premium. Por eso la zona
        # manda por sobre el CHoCH: bloqueo duro de los extremos incoherentes.
        smc_zone = str(smc.get("smc_zone", "MID") or "MID").upper()
        pd_pct = _f(smc.get("smc_premium_discount_pct"), 50.0)
        if _b(side.get("require_zone_coherence", self.cfg.get("require_zone_coherence", True))):
            deep_discount = pd_pct <= 35.0
            deep_premium = pd_pct >= 65.0
            if direction == "SHORT" and deep_discount:
                blockers.append(f"SHORT en discount ({pd_pct:.0f}%): contra smart money")
            if direction == "LONG" and deep_premium:
                blockers.append(f"LONG en premium ({pd_pct:.0f}%): contra smart money")

        blockers = _unique(blockers)
        max_blockers = int(side.get("max_blockers_for_confirmed", self.cfg.get("max_blockers_for_confirmed", 0)))
        confirmed = raw_score >= min_score and len(blockers) <= max_blockers
        if confirmed:
            status = f"{direction}_CONFIRMED"
        elif _b(smc.get("smc_late_entry")):
            status = f"{direction}_LATE_ENTRY"
        elif _b(smc.get("smc_rejection_risk")):
            status = f"{direction}_REJECTION_RISK"
        else:
            status = f"{direction}_WATCH"

        grade = "A+" if raw_score >= 90 else "A" if raw_score >= 82 else "B" if raw_score >= 72 else "C" if raw_score >= 62 else "D"
        thesis = str(smc.get("smc_thesis") or "").strip()
        if thesis and thesis != "Sin confluencia SMC suficiente":
            reasons.insert(0, thesis)
        return EntryConfirmation(
            entry_status=status,
            entry_confirmed=confirmed,
            entry_score=int(raw_score),
            entry_reason=" · ".join(_unique(reasons)[:10]) or "sin confirmaciones suficientes",
            entry_blockers=" · ".join(blockers)[:900],
            entry_grade=grade,
            entry_smc_score=int(smc_score),
            entry_market_score=int(market_score),
            entry_risk_penalty=int(penalty),
        )
