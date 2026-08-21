"""Baseline / listing / full-asset-delisting tests for coinbase_products — no network.

Critical behaviors:
  1. First fetch baselines (emits nothing), however many products exist.
  2. A brand-new product id is emitted as a listing (Module A).
  3. An asset whose LAST online pair goes status=delisted is emitted as a
     full-asset delisting (Module D) — but single-pair pruning is NOT
     (trade 178 class: the asset keeps trading).
  4. A truncated API response can never fabricate a delisting: a base that
     is simply absent from the response is "not observed", not delisted.

Run: .venv/bin/python -m tests.test_coinbase_products
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from catalyst.signals.sources.coinbase_products import CoinbaseProducts


def prod(pid, base, quote, online=True):
    return {"id": pid, "base_currency": base, "quote_currency": quote,
            "status": "online" if online else "delisted",
            "trading_disabled": not online, "post_only": False}


class _FakeResp:
    status_code = 200

    def __init__(self, payload):
        self._p = payload

    def json(self):
        return self._p


class _FakeClient:
    def __init__(self, products):
        self.products = products

    def get(self, url, *a, **k):
        return _FakeResp(self.products)


def _src(products):
    s = CoinbaseProducts()
    s._client = _FakeClient(products)
    return s


def test_baseline_emits_nothing():
    s = _src([prod("BTC-USD", "BTC", "USD"), prod("SUSHI-BTC", "SUSHI", "BTC")])
    assert s.fetch() == []
    print("OK: first fetch baselines, emits nothing")


def test_new_listing_emitted():
    s = _src([prod("BTC-USD", "BTC", "USD")])
    s.fetch()
    s._client.products = [prod("BTC-USD", "BTC", "USD"), prod("NEW-USD", "NEW", "USD")]
    evs = s.fetch()
    assert len(evs) == 1 and "NEW-USD" in evs[0].title
    print("OK: new product emitted as listing")


def test_single_pair_pruning_not_emitted():
    """SUSHI-BTC dies but SUSHI-USD keeps trading -> routine ops, no signal.
    This is the trade-178 trap."""
    s = _src([prod("SUSHI-USD", "SUSHI", "USD"), prod("SUSHI-BTC", "SUSHI", "BTC")])
    s.fetch()
    s._client.products = [prod("SUSHI-USD", "SUSHI", "USD"),
                          prod("SUSHI-BTC", "SUSHI", "BTC", online=False)]
    assert s.fetch() == [], "single-pair pruning must not signal a delisting"
    print("OK: single-pair pruning ignored (asset still trades)")


def test_full_asset_delisting_emitted():
    s = _src([prod("DEAD-USD", "DEAD", "USD"), prod("DEAD-BTC", "DEAD", "BTC"),
              prod("BTC-USD", "BTC", "USD")])
    s.fetch()
    s._client.products = [prod("DEAD-USD", "DEAD", "USD", online=False),
                          prod("DEAD-BTC", "DEAD", "BTC", online=False),
                          prod("BTC-USD", "BTC", "USD")]
    evs = s.fetch()
    assert len(evs) == 1, f"expected 1 delisting event, got {len(evs)}"
    e = evs[0]
    assert e.source_id == "delisted:DEAD" and "delists DEAD" in e.title
    assert e.raw["delisted_pairs"] == ["DEAD-BTC", "DEAD-USD"]
    # not re-emitted on the next poll (asset no longer has prior online pairs)
    assert s.fetch() == []
    print("OK: full-asset delisting emitted once")


def test_truncated_response_cannot_fabricate_delisting():
    """A base missing from the response is unobserved, not delisted."""
    s = _src([prod("AAA-USD", "AAA", "USD"), prod("BBB-USD", "BBB", "USD")])
    s.fetch()
    s._client.products = [prod("AAA-USD", "AAA", "USD")]   # BBB absent entirely
    assert s.fetch() == [], "absent base must not be read as a delisting"
    # and once BBB reappears online, still nothing
    s._client.products = [prod("AAA-USD", "AAA", "USD"), prod("BBB-USD", "BBB", "USD")]
    assert s.fetch() == []
    print("OK: truncated response cannot fabricate a delisting")


def test_failures_return_empty():
    s = _src([prod("BTC-USD", "BTC", "USD")])
    s.fetch()

    class Boom:
        def get(self, *a, **k):
            raise RuntimeError("network down")

    s._client = Boom()
    assert s.fetch() == []
    print("OK: network failure returns [] and never raises")


if __name__ == "__main__":
    test_baseline_emits_nothing()
    test_new_listing_emitted()
    test_single_pair_pruning_not_emitted()
    test_full_asset_delisting_emitted()
    test_truncated_response_cannot_fabricate_delisting()
    test_failures_return_empty()
    print("test_coinbase_products: ALL OK")
