from __future__ import annotations

import json
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import List


def _norm_three(values, default):
    vals = list(values or default)
    vals = [float(x) for x in vals[:3]]
    while len(vals) < 3:
        vals.append(float(default[len(vals)]))
    return vals


@dataclass
class TraderSettings:
    autopilot_enabled: bool = False
    leverage: int = 2
    risk_percent: float = 1.0
    account_balance_usdt: float = 500.0
    # v5.1: por compatibilidad el nombre queda tp_roi_percents,
    # pero el significado cambió: ahora son % reales de movimiento del precio.
    # Ej: /tp 1 3 5 = TP a +1%, +3%, +5% de precio; el ROI se calcula con la palanca.
    tp_roi_percents: List[float] = None
    tp_close_percents: List[float] = None
    # v5.1: por compatibilidad el nombre queda sl_roi_percent,
    # pero el significado cambió: ahora es % real de movimiento del precio.
    # Ej: /sl 2 = SL a 2% de precio; ROI = 2 * leverage.
    sl_roi_percent: float = 2.0
    sl_mode: str = "DYNAMIC"  # DYNAMIC = SL estructural con tope | FIXED = /sl manual
    mode: str = "SIGNAL_ONLY"  # SIGNAL_ONLY | PAPER | LIVE_GUARDED
    objective_mode: str = "DYNAMIC"  # DYNAMIC = OBJ del mercado | FIXED = /tp manual

    def __post_init__(self):
        self.leverage = int(max(1, min(125, int(float(self.leverage or 1)))))
        self.risk_percent = float(max(0.0, min(100.0, float(self.risk_percent or 0))))
        self.account_balance_usdt = float(max(0.0, float(self.account_balance_usdt or 0)))
        self.tp_roi_percents = _norm_three(self.tp_roi_percents, [0.8, 1.5, 2.5])
        self.tp_close_percents = _norm_three(self.tp_close_percents, [20.0, 50.0, 100.0])
        self.sl_roi_percent = float(max(0.0, float(self.sl_roi_percent or 0)))
        self.sl_mode = str(self.sl_mode or "DYNAMIC").upper()
        if self.sl_mode not in {"DYNAMIC", "FIXED"}:
            self.sl_mode = "DYNAMIC"
        self.mode = str(self.mode or "SIGNAL_ONLY").upper()
        self.objective_mode = str(self.objective_mode or "DYNAMIC").upper()
        if self.objective_mode not in {"DYNAMIC", "FIXED"}:
            self.objective_mode = "DYNAMIC"

    @property
    def position_margin_usdt(self) -> float:
        return max(0.0, self.account_balance_usdt * (self.risk_percent / 100.0))

    @property
    def notional_usdt(self) -> float:
        return self.position_margin_usdt * self.leverage

    @property
    def tp_price_percents(self) -> List[float]:
        return list(self.tp_roi_percents)

    @property
    def uses_dynamic_objectives(self) -> bool:
        return self.objective_mode == "DYNAMIC"

    @property
    def sl_price_percent(self) -> float:
        return float(self.sl_roi_percent)

    def tp_roi_for(self, tp_price_percent: float) -> float:
        return float(tp_price_percent) * float(self.leverage)

    def sl_roi(self) -> float:
        return float(self.sl_price_percent) * float(self.leverage)

    def targets_for_short(self, entry: float) -> dict:
        return self._targets(entry, "SHORT")

    def targets_for_long(self, entry: float) -> dict:
        return self._targets(entry, "LONG")

    def _targets(self, entry: float, direction: str) -> dict:
        if entry <= 0 or self.leverage <= 0:
            return {"entry": entry, "tps": [], "sl": 0.0}
        direction = direction.upper()
        tps = []
        if self.uses_dynamic_objectives:
            # En modo DYNAMIC no inventamos TP por porcentaje. Los OBJ vienen de la fila/audit.
            tps = []
        else:
            for price_pct in self.tp_price_percents:
                if price_pct <= 0:
                    tps.append(0.0)
                    continue
                if direction == "LONG":
                    tps.append(entry * (1 + price_pct / 100.0))
                else:
                    tps.append(entry * (1 - price_pct / 100.0))
        sl_move_pct = self.sl_price_percent
        if direction == "LONG":
            sl = entry * (1 - sl_move_pct / 100.0)
        else:
            sl = entry * (1 + sl_move_pct / 100.0)
        return {"entry": entry, "tps": tps, "sl": sl}


