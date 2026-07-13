from __future__ import annotations

"""PumpXia Backtest · Descargador de histórico con caché.

Descarga velas de Bitunix paginando hacia atrás (200 por request, encadenando
por endTime) y las cachea en Parquet/CSV en disco. La caché evita re-bajar
decenas de miles de velas en cada corrida de backtest.

Diseño defensivo (lección de la sonda): las mugres fallan seguido con
'System error' y nombres raros. Cada símbolo se descarga de forma aislada;
si uno falla, se saltea sin abortar la corrida completa.

No depende de app.py. Reutiliza el modelo Candle del proyecto.
"""

import json
import time
from pathlib import Path
from typing import Dict, List, Optional

import requests

try:
    from core.models import Candle
except Exception:  # pragma: no cover - fallback si se corre suelto
    from dataclasses import dataclass

    @dataclass
    class Candle:  # type: ignore
        time: int
        open: float
        high: float
        low: float
        close: float
        quote_vol: float = 0.0
        base_vol: float = 0.0


BASE_URL = "https://fapi.bitunix.com"
KLINE_PATH = "/api/v1/futures/market/kline"
LIMIT = 200
RATE_LIMIT_SLEEP = 0.12
REQUEST_TIMEOUT = 12

INTERVAL_MINUTES = {
    "1m": 1, "3m": 3, "5m": 5, "15m": 15, "30m": 30,
    "1h": 60, "2h": 120, "4h": 240, "1d": 1440,
}


def _to_float(v, default: float = 0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _norm_ms(t) -> int:
    t = int(_to_float(t))
    return t * 1000 if 0 < t < 10_000_000_000 else t


class HistoryDownloader:
    def __init__(self, cache_dir: str | Path = "data/backtest_cache", verbose: bool = True):
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.verbose = verbose
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": "PumpXia-Backtest/1.0"})

    def _log(self, msg: str) -> None:
        if self.verbose:
            print(msg, flush=True)

    def _cache_path(self, symbol: str, interval: str) -> Path:
        return self.cache_dir / f"{symbol.upper()}_{interval}.jsonl"

    # ------------------------------------------------------------------ fetch

    def _fetch_block(self, symbol: str, interval: str, end_ms: Optional[int]) -> List[Dict]:
        params = {
            "symbol": symbol.upper(),
            "interval": interval,
            "limit": LIMIT,
            "type": "LAST_PRICE",
        }
        if end_ms is not None:
            params["endTime"] = int(end_ms)
        r = self.session.get(f"{BASE_URL}{KLINE_PATH}", params=params, timeout=REQUEST_TIMEOUT)
        r.raise_for_status()
        payload = r.json()
        if int(payload.get("code", -1)) != 0:
            raise RuntimeError(f"Bitunix code!=0: {payload.get('code')} {payload.get('msg')}")
        data = payload.get("data") or []
        for item in data:
            item["_ms"] = _norm_ms(item.get("time"))
        data.sort(key=lambda x: x["_ms"])
        return data

    def download(
        self,
        symbol: str,
        interval: str,
        max_requests: int = 300,
        use_cache: bool = True,
    ) -> List[Candle]:
        """Descarga (o lee de caché) el histórico de un símbolo/intervalo.

        Devuelve velas ordenadas ascendente por tiempo. Lista vacía si falla.
        """
        cache_path = self._cache_path(symbol, interval)
        if use_cache and cache_path.exists():
            candles = self._read_cache(cache_path)
            if candles:
                self._log(f"  cache HIT {symbol} {interval}: {len(candles)} velas")
                return candles

        self._log(f"  descargando {symbol} {interval} ...")
        raw: Dict[int, Dict] = {}
        end_cursor: Optional[int] = None
        prev_oldest: Optional[int] = None
        for _ in range(max_requests):
            try:
                block = self._fetch_block(symbol, interval, end_cursor)
            except Exception as exc:  # noqa: BLE001
                self._log(f"  ⚠️  {symbol} {interval}: {exc}")
                break
            time.sleep(RATE_LIMIT_SLEEP)
            if not block:
                break
            for item in block:
                raw[item["_ms"]] = item
            block_oldest = block[0]["_ms"]
            if prev_oldest is not None and block_oldest >= prev_oldest:
                break  # la API no retrocede más
            prev_oldest = block_oldest
            end_cursor = block_oldest - 1

        if not raw:
            return []

        candles = [
            Candle(
                time=ms,
                open=_to_float(it.get("open")),
                high=_to_float(it.get("high")),
                low=_to_float(it.get("low")),
                close=_to_float(it.get("close")),
                quote_vol=_to_float(it.get("quoteVol")),
                base_vol=_to_float(it.get("baseVol")),
            )
            for ms, it in sorted(raw.items())
        ]
        self._write_cache(cache_path, candles)
        self._log(f"  guardadas {len(candles)} velas en caché")
        return candles

    # ------------------------------------------------------------------ cache

    def _write_cache(self, path: Path, candles: List[Candle]) -> None:
        with path.open("w", encoding="utf-8") as f:
            for c in candles:
                f.write(json.dumps({
                    "t": c.time, "o": c.open, "h": c.high,
                    "l": c.low, "c": c.close, "qv": c.quote_vol, "bv": c.base_vol,
                }) + "\n")

    def _read_cache(self, path: Path) -> List[Candle]:
        out: List[Candle] = []
        try:
            with path.open("r", encoding="utf-8") as f:
                for line in f:
                    d = json.loads(line)
                    out.append(Candle(
                        time=d["t"], open=d["o"], high=d["h"],
                        low=d["l"], close=d["c"],
                        quote_vol=d.get("qv", 0.0), base_vol=d.get("bv", 0.0),
                    ))
        except Exception:
            return []
        return out

    def list_symbols(self) -> List[str]:
        """Lista los símbolos USDT abiertos en Bitunix (para backtest masivo)."""
        try:
            r = self.session.get(
                f"{BASE_URL}/api/v1/futures/market/trading_pairs",
                timeout=REQUEST_TIMEOUT,
            )
            r.raise_for_status()
            data = r.json().get("data") or []
        except Exception as exc:  # noqa: BLE001
            self._log(f"  ⚠️  no se pudo listar símbolos: {exc}")
            return []
        out = []
        for p in data:
            sym = str(p.get("symbol", "")).upper()
            if sym.endswith("USDT") and str(p.get("symbolStatus", "")).upper() == "OPEN":
                out.append(sym)
        return sorted(out)


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--symbols", nargs="+", default=["BTCUSDT"])
    parser.add_argument("--interval", default="1m")
    parser.add_argument("--max-requests", type=int, default=300)
    args = parser.parse_args()

    dl = HistoryDownloader()
    for sym in args.symbols:
        candles = dl.download(sym, args.interval, max_requests=args.max_requests)
        if candles:
            span_days = (candles[-1].time - candles[0].time) / (1000 * 60 * 60 * 24)
            print(f"{sym} {args.interval}: {len(candles)} velas · {span_days:.1f} días")
