"""End-to-end test for Module B (memecoin lottery) with a fake DexInfo client.

Run: .venv/bin/python -m tests.test_module_b
"""
from __future__ import annotations

import json
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from catalyst.config import Config
from catalyst.db import DB
from catalyst.llm import LLMResult
from catalyst.log import Logger
from catalyst.modules.b_memecoin import BSettings, MemecoinLottery
from catalyst.risk import RiskManager
from catalyst.signals.dex_info import TokenInfo
from catalyst.signals.forensics import ForensicsReport
from catalyst.signals.deployer import DeployerReputation


class FakeDexInfo:
    """In-memory DexInfo. Test sets prices/data, module reads them."""
    def __init__(self) -> None:
        self.tokens: dict[str, TokenInfo] = {}

    def set(self, chain: str, addr: str, **kwargs) -> None:
        defaults = dict(
            chain=chain, token_address=addr, symbol="MEMECOIN", name="Memecoin Token",
            pair_address="P" + addr[:10], price_usd=0.001,
            liquidity_usd=200_000.0, volume_h24_usd=500_000.0, fdv_usd=2_000_000.0,
            pair_created_ms=int((time.time() - 600) * 1000),  # 10 min ago
            age_minutes=10.0, socials={"twitter": "https://x.com/x"}, websites=["https://x.com"],
            buys_h1=100, sells_h1=80,
        )
        defaults.update(kwargs)
        self.tokens[f"{chain}:{addr}"] = TokenInfo(**defaults)

    def get_token(self, chain: str, addr: str) -> TokenInfo | None:
        return self.tokens.get(f"{chain}:{addr}")


class FakeForensics:
    """In-memory ForensicsClient. Test sets reports; missing key = API down (None)."""
    def __init__(self) -> None:
        self.reports: dict[str, ForensicsReport | None] = {}

    def set(self, chain: str, addr: str, **kwargs) -> None:
        self.reports[f"{chain}:{addr}"] = ForensicsReport(
            chain=chain, token_address=addr, **kwargs)

    def get_report(self, chain: str, addr: str) -> ForensicsReport | None:
        return self.reports.get(f"{chain}:{addr}")


def clean_report(chain: str, addr: str) -> ForensicsReport:
    return ForensicsReport(chain=chain, token_address=addr,
                           top10_holder_pct=25.0, lp_locked_pct=100.0,
                           creator_token_count=0, risk_score=5)


def make_cfg() -> Config:
    c = Config()
    c.bankroll_usd = 1000.0
    c.alloc_b_pct = 25.0
    c.module_b_enabled = True
    c.mode = "shadow"
    return c


def insert_entry_event(db: DB, chain: str, addr: str, kind: str = "boost",
                       stage: str | None = None) -> int:
    sid = f"{chain}:{addr}:{kind}"
    raw = {"chainId": chain, "tokenAddress": addr}
    if stage is not None:
        raw["stage"] = stage
    eid = db.insert_event(
        source="pumpfun", source_id=sid,
        title=f"pump.fun {kind} {chain}: {addr[:8]}",
        body="", url="",
        raw=raw,
    )
    assert eid
    return eid


def test_b_rule_filter_rejects_thin_liquidity():
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "db.db"); log = Logger(td / "log")
        cfg = make_cfg(); risk = RiskManager(cfg, db, log)
        dex = FakeDexInfo()
        # Configure thin-liquidity token (floor is $10k since 2026-07-17,
        # calibrated to real freshly-graduated PumpSwap pools)
        dex.set("solana", "T1", liquidity_usd=4_000)
        insert_entry_event(db, "solana", "T1")
        mod = MemecoinLottery(cfg, db, log, risk, dex, llm=None,
                               settings=BSettings(use_llm_scoring=False))
        mod._process_new_signals()
        assert mod.positions_opened == 0
        assert mod.passed_filter == 0
        print("OK: rejected thin-liquidity token")


def test_b_rule_filter_rejects_old_token():
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "db.db"); log = Logger(td / "log")
        cfg = make_cfg(); risk = RiskManager(cfg, db, log)
        dex = FakeDexInfo()
        # 100h old — past the 72h quality window (post-pivot the window is wide,
        # but not unbounded; a 100h-old token is no longer a tradeable survivor).
        dex.set("solana", "T2", age_minutes=100 * 60.0)
        insert_entry_event(db, "solana", "T2")
        mod = MemecoinLottery(cfg, db, log, risk, dex, llm=None,
                               settings=BSettings(use_llm_scoring=False))
        mod._process_new_signals()
        assert mod.positions_opened == 0
        print("OK: rejected over-72h token")


def test_b_rule_filter_rejects_low_h24_volume():
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "db.db"); log = Logger(td / "log")
        cfg = make_cfg(); risk = RiskManager(cfg, db, log)
        dex = FakeDexInfo()
        # Deep liquidity but almost no real trading -> dead token, not a survivor
        dex.set("solana", "TV", volume_h24_usd=5_000.0)
        insert_entry_event(db, "solana", "TV")
        mod = MemecoinLottery(cfg, db, log, risk, dex, llm=None,
                               settings=BSettings(use_llm_scoring=False))
        mod._process_new_signals()
        assert mod.positions_opened == 0
        assert mod.passed_filter == 0
        print("OK: rejected low-h24-volume token")


def test_b_rule_filter_passes_clean_candidate_rule_only_mode():
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "db.db"); log = Logger(td / "log")
        cfg = make_cfg(); risk = RiskManager(cfg, db, log)
        dex = FakeDexInfo()
        dex.set("solana", "T3")
        insert_entry_event(db, "solana", "T3")
        mod = MemecoinLottery(cfg, db, log, risk, dex, llm=None,
                               settings=BSettings(use_llm_scoring=False))
        mod._process_new_signals()
        assert mod.passed_filter == 1
        assert mod.positions_opened == 1
        rows = db.open_trades(module="B")
        assert len(rows) == 1
        meta = json.loads(rows[0]["metadata_json"])
        assert meta["token_symbol"] == "MEMECOIN"
        assert meta["llm_score"] is None
        print(f"OK: rule-only mode opened {meta['token_symbol']}")


def test_b_trades_are_shadow_even_when_bot_is_armed_live():
    """Module B has no live execution path — its fills are simulations. They
    must NEVER be labeled 'live' (that would feed simulated PnL into the pure
    live-PnL kill-switch source, bug family cb64fdb), no matter the bot mode."""
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "db.db"); log = Logger(td / "log")
        cfg = make_cfg()
        cfg.mode = "live"
        cfg.live_armed = True
        assert cfg.effective_mode() == "live"  # bot itself IS armed
        risk = RiskManager(cfg, db, log)
        dex = FakeDexInfo()
        dex.set("solana", "T3L")
        insert_entry_event(db, "solana", "T3L")
        mod = MemecoinLottery(cfg, db, log, risk, dex, llm=None,
                               settings=BSettings(use_llm_scoring=False))
        mod._process_new_signals()
        assert mod.positions_opened == 1
        rows = db.open_trades(module="B")
        assert len(rows) == 1
        assert rows[0]["mode"] == "shadow", (
            f"B trade labeled {rows[0]['mode']!r} — simulated fill would poison live PnL")
        print("OK: B trade stays mode=shadow while bot is live+armed")


