from __future__ import annotations

"""PumpXia Backtest · Motor walk-forward.

Camina el histórico vela por vela reconstruyendo exactamente lo que PumpXia
habría señalado en cada momento, SIN LOOKAHEAD, y simula el resultado de cada
señal confirmada contra las velas futuras usando el precision_tracker.

Anti-lookahead (el corazón del backtest honesto):
- En la vela i, la decisión se toma con candles[:i+1] (velas hasta i inclusive,
  ninguna futura). build_audit_row ya computa todo como candles[-N:], así que
  pasarle la ventana [:i+1] devuelve la señal real de ese instante.
- El resultado del trade se resuelve con candles[i+1:] (estrictamente futuras).
- Jamás se usa una vela > i para decidir entrar.

Sizing (dos modelos, para mostrar la diferencia):
- RISK_BASED (recomendado): fija la pérdida máxima en % de la cuenta. El tamaño
  de posición se despeja de la distancia al SL. El leverage sale como
  consecuencia, no como input de riesgo.
- MARGIN_BASED (el actual de PumpXia): margen = cuenta × risk%, con leverage
  fijo. Se incluye para comparar y ver por qué el primero es más seguro.

Todo el PnL se reporta en R (edge puro) y en USD sobre la cuenta real.
"""

from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from core.models import Candle
from core import precision_tracker as pt


@dataclass
class BacktestConfig:
    account_usd: float = 8000.0
    risk_pct: float = 1.0                 # % de cuenta arriesgado por trade
    sizing_model: str = "RISK_BASED"      # RISK_BASED | MARGIN_BASED
    leverage: int = 10                    # solo informativo en RISK_BASED
    taker_fee_pct: float = 0.06
    slippage_pct: float = 0.03
    intra_candle_policy: str = pt.POLICY_WORST_CASE
    max_hold_candles: int = 240           # expira el trade si no toca nada
    one_trade_per_symbol: bool = True     # no re-entrar si hay trade abierto
    min_history_candles: int = 160        # velas mínimas antes de evaluar
    warmup_step: int = 3                   # evaluar cada N velas (3 = 3x más rápido)
    signal_window: int = 200              # velas pasadas que ve la señal (acota copia)

    # ---- Gestión de salida (exit management) ----
    # Config validada en 208 días: BE_PLUS_TRAIL (BE tras movimiento a favor +
    # trailing) fue la mejor gestión; el reparto [100] (todo en TP1, scalp
    # rápido) capturó mejor los impulsos cortos de pump-dump. Kevin lo eligió:
    # "ganancia = salida" + "prefiero BE que SL".
    exit_mode: str = "BE_PLUS_TRAIL"      # STATIC | BE_AFTER_TP1 | BE_AT_1PCT | TRAIL_ATR | TRAIL_SWING | BE_PLUS_TRAIL | SCALP_R
    be_trigger_pct: float = 0.6           # mover a BE cuando el precio va +X% a favor (defensivo)
    # ---- Scalp agresivo (hipótesis: capturar el +0.5R que ya aparece) ----
    # SCALP_R: sale a scalp_target_r de ganancia (fija), y mueve a BE muy pronto
    # (tras scalp_be_at_r de MFE) para que las reversiones cierren en ~0, no en SL.
    # Nace de que 47% de los perdedores llegaron a +0.5R antes de revertir.
    scalp_target_r: float = 0.5           # objetivo de salida en R
    scalp_be_at_r: float = 0.3            # mover a BE cuando el MFE supera este R
    be_offset_pct: float = 0.05           # BE con colchón (cubre fees): SL a entry ± offset
    trail_atr_mult: float = 1.5           # trailing a N×ATR del precio máximo alcanzado
    trail_activate_r: float = 1.0         # activar trailing recién tras +X R de MFE
    atr_period_exit: int = 14
    tp_close_percents: tuple = (100.0, 100.0, 100.0)  # todo en TP1 (scalp rápido, ganancia=salida)


