from __future__ import annotations

"""PumpXia Backtest · Métricas.

Convierte una lista de trades simulados en las métricas que de verdad definen
si un sistema es operable. El foco NO es el win rate: es la expectancy neta en
R y la supervivencia de la cuenta (drawdown).
"""

from dataclasses import dataclass
from typing import Any, Dict, List

from backtest.walk_forward import SimTrade


@dataclass
class BacktestReport:
    total_trades: int = 0
    wins: int = 0
    losses: int = 0
    breakeven: int = 0
    win_rate: float = 0.0
    avg_win_r: float = 0.0
    avg_loss_r: float = 0.0
    expectancy_r: float = 0.0          # R esperado por trade — la métrica clave
    total_r: float = 0.0
    profit_factor: float = 0.0
    total_pnl_usd: float = 0.0
    final_equity_usd: float = 0.0
    return_pct: float = 0.0
    max_drawdown_usd: float = 0.0
    max_drawdown_pct: float = 0.0
    max_consecutive_losses: int = 0
    avg_mfe_r: float = 0.0
    avg_mae_r: float = 0.0
    by_direction: Dict[str, Any] = None
    by_grade: Dict[str, Any] = None
    by_regime: Dict[str, Any] = None
    by_dir_regime: Dict[str, Any] = None
    verdict: str = ""

    def to_dict(self) -> Dict[str, Any]:
        d = self.__dict__.copy()
        return d


def _summarize(trades: List[SimTrade]) -> Dict[str, Any]:
    if not trades:
        return {"n": 0, "expectancy_r": 0.0, "win_rate": 0.0, "total_r": 0.0, "pnl_usd": 0.0}
    rs = [t.pnl_r for t in trades]
    wins = [r for r in rs if r > 0.01]
    losses = [r for r in rs if r < -0.01]
    n = len(trades)
    return {
        "n": n,
        "win_rate": round(len(wins) / n * 100, 1) if n else 0.0,
        "avg_win_r": round(sum(wins) / len(wins), 3) if wins else 0.0,
        "avg_loss_r": round(sum(losses) / len(losses), 3) if losses else 0.0,
        "expectancy_r": round(sum(rs) / n, 4) if n else 0.0,
        "total_r": round(sum(rs), 2),
        "pnl_usd": round(sum(t.pnl_usd for t in trades), 2),
    }


def compute_report(trades: List[SimTrade], account_usd: float) -> BacktestReport:
    rep = BacktestReport()
    rep.by_direction = {}
    rep.by_grade = {}
    if not trades:
        rep.verdict = "SIN TRADES: el sistema no generó señales confirmadas en el histórico."
        rep.final_equity_usd = account_usd
        return rep

    # Ordenar por tiempo de entrada para la curva de equity.
    trades = sorted(trades, key=lambda t: t.entry_ms)
    rs = [t.pnl_r for t in trades]
    wins = [r for r in rs if r > 0.01]
    losses = [r for r in rs if r < -0.01]
    be = [r for r in rs if -0.01 <= r <= 0.01]

    rep.total_trades = len(trades)
    rep.wins = len(wins)
    rep.losses = len(losses)
    rep.breakeven = len(be)
    rep.win_rate = round(len(wins) / len(trades) * 100, 1)
    rep.avg_win_r = round(sum(wins) / len(wins), 3) if wins else 0.0
    rep.avg_loss_r = round(sum(losses) / len(losses), 3) if losses else 0.0
    rep.expectancy_r = round(sum(rs) / len(rs), 4)
    rep.total_r = round(sum(rs), 2)
    gross_win = sum(wins)
    gross_loss = abs(sum(losses))
    rep.profit_factor = round(gross_win / gross_loss, 2) if gross_loss > 0 else float("inf")
    rep.avg_mfe_r = round(sum(t.mfe_r for t in trades) / len(trades), 3)
    rep.avg_mae_r = round(sum(t.mae_r for t in trades) / len(trades), 3)

    # Curva de equity en USD y drawdown.
    equity = account_usd
    peak = account_usd
    max_dd_usd = 0.0
    max_dd_pct = 0.0
    consec = 0
    max_consec = 0
    for t in trades:
        equity += t.pnl_usd
        if equity > peak:
            peak = equity
        dd = peak - equity
        if dd > max_dd_usd:
            max_dd_usd = dd
            max_dd_pct = dd / peak * 100 if peak > 0 else 0.0
        if t.pnl_r < -0.01:
            consec += 1
            max_consec = max(max_consec, consec)
        else:
            consec = 0

    rep.total_pnl_usd = round(sum(t.pnl_usd for t in trades), 2)
    rep.final_equity_usd = round(equity, 2)
    rep.return_pct = round((equity - account_usd) / account_usd * 100, 2)
    rep.max_drawdown_usd = round(max_dd_usd, 2)
    rep.max_drawdown_pct = round(max_dd_pct, 2)
    rep.max_consecutive_losses = max_consec

    for d in ("LONG", "SHORT"):
        rep.by_direction[d] = _summarize([t for t in trades if t.direction == d])
    for g in sorted({t.grade for t in trades if t.grade}):
        rep.by_grade[g] = _summarize([t for t in trades if t.grade == g])

    # Desglose por régimen de mercado y por dirección×régimen: la prueba real
    # de si el sistema opera cada lado donde corresponde.
    rep.by_regime = {}
    rep.by_dir_regime = {}
    for reg in ("BULL", "BEAR", "RANGE"):
        sub = [t for t in trades if getattr(t, "regime", "") == reg]
        if sub:
            rep.by_regime[reg] = _summarize(sub)
    for d in ("LONG", "SHORT"):
        for reg in ("BULL", "BEAR", "RANGE"):
            sub = [t for t in trades if t.direction == d and getattr(t, "regime", "") == reg]
            if sub:
                rep.by_dir_regime[f"{d}/{reg}"] = _summarize(sub)

    rep.verdict = _verdict(rep)
    return rep


