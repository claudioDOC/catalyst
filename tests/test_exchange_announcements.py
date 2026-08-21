"""Parsing/baseline/age-guard tests for okx_ann + kucoin_ann — no network.

The critical behaviors under test:
  1. First fetch emits NOTHING (baseline), no matter how many items exist —
     a fresh boot must not turn the backlog into "breaking news".
  2. After baseline, a NEW item is emitted iff its publish time is recent.
  3. An unseen but OLD item (resurfaced announcement) is suppressed by the
     publish-age guard — the phantom-delisting failure mode.
  4. API/network failures return [] and never raise.

Run: .venv/bin/python -m tests.test_exchange_announcements
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from catalyst.signals.sources.kucoin_ann import KucoinAnnouncements
from catalyst.signals.sources.okx_ann import OkxAnnouncements

NOW_MS = time.time() * 1000.0


class _FakeResp:
    def __init__(self, payload, status_code=200):
        self._p = payload
        self.status_code = status_code

    def json(self):
        return self._p


class _FakeClient:
    """annType param value -> payload. Also counts requests."""

    def __init__(self, by_ann_type, status_code=200, raise_exc=False):
        self.by_ann_type = by_ann_type
        self.status_code = status_code
        self.raise_exc = raise_exc
        self.calls = 0

    def get(self, url, params=None, **k):
        self.calls += 1
        if self.raise_exc:
            raise RuntimeError("boom")
        ann_type = (params or {}).get("annType", "")
        return _FakeResp(self.by_ann_type.get(ann_type, {}), self.status_code)


def _okx_payload(items):
    return {"code": "0", "data": [{"details": items}]}


def _okx_item(title, url, age_s=60.0):
    return {"annType": "x", "title": title, "url": url,
            "pTime": str(NOW_MS - age_s * 1000.0)}


def _kucoin_payload(items):
    return {"code": "200000", "data": {"items": items}}


def _kucoin_item(ann_id, title, age_s=60.0):
    return {"annId": ann_id, "annTitle": title, "annDesc": "d",
            "annUrl": f"https://kucoin.com/a/{ann_id}",
            "cTime": NOW_MS - age_s * 1000.0}


def test_okx() -> None:
    src = OkxAnnouncements()
    backlog = [_okx_item("old delist", "https://okx.com/a1", age_s=86400)]
    src._client = _FakeClient({
        "announcements-delistings": _okx_payload(backlog),
        "announcements-new-listings": _okx_payload([]),
    })
    # 1. baseline: backlog emits nothing
    assert src.fetch() == [], "first fetch must baseline, not emit"

    # 2. fresh new item after baseline -> emitted
    fresh = _okx_item("OKX to delist XYZ", "https://okx.com/a2", age_s=120)
    src._client = _FakeClient({
        "announcements-delistings": _okx_payload(backlog + [fresh]),
        "announcements-new-listings": _okx_payload([]),
    })
    evs = src.fetch()
    assert len(evs) == 1 and evs[0].title == "OKX to delist XYZ"
    assert evs[0].source == "okx_ann" and evs[0].source_id == "https://okx.com/a2"
    assert "min ago" in evs[0].body

    # same poll again -> in-memory dedup, nothing new
    src._client = _FakeClient({
        "announcements-delistings": _okx_payload(backlog + [fresh]),
        "announcements-new-listings": _okx_payload([]),
    })
    assert src.fetch() == []

    # 3. unseen but OLD item -> age guard suppresses (phantom-delisting guard)
    stale = _okx_item("ancient delist", "https://okx.com/a3", age_s=3 * 3600)
    src._client = _FakeClient({
        "announcements-delistings": _okx_payload([stale]),
        "announcements-new-listings": _okx_payload([]),
    })
    assert src.fetch() == [], "old resurfaced item must not be emitted"

    # missing pTime -> also suppressed (no timestamp = cannot prove freshness)
    no_ts = {"title": "no ts", "url": "https://okx.com/a4"}
    src._client = _FakeClient({
        "announcements-delistings": _okx_payload([no_ts]),
        "announcements-new-listings": _okx_payload([]),
    })
    assert src.fetch() == []

    # 4. failures return [], never raise
    src._client = _FakeClient({}, raise_exc=True)
    assert src.fetch() == []
    src._client = _FakeClient({}, status_code=403)
    assert src.fetch() == []
    src._client = _FakeClient({"announcements-delistings": {"code": "50011"}})
    assert src.fetch() == []
    print("  okx_ann: OK")


def test_kucoin() -> None:
    src = KucoinAnnouncements()
    backlog = [_kucoin_item(1, "old", age_s=86400)]
    src._client = _FakeClient({
        "delistings": _kucoin_payload(backlog),
        "new-listings": _kucoin_payload([]),
    })
    # 1. baseline
    assert src.fetch() == []

    # 2. fresh item after baseline
    src._client = _FakeClient({
        "delistings": _kucoin_payload(backlog + [_kucoin_item(2, "KuCoin Will Delist ABC", age_s=300)]),
        "new-listings": _kucoin_payload([_kucoin_item(3, "DEF Listed on KuCoin", age_s=60)]),
    })
    evs = src.fetch()
    assert {e.title for e in evs} == {"KuCoin Will Delist ABC", "DEF Listed on KuCoin"}
    assert all(e.source == "kucoin_ann" for e in evs)
    assert {e.source_id for e in evs} == {"2", "3"}

    # 3. unseen but old -> suppressed
    src._client = _FakeClient({
        "delistings": _kucoin_payload([_kucoin_item(9, "ancient", age_s=4 * 3600)]),
        "new-listings": _kucoin_payload([]),
    })
    assert src.fetch() == []

    # 4. failures
    src._client = _FakeClient({}, raise_exc=True)
    assert src.fetch() == []
    src._client = _FakeClient({"delistings": {"code": "500"}})
    assert src.fetch() == []
    print("  kucoin_ann: OK")


if __name__ == "__main__":
    test_okx()
    test_kucoin()
    print("test_exchange_announcements: ALL OK")
