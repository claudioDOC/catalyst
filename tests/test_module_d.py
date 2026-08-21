"""End-to-end test for Module D (event fader / shorts) in shadow mode.

Run: .venv/bin/python -m tests.test_module_d
"""
from __future__ import annotations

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
from catalyst.modules.d_event_fader import DSettings, EventFader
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

    def place_market_buy(self, symbol: str, quote_amount_usd: float) -> OrderResult:
        raise AssertionError("live order hit in shadow test")

    def place_market_sell(self, symbol: str, base_quantity: float) -> OrderResult:
        raise AssertionError("live order hit in shadow test")

    def get_balance(self, asset: str = "USDT") -> float:
        return 1000.0


def make_cfg() -> Config:
    c = Config()
    c.bankroll_usd = 1000.0
    c.alloc_d_pct = 10.0
    c.module_d_enabled = True
    c.mode = "shadow"
    return c


def insert_bad_news(db: DB, source_id: str, event_type: str = "hack_exploit",
                    confidence: int = 85, token: str = "HACKED") -> int:
    eid = db.insert_event("cryptopanic", source_id, f"{token} exploited", "", "", {})
    assert eid
    db.mark_event_classified(
        eid,
        {"event_type": event_type, "tokens": [token], "confidence": confidence,
         "reasoning": "test"},
        action="shadow_consider",
    )
    return eid


def build(td: Path, settings: DSettings | None = None):
    db = DB(td / "d.db")
    log = Logger(td / "d.log")
    cfg = make_cfg()
    risk = RiskManager(cfg, db, log)
    ex = FakeExchange()
    executor = Executor(exchange=ex, log=log, mode="shadow")
    mod = EventFader(cfg, db, log, risk, executor, settings=settings)
    return db, cfg, ex, mod


def test_d_shorts_hack_event():
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db, cfg, ex, mod = build(td)
        insert_bad_news(db, "h1", "hack_exploit", 85)
        mod._process_new_signals()
        assert mod.positions_opened == 1, "hack event must open a short"
        tr = db.open_trades(module="D")[0]
        assert tr["side"] == "short" and tr["symbol"] == "HACKEDUSDT"
        # ~50% of $100 alloc
        assert abs(float(tr["quantity"]) * float(tr["entry_price"]) - 50.0) < 2.0
        print("OK: hack_exploit -> shadow short opened on perp")


def test_d_shorts_delisting_and_skips_listing():
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db, cfg, ex, mod = build(td)
        insert_bad_news(db, "d1", "delisting", 80)
        insert_bad_news(db, "l1", "listing", 95)   # long-side event: not ours
        mod._process_new_signals()
        assert mod.positions_opened == 1 and mod.skipped_wrong_type == 1
        print("OK: delisting shorted, listing left to Module A")


def test_d_take_profit_on_capitulation():
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db, cfg, ex, mod = build(td)
        insert_bad_news(db, "h2")
        mod._process_new_signals()
        ex.set_price("HACKEDUSDT", 0.70)   # -30% — past the 25% TP
        mod._check_exits()
        assert mod.positions_closed == 1
        closed = [r for r in db._conn().execute(
            "SELECT * FROM trades WHERE module='D' AND status='closed'")]
        pnl = closed[0]["pnl_usd"]
        assert pnl > 10.0, f"short into -30% must profit, got {pnl}"
        print(f"OK: capitulation TP — covered at -30%, pnl=${pnl:+.2f}")


def test_d_squeeze_stop():
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db, cfg, ex, mod = build(td)
        insert_bad_news(db, "h3")
        mod._process_new_signals()
        ex.set_price("HACKEDUSDT", 1.15)   # +15% squeeze — past the +10% stop
        mod._check_exits()
        assert mod.positions_closed == 1
        closed = [r for r in db._conn().execute(
            "SELECT * FROM trades WHERE module='D' AND status='closed'")]
        pnl = closed[0]["pnl_usd"]
        assert pnl < 0, "squeeze stop closes at a loss"
        assert pnl > -12.0, f"loss must be capped near -10% of $50, got {pnl}"
        print(f"OK: squeeze stop — wrong-way short cut at pnl=${pnl:+.2f}")


