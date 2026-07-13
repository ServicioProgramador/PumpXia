from __future__ import annotations

import json
import time
import html as html_lib
from pathlib import Path
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from typing import Any, cast

import pandas as pd
import streamlit as st
import yaml
import streamlit.components.v1 as components

from alerts.trader_settings import TraderSettingsStore
from alerts.telegram_alert import TelegramAlert
from trade.autotrade_state import AutotradeStateStore
from trade.autotrade_engine import AutotradeEngine
try:
    from core.config import load_config as load_full_config
except Exception:  # pragma: no cover
    load_full_config = None

ROOT = Path(__file__).resolve().parent
AUDIT_DIR = ROOT / "data" / "scan_audit"
SUMMARY_FILE = ROOT / "data" / "last_scan_summary.json"
TRADE_EVENTS_FILE = ROOT / "data" / "technical_trades_events.csv"
CONFIG_FILE = ROOT / "config.yaml"
DASHBOARD_REFRESH_FILE = ROOT / "data" / "dashboard_refresh.json"
RANKING_DIR = ROOT / "data" / "ranking_context"
RANKING_LATEST_FILE = RANKING_DIR / "latest.json"
RANKING_ALERTS_FILE = RANKING_DIR / "alerts.json"


def load_yaml_config() -> dict:
    """Carga config.yaml + .env cuando está disponible.

    v5.2: el dashboard necesita TELEGRAM_BOT_TOKEN/CHAT_ID para avisar
    operaciones manuales LIVE iniciadas desde Streamlit.
    """
    if load_full_config is not None:
        try:
            return load_full_config(str(CONFIG_FILE)) or {}
        except Exception:
            pass
    try:
        return yaml.safe_load(CONFIG_FILE.read_text(encoding="utf-8")) or {}
    except Exception:
        return {}




def dashboard_refresh_token() -> str:
    """Devuelve un token que cambia únicamente cuando finaliza un ciclo completo."""
    try:
        if not DASHBOARD_REFRESH_FILE.exists():
            return "missing"
        stat = DASHBOARD_REFRESH_FILE.stat()
        payload = json.loads(DASHBOARD_REFRESH_FILE.read_text(encoding="utf-8"))
        return f"{stat.st_mtime_ns}:{payload.get('cycle_id', '')}"
    except Exception:
        try:
            return str(DASHBOARD_REFRESH_FILE.stat().st_mtime_ns)
        except Exception:
            return "missing"


def install_scan_completion_watcher(enabled: bool, interval_seconds: int = 5, refresh_minutes: int = 0) -> None:
    """Refresca el dashboard por fin de ciclo y, en modo 0, a HH:12 ARG.

    El marcador de app.py sigue siendo la vía rápida. HH:12 funciona como
    respaldo determinista para releer el CSV aunque el evento no sea detectado.
    """
    if not enabled:
        return

    if hasattr(st, "fragment"):
        poll_seconds = 5 if int(refresh_minutes) == 0 else max(5, min(60, int(interval_seconds)))

        @st.fragment(run_every=f"{poll_seconds}s")
        def _watch_dashboard_refresh() -> None:
            # 1) Refresco inmediato cuando app.py marca un ciclo completo.
            current = dashboard_refresh_token()
            previous = st.session_state.get("pumpxia_dashboard_refresh_token")
            if previous is None:
                st.session_state["pumpxia_dashboard_refresh_token"] = current
            elif current != previous and current != "missing":
                st.session_state["pumpxia_dashboard_refresh_token"] = current
                st.rerun()

            now_arg = datetime.now(ZoneInfo("America/Argentina/Buenos_Aires"))

            # 2) Modo 0: refresco fijo una sola vez por hora a HH:12 ARG.
            if int(refresh_minutes) == 0:
                hour_slot = now_arg.strftime("%Y%m%d%H")
                last_slot = st.session_state.get("pumpxia_hh12_refresh_slot")
                if now_arg.minute == 12 and last_slot != hour_slot:
                    st.session_state["pumpxia_hh12_refresh_slot"] = hour_slot
                    st.rerun()
                return

            # 3) Modo N: refresco real cada N minutos.
            period = max(1, int(refresh_minutes)) * 60
            last_ts = float(st.session_state.get("pumpxia_periodic_refresh_ts", now_arg.timestamp()))
            if "pumpxia_periodic_refresh_ts" not in st.session_state:
                st.session_state["pumpxia_periodic_refresh_ts"] = now_arg.timestamp()
                return
            if now_arg.timestamp() - last_ts >= period:
                st.session_state["pumpxia_periodic_refresh_ts"] = now_arg.timestamp()
                st.rerun()

        _watch_dashboard_refresh()
        return

    st.caption("⚠️ Tu versión de Streamlit no admite refresco nativo. Actualizá Streamlit para habilitar HH:12 automático.")

def seconds_until_next_hour() -> int:
    """Cantidad de segundos hasta la próxima hora exacta HH:00 para auto-refresh."""
    now = datetime.now()
    next_hour = now.replace(minute=0, second=0, microsecond=0)
    if next_hour <= now:
        next_hour = next_hour.replace(hour=(next_hour.hour + 1) % 24)
        # Si cruzó medianoche, sumar día manualmente para evitar delta negativo.
        if next_hour.hour == 0 and now.hour == 23:
            from datetime import timedelta
            next_hour = next_hour + timedelta(days=1)
    return max(5, int((next_hour - now).total_seconds()))


def get_manual_profile(cfg: dict, profile: str) -> dict:
    profiles = (cfg.get("autotrade", {}) or {}).get("manual_profiles", {}) or {}
    return profiles.get(profile, {}) or {}


def profile_summary(profile: str, cfg: dict) -> str:
    p = get_manual_profile(cfg, profile)
    lev = p.get("leverage", "cfg")
    risk = p.get("risk_percent", "cfg")
    tp = p.get("tp_price_percents", p.get("tp_roi_percents", []))
    close = p.get("tp_close_percents", [])
    sl = p.get("sl_price_percent", p.get("sl_roi_percent", "cfg"))
    if isinstance(tp, list): tp_txt = "/".join(f"{float(x):g}%" for x in tp)
    else: tp_txt = str(tp)
    if isinstance(close, list): close_txt = "/".join(f"{float(x):g}%" for x in close)
    else: close_txt = str(close)
    return f"{profile.upper()} · {lev}x · riesgo {risk}% · OBJ mercado {tp_txt} · cierre {close_txt} · SL {sl}%"

def current_autotrade_status(cfg: dict) -> tuple[str, str, bool]:
    acfg = cfg.get("autotrade", {}) or {}
    state = AutotradeStateStore(acfg.get("state_file", "data/autotrade_state.json")).load()
    settings = TraderSettingsStore(cfg.get("alerts", {}).get("trader_settings_file", "data/trader_settings.json")).load()
    ok = bool(state.bot_connected and state.liveguard_enabled and str(settings.mode).upper() == "LIVE_GUARDED")
    label = f"Bot {'ON' if state.bot_connected else 'OFF'} · LiveGuard {'ON' if state.liveguard_enabled else 'OFF'} · {settings.mode}"
    color = "#0b5" if ok else "#c1122f"
    return label, color, ok

st.set_page_config(page_title="PumpXia Radar", page_icon="🚀", layout="wide")

CSS = """
<style>
:root {
  --win-bg: #c0c0c0;
  --win-face: #d9d5c8;
  --win-dark: #071423;
  --win-blue: #045ca8;
  --win-blue2: #083a78;
  --win-border-light: #ffffff;
  --win-border-dark: #303030;
  --danger: #c1122f;
  --long: #00b050;
  --warn: #d6a900;
}
html, body, [class*="stApp"] {
  background: #06111f !important;
  color: #f2f2f2 !important;
  font-family: "Courier New", Consolas, monospace !important;
}
.block-container { padding-top: 2.0rem; max-width: 1500px; }
section[data-testid="stSidebar"] { background: #bfbfbf !important; border-right: 2px solid #fff; }
section[data-testid="stSidebar"] * { color: #050505 !important; font-family: "Courier New", Consolas, monospace !important; }
section[data-testid="stSidebar"] input { background:#0b111a !important; color:#ffffff !important; border:2px inset #777 !important; }
section[data-testid="stSidebar"] input::placeholder { color:#ffffff !important; opacity:1 !important; }
section[data-testid="stSidebar"] button { color:#fff !important; background:#111820 !important; }
.stSelectbox div[data-baseweb="select"] > div { background:#111820 !important; color:#fff !important; border-radius:0 !important; }
.stMultiSelect div[data-baseweb="select"] > div { background:#111820 !important; color:#fff !important; border-radius:0 !important; }
section[data-testid="stSidebar"] [data-baseweb="tag"] {
  background:#ff5f6d !important;
  color:#ffffff !important;
  border:1px solid #7a0d18 !important;
}
section[data-testid="stSidebar"] [data-baseweb="tag"] * { color:#ffffff !important; }
section[data-testid="stSidebar"] [data-baseweb="tag"] svg,
section[data-testid="stSidebar"] [data-baseweb="select"] svg,
section[data-testid="stSidebar"] button svg {
  fill:#ffffff !important;
  color:#ffffff !important;
  stroke:#ffffff !important;
}
section[data-testid="stSidebar"] div[data-baseweb="slider"] [role="slider"] {
  width:18px !important;
  height:18px !important;
  border-radius:2px !important;
  background:#ffffff !important;
  border:2px solid #111820 !important;
  box-shadow:0 0 0 2px #ffffff !important;
}
section[data-testid="stSidebar"] div[data-baseweb="slider"] > div > div > div {
  background:#ff5f6d !important;
}
section[data-testid="stSidebar"] div[data-baseweb="slider"] > div > div > div > div {
  background:#ffe0e3 !important;
}
.stButton>button, button[kind="secondary"] {
  background: var(--win-face) !important;
  color: #000 !important;
  border-top: 2px solid #fff !important;
  border-left: 2px solid #fff !important;
  border-bottom: 2px solid #404040 !important;
  border-right: 2px solid #404040 !important;
  border-radius: 0 !important;
  box-shadow: none !important;
}
.win-window {
  border-top: 2px solid var(--win-border-light);
  border-left: 2px solid var(--win-border-light);
  border-right: 2px solid var(--win-border-dark);
  border-bottom: 2px solid var(--win-border-dark);
  background: var(--win-face);
  color: #080808;
  margin: 14px 0;
}
.win-title {
  background: linear-gradient(90deg, var(--win-blue), var(--win-blue2));
  color: white;
  font-weight: 900;
  padding: 8px 12px;
  letter-spacing: .4px;
  display: flex;
  justify-content: space-between;
  align-items: center;
}
.win-controls { display:flex; gap:5px; align-items:center; }
.win-ctl { width:20px; height:18px; background:#d9d5c8; color:#111; border-top:2px solid #fff; border-left:2px solid #fff; border-right:2px solid #404040; border-bottom:2px solid #404040; display:inline-flex; align-items:center; justify-content:center; font-weight:900; font-size:.82rem; }
.win-body { padding: 12px 14px; }
.summary-grid { display: grid; grid-template-columns: repeat(6, 1fr); gap: 10px; }
@media (max-width: 1200px) { .summary-grid { grid-template-columns: repeat(3, 1fr); } }
.summary-grid-7 { display: grid; grid-template-columns: repeat(7, 1fr); gap: 10px; }
.summary-box {
  background: var(--win-face);
  border-top: 2px solid #fff;
  border-left: 2px solid #fff;
  border-right: 2px solid #404040;
  border-bottom: 2px solid #404040;
  padding: 12px 14px;
  color: #000;
  min-height: 82px;
}
.summary-box .label { font-size: .86rem; font-weight: 900; }
.summary-box .value { font-size: 1.48rem; font-weight: 900; margin-top: 7px; }
.small { font-size: .82rem; opacity: .84; }
hr { border-color: #23415c !important; }
[data-testid="stMetric"] {
  background: var(--win-face);
  border-top: 2px solid #fff;
  border-left: 2px solid #fff;
  border-right: 2px solid #404040;
  border-bottom: 2px solid #404040;
  padding: 10px;
}
[data-testid="stMetric"] * { color: #000 !important; font-family: "Courier New", Consolas, monospace !important; }

section[data-testid="stSidebar"] .stTextInput input,
section[data-testid="stSidebar"] .stNumberInput input,
section[data-testid="stSidebar"] textarea {
  background:#0b111a !important;
  color:#ffffff !important;
  caret-color:#ffffff !important;
  -webkit-text-fill-color:#ffffff !important;
}
section[data-testid="stSidebar"] input::placeholder,
section[data-testid="stSidebar"] textarea::placeholder { color:#ffffff !important; opacity:1 !important; }
section[data-testid="stSidebar"] [data-testid="stExpander"] {
  background:#d9d5c8 !important;
  border-top:2px solid #fff !important;
  border-left:2px solid #fff !important;
  border-right:2px solid #404040 !important;
  border-bottom:2px solid #404040 !important;
  margin-bottom:8px !important;
}
.trade-status95 { background:#d9d5c8; color:#000; border-top:2px solid #fff; border-left:2px solid #fff; border-right:2px solid #404040; border-bottom:2px solid #404040; padding:8px; font-weight:900; line-height:1.45; }
.trade-status95 .on { color:#008000; } .trade-status95 .off { color:#b00020; }

section[data-testid="stSidebar"] [data-testid="stCodeBlock"],
section[data-testid="stSidebar"] [data-testid="stCodeBlock"] pre,
section[data-testid="stSidebar"] [data-testid="stCodeBlock"] code,
section[data-testid="stSidebar"] .stCode,
section[data-testid="stSidebar"] .stCode pre,
section[data-testid="stSidebar"] .stCode code {
  background:#111820 !important;
  color:#fff6d5 !important;
  -webkit-text-fill-color:#fff6d5 !important;
}
section[data-testid="stSidebar"] [data-testid="stCodeBlock"] button,
section[data-testid="stSidebar"] [data-testid="stCodeBlock"] button * {
  color:#ffffff !important;
  fill:#ffffff !important;
}


.pumpxia-analyst95{border:1px solid #53606f;background:#0c1724;padding:14px;margin:6px 0 12px;color:#ece8d8;font-family:Arial,sans-serif;font-size:.92rem;line-height:1.42}
.pumpxia-analyst-title{background:#145a96;border:1px solid #8bb5d8;padding:7px 10px;font-weight:800;margin:-8px -8px 12px}
.pumpxia-analyst-grid{display:grid;grid-template-columns:1fr 1fr 1.35fr;gap:8px;margin-bottom:9px}
.pumpxia-analyst-grid>div,.pumpxia-analyst-section,.pumpxia-analyst-scenario,.pumpxia-analyst-alt,.pumpxia-analyst-block{border:1px solid #3a4654;background:#101c2a;padding:9px}
.pumpxia-analyst-section{margin-top:7px}
.pumpxia-analyst-scenario{margin-top:7px;border-left:4px solid #20c879;background:#10261e}
.pumpxia-analyst-alt{margin-top:7px;border-left:4px solid #e2a93b;background:#29230f}
.pumpxia-analyst-block{margin-top:7px;border-left:4px solid #d9534f}
@media (max-width:900px){.pumpxia-analyst-grid{grid-template-columns:1fr}}

</style>
"""
st.markdown(CSS, unsafe_allow_html=True)

