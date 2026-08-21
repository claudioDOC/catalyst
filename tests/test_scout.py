"""Offline tests for the Scout report core — no network.

Run: .venv/bin/python -m tests.test_scout
"""
from __future__ import annotations

import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from catalyst.db import DB
from catalyst.log import Logger
from catalyst.scout import _collect_candidates, _prescore, _fmt_row
from catalyst.signals.dex_info import TokenInfo


def _info(**over):
    base = dict(chain="solana", token_address="M1", symbol="TST", name="Test",
                pair_address="P1", price_usd=0.001, liquidity_usd=80_000.0,
                volume_h24_usd=400_000.0, fdv_usd=900_000.0,
                pair_created_ms=0, age_minutes=300.0,
                socials={"twitter": "x"}, websites=[], buys_h1=50, sells_h1=40)
    base.update(over)
    return TokenInfo(**base)


def test_collect_merges_sources_per_mint():
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "db.db")
        log = Logger(td / "log")
        db.insert_event("pumpfun", "M1:graduated", "t", "", "",
                        {"chainId": "solana", "tokenAddress": "M1",
                         "stage": "graduated", "num_holders": 500})
        db.insert_event("geckoterminal_trending", "M1", "t", "", "",
                        {"chainId": "solana", "tokenAddress": "M1"})
        db.insert_event("dexscreener", "old", "t", "", "",
                        {"chainId": "solana", "tokenAddress": "OLD"})
        # age the third event out of the 24h window
        db._conn().execute("UPDATE events SET fetched_at = ? WHERE source_id = 'old'",
                           (time.time() - 30 * 3600,))
        # non-solana must be ignored
        db.insert_event("dexscreener", "eth1", "t", "", "",
                        {"chainId": "ethereum", "tokenAddress": "E1"})
        cands = _collect_candidates(db, log)
        assert set(cands.keys()) == {"M1"}
        assert cands["M1"]["sources"] == {"pumpfun", "geckoterminal_trending"}
        assert cands["M1"]["pumpfun"]["num_holders"] == 500
        print("OK: candidates merged per mint, windowed, solana-only")


def test_prescore_ranks_traction_over_dust():
    strong = {"chain": "solana", "mint": "A", "sources": {"pumpfun", "geckoterminal_trending"},
              "pumpfun": {"stage": "curve", "num_holders": 800, "num_kols_traded": 4,
                          "sniper_owned_pct": 3.0, "dev_holdings_pct": 0.0,
                          "has_social": True}}
    weak = {"chain": "solana", "mint": "B", "sources": {"pumpfun"},
            "pumpfun": {"stage": "graduated", "num_holders": 45, "num_kols_traded": 0,
                        "sniper_owned_pct": 35.0, "dev_holdings_pct": 20.0,
                        "has_social": False}}
    s_strong = _prescore(_info(), strong)
    s_weak = _prescore(_info(liquidity_usd=12_000.0, volume_h24_usd=25_000.0,
                             socials={}, age_minutes=60 * 90.0), weak)
    assert s_strong > s_weak + 30, f"strong={s_strong} weak={s_weak}"
    print(f"OK: prescore separates traction ({s_strong}) from dust ({s_weak})")


def test_fmt_row_renders_without_optional_data():
    f = {"cand": {"sources": {"pumpfun"}, "pumpfun": None}, "mint": "M2",
         "ticker": "XYZ", "liq_usd": 50_000.0, "vol24_usd": 100_000.0,
         "age_h": 12.0, "score": 44.5}
    row = _fmt_row(f)
    assert "XYZ" in row and "pump.fun/coin/M2" in row
    print("OK: report row renders with minimal data (no pumpfun meta/forensics/LLM)")


if __name__ == "__main__":
    test_collect_merges_sources_per_mint()
    test_prescore_ranks_traction_over_dust()
    test_fmt_row_renders_without_optional_data()
    print("\nALL SCOUT TESTS PASSED")