def test_b_llm_scoring_rejects_low_score():
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "db.db"); log = Logger(td / "log")
        cfg = make_cfg(); risk = RiskManager(cfg, db, log)
        dex = FakeDexInfo()
        dex.set("solana", "T4")
        insert_entry_event(db, "solana", "T4")
        llm = MagicMock()
        llm.daily_spend.return_value = 0.0; llm.daily_cap_usd = 5.0
        # Mock returns a low-confidence score
        llm.call.return_value = LLMResult(
            text=json.dumps({"survival_prob": 30, "pump_prob": 10,
                             "combined": 25, "red_flags": ["thin liq"],
                             "green_flags": [], "reasoning": "low quality"}),
            input_tokens=200, output_tokens=50, cost_usd=0.0003, model="mock",
        )
        mod = MemecoinLottery(cfg, db, log, risk, dex, llm=llm,
                               settings=BSettings(min_llm_score=55))
        mod._process_new_signals()
        assert mod.passed_filter == 1   # passed rule filter
        assert mod.positions_opened == 0  # but rejected by LLM
        print("OK: LLM rejected low-score candidate")


def test_b_llm_scoring_accepts_high_score():
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "db.db"); log = Logger(td / "log")
        cfg = make_cfg(); risk = RiskManager(cfg, db, log)
        dex = FakeDexInfo()
        dex.set("solana", "T5")
        insert_entry_event(db, "solana", "T5")
        llm = MagicMock()
        llm.daily_spend.return_value = 0.0; llm.daily_cap_usd = 5.0
        llm.call.return_value = LLMResult(
            text=json.dumps({"survival_prob": 70, "pump_prob": 60,
                             "combined": 75, "red_flags": [],
                             "green_flags": ["strong team", "audited"],
                             "reasoning": "legit project"}),
            input_tokens=200, output_tokens=50, cost_usd=0.0003, model="mock",
        )
        mod = MemecoinLottery(cfg, db, log, risk, dex, llm=llm)
        mod._process_new_signals()
        assert mod.positions_opened == 1
        rows = db.open_trades(module="B")
        meta = json.loads(rows[0]["metadata_json"])
        assert meta["llm_score"] == 75
        print(f"OK: LLM accepted high-score | combined=75")


def test_b_rejection_cooldown_blocks_rescore():
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "db.db"); log = Logger(td / "log")
        cfg = make_cfg(); risk = RiskManager(cfg, db, log)
        dex = FakeDexInfo()
        dex.set("solana", "T9")
        insert_entry_event(db, "solana", "T9")
        llm = MagicMock()
        llm.daily_spend.return_value = 0.0; llm.daily_cap_usd = 5.0
        llm.call.return_value = LLMResult(
            text=json.dumps({"survival_prob": 20, "pump_prob": 10, "combined": 18,
                             "red_flags": [], "green_flags": [], "reasoning": "junk"}),
            input_tokens=200, output_tokens=50, cost_usd=0.0003, model="mock",
        )
        mod = MemecoinLottery(cfg, db, log, risk, dex, llm=llm)
        mod._process_new_signals()
        assert mod.positions_opened == 0
        assert llm.call.call_count == 1
        # Same token arrives again via a second event kind: LLM would now say
        # yes, but the earlier rejection must stand — no second call, no position.
        insert_entry_event(db, "solana", "T9", kind="profile")
        llm.call.return_value = LLMResult(
            text=json.dumps({"survival_prob": 50, "pump_prob": 40, "combined": 45,
                             "red_flags": [], "green_flags": [], "reasoning": "looks ok now"}),
            input_tokens=200, output_tokens=50, cost_usd=0.0003, model="mock",
        )
        mod._process_new_signals()
        assert llm.call.call_count == 1, "rejected token must not be re-scored in cooldown"
        assert mod.positions_opened == 0
        assert mod.cooldown_skips == 1
        print("OK: rejection cooldown blocked the re-roll")


def test_b_conviction_tiered_sizing():
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "db.db"); log = Logger(td / "log")
        cfg = make_cfg(); risk = RiskManager(cfg, db, log)
        dex = FakeDexInfo()
        llm = MagicMock()
        llm.daily_spend.return_value = 0.0; llm.daily_cap_usd = 5.0
        # llm_sizing_enabled: v3 turned LLM-score sizing OFF by default (the
        # modal score bucket carried no signal); this test covers the mechanism
        # itself, so it opts back in.
        mod = MemecoinLottery(cfg, db, log, risk, dex, llm=llm,
                              settings=BSettings(llm_sizing_enabled=True))
        full = cfg.alloc_usd("B") * mod.s.position_fraction
        for addr, combined, expect_mult in (("TM1", 35, 0.5), ("TM2", 45, 1.0), ("TM3", 60, 1.5)):
            dex.set("solana", addr)
            insert_entry_event(db, "solana", addr)
            llm.call.return_value = LLMResult(
                text=json.dumps({"survival_prob": combined, "pump_prob": combined,
                                 "combined": combined, "red_flags": [],
                                 "green_flags": [], "reasoning": "x"}),
                input_tokens=200, output_tokens=50, cost_usd=0.0003, model="mock",
            )
            mod._process_new_signals()
            metas = [json.loads(r["metadata_json"]) for r in db.open_trades(module="B")]
            meta = next(m for m in metas if m["token_addr"] == addr)
            got = meta["quote_spent_usd"]
            want = full * expect_mult
            assert abs(got - want) < 0.01, f"score {combined}: expected ${want:.2f}, got ${got:.2f}"
        print(f"OK: tiered sizing 35->${full*0.5:.2f} 45->${full:.2f} 60->${full*1.5:.2f}")


def test_b_forensics_conviction_scales_size():
    """Forensics quality multiplies the LLM-score size. STRONG upsizes, WEAK
    downsizes, and the combined multiplier is capped at 2.0."""
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "db.db"); log = Logger(td / "log")
        cfg = make_cfg(); risk = RiskManager(cfg, db, log)
        dex = FakeDexInfo(); forensics = FakeForensics()
        llm = MagicMock(); llm.daily_spend.return_value = 0.0; llm.daily_cap_usd = 5.0
        # require_strong_forensics OFF here — this test exercises the sizing MATH
        # across tiers; the STRONG-only gate is covered separately.
        mod = MemecoinLottery(cfg, db, log, risk, dex, llm=llm, forensics=forensics,
                              settings=BSettings(require_strong_forensics=False,
                                                 llm_sizing_enabled=True))
        full = cfg.alloc_usd("B") * mod.s.position_fraction

        # (addr, llm_combined, forensics kwargs, expected final multiplier)
        cases = [
            # STRONG forensics x neutral LLM(45) = 1.5
            ("TQ1", 45, dict(lp_locked_pct=100.0, top10_holder_pct=20.0, risk_score=5), 1.5),
            # WEAK forensics (top10 70: clears hard 80 gate, fails 65 strong) x LLM45 = 0.5
            ("TQ2", 45, dict(lp_locked_pct=100.0, top10_holder_pct=70.0, risk_score=5), 0.5),
            # STRONG forensics x STRONG LLM(60) = 1.5*1.5=2.25 -> capped 2.0
            ("TQ3", 60, dict(lp_locked_pct=100.0, top10_holder_pct=20.0, risk_score=5), 2.0),
        ]
        for addr, combined, frk, expect in cases:
            dex.set("solana", addr)
            forensics.set("solana", addr, **frk)
            insert_entry_event(db, "solana", addr)
            llm.call.return_value = LLMResult(
                text=json.dumps({"survival_prob": combined, "pump_prob": combined,
                                 "combined": combined, "red_flags": [],
                                 "green_flags": [], "reasoning": "x"}),
                input_tokens=200, output_tokens=50, cost_usd=0.0003, model="mock",
            )
            mod._process_new_signals()
            meta = next(json.loads(r["metadata_json"]) for r in db.open_trades(module="B")
                        if json.loads(r["metadata_json"])["token_addr"] == addr)
            got = meta["quote_spent_usd"]
            assert abs(got - full * expect) < 0.01, f"{addr}: want ${full*expect:.2f}, got ${got:.2f}"
        print("OK: forensics conviction scales size (STRONG 1.5x, WEAK 0.5x, cap 2.0x)")