CARD_CSS = """
<style>
body { margin:0; background:transparent; font-family:'Courier New', Consolas, monospace; color:#f6f6f6; }
.card95 { background:#121a25; color:#f6f6f6; border-top:2px solid #4a5568; border-left:2px solid #4a5568; border-right:2px solid #020202; border-bottom:2px solid #020202; }
.card-title { background:linear-gradient(90deg,#022b55,#064f95); color:white; font-weight:900; padding:7px 10px; display:flex; justify-content:space-between; gap:12px; align-items:center; }
.card-body { padding:10px 12px; display:grid; grid-template-columns:minmax(0,1fr) 205px; gap:12px; align-items:center; }
.metricline { line-height:1.42; font-size:.86rem; }
.badge95 { display:inline-block; padding:2px 7px; font-size:.78rem; font-weight:900; border:1px solid #222; color:#000; background:#ffe57a; }
.badge-red { background:#ff4d62; color:#fff; }
.badge-green { background:#36d67a; color:#001b09; }
.badge-yellow { background:#ffd85c; color:#1f1600; }
.badge-blue { background:#8ec8ff; color:#001a33; }
.action-box { border:2px solid; height:46px; display:flex; align-items:center; justify-content:center; font-size:1.30rem; font-weight:900; letter-spacing:2px; background:#070707; }
.action-short { color:#ff1744; border-color:#ff1744; }
.action-long { color:#00e676; border-color:#00e676; }
.action-watch { color:#ffe45c; border-color:#ffe45c; font-size:1.05rem; }
.action-confirmed-long { color:#00e676; border-color:#00e676; background:#03140a; font-size:1.05rem; }
.action-confirmed-short { color:#ff1744; border-color:#ff1744; background:#170307; font-size:1.05rem; }
.action-late { color:#ffb300; border-color:#ffb300; background:#160f02; font-size:.95rem; }
.action-reject { color:#ff6d00; border-color:#ff6d00; background:#160801; font-size:.88rem; }
.action-status-watch { color:#ffe45c; border-color:#ffe45c; background:#181402; font-size:.95rem; }
.status-sub { font-size:.62rem; text-align:center; opacity:.88; color:#cfd8e6; margin-top:4px; }
.direction-reason { font-size:.68rem; opacity:.95; margin-top:6px; text-align:left; color:#cfd8e6; line-height:1.18; max-height:58px; overflow:hidden; border:1px dotted #38516f; padding:4px; background:#07101b; }
.reason { margin-top:6px; color:#cfd8e6; font-size:.78rem; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
.copy-head { display:inline-flex; gap:5px; align-items:center; margin-left:10px; vertical-align:middle; }
.copy-input-head { background:#050a10; color:#fff; border:1px solid #8aa3c1; padding:3px 5px; font-family:'Courier New', monospace; width:118px; font-size:.76rem; }
.copy-btn-head { background:#d9d5c8; color:#000; border-top:2px solid #fff; border-left:2px solid #fff; border-right:2px solid #404040; border-bottom:2px solid #404040; font-family:'Courier New', monospace; font-weight:900; padding:2px 7px; cursor:pointer; font-size:.72rem; }
.copy-btn-head:active { border-top:2px solid #404040; border-left:2px solid #404040; border-right:2px solid #fff; border-bottom:2px solid #fff; }
.techline { margin-top:5px; color:#c9d8ef; font-size:.76rem; line-height:1.28; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
.small { font-size:.82rem; opacity:.84; }
</style>
"""


def latest_csv() -> Path | None:
    files = sorted(AUDIT_DIR.glob("*_scan.csv"), key=lambda p: p.stat().st_mtime, reverse=True)
    return files[0] if files else None


def load_audit(path: Path) -> pd.DataFrame:
    df = pd.read_csv(
    path,
    low_memory=False,
    dtype=str,
)
    numeric_cols = [
        "last_price", "change_5m", "change_15m", "change_1h", "change_24h",
        "quote_volume_24h", "volume_ratio_5m", "volume_ratio_15m", "spread_percent",
        "depth_usdt", "short_score", "activity_score", "market_cap", "index", "total",
        "rsi_14", "macd", "macd_signal", "macd_hist", "ema_9", "ema_21", "ema_200", "vwap",
        "price_vs_vwap_pct", "price_vs_ema9_pct", "upper_wick_pct", "lower_wick_pct",
        "pullback_from_high_pct", "pump_score", "exhaustion_score", "structure_score",
        "long_votes", "short_votes", "confidence", "pump_peak_pct",
    ]
    for col in numeric_cols:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")
    if "symbol" in df.columns:
        df["symbol"] = df["symbol"].astype(str).str.upper()
        df["base"] = df["symbol"].str.replace("USDT", "", regex=False)
    else:
        df["symbol"] = "UNKNOWN"
        df["base"] = "UNKNOWN"
    return df




def load_trade_events() -> pd.DataFrame:
    if not TRADE_EVENTS_FILE.exists():
        return pd.DataFrame()
    try:
        df = pd.read_csv(TRADE_EVENTS_FILE)
        if "timestamp_utc" in df.columns:
            dt = pd.to_datetime(df["timestamp_utc"].astype(str).str.replace("Z", "", regex=False), errors="coerce")
            df["date_arg"] = (dt - pd.Timedelta(hours=3)).dt.strftime("%Y-%m-%d")
        return df
    except Exception:
        return pd.DataFrame()


def trade_stats_for_today() -> dict:
    ev = load_trade_events()
    today_arg = (datetime.utcnow() - pd.Timedelta(hours=3)).strftime("%Y-%m-%d")
    out = {"day": today_arg, "alerts": 0, "tp": 0, "sl": 0, "ambiguous": 0, "no_hit": 0, "open": 0}
    if ev.empty:
        return out
    if "date_arg" in ev.columns:
        ev = ev[ev["date_arg"] == today_arg].copy()
    if ev.empty:
        return out
    event_col = ev.get("event", pd.Series(dtype=str)).fillna("").astype(str)
    out["alerts"] = int((event_col == "ALERT_SENT").sum())
    out["tp"] = int(event_col.str.contains("DAILY_CLOSED_TP|^TP[123]$|TP[123]_TOUCH", regex=True).sum())
    out["sl"] = int(event_col.str.contains("DAILY_CLOSED_SL|^SL$|SL_TOUCH", regex=True).sum())
    out["ambiguous"] = int(event_col.str.contains("AMBIGUOUS", regex=False).sum())
    out["no_hit"] = int(event_col.str.contains("EXPIRED_NO_HIT", regex=False).sum())
    # abiertos = alertas menos cierres diarios conocidos; aproximación visual
    closed_daily = int(event_col.str.contains("^DAILY_", regex=True).sum())
    out["open"] = max(0, out["alerts"] - closed_daily)
    return out


def _event_dt_arg(df: pd.DataFrame) -> pd.DataFrame:
    if df.empty:
        return df
    out = df.copy()
    if "timestamp_utc" in out.columns:
        dt = pd.to_datetime(out["timestamp_utc"].astype(str).str.replace("Z", "", regex=False), errors="coerce")
        out["datetime_arg"] = dt - pd.Timedelta(hours=3)
        out["date_arg"] = out["datetime_arg"].dt.strftime("%Y-%m-%d")
        out["hour_arg"] = out["datetime_arg"].dt.hour
    return out


def build_trade_outcomes(events: pd.DataFrame) -> pd.DataFrame:
    """Resume data/technical_trades_events.csv en una fila por señal/trade_id."""
    if events.empty or "trade_id" not in events.columns:
        return pd.DataFrame()
    ev = _event_dt_arg(events)
    for col in ["price", "entry", "tp1", "tp2", "tp3", "sl", "confidence"]:
        if col in ev.columns:
            ev[col] = pd.to_numeric(ev[col], errors="coerce")
    rows = []
    for trade_id, g in ev.groupby("trade_id", dropna=False):
        g = g.sort_values("datetime_arg" if "datetime_arg" in g.columns else "timestamp_utc")
        alert = g[g["event"].astype(str).eq("ALERT_SENT")]
        first = alert.iloc[0] if not alert.empty else g.iloc[0]
        events_list = g["event"].fillna("").astype(str).tolist()
        # Sólo cuentan como TP de precio los eventos exactos de toque/cierre.
        # STRUCT_TP1/STRUCT_TP2 son señales estructurales separadas y no deben
        # inflar TP1/TP2 ni marcar la operación como ganada.
        tp1_events = {"TP1", "TP1_TOUCH", "DAILY_CLOSED_TP1", "CLOSED_TP1"}
        tp2_events = {"TP2", "TP2_TOUCH", "DAILY_CLOSED_TP2", "CLOSED_TP2"}
        tp3_events = {"TP3", "TP3_TOUCH", "DAILY_CLOSED_TP3", "CLOSED_TP3"}
        tp1 = any(e in tp1_events for e in events_list)
        tp2 = any(e in tp2_events for e in events_list)
        tp3 = any(e in tp3_events for e in events_list)
        sl = any(e in {"SL", "SL_TOUCH"} or "CLOSED_SL" in e for e in events_list)
        struct_tp1 = any("STRUCT_STAGE1" in e or "STRUCT_TP1" in e for e in events_list)
        struct_tp2 = any("STRUCT_STAGE2" in e or "STRUCT_TP2" in e for e in events_list)
        struct_invalid = any("STRUCT_INVALID" in e for e in events_list)
        be_armed = any(e == "BREAK_EVEN_ARMED" for e in events_list)
        be_hit = any(e == "BREAK_EVEN_TOUCH" for e in events_list)
        trail_hit = any(e == "STRUCT_TRAIL_TOUCH" for e in events_list)
        ambiguous = any("AMBIGUOUS" in e for e in events_list)
        no_hit = any("EXPIRED_NO_HIT" in e for e in events_list)
        daily = [e for e in events_list if e.startswith("DAILY_")]
        if daily:
            final = daily[-1].replace("DAILY_", "")
        elif be_hit:
            final = "BREAK_EVEN_TOUCH"
        elif trail_hit:
            final = "STRUCT_TRAIL_TOUCH"
        elif struct_invalid:
            final = "STRUCT_INVALIDATION"
        elif ambiguous:
            final = "AMBIGUOUS"
        elif tp3:
            final = "TP3_TOUCH"
        elif tp2:
            final = "TP2_TOUCH"
        elif tp1:
            final = "TP1_TOUCH"
        elif sl:
            final = "SL_TOUCH"
        elif no_hit:
            final = "EXPIRED_NO_HIT"
        else:
            final = "OPEN"
        # Para SHORT/LONG, ROI aproximado por niveles tocados según settings de señal.
        best_tp = 3 if tp3 else 2 if tp2 else 1 if tp1 else 0
        rows.append({
            "trade_id": trade_id,
            "symbol": str(first.get("symbol", "")),
            "direction": str(first.get("direction", "")),
            "alert_time_arg": first.get("datetime_arg", pd.NaT),
            "date_arg": first.get("date_arg", ""),
            "hour_arg": first.get("hour_arg", None),
            "entry": first.get("entry", None),
            "tp1": first.get("tp1", None),
            "tp2": first.get("tp2", None),
            "tp3": first.get("tp3", None),
            "sl": first.get("sl", None),
            "confidence": first.get("confidence", None),
            "tp1_hit": tp1,
            "tp2_hit": tp2,
            "tp3_hit": tp3,
            "sl_hit": sl,
            "struct_tp1": struct_tp1,
            "struct_tp2": struct_tp2,
            "struct_invalid": struct_invalid,
            "be_armed": be_armed,
            "be_hit": be_hit,
            "trail_hit": trail_hit,
            "ambiguous": ambiguous,
            "no_hit": no_hit,
            "best_tp": best_tp,
            "final_result": final,
            "events_count": len(g),
            "events": ", ".join(events_list),
        })
    out = pd.DataFrame(rows)
    if not out.empty:
        out["alert_time_arg"] = pd.to_datetime(out["alert_time_arg"], errors="coerce")
        out["confidence"] = pd.to_numeric(out["confidence"], errors="coerce")
    return out


