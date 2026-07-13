from __future__ import annotations

import hashlib
import json
import os
import time
import uuid
from dataclasses import dataclass
from typing import Any, Dict, Optional
from urllib.parse import urlencode

import requests
from dotenv import load_dotenv




@dataclass
class BitunixAccountSnapshot:
    margin_coin: str
    available: float
    frozen: float
    margin: float
    transfer: float
    cross_unrealized_pnl: float
    isolation_unrealized_pnl: float
    bonus: float
    position_mode: str
    raw: Dict[str, Any]

    @property
    def unrealized_pnl(self) -> float:
        return self.cross_unrealized_pnl + self.isolation_unrealized_pnl

    @property
    def equity_estimate(self) -> float:
        return self.available + self.frozen + self.margin + self.unrealized_pnl

@dataclass
class BitunixPrivateConfig:
    base_url: str = "https://fapi.bitunix.com"
    api_key: str = ""
    api_secret: str = ""
    timeout: int = 10


class BitunixPrivateClient:
    """Cliente privado mínimo para Bitunix Futures.

    Firma oficial: sign = SHA256(SHA256(nonce + timestamp + apiKey + queryParams + body) + secretKey)
    El body se envía compacto y exactamente igual al usado para firmar.
    """

    def __init__(self, cfg: BitunixPrivateConfig):
        self.base_url = (cfg.base_url or "https://fapi.bitunix.com").rstrip("/")
        self.api_key = (cfg.api_key or "").strip()
        self.api_secret = (cfg.api_secret or "").strip()
        self.timeout = int(cfg.timeout or 10)
        if not self.api_key or not self.api_secret:
            raise RuntimeError("Faltan BITUNIX_API_KEY / BITUNIX_API_SECRET en .env")

    @classmethod
    def from_env(cls, base_url: str = "https://fapi.bitunix.com", timeout: int = 10) -> "BitunixPrivateClient":
        load_dotenv()
        api_key = os.getenv("BITUNIX_API_KEY") or os.getenv("BITUNIX_KEY") or os.getenv("BITUNIX_ACCESS_KEY") or ""
        api_secret = os.getenv("BITUNIX_API_SECRET") or os.getenv("BITUNIX_SECRET") or os.getenv("BITUNIX_SECRET_KEY") or ""
        base_url = os.getenv("BITUNIX_BASE_URL") or base_url or "https://fapi.bitunix.com"
        return cls(BitunixPrivateConfig(base_url=base_url, api_key=api_key, api_secret=api_secret, timeout=timeout))

    @staticmethod
    def _sha256(text: str) -> str:
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    @staticmethod
    def _compact_json(data: Optional[Dict[str, Any]]) -> str:
        if not data:
            return ""
        return json.dumps(data, separators=(",", ":"), ensure_ascii=False)

    @staticmethod
    def _query_string(params: Optional[Dict[str, Any]]) -> str:
        if not params:
            return ""
        items = sorted((str(k), str(v)) for k, v in params.items() if v is not None)
        return "".join(k + v for k, v in items)

    def _headers(self, query_params: Optional[Dict[str, Any]] = None, body: Optional[Dict[str, Any]] = None) -> tuple[Dict[str, str], str]:
        nonce = uuid.uuid4().hex
        timestamp = str(int(time.time() * 1000))
        query_s = self._query_string(query_params)
        body_s = self._compact_json(body)
        digest = self._sha256(nonce + timestamp + self.api_key + query_s + body_s)
        sign = self._sha256(digest + self.api_secret)
        return {
            "api-key": self.api_key,
            "nonce": nonce,
            "timestamp": timestamp,
            "sign": sign,
            "language": "en-US",
            "Content-Type": "application/json",
        }, body_s

    def _request(self, method: str, path: str, params: Optional[Dict[str, Any]] = None, body: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        headers, body_s = self._headers(params, body)
        url = self.base_url + path
        if params:
            url += "?" + urlencode(params)
        if method.upper() == "GET":
            r = requests.get(url, headers=headers, timeout=self.timeout)
        else:
            r = requests.post(url, headers=headers, data=body_s, timeout=self.timeout)
        try:
            payload = r.json()
        except Exception:
            raise RuntimeError(f"Bitunix HTTP {r.status_code}: {r.text[:300]}")
        if not r.ok:
            raise RuntimeError(f"Bitunix HTTP {r.status_code}: {payload}")
        code = payload.get("code")
        if str(code) not in {"0", "200", "None"} and code not in (0, None):
            raise RuntimeError(f"Bitunix error: {payload}")
        return payload

    def get_account(self, margin_coin: str = "USDT") -> Dict[str, Any]:
        return self._request("GET", "/api/v1/futures/account", params={"marginCoin": margin_coin})

    @staticmethod
    def _as_float(value: Any, default: float = 0.0) -> float:
        try:
            return float(value)
        except (TypeError, ValueError):
            return default

    def get_account_snapshot(self, margin_coin: str = "USDT") -> BitunixAccountSnapshot:
        payload = self.get_account(margin_coin)
        data = payload.get("data") if isinstance(payload, dict) else None
        if isinstance(data, list):
            account = data[0] if data else {}
        elif isinstance(data, dict):
            account = data
        else:
            account = {}
        if not isinstance(account, dict) or not account:
            raise RuntimeError(f"Bitunix no devolvió datos de cuenta válidos: {payload}")
        available = self._as_float(account.get("available"), -1.0)
        if available < 0:
            raise RuntimeError(f"Bitunix no devolvió balance disponible válido: {payload}")
        return BitunixAccountSnapshot(
            margin_coin=str(account.get("marginCoin") or margin_coin),
            available=available,
            frozen=self._as_float(account.get("frozen")),
            margin=self._as_float(account.get("margin")),
            transfer=self._as_float(account.get("transfer")),
            cross_unrealized_pnl=self._as_float(account.get("crossUnrealizedPNL")),
            isolation_unrealized_pnl=self._as_float(account.get("isolationUnrealizedPNL")),
            bonus=self._as_float(account.get("bonus")),
            position_mode=str(account.get("positionMode") or ""),
            raw=payload,
        )

    def get_leverage_margin_mode(self, symbol: str, margin_coin: str = "USDT") -> Dict[str, Any]:
        return self._request("GET", "/api/v1/futures/account/get_leverage_margin_mode", params={"symbol": symbol, "marginCoin": margin_coin})

    def change_leverage(self, symbol: str, leverage: int, margin_coin: str = "USDT") -> Dict[str, Any]:
        return self._request("POST", "/api/v1/futures/account/change_leverage", body={"symbol": symbol, "leverage": int(leverage), "marginCoin": margin_coin})

    def place_order(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        return self._request("POST", "/api/v1/futures/trade/place_order", body=payload)

    def get_trading_pairs(self, symbols: str) -> Dict[str, Any]:
        return self._request("GET", "/api/v1/futures/market/trading_pairs", params={"symbols": symbols})

    def place_position_tpsl(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        return self._request("POST", "/api/v1/futures/tpsl/position/place_order", body=payload)

    def private_self_test(self, symbol: str = "BTCUSDT", margin_coin: str = "USDT") -> Dict[str, Any]:
        account = self.get_account(margin_coin)
        lev = self.get_leverage_margin_mode(symbol.upper().replace(".P", ""), margin_coin)
        return {"ok": True, "account": account, "leverage_margin_mode": lev, "symbol": symbol.upper().replace(".P", ""), "marginCoin": margin_coin}
