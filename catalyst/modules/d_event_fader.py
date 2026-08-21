from __future__ import annotations

import json
import re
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
class DSettings:
    """Module D — the EVENT FADER (2026-07-03). Shorts bad news on Bybit perps.

    Rationale: every other module is long-biased, but the most RELIABLE
    event-price relationships in crypto are negative ones:
      - hack/exploit disclosure -> token bleeds 20-50% over the next hours,
        and the drift CONTINUES (no latency race — the market underreacts to
        bad news for hours because holders take time to capitulate)
      - exchange delisting notice -> forced-seller flow until the delist date
    Both are labeled by the classifier already; nobody was trading them.
    Unlike listing-sniping (seconds matter, crowded), fading bad news tolerates
    minutes of delay — it fits our polling architecture instead of fighting it."""
    # 50% of the module allocation per event — these are rare (few per month),
    # high-conviction, and diversification across simultaneous hacks is not
    # a thing we need to plan for.
    position_fraction: float = 0.50
    min_confidence: int = 70
    quote_suffix: str = "USDT"
    # Freshness: bad-news drift persists for hours, so we accept events up to
    # 45 min old (vs Module A's 30 — we don't race, we ride the capitulation).
    max_event_age_seconds: float = 45 * 60
    # Exits (short side): gain = entry above cover.
    # SPLIT BY SIGNAL CLASS (2026-07-28, from a trough autopsy of all 21
    # closed live trades): 17/20 reached a favorable trough of -1.5%..-3.5%
    # (median -2.3%) — but the -25% TP fired ZERO times and the 15% trail
    # only ratchets meaningfully after a -13% move, so the systematic small
    # drift was ridden back to ~zero at the 24h cap ("gelassen" median
    # 2-4%/trade). The -25%/15% profile was designed for the Korean
    # designation class (-15..-25% dumps) which hasn't fired live yet.
    #   - DRIFT class (hacks, minor delistings): harvest the base hit.
    #   - DESIGNATION class (Upbit/Bithumb delisting notices): let it run.
    take_profit_pct: float = 20.0        # designation: cover into capitulation
    stop_loss_pct: float = 10.0          # squeeze +10% above entry -> wrong, out
    trail_pct: float = 15.0              # designation: wide ratchet off the trough
    drift_take_profit_pct: float = 2.0   # drift: median trough is -2.3% — take it
    drift_trail_pct: float = 5.0         # drift: lock big moves without 13% giveback
    # Korean-exchange delisting notices = the validated hard-dump class.
    designation_sources: tuple = ("upbit_ann", "bithumb_notices")
    hold_max_seconds: float = 24 * 3600  # capitulation window; then the edge is spent
    # One short per token per day. Essential with the news_feeds source: the
    # same hack is reported by 4+ outlets within the hour, each arriving as a
    # separate classified event — without this we'd stack shorts on one story.
    symbol_cooldown_s: float = 24 * 3600
    # ---- Research-driven gates (2026-07-08) ----
    # Funding gate: when a token is being mass-shorted, shorts PAY longs.
    # Below this rate (-0.30%/8h ≈ -0.9%/day) the carry cost eats the drift
    # edge AND deeply negative funding is squeeze fuel. Fail-open when the
    # exchange can't report funding (shadow fakes, transient errors).
    min_funding_rate_8h: float = -0.0030
    # Move-spent gate: if price already collapsed this far below its 24h-ago
    # reference, the capitulation we want to ride has happened — a late short
    # chases into dead-cat-bounce territory. (BONK entered at -8%: fine.
    # Shorting something already -40% is a different, worse trade.)
    max_prior_drop_pct: float = 35.0
    # Pump veto (2026-08-11 autopsy): if price is ABOVE its 24h reference by
    # this much, we'd be shorting into an active pump. On delisting notices
    # that pump is often mechanical: perp delistings force shorts to cover.
    # Trade #163 (HFT) entered +62% above reference and was squeezed out in
    # 6 minutes for the book's single worst loss.
    max_prior_pump_pct: float = 10.0
    # Loop intervals
    tick_interval_s: float = 5.0
    position_check_interval_s: float = 10.0


D_TRADEABLE_TYPES = ("hack_exploit", "delisting")