class TraderSettingsStore:
    def __init__(self, path: str | Path = "data/trader_settings.json"):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def load(self) -> TraderSettings:
        if not self.path.exists():
            s = TraderSettings()
            self.save(s)
            return s
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            valid = {f.name for f in fields(TraderSettings)}
            raw = {k: v for k, v in dict(raw).items() if k in valid}
            s = TraderSettings(**raw)
            # Migración segura desde versiones viejas: 0/0/0 implica objetivos dinámicos.
            if all(float(x) == 0.0 for x in s.tp_roi_percents):
                s.objective_mode = "DYNAMIC"
            self.save(s)
            return s
        except Exception:
            s = TraderSettings()
            self.save(s)
            return s

    def save(self, settings: TraderSettings) -> None:
        settings = TraderSettings(**asdict(settings))
        self.path.write_text(json.dumps(asdict(settings), ensure_ascii=False, indent=2), encoding="utf-8")

    def set_risk(self, value: float) -> None:
        s = self.load(); s.risk_percent = max(0.0, min(100.0, float(value))); self.save(s)

    def set_leverage(self, value: int) -> None:
        s = self.load(); s.leverage = int(max(1, min(125, int(value)))); self.save(s)

    def set_tp_roi(self, values: List[float]) -> None:
        # Modo manual/fijo: sólo se usa cuando el usuario lo pide explícitamente.
        s = self.load(); s.tp_roi_percents = _norm_three(values, s.tp_roi_percents); s.objective_mode = "FIXED"; self.save(s)

    def set_tp_dynamic(self) -> None:
        s = self.load()
        s.objective_mode = "DYNAMIC"
        s.tp_roi_percents = [0.0, 0.0, 0.0]
        s.tp_close_percents = [20.0, 50.0, 100.0]
        self.save(s)

    def set_tp_close_default(self) -> None:
        s = self.load(); s.tp_close_percents = [20.0, 50.0, 100.0]; self.save(s)

    def set_sl_default(self) -> None:
        s = self.load(); s.sl_mode = "DYNAMIC"; s.sl_roi_percent = 2.0; self.save(s)

    def patch_tp_close(self, values: List[float]) -> None:
        s = self.load()
        current = _norm_three(s.tp_close_percents, [25.0, 50.0, 100.0])
        incoming = _norm_three(values, current)
        patched = [current[i] if float(incoming[i]) == 0.0 else float(incoming[i]) for i in range(3)]
        s.tp_close_percents = patched
        self.save(s)

    def set_sl_roi(self, value: float) -> None:
        # v5.1: mantiene nombre por compatibilidad, pero setea SL por % real de precio.
        s = self.load(); s.sl_mode = "FIXED"; s.sl_roi_percent = max(0.0, float(value)); self.save(s)

    def set_balance(self, value: float) -> None:
        s = self.load(); s.account_balance_usdt = max(0.0, float(value)); self.save(s)

    def set_mode(self, value: str) -> None:
        s = self.load()
        mode = str(value or "SIGNAL_ONLY").upper()
        if mode in {"SIGNAL", "SIGNAL_ONLY"}: mode = "SIGNAL_ONLY"
        elif mode == "LIVE": mode = "LIVE_GUARDED"
        elif mode not in {"PAPER", "LIVE_GUARDED"}: mode = "SIGNAL_ONLY"
        s.mode = mode
        if mode != "LIVE_GUARDED":
            s.autopilot_enabled = False
        self.save(s)

    def set_autopilot(self, enabled: bool) -> None:
        s = self.load(); s.autopilot_enabled = bool(enabled); self.save(s)

    def apply_action(self, action: str) -> TraderSettings:
        s = self.load()
        if action == "autopilot_toggle":
            s.autopilot_enabled = not s.autopilot_enabled
        elif action == "lev_minus":
            s.leverage = max(1, s.leverage - 1)
        elif action == "lev_plus":
            s.leverage = min(125, s.leverage + 1)
        elif action == "risk_minus":
            s.risk_percent = max(0.25, round(s.risk_percent - 0.25, 2))
        elif action == "risk_plus":
            s.risk_percent = min(25.0, round(s.risk_percent + 0.25, 2))
        elif action == "risk_default":
            s.risk_percent = 1.0
        elif action == "sl_minus":
            s.sl_mode = "FIXED"
            s.sl_roi_percent = max(0.25, round(float(s.sl_roi_percent) - 0.25, 2))
        elif action == "sl_plus":
            s.sl_mode = "FIXED"
            s.sl_roi_percent = min(25.0, round(float(s.sl_roi_percent) + 0.25, 2))
        elif action == "sl_default":
            s.sl_mode = "DYNAMIC"
            s.sl_roi_percent = 2.0
        elif action == "lev_default":
            s.leverage = 10
        elif action == "tp_safe":
            s.objective_mode = "DYNAMIC"; s.tp_roi_percents = [0.0, 0.0, 0.0]
            s.tp_close_percents = [20.0, 50.0, 100.0]; s.sl_mode = "DYNAMIC"; s.sl_roi_percent = 2.0; s.leverage = 4
        elif action == "tp_default":
            s.objective_mode = "DYNAMIC"; s.tp_roi_percents = [0.0, 0.0, 0.0]
            s.tp_close_percents = [20.0, 50.0, 100.0]; s.sl_mode = "DYNAMIC"; s.sl_roi_percent = 2.0; s.leverage = 7
        elif action == "tp_runner":
            s.objective_mode = "DYNAMIC"; s.tp_roi_percents = [0.0, 0.0, 0.0]
            s.tp_close_percents = [20.0, 50.0, 100.0]; s.sl_mode = "DYNAMIC"; s.sl_roi_percent = 2.0; s.leverage = 15
        elif action == "mode_signal":
            s.mode = "SIGNAL_ONLY"; s.autopilot_enabled = False
        elif action == "mode_paper":
            s.mode = "PAPER"; s.autopilot_enabled = False
        elif action == "mode_live_guarded":
            s.mode = "LIVE_GUARDED"; s.autopilot_enabled = False
        elif action == "refresh":
            pass
        self.save(s)
        return s


