"""End-to-end test for Module E (bounce buyer / longs) in shadow mode.

The behaviours that matter here are the ones that would cost real money if
Module E is ever armed:
  - it must NOT buy before the -8% trigger (that's the whole thesis)
  - it must NOT buy while Module D is short the same symbol (position netting)
  - it must exit on TP / SL / time cap
  - it must stay shadow unless BOTH live keys are turned
  - a restart must not silently drop pending candidates

Run: .venv/bin/python -m tests.test_module_e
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
from catalyst.exchanges.base import ExchangeBase, Orderbook, OrderResult, Ticker
from catalyst.executor import Executor
from catalyst.log import Logger
from catalyst.modules.e_bounce import BounceBuyer, ESettings
from catalyst.risk import RiskManager


class FakeExchange(ExchangeBase):
    name = "fake-linear"

    def __init__(self) -> None:
        self.prices: dict[str, float] = {"HACKEDUSDT": 1.00}
        self.depth_size: float = 100000.0

    def set_price(self, symbol: str, price: float) -> None:
        self.prices[symbol] = price

    def get_ticker(self, symbol: str) -> Ticker | None:
        p = self.prices.get(symbol)
        if p is None:
            return None
        return Ticker(symbol=symbol, last_price=p, bid=p * 0.999, ask=p * 1.001)

    def get_orderbook(self, symbol: str, depth: int = 50) -> Orderbook | None:
        p = self.prices.get(symbol)
        if p is None:
            return None
        asks = [(p * (1 + 0.001 + 0.0005 * i), self.depth_size) for i in range(5)]
        bids = [(p * (1 - 0.001 - 0.0005 * i), self.depth_size) for i in range(5)]
        return Orderbook(symbol=symbol, asks=asks, bids=bids)

    def has_symbol(self, symbol: str) -> bool:
        return symbol in self.prices

    def has_linear_symbol(self, symbol: str) -> bool:
        return symbol in self.prices

    def place_market_buy(self, symbol: str, quote_amount_usd: float) -> OrderResult:
        raise AssertionError("live order hit in shadow test")

    def place_market_sell(self, symbol: str, base_quantity: float) -> OrderResult:
        raise AssertionError("live order hit in shadow test")

    def place_market_buy_base(self, symbol, base_quantity, reduce_only=False):
        raise AssertionError("live order hit in shadow test")

    def get_balance(self, asset: str = "USDT") -> float:
        return 1000.0


def make_cfg() -> Config:
    c = Config()
    c.bankroll_usd = 1000.0
    c.alloc_e_pct = 10.0
    c.module_e_enabled = True
    c.mode = "shadow"
    return c


def insert_bad_news(db: DB, source_id: str, event_type: str = "hack_exploit",
                    confidence: int = 85, token: str = "HACKED",
                    title: str = "") -> int:
    eid = db.insert_event("cryptopanic", source_id, title or f"{token} exploited", "", "", {})
    assert eid
    db.mark_event_classified(
        eid,
        {"event_type": event_type, "tokens": [token], "confidence": confidence,
         "reasoning": "test"},
        action="shadow_consider",
    )
    return eid


def build(td: Path, settings: ESettings | None = None):
    db = DB(td / "e.db")
    log = Logger(td / "e.log")
    cfg = make_cfg()
    risk = RiskManager(cfg, db, log)
    ex = FakeExchange()
    executor = Executor(exchange=ex, log=log, mode="shadow")
    mod = BounceBuyer(cfg, db, log, risk, executor, settings=settings)
    return db, cfg, ex, mod


def test_e_waits_for_the_drop():
    """The entire thesis: no buy at the event, only after -8%."""
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db, cfg, ex, mod = build(td)
        insert_bad_news(db, "e1")
        mod._process_new_signals()
        assert mod.watchlisted == 1 and mod.positions_opened == 0, "bought at the event"

        # -5%: not deep enough
        ex.set_price("HACKEDUSDT", 0.95)
        mod._check_triggers()
        assert mod.positions_opened == 0, "bought before the -8% trigger"

        # -9%: fires
        ex.set_price("HACKEDUSDT", 0.91)
        mod._check_triggers()
        assert mod.positions_opened == 1, "did not buy after the -8% trigger"
        t = db.open_trades(module="E")[0]
        assert t["side"] == "long" and t["mode"] == "shadow"
        meta = json.loads(t["metadata_json"])
        assert meta["ref_price"] == 1.00
        print(f"OK: waited for the drop, bought at {t['entry_price']:.4f} "
              f"({meta['entry_drop_pct']:.1f}% below ref)")


def test_e_skips_when_d_is_short():
    """Position netting: a long while D is short the same symbol would reduce
    D's position instead of opening one. Measured cost of skipping: none."""
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db, cfg, ex, mod = build(td)
        db.insert_trade(module="D", mode="shadow", symbol="HACKEDUSDT",
                        exchange="fake-linear", side="short", quantity=10.0,
                        entry_price=1.0, event_id=None, metadata={})
        insert_bad_news(db, "e2")
        mod._process_new_signals()
        ex.set_price("HACKEDUSDT", 0.90)
        mod._check_triggers()
        assert mod.positions_opened == 0 and mod.skipped_d_open == 1, \
            "opened a long into D's open short"
        print("OK: skipped while Module D holds the same symbol")


