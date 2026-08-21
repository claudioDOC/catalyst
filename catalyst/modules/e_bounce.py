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
from .d_event_fader import D_NEVER_SHORT, D_TRADEABLE_TYPES, _MAINTENANCE_RE


@dataclass
class ESettings:
    """Module E — the BOUNCE BUYER. The long-side mirror of Module D.

    D shorts bad news and covers at a time cap. E tests the other half of the
    same story: capitulation overshoots, and there is money buying the reversal.

    Every number here comes from research/bounce_backtest.py over the 358
    deduplicated delisting/hack events Catalyst had recorded by 2026-08-20 —
    not from intuition. Twelve real-time-computable entry rules were tested;
    this is the one that survived, and it was the only one that also beat a
    no-event control group (+1.10pp lift, control n=326 at +0.19%).

    Measured on the deployable subset (entries where D is already flat, n=29):
        mean +1.38%   median +1.20%   win 62.1%   net of 0.15% round-trip cost

    IMPORTANT: that mean is 1.4 standard errors from zero. It is a promising
    signal, NOT a proven edge — hence shadow-only until the book reaches
    roughly n=85. See Config.e_live."""

    # Entry: buy once price trades this far BELOW the price at event time.
    # Deeper triggers were tested and are worse (-15%: mean -1.10%, n=16;
    # -25%: -0.89%, n=7) — by then the move is a genuine repricing, not an
    # overshoot. Waiting for a rebound confirmation off the low also tested
    # worse (+0.63% at +2%, negative at +4%): the bounce is quick and
    # confirmation buys it back too late.
    entry_drop_pct: float = 8.0
    # How long after the event we keep watching for that trigger. Median lag
    # to entry was 38.8h, so a short window would throw away most of the
    # sample; 72h covers the observed distribution with room to spare.
    watch_window_s: float = 72 * 3600
    # Exits, as backtested. Do not tune these without re-running the study —
    # the expectancy above is the joint result of trigger AND exits.
    take_profit_pct: float = 10.0
    stop_loss_pct: float = 8.0
    hold_max_seconds: float = 24 * 3600
    # Sizing: same event class as D, so the same conviction fraction.
    position_fraction: float = 0.50
    min_confidence: int = 70
    quote_suffix: str = "USDT"
    # One entry per token per window, mirroring D.
    symbol_cooldown_s: float = 24 * 3600
    # Loop intervals. The watch loop re-prices candidates, so it ticks faster
    # than the exit loop needs to.
    watch_interval_s: float = 30.0
    position_check_interval_s: float = 30.0


