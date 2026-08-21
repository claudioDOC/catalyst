"""End-to-end test for Module C (funding carry) with fake exchanges.

Run: .venv/bin/python -m tests.test_module_c
"""
from __future__ import annotations

import json
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from catalyst.config import Config
from catalyst.db import DB
from catalyst.exchanges.base import Ticker
from catalyst.exchanges.bybit import FundingInfo
from catalyst.log import Logger
from catalyst.modules.c_funding import CSettings, FundingCarry
from catalyst.risk import RiskManager


class FakeSpotEx:
    name = "bybit-spot"
    def __init__(self, prices: dict[str, float]):
        self.prices = prices
    def has_symbol(self, sym: str) -> bool:
        return sym in self.prices
    def get_ticker(self, sym: str) -> Ticker | None:
        p = self.prices.get(sym)
        if p is None:
            return None
        return Ticker(symbol=sym, last_price=p, bid=p * 0.999, ask=p * 1.001)


class FakeLinearEx:
    name = "bybit-linear"
    def __init__(self, fundings: list[FundingInfo]):
        self.fundings = fundings
        self._by_sym = {f.symbol: f for f in fundings}
    def list_linear_funding(self, min_abs_apr_pct: float) -> list[FundingInfo]:
        return [f for f in self.fundings if abs(f.annualized_pct) >= min_abs_apr_pct]
    def get_funding(self, sym: str) -> FundingInfo | None:
        return self._by_sym.get(sym)
    def has_linear_symbol(self, sym: str) -> bool:
        return sym in self._by_sym


def make_cfg() -> Config:
    c = Config()
    c.bankroll_usd = 1000.0
    c.alloc_c_pct = 30.0
    c.module_c_enabled = True
    c.mode = "shadow"
    return c


def test_c_opens_pair_on_positive_funding():
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "db.db"); log = Logger(td / "log")
        cfg = make_cfg(); risk = RiskManager(cfg, db, log)
        spot = FakeSpotEx({"LITEUSDT": 1050.0})
        linear = FakeLinearEx([
            FundingInfo(symbol="LITEUSDT", funding_rate=0.00286,
                        next_funding_ts=int(time.time() + 3600),
                        annualized_pct=313.0, mark_price=1050.0, open_interest_usd=2_000_000),
            FundingInfo(symbol="THINUSDT", funding_rate=0.001,
                        next_funding_ts=int(time.time() + 3600),
                        annualized_pct=110.0, mark_price=1.0, open_interest_usd=100_000),
        ])
        mod = FundingCarry(cfg, db, log, risk, spot, linear,
                            settings=CSettings(min_entry_apr_pct=50.0))
        mod._scan_once()
        # LITEUSDT should open. THINUSDT should be skipped (OI too low).
        opens = db.open_trades(module="C")
        assert mod.pairs_opened == 1, f"expected 1 pair, got {mod.pairs_opened}"
        assert len(opens) == 2, f"expected 2 legs (spot+perp), got {len(opens)}"
        legs = {json.loads(t["metadata_json"])["leg"]: t for t in opens}
        assert "spot" in legs and "perp" in legs
        assert legs["spot"]["side"] == "long"
        assert legs["perp"]["side"] == "short"
        print(f"OK: opened pair LITEUSDT (spot_qty={legs['spot']['quantity']:.6f}, "
              f"perp_qty={legs['perp']['quantity']:.6f})")


def test_c_skips_negative_funding():
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "db.db"); log = Logger(td / "log")
        cfg = make_cfg(); risk = RiskManager(cfg, db, log)
        spot = FakeSpotEx({"INJUSDT": 5.0})
        linear = FakeLinearEx([
            FundingInfo(symbol="INJUSDT", funding_rate=-0.00323,
                        next_funding_ts=int(time.time() + 3600),
                        annualized_pct=-354.0, mark_price=5.0, open_interest_usd=10_000_000),
        ])
        mod = FundingCarry(cfg, db, log, risk, spot, linear,
                            settings=CSettings(min_hold_seconds=0.0))
        mod._scan_once()
        assert mod.pairs_opened == 0, "negative funding should not open a pair"
        print("OK: skipped negative-funding pair")