# Never short these, regardless of what the classifier says. Stablecoins are
# the usual LOOT denomination (mislabeled as the impacted token — e.g. "hacker
# drains $6M in DAI"), and majors/chain coins don't reprice on a single
# protocol's hack. Defense-in-depth behind the classifier prompt rule.
# Routine wallet-maintenance / network-upgrade suspension notices. Korean
# exchange wording: 입출금/입금/출금 (deposit/withdrawal) + 일시 중지 (temporary
# suspension); English equivalents included. These are NON-events for price —
# shorting them was the entire live loss of Module D (7 trades, 2026-07-24).
_MAINTENANCE_RE = re.compile(
    r"(입출금|입금|출금)\s*(일시\s*)?중지"
    r"|(deposit|withdrawal)s?\s*(and\s*withdrawals?\s*)?(temporarily\s*)?"
    r"(suspend|suspension|paused|pause)"
    # Margin/leveraged PAIR removals (2026-07-28, trade 138 AUSDT): the
    # exchange prunes a margin pair; spot trading continues — routine ops,
    # no price signal. Only spot trading-support termination is a real
    # delisting.
    r"|\bmargin\s+(trading\s+)?pairs?\b"
    r"|\bisolated\s+margin\b"
    r"|\bleveraged?\s+(tokens?|pairs?)\b"
    # Spot PAIR prunings (2026-08-12, trade 178 APTUSDT): "Binance to Delist
    # 7 Spot Trading Pairs Including APT/BTC" is routine low-volume pair
    # maintenance — the asset keeps trading everywhere (APT/USDT stayed).
    # Same class as the margin-pair veto above: pair-level wording is never
    # the full asset delisting this module wants to fade.
    r"|\bspot\s+trading\s+pairs?\b"
    r"|\bdelist\s+\d+\s+(spot\s+)?(trading\s+)?pairs?\b",
    re.IGNORECASE,
)

D_NEVER_SHORT = frozenset({
    "USDT", "USDC", "DAI", "FDUSD", "TUSD", "USDE", "PYUSD", "BUSD",
    "BTC", "WBTC", "ETH", "WETH", "STETH", "SOL", "BNB",
    # Large-cap L1/L2s (2026-08-11 trade autopsy): single-venue delisting or
    # hack headlines don't dent deep-liquidity majors — they drift with the
    # market instead of capitulating. All four we shorted (ADA #119, HBAR
    # #129, NEAR #117, INJ #112) ran AGAINST the short for a full 24h and
    # died at the time-cap, 0/4 winners. Mirror image of Module A's
    # never-long-majors rule (0ca96e9). D's winners are small/mid caps.
    "XRP", "ADA", "DOGE", "TRX", "LINK", "AVAX", "DOT", "LTC", "XLM",
    "BCH", "UNI", "ATOM", "TON", "NEAR", "HBAR", "INJ",
})


