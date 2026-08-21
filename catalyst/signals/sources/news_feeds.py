from __future__ import annotations

import re
import time
from email.utils import parsedate_to_datetime

import httpx

from ..base import RawEvent, SignalSource

# Keyless negative-news pack (2026-07-07). Replaces the CryptoPanic plan —
# CryptoPanic's free tier is gone, and the security firms' Telegram channels
# turned out to be squatted/empty (their real-time alerts live on X, which we
# don't have API access to). What IS freely available, verified from this VPS:
#   - Cointelegraph's hacks tag feed (publisher-curated)
#   - CoinDesk / Decrypt / The Block broad feeds (keyword-filtered here)
#   - Google News RSS with a negative-event query (aggregates everything else,
#     including BeInCrypto/Coinpedia/etc., typically minutes after publication)
# Latency honesty: mainstream feeds lag X by ~15-60 min. Module D's whole
# design premise is that bad-news drift persists for hours-to-days (validated:
# AERGO -15% day one after its delisting notice, then -20% cumulative), so we
# deliberately harvest the drift, not the first tick.
_FEEDS: list[tuple[str, str]] = [
    ("ct_hacks", "https://cointelegraph.com/rss/tag/hacks"),
    ("coindesk", "https://www.coindesk.com/arc/outboundfeeds/rss/"),
    ("decrypt", "https://decrypt.co/feed"),
    ("theblock", "https://www.theblock.co/rss.xml"),
    ("gnews", "https://news.google.com/rss/search?"
              "q=crypto%20(hack%20OR%20exploit%20OR%20drained%20OR%20stolen"
              "%20OR%20delisting%20OR%20%22rug%20pull%22)%20when:1d"
              "&hl=en-US&gl=US&ceid=US:en"),
]

# An item must match at least one of these (title or summary) to be emitted.
# This is LLM-cost control, not judgement — the classifier is the judge.
# Deliberately excludes "phishing" (wallet-level crime, rarely a token-price
# event) and generic "scam" (opinion-piece bait).
_NEGATIVE_TERMS = re.compile(
    r"hack|exploit|drain|stolen|steal|breach|attacker|vulnerab|rug\s?pull|"
    r"rugged|delist|halt(s|ed)?\s+(withdraw|trading|deposit)|withdrawals?\s+halt|"
    r"frozen|freeze[sd]?\s+(fund|withdraw)|insolven|compromis|security\s+incident",
    re.IGNORECASE,
)

# Only emit items published within this window. Keeps the first poll after a
# boot from flooding the classifier with old stories; the DB UNIQUE(source,
# source_id) constraint dedups everything else across restarts.
_MAX_ITEM_AGE_S = 12 * 3600

_TAG_RE = re.compile(r"<[^>]+>")


def _strip_html(s: str) -> str:
    return _TAG_RE.sub(" ", s or "").replace("&amp;", "&").strip()


class NewsFeeds(SignalSource):
    name = "news_feeds"
    poll_interval_s = 90.0

    def __init__(self) -> None:
        self._client = httpx.Client(
            timeout=15.0, follow_redirects=True,
            headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64)"},
        )

    # Separated so tests can monkeypatch the transport.
    def _get(self, url: str) -> str | None:
        try:
            r = self._client.get(url)
            if r.status_code != 200:
                return None
            return r.text
        except Exception:
            return None

    def fetch(self) -> list[RawEvent]:
        out: list[RawEvent] = []
        for feed_key, url in _FEEDS:
            xml_text = self._get(url)
            if not xml_text:
                continue
            out.extend(self._parse_feed(feed_key, xml_text))
        return out

    def _parse_feed(self, feed_key: str, xml_text: str) -> list[RawEvent]:
        import xml.etree.ElementTree as ET
        try:
            root = ET.fromstring(xml_text)
        except ET.ParseError:
            return []
        out: list[RawEvent] = []
        now = time.time()
        for item in root.findall(".//item"):
            title = (item.findtext("title") or "").strip()
            link = (item.findtext("link") or "").strip()
            guid = (item.findtext("guid") or "").strip() or link
            desc = _strip_html(item.findtext("description") or "")[:500]
            if not title or not guid:
                continue
            # Freshness window
            pub = item.findtext("pubDate")
            pub_ts = None
            if pub:
                try:
                    pub_ts = parsedate_to_datetime(pub).timestamp()
                except (TypeError, ValueError):
                    pub_ts = None
            if pub_ts is not None and now - pub_ts > _MAX_ITEM_AGE_S:
                continue
            # Negative-event keyword gate (title OR summary)
            if not _NEGATIVE_TERMS.search(f"{title} {desc}"):
                continue
            out.append(RawEvent(
                source=self.name,
                source_id=f"{feed_key}:{guid}"[:500],
                title=title,
                body=desc,
                url=link,
                raw={"feed": feed_key, "pubDate": pub},
            ))
        return out
