from __future__ import annotations

import httpx

from ..base import RawEvent, SignalSource

# Coinbase Exchange public products endpoint (2026-06-12). Replaces the dead
# coinbase_blog source: the Medium feed it polled was abandoned by Coinbase in
# Sept 2022 and can never fire again. This endpoint is the exchange's actual
# trading-pair list — a product id appearing here IS the listing, no blog-post
# parsing or Cloudflare games needed. New pairs typically appear in post-only /
# trading-disabled state shortly before trading opens, which is exactly the
# early window the sniper wants.
_URL = "https://api.exchange.coinbase.com/products"


class CoinbaseProducts(SignalSource):
    name = "coinbase_products"
    poll_interval_s = 30.0

    def __init__(self) -> None:
        self._client = httpx.Client(timeout=15.0)
        # Baseline on the first successful fetch: emit nothing, just record the
        # ~800 existing products. Otherwise every boot floods the classifier
        # with centuries-old "listings". In-memory by design — after a restart
        # the first poll re-baselines and the DB UNIQUE(source, source_id)
        # constraint dedups anything we'd re-emit.
        self._known: set[str] | None = None
        # Per base asset, the set of product ids currently tradeable (status
        # "online"). Coinbase KEEPS delisted products in the feed flagged
        # status="delisted"/trading_disabled=true, so a delisting is an
        # observed online->delisted transition — no disappearance heuristic,
        # and a truncated API response can therefore never fabricate one.
        #
        # Emitted only when an asset's LAST online pair goes dark, never per
        # pair: Coinbase products are pairs (SUSHI-BTC), and single-pair
        # pruning is routine ops while the asset keeps trading. Shorting that
        # is exactly how trade 178 (Binance "delist 7 spot pairs incl APT/BTC")
        # went wrong. Full-asset delisting is the real Module D signal.
        self._online_by_base: dict[str, set[str]] | None = None

    def fetch(self) -> list[RawEvent]:
        try:
            r = self._client.get(_URL)
            if r.status_code != 200:
                return []
            products = r.json()
        except Exception:
            return []
        if not isinstance(products, list) or not products:
            return []
        current = {p.get("id") for p in products if isinstance(p, dict) and p.get("id")}
        # Tradeable-now map, per base asset.
        online_by_base: dict[str, set[str]] = {}
        seen_bases: set[str] = set()
        for p in products:
            if not isinstance(p, dict) or not p.get("id"):
                continue
            base = p.get("base_currency") or ""
            if not base:
                continue
            seen_bases.add(base)
            if p.get("status") == "online" and not p.get("trading_disabled"):
                online_by_base.setdefault(base, set()).add(p["id"])

        if self._known is None:
            self._known = current
            self._online_by_base = online_by_base
            return []

        out: list[RawEvent] = []
        # Full-asset delisting: an asset that had online pairs last poll has
        # none now. Only judged for bases still present in this response —
        # an absent base means "not observed", never "delisted".
        prev_online = self._online_by_base or {}
        for base, prev_ids in prev_online.items():
            if not prev_ids or base not in seen_bases:
                continue
            if online_by_base.get(base):
                continue
            lost = sorted(prev_ids)
            out.append(RawEvent(
                source=self.name,
                source_id=f"delisted:{base}",
                title=f"Coinbase Exchange delists {base}: all trading pairs disabled",
                body=(f"Every Coinbase Exchange pair for {base} moved to status "
                      f"'delisted'/trading_disabled. Pairs affected: {', '.join(lost)}. "
                      f"This is a full-asset delisting, not a single-pair removal."),
                url=f"https://exchange.coinbase.com/trade/{lost[0]}",
                raw={"base_currency": base, "delisted_pairs": lost},
            ))

        new_ids = current - self._known
        # _known is MONOTONIC: a product id we have ever seen is never new
        # again. Assigning `current` here (the original behavior) meant a
        # truncated response evicted ids, and every one of them re-fired as a
        # phantom "new listing" when the next full response arrived.
        self._known |= current
        # Likewise, carry forward the online-set of any base absent from this
        # response instead of dropping it — an unobserved asset must keep its
        # last known state so a later real delisting is still detected.
        for base in seen_bases:
            if online_by_base.get(base):
                (self._online_by_base or {})[base] = online_by_base[base]
            else:
                (self._online_by_base or {}).pop(base, None)
        for p in products:
            pid = p.get("id") if isinstance(p, dict) else None
            if pid not in new_ids:
                continue
            base = p.get("base_currency") or ""
            quote = p.get("quote_currency") or ""
            status = p.get("status") or "?"
            out.append(RawEvent(
                source=self.name,
                source_id=pid,
                title=f"Coinbase Exchange lists new trading pair {pid} ({base}/{quote}), status: {status}",
                body=(f"New product on Coinbase Exchange products API: {pid}. "
                      f"base={base} quote={quote} status={status} "
                      f"trading_disabled={p.get('trading_disabled')} post_only={p.get('post_only')}"),
                url=f"https://exchange.coinbase.com/trade/{pid}",
                raw={"product": p},
            ))
        return out
