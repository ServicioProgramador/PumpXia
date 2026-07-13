from __future__ import annotations

import csv
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict

from rich.console import Console

from core.models import PumpSignal
from alerts.telegram_alert import TelegramAlert, format_signal
from alerts.trader_settings import TraderSettingsStore


class AlertEngine:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.console = Console()
        self.last_alert_at: Dict[str, datetime] = {}
        alerts_cfg = cfg.get("alerts", {})
        env = cfg.get("env", {})
        self.cooldown = timedelta(minutes=int(alerts_cfg.get("cooldown_minutes_per_symbol", 20)))
        self.console_enabled = bool(alerts_cfg.get("console_enabled", True))
        self.telegram = TelegramAlert(
            token=env.get("TELEGRAM_BOT_TOKEN", ""),
            chat_id=env.get("TELEGRAM_CHAT_ID", ""),
            chat_ids=env.get("TELEGRAM_CHAT_IDS", []),
            enabled=bool(alerts_cfg.get("telegram_enabled", True)),
            subscribers_file=alerts_cfg.get("subscribers_file", "data/telegram_subscribers.json"),
            updates_state_file=alerts_cfg.get("updates_state_file", "data/telegram_updates_state.json"),
        )
        self.log_path = Path(cfg.get("app", {}).get("log_file", "logs/signals.log"))
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self.csv_path = Path(cfg.get("app", {}).get("signals_csv", "data/signals.csv"))
        self.csv_path.parent.mkdir(parents=True, exist_ok=True)
        self.settings_store = TraderSettingsStore(alerts_cfg.get("trader_settings_file", "data/trader_settings.json"))

    def should_alert(self, signal: PumpSignal) -> bool:
        now = datetime.utcnow()
        last = self.last_alert_at.get(signal.symbol)
        if last and now - last < self.cooldown:
            return False
        return True

    def emit(self, signal: PumpSignal) -> None:
        self._write_csv(signal)
        if not self.should_alert(signal):
            return
        self.last_alert_at[signal.symbol] = datetime.utcnow()
        settings = self.settings_store.load()
        text = format_signal(signal, settings)
        if self.console_enabled:
            style = "bold green" if signal.is_actionable else "yellow"
            self.console.rule(f"PumpXia {signal.symbol} | score {signal.short_score}/100", style=style)
            self.console.print(text.replace("<b>", "").replace("</b>", ""), style=style)
        self._write_log(signal, text)
        try:
            self.telegram.send_signal(signal, settings)
        except Exception as exc:  # noqa: BLE001
            self.console.print(f"[red]Telegram error:[/red] {exc}")

    def _write_log(self, signal: PumpSignal, text: str) -> None:
        with self.log_path.open("a", encoding="utf-8") as f:
            f.write("\n" + "=" * 80 + "\n")
            f.write(datetime.utcnow().isoformat() + "Z\n")
            f.write(
                f"symbol={signal.symbol} severity={signal.severity} score={signal.short_score} "
                f"type={signal.signal_type} actionable={signal.is_actionable}\n"
            )
            f.write(text.replace("<b>", "").replace("</b>", "") + "\n")

    def _write_csv(self, signal: PumpSignal) -> None:
        exists = self.csv_path.exists()
        row = {
            "timestamp_utc": datetime.utcnow().isoformat() + "Z",
            "symbol": signal.symbol,
            "severity": signal.severity,
            "signal_type": signal.signal_type,
            "short_score": signal.short_score,
            "last_price": signal.last_price,
            "change_5m": signal.changes.get("5m", 0.0),
            "change_15m": signal.changes.get("15m", 0.0),
            "change_1h": signal.changes.get("1h", 0.0),
            "change_24h": signal.changes.get("24h", 0.0),
            "volume_ratio_5m": signal.volume_ratio_5m,
            "volume_ratio_15m": signal.volume_ratio_15m,
            "pullback_from_high_percent": signal.pullback_from_high_percent,
            "upper_wick_percent": signal.upper_wick_percent,
            "red_candles_after_pump": signal.red_candles_after_pump,
            "spread_percent": signal.depth.spread_percent,
            "depth_usdt": signal.depth.total_depth_usdt,
            "quote_volume_24h": signal.ticker.quote_vol_24h if signal.ticker else 0.0,
            "blocked_reasons": " | ".join(signal.blocked_reasons),
        }
        with self.csv_path.open("a", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=list(row.keys()))
            if not exists:
                writer.writeheader()
            writer.writerow(row)