def test_e_take_profit_and_stop():
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db, cfg, ex, mod = build(td)
        insert_bad_news(db, "e3")
        mod._process_new_signals()
        ex.set_price("HACKEDUSDT", 0.90)
        mod._check_triggers()
        assert mod.positions_opened == 1
        entry = db.open_trades(module="E")[0]["entry_price"]

        ex.set_price("HACKEDUSDT", entry * 1.05)      # +5%: hold
        mod._check_exits()
        assert mod.positions_closed == 0
        ex.set_price("HACKEDUSDT", entry * 1.12)      # +12%: take profit
        mod._check_exits()
        assert mod.positions_closed == 1
        row = db._conn().execute("SELECT * FROM trades WHERE module='E'").fetchone()
        assert row["pnl_usd"] > 0
        print(f"OK: take-profit closed at +12% for ${row['pnl_usd']:+.2f}")

    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db, cfg, ex, mod = build(td)
        insert_bad_news(db, "e4")
        mod._process_new_signals()
        ex.set_price("HACKEDUSDT", 0.90)
        mod._check_triggers()
        entry = db.open_trades(module="E")[0]["entry_price"]
        ex.set_price("HACKEDUSDT", entry * 0.90)      # -10%: stop
        mod._check_exits()
        assert mod.positions_closed == 1
        row = db._conn().execute("SELECT * FROM trades WHERE module='E'").fetchone()
        assert row["pnl_usd"] < 0
        print(f"OK: stop-loss closed at -10% for ${row['pnl_usd']:+.2f}")


def test_e_time_cap():
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db, cfg, ex, mod = build(td, settings=ESettings(hold_max_seconds=0.0))
        insert_bad_news(db, "e5")
        mod._process_new_signals()
        ex.set_price("HACKEDUSDT", 0.90)
        mod._check_triggers()
        assert mod.positions_opened == 1
        mod._check_exits()
        assert mod.positions_closed == 1, "time cap did not fire"
        print("OK: time cap closes the position")


def test_e_watch_expires():
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db, cfg, ex, mod = build(td, settings=ESettings(watch_window_s=0.0))
        insert_bad_news(db, "e6")
        mod._process_new_signals()
        assert mod.watchlisted == 1
        mod._check_triggers()
        assert mod.watch_expired == 1 and mod.positions_opened == 0
        print("OK: watch window expires without a trade")


def test_e_watchlist_survives_restart():
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db, cfg, ex, mod = build(td)
        insert_bad_news(db, "e7")
        mod._process_new_signals()
        assert len(mod._watch) == 1
        mod._persist_watchlist()

        log = Logger(td / "e2.log")
        risk = RiskManager(cfg, db, log)
        mod2 = BounceBuyer(cfg, db, log, risk,
                           Executor(exchange=ex, log=log, mode="shadow"))
        mod2._restore_watchlist()
        assert len(mod2._watch) == 1, "pending candidate lost across restart"
        ex.set_price("HACKEDUSDT", 0.90)
        mod2._check_triggers()
        assert mod2.positions_opened == 1
        print("OK: watchlist survives a restart and still fires")


def test_e_is_shadow_unless_both_keys():
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db, cfg, ex, mod = build(td)
        cfg.mode = "live"
        cfg.live_armed = True
        cfg.e_live = False
        assert mod._live() is False, "E went live without its own gate"
        cfg.e_live = True
        assert mod._live() is True
        cfg.live_armed = False
        assert mod._live() is False, "E went live without the bot being armed"
        print("OK: live requires BOTH the bot arm and e_live")


def test_e_vetoes_carry_over_from_d():
    """Majors blocklist, maintenance notices and the ticker guard apply on the
    long side too — a non-event has no overshoot to buy back."""
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db, cfg, ex, mod = build(td)
        ex.set_price("ADAUSDT", 1.0)
        insert_bad_news(db, "e8", token="ADA")
        ex.set_price("COREUSDT", 1.0)
        insert_bad_news(db, "e9", token="CORE", event_type="hack_exploit",
                        title="Coreum bridge flaw drains funds")
        insert_bad_news(db, "e10", event_type="delisting", token="HACKED",
                        title="Binance to Delist 7 Spot Trading Pairs Including FOO/BTC")
        mod._process_new_signals()
        assert mod.watchlisted == 0, "a vetoed event reached the watchlist"
        assert mod.skipped_tok_mismatch == 1
        print("OK: majors / maintenance / ticker-collision vetoes apply to E")


if __name__ == "__main__":
    test_e_waits_for_the_drop()
    test_e_skips_when_d_is_short()
    test_e_take_profit_and_stop()
    test_e_time_cap()
    test_e_watch_expires()
    test_e_watchlist_survives_restart()
    test_e_is_shadow_unless_both_keys()
    test_e_vetoes_carry_over_from_d()
    print("ALL MODULE E TESTS PASSED")