@dataclass
class SimTrade:
    symbol: str
    direction: str
    entry_idx: int
    entry_ms: int
    entry: float
    tps: Dict[str, float]
    sl: float
    tp_close_percents: List[float]
    grade: str = ""
    entry_score: float = 0.0
    smc_setup: str = ""
    # Resultado
    outcome: str = ""
    first_touch: str = ""
    exit_idx: int = 0
    pnl_pct: float = 0.0
    pnl_r: float = 0.0
    pnl_usd: float = 0.0
    mfe_pct: float = 0.0
    mae_pct: float = 0.0
    mfe_r: float = 0.0
    mae_r: float = 0.0
    risk_usd: float = 0.0
    notional_usd: float = 0.0
    regime: str = "UNKNOWN"    # BULL | BEAR | RANGE en el momento de la entrada

    def to_dict(self) -> Dict[str, Any]:
        return {
            "symbol": self.symbol, "direction": self.direction,
            "entry_ms": self.entry_ms, "entry": self.entry,
            "tp1": self.tps.get("tp1", 0), "tp2": self.tps.get("tp2", 0),
            "tp3": self.tps.get("tp3", 0), "sl": self.sl,
            "grade": self.grade, "entry_score": self.entry_score,
            "smc_setup": self.smc_setup, "outcome": self.outcome,
            "first_touch": self.first_touch, "hold_candles": self.exit_idx - self.entry_idx,
            "pnl_pct": round(self.pnl_pct, 4), "pnl_r": round(self.pnl_r, 3),
            "pnl_usd": round(self.pnl_usd, 2), "regime": self.regime,
            "mfe_r": round(self.mfe_r, 3), "mae_r": round(self.mae_r, 3),
            "risk_usd": round(self.risk_usd, 2), "notional_usd": round(self.notional_usd, 2),
        }


def _position_sizing(cfg: BacktestConfig, entry: float, sl: float) -> Dict[str, float]:
    """Devuelve risk_usd, notional_usd y qty según el modelo de sizing.

    RISK_BASED: la pérdida al SL es exactamente risk_pct de la cuenta.
        risk_usd = cuenta * risk%
        sl_distance_frac = |entry - sl| / entry
        notional = risk_usd / sl_distance_frac   (así, perder sl_distance del
                   nocional == risk_usd)
    MARGIN_BASED: replica PumpXia actual (margen = cuenta*risk%, notional*=lev).
    """
    risk_usd = cfg.account_usd * (cfg.risk_pct / 100.0)
    sl_frac = abs(entry - sl) / entry if entry > 0 and sl > 0 else 0.0
    if cfg.sizing_model == "MARGIN_BASED":
        margin = cfg.account_usd * (cfg.risk_pct / 100.0)
        notional = margin * max(1, cfg.leverage)
        # En este modelo la pérdida real al SL NO es risk_usd; se calcula:
        real_risk = notional * sl_frac
        return {"risk_usd": real_risk, "notional_usd": notional, "sl_frac": sl_frac}
    # RISK_BASED
    if sl_frac <= 0:
        return {"risk_usd": 0.0, "notional_usd": 0.0, "sl_frac": 0.0}
    notional = risk_usd / sl_frac
    return {"risk_usd": risk_usd, "notional_usd": notional, "sl_frac": sl_frac}


