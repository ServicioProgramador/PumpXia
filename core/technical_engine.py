from __future__ import annotations

from dataclasses import dataclass, asdict
from datetime import datetime, timezone, timedelta
from typing import Dict, List, Tuple

from core.models import Candle


def _pct(old: float, new: float) -> float:
    if old <= 0:
        return 0.0
    return (new - old) / old * 100.0


def _ema(values: List[float], period: int) -> float:
    if not values:
        return 0.0
    if len(values) < period:
        # EMA parcial: útil para radar, pero no la tratamos como señal fuerte.
        period = max(1, len(values))
    k = 2 / (period + 1)
    ema = values[0]
    for v in values[1:]:
        ema = v * k + ema * (1 - k)
    return ema


def _rsi(values: List[float], period: int = 14) -> float:
    if len(values) < period + 1:
        return 50.0
    gains = []
    losses = []
    recent = values[-(period + 1):]
    for i in range(1, len(recent)):
        diff = recent[i] - recent[i - 1]
        gains.append(max(diff, 0.0))
        losses.append(abs(min(diff, 0.0)))
    avg_gain = sum(gains) / period
    avg_loss = sum(losses) / period
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100 - (100 / (1 + rs))


def _macd(values: List[float]) -> Tuple[float, float, float]:
    if len(values) < 35:
        return 0.0, 0.0, 0.0
    # MACD estándar 12/26/9. Calculamos serie simple de hist para señal.
    macd_series: List[float] = []
    for i in range(26, len(values) + 1):
        sub = values[:i]
        macd_series.append(_ema(sub, 12) - _ema(sub, 26))
    macd_line = macd_series[-1]
    signal = _ema(macd_series, 9)
    hist = macd_line - signal
    return macd_line, signal, hist



def _adx(candles: List[Candle], period: int = 14) -> float:
    if len(candles) < period + 2:
        return 0.0
    trs: List[float] = []
    plus_dm: List[float] = []
    minus_dm: List[float] = []
    recent = candles[-(period + 1):]
    for i in range(1, len(recent)):
        cur = recent[i]
        prev = recent[i - 1]
        tr = max(cur.high - cur.low, abs(cur.high - prev.close), abs(cur.low - prev.close))
        up = cur.high - prev.high
        down = prev.low - cur.low
        trs.append(max(0.0, tr))
        plus_dm.append(up if up > down and up > 0 else 0.0)
        minus_dm.append(down if down > up and down > 0 else 0.0)
    atr = sum(trs) / period if trs else 0.0
    if atr <= 0:
        return 0.0
    pdi = 100 * (sum(plus_dm) / period) / atr
    mdi = 100 * (sum(minus_dm) / period) / atr
    denom = pdi + mdi
    if denom <= 0:
        return 0.0
    dx = abs(pdi - mdi) / denom * 100
    return max(0.0, min(100.0, dx))

def _vwap(candles: List[Candle], lookback: int = 120) -> float:
    window = candles[-lookback:] if len(candles) > lookback else candles
    pv = 0.0
    vol = 0.0
    for c in window:
        typical = (c.high + c.low + c.close) / 3
        # Preferimos base_vol para cantidad. Si no viene, aproximamos con quote_vol/precio.
        qty = c.base_vol if getattr(c, "base_vol", 0.0) > 0 else (c.quote_vol / typical if typical > 0 else 0.0)
        pv += typical * qty
        vol += qty
    return pv / vol if vol > 0 else 0.0


def _wick_pct(c: Candle) -> Tuple[float, float]:
    body_top = max(c.open, c.close)
    body_bottom = min(c.open, c.close)
    upper = ((c.high - body_top) / body_top * 100.0) if body_top > 0 else 0.0
    lower = ((body_bottom - c.low) / body_bottom * 100.0) if body_bottom > 0 else 0.0
    return max(0.0, upper), max(0.0, lower)


def _swing_points(candles: List[Candle], left_right: int = 2) -> Tuple[List[int], List[int]]:
    highs: List[int] = []
    lows: List[int] = []
    if len(candles) < left_right * 2 + 3:
        return highs, lows
    for i in range(left_right, len(candles) - left_right):
        h = candles[i].high
        l = candles[i].low
        if all(h >= candles[j].high for j in range(i - left_right, i + left_right + 1) if j != i):
            highs.append(i)
        if all(l <= candles[j].low for j in range(i - left_right, i + left_right + 1) if j != i):
            lows.append(i)
    return highs, lows


