from __future__ import annotations

import httpx

from ..base import RawEvent, SignalSource

# Bybit v5 public announcements endpoint. type=new_crypto filters to listings.
_URL = "https://api.bybit.com/v5/announcements/index"


class BybitAnnouncements(SignalSource):
    name = "bybit_ann"
    poll_interval_s = 10.0

    def __init__(self, ann_type: str = "new_crypto", limit: int = 20) -> None:
        self.ann_type = ann_type
        self.limit = limit
        self._client = httpx.Client(timeout=10.0)

    def fetch(self) -> list[RawEvent]:
        params = {"locale": "en-US", "type": self.ann_type, "limit": self.limit}
        try:
            r = self._client.get(_URL, params=params)
            r.raise_for_status()
            data = r.json()
        except Exception:
            return []
        if data.get("retCode") not in (0, "0", None):
            return []
        items = (((data or {}).get("result") or {}).get("list") or [])
        out: list[RawEvent] = []
        for a in items:
            ann_id = a.get("title") and (a.get("url") or a.get("title"))
            # Stable id: prefer the URL since titles can be reworded
            url = a.get("url") or ""
            source_id = url or a.get("title", "")
            if not source_id:
                continue
            out.append(RawEvent(
                source=self.name,
                source_id=source_id,
                title=a.get("title") or "",
                body=a.get("description") or "",
                url=url,
                raw=a,
            ))
        return out
