from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent


def _bool(name: str, default: bool = False) -> bool:
    v = (os.getenv(name) or "").strip().lower()
    if not v:
        return default
    return v in {"1", "true", "yes", "on"}


def _float(name: str, default: float) -> float:
    v = (os.getenv(name) or "").strip()
    return float(v) if v else default


def _int(name: str, default: int) -> int:
    v = (os.getenv(name) or "").strip()
    return int(float(v)) if v else default


def _str(name: str, default: str = "") -> str:
    return (os.getenv(name) or default).strip()


@dataclass
class Config:
    # Bankroll & risk
    bankroll_usd: float = 1000.0
    daily_drawdown_halt_pct: float = 15.0
    weekly_drawdown_review_pct: float = 25.0
    max_position_pct: float = 50.0

    # Module allocations
    alloc_a_pct: float = 40.0
    alloc_b_pct: float = 25.0
    alloc_c_pct: float = 30.0
    alloc_d_pct: float = 0.0
    alloc_e_pct: float = 0.0
    alloc_conviction_pct: float = 5.0

    # Module enables
    module_a_enabled: bool = False
    module_b_enabled: bool = False
    module_c_enabled: bool = False
    module_d_enabled: bool = False
    module_e_enabled: bool = False
    conviction_enabled: bool = False

    # Mode
    mode: str = "shadow"  # shadow | live
    # LIVE-ONLY hard ceiling on any single trade's USD notional. Last-resort cap
    # against a sizing bug moving real money. Default $25 = deliberately tiny so
    # the FIRST live trades can only lose lunch money while the path proves out.
    # Raise once live execution is trusted. 0 disables.
    live_max_trade_usd: float = 25.0
    # Explicit arming flag. mode=live ALONE does not send real orders — this must
    # ALSO be true. Two-key launch: a stray CAT_MODE edit can't start trading.
    live_armed: bool = False

    # Exchanges
    bybit_api_key: str = ""
    bybit_api_secret: str = ""
    bybit_testnet: bool = False
    kraken_api_key: str = ""
    kraken_api_secret: str = ""

    # Solana
    sol_rpc_url: str = "https://api.mainnet-beta.solana.com"
    sol_private_key: str = ""
    # Module B live execution (2026-07-15, user-directed). Third key in the
    # chain: live_active (CAT_MODE=live + CAT_LIVE_ARMED) AND b_live AND a
    # funded wallet. An unfunded wallet keeps B in shadow with a WARN — so
    # flipping this on is safe before the wallet holds SOL, and funding the
    # wallet is the user's final, physical go-signal.
    b_live: bool = False
    # Module E ships SHADOW-ONLY on purpose. Its backtest (research/) showed
    # +1.38% mean over n=29 with a +1.10pp lift over a no-event control, but
    # the mean sits 1.4 standard errors from zero — promising, not proven.
    # Roughly n=85 is needed for 2 SE. Do NOT set this true before the shadow
    # book reaches that; Module B cost -$122 by going live pre-proof.
    e_live: bool = False
    # Flat per-trade size for LIVE B entries (shadow keeps conviction sizing).
    # On-chain fixed costs (priority fee + PumpPortal 0.5% + slippage) make
    # sub-$5 trades structurally unprofitable; $10 keeps the drag ~2-3%.
    # Still subject to the global CAT_LIVE_MAX_TRADE_USD ceiling.
    b_live_trade_usd: float = 10.0
    # Max concurrently open LIVE B positions (shadow cap stays BSettings').
    b_live_max_open: int = 3

    # Signals
    cryptopanic_api_key: str = ""

    # LLM
    anthropic_api_key: str = ""
    llm_model: str = "claude-haiku-4-5-20251001"
    llm_max_daily_usd: float = 5.0

    # Logging
    log_level: str = "INFO"

    @classmethod
    def load(cls, env_path: Path | None = None) -> "Config":
        load_dotenv(env_path or (ROOT / ".env"), override=True)
        c = cls()
        c.bankroll_usd = _float("CAT_BANKROLL_USD", c.bankroll_usd)
        c.daily_drawdown_halt_pct = _float("CAT_DAILY_DRAWDOWN_HALT_PCT", c.daily_drawdown_halt_pct)
        c.weekly_drawdown_review_pct = _float("CAT_WEEKLY_DRAWDOWN_REVIEW_PCT", c.weekly_drawdown_review_pct)
        c.max_position_pct = _float("CAT_MAX_POSITION_PCT", c.max_position_pct)
        c.alloc_a_pct = _float("CAT_ALLOC_A_PCT", c.alloc_a_pct)
        c.alloc_b_pct = _float("CAT_ALLOC_B_PCT", c.alloc_b_pct)
        c.alloc_c_pct = _float("CAT_ALLOC_C_PCT", c.alloc_c_pct)
        c.alloc_d_pct = _float("CAT_ALLOC_D_PCT", c.alloc_d_pct)
        c.alloc_e_pct = _float("CAT_ALLOC_E_PCT", c.alloc_e_pct)
        c.alloc_conviction_pct = _float("CAT_ALLOC_CONVICTION_PCT", c.alloc_conviction_pct)
        c.module_a_enabled = _bool("CAT_MODULE_A_ENABLED", c.module_a_enabled)
        c.module_b_enabled = _bool("CAT_MODULE_B_ENABLED", c.module_b_enabled)
        c.module_c_enabled = _bool("CAT_MODULE_C_ENABLED", c.module_c_enabled)
        c.module_d_enabled = _bool("CAT_MODULE_D_ENABLED", c.module_d_enabled)
        c.module_e_enabled = _bool("CAT_MODULE_E_ENABLED", c.module_e_enabled)
        c.conviction_enabled = _bool("CAT_CONVICTION_ENABLED", c.conviction_enabled)
        c.mode = _str("CAT_MODE", c.mode)
        c.live_max_trade_usd = _float("CAT_LIVE_MAX_TRADE_USD", c.live_max_trade_usd)
        c.live_armed = _bool("CAT_LIVE_ARMED", c.live_armed)
        c.bybit_api_key = _str("BYBIT_API_KEY")
        c.bybit_api_secret = _str("BYBIT_API_SECRET")
        c.bybit_testnet = _bool("BYBIT_TESTNET", False)
        c.kraken_api_key = _str("KRAKEN_API_KEY")
        c.kraken_api_secret = _str("KRAKEN_API_SECRET")
        c.sol_rpc_url = _str("SOL_RPC_URL", c.sol_rpc_url)
        c.sol_private_key = _str("SOL_PRIVATE_KEY")
        c.b_live = _bool("CAT_B_LIVE", c.b_live)
        c.e_live = _bool("CAT_E_LIVE", c.e_live)
        c.b_live_trade_usd = _float("CAT_B_LIVE_TRADE_USD", c.b_live_trade_usd)
        c.b_live_max_open = int(_float("CAT_B_LIVE_MAX_OPEN", c.b_live_max_open))
        c.cryptopanic_api_key = _str("CRYPTOPANIC_API_KEY")
        c.anthropic_api_key = _str("ANTHROPIC_API_KEY")
        c.llm_model = _str("LLM_MODEL", c.llm_model)
        c.llm_max_daily_usd = _float("LLM_MAX_DAILY_USD", c.llm_max_daily_usd)
        c.log_level = _str("CAT_LOG_LEVEL", c.log_level)
        c._validate()
        return c

    def _validate(self) -> None:
        # Bankroll must be positive
        if self.bankroll_usd <= 0:
            raise ValueError(f"CAT_BANKROLL_USD must be > 0, got {self.bankroll_usd}")
        # Mode must be one of two
        if self.mode not in ("shadow", "live"):
            raise ValueError(f"CAT_MODE must be 'shadow' or 'live', got {self.mode!r}")
        # Allocations sum to <=100 (allow under for safety reserve)
        alloc_sum = (self.alloc_a_pct + self.alloc_b_pct + self.alloc_c_pct
                     + self.alloc_d_pct + self.alloc_e_pct
                     + self.alloc_conviction_pct)
        if alloc_sum > 100.0001:
            raise ValueError(
                f"Module allocations sum to {alloc_sum}% > 100%. Reduce CAT_ALLOC_* values."
            )
        # If ARMED live, demand exchange creds for whatever modules are enabled.
        # (Un-armed live is treated as shadow, so don't hard-fail startup on it —
        # that lets you stage CAT_MODE=live and flip CAT_LIVE_ARMED last.)
        if self.live_active:
            need_bybit = self.module_a_enabled or self.module_c_enabled or self.module_d_enabled
            if need_bybit and not (self.bybit_api_key and self.bybit_api_secret):
                raise ValueError("Armed live with Module A/C/D requires BYBIT_API_KEY + BYBIT_API_SECRET")
            # Module B live (PumpPortal executor, 2026-07-15) needs the key
            # only when its own live switch is on; shadow B never touches it.
            if self.module_b_enabled and self.b_live and not self.sol_private_key:
                raise ValueError("Armed live with CAT_B_LIVE requires SOL_PRIVATE_KEY")
        # Drawdown caps must be sane
        if not 1 <= self.daily_drawdown_halt_pct <= 50:
            raise ValueError(f"CAT_DAILY_DRAWDOWN_HALT_PCT must be in [1, 50], got {self.daily_drawdown_halt_pct}")
        if not 5 <= self.weekly_drawdown_review_pct <= 80:
            raise ValueError(f"CAT_WEEKLY_DRAWDOWN_REVIEW_PCT must be in [5, 80], got {self.weekly_drawdown_review_pct}")
        if not 1 <= self.max_position_pct <= 100:
            raise ValueError(f"CAT_MAX_POSITION_PCT must be in [1, 100], got {self.max_position_pct}")

    def alloc_usd(self, module: str) -> float:
        """USD allocation for a given module (A/B/C/conviction)."""
        pct = {
            "A": self.alloc_a_pct,
            "B": self.alloc_b_pct,
            "C": self.alloc_c_pct,
            "D": self.alloc_d_pct,
            "E": self.alloc_e_pct,
            "conviction": self.alloc_conviction_pct,
        }.get(module, 0.0)
        return self.bankroll_usd * pct / 100.0

    @property
    def live_active(self) -> bool:
        """Real orders are sent ONLY when both keys are turned: the mode is live
        AND the operator explicitly armed it. Either alone => shadow."""
        return self.mode == "live" and self.live_armed

    def effective_mode(self) -> str:
        """The mode that actually governs execution. Everything downstream —
        executors, trade labels — must use THIS, never raw .mode, so an
        un-armed live config behaves as (and is recorded as) shadow."""
        return "live" if self.live_active else "shadow"

    def is_live(self) -> bool:
        return self.live_active