def render_trade_stats_page() -> None:
    st.markdown("<h2>📊 Balance visual TP/SL · PumpXia</h2>", unsafe_allow_html=True)
    st.caption("Una fila = una señal enviada. Sirve para ver rápido qué cripto dio TP, cuál tocó SL y qué lado fue BUY/LONG o SELL/SHORT.")

    events = load_trade_events()
    if events.empty:
        st.warning("Todavía no existe data/technical_trades_events.csv o está vacío. Cuando PumpXia envíe señales y haga tracking TP/SL, este panel se llena solo.")
        return

    outcomes = build_trade_outcomes(events)
    if outcomes.empty:
        st.warning("Hay eventos en el CSV, pero todavía no hay trade_id suficiente para armar el balance por señal.")
        st.dataframe(events, use_container_width=True, height=320)
        return

    def _won(row) -> str:
        tp_any = bool(row.get("tp1_hit")) or bool(row.get("tp2_hit")) or bool(row.get("tp3_hit"))
        sl = bool(row.get("sl_hit"))
        final = str(row.get("final_result", "")).upper()
        if "AMBIG" in final or (tp_any and sl):
            return "⚠️ AMBIGUA"
        # BE y TRAIL son salidas protegidas, no victorias TP limpias.
        if bool(row.get("be_hit")) or "BREAK_EVEN" in final:
            return "🟦 BE PROTEGIDO"
        if bool(row.get("trail_hit")) or "TRAIL" in final:
            return "🟪 TRAIL PROTEGIDO"
        if tp_any and not sl:
            return "✅ SI"
        if sl and not tp_any:
            return "❌ NO"
        if "EXPIRED" in final or bool(row.get("no_hit")):
            return "➖ SIN TOQUE"
        return "⏳ ABIERTA"

    def _side(row) -> str:
        d = str(row.get("direction", "")).upper()
        if d == "LONG":
            return "🟢 BUY / LONG"
        if d == "SHORT":
            return "🔴 SELL / SHORT"
        return d or "N/D"

    def _series_or_default(
        dataframe: pd.DataFrame,
        column: str,
        default: object = "",
    ) -> pd.Series:
        """Devuelve siempre una Series alineada al DataFrame."""
        if column in dataframe.columns:
            return dataframe[column]
        return pd.Series(
            [default] * len(dataframe),
            index=dataframe.index,
            dtype="object",
        )

    def _flag_value(value: object) -> bool:
        """Interpreta flags sin convertir NaN/None en verdadero."""
        if value is None:
            return False
        try:
            missing = pd.isna(cast(Any, value))
            if isinstance(missing, bool) and missing:
                return False
        except (TypeError, ValueError):
            pass
        if isinstance(value, str):
            return value.strip().lower() in {
                "1", "true", "yes", "si", "sí", "on", "t",
            }
        return bool(value)

    view = outcomes.copy()
    view["Ganado"] = view.apply(_won, axis=1)
    view["BUY/SELL"] = view.apply(_side, axis=1)

    symbol_series = _series_or_default(view, "symbol", "")
    view["Nombre Cripto"] = (
        symbol_series.astype(str)
        .str.upper()
        .str.replace(".P", "", regex=False)
        + ".P"
    )

    view["Order Entry"] = pd.to_numeric(
        _series_or_default(view, "entry", float("nan")), errors="coerce"
    )
    view["TP1"] = pd.to_numeric(
        _series_or_default(view, "tp1", float("nan")), errors="coerce"
    )
    view["TP2"] = pd.to_numeric(
        _series_or_default(view, "tp2", float("nan")), errors="coerce"
    )
    view["TP3"] = pd.to_numeric(
        _series_or_default(view, "tp3", float("nan")), errors="coerce"
    )
    view["SL"] = pd.to_numeric(
        _series_or_default(view, "sl", float("nan")), errors="coerce"
    )
    view["Confianza"] = pd.to_numeric(
        _series_or_default(view, "confidence", float("nan")), errors="coerce"
    )

    alert_times = pd.to_datetime(
        _series_or_default(view, "alert_time_arg", pd.NaT), errors="coerce"
    )
    view["Fecha/Hora ARG"] = alert_times.dt.strftime("%Y-%m-%d %H:%M")
    view["Resultado"] = _series_or_default(view, "final_result", "")

    view["BE"] = view.apply(
        lambda row: (
            "🟦 TOCADO"
            if _flag_value(row.get("be_hit"))
            else "🔐 ACTIVO"
            if _flag_value(row.get("be_armed"))
            else ""
        ),
        axis=1,
    )
    view["Estructura"] = view.apply(
        lambda row: (
            "🟦 BE TOCADO"
            if _flag_value(row.get("be_hit"))
            else "🟪 TRAIL TOCADO"
            if _flag_value(row.get("trail_hit"))
            else "⚠️ INVALID"
            if _flag_value(row.get("struct_invalid"))
            else "🧠 ETAPA 2"
            if _flag_value(row.get("struct_tp2"))
            else "🧠 ETAPA 1"
            if _flag_value(row.get("struct_tp1"))
            else ""
        ),
        axis=1,
    )

    with st.expander("Filtros del balance", expanded=True):
        c1, c2, c3, c4 = st.columns(4)
        dates = sorted([d for d in view["date_arg"].dropna().astype(str).unique() if d]) if "date_arg" in view.columns else []
        selected_dates = c1.multiselect("Días ARG", dates, default=dates[-3:] if len(dates) > 3 else dates)
        selected_side = c2.multiselect("BUY/SELL", ["🟢 BUY / LONG", "🔴 SELL / SHORT"], default=["🟢 BUY / LONG", "🔴 SELL / SHORT"])
        selected_win = c3.multiselect("Ganado", sorted(view["Ganado"].dropna().unique().tolist()), default=sorted(view["Ganado"].dropna().unique().tolist()))
        symbol_search = c4.text_input("Buscar cripto", "", placeholder="BTC, SOL, PEPE...")

    if selected_dates and "date_arg" in view.columns:
        view = view[view["date_arg"].astype(str).isin(selected_dates)]
    if selected_side:
        view = view[view["BUY/SELL"].isin(selected_side)]
    if selected_win:
        view = view[view["Ganado"].isin(selected_win)]
    if symbol_search:
        view = view[view["Nombre Cripto"].str.contains(symbol_search.upper(), case=False, na=False)]

    total = len(view)
    won = int((view["Ganado"] == "✅ SI").sum()) if total else 0
    lost = int((view["Ganado"] == "❌ NO").sum()) if total else 0
    amb = int((view["Ganado"] == "⚠️ AMBIGUA").sum()) if total else 0
    open_n = int((view["Ganado"] == "⏳ ABIERTA").sum()) if total else 0
    no_touch = int((view["Ganado"] == "➖ SIN TOQUE").sum()) if total else 0
    be_closed_n = int((view["Ganado"] == "🟦 BE PROTEGIDO").sum()) if total else 0
    trail_closed_n = int((view["Ganado"] == "🟪 TRAIL PROTEGIDO").sum()) if total else 0
    tp1_n = int(view["tp1_hit"].sum()) if total and "tp1_hit" in view.columns else 0
    tp2_n = int(view["tp2_hit"].sum()) if total and "tp2_hit" in view.columns else 0
    tp3_n = int(view["tp3_hit"].sum()) if total and "tp3_hit" in view.columns else 0
    sl_n = int(view["sl_hit"].sum()) if total and "sl_hit" in view.columns else 0
    winrate = (won / total * 100) if total else 0

    st.markdown(f"""
<div class="summary-grid-7">
  <div class="summary-box"><div class="label">Señales</div><div class="value">{total}</div></div>
  <div class="summary-box"><div class="label">Ganadas</div><div class="value">{won}</div><div class="small">{winrate:.1f}% limpias</div></div>
  <div class="summary-box"><div class="label">Perdidas</div><div class="value">{lost}</div></div>
  <div class="summary-box"><div class="label">TP1 / TP2 / TP3</div><div class="value">{tp1_n}/{tp2_n}/{tp3_n}</div></div>
  <div class="summary-box"><div class="label">SL tocado</div><div class="value">{sl_n}</div></div>
  <div class="summary-box"><div class="label">BE / Trail protegidos</div><div class="value">{be_closed_n}/{trail_closed_n}</div></div>
  <div class="summary-box"><div class="label">Abiertas / Sin toque / Amb.</div><div class="value">{open_n}/{no_touch}/{amb}</div></div>
</div>
""", unsafe_allow_html=True)

    struct_tp1_n = int(view["struct_tp1"].sum()) if total and "struct_tp1" in view.columns else 0
    struct_tp2_n = int(view["struct_tp2"].sum()) if total and "struct_tp2" in view.columns else 0
    struct_inv_n = int(view["struct_invalid"].sum()) if total and "struct_invalid" in view.columns else 0
    be_armed_n = int(view["be_armed"].sum()) if total and "be_armed" in view.columns else 0
    be_hit_n = int(view["be_hit"].sum()) if total and "be_hit" in view.columns else 0
    trail_hit_n = int(view["trail_hit"].sum()) if total and "trail_hit" in view.columns else 0
    be_rate = (be_hit_n / be_armed_n * 100.0) if be_armed_n else 0.0
    if struct_tp1_n or struct_tp2_n or struct_inv_n or be_armed_n or be_hit_n or trail_hit_n:
        st.markdown(f"""
<div class="summary-grid">
  <div class="summary-box"><div class="label">🧠 ETAPA 1 · impulso</div><div class="value">{struct_tp1_n}</div></div>
  <div class="summary-box"><div class="label">🧠 ETAPA 2 · continuación</div><div class="value">{struct_tp2_n}</div></div>
  <div class="summary-box"><div class="label">🔐 BE activado</div><div class="value">{be_armed_n}</div></div>
  <div class="summary-box"><div class="label">🟦 BE tocado</div><div class="value">{be_hit_n}</div><div class="small">{be_rate:.1f}% de los BE</div></div>
  <div class="summary-box"><div class="label">🟪 Trail tocado</div><div class="value">{trail_hit_n}</div></div>
  <div class="summary-box"><div class="label">⚠️ Invalidación · cerrar resto</div><div class="value">{struct_inv_n}</div></div>
</div>
""", unsafe_allow_html=True)

    st.markdown("### Tabla visual de señales")
    table_cols = [
        "Fecha/Hora ARG", "Nombre Cripto", "Order Entry", "TP1", "TP2", "TP3", "SL",
        "Ganado", "BUY/SELL", "Confianza", "Resultado", "Estructura", "BE"
    ]
    show = view.sort_values("alert_time_arg", ascending=False)[table_cols].copy() if "alert_time_arg" in view.columns else view[table_cols].copy()

    def _fmt_price(v):
        try:
            if pd.isna(v):
                return ""
            v = float(v)
            if abs(v) >= 1:
                return f"{v:.6g}"
            return f"{v:.10f}".rstrip("0").rstrip(".")
        except Exception:
            return str(v)

    def _fmt_confidence(value: object) -> str:
        try:
            missing = pd.isna(cast(Any, value))
            if isinstance(missing, bool) and missing:
                return ""
            return f"{float(cast(Any, value)):.0f}%"
        except (TypeError, ValueError):
            return ""

    styled = show.style.format({
        "Order Entry": _fmt_price,
        "TP1": _fmt_price,
        "TP2": _fmt_price,
        "TP3": _fmt_price,
        "SL": _fmt_price,
        "Confianza": _fmt_confidence,
    })
    st.dataframe(styled, use_container_width=True, height=520, hide_index=True)

    st.markdown("### Resumen por cripto")
    if not view.empty:
        bysym = view.groupby("Nombre Cripto").agg(
            señales=("trade_id", "count"),
            ganadas=("Ganado", lambda s: int((s == "✅ SI").sum())),
            perdidas=("Ganado", lambda s: int((s == "❌ NO").sum())),
            ambiguas=("Ganado", lambda s: int((s == "⚠️ AMBIGUA").sum())),
            abiertas=("Ganado", lambda s: int((s == "⏳ ABIERTA").sum())),
            tp1=("tp1_hit", "sum"),
            tp2=("tp2_hit", "sum"),
            tp3=("tp3_hit", "sum"),
            sl=("sl_hit", "sum"),
        ).reset_index()
        bysym["winrate_%"] = (bysym["ganadas"] / bysym["señales"] * 100).round(1)
        st.dataframe(bysym.sort_values(["señales", "winrate_%"], ascending=[False, False]), use_container_width=True, height=330, hide_index=True)

    with st.expander("Detalle técnico / eventos crudos", expanded=False):
        detail_cols = [c for c in ["alert_time_arg", "trade_id", "symbol", "direction", "confidence", "tp1_hit", "tp2_hit", "tp3_hit", "sl_hit", "ambiguous", "no_hit", "final_result", "events"] if c in view.columns]
        st.dataframe(view.sort_values("alert_time_arg", ascending=False)[detail_cols], use_container_width=True, height=360)
        st.markdown("#### technical_trades_events.csv")
        st.dataframe(_event_dt_arg(events).sort_values("datetime_arg", ascending=False), use_container_width=True, height=300)

def select_latest_cycle(df: pd.DataFrame) -> pd.DataFrame:
    """Usa sólo el último cycle_id si existe. Evita mezclar corridas viejas del mismo CSV diario."""
    if "cycle_id" in df.columns and df["cycle_id"].notna().any():
        latest = str(df["cycle_id"].dropna().astype(str).iloc[-1])
        return df[df["cycle_id"].astype(str) == latest].copy()
    return df.copy()


def render_pump_peak_stats_page(audit_df: pd.DataFrame) -> None:
    st.markdown("<h2>⏰ Estadísticas PumpPeak · Horarios y sesiones</h2>", unsafe_allow_html=True)
    st.caption("Una fila = un pico detectado por PumpXia. Sirve para estudiar en qué horario ARG y sesión aparecen más pumps, y qué criptos los hicieron.")

    if audit_df.empty or "pump_peak_pct" not in audit_df.columns:
        st.warning("No hay columnas PumpPeak en el CSV actual. Corré un nuevo ciclo con app.py para generar datos.")
        return

    dfp = audit_df.copy()
    dfp["pump_peak_pct"] = pd.to_numeric(
        dfp["pump_peak_pct"], errors="coerce"
    ).fillna(0)

    if "symbol" not in dfp.columns:
        dfp["symbol"] = pd.Series(
            ["UNKNOWN"] * len(dfp), index=dfp.index, dtype="object"
        )
    dfp["symbol"] = dfp["symbol"].astype(str).str.upper()
    dfp["tv_symbol"] = dfp["symbol"].str.replace(".P", "", regex=False) + ".P"

    if "pump_peak_window" in dfp.columns:
        dfp["pump_peak_window"] = dfp["pump_peak_window"].fillna("N/D").astype(str)
    else:
        dfp["pump_peak_window"] = pd.Series(
            ["N/D"] * len(dfp), index=dfp.index, dtype="object"
        )

    if "pump_peak_session" in dfp.columns:
        dfp["pump_peak_session"] = dfp["pump_peak_session"].fillna("N/D").astype(str)
    else:
        dfp["pump_peak_session"] = pd.Series(
            ["N/D"] * len(dfp), index=dfp.index, dtype="object"
        )

    if "pump_peak_time_utc" in dfp.columns:
        dt = pd.to_datetime(dfp["pump_peak_time_utc"].astype(str).str.replace("Z", "", regex=False), errors="coerce")
        dfp["pump_peak_dt_arg"] = dt - pd.Timedelta(hours=3)
        dfp["pump_peak_date_arg"] = dfp["pump_peak_dt_arg"].dt.strftime("%Y-%m-%d")
        dfp["pump_peak_hour_arg"] = dfp["pump_peak_dt_arg"].dt.hour
        dfp["pump_peak_time_arg_view"] = dfp["pump_peak_dt_arg"].dt.strftime("%H:%M")
    else:
        if "pump_peak_time_arg" in dfp.columns:
            raw = dfp["pump_peak_time_arg"].fillna("N/D").astype(str)
        else:
            raw = pd.Series(["N/D"] * len(dfp), index=dfp.index, dtype="object")
        dfp["pump_peak_time_arg_view"] = raw
        dfp["pump_peak_hour_arg"] = pd.to_numeric(raw.str.extract(r"(\d{1,2})")[0], errors="coerce")
        dfp["pump_peak_date_arg"] = "N/D"

    dedupe_cols = [c for c in ["symbol", "pump_peak_time_arg_view", "pump_peak_window", "pump_peak_session"] if c in dfp.columns]
    if dedupe_cols:
        dfp = dfp.sort_values("pump_peak_pct", ascending=False).drop_duplicates(subset=dedupe_cols, keep="first")

    with st.expander("Filtros PumpPeak", expanded=True):
        c1, c2, c3, c4 = st.columns(4)
        min_peak = c1.number_input("PumpPeak mínimo %", min_value=0.0, value=2.0, step=0.5)
        sessions = sorted(dfp["pump_peak_session"].dropna().astype(str).unique().tolist())
        selected_sessions = c2.multiselect("Sesión", sessions, default=sessions)
        windows = sorted(dfp["pump_peak_window"].dropna().astype(str).unique().tolist())
        selected_windows = c3.multiselect("Ventana", windows, default=windows)
        sym_search = c4.text_input("Buscar cripto", "", placeholder="BTC, SOL, TURBO...")
        c5, c6, c7, c8 = st.columns(4)
        min_vol_ratio = c5.number_input("Ratio vol mínimo", min_value=0.0, value=0.0, step=0.5)
        min_vol24 = c6.number_input("Volumen 24h mínimo", min_value=0, value=0, step=10000)
        top_count = c7.slider("Top picos", 5, 100, 25, 5)
        only_last_cycle = c8.checkbox("Sólo último ciclo", value=False, help="Desactivado usa todos los picos únicos del CSV actual; activado usa sólo el último ciclo.")

    if only_last_cycle:
        dfp = select_latest_cycle(dfp)
    dfp = dfp[dfp["pump_peak_pct"] >= float(min_peak)].copy()
    if selected_sessions:
        dfp = dfp[dfp["pump_peak_session"].isin(selected_sessions)]
    if selected_windows:
        dfp = dfp[dfp["pump_peak_window"].isin(selected_windows)]
    if sym_search:
        s = sym_search.upper().replace(".P", "").strip()
        dfp = dfp[dfp["symbol"].str.contains(s, case=False, na=False)]
    if "volume_ratio_5m" in dfp.columns:
        dfp["volume_ratio_5m"] = pd.to_numeric(dfp["volume_ratio_5m"], errors="coerce").fillna(0)
        dfp = dfp[dfp["volume_ratio_5m"] >= float(min_vol_ratio)]
    if "quote_volume_24h" in dfp.columns:
        dfp["quote_volume_24h"] = pd.to_numeric(dfp["quote_volume_24h"], errors="coerce").fillna(0)
        dfp = dfp[dfp["quote_volume_24h"] >= float(min_vol24)]

    if dfp.empty:
        st.warning("Sin PumpPeaks con esos filtros.")
        return

    total = len(dfp)
    max_peak = float(dfp["pump_peak_pct"].max())
    avg_peak = float(dfp["pump_peak_pct"].mean())
    top_session = dfp["pump_peak_session"].value_counts().index[0] if "pump_peak_session" in dfp.columns and not dfp.empty else "N/D"
    top_hour = int(dfp["pump_peak_hour_arg"].dropna().astype(int).value_counts().index[0]) if dfp["pump_peak_hour_arg"].notna().any() else -1

    st.markdown(f"""
<div class="summary-grid">
  <div class="summary-box"><div class="label">Picos detectados</div><div class="value">{total}</div></div>
  <div class="summary-box"><div class="label">PumpPeak máximo</div><div class="value">{max_peak:.2f}%</div></div>
  <div class="summary-box"><div class="label">Promedio</div><div class="value">{avg_peak:.2f}%</div></div>
  <div class="summary-box"><div class="label">Sesión dominante</div><div class="value" style="font-size:1rem;">{html_lib.escape(str(top_session))}</div></div>
  <div class="summary-box"><div class="label">Hora dominante ARG</div><div class="value">{top_hour:02d}:00</div></div>
  <div class="summary-box"><div class="label">Lectura</div><div class="value" style="font-size:.9rem;">Sesgo horario de pumps</div></div>
</div>
""", unsafe_allow_html=True)

    st.markdown("### Picos por hora ARG")
    hourly = dfp.dropna(subset=["pump_peak_hour_arg"]).copy()
    hourly["Hora ARG"] = hourly["pump_peak_hour_arg"].astype(int).map(lambda h: f"{h:02d}:00")
    hour_count = hourly.groupby("Hora ARG").agg(
        Picos=("symbol", "count"),
        PumpPeak_promedio=("pump_peak_pct", "mean"),
        PumpPeak_max=("pump_peak_pct", "max"),
    ).reset_index()
    st.bar_chart(hour_count.set_index("Hora ARG")[["Picos"]], use_container_width=True)
    st.dataframe(hour_count, use_container_width=True, height=260, hide_index=True)

    st.markdown("### Picos por sesión")
    sess = dfp.groupby("pump_peak_session").agg(
        Picos=("symbol", "count"),
        PumpPeak_promedio=("pump_peak_pct", "mean"),
        PumpPeak_max=("pump_peak_pct", "max"),
        Criptos=("symbol", lambda x: ", ".join(sorted(set([str(v).replace("USDT", "") for v in x]))[:12])),
    ).reset_index().sort_values("Picos", ascending=False)
    st.bar_chart(sess.set_index("pump_peak_session")[["Picos"]], use_container_width=True)
    st.dataframe(sess, use_container_width=True, height=260, hide_index=True)

    st.markdown("### Top criptos por PumpPeak")
    cols = ["tv_symbol", "pump_peak_pct", "pump_peak_time_arg_view", "pump_peak_session", "pump_peak_window"]
    extra_cols = [c for c in ["change_5m", "change_15m", "change_1h", "change_24h", "volume_ratio_5m", "quote_volume_24h", "direction", "entry_status"] if c in dfp.columns]
    top = dfp.sort_values("pump_peak_pct", ascending=False).head(int(top_count))[cols + extra_cols].rename(columns={
        "tv_symbol": "Cripto",
        "pump_peak_pct": "PumpPeak %",
        "pump_peak_time_arg_view": "Hora ARG",
        "pump_peak_session": "Sesión",
        "pump_peak_window": "Ventana",
        "volume_ratio_5m": "Ratio Vol 5m",
        "quote_volume_24h": "Vol 24h",
        "direction": "Dirección",
        "entry_status": "Estado entrada",
    })
    st.dataframe(top, use_container_width=True, height=420, hide_index=True)

    st.info("Ventana 60m = PumpXia midió el pico dentro de una ventana de 60 minutos. Sirve para saber si el impulso fue de 5m, 15m o 60m; no significa por sí solo que la tendencia dominante sea 1H.")


