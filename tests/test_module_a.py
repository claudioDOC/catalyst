"""End-to-end test for Module A in shadow mode with a fake exchange.

Run: .venv/bin/python -m tests.test_module_a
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
from catalyst.modules.a_event_sniper import EventSniper, A_TRADEABLE_TYPES, ASettings
from catalyst.risk import RiskManager


class FakeExchange(ExchangeBase):
    """Deterministic in-memory exchange. Module A can buy/sell against it
    and we control the price evolution."""

    name = "fake"

    def __init__(self) -> None:
        # Symbol -> current mid price (we synthesize book around mid)
        self.prices: dict[str, float] = {"BLENDUSDT": 1.00, "BTCUSDT": 80000.0}
        self.depth_size: float = 10000.0   # base units per level — generous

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
        # Synthesize a thin book around mid with a small spread
        asks = [(p * (1 + 0.001 + 0.0005 * i), self.depth_size) for i in range(5)]
        bids = [(p * (1 - 0.001 - 0.0005 * i), self.depth_size) for i in range(5)]
        return Orderbook(symbol=symbol, asks=asks, bids=bids)

    def has_symbol(self, symbol: str) -> bool:
        return symbol in self.prices

    def place_market_buy(self, symbol: str, quote_amount_usd: float) -> OrderResult:
        # In our tests we run in shadow mode so this should not be called.
        raise AssertionError("place_market_buy hit in shadow test — shadow mode regression")

    def place_market_sell(self, symbol: str, base_quantity: float) -> OrderResult:
        raise AssertionError("place_market_sell hit in shadow test — shadow mode regression")

    def get_balance(self, asset: str = "USDT") -> float:
        return 1000.0


def make_config() -> Config:
    c = Config()
    c.bankroll_usd = 1000.0
    c.alloc_a_pct = 40.0
    c.module_a_enabled = True
    c.mode = "shadow"
    return c


def insert_classified_event(db: DB, source: str, source_id: str,
                             title: str, classification: dict) -> int:
    eid = db.insert_event(source, source_id, title, "", "", {})
    assert eid
    action = "shadow_consider" if classification.get("confidence", 0) >= 60 and \
        classification.get("event_type") in ("listing", "hack_exploit", "roadmap", "memecoin_launch") else "skip"
    db.mark_event_classified(eid, classification, action=action)
    return eid


def test_module_a_acts_on_listing_with_high_confidence():
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "test.db")
        log = Logger(td / "test.log")
        cfg = make_config()
        risk = RiskManager(cfg, db, log)
        fx = FakeExchange()
        executor = Executor(exchange=fx, log=log, mode="shadow")
        mod = EventSniper(cfg, db, log, risk, executor)

        # Insert a tradeable event: BLEND listing with high confidence
        # Coinbase, not a Korean venue: Korean listings are demoted to the
        # same-venue profile since the 2026-08-15 autopsy, so they can no
        # longer stand in for cross-venue conviction here.
        eid = insert_classified_event(db, "coinbase_products", "u1",
                                       "Coinbase lists BLEND",
                                       {"event_type": "listing", "tokens": ["BLEND"],
                                        "exchanges": ["coinbase"], "confidence": 92,
                                        "reasoning": "explicit listing"})

        # Direct call to _process_new_signals
        mod._process_new_signals()
        assert mod.positions_opened == 1, f"expected 1 position opened, got {mod.positions_opened}"
        # Verify trade is in DB
        rows = db.open_trades(module="A")
        assert len(rows) == 1
        t = rows[0]
        assert t["symbol"] == "BLENDUSDT"
        assert t["mode"] == "shadow"
        assert t["entry_price"] > 0
        # Coinbase announced, we buy on Bybit -> cross-venue conviction sizing
        expected_quote = cfg.alloc_usd("A") * mod.s.position_fraction * mod.s.cross_venue_size_mult
        meta = json.loads(t["metadata_json"])
        assert abs(meta["quote_spent_usd"] - expected_quote) < 0.01
        assert meta["cross_venue"] is True
        assert meta["tp_pct"] is None and meta["trail_pct"] == mod.s.cross_venue_trail_pct
        print(f"OK: opened CROSS-VENUE position {t['symbol']} ${meta['quote_spent_usd']:.2f} "
              f"(1.5x conviction) @ {t['entry_price']:.6f}")


def test_module_a_skips_low_confidence():
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "test.db")
        log = Logger(td / "test.log")
        cfg = make_config()
        risk = RiskManager(cfg, db, log)
        fx = FakeExchange()
        executor = Executor(exchange=fx, log=log, mode="shadow")
        mod = EventSniper(cfg, db, log, risk, executor)

        # Conf=65 is above classifier tradeable threshold (60) but below Module A's (70)
        insert_classified_event(db, "x", "x1", "Marginal listing",
                                 {"event_type": "listing", "tokens": ["BLEND"],
                                  "exchanges": ["x"], "confidence": 65, "reasoning": "weak"})
        mod._process_new_signals()
        assert mod.positions_opened == 0
        print("OK: skipped low-confidence event")


def test_module_a_skips_unknown_symbol():
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "test.db")
        log = Logger(td / "test.log")
        cfg = make_config()
        risk = RiskManager(cfg, db, log)
        fx = FakeExchange()
        executor = Executor(exchange=fx, log=log, mode="shadow")
        mod = EventSniper(cfg, db, log, risk, executor)
        # XYZ is not in fake exchange's symbol set
        insert_classified_event(db, "x", "x2", "Random alt listing",
                                 {"event_type": "listing", "tokens": ["XYZUNKNOWN"],
                                  "exchanges": ["x"], "confidence": 95, "reasoning": "x"})
        mod._process_new_signals()
        assert mod.positions_opened == 0
        print("OK: skipped event with unlisted symbol")


def test_module_a_exit_take_profit():
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "test.db")
        log = Logger(td / "test.log")
        cfg = make_config()
        risk = RiskManager(cfg, db, log)
        fx = FakeExchange()
        executor = Executor(exchange=fx, log=log, mode="shadow")
        mod = EventSniper(cfg, db, log, risk, executor)

        # Bybit's own announcement -> same-venue: half size, legacy fixed-TP exits
        insert_classified_event(db, "bybit_ann", "y1", "BLEND listing on Bybit",
                                 {"event_type": "listing", "tokens": ["BLEND"],
                                  "exchanges": ["bybit"], "confidence": 95, "reasoning": "x"})
        mod._process_new_signals()
        assert mod.positions_opened == 1
        t = db.open_trades(module="A")[0]
        entry = t["entry_price"]
        meta = json.loads(t["metadata_json"])
        assert meta["cross_venue"] is False
        expected_quote = cfg.alloc_usd("A") * mod.s.position_fraction * mod.s.same_venue_size_mult
        assert abs(meta["quote_spent_usd"] - expected_quote) < 0.01

        # Pump price 20% — take-profit at 15% should fire
        new_price = entry * 1.20
        fx.set_price("BLENDUSDT", new_price)
        mod._check_exits()
        assert mod.positions_closed == 1
        # Verify trade is now closed in DB with positive PnL
        import sqlite3
        conn = sqlite3.connect(td / "test.db")
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM trades WHERE module = 'A' LIMIT 1").fetchone()
        assert row["status"] == "closed"
        assert row["pnl_usd"] > 0, f"expected positive PnL, got {row['pnl_usd']}"
        print(f"OK: take-profit exit | entry={entry:.6f} exit={row['exit_price']:.6f} "
              f"pnl=${row['pnl_usd']:+.2f}")


def test_module_a_exit_stop_loss():
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "test.db")
        log = Logger(td / "test.log")
        cfg = make_config()
        risk = RiskManager(cfg, db, log)
        fx = FakeExchange()
        executor = Executor(exchange=fx, log=log, mode="shadow")
        mod = EventSniper(cfg, db, log, risk, executor)

        insert_classified_event(db, "z", "z1", "BLEND listing",
                                 {"event_type": "listing", "tokens": ["BLEND"],
                                  "exchanges": ["x"], "confidence": 95, "reasoning": "x"})
        mod._process_new_signals()
        entry = db.open_trades(module="A")[0]["entry_price"]
        # Dump price 12% — stop-loss at 8% should fire
        fx.set_price("BLENDUSDT", entry * 0.88)
        mod._check_exits()
        assert mod.positions_closed == 1
        import sqlite3
        conn = sqlite3.connect(td / "test.db")
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM trades WHERE module = 'A' LIMIT 1").fetchone()
        assert row["status"] == "closed"
        assert row["pnl_usd"] < 0
        # Daily PnL should reflect the loss
        from datetime import datetime, timezone
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        day = db.day_pnl(today)
        assert day < 0
        print(f"OK: stop-loss exit | entry={entry:.6f} exit={row['exit_price']:.6f} "
              f"pnl=${row['pnl_usd']:+.2f} | day_pnl=${day:+.2f}")


def test_module_a_cross_venue_trail_lets_winner_run():
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "test.db")
        log = Logger(td / "test.log")
        cfg = make_config()
        risk = RiskManager(cfg, db, log)
        fx = FakeExchange()
        executor = Executor(exchange=fx, log=log, mode="shadow")
        mod = EventSniper(cfg, db, log, risk, executor)

        insert_classified_event(db, "coinbase_products", "cv1", "Coinbase lists BLEND",
                                 {"event_type": "listing", "tokens": ["BLEND"],
                                  "exchanges": ["coinbase"], "confidence": 95, "reasoning": "x"})
        mod._process_new_signals()
        assert mod.positions_opened == 1
        entry = db.open_trades(module="A")[0]["entry_price"]

        # +20% would have hit the legacy +15% TP — cross-venue must NOT cash out
        fx.set_price("BLENDUSDT", entry * 1.20)
        mod._check_exits()
        assert mod.positions_closed == 0, "cross-venue winner must not be cut at +15%"

        # Run to +50% (peak), then fade 12% off peak -> 10% trail fires with profit locked
        fx.set_price("BLENDUSDT", entry * 1.50)
        mod._check_exits()
        assert mod.positions_closed == 0
        fx.set_price("BLENDUSDT", entry * 1.50 * 0.88)
        mod._check_exits()
        assert mod.positions_closed == 1
        import sqlite3
        conn = sqlite3.connect(td / "test.db")
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM trades WHERE module = 'A' LIMIT 1").fetchone()
        assert row["status"] == "closed"
        assert row["pnl_usd"] > 0, "trailing exit must lock profit from the +50% run"
        meta = json.loads(row["metadata_json"])
        assert abs(float(meta["peak_price"]) - entry * 1.50) / entry < 0.01
        print(f"OK: cross-venue trail | rode +20% past legacy TP, peaked +50%, "
              f"exited pnl=${row['pnl_usd']:+.2f}")


def test_module_a_korean_listings_demoted():
    """2026-08-15 autopsy: Upbit/Bithumb listing longs went 0/4 (-$2.77), each
    sized 1.5x on a cross-venue thesis that does not hold for Korea — the KRW
    pump does not chase the USDT pair. They must now trade the conservative
    same-venue profile: 0.5x size, fixed TP/SL, 60min hold."""
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "test.db")
        log = Logger(td / "test.log")
        cfg = make_config()
        risk = RiskManager(cfg, db, log)
        fx = FakeExchange()
        executor = Executor(exchange=fx, log=log, mode="shadow")
        mod = EventSniper(cfg, db, log, risk, executor)

        for i, src in enumerate(("upbit_ann", "bithumb_notices")):
            tok = f"KR{i}"
            fx.set_price(f"{tok}USDT", 1.0)
            insert_classified_event(db, src, f"kr{i}", f"{src} lists {tok}",
                                    {"event_type": "listing", "tokens": [tok],
                                     "exchanges": ["upbit"], "confidence": 95,
                                     "reasoning": "korean listing"})
        mod._process_new_signals()
        assert mod.positions_opened == 2, "korean listings must still trade (demoted, not vetoed)"
        expected = cfg.alloc_usd("A") * mod.s.position_fraction * mod.s.same_venue_size_mult
        for t in db.open_trades(module="A"):
            meta = json.loads(t["metadata_json"])
            assert meta["cross_venue"] is False, f"{t['symbol']}: korean source got cross-venue conviction"
            assert abs(meta["quote_spent_usd"] - expected) < 0.01, \
                f"{t['symbol']}: expected 0.5x sizing, got ${meta['quote_spent_usd']:.2f}"
            assert meta["tp_pct"] == mod.s.take_profit_pct and meta["trail_pct"] is None
            assert meta["hold_max_s"] == mod.s.hold_max_seconds
        print(f"OK: korean listings demoted to same-venue profile (${expected:.2f}, fixed TP/SL, 60min)")


def test_module_a_symbol_cooldown_blocks_republished_news():
    """Trades 183+184 (2026-08-18): KuCoin published the SAME listing notice
    twice under different annIds, 4h apart. A bought, held the full 240min
    cap, closed -$0.16, and re-entered the same token 2s later. One entry per
    token per cooldown window, whatever the source."""
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "test.db")
        log = Logger(td / "test.log")
        cfg = make_config()
        risk = RiskManager(cfg, db, log)
        fx = FakeExchange()
        executor = Executor(exchange=fx, log=log, mode="shadow")
        mod = EventSniper(cfg, db, log, risk, executor)

        title = "KuCoin Spot to List Tokenized Stocks: BLEND, TSLAX"
        insert_classified_event(db, "kucoin_ann", "ann1", title,
                                {"event_type": "listing", "tokens": ["BLEND"],
                                 "exchanges": ["kucoin"], "confidence": 95, "reasoning": "x"})
        mod._process_new_signals()
        assert mod.positions_opened == 1

        # a republish while the position is still OPEN is blocked by the
        # DB-backed check even with the in-memory map cleared (restart case)
        mod._symbol_cooldown.clear()
        insert_classified_event(db, "kucoin_ann", "ann1b", title,
                                {"event_type": "listing", "tokens": ["BLEND"],
                                 "exchanges": ["kucoin"], "confidence": 95, "reasoning": "x"})
        mod._process_new_signals()
        assert mod.positions_opened == 1, "stacked a second position on a held token"

        # close it out, as the 240min cap did live
        for tr in db.open_trades(module="A"):
            db.close_trade(tr["id"], exit_price=tr["entry_price"] * 0.99, pnl_usd=-0.16)

        # republished under a NEW id -> must not re-enter
        insert_classified_event(db, "kucoin_ann", "ann2", title,
                                {"event_type": "listing", "tokens": ["BLEND"],
                                 "exchanges": ["kucoin"], "confidence": 95, "reasoning": "x"})
        mod._process_new_signals()
        assert mod.positions_opened == 1, "republished announcement re-entered the same token"
        assert mod.dup_skips == 2, "expected one DB-backed skip + one cooldown skip"

        # a DIFFERENT token is unaffected
        fx.set_price("OTHERUSDT", 2.0)
        insert_classified_event(db, "kucoin_ann", "ann3", "KuCoin lists OTHER",
                                {"event_type": "listing", "tokens": ["OTHER"],
                                 "exchanges": ["kucoin"], "confidence": 95, "reasoning": "x"})
        mod._process_new_signals()
        assert mod.positions_opened == 2, "cooldown must be per symbol, not global"
        print("OK: symbol cooldown blocks republished news, other tokens unaffected")


def test_module_a_ticker_collision_guard():
    """Trade 182: OKX announced ENSO, A bought ENS (Ethereum Name Service)."""
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "test.db")
        log = Logger(td / "test.log")
        cfg = make_config()
        risk = RiskManager(cfg, db, log)
        fx = FakeExchange()
        fx.set_price("ENSUSDT", 20.0)
        executor = Executor(exchange=fx, log=log, mode="shadow")
        mod = EventSniper(cfg, db, log, risk, executor)

        insert_classified_event(db, "okx_ann", "ens1",
                                "OKX to list ENSOUSD, DYDXUSD, OPNUSD X-Perps",
                                {"event_type": "listing", "tokens": ["ENS"],
                                 "exchanges": ["okx"], "confidence": 95, "reasoning": "x"})
        mod._process_new_signals()
        assert mod.positions_opened == 0 and mod.skipped_tok_mismatch == 1, \
            "bought the wrong project on a prefix-collision ticker"
        print("OK: ticker-collision guard active in Module A (ENS/ENSO)")


def test_module_a_respects_risk_halt():
    """Halt Module A via DB, verify it refuses to act."""
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "test.db")
        log = Logger(td / "test.log")
        cfg = make_config()
        risk = RiskManager(cfg, db, log)
        fx = FakeExchange()
        executor = Executor(exchange=fx, log=log, mode="shadow")
        mod = EventSniper(cfg, db, log, risk, executor)

        db.set_module_state("A", "halted", "test_halt")
        insert_classified_event(db, "h", "h1", "BLEND listing",
                                 {"event_type": "listing", "tokens": ["BLEND"],
                                  "exchanges": ["x"], "confidence": 99, "reasoning": "x"})
        mod._process_new_signals()
        assert mod.positions_opened == 0
        print("OK: refused trade while module halted")


def test_module_a_falls_back_to_perp_when_not_on_spot():
    """When a listing token is not on spot but IS on linear perp, Module A should
    open via the perp executor and tag the trade venue accordingly."""
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "test.db")
        log = Logger(td / "test.log")
        cfg = make_config()
        risk = RiskManager(cfg, db, log)
        # Spot exchange knows BTC; linear knows TRADFI + BTC; we'll trigger TRADFI
        spot = FakeExchange()
        spot.prices.pop("BLENDUSDT", None)        # not on spot
        linear = FakeExchange()
        linear.prices = {"BLENDUSDT": 1.00, "QCOMUSDT": 200.0}
        spot_ex = Executor(exchange=spot, log=log, mode="shadow")
        linear_ex = Executor(exchange=linear, log=log, mode="shadow")
        mod = EventSniper(cfg, db, log, risk, spot_ex, linear_executor=linear_ex)

        eid = insert_classified_event(db, "bybit_ann", "perp1",
                                       "Bybit lists QCOM perpetual",
                                       {"event_type": "listing", "tokens": ["QCOM"],
                                        "exchanges": ["bybit"], "confidence": 92,
                                        "reasoning": "perp listing"})
        mod._process_new_signals()
        assert mod.positions_opened == 1
        rows = db.open_trades(module="A")
        assert len(rows) == 1
        meta = json.loads(rows[0]["metadata_json"])
        assert meta["venue"] == "linear-perp", f"expected perp venue, got {meta['venue']}"
        print(f"OK: perp fallback opened {rows[0]['symbol']} on {meta['venue']}")


def test_module_a_skips_when_neither_spot_nor_perp():
    """Symbol on neither venue should still get skipped (off_bybit counter)."""
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "test.db")
        log = Logger(td / "test.log")
        cfg = make_config()
        risk = RiskManager(cfg, db, log)
        spot = FakeExchange()
        linear = FakeExchange()
        # Strip both
        spot.prices = {}
        linear.prices = {}
        spot_ex = Executor(exchange=spot, log=log, mode="shadow")
        linear_ex = Executor(exchange=linear, log=log, mode="shadow")
        mod = EventSniper(cfg, db, log, risk, spot_ex, linear_executor=linear_ex)
        insert_classified_event(db, "x", "x9", "Random listing",
                                 {"event_type": "listing", "tokens": ["NEVER"],
                                  "exchanges": ["x"], "confidence": 95, "reasoning": "x"})
        mod._process_new_signals()
        assert mod.positions_opened == 0
        assert mod.skipped_not_on_bybit == 1
        print("OK: skipped event with no venue available")


def test_module_a_skips_stablecoin_listings():
    """Regression 2026-07-28 (trade 139): went long RLUSD on its Upbit listing
    — a pegged asset that cannot pump. Listings of stables/majors must skip."""
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "test.db")
        log = Logger(td / "test.log")
        cfg = make_config()
        risk = RiskManager(cfg, db, log)
        fx = FakeExchange()
        fx.prices["RLUSDUSDT"] = 1.00   # symbol exists on the venue
        executor = Executor(exchange=fx, log=log, mode="shadow")
        mod = EventSniper(cfg, db, log, risk, executor)
        insert_classified_event(db, "upbit_ann", "st1", "RLUSD new listing",
                                 {"event_type": "listing", "tokens": ["RLUSD"],
                                  "exchanges": ["upbit"], "confidence": 95,
                                  "reasoning": "x"})
        mod._process_new_signals()
        assert mod.positions_opened == 0, "pegged assets must never be longed on listings"
        print("OK: stablecoin listing skipped (pegged assets can't pump)")


def test_module_a_ignores_non_tradeable_types():
    """Classifier may mark partnership as tradeable; Module A's whitelist is narrower."""
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "test.db")
        log = Logger(td / "test.log")
        cfg = make_config()
        risk = RiskManager(cfg, db, log)
        fx = FakeExchange()
        executor = Executor(exchange=fx, log=log, mode="shadow")
        mod = EventSniper(cfg, db, log, risk, executor)

        # hack_exploit is in classifier's tradeable set but NOT in Module A's
        eid = db.insert_event("x", "ne1", "BLEND protocol hacked", "", "", {})
        db.mark_event_classified(eid, {"event_type": "hack_exploit", "tokens": ["BLEND"],
                                        "exchanges": [], "confidence": 90, "reasoning": "x"},
                                  action="shadow_consider")
        mod._process_new_signals()
        assert mod.positions_opened == 0
        print("OK: refused hack_exploit (Module A is long-spot only)")