def _structure(candles: List[Candle]) -> Dict[str, object]:
    highs, lows = _swing_points(candles[-80:], 2)
    window = candles[-80:]
    out: Dict[str, object] = {
        "bos_bullish": False,
        "bos_bearish": False,
        "choch_bullish": False,
        "choch_bearish": False,
        "last_swing_high": 0.0,
        "last_swing_low": 0.0,
        "structure_label": "RANGO",
        "breakout_high": False,
        "breakdown_low": False,
    }
    if not window:
        return out
    close = window[-1].close
    last_high = window[highs[-1]].high if highs else max(c.high for c in window[:-1] or window)
    last_low = window[lows[-1]].low if lows else min(c.low for c in window[:-1] or window)
    out["last_swing_high"] = last_high
    out["last_swing_low"] = last_low
    out["breakout_high"] = close > last_high if last_high > 0 else False
    out["breakdown_low"] = close < last_low if last_low > 0 else False

    if len(highs) >= 2 and len(lows) >= 2:
        h1, h2 = window[highs[-2]].high, window[highs[-1]].high
        l1, l2 = window[lows[-2]].low, window[lows[-1]].low
        if h2 > h1 and l2 > l1:
            out["structure_label"] = "HH/HL alcista"
        elif h2 < h1 and l2 < l1:
            out["structure_label"] = "LH/LL bajista"
    out["bos_bullish"] = bool(out["breakout_high"])
    out["bos_bearish"] = bool(out["breakdown_low"])

    # CHoCH aproximado: venía estructura opuesta y rompe swing reciente.
    out["choch_bullish"] = out["structure_label"] == "LH/LL bajista" and bool(out["breakout_high"])
    out["choch_bearish"] = out["structure_label"] == "HH/HL alcista" and bool(out["breakdown_low"])
    return out


def _fvg(candles: List[Candle]) -> Tuple[bool, bool]:
    # FVG básico de 3 velas: gap entre high/low de vela i-2 y vela i.
    if len(candles) < 3:
        return False, False
    a, _, c = candles[-3], candles[-2], candles[-1]
    bullish = c.low > a.high
    bearish = c.high < a.low
    return bullish, bearish


def _volume_exhaustion(candles: List[Candle]) -> bool:
    if len(candles) < 30:
        return False
    vols = [c.quote_vol for c in candles]
    impulse = max(vols[-30:-5] or [0])
    recent = sum(vols[-5:]) / 5
    # Precio cerca de extremo con volumen reciente bastante menor al impulso.
    return impulse > 0 and recent < impulse * 0.45


def _argentina_dt_from_ms(ts: int) -> datetime:
    """Convierte timestamp Bitunix a Argentina UTC-3. Acepta segundos o milisegundos."""
    try:
        ts = int(ts)
    except Exception:
        return datetime.fromtimestamp(0, tz=timezone.utc).astimezone(timezone(timedelta(hours=-3)))
    # Bitunix suele devolver milisegundos. Si parece segundos, ajustamos.
    if ts > 10_000_000_000:
        sec = ts / 1000.0
    else:
        sec = float(ts)
    return datetime.fromtimestamp(sec, tz=timezone.utc).astimezone(timezone(timedelta(hours=-3)))


def _session_from_arg_hour(hour: int) -> str:
    """Sesión operativa aproximada usando horario Argentina. Crypto opera 24/7; esto es etiqueta contextual."""
    if 21 <= hour or hour < 4:
        return "ASIA"
    if 4 <= hour < 9:
        return "EUROPA"
    if 9 <= hour < 13:
        return "EUROPA/NY"
    if 13 <= hour < 18:
        return "NY"
    return "ASIA PRE/ROTACIÓN"