def test_b_exit_take_profit():
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "db.db"); log = Logger(td / "log")
        cfg = make_cfg(); risk = RiskManager(cfg, db, log)
        dex = FakeDexInfo()
        dex.set("solana", "T6", price_usd=0.001)
        insert_entry_event(db, "solana", "T6")
        mod = MemecoinLottery(cfg, db, log, risk, dex, llm=None,
                               settings=BSettings(use_llm_scoring=False))
        mod._process_new_signals()
        assert mod.positions_opened == 1
        # 2x must NOT take-profit (base-hit TP is 3x since 2026-07-15)
        dex.tokens["solana:T6"].price_usd = 0.002
        mod._check_exits()
        assert mod.positions_closed == 0, "2x must not trigger the 3x TP"
        # 3.5x -> clean-win take-profit
        dex.tokens["solana:T6"].price_usd = 0.0035
        mod._check_exits()
        assert mod.positions_closed == 1
        import sqlite3
        conn = sqlite3.connect(td / "db.db"); conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM trades WHERE module='B' LIMIT 1").fetchone()
        assert row["status"] == "closed"
        assert row["pnl_usd"] > 0, f"expected clean win, got {row['pnl_usd']:.2f}"
        print(f"OK: 2x held, 3.5x TP exit pnl=${row['pnl_usd']:+.2f}")


def test_b_exit_trailing_stop_locks_profit():
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "db.db"); log = Logger(td / "log")
        cfg = make_cfg(); risk = RiskManager(cfg, db, log)
        dex = FakeDexInfo()
        dex.set("solana", "TR1", price_usd=0.001)
        insert_entry_event(db, "solana", "TR1")
        mod = MemecoinLottery(cfg, db, log, risk, dex, llm=None,
                               settings=BSettings(use_llm_scoring=False))
        mod._process_new_signals()
        # Run to 2.5x: peak recorded, no exit (below the 3x TP; stop ratchets
        # to 2.5x*0.7 = 1.75x with the 30% trail)
        dex.tokens["solana:TR1"].price_usd = 0.0025
        mod._check_exits()
        assert mod.positions_closed == 0
        # Fade to 1.6x (below 1.75x trail) -> trailing-stop, profit locked in
        dex.tokens["solana:TR1"].price_usd = 0.0016
        mod._check_exits()
        assert mod.positions_closed == 1
        import sqlite3
        conn = sqlite3.connect(td / "db.db"); conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM trades WHERE module='B' LIMIT 1").fetchone()
        assert row["pnl_usd"] > 0, f"trailing stop should lock profit, got {row['pnl_usd']:.2f}"
        print(f"OK: trailing-stop locked pnl=${row['pnl_usd']:+.2f} after 2.5x peak")


def test_b_time_stop_kills_losers_spares_winners():
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "db.db"); log = Logger(td / "log")
        cfg = make_cfg(); risk = RiskManager(cfg, db, log)
        dex = FakeDexInfo()
        for addr, px in (("WIN1", 0.001), ("LOSE1", 0.001)):
            dex.set("solana", addr, price_usd=px)
            insert_entry_event(db, "solana", addr)
        mod = MemecoinLottery(cfg, db, log, risk, dex, llm=None,
                               settings=BSettings(use_llm_scoring=False))
        mod._process_new_signals()
        assert mod.positions_opened == 2
        # Age both positions past the 24h loser-stop (but under the 72h hard cap)
        import sqlite3
        conn = sqlite3.connect(td / "db.db")
        conn.execute("UPDATE trades SET entry_at = entry_at - ?", (25 * 3600,))
        conn.commit(); conn.close()
        # Winner at +30%, loser at -20% (above SL floor, below entry)
        dex.tokens["solana:WIN1"].price_usd = 0.0013
        dex.tokens["solana:LOSE1"].price_usd = 0.0008
        mod._check_exits()
        assert mod.positions_closed == 1, "only the below-entry position should time-stop"
        conn = sqlite3.connect(td / "db.db"); conn.row_factory = sqlite3.Row
        rows = conn.execute("SELECT metadata_json, status FROM trades").fetchall()
        import json as j
        for r in rows:
            sym = j.loads(r["metadata_json"])["token_addr"]
            if sym == "WIN1":
                assert r["status"] == "open", "winner must survive the 24h mark"
            else:
                assert r["status"] == "closed", "loser must die at the 24h mark"
        # Past the 72h hard cap, the winner closes too
        conn.execute("UPDATE trades SET entry_at = entry_at - ?", (50 * 3600,))
        conn.commit(); conn.close()
        mod._check_exits()
        assert mod.positions_closed == 2
        print("OK: 24h time-stop killed loser, spared winner; 72h cap closed winner")


def test_b_exit_stop_loss():
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "db.db"); log = Logger(td / "log")
        cfg = make_cfg(); risk = RiskManager(cfg, db, log)
        dex = FakeDexInfo()
        dex.set("solana", "T7", price_usd=0.001)
        insert_entry_event(db, "solana", "T7")
        mod = MemecoinLottery(cfg, db, log, risk, dex, llm=None,
                               settings=BSettings(use_llm_scoring=False))
        mod._process_new_signals()
        # -60% triggers stop-loss
        dex.tokens["solana:T7"].price_usd = 0.0004
        mod._check_exits()
        assert mod.positions_closed == 1
        import sqlite3
        conn = sqlite3.connect(td / "db.db"); conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM trades WHERE module='B' LIMIT 1").fetchone()
        assert row["pnl_usd"] < 0
        print(f"OK: SL exit pnl=${row['pnl_usd']:+.2f}")


def test_b_rug_detection():
    """If DexScreener stops returning a token, after `rug_detection_seconds` the
    position auto-closes at -95% of entry."""
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "db.db"); log = Logger(td / "log")
        cfg = make_cfg(); risk = RiskManager(cfg, db, log)
        dex = FakeDexInfo()
        dex.set("solana", "RUG1", price_usd=0.001)
        insert_entry_event(db, "solana", "RUG1")
        # Short rug-detection window for the test
        from catalyst.modules.b_memecoin import BSettings
        mod = MemecoinLottery(cfg, db, log, risk, dex, llm=None,
                               settings=BSettings(use_llm_scoring=False,
                                                  rug_detection_seconds=10.0))
        mod._process_new_signals()
        assert mod.positions_opened == 1

        # Simulate DexScreener losing the token
        dex.tokens.pop("solana:RUG1")

        # First exit check: marks dex_miss_since, does NOT close
        mod._check_exits()
        assert mod.positions_closed == 0
        # Inspect metadata to confirm dex_miss_since is set
        import sqlite3, json as j
        conn = sqlite3.connect(td / "db.db"); conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM trades WHERE module='B' LIMIT 1").fetchone()
        meta = j.loads(row["metadata_json"])
        assert meta.get("dex_miss_since"), "dex_miss_since should be recorded"

        # Backdate dex_miss_since to before the threshold and re-check
        meta["dex_miss_since"] = time.time() - 20  # 20s ago, > 10s threshold
        conn.execute("UPDATE trades SET metadata_json = ? WHERE id = ?",
                     (j.dumps(meta), row["id"]))
        conn.commit()
        mod._check_exits()
        assert mod.positions_closed == 1, "rug detection should close after threshold"
        row2 = conn.execute("SELECT * FROM trades WHERE id = ?", (row["id"],)).fetchone()
        assert row2["status"] == "closed"
        # Exit price should be ~5% of entry
        assert abs(row2["exit_price"] - row["entry_price"] * 0.05) < 1e-9
        assert row2["pnl_usd"] < 0
        print(f"OK: rug detection closed at exit={row2['exit_price']:.8f} pnl=${row2['pnl_usd']:+.2f}")