def test_d_trough_trail_locks_profit():
    """Wide-profile mechanics — applies to the DESIGNATION class since the
    2026-07-28 exit split (drift-class trades TP out at ~-2% instead)."""
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db, cfg, ex, mod = build(td)
        eid = db.insert_event("upbit_ann", "h4",
                              "페이크(HACKED) 거래유의 종목 지정 안내", "", "", {})
        db.mark_event_classified(
            eid, {"event_type": "delisting", "tokens": ["HACKED"],
                  "confidence": 90, "reasoning": "designation"},
            action="shadow_consider")
        mod._process_new_signals()
        # Price capitulates to -20% (inside TP), then bounces 16% off the trough.
        ex.set_price("HACKEDUSDT", 0.80)
        mod._check_exits()      # updates trough, no exit (gain < TP 20%... at exactly -20%?
        # -20.02% via ask side stays just under the 20% TP on the ask-adjusted gain)
        assert mod.positions_closed == 0
        ex.set_price("HACKEDUSDT", 0.94)   # 0.94 > 0.80*1.15 trail stop
        mod._check_exits()
        assert mod.positions_closed == 1
        closed = [r for r in db._conn().execute(
            "SELECT * FROM trades WHERE module='D' AND status='closed'")]
        pnl = closed[0]["pnl_usd"]
        assert pnl > 0, f"trail must lock profit, got {pnl}"
        print(f"OK: trough trail — bounce covered with locked pnl=${pnl:+.2f}")


def test_d_stale_and_lowconf_skipped():
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db, cfg, ex, mod = build(td, settings=DSettings(max_event_age_seconds=0.05))
        insert_bad_news(db, "h5")
        time.sleep(0.1)
        mod._process_new_signals()
        assert mod.positions_opened == 0 and mod.skipped_stale == 1
        print("OK: stale bad-news event skipped (no chasing old capitulations)")


def test_d_low_confidence_skipped():
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db, cfg, ex, mod = build(td)
        insert_bad_news(db, "h6", confidence=50)
        mod._process_new_signals()
        assert mod.positions_opened == 0 and mod.skipped_low_conf == 1
        print("OK: low-confidence classification not traded")


def test_d_no_perp_skipped():
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db, cfg, ex, mod = build(td)
        insert_bad_news(db, "h7", token="NOPERP")
        mod._process_new_signals()
        assert mod.positions_opened == 0 and mod.skipped_no_perp == 1
        print("OK: token without a Bybit perp skipped")


def test_d_duplicate_story_not_stacked():
    """The same hack arrives from 4 outlets as 4 events — only ONE short."""
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db, cfg, ex, mod = build(td)
        for i in range(4):
            insert_bad_news(db, f"dup{i}")
        mod._process_new_signals()
        assert mod.positions_opened == 1, f"stacked shorts: {mod.positions_opened}"
        assert mod.dup_skips == 3
        print("OK: 4 outlets, 1 story, 1 short (3 dup-skips)")


def test_d_move_spent_gate():
    """A token already -50% below its 24h reference is a spent move — no chase."""
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db, cfg, ex, mod = build(td)
        # FakeExchange Ticker has prev_price_24h=0 by default (gate stands
        # aside). Monkeypatch get_ticker to report a 24h ref 2x above current.
        from catalyst.exchanges.base import Ticker
        orig = ex.get_ticker
        def with_prev(symbol):
            t = orig(symbol)
            if t: t.prev_price_24h = t.last_price * 2.0   # -50% vs 24h ago
            return t
        ex.get_ticker = with_prev
        insert_bad_news(db, "spent1")
        mod._process_new_signals()
        assert mod.positions_opened == 0 and mod.skipped_move_spent == 1
        print("OK: move-spent gate — no shorting a -50% collapse (bounce risk)")


