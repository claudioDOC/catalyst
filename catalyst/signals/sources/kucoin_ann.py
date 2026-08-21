from __future__ import annotations

import time

import httpx

from ..base import RawEvent, SignalSource

# KuCoin v3 public announcements. Same role split as okx_ann: delistings feed
# Module D, new listings feed Module A cross-venue. Verified reachable from
# this VPS 2026-08-11.
_URL = "https://api.kucoin.com/api/v3/announcements"
_CATEGORIES = ("delistings", "new-listings")

# See okx_ann.py: publish-age guard behind the first-fetch baseline, so a
# resurfaced old announcement can never become a days-late live trade.
_MAX_PUBLISH_AGE_S = 2 * 3600


class KucoinAnnouncements(SignalSource):
    name = "kucoin_ann"
    poll_interval_s = 30.0

    def __init__(self) -> None:
        self._client = httpx.Client(timeout=10.0, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
        })
        # Baseline on first successful fetch per category (see okx_ann.py).
        self._known: dict[str, set[str]] | None = None

    def _fetch_category(self, ann_type: str) -> list[dict]:
        r = self._client.get(_URL, params={
            "annType": ann_type, "lang": "en_US", "pageSize": 20,
        })
        if r.status_code != 200:
            return []
        data = r.json()
        if data.get("code") not in ("200000", 200000):
            return []
        return ((data.get("data") or {}).get("items")) or []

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
                ann_id = a.get("annId")
                if ann_id is None:
                    continue
                source_id = str(ann_id)
                if source_id in known:
                    continue
                known.add(source_id)
                if first_run:
                    continue   # baseline: record backlog, emit nothing
                try:
                    published_s = float(a.get("cTime") or 0) / 1000.0
                except (TypeError, ValueError):
                    published_s = 0.0
                if published_s <= 0 or now - published_s > _MAX_PUBLISH_AGE_S:
                    continue
                age_min = (now - published_s) / 60.0
                out.append(RawEvent(
                    source=self.name,
                    source_id=source_id,
                    title=a.get("annTitle") or "",
                    body=(f"KuCoin announcement ({cat}), published {age_min:.0f} min ago. "
                          f"{a.get('annDesc') or ''}").strip(),
                    url=a.get("annUrl") or "",
                    raw=a,
                ))
        return out
