#!/usr/bin/env python3
"""PumpXia · Sonda de profundidad histórica de Bitunix.

Objetivo: descubrir empíricamente cuánto histórico de velas 1m (y otras
temporalidades) retiene la API pública de Bitunix por símbolo. La doc dice
"200 velas por request" pero NO dice hasta qué fecha guarda cada intervalo,
y ese número define el alcance real del backtester.

Cómo funciona:
- Camina hacia atrás en el tiempo pidiendo bloques de <=200 velas.
- Encadena por startTime/endTime hasta que la API deje de devolver velas
  más viejas (o hasta un tope de seguridad de requests).
- Respeta el rate limit (10 req/s por IP) con un pequeño colchón.
- Repite para varios intervalos y varios símbolos representativos.

No modifica nada del proyecto. Solo lee de la API pública y escribe un CSV
de diagnóstico. Correr desde la raíz del proyecto:

    python probe_bitunix_history.py
    python probe_bitunix_history.py --symbols BTCUSDT ETHUSDT PEPEUSDT
    python probe_bitunix_history.py --intervals 1m 5m 15m --max-requests 400
"""

from __future__ import annotations

import argparse
import csv
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import requests

BASE_URL = "https://fapi.bitunix.com"
KLINE_PATH = "/api/v1/futures/market/kline"
LIMIT = 200                      # máximo documentado por request
RATE_LIMIT_SLEEP = 0.12          # ~8 req/s, colchón bajo el tope de 10/s
REQUEST_TIMEOUT = 12

# Minutos por vela según el intervalo, para estimar cuántas velas caben en un
# rango de tiempo y detectar huecos.
INTERVAL_MINUTES = {
    "1m": 1, "3m": 3, "5m": 5, "15m": 15, "30m": 30,
    "1h": 60, "2h": 120, "4h": 240, "6h": 360, "8h": 480,
    "12h": 720, "1d": 1440,
}


def _now_ms() -> int:
    return int(time.time() * 1000)


