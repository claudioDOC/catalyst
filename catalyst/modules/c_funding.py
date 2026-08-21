from __future__ import annotations

import json
import sqlite3
import threading
import time
from dataclasses import dataclass

from ..config import Config
from ..db import DB
from ..exchanges.bybit import BybitExchange, FundingInfo
from ..log import Logger
from ..risk import RiskManager, TradeIntent


@dataclass
class CSettings:
    """Funding carry rules. Positive funding = shorts get paid. We open
    spot-long + perp-short on tokens where the 8h funding rate (annualized)
    is high enough to cover spreads + fees + risk premium."""
    # Per-pair USD size (combined spot+perp notional approx 2x this)
    position_fraction: float = 0.20         # 20% of module alloc per pair (so ~5 pairs max)
    # Entry: only enter if annualized funding > this. Raised from 50 -> 100 after
    # 23h of shadow data showed pairs at +50-100% APR flicker below the exit
    # threshold within an hour, churning open/close without ever collecting a
    # funding payment.
    min_entry_apr_pct: float = 100.0
    # Exit: when funding falls below this, close the pair
    min_hold_apr_pct: float = 15.0
    # Minimum hold: force the pair to stay open long enough to receive AT LEAST
    # one funding payment (8h cycle on Bybit). Without this, APR fluctuations
    # cause same-day open/close with zero funding collected.
    min_hold_seconds: float = 8.5 * 3600    # 8.5h covers one funding event
    # Max hold time (defensive: avoid leaving positions to rot)
    hold_max_seconds: float = 60 * 60 * 24 * 7      # 7 days
    # Liquidity safety: skip pairs with thin perp open interest
    min_open_interest_usd: float = 500_000.0
    # Loop intervals
    scan_interval_s: float = 5 * 60                  # rescan funding every 5 min
    position_check_interval_s: float = 5 * 60        # check exits every 5 min
    # Max concurrent pairs
    max_open_pairs: int = 5