class EventFader:
    """Module D. Watches classifier-tagged hack_exploit/delisting events and
    opens SHORT positions on Bybit linear perps (shadow: book-walked fills).

    Same two-thread shape as Module A:
      - signal thread: poll DB for fresh bad-news events, open shorts
      - exit thread: TP / squeeze-stop / trough-trail / time-cap"""

    name = "D"

    def __init__(self, cfg: Config, db: DB, log: Logger, risk: RiskManager,
                 linear_executor: Executor, settings: DSettings | None = None) -> None:
        self.cfg = cfg
        self.db = db
        self.log = log
        self.risk = risk
        self.executor = linear_executor
        self.s = settings or DSettings()
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._considered: set[int] = set()
        # Per-symbol cooldown after opening (multi-outlet duplicate stories).
        self._symbol_cooldown: dict[str, float] = {}
        # Stats
        self.signals_seen = 0
        self.positions_opened = 0
        self.positions_closed = 0
        self.skipped_wrong_type = 0
        self.skipped_stale = 0
        self.skipped_low_conf = 0
        self.skipped_no_tokens = 0
        self.skipped_no_perp = 0
        self.skipped_risk_rejected = 0
        self.short_failed = 0
        self.dup_skips = 0
        self.skipped_move_spent = 0
        self.skipped_pump = 0
        self.skipped_funding = 0
        self.skipped_tok_mismatch = 0

    # ---------- lifecycle ----------

    def start(self) -> None:
        if self._threads:
            return
        self.db.set_module_state(self.name, "active")
        t1 = threading.Thread(target=self._signal_loop, daemon=True, name="mod-d-signal")
        t2 = threading.Thread(target=self._exit_loop, daemon=True, name="mod-d-exit")
        t1.start()
        t2.start()
        self._threads = [t1, t2]
        self.log.info(
            f"[MOD-D] started (event fader / shorts) | alloc=${self.cfg.alloc_usd('D'):.0f} "
            f"per_pos_frac={self.s.position_fraction} min_conf={self.s.min_confidence} "
            f"TP=-{self.s.take_profit_pct}% squeeze_stop=+{self.s.stop_loss_pct}% "
            f"trail={self.s.trail_pct}%-off-trough hold_max={self.s.hold_max_seconds/3600:.0f}h"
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
                self.log.warn(f"[MOD-D] signal loop err: {exc}")
            self._stop.wait(self.s.tick_interval_s)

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
            if (cls.get("event_type") or "") not in D_TRADEABLE_TYPES:
                self.skipped_wrong_type += 1
                continue
            self.signals_seen += 1
            self._evaluate_and_act(event_id, row, cls)

    def _evaluate_and_act(self, event_id: int, row: sqlite3.Row, cls: dict) -> None:
        event_type = cls.get("event_type") or ""
        classified_at = row["classified_at"] if "classified_at" in row.keys() else None
        if classified_at is not None and self.s.max_event_age_seconds > 0:
            age_s = time.time() - float(classified_at)
            if age_s > self.s.max_event_age_seconds:
                self.skipped_stale += 1
                return
        confidence = int(cls.get("confidence") or 0)
        if confidence < self.s.min_confidence:
            self.skipped_low_conf += 1
            self.log.info(f"[MOD-D] skip event={event_id} {event_type} conf={confidence} "
                          f"< {self.s.min_confidence}")
            return
        # HARD VETO (2026-07-24): routine deposit/withdrawal-suspension
        # notices (wallet maintenance, network upgrades) misclassified as
        # "delisting" caused ALL 7 losing Bithumb trades — D shorted healthy
        # majors (ADA/NEAR/HBAR/CRO...) on non-events, then squeeze-stopped
        # into the bounce. The classifier prompt now excludes these, but a
        # cheap regex belt on the raw title means one LLM slip can never
        # again turn maintenance news into a real short.
        if event_type == "delisting":
            title = (row["title"] if "title" in row.keys() else "") or ""
            if _MAINTENANCE_RE.search(title):
                self.skipped_wrong_type += 1
                self.log.info(f"[MOD-D] veto event={event_id}: maintenance/"
                              f"suspension notice, not a delisting ({title[:60]!r})")
                return
        tokens = cls.get("tokens") or []
        if not tokens:
            self.skipped_no_tokens += 1
            return
        token = str(tokens[0]).upper().strip()
        # Ticker-collision guard — shared implementation, see
        # catalyst/ticker_guard.py (born here with trade 177 Coreum->CORE,
        # moved out when Module A hit the same class with ENSO->ENS).
        text = f"{(row['title'] if 'title' in row.keys() else '') or ''} " \
               f"{(row['body'] if 'body' in row.keys() else '') or ''}"
        if is_suspect_ticker(token, text):
            self.skipped_tok_mismatch += 1
            self.log.info(f"[MOD-D] skip event={event_id} {token}: ticker not in "
                          f"text but a longer word extends it — suspected "
                          f"wrong-project extraction")
            return
        if token in D_NEVER_SHORT:
            self.skipped_wrong_type += 1
            self.log.info(f"[MOD-D] skip event={event_id} {token}: blocklisted "
                          f"(stablecoin/major — loot asset, not the impacted token)")
            return
        # Perp symbol resolution with thousand-denominated fallbacks: Bybit
        # lists micro-priced memecoins as 1000BONKUSDT / SHIB1000USDT — and
        # drained/rugged memecoins are exactly this module's bread and butter.
        symbol = ""
        for cand in (f"{token}{self.s.quote_suffix}",
                     f"1000{token}{self.s.quote_suffix}",
                     f"{token}1000{self.s.quote_suffix}"):
            if self.executor.exchange.has_symbol(cand):
                symbol = cand
                break
        if not symbol:
            self.skipped_no_perp += 1
            self.log.info(f"[MOD-D] skip event={event_id} {token}: no Bybit perp "
                          f"(tried {token}/1000{token}/{token}1000)")
            return
        # One short per token per story-cycle: the same hack arrives from
        # multiple outlets as distinct events.
        if time.time() < self._symbol_cooldown.get(symbol, 0):
            self.dup_skips += 1
            self.log.info(f"[MOD-D] dup-skip event={event_id} {symbol} (symbol on cooldown)")
            return
        if any(tr["symbol"] == symbol for tr in self.db.open_trades(module=self.name)):
            self.dup_skips += 1
            self._symbol_cooldown[symbol] = time.time() + self.s.symbol_cooldown_s
            self.log.info(f"[MOD-D] dup-skip event={event_id} {symbol} (already short)")
            return
        # Ticker once — feeds the entry gates AND sizing.
        ticker = self.executor.exchange.get_ticker(symbol)
        if ticker is None or not ticker.bid:
            self.short_failed += 1
            return
        # Move-spent gate: the drift we harvest starts at the news, not 40%
        # below it. prev_price_24h==0 means unknown -> gate stands aside.
        if ticker.prev_price_24h > 0:
            drop_pct = (ticker.prev_price_24h - ticker.bid) / ticker.prev_price_24h * 100
            if drop_pct > self.s.max_prior_drop_pct:
                self.skipped_move_spent += 1
                self.log.info(f"[MOD-D] skip event={event_id} {symbol}: move spent "
                              f"(already -{drop_pct:.0f}% vs 24h — bounce risk)")
                return
            if drop_pct < -self.s.max_prior_pump_pct:
                self.skipped_pump += 1
                self.log.info(f"[MOD-D] skip event={event_id} {symbol}: pump veto "
                              f"(+{-drop_pct:.0f}% vs 24h — shorting into a squeeze)")
                return
        # Funding gate: fail-open when funding is unavailable (fakes/errors).
        get_funding = getattr(self.executor.exchange, "get_funding", None)
        funding_rate = None
        if callable(get_funding):
            fi = get_funding(symbol)
            if fi is not None:
                funding_rate = fi.funding_rate
                if funding_rate < self.s.min_funding_rate_8h:
                    self.skipped_funding += 1
                    self.log.info(
                        f"[MOD-D] skip event={event_id} {symbol}: funding "
                        f"{funding_rate*100:.3f}%/8h < {self.s.min_funding_rate_8h*100:.2f}% "
                        f"(shorts paying — carry eats the edge, squeeze fuel)")
                    return
        intended_usd = self.cfg.alloc_usd(self.name) * self.s.position_fraction
        decision = self.risk.check(TradeIntent(
            module=self.name, symbol=symbol, exchange=self.executor.exchange.name,
            side="short", quantity_usd=intended_usd,
            metadata={"event_id": event_id, "event_type": event_type, "conf": confidence},
        ))
        if not decision.approved:
            self.skipped_risk_rejected += 1
            self.log.info(f"[MOD-D] risk-rejected event={event_id} {symbol}: {decision.reason}")
            return
        final_usd = decision.capped_quantity_usd or intended_usd
        if final_usd < 5.0:
            return
        # Short entry = sell base into the bids. Size base qty off the best bid.
        exit_class = ("designation"
                      if event_type == "delisting"
                      and (row["source"] if "source" in row.keys() else "")
                      in self.s.designation_sources
                      else "drift")
        qty = final_usd / ticker.bid
        result = self.executor.market_sell_base(symbol, qty)
        if not result.ok:
            self.short_failed += 1
            self.log.warn(f"[MOD-D] short fail event={event_id} {symbol}: {result.msg}")
            return
        trade_id = self.db.insert_trade(
            module=self.name,
            mode=self.cfg.effective_mode(),
            symbol=symbol,
            exchange=self.executor.exchange.name,
            side="short",
            quantity=result.filled_qty,
            entry_price=result.avg_price,
            event_id=event_id,
            metadata={
                "event_type": event_type,
                "confidence": confidence,
                "token": token,
                "entry_funding_8h": funding_rate,
                "entry_prev_24h": ticker.prev_price_24h or None,
                "entry_proceeds_usd": result.quote_spent,
                # Exit profile chosen by signal class at entry (see DSettings):
                # Korean designation notices get the wide capitulation profile,
                # everything else harvests the measured ~-2.3% median drift.
                "exit_class": exit_class,
                "tp_pct": (self.s.take_profit_pct if exit_class == "designation"
                           else self.s.drift_take_profit_pct),
                "sl_pct": self.s.stop_loss_pct,
                "trail_pct": (self.s.trail_pct if exit_class == "designation"
                              else self.s.drift_trail_pct),
                "hold_max_s": self.s.hold_max_seconds,
            },
        )
        self.positions_opened += 1
        self._symbol_cooldown[symbol] = time.time() + self.s.symbol_cooldown_s
        self.log.trade(
            f"[MOD-D] OPEN-SHORT trade_id={trade_id} {symbol} qty={result.filled_qty:.6f} "
            f"@ {result.avg_price:.6f} (${result.quote_spent:.2f}) "
            f"event={event_id} ({event_type}/conf={confidence})"
        )

    # ---------- exit handling ----------

    def _exit_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self._check_exits()
            except Exception as exc:
                self.log.warn(f"[MOD-D] exit loop err: {exc}")
            self._stop.wait(self.s.position_check_interval_s)

    def _check_exits(self) -> None:
        for tr in self.db.open_trades(module=self.name):
            if self._stop.is_set():
                return
            try:
                meta = json.loads(tr["metadata_json"] or "{}")
            except json.JSONDecodeError:
                meta = {}
            self._maybe_cover(tr, meta)

    def _maybe_cover(self, tr: sqlite3.Row, meta: dict) -> None:
        symbol = tr["symbol"]
        entry = float(tr["entry_price"])
        qty = float(tr["quantity"])
        held_s = time.time() - float(tr["entry_at"])
        # Cover price = best ask (what we'd pay to buy back).
        ticker = self.executor.exchange.get_ticker(symbol)
        if ticker is None or not ticker.ask:
            return
        cur = ticker.ask
        gain_pct = 100.0 * (entry - cur) / entry   # short: profit when price falls

        tp_pct = float(meta.get("tp_pct", self.s.take_profit_pct))
        sl_pct = float(meta.get("sl_pct", self.s.stop_loss_pct))
        trail_pct = float(meta.get("trail_pct", self.s.trail_pct))
        hold_max = float(meta.get("hold_max_s", self.s.hold_max_seconds))

        # Trough ratchet (mirror of the long-side peak): persisted so restarts
        # don't loosen an already-tight stop.
        trough = min(float(meta.get("trough_price") or entry), cur)
        if trough < float(meta.get("trough_price") or entry):
            meta["trough_price"] = trough
            self._update_metadata(tr["id"], meta)
        squeeze_stop = entry * (1 + sl_pct / 100)
        trail_stop = trough * (1 + trail_pct / 100)
        stop_price = min(squeeze_stop, trail_stop)

        exit_reason: str | None = None
        if gain_pct >= tp_pct:
            exit_reason = f"take-profit ({gain_pct:+.1f}%)"
        elif cur >= stop_price:
            kind = "trough-trail" if trail_stop < squeeze_stop else "squeeze-stop"
            exit_reason = f"{kind} ({gain_pct:+.1f}%, trough was {trough/entry:.2f}x)"
        elif held_s >= hold_max:
            exit_reason = f"time-cap (held {held_s/3600:.1f}h, {gain_pct:+.1f}%)"
        if not exit_reason:
            return
        # force_live=the TRADE's own recorded mode, never the bot's current
        # mode — see Executor.market_buy_base docstring. A shadow short must
        # cover in shadow even after the bot is later armed live.
        result = self.executor.market_buy_base(symbol, qty, force_live=(tr["mode"] == "live"))
        if not result.ok:
            self.log.warn(f"[MOD-D] cover fail trade={tr['id']} {symbol}: {result.msg}")
            return
        # Short PnL = entry proceeds - cover cost.
        pnl = qty * entry - result.quote_spent
        self.db.close_trade(tr["id"], exit_price=result.avg_price, pnl_usd=pnl)
        self.risk.record_trade_closed(self.name, pnl)
        self.positions_closed += 1
        self.log.trade(
            f"[MOD-D] COVER trade_id={tr['id']} {symbol} qty={qty:.6f} "
            f"@ {result.avg_price:.6f} pnl=${pnl:+.2f} ({gain_pct:+.1f}%) — {exit_reason}"
        )

    def _update_metadata(self, trade_id: int, meta: dict) -> None:
        conn = self.db._conn()
        conn.execute("UPDATE trades SET metadata_json = ? WHERE id = ?",
                     (json.dumps(meta, default=str), trade_id))

    # ---------- introspection ----------

    def stats_summary(self) -> str:
        return (
            f"seen={self.signals_seen} opened={self.positions_opened} "
            f"closed={self.positions_closed} | wrong_type={self.skipped_wrong_type} "
            f"stale={self.skipped_stale} low_conf={self.skipped_low_conf} "
            f"no_tok={self.skipped_no_tokens} no_perp={self.skipped_no_perp} "
            f"risk_rej={self.skipped_risk_rejected} short_fail={self.short_failed} "
            f"dup={self.dup_skips} move_spent={self.skipped_move_spent} "
            f"pump_veto={self.skipped_pump} funding_skip={self.skipped_funding} "
            f"tok_mismatch={self.skipped_tok_mismatch}"
        )