def test_b_dex_recovery_clears_miss():
    """If DexScreener stops then resumes returning a token, the dex_miss_since
    flag is cleared and rug detection doesn't fire."""
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "db.db"); log = Logger(td / "log")
        cfg = make_cfg(); risk = RiskManager(cfg, db, log)
        dex = FakeDexInfo()
        dex.set("solana", "RECOVER", price_usd=0.001)
        insert_entry_event(db, "solana", "RECOVER")
        from catalyst.modules.b_memecoin import BSettings
        mod = MemecoinLottery(cfg, db, log, risk, dex, llm=None,
                               settings=BSettings(use_llm_scoring=False,
                                                  rug_detection_seconds=10.0))
        mod._process_new_signals()
        # Lose the token
        saved = dex.tokens.pop("solana:RECOVER")
        mod._check_exits()
        # Now it's back
        dex.tokens["solana:RECOVER"] = saved
        mod._check_exits()
        assert mod.positions_closed == 0
        # Verify dex_miss_since was cleared
        import sqlite3, json as j
        conn = sqlite3.connect(td / "db.db"); conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM trades WHERE module='B' LIMIT 1").fetchone()
        meta = j.loads(row["metadata_json"])
        assert not meta.get("dex_miss_since"), "dex_miss_since should be cleared on recovery"
        print("OK: dex recovery cleared miss tracking")


def test_b_respects_max_open_positions():
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "db.db"); log = Logger(td / "log")
        cfg = make_cfg(); risk = RiskManager(cfg, db, log)
        dex = FakeDexInfo()
        # Configure 5 candidates but cap at 3
        for i in range(5):
            addr = f"T8_{i}"
            dex.set("solana", addr)
            insert_entry_event(db, "solana", addr)
        mod = MemecoinLottery(cfg, db, log, risk, dex, llm=None,
                               settings=BSettings(use_llm_scoring=False, max_open_positions=3))
        mod._process_new_signals()
        assert mod.positions_opened == 3, f"expected 3 open (capped), got {mod.positions_opened}"
        print("OK: max_open_positions cap respected")


def test_b_forensics_danger_flag_hard_rejects():
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "db.db"); log = Logger(td / "log")
        cfg = make_cfg(); risk = RiskManager(cfg, db, log)
        dex = FakeDexInfo(); forensics = FakeForensics()
        dex.set("solana", "TF1")
        forensics.set("solana", "TF1", danger_flags=["mint_authority_active"],
                      lp_locked_pct=100.0, top10_holder_pct=20.0)
        insert_entry_event(db, "solana", "TF1")
        llm = MagicMock()
        mod = MemecoinLottery(cfg, db, log, risk, dex, llm=llm, forensics=forensics)
        mod._process_new_signals()
        assert mod.positions_opened == 0
        assert mod.forensics_rejects == 1
        assert llm.call.call_count == 0, "danger flag must reject BEFORE spending an LLM call"
        # Rejection sticks like an LLM rejection: same token via another event kind
        insert_entry_event(db, "solana", "TF1", kind="profile")
        mod._process_new_signals()
        assert mod.forensics_rejects == 1 and mod.cooldown_skips == 1
        print("OK: forensics danger flag hard-rejected, no LLM call, cooldown sticks")


def test_b_forensics_unlocked_lp_rejects():
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "db.db"); log = Logger(td / "log")
        cfg = make_cfg(); risk = RiskManager(cfg, db, log)
        dex = FakeDexInfo(); forensics = FakeForensics()
        dex.set("solana", "TF2")
        forensics.set("solana", "TF2", lp_locked_pct=10.0, top10_holder_pct=20.0)
        insert_entry_event(db, "solana", "TF2")
        mod = MemecoinLottery(cfg, db, log, risk, dex, llm=None,
                              settings=BSettings(use_llm_scoring=False),
                              forensics=forensics)
        mod._process_new_signals()
        assert mod.positions_opened == 0
        assert mod.forensics_rejects == 1
        print("OK: unlocked LP (10% < 50%) rejected — the VOAF defense")


def test_b_forensics_holder_concentration_rejects():
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "db.db"); log = Logger(td / "log")
        cfg = make_cfg(); risk = RiskManager(cfg, db, log)
        dex = FakeDexInfo(); forensics = FakeForensics()
        dex.set("solana", "TF3")
        forensics.set("solana", "TF3", lp_locked_pct=100.0, top10_holder_pct=92.0)
        insert_entry_event(db, "solana", "TF3")
        mod = MemecoinLottery(cfg, db, log, risk, dex, llm=None,
                              settings=BSettings(use_llm_scoring=False),
                              forensics=forensics)
        mod._process_new_signals()
        assert mod.positions_opened == 0
        assert mod.forensics_rejects == 1
        print("OK: holder concentration (92% > 80%) rejected")


def test_b_forensics_unavailable_fails_closed():
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "db.db"); log = Logger(td / "log")
        cfg = make_cfg(); risk = RiskManager(cfg, db, log)
        dex = FakeDexInfo(); forensics = FakeForensics()  # no report set = API down
        dex.set("solana", "TF4")
        insert_entry_event(db, "solana", "TF4")
        mod = MemecoinLottery(cfg, db, log, risk, dex, llm=None,
                              settings=BSettings(use_llm_scoring=False),
                              forensics=forensics)
        mod._process_new_signals()
        assert mod.positions_opened == 0
        assert mod.forensics_unavailable == 1
        print("OK: forensics unavailable -> no bet (fail-closed)")


def test_b_forensics_clean_report_trades_and_feeds_llm():
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "db.db"); log = Logger(td / "log")
        cfg = make_cfg(); risk = RiskManager(cfg, db, log)
        dex = FakeDexInfo(); forensics = FakeForensics()
        dex.set("solana", "TF5")
        forensics.reports["solana:TF5"] = clean_report("solana", "TF5")
        insert_entry_event(db, "solana", "TF5")
        llm = MagicMock()
        llm.daily_spend.return_value = 0.0; llm.daily_cap_usd = 5.0
        llm.call.return_value = LLMResult(
            text=json.dumps({"survival_prob": 70, "pump_prob": 60, "combined": 75,
                             "red_flags": [], "green_flags": ["locked LP"],
                             "reasoning": "clean forensics"}),
            input_tokens=200, output_tokens=50, cost_usd=0.0003, model="mock",
        )
        mod = MemecoinLottery(cfg, db, log, risk, dex, llm=llm, forensics=forensics)
        mod._process_new_signals()
        assert mod.positions_opened == 1
        # The dossier must reach the LLM prompt
        user_prompt = llm.call.call_args[0][1]
        assert "lp_locked_pct_deepest_pool: 100" in user_prompt
        assert "top10_holders_supply_pct: 25.0" in user_prompt
        # And the snapshot must land in trade metadata for postmortems
        meta = json.loads(db.open_trades(module="B")[0]["metadata_json"])
        assert meta["forensics_lp_locked_pct"] == 100.0
        assert meta["forensics_top10_pct"] == 25.0
        print("OK: clean forensics -> dossier in LLM prompt + metadata, trade opened")