def safe_display_text(value, empty_text: str = "Ninguna") -> str:
    """Convierte NaN/None/vacíos del DataFrame en texto legible."""
    if value is None:
        return empty_text
    try:
        if pd.isna(value):
            return empty_text
    except (TypeError, ValueError):
        pass
    text = str(value).strip()
    if text.lower() in {"", "nan", "none", "null", "n/a", "na"}:
        return empty_text
    return text


def safe_float(x, default: float = 0.0) -> float:
    try:
        if pd.isna(x):
            return default
        return float(x)
    except Exception:
        return default


def ratio_pct(row: pd.Series) -> float:
    vals = []
    for c in ["volume_ratio_5m", "volume_ratio_15m"]:
        if c in row and pd.notna(row[c]):
            vals.append(float(row[c]))
    if not vals:
        return 0.0
    v = max(vals)
    return v * 100 if v < 20 else v


def activity_score_calc(row: pd.Series) -> float:
    existing = safe_float(row.get("activity_score", 0), 0)
    if existing > 0:
        return existing
    return (
        abs(safe_float(row.get("change_5m"))) * 5
        + abs(safe_float(row.get("change_15m"))) * 2.5
        + abs(safe_float(row.get("change_1h"))) * 1.2
        + min(ratio_pct(row), 500) * 0.7
        + max(safe_float(row.get("short_score")), 0)
    )


def tier_label(row: pd.Series) -> str:
    score = safe_float(row.get("short_score"))
    sig = str(row.get("signal_type", "")).lower()
    actionable = str(row.get("actionable", "")).lower() in {"true", "1", "yes", "si", "sí"}
    rp = ratio_pct(row)
    ch24 = safe_float(row.get("change_24h"))
    ch1h = safe_float(row.get("change_1h"))
    if actionable or score >= 80 or "actionable" in sig:
        return "TIER 3 · EXIT / SHORT"
    if score >= 60 or (abs(ch1h) >= 25 and rp >= 120):
        return "TIER 2 · STRONG ACTIVITY"
    if rp >= 80 or abs(ch24) >= 8 or abs(ch1h) >= 10:
        return "TIER 1 · WATCH"
    return "TIER 0 · MONITOR"


def direction_decision(row: pd.Series) -> tuple[str, str]:
    # Visual solamente. No ejecuta órdenes.
    score = safe_float(row.get("short_score"))
    ch5 = safe_float(row.get("change_5m"))
    ch15 = safe_float(row.get("change_15m"))
    ch1h = safe_float(row.get("change_1h"))
    ch24 = safe_float(row.get("change_24h"))
    rp = ratio_pct(row)
    actionable = str(row.get("actionable", "")).lower() in {"true", "1", "yes", "si", "sí"}

    if actionable or score >= 70:
        return "SHORT", "short_score/actionable"
    if (ch24 >= 8 or ch1h >= 8) and ch5 < 0 and ch15 < 0 and rp >= 80:
        return "SHORT", "pump agotado: 5m/15m negativos con volumen"
    if ch5 < 0 and ch15 < 0 and ch1h < 0 and rp >= 80:
        return "SHORT", "momentum bajista con volumen"
    if ch5 > 0 and ch15 > 0 and ch1h > 0 and rp >= 70:
        return "LONG", "momentum alcista alineado"
    return "WATCH", "sin alineación suficiente"


def side_hint(row: pd.Series) -> str:
    # Si existe Technical Engine v2.5, manda el backend. Si no, fallback visual.
    d = str(row.get("direction", "") or "").upper().strip()
    if d in {"LONG", "SHORT", "WATCH"}:
        return d
    return direction_decision(row)[0]


def side_reason(row: pd.Series) -> str:
    reason = str(row.get("technical_reason", "") or "").strip()
    if reason and reason.lower() != "nan":
        conf = safe_float(row.get("confidence", 0))
        return f"{reason} · confianza {conf:.0f}/100" if conf else reason
    return direction_decision(row)[1]





def _analyst_text(value: object, default: str = "N/D") -> str:
    text = str(value if value is not None else "").strip()
    return default if text.lower() in {"", "nan", "none", "null"} else text


def _analyst_level(value: object) -> str:
    number = safe_float(value, 0.0)
    return price(number) if number > 0 else "N/D"


def _pumpxia_analyst(row: pd.Series) -> dict[str, str]:
    """Construye una lectura narrativa únicamente con campos auditados de PumpXia."""
    direction = side_hint(row)
    trend = _analyst_text(row.get("smc_trend"), "RANGE").upper()
    setup = _analyst_text(row.get("smc_setup"), "NONE").upper()
    zone = _analyst_text(row.get("smc_zone"), "MID").upper()
    grade = _analyst_text(row.get("entry_grade"), "D").upper()
    status = _analyst_text(row.get("entry_status"), "WATCH").upper()
    thesis = _analyst_text(row.get("smc_thesis"), "")
    blockers = safe_display_text(row.get("entry_blockers"), "Ninguna")

    smc_score = int(round(safe_float(row.get("entry_smc_score"), 0)))
    market_score = int(round(safe_float(row.get("entry_market_score"), 0)))
    quality = int(round(safe_float(row.get("smc_quality_score"), 0)))
    alignment = int(round(safe_float(row.get("smc_alignment_score"), 0)))
    penalty = int(round(safe_float(row.get("entry_risk_penalty"), 0)))
    final_score = int(round(safe_float(row.get("entry_score"), 0)))

    last = safe_float(row.get("last_price"), 0)
    protected_high = safe_float(row.get("smc_protected_high"), 0)
    protected_low = safe_float(row.get("smc_protected_low"), 0)
    swing_high = safe_float(row.get("smc_last_swing_high"), 0)
    swing_low = safe_float(row.get("smc_last_swing_low"), 0)
    bos_level = safe_float(row.get("smc_bos_level"), 0)
    choch_level = safe_float(row.get("smc_choch_level"), 0)
    objective_sl = safe_float(row.get("objective_sl"), 0)

    fvg_state = _analyst_text(row.get("smc_fvg_state"), "NONE").upper()
    fvg_low = safe_float(row.get("smc_fvg_low"), 0)
    fvg_high = safe_float(row.get("smc_fvg_high"), 0)
    fvg_distance = safe_float(row.get("smc_fvg_distance_pct"), 0)
    fvg_age = int(round(safe_float(row.get("smc_fvg_age"), 0)))
    sweep = _analyst_text(row.get("smc_sweep"), "NONE").upper()
    sweep_strength = safe_float(row.get("smc_sweep_strength"), 0)

    if not thesis:
        pieces = [f"Tendencia {trend}", f"setup {setup}", f"zona {zone}"]
        if fvg_state != "NONE":
            pieces.append(f"FVG {fvg_state}")
        if sweep != "NONE":
            pieces.append(f"sweep {sweep}")
        thesis = ". ".join(pieces) + "."

    # v10: los niveles operables se validan contra el lado correcto del precio.
    # Un LONG no invalida en un nivel que quedó ENCIMA del precio, ni un SHORT
    # en uno que ya quedó DEBAJO (pasaba tras rallies fuertes con protected_high
    # de tendencia BULLISH). Se prefieren los niveles ya validados por el motor.
    def _first_below(px: float, *cands: float) -> float:
        for c in cands:
            if c and 0 < c < px:
                return c
        return 0.0

    def _first_above(px: float, *cands: float) -> float:
        for c in cands:
            if c and c > px:
                return c
        return 0.0

    smc_invalid = safe_float(row.get("smc_invalidation_level"), 0)
    smc_trigger = safe_float(row.get("smc_trigger_level"), 0)

    if direction == "LONG":
        invalid = smc_invalid if 0 < smc_invalid < last else _first_below(last, protected_low, objective_sl, swing_low)
        trigger = smc_trigger if smc_trigger > last else _first_above(last, choch_level, bos_level, swing_high)
        main = (
            f"Continuación LONG válida mientras no pierda {_analyst_level(invalid)}. "
            f"La confirmación fuerte aparece con cierre sobre {_analyst_level(trigger)} y retesteo sostenido."
        )
        alternative = (
            f"Si pierde {_analyst_level(invalid)}, la tesis LONG queda invalidada; "
            "esperar nueva base, barrido de sell-side y recuperación antes de reconsiderar entrada."
        )
    elif direction == "SHORT":
        invalid = smc_invalid if smc_invalid > last else _first_above(last, protected_high, objective_sl, swing_high)
        trigger = smc_trigger if 0 < smc_trigger < last else _first_below(last, choch_level, bos_level, swing_low)
        main = (
            f"Continuación SHORT válida mientras no recupere {_analyst_level(invalid)}. "
            f"La confirmación fuerte aparece con cierre bajo {_analyst_level(trigger)} y retesteo fallido."
        )
        alternative = (
            f"Si recupera {_analyst_level(invalid)}, la tesis SHORT queda invalidada; "
            "esperar nuevo rechazo, barrido de buy-side y LH antes de reconsiderar entrada."
        )
    else:
        invalid = objective_sl
        main = "No existe una dirección operable confirmada. Mantener WATCH hasta que BOS/CHoCH, volumen y estructura se alineen."
        alternative = "Evitar anticipar la entrada: el primer movimiento sólo prepara el escenario; el cierre y el retesteo deben confirmarlo."

    fvg = "Sin FVG utilizable"
    if fvg_state != "NONE":
        zone_txt = f"{_analyst_level(fvg_low)}–{_analyst_level(fvg_high)}" if fvg_low > 0 and fvg_high > 0 else "nivel no disponible"
        fvg = f"{fvg_state} · zona {zone_txt} · distancia {fvg_distance:.2f}% · edad {fvg_age} velas"

    # v10: Order Block, liquidez EQH/EQL, ATR y detalle del sweep.
    ob_dir = _analyst_text(row.get("smc_ob_direction"), "NONE").upper()
    ob_state = _analyst_text(row.get("smc_ob_state"), "NONE").upper()
    ob_low = safe_float(row.get("smc_ob_low"), 0)
    ob_high = safe_float(row.get("smc_ob_high"), 0)
    ob_dist = safe_float(row.get("smc_ob_distance_pct"), 0)
    ob_age = int(round(safe_float(row.get("smc_ob_age"), 0)))
    if ob_dir != "NONE":
        ob = f"{ob_dir} {ob_state} · zona {_analyst_level(ob_low)}–{_analyst_level(ob_high)} · dist {ob_dist:.2f}% · edad {ob_age} velas"
    else:
        ob = "Sin Order Block activo cercano"

    eqh = str(row.get("smc_eq_highs", "")).strip().lower() in {"true", "1", "yes", "si", "sí"}
    eql = str(row.get("smc_eq_lows", "")).strip().lower() in {"true", "1", "yes", "si", "sí"}
    eqh_level = safe_float(row.get("smc_eqh_level"), 0)
    eql_level = safe_float(row.get("smc_eql_level"), 0)
    liq_parts = []
    if eqh:
        liq_parts.append(f"EQH {_analyst_level(eqh_level)} (liquidez buy-side)")
    if eql:
        liq_parts.append(f"EQL {_analyst_level(eql_level)} (liquidez sell-side)")
    liquidity = " · ".join(liq_parts) if liq_parts else "Sin pools EQH/EQL detectados"

    atr_pct = safe_float(row.get("smc_atr_pct"), 0)
    sweep_age = int(round(safe_float(row.get("smc_sweep_age"), 0)))
    sweep_reclaimed = str(row.get("smc_sweep_reclaimed", "")).strip().lower() in {"true", "1", "yes", "si", "sí"}
    sweep_detail = f"{sweep} · fuerza {sweep_strength:.2f}"
    if sweep != "NONE":
        sweep_detail += f" · edad {sweep_age} velas · {'recuperado ✅' if sweep_reclaimed else 'sin recuperar ⚠️'}"

    return {
        "direction": direction,
        "trend": trend,
        "setup": setup,
        "zone": zone,
        "grade": grade,
        "status": status,
        "thesis": thesis,
        "blockers": blockers,
        "scores": f"Final {final_score}/100 · SMC {smc_score}/100 · Mercado {market_score}/100 · Calidad {quality}/100 · Alineación {alignment}/100 · Penalización -{abs(penalty)}",
        "structure": f"Swing High {_analyst_level(swing_high)} · Swing Low {_analyst_level(swing_low)} · Protected High {_analyst_level(protected_high)} · Protected Low {_analyst_level(protected_low)}",
        "breaks": f"BOS {_analyst_text(row.get('smc_bos'), 'NONE')} @ {_analyst_level(bos_level)} · CHoCH {_analyst_text(row.get('smc_choch'), 'NONE')} @ {_analyst_level(choch_level)}",
        "fvg": fvg,
        "sweep": sweep_detail,
        "ob": ob,
        "liquidity": liquidity,
        "atr": f"{atr_pct:.2f}%" if atr_pct > 0 else "N/D",
        "main": main,
        "alternative": alternative,
        "last": _analyst_level(last),
    }


def render_pumpxia_analyst(row: pd.Series) -> None:
    analysis = _pumpxia_analyst(row)
    direction_icon = "🟢" if analysis["direction"] == "LONG" else "🔴" if analysis["direction"] == "SHORT" else "🟡"
    st.markdown(
        f"""
<div class="pumpxia-analyst95">
  <div class="pumpxia-analyst-title">🧠 Analista PumpXia · lectura SMC auditable</div>
  <div class="pumpxia-analyst-grid">
    <div><b>Lectura</b><br>{direction_icon} {html_lib.escape(analysis['direction'])} · {html_lib.escape(analysis['status'])}<br>Grado <b>{html_lib.escape(analysis['grade'])}</b></div>
    <div><b>Contexto</b><br>Tendencia {html_lib.escape(analysis['trend'])}<br>Setup {html_lib.escape(analysis['setup'])} · Zona {html_lib.escape(analysis['zone'])}</div>
    <div><b>Scores</b><br>{html_lib.escape(analysis['scores'])}</div>
  </div>
  <div class="pumpxia-analyst-section"><b>Tesis</b><br>{html_lib.escape(analysis['thesis'])}</div>
  <div class="pumpxia-analyst-section"><b>Estructura protegida</b><br>{html_lib.escape(analysis['structure'])}<br>{html_lib.escape(analysis['breaks'])}</div>
  <div class="pumpxia-analyst-section"><b>Desequilibrio y liquidez</b><br>FVG: {html_lib.escape(analysis['fvg'])}<br>Sweep: {html_lib.escape(analysis['sweep'])}<br>Order Block: {html_lib.escape(analysis['ob'])}<br>Liquidez: {html_lib.escape(analysis['liquidity'])} · ATR {html_lib.escape(analysis['atr'])}</div>
  <div class="pumpxia-analyst-scenario"><b>Escenario principal</b><br>{html_lib.escape(analysis['main'])}</div>
  <div class="pumpxia-analyst-alt"><b>Invalidación / escenario alternativo</b><br>{html_lib.escape(analysis['alternative'])}</div>
  <div class="pumpxia-analyst-block"><b>Bloqueos actuales:</b> {html_lib.escape(analysis['blockers'])}</div>
</div>
""",
        unsafe_allow_html=True,
    )


def compact_text(text: str, max_len: int = 135) -> str:
    text = " ".join(str(text or "").replace(";", " · ").split())
    if len(text) <= max_len:
        return text
    return text[: max_len - 3].rstrip() + "..."


