from __future__ import annotations

"""PumpXia Backtest · Detector de Acumulación.

Hipótesis (de Kevin, validada: 94% del volumen alto precede al precio):
existe un estado detectable de "inyección de dinero" —volumen acelerándose
mientras el precio aún no explota— que precede a pumps violentos como EVAA
(+260%). Este módulo detecta ese estado SIN LOOKAHEAD y el backtester mide
si es RENTABLE o si la mayoría de esos estados no van a ningún lado.

Distinguir acumulación de trampa:
- ACUMULACIÓN: volumen sube fuerte, precio quieto o con leve sesgo alcista,
  y NO viene de un desplome (no es rebote de gato muerto).
- DISTRIBUCIÓN/TRAMPA: volumen sube pero el precio ya venía cayendo (reparto
  antes de seguir cayendo), o el precio ya explotó (llegamos tarde).

El detector marca el estado; el backtester dice si explota o no.
"""

from dataclasses import dataclass
from typing import List, Optional

from core.models import Candle


@dataclass
class AccumulationConfig:
    vol_lookback: int = 20            # velas para la media de volumen base
    vol_spike_mult: float = 3.0       # volumen actual >= N× la media = inyección
    vol_accel_window: int = 3         # velas recientes que deben tener vol alto
    price_quiet_pct: float = 1.5      # el precio se movió menos de X% (aún quieto)
    price_quiet_window: int = 6       # en las últimas N velas
    no_recent_dump_pct: float = 8.0   # NO viene de una caída > X% (evita gato muerto)
    dump_lookback: int = 12           # ventana para chequear el dump previo
    min_quote_vol_usd: float = 0.0    # filtro de liquidez mínima (0 = sin filtro)


def _avg(vals: List[float]) -> float:
    return sum(vals) / len(vals) if vals else 0.0


def detect_accumulation(
    candles: List[Candle],
    idx: int,
    cfg: AccumulationConfig,
) -> Optional[dict]:
    """¿La vela `idx` está en estado de acumulación? SIN LOOKAHEAD (solo <= idx).

    Devuelve un dict con los detalles si detecta acumulación, o None.
    """
    if idx < cfg.vol_lookback + 2:
        return None
    window = candles[: idx + 1]  # nunca mira el futuro

    # 1) Volumen acelerándose: las últimas N velas tienen volumen muy por encima
    #    de la media base anterior.
    base_start = idx - cfg.vol_lookback - cfg.vol_accel_window
    base_end = idx - cfg.vol_accel_window
    base_vols = [c.quote_vol if c.quote_vol > 0 else (c.base_vol * c.close) for c in window[base_start:base_end]]
    recent_vols = [c.quote_vol if c.quote_vol > 0 else (c.base_vol * c.close) for c in window[idx - cfg.vol_accel_window + 1: idx + 1]]
    base_avg = _avg(base_vols)
    recent_avg = _avg(recent_vols)
    if base_avg <= 0:
        return None
    vol_ratio = recent_avg / base_avg
    if vol_ratio < cfg.vol_spike_mult:
        return None

    # 2) Precio aún quieto: el rango de las últimas velas es chico (no explotó todavía).
    pw = window[idx - cfg.price_quiet_window + 1: idx + 1]
    hi = max(c.high for c in pw)
    lo = min(c.low for c in pw)
    price_range_pct = (hi - lo) / max(lo, 1e-12) * 100.0
    if price_range_pct > cfg.price_quiet_pct * 3:  # margen: quieto no es plano absoluto
        return None
    # Movimiento neto reciente pequeño
    net_move_pct = abs(pw[-1].close - pw[0].open) / max(pw[0].open, 1e-12) * 100.0
    if net_move_pct > cfg.price_quiet_pct:
        return None

    # 3) NO viene de un desplome (evita rebote de gato muerto / distribución).
    dw = window[idx - cfg.dump_lookback: idx - cfg.price_quiet_window + 1]
    if dw:
        dump_high = max(c.high for c in dw)
        recent_low = min(c.low for c in pw)
        drop_pct = (dump_high - recent_low) / max(dump_high, 1e-12) * 100.0
        if drop_pct > cfg.no_recent_dump_pct:
            return None

    # 4) Liquidez mínima (si se configura).
    if cfg.min_quote_vol_usd > 0 and recent_avg < cfg.min_quote_vol_usd:
        return None

    return {
        "type": "ACCUMULATION",
        "vol_ratio": round(vol_ratio, 2),
        "price_range_pct": round(price_range_pct, 2),
        "net_move_pct": round(net_move_pct, 2),
        "entry_price": window[-1].close,
        "idx": idx,
    }


def make_accumulation_signal_fn(cfg: AccumulationConfig, target_r_multiple: float = 3.0,
                                let_run: bool = False):
    """Crea una signal_fn compatible con el walk_forward para el detector.

    La entrada es LONG (apostamos a que la acumulación explota para arriba).

    let_run=False: TP escalonados moderados (scalp del pump).
    let_run=True: estrategia de COLA LARGA. TP1 chico para asegurar algo, pero
    el grueso de la posición queda con TP lejísimos (20-50R) para cazar los
    cohetes de +500%. La idea: perder chico muchas veces, ganar ENORME pocas.
    El trailing ancho (en walk_forward) evita que un retroceso normal del pump
    te saque antes de tiempo.
    """
    def _atr_pct(candles: List[Candle], period: int = 14) -> float:
        if len(candles) < 2:
            return 0.0
        w = candles[-(period + 1):]
        trs = []
        for i in range(1, len(w)):
            c, p = w[i], w[i - 1]
            trs.append(max(c.high - c.low, abs(c.high - p.close), abs(c.low - p.close)))
        atr = sum(trs) / len(trs) if trs else 0.0
        return atr / max(candles[-1].close, 1e-12) * 100.0

    def signal_fn(window: List[Candle], symbol: str) -> Optional[dict]:
        idx = len(window) - 1
        det = detect_accumulation(window, idx, cfg)
        if not det:
            return None
        entry = det["entry_price"]
        atr_pct = _atr_pct(window)
        sl_pct = max(2.0, 2.0 * atr_pct)   # SL amplio: los pumps tienen ruido

        if let_run:
            # COLA LARGA: TP1 asegura una fracción chica; el resto corre a TPs
            # lejísimos para no cortar los cohetes. Cierre 20/20/60: solo el 40%
            # sale temprano, el 60% persigue el +500%.
            tp1_pct = sl_pct * 1.0    # asegurar 1R rápido en una fracción
            tp2_pct = sl_pct * 8.0    # objetivo intermedio ambicioso
            tp3_pct = sl_pct * 25.0   # el cohete: +50R o más
            closes = [20.0, 40.0, 100.0]  # deja correr el 60%
        else:
            tp1_pct = sl_pct * 1.5
            tp2_pct = sl_pct * 3.0
            tp3_pct = sl_pct * target_r_multiple * 2
            closes = [40.0, 70.0, 100.0]

        return {
            "confirmed": True, "direction": "LONG", "entry": entry,
            "tp1": entry * (1 + tp1_pct / 100),
            "tp2": entry * (1 + tp2_pct / 100),
            "tp3": entry * (1 + tp3_pct / 100),
            "sl": entry * (1 - sl_pct / 100),
            "tp_close_percents": closes,
            "grade": "ACC", "entry_score": det["vol_ratio"],
            "smc_setup": "ACCUMULATION",
        }

    return signal_fn