def test_b_ignores_geckoterminal_source():
    """v3 (2026-07-03): geckoterminal_trending is NOT an entry source anymore —
    its 5 trades went 0-for-5 / -$147.20. Trending = late by construction."""
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "db.db"); log = Logger(td / "log")
        cfg = make_cfg(); risk = RiskManager(cfg, db, log)
        dex = FakeDexInfo()
        dex.set("solana", "GT1")
        db.insert_event(source="geckoterminal_trending", source_id="GT1",
                        title="GeckoTerminal trending: FOO", body="", url="",
                        raw={"chainId": "solana", "tokenAddress": "GT1"})
        mod = MemecoinLottery(cfg, db, log, risk, dex, llm=None,
                              settings=BSettings(use_llm_scoring=False))
        mod._process_new_signals()
        assert mod.signals_seen == 0, "Module B must not trade geckoterminal events"
        assert mod.positions_opened == 0
        print("OK: Module B ignores geckoterminal_trending (0-for-5 source, removed)")


def test_b_anti_chase_watchlists_vertical():
    """v3: a candidate that is mid-vertical (h1 > +50% or m5 > +15%) must NOT be
    bought — it goes on the watchlist instead. This was the -$322 failure mode."""
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "db.db"); log = Logger(td / "log")
        cfg = make_cfg(); risk = RiskManager(cfg, db, log)
        dex = FakeDexInfo()
        dex.set("solana", "VERT", chg_h1=120.0, chg_m5=2.0)     # vertical last hour
        dex.set("solana", "SPIKE", chg_h1=30.0, chg_m5=25.0)    # spiking right now
        dex.set("solana", "KNIFE", chg_h1=-60.0, chg_m5=-2.0)   # knife falling
        dex.set("solana", "CALM", chg_h1=20.0, chg_m5=1.0)      # sane uptrend
        for addr in ("VERT", "SPIKE", "KNIFE", "CALM"):
            insert_entry_event(db, "solana", addr)
        mod = MemecoinLottery(cfg, db, log, risk, dex, llm=None,
                              settings=BSettings(use_llm_scoring=False))
        mod._process_new_signals()
        assert mod.positions_opened == 1, f"only CALM should open, got {mod.positions_opened}"
        meta = json.loads(db.open_trades(module="B")[0]["metadata_json"])
        assert meta["token_addr"] == "CALM" and meta["entry_via"] == "direct"
        # VERT + SPIKE watchlisted; KNIFE is not (falling = no reload thesis)
        assert mod.chase_watchlisted == 2, f"expected 2 watchlisted, got {mod.chase_watchlisted}"
        assert "solana:VERT" in mod._watchlist and "solana:SPIKE" in mod._watchlist
        assert "solana:KNIFE" not in mod._watchlist
        print("OK: anti-chase gate — verticals watchlisted, calm uptrend trades, knife skipped")


def test_b_watchlist_pullback_entry():
    """v3: a watchlisted spike is bought once it retraces >=20% from first-seen
    AND the 5-min dump has paused — the reload entry."""
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "db.db"); log = Logger(td / "log")
        cfg = make_cfg(); risk = RiskManager(cfg, db, log)
        dex = FakeDexInfo()
        dex.set("solana", "RL", price_usd=0.001, chg_h1=200.0, chg_m5=5.0)
        insert_entry_event(db, "solana", "RL")
        mod = MemecoinLottery(cfg, db, log, risk, dex, llm=None,
                              settings=BSettings(use_llm_scoring=False))
        mod._process_new_signals()
        assert mod.positions_opened == 0 and "solana:RL" in mod._watchlist
        # Price pulls back 30% but still knife-falling this minute -> no entry yet
        dex.set("solana", "RL", price_usd=0.0007, chg_h1=40.0, chg_m5=-20.0)
        mod._watch_last_check = 0
        mod._check_watchlist()
        assert mod.positions_opened == 0, "must wait for the m5 dump to pause"
        # Dump pauses at -30% off first-seen -> reload entry fires
        dex.set("solana", "RL", price_usd=0.0007, chg_h1=40.0, chg_m5=-1.0)
        mod._watch_last_check = 0
        mod._check_watchlist()
        assert mod.positions_opened == 1 and mod.watch_entries == 1
        meta = json.loads(db.open_trades(module="B")[0]["metadata_json"])
        assert meta["entry_via"] == "pullback"
        assert abs(meta["first_seen_price"] - 0.001) < 1e-12
        assert "solana:RL" not in mod._watchlist
        print("OK: watchlist pullback entry — bought the reload at -30%, not the rocket")


def test_b_watchlist_expiry():
    """v3: a watchlisted token whose pullback never comes is dropped after expiry."""
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "db.db"); log = Logger(td / "log")
        cfg = make_cfg(); risk = RiskManager(cfg, db, log)
        dex = FakeDexInfo()
        dex.set("solana", "EXP", price_usd=0.001, chg_h1=99.0)
        insert_entry_event(db, "solana", "EXP")
        mod = MemecoinLottery(cfg, db, log, risk, dex, llm=None,
                              settings=BSettings(use_llm_scoring=False, watch_expiry_s=0.05))
        mod._process_new_signals()
        assert "solana:EXP" in mod._watchlist
        time.sleep(0.1)
        mod._watch_last_check = 0
        mod._check_watchlist()
        assert "solana:EXP" not in mod._watchlist and mod.watch_expired == 1
        assert mod.positions_opened == 0
        print("OK: watchlist expiry — no pullback, no trade, entry dropped")


def test_b_regime_gate_blocks_entries():
    """v3: SOL dumping hard -> no new entries (memecoins are levered SOL beta).
    Fail-open on missing data is covered by cached=None -> allow."""
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "db.db"); log = Logger(td / "log")
        cfg = make_cfg(); risk = RiskManager(cfg, db, log)
        dex = FakeDexInfo()
        dex.set("solana", "RG1")
        insert_entry_event(db, "solana", "RG1")
        mod = MemecoinLottery(cfg, db, log, risk, dex, llm=None,
                              settings=BSettings(use_llm_scoring=False,
                                                 regime_gate_enabled=True))
        mod._regime_cache = (time.time(), -8.0)   # SOL -8% in 24h, cache fresh
        mod._process_new_signals()
        assert mod.positions_opened == 0 and mod.regime_skips == 1
        # Regime recovers -> same-token event trades (new event id)
        dex.set("solana", "RG2")
        insert_entry_event(db, "solana", "RG2")
        mod._regime_cache = (time.time(), +1.5)
        mod._process_new_signals()
        assert mod.positions_opened == 1
        print("OK: regime gate — SOL -8% blocks entries, recovery trades again")