def test_module_a_live_spot_exit_clamps_to_free_balance():
    """Fee-on-buy regression: Bybit deducts the spot fee from the received base
    asset, so the wallet holds less than the recorded entry qty. A live spot
    exit must sell the actual free balance, not the recorded qty (which fails
    'Insufficient balance' forever)."""
    class LiveFake(FakeExchange):
        name = "bybit"
        def __init__(self, free_base: float) -> None:
            super().__init__()
            self.prices["DATAUSDT"] = 0.30
            self.free_base = free_base
            self.sold_qty: float | None = None
        def get_balance(self, asset: str = "USDT") -> float:
            if asset == "DATA":
                return self.free_base
            return 1000.0
        def place_market_sell(self, symbol: str, base_quantity: float) -> OrderResult:
            self.sold_qty = base_quantity
            return OrderResult(ok=True, order_id="1", filled_qty=base_quantity,
                               avg_price=self.prices[symbol] * 0.999,
                               quote_spent=base_quantity * self.prices[symbol] * 0.999,
                               msg="ok")

    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "test.db")
        log = Logger(td / "test.log")
        cfg = make_config()
        risk = RiskManager(cfg, db, log)
        recorded_qty = 28.345
        free = 28.2717  # less than recorded — the fee was taken out of the base
        fx = LiveFake(free_base=free)
        executor = Executor(exchange=fx, log=log, mode="shadow")
        mod = EventSniper(cfg, db, log, risk, executor)

        # A live, already-open spot long whose time-stop has elapsed.
        tid = db.insert_trade(
            module="A", mode="live", symbol="DATAUSDT", exchange="bybit",
            side="long", quantity=recorded_qty, entry_price=0.284,
            event_id=None,
            metadata={"venue": "spot", "hold_max_s": 1, "cross_venue": True,
                      "tp_pct": None, "trail_pct": 8.0, "sl_pct": 50.0},
        )
        # backdate entry so the time-stop fires
        conn = db._conn()
        conn.execute("UPDATE trades SET entry_at = ? WHERE id = ?", (time.time() - 3600, tid))
        conn.commit()

        mod._check_exits()
        assert fx.sold_qty is not None, "live spot exit never placed a sell"
        assert fx.sold_qty <= free + 1e-9, (
            f"sold {fx.sold_qty} > free balance {free} — would fail Insufficient balance")
        assert fx.sold_qty > recorded_qty - 0.2, (
            f"clamped too aggressively: sold {fx.sold_qty}")
        row = db.open_trades(module="A")
        assert row == [], "trade should be closed after successful clamped sell"
        print(f"OK: live spot exit clamped {recorded_qty} -> {fx.sold_qty} (free={free})")


if __name__ == "__main__":
    test_module_a_acts_on_listing_with_high_confidence()
    test_module_a_skips_low_confidence()
    test_module_a_skips_unknown_symbol()
    test_module_a_exit_take_profit()
    test_module_a_exit_stop_loss()
    test_module_a_cross_venue_trail_lets_winner_run()
    test_module_a_korean_listings_demoted()
    test_module_a_symbol_cooldown_blocks_republished_news()
    test_module_a_ticker_collision_guard()
    test_module_a_respects_risk_halt()
    test_module_a_falls_back_to_perp_when_not_on_spot()
    test_module_a_skips_when_neither_spot_nor_perp()
    test_module_a_ignores_non_tradeable_types()
    test_module_a_skips_stablecoin_listings()
    test_module_a_live_spot_exit_clamps_to_free_balance()
    print("\nALL MODULE A TESTS PASSED")
