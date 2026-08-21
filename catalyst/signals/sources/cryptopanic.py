from __future__ import annotations

import httpx

from ..base import RawEvent, SignalSource

# CryptoPanic aggregates from 200+ news sources including official Twitter accounts.
# Free tier: limited calls/day, so we poll on a slower cadence than the official
# exchange endpoints. Token tags on each post are the most useful field.
_URL = "https://cryptopanic.com/api/v1/posts/"


class CryptoPanic(SignalSource):
    name = "cryptopanic"
    poll_interval_s = 60.0   # respect free-tier limits

    def __init__(self, api_key: str, public: bool = True) -> None:
        if not api_key:
            raise ValueError("CryptoPanic source requires an API key")
        self.api_key = api_key
        self.public = public
        self._client = httpx.Client(timeout=10.0)

    def fetch(self) -> list[RawEvent]:
        params = {
            "auth_token": self.api_key,
            "filter": "important",   # filter=important reduces noise significantly
        }
        if self.public:
            params["public"] = "true"
        try:
            r = self._client.get(_URL, params=params)
            r.raise_for_status()
            data = r.json()
        except Exception:
            return []
        results = (data or {}).get("results") or []
        out: list[RawEvent] = []
        for p in results:
            pid = p.get("id")
            if pid is None:
                continue
            currencies = p.get("currencies") or []
            tag_str = ",".join(c.get("code", "") for c in currencies)
            out.append(RawEvent(
                source=self.name,
                source_id=str(pid),
                title=p.get("title") or "",
                body=f"tags=[{tag_str}] kind={p.get('kind','')} domain={p.get('domain','')}",
                url=p.get("url") or "",
                raw=p,
            ))
        return out