def test_b_require_strong_forensics_gate():
    """STRONG-only gate: OK and WEAK tiers are rejected before the LLM call;
    STRONG trades. Data-driven (OK+WEAK were 0-for-5 over the first pivot trades)."""
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "db.db"); log = Logger(td / "log")
        cfg = make_cfg(); risk = RiskManager(cfg, db, log)
        dex = FakeDexInfo(); forensics = FakeForensics()
        llm = MagicMock(); llm.daily_spend.return_value = 0.0; llm.daily_cap_usd = 5.0
        llm.call.return_value = LLMResult(
            text=json.dumps({"survival_prob": 70, "pump_prob": 60, "combined": 70,
                             "red_flags": [], "green_flags": [], "reasoning": "ok"}),
            input_tokens=200, output_tokens=50, cost_usd=0.0003, model="mock")
        mod = MemecoinLottery(cfg, db, log, risk, dex, llm=llm, forensics=forensics)  # gate ON by default
        # OK tier: clears hard gate, not STRONG (top10 55 is >40 strong, <65 weak)
        dex.set("solana", "TOK"); forensics.set("solana", "TOK", lp_locked_pct=100.0,
                top10_holder_pct=55.0, risk_score=5)
        # WEAK tier: top10 70 (>65)
        dex.set("solana", "TWK"); forensics.set("solana", "TWK", lp_locked_pct=100.0,
                top10_holder_pct=70.0, risk_score=5)
        # STRONG tier
        dex.set("solana", "TST"); forensics.set("solana", "TST", lp_locked_pct=100.0,
                top10_holder_pct=20.0, risk_score=5)
        for a in ("TOK", "TWK", "TST"):
            insert_entry_event(db, "solana", a)
        mod._process_new_signals()
        assert mod.tier_rejects == 2, f"OK+WEAK should be tier-rejected, got {mod.tier_rejects}"
        assert mod.positions_opened == 1
        meta = json.loads(db.open_trades(module="B")[0]["metadata_json"])
        assert meta["forensics_tier"] == "STRONG"
        assert llm.call.call_count == 1, "LLM only spent on the STRONG candidate"
        print("OK: STRONG-only gate rejects OK/WEAK pre-LLM, trades STRONG")


def test_b_deployer_serial_farm_hard_rejects():
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "db.db"); log = Logger(td / "log")
        cfg = make_cfg(); risk = RiskManager(cfg, db, log)
        dex = FakeDexInfo(); forensics = FakeForensics()
        dex.set("solana", "TD1")
        # Structurally CLEAN forensics (would pass), but the deployer launched 10
        # tokens whose best ever was $2k mcap — a spam/rug farm. Must reject.
        forensics.set("solana", "TD1", lp_locked_pct=100.0, top10_holder_pct=20.0,
                      risk_score=5, deployer_address="RUGFARM1",
                      creator_token_count=10, deployer_best_prior_mcap=2000.0)
        insert_entry_event(db, "solana", "TD1")
        llm = MagicMock()
        mod = MemecoinLottery(cfg, db, log, risk, dex, llm=llm, forensics=forensics,
                              deployer=DeployerReputation(db))
        mod._process_new_signals()
        assert mod.positions_opened == 0
        assert mod.deployer_rejects == 1
        assert llm.call.call_count == 0, "serial-farm deployer must reject before any LLM spend"
        print("OK: serial rug-farm deployer hard-rejected pre-LLM")


def test_b_deployer_first_party_memory_avoids_repeat_loser():
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "db.db"); log = Logger(td / "log")
        cfg = make_cfg(); risk = RiskManager(cfg, db, log)
        dep = DeployerReputation(db)
        # We've already lost on this deployer twice (accumulated first-party memory)
        dep.record("LOSER1", "tokA", -10.0)
        dep.record("LOSER1", "tokB", -8.0)
        dex = FakeDexInfo(); forensics = FakeForensics()
        dex.set("solana", "TD2")
        # Clean forensics AND a respectable prior ($80k) — only our own history
        # condemns this deployer. That's the compounding edge.
        forensics.set("solana", "TD2", lp_locked_pct=100.0, top10_holder_pct=20.0,
                      risk_score=5, deployer_address="LOSER1",
                      creator_token_count=1, deployer_best_prior_mcap=80000.0)
        insert_entry_event(db, "solana", "TD2")
        mod = MemecoinLottery(cfg, db, log, risk, dex, llm=None,
                              settings=BSettings(use_llm_scoring=False),
                              forensics=forensics, deployer=dep)
        mod._process_new_signals()
        assert mod.positions_opened == 0
        assert mod.deployer_rejects == 1
        print("OK: deployer we keep losing on is avoided (first-party memory)")


def test_b_deployer_outcome_recorded_on_close():
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "db.db"); log = Logger(td / "log")
        cfg = make_cfg(); risk = RiskManager(cfg, db, log)
        dep = DeployerReputation(db)
        dex = FakeDexInfo(); forensics = FakeForensics()
        dex.set("solana", "TD3")
        forensics.set("solana", "TD3", lp_locked_pct=100.0, top10_holder_pct=20.0,
                      risk_score=5, deployer_address="GOODDEV",
                      creator_token_count=1, deployer_best_prior_mcap=120000.0)
        insert_entry_event(db, "solana", "TD3")
        mod = MemecoinLottery(cfg, db, log, risk, dex, llm=None,
                              settings=BSettings(use_llm_scoring=False),
                              forensics=forensics, deployer=dep)
        mod._process_new_signals()
        assert mod.positions_opened == 1
        entry = db.open_trades(module="B")[0]["entry_price"]
        # Pump past the 25x take-profit and close
        dex.set("solana", "TD3", price_usd=entry * 30)
        mod._check_exits()
        row = db._conn().execute(
            "SELECT outcome FROM deployer_history WHERE deployer='GOODDEV'").fetchone()
        assert row is not None and row["outcome"] == "win", "win must be recorded for the deployer"
        print("OK: deployer outcome recorded on close (memory compounds)")


def test_b_retries_not_yet_indexed_token_then_trades():
    """A just-graduated token may hit the module BEFORE DexScreener indexes
    it (2026-07-17: 4/40 real graduates lost this way). The event must be
    retried within the bounded window and trade once data appears — but a
    permanently unindexed one must eventually be given up on."""
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "db.db"); log = Logger(td / "log")
        cfg = make_cfg(); risk = RiskManager(cfg, db, log)
        dex = FakeDexInfo()          # deliberately NO dex.set yet
        insert_entry_event(db, "solana", "TIDX")
        mod = MemecoinLottery(cfg, db, log, risk, dex, llm=None,
                               settings=BSettings(use_llm_scoring=False))
        mod._process_new_signals()
        assert mod.positions_opened == 0
        assert mod.signals_seen == 1
        # A few ticks later DexScreener knows the pool -> must open now.
        mod._process_new_signals()   # still unindexed, retry #2
        dex.set("solana", "TIDX")
        mod._process_new_signals()
        assert mod.positions_opened == 1, "retry must pick the token up once indexed"
        assert mod.signals_seen == 1, "retries must not inflate the seen counter"
        print("OK: unindexed fresh graduate retried until DexScreener catches up")

        # And the give-up bound: a second, never-indexed event stops retrying.
        insert_entry_event(db, "solana", "TNEVER", kind="k2")
        for _ in range(mod.s.dex_index_max_retries + 2):
            mod._process_new_signals()
        eid = db._conn().execute(
            "SELECT id FROM events WHERE source_id LIKE '%TNEVER%'").fetchone()["id"]
        assert eid not in mod._dex_retry, "exhausted event must leave the retry dict"
        assert eid in mod._considered, "exhausted event must stay considered (done)"
        print("OK: permanently unindexed event gives up after the bounded window")


