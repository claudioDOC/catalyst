#!/usr/bin/env python3
"""Module E hypothesis test: is there a tradeable LONG after bad-news capitulation?

Module D shorts bad news and covers at a time cap. The mirror hypothesis is that
the capitulation overshoots and mean-reverts — i.e. there is money on the long
side after the dump. This script answers that with the events Catalyst already
recorded, before any trading code gets written.

Method
  1. Load classified delisting/hack_exploit events (confidence >= threshold).
  2. Dedup by (token, calendar day): news_feeds reports one hack 4+ times, and
     counting the same story repeatedly would fake both sample size and edge.
  3. Resolve the Bybit linear symbol the same way Module D does.
  4. Pull 15m klines from the event forward and evaluate entry rules that are
     computable IN REAL TIME (no peeking at the future to pick the entry).
  5. Report expectancy net of a realistic round-trip fee.

Entry rules tested (each exits on a fixed hold, TP or SL):
  A  time      — buy at event + H hours (where D's short times out)
  B  drawdown  — buy the first time price is X% below the event price
  C  confirmed — after a drawdown of X%, buy when price ticks R% up off the low

Run: .venv/bin/python -m research.bounce_backtest
"""
from __future__ import annotations

import json
import sqlite3
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from catalyst.config import Config
from catalyst.exchanges.bybit import BybitExchange
from catalyst.log import Logger

DB_FILE = ROOT / "data" / "catalyst.db"

MIN_CONF = 70
EVENT_TYPES = ("delisting", "hack_exploit")
# Bybit taker fee is 0.055% per side on linear; a round trip plus a tick of
# slippage is conservatively ~0.15%. Every return below is NET of this.
ROUND_TRIP_COST_PCT = 0.15
HOLD_HOURS = 24
KLINE_INTERVAL = "15"          # minutes
LOOKFORWARD_H = 96


def load_events(conn) -> list[dict]:
    rows = conn.execute(
        """SELECT id, source, title, classified_at, classification_json
             FROM events
            WHERE classified_at IS NOT NULL
              AND json_extract(classification_json,'$.event_type') IN (?,?)
              AND json_extract(classification_json,'$.confidence') >= ?
            ORDER BY classified_at""",
        (*EVENT_TYPES, MIN_CONF),
    ).fetchall()
    out = []
    for r in rows:
        cls = json.loads(r["classification_json"] or "{}")
        toks = cls.get("tokens") or []
        if not toks:
            continue
        out.append({
            "id": r["id"], "source": r["source"], "title": r["title"] or "",
            "ts": float(r["classified_at"]), "token": str(toks[0]).upper().strip(),
            "type": cls.get("event_type"), "conf": cls.get("confidence"),
        })
    return out


def dedup(events: list[dict]) -> list[dict]:
    """One event per (token, UTC day) — the earliest. The same hack arriving
    from four outlets is one opportunity, not four."""
    seen: dict[tuple, dict] = {}
    for e in events:
        day = datetime.fromtimestamp(e["ts"], timezone.utc).strftime("%Y-%m-%d")
        key = (e["token"], day)
        if key not in seen or e["ts"] < seen[key]["ts"]:
            seen[key] = e
    return sorted(seen.values(), key=lambda x: x["ts"])


def resolve_symbol(ex: BybitExchange, token: str) -> str:
    for cand in (f"{token}USDT", f"1000{token}USDT", f"{token}1000USDT"):
        if ex.has_linear_symbol(cand):
            return cand
    return ""


def fetch_klines(ex: BybitExchange, symbol: str, start_ms: int, end_ms: int):
    """Ascending [ts, open, high, low, close] within the window, or []."""
    try:
        r = ex._client.get_kline(category="linear", symbol=symbol,
                                 interval=KLINE_INTERVAL,
                                 start=start_ms, end=end_ms, limit=1000)
    except Exception:
        return []
    if r.get("retCode") != 0:
        return []
    out = []
    for k in (r.get("result") or {}).get("list", []):
        out.append((int(k[0]), float(k[1]), float(k[2]), float(k[3]), float(k[4])))
    return sorted(out)