def _pump_peak(candles: List[Candle]) -> Dict[str, object]:
    """Detecta el mayor impulso alcista dentro de ventanas 1m/5m/15m/60m.

    pct se calcula de precio inicial a high máximo de la ventana. Sirve para responder:
    '¿a qué hora ARG apareció el pump fuerte?'
    """
    out: Dict[str, object] = {
        "pump_peak_pct": 0.0,
        "pump_peak_window": "N/D",
        "pump_peak_time_utc": "",
        "pump_peak_time_arg": "",
        "pump_peak_session": "N/D",
        "pump_peak_note": "sin pump extremo detectado en histórico cargado",
    }
    if not candles:
        return out
    windows = [1, 5, 15, 60]
    best_pct = -999999.0
    best_idx = len(candles) - 1
    best_win = 1
    for win in windows:
        if len(candles) < win:
            continue
        for end in range(win - 1, len(candles)):
            start = end - win + 1
            start_price = candles[start].open if win == 1 else candles[start].close
            if start_price <= 0:
                continue
            high = max(c.high for c in candles[start:end + 1])
            pct = (high - start_price) / start_price * 100.0
            if pct > best_pct:
                best_pct = pct
                best_idx = end
                best_win = win
    if best_pct <= -999998:
        return out
    dt_arg = _argentina_dt_from_ms(getattr(candles[best_idx], "time", 0))
    dt_utc = dt_arg.astimezone(timezone.utc)
    session = _session_from_arg_hour(dt_arg.hour)
    out.update({
        "pump_peak_pct": round(max(0.0, best_pct), 2),
        "pump_peak_window": f"{best_win}m",
        "pump_peak_time_utc": dt_utc.strftime("%Y-%m-%d %H:%M:%S UTC"),
        "pump_peak_time_arg": dt_arg.strftime("%Y-%m-%d %H:%M:%S ARG"),
        "pump_peak_session": session,
        "pump_peak_note": f"PumpPeak: {dt_arg.strftime('%H:%M')} ARG · {max(0.0, best_pct):.2f}% · {session} · ventana {best_win}m",
    })
    return out


@dataclass
class TechnicalSnapshot:
    rsi_14: float = 50.0
    macd: float = 0.0
    macd_signal: float = 0.0
    macd_hist: float = 0.0
    ema_9: float = 0.0
    ema_21: float = 0.0
    ema_10: float = 0.0
    ema_55: float = 0.0
    ema_200: float = 0.0
    adx_14: float = 0.0
    vwap: float = 0.0
    price_vs_vwap_pct: float = 0.0
    price_vs_ema9_pct: float = 0.0
    upper_wick_pct: float = 0.0
    lower_wick_pct: float = 0.0
    pullback_from_high_pct: float = 0.0
    breakout_high: bool = False
    breakdown_low: bool = False
    bos_bullish: bool = False
    bos_bearish: bool = False
    choch_bullish: bool = False
    choch_bearish: bool = False
    fvg_bullish: bool = False
    fvg_bearish: bool = False
    liquidity_sweep_high: bool = False
    liquidity_sweep_low: bool = False
    volume_exhaustion: bool = False
    structure_label: str = "RANGO"
    pump_score: int = 0
    exhaustion_score: int = 0
    structure_score: int = 0
    long_votes: int = 0
    short_votes: int = 0
    direction: str = "WATCH"
    confidence: int = 0
    technical_reason: str = "sin confirmación técnica suficiente"
    pump_peak_pct: float = 0.0
    pump_peak_window: str = "N/D"
    pump_peak_time_utc: str = ""
    pump_peak_time_arg: str = ""
    pump_peak_session: str = "N/D"
    pump_peak_note: str = "sin pump extremo detectado"

    def to_dict(self) -> Dict[str, object]:
        return asdict(self)


