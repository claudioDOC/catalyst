from __future__ import annotations

import time

import httpx

from ..base import RawEvent, SignalSource

# OKX v5 public announcements. Polled per category: delistings feed Module D
# (event fader), new listings feed Module A (cross-venue conviction: announcer
# != trade venue). Verified reachable from this VPS 2026-08-11 (Gate/MEXC are
# geoblocked like Binance and were skipped).
_URL = "https://www.okx.com/api/v5/support/announcements"
_CATEGORIES = ("announcements-delistings", "announcements-new-listings")

# Reject items whose OKX publish time is older than this, even if we have
# never seen them before. Defense-in-depth behind the first-fetch baseline:
# Module D's freshness check runs on classified_at, so anything a source emits
# gets treated as breaking news. An old announcement resurfacing in the feed
# (edited, re-paginated, API hiccup) must not become a days-late live short —
# that is exactly the phantom-delisting failure mode fixed in 641e85.
_MAX_PUBLISH_AGE_S = 2 * 3600


class OkxAnnouncements(SignalSource):
    name = "okx_ann"
    poll_interval_s = 30.0

    def __init__(self) -> None:
        self._client = httpx.Client(timeout=10.0, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
        })
        # Baseline on the first successful fetch PER CATEGORY: record the
        # backlog, emit nothing (same pattern as CoinbaseProducts — a fresh
        # boot must not flood the classifier with the last 20 historical
        # announcements as if they broke just now). In-memory by design: after
        # a restart the first poll re-baselines and the DB UNIQUE(source,
        # source_id) constraint dedups anything we'd re-emit.
        self._known: dict[str, set[str]] | None = None

    def _fetch_category(self, ann_type: str) -> list[dict]:
        r = self._client.get(_URL, params={"annType": ann_type})
        if r.status_code != 200:
            return []
        data = r.json()
        if data.get("code") not in ("0", 0):
            return []
        pages = data.get("data") or []
        items: list[dict] = []
        for page in pages:
            items.extend(page.get("details") or [])
        return items

    def fetch(self) -> list[RawEvent]:
        first_run = self._known is None
        if first_run:
            self._known = {c: set() for c in _CATEGORIES}
        out: list[RawEvent] = []
        now = time.time()
        for cat in _CATEGORIES:
            try:
                items = self._fetch_category(cat)
            except Exception:
                continue
            known = self._known[cat]
            for a in items:
                url = a.get("url") or ""
                title = a.get("title") or ""
                source_id = url or title
                if not source_id or source_id in known:
                    continue
                known.add(source_id)
                if first_run:
                    continue   # baseline: record backlog, emit nothing
                try:
                    published_s = float(a.get("pTime") or 0) / 1000.0
                except (TypeError, ValueError):
                    published_s = 0.0
                if published_s <= 0 or now - published_s > _MAX_PUBLISH_AGE_S:
                    continue
                age_min = (now - published_s) / 60.0
                out.append(RawEvent(
                    source=self.name,
                    source_id=source_id,
                    title=title,
                    body=f"OKX announcement ({cat}), published {age_min:.0f} min ago.",
                    url=url,
                    raw=a,
                ))
        return out
