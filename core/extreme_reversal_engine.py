from __future__ import annotations

import csv
import json
import math
import time
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable


def _f(value: Any, default: float = 0.0) -> float:
    try:
        out = float(value)
        if math.isnan(out) or math.isinf(out):
            return default
        return out
    except Exception:
        return default


def _pct(old: float, new: float) -> float:
    old = _f(old)
    new = _f(new)
    if old <= 0:
        return 0.0
    return (new - old) / old * 100.0


def _change(candles: list[Any], bars: int) -> float:
    if len(candles) <= bars:
        return 0.0
    return _pct(_f(candles[-bars - 1].close), _f(candles[-1].close))


def _rsi(closes: list[float], period: int = 14) -> float:
    if len(closes) <= period:
        return 50.0
    gains = 0.0
    losses = 0.0
    for a, b in zip(closes[-period - 1:-1], closes[-period:]):
        d = b - a
        if d >= 0:
            gains += d
        else:
            losses += -d
    if losses <= 0:
        return 100.0 if gains > 0 else 50.0
    rs = (gains / period) / (losses / period)
    return 100.0 - (100.0 / (1.0 + rs))


def _volume_ratio(candles: list[Any], recent: int = 5, baseline: int = 60) -> float:
    if len(candles) < recent + 10:
        return 0.0
    r = candles[-recent:]
    b = candles[-baseline - recent:-recent] if len(candles) > baseline + recent else candles[:-recent]
    if not b:
        return 0.0
    ra = sum(_f(getattr(x, "quote_vol", 0.0)) for x in r) / max(1, len(r))
    ba = sum(_f(getattr(x, "quote_vol", 0.0)) for x in b) / max(1, len(b))
    return ra / ba if ba > 0 else 0.0


def _pivot_points(candles: list[Any], left: int = 2, right: int = 2) -> tuple[list[tuple[int, float]], list[tuple[int, float]]]:
    highs: list[tuple[int, float]] = []
    lows: list[tuple[int, float]] = []
    if len(candles) < left + right + 3:
        return highs, lows
    for i in range(left, len(candles) - right):
        h = _f(candles[i].high)
        l = _f(candles[i].low)
        if h >= max(_f(candles[j].high) for j in range(i-left, i+right+1)):
            highs.append((i, h))
        if l <= min(_f(candles[j].low) for j in range(i-left, i+right+1)):
            lows.append((i, l))
    return highs, lows


def _wick_stats(candle: Any) -> tuple[float, float]:
    o = _f(candle.open)
    c = _f(candle.close)
    h = _f(candle.high)
    l = _f(candle.low)
    body_top = max(o, c)
    body_bottom = min(o, c)
    base = c if c > 0 else max(h, 1e-12)
    upper = max(0.0, h - body_top) / base * 100.0
    lower = max(0.0, body_bottom - l) / base * 100.0
    return upper, lower


def _unique_reasons(items: Iterable[str], limit: int = 6) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in items:
        text = str(raw or "").strip()
        key = text.upper()
        if not text or key in seen:
            continue
        seen.add(key)
        out.append(text)
        if len(out) >= limit:
            break
    return out


@dataclass
class RankingSignal:
    alert_id: str
    timestamp_utc: str
    symbol: str
    ranking_group: str
    rank: int
    change_24h: float
    last_price: float
    quote_volume_24h: float
    distance_high_24h_pct: float
    distance_low_24h_pct: float
    scenario: str
    direction: str
    reversal_score: int
    continuation_score: int
    change_5m: float
    change_15m: float
    change_1h: float
    rsi_14: float
    volume_ratio_5m: float
    pullback_from_recent_high_pct: float
    rebound_from_recent_low_pct: float
    structure: str
    reasons: str
    severity: str
    popup: bool
    telegram: bool
    is_new_listing: bool = False


