from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from .config import Config
from .db import DB
from .log import Logger


@dataclass
class TradeIntent:
    """A proposed trade from a strategy module, before risk approval."""
    module: str          # 'A' | 'B' | 'C' | 'conviction'
    symbol: str
    exchange: str
    side: str            # 'long' | 'short'
    quantity_usd: float  # USD notional of the position
    metadata: dict | None = None


@dataclass
class RiskDecision:
    approved: bool
    reason: str = ""
    capped_quantity_usd: float | None = None  # if risk shrunk the size


class RiskManager:
    """Hard mathematical caps on bot behavior. Strategy modules MUST call .check()
    before opening any position. Returns approved=False if any cap would be breached.

    This layer is the only thing standing between a bug in a strategy and a blown bankroll.
    No warnings, no asking — pure math gates."""

    def __init__(self, cfg: Config, db: DB, log: Logger) -> None:
        self.cfg = cfg
        self.db = db
        self.log = log

    # ---------- public API ----------

    def check(self, intent: TradeIntent) -> RiskDecision:
        """Evaluate a trade intent against all hard caps. Returns decision."""
        # 1. Mode must be shadow or live (already validated at config load)
        # 2. Module must be enabled
        if not self._module_enabled(intent.module):
            return RiskDecision(False, f"module {intent.module} disabled in config")

        # 3. Module must not be halted
        state = self.db.get_module_state(intent.module)
        if state and state["status"] == "halted":
            return RiskDecision(False, f"module {intent.module} halted: {state['halt_reason']}")

        # 4. Daily drawdown halt for the bot as a whole
        if self._daily_drawdown_breached():
            self._halt_all("daily_drawdown")
            return RiskDecision(False, "daily drawdown halt active")

        # 5. Weekly drawdown review gate
        if self._weekly_drawdown_breached():
            self._halt_all("weekly_drawdown")
            return RiskDecision(False, "weekly drawdown review gate — manual resume required")

        # 6. Per-position absolute cap
        max_per_position = self.cfg.bankroll_usd * self.cfg.max_position_pct / 100.0
        size = intent.quantity_usd
        if size > max_per_position:
            return RiskDecision(False, f"position ${size:.2f} > max_position cap ${max_per_position:.2f}")

        # 6b. LIVE-ONLY hard dollar ceiling per trade. Independent of module
        # allocation math — this is the last line of defense against a sizing
        # bug sending a real order 10x too big. Shadow ignores it (we WANT
        # shadow to explore full size). If a live intent exceeds it, we shrink
        # rather than reject: a smaller real trade still expresses the signal.
        if self.cfg.live_active and self.cfg.live_max_trade_usd > 0:
            if size > self.cfg.live_max_trade_usd:
                self.log.warn(
                    f"[RISK] live cap: shrinking {intent.module} {intent.symbol} "
                    f"${size:.2f} -> ${self.cfg.live_max_trade_usd:.2f}"
                )
                return RiskDecision(
                    True, f"live per-trade cap ${self.cfg.live_max_trade_usd:.2f}",
                    capped_quantity_usd=self.cfg.live_max_trade_usd,
                )

        # 7. Module allocation cap (sum of open positions + this one <= module alloc)
        module_alloc = self.cfg.alloc_usd(intent.module)
        if module_alloc <= 0:
            return RiskDecision(False, f"module {intent.module} has 0 allocation")
        current_module_exposure = self._open_exposure_usd(intent.module)
        if current_module_exposure + size > module_alloc:
            # Shrink to fit, or reject if shrinkage would go below a minimum
            available = module_alloc - current_module_exposure
            if available < 5.0:  # below $5 not worth the fees
                return RiskDecision(
                    False,
                    f"module {intent.module} allocation full "
                    f"(exposure=${current_module_exposure:.2f}/${module_alloc:.2f})"
                )
            return RiskDecision(
                True,
                f"capped at ${available:.2f} (module allocation near full)",
                capped_quantity_usd=available,
            )

        return RiskDecision(True, "ok")

    def record_trade_closed(self, module: str, pnl_usd: float) -> None:
        """Update PnL accounting after a position closes. Modules call this on every close."""
        date_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        self.db.update_daily_pnl(date_utc, module, pnl_usd, won=(pnl_usd > 0))

    def status_snapshot(self) -> dict:
        """Cheap-to-call snapshot for monitoring/logging. Reports LIVE (real
        money) and shadow/all-modes PnL SEPARATELY — never blended into one
        number a human could mistake for their account balance moving."""
        date_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        week_start = (datetime.now(timezone.utc) - timedelta(days=7)).strftime("%Y-%m-%d")
        day_all = self.db.day_pnl(date_utc)
        week_all = self.db.week_pnl(week_start)
        cum_all = self.db.cum_pnl()
        day_live = self.db.day_pnl_live(date_utc)
        week_live = self.db.week_pnl_live(week_start)
        cum_live = self.db.cum_pnl_live()
        return {
            "bankroll_usd": self.cfg.bankroll_usd,
            # REAL money — this is what actually happened to the bankroll.
            "day_pnl_live_usd": day_live,
            "week_pnl_live_usd": week_live,
            "cum_pnl_live_usd": cum_live,
            "day_drawdown_pct": -100.0 * day_live / self.cfg.bankroll_usd if day_live < 0 else 0.0,
            "week_drawdown_pct": -100.0 * week_live / self.cfg.bankroll_usd if week_live < 0 else 0.0,
            # Shadow + live combined — research/backtest visibility only, NEVER
            # feeds a risk decision. (Kept under the old key names since
            # existing shadow-era dashboards/logs read these.)
            "day_pnl_usd": day_all,
            "week_pnl_usd": week_all,
            "cum_pnl_usd": cum_all,
            "exposure_A": self._open_exposure_usd("A"),
            "exposure_B": self._open_exposure_usd("B"),
            "exposure_C": self._open_exposure_usd("C"),
            "exposure_D": self._open_exposure_usd("D"),
            "exposure_conviction": self._open_exposure_usd("conviction"),
        }

    # ---------- internals ----------

    def _module_enabled(self, module: str) -> bool:
        return {
            "A": self.cfg.module_a_enabled,
            "B": self.cfg.module_b_enabled,
            "C": self.cfg.module_c_enabled,
            "D": self.cfg.module_d_enabled,
            "E": self.cfg.module_e_enabled,
            "conviction": self.cfg.conviction_enabled,
        }.get(module, False)

    def _open_exposure_usd(self, module: str) -> float:
        """Sum of |quantity * entry_price| across open trades in this module,
        counting ONLY trades in the bot's CURRENT effective mode. Without this
        filter, a leftover shadow position silently eats into the real module
        allocation cap (and vice versa) — exactly the bug that blocked Module
        D from ever opening a live trade on 2026-07-08 (a stale shadow BONK
        short's notional exceeded D's entire live allocation). Shadow and live
        run separate books; each mode's budget check must only see its own.
        Note: notional, not net delta — a delta-neutral hedge in Module C
        shows as 2x on this measure, which is intentional (each leg uses
        margin/capital separately)."""
        current_mode = self.cfg.effective_mode()
        total = 0.0
        for row in self.db.open_trades(module):
            if row["mode"] != current_mode:
                continue
            total += abs(row["quantity"] * row["entry_price"])
        return total

    def _daily_drawdown_breached(self) -> bool:
        # LIVE-only PnL. Using the mode-blind day_pnl() here would let a
        # shadow gain mask a real loss (halt never fires while real money
        # bleeds) or a shadow loss falsely halt live trading over paper money.
        date_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        day_pnl = self.db.day_pnl_live(date_utc)
        threshold = -self.cfg.bankroll_usd * self.cfg.daily_drawdown_halt_pct / 100.0
        return day_pnl <= threshold

    def _weekly_drawdown_breached(self) -> bool:
        # Check if we've been manually un-halted since last weekly breach
        unhalted_at = float(self.db.kv_get("weekly_halt_cleared_at", "0") or 0)
        week_start = (datetime.now(timezone.utc) - timedelta(days=7)).strftime("%Y-%m-%d")
        week_pnl = self.db.week_pnl_live(week_start)   # LIVE-only, see daily note above
        threshold = -self.cfg.bankroll_usd * self.cfg.weekly_drawdown_review_pct / 100.0
        breached = week_pnl <= threshold
        if not breached:
            return False
        # If breached, check that operator hasn't cleared it since
        first_breach_ts = float(self.db.kv_get("weekly_breach_first_seen_ts", "0") or 0)
        if first_breach_ts == 0 or first_breach_ts < unhalted_at:
            # New breach; record it
            import time
            self.db.kv_set("weekly_breach_first_seen_ts", str(time.time()))
        return True

    # Every module the halt logic must cover. D was missing here — a real
    # live-safety bug: a drawdown breach would have halted A/B/C but left the
    # short-side fader D running with real money. Keep this list authoritative.
    _ALL_MODULES = ("A", "B", "C", "D", "conviction")

    def _halt_all(self, reason: str) -> None:
        """Halt all modules and log once."""
        # Avoid repeat-spam: only log if not already halted with this reason
        prev = self.db.kv_get("last_halt_reason")
        if prev != reason:
            self.log.warn(f"[RISK-HALT] halting all modules: reason={reason}")
            self.db.kv_set("last_halt_reason", reason)
        for module in self._ALL_MODULES:
            current = self.db.get_module_state(module)
            if not current or current["status"] != "halted":
                self.db.set_module_state(module, "halted", reason)

    def clear_weekly_halt(self) -> None:
        """Operator manual override to clear weekly-drawdown halt."""
        import time
        self.db.kv_set("weekly_halt_cleared_at", str(time.time()))
        self.db.kv_set("last_halt_reason", "")
        self.log.info("[RISK] weekly drawdown halt cleared by operator")
        for module in self._ALL_MODULES:
            state = self.db.get_module_state(module)
            if state and state["halt_reason"] == "weekly_drawdown":
                self.db.set_module_state(module, "active", None)