def test_b_watchlist_survives_restart():
    """With the pumpfun source most graduates arrive mid-spike, so the
    watchlist IS the entry pipeline — it must survive a bot restart."""
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "db.db"); log = Logger(td / "log")
        cfg = make_cfg(); risk = RiskManager(cfg, db, log)
        dex = FakeDexInfo()
        # Mid-spike token -> gets watchlisted, not bought
        dex.set("solana", "WLP", chg_m5=25.0)
        insert_entry_event(db, "solana", "WLP", stage="graduated")
        mod1 = MemecoinLottery(cfg, db, log, risk, dex, llm=None,
                                settings=BSettings(use_llm_scoring=False))
        mod1._process_new_signals()
        assert len(mod1._watchlist) == 1 and mod1.positions_opened == 0
        # "Restart": fresh instance on the same DB must restore the watchlist
        mod2 = MemecoinLottery(cfg, db, log, risk, dex, llm=None,
                                settings=BSettings(use_llm_scoring=False))
        assert len(mod2._watchlist) == 1, "watchlist lost on restart"
        entry = list(mod2._watchlist.values())[0]
        assert entry["stage"] == "graduated", "stage must survive persistence"
        # Pullback comes after the restart -> restored entry must trade
        dex.set("solana", "WLP", price_usd=0.001 * 0.75, chg_m5=0.5)
        mod2._watch_last_check = 0.0
        mod2._check_watchlist()
        assert mod2.watch_entries == 1 and mod2.positions_opened == 1
        # And the consumed entry is persisted away (a third instance is empty)
        mod3 = MemecoinLottery(cfg, db, log, risk, dex, llm=None,
                                settings=BSettings(use_llm_scoring=False))
        assert len(mod3._watchlist) == 0
        print("OK: watchlist survives restart, trades the pullback, then clears")


def test_b_live_sell_retry_escalates_priority_fee():
    """Repeated sell failures are usually congestion — each retry must bid a
    higher priority fee (capped) instead of repeating the losing bid."""
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "db.db"); log = Logger(td / "log")
        cfg = _live_cfg(); risk = RiskManager(cfg, db, log)
        dex = FakeDexInfo(); _live_dex(dex, "FEE1")
        insert_entry_event(db, "solana", "FEE1", stage="graduated")
        sol = FakeSolWallet(balance=1.0)
        fees_seen = []
        orig_sell = sol.sell_all

        def spy_sell(mint, **kw):
            fees_seen.append(kw.get("priority_fee_sol"))
            return orig_sell(mint, **kw)

        sol.sell_all = spy_sell
        mod = MemecoinLottery(cfg, db, log, risk, dex, llm=None,
                              settings=BSettings(use_llm_scoring=False), sol=sol)
        mod._process_new_signals()
        assert mod.live_opened == 1
        base = mod.s.live_priority_fee_sol
        # Trip the TP, fail the sell twice, then let it succeed
        sol.fail_sell = True
        dex.tokens["solana:FEE1"].price_usd = 0.0035
        dex.tokens["solana:FEE1"].price_native = 0.0035 / 150.0
        mod._check_exits()   # fail #1 at base fee
        mod._check_exits()   # fail #2 at 2x
        sol.fail_sell = False
        mod._check_exits()   # succeeds at 3x
        assert fees_seen[0] == base
        assert fees_seen[1] == base * 2
        assert fees_seen[2] == base * 3
        assert db.open_trades(module="B") == []
        print("OK: sell retries escalate priority fee (1x -> 2x -> 3x) until filled")


# ---------- LIVE execution path (PumpPortal, 2026-07-15) ----------

from catalyst.solana_wallet import TradeResult


class FakeSolWallet:
    """In-memory SolanaWallet. Records buys/sells; balances configurable."""
    def __init__(self, balance: float = 1.0) -> None:
        self.balance = balance
        self.pubkey = "FakePubkey1111111111111111111111111111111111"
        self.buys: list[tuple[str, float]] = []
        self.sells: list[str] = []
        self.fail_sell = False
        self.sell_sol_received = 0.09

    def sol_balance(self):
        return self.balance

    def buy(self, mint, sol_amount, **kw):
        self.buys.append((mint, sol_amount))
        # 1% slippage/fees baked into the measured fill
        return TradeResult(ok=True, signature="sigBUY111",
                           sol_delta=-sol_amount,
                           tokens_delta=(sol_amount * 150.0 * 0.99) / 0.001)

    def sell_all(self, mint, **kw):
        if self.fail_sell:
            return TradeResult(ok=False, msg="rpc down")
        self.sells.append(mint)
        return TradeResult(ok=True, signature="sigSELL11",
                           sol_delta=self.sell_sol_received,
                           tokens_delta=-1.0)


def _live_cfg() -> Config:
    c = make_cfg()
    c.mode = "live"
    c.live_armed = True
    c.b_live = True
    c.b_live_trade_usd = 10.0
    c.b_live_max_open = 3
    return c


def _live_dex(dex: FakeDexInfo, addr: str, **kw) -> None:
    # price_native such that native_usd = 150 $/SOL
    dex.set("solana", addr, price_native=0.001 / 150.0, **kw)


def test_b_live_build_failure_retries_event_safely():
    """A pure PumpPortal BUILD failure sent nothing on-chain — the candidate
    must be retried instead of burned. Send failures must NOT event-retry
    (double-buy risk if the tx lands late)."""
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "db.db"); log = Logger(td / "log")
        cfg = _live_cfg(); risk = RiskManager(cfg, db, log)
        dex = FakeDexInfo(); _live_dex(dex, "BF1")
        insert_entry_event(db, "solana", "BF1", stage="graduated")
        sol = FakeSolWallet(balance=1.0)
        from catalyst.solana_wallet import TradeResult as TR
        fail_msgs = ["pumpportal build failed"]

        orig_buy = sol.buy
        def flaky_buy(mint, sol_amount, **kw):
            if fail_msgs:
                return TR(ok=False, msg=fail_msgs.pop(0))
            return orig_buy(mint, sol_amount, **kw)
        sol.buy = flaky_buy

        mod = MemecoinLottery(cfg, db, log, risk, dex, llm=None,
                              settings=BSettings(use_llm_scoring=False), sol=sol)
        mod._process_new_signals()   # build fails -> no trade, event kept
        assert mod.live_opened == 0 and mod.live_buy_fails == 1
        assert db.open_trades(module="B") == []
        mod._process_new_signals()   # retry -> buy succeeds now
        assert mod.live_opened == 1, "build-failed candidate must be retried"
        print("OK: pumpportal build failure retries the entry")

        # Contrast: a SEND failure must consume the event (no retry)
        dex_key = "BF2"; _live_dex(dex, dex_key)
        insert_entry_event(db, "solana", dex_key, stage="graduated")
        fail_msgs.append("send failed (after rebuild)")
        mod._process_new_signals()
        opened_before = mod.live_opened
        mod._process_new_signals()
        assert mod.live_opened == opened_before, "send failure must not event-retry"
        print("OK: send failure does not event-retry (orphan-safe)")


def test_b_live_entry_buys_for_real_and_labels_live():
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "db.db"); log = Logger(td / "log")
        cfg = _live_cfg(); risk = RiskManager(cfg, db, log)
        dex = FakeDexInfo(); _live_dex(dex, "LV1")
        insert_entry_event(db, "solana", "LV1", stage="graduated")
        sol = FakeSolWallet(balance=1.0)
        mod = MemecoinLottery(cfg, db, log, risk, dex, llm=None,
                              settings=BSettings(use_llm_scoring=False), sol=sol)
        mod._process_new_signals()
        assert mod.positions_opened == 1 and mod.live_opened == 1
        assert len(sol.buys) == 1, "must place a REAL buy"
        mint, sol_amount = sol.buys[0]
        assert mint == "LV1"
        assert abs(sol_amount - 10.0 / 150.0) < 1e-9, f"size must be $10 in SOL, got {sol_amount}"
        row = db.open_trades(module="B")[0]
        assert row["mode"] == "live", "real fill must be labeled live"
        assert row["exchange"] == "pumpfun-live"
        meta = json.loads(row["metadata_json"])
        assert meta["live_tx_buy"] == "sigBUY111"
        # entry price = measured cost basis (~1% above quote due to baked slippage)
        assert row["entry_price"] > 0.001, "cost basis must include slippage/fees"
        print("OK: live entry places real buy, labels mode=live, books cost basis")