def format_settings(settings: TraderSettings) -> str:
    ap = "🟢 Encendido" if settings.autopilot_enabled else "🔴 Apagado"
    if settings.uses_dynamic_objectives:
        tp_block = (
            "Modo DEFAULT/DINÁMICO\n"
            "OBJ1/OBJ2/OBJ3: calculados por pivots, FVG, liquidez, BOS y estructura\n"
            f"Cierres acumulados: {settings.tp_close_percents[0]:g}% / {settings.tp_close_percents[1]:g}% / {settings.tp_close_percents[2]:g}%"
        )
    else:
        lines = []
        for i, (price_pct, close) in enumerate(zip(settings.tp_price_percents, settings.tp_close_percents), start=1):
            lines.append(f"TP{i}: {price_pct:g}% precio → {settings.tp_roi_for(price_pct):g}% ROI · cierre acumulado {close:g}%")
        tp_block = "Modo FIJO/MANUAL\n" + "\n".join(lines)
    return (
        "⚙️ <b>PumpXia Settings</b>\n\n"
        f"🤖 Autopilot: <b>{ap}</b>\n"
        f"🧪 Modo: <b>{settings.mode}</b>\n"
        f"🧠 Objetivos: <b>{settings.objective_mode}</b>\n"
        f"⚙️ Apalancamiento: <b>{settings.leverage}x</b>\n"
        f"📊 Riesgo: <b>{settings.risk_percent:g}%</b>\n"
        f"💼 Base estimativa PAPER: <b>{settings.account_balance_usdt:g} USDT</b>\n"
        f"🔐 LIVE: <b>balance real consultado únicamente al confirmar</b>\n"
        f"💵 Estimación PAPER por señal: <b>{settings.position_margin_usdt:.2f} USDT</b>\n"
        f"📌 Notional estimado PAPER: <b>{settings.notional_usdt:.2f} USDT</b>\n"
        f"🎯 Gestión de objetivos:\n<b>{tp_block}</b>\n"
        f"🛑 SL máximo: <b>{settings.sl_price_percent:g}% precio real · {settings.sl_roi():g}% ROI con {settings.leverage}x</b>\n\n"
        "Comandos: /tp default, /tpc 20 50 100, /sl default, /risk 1, /palanca 7."
    )


def settings_keyboard() -> list:
    return [
        [{"text": "Autopilot ON/OFF", "callback_data": "px:autopilot_toggle"}],
        [{"text": "Palanca -", "callback_data": "px:lev_minus"}, {"text": "Palanca +", "callback_data": "px:lev_plus"}, {"text": "Palanca default", "callback_data": "px:lev_default"}],
        [{"text": "Riesgo -", "callback_data": "px:risk_minus"}, {"text": "Riesgo +", "callback_data": "px:risk_plus"}, {"text": "Riesgo default", "callback_data": "px:risk_default"}],
        [{"text": "SL -", "callback_data": "px:sl_minus"}, {"text": "SL +", "callback_data": "px:sl_plus"}, {"text": "SL default", "callback_data": "px:sl_default"}],
        [{"text": "Conservador", "callback_data": "px:tp_safe"}, {"text": "Equilibrado", "callback_data": "px:tp_default"}, {"text": "Agresivo", "callback_data": "px:tp_runner"}],
        [{"text": "SIGNAL", "callback_data": "px:mode_signal"}, {"text": "PAPER", "callback_data": "px:mode_paper"}, {"text": "LIVE guarded", "callback_data": "px:mode_live_guarded"}],
        [{"text": "💰 Balance Bitunix", "callback_data": "px:balance_real"}],
        [{"text": "Actualizar panel", "callback_data": "px:refresh"}],
    ]