def human_age(seconds: float) -> str:
    try:
        seconds = max(0, float(seconds))
    except Exception:
        return "N/D"
    if seconds < 60:
        return f"hace {int(seconds)}s"
    minutes = seconds / 60
    if minutes < 60:
        return f"hace {int(minutes)}m"
    hours = minutes / 60
    if hours < 24:
        return f"hace {hours:.1f}h"
    days = hours / 24
    return f"hace {days:.1f}d"

def money(v) -> str:
    if v is None or pd.isna(v):
        return "N/D"
    v = float(v)
    if abs(v) >= 1_000_000_000:
        return f"${v/1_000_000_000:.2f}B"
    if abs(v) >= 1_000_000:
        return f"${v/1_000_000:.2f}M"
    if abs(v) >= 1_000:
        return f"${v/1_000:.2f}K"
    return f"${v:,.0f}"


def pct(v) -> str:
    if v is None or pd.isna(v):
        return "N/D"
    return f"{float(v):+.2f}%"


def price(v) -> str:
    if v is None or pd.isna(v):
        return "N/D"
    v = float(v)
    if v >= 1:
        return f"${v:.4f}"
    return f"${v:.8f}".rstrip("0").rstrip(".")


def tier_class(tier: str) -> str:
    if "TIER 3" in tier:
        return "badge-red"
    if "TIER 2" in tier:
        return "badge-green"
    if "TIER 1" in tier:
        return "badge-yellow"
    return "badge-blue"


def tv_symbol(symbol: str) -> str:
    symbol = str(symbol).upper().strip()
    return symbol if symbol.endswith(".P") else f"{symbol}.P"


def entry_status_visual(row: pd.Series) -> tuple[str, str, str]:
    """Devuelve etiqueta grande, clase CSS y subtítulo para la card.

    En v4.3 REJECTION_RISK y LATE_ENTRY quedan orientados por lado:
    - LONG REJECTION RISK = riesgo de rechazo bajista contra un LONG.
    - SHORT REJECTION RISK = riesgo de rebote alcista contra un SHORT.
    Así se evita confundir si el rechazo es a favor o en contra de la operación.
    """
    direction = side_hint(row)
    status = str(row.get("entry_status", "") or "").upper().strip()
    if status not in {"LONG_CONFIRMED", "SHORT_CONFIRMED", "LONG_WATCH", "SHORT_WATCH", "LATE_ENTRY", "REJECTION_RISK", "WATCH"}:
        status = f"{direction}_WATCH" if direction in {"LONG", "SHORT"} else "WATCH"

    if status == "LONG_CONFIRMED":
        return "LONG CONFIRMED", "action-confirmed-long", "entrada validada"
    if status == "SHORT_CONFIRMED":
        return "SHORT CONFIRMED", "action-confirmed-short", "entrada validada"
    if status == "LONG_WATCH":
        return "LONG WATCH", "action-status-watch", "mirar · no entrada"
    if status == "SHORT_WATCH":
        return "SHORT WATCH", "action-status-watch", "mirar · no entrada"
    if status == "LATE_ENTRY":
        if direction == "LONG":
            return "LONG LATE ENTRY", "action-late", "llegó tarde para comprar"
        if direction == "SHORT":
            return "SHORT LATE ENTRY", "action-late", "llegó tarde para short"
        return "LATE ENTRY", "action-late", "llegó tarde"
    if status == "REJECTION_RISK":
        if direction == "LONG":
            return "LONG REJECTION RISK", "action-reject", "riesgo de rechazo bajista"
        if direction == "SHORT":
            return "SHORT REJECTION RISK", "action-reject", "riesgo de rebote alcista"
        return "REJECTION RISK", "action-reject", "riesgo de rechazo"
    return "WATCH", "action-watch", "sin entrada limpia"


def symbol_copy_component(symbol: str, rank: int) -> str:
    tv = tv_symbol(symbol)
    esc_symbol = html_lib.escape(tv)
    copy_id = f"copy_{rank}_{''.join(ch if ch.isalnum() else '_' for ch in tv)}"
    return f"""
    <span class="copy-head">
      <input id="{copy_id}" class="copy-input-head" readonly value="{esc_symbol}" onclick="this.select();">
      <button class="copy-btn-head" onclick="copySym_{rank}()">COPY</button>
      <script>
        function copySym_{rank}() {{
          const el = document.getElementById('{copy_id}');
          el.select();
          try {{ navigator.clipboard.writeText(el.value); }} catch(e) {{ document.execCommand('copy'); }}
          const btn = el.parentElement.querySelector('button');
          btn.innerText = 'OK';
          setTimeout(() => btn.innerText = 'COPY', 900);
        }}
      </script>
    </span>
    """


def card(row: pd.Series, rank: int) -> None:
    tier = str(row.get("tier", tier_label(row)))
    symbol = str(row.get("symbol", "UNKNOWN"))
    base = str(row.get("base", symbol))
    rp = ratio_pct(row)
    side = side_hint(row)
    sreason = side_reason(row)
    action_label, action_class, action_subtitle = entry_status_visual(row)
    mcap = row.get("market_cap", None)
    mcap_html = money(mcap) if mcap is not None and not pd.isna(mcap) else "N/D"
    blocked = str(row.get("blocked_reasons", "") or "")
    if blocked.lower() == "nan" or not blocked.strip():
        blocked = "Monitoreo activo desde Bitunix Futures."
    if len(blocked) > 180:
        blocked = blocked[:177] + "..."

    esc_symbol = html_lib.escape(symbol)
    esc_base = html_lib.escape(base)
    esc_tier = html_lib.escape(tier)
    esc_reason = html_lib.escape(blocked)
    esc_sreason = html_lib.escape(compact_text(sreason, 145))
    esc_sreason_full = html_lib.escape(str(sreason))

    card_html = f"""
    {CARD_CSS}
    <div class="card95">
      <div class="card-title">
        <div>#{rank} {esc_base} <span class="small">· {esc_symbol}</span> <span class="badge95 {tier_class(tier)}">{esc_tier}</span> {symbol_copy_component(symbol, rank)}</div>
        <div class="small">Activity {activity_score_calc(row):.0f}</div>
      </div>
      <div class="card-body">
        <div>
          <div class="metricline">
            💵 Price <b>{price(row.get('last_price'))}</b> &nbsp; | &nbsp;
            📈 5m <b>{pct(row.get('change_5m'))}</b> &nbsp; 15m <b>{pct(row.get('change_15m'))}</b> &nbsp; 1h <b>{pct(row.get('change_1h'))}</b> &nbsp; 24h <b>{pct(row.get('change_24h'))}</b><br>
            📊 Vol 24h <b>{money(row.get('quote_volume_24h'))}</b> &nbsp; | &nbsp; ⚡ Ratio <b>{rp:.0f}%</b> &nbsp; | &nbsp;
            🧱 Depth <b>{money(row.get('depth_usdt'))}</b> &nbsp; | &nbsp; Spread <b>{safe_float(row.get('spread_percent')):.4f}%</b><br>
            🏦 MarketCap <b>{mcap_html}</b> &nbsp; | &nbsp; 🎯 Short Score <b>{safe_float(row.get('short_score')):.0f}/100</b>
          </div>
          <div class="techline">🧠 RSI <b>{safe_float(row.get('rsi_14'), 0):.1f}</b> · MACD hist <b>{safe_float(row.get('macd_hist'), 0):.6f}</b> · ADX <b>{safe_float(row.get('adx_14'), 0):.1f}</b> · VWAP <b>{price(row.get('vwap'))}</b> · EMA10/55 <b>{price(row.get('ema_10'))}/{price(row.get('ema_55'))}</b><br>🏗️ SMC <b>{html_lib.escape(str(row.get('smc_zone', 'N/D')))}</b> · BOS <b>{html_lib.escape(str(row.get('smc_bos', 'NONE')))}</b> · CHoCH <b>{html_lib.escape(str(row.get('smc_choch', 'NONE')))}</b> · Entry <b>{html_lib.escape(str(row.get('entry_status', 'WATCH')))}</b> {safe_float(row.get('entry_score'), 0):.0f}/100<br>⏰ <b>{html_lib.escape(str(row.get('pump_peak_note', 'sin PumpPeak')))}</b></div>
          <div class="reason">📝 {esc_reason}</div>
        </div>
        <div><div class="action-box {action_class}">{html_lib.escape(action_label)}</div><div class="status-sub">{html_lib.escape(action_subtitle)}</div><div class="direction-reason" title="{esc_sreason_full}">{esc_sreason}</div></div>
      </div>
    </div>
    """
    components.html(card_html, height=198, scrolling=False)



def _fmt_num(value, digits: int = 8) -> str:
    try:
        v = float(value)
        if v == 0:
            return "0"
        return f"{v:.{digits}f}".rstrip("0").rstrip(".")
    except Exception:
        return str(value)


def _profile_trade_plan(profile: str, cfg: dict) -> dict:
    """Devuelve el plan visual usado para Telegram desde Streamlit."""
    p = get_manual_profile(cfg, profile) or {}
    settings = TraderSettingsStore(cfg.get("alerts", {}).get("trader_settings_file", "data/trader_settings.json")).load()
    lev = int(p.get("leverage", settings.leverage))
    risk = float(p.get("risk_percent", settings.risk_percent))
    tp_price = list(p.get("tp_price_percents", settings.tp_price_percents))
    close = list(p.get("tp_close_percents", settings.tp_close_percents))
    sl_price = float(p.get("sl_price_percent", settings.sl_price_percent))
    return {"leverage": lev, "risk": risk, "tp_price": tp_price, "close": close, "sl_price": sl_price}


def _extract_bitunix_order_id(result: dict) -> str:
    try:
        order = (result or {}).get("result", {}).get("order", {})
        data = order.get("data", {}) if isinstance(order, dict) else {}
        oid = data.get("orderId") or data.get("order_id") or order.get("orderId")
        return str(oid or "N/D")
    except Exception:
        return "N/D"


def build_manual_order_telegram_text(row: dict, built, result: dict, profile: str, cfg: dict) -> str:
    symbol = getattr(built, "symbol", str(row.get("symbol", "UNKNOWN"))).replace(".P", "")
    direction = getattr(built, "direction", str(row.get("direction", "")).upper())
    emoji = "🟢" if direction == "LONG" else "🔴"
    plan = _profile_trade_plan(profile, cfg)
    order_id = _extract_bitunix_order_id(result)
    tps = list(getattr(built, "tps", []) or [])
    entry = float(getattr(built, "entry", row.get("last_price", 0)) or 0)
    close = plan.get("close", [])
    tp_price_pct = plan.get("tp_price", [])
    tp_lines = []
    for i in range(3):
        price_val = tps[i] if i < len(tps) else 0
        move_pct = float(tp_price_pct[i]) if i < len(tp_price_pct) else 0.0
        roi_pct = move_pct * float(plan["leverage"])
        close_pct = float(close[i]) if i < len(close) else 0.0
        tp_lines.append(f"🎯 TP{i+1}: {_fmt_num(price_val)} · {move_pct:g}% precio · {roi_pct:g}% ROI · cierra {close_pct:g}%")
    sl_price_pct = float(plan.get("sl_price", 0.0))
    sl_roi = sl_price_pct * float(plan["leverage"])
    status = str(row.get("entry_status", "CONFIRMED"))
    confidence = str(row.get("confidence", row.get("entry_score", "N/D")))
    text = (
        "🚀 PumpXia ORDEN MANUAL ENVIADA\n\n"
        f"📌 {symbol}USDT.P\n" if not symbol.endswith("USDT") else f"🚀 PumpXia ORDEN MANUAL ENVIADA\n\n📌 {symbol}.P\n"
    )
    account = (result or {}).get("account", {}) or {}
    text += (
        f"{emoji} {direction} · {status}\n"
        f"🧩 Perfil: {str(profile).upper()}\n"
        f"💼 Balance disponible consultado: {_fmt_num(account.get('available', 0), 4)} USDT\n"
        f"📊 Riesgo aplicado: {_fmt_num(account.get('riskPercent', plan['risk']), 2)}% = {_fmt_num(account.get('riskMargin', getattr(built, 'margin_usdt', 0)), 4)} USDT\n"
        f"⚙️ Plan: {int(plan['leverage'])}x · notional {_fmt_num(getattr(built, 'notional_usdt', 0), 4)} USDT\n"
        f"💰 Entry ref: {_fmt_num(entry)}\n"
        f"📦 Qty: {getattr(built, 'qty_str', 'N/D')}\n"
        + "\n".join(tp_lines) + "\n"
        f"🛑 SL: {_fmt_num(getattr(built, 'sl', 0))} · {sl_price_pct:g}% precio · {sl_roi:g}% ROI\n\n"
        f"🧾 orderId: {order_id}\n"
        f"🧾 clientId: {getattr(built, 'client_id', 'N/D')}\n"
        f"🎯 Confianza: {confidence}/100\n"
        "✅ Enviada desde Streamlit Manual LIVE_GUARDED."
    )
    return text


def build_manual_order_error_telegram_text(row: dict, direction: str, profile: str | None, exc: Exception) -> str:
    symbol = str(row.get("symbol", "UNKNOWN")).replace(".P", "")
    return (
        "⚠️ PumpXia ORDEN MANUAL BLOQUEADA/FALLIDA\n\n"
        f"📌 {symbol}.P\n"
        f"Dirección: {direction}\n"
        f"Perfil: {str(profile or 'N/D').upper()}\n"
        f"Motivo: {exc}\n"
        "No se pudo completar la orden desde Streamlit."
    )


def send_dashboard_telegram(cfg: dict, text: str) -> tuple[bool, str]:
    """Envía Telegram desde dashboard sin romper Streamlit si falla."""
    env = cfg.get("env", {}) or {}
    alerts_cfg = cfg.get("alerts", {}) or {}
    token = env.get("TELEGRAM_BOT_TOKEN", "")
    if not token:
        return False, "Telegram sin token en .env"
    telegram = TelegramAlert(
        token=token,
        chat_id=env.get("TELEGRAM_CHAT_ID", ""),
        chat_ids=env.get("TELEGRAM_CHAT_IDS", []),
        enabled=True,
        subscribers_file=alerts_cfg.get("subscribers_file", "data/telegram_subscribers.json"),
        updates_state_file=alerts_cfg.get("updates_state_file", "data/telegram_updates_state.json"),
    )
    targets = telegram.get_all_chat_ids()
    if not targets:
        return False, "Telegram sin destinatarios"
    try:
        telegram.broadcast_text(text, targets)
        return True, f"Telegram enviado a {len(targets)} chat(s)"
    except Exception as exc:  # noqa: BLE001
        return False, f"Telegram error: {exc}"

