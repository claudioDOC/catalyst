#!/usr/bin/env python3
"""Auto-resume after a weekly-drawdown halt has ROLLED OUT of the window.

The weekly halt is a circuit breaker: it fires at -CAT_WEEKLY_DRAWDOWN_REVIEW_PCT
and requires a review. The review happens (STATUS.md documents each one), but
the CLEAR was manual — so after the losses roll out of the rolling 7-day
window, every module (including zero-risk shadow research) stayed dead until
someone remembered to press the button. For an unattended bot that's wrong:
this script clears weekly halts IFF the current week PnL is back above the
threshold. While the breach persists it does nothing — the halt keeps
meaning something.

Cron: hourly. Run: .venv/bin/python auto_resume.py
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from catalyst.config import Config
from catalyst.db import DB
from catalyst.log import Logger
from catalyst.risk import RiskManager

MODULES = ("A", "B", "C", "D", "conviction")


def main() -> int:
    cfg = Config.load(ROOT / ".env")
    log = Logger(ROOT / "data" / "auto_resume.log", level="INFO")
    db = DB(ROOT / "data" / "catalyst.db")

    halted = []
    for m in MODULES:
        st = db.get_module_state(m)
        if st and st["status"] == "halted" and st["halt_reason"] == "weekly_drawdown":
            halted.append(m)
    if not halted:
        print(json.dumps({"ok": True, "action": "none", "why": "no weekly halts"}))
        return 0

    week_start = (datetime.now(timezone.utc) - timedelta(days=7)).strftime("%Y-%m-%d")
    week_pnl = db.week_pnl_live(week_start)
    threshold = -cfg.bankroll_usd * cfg.weekly_drawdown_review_pct / 100.0
    if week_pnl <= threshold:
        print(json.dumps({"ok": True, "action": "none",
                          "why": f"still breached (week {week_pnl:.2f} <= {threshold:.2f})"}))
        return 0

    risk = RiskManager(cfg, db, log)
    risk.clear_weekly_halt()
    log.info(f"[AUTO-RESUME] weekly halt cleared for {halted} — week PnL "
             f"{week_pnl:+.2f} recovered above {threshold:.2f}")
    print(json.dumps({"ok": True, "action": "cleared", "modules": halted,
                      "week_pnl": round(week_pnl, 2)}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