def test_b_live_curve_stage_stays_shadow():
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "db.db"); log = Logger(td / "log")
        cfg = _live_cfg(); risk = RiskManager(cfg, db, log)
        dex = FakeDexInfo(); _live_dex(dex, "CV1")
        insert_entry_event(db, "solana", "CV1", stage="curve")
        sol = FakeSolWallet(balance=1.0)
        mod = MemecoinLottery(cfg, db, log, risk, dex, llm=None,
                              settings=BSettings(use_llm_scoring=False), sol=sol)
        mod._process_new_signals()
        assert mod.positions_opened == 1
        assert sol.buys == [], "curve-stage must NEVER buy for real"
        assert db.open_trades(module="B")[0]["mode"] == "shadow"
        print("OK: curve-stage entry stays shadow even with live armed+funded")


def test_b_live_unfunded_wallet_falls_back_to_shadow():
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "db.db"); log = Logger(td / "log")
        cfg = _live_cfg(); risk = RiskManager(cfg, db, log)
        dex = FakeDexInfo(); _live_dex(dex, "UF1")
        insert_entry_event(db, "solana", "UF1", stage="graduated")
        sol = FakeSolWallet(balance=0.0)   # user hasn't funded yet
        mod = MemecoinLottery(cfg, db, log, risk, dex, llm=None,
                              settings=BSettings(use_llm_scoring=False), sol=sol)
        mod._process_new_signals()
        assert sol.buys == []
        rows = db.open_trades(module="B")
        assert len(rows) == 1 and rows[0]["mode"] == "shadow"
        print("OK: unfunded wallet -> live entry degrades to shadow with a warn")


def test_b_live_exit_sells_for_real_and_failed_sell_keeps_open():
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "db.db"); log = Logger(td / "log")
        cfg = _live_cfg(); risk = RiskManager(cfg, db, log)
        dex = FakeDexInfo(); _live_dex(dex, "LX1")
        insert_entry_event(db, "solana", "LX1", stage="graduated")
        sol = FakeSolWallet(balance=1.0)
        mod = MemecoinLottery(cfg, db, log, risk, dex, llm=None,
                              settings=BSettings(use_llm_scoring=False), sol=sol)
        mod._process_new_signals()
        assert mod.live_opened == 1
        # Pump past the 3x TP, but the sell FAILS -> trade must stay open.
        # (Scale price_native with price_usd so the pair's implied SOL/USD
        # stays a realistic 150 — native_usd feeds the proceeds conversion.)
        sol.fail_sell = True
        dex.tokens["solana:LX1"].price_usd = 0.0035
        dex.tokens["solana:LX1"].price_native = 0.0035 / 150.0
        mod._check_exits()
        rows = db.open_trades(module="B")
        assert len(rows) == 1, "failed live sell must keep the trade open"
        assert json.loads(rows[0]["metadata_json"])["live_sell_fails"] == 1
        # Sell works on the retry -> closes with measured proceeds
        sol.fail_sell = False
        mod._check_exits()
        assert db.open_trades(module="B") == []
        assert sol.sells == ["LX1"]
        conn = db._conn()
        row = conn.execute("SELECT * FROM trades WHERE module='B'").fetchone()
        assert row["status"] == "closed" and row["mode"] == "live"
        meta = json.loads(row["metadata_json"])
        assert meta["live_tx_sell"] == "sigSELL11"
        # proceeds = 0.09 SOL * 150 = $13.50 on ~$10 entry -> positive pnl
        assert row["pnl_usd"] > 2.0, f"expected clean profit, got {row['pnl_usd']}"
        print("OK: live exit sells for real; failed sell retries instead of fake-closing")


def test_b_live_slot_cap_limits_concurrent_live_positions():
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "db.db"); log = Logger(td / "log")
        cfg = _live_cfg(); cfg.b_live_max_open = 1
        risk = RiskManager(cfg, db, log)
        dex = FakeDexInfo()
        _live_dex(dex, "SC1"); _live_dex(dex, "SC2")
        insert_entry_event(db, "solana", "SC1", stage="graduated")
        insert_entry_event(db, "solana", "SC2", stage="graduated")
        sol = FakeSolWallet(balance=1.0)
        mod = MemecoinLottery(cfg, db, log, risk, dex, llm=None,
                              settings=BSettings(use_llm_scoring=False), sol=sol)
        mod._process_new_signals()
        assert mod.positions_opened == 2
        assert len(sol.buys) == 1, "second entry must respect the live slot cap"
        modes = sorted(r["mode"] for r in db.open_trades(module="B"))
        assert modes == ["live", "shadow"]
        print("OK: live slot cap holds; overflow entries degrade to shadow")


if __name__ == "__main__":
    test_b_rule_filter_rejects_thin_liquidity()
    test_b_rule_filter_rejects_old_token()
    test_b_rule_filter_rejects_low_h24_volume()
    test_b_rule_filter_passes_clean_candidate_rule_only_mode()
    test_b_trades_are_shadow_even_when_bot_is_armed_live()
    test_b_llm_scoring_rejects_low_score()
    test_b_llm_scoring_accepts_high_score()
    test_b_rejection_cooldown_blocks_rescore()
    test_b_conviction_tiered_sizing()
    test_b_forensics_conviction_scales_size()
    test_b_exit_take_profit()
    test_b_exit_trailing_stop_locks_profit()
    test_b_time_stop_kills_losers_spares_winners()
    test_b_exit_stop_loss()
    test_b_rug_detection()
    test_b_dex_recovery_clears_miss()
    test_b_respects_max_open_positions()
    test_b_forensics_danger_flag_hard_rejects()
    test_b_forensics_unlocked_lp_rejects()
    test_b_forensics_holder_concentration_rejects()
    test_b_forensics_unavailable_fails_closed()
    test_b_forensics_clean_report_trades_and_feeds_llm()
    test_b_ignores_geckoterminal_source()
    test_b_anti_chase_watchlists_vertical()
    test_b_watchlist_pullback_entry()
    test_b_watchlist_expiry()
    test_b_regime_gate_blocks_entries()
    test_b_require_strong_forensics_gate()
    test_b_deployer_serial_farm_hard_rejects()
    test_b_deployer_first_party_memory_avoids_repeat_loser()
    test_b_deployer_outcome_recorded_on_close()
    test_b_retries_not_yet_indexed_token_then_trades()
    test_b_watchlist_survives_restart()
    test_b_live_sell_retry_escalates_priority_fee()
    test_b_live_build_failure_retries_event_safely()
    test_b_live_entry_buys_for_real_and_labels_live()
    test_b_live_curve_stage_stays_shadow()
    test_b_live_unfunded_wallet_falls_back_to_shadow()
    test_b_live_exit_sells_for_real_and_failed_sell_keeps_open()
    test_b_live_slot_cap_limits_concurrent_live_positions()
    print("\nALL MODULE B TESTS PASSED")
