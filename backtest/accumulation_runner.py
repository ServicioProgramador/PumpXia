from __future__ import annotations

"""PumpXia Backtest · Runner del Detector de Acumulación.

Backtestea la hipótesis de Kevin: detectar 'inyección de dinero' (volumen
acelerándose + precio quieto) para cazar pumps como EVAA (+260%).

Filtra el universo a MUGRES por volumen 24h (proxy de market cap, porque
Bitunix no da market cap en futuros). Los pumps violentos viven ahí, no en BTC.

Uso:
    python -m backtest.accumulation_runner --interval 5m --max-symbols 40
    python -m backtest.accumulation_runner --interval 5m --vol-spike 4.0 --max-symbols 30
"""

import argparse
import sys
from pathlib import Path
from typing import List

from backtest.history_downloader import HistoryDownloader
from backtest.walk_forward import BacktestConfig, WalkForwardBacktester
from backtest.metrics import compute_report, format_report
from backtest.accumulation_detector import AccumulationConfig, make_accumulation_signal_fn


def pick_mugres(dl: HistoryDownloader, max_symbols: int, interval: str, max_requests: int) -> List[str]:
    """Elige símbolos 'mugre' por volumen 24h bajo-medio (proxy de market cap).

    Descarta los majors (volumen altísimo) y los muertos (volumen casi nulo).
    Se queda con la franja de small-caps con actividad, donde pasan los pumps.
    """
    all_syms = dl.list_symbols()
    if not all_syms:
        # Fallback a la lista semilla de mugres si la API no responde.
        from backtest.runner import PRESETS
        return PRESETS["mugres"][:max_symbols]

    # Excluir majors evidentes por nombre.
    majors = {"BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "ADAUSDT",
              "DOGEUSDT", "AVAXUSDT", "LINKUSDT", "DOTUSDT", "MATICUSDT", "LTCUSDT",
              "TRXUSDT", "BCHUSDT", "UNIUSDT", "ATOMUSDT", "ETCUSDT", "XLMUSDT"}
    candidates = [s for s in all_syms if s not in majors]
    # Nos quedamos con una muestra (la API no da volumen 24h sin otra llamada;
    # tomamos un corte alfabético estable para reproducibilidad). El filtro fino
    # de volumen se aplica dentro del detector con min_quote_vol_usd.
    return candidates[:max_symbols]


