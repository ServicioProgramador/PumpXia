from dataclasses import dataclass, field
from typing import Dict, List, Optional


@dataclass
class Candle:
    time: int
    open: float
    high: float
    low: float
    close: float
    quote_vol: float = 0.0
    base_vol: float = 0.0


@dataclass
class Ticker:
    symbol: str
    last_price: float
    open_24h: float
    high_24h: float
    low_24h: float
    quote_vol_24h: float
    base_vol_24h: float


@dataclass
class DepthStats:
    best_bid: float = 0.0
    best_ask: float = 0.0
    spread_percent: float = 999.0
    bid_depth_usdt: float = 0.0
    ask_depth_usdt: float = 0.0
    total_depth_usdt: float = 0.0


@dataclass
class PumpSignal:
    symbol: str
    severity: str
    last_price: float
    changes: Dict[str, float]
    pullback_from_high_percent: float
    upper_wick_percent: float
    red_candles_after_pump: int
    ticker: Optional[Ticker]
    depth: DepthStats
    reasons: List[str] = field(default_factory=list)
    blocked_reasons: List[str] = field(default_factory=list)
    short_score: int = 0
    volume_ratio_5m: float = 0.0
    volume_ratio_15m: float = 0.0
    signal_type: str = "OBSERVACION"

    @property
    def is_actionable(self) -> bool:
        return len(self.blocked_reasons) == 0 and self.short_score >= 70
