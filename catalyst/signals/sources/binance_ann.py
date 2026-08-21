from __future__ import annotations

from curl_cffi import requests

from ..base import RawEvent, SignalSource

# Binance public CMS endpoint for announcements. catalogId=48 = "New Crypto Listings".
#
# IMPORTANT: Binance hard-geoblocks many VPS IP ranges. From the user's Swiss laptop
# this works; from the VPS we run on it returns 403 immediately. The source will
# silently return [] on 403 — operationally that just means "Binance signal absent",
# everything downstream still works. Don't treat 403 as an error to alert on.
#
# Routes around the geoblock if/when needed:
#   1. Run the aggregator on user's local box and ship events to VPS over a small webhook
#   2. Use CoinGecko / CoinMarketCal as a proxy for Binance listing events (with delay)
#   3. Route via a residential proxy (cost + latency)
_URL = "https://www.binance.com/bapi/composite/v1/public/cms/article/list/query"


class BinanceAnnouncements(SignalSource):
    name = "binance_ann"
    poll_interval_s = 10.0

    def __init__(self, catalog_id: int = 48, page_size: int = 20) -> None:
        self.catalog_id = catalog_id
        self.page_size = page_size

    def fetch(self) -> list[RawEvent]:
        try:
            r = requests.post(
                _URL,
                json={"catalogId": self.catalog_id, "pageNo": 1, "pageSize": self.page_size},
                impersonate="chrome120",
                timeout=10,
            )
            if r.status_code != 200:
                return []   # 403 = geoblocked from this IP, expected on VPS
            data = r.json()
        except Exception:
            return []
        articles = (((data or {}).get("data") or {}).get("articles") or [])
        out: list[RawEvent] = []
        for a in articles:
            code = a.get("code") or a.get("id")
            if not code:
                continue
            title = a.get("title") or ""
            slug = (title or "").replace(" ", "-").lower()
            url = f"https://www.binance.com/en/support/announcement/{slug}-{code}"
            out.append(RawEvent(
                source=self.name,
                source_id=str(code),
                title=title,
                body="",
                url=url,
                raw=a,
            ))
        return out
