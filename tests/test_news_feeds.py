"""Tests for the keyless negative-news RSS pack (news_feeds source).

Run: .venv/bin/python -m tests.test_news_feeds
"""
from __future__ import annotations

import sys
import time
from email.utils import formatdate
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from catalyst.signals.sources.news_feeds import NewsFeeds


def rss(items: str) -> str:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>test</title>{items}</channel></rss>"""


def item(title: str, link: str, age_s: float = 60.0, desc: str = "") -> str:
    pub = formatdate(time.time() - age_s)
    return (f"<item><title>{title}</title><link>{link}</link>"
            f"<description>{desc}</description><pubDate>{pub}</pubDate></item>")


def test_keyword_filter_and_parse():
    src = NewsFeeds()
    xml = rss(
        item("Protocol X exploited for $8M, attacker drains vaults", "https://a/1")
        + item("Top 10 NFT art drops this week", "https://a/2")
        + item("Upbit to delist three tokens", "https://a/3")
        + item("Bitcoin steady as markets await CPI", "https://a/4")
    )
    events = src._parse_feed("testfeed", xml)
    titles = [e.title for e in events]
    assert len(events) == 2, f"expected 2 negative-news items, got {titles}"
    assert any("exploited" in t for t in titles)
    assert any("delist" in t for t in titles)
    assert events[0].source == "news_feeds"
    assert events[0].source_id.startswith("testfeed:")
    print("OK: keyword filter keeps hack/delist items, drops fluff")


def test_freshness_window_drops_old_items():
    src = NewsFeeds()
    xml = rss(
        item("Old bridge hack post-mortem", "https://a/old", age_s=48 * 3600)
        + item("New DEX exploited moments ago", "https://a/new", age_s=120)
    )
    events = src._parse_feed("f", xml)
    assert len(events) == 1 and "moments ago" in events[0].title
    print("OK: >12h-old items dropped (no boot backfill flood)")


def test_summary_matches_when_title_clean():
    src = NewsFeeds()
    xml = rss(item("Team responds to incident", "https://a/5",
                   desc="Funds were stolen after a breach of the staking contract"))
    events = src._parse_feed("f", xml)
    assert len(events) == 1
    print("OK: negative term in summary is enough (title alone too vague)")


def test_broken_xml_returns_empty():
    src = NewsFeeds()
    assert src._parse_feed("f", "<rss><channel><item>") == []
    print("OK: broken XML -> empty list, no crash")


if __name__ == "__main__":
    test_keyword_filter_and_parse()
    test_freshness_window_drops_old_items()
    test_summary_matches_when_title_clean()
    test_broken_xml_returns_empty()
    print("\nALL NEWS_FEEDS TESTS PASSED")