class TechnicalEngine:
    def __init__(self, cfg: dict | None = None):
        self.cfg = cfg or {}

    def analyze(self, candles: List[Candle]) -> TechnicalSnapshot:
        if len(candles) < 20:
            return TechnicalSnapshot(technical_reason="histórico insuficiente")
        closes = [c.close for c in candles]
        last = candles[-1]
        price = last.close
        ema9 = _ema(closes, 9)
        ema21 = _ema(closes, 21)
        ema10 = _ema(closes, 10)
        ema55 = _ema(closes, 55)
        ema200 = _ema(closes, 200) if len(closes) >= 80 else 0.0
        adx14 = _adx(candles, 14)
        rsi = _rsi(closes, 14)
        macd_line, macd_signal, macd_hist = _macd(closes)
        vwap = _vwap(candles, 120)
        upper, lower = _wick_pct(last)
        recent = candles[-120:] if len(candles) >= 120 else candles
        high = max(c.high for c in recent)
        low = min(c.low for c in recent)
        pullback = ((high - price) / high * 100.0) if high > 0 else 0.0
        bullish_fvg, bearish_fvg = _fvg(candles)
        st = _structure(candles)
        vol_ex = _volume_exhaustion(candles)
        peak = _pump_peak(candles)

        prev_high = max(c.high for c in candles[-30:-1]) if len(candles) >= 31 else high
        prev_low = min(c.low for c in candles[-30:-1]) if len(candles) >= 31 else low
        sweep_high = last.high > prev_high and price < prev_high
        sweep_low = last.low < prev_low and price > prev_low

        ch5 = _pct(candles[-6].close, price) if len(candles) > 6 else 0.0
        ch15 = _pct(candles[-16].close, price) if len(candles) > 16 else 0.0
        ch60 = _pct(candles[-61].close, price) if len(candles) > 61 else 0.0

        pump_score = int(min(100, max(abs(ch5) * 8, abs(ch15) * 4, abs(ch60) * 1.8)))
        exhaustion_score = 0
        if upper >= 1.2:
            exhaustion_score += 20
        if pullback >= 3:
            exhaustion_score += 20
        if rsi > 70 and ch5 < 0:
            exhaustion_score += 15
        if macd_hist < 0:
            exhaustion_score += 15
        if vol_ex:
            exhaustion_score += 20
        if sweep_high:
            exhaustion_score += 10
        exhaustion_score = min(100, exhaustion_score)

        structure_score = 0
        if st.get("bos_bullish") or st.get("bos_bearish"):
            structure_score += 30
        if st.get("choch_bullish") or st.get("choch_bearish"):
            structure_score += 35
        if bullish_fvg or bearish_fvg:
            structure_score += 15
        if "alcista" in str(st.get("structure_label")) or "bajista" in str(st.get("structure_label")):
            structure_score += 20
        structure_score = min(100, structure_score)

        long_reasons: List[str] = []
        short_reasons: List[str] = []
        long_votes = 0
        short_votes = 0

        def lv(cond: bool, msg: str, weight: int = 1) -> None:
            nonlocal long_votes
            if cond:
                long_votes += weight
                long_reasons.append(msg)

        def sv(cond: bool, msg: str, weight: int = 1) -> None:
            nonlocal short_votes
            if cond:
                short_votes += weight
                short_reasons.append(msg)

        lv(price > vwap > 0, "precio sobre VWAP")
        sv(price < vwap if vwap > 0 else False, "precio bajo VWAP")
        lv(ema9 > ema21, "EMA9 sobre EMA21")
        sv(ema9 < ema21, "EMA9 bajo EMA21")
        lv(ema10 > ema55, "EMA10 sobre EMA55")
        sv(ema10 < ema55, "EMA10 bajo EMA55")
        lv(ema200 > 0 and price > ema200, "precio sobre EMA200")
        sv(ema200 > 0 and price < ema200, "precio bajo EMA200")
        lv(rsi >= 52 and rsi < 75, f"RSI favorable {rsi:.0f}")
        sv(rsi <= 48 or (rsi > 70 and ch5 < 0), f"RSI bajista/saliendo de sobrecompra {rsi:.0f}")
        lv(macd_hist > 0, "MACD histograma positivo")
        sv(macd_hist < 0, "MACD histograma negativo")
        lv(ch5 > 0 and ch15 > 0 and ch60 > 0, "momentum 5m/15m/1h alcista", 2)
        sv(ch5 < 0 and ch15 < 0 and ch60 < 0, "momentum 5m/15m/1h bajista", 2)
        lv(bool(st.get("bos_bullish")), "BOS alcista")
        sv(bool(st.get("bos_bearish")), "BOS bajista")
        lv(bool(st.get("choch_bullish")), "CHoCH alcista probable", 2)
        sv(bool(st.get("choch_bearish")), "CHoCH bajista probable", 2)
        lv(sweep_low and lower > upper, "sweep de sellside + mecha inferior")
        sv(sweep_high and upper > lower, "sweep de buyside + mecha superior")
        lv(bullish_fvg, "FVG alcista básico")
        sv(bearish_fvg, "FVG bajista básico")
        sv(upper >= 1.2 and pullback >= 2.0, f"mecha superior {upper:.1f}% + pullback {pullback:.1f}%")
        lv(lower >= 1.2 and ch5 > 0, f"mecha inferior {lower:.1f}% con recuperación")
        sv(vol_ex and pullback >= 2.0, "agotamiento de volumen tras impulso")

        direction = "WATCH"
        reasons = ["sin confirmación técnica suficiente"]
        max_votes = max(long_votes, short_votes, 1)
        confidence = int(min(95, 35 + max_votes * 7 + max(pump_score, exhaustion_score, structure_score) * 0.18))

        # PumpXia v4.6 · Post-pump short override.
        # Caso buscado: una cripto hizo un PumpPeak fuerte en 15/60m, pero el impulso ya
        # empezó a fallar en los minutos recientes. Antes podía quedar como LONG_LATE_ENTRY;
        # ahora se reclasifica como SHORT watch/confirmable para estudiar el dump post-pump.
        peak_pct = float(peak.get("pump_peak_pct", 0.0) or 0.0)
        post_cfg = self.cfg.get("post_pump_short", {}) if isinstance(self.cfg, dict) else {}
        post_enabled = bool(post_cfg.get("enabled", True))
        post_min_peak = float(post_cfg.get("min_pump_peak_pct", 8.0))
        post_min_1h = float(post_cfg.get("min_1h_change_pct", 6.0))
        post_recent_negative = bool(post_cfg.get("require_recent_negative", True))
        post_min_pullback = float(post_cfg.get("min_pullback_from_high_pct", 1.0))
        recent_flip = (ch5 < 0) or ((ch15 < 0) and ch5 <= 0) or (macd_hist < 0 and ch5 <= 0)
        pump_context = peak_pct >= post_min_peak or ch60 >= post_min_1h
        pullback_ok = pullback >= post_min_pullback or ch5 < 0 or upper >= 0.8 or sweep_high
        post_pump_short = post_enabled and pump_context and pullback_ok and (recent_flip or not post_recent_negative)

        if post_pump_short:
            direction = "SHORT"
            reasons = [
                f"post-pump short: PumpPeak {peak_pct:.2f}%",
                f"impulso 1h {ch60:+.2f}%",
                f"5m {ch5:+.2f}% indica enfriamiento",
            ]
            if pullback > 0:
                reasons.append(f"pullback desde high {pullback:.2f}%")
            if macd_hist < 0:
                reasons.append("MACD histograma negativo")
            if upper >= 0.8:
                reasons.append(f"mecha superior {upper:.2f}%")
            if vol_ex:
                reasons.append("agotamiento de volumen tras impulso")
            confidence = int(min(95, max(confidence, 70 + min(20, peak_pct * 0.8) + min(10, max(0, -ch5) * 2))))
        elif short_votes >= long_votes + 2 and short_votes >= 4:
            direction = "SHORT"
            reasons = short_reasons[:8]
        elif long_votes >= short_votes + 2 and long_votes >= 4:
            direction = "LONG"
            reasons = long_reasons[:8]
        else:
            confidence = min(confidence, 55)

        return TechnicalSnapshot(
            rsi_14=round(rsi, 2), macd=macd_line, macd_signal=macd_signal, macd_hist=macd_hist,
            ema_9=ema9, ema_21=ema21, ema_10=ema10, ema_55=ema55, ema_200=ema200, adx_14=round(adx14, 2), vwap=vwap,
            price_vs_vwap_pct=_pct(vwap, price) if vwap > 0 else 0.0,
            price_vs_ema9_pct=_pct(ema9, price) if ema9 > 0 else 0.0,
            upper_wick_pct=upper, lower_wick_pct=lower, pullback_from_high_pct=pullback,
            breakout_high=bool(st.get("breakout_high")), breakdown_low=bool(st.get("breakdown_low")),
            bos_bullish=bool(st.get("bos_bullish")), bos_bearish=bool(st.get("bos_bearish")),
            choch_bullish=bool(st.get("choch_bullish")), choch_bearish=bool(st.get("choch_bearish")),
            fvg_bullish=bullish_fvg, fvg_bearish=bearish_fvg,
            liquidity_sweep_high=sweep_high, liquidity_sweep_low=sweep_low,
            volume_exhaustion=vol_ex, structure_label=str(st.get("structure_label")),
            pump_score=pump_score, exhaustion_score=exhaustion_score, structure_score=structure_score,
            long_votes=long_votes, short_votes=short_votes, direction=direction, confidence=confidence,
            technical_reason="; ".join(reasons),
            pump_peak_pct=float(peak.get("pump_peak_pct", 0.0)),
            pump_peak_window=str(peak.get("pump_peak_window", "N/D")),
            pump_peak_time_utc=str(peak.get("pump_peak_time_utc", "")),
            pump_peak_time_arg=str(peak.get("pump_peak_time_arg", "")),
            pump_peak_session=str(peak.get("pump_peak_session", "N/D")),
            pump_peak_note=str(peak.get("pump_peak_note", "sin pump extremo detectado")),
        )