def test_d_pump_veto():
    """A token trading ABOVE its 24h reference is being squeezed/pumped —
    shorting into that is how #163 (HFT, +62% vs ref) died in 6 minutes.
    Above +10%: veto. Mildly above reference: trade."""
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db, cfg, ex, mod = build(td)
        from catalyst.exchanges.base import Ticker  # noqa: F401 (parity with move-spent test)
        orig = ex.get_ticker
        factor = {"f": 0.5}   # prev = last * f  ->  f=0.5 means price DOUBLED
        def with_prev(symbol):
            t = orig(symbol)
            if t: t.prev_price_24h = t.last_price * factor["f"]
            return t
        ex.get_ticker = with_prev
        insert_bad_news(db, "pump1")
        mod._process_new_signals()
        assert mod.positions_opened == 0 and mod.skipped_pump == 1, \
            "shorted into a +100% pump"
        # +5% above reference is inside tolerance -> trades
        factor["f"] = 1 / 1.05
        insert_bad_news(db, "pump2", token="HACKED9")
        ex.prices["HACKED9USDT"] = 1.0
        mod._process_new_signals()
        assert mod.positions_opened == 1
        print("OK: pump veto — +100% vs 24h skipped, +5% trades")


def test_d_blocklist_includes_large_caps():
    """2026-08-11 autopsy: ADA/HBAR/NEAR/INJ delisting shorts went 0/4 —
    single-venue bad news doesn't dent deep-liquidity majors."""
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db, cfg, ex, mod = build(td)
        for i, tok in enumerate(("ADA", "HBAR", "NEAR", "INJ")):
            ex.prices[f"{tok}USDT"] = 1.0
            insert_bad_news(db, f"major{i}", token=tok)
        mod._process_new_signals()
        assert mod.positions_opened == 0, "large-cap major was shorted"
        print("OK: large-cap majors blocklisted (no ADA/HBAR/NEAR/INJ shorts)")


def test_d_funding_gate():
    """Deeply negative funding (shorts pay ~1%/day) kills the carry — skip."""
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db, cfg, ex, mod = build(td)
        class FI:  # minimal FundingInfo stand-in
            funding_rate = -0.005   # -0.5%/8h, far below the -0.30% gate
        ex.get_funding = lambda symbol: FI()
        insert_bad_news(db, "fund1")
        mod._process_new_signals()
        assert mod.positions_opened == 0 and mod.skipped_funding == 1
        # mild negative funding passes
        FI.funding_rate = -0.001
        insert_bad_news(db, "fund2", token="HACKED2")
        ex.prices["HACKED2USDT"] = 1.0
        mod._process_new_signals()
        assert mod.positions_opened == 1
        print("OK: funding gate — -0.5%/8h skipped, -0.1%/8h trades")


def test_d_blocklist_never_shorts_loot_assets():
    """'Hacker drains $6M in DAI' must not become a DAI short — stables and
    majors are loot denominations, not impacted tokens."""
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db, cfg, ex, mod = build(td)
        ex.prices["DAIUSDT"] = 1.0
        ex.prices["ETHUSDT"] = 3000.0
        insert_bad_news(db, "loot1", token="DAI")
        insert_bad_news(db, "loot2", token="ETH")
        mod._process_new_signals()
        assert mod.positions_opened == 0, "blocklisted asset was shorted"
        print("OK: stablecoin/major loot assets blocklisted (no DAI/ETH shorts)")


def test_d_thousand_prefix_fallback():
    """BONK has no BONKUSDT perp on Bybit — but 1000BONKUSDT exists."""
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db, cfg, ex, mod = build(td)
        ex.prices["1000BONKUSDT"] = 0.02
        insert_bad_news(db, "bonk1", token="BONK")
        mod._process_new_signals()
        assert mod.positions_opened == 1
        assert db.open_trades(module="D")[0]["symbol"] == "1000BONKUSDT"
        print("OK: 1000-denominated perp fallback (BONK -> 1000BONKUSDT)")