def manual_trade_controls(row: pd.Series, rank: int, cfg: dict) -> None:
    status = str(row.get("entry_status", "")).upper().strip().replace(" ", "_")
    if status not in {"LONG_CONFIRMED", "SHORT_CONFIRMED"}:
        return
    symbol = str(row.get("symbol", "UNKNOWN"))
    direction = "LONG" if status.startswith("LONG") else "SHORT"
    cycle = str(row.get("cycle_id", ""))
    key = f"manual_{rank}_{symbol}_{direction}_{cycle}"
    label, _, is_ready = current_autotrade_status(cfg)

    # Evita resultado cacheado en otro símbolo/card.
    last_result = st.session_state.get("last_manual_trade_result")
    if isinstance(last_result, dict) and last_result.get("key") != key:
        pass

    c1, c2, c3, c4, c5, c6, c7 = st.columns([1.1, 1.0, 1.05, 1.05, 1.05, 1.0, 3.7])
    with c1:
        if st.button(f"Abrir {direction}", key=key + "_prepare", disabled=not is_ready):
            st.session_state["pending_trade_key"] = key
            st.session_state["pending_trade_profile"] = None
            st.session_state.pop("last_manual_trade_result", None)
            st.rerun()

    pending = st.session_state.get("pending_trade_key") == key
    if pending:
        profiles = [
            ("default", "Default"),
            ("conservador", "Conservador"),
            ("equilibrado", "Equilibrado"),
            ("agresivo", "Agresivo"),
            ("mugre", "Mugre"),
        ]
        cols = [c2, c3, c4, c5, c6]
        for col, (pid, label_profile) in zip(cols, profiles):
            with col:
                if st.button(label_profile, key=key + "_profile_" + pid):
                    st.session_state["pending_trade_profile"] = pid
                    st.rerun()
        selected = st.session_state.get("pending_trade_profile")
        with c7:
            if selected:
                st.info(f"Perfil seleccionado: {profile_summary(selected, cfg)}")
                if st.button("CONFIRMAR BITUNIX", key=key + "_confirm", type="primary"):
                    try:
                        engine = AutotradeEngine(cfg)
                        trade_row: dict[str, Any] = {
                            str(column): value
                            for column, value in row.to_dict().items()
                        }
                        result = engine.execute_from_row(
                            trade_row,
                            source="STREAMLIT_MANUAL",
                            profile=str(selected),
                        )
                        built = result.get("built")
                        tg_ok, tg_msg = send_dashboard_telegram(
                            cfg,
                            build_manual_order_telegram_text(
                                trade_row, built, result, str(selected), cfg
                            ),
                        )
                        account = result.get("account", {}) or {}
                        msg = (
                            f"Orden enviada a Bitunix: {symbol} {direction} · "
                            f"balance={float(account.get('available', 0) or 0):.4f} USDT · "
                            f"riesgo={float(account.get('riskMargin', 0) or 0):.4f} USDT · "
                            f"qty={getattr(built, 'qty_str', 'N/D')} · perfil={selected} · {tg_msg}"
                        )
                        st.session_state["last_manual_trade_result"] = {"key": key, "ok": True, "message": msg, "ts": time.time(), "telegram_ok": tg_ok}
                        st.session_state.pop("pending_trade_key", None)
                        st.session_state.pop("pending_trade_profile", None)
                        st.rerun()
                    except Exception as exc:
                        # También avisa por Telegram si una orden manual falló, pero no rompe el dashboard si Telegram no responde.
                        try:
                            error_row: dict[str, Any] = {
                                str(column): value
                                for column, value in row.to_dict().items()
                            }
                            send_dashboard_telegram(
                                cfg,
                                build_manual_order_error_telegram_text(
                                    error_row,
                                    direction,
                                    st.session_state.get("pending_trade_profile"),
                                    exc,
                                ),
                            )
                        except Exception:
                            pass
                        st.session_state["last_manual_trade_result"] = {"key": key, "ok": False, "message": f"Orden bloqueada/fallida: {exc}", "ts": time.time()}
                        st.rerun()
            else:
                st.warning(f"Elegí perfil para abrir {direction} real en Bitunix: Default / Conservador / Equilibrado / Agresivo / Mugre.")
    else:
        with c7:
            if not is_ready:
                st.caption(f"LIVE bloqueado: {label}. En Telegram: /conectarbot y /liveguard on")
            else:
                st.caption("Manual LIVE disponible sólo para CONFIRMED. WATCH/LATE/REJECTION quedan bloqueadas.")

    last = st.session_state.get("last_manual_trade_result")
    if isinstance(last, dict) and last.get("key") == key:
        # Se limpia solo tras 90s, o manualmente con botón.
        age = time.time() - float(last.get("ts", 0))
        r1, r2 = st.columns([2.0, 6.0])
        with r1:
            if last.get("ok"):
                st.success(last.get("message", "Orden enviada."))
            else:
                st.error(last.get("message", "Orden fallida."))
        with r2:
            if st.button("Limpiar resultado", key=key + "_clear_result") or age > 90:
                st.session_state.pop("last_manual_trade_result", None)
                st.rerun()





