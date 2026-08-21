"""Unit tests for the shared ticker-collision guard.

Run: .venv/bin/python -m tests.test_ticker_guard
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from catalyst.ticker_guard import is_suspect_ticker


def test_suspect_cases():
    # trade 177: Coreum hack rendered as CORE (Core DAO)
    assert is_suspect_ticker("CORE", "200K XRP Drained as Coreum Bridge Flaw Sparks Panic")
    # trade 182: OKX listed ENSO, module bought ENS
    assert is_suspect_ticker("ENS", "OKX to list ENSOUSD, DYDXUSD, OPNUSD X-Perps")
    print("OK: mis-derived tickers flagged (CORE/Coreum, ENS/ENSO)")


def test_legit_cases():
    # standalone word -> fine
    assert not is_suspect_ticker("APT", "Binance to delist APT/BTC spot pair")
    assert not is_suspect_ticker("FOO", "Exchange halts FOO/USDT after exploit")
    # cashtag / plain mention
    assert not is_suspect_ticker("SOL", "$SOL rallies after upgrade")
    # nothing extends the ticker -> fail open even when absent
    assert not is_suspect_ticker("ABC", "Some unrelated headline about markets")
    print("OK: legitimate extractions pass")


def test_project_name_aliases():
    # the extending word IS the project name -> confirmation, not collision
    assert not is_suspect_ticker("RON", "Ronin Network bridge exploited for $9M")
    assert not is_suspect_ticker("APT", "Aptos foundation announces upgrade")
    assert not is_suspect_ticker("POL", "Polygon migration completes")
    # but an unrelated longer word still trips it
    assert is_suspect_ticker("RON", "Ronaldo token rugs investors")
    print("OK: project-name aliases pass, unrelated extensions still blocked")


def test_edge_cases():
    assert not is_suspect_ticker("", "anything")
    assert not is_suspect_ticker("BTC", "")
    # case-insensitive
    assert not is_suspect_ticker("BTC", "btc hits new high")
    print("OK: edge cases (empty ticker/text, case-insensitivity)")


if __name__ == "__main__":
    test_suspect_cases()
    test_legit_cases()
    test_project_name_aliases()
    test_edge_cases()
    print("test_ticker_guard: ALL OK")
