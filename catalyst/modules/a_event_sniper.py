from __future__ import annotations

import json
import sqlite3
import threading
import time
from dataclasses import dataclass

from ..config import Config
from ..db import DB
from ..executor import Executor
from ..log import Logger
from ..risk import RiskManager, TradeIntent
from ..ticker_guard import is_suspect_ticker


@dataclass
class ASettings:
    """Module A trading rules. Loaded with sensible defaults; overridable via env later."""
    # When a tradeable event fires, we put this fraction of the module's allocation
    # into a single position. Lower = more diversification across events.
    position_fraction: float = 0.40
    # Minimum classifier confidence to actually act. Below this we still log
    # 'would have considered' but don't open.
    min_confidence: int = 70
    # Bybit symbol suffix to try when only a ticker is mentioned
    quote_suffix: str = "USDT"
    # Exit rules — time-based and price-based
    hold_max_seconds: float = 60 * 60         # force exit after 60 min
    take_profit_pct: float = 15.0             # exit at +15% (close half? for now full)
    stop_loss_pct: float = 8.0                # exit at -8%
    # CROSS-VENUE conviction (2026-06-12). The announcing venue determines the
    # edge, and they are NOT symmetric:
    #   - Bybit announcing its own listing = the most crowded trade in crypto,
    #     priced in within seconds by colocated bots. We trade it small.
    #   - Upbit/Coinbase announcing a token that ALREADY trades on Bybit = the
    #     cross-venue trade: the new venue's flow chases the token everywhere
    #     it trades for minutes-to-hours (Korea premium / Coinbase effect).
    #     Full conviction, longer hold, trailing exit so the runner can run.
    same_venue_size_mult: float = 0.5
    cross_venue_size_mult: float = 1.5
    cross_venue_hold_max_seconds: float = 4 * 3600   # listing pumps decay in hours
    cross_venue_trail_pct: float = 10.0              # exit 10% off peak (replaces fixed TP)
    # One entry per token per window, whatever the source. Sized to outlive a
    # cross-venue hold (4h) plus the republish cadence seen from KuCoin (4h).
    symbol_cooldown_s: float = 12 * 3600
    # Frequency of polling DB for newly-classified events
    tick_interval_s: float = 5.0
    # How often to check open positions for exit triggers
    position_check_interval_s: float = 10.0
    # Reject any classified event that's older than this when we see it. Prevents
    # the bot from acting on stale signals from a backlog (e.g. after a restart):
    # listing announcements only have alpha in the first 30-60 minutes. The
    # `classified_at` timestamp is the cutoff because that's when the classifier
    # decided it was tradeable — if the bot was offline when the event broke,
    # we already missed the move.
    max_event_age_seconds: float = 30 * 60   # 30 min


# Event types that Module A actually trades on. Listings + roadmap = buy the named
# token. We intentionally exclude hack_exploit here — Module A is long-biased on spot;
# shorting hacks belongs in a later module that uses perps.
A_TRADEABLE_TYPES = ("listing", "roadmap")

# Pegged/major assets: a new listing doesn't move them (a stablecoin listing
# long is dead capital + fees; majors are listed everywhere already).
A_NEVER_LONG = frozenset({
    "USDT", "USDC", "DAI", "FDUSD", "TUSD", "USDE", "PYUSD", "BUSD", "RLUSD",
    "USDS", "USD1", "BTC", "WBTC", "ETH", "WETH", "STETH", "SOL", "BNB",
})

# Sources where the announcer is Bybit itself — i.e. the venue we trade on.
# Everything else (upbit_ann, coinbase_products, binance_ann, cryptopanic, ...)
# is a cross-venue signal: another venue's listing pumping a token we can
# already buy on Bybit.
_SAME_VENUE_SOURCES = ("bybit_ann",)

# Korean-exchange listing announcements (2026-08-15 autopsy). The cross-venue
# thesis above assumed the new venue's flow chases the token on every market.
# For Korea that is FALSE, and it cost the module its worst cluster: HOME
# -7.3%, CAP -8.1%, KMNO -5.1%, BSB -8.0% — 0 winners in 4, -$2.77, each one
# sized 1.5x on that false conviction.
#
# Mechanism: the Upbit/Bithumb listing pump is a KRW-order-book phenomenon
# (the "Korea premium" lives on the Korean venue). The Bybit USDT pair isn't
# chased — arbitrageurs SELL the USDT side into the Korean premium. Buying
# that pair 5-11s after the notice means buying the arb spike at exhaustion,
# which is why all four hit or neared the -8% stop, three of them fast
# (CAP 8.7min, BSB 31.7min, HOME 46.8min).
#
# Demoted, not vetoed: n=4 is thin for a hard block, so these keep trading at
# the conservative same-venue profile (0.5x size, 60min hold, fixed TP/SL)
# instead of full conviction. That removes the leverage from an unproven
# pattern while still collecting data on it.
_KOREAN_LISTING_SOURCES = ("upbit_ann", "bithumb_notices")