def _read_json_file(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default
    except Exception:
        return default


def _write_json_file(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _pending_extreme_alerts() -> list[dict]:
    rows = _read_json_file(RANKING_ALERTS_FILE, [])
    if not isinstance(rows, list):
        return []
    now = time.time()
    out = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        status = str(row.get("status", "PENDING")).upper()
        silenced = float(row.get("silenced_until_epoch", 0) or 0)
        if status == "DISMISSED" or silenced > now:
            continue
        if not bool(row.get("popup")):
            continue
        out.append(row)
    return sorted(out, key=lambda x: (int(x.get("reversal_score", 0)), float(x.get("created_at_epoch", 0))), reverse=True)


def _update_extreme_alert(alert_id: str, action: str) -> None:
    rows = _read_json_file(RANKING_ALERTS_FILE, [])
    if not isinstance(rows, list):
        return
    now = time.time()
    for row in rows:
        if str(row.get("alert_id")) != str(alert_id):
            continue
        if action == "dismiss":
            row["status"] = "DISMISSED"
        elif action == "silence":
            row["silenced_until_epoch"] = now + 30 * 60
            row["status"] = "SILENCED"
        elif action == "view":
            row["status"] = "VIEWED"
        row["updated_at_epoch"] = now
        break
    _write_json_file(RANKING_ALERTS_FILE, rows)


def _alert_time_arg(alert: dict) -> str:
    """Devuelve la hora ARG de la alerta en formato HH:MM (o vacío si no hay dato).

    ARG = UTC-3. Busca timestamp_utc o created_at_epoch, lo que esté disponible.
    """
    import datetime as _dt
    ts = alert.get("timestamp_utc") or alert.get("created_iso")
    epoch = alert.get("created_at_epoch")
    try:
        if ts:
            d = _dt.datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
            if d.tzinfo is None:
                d = d.replace(tzinfo=_dt.timezone.utc)
        elif epoch:
            d = _dt.datetime.fromtimestamp(float(epoch), tz=_dt.timezone.utc)
        else:
            return ""
        arg = d.astimezone(_dt.timezone(_dt.timedelta(hours=-3)))
        return arg.strftime("%d/%m %H:%M")
    except Exception:
        return ""


def _extreme_alert_body(alert: dict) -> None:
    symbol = str(alert.get("symbol", "N/D"))
    direction = str(alert.get("direction", "WATCH"))
    change24 = float(alert.get("change_24h", 0) or 0)
    score = int(alert.get("reversal_score", 0) or 0)
    group = str(alert.get("ranking_group", "RANKING"))
    rank = int(alert.get("rank", 0) or 0)
    reasons = [x.strip() for x in str(alert.get("reasons", "")).split("|") if x.strip()]
    icon = "🔴" if direction == "SHORT" else "🟢"
    thesis = "posible agotamiento para SHORT" if direction == "SHORT" else "posible capitulación/rebote LONG"
    hora = _alert_time_arg(alert)
    # Encabezado con símbolo y horario (para saber si la alerta es nueva o vieja).
    head = f"### {icon} {symbol}.P · #{rank} {group}"
    if hora:
        head += f"  ·  🕒 `{hora}` ARG"
    st.markdown(head)
    st.markdown(f"**Escenario:** {thesis}")
    st.markdown(f"**Cambio 24h:** `{change24:+.2f}%` · **Reversal score:** `{score}/100`")
    st.markdown(f"**Estructura:** `{alert.get('structure', 'N/D')}` · **5m/15m/1h:** `{float(alert.get('change_5m',0)):+.2f}% / {float(alert.get('change_15m',0)):+.2f}% / {float(alert.get('change_1h',0)):+.2f}%`")
    if reasons:
        st.markdown("**Confirmaciones:**\n" + "\n".join(f"- {r}" for r in reasons[:6]))
    st.warning("Radar de oportunidad: no persigue el movimiento. Espera giro estructural antes de preparar el trade.")
    c1, c2, c3 = st.columns(3)
    if c1.button("Ir al Trade", key=f"ext_view_{alert.get('alert_id')}"):
        st.session_state["search_symbol"] = symbol
        st.session_state["show_ranking_context_page"] = False
        _update_extreme_alert(str(alert.get("alert_id")), "view")
        st.rerun()
    if c2.button("Silenciar 30m", key=f"ext_silence_{alert.get('alert_id')}"):
        _update_extreme_alert(str(alert.get("alert_id")), "silence")
        st.rerun()
    if c3.button("Descartar", key=f"ext_dismiss_{alert.get('alert_id')}"):
        _update_extreme_alert(str(alert.get("alert_id")), "dismiss")
        st.rerun()


def render_global_extreme_popup() -> None:
    pending = _pending_extreme_alerts()
    if not pending:
        return
    alert = pending[0]
    if hasattr(st, "dialog"):
        @st.dialog("⚠️ Posible advertencia de Trade", width="large")
        def _dialog():
            _extreme_alert_body(alert)
        _dialog()
    else:
        with st.container(border=True):
            st.error("⚠️ Posible advertencia de Trade")
            _extreme_alert_body(alert)


def render_browser_audio_settings() -> None:
    """Panel Web Audio del navegador. No modifica Telegram ni archivos del bot."""
    components.html(
        r"""
        <div class="px-audio-box">
          <div class="px-title">🔊 Alertas sonoras del navegador</div>
          <label><input id="px-enabled" type="checkbox"> Sonido activado</label>
          <div class="px-row">
            <label for="px-preset">Sonido</label>
            <select id="px-preset">
              <option value="bells">Campanas PumpXia</option>
              <option value="dingdong">Ding-Dong</option>
              <option value="digital">Radar digital</option>
              <option value="retro">Alerta retro</option>
            </select>
          </div>
          <div class="px-row">
            <label for="px-volume">Volumen</label>
            <input id="px-volume" type="range" min="0" max="100" step="5">
            <span id="px-volume-label"></span>
          </div>
          <div class="px-levels">
            <label><input id="px-watch" type="checkbox"> WATCH</label>
            <label><input id="px-high" type="checkbox"> HIGH</label>
            <label><input id="px-critical" type="checkbox"> CRITICAL</label>
          </div>
          <button id="px-test" type="button">🔔 Activar / Probar</button>
          <div id="px-status">Configuración sólo del navegador.</div>
          <div class="px-legend">
            <b>WATCH 65–85</b>: tono suave<br>
            <b>HIGH 86–93</b>: doble campana + Pop-up<br>
            <b>CRITICAL 94–100</b>: alarma triple + Pop-up + Telegram
          </div>
        </div>
        <style>
          html,body{margin:0;background:transparent;font-family:Arial,sans-serif;color:#111}
          .px-audio-box{background:#d8d5c9;border:2px outset #f5f3eb;padding:9px;font-size:12px;line-height:1.35}
          .px-title{font-weight:800;margin-bottom:7px}
          .px-row{display:grid;grid-template-columns:58px 1fr auto;gap:5px;align-items:center;margin-top:6px}
          select,input[type=range]{width:100%}
          .px-levels{display:flex;justify-content:space-between;margin:8px 0 7px;gap:4px;font-size:11px}
          button{width:100%;padding:6px;background:#ece9d8;border:2px outset #fff;cursor:pointer;font-weight:700}
          button:active{border-style:inset}
          #px-status{margin-top:6px;font-size:10px;color:#333;text-align:center}
          .px-legend{margin-top:8px;padding:6px;background:#111923;color:#f6efd8;border:1px solid #65707a;font-size:10px}
        </style>
        <script>
        (function(){
          const KEY='pumpxiaAudioSettingsV83';
          const defaults={enabled:true,preset:'bells',volume:55,watch:true,high:true,critical:true};
          let cfg={...defaults};
          try{ cfg={...defaults,...JSON.parse(localStorage.getItem(KEY)||'{}')}; }catch(e){}
          const $=id=>document.getElementById(id);
          $('px-enabled').checked=!!cfg.enabled;
          $('px-preset').value=cfg.preset;
          $('px-volume').value=cfg.volume;
          $('px-volume-label').textContent=cfg.volume+'%';
          $('px-watch').checked=!!cfg.watch;
          $('px-high').checked=!!cfg.high;
          $('px-critical').checked=!!cfg.critical;
          function save(){
            cfg={enabled:$('px-enabled').checked,preset:$('px-preset').value,volume:Number($('px-volume').value),watch:$('px-watch').checked,high:$('px-high').checked,critical:$('px-critical').checked};
            localStorage.setItem(KEY,JSON.stringify(cfg));
            $('px-volume-label').textContent=cfg.volume+'%';
            $('px-status').textContent=cfg.enabled?'🔊 Sonido navegador activo':'🔇 Navegador silenciado';
          }
          ['px-enabled','px-preset','px-volume','px-watch','px-high','px-critical'].forEach(id=>$(id).addEventListener('input',save));
          function context(){
            const P=window.parent;
            if(!P.__pumpxiaAudioCtx){
              const AC=P.AudioContext||P.webkitAudioContext;
              P.__pumpxiaAudioCtx=new AC();
            }
            return P.__pumpxiaAudioCtx;
          }
          function tone(ctx,freq,start,dur,gain,type='sine'){
            const osc=ctx.createOscillator(), g=ctx.createGain();
            osc.type=type; osc.frequency.setValueAtTime(freq,start);
            g.gain.setValueAtTime(0.0001,start);
            g.gain.exponentialRampToValueAtTime(Math.max(0.001,gain),start+0.02);
            g.gain.exponentialRampToValueAtTime(0.0001,start+dur);
            osc.connect(g).connect(ctx.destination); osc.start(start); osc.stop(start+dur+0.03);
          }
          function play(level){
            save(); if(!cfg.enabled) return;
            const ctx=context(); ctx.resume();
            const now=ctx.currentTime+0.03, v=Math.max(0.01,cfg.volume/100)*0.20;
            const count=level==='CRITICAL'?3:(level==='HIGH'?2:1);
            for(let i=0;i<count;i++){
              const t=now+i*0.28;
              if(cfg.preset==='dingdong'){ tone(ctx,880,t,0.22,v,'sine'); tone(ctx,660,t+0.14,0.28,v*0.9,'sine'); }
              else if(cfg.preset==='digital'){ tone(ctx,740+i*110,t,0.13,v,'square'); tone(ctx,980+i*90,t+0.12,0.11,v*0.65,'square'); }
              else if(cfg.preset==='retro'){ tone(ctx,420+i*80,t,0.17,v,'sawtooth'); tone(ctx,620+i*100,t+0.10,0.19,v*0.65,'triangle'); }
              else { tone(ctx,1046.5,t,0.24,v,'sine'); tone(ctx,1318.5,t+0.10,0.30,v*0.75,'sine'); }
            }
            localStorage.setItem('pumpxiaAudioUnlockedV83','1');
            $('px-status').textContent='✅ Audio habilitado y probado';
          }
          $('px-test').addEventListener('click',()=>play('HIGH'));
          save();
        })();
        </script>
        """,
        height=330,
        scrolling=False,
    )


def install_extreme_browser_audio() -> None:
    """Reproduce una alerta Web Audio por radar nuevo, sin afectar Telegram."""
    payload = _read_json_file(RANKING_LATEST_FILE, {})
    if not isinstance(payload, dict):
        return
    rows = payload.get("rows", [])
    if not isinstance(rows, list) or not rows:
        return
    completed = str(payload.get("completed_at_utc", ""))
    events = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        score = int(row.get("reversal_score", 0) or 0)
        severity = str(row.get("severity", "WATCH") or "WATCH").upper()
        if score >= 94:
            severity = "CRITICAL"
        elif score >= 86:
            severity = "HIGH"
        elif score >= 65:
            severity = "WATCH"
        else:
            continue
        symbol = str(row.get("symbol", "N/D"))
        direction = str(row.get("direction", "WATCH"))
        events.append({
            "id": f"{completed}|{symbol}|{direction}|{severity}|{score}",
            "symbol": symbol,
            "direction": direction,
            "severity": severity,
            "score": score,
        })
    if not events:
        return
    events_json = json.dumps(events, ensure_ascii=False)
    components.html(
        f"""
        <script>
        (function(){{
          const events={events_json};
          const CFG_KEY='pumpxiaAudioSettingsV83', SEEN_KEY='pumpxiaAudioSeenV83';
          const defaults={{enabled:true,preset:'bells',volume:55,watch:true,high:true,critical:true}};
          let cfg={{...defaults}}; try{{cfg={{...defaults,...JSON.parse(localStorage.getItem(CFG_KEY)||'{{}}')}}}}catch(e){{}}
          let seen=[]; try{{seen=JSON.parse(localStorage.getItem(SEEN_KEY)||'[]')}}catch(e){{}}
          const unseen=events.filter(e=>!seen.includes(e.id));
          if(!unseen.length) return;
          const rank={{WATCH:1,HIGH:2,CRITICAL:3}};
          unseen.sort((a,b)=>(rank[b.severity]-rank[a.severity])||(b.score-a.score));
          const chosen=unseen[0];
          const enabled=cfg.enabled && cfg[chosen.severity.toLowerCase()];
          const unlocked=localStorage.getItem('pumpxiaAudioUnlockedV83')==='1';
          if(!enabled){{
            seen=[...seen,...unseen.map(e=>e.id)].slice(-300);
            localStorage.setItem(SEEN_KEY,JSON.stringify([...new Set(seen)]));
            return;
          }}
          if(!unlocked) return;
          const P=window.parent;
          if(!P.__pumpxiaAudioCtx){{ const AC=P.AudioContext||P.webkitAudioContext; P.__pumpxiaAudioCtx=new AC(); }}
          const ctx=P.__pumpxiaAudioCtx;
          function tone(freq,start,dur,gain,type='sine'){{
            const osc=ctx.createOscillator(), g=ctx.createGain(); osc.type=type; osc.frequency.setValueAtTime(freq,start);
            g.gain.setValueAtTime(0.0001,start); g.gain.exponentialRampToValueAtTime(Math.max(0.001,gain),start+0.02); g.gain.exponentialRampToValueAtTime(0.0001,start+dur);
            osc.connect(g).connect(ctx.destination); osc.start(start); osc.stop(start+dur+0.03);
          }}
          function play(){{
            ctx.resume(); const now=ctx.currentTime+0.04, v=Math.max(0.01,cfg.volume/100)*0.20;
            const count=chosen.severity==='CRITICAL'?3:(chosen.severity==='HIGH'?2:1);
            for(let i=0;i<count;i++){{
              const t=now+i*0.28;
              if(cfg.preset==='dingdong'){{tone(880,t,0.22,v);tone(660,t+0.14,0.28,v*0.9);}}
              else if(cfg.preset==='digital'){{tone(740+i*110,t,0.13,v,'square');tone(980+i*90,t+0.12,0.11,v*0.65,'square');}}
              else if(cfg.preset==='retro'){{tone(420+i*80,t,0.17,v,'sawtooth');tone(620+i*100,t+0.10,0.19,v*0.65,'triangle');}}
              else {{tone(1046.5,t,0.24,v);tone(1318.5,t+0.10,0.30,v*0.75);}}
            }}
            seen=[...seen,...unseen.map(e=>e.id)].slice(-300);
            localStorage.setItem(SEEN_KEY,JSON.stringify([...new Set(seen)]));
          }}
          play();
        }})();
        </script>
        """,
        height=0,
    )


def _ranking_time_arg(raw_utc: str) -> tuple[str, str]:
    """Devuelve fecha/hora ARG legible y el próximo slot HH:00/20/40."""
    tz = ZoneInfo("America/Argentina/Buenos_Aires")
    try:
        raw = str(raw_utc or "").strip().replace("Z", "+00:00")
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=ZoneInfo("UTC"))
        arg = dt.astimezone(tz)
    except Exception:
        arg = datetime.now(tz)
    now = datetime.now(tz)
    minute = now.minute
    if minute < 20:
        nxt = now.replace(minute=20, second=0, microsecond=0)
    elif minute < 40:
        nxt = now.replace(minute=40, second=0, microsecond=0)
    else:
        nxt = (now + timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)
    return arg.strftime("%d/%m/%Y %H:%M:%S ARG"), nxt.strftime("%H:%M ARG")


def _ranking_table(rows: list[dict], *, direction: str, group: str, min_score: int) -> pd.DataFrame:
    view = [
        x for x in rows
        if str(x.get("direction")) == direction
        and str(x.get("ranking_group")) == group
        and int(x.get("reversal_score", 0)) >= int(min_score)
    ]
    table: list[dict] = []
    for x in view:
        distance_label = (
            round(float(x.get("pullback_from_recent_high_pct", 0)), 2)
            if direction == "SHORT"
            else round(float(x.get("rebound_from_recent_low_pct", 0)), 2)
        )
        table.append({
            "Símbolo": f"{x.get('symbol')}.P",
            "Ranking": f"#{x.get('rank')} {group}",
            "Hora": _alert_time_arg(x),
            "24h %": round(float(x.get("change_24h", 0)), 2),
            "Retroceso/Rebote %": distance_label,
            "Reversal": int(x.get("reversal_score", 0)),
            "Continuación": int(x.get("continuation_score", 0)),
            "5m %": round(float(x.get("change_5m", 0)), 2),
            "15m %": round(float(x.get("change_15m", 0)), 2),
            "1h %": round(float(x.get("change_1h", 0)), 2),
            "RSI": round(float(x.get("rsi_14", 0)), 1),
            "Vol ratio": round(float(x.get("volume_ratio_5m", 0)), 2),
            "Estructura": x.get("structure"),
            "Severidad": x.get("severity"),
            "Motivos": x.get("reasons"),
        })
    return pd.DataFrame(table)


def render_ranking_context_page() -> None:
    payload = _read_json_file(RANKING_LATEST_FILE, {})
    opportunity_rows = payload.get("rows", []) if isinstance(payload, dict) else []
    candidate_rows = payload.get("candidate_rows", opportunity_rows) if isinstance(payload, dict) else []
    st.markdown("<h2>📊 Contexto Bitunix Rankings · Extreme Reversal</h2>", unsafe_allow_html=True)
    st.caption("Radar liviano HH:00 / HH:20 / HH:40 ARG. Los rankings priorizan; la estructura confirma. No abre operaciones.")
    st.markdown(
        """
        <div style="background:#111923;border:1px solid #53606b;padding:8px 12px;margin:6px 0 14px;color:#f5efdc;font-size:12px;">
          <b>🔔 Intensidad del radar:</b>&nbsp;
          <span style="color:#ffd34d"><b>WATCH 65–85</b></span> · panel + tono suave&nbsp;&nbsp;|&nbsp;&nbsp;
          <span style="color:#ff9c3d"><b>HIGH 86–93</b></span> · Pop-up global + doble campana&nbsp;&nbsp;|&nbsp;&nbsp;
          <span style="color:#ff4d68"><b>CRITICAL 94–100</b></span> · Pop-up + alarma triple + Telegram
        </div>
        """,
        unsafe_allow_html=True,
    )
    if not candidate_rows:
        st.warning("Todavía no existe data/ranking_context/latest.json. Ejecutá python app.py --ranking-once o dejá PumpXia v8.1 corriendo.")
        return

    completed_arg, next_radar = _ranking_time_arg(str(payload.get("completed_at_utc", "")))
    short_count = sum(1 for x in opportunity_rows if str(x.get("direction")) == "SHORT")
    long_count = sum(1 for x in opportunity_rows if str(x.get("direction")) == "LONG")
    popup_count = sum(1 for x in opportunity_rows if bool(x.get("popup")))
    critical_count = sum(1 for x in opportunity_rows if str(x.get("severity")) == "CRITICAL")

    # v8.4: cards compactas; las fechas/horas no usan st.metric para evitar truncado.
    completed_parts = str(completed_arg).replace(" ARG", "").split(" ", 1)
    completed_date = completed_parts[0] if completed_parts else "—"
    completed_time = completed_parts[1] if len(completed_parts) > 1 else "—"
    next_time = str(next_radar).replace(" ARG", "").strip() or "—"

    st.markdown(
        """
        <style>
        .px-ranking-mini-card {
            background:#d9d6cb;
            border:1px solid #8e8a80;
            min-height:86px;
            padding:9px 8px;
            display:flex;
            flex-direction:column;
            justify-content:center;
            align-items:center;
            text-align:center;
            overflow:hidden;
            box-sizing:border-box;
        }
        .px-ranking-mini-title {
            color:#111;
            font-size:12px;
            font-weight:800;
            line-height:1.1;
            margin-bottom:7px;
            white-space:normal;
        }
        .px-ranking-mini-main {
            color:#111;
            font-size:17px;
            font-weight:900;
            line-height:1.05;
            white-space:nowrap;
        }
        .px-ranking-mini-sub {
            color:#2f2f2f;
            font-size:9px;
            font-weight:700;
            line-height:1.15;
            margin-top:5px;
            white-space:normal;
        }
        </style>
        """,
        unsafe_allow_html=True,
    )

    c1, c2, c3, c4, c5, c6 = st.columns(6)
    c1.metric("SHORT potenciales", short_count)
    c2.metric("LONG potenciales", long_count)
    c3.metric("Pop-up", popup_count)
    c4.metric("Críticas", critical_count)
    with c5:
        st.markdown(
            f"""<div class="px-ranking-mini-card">
                  <div class="px-ranking-mini-title">Último radar</div>
                  <div class="px-ranking-mini-main">{completed_time}</div>
                  <div class="px-ranking-mini-sub">{completed_date} ARG</div>
                </div>""",
            unsafe_allow_html=True,
        )
    with c6:
        st.markdown(
            f"""<div class="px-ranking-mini-card">
                  <div class="px-ranking-mini-title">Próximo radar</div>
                  <div class="px-ranking-mini-main">{next_time}</div>
                  <div class="px-ranking-mini-sub">Radar liviano</div>
                </div>""",
            unsafe_allow_html=True,
        )

    min_score = st.slider("Reversal score mínimo", 0, 100, 65, 1, key="ranking_score_filter")

    st.markdown("### 🔴 Agotamiento de ganadoras · posibles SHORT")
    short_df = _ranking_table(candidate_rows, direction="SHORT", group="GAINERS", min_score=min_score)
    if short_df.empty:
        st.info(f"Ninguna ganadora con escenario SHORT y score ≥ {min_score}.")
    else:
        st.dataframe(short_df, use_container_width=True, hide_index=True, height=min(420, 70 + len(short_df) * 36))

    st.markdown("### 🟢 Capitulación de perdedoras · posibles LONG")
    long_df = _ranking_table(candidate_rows, direction="LONG", group="LOSERS", min_score=min_score)
    if long_df.empty:
        st.info(f"Ninguna perdedora con escenario LONG y score ≥ {min_score}.")
    else:
        st.dataframe(long_df, use_container_width=True, hide_index=True, height=min(420, 70 + len(long_df) * 36))

    with st.expander("📋 Todos los candidatos revisados", expanded=False):
        all_table = []
        for x in candidate_rows:
            all_table.append({
                "Símbolo": f"{x.get('symbol')}.P",
                "Ranking": f"#{x.get('rank')} {x.get('ranking_group')}",
                "Hora": _alert_time_arg(x),
                "24h %": round(float(x.get("change_24h", 0)), 2),
                "Escenario": x.get("direction"),
                "Reversal": int(x.get("reversal_score", 0)),
                "Continuación": int(x.get("continuation_score", 0)),
                "Estructura": x.get("structure"),
                "Severidad": x.get("severity"),
                "Motivos": x.get("reasons"),
            })
        st.dataframe(pd.DataFrame(all_table), use_container_width=True, hide_index=True, height=520)


CFG = load_yaml_config()

with st.sidebar:
    st.header("Filtros")
    trade_label, trade_color, trade_ready = current_autotrade_status(CFG)
    parts = trade_label.split(" · ")
    bot_txt = parts[0] if len(parts) > 0 else "Bot OFF"
    lg_txt = parts[1] if len(parts) > 1 else "LiveGuard OFF"
    mode_txt = parts[2] if len(parts) > 2 else "SIGNAL_ONLY"
    st.markdown(
        f"<div class='trade-status95'><div>Autotrade: <span class='{ 'on' if 'ON' in bot_txt else 'off' }'>{bot_txt}</span></div><div>LiveGuard: <span class='{ 'on' if 'ON' in lg_txt else 'off' }'>{lg_txt}</span></div><div>Modo: <b>{mode_txt}</b></div></div>",
        unsafe_allow_html=True,
    )

    with st.expander("📱 Comandos TLG", expanded=False):
        st.markdown("**Configuración recomendada DEFAULT**")
        st.code("/tp default\n/tpc 20 50 100\n/sl default\n/risk 1\n/palanca 7\n/settings", language=None)
        st.caption("IMPORTANTE: después de reemplazar app.py, reiniciá el listener con CTRL+C y python app.py --poll-telegram.")
        st.caption("/tp default: PumpXia calcula 1, 2 o 3 OBJ según pivots, FVG, liquidez, BOS y estructura. No usa 20/50/80%.")
        st.markdown("**Modos y seguridad**")
        st.code("/conectarbot\n/liveguard on\n/liveguard off\n/settings", language=None)
        st.markdown("**Modo manual fijo (sólo para pruebas)**")
        st.code("/tp 0.8 1.5 2.5\n/tpc 20 50 100\n/sl 2", language=None)

    with st.expander("📊 Estadísticas", expanded=False):
        show_trade_stats_page = st.checkbox("📈 Ver estadísticas TP/SL", value=False, help="Muestra gráficos y tablas desde data/technical_trades_events.csv.")
        show_pump_stats_page = st.checkbox("⏰ Ver estadísticas PumpPeak", value=False, help="Analiza horarios ARG, sesiones y ventanas donde aparecen los picos de pump.")

    with st.expander("🚨 Rankings y Reversals", expanded=False):
        show_ranking_context_page = st.checkbox("📊 Ver Contexto Bitunix Rankings", key="show_ranking_context_page")
        st.caption("Radar paralelo: HH:00 / HH:20 / HH:40 ARG. Gainers, losers, volumen, nuevos y agotamientos.")

    with st.expander("🔊 Sonidos del navegador", expanded=False):
        render_browser_audio_settings()
        st.caption("Silenciar aquí afecta únicamente este navegador. Telegram continúa funcionando normalmente.")

    with st.expander("🔄 Refresco", expanded=True):
        auto_refresh = st.checkbox("Auto-refresh dashboard", value=True)
        refresh_minutes = st.number_input("Refresco página", min_value=0, max_value=120, value=0, step=1, help="0 = refresco automático fijo a HH:12 ARG, además del evento de ciclo completo. Si ponés 5/20/60, refresca cada N minutos.")
        if int(refresh_minutes) == 0:
            refresh_seconds = 5
            st.caption("Refresco automático: al terminar el ciclo y respaldo fijo cada hora a HH:12 ARG.")
        else:
            refresh_seconds = int(refresh_minutes) * 60
            st.caption(f"Refresco automático: cada {int(refresh_minutes)} min.")
        latest_cycle_only = st.checkbox("Sólo último ciclo", value=True)

    with st.expander("🔎 Filtros básicos", expanded=True):
        search = st.text_input("Buscar símbolo", key="search_symbol")
        min_ratio = st.slider("Ratio mínimo", 0, 500, 0, 5, help="Filtra por aceleración de volumen. 100 equivale aproximadamente a volumen actual igual al promedio; 500 es volumen extremo.")
        min_volume = st.number_input("Volumen 24h mínimo USDT", min_value=0, value=0, step=10000, help="Filtra monedas con poco volumen diario. Ejemplo: 100000 muestra sólo pares con más de 100K USDT negociados en 24h.")

    with st.expander("🧱 Filtros de estado", expanded=True):
        tier_filter = st.multiselect(
            "Tier",
            ["TIER 3 · EXIT / SHORT", "TIER 2 · STRONG ACTIVITY", "TIER 1 · WATCH", "TIER 0 · MONITOR"],
            default=["TIER 3 · EXIT / SHORT", "TIER 2 · STRONG ACTIVITY", "TIER 1 · WATCH", "TIER 0 · MONITOR"],
        )
        side_filter = st.multiselect("Dirección visual", ["SHORT", "LONG", "WATCH"], default=["SHORT", "LONG", "WATCH"])
        entry_status_filter = st.multiselect("Estado entrada", ["LONG_CONFIRMED", "SHORT_CONFIRMED", "LONG_WATCH", "SHORT_WATCH", "LATE_ENTRY", "REJECTION_RISK", "WATCH"], default=["LONG_CONFIRMED", "SHORT_CONFIRMED", "LONG_WATCH", "SHORT_WATCH", "LATE_ENTRY", "REJECTION_RISK", "WATCH"])

    with st.expander("🧪 Filtros técnicos", expanded=False):
        min_confidence = st.slider("Confianza mínima", 0, 100, 0, 5, help="Filtra por confidence del motor técnico. 80+ empieza a ser exigente; 90+ es muy estricto.")
        rsi_min = st.number_input("RSI mínimo", min_value=0.0, max_value=100.0, value=0.0, step=1.0)
        rsi_max = st.number_input("RSI máximo", min_value=0.0, max_value=100.0, value=100.0, step=1.0)
        macd_filter = st.selectbox("MACD hist", ["Todos", "Positivo", "Negativo"], index=0)
        pump_peak_min = st.number_input("PumpPeak mínimo %", min_value=0.0, value=0.0, step=0.5, help="Ej: 50 muestra sólo símbolos con PumpPeak >= 50% en alguna ventana detectada.")
        session_filter = st.multiselect("Sesión PumpPeak", ["ASIA", "EUROPA", "EUROPA/NY", "NY", "ASIA PRE/ROTACIÓN", "N/D"], default=["ASIA", "EUROPA", "EUROPA/NY", "NY", "ASIA PRE/ROTACIÓN", "N/D"])

    with st.expander("⭐ Principales", expanded=False):
        include_majors = st.checkbox("Incluir principales siempre", value=True, help="Mantiene BTC/ETH/SOL/BNB/BCH visibles aunque no queden arriba por ranking.")
        majors_raw = st.text_input("Principales", value="BTCUSDT, ETHUSDT, SOLUSDT, BNBUSDT, BCHUSDT, XRPUSDT, ADAUSDT, DOGEUSDT, LINKUSDT, LTCUSDT, AVAXUSDT, DOTUSDT, TRXUSDT, PAXGUSDT, XAUTUSDT", help="Separados por coma. Se buscan dentro del CSV escaneado.")

    with st.expander("🖥️ Vista", expanded=False):
        top_n = st.slider("Cantidad de cards", 5, 150, 35, 5)
        show_detail_expanders = st.checkbox("Mostrar detalle técnico debajo de cada card", value=False, help="Abre un desplegable debajo de cada card con RSI, MACD, EMA, VWAP, BOS/CHoCH/FVG y PumpPeak.")


# Audio y Pop-up global antes de cualquier vista/st.stop().
install_extreme_browser_audio()
render_global_extreme_popup()

st.markdown("""
<div class="win-window">
  <div class="win-title">
    <span>🚀 PumpXia · Crypto Volume / Pump-Dump Radar</span>
    <span class="win-controls"><span class="win-ctl">_</span><span class="win-ctl">□</span><span class="win-ctl">×</span></span>
  </div>
</div>
""", unsafe_allow_html=True)

install_scan_completion_watcher(
    enabled=bool(auto_refresh),
    interval_seconds=int(refresh_seconds),
    refresh_minutes=int(refresh_minutes),
)

csv_path = latest_csv()
if not csv_path:
    st.warning("Todavía no hay auditoría. Corré primero: python app.py --once o dejá python app.py corriendo.")
    st.stop()

df_all = load_audit(csv_path)
if df_all.empty:
    st.warning("El CSV de auditoría está vacío.")
    st.stop()

df = select_latest_cycle(df_all) if latest_cycle_only else df_all.copy()

if "error" in df.columns:
    ok_df = df[df["error"].fillna("").astype(str).str.len() == 0].copy()
else:
    ok_df = df.copy()

ok_df["ratio_pct"] = ok_df.apply(ratio_pct, axis=1)
ok_df["activity_score"] = ok_df.apply(activity_score_calc, axis=1)
ok_df["tier"] = ok_df.apply(tier_label, axis=1)
ok_df["side_hint"] = ok_df.apply(side_hint, axis=1)
ok_df["side_reason"] = ok_df.apply(side_reason, axis=1)

if "symbol" in ok_df.columns:
    ok_df = ok_df.drop_duplicates(subset=["symbol"], keep="last").copy()

summary = {}
if SUMMARY_FILE.exists():
    try:
        summary = json.loads(SUMMARY_FILE.read_text(encoding="utf-8"))
    except Exception:
        summary = {}

csv_stat = csv_path.stat()
csv_dt = datetime.fromtimestamp(csv_stat.st_mtime)
csv_mtime = csv_dt.strftime("%Y-%m-%d %H:%M:%S")
csv_epoch_ms = int(csv_stat.st_mtime * 1000)
csv_age = human_age((datetime.now() - csv_dt).total_seconds())
cycle_label = "Último ciclo" if latest_cycle_only else "CSV completo"

st.markdown(f"""
<div class="summary-grid">
  <div class="summary-box"><div class="label">Modo vista</div><div class="value" style="font-size:1rem;">{cycle_label}</div></div>
  <div class="summary-box"><div class="label">Analizados</div><div class="value">{len(df)}</div></div>
  <div class="summary-box"><div class="label">OK</div><div class="value">{len(ok_df)}</div></div>
  <div class="summary-box"><div class="label">Errores</div><div class="value">{len(df) - len(ok_df)}</div></div>
  <div class="summary-box"><div class="label">Hora ARG en vivo</div><div class="value" style="font-size:1rem;"><span id="pumpxia-live-clock">--:--:--</span><br><span class="small" id="pumpxia-live-date">--/--/----</span></div></div>
  <div class="summary-box"><div class="label">Último scan completo</div><div class="value" style="font-size:1rem;">{csv_mtime}<br><span class="small" id="pumpxia-scan-age">{csv_age}</span></div></div>
  <div class="summary-box"><div class="label">Archivo</div><div class="value" style="font-size:1rem;">{csv_path.name}</div></div>
</div>
""", unsafe_allow_html=True)

trade_stats = trade_stats_for_today()
st.markdown(f"""
<div class="win-window"><div class="win-title">📌 Balance de señales · día ARG {trade_stats['day']}</div><div class="win-body">
  <div class="summary-grid-7">
    <div class="summary-box"><div class="label">Señales</div><div class="value">{trade_stats['alerts']}</div></div>
    <div class="summary-box"><div class="label">TP / Toques TP</div><div class="value">{trade_stats['tp']}</div></div>
    <div class="summary-box"><div class="label">SL / Toques SL</div><div class="value">{trade_stats['sl']}</div></div>
    <div class="summary-box"><div class="label">Ambiguas</div><div class="value">{trade_stats['ambiguous']}</div></div>
    <div class="summary-box"><div class="label">Sin toque</div><div class="value">{trade_stats['no_hit']}</div></div>
    <div class="summary-box"><div class="label">Abiertas</div><div class="value">{trade_stats['open']}</div></div>
    <div class="summary-box"><div class="label">Registro</div><div class="value" style="font-size:.82rem;">technical_trades_events.csv</div></div>
  </div>
</div></div>
""", unsafe_allow_html=True)

# Reloj ARG en vivo + antigüedad real del último CSV.
# Debe montarse ANTES de cualquier st.stop(), para que siga funcionando
# también dentro de las vistas de Estadísticas TP/SL y PumpPeak.
components.html(
    f"""
    <script>
    (function() {{
      const scanEpoch = {csv_epoch_ms};
      function fmtAge(seconds) {{
        seconds = Math.max(0, Math.floor(seconds));
        if (seconds < 60) return 'hace ' + seconds + 's';
        const minutes = Math.floor(seconds / 60);
        if (minutes < 60) return 'hace ' + minutes + 'm';
        const hours = Math.floor(minutes / 60);
        if (hours < 24) return 'hace ' + hours + 'h ' + (minutes % 60) + 'm';
        const days = Math.floor(hours / 24);
        return 'hace ' + days + 'd ' + (hours % 24) + 'h';
      }}
      function updatePumpXiaClock() {{
        const now = new Date();
        const timeText = new Intl.DateTimeFormat('es-AR', {{
          timeZone: 'America/Argentina/Buenos_Aires',
          hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false
        }}).format(now);
        const dateText = new Intl.DateTimeFormat('es-AR', {{
          timeZone: 'America/Argentina/Buenos_Aires',
          day: '2-digit', month: '2-digit', year: 'numeric'
        }}).format(now);
        const doc = window.parent.document;
        const clock = doc.getElementById('pumpxia-live-clock');
        const date = doc.getElementById('pumpxia-live-date');
        const age = doc.getElementById('pumpxia-scan-age');
        if (clock) clock.textContent = timeText;
        if (date) date.textContent = dateText + ' ARG';
        if (age) age.textContent = fmtAge((Date.now() - scanEpoch) / 1000);
      }}
      updatePumpXiaClock();
      setInterval(updatePumpXiaClock, 1000);
    }})();
    </script>
    """,
    height=0,
)

if show_ranking_context_page:
    render_ranking_context_page()
    st.stop()

if show_trade_stats_page:
    render_trade_stats_page()
    st.stop()

if show_pump_stats_page:
    render_pump_peak_stats_page(df_all)
    st.stop()

counts = ok_df["tier"].value_counts().to_dict()
side_counts = ok_df["side_hint"].value_counts().to_dict()

st.markdown("""
<div class="win-window"><div class="win-title">📊 Volume Alert Summary</div><div class="win-body">
""", unsafe_allow_html=True)
c1, c2, c3, c4, c5, c6, c7 = st.columns(7)
c1.metric("🔴 Pump Exit / Short", counts.get("TIER 3 · EXIT / SHORT", 0))
c2.metric("🔥 Pump Strong", counts.get("TIER 2 · STRONG ACTIVITY", 0))
c3.metric("🟡 Watch", counts.get("TIER 1 · WATCH", 0))
c4.metric("📊 Monitor", counts.get("TIER 0 · MONITOR", 0))
c5.metric("SHORT", side_counts.get("SHORT", 0))
c6.metric("LONG", side_counts.get("LONG", 0))
c7.metric("WATCH", side_counts.get("WATCH", 0))
st.markdown("</div></div>", unsafe_allow_html=True)

view = ok_df.copy()
base_for_pins = ok_df.copy()
if search:
    search_clean = search.upper().replace(".P", "").strip()
    view = view[view["symbol"].astype(str).str.upper().str.contains(search_clean, case=False, na=False)].copy()
    # Cuando el usuario busca un símbolo, el resultado buscado debe quedar primero.
    # En v4.2 las principales fijadas podían quedar arriba y empujar el resultado hacia abajo.
    if "symbol" in view.columns and not view.empty:
        view["_search_rank"] = view["symbol"].astype(str).str.upper().apply(
            lambda x: 0 if x == search_clean else (1 if x.startswith(search_clean) else 2)
        )
view = view[view["ratio_pct"] >= min_ratio]
if "quote_volume_24h" in view.columns:
    view = view[view["quote_volume_24h"].fillna(0) >= float(min_volume)]
view = view[view["tier"].isin(tier_filter)]
view = view[view["side_hint"].isin(side_filter)].copy()
if "entry_status" in view.columns:
    view = view[view["entry_status"].fillna("WATCH").astype(str).isin(entry_status_filter)].copy()
if "confidence" in view.columns:
    view = view[view["confidence"].fillna(0).astype(float) >= float(min_confidence)]
if "rsi_14" in view.columns:
    view = view[(view["rsi_14"].fillna(-1).astype(float) >= float(rsi_min)) & (view["rsi_14"].fillna(999).astype(float) <= float(rsi_max))]
if "macd_hist" in view.columns:
    if macd_filter == "Positivo":
        view = view[view["macd_hist"].fillna(0).astype(float) > 0]
    elif macd_filter == "Negativo":
        view = view[view["macd_hist"].fillna(0).astype(float) < 0]
if "pump_peak_pct" in view.columns:
    view = view[view["pump_peak_pct"].fillna(0).astype(float) >= float(pump_peak_min)]
if "pump_peak_session" in view.columns and session_filter:
    sess = view["pump_peak_session"].fillna("N/D").astype(str)
    view = view[sess.isin(session_filter)]

if search and "_search_rank" in view.columns:
    ranked = view.sort_values(["_search_rank", "activity_score"], ascending=[True, False]).drop(columns=["_search_rank"], errors="ignore").head(top_n)
    # Si hay búsqueda activa, no fijamos principales arriba: el símbolo buscado manda.
    view = ranked
else:
    ranked = view.sort_values("activity_score", ascending=False).head(top_n)
    if include_majors:
        pins = [x.strip().upper().replace(".P", "") for x in str(majors_raw).split(",") if x.strip()]
        if pins and "symbol" in base_for_pins.columns:
            pinned = base_for_pins[base_for_pins["symbol"].astype(str).str.upper().isin(pins)].copy()
            pinned["_pin_order"] = pinned["symbol"].astype(str).str.upper().map({sym: i for i, sym in enumerate(pins)})
            pinned = pinned.sort_values("_pin_order").drop(columns=["_pin_order"], errors="ignore")
            view = pd.concat([pinned, ranked], ignore_index=True).drop_duplicates(subset=["symbol"], keep="first")
        else:
            view = ranked
    else:
        view = ranked

st.markdown("<h2>🧭 Ranking de actividad</h2>", unsafe_allow_html=True)
if view.empty:
    st.warning("Sin resultados con estos filtros.")
else:
    for i, (_, row) in enumerate(view.iterrows(), start=1):
        card(row, i)
        manual_trade_controls(row, i, CFG)
        if show_detail_expanders:
            sym = str(row.get("symbol", "UNKNOWN"))
            with st.expander(f"🧠 Detalle técnico · {tv_symbol(sym)}", expanded=False):
                render_pumpxia_analyst(row)
                st.markdown("### Datos técnicos compactos")
                st.markdown(
                    f"""
**Dirección:** `{side_hint(row)}` · **Confianza:** `{safe_float(row.get('confidence'), 0):.0f}/100`  
**Razón:** {str(row.get('technical_reason', side_reason(row)))}  
**PumpPeak:** {str(row.get('pump_peak_note', 'N/D'))}  
**RSI:** `{safe_float(row.get('rsi_14'), 0):.2f}` · **MACD hist:** `{safe_float(row.get('macd_hist'), 0):.8f}`  
**VWAP:** `{price(row.get('vwap'))}` · **EMA10/55/200:** `{price(row.get('ema_10'))} / {price(row.get('ema_55'))} / {price(row.get('ema_200'))}` · **ADX:** `{safe_float(row.get('adx_14'), 0):.1f}`  
**Mechas:** superior `{safe_float(row.get('upper_wick_pct'), 0):.2f}%` · inferior `{safe_float(row.get('lower_wick_pct'), 0):.2f}%` · **Pullback high:** `{safe_float(row.get('pullback_from_high_pct'), 0):.2f}%`  
**SMC PumpXia:** zona `{row.get('smc_zone', 'N/D')}` · BOS `{row.get('smc_bos', 'NONE')}` · CHoCH `{row.get('smc_choch', 'NONE')}` · FVG `{row.get('smc_fvg', 'NONE')}` · sweep `{row.get('smc_sweep', 'NONE')}` · late `{row.get('smc_late_entry', False)}` · rechazo `{row.get('smc_rejection_risk', False)}`  
**Entry Confirmation:** `{row.get('entry_status', 'WATCH')}` · score `{safe_float(row.get('entry_score'), 0):.0f}/100`  
**Motivo entrada:** {row.get('entry_reason', 'N/D')}  
**Bloqueos:** {safe_display_text(row.get('entry_blockers'), 'Ninguna')}
"""
                )

with st.expander("Ver tabla cruda"):
    visible_cols = [c for c in [
        "cycle_id", "timestamp_utc", "symbol", "last_price", "change_5m", "change_15m", "change_1h", "change_24h",
        "quote_volume_24h", "ratio_pct", "volume_ratio_5m", "volume_ratio_15m", "activity_score",
        "side_hint", "side_reason", "direction", "confidence", "technical_reason", "pump_peak_pct", "pump_peak_window", "pump_peak_time_arg", "pump_peak_session", "pump_peak_note", "rsi_14", "macd_hist",
        "ema_9", "ema_21", "ema_200", "vwap", "upper_wick_pct", "lower_wick_pct",
        "pullback_from_high_pct", "bos_bullish", "bos_bearish", "choch_bullish", "choch_bearish",
        "fvg_bullish", "fvg_bearish", "volume_exhaustion", "pump_score", "exhaustion_score",
        "structure_score", "long_votes", "short_votes", "spread_percent", "depth_usdt", "short_score", "tier",
        "smc_trend", "smc_setup", "smc_quality_score", "smc_alignment_score", "smc_protected_high", "smc_protected_low",
        "smc_last_swing_high", "smc_last_swing_low", "smc_bos_level", "smc_choch_level", "smc_fvg_state",
        "smc_fvg_low", "smc_fvg_high", "smc_fvg_distance_pct", "smc_fvg_age", "smc_sweep_strength", "smc_thesis",
        "entry_grade", "entry_smc_score", "entry_market_score", "entry_risk_penalty", "objective_model", "objective_count",
        "objective_quality", "objective_note", "blocked_reasons", "error"
    ] if c in ok_df.columns]
    raw = ok_df.sort_values("activity_score", ascending=False)
    st.dataframe(raw[visible_cols], use_container_width=True, height=450)

st.caption(f"Último scan completo: {csv_mtime} · Archivo: {csv_path.name} · El reloj superior se actualiza en tiempo real y el dashboard refresca al detectar el marcador de ciclo completo.")