def test_c_closes_pair_on_apr_decay():
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "db.db"); log = Logger(td / "log")
        cfg = make_cfg(); risk = RiskManager(cfg, db, log)
        spot = FakeSpotEx({"LITEUSDT": 1050.0})
        linear = FakeLinearEx([
            FundingInfo(symbol="LITEUSDT", funding_rate=0.00286,
                        next_funding_ts=int(time.time() + 3600),
                        annualized_pct=313.0, mark_price=1050.0, open_interest_usd=2_000_000),
        ])
        mod = FundingCarry(cfg, db, log, risk, spot, linear,
                            settings=CSettings(min_hold_seconds=0.0))
        mod._scan_once()
        assert mod.pairs_opened == 1

        # Decay the funding rate below hold threshold
        linear.fundings[0].annualized_pct = 10.0
        linear.fundings[0].funding_rate = 0.00009
        linear._by_sym["LITEUSDT"] = linear.fundings[0]
        mod._manage_once()
        assert mod.pairs_closed == 1
        # Verify both legs closed
        import sqlite3
        conn = sqlite3.connect(td / "db.db"); conn.row_factory = sqlite3.Row
        rows = conn.execute("SELECT * FROM trades WHERE module='C'").fetchall()
        assert all(r["status"] == "closed" for r in rows)
        print("OK: closed pair on APR decay")


def test_c_delta_neutral_pnl_on_price_move():
    """When the underlying price moves, spot and perp legs should offset to ~zero
    (ignoring funding accrual)."""
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "db.db"); log = Logger(td / "log")
        cfg = make_cfg(); risk = RiskManager(cfg, db, log)
        spot = FakeSpotEx({"LITEUSDT": 1000.0})
        linear = FakeLinearEx([
            FundingInfo(symbol="LITEUSDT", funding_rate=0.00286,
                        next_funding_ts=int(time.time() + 3600),
                        annualized_pct=313.0, mark_price=1000.0, open_interest_usd=2_000_000),
        ])
        mod = FundingCarry(cfg, db, log, risk, spot, linear,
                            settings=CSettings(min_hold_seconds=0.0))
        mod._scan_once()

        # Price doubles. Spot leg gains ~100%, perp short loses ~100%. Net ~0.
        spot.prices["LITEUSDT"] = 2000.0
        linear.fundings[0].mark_price = 2000.0
        # Decay funding so the pair closes
        linear.fundings[0].annualized_pct = 5.0
        linear.fundings[0].funding_rate = 0.00001
        linear._by_sym["LITEUSDT"] = linear.fundings[0]
        mod._manage_once()
        assert mod.pairs_closed == 1

        import sqlite3
        conn = sqlite3.connect(td / "db.db"); conn.row_factory = sqlite3.Row
        rows = conn.execute("SELECT * FROM trades WHERE module='C' ORDER BY id").fetchall()
        spot_pnl = next(r["pnl_usd"] for r in rows if json.loads(r["metadata_json"])["leg"] == "spot")
        perp_pnl = next(r["pnl_usd"] for r in rows if json.loads(r["metadata_json"])["leg"] == "perp")
        # spot ~ +qty*(2000-1001) (note ask was 1001 entry)
        # perp ~ qty*(1000 - 2000) = -qty*1000
        # They should be roughly equal in magnitude, opposite signs
        net = spot_pnl + perp_pnl
        per_leg = float(json.loads(rows[0]["metadata_json"])["quote_spent_usd"])
        # Net delta exposure should be small (slippage from spot ask vs perp mid = ~0.1%)
        assert abs(net) < per_leg * 0.05, \
            f"expected near-zero net P&L after delta-neutral move, got ${net:+.2f}"
        print(f"OK: delta-neutral | spot=${spot_pnl:+.2f} perp=${perp_pnl:+.2f} net=${net:+.2f}")


def test_c_respects_max_open_pairs():
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "db.db"); log = Logger(td / "log")
        cfg = make_cfg(); risk = RiskManager(cfg, db, log)
        # Spot prices for 5 fake pairs
        symbols = [f"COIN{i}USDT" for i in range(5)]
        spot = FakeSpotEx({s: 100.0 for s in symbols})
        linear = FakeLinearEx([
            FundingInfo(symbol=s, funding_rate=0.003,
                        next_funding_ts=int(time.time() + 3600),
                        annualized_pct=328.5, mark_price=100.0, open_interest_usd=5_000_000)
            for s in symbols
        ])
        mod = FundingCarry(cfg, db, log, risk, spot, linear,
                            settings=CSettings(max_open_pairs=2))
        mod._scan_once()
        assert mod.pairs_opened == 2, f"expected 2 pairs (cap), got {mod.pairs_opened}"
        print("OK: max_open_pairs cap respected")


