from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

import httpx

from ..base import RawEvent, SignalSource

# Bithumb public notices API (2026-07-08). Discovered while doubling the
# Korean-exchange coverage: api.bithumb.com/v1/notices 302-redirects to this
# feed host and returns clean keyless JSON: [{categories, title, pc_url,
# published_at (KST)}, ...]. Korea's #2 exchange runs the same playbook as
# Upbit — 거래유의종목 지정 (trading-caution designation) then 거래지원 종료
# (support termination) — and those designations moved AERGO -19% / TAIKO -24%
# on Upbit. Two exchanges' notices ≈ double the frequency of Module D's
# highest-conviction signal class. The classifier already treats Korean
# caution designations as delisting-class (prompt rule of 2026-07-07), and
# Bithumb LISTINGS (상장) feed Module A's cross-venue long the same way
# Upbit's do. We emit everything fresh and let the classifier judge.
_URL = "https://feed-api.bithumb.com/v1/notices"

# Bithumb timestamps are Korea Standard Time.
_KST = timezone(timedelta(hours=9))

# Don't flood the classifier with the whole backlog on first poll.
_MAX_ITEM_AGE_S = 12 * 3600


class BithumbNotices(SignalSource):
    name = "bithumb_notices"
    poll_interval_s = 60.0

    def __init__(self) -> None:
        self._client = httpx.Client(
            timeout=15.0, follow_redirects=True,
            headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64)",
                     "Accept": "application/json"},
        )

    def _get_notices(self) -> list[dict]:
        try:
            r = self._client.get(_URL, params={"count": 20})
            if r.status_code != 200:
                return []
            data = r.json()
        except Exception:
            return []
        return data if isinstance(data, list) else []

    def fetch(self) -> list[RawEvent]:
        out: list[RawEvent] = []
        now = time.time()
        for n in self._get_notices():
            title = (n.get("title") or "").strip()
            url = (n.get("pc_url") or "").strip()
            if not title or not url:
                continue
            pub_ts = self._parse_kst(n.get("published_at"))
            if pub_ts is not None and now - pub_ts > _MAX_ITEM_AGE_S:
                continue
            cats = [c for c in (n.get("categories") or []) if isinstance(c, str)]
            out.append(RawEvent(
                source=self.name,
                source_id=url,   # pc_url carries the numeric notice id — stable
                title=f"[Bithumb{'/' + ','.join(cats) if cats else ''}] {title}",
                body="",
                url=url,
                raw={"categories": cats, "published_at": n.get("published_at")},
            ))
        return out

    @staticmethod
    def _parse_kst(s: str | None) -> float | None:
        if not s:
            return None
        try:
            return datetime.strptime(s, "%Y-%m-%d %H:%M:%S").replace(
                tzinfo=_KST).timestamp()
        except (TypeError, ValueError):
            return None