def _to_float(v: Any, default: float = 0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _norm_ms(t: Any) -> int:
    """Normaliza el timestamp de una vela a milisegundos."""
    t = int(_to_float(t))
    return t * 1000 if 0 < t < 10_000_000_000 else t


def fetch_kline_block(
    session: requests.Session,
    symbol: str,
    interval: str,
    end_time_ms: Optional[int] = None,
    limit: int = LIMIT,
) -> List[Dict[str, Any]]:
    """Pide un bloque de velas que terminan en end_time_ms (o el presente).

    Devuelve la lista cruda de velas ordenada de más vieja a más nueva.
    """
    params: Dict[str, Any] = {
        "symbol": symbol.upper(),
        "interval": interval,
        "limit": int(limit),
        "type": "LAST_PRICE",
    }
    if end_time_ms is not None:
        # La API pagina por ventana; pedimos las velas ANTERIORES a end_time.
        params["endTime"] = int(end_time_ms)

    r = session.get(f"{BASE_URL}{KLINE_PATH}", params=params, timeout=REQUEST_TIMEOUT)
    r.raise_for_status()
    payload = r.json()
    if int(payload.get("code", -1)) != 0:
        raise RuntimeError(f"Bitunix code!=0: {payload}")
    data = payload.get("data") or []
    # Normalizamos y ordenamos ascendente por tiempo.
    for item in data:
        item["_ms"] = _norm_ms(item.get("time"))
    data.sort(key=lambda x: x["_ms"])
    return data


def probe_symbol_interval(
    session: requests.Session,
    symbol: str,
    interval: str,
    max_requests: int,
) -> Dict[str, Any]:
    """Camina hacia atrás hasta agotar el histórico o el tope de requests."""
    minutes = INTERVAL_MINUTES.get(interval, 1)
    oldest_ms: Optional[int] = None
    newest_ms: Optional[int] = None
    total_candles = 0
    requests_used = 0
    end_cursor: Optional[int] = None
    stop_reason = "max_requests_reached"
    seen_oldest_prev: Optional[int] = None
    gaps = 0

    for _ in range(max_requests):
        try:
            block = fetch_kline_block(session, symbol, interval, end_time_ms=end_cursor)
        except Exception as exc:  # noqa: BLE001
            stop_reason = f"error: {exc}"
            break
        requests_used += 1
        time.sleep(RATE_LIMIT_SLEEP)

        if not block:
            stop_reason = "empty_block (fin del histórico)"
            break

        block_oldest = block[0]["_ms"]
        block_newest = block[-1]["_ms"]
        total_candles += len(block)
        if newest_ms is None:
            newest_ms = block_newest
        oldest_ms = block_oldest if oldest_ms is None else min(oldest_ms, block_oldest)

        # Detectar hueco: si el bloque no es contiguo con el anterior.
        if seen_oldest_prev is not None:
            expected_gap = minutes * 60 * 1000
            actual_gap = seen_oldest_prev - block_newest
            if actual_gap > expected_gap * 2:
                gaps += 1

        # Si la API deja de retroceder (devuelve el mismo bloque), cortar.
        if seen_oldest_prev is not None and block_oldest >= seen_oldest_prev:
            stop_reason = "no_more_history (API no retrocede más)"
            break
        seen_oldest_prev = block_oldest

        # Próxima ventana: terminar justo antes de la vela más vieja recibida.
        end_cursor = block_oldest - 1

    depth_days = 0.0
    if oldest_ms and newest_ms:
        depth_days = (newest_ms - oldest_ms) / (1000 * 60 * 60 * 24)

    return {
        "symbol": symbol,
        "interval": interval,
        "requests_used": requests_used,
        "total_candles": total_candles,
        "oldest_utc": datetime.fromtimestamp(oldest_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M") if oldest_ms else "N/D",
        "newest_utc": datetime.fromtimestamp(newest_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M") if newest_ms else "N/D",
        "depth_days": round(depth_days, 1),
        "gaps_detected": gaps,
        "stop_reason": stop_reason,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Sonda de histórico de Bitunix")
    parser.add_argument("--symbols", nargs="+", default=["BTCUSDT", "ETHUSDT", "SOLUSDT", "PEPEUSDT"],
                        help="Símbolos a sondear (representativos de cada market cap).")
    parser.add_argument("--intervals", nargs="+", default=["1m", "5m", "15m"],
                        help="Intervalos a sondear.")
    parser.add_argument("--max-requests", type=int, default=300,
                        help="Tope de requests por símbolo/intervalo (seguridad).")
    parser.add_argument("--out", default="data/bitunix_history_probe.csv",
                        help="CSV de resultados.")
    args = parser.parse_args()

    session = requests.Session()
    session.headers.update({"User-Agent": "PumpXia-HistoryProbe/1.0"})

    print("=" * 78)
    print("PumpXia · Sonda de profundidad histórica de Bitunix")
    print(f"Símbolos: {', '.join(args.symbols)}")
    print(f"Intervalos: {', '.join(args.intervals)}")
    print(f"Tope de requests por combinación: {args.max_requests}")
    print("=" * 78)

    results: List[Dict[str, Any]] = []
    for symbol in args.symbols:
        for interval in args.intervals:
            print(f"\n→ Sondeando {symbol} {interval} ...", flush=True)
            res = probe_symbol_interval(session, symbol, interval, args.max_requests)
            results.append(res)
            print(f"  velas: {res['total_candles']:>6} | "
                  f"profundidad: {res['depth_days']:>6} días | "
                  f"desde {res['oldest_utc']} | "
                  f"requests: {res['requests_used']} | "
                  f"corte: {res['stop_reason']}")
            if res["gaps_detected"]:
                print(f"  ⚠️  {res['gaps_detected']} hueco(s) detectado(s) en la serie")

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(results[0].keys()))
        writer.writeheader()
        writer.writerows(results)

    print("\n" + "=" * 78)
    print("RESUMEN")
    print("=" * 78)
    by_interval: Dict[str, List[float]] = {}
    for r in results:
        by_interval.setdefault(r["interval"], []).append(r["depth_days"])
    for interval, depths in by_interval.items():
        valid = [d for d in depths if d > 0]
        if valid:
            print(f"  {interval:>4}: profundidad mínima {min(valid):.0f} días · "
                  f"máxima {max(valid):.0f} días · "
                  f"({len(valid)} símbolos)")
    print(f"\nCSV guardado en: {out_path}")
    print("\nQué hacer con esto:")
    print("  • Si 1m da >= 90 días → backtest fino en 1m, hermoso.")
    print("  • Si 1m da poco (30-60d) pero 5m/15m dan meses → histórico largo")
    print("    en 5m/15m y resolución de toques 1m solo para el tramo reciente.")
    print("  • Pasame este CSV y diseñamos el backtester con el alcance real.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
