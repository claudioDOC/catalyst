#!/usr/bin/env python3
"""Production-readiness scorecard for Catalyst.

Answers ONE question objectively: is any strategy good enough in shadow to risk
real money? No vibes — a module goes live only when its shadow record clears a
hard, pre-committed bar. Run anytime: .venv/bin/python scorecard.py
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

DB = Path(__file__).resolve().parent / "data" / "catalyst.db"

# The pivot that made Module B forensics-led + tier-graded. STRONG-tier trades
# from here on are the sample we judge for production.
PIVOT_TS = "2026-06-15T19:00"

# --- Production gate (pre-committed, so it can't be rationalised after the fact) ---
MIN_SAMPLE = 20        # need a meaningful number of closed trades
MIN_WINNERS = 3        # not carried by a single lucky outlier
# net must be > 0 over the sample. For a tail-driven lottery we ACCEPT that
# removing the single best trade can be negative — that's the bet — but we still
# require multiple winners so it isn't one-trade luck.
#
# RECENCY GUARD (added 2026-07-03): the all-sample bar is trend-blind — it went
# green in late June and stayed green while four consecutive daily runs decayed
# monotonically (net +$221 -> +$61, ex-best +$78 -> -$83). An edge that's dying
# must not read as "ready". So the verdict ALSO requires the most recent
# ROLL_WINDOW trades to be net-positive.
ROLL_WINDOW = 15
# v3 entry rebuild (anti-chase watchlist, GT source removed, LLM sizing off).
# Trades before this ran a different strategy — the rolling window judges v3.
V3_TS = "2026-07-03T12:00"


def main() -> int:
    if not DB.exists():
        print(f"no db at {DB}")
        return 1
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row

    print("=" * 60)
    print("  CATALYST PRODUCTION-READINESS SCORECARD")
    print("=" * 60)

    # Module B, STRONG tier, since pivot — the live candidate strategy.
    rows = conn.execute(
        """SELECT pnl_usd, json_extract(metadata_json,'$.token_symbol') sym
           FROM trades
           WHERE module='B' AND status='closed'
             AND json_extract(metadata_json,'$.forensics_tier')='STRONG'
             AND entry_at > strftime('%s', ?)
           ORDER BY pnl_usd DESC""",
        (PIVOT_TS,),
    ).fetchall()

    n = len(rows)
    pnls = [r["pnl_usd"] or 0.0 for r in rows]
    net = sum(pnls)
    wins = sum(1 for p in pnls if p > 0)
    best = max(pnls) if pnls else 0.0
    worst = min(pnls) if pnls else 0.0
    net_ex_best = net - best
    win_rate = (wins / n * 100) if n else 0.0

    print(f"\nModule B — STRONG-tier only (since {PIVOT_TS}):")
    print(f"  closed trades : {n}")
    print(f"  win rate      : {win_rate:.0f}%  ({wins}W / {n - wins}L)")
    print(f"  net PnL       : ${net:+.2f}")
    print(f"  best trade    : ${best:+.2f}  ({rows[0]['sym'] if rows else '-'})")
    print(f"  worst trade   : ${worst:+.2f}")
    print(f"  net ex-best   : ${net_ex_best:+.2f}   (tail-dependence check)")

    # Recency: the last ROLL_WINDOW trades, newest first — is the edge ALIVE?
    recent = conn.execute(
        """SELECT pnl_usd FROM trades
           WHERE module='B' AND status='closed'
             AND json_extract(metadata_json,'$.forensics_tier')='STRONG'
             AND entry_at > strftime('%s', ?)
           ORDER BY exit_at DESC LIMIT ?""",
        (PIVOT_TS, ROLL_WINDOW),
    ).fetchall()
    r_pnls = [r["pnl_usd"] or 0.0 for r in recent]
    r_net = sum(r_pnls)
    r_wins = sum(1 for p in r_pnls if p > 0)
    print(f"\nRolling window — last {len(r_pnls)} closed STRONG trades:")
    print(f"  net PnL       : ${r_net:+.2f}  ({r_wins}W / {len(r_pnls) - r_wins}L)")

    # v3 strategy (anti-chase entries, since 2026-07-03) tracked separately so
    # the rebuild's record isn't diluted by the old entry logic's trades.
    v3 = conn.execute(
        """SELECT pnl_usd FROM trades
           WHERE module='B' AND status='closed' AND entry_at > strftime('%s', ?)""",
        (V3_TS,),
    ).fetchall()
    v3_pnls = [r["pnl_usd"] or 0.0 for r in v3]
    v3_wins = sum(1 for p in v3_pnls if p > 0)
    print(f"\nModule B v3 (anti-chase entries, since {V3_TS}):")
    print(f"  closed trades : {len(v3_pnls)}  net ${sum(v3_pnls):+.2f}  "
          f"({v3_wins}W / {len(v3_pnls) - v3_wins}L)")

    # Module D (event fader, shorts) — separate young-strategy readout.
    d = conn.execute(
        "SELECT pnl_usd FROM trades WHERE module='D' AND status='closed'"
    ).fetchall()
    d_pnls = [r["pnl_usd"] or 0.0 for r in d]
    if d_pnls:
        d_wins = sum(1 for p in d_pnls if p > 0)
        print(f"\nModule D (event fader, shorts): {len(d_pnls)} closed, "
              f"net ${sum(d_pnls):+.2f} ({d_wins}W / {len(d_pnls) - d_wins}L)")

    # Whole-bot context
    cum = conn.execute("SELECT COALESCE(SUM(pnl_usd),0) c FROM trades WHERE status='closed'").fetchone()["c"]
    print(f"\nWhole bot cumulative (all modules, all time): ${cum:+.2f}")

    # Verdict
    print("\n" + "-" * 60)
    reasons = []
    if n < MIN_SAMPLE:
        reasons.append(f"sample too small ({n}/{MIN_SAMPLE} STRONG trades)")
    if net <= 0:
        reasons.append(f"net not positive (${net:+.2f})")
    if wins < MIN_WINNERS:
        reasons.append(f"too few winners ({wins}/{MIN_WINNERS})")
    if len(r_pnls) >= ROLL_WINDOW and r_net <= 0:
        reasons.append(
            f"EDGE DECAYING: last {ROLL_WINDOW} trades net ${r_net:+.2f} — "
            f"the all-sample stats are living off old outliers"
        )

    if not reasons:
        print("  VERDICT: ✅ MEETS BAR — candidate for live promotion")
        print("  (still needs live plumbing: Solana wallet + Jupiter swap)")
    else:
        print("  VERDICT: ⛔ NOT READY for real money")
        for r in reasons:
            print(f"    - {r}")
        if n < MIN_SAMPLE:
            print(f"  -> need ~{MIN_SAMPLE - n} more STRONG trades to even judge.")
    print("-" * 60)
    return 0


if __name__ == "__main__":
    sys.exit(main())