class ExtremeReversalEngine:
    """Contexto de rankings y agotamiento/reversión para PumpXia.

    No abre operaciones. Prioriza símbolos extremos y confirma señales de
    agotamiento con momentum, pivots, mechas, volumen y distancia a extremos.
    """

    def __init__(self, cfg: dict | None = None):
        self.cfg = cfg or {}

    def rank_universe(self, ticker_map: dict[str, Any], top_n: int = 25) -> dict[str, list[str]]:
        rows: list[tuple[str, float, float]] = []
        for symbol, ticker in ticker_map.items():
            last = _f(getattr(ticker, "last_price", 0.0))
            open24 = _f(getattr(ticker, "open_24h", 0.0))
            vol = _f(getattr(ticker, "quote_vol_24h", 0.0))
            if last <= 0 or open24 <= 0:
                continue
            rows.append((symbol, _pct(open24, last), vol))
        gainers = [x[0] for x in sorted(rows, key=lambda x: x[1], reverse=True)[:top_n]]
        losers = [x[0] for x in sorted(rows, key=lambda x: x[1])[:top_n]]
        volume = [x[0] for x in sorted(rows, key=lambda x: x[2], reverse=True)[:top_n]]
        return {"GAINERS": gainers, "LOSERS": losers, "VOLUME": volume}

    def analyze(self, symbol: str, ticker: Any, candles: list[Any], ranking_group: str, rank: int, is_new_listing: bool = False) -> RankingSignal:
        last = _f(getattr(ticker, "last_price", 0.0)) or (_f(candles[-1].close) if candles else 0.0)
        open24 = _f(getattr(ticker, "open_24h", 0.0))
        high24 = _f(getattr(ticker, "high_24h", 0.0))
        low24 = _f(getattr(ticker, "low_24h", 0.0))
        vol24 = _f(getattr(ticker, "quote_vol_24h", 0.0))
        ch24 = _pct(open24, last)
        ch5 = _change(candles, 5)
        ch15 = _change(candles, 15)
        ch60 = _change(candles, 60)
        closes = [_f(x.close) for x in candles]
        rsi = _rsi(closes)
        vr = _volume_ratio(candles)
        recent = candles[-60:] if len(candles) >= 60 else candles
        recent_high = max((_f(x.high) for x in recent), default=last)
        recent_low = min((_f(x.low) for x in recent), default=last)
        pullback = max(0.0, _pct(recent_high, last) * -1.0) if recent_high > 0 else 0.0
        rebound = max(0.0, _pct(recent_low, last)) if recent_low > 0 else 0.0
        up_wick, low_wick = _wick_stats(candles[-1]) if candles else (0.0, 0.0)
        highs, lows = _pivot_points(candles[-100:] if len(candles) > 100 else candles)
        lower_high = len(highs) >= 2 and highs[-1][1] < highs[-2][1]
        higher_low = len(lows) >= 2 and lows[-1][1] > lows[-2][1]
        lower_low = len(lows) >= 2 and lows[-1][1] < lows[-2][1]
        higher_high = len(highs) >= 2 and highs[-1][1] > highs[-2][1]

        short_score = 0
        long_score = 0
        short_reasons: list[str] = []
        long_reasons: list[str] = []

        # Base por expansión extrema, escalonada para no confundir ranking con entrada.
        if ch24 >= 15: short_score += 12; short_reasons.append(f"Top gainer {ch24:+.1f}%")
        if ch24 >= 30: short_score += 10
        if ch24 >= 60: short_score += 10
        if ch24 >= 100: short_score += 12; short_reasons.append("Expansión extrema 24h")
        if ch24 >= 300: short_score += 8
        if ch24 <= -15: long_score += 12; long_reasons.append(f"Top loser {ch24:+.1f}%")
        if ch24 <= -30: long_score += 10
        if ch24 <= -60: long_score += 10
        if ch24 <= -80: long_score += 12; long_reasons.append("Capitulación extrema 24h")

        # Confirmaciones de agotamiento/reversión.
        if pullback >= 1.0: short_score += 12; short_reasons.append(f"Retroceso desde high {pullback:.1f}%")
        if ch5 < 0 and ch15 < 0: short_score += 14; short_reasons.append("Momentum 5m/15m giró bajista")
        elif ch5 < 0: short_score += 6
        if lower_high: short_score += 14; short_reasons.append("LH confirmado")
        if lower_low: short_score += 8; short_reasons.append("LL reciente")
        if up_wick >= 0.4: short_score += 8; short_reasons.append("Rechazo/mecha superior")
        if rsi >= 75: short_score += 8; short_reasons.append(f"RSI extendido {rsi:.0f}")
        if vr >= 2.0 and ch5 < 0: short_score += 8; short_reasons.append(f"Volumen de giro x{vr:.1f}")

        if rebound >= 1.0: long_score += 12; long_reasons.append(f"Rebote desde low {rebound:.1f}%")
        if ch5 > 0 and ch15 > 0: long_score += 14; long_reasons.append("Momentum 5m/15m giró alcista")
        elif ch5 > 0: long_score += 6
        if higher_low: long_score += 14; long_reasons.append("HL confirmado")
        if higher_high: long_score += 8; long_reasons.append("HH reciente")
        if low_wick >= 0.4: long_score += 8; long_reasons.append("Rechazo/mecha inferior")
        if rsi <= 25: long_score += 8; long_reasons.append(f"RSI sobrevendido {rsi:.0f}")
        if vr >= 2.0 and ch5 > 0: long_score += 8; long_reasons.append(f"Volumen de giro x{vr:.1f}")

        if ranking_group == "GAINERS": short_score += max(0, 12 - min(rank, 12))
        if ranking_group == "LOSERS": long_score += max(0, 12 - min(rank, 12))
        if is_new_listing:
            # Contexto, nunca una ventaja automática de entrada.
            short_reasons.append("Contrato nuevo: riesgo elevado")
            long_reasons.append("Contrato nuevo: riesgo elevado")
            short_score = max(0, short_score - 8)
            long_score = max(0, long_score - 8)

        if short_score >= long_score:
            direction = "SHORT"
            score = min(100, short_score)
            cont = min(100, max(0, 55 + int(ch5 + ch15) * 2 - pullback * 3))
            reasons = _unique_reasons(short_reasons)
            structure = "LH/LL" if lower_high or lower_low else "GIRO PENDIENTE"
            scenario = "TOP_GAINER_EXHAUSTION_SHORT"
        else:
            direction = "LONG"
            score = min(100, long_score)
            cont = min(100, max(0, 55 - int(ch5 + ch15) * 2 - rebound * 3))
            reasons = _unique_reasons(long_reasons)
            structure = "HL/HH" if higher_low or higher_high else "GIRO PENDIENTE"
            scenario = "TOP_LOSER_CAPITULATION_LONG"

        panel_min = int(self.cfg.get("panel_min_score", 65))
        popup_min = int(self.cfg.get("popup_min_score", 86))
        critical_min = int(self.cfg.get("critical_min_score", 94))
        severity = "CRITICAL" if score >= critical_min else ("HIGH" if score >= popup_min else ("WATCH" if score >= panel_min else "INFO"))
        now = datetime.now(timezone.utc).isoformat()
        aid = f"{symbol}:{direction}:{int(time.time() // 1200)}"
        return RankingSignal(
            alert_id=aid,
            timestamp_utc=now,
            symbol=symbol,
            ranking_group=ranking_group,
            rank=rank,
            change_24h=ch24,
            last_price=last,
            quote_volume_24h=vol24,
            distance_high_24h_pct=max(0.0, (high24-last)/last*100.0) if high24 > 0 and last > 0 else 0.0,
            distance_low_24h_pct=max(0.0, (last-low24)/last*100.0) if low24 > 0 and last > 0 else 0.0,
            scenario=scenario,
            direction=direction,
            reversal_score=score,
            continuation_score=cont,
            change_5m=ch5,
            change_15m=ch15,
            change_1h=ch60,
            rsi_14=rsi,
            volume_ratio_5m=vr,
            pullback_from_recent_high_pct=pullback,
            rebound_from_recent_low_pct=rebound,
            structure=structure,
            reasons=" | ".join(reasons),
            severity=severity,
            popup=score >= popup_min,
            telegram=score >= critical_min,
            is_new_listing=is_new_listing,
        )


def load_json(path: str | Path, default: Any) -> Any:
    p = Path(path)
    try:
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else default
    except Exception:
        return default


def save_json(path: str | Path, payload: Any) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(p)


def append_history(path: str | Path, rows: list[dict[str, Any]]) -> None:
    if not rows:
        return
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    fields = list(rows[0].keys())
    exists = p.exists() and p.stat().st_size > 0
    with p.open("a", newline="", encoding="utf-8-sig") as fh:
        w = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
        if not exists:
            w.writeheader()
        w.writerows(rows)