def test_d_vetoes_maintenance_suspension_notices():
    """Regression 2026-07-24: routine deposit/withdrawal-suspension notices
    (wallet maintenance) misclassified as 'delisting' caused ALL 7 losing
    Bithumb trades — healthy majors were shorted on non-events. Even if the
    classifier slips again, the title regex must veto the short."""
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db, cfg, ex, mod = build(td)
        # Korean maintenance notice (the exact live failure shape)
        eid = db.insert_event("bithumb_notices", "m1",
                              "[Bithumb/입출금] 에이다(ADA) 입출금 일시 중지 안내 (07/18 오후 6시~)",
                              "", "", {})
        db.mark_event_classified(
            eid, {"event_type": "delisting", "tokens": ["FAKEADA"],
                  "confidence": 90, "reasoning": "misclassified"},
            action="shadow_consider")
        # English variant
        eid2 = db.insert_event("bithumb_notices", "m2",
                               "NEARX deposits and withdrawals temporarily suspended",
                               "", "", {})
        db.mark_event_classified(
            eid2, {"event_type": "delisting", "tokens": ["NEARX"],
                   "confidence": 85, "reasoning": "misclassified"},
            action="shadow_consider")
        mod._process_new_signals()
        assert mod.positions_opened == 0, "maintenance notices must NEVER be shorted"
        # Control: a REAL termination notice still trades
        eid3 = db.insert_event("bithumb_notices", "m3",
                               "[Bithumb/공지] 페이크코인(HACKED) 거래지원 종료 안내",
                               "", "", {})
        db.mark_event_classified(
            eid3, {"event_type": "delisting", "tokens": ["HACKED"],
                   "confidence": 85, "reasoning": "real"},
            action="shadow_consider")
        mod._process_new_signals()
        assert mod.positions_opened == 1, "real termination notice must still short"
        print("OK: maintenance-suspension veto blocks fake delistings, real ones trade")


def test_d_exit_profiles_split_by_signal_class():
    """2026-07-28 trough autopsy: drift-class trades (hacks/minor delistings)
    must harvest the ~-2.3% median drift (TP 2%, trail 5%); Korean designation
    notices keep the wide capitulation profile (TP 20%, trail 15%)."""
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db, cfg, ex, mod = build(td)
        import json as _json
        # Drift class: hack via news feed
        insert_bad_news(db, "ec1", "hack_exploit", 85)
        mod._process_new_signals()
        tr = db.open_trades(module="D")[0]
        meta = _json.loads(tr["metadata_json"])
        assert meta["exit_class"] == "drift"
        assert meta["tp_pct"] == mod.s.drift_take_profit_pct
        assert meta["trail_pct"] == mod.s.drift_trail_pct
        # A -2.5% move must now take profit (old profile: waited for -25%)
        ex.set_price("HACKEDUSDT", 0.975)
        mod._check_exits()
        assert mod.positions_closed == 1, "drift TP must fire at ~-2%"
        # Designation class: delisting from a Korean exchange source.
        # Different token — symbol_cooldown blocks re-shorting HACKED for 24h.
        ex.set_price("DESIGUSDT", 1.00)
        eid = db.insert_event("upbit_ann", "ec2",
                              "[마켓 공지] 페이크(DESIG) 거래유의 종목 지정 안내", "", "", {})
        db.mark_event_classified(
            eid, {"event_type": "delisting", "tokens": ["DESIG"],
                  "confidence": 90, "reasoning": "designation"},
            action="shadow_consider")
        mod._process_new_signals()
        tr2 = [t for t in db.open_trades(module="D")][0]
        meta2 = _json.loads(tr2["metadata_json"])
        assert meta2["exit_class"] == "designation"
        assert meta2["tp_pct"] == mod.s.take_profit_pct
        # -2.5% must NOT close a designation trade (it may run to -20%)
        ex.set_price("DESIGUSDT", 0.975)
        mod._check_exits()
        assert len(db.open_trades(module="D")) == 1, "designation trade must keep running"
        print("OK: drift harvests -2%, designation lets the dump run")


def test_d_vetoes_spot_pair_delistings():
    """Trade 178 class: 'Delist 7 Spot Trading Pairs Including APT/BTC' is
    routine pair pruning — the asset keeps trading. Veto like margin pairs."""
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db, cfg, ex, mod = build(td)
        ex.prices["APTUSDT"] = 5.0
        eid = db.insert_event("news_feeds", "sp1",
                              "Binance to Delist 7 Spot Trading Pairs Including APT/BTC on August 15",
                              "", "", {})
        db.mark_event_classified(
            eid, {"event_type": "delisting", "tokens": ["APT"],
                  "confidence": 85, "reasoning": "pairs"},
            action="shadow_consider")
        mod._process_new_signals()
        assert mod.positions_opened == 0, "spot-pair pruning must never short"
        print("OK: spot-pair delisting vetoed (routine ops, asset unaffected)")


