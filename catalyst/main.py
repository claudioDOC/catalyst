from __future__ import annotations

import signal
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from .classifier import Classifier
from .config import Config, ROOT
from .db import DB
from .exchanges.bybit import BybitExchange
from .executor import Executor
from .llm import LLMClient
from .log import Logger
from .modules.a_event_sniper import EventSniper
from .modules.b_memecoin import BSettings, MemecoinLottery
from .modules.c_funding import FundingCarry
from .modules.d_event_fader import EventFader
from .modules.e_bounce import BounceBuyer
from .risk import RiskManager
from .signals.aggregator import Aggregator
from .signals.base import SignalSource
from .signals.dex_info import DexInfoClient
from .signals.forensics import ForensicsClient
from .signals.deployer import DeployerReputation
from .signals.sources.binance_ann import BinanceAnnouncements
from .signals.sources.bithumb_notices import BithumbNotices
from .signals.sources.bybit_ann import BybitAnnouncements
from .signals.sources.coinbase_products import CoinbaseProducts
from .signals.sources.cryptopanic import CryptoPanic
from .signals.sources.dexscreener import DexScreener
from .signals.sources.geckoterminal_trending import GeckoTerminalTrending
from .signals.sources.kucoin_ann import KucoinAnnouncements
from .signals.sources.news_feeds import NewsFeeds
from .signals.sources.okx_ann import OkxAnnouncements
from .signals.sources.pumpfun import PumpFun
from .signals.sources.upbit_ann import UpbitAnnouncements

STOP_FILE = ROOT / "STOP"
LOG_FILE = ROOT / "catalyst.log"
DB_FILE = ROOT / "data" / "catalyst.db"