class WalkForwardBacktester:
    """Motor de backtest sin lookahead para un símbolo.

    ``signal_fn`` recibe (candles_hasta_ahora, symbol) y devuelve un dict con la
    señal reconstruida o None. Se inyecta desde afuera para no acoplar el motor
    a la versión concreta de PumpXia (facilita tests y evita import circular).
    El dict debe traer: direction, entry, tp1..tp3, sl, tp_close_percents,
    grade, entry_score, smc_setup, confirmed(bool).
    """

    def __init__(self, cfg: BacktestConfig, signal_fn: Callable[[List[Candle], str], Optional[Dict[str, Any]]]):
        self.cfg = cfg
        self.signal_fn = signal_fn

    def run_symbol(self, symbol: str, candles: List[Candle]) -> List[SimTrade]:
        cfg = self.cfg
        trades: List[SimTrade] = []
        n = len(candles)
        if n < cfg.min_history_candles + 5:
            return trades

        open_until_idx = -1  # índice hasta el cual hay un trade abierto (one-per-symbol)
        step = max(1, int(cfg.warmup_step))

        # Progreso: reportar cada ~5% para no dejar la consola muda.
        total_span = max(1, (n - 1) - cfg.min_history_candles)
        next_report = 0.0
        report_cb = getattr(self, "progress_cb", None)

        i = cfg.min_history_candles
        while i < n - 1:
            # Progreso.
            frac = (i - cfg.min_history_candles) / total_span
            if report_cb and frac >= next_report:
                report_cb(symbol, frac, len(trades))
                next_report = frac + 0.05

            if cfg.one_trade_per_symbol and i <= open_until_idx:
                i += step
                continue

            # SIN LOOKAHEAD: hasta i inclusive. Usamos slice de vista mínima
            # (la señal solo lee candles[-N:], así que no hace falta copiar todo
            # el histórico cada vez; pasamos una ventana acotada por seguridad).
            lo = max(0, i + 1 - cfg.signal_window)
            window = candles[lo : i + 1]
            try:
                sig = self.signal_fn(window, symbol)
            except Exception:
                sig = None

            if not sig or not sig.get("confirmed"):
                i += step
                continue

            direction = str(sig.get("direction", "")).upper()
            entry = float(sig.get("entry", candles[i].close) or candles[i].close)
            sl = float(sig.get("sl", 0) or 0)
            tps = {
                "tp1": float(sig.get("tp1", 0) or 0),
                "tp2": float(sig.get("tp2", 0) or 0),
                "tp3": float(sig.get("tp3", 0) or 0),
            }
            if direction not in {"LONG", "SHORT"} or sl <= 0 or entry <= 0:
                i += step
                continue

            sizing = _position_sizing(cfg, entry, sl)

            trade = SimTrade(
                symbol=symbol, direction=direction, entry_idx=i,
                entry_ms=int(candles[i].time), entry=entry, tps=tps, sl=sl,
                tp_close_percents=list(cfg.tp_close_percents),
                grade=str(sig.get("grade", "")), entry_score=float(sig.get("entry_score", 0) or 0),
                smc_setup=str(sig.get("smc_setup", "")),
                risk_usd=sizing["risk_usd"], notional_usd=sizing["notional_usd"],
                regime=self._regime_at(candles, i),
            )
            self._resolve_trade(trade, candles)
            trades.append(trade)
            open_until_idx = trade.exit_idx
            i = max(i + 1, trade.exit_idx + 1) if cfg.one_trade_per_symbol else i + step

        if report_cb:
            report_cb(symbol, 1.0, len(trades))
        return trades

    def _resolve_trade(self, trade: SimTrade, candles: List[Candle]) -> None:
        """Simula el trade contra las velas FUTURAS con gestión de salida dinámica.

        El SL puede MOVERSE durante el trade según cfg.exit_mode:
        - STATIC: SL fijo (comportamiento v1).
        - BE_AFTER_TP1: al tocar TP1, mueve SL a break-even (+offset).
        - BE_AT_1PCT: al ir +be_trigger_pct% a favor, mueve SL a BE.
        - TRAIL_ATR: trailing stop a trail_atr_mult×ATR del máximo alcanzado.
        - BE_PLUS_TRAIL: BE tras TP1, y después trailing.
        Cada vela evalúa el SL VIGENTE (móvil), no el inicial. Así se rescata la
        excursión favorable (MFE) que en STATIC se perdía.
        """
        cfg = self.cfg
        start = trade.entry_idx + 1
        end = min(len(candles), start + cfg.max_hold_candles)
        future = candles[start:end]
        if not future:
            trade.outcome = "NO_FUTURE"
            trade.exit_idx = trade.entry_idx
            return

        direction = trade.direction
        entry = trade.entry
        sign = 1.0 if direction == "LONG" else -1.0
        initial_sl = trade.sl
        risk_dist = abs(entry - initial_sl)  # 1R en precio

        # ATR para trailing (calculado sobre la historia previa a la entrada).
        atr_abs = self._atr_abs(candles[max(0, trade.entry_idx - cfg.atr_period_exit): trade.entry_idx + 1])

        tstate: Dict[str, Any] = {
            "direction": direction, "entry": entry, "sl": initial_sl,
            "tp1": trade.tps["tp1"], "tp2": trade.tps["tp2"], "tp3": trade.tps["tp3"],
            "tp_hits": {"tp1": False, "tp2": False, "tp3": False}, "sl_hit": False,
            "highest_tp_hit": "",
            "settings": {"tp_close_percents": trade.tp_close_percents},
            "structure": {"stop_mode": "INITIAL"},
        }

        active_sl = initial_sl
        best_price = entry           # extremo más favorable alcanzado
        exit_idx = end - 1
        exit_reason = "EXPIRE"
        for offset, c in enumerate(future):
            pt.update_trade_excursions(tstate, [c])

            # Actualizar el mejor precio a favor.
            if direction == "LONG":
                best_price = max(best_price, c.high)
                fav_move = (best_price - entry)
            else:
                best_price = min(best_price, c.low)
                fav_move = (entry - best_price)
            fav_r = fav_move / risk_dist if risk_dist > 0 else 0.0

            # ---- Gestión de salida: mover el SL según la regla ----
            new_sl = self._manage_stop(
                cfg, direction, entry, initial_sl, active_sl, best_price,
                fav_r, atr_abs, tstate["tp_hits"]["tp1"], c,
            )
            if direction == "LONG":
                active_sl = max(active_sl, new_sl)   # el SL solo sube
            else:
                active_sl = min(active_sl, new_sl) if new_sl > 0 else active_sl  # solo baja
            tstate["sl"] = active_sl

            # ---- Evaluar toques contra el SL VIGENTE ----
            touches = pt.walk_touch_sequence(
                direction=direction, candles=[c], tps=trade.tps, sl=active_sl,
                already_hit={
                    "tp1": tstate["tp_hits"]["tp1"], "tp2": tstate["tp_hits"]["tp2"],
                    "tp3": tstate["tp_hits"]["tp3"], "sl": tstate["sl_hit"],
                },
                policy=cfg.intra_candle_policy,
            )
            for t in touches:
                if t.event == "SL":
                    tstate["sl_hit"] = True
                    # Marcar el modo de stop para que estimate_net_pnl lo lea.
                    if active_sl != initial_sl:
                        moved_to_be = (sign * (active_sl - entry)) >= -cfg.be_offset_pct/100*entry
                        tstate["structure"]["stop_mode"] = "BREAK_EVEN_ACTIVE" if moved_to_be else "TRAIL_LAST_SWING"
                        tstate["structure"]["be_hit"] = moved_to_be
                        tstate["structure"]["be_price"] = active_sl if moved_to_be else 0.0
                        tstate["structure"]["trail_hit"] = not moved_to_be
                        tstate["structure"]["active_sl"] = active_sl
                else:
                    key = t.event.lower()
                    tstate["tp_hits"][key] = True
                    order = {"TP1": 1, "TP2": 2, "TP3": 3}
                    if order.get(t.event, 0) >= order.get(tstate["highest_tp_hit"], 0):
                        tstate["highest_tp_hit"] = t.event
            pt.append_touch_sequence(tstate, touches)

            # ---- Salida SCALP: cerrar al alcanzar scalp_target_r de ganancia ----
            # Hipótesis: capturar el +0.5R que aparece en 47% de los trades antes
            # de que reviertan. Si el high/low de la vela alcanza el target en R,
            # se cierra ahí (asumimos ejecución al nivel objetivo). Prioriza el SL
            # si ya se tocó en esta vela (política conservadora).
            if cfg.exit_mode == "SCALP_R" and not tstate["sl_hit"]:
                target_price = entry + sign * cfg.scalp_target_r * risk_dist
                hit_target = (c.high >= target_price) if direction == "LONG" else (c.low <= target_price)
                if hit_target:
                    tstate["scalp_exit"] = True
                    tstate["scalp_exit_price"] = target_price
                    exit_idx = start + offset
                    exit_reason = "SCALP_TP"
                    break

            if tstate["sl_hit"] or tstate["tp_hits"]["tp3"]:
                exit_idx = start + offset
                exit_reason = "SL" if tstate["sl_hit"] else "TP3"
                break

        outcome = pt.resolve_daily_outcome(tstate)
        # Salida por scalp: PnL directo al target en R, menos costos.
        if tstate.get("scalp_exit"):
            gross_r = cfg.scalp_target_r
            # Descontar fees (2 piernas) y slippage en R.
            cost_pct = 2 * cfg.taker_fee_pct + 2 * cfg.slippage_pct
            initial_risk_pct = risk_dist / entry * 100.0 if entry > 0 else 0.0
            cost_r = (cost_pct / initial_risk_pct) if initial_risk_pct > 0 else 0.0
            trade.outcome = "SCALP_TP"
            trade.first_touch = "SCALP_TP"
            trade.exit_idx = exit_idx
            trade.pnl_r = round(gross_r - cost_r, 3)
            trade.pnl_pct = round(trade.pnl_r * initial_risk_pct, 4)
            trade.mfe_pct = float(tstate.get("mfe_pct", 0.0))
            trade.mae_pct = float(tstate.get("mae_pct", 0.0))
            trade.mfe_r = round(trade.mfe_pct / initial_risk_pct, 3) if initial_risk_pct > 0 else 0.0
            trade.mae_r = round(trade.mae_pct / initial_risk_pct, 3) if initial_risk_pct > 0 else 0.0
            trade.pnl_usd = trade.notional_usd * (trade.pnl_pct / 100.0)
            return

        # IMPORTANTE: para estimate_net_pnl usamos el SL VIGENTE (para el % neto,
        # que refleja dónde cerró de verdad). Pero R debe medirse SIEMPRE contra
        # el riesgo INICIAL (entry→SL original), no contra el SL movido a BE/trail.
        # Si no, un cierre en BE con SL casi = entry infla R a valores absurdos.
        pnl = pt.estimate_net_pnl(
            tstate, taker_fee_pct=cfg.taker_fee_pct, slippage_pct=cfg.slippage_pct
        )
        trade.outcome = outcome["final"]
        trade.first_touch = str(tstate.get("first_touch_event", ""))
        trade.exit_idx = exit_idx
        trade.pnl_pct = pnl.get("pnl_pct", 0.0)
        # R re-escalado contra el riesgo inicial en precio (1R = risk_dist).
        initial_risk_pct = risk_dist / entry * 100.0 if entry > 0 else 0.0
        trade.pnl_r = round(trade.pnl_pct / initial_risk_pct, 3) if initial_risk_pct > 0 else 0.0
        trade.mfe_pct = float(tstate.get("mfe_pct", 0.0))
        trade.mae_pct = float(tstate.get("mae_pct", 0.0))
        # MFE/MAE en R también contra el riesgo inicial (consistente con pnl_r).
        trade.mfe_r = round(trade.mfe_pct / initial_risk_pct, 3) if initial_risk_pct > 0 else 0.0
        trade.mae_r = round(trade.mae_pct / initial_risk_pct, 3) if initial_risk_pct > 0 else 0.0
        trade.pnl_usd = trade.notional_usd * (trade.pnl_pct / 100.0)

    def _manage_stop(self, cfg, direction, entry, initial_sl, active_sl, best_price,
                     fav_r, atr_abs, tp1_hit, candle) -> float:
        """Devuelve el nuevo SL sugerido según exit_mode. No mueve en contra."""
        mode = cfg.exit_mode
        sign = 1.0 if direction == "LONG" else -1.0
        be_offset = cfg.be_offset_pct / 100.0 * entry
        be_price = entry + sign * be_offset  # BE con colchón a favor (cubre fees)

        if mode == "STATIC":
            return initial_sl

        if mode == "SCALP_R":
            # BE muy temprano: apenas el MFE supera scalp_be_at_r, el SL va a BE.
            # Así las reversiones cierran en ~0 en vez de -1R.
            if fav_r >= cfg.scalp_be_at_r:
                return be_price
            return initial_sl

        if mode == "BE_AFTER_TP1":
            return be_price if tp1_hit else initial_sl

        if mode == "BE_AT_1PCT":
            fav_pct = sign * (best_price - entry) / entry * 100.0
            return be_price if fav_pct >= cfg.be_trigger_pct else initial_sl

        if mode in ("TRAIL_ATR", "BE_PLUS_TRAIL"):
            # Primero BE (en BE_PLUS_TRAIL tras TP1; en TRAIL_ATR tras activar).
            base = initial_sl
            if mode == "BE_PLUS_TRAIL" and tp1_hit:
                base = be_price
            # Activar trailing recién tras trail_activate_r de MFE.
            if fav_r >= cfg.trail_activate_r and atr_abs > 0:
                trail = best_price - sign * cfg.trail_atr_mult * atr_abs
                if direction == "LONG":
                    return max(base, trail)
                return min(base, trail) if base > 0 else trail
            return base

        return initial_sl

    @staticmethod
    def _regime_at(candles: List[Candle], idx: int) -> str:
        """Régimen de tendencia en el momento idx, SIN LOOKAHEAD (solo velas <= idx).

        Proxy simple: EMA rápida (20) vs lenta (60) sobre los cierres hasta idx,
        más la pendiente. BULL si rápida > lenta y sube; BEAR si lo contrario;
        RANGE si están cerca. Es una etiqueta de contexto para el reporte, no
        parte de la decisión de entrada.
        """
        lo = max(0, idx - 80)
        closes = [c.close for c in candles[lo: idx + 1]]
        if len(closes) < 30:
            return "UNKNOWN"

        def ema(vals, period):
            k = 2 / (period + 1)
            e = vals[0]
            for v in vals[1:]:
                e = v * k + e * (1 - k)
            return e

        fast = ema(closes, 20)
        slow = ema(closes, 60)
        diff_pct = (fast - slow) / slow * 100 if slow else 0.0
        if diff_pct > 0.15:
            return "BULL"
        if diff_pct < -0.15:
            return "BEAR"
        return "RANGE"

    def _atr_abs(self, candles: List[Candle], period: int = 14) -> float:
        """ATR absoluto (en precio) para el trailing."""
        if len(candles) < 2:
            return 0.0
        trs = []
        for i in range(1, len(candles)):
            c, p = candles[i], candles[i - 1]
            trs.append(max(c.high - c.low, abs(c.high - p.close), abs(c.low - p.close)))
        return sum(trs) / len(trs) if trs else 0.0
