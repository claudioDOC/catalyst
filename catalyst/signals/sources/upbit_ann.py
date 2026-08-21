from __future__ import annotations

import httpx

from ..base import RawEvent, SignalSource

# Upbit (Korea) announcements. Korean-language only, but token tickers in titles
# are universal and the LLM classifier handles the rest. Listings here cause sharp
# pumps during Asia hours.
_URL = "https://api-manager.upbit.com/api/v1/announcements"
_HEADERS = {
    "User-Agent": "Mozilla/5.0",
    "Accept": "application/json",
}


class UpbitAnnouncements(SignalSource):
    name = "upbit_ann"
    poll_interval_s = 15.0

    def __init__(self, per_page: int = 20) -> None:
        self.per_page = per_page
        self._client = httpx.Client(timeout=10.0, headers=_HEADERS)

    def fetch(self) -> list[RawEvent]:
        try:
            r = self._client.get(_URL, params={
                "os": "web",
                "page": 1,
                "per_page": self.per_page,
                "category": "trade",   # trading-related notices include listings
            })
            r.raise_for_status()
            data = r.json()
        except Exception:
            return []
        items = (((data or {}).get("data") or {}).get("notices") or [])
        out: list[RawEvent] = []
        for n in items:
            nid = n.get("id")
            if nid is None:
                continue
            url = f"https://upbit.com/service_center/notice?id={nid}"
            out.append(RawEvent(
                source=self.name,
                source_id=str(nid),
                title=n.get("title") or "",
                body="",   # body requires a per-id fetch; defer to classifier if needed
                url=url,
                raw=n,
            ))
        return out
