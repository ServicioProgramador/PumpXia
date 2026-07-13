from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict


@dataclass
class AutotradeState:
    bot_connected: bool = False
    liveguard_enabled: bool = False
    autopilot_enabled: bool = False
    updated_at_utc: str = ""
    updated_by: str = ""


class AutotradeStateStore:
    def __init__(self, path: str | Path = "data/autotrade_state.json"):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def load(self) -> AutotradeState:
        if not self.path.exists():
            state = AutotradeState(updated_at_utc=self._now())
            self.save(state)
            return state
        try:
            raw: Dict[str, Any] = json.loads(self.path.read_text(encoding="utf-8"))
            state = AutotradeState(
                bot_connected=bool(raw.get("bot_connected", False)),
                liveguard_enabled=bool(raw.get("liveguard_enabled", False)),
                autopilot_enabled=bool(raw.get("autopilot_enabled", False)),
                updated_at_utc=str(raw.get("updated_at_utc", "")),
                updated_by=str(raw.get("updated_by", "")),
            )
            return state
        except Exception:
            state = AutotradeState(updated_at_utc=self._now())
            self.save(state)
            return state

    def save(self, state: AutotradeState) -> None:
        if not state.updated_at_utc:
            state.updated_at_utc = self._now()
        self.path.write_text(json.dumps(asdict(state), ensure_ascii=False, indent=2), encoding="utf-8")

    def connect(self, updated_by: str = "telegram") -> AutotradeState:
        s = self.load()
        s.bot_connected = True
        s.updated_by = updated_by
        s.updated_at_utc = self._now()
        self.save(s)
        return s

    def disconnect(self, updated_by: str = "telegram") -> AutotradeState:
        s = self.load()
        s.bot_connected = False
        s.liveguard_enabled = False
        s.autopilot_enabled = False
        s.updated_by = updated_by
        s.updated_at_utc = self._now()
        self.save(s)
        return s

    def set_liveguard(self, enabled: bool, updated_by: str = "telegram") -> AutotradeState:
        s = self.load()
        s.liveguard_enabled = bool(enabled)
        if not s.liveguard_enabled:
            s.autopilot_enabled = False
        s.updated_by = updated_by
        s.updated_at_utc = self._now()
        self.save(s)
        return s

    def set_autopilot(self, enabled: bool, updated_by: str = "telegram") -> AutotradeState:
        s = self.load()
        s.autopilot_enabled = bool(enabled)
        s.updated_by = updated_by
        s.updated_at_utc = self._now()
        self.save(s)
        return s

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat()


def format_autotrade_state(state: AutotradeState) -> str:
    conn = "🟢 conectado" if state.bot_connected else "🔴 desconectado"
    lg = "🟢 ON" if state.liveguard_enabled else "🔴 OFF"
    ap = "🟢 ON" if state.autopilot_enabled else "🔴 OFF"
    return (
        "🤖 PumpXia Autotrade\n\n"
        f"Bitunix Bot: {conn}\n"
        f"LiveGuard: {lg}\n"
        f"Autopilot: {ap}\n"
        f"Actualizado: {state.updated_at_utc or 'N/D'}\n\n"
        "Regla: sólo LONG_CONFIRMED / SHORT_CONFIRMED pueden ejecutarse. WATCH, LATE_ENTRY y REJECTION_RISK quedan bloqueadas."
    )
