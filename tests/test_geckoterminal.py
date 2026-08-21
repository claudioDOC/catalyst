"""Parsing test for the GeckoTerminal trending source — no network.

Run: .venv/bin/python tests/test_geckoterminal.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from catalyst.signals.sources.geckoterminal_trending import GeckoTerminalTrending


class _FakeResp:
    status_code = 200

    def __init__(self, payload):
        self._p = payload

    def json(self):
        return self._p


class _FakeClient:
    def __init__(self, payload):
        self._p = payload

    def get(self, *a, **k):
        return _FakeResp(self._p)


_SAMPLE = {
    "data": [
        {
            "id": "solana_PooLaddr1",
            "attributes": {"name": "CookingTrump / SOL", "address": "PooLaddr1",
                           "reserve_in_usd": "27234.39"},
            "relationships": {"base_token": {"data": {
                "id": "solana_Hepc74vYP9HUBJ25yFJe63XEMxx9TpWAzChzxUe4pump",
                "type": "token"}}},
        },
        # Malformed: missing base token id — must be skipped, not crash
        {"id": "solana_x", "attributes": {"name": "broken"},
         "relationships": {"base_token": {"data": {}}}},
    ]
}


def test_parses_mint_from_base_token():
    src = GeckoTerminalTrending()
    src._client = _FakeClient(_SAMPLE)
    events = src.fetch()
    assert len(events) == 1, f"expected 1 valid event, got {len(events)}"
    e = events[0]
    assert e.source == "geckoterminal_trending"
    assert e.raw["chainId"] == "solana"
    # mint is base_token id with the 'solana_' prefix stripped
    assert e.raw["tokenAddress"] == "Hepc74vYP9HUBJ25yFJe63XEMxx9TpWAzChzxUe4pump"
    assert e.source_id == e.raw["tokenAddress"]
    print("OK: GeckoTerminal source extracts mint + skips malformed pools")


def test_empty_on_error():
    src = GeckoTerminalTrending()
    class Boom:
        def get(self, *a, **k): raise RuntimeError("network down")
    src._client = Boom()
    assert src.fetch() == []
    print("OK: GeckoTerminal source returns [] on failure (never raises)")


if __name__ == "__main__":
    test_parses_mint_from_base_token()
    test_empty_on_error()
    print("\nALL GECKOTERMINAL TESTS PASSED")
