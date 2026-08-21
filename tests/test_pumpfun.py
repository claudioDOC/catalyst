"""Parsing/filter tests for the pump.fun source — no network.

Run: .venv/bin/python -m tests.test_pumpfun
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from catalyst.signals.sources.pumpfun import PumpFun


def _coin(**over):
    base = {
        "coinMint": "MintAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAApump",
        "ticker": "TEST", "name": "Test Coin",
        "marketCap": 250.0, "volume": 900.0,
        "bondingCurveProgress": 100.0, "numHolders": 500,
        "numKolsTraded": 2, "sniperOwnedPercentage": 5.0,
        "devHoldingsPercentage": 1.0, "topHoldersPercentage": 25.0,
        "twitterReuseCount": 0, "hasSocial": True,
        "creationTime": 1784000000000, "graduationDate": 1784000500000,
    }
    base.update(over)
    return base


class _FakeResp:
    status_code = 200

    def __init__(self, payload):
        self._p = payload

    def json(self):
        return self._p


class _FakeClient:
    """Maps URL substring -> coins list."""

    def __init__(self, graduated, curve):
        self._graduated = graduated
        self._curve = curve

    def get(self, url, *a, **k):
        coins = self._graduated if "graduated" in url else self._curve
        return _FakeResp({"coins": coins})


def test_emits_both_stages_with_filters():
    src = PumpFun()
    src._client = _FakeClient(
        graduated=[
            _coin(),                                        # passes
            _coin(coinMint="Dust", numHolders=11),          # too few holders
            _coin(coinMint="Snip", sniperOwnedPercentage=80.0),  # sniper-owned
        ],
        curve=[
            _coin(coinMint="Curve1", bondingCurveProgress=85.0, numHolders=120),  # passes
            _coin(coinMint="Early", bondingCurveProgress=12.0, numHolders=120),   # too early
        ],
    )
    events = src.fetch()
    assert len(events) == 2, f"expected 2 events, got {len(events)}: {[e.source_id for e in events]}"
    grad, curve = events
    assert grad.raw["stage"] == "graduated"
    assert grad.source_id.endswith(":graduated")
    assert grad.raw["chainId"] == "solana"
    assert grad.raw["tokenAddress"] == "MintAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAApump"
    assert curve.raw["stage"] == "curve"
    assert curve.raw["tokenAddress"] == "Curve1"
    # forensic metadata carried through for Scout / Module B
    assert grad.raw["num_kols_traded"] == 2
    assert grad.raw["market_cap_sol"] == 250.0
    print("OK: pump.fun emits graduated+curve, filters dust/snipers/early")


def test_stage_change_is_new_event():
    """Same mint seen on curve then graduated must yield DIFFERENT source_ids
    (the stage change is the signal); same stage dedups to one id."""
    mint = "SameMintXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXpump"
    src = PumpFun()
    src._client = _FakeClient(
        graduated=[_coin(coinMint=mint)],
        curve=[_coin(coinMint=mint, bondingCurveProgress=90.0)],
    )
    ids = [e.source_id for e in src.fetch()]
    assert len(set(ids)) == 2 and all(i.startswith(mint) for i in ids)
    print("OK: curve->graduated transition produces a distinct event id")


def test_garbage_fields_never_crash():
    src = PumpFun()
    src._client = _FakeClient(
        graduated=[_coin(marketCap=None, sniperOwnedPercentage="n/a",
                         numHolders="404", numKolsTraded=None)],
        curve=[{"coinMint": ""}, {"no": "mint"}],
    )
    events = src.fetch()
    assert len(events) == 1  # garbage-numeric coin survives, mintless ones don't
    assert events[0].raw["market_cap_sol"] == 0.0
    print("OK: garbage upstream fields coerce to 0 / get skipped, no crash")


def test_empty_on_network_error():
    src = PumpFun()

    class Boom:
        def get(self, *a, **k):
            raise RuntimeError("network down")

    src._client = Boom()
    assert src.fetch() == []
    print("OK: returns [] on network failure (never raises)")


if __name__ == "__main__":
    test_emits_both_stages_with_filters()
    test_stage_change_is_new_event()
    test_garbage_fields_never_crash()
    test_empty_on_network_error()
    print("\nALL PUMPFUN TESTS PASSED")