def simulate(candles, entry_idx: int, hold_h: int, tp_pct: float, sl_pct: float):
    """Long from candle[entry_idx] close. Returns (pct, reason) net of nothing —
    caller subtracts costs. Conservative on same-candle ambiguity: if a candle
    touches both TP and SL, the STOP is assumed to fill first."""
    if entry_idx is None or entry_idx >= len(candles) - 1:
        return None
    entry = candles[entry_idx][4]
    if entry <= 0:
        return None
    bars = int(hold_h * 60 / int(KLINE_INTERVAL))
    for c in candles[entry_idx + 1: entry_idx + 1 + bars]:
        _, _, hi, lo, close = c
        if sl_pct and lo <= entry * (1 - sl_pct / 100):
            return (-sl_pct, "stop")
        if tp_pct and hi >= entry * (1 + tp_pct / 100):
            return (tp_pct, "target")
    last = candles[min(entry_idx + bars, len(candles) - 1)][4]
    return ((last - entry) / entry * 100, "time")


def find_entry_time(candles, ev_idx: int, hours: float):
    target = candles[ev_idx][0] + hours * 3600 * 1000
    for i in range(ev_idx, len(candles)):
        if candles[i][0] >= target:
            return i
    return None


def find_entry_drawdown(candles, ev_idx: int, drop_pct: float):
    """First candle whose LOW is drop_pct below the event price. Entry at that
    candle's close (we cannot fill at the wick in real life)."""
    p0 = candles[ev_idx][4]
    trigger = p0 * (1 - drop_pct / 100)
    for i in range(ev_idx + 1, len(candles)):
        if candles[i][3] <= trigger:
            return i
    return None


def find_entry_confirmed(candles, ev_idx: int, drop_pct: float, rebound_pct: float):
    """After the drawdown trigger, wait for price to tick rebound_pct up off the
    running low — buying strength instead of a falling knife."""
    i = find_entry_drawdown(candles, ev_idx, drop_pct)
    if i is None:
        return None
    low = candles[i][3]
    for j in range(i + 1, len(candles)):
        low = min(low, candles[j][3])
        if candles[j][4] >= low * (1 + rebound_pct / 100):
            return j
    return None


