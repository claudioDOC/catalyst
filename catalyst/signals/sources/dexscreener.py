from __future__ import annotations

import httpx

from ..base import RawEvent, SignalSource

# DexScreener public API. We pull pairs that are 1) trending or 2) recently boosted.
# Both lists move fast on Solana, which is Module B's primary hunting ground.
# Free, no auth, rate-limited but generous.
_BOOSTS_LATEST = "https://api.dexscreener.com/token-boosts/latest/v1"
_TRENDING = "https://api.dexscreener.com/token-profiles/latest/v1"


class DexScreener(SignalSource):
    name = "dexscreener"
    poll_interval_s = 20.0

    def __init__(self, chains: tuple[str, ...] = ("solana", "base")) -> None:
        self.chains = set(chains)
        self._client = httpx.Client(timeout=10.0)

    def fetch(self) -> list[RawEvent]:
        out: list[RawEvent] = []
        for url, kind in ((_BOOSTS_LATEST, "boost"), (_TRENDING, "profile")):
            try:
                r = self._client.get(url)
                r.raise_for_status()
                items = r.json()
            except Exception:
                continue
            if not isinstance(items, list):
                continue
            for it in items:
                chain = (it.get("chainId") or "").lower()
                if self.chains and chain not in self.chains:
                    continue
                token_addr = it.get("tokenAddress") or ""
                if not token_addr:
                    continue
                # source_id is chain+addr+kind so the same token can appear in both
                # lists and we keep one record per (kind, token)
                sid = f"{chain}:{token_addr}:{kind}"
                title = f"DexScreener {kind} {chain}: {token_addr[:10]}..."
                url_field = it.get("url") or f"https://dexscreener.com/{chain}/{token_addr}"
                out.append(RawEvent(
                    source=self.name,
                    source_id=sid,
                    title=title,
                    body=(it.get("description") or "")[:1000],
                    url=url_field,
                    raw=it,
                ))
        return out
