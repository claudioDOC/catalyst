"""Tests for the live-trading safety layer: two-key arming, per-trade cap,
and the drawdown halt covering every module (incl. D).

Run: .venv/bin/python -m tests.test_live_safety
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from catalyst.config import Config
from catalyst.db import DB
from catalyst.log import Logger
from catalyst.risk import RiskManager, TradeIntent


def base_cfg() -> Config:
    c = Config()
    c.bankroll_usd = 1000.0
    c.alloc_d_pct = 25.0
    c.module_d_enabled = True
    return c


def test_two_key_arming():
    """mode=live alone is NOT live; needs live_armed too."""
    c = Config()
    c.mode = "live"; c.live_armed = False
    assert c.effective_mode() == "shadow" and not c.live_active
    c.live_armed = True
    assert c.effective_mode() == "live" and c.live_active
    c.mode = "shadow"; c.live_armed = True   # armed but shadow mode
    assert c.effective_mode() == "shadow"
    print("OK: two-key arming — both mode=live AND armed required for real orders")


def test_live_per_trade_cap_shrinks():
    """In live, a trade above live_max_trade_usd is shrunk, not rejected."""
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "d.db"); log = Logger(td / "l.log")
        c = base_cfg(); c.mode = "live"; c.live_armed = True
        c.bybit_api_key = "x"; c.bybit_api_secret = "y"  # satisfy validate
        c.live_max_trade_usd = 25.0
        risk = RiskManager(c, db, log)
        d = risk.check(TradeIntent(module="D", symbol="BONKUSDT", exchange="bybit",
                                   side="short", quantity_usd=200.0))
        assert d.approved and abs(d.capped_quantity_usd - 25.0) < 1e-9
        print("OK: live per-trade cap shrinks $200 -> $25")


def test_shadow_ignores_live_cap():
    """Shadow mode must NOT apply the live cap (we want full-size exploration)."""
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "d.db"); log = Logger(td / "l.log")
        c = base_cfg(); c.mode = "shadow"; c.live_max_trade_usd = 25.0
        risk = RiskManager(c, db, log)
        d = risk.check(TradeIntent(module="D", symbol="BONKUSDT", exchange="bybit",
                                   side="short", quantity_usd=200.0))
        # 200 < 250 module alloc, under 50% position cap -> approved unshrunk
        assert d.approved and d.capped_quantity_usd is None
        print("OK: shadow ignores the live per-trade cap")


def test_shadow_pnl_never_masks_or_triggers_live_halt():
    """The bug found 2026-07-08: after arming live, a purely-shadow close
    reported as if it were real account PnL, and (far worse) the SAME
    mode-blind number fed the drawdown halt. A shadow gain must not mask a
    real loss (halt must still fire); a shadow loss must not falsely halt
    live trading over paper money."""
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "d.db"); log = Logger(td / "l.log")
        c = base_cfg(); c.mode = "live"; c.live_armed = True
        c.bybit_api_key = "x"; c.bybit_api_secret = "y"
        c.daily_drawdown_halt_pct = 15.0   # -15% of $1000 = -$150 threshold
        risk = RiskManager(c, db, log)

        # Insert a real trade that lost $160 (breaches -$150) alongside a
        # big shadow WIN that would fully mask it in the old mode-blind sum.
        # db.close_trade() only updates the trades row; pnl_daily (the mixed
        # figure) is populated via risk.record_trade_closed(), same as every
        # module's real close path — replicate that here.
        tid_live = db.insert_trade(module="D", mode="live", symbol="XUSDT",
                                   exchange="bybit", side="short", quantity=1.0,
                                   entry_price=100.0)
        db.close_trade(tid_live, exit_price=260.0, pnl_usd=-160.0)
        risk.record_trade_closed("D", -160.0)
        tid_shadow = db.insert_trade(module="D", mode="shadow", symbol="YUSDT",
                                     exchange="bybit", side="short", quantity=1.0,
                                     entry_price=100.0)
        db.close_trade(tid_shadow, exit_price=1.0, pnl_usd=+500.0)
        risk.record_trade_closed("D", +500.0)

        snap = risk.status_snapshot()
        assert snap["day_pnl_live_usd"] == -160.0, "live PnL must be the real -$160, not masked"
        assert snap["day_pnl_usd"] == 340.0, "the mixed figure is +$340 — exactly why it's unsafe alone"

        d = risk.check(TradeIntent(module="D", symbol="ZUSDT", exchange="bybit",
                                   side="short", quantity_usd=10.0))
        assert not d.approved, "the real -$160 loss must halt live trading despite the shadow win"
        print("OK: shadow gain does not mask a real drawdown breach — halt still fires")


def test_shadow_loss_does_not_falsely_halt_live():
    """The mirror case: a big shadow LOSS must not halt live trading when
    real PnL is fine."""
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "d.db"); log = Logger(td / "l.log")
        c = base_cfg(); c.mode = "live"; c.live_armed = True
        c.bybit_api_key = "x"; c.bybit_api_secret = "y"
        c.daily_drawdown_halt_pct = 15.0
        risk = RiskManager(c, db, log)
        tid_shadow = db.insert_trade(module="D", mode="shadow", symbol="YUSDT",
                                     exchange="bybit", side="short", quantity=1.0,
                                     entry_price=100.0)
        db.close_trade(tid_shadow, exit_price=500.0, pnl_usd=-400.0)   # huge paper loss
        d = risk.check(TradeIntent(module="D", symbol="ZUSDT", exchange="bybit",
                                   side="short", quantity_usd=10.0))
        assert d.approved, "a shadow loss must never halt real trading"
        print("OK: shadow loss does not falsely halt live trading")


def test_exposure_is_mode_scoped():
    """A stale shadow position must not eat into the live module allocation
    cap — the exact bug that blocked Module D from ever opening a live trade."""
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "d.db"); log = Logger(td / "l.log")
        c = base_cfg(); c.mode = "live"; c.live_armed = True
        c.bybit_api_key = "x"; c.bybit_api_secret = "y"
        c.alloc_d_pct = 25.0   # $250 of $1000
        risk = RiskManager(c, db, log)
        # Stale OPEN shadow position sized bigger than the live allocation.
        db.insert_trade(module="D", mode="shadow", symbol="STALEUSDT",
                        exchange="bybit", side="short", quantity=1.0, entry_price=500.0)
        d = risk.check(TradeIntent(module="D", symbol="ZUSDT", exchange="bybit",
                                   side="short", quantity_usd=50.0))
        assert d.approved, "a stale shadow position must not consume the live allocation"
        print("OK: module exposure cap is mode-scoped — stale shadow position ignored")


def test_drawdown_halt_covers_module_d():
    """The daily-drawdown halt must halt D too (was the missing-module bug)."""
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "d.db"); log = Logger(td / "l.log")
        c = base_cfg()
        c.daily_drawdown_halt_pct = 15.0
        risk = RiskManager(c, db, log)
        # Book a REAL loss beyond the daily halt threshold (-$150 on $1000 =
        # -15%) — must be an actual mode='live' closed trade, since the halt
        # reads day_pnl_live() straight off the trades table (see the
        # shadow-masking tests above for why record_trade_closed alone isn't enough).
        tid = db.insert_trade(module="D", mode="live", symbol="BONKUSDT",
                              exchange="bybit", side="short", quantity=1.0, entry_price=100.0)
        db.close_trade(tid, exit_price=260.0, pnl_usd=-160.0)
        risk.record_trade_closed("D", -160.0)
        d = risk.check(TradeIntent(module="D", symbol="BONKUSDT", exchange="bybit",
                                   side="short", quantity_usd=10.0))
        assert not d.approved, "D should be blocked by daily drawdown halt"
        st = db.get_module_state("D")
        assert st and st["status"] == "halted", "D module state must be halted"
        print("OK: daily drawdown halt now covers Module D")


if __name__ == "__main__":
    test_two_key_arming()
    test_live_per_trade_cap_shrinks()
    test_shadow_ignores_live_cap()
    test_shadow_pnl_never_masks_or_triggers_live_halt()
    test_shadow_loss_does_not_falsely_halt_live()
    test_exposure_is_mode_scoped()
    test_drawdown_halt_covers_module_d()
    print("\nALL LIVE-SAFETY TESTS PASSED")
