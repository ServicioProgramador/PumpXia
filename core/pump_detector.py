from __future__ import annotations

from typing import Dict, List, Optional

from core.models import Candle, DepthStats, PumpSignal, Ticker


def pct_change(old: float, new: float) -> float:
    if old <= 0:
        return 0.0
    return (new - old) / old * 100.0


def safe_div(a: float, b: float) -> float:
    if b <= 0:
        return 0.0
    return a / b


class PumpDetector:
    def __init__(self, cfg: dict):
        self.pump_rules = cfg.get("pump_rules", {})
        self.liquidity_rules = cfg.get("liquidity_rules", {})
        self.short_rules = cfg.get("short_setup_rules", {})
        self.score_rules = cfg.get("score_rules", {})

    def analyze(
        self,
        symbol: str,
        candles_1m: List[Candle],
        ticker: Optional[Ticker],
        depth: DepthStats,
    ) -> Optional[PumpSignal]:
        if len(candles_1m) < 20:
            return None

        last = candles_1m[-1].close
        changes = {
            "5m": self._change_from_n(candles_1m, 5),
            "15m": self._change_from_n(candles_1m, 15),
            "1h": self._change_from_n(candles_1m, 60),
            "24h": self._ticker_24h_change(ticker),
        }

        severity = self._severity(changes)
        if severity == "NONE":
            return None

        recent_window = candles_1m[-60:] if len(candles_1m) >= 60 else candles_1m
        recent_high = max(c.high for c in recent_window)
        pullback = pct_change(recent_high, last) if recent_high > 0 else 0.0

        upper_wick = self._last_upper_wick_percent(candles_1m[-1])
        red_after = self._red_candles_after_recent_high(candles_1m)
        volume_ratio_5m = self._volume_ratio(candles_1m, recent_n=5, baseline_n=60)
        volume_ratio_15m = self._volume_ratio(candles_1m, recent_n=15, baseline_n=120)

        reasons: List[str] = []
        blocked: List[str] = []

        reasons.append(
            f"Pump {severity}: 5m {changes['5m']:.1f}%, 15m {changes['15m']:.1f}%, "
            f"1h {changes['1h']:.1f}%, 24h {changes['24h']:.1f}%"
        )
        reasons.append(f"Volumen relativo: 5m x{volume_ratio_5m:.2f} | 15m x{volume_ratio_15m:.2f}")

        max_spread = float(self.liquidity_rules.get("max_spread_percent", 1.2))
        min_qv = float(self.liquidity_rules.get("min_quote_volume_24h", 100000))
        min_depth = float(self.liquidity_rules.get("min_orderbook_depth_usdt", 10000))

        if depth.spread_percent > max_spread:
            blocked.append(f"Spread alto: {depth.spread_percent:.2f}% > {max_spread:.2f}%")
        else:
            reasons.append(f"Spread aceptable: {depth.spread_percent:.2f}%")

        qv = ticker.quote_vol_24h if ticker else 0.0
        if qv < min_qv:
            blocked.append(f"Volumen 24h bajo: {qv:,.0f} USDT < {min_qv:,.0f}")
        else:
            reasons.append(f"Volumen 24h: {qv:,.0f} USDT")

        if depth.total_depth_usdt < min_depth:
            blocked.append(f"Depth bajo: {depth.total_depth_usdt:,.0f} USDT < {min_depth:,.0f}")
        else:
            reasons.append(f"Depth estimado: {depth.total_depth_usdt:,.0f} USDT")

        if bool(self.short_rules.get("require_pullback_from_high", True)):
            min_pullback = float(self.short_rules.get("min_pullback_from_high_percent", 5))
            if abs(pullback) < min_pullback or pullback >= 0:
                blocked.append(f"Sin pullback suficiente desde high: {pullback:.2f}%")
            else:
                reasons.append(f"Pullback desde high: {pullback:.2f}%")

        if bool(self.short_rules.get("require_upper_wick", True)):
            min_wick = float(self.short_rules.get("min_upper_wick_percent", 1.5))
            if upper_wick < min_wick:
                blocked.append(f"Mecha superior débil: {upper_wick:.2f}% < {min_wick:.2f}%")
            else:
                reasons.append(f"Mecha superior: {upper_wick:.2f}%")

        min_red = int(self.short_rules.get("min_red_candles_after_pump", 1))
        if red_after < min_red:
            blocked.append(f"Faltan velas rojas post-high: {red_after}/{min_red}")
        else:
            reasons.append(f"Velas rojas post-high: {red_after}")

        score = self._short_score(changes, pullback, upper_wick, red_after, depth, qv, volume_ratio_5m, volume_ratio_15m)
        signal_type = self._signal_type(score, blocked)

        return PumpSignal(
            symbol=symbol,
            severity=severity,
            last_price=last,
            changes=changes,
            pullback_from_high_percent=pullback,
            upper_wick_percent=upper_wick,
            red_candles_after_pump=red_after,
            ticker=ticker,
            depth=depth,
            reasons=reasons,
            blocked_reasons=blocked,
            short_score=score,
            volume_ratio_5m=volume_ratio_5m,
            volume_ratio_15m=volume_ratio_15m,
            signal_type=signal_type,
        )

    def _severity(self, changes: Dict[str, float]) -> str:
        if changes["24h"] >= float(self.pump_rules.get("extreme_change_24h", 500)) or changes["1h"] >= float(self.pump_rules.get("extreme_change_1h", 300)):
            return "ROJA"
        if changes["1h"] >= float(self.pump_rules.get("min_change_1h", 150)) or changes["15m"] >= float(self.pump_rules.get("min_change_15m", 80)):
            return "NARANJA"
        if changes["5m"] >= float(self.pump_rules.get("min_change_5m", 30)):
            return "AMARILLA"
        return "NONE"

    def _short_score(
        self,
        changes: Dict[str, float],
        pullback: float,
        upper_wick: float,
        red_after: int,
        depth: DepthStats,
        quote_volume_24h: float,
        volume_ratio_5m: float,
        volume_ratio_15m: float,
    ) -> int:
        score = 0
        if changes["5m"] >= float(self.pump_rules.get("min_change_5m", 30)):
            score += 10
        if changes["15m"] >= float(self.pump_rules.get("min_change_15m", 80)):
            score += 15
        if changes["1h"] >= float(self.pump_rules.get("min_change_1h", 150)):
            score += 20
        if changes["1h"] >= float(self.pump_rules.get("extreme_change_1h", 300)) or changes["24h"] >= float(self.pump_rules.get("extreme_change_24h", 500)):
            score += 20
        if volume_ratio_5m >= float(self.score_rules.get("volume_ratio_5m_good", 3.0)):
            score += 10
        if volume_ratio_15m >= float(self.score_rules.get("volume_ratio_15m_good", 2.0)):
            score += 10
        if pullback <= -float(self.short_rules.get("min_pullback_from_high_percent", 5)):
            score += 15
        if upper_wick >= float(self.short_rules.get("min_upper_wick_percent", 1.5)):
            score += 10
        if red_after >= int(self.short_rules.get("min_red_candles_after_pump", 1)):
            score += 10
        if depth.spread_percent <= float(self.liquidity_rules.get("max_spread_percent", 1.2)):
            score += 5
        if depth.total_depth_usdt >= float(self.liquidity_rules.get("min_orderbook_depth_usdt", 10000)):
            score += 5
        if quote_volume_24h >= float(self.liquidity_rules.get("min_quote_volume_24h", 100000)):
            score += 5
        return max(0, min(100, score))

    @staticmethod
    def _signal_type(score: int, blocked: List[str]) -> str:
        if blocked:
            return "OBSERVACION"
        if score >= 85:
            return "SHORT_SETUP_FUERTE"
        if score >= 70:
            return "CANDIDATO_SHORT"
        return "OBSERVACION"

    @staticmethod
    def _change_from_n(candles: List[Candle], n: int) -> float:
        if len(candles) <= n:
            return 0.0
        return pct_change(candles[-n - 1].close, candles[-1].close)

    @staticmethod
    def _ticker_24h_change(ticker: Optional[Ticker]) -> float:
        if not ticker:
            return 0.0
        return pct_change(ticker.open_24h, ticker.last_price)

    @staticmethod
    def _last_upper_wick_percent(candle: Candle) -> float:
        body_top = max(candle.open, candle.close)
        if body_top <= 0:
            return 0.0
        return max(0.0, (candle.high - body_top) / body_top * 100.0)

    @staticmethod
    def _red_candles_after_recent_high(candles: List[Candle]) -> int:
        lookback = candles[-20:]
        if not lookback:
            return 0
        high_idx = max(range(len(lookback)), key=lambda i: lookback[i].high)
        after = lookback[high_idx + 1 :]
        return sum(1 for c in after if c.close < c.open)

    @staticmethod
    def _volume_ratio(candles: List[Candle], recent_n: int, baseline_n: int) -> float:
        if len(candles) < recent_n + 5:
            return 0.0
        recent = candles[-recent_n:]
        baseline = candles[-baseline_n - recent_n : -recent_n] if len(candles) > baseline_n + recent_n else candles[:-recent_n]
        if not baseline:
            return 0.0
        recent_avg = sum(c.quote_vol for c in recent) / max(1, len(recent))
        baseline_avg = sum(c.quote_vol for c in baseline) / max(1, len(baseline))
        return safe_div(recent_avg, baseline_avg)