def _verdict(rep: BacktestReport) -> str:
    """Lectura honesta del resultado. Expectancy manda, no el win rate."""
    if rep.total_trades < 30:
        return (f"MUESTRA INSUFICIENTE ({rep.total_trades} trades). "
                "Necesitás 200+ para confiar en estos números. No operar con esto.")
    if rep.expectancy_r <= 0:
        return (f"EDGE NEGATIVO (expectancy {rep.expectancy_r:+.3f}R). "
                "El sistema pierde plata a largo plazo tal como está. NO operar.")
    if rep.expectancy_r < 0.1:
        return (f"EDGE MARGINAL (expectancy {rep.expectancy_r:+.3f}R). "
                "Positivo pero frágil: fees, slippage o un mal mes lo dan vuelta. "
                "Afinar antes de arriesgar capital.")
    verdict = (f"EDGE POSITIVO (expectancy {rep.expectancy_r:+.3f}R por trade, "
               f"profit factor {rep.profit_factor}). ")
    if rep.max_drawdown_pct > 30:
        verdict += (f"PERO drawdown máximo {rep.max_drawdown_pct:.0f}% es alto: "
                    "reducí el riesgo por trade antes de operar.")
    else:
        verdict += (f"Drawdown máximo {rep.max_drawdown_pct:.0f}% tolerable. "
                    "Candidato a forward testing prolongado antes de capital real.")
    return verdict


def format_report(rep: BacktestReport, cfg_desc: str = "") -> str:
    lines = []
    lines.append("=" * 70)
    lines.append("PUMPXIA · REPORTE DE BACKTEST")
    if cfg_desc:
        lines.append(cfg_desc)
    lines.append("=" * 70)
    lines.append(f"Trades totales:      {rep.total_trades}")
    lines.append(f"Win rate:            {rep.win_rate}%  ({rep.wins}W / {rep.losses}L / {rep.breakeven}BE)")
    lines.append(f"Expectancy:          {rep.expectancy_r:+.4f} R por trade  ← MÉTRICA CLAVE")
    lines.append(f"Total acumulado:     {rep.total_r:+.1f} R")
    lines.append(f"Profit factor:       {rep.profit_factor}")
    lines.append(f"Ganador promedio:    {rep.avg_win_r:+.3f} R")
    lines.append(f"Perdedor promedio:   {rep.avg_loss_r:+.3f} R")
    lines.append(f"MFE/MAE promedio:    {rep.avg_mfe_r:+.2f}R a favor / {rep.avg_mae_r:+.2f}R en contra")
    lines.append("-" * 70)
    lines.append(f"Cuenta inicial:      ${rep.final_equity_usd - rep.total_pnl_usd:,.2f}")
    lines.append(f"Cuenta final:        ${rep.final_equity_usd:,.2f}  ({rep.return_pct:+.2f}%)")
    lines.append(f"PnL total:           ${rep.total_pnl_usd:+,.2f}")
    lines.append(f"Drawdown máximo:     ${rep.max_drawdown_usd:,.2f}  ({rep.max_drawdown_pct:.1f}%)")
    lines.append(f"Peor racha:          {rep.max_consecutive_losses} pérdidas seguidas")
    lines.append("-" * 70)
    if rep.by_direction:
        for d, s in rep.by_direction.items():
            if s["n"]:
                lines.append(f"  {d}: {s['n']} trades · exp {s['expectancy_r']:+.3f}R · "
                             f"win {s['win_rate']}% · {s['total_r']:+.1f}R · ${s['pnl_usd']:+,.0f}")
    if rep.by_grade:
        lines.append("  Por grado:")
        for g, s in rep.by_grade.items():
            if s["n"]:
                lines.append(f"    {g}: {s['n']} trades · exp {s['expectancy_r']:+.3f}R · win {s['win_rate']}%")
    if rep.by_regime:
        lines.append("  Por régimen de mercado:")
        for reg, s in rep.by_regime.items():
            if s["n"]:
                lines.append(f"    {reg}: {s['n']} trades · exp {s['expectancy_r']:+.3f}R · "
                             f"win {s['win_rate']}% · {s['total_r']:+.1f}R")
    if rep.by_dir_regime:
        lines.append("  Dirección × régimen (¿opera cada lado donde debe?):")
        for key, s in rep.by_dir_regime.items():
            if s["n"]:
                flag = ""
                # Marcar los casos "contra tendencia": SHORT en BULL, LONG en BEAR.
                if key in ("SHORT/BULL", "LONG/BEAR"):
                    flag = "  ⚠️ contra-tendencia"
                lines.append(f"    {key}: {s['n']} trades · exp {s['expectancy_r']:+.3f}R · "
                             f"win {s['win_rate']}%{flag}")
    lines.append("=" * 70)
    lines.append("VEREDICTO: " + rep.verdict)
    lines.append("=" * 70)
    return "\n".join(lines)
