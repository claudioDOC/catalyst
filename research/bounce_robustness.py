#!/usr/bin/env python3
"""Robustness + CONTROL test for the rule that survived bounce_backtest.py:
   "after a bad-news event, buy the first -8% drawdown, TP+10 / SL-8, 24h cap".

A positive mean on n=43 is not an edge. Three ways it could still be nothing:
  1. carried by a couple of outliers        -> leave-one-out / trimmed stats
  2. an artifact of one regime or one class -> split by half and by event type
  3. NOT ABOUT THE NEWS AT ALL              -> control group

(3) is the one that matters. If buying any -8% drawdown on a random symbol at a
random time pays the same, then the event contributes nothing and Module E is
just "dip buying" wearing a costume. The control draws (symbol, time) pairs from
the SAME symbol universe and the SAME date range, excluding windows near a real
event, and runs the identical rule.

Run: .venv/bin/python -m research.bounce_robustness
"""
from __future__ import annotations

import json
import random
import sqlite3
import statistics
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from catalyst.config import Config
from catalyst.exchanges.bybit import BybitExchange
from catalyst.log import Logger
from research.bounce_backtest import (
    DB_FILE, KLINE_INTERVAL, ROUND_TRIP_COST_PCT, HOLD_HOURS, LOOKFORWARD_H,
    dedup, fetch_klines, find_entry_drawdown, load_events, resolve_symbol, simulate,
)

DROP_PCT = 8.0
TP, SL = 10.0, 8.0
CONTROL_DRAWS = 400
SEED = 20260820          # fixed: the run must be reproducible


def stats(label: str, nets: list[float]) -> None:
    if not nets:
        print(f"  {label:38s} n=0")
        return
    s = sorted(nets)
    n = len(s)
    wins = sum(1 for x in s if x > 0)
    trimmed = s[1:-1] if n > 4 else s
    print(f"  {label:38s} n={n:3d}  mean={sum(s)/n:+6.2f}%  median={s[n//2]:+6.2f}%  "
          f"win={wins/n*100:4.1f}%  trimmed_mean={sum(trimmed)/len(trimmed):+6.2f}%  "
          f"best={s[-1]:+.1f}%  worst={s[0]:+.1f}%")


def main() -> int:
    cfg = Config.load()
    log = Logger(Path("/tmp/bounce_robust.log"))
    ex = BybitExchange(log, cfg.bybit_api_key, cfg.bybit_api_secret, category="linear")
    conn = sqlite3.connect(f"file:{DB_FILE}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row

    events = dedup(load_events(conn))
    sym_cache: dict[str, str] = {}
    hits: list[dict] = []
    universe: set[str] = set()
    ts_lo, ts_hi = None, None

    for e in events:
        tok = e["token"]
        if tok not in sym_cache:
            sym_cache[tok] = resolve_symbol(ex, tok)
        sym = sym_cache[tok]
        if not sym:
            continue
        universe.add(sym)
        ts_lo = e["ts"] if ts_lo is None else min(ts_lo, e["ts"])
        ts_hi = e["ts"] if ts_hi is None else max(ts_hi, e["ts"])
        candles = fetch_klines(ex, sym, int((e["ts"] - 3600) * 1000),
                               int((e["ts"] + LOOKFORWARD_H * 3600) * 1000))
        if len(candles) < 40:
            continue
        ev_idx = next((i for i, c in enumerate(candles) if c[0] >= e["ts"] * 1000), None)
        if ev_idx is None or ev_idx >= len(candles) - 40:
            continue
        entry = find_entry_drawdown(candles, ev_idx, DROP_PCT)
        out = simulate(candles, entry, HOLD_HOURS, TP, SL)
        if out:
            hits.append({**e, "symbol": sym, "net": out[0] - ROUND_TRIP_COST_PCT,
                         "why": out[1]})
        time.sleep(0.06)

    nets = [h["net"] for h in hits]
    print(f"\n=== TREATMENT: -{DROP_PCT}% drawdown after a bad-news event ===")
    stats("all events", nets)

    print("\n  --- 1. outlier dependence ---")
    s = sorted(nets)
    stats("drop single best", s[:-1])
    stats("drop 3 best", s[:-3])

    print("\n  --- 2. subgroup stability ---")
    for t in ("delisting", "hack_exploit"):
        stats(f"type={t}", [h["net"] for h in hits if h["type"] == t])
    mid = (ts_lo + ts_hi) / 2
    stats("first half of period", [h["net"] for h in hits if h["ts"] < mid])
    stats("second half of period", [h["net"] for h in hits if h["ts"] >= mid])

    print(f"\n=== CONTROL: same rule, same symbols, random times (no event) ===")
    rng = random.Random(SEED)
    ev_windows = [(h["symbol"], h["ts"]) for h in hits]
    syms = sorted(universe)
    ctrl: list[float] = []
    tries = 0
    while len(ctrl) < CONTROL_DRAWS and tries < CONTROL_DRAWS * 4:
        tries += 1
        sym = rng.choice(syms)
        t0 = rng.uniform(ts_lo, ts_hi - LOOKFORWARD_H * 3600)
        # stay clear of real events on the same symbol (+-48h)
        if any(s == sym and abs(t0 - et) < 48 * 3600 for s, et in ev_windows):
            continue
        candles = fetch_klines(ex, sym, int((t0 - 3600) * 1000),
                               int((t0 + LOOKFORWARD_H * 3600) * 1000))
        if len(candles) < 40:
            continue
        idx = next((i for i, c in enumerate(candles) if c[0] >= t0 * 1000), None)
        if idx is None or idx >= len(candles) - 40:
            continue
        out = simulate(candles, find_entry_drawdown(candles, idx, DROP_PCT),
                       HOLD_HOURS, TP, SL)
        if out:
            ctrl.append(out[0] - ROUND_TRIP_COST_PCT)
        time.sleep(0.05)
    stats("random windows, no event", ctrl)

    print("\n=== VERDICT ===")
    if not nets or not ctrl:
        print("  insufficient data to judge")
        return 1
    t_mean, c_mean = sum(nets) / len(nets), sum(ctrl) / len(ctrl)
    lift = t_mean - c_mean
    print(f"  treatment mean {t_mean:+.2f}%   control mean {c_mean:+.2f}%   "
          f"lift {lift:+.2f} pp")
    try:
        sd = statistics.stdev(nets)
        se = sd / (len(nets) ** 0.5)
        print(f"  treatment sd={sd:.2f}pp  standard error={se:.2f}pp  "
              f"=> mean is {abs(t_mean)/se:.1f} SE from zero")
    except statistics.StatisticsError:
        pass
    if lift <= 0:
        print("  The event adds NOTHING over buying any dip. Do not build Module E.")
    elif abs(t_mean) < 2 * (statistics.stdev(nets) / (len(nets) ** 0.5)):
        print("  Positive lift, but the mean is inside 2 standard errors of zero —"
              " statistically indistinguishable from luck at this sample size.")
    else:
        print("  Positive lift AND mean is >2 SE from zero. Worth a shadow module.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
