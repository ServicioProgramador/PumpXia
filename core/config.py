from pathlib import Path
from typing import Any, Dict, List
import yaml
from dotenv import load_dotenv
import os


def _split_ids(value: str) -> List[str]:
    return [x.strip() for x in (value or "").replace(";", ",").split(",") if x.strip()]


def load_config(path: str = "config.yaml") -> Dict[str, Any]:
    load_dotenv()
    cfg_path = Path(path)
    if not cfg_path.exists():
        raise FileNotFoundError(f"No existe {path}")
    with cfg_path.open("r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    cfg["env"] = {
        "TELEGRAM_BOT_TOKEN": os.getenv("TELEGRAM_BOT_TOKEN", ""),
        "TELEGRAM_CHAT_ID": os.getenv("TELEGRAM_CHAT_ID", ""),
        "TELEGRAM_CHAT_IDS": _split_ids(os.getenv("TELEGRAM_CHAT_IDS", "")),
        "BITUNIX_API_KEY": os.getenv("BITUNIX_API_KEY", ""),
        "BITUNIX_API_SECRET": os.getenv("BITUNIX_API_SECRET", ""),
    }
    return cfg
