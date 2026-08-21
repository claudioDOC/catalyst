from __future__ import annotations

import httpx

from ..base import RawEvent, SignalSource

# GeckoTerminal trending pools (2026-06-19). Added because the DexScreener boost
# feed is structurally a thin fresh-token stream (sampled live: median liquidity
# ~$1.7k, nothing above $100k) — it can't surface the deeper, already-traded
# tokens where real survivors live. trending_pools is ACTIVITY-ranked, not
# pay-to-promote: a live sample showed median liquidity ~$84k with 9/20 pools
# above $100k. This feeds Module B's forensics+STRONG funnel much better raw
# material. (new_pools is just as thin as boosts — deliberately not used.)
#
# Free, no key. Emits Module-B-shaped events: raw carries chainId + tokenAddress
# so Module B consumes them exactly like dexscreener events.
_URL = "https://api.geckoterminal.com/api/v2/networks/solana/trending_pools"
_CHAIN = "solana"
_PREFIX = f"{_CHAIN}_"


class GeckoTerminalTrending(SignalSource):
    name = "geckoterminal_trending"
    poll_interval_s = 30.0   # free tier allows ~30/min; 2/min is safe

    def __init__(self) -> None:
        self._client = httpx.Client(timeout=20.0, headers={"accept": "application/json"})

    def fetch(self) -> list[RawEvent]:
        try:
            r = self._client.get(_URL, params={"page": 1})
            if r.status_code != 200:
                return []
            data = r.json().get("data") or []
        except Exception:
            return []
        out: list[RawEvent] = []
        for pool in data:
            attrs = pool.get("attributes") or {}
            rel = (pool.get("relationships") or {}).get("base_token") or {}
            base_id = ((rel.get("data") or {}).get("id")) or ""
            if not base_id.startswith(_PREFIX):
                continue
            mint = base_id[len(_PREFIX):]
            if not mint:
                continue
            name = attrs.get("name") or mint
            reserve = attrs.get("reserve_in_usd")
            # Dedup key is the MINT (not the pool) so re-seeing a token across
            # polls collapses to one event via the DB UNIQUE(source, source_id).
            out.append(RawEvent(
                source=self.name,
                source_id=mint,
                title=f"GeckoTerminal trending: {name} (liq ${reserve})",
                body=f"Trending Solana pool {name}, reserve_usd={reserve}",
                url=f"https://www.geckoterminal.com/solana/pools/{attrs.get('address','')}",
                # chainId + tokenAddress mirror the dexscreener shape Module B reads.
                raw={"chainId": _CHAIN, "tokenAddress": mint,
                     "source_detail": "geckoterminal_trending",
                     "reserve_in_usd": reserve, "name": name},
            ))
        return out