class Bot:
    def __init__(self) -> None:
        self.cfg = Config.load()
        self.log = Logger(LOG_FILE, level=self.cfg.log_level)
        self.db = DB(DB_FILE)
        self.risk = RiskManager(self.cfg, self.db, self.log)
        self._stop = threading.Event()
        self._health_interval_s = 30.0
        self._last_summary_date: str = ""
        self.aggregator = self._build_aggregator()
        self._llm: LLMClient | None = self._build_llm_singleton()
        self.classifier: Classifier | None = self._build_classifier()
        self.module_a: EventSniper | None = self._build_module_a()
        self.module_b: MemecoinLottery | None = self._build_module_b()
        self.module_c: FundingCarry | None = self._build_module_c()
        self.module_d: EventFader | None = self._build_module_d()
        self.module_e: BounceBuyer | None = self._build_module_e()

    def _build_module_a(self) -> EventSniper | None:
        """Build Module A if enabled. Two executors: spot (primary) and linear
        perp (fallback for tokens listed perp-only — Bybit's TradFi perps,
        new perp launches before spot, etc).
        Live mode needs API keys; shadow uses public endpoints."""
        if not self.cfg.module_a_enabled:
            return None
        bybit_spot = self._bybit_spot()
        spot_executor = Executor(exchange=bybit_spot, log=self.log, mode=self.cfg.effective_mode())
        bybit_linear = BybitExchange(
            log=self.log,
            api_key=self.cfg.bybit_api_key,
            api_secret=self.cfg.bybit_api_secret,
            testnet=self.cfg.bybit_testnet,
            category="linear",
        )
        linear_executor = Executor(exchange=bybit_linear, log=self.log, mode=self.cfg.effective_mode())
        return EventSniper(self.cfg, self.db, self.log, self.risk,
                            spot_executor, linear_executor=linear_executor)

    def _build_module_b(self) -> MemecoinLottery | None:
        """Module B = memecoin lottery. Watches DexScreener events, optional
        LLM scoring, shadow positions tracked against real DEX prices."""
        if not self.cfg.module_b_enabled:
            return None
        dex = DexInfoClient()
        forensics = ForensicsClient()
        deployer = DeployerReputation(self.db)
        # Live execution wallet — only wired when the user's B-live switch is
        # on AND a key exists. An unfunded wallet keeps entries in shadow with
        # a WARN (funding the wallet is the user's physical go-signal).
        sol = None
        if self.cfg.b_live and self.cfg.sol_private_key:
            from .solana_wallet import SolanaWallet
            try:
                sol = SolanaWallet(self.cfg.sol_private_key, self.log,
                                   rpc_url=self.cfg.sol_rpc_url)
                self.log.warn(f"*** MODULE B LIVE EXECUTION WIRED (PumpPortal) — "
                              f"wallet {sol.pubkey}, flat ${self.cfg.b_live_trade_usd:.0f}/trade, "
                              f"max {self.cfg.b_live_max_open} open ***")
            except Exception as exc:
                self.log.warn(f"Module B live wallet init failed (staying shadow): {exc}")
        # regime_gate_enabled only here (not in the BSettings default) so unit
        # tests stay offline while production gets the SOL trend filter.
        return MemecoinLottery(self.cfg, self.db, self.log, self.risk, dex, llm=self._llm,
                               forensics=forensics, deployer=deployer, sol=sol,
                               settings=BSettings(regime_gate_enabled=True))

    def _build_module_c(self) -> FundingCarry | None:
        """Module C = delta-neutral funding carry. Spot long + perp short on Bybit."""
        if not self.cfg.module_c_enabled:
            return None
        spot = self._bybit_spot()
        linear = BybitExchange(
            log=self.log,
            api_key=self.cfg.bybit_api_key,
            api_secret=self.cfg.bybit_api_secret,
            testnet=self.cfg.bybit_testnet,
            category="linear",
        )
        return FundingCarry(self.cfg, self.db, self.log, self.risk, spot, linear)

    def _build_module_d(self) -> EventFader | None:
        """Module D = event fader. Shorts classifier-tagged hack/delisting
        events on Bybit linear perps. Needs the classifier (LLM) to label
        events; without it the module would idle forever, so skip cleanly."""
        if not self.cfg.module_d_enabled:
            return None
        bybit_linear = BybitExchange(
            log=self.log,
            api_key=self.cfg.bybit_api_key,
            api_secret=self.cfg.bybit_api_secret,
            testnet=self.cfg.bybit_testnet,
            category="linear",
        )
        linear_executor = Executor(exchange=bybit_linear, log=self.log, mode=self.cfg.effective_mode())
        return EventFader(self.cfg, self.db, self.log, self.risk, linear_executor)

    def _build_module_e(self) -> BounceBuyer | None:
        """Module E = bounce buyer. Longs the overshoot after the same bad-news
        events Module D shorts. Ships shadow-only (Config.e_live) because its
        backtest is promising but not yet significant — see ESettings."""
        if not self.cfg.module_e_enabled:
            return None
        bybit_linear = BybitExchange(
            log=self.log,
            api_key=self.cfg.bybit_api_key,
            api_secret=self.cfg.bybit_api_secret,
            testnet=self.cfg.bybit_testnet,
            category="linear",
        )
        # Shadow unless BOTH the bot is live-armed and e_live is set; the
        # module re-checks per order via its own _live().
        mode = "live" if (self.cfg.live_active and self.cfg.e_live) else "shadow"
        linear_executor = Executor(exchange=bybit_linear, log=self.log, mode=mode)
        return BounceBuyer(self.cfg, self.db, self.log, self.risk, linear_executor)

    def _bybit_spot(self) -> BybitExchange:
        return BybitExchange(
            log=self.log,
            api_key=self.cfg.bybit_api_key,
            api_secret=self.cfg.bybit_api_secret,
            testnet=self.cfg.bybit_testnet,
            category="spot",
        )

    def _build_llm_singleton(self) -> LLMClient | None:
        """Single LLM client shared by classifier and any module that scores."""
        if not self.cfg.anthropic_api_key:
            return None
        return LLMClient(
            api_key=self.cfg.anthropic_api_key,
            model=self.cfg.llm_model,
            daily_cap_usd=self.cfg.llm_max_daily_usd,
            db=self.db,
            log=self.log,
        )

    def _build_classifier(self) -> Classifier | None:
        """Build the LLM classifier, or None if ANTHROPIC_API_KEY is absent.
        Bot keeps running without it — aggregator-only mode. Add the key to
        .env and restart to enable."""
        if self._llm is None:
            return None
        return Classifier(self.db, self.log, self._llm)

    def _build_aggregator(self) -> Aggregator:
        # Sources that work without API keys run unconditionally. CryptoPanic
        # requires a key and is opt-in via .env.
        sources: list[SignalSource] = [
            BinanceAnnouncements(),
            BybitAnnouncements(),
            CoinbaseProducts(),
            OkxAnnouncements(),
            KucoinAnnouncements(),
            UpbitAnnouncements(),
            BithumbNotices(),
            DexScreener(),
            GeckoTerminalTrending(),
            NewsFeeds(),
            PumpFun(),
        ]
        if self.cfg.cryptopanic_api_key:
            sources.append(CryptoPanic(self.cfg.cryptopanic_api_key))
        return Aggregator(self.db, self.log, sources)

    # ---------- lifecycle ----------

    def boot_summary(self) -> None:
        c = self.cfg
        self.log.info("=" * 70)
        self.log.info(f"CATALYST | mode={c.mode} armed={c.live_armed} "
                      f"effective={c.effective_mode()} bankroll=${c.bankroll_usd:.0f}")
        self.log.info(
            f"  modules: A={c.module_a_enabled} B={c.module_b_enabled} "
            f"C={c.module_c_enabled} D={c.module_d_enabled} E={c.module_e_enabled}"
            f"{'(shadow)' if c.module_e_enabled and not c.e_live else ''} "
            f"conviction={c.conviction_enabled}"
        )
        self.log.info(
            f"  alloc: A=${c.alloc_usd('A'):.0f} B=${c.alloc_usd('B'):.0f} "
            f"C=${c.alloc_usd('C'):.0f} D=${c.alloc_usd('D'):.0f} E=${c.alloc_usd('E'):.0f} "
            f"conviction=${c.alloc_usd('conviction'):.0f}"
        )
        self.log.info(
            f"  risk caps: daily-halt -{c.daily_drawdown_halt_pct:.0f}% "
            f"weekly-review -{c.weekly_drawdown_review_pct:.0f}% "
            f"per-position max {c.max_position_pct:.0f}%"
        )
        if c.live_active:
            self.log.warn("  *** LIVE + ARMED — REAL ORDERS WILL BE SENT ***")
            self.log.warn(f"  *** live per-trade cap: ${c.live_max_trade_usd:.2f} ***")
        elif c.mode == "live" and not c.live_armed:
            self.log.warn("  mode=live but NOT armed (CAT_LIVE_ARMED!=true) "
                          "-> running SHADOW. Set CAT_LIVE_ARMED=true to send real orders.")
        else:
            self.log.info("  shadow mode — decisions logged, no real orders")
        # Show LLM and exchange presence (without revealing secrets)
        self.log.info(
            f"  exchanges: bybit={'yes' if c.bybit_api_key else 'no'} "
            f"kraken={'yes' if c.kraken_api_key else 'no'}; "
            f"sol_wallet={'yes' if c.sol_private_key else 'no'}"
        )
        self.log.info(
            f"  llm: {'yes' if c.anthropic_api_key else 'no'} "
            f"(model={c.llm_model}, daily_cap=${c.llm_max_daily_usd:.2f})"
        )
        self.log.info(
            f"  signals: cryptopanic={'yes' if c.cryptopanic_api_key else 'no'}"
        )
        self.log.info("=" * 70)

    def check_stop_file(self) -> bool:
        if STOP_FILE.exists() and not self._stop.is_set():
            self.log.info(f"STOP file at {STOP_FILE} -> shutting down")
            self._stop.set()
        return self._stop.is_set()

    def health_tick(self) -> None:
        """Periodic snapshot of risk + aggregator state — feeds future monitoring."""
        snap = self.risk.status_snapshot()
        # LIVE = real money that actually moved. ALL = live+shadow combined,
        # for research visibility only. Keep them visually distinct so no one
        # (bot or human) ever reads a shadow swing as an account-balance change
        # — that exact confusion happened 2026-07-08 (a shadow close reported
        # as "+$2.89" with zero effect on the real Bybit balance).
        self.log.info(
            f"[HEALTH] LIVE day=${snap['day_pnl_live_usd']:+.2f} "
            f"week=${snap['week_pnl_live_usd']:+.2f} cum=${snap['cum_pnl_live_usd']:+.2f} "
            f"| all(+shadow) day=${snap['day_pnl_usd']:+.2f} week=${snap['week_pnl_usd']:+.2f} "
            f"cum=${snap['cum_pnl_usd']:+.2f} | "
            f"expA=${snap['exposure_A']:.2f} expB=${snap['exposure_B']:.2f} "
            f"expC=${snap['exposure_C']:.2f} expD=${snap['exposure_D']:.2f}"
        )
        self.log.info(f"[AGG-STATS] {self.aggregator.stats_summary()}")
        if self.classifier:
            self.log.info(f"[CLS-STATS] {self.classifier.stats_summary()}")
        if self.module_a:
            self.log.info(f"[MOD-A-STATS] {self.module_a.stats_summary()}")
        if self.module_b:
            self.log.info(f"[MOD-B-STATS] {self.module_b.stats_summary()}")
        if self.module_c:
            self.log.info(f"[MOD-C-STATS] {self.module_c.stats_summary()}")
        if self.module_d:
            self.log.info(f"[MOD-D-STATS] {self.module_d.stats_summary()}")
        if self.module_e:
            self.log.info(f"[MOD-E-STATS] {self.module_e.stats_summary()}")
        self._maybe_emit_daily_summary()

    def _maybe_emit_daily_summary(self) -> None:
        """At the first health tick of a new UTC day, emit a single one-line
        digest for the day that just ended. Init on first run sets the date
        without emitting (we don't have a 'yesterday' on cold start)."""
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if not self._last_summary_date:
            self._last_summary_date = today
            return
        if today == self._last_summary_date:
            return
        # New UTC day. Emit a summary for the previous day, then rotate the log
        # if it has grown past 50MB.
        yesterday = self._last_summary_date
        self._last_summary_date = today
        try:
            self._emit_daily_summary(yesterday)
        except Exception as exc:
            self.log.warn(f"daily summary emit fail: {exc}")
        try:
            self._maybe_rotate_log()
        except Exception as exc:
            self.log.warn(f"log rotation fail: {exc}")

    def _maybe_rotate_log(self, max_bytes: int = 50 * 1024 * 1024) -> None:
        """If catalyst.log exceeds max_bytes, archive it with a timestamp suffix.
        Bot keeps writing; Logger opens the file fresh on each write so a renamed
        file becomes a new empty one transparently."""
        if not LOG_FILE.exists():
            return
        sz = LOG_FILE.stat().st_size
        if sz < max_bytes:
            return
        ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        archive = LOG_FILE.with_suffix(f".log.{ts}")
        LOG_FILE.rename(archive)
        self.log.info(f"[LOG-ROTATE] archived {archive.name} ({sz/(1024*1024):.1f}MB)")

    def _emit_daily_summary(self, date_str: str) -> None:
        """Query the DB for date_str and log a structured one-liner."""
        conn = self.db._conn()
        # Events captured (by source)
        evs = conn.execute(
            """SELECT source, COUNT(*) c FROM events
               WHERE strftime('%Y-%m-%d', datetime(fetched_at, 'unixepoch')) = ?
               GROUP BY source""",
            (date_str,),
        ).fetchall()
        ev_counts = {r["source"]: r["c"] for r in evs}
        ev_total = sum(ev_counts.values())
        # Classifications by type for events from that day
        cls_rows = conn.execute(
            """SELECT json_extract(classification_json, '$.event_type') t, COUNT(*) c
               FROM events
               WHERE strftime('%Y-%m-%d', datetime(fetched_at, 'unixepoch')) = ?
                 AND classified_at IS NOT NULL
               GROUP BY t""",
            (date_str,),
        ).fetchall()
        cls_counts = {(r["t"] or "?"): r["c"] for r in cls_rows}
        # PnL by module for that date
        pnl_rows = conn.execute(
            "SELECT module, realized_pnl_usd, trades_count, wins, losses "
            "FROM pnl_daily WHERE date = ?",
            (date_str,),
        ).fetchall()
        per_mod = {r["module"]: r for r in pnl_rows}
        day_pnl = sum(r["realized_pnl_usd"] for r in pnl_rows)
        day_trades = sum(r["trades_count"] for r in pnl_rows)
        day_wins = sum(r["wins"] for r in pnl_rows)
        day_losses = sum(r["losses"] for r in pnl_rows)
        # Cost
        spent = float(self.db.kv_get(f"llm_spend_{date_str}", "0") or 0)
        # Format the summary
        mod_str = " ".join(
            f"{m}=${per_mod[m]['realized_pnl_usd']:+.2f}({per_mod[m]['trades_count']})"
            for m in sorted(per_mod.keys())
        ) or "no_trades"
        cls_str = " ".join(f"{t}={c}" for t, c in sorted(cls_counts.items(),
                                                          key=lambda x: -x[1])[:5])
        self.log.info(
            f"[DAY-SUMMARY {date_str}] pnl=${day_pnl:+.2f} ({day_wins}W/{day_losses}L "
            f"in {day_trades} trades) | by_module: {mod_str} | "
            f"events={ev_total} | cls: {cls_str} | llm_spend=${spent:.4f}"
        )

    def run(self) -> None:
        self.boot_summary()
        any_module = (
            self.cfg.module_a_enabled or self.cfg.module_b_enabled or
            self.cfg.module_c_enabled or self.cfg.module_d_enabled or
            self.cfg.conviction_enabled
        )
        if not any_module:
            self.log.warn(
                "No modules enabled — running aggregator only (shadow data collection). "
                "Enable CAT_MODULE_*_ENABLED in .env to start trading."
            )

        # Aggregator runs even without modules — Phase 2 goal is just to capture
        # what's flowing through the signal sources, so we can review what the
        # classifier would have seen.
        self.aggregator.start()
        if self.classifier:
            self.classifier.start()
        else:
            self.log.info(
                "[CLS] no ANTHROPIC_API_KEY set — classifier disabled. "
                "Bot will capture events but won't classify them."
            )
        if self.module_a:
            self.module_a.start()
        if self.module_b:
            self.module_b.start()
        if self.module_c:
            self.module_c.start()
        if self.module_d:
            self.module_d.start()
        if self.module_e:
            self.module_e.start()
        try:
            next_health = 0.0
            while not self._stop.is_set():
                if self.check_stop_file():
                    break
                now = time.time()
                if now >= next_health:
                    self.health_tick()
                    next_health = now + self._health_interval_s
                self._stop.wait(1.0)
        finally:
            self.aggregator.stop()
            if self.classifier:
                self.classifier.stop()
            if self.module_a:
                self.module_a.stop()
            if self.module_b:
                self.module_b.stop()
            if self.module_c:
                self.module_c.stop()
            if self.module_d:
                self.module_d.stop()
            if self.module_e:
                self.module_e.stop()
            self.log.info("shutdown clean")


def _install_signal_handlers(bot: Bot) -> None:
    def handler(signum, _frame):
        bot.log.info(f"signal {signum} -> stopping")
        bot._stop.set()
    signal.signal(signal.SIGINT, handler)
    signal.signal(signal.SIGTERM, handler)


def main() -> int:
    bot = Bot()
    _install_signal_handlers(bot)
    try:
        bot.run()
    except Exception:
        import traceback
        bot.log.err("fatal:\n" + traceback.format_exc())
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