class BounceBuyer:
    """Module E. Watches the same bad-news events as Module D, but waits for the
    dump to overshoot and buys the reversal.

    Three-stage life of a candidate:
      1. a fresh delisting/hack event arrives -> record the reference price,
         put the symbol on the watchlist
      2. price trades entry_drop_pct below that reference -> open a LONG
      3. exit on TP / SL / time cap

    Runs two daemon threads (watch, exit). The watchlist is persisted in the kv
    table so a restart does not silently drop pending candidates."""

    name = "E"
    _KV_KEY = "module_e_watchlist"

    def __init__(self, cfg: Config, db: DB, log: Logger, risk: RiskManager,
                 linear_executor: Executor, settings: ESettings | None = None) -> None:
        self.cfg = cfg
        self.db = db
        self.log = log
        self.risk = risk
        self.executor = linear_executor
        self.s = settings or ESettings()
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._considered: set[int] = set()
        self._symbol_cooldown: dict[str, float] = {}
        # symbol -> {"ref_price", "expires_at", "event_id", "event_type", "token"}
        self._watch: dict[str, dict] = {}
        # Stats
        self.signals_seen = 0
        self.positions_opened = 0
        self.positions_closed = 0
        self.watchlisted = 0
        self.watch_expired = 0
        self.skipped_wrong_type = 0
        self.skipped_stale = 0
        self.skipped_low_conf = 0
        self.skipped_no_tokens = 0
        self.skipped_no_perp = 0
        self.skipped_tok_mismatch = 0
        self.skipped_risk_rejected = 0
        self.skipped_d_open = 0
        self.dup_skips = 0
        self.buy_failed = 0

    # ---------- lifecycle ----------

    def start(self) -> None:
        if self._threads:
            return
        self.db.set_module_state(self.name, "active")
        self._restore_watchlist()
        t1 = threading.Thread(target=self._watch_loop, daemon=True, name="mod-e-watch")
        t2 = threading.Thread(target=self._exit_loop, daemon=True, name="mod-e-exit")
        t1.start()
        t2.start()
        self._threads = [t1, t2]
        mode = "LIVE" if self._live() else "shadow"
        self.log.info(
            f"[MOD-E] started (bounce buyer / longs, {mode}) | "
            f"alloc=${self.cfg.alloc_usd('E'):.0f} entry=-{self.s.entry_drop_pct}%-off-event "
            f"TP=+{self.s.take_profit_pct}% SL=-{self.s.stop_loss_pct}% "
            f"hold_max={self.s.hold_max_seconds/3600:.0f}h watch={self.s.watch_window_s/3600:.0f}h"
        )

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        self._persist_watchlist()
        for t in self._threads:
            t.join(timeout=timeout)

    def _live(self) -> bool:
        """Module E trades real money only when the bot is live-armed AND the
        module's own gate is set. The second key exists because E shipped on a
        promising-but-unproven backtest — see ESettings."""
        return bool(self.cfg.live_active and self.cfg.e_live)

    # ---------- watchlist persistence ----------

    def _persist_watchlist(self) -> None:
        try:
            self.db.kv_set(self._KV_KEY, json.dumps(self._watch))
        except Exception as exc:
            self.log.warn(f"[MOD-E] watchlist persist failed: {exc}")

    def _restore_watchlist(self) -> None:
        try:
            raw = self.db.kv_get(self._KV_KEY)
        except Exception:
            raw = None
        if not raw:
            return
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return
        now = time.time()
        self._watch = {k: v for k, v in data.items()
                       if isinstance(v, dict) and float(v.get("expires_at", 0)) > now}
        if self._watch:
            self.log.info(f"[MOD-E] watchlist restored: {len(self._watch)} candidates")

    # ---------- signal side ----------

    def _watch_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self._process_new_signals()
                self._check_triggers()
            except Exception as exc:
                self.log.warn(f"[MOD-E] watch loop err: {exc}")
            self._stop.wait(self.s.watch_interval_s)

    def _process_new_signals(self) -> None:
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
        for row in cur.fetchall():
            if self._stop.is_set():
                return
            event_id = row["id"]
            if event_id in self._considered:
                continue
            self._considered.add(event_id)
            try:
                cls = json.loads(row["classification_json"] or "{}")
            except json.JSONDecodeError:
                continue
            self.signals_seen += 1
            self._evaluate(event_id, row, cls)

    def _evaluate(self, event_id: int, row: sqlite3.Row, cls: dict) -> None:
        event_type = cls.get("event_type") or ""
        if event_type not in D_TRADEABLE_TYPES:
            self.skipped_wrong_type += 1
            return
        # Same maintenance/pair-pruning veto as D: those are non-events for
        # price, so there is no overshoot to buy back either.
        title = (row["title"] if "title" in row.keys() else "") or ""
        if event_type == "delisting" and _MAINTENANCE_RE.search(title):
            self.skipped_wrong_type += 1
            return
        classified_at = row["classified_at"] if "classified_at" in row.keys() else None
        if classified_at is not None:
            # E's entry can legitimately fire up to 3 days after the news, but
            # the REFERENCE price must be the price around the event. An event
            # we only see hours late has no usable reference.
            if time.time() - float(classified_at) > 45 * 60:
                self.skipped_stale += 1
                return
        if int(cls.get("confidence") or 0) < self.s.min_confidence:
            self.skipped_low_conf += 1
            return
        tokens = cls.get("tokens") or []
        if not tokens:
            self.skipped_no_tokens += 1
            return
        token = str(tokens[0]).upper().strip()
        text = f"{title} {(row['body'] if 'body' in row.keys() else '') or ''}"
        if is_suspect_ticker(token, text):
            self.skipped_tok_mismatch += 1
            self.log.info(f"[MOD-E] skip event={event_id} {token}: suspected "
                          f"wrong-project extraction")
            return
        if token in D_NEVER_SHORT:
            # Same list, same reason inverted: majors and stablecoins don't
            # capitulate on single-venue news, so they don't overshoot either.
            self.skipped_wrong_type += 1
            return
        symbol = ""
        for cand in (f"{token}{self.s.quote_suffix}",
                     f"1000{token}{self.s.quote_suffix}",
                     f"{token}1000{self.s.quote_suffix}"):
            if self.executor.exchange.has_linear_symbol(cand):
                symbol = cand
                break
        if not symbol:
            self.skipped_no_perp += 1
            return
        if symbol in self._watch:
            self.dup_skips += 1
            return
        ticker = self.executor.exchange.get_ticker(symbol)
        if ticker is None or not ticker.last_price:
            return
        self._watch[symbol] = {
            "ref_price": float(ticker.last_price),
            "expires_at": time.time() + self.s.watch_window_s,
            "event_id": event_id,
            "event_type": event_type,
            "token": token,
            "confidence": int(cls.get("confidence") or 0),
        }
        self.watchlisted += 1
        self._persist_watchlist()
        self.log.info(
            f"[MOD-E] watching {symbol} ref={ticker.last_price:.6f} "
            f"(event={event_id} {event_type}) — buy at -{self.s.entry_drop_pct}% "
            f"within {self.s.watch_window_s/3600:.0f}h"
        )

    def _check_triggers(self) -> None:
        now = time.time()
        for symbol, c in list(self._watch.items()):
            if self._stop.is_set():
                return
            if now > float(c.get("expires_at", 0)):
                del self._watch[symbol]
                self.watch_expired += 1
                self._persist_watchlist()
                self.log.info(f"[MOD-E] watch expired {symbol} (no -{self.s.entry_drop_pct}% "
                              f"within {self.s.watch_window_s/3600:.0f}h)")
                continue
            ticker = self.executor.exchange.get_ticker(symbol)
            if ticker is None or not ticker.ask:
                continue
            trigger = float(c["ref_price"]) * (1 - self.s.entry_drop_pct / 100)
            if ticker.ask > trigger:
                continue
            del self._watch[symbol]
            self._persist_watchlist()
            self._open_long(symbol, c, ticker)

    def _open_long(self, symbol: str, c: dict, ticker) -> None:
        if time.time() < self._symbol_cooldown.get(symbol, 0):
            self.dup_skips += 1
            return
        if any(tr["symbol"] == symbol for tr in self.db.open_trades(module=self.name)):
            self.dup_skips += 1
            return
        # Never hold both sides of the same symbol. Module D shorts these very
        # events; a long while D is short nets to nothing on a one-way perp
        # account and would silently reduce D's position instead of opening a
        # new one. Measured cost of skipping these: none — the deployable
        # subset (D already flat, n=29) returned +1.38% mean vs +1.12% for the
        # overlapping ones, and D is flat by entry time in 67% of cases
        # (median lag to trigger 38.8h vs D's 24h cap).
        if any(tr["symbol"] == symbol for tr in self.db.open_trades(module="D")):
            self.skipped_d_open += 1
            self.log.info(f"[MOD-E] skip {symbol}: Module D still short it")
            return
        intended_usd = self.cfg.alloc_usd(self.name) * self.s.position_fraction
        decision = self.risk.check(TradeIntent(
            module=self.name, symbol=symbol, exchange=self.executor.exchange.name,
            side="long", quantity_usd=intended_usd,
            metadata={"event_id": c.get("event_id"), "event_type": c.get("event_type"),
                      "conf": c.get("confidence")},
        ))
        if not decision.approved:
            self.skipped_risk_rejected += 1
            self.log.info(f"[MOD-E] risk-rejected {symbol}: {decision.reason}")
            return
        final_usd = decision.capped_quantity_usd or intended_usd
        if final_usd < 5.0:
            return
        qty = final_usd / ticker.ask
        result = self.executor.market_buy_base(symbol, qty, force_live=self._live())
        if not result.ok:
            self.buy_failed += 1
            self.log.warn(f"[MOD-E] buy fail {symbol}: {result.msg}")
            return
        drop = (float(c["ref_price"]) - result.avg_price) / float(c["ref_price"]) * 100
        trade_id = self.db.insert_trade(
            module=self.name,
            mode="live" if self._live() else "shadow",
            symbol=symbol,
            exchange=self.executor.exchange.name,
            side="long",
            quantity=result.filled_qty,
            entry_price=result.avg_price,
            event_id=c.get("event_id"),
            metadata={
                "event_type": c.get("event_type"),
                "confidence": c.get("confidence"),
                "token": c.get("token"),
                "ref_price": c["ref_price"],
                "entry_drop_pct": drop,
                "tp_pct": self.s.take_profit_pct,
                "sl_pct": self.s.stop_loss_pct,
                "hold_max_s": self.s.hold_max_seconds,
            },
        )
        self.positions_opened += 1
        self._symbol_cooldown[symbol] = time.time() + self.s.symbol_cooldown_s
        self.log.trade(
            f"[MOD-E] OPEN-LONG trade_id={trade_id} {symbol} qty={result.filled_qty:.6f} "
            f"@ {result.avg_price:.6f} (${result.quote_spent:.2f}) "
            f"{drop:.1f}% below event ref, event={c.get('event_id')}"
        )

    # ---------- exit side ----------

    def _exit_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self._check_exits()
            except Exception as exc:
                self.log.warn(f"[MOD-E] exit loop err: {exc}")
            self._stop.wait(self.s.position_check_interval_s)

    def _check_exits(self) -> None:
        for tr in self.db.open_trades(module=self.name):
            if self._stop.is_set():
                return
            try:
                meta = json.loads(tr["metadata_json"] or "{}")
            except json.JSONDecodeError:
                meta = {}
            self._maybe_close(tr, meta)

    def _maybe_close(self, tr: sqlite3.Row, meta: dict) -> None:
        symbol = tr["symbol"]
        ticker = self.executor.exchange.get_ticker(symbol)
        if ticker is None or not ticker.bid:
            return
        entry = float(tr["entry_price"])
        if entry <= 0:
            return
        cur = float(ticker.bid)
        gain_pct = (cur - entry) / entry * 100      # long
        held_s = time.time() - float(tr["entry_at"])
        tp = float(meta.get("tp_pct") or self.s.take_profit_pct)
        sl = float(meta.get("sl_pct") or self.s.stop_loss_pct)
        hold_max = float(meta.get("hold_max_s") or self.s.hold_max_seconds)

        reason = None
        if gain_pct <= -sl:
            reason = f"stop-loss ({gain_pct:+.1f}%)"
        elif gain_pct >= tp:
            reason = f"take-profit ({gain_pct:+.1f}%)"
        elif held_s >= hold_max:
            reason = f"time-cap (held {held_s/3600:.1f}h, {gain_pct:+.1f}%)"
        if not reason:
            return
        qty = float(tr["quantity"])
        # force_live = the TRADE's own recorded mode, never the bot's current
        # one: a shadow long must exit in shadow even after E is later armed.
        result = self.executor.market_sell_base(symbol, qty, force_live=(tr["mode"] == "live"))
        if not result.ok:
            self.log.warn(f"[MOD-E] exit fail trade={tr['id']} {symbol}: {result.msg}")
            return
        pnl = (result.avg_price - entry) * qty
        self.db.close_trade(tr["id"], exit_price=result.avg_price, pnl_usd=pnl)
        self.risk.record_trade_closed(self.name, pnl)
        self.positions_closed += 1
        self.log.trade(
            f"[MOD-E] CLOSE trade_id={tr['id']} {symbol} qty={qty:.6f} "
            f"@ {result.avg_price:.6f} pnl=${pnl:+.2f} ({gain_pct:+.1f}%) — {reason}"
        )

    # ---------- introspection ----------

    def stats_summary(self) -> str:
        return (
            f"seen={self.signals_seen} opened={self.positions_opened} "
            f"closed={self.positions_closed} | watching={len(self._watch)} "
            f"watchlisted={self.watchlisted} watch_expired={self.watch_expired} | "
            f"wrong_type={self.skipped_wrong_type} stale={self.skipped_stale} "
            f"low_conf={self.skipped_low_conf} no_tok={self.skipped_no_tokens} "
            f"no_perp={self.skipped_no_perp} tok_mismatch={self.skipped_tok_mismatch} "
            f"d_open={self.skipped_d_open} risk_rej={self.skipped_risk_rejected} "
            f"dup={self.dup_skips} buy_fail={self.buy_failed}"
        )
