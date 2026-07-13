from __future__ import annotations

from typing import List

from core.bitunix_client import BitunixClient


class SymbolScanner:
    def __init__(self, client: BitunixClient, cfg: dict):
        self.client = client
        self.cfg = cfg

    def get_symbols(self) -> List[str]:
        bcfg = self.cfg.get("bitunix", {})
        mode = str(bcfg.get("symbols_mode", "ALL")).upper()
        quote = str(self.cfg.get("app", {}).get("quote", "USDT")).upper()
        watchlist = [s.upper() for s in bcfg.get("watchlist", []) if str(s).upper().endswith(quote)]
        priority = [s.upper() for s in bcfg.get("priority_watchlist", watchlist) if str(s).upper().endswith(quote)]

        if mode == "WATCHLIST":
            return self._unique(watchlist)

        all_symbols = [s for s in self.client.get_open_usdt_symbols() if s.endswith(quote)]

        if mode == "HYBRID":
            max_extra = int(bcfg.get("max_extra_symbols", 250))
            extra = [s for s in all_symbols if s not in set(priority)][:max_extra]
            return self._unique(priority + extra)

        return self._unique(all_symbols)

    @staticmethod
    def _unique(items: List[str]) -> List[str]:
        seen = set()
        out: List[str] = []
        for item in items:
            if item not in seen:
                seen.add(item)
                out.append(item)
        return out
