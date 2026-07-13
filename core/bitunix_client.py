from __future__ import annotations

from typing import Any, Dict, List, Optional
import time
import requests
from requests import RequestException, HTTPError

from core.models import Candle, Ticker, DepthStats


class BitunixClient:
    def __init__(self, base_url: str = "https://fapi.bitunix.com", timeout: int = 10, retries: int = 3, retry_sleep: float = 0.35):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.retries = max(1, int(retries))
        self.retry_sleep = max(0.0, float(retry_sleep))
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": "PumpXia/1.7"})

    def _get(self, path: str, params: Optional[Dict[str, Any]] = None) -> Any:
        url = f"{self.base_url}{path}"
        last_exc: Optional[Exception] = None
        for attempt in range(1, self.retries + 1):
            try:
                r = self.session.get(url, params=params or {}, timeout=self.timeout)
                r.raise_for_status()
                payload = r.json()
                if int(payload.get("code", -1)) != 0:
                    msg = str(payload.get("msg", ""))
                    # Bitunix a veces devuelve code=1 Network Error aunque HTTP llegó OK.
                    # Lo tratamos como transitorio y reintentamos.
                    if attempt < self.retries and "network" in msg.lower():
                        time.sleep(self.retry_sleep * attempt)
                        continue
                    raise RuntimeError(f"Bitunix error: {payload}")
                return payload.get("data")
            except (RequestException, HTTPError, ValueError, RuntimeError) as exc:
                last_exc = exc
                if attempt < self.retries:
                    time.sleep(self.retry_sleep * attempt)
                    continue
                raise last_exc
        raise RuntimeError("Bitunix request failed")

    def get_trading_pairs(self, symbols: Optional[List[str]] = None) -> List[Dict[str, Any]]:
        params = {}
        if symbols:
            params["symbols"] = ",".join(symbols)
        data = self._get("/api/v1/futures/market/trading_pairs", params)
        return data or []

    def get_open_usdt_symbols(self) -> List[str]:
        pairs = self.get_trading_pairs()
        out: List[str] = []
        for p in pairs:
            symbol = str(p.get("symbol", "")).upper()
            status = str(p.get("symbolStatus", "")).upper()
            quote = str(p.get("quote", "")).upper()
            api_supported = bool(p.get("isApiSupported", False))
            if symbol.endswith("USDT") and quote == "USDT" and status == "OPEN" and api_supported:
                out.append(symbol)
        return sorted(set(out))

    def get_tickers(self, symbols: Optional[List[str]] = None) -> List[Ticker]:
        params = {}
        if symbols:
            params["symbols"] = ",".join(symbols)
        data = self._get("/api/v1/futures/market/tickers", params) or []
        tickers: List[Ticker] = []
        for item in data:
            last = self._to_float(item.get("lastPrice") or item.get("last"))
            tickers.append(
                Ticker(
                    symbol=str(item.get("symbol", "")).upper(),
                    last_price=last,
                    open_24h=self._to_float(item.get("open")),
                    high_24h=self._to_float(item.get("high")),
                    low_24h=self._to_float(item.get("low")),
                    quote_vol_24h=self._to_float(item.get("quoteVol")),
                    base_vol_24h=self._to_float(item.get("baseVol")),
                )
            )
        return tickers

    def get_kline(self, symbol: str, interval: str = "1m", limit: int = 120) -> List[Candle]:
        data = self._get(
            "/api/v1/futures/market/kline",
            {"symbol": symbol.upper(), "interval": interval, "limit": int(limit), "type": "LAST_PRICE"},
        ) or []
        candles: List[Candle] = []
        for item in data:
            candles.append(
                Candle(
                    time=int(float(item.get("time", 0))),
                    open=self._to_float(item.get("open")),
                    high=self._to_float(item.get("high")),
                    low=self._to_float(item.get("low")),
                    close=self._to_float(item.get("close")),
                    quote_vol=self._to_float(item.get("quoteVol")),
                    base_vol=self._to_float(item.get("baseVol")),
                )
            )
        candles.sort(key=lambda c: c.time)
        return candles

    def get_depth_stats(self, symbol: str, limit: str = "15") -> DepthStats:
        data = self._get("/api/v1/futures/market/depth", {"symbol": symbol.upper(), "limit": limit}) or {}
        asks = data.get("asks") or []
        bids = data.get("bids") or []
        if not asks or not bids:
            return DepthStats()

        best_ask = self._to_float(asks[0][0])
        best_bid = self._to_float(bids[0][0])
        mid = (best_ask + best_bid) / 2 if best_ask and best_bid else 0.0
        spread = ((best_ask - best_bid) / mid * 100.0) if mid else 999.0

        ask_depth = sum(self._to_float(p) * self._to_float(q) for p, q in asks)
        bid_depth = sum(self._to_float(p) * self._to_float(q) for p, q in bids)
        return DepthStats(
            best_bid=best_bid,
            best_ask=best_ask,
            spread_percent=spread,
            bid_depth_usdt=bid_depth,
            ask_depth_usdt=ask_depth,
            total_depth_usdt=bid_depth + ask_depth,
        )

    @staticmethod
    def _to_float(value: Any) -> float:
        try:
            return float(value)
        except (TypeError, ValueError):
            return 0.0