def report(name: str, results: list[tuple[float, str]]) -> dict:
    if not results:
        print(f"  {name:34s}  n=0")
        return {}
    nets = [r[0] - ROUND_TRIP_COST_PCT for r in results]
    nets.sort()
    n = len(nets)
    total = sum(nets)
    wins = sum(1 for x in nets if x > 0)
    median = nets[n // 2]
    reasons = defaultdict(int)
    for _, why in results:
        reasons[why] += 1
    print(f"  {name:34s}  n={n:3d}  mean={total/n:+6.2f}%  median={median:+6.2f}%  "
          f"win={wins/n*100:4.1f}%  [{' '.join(f'{k}:{v}' for k,v in sorted(reasons.items()))}]")
    return {"n": n, "mean": total / n, "median": median, "winrate": wins / n}


def main() -> int:
    cfg = Config.load()
    log = Logger(Path("/tmp/bounce_backtest.log"))
    ex = BybitExchange(log, cfg.bybit_api_key, cfg.bybit_api_secret, category="linear")

    conn = sqlite3.connect(f"file:{DB_FILE}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    raw = load_events(conn)
    events = dedup(raw)
    print(f"events: {len(raw)} classified -> {len(events)} after (token, day) dedup\n")

    resolved, no_symbol, no_data = [], 0, 0
    sym_cache: dict[str, str] = {}
    for e in events:
        tok = e["token"]
        if tok not in sym_cache:
            sym_cache[tok] = resolve_symbol(ex, tok)
        sym = sym_cache[tok]
        if not sym:
            no_symbol += 1
            continue
        start = int((e["ts"] - 3600) * 1000)
        end = int((e["ts"] + LOOKFORWARD_H * 3600) * 1000)
        candles = fetch_klines(ex, sym, start, end)
        if len(candles) < 40:
            no_data += 1
            continue
        ev_idx = next((i for i, c in enumerate(candles)
                       if c[0] >= e["ts"] * 1000), None)
        if ev_idx is None or ev_idx >= len(candles) - 40:
            no_data += 1
            continue
        resolved.append({**e, "symbol": sym, "candles": candles, "ev_idx": ev_idx})
        time.sleep(0.06)   # be polite to the API

    print(f"tradeable sample: {len(resolved)}  "
          f"(skipped: {no_symbol} no perp, {no_data} insufficient klines)\n")
    if not resolved:
        return 1

    # ---- descriptive: what actually happens after bad news ----
    drops, bounces = [], []
    for r in resolved:
        c, i = r["candles"], r["ev_idx"]
        p0 = c[i][4]
        window = c[i: i + int(24 * 60 / int(KLINE_INTERVAL))]
        if not window:
            continue
        trough = min(x[3] for x in window)
        t_idx = min(range(len(window)), key=lambda k: window[k][3])
        after = window[t_idx:]
        peak_after = max(x[2] for x in after) if after else trough
        drops.append((trough - p0) / p0 * 100)
        bounces.append((peak_after - trough) / trough * 100)
    drops.sort(); bounces.sort()
    print("descriptive (24h window after the event):")
    print(f"  drawdown to trough   median={drops[len(drops)//2]:+6.2f}%   "
          f"mean={sum(drops)/len(drops):+6.2f}%")
    print(f"  trough -> later high median={bounces[len(bounces)//2]:+6.2f}%   "
          f"mean={sum(bounces)/len(bounces):+6.2f}%")
    print("  (the second line is the THEORETICAL MAXIMUM with perfect timing —"
          " not attainable, shown only to bound the opportunity)\n")

    # ---- live-computable entry rules ----
    print(f"entry rules (long, {HOLD_HOURS}h max hold, net of {ROUND_TRIP_COST_PCT}% costs):")
    grids = []
    for h in (12, 24, 36):
        res = []
        for r in resolved:
            out = simulate(r["candles"], find_entry_time(r["candles"], r["ev_idx"], h),
                           HOLD_HOURS, tp_pct=10.0, sl_pct=8.0)
            if out:
                res.append(out)
        grids.append((f"A time: event+{h}h", report(f"A  event+{h}h, TP10/SL8", res)))

    for d in (8, 15, 25):
        res = []
        for r in resolved:
            out = simulate(r["candles"], find_entry_drawdown(r["candles"], r["ev_idx"], d),
                           HOLD_HOURS, tp_pct=10.0, sl_pct=8.0)
            if out:
                res.append(out)
        grids.append((f"B drawdown -{d}%", report(f"B  drawdown -{d}%, TP10/SL8", res)))

    for d in (8, 15, 25):
        for rb in (2.0, 4.0):
            res = []
            for r in resolved:
                out = simulate(r["candles"],
                               find_entry_confirmed(r["candles"], r["ev_idx"], d, rb),
                               HOLD_HOURS, tp_pct=10.0, sl_pct=8.0)
                if out:
                    res.append(out)
            grids.append((f"C -{d}% +{rb}%",
                          report(f"C  -{d}% then +{rb}% off low", res)))

    print()
    best = [(k, v) for k, v in grids if v and v.get("mean", -99) > 0]
    if not best:
        print("VERDICT: no entry rule is profitable net of costs. "
              "The bounce is not tradeable with this event set — do not build Module E.")
    else:
        print("rules with positive net expectancy:")
        for k, v in sorted(best, key=lambda kv: -kv[1]["mean"]):
            print(f"  {k:24s} mean={v['mean']:+.2f}%  n={v['n']}  win={v['winrate']*100:.0f}%")
        print("\nNOTE: positive mean on a small n is not an edge yet. Check that the "
              "winning rule is not carried by one or two outliers before trusting it.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
