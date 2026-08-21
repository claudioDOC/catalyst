from __future__ import annotations

import time
from dataclasses import dataclass

import httpx

# DexScreener detail endpoints (no auth needed).
# Token endpoint returns all pairs for a token address — we use the deepest one.
_TOKEN_URL = "https://api.dexscreener.com/latest/dex/tokens/"


@dataclass
class TokenInfo:
    chain: str
    token_address: str
    symbol: str
    name: str
    pair_address: str
    price_usd: float
    liquidity_usd: float
    volume_h24_usd: float
    fdv_usd: float
    pair_created_ms: int
    age_minutes: float
    socials: dict      # {"twitter": "...", "telegram": "..."}
    websites: list[str]
    buys_h1: int
    sells_h1: int
    # Price change in % over the window (DexScreener `priceChange`). These are
    # the anti-chase inputs: a token at +150% h1 is a vertical candle we'd be
    # buying the top of. Default 0.0 when the API omits the field.
    chg_m5: float = 0.0
    chg_h1: float = 0.0
    chg_h6: float = 0.0
    chg_h24: float = 0.0
    # Token price in the pair's NATIVE quote (SOL on solana pairs). Rides along
    # free in every DexScreener response; price_usd/price_native = SOL/USD,
    # which Module B's live path needs to size PumpPortal buys in SOL.
    price_native: float = 0.0

    @property
    def native_usd(self) -> float | None:
        """USD price of the chain's native token (SOL), derived from this pair.
        None when the pair data can't support the division."""
        if self.price_native > 0 and self.price_usd > 0:
            return self.price_usd / self.price_native
        return None

    def is_fresh(self, max_age_hours: float = 24.0) -> bool:
        return self.age_minutes <= max_age_hours * 60


class DexInfoClient:
    """Cheap shared client for DexScreener detail lookups. Caches recent lookups
    to avoid hammering on the same token across modules."""

    def __init__(self, ttl_seconds: float = 30.0) -> None:
        self._client = httpx.Client(timeout=10.0)
        self._cache: dict[str, tuple[float, TokenInfo | None]] = {}
        self.ttl = ttl_seconds

    def get_token(self, chain: str, token_address: str) -> TokenInfo | None:
        key = f"{chain}:{token_address}"
        hit = self._cache.get(key)
        now = time.time()
        if hit and now - hit[0] < self.ttl:
            return hit[1]
        info = self._fetch(chain, token_address)
        self._cache[key] = (now, info)
        return info

    def _fetch(self, chain: str, token_address: str) -> TokenInfo | None:
        try:
            r = self._client.get(_TOKEN_URL + token_address)
            r.raise_for_status()
            data = r.json()
        except Exception:
            return None
        pairs = (data or {}).get("pairs") or []
        # Keep only pairs on the right chain
        pairs = [p for p in pairs if (p.get("chainId") or "").lower() == chain.lower()]
        if not pairs:
            return None
        # Use the deepest pair (highest liquidity in USD)
        def liq(p): return float((p.get("liquidity") or {}).get("usd") or 0)
        pairs.sort(key=liq, reverse=True)
        p = pairs[0]
        base = p.get("baseToken") or {}
        info_block = p.get("info") or {}
        socials_raw = info_block.get("socials") or []
        socials = {s.get("type", "?"): s.get("url", "") for s in socials_raw if isinstance(s, dict)}
        websites = [w.get("url", "") for w in (info_block.get("websites") or []) if isinstance(w, dict)]
        created_ms = int(p.get("pairCreatedAt") or 0)
        age_min = (time.time() * 1000 - created_ms) / 60000.0 if created_ms else 0.0
        txns_h1 = (p.get("txns") or {}).get("h1") or {}
        chg = p.get("priceChange") or {}
        def _chg(k):
            try: return float(chg.get(k) or 0)
            except (TypeError, ValueError): return 0.0
        try:
            return TokenInfo(
                chain=p.get("chainId") or chain,
                token_address=token_address,
                symbol=base.get("symbol") or "",
                name=base.get("name") or "",
                pair_address=p.get("pairAddress") or "",
                price_usd=float(p.get("priceUsd") or 0),
                liquidity_usd=liq(p),
                volume_h24_usd=float((p.get("volume") or {}).get("h24") or 0),
                fdv_usd=float(p.get("fdv") or 0),
                pair_created_ms=created_ms,
                age_minutes=max(0.0, age_min),
                socials=socials,
                websites=websites,
                buys_h1=int(txns_h1.get("buys") or 0),
                sells_h1=int(txns_h1.get("sells") or 0),
                chg_m5=_chg("m5"), chg_h1=_chg("h1"),
                chg_h6=_chg("h6"), chg_h24=_chg("h24"),
                price_native=float(p.get("priceNative") or 0),
            )
        except (TypeError, ValueError):
            return None