def test_d_ticker_collision_guard():
    """Trade 177 class: Coreum hack classified as token 'CORE' (= Core DAO,
    unrelated) — ticker absent from text while 'Coreum' extends it: skip.
    Counter-case: 'APT/BTC' in the title IS a word-boundary hit: trades."""
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db, cfg, ex, mod = build(td)
        ex.prices["COREUSDT"] = 0.019
        eid = db.insert_event("news_feeds", "cg1",
                              "200K XRP Drained in 97 Minutes as Coreum Bridge Flaw Sparks Panic",
                              "", "", {})
        db.mark_event_classified(
            eid, {"event_type": "hack_exploit", "tokens": ["CORE"],
                  "confidence": 75, "reasoning": "wrong-project extraction"},
            action="shadow_consider")
        mod._process_new_signals()
        assert mod.positions_opened == 0 and mod.skipped_tok_mismatch == 1, \
            "mis-derived ticker was shorted"
        # ticker present as a word (pair notation) -> guard passes, trade opens
        ex.prices["FOOUSDT"] = 1.0
        eid2 = db.insert_event("news_feeds", "cg2",
                               "Exchange halts FOO/USDT after exploit drains treasury",
                               "", "", {})
        db.mark_event_classified(
            eid2, {"event_type": "hack_exploit", "tokens": ["FOO"],
                   "confidence": 85, "reasoning": "ok"},
            action="shadow_consider")
        mod._process_new_signals()
        assert mod.positions_opened == 1
        # known project-name alias: Ronin's ticker IS RON — "Ronin" extending
        # "RON" is confirmation, not collision (falsely skipped 2026-08-13)
        ex.prices["RONUSDT"] = 1.4
        eid3 = db.insert_event("news_feeds", "cg3",
                               "Ronin Network bridge exploited for $9M, attacker dumping",
                               "", "", {})
        db.mark_event_classified(
            eid3, {"event_type": "hack_exploit", "tokens": ["RON"],
                   "confidence": 85, "reasoning": "ronin"},
            action="shadow_consider")
        mod._process_new_signals()
        assert mod.positions_opened == 2, "RON-on-Ronin must trade (known alias)"
        print("OK: ticker-collision guard — CORE-on-Coreum skipped, FOO/USDT trades, RON-on-Ronin trades")


def test_d_vetoes_margin_pair_delistings():
    """Margin-pair removals are routine ops (spot keeps trading) — trade 138
    class. Must be vetoed like maintenance notices."""
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db, cfg, ex, mod = build(td)
        eid = db.insert_event("news_feeds", "mp1",
                              "Binance To Delist Multiple Margin Trading Pairs Including FAKE/USDC",
                              "", "", {})
        db.mark_event_classified(
            eid, {"event_type": "delisting", "tokens": ["HACKED"],
                  "confidence": 85, "reasoning": "margin pairs"},
            action="shadow_consider")
        mod._process_new_signals()
        assert mod.positions_opened == 0, "margin-pair delistings must never short"
        print("OK: margin-pair delisting vetoed (routine ops, no price signal)")


if __name__ == "__main__":
    test_d_shorts_hack_event()
    test_d_shorts_delisting_and_skips_listing()
    test_d_take_profit_on_capitulation()
    test_d_squeeze_stop()
    test_d_trough_trail_locks_profit()
    test_d_stale_and_lowconf_skipped()
    test_d_low_confidence_skipped()
    test_d_no_perp_skipped()
    test_d_duplicate_story_not_stacked()
    test_d_move_spent_gate()
    test_d_pump_veto()
    test_d_blocklist_includes_large_caps()
    test_d_funding_gate()
    test_d_blocklist_never_shorts_loot_assets()
    test_d_thousand_prefix_fallback()
    test_d_vetoes_maintenance_suspension_notices()
    test_d_exit_profiles_split_by_signal_class()
    test_d_vetoes_margin_pair_delistings()
    test_d_vetoes_spot_pair_delistings()
    test_d_ticker_collision_guard()
    print("\nALL MODULE D TESTS PASSED")