class FundingCarry:
    """Module C. Delta-neutral funding-rate harvesting on Bybit.

    Loop:
      1. Every scan_interval, list_linear_funding(min_abs_apr_pct=min_entry_apr)
      2. Filter to positive funding > threshold (longs paying shorts)
      3. For each, if not already in a pair: open spot-long + perp-short
      4. Background exit thread:
         - Apply hypothetical 8h funding accrual
         - If current rate fell below min_hold_apr: unwind
         - If held > hold_max: unwind

    Shadow execution: legs are simulated at mark price; funding accruals are
    computed from the live funding rate. Real implementation goes through the
    spot + linear executors when CAT_MODE=live."""

    name = "C"

    def __init__(self, cfg: Config, db: DB, log: Logger, risk: RiskManager,
                 spot_ex: BybitExchange, linear_ex: BybitExchange,
                 settings: CSettings | None = None) -> None:
        self.cfg = cfg
        self.db = db
        self.log = log
        self.risk = risk
        self.spot = spot_ex
        self.linear = linear_ex
        self.s = settings or CSettings()
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self.pairs_opened = 0
        self.pairs_closed = 0
        self.funding_payments_seen = 0

    # ---------- lifecycle ----------

    def start(self) -> None:
        if self._threads:
            return
        self.db.set_module_state(self.name, "active")
        t1 = threading.Thread(target=self._scan_loop, daemon=True, name="mod-c-scan")
        t2 = threading.Thread(target=self._manage_loop, daemon=True, name="mod-c-manage")
        t1.start()
        t2.start()
        self._threads = [t1, t2]
        self.log.info(
            f"[MOD-C] started | alloc=${self.cfg.alloc_usd('C'):.0f} "
            f"per_pair=${self.cfg.alloc_usd('C')*self.s.position_fraction:.0f} "
            f"entry_apr=+{self.s.min_entry_apr_pct}% hold_apr=+{self.s.min_hold_apr_pct}% "
            f"max_pairs={self.s.max_open_pairs}"
        )

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        for t in self._threads:
            t.join(timeout=timeout)
        self._threads = []

    # ---------- scanning ----------

    def _scan_loop(self) -> None:
        # Do an initial scan immediately on start
        while not self._stop.is_set():
            try:
                self._scan_once()
            except Exception as exc:
                self.log.warn(f"[MOD-C] scan err: {exc}")
            self._stop.wait(self.s.scan_interval_s)

    def _scan_once(self) -> None:
        # How many pairs currently open?
        open_pairs = self._list_open_pair_ids()
        if len(open_pairs) >= self.s.max_open_pairs:
            return
        candidates = self.linear.list_linear_funding(min_abs_apr_pct=self.s.min_entry_apr_pct)
        # Want positive funding (we short perp, collect from longs)
        positive = [c for c in candidates if c.funding_rate > 0
                    and c.open_interest_usd >= self.s.min_open_interest_usd
                    and c.symbol not in open_pairs]
        # Dedup by symbol — defensive in case the venue lists a symbol twice in
        # one batch (rare but observed).
        seen_syms: set[str] = set()
        deduped = []
        for c in positive:
            if c.symbol in seen_syms:
                continue
            seen_syms.add(c.symbol)
            deduped.append(c)
        positive = deduped
        positive.sort(key=lambda f: -f.annualized_pct)
        for c in positive:
            if self._stop.is_set():
                return
            if len(self._list_open_pair_ids()) >= self.s.max_open_pairs:
                return
            # Spot leg must exist
            if not self.spot.has_symbol(c.symbol):
                continue
            self._open_pair(c)

    def _list_open_pair_ids(self) -> set[str]:
        ids: set[str] = set()
        for tr in self.db.open_trades(module=self.name):
            try:
                meta = json.loads(tr["metadata_json"] or "{}")
            except json.JSONDecodeError:
                continue
            pid = meta.get("pair_symbol")
            if pid:
                ids.add(pid)
        return ids

    # ---------- opening a pair ----------

    def _open_pair(self, fi: FundingInfo) -> None:
        per_pair_usd = self.cfg.alloc_usd(self.name) * self.s.position_fraction
        intent = TradeIntent(
            module=self.name, symbol=f"{fi.symbol}-CARRY", exchange="bybit-pair",
            side="neutral", quantity_usd=per_pair_usd * 2,  # spot+perp ≈ 2x notional, capital is shared
            metadata={"funding_apr": fi.annualized_pct, "perp_rate": fi.funding_rate},
        )
        decision = self.risk.check(intent)
        if not decision.approved:
            self.log.info(f"[MOD-C] risk-rejected {fi.symbol}: {decision.reason}")
            return
        per_leg_usd = per_pair_usd
        if decision.capped_quantity_usd is not None:
            per_leg_usd = decision.capped_quantity_usd / 2
        if per_leg_usd < 10.0:
            return

        # Shadow execution: get current spot ticker (mid) and perp mark price.
        # Real fills walk the books; we approximate with mid + a small slippage haircut.
        spot_t = self.spot.get_ticker(fi.symbol)
        if spot_t is None or spot_t.ask is None:
            return
        spot_entry = spot_t.ask        # we'd pay the ask
        perp_entry = fi.mark_price     # we'd hit the bid on perp side roughly mark
        spot_qty = per_leg_usd / spot_entry
        perp_qty = per_leg_usd / perp_entry

        pair_id = f"{fi.symbol}-{int(time.time())}"
        # Open spot long leg
        spot_trade_id = self.db.insert_trade(
            module=self.name, mode=self.cfg.effective_mode(), symbol=fi.symbol,
            exchange="bybit-spot", side="long", quantity=spot_qty, entry_price=spot_entry,
            event_id=None,
            metadata={
                "leg": "spot", "pair_id": pair_id, "pair_symbol": fi.symbol,
                "quote_spent_usd": per_leg_usd, "opened_funding_apr": fi.annualized_pct,
            },
        )
        # Open perp short leg
        perp_trade_id = self.db.insert_trade(
            module=self.name, mode=self.cfg.effective_mode(), symbol=fi.symbol,
            exchange="bybit-linear", side="short", quantity=perp_qty, entry_price=perp_entry,
            event_id=None,
            metadata={
                "leg": "perp", "pair_id": pair_id, "pair_symbol": fi.symbol,
                "quote_spent_usd": per_leg_usd, "opened_funding_apr": fi.annualized_pct,
                "funding_accrued_usd": 0.0, "last_funding_check_ts": time.time(),
            },
        )
        self.pairs_opened += 1
        self.log.trade(
            f"[MOD-C] OPEN-PAIR {pair_id} apr={fi.annualized_pct:+.1f}% | "
            f"spot_long {fi.symbol} ${per_leg_usd:.2f} @ {spot_entry:.6f} (trade={spot_trade_id}) | "
            f"perp_short {fi.symbol} ${per_leg_usd:.2f} @ {perp_entry:.6f} (trade={perp_trade_id})"
        )

    # ---------- managing open pairs ----------

    def _manage_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self._manage_once()
            except Exception as exc:
                self.log.warn(f"[MOD-C] manage err: {exc}")
            self._stop.wait(self.s.position_check_interval_s)

    def _manage_once(self) -> None:
        # Group open legs by pair_id
        legs_by_pair: dict[str, dict[str, sqlite3.Row]] = {}
        for tr in self.db.open_trades(module=self.name):
            try:
                meta = json.loads(tr["metadata_json"] or "{}")
            except json.JSONDecodeError:
                continue
            pid = meta.get("pair_id")
            leg = meta.get("leg")
            if not pid or leg not in ("spot", "perp"):
                continue
            legs_by_pair.setdefault(pid, {})[leg] = tr
        for pid, legs in legs_by_pair.items():
            if "spot" not in legs or "perp" not in legs:
                continue
            self._manage_pair(pid, legs["spot"], legs["perp"])

    def _manage_pair(self, pair_id: str, spot_tr: sqlite3.Row, perp_tr: sqlite3.Row) -> None:
        symbol = spot_tr["symbol"]
        try:
            spot_meta = json.loads(spot_tr["metadata_json"] or "{}")
            perp_meta = json.loads(perp_tr["metadata_json"] or "{}")
        except json.JSONDecodeError:
            return
        # Current funding info
        fi = self.linear.get_funding(symbol)
        if fi is None:
            return
        opened_at = float(spot_tr["entry_at"])
        held_s = time.time() - opened_at

        # Accrue funding (each 8h cycle that has passed since last check)
        # Bybit funding event happens at 0/8/16 UTC each day. Approximate by counting
        # how many funding events have elapsed since last_funding_check_ts.
        last_check = float(perp_meta.get("last_funding_check_ts", opened_at))
        elapsed = time.time() - last_check
        funding_events_passed = int(elapsed // (8 * 3600))
        notional = float(perp_meta.get("quote_spent_usd", 0))
        if funding_events_passed > 0 and notional > 0:
            # Use current rate as estimate of recent rate (not perfectly accurate
            # but reasonable for shadow accounting).
            payment = notional * fi.funding_rate * funding_events_passed
            perp_meta["funding_accrued_usd"] = (
                float(perp_meta.get("funding_accrued_usd", 0.0)) + payment
            )
            perp_meta["last_funding_check_ts"] = time.time()
            self.funding_payments_seen += funding_events_passed
            self._update_metadata(perp_tr["id"], perp_meta)
            self.log.info(
                f"[MOD-C] funding-accrue {pair_id} events={funding_events_passed} "
                f"payment=${payment:+.4f} total_accrued=${perp_meta['funding_accrued_usd']:+.4f}"
            )

        # Exit checks. APR-decay exit is GATED by min_hold_seconds — without that
        # gate the bot churns pairs every hour without ever collecting funding.
        exit_reason: str | None = None
        if held_s < self.s.min_hold_seconds:
            # Inside the minimum-hold window: only the hard time-stop matters
            # (and that won't fire here since min_hold << hold_max).
            return
        if fi.annualized_pct < self.s.min_hold_apr_pct:
            exit_reason = f"apr decayed to {fi.annualized_pct:+.1f}% < {self.s.min_hold_apr_pct}% (held {held_s/3600:.1f}h)"
        elif held_s >= self.s.hold_max_seconds:
            exit_reason = f"time-stop ({held_s/86400:.1f}d)"
        if not exit_reason:
            return
        self._close_pair(pair_id, spot_tr, perp_tr, spot_meta, perp_meta, fi, exit_reason)

    def _close_pair(self, pair_id: str, spot_tr: sqlite3.Row, perp_tr: sqlite3.Row,
                    spot_meta: dict, perp_meta: dict, fi: FundingInfo,
                    reason: str) -> None:
        symbol = spot_tr["symbol"]
        spot_entry = float(spot_tr["entry_price"])
        perp_entry = float(perp_tr["entry_price"])
        spot_qty = float(spot_tr["quantity"])
        perp_qty = float(perp_tr["quantity"])
        # Shadow exit: spot sells at bid, perp buys back at ask. Use ticker mid as proxy.
        spot_t = self.spot.get_ticker(symbol)
        spot_exit = (spot_t.bid if spot_t and spot_t.bid else fi.mark_price)
        perp_exit = fi.mark_price
        # PnL legs
        spot_pnl = spot_qty * (spot_exit - spot_entry)
        perp_pnl = perp_qty * (perp_entry - perp_exit)  # short: profit when price falls
        funding_pnl = float(perp_meta.get("funding_accrued_usd", 0.0))
        total_pnl = spot_pnl + perp_pnl + funding_pnl
        # Close both legs in DB
        self.db.close_trade(spot_tr["id"], exit_price=spot_exit, pnl_usd=spot_pnl)
        self.db.close_trade(perp_tr["id"], exit_price=perp_exit,
                             pnl_usd=perp_pnl + funding_pnl)  # carry funding into perp leg
        # Daily PnL records the total
        self.risk.record_trade_closed(self.name, total_pnl)
        self.pairs_closed += 1
        self.log.trade(
            f"[MOD-C] CLOSE-PAIR {pair_id} | "
            f"spot_pnl=${spot_pnl:+.2f} perp_pnl=${perp_pnl:+.2f} "
            f"funding=${funding_pnl:+.2f} total=${total_pnl:+.2f} — {reason}"
        )

    def _update_metadata(self, trade_id: int, meta: dict) -> None:
        # Direct UPDATE — DB layer doesn't expose meta updates so we do it here.
        conn = self.db._conn()
        conn.execute("UPDATE trades SET metadata_json = ? WHERE id = ?",
                     (json.dumps(meta, default=str), trade_id))

    # ---------- introspection ----------

    def stats_summary(self) -> str:
        open_count = len(self._list_open_pair_ids())
        return (
            f"open_pairs={open_count} opened={self.pairs_opened} closed={self.pairs_closed} "
            f"funding_events={self.funding_payments_seen}"
        )
