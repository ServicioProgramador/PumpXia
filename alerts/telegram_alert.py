from __future__ import annotations

import json
import re
import html
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Iterable, List, Optional

import requests

from core.models import PumpSignal
from alerts.trader_settings import TraderSettings, format_settings, settings_keyboard


@dataclass
class TelegramSubscriber:
    chat_id: str
    chat_type: str = "private"
    username: str = ""
    first_name: str = ""
    last_name: str = ""

    @property
    def label(self) -> str:
        name = " ".join(x for x in [self.first_name, self.last_name] if x).strip()
        if self.username:
            name = f"@{self.username}" if not name else f"{name} (@{self.username})"
        return name or self.chat_id


class TelegramAlert:
    def __init__(
        self,
        token: str,
        chat_id: str = "",
        enabled: bool = True,
        chat_ids: Optional[Iterable[str]] = None,
        subscribers_file: str | Path = "data/telegram_subscribers.json",
        updates_state_file: str | Path = "data/telegram_updates_state.json",
    ):
        self.token = token.strip()
        self.enabled = enabled and bool(self.token)
        self.subscribers_file = Path(subscribers_file)
        self.updates_state_file = Path(updates_state_file)
        self.subscribers_file.parent.mkdir(parents=True, exist_ok=True)
        self.updates_state_file.parent.mkdir(parents=True, exist_ok=True)

        ids: List[str] = []
        if chat_id:
            ids.append(str(chat_id).strip())
        for raw in chat_ids or []:
            if raw:
                ids.append(str(raw).strip())
        self.static_chat_ids = self._unique_ids(ids)

    @staticmethod
    def _unique_ids(ids: Iterable[str]) -> List[str]:
        out: List[str] = []
        seen = set()
        for cid in ids:
            cid = str(cid).strip()
            if cid and cid not in seen:
                out.append(cid)
                seen.add(cid)
        return out

    def _api(self, method: str) -> str:
        return f"https://api.telegram.org/bot{self.token}/{method}"

    @staticmethod
    def _strip_basic_html(text: str) -> str:
        """Telegram safe mode: elimina tags <b>/<code> y deja texto plano.

        Esto evita Bad Request por parse_mode cuando algún motivo trae <, >, &,
        guiones raros, símbolos o texto generado dinámicamente.
        """
        raw = str(text or "")
        raw = re.sub(r"</?(?:b|strong|i|em|u|s|code|pre|a)(?:\s+[^>]*)?>", "", raw, flags=re.IGNORECASE)
        return html.unescape(raw)

    def _post_send_message_plain(self, payload: dict) -> None:
        r = requests.post(self._api("sendMessage"), json=payload, timeout=10)
        if not r.ok:
            # No exponemos el token completo en logs/excepciones.
            try:
                desc = r.json().get("description", r.text)
            except Exception:
                desc = r.text
            raise RuntimeError(f"Telegram sendMessage HTTP {r.status_code}: {desc}")

    def send_text(self, text: str, chat_id: Optional[str] = None, reply_markup: Optional[dict] = None) -> bool:
        if not self.enabled:
            return False
        target = str(chat_id or "").strip()
        if not target:
            targets = self.get_all_chat_ids()
            return self.broadcast_text(text, targets, reply_markup=reply_markup)

        # MODO SEGURO: texto plano, sin parse_mode.
        # Esto arregla los 400 Bad Request por caracteres de Telegram/HTML.
        payload = {
            "chat_id": target,
            "text": self._strip_basic_html(text),
            "disable_web_page_preview": True,
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup
        self._post_send_message_plain(payload)
        return True


    def send_html(self, text: str, chat_id: Optional[str] = None, reply_markup: Optional[dict] = None) -> bool:
        """Envía HTML seguro. Si Telegram rechaza el formato, cae a texto plano."""
        if not self.enabled:
            return False
        target = str(chat_id or "").strip()
        if not target:
            return self.broadcast_html(text, self.get_all_chat_ids(), reply_markup=reply_markup)
        payload = {
            "chat_id": target,
            "text": str(text or ""),
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup
        try:
            self._post_send_message_plain(payload)
            return True
        except Exception:
            return self.send_text(self._strip_basic_html(text), chat_id=target, reply_markup=reply_markup)

    def broadcast_html(self, text: str, chat_ids: Optional[Iterable[str]] = None, reply_markup: Optional[dict] = None) -> bool:
        if not self.enabled:
            return False
        targets = self._unique_ids(chat_ids or self.get_all_chat_ids())
        ok_any = False
        errors = []
        for cid in targets:
            try:
                self.send_html(text, chat_id=cid, reply_markup=reply_markup)
                ok_any = True
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{cid}: {exc}")
        if errors and not ok_any:
            raise RuntimeError("No se pudo enviar a ningún chat: " + " | ".join(errors[:5]))
        return ok_any

    def edit_text(self, chat_id: str, message_id: int, text: str, reply_markup: Optional[dict] = None) -> bool:
        """Edita el mismo mensaje del panel.

        Telegram puede rechazar un edit si el mensaje ya no existe, es muy viejo,
        o si el texto/markup quedó idéntico. En esos casos no conviene tumbar
        el listener completo: devolvemos False y app.py manda un panel nuevo.
        """
        if not self.enabled:
            return False
        payload = {
            "chat_id": str(chat_id),
            "message_id": message_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup
        try:
            r = requests.post(self._api("editMessageText"), json=payload, timeout=10)
            if r.status_code == 400 and "message is not modified" in r.text.lower():
                return True
            r.raise_for_status()
            return True
        except requests.HTTPError as exc:
            print(f"Telegram editMessageText ignorado: {exc}")
            return False
        except requests.RequestException as exc:
            print(f"Telegram editMessageText error de red ignorado: {exc}")
            return False

    def answer_callback(self, callback_query_id: str, text: str = "OK") -> bool:
        """Responde el click del botón sin romper el listener.

        El error 400 suele aparecer si el callback quedó viejo o ya fue
        contestado. La configuración igual puede guardarse y el panel puede
        editarse, así que este método es tolerante.
        """
        if not self.enabled:
            return False
        try:
            r = requests.post(self._api("answerCallbackQuery"), json={"callback_query_id": callback_query_id, "text": text}, timeout=10)
            r.raise_for_status()
            return True
        except requests.HTTPError as exc:
            print(f"Telegram answerCallbackQuery ignorado: {exc}")
            return False
        except requests.RequestException as exc:
            print(f"Telegram answerCallbackQuery error de red ignorado: {exc}")
            return False

    def broadcast_text(self, text: str, chat_ids: Optional[Iterable[str]] = None, reply_markup: Optional[dict] = None) -> bool:
        if not self.enabled:
            return False
        targets = self._unique_ids(chat_ids or self.get_all_chat_ids())
        ok_any = False
        errors = []
        for cid in targets:
            try:
                self.send_text(text, chat_id=cid, reply_markup=reply_markup)
                ok_any = True
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{cid}: {exc}")
        if errors and not ok_any:
            raise RuntimeError("No se pudo enviar a ningún chat: " + " | ".join(errors[:5]))
        return ok_any

    def send_signal(self, signal: PumpSignal, settings: Optional[TraderSettings] = None) -> bool:
        return self.broadcast_text(format_signal(signal, settings))

    def send_settings_panel(self, settings: TraderSettings, chat_ids: Optional[Iterable[str]] = None) -> bool:
        markup = {"inline_keyboard": settings_keyboard()}
        return self.broadcast_text(format_settings(settings), chat_ids=chat_ids, reply_markup=markup)

    def get_all_chat_ids(self) -> List[str]:
        ids = list(self.static_chat_ids)
        ids += [s.chat_id for s in self.load_subscribers()]
        return self._unique_ids(ids)

    def load_subscribers(self) -> List[TelegramSubscriber]:
        if not self.subscribers_file.exists():
            return []
        try:
            data = json.loads(self.subscribers_file.read_text(encoding="utf-8"))
        except Exception:
            return []
        out: List[TelegramSubscriber] = []
        for item in data if isinstance(data, list) else []:
            try:
                out.append(TelegramSubscriber(**item))
            except Exception:
                continue
        return out

    def save_subscribers(self, subscribers: List[TelegramSubscriber]) -> None:
        dedup: dict[str, TelegramSubscriber] = {}
        for sub in subscribers:
            dedup[str(sub.chat_id)] = sub
        data = [asdict(x) for x in dedup.values()]
        self.subscribers_file.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    def _read_offset(self) -> Optional[int]:
        if not self.updates_state_file.exists():
            return None
        try:
            data = json.loads(self.updates_state_file.read_text(encoding="utf-8"))
            value = data.get("offset")
            return int(value) if value is not None else None
        except Exception:
            return None

    def _write_offset(self, offset: int) -> None:
        self.updates_state_file.write_text(json.dumps({"offset": offset}, indent=2), encoding="utf-8")

    def get_updates(self, reset_offset: bool = False, timeout: int = 2, allowed_updates: Optional[list] = None) -> list:
        if not self.enabled:
            raise RuntimeError("Telegram no está habilitado o falta TELEGRAM_BOT_TOKEN")
        allowed_updates = allowed_updates or ["message", "callback_query"]
        params = {"timeout": timeout, "allowed_updates": json.dumps(allowed_updates)}
        offset = None if reset_offset else self._read_offset()
        if offset is not None:
            params["offset"] = offset
        r = requests.get(self._api("getUpdates"), params=params, timeout=timeout + 10)
        r.raise_for_status()
        payload = r.json()
        if not payload.get("ok"):
            raise RuntimeError(str(payload))
        updates = payload.get("result", [])
        max_update_id: Optional[int] = None
        for upd in updates:
            update_id = upd.get("update_id")
            if update_id is not None:
                max_update_id = max(max_update_id or update_id, update_id)
        if max_update_id is not None:
            self._write_offset(max_update_id + 1)
        return updates

    def clear_pending_updates(self) -> int:
        """Descarta updates pendientes y avanza el offset local.

        No borra mensajes del chat. Sólo evita que comandos/callbacks antiguos
        vuelvan a procesarse cuando se inicia el listener.
        """
        if not self.enabled:
            raise RuntimeError("Telegram no está habilitado o falta TELEGRAM_BOT_TOKEN")

        params = {
            "timeout": 0,
            "allowed_updates": json.dumps(["message", "callback_query"]),
        }
        r = requests.get(self._api("getUpdates"), params=params, timeout=10)
        r.raise_for_status()
        payload = r.json()
        if not payload.get("ok"):
            raise RuntimeError(str(payload))

        updates = payload.get("result", []) or []
        if updates:
            max_update_id = max(int(upd.get("update_id", 0)) for upd in updates)
            self._write_offset(max_update_id + 1)
        return len(updates)

    def sync_subscribers(self, reset_offset: bool = False) -> List[TelegramSubscriber]:
        updates = self.get_updates(reset_offset=reset_offset, timeout=2, allowed_updates=["message", "callback_query"])
        subscribers = {s.chat_id: s for s in self.load_subscribers()}
        for upd in updates:
            msg = upd.get("message") or (upd.get("callback_query") or {}).get("message") or {}
            chat = msg.get("chat") or {}
            cid = chat.get("id")
            if cid is None:
                continue
            sub = TelegramSubscriber(
                chat_id=str(cid),
                chat_type=str(chat.get("type", "private")),
                username=str(chat.get("username", "") or ""),
                first_name=str(chat.get("first_name", "") or ""),
                last_name=str(chat.get("last_name", "") or ""),
            )
            subscribers[sub.chat_id] = sub
        self.save_subscribers(list(subscribers.values()))
        return list(subscribers.values())


def format_signal(s: PumpSignal, settings: Optional[TraderSettings] = None) -> str:
    if s.signal_type == "SHORT_SETUP_FUERTE":
        status = "🔴 SHORT SETUP FUERTE"
    elif s.signal_type == "CANDIDATO_SHORT":
        status = "🟠 CANDIDATO SHORT"
    else:
        status = "👀 PUMP EN OBSERVACIÓN"

    qv = s.ticker.quote_vol_24h if s.ticker else 0.0
    lines = [
        "📣 <b>Nueva señal</b>",
        f"📌 <b>{s.symbol}</b> - 🔴 SHORT (SELL)",
        "",
        f"💰 <b>Entry:</b> <code>{s.last_price:g}</code>",
    ]

    if settings:
        targets = settings.targets_for_short(s.last_price)
        for idx, tp in enumerate(targets["tps"], start=1):
            price_pct = settings.tp_price_percents[idx - 1]
            roi = settings.tp_roi_for(price_pct)
            lines.append(f"🎯 <b>TP{idx}:</b> <code>{tp:g}</code> (+{price_pct:g}% precio · +{roi:g}% ROI)")
        lines += [
            "",
            f"⚙️ <b>Apalancamiento:</b> {settings.leverage}x",
            f"📊 <b>Riesgo:</b> {settings.risk_percent:g}% de cuenta",
            f"💵 <b>Margen estimado:</b> {settings.position_margin_usdt:.2f} USDT",
            f"🛑 <b>Stop Loss:</b> <code>{targets['sl']:g}</code> (-{settings.sl_price_percent:g}% precio · -{settings.sl_roi():g}% ROI)",
            f"🤖 <b>Autopilot:</b> {'ON' if settings.autopilot_enabled else 'OFF'} / {settings.mode}",
        ]

    lines += [
        "",
        f"🧠 <b>Tipo:</b> {status}",
        f"📈 <b>Short Score:</b> {s.short_score}/100",
        f"🔥 <b>5m/15m/1h/24h:</b> {s.changes.get('5m', 0):+.2f}% / {s.changes.get('15m', 0):+.2f}% / {s.changes.get('1h', 0):+.2f}% / {s.changes.get('24h', 0):+.2f}%",
        f"🌊 <b>Vol Rel 5m/15m:</b> x{s.volume_ratio_5m:.2f} / x{s.volume_ratio_15m:.2f}",
        f"↘️ <b>Pullback high:</b> {s.pullback_from_high_percent:.2f}%",
        f"🕯️ <b>Mecha sup.:</b> {s.upper_wick_percent:.2f}%",
        f"🔻 <b>Rojas post-high:</b> {s.red_candles_after_pump}",
        f"🧾 <b>Spread:</b> {s.depth.spread_percent:.2f}%",
        f"📚 <b>Depth:</b> {s.depth.total_depth_usdt:,.0f} USDT",
        f"💱 <b>Vol 24h:</b> {qv:,.0f} USDT",
    ]
    if s.reasons:
        lines += ["", "📝 <b>Motivos:</b>"] + [f"- {x}" for x in s.reasons[:8]]
    if s.blocked_reasons:
        lines += ["", "⛔ <b>Bloqueos:</b>"] + [f"- {x}" for x in s.blocked_reasons[:8]]
    lines += [
        "",
        "⚠️ <b>Lectura:</b> señal técnica, no orden garantizada. Confirmar liquidez, SL y máximo reciente.",
    ]
    return "\n".join(lines)