def test_c_min_hold_seconds_blocks_premature_close():
    """min_hold_seconds gate must keep the pair open even if APR has decayed,
    until enough time has passed to collect at least one funding payment."""
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "db.db"); log = Logger(td / "log")
        cfg = make_cfg(); risk = RiskManager(cfg, db, log)
        spot = FakeSpotEx({"LITEUSDT": 1050.0})
        linear = FakeLinearEx([
            FundingInfo(symbol="LITEUSDT", funding_rate=0.003,
                        next_funding_ts=int(time.time() + 3600),
                        annualized_pct=328.5, mark_price=1050.0, open_interest_usd=2_000_000),
        ])
        # min_hold = 1 hour (test); APR decay alone shouldn't close before that
        mod = FundingCarry(cfg, db, log, risk, spot, linear,
                            settings=CSettings(min_hold_seconds=3600.0))
        mod._scan_once()
        assert mod.pairs_opened == 1
        # Tank the APR but pair was just opened — should NOT close
        linear.fundings[0].annualized_pct = 5.0
        linear.fundings[0].funding_rate = 0.00001
        linear._by_sym["LITEUSDT"] = linear.fundings[0]
        mod._manage_once()
        assert mod.pairs_closed == 0, "pair closed despite being within min_hold window"
        # Now backdate entry past the min-hold and re-check
        import sqlite3
        conn = sqlite3.connect(td / "db.db")
        conn.execute("UPDATE trades SET entry_at = entry_at - 7200 WHERE module='C'")
        conn.commit()
        mod._manage_once()
        assert mod.pairs_closed == 1, "pair should close once past min_hold + APR decayed"
        print("OK: min_hold_seconds blocks premature APR-decay exit")


def test_c_funding_accrual_increments():
    """Verify funding accrual is added when time advances past an 8h cycle."""
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "db.db"); log = Logger(td / "log")
        cfg = make_cfg(); risk = RiskManager(cfg, db, log)
        spot = FakeSpotEx({"LITEUSDT": 1000.0})
        linear = FakeLinearEx([
            FundingInfo(symbol="LITEUSDT", funding_rate=0.003,
                        next_funding_ts=int(time.time() + 3600),
                        annualized_pct=328.5, mark_price=1000.0, open_interest_usd=2_000_000),
        ])
        mod = FundingCarry(cfg, db, log, risk, spot, linear,
                            settings=CSettings(min_hold_seconds=0.0))
        mod._scan_once()
        # Backdate the perp leg's last_funding_check_ts by 16h (= 2 funding cycles)
        import sqlite3
        conn = sqlite3.connect(td / "db.db"); conn.row_factory = sqlite3.Row
        perp = conn.execute(
            "SELECT * FROM trades WHERE module='C' AND side='short'"
        ).fetchone()
        meta = json.loads(perp["metadata_json"])
        meta["last_funding_check_ts"] = time.time() - 16 * 3600
        conn.execute("UPDATE trades SET metadata_json=? WHERE id=?",
                     (json.dumps(meta), perp["id"]))
        conn.commit()
        # Manage — should accrue 2 funding events
        mod._manage_once()
        # Re-read
        perp2 = conn.execute("SELECT * FROM trades WHERE id=?", (perp["id"],)).fetchone()
        meta2 = json.loads(perp2["metadata_json"])
        accrued = float(meta2.get("funding_accrued_usd", 0))
        # Expected: 2 events * notional($60) * 0.003 = $0.36
        expected = 2 * float(meta["quote_spent_usd"]) * 0.003
        assert abs(accrued - expected) < 0.01, f"expected ~${expected:.2f}, got ${accrued:.2f}"
        print(f"OK: funding accrual = ${accrued:+.4f} (expected ~${expected:.4f})")


if __name__ == "__main__":
    test_c_opens_pair_on_positive_funding()
    test_c_skips_negative_funding()
    test_c_closes_pair_on_apr_decay()
    test_c_delta_neutral_pnl_on_price_move()
    test_c_respects_max_open_pairs()
    test_c_min_hold_seconds_blocks_premature_close()
    test_c_funding_accrual_increments()
    print("\nALL MODULE C TESTS PASSED")