class EventSniper:
    """Module A. Watches the events table for classifier-tagged tradeable opportunities
    and opens long spot positions on Bybit. Holds for a bounded window or until a
    profit/loss trigger, then exits.

    Runs in two daemon threads:
      - signal thread: polls DB for new shadow_consider events, opens positions
      - exit thread: checks open Module A positions for exit conditions

    All risk checks go through RiskManager.check() before any order. Module A is
    the layer that READS classifier output; it does not interpret events itself."""

    name = "A"

    def __init__(self, cfg: Config, db: DB, log: Logger, risk: RiskManager,
                 executor: Executor, linear_executor: Executor | None = None,
                 settings: ASettings | None = None) -> None:
        self.cfg = cfg
        self.db = db
        self.log = log
        self.risk = risk
        # Spot is the primary venue (lower fees, no liquidation risk).
        # Linear is the fallback for tokens that are listed as perpetuals only
        # (TradFi stock perps like QCOM/NBIS, or new crypto perps before spot).
        self.executor = executor                  # spot
        self.linear_executor = linear_executor    # optional perp fallback
        self.s = settings or ASettings()
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        # Track which event IDs we've already considered so we don't reprocess
        # in case the action_taken update lags. (Defense in depth — DB action_taken
        # filter is the primary gate.)
        self._considered: set[int] = set()
        self._symbol_cooldown: dict[str, float] = {}
        # Stats
        self.signals_seen = 0
        self.positions_opened = 0
        self.positions_closed = 0
        # Skip-reason counters — diagnose why Module A isn't trading
        self.skipped_wrong_type = 0     # classifier said tradeable but type isn't long-spot
        self.skipped_tok_mismatch = 0
        self.dup_skips = 0
        self.skipped_stale = 0          # event older than freshness gate
        self.skipped_low_conf = 0
        self.skipped_no_tokens = 0
        self.skipped_not_on_bybit = 0
        self.skipped_risk_rejected = 0
        self.skipped_size_too_small = 0
        self.buy_failed = 0

    # ---------- lifecycle ----------

    def start(self) -> None:
        if self._threads:
            return
        self.db.set_module_state(self.name, "active")
        t1 = threading.Thread(target=self._signal_loop, daemon=True, name="mod-a-signal")
        t2 = threading.Thread(target=self._exit_loop, daemon=True, name="mod-a-exit")
        t1.start()
        t2.start()
        self._threads = [t1, t2]
        self.log.info(
            f"[MOD-A] started | alloc=${self.cfg.alloc_usd('A'):.0f} "
            f"per_pos_frac={self.s.position_fraction} min_conf={self.s.min_confidence} "
            f"hold_max={self.s.hold_max_seconds/60:.0f}min TP={self.s.take_profit_pct}% "
            f"SL={self.s.stop_loss_pct}%"
        )

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        for t in self._threads:
            t.join(timeout=timeout)
        self._threads = []

    # ---------- signal handling ----------

    def _signal_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self._process_new_signals()
            except Exception as exc:
                self.log.warn(f"[MOD-A] signal loop err: {exc}")
            self._stop.wait(self.s.tick_interval_s)

    def _process_new_signals(self) -> None:
        # Pull events the classifier flagged as tradeable that we haven't acted on yet.
        rows = self._fetch_pending_signals()
        for row in rows:
            if self._stop.is_set():
                return
            event_id = row["id"]
            if event_id in self._considered:
                continue
            self._considered.add(event_id)
            self.signals_seen += 1
            try:
                cls = json.loads(row["classification_json"] or "{}")
            except json.JSONDecodeError:
                continue
            self._evaluate_and_act(event_id, row, cls)

    def _fetch_pending_signals(self) -> list[sqlite3.Row]:
        conn = self.db._conn()
        cur = conn.execute(
            """SELECT * FROM events
               WHERE action_taken = 'shadow_consider'
                 AND classified_at IS NOT NULL
                 AND id NOT IN (SELECT event_id FROM trades WHERE module = ? AND event_id IS NOT NULL)
               ORDER BY classified_at DESC
               LIMIT 20""",
            (self.name,),
        )
        return cur.fetchall()

    def _evaluate_and_act(self, event_id: int, row: sqlite3.Row, cls: dict) -> None:
        event_type = cls.get("event_type") or ""
        if event_type not in A_TRADEABLE_TYPES:
            self.skipped_wrong_type += 1
            return  # classifier flagged tradeable but for a side we don't trade
        # FRESHNESS GATE: don't act on stale events (backlog after restart, slow
        # classification, etc). Without this, a 5-min listing pump that already
        # happened gets re-traded when we come back online.
        classified_at = row["classified_at"] if "classified_at" in row.keys() else None
        if classified_at is not None and self.s.max_event_age_seconds > 0:
            age_s = time.time() - float(classified_at)
            if age_s > self.s.max_event_age_seconds:
                self.skipped_stale += 1
                self.log.info(
                    f"[MOD-A] skip event={event_id} stale ({age_s/60:.0f}min old > "
                    f"{self.s.max_event_age_seconds/60:.0f}min cutoff)"
                )
                return
        confidence = int(cls.get("confidence") or 0)
        if confidence < self.s.min_confidence:
            self.skipped_low_conf += 1
            self.log.info(
                f"[MOD-A] skip event={event_id} type={event_type} conf={confidence} "
                f"< min {self.s.min_confidence}"
            )
            return
        tokens = cls.get("tokens") or []
        if not tokens:
            self.skipped_no_tokens += 1
            self.log.info(f"[MOD-A] skip event={event_id} no tokens parsed")
            return
        # First token wins. If multiple, the first is usually the most relevant.
        # Build candidate Bybit symbol.
        token = str(tokens[0]).upper().strip()
        # Ticker-collision guard — shared with Module D, see
        # catalyst/ticker_guard.py. Trade 182 (2026-08-17): OKX announced ENSO
        # ("OKX to list ENSOUSD, ...") and A bought ENS, Ethereum Name Service,
        # an unrelated project. D had this guard since trade 177; A did not.
        text = f"{(row['title'] if 'title' in row.keys() else '') or ''} " \
               f"{(row['body'] if 'body' in row.keys() else '') or ''}"
        if is_suspect_ticker(token, text):
            self.skipped_tok_mismatch += 1
            self.log.info(f"[MOD-A] skip event={event_id} {token}: ticker not in "
                          f"text but a longer word extends it — suspected "
                          f"wrong-project extraction")
            return
        # Stablecoins don't pump on listing news — they're pegged. Going long
        # RLUSD on its Upbit listing (2026-07-28, trade 139) just parked $10
        # at ~zero expected move. Same reasoning as D's blocklist, long side.
        if token in A_NEVER_LONG:
            self.skipped_wrong_type += 1
            self.log.info(f"[MOD-A] skip event={event_id} {token}: pegged/major "
                          "asset — listings don't move it")
            return
        symbol = f"{token}{self.s.quote_suffix}"
        # Symbol cooldown (2026-08-18, trades 183+184). Module D has had one
        # since day one; A had none, and it showed: KuCoin published the same
        # "Spot to List Tokenized Stocks: CRCLX, TSLAX" announcement twice
        # under different annIds, 4h apart. A bought CRCLX, held the full
        # 240min cross-venue cap, closed -$0.16, and re-entered the SAME token
        # 2 seconds later on the duplicate. Left alone that loops for as long
        # as the venue keeps republishing, paying spread+fees every lap.
        # One entry per token per cooldown window, whatever the source.
        if time.time() < self._symbol_cooldown.get(symbol, 0):
            self.dup_skips += 1
            self.log.info(f"[MOD-A] skip event={event_id} {symbol}: symbol on cooldown "
                          f"(already traded within {self.s.symbol_cooldown_s/3600:.0f}h)")
            return
        # DB-backed twin of the cooldown: the map above is in-memory, so a
        # restart would wipe it and a further republish could stack a second
        # position on a token we already hold. Mirrors Module D's check.
        if any(tr["symbol"] == symbol for tr in self.db.open_trades(module=self.name)):
            self.dup_skips += 1
            self._symbol_cooldown[symbol] = time.time() + self.s.symbol_cooldown_s
            self.log.info(f"[MOD-A] dup-skip event={event_id} {symbol} (already holding)")
            return
        # Venue priority: spot first, perp fallback. Spot has no liquidation risk
        # and tighter spreads; perp is the safety net for tokens listed perp-only
        # (typical for TradFi-class perpetuals or pre-spot launches).
        if self.executor.exchange.has_symbol(symbol):
            chosen_executor = self.executor
            venue = "spot"
        elif self.linear_executor is not None and \
                self.linear_executor.exchange.has_symbol(symbol):
            chosen_executor = self.linear_executor
            venue = "linear-perp"
        else:
            self.skipped_not_on_bybit += 1
            self.log.info(
                f"[MOD-A] skip event={event_id} token={token}: {symbol} not on Bybit spot or linear"
            )
            return

        # Cross-venue conviction: who announced decides how hard we swing.
        source = row["source"] if "source" in row.keys() else ""
        cross_venue = (source not in _SAME_VENUE_SOURCES
                       and source not in _KOREAN_LISTING_SOURCES)
        size_mult = self.s.cross_venue_size_mult if cross_venue else self.s.same_venue_size_mult

        # Size the position. position_fraction * module alloc, then risk-cap it.
        intended_usd = self.cfg.alloc_usd(self.name) * self.s.position_fraction * size_mult
        decision = self.risk.check(TradeIntent(
            module=self.name, symbol=symbol, exchange=chosen_executor.exchange.name,
            side="long", quantity_usd=intended_usd,
            metadata={"event_id": event_id, "event_type": event_type, "conf": confidence,
                       "venue": venue, "cross_venue": cross_venue, "ann_source": source},
        ))
        if not decision.approved:
            self.skipped_risk_rejected += 1
            self.log.info(f"[MOD-A] risk-rejected event={event_id} {symbol}: {decision.reason}")
            return
        final_usd = decision.capped_quantity_usd or intended_usd
        if final_usd < 5.0:
            self.skipped_size_too_small += 1
            self.log.info(f"[MOD-A] skip event={event_id} {symbol}: size ${final_usd:.2f} too small")
            return

        # Execute (using whichever venue we selected)
        result = chosen_executor.market_buy_quote(symbol, final_usd)
        if not result.ok:
            self.buy_failed += 1
            self.log.warn(f"[MOD-A] buy fail event={event_id} {symbol} ({venue}): {result.msg}")
            return
        trade_id = self.db.insert_trade(
            module=self.name,
            mode=self.cfg.effective_mode(),
            symbol=symbol,
            exchange=chosen_executor.exchange.name,
            side="long",
            quantity=result.filled_qty,
            entry_price=result.avg_price,
            event_id=event_id,
            metadata={
                "event_type": event_type,
                "confidence": confidence,
                "token": token,
                "venue": venue,
                "cross_venue": cross_venue,
                "ann_source": source,
                "quote_spent_usd": result.quote_spent,
                # Cross-venue trades get the trailing-exit ruleset (no fixed TP,
                # longer hold); same-venue keeps the tight legacy exits.
                "hold_max_s": (self.s.cross_venue_hold_max_seconds if cross_venue
                               else self.s.hold_max_seconds),
                "tp_pct": None if cross_venue else self.s.take_profit_pct,
                "trail_pct": self.s.cross_venue_trail_pct if cross_venue else None,
                "sl_pct": self.s.stop_loss_pct,
            },
        )
        self.positions_opened += 1
        self._symbol_cooldown[symbol] = time.time() + self.s.symbol_cooldown_s
        self.log.trade(
            f"[MOD-A] OPEN trade_id={trade_id} {symbol} ({venue}) qty={result.filled_qty:.6f} "
            f"@ {result.avg_price:.6f} (${result.quote_spent:.2f}) "
            f"event={event_id} ({event_type}/conf={confidence}) "
            f"{'CROSS-VENUE from ' + source if cross_venue else 'same-venue'} x{size_mult}"
        )

    # ---------- exit handling ----------

    def _exit_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self._check_exits()
            except Exception as exc:
                self.log.warn(f"[MOD-A] exit loop err: {exc}")
            self._stop.wait(self.s.position_check_interval_s)

    def _check_exits(self) -> None:
        open_rows = self.db.open_trades(module=self.name)
        for tr in open_rows:
            if self._stop.is_set():
                return
            try:
                meta = json.loads(tr["metadata_json"] or "{}")
            except json.JSONDecodeError:
                meta = {}
            self._maybe_close_trade(tr, meta)

    def _maybe_close_trade(self, tr: sqlite3.Row, meta: dict) -> None:
        symbol = tr["symbol"]
        entry_price = float(tr["entry_price"])
        qty = float(tr["quantity"])
        opened_at = float(tr["entry_at"])
        held_s = time.time() - opened_at

        tp_pct = meta.get("tp_pct", self.s.take_profit_pct)  # None = no fixed TP (cross-venue)
        trail_pct = meta.get("trail_pct")                    # None = no trail (legacy/same-venue)
        sl_pct = float(meta.get("sl_pct", self.s.stop_loss_pct))
        hold_max = float(meta.get("hold_max_s", self.s.hold_max_seconds))

        # Route exit through the same venue we opened on
        venue = meta.get("venue", "spot")
        if venue == "linear-perp" and self.linear_executor is not None:
            exit_executor = self.linear_executor
        else:
            exit_executor = self.executor

        # Current price = best bid (what we'd get if we sold)
        ticker = exit_executor.exchange.get_ticker(symbol)
        if ticker is None or ticker.bid is None:
            return
        cur = ticker.bid
        gain_pct = 100.0 * (cur - entry_price) / entry_price

        # Peak tracking for the cross-venue trailing exit. Persisted in metadata
        # (same pattern as Module B) so a restart doesn't loosen the ratchet.
        stop_price = entry_price * (1 - sl_pct / 100)
        if trail_pct is not None:
            peak = max(float(meta.get("peak_price") or entry_price), cur)
            if peak > float(meta.get("peak_price") or 0):
                meta["peak_price"] = peak
                self._update_metadata(tr["id"], meta)
            stop_price = max(stop_price, peak * (1 - float(trail_pct) / 100))

        exit_reason: str | None = None
        if tp_pct is not None and gain_pct >= float(tp_pct):
            exit_reason = f"take-profit ({gain_pct:+.2f}% >= +{tp_pct}%)"
        elif cur <= stop_price:
            kind = ("trailing-stop" if trail_pct is not None
                    and stop_price > entry_price * (1 - sl_pct / 100) else "stop-loss")
            exit_reason = f"{kind} ({gain_pct:+.2f}%)"
        elif held_s >= hold_max:
            exit_reason = f"time-stop (held {held_s/60:.1f}min >= {hold_max/60:.0f}min, pnl {gain_pct:+.2f}%)"
        if not exit_reason:
            return

        # force_live=the TRADE's own recorded mode, never the bot's current
        # mode — a shadow position must close in shadow even if the bot has
        # since been armed live, and vice versa (real positions must always
        # be really closed, even if the bot later reverts to shadow).
        is_live = tr["mode"] == "live"
        sell_qty = qty
        # Spot fee-on-buy: Bybit deducts the trading fee from the RECEIVED base
        # asset, so the wallet holds slightly less than the recorded entry qty.
        # Selling the recorded qty then fails "Insufficient balance" forever
        # (retried every tick). Clamp the live spot exit to the actual free
        # balance. Perps (reduceOnly) close the recorded qty fine.
        if is_live and venue == "spot":
            base_coin = symbol[: -len(self.s.quote_suffix)]
            try:
                free = exit_executor.exchange.get_balance(base_coin)
                if free < sell_qty:
                    sell_qty = free
            except Exception as exc:  # balance lookup failed -> fall back to recorded
                self.log.warn(f"[MOD-A] balance lookup {base_coin} failed, using recorded qty: {exc}")
        result = exit_executor.market_sell_base(symbol, sell_qty, force_live=is_live)
        if not result.ok:
            self.log.warn(f"[MOD-A] sell fail trade={tr['id']} {symbol} ({venue}): {result.msg}")
            return
        cost_usd = qty * entry_price
        pnl_usd = result.quote_spent - cost_usd
        self.db.close_trade(trade_id=tr["id"], exit_price=result.avg_price, pnl_usd=pnl_usd)
        self.risk.record_trade_closed(self.name, pnl_usd)
        self.positions_closed += 1
        self.log.trade(
            f"[MOD-A] CLOSE trade_id={tr['id']} {symbol} ({venue}) qty={qty:.6f} "
            f"exit={result.avg_price:.6f} pnl=${pnl_usd:+.2f} ({gain_pct:+.2f}%) — {exit_reason}"
        )

    def _update_metadata(self, trade_id: int, meta: dict) -> None:
        conn = self.db._conn()
        conn.execute("UPDATE trades SET metadata_json = ? WHERE id = ?",
                     (json.dumps(meta, default=str), trade_id))

    # ---------- introspection ----------

    def stats_summary(self) -> str:
        # Detailed breakdown so we can see WHY events aren't trading.
        return (
            f"seen={self.signals_seen} opened={self.positions_opened} "
            f"closed={self.positions_closed} | "
            f"wrong_type={self.skipped_wrong_type} stale={self.skipped_stale} "
            f"low_conf={self.skipped_low_conf} no_tok={self.skipped_no_tokens} "
            f"off_bybit={self.skipped_not_on_bybit} risk_rej={self.skipped_risk_rejected} "
            f"too_small={self.skipped_size_too_small} buy_fail={self.buy_failed} "
            f"dup={self.dup_skips} tok_mismatch={self.skipped_tok_mismatch}"
        )
