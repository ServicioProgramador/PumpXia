from __future__ import annotations

import csv
import json
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional


@dataclass
class AuditRow:
    timestamp_utc: str
    cycle_id: str
    index: int
    total: int
    symbol: str
    status: str
    last_price: float = 0.0
    change_5m: float = 0.0
    change_15m: float = 0.0
    change_1h: float = 0.0
    change_24h: float = 0.0
    quote_volume_24h: float = 0.0
    volume_ratio_5m: float = 0.0
    volume_ratio_15m: float = 0.0
    spread_percent: float = 0.0
    depth_usdt: float = 0.0
    severity: str = "NONE"
    signal_type: str = "NONE"
    short_score: int = 0
    actionable: bool = False
    blocked_reasons: str = ""
    error: str = ""
    rsi_14: float = 50.0
    macd: float = 0.0
    macd_signal: float = 0.0
    macd_hist: float = 0.0
    ema_9: float = 0.0
    ema_21: float = 0.0
    ema_10: float = 0.0
    ema_55: float = 0.0
    ema_200: float = 0.0
    adx_14: float = 0.0
    vwap: float = 0.0
    price_vs_vwap_pct: float = 0.0
    price_vs_ema9_pct: float = 0.0
    upper_wick_pct: float = 0.0
    lower_wick_pct: float = 0.0
    pullback_from_high_pct: float = 0.0
    breakout_high: bool = False
    breakdown_low: bool = False
    bos_bullish: bool = False
    bos_bearish: bool = False
    choch_bullish: bool = False
    choch_bearish: bool = False
    fvg_bullish: bool = False
    fvg_bearish: bool = False
    liquidity_sweep_high: bool = False
    liquidity_sweep_low: bool = False
    volume_exhaustion: bool = False
    structure_label: str = "RANGO"
    pump_score: int = 0
    exhaustion_score: int = 0
    structure_score: int = 0
    long_votes: int = 0
    short_votes: int = 0
    direction: str = "WATCH"
    confidence: int = 0
    technical_reason: str = ""
    pump_peak_pct: float = 0.0
    pump_peak_window: str = "N/D"
    pump_peak_time_utc: str = ""
    pump_peak_time_arg: str = ""
    pump_peak_session: str = "N/D"
    pump_peak_note: str = ""
    smc_structure: str = "RANGO"
    smc_bos: str = "NONE"
    smc_choch: str = "NONE"
    smc_fvg: str = "NONE"
    smc_sweep: str = "NONE"
    smc_zone: str = "MID"
    smc_near_resistance: bool = False
    smc_near_support: bool = False
    smc_late_entry: bool = False
    smc_rejection_risk: bool = False
    smc_resistance_distance_pct: float = 0.0
    smc_support_distance_pct: float = 0.0
    smc_premium_discount_pct: float = 50.0
    smc_reason: str = ""
    # v9.0 SMC auditable
    smc_trend: str = "RANGE"
    smc_setup: str = "NONE"
    smc_quality_score: int = 0
    smc_alignment_score: int = 0
    smc_protected_high: float = 0.0
    smc_protected_low: float = 0.0
    smc_last_swing_high: float = 0.0
    smc_last_swing_low: float = 0.0
    smc_bos_level: float = 0.0
    smc_choch_level: float = 0.0
    smc_fvg_state: str = "NONE"
    smc_fvg_low: float = 0.0
    smc_fvg_high: float = 0.0
    smc_fvg_distance_pct: float = 0.0
    smc_fvg_age: int = 0
    smc_sweep_strength: float = 0.0
    smc_thesis: str = ""
    # v10 SMC: ATR, sweep multi-vela, order blocks, EQH/EQL, displacement,
    # niveles operables validados.
    smc_atr_pct: float = 0.0
    smc_sweep_age: int = 0
    smc_sweep_reclaimed: bool = False
    smc_displacement: str = "NONE"
    smc_displacement_strength: float = 0.0
    smc_ob_direction: str = "NONE"
    smc_ob_low: float = 0.0
    smc_ob_high: float = 0.0
    smc_ob_state: str = "NONE"
    smc_ob_distance_pct: float = 0.0
    smc_ob_age: int = 0
    smc_eq_highs: bool = False
    smc_eq_lows: bool = False
    smc_eqh_level: float = 0.0
    smc_eql_level: float = 0.0
    smc_invalidation_level: float = 0.0
    smc_trigger_level: float = 0.0
    entry_status: str = "WATCH"
    entry_confirmed: bool = False
    entry_score: int = 0
    entry_reason: str = ""
    entry_blockers: str = ""
    entry_grade: str = "D"
    entry_smc_score: int = 0
    entry_market_score: int = 0
    entry_risk_penalty: int = 0
    objective_model: str = "NONE"
    objective_count: int = 0
    obj1: float = 0.0
    obj2: float = 0.0
    obj3: float = 0.0
    obj1_reason: str = ""
    obj2_reason: str = ""
    obj3_reason: str = ""
    objective_sl: float = 0.0
    objective_sl_pct: float = 0.0
    objective_auto_leverage: int = 0
    objective_quality: int = 0
    objective_note: str = ""


class ScanAudit:
    def __init__(self, base_dir: str | Path = "data/scan_audit"):
        self.base_dir = Path(base_dir)
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self.last_scan_path = Path("data/last_scan_summary.json")
        self.last_scan_path.parent.mkdir(parents=True, exist_ok=True)

    def csv_path(self) -> Path:
        return self.base_dir / f"{datetime.utcnow().strftime('%Y-%m-%d')}_scan.csv"

    def append(self, row: AuditRow) -> None:
        path = self.csv_path()
        payload = asdict(row)
        fieldnames = list(payload.keys())
        exists = path.exists()
        if exists:
            try:
                with path.open("r", newline="", encoding="utf-8") as rf:
                    header = next(csv.reader(rf), [])
                if header != fieldnames:
                    # No se pierde el archivo histórico: se guarda con timestamp.
                    stamp = datetime.utcnow().strftime("%Y%m%d_%H%M%S")
                    backup = path.with_name(f"{path.stem}_pre_v9_{stamp}{path.suffix}")
                    path.replace(backup)
                    exists = False
            except Exception:
                exists = False
        with path.open("a", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            if not exists:
                writer.writeheader()
            writer.writerow(payload)

    def write_summary(self, summary: Dict[str, Any]) -> None:
        self.last_scan_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

    def read_summary(self) -> Optional[Dict[str, Any]]:
        if not self.last_scan_path.exists():
            return None
        try:
            return json.loads(self.last_scan_path.read_text(encoding="utf-8"))
        except Exception:
            return None

    def tail(self, n: int = 20) -> List[Dict[str, str]]:
        path = self.csv_path()
        if not path.exists():
            return []
        with path.open("r", newline="", encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
        return rows[-max(1, int(n)):]
