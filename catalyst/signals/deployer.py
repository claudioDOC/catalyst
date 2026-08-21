from __future__ import annotations

import time
from dataclasses import dataclass

from ..db import DB
from .forensics import ForensicsReport


@dataclass
class DeployerVerdict:
    hard_avoid: bool            # confirmed spam/rug farm or we've only ever lost here
    note: str                   # human/LLM-readable summary for the dossier
    conviction_mult: float      # nudge to position size (1.0 = neutral)
    deployer: str | None


class DeployerReputation:
    """Deployer-wallet reputation — the orthogonal rug signal that structural
    forensics (LP lock, holders) cannot see. A token can look clean and still be
    shipped by a serial rugger; the deployer's history is what catches that.

    Two layers:
      1. Track record (immediate, zero extra API calls): RugCheck's creatorTokens
         carries each prior token's marketCap. A deployer who launched many tokens
         that ALL stayed tiny is a spam/rug farm -> hard avoid. One whose priors
         include a real hit has at least shipped something that grew.
      2. First-party memory (compounding): we persist every deployer whose token
         we actually traded + the outcome. On a repeat, a deployer we keep losing
         on is avoided; one we've profited on earns a small conviction bump. This
         is the part that gets sharper the longer the bot runs.

    Solana-only — EVM forensics (GoPlus) doesn't expose deployer history."""

    SERIAL_THRESHOLD = 4          # >= this many prior tokens before we judge "serial"
    SURVIVOR_MCAP = 50_000.0      # a prior at/above this mcap counts as a real hit (~graduation line)

    def __init__(self, db: DB) -> None:
        self.db = db
        self._ensure_table()

    def _ensure_table(self) -> None:
        self.db._conn().execute(
            """CREATE TABLE IF NOT EXISTS deployer_history (
                   deployer TEXT NOT NULL,
                   token_addr TEXT NOT NULL,
                   pnl_usd REAL,
                   outcome TEXT,                 -- 'win' | 'loss'
                   recorded_at REAL NOT NULL,
                   UNIQUE(deployer, token_addr)
               )"""
        )

    def assess(self, report: ForensicsReport | None) -> DeployerVerdict:
        if report is None or not report.deployer_address:
            return DeployerVerdict(False, "deployer: unknown", 1.0, None)
        dep = report.deployer_address
        prior_n = report.creator_token_count or 0
        best = report.deployer_best_prior_mcap
        notes: list[str] = []
        hard = False
        mult = 1.0

        # Layer 1 — track record from prior-token market caps.
        if prior_n >= self.SERIAL_THRESHOLD:
            if best is None or best < self.SURVIVOR_MCAP:
                hard = True
                notes.append(
                    f"SERIAL deployer: {prior_n} prior tokens, best ever "
                    f"${(best or 0):,.0f} (< ${self.SURVIVOR_MCAP:,.0f}) — zero hits, spam/rug farm"
                )
            else:
                notes.append(
                    f"prolific deployer: {prior_n} priors but one reached "
                    f"${best:,.0f} — has shipped a real token before"
                )
        elif prior_n == 0:
            notes.append("first-time deployer (no track record)")
        else:
            notes.append(f"deployer: {prior_n} prior token(s), best ${(best or 0):,.0f}")

        # Layer 2 — our own accumulated experience with this wallet.
        row = self.db._conn().execute(
            "SELECT COUNT(*) n, "
            "SUM(CASE WHEN outcome='win' THEN 1 ELSE 0 END) wins, "
            "COALESCE(SUM(pnl_usd), 0) pnl "
            "FROM deployer_history WHERE deployer = ?",
            (dep,),
        ).fetchone()
        n = row["n"] or 0
        wins = row["wins"] or 0
        pnl = row["pnl"] or 0.0
        if n > 0:
            losses = n - wins
            notes.append(f"our history with deployer: {n} traded, {wins}W/{losses}L, ${pnl:+.2f}")
            if n >= 2 and wins == 0:
                hard = True
                notes.append("we have ONLY ever lost on this deployer — avoid")
            elif pnl > 0 and wins > losses:
                mult = 1.25  # earned a modest conviction bump

        return DeployerVerdict(hard, "; ".join(notes), mult, dep)

    def record(self, deployer: str | None, token_addr: str, pnl_usd: float) -> None:
        """Persist the outcome of a closed trade, keyed by deployer. Idempotent
        per (deployer, token) so re-closes don't double-count."""
        if not deployer:
            return
        outcome = "win" if pnl_usd > 0 else "loss"
        self.db._conn().execute(
            "INSERT OR REPLACE INTO deployer_history"
            "(deployer, token_addr, pnl_usd, outcome, recorded_at) VALUES (?,?,?,?,?)",
            (deployer, token_addr, float(pnl_usd), outcome, time.time()),
        )