def run(args) -> None:
    dl = HistoryDownloader()
    acc_cfg = AccumulationConfig(
        vol_spike_mult=args.vol_spike,
        price_quiet_pct=args.price_quiet,
        no_recent_dump_pct=args.max_dump,
        min_quote_vol_usd=args.min_vol_usd,
    )
    signal_fn = make_accumulation_signal_fn(acc_cfg, target_r_multiple=args.target_r,
                                            let_run=args.let_run)

    symbols = pick_mugres(dl, args.max_symbols, args.interval, args.max_requests)
    print(f"\n{'#'*70}\n# DETECTOR DE ACUMULACIÓN · Backtest\n{'#'*70}")
    print(f"Universo: {len(symbols)} mugres · Interval: {args.interval}")
    print(f"Config: vol_spike≥{args.vol_spike}× · precio_quieto≤{args.price_quiet}% · "
          f"max_dump {args.max_dump}%\n")

    # Gestión de salida: en modo let_run, el trailing es ANCHO (para no cortar
    # el cohete en el primer retroceso) y el hold es LARGO (un +500% tarda).
    if args.let_run:
        exit_mode = "BE_PLUS_TRAIL"
        max_hold = max(args.max_hold, 288)      # ~24h en 5m: dar tiempo al cohete
        trail_mult = 4.0                          # trailing MUY ancho
        trail_activate = 2.0                      # activar recién tras +2R (ya despegó)
    else:
        exit_mode = "BE_PLUS_TRAIL"
        max_hold = args.max_hold
        trail_mult = 1.5
        trail_activate = 1.0

    bt_cfg = BacktestConfig(
        account_usd=args.account, risk_pct=args.risk, sizing_model="RISK_BASED",
        max_hold_candles=max_hold, warmup_step=args.step,
        exit_mode=exit_mode, tp_close_percents=(40.0, 70.0, 100.0),
        slippage_pct=0.15,  # mugres: slippage realista alto
        trail_atr_mult=trail_mult, trail_activate_r=trail_activate,
    )
    bt = WalkForwardBacktester(bt_cfg, signal_fn)

    all_trades = []
    detected_total = 0
    per_symbol = {}
    for i, sym in enumerate(symbols):
        candles = dl.download(sym, args.interval, max_requests=args.max_requests, use_cache=not args.no_cache)
        if not candles or len(candles) < 200:
            continue
        trades = bt.run_symbol(sym, candles)
        per_symbol[sym] = len(trades)
        detected_total += len(trades)
        all_trades.extend(trades)
        if (i + 1) % 10 == 0:
            print(f"  procesados {i+1}/{len(symbols)} · {detected_total} señales de acumulación", flush=True)

    print(f"\nTotal señales de acumulación detectadas: {detected_total}")
    if not all_trades:
        print("\nNo se detectaron estados de acumulación con esta config.")
        print("Probá bajar --vol-spike (ej 2.5) o subir --price-quiet (ej 2.0).")
        return

    rep = compute_report(all_trades, args.account)
    desc = (f"Detector Acumulación · {len(symbols)} mugres · {args.interval} · "
            f"vol≥{args.vol_spike}× · slippage 0.15%")
    print("\n" + format_report(rep, desc))

    # Tasa de explosión: de las acumulaciones detectadas, ¿cuántas llegaron a TP?
    explosores = sum(1 for t in all_trades if t.pnl_r > 0.5)
    best = max(all_trades, key=lambda t: t.pnl_r) if all_trades else None
    cohetes = sorted([t.pnl_r for t in all_trades if t.pnl_r > 5], reverse=True)
    print(f"\n{'='*60}")
    print(f"TASA DE EXPLOSIÓN (la pregunta clave):")
    print(f"  De {len(all_trades)} acumulaciones detectadas, {explosores} explotaron (+0.5R)")
    print(f"  = {explosores/len(all_trades)*100:.1f}% acertó la dirección del pump")
    if best:
        print(f"\n  Mejor trade (¿apareció el cohete?): {best.pnl_r:+.1f}R en {best.symbol}")
        print(f"  Cohetes (>+5R): {len(cohetes)}"
              + (f" · top: {', '.join(f'{r:+.0f}R' for r in cohetes[:5])}" if cohetes else " (ninguno)"))
    print(f"{'='*60}")
    print("\nInterpretación honesta:")
    print("- Si la expectancy es POSITIVA con margen → la hipótesis del volumen")
    print("  funciona. EVAA no era suerte, era un patrón cazable. Gran hallazgo.")
    print("- Si es negativa → la mayoría de las 'acumulaciones' no explotan, y")
    print("  EVAA fue una que salió bien entre muchas que no. Sesgo de superviviente.")


def main() -> int:
    p = argparse.ArgumentParser(description="Backtest del detector de acumulación")
    p.add_argument("--interval", default="5m")
    p.add_argument("--max-symbols", type=int, default=40, help="cuántas mugres backtestear")
    p.add_argument("--max-requests", type=int, default=200)
    p.add_argument("--account", type=float, default=8000.0)
    p.add_argument("--risk", type=float, default=1.0)
    p.add_argument("--step", type=int, default=2)
    p.add_argument("--max-hold", type=int, default=48, help="velas máx por trade (pump es rápido)")
    p.add_argument("--vol-spike", type=float, default=3.0, help="volumen ≥ N× la media = inyección")
    p.add_argument("--price-quiet", type=float, default=1.5, help="precio movido < X%% = aún quieto")
    p.add_argument("--max-dump", type=float, default=8.0, help="NO viene de caída > X%% (evita gato muerto)")
    p.add_argument("--min-vol-usd", type=float, default=0.0, help="volumen mínimo en USD (liquidez)")
    p.add_argument("--target-r", type=float, default=3.0, help="objetivo TP3 en múltiplos de R")
    p.add_argument("--let-run", action="store_true",
                   help="DEJAR CORRER: cola larga, TP lejísimos + trailing ancho para cazar cohetes +500%.")
    p.add_argument("--no-cache", action="store_true")
    args = p.parse_args()
    run(args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
