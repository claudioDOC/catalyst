#!/bin/bash
# Quick status check for the Catalyst bot. Run anytime: ./status.sh
set -e
cd "$(dirname "$0")"

echo "═══ Catalyst status ═══"
# Match the REAL bot only: a process mentioning catalyst.main whose executable
# is python. Plain pattern-matching also catches shell wrappers that contain the
# launch string (a lingering bash -c '... python -m catalyst.main ...'), which
# would report a dead bot as alive. Filter on comm=python*.
PID=""
for p in $(pgrep -f "catalyst\.main"); do
    case "$(ps -p "$p" -o comm= 2>/dev/null)" in python*) PID="$p"; break;; esac
done
if [ -z "$PID" ]; then
    echo "  process: NOT RUNNING"
else
    # ps etime/etimes are garbage in this LXC container (they are computed
    # against the HOST's boot time, yielding ~14000 years). lstart is derived
    # from the wall clock and is correct — compute uptime from that.
    STARTED=$(date -d "$(ps -p "$PID" -o lstart=)" +%s 2>/dev/null || echo 0)
    if [ "$STARTED" -gt 0 ]; then
        UP=$(( $(date +%s) - STARTED ))
        ETIME=$(printf '%dd %02d:%02d:%02d' $((UP/86400)) $((UP%86400/3600)) $((UP%3600/60)) $((UP%60)))
    else
        ETIME="?"
    fi
    echo "  process: pid=$PID  uptime=$ETIME"
fi

echo ""
echo "═══ Tail of catalyst.log (last 10 lines) ═══"
tail -n 10 catalyst.log 2>/dev/null || echo "  (no log file yet)"

echo ""
echo "═══ DB summary ═══"
[ -f data/catalyst.db ] || { echo "  (no DB yet)"; exit 0; }
.venv/bin/python <<'PY'
import sqlite3, time
from datetime import datetime, timezone
conn = sqlite3.connect("data/catalyst.db")
conn.row_factory = sqlite3.Row

# events captured by source
print("events captured (last 24h):")
since = time.time() - 86400
for row in conn.execute(
    "SELECT source, COUNT(*) c FROM events WHERE fetched_at >= ? GROUP BY source ORDER BY c DESC",
    (since,),
):
    print(f"  {row['source']:18s} {row['c']:6d}")

# classification breakdown
total = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
classified = conn.execute(
    "SELECT COUNT(*) FROM events WHERE classified_at IS NOT NULL"
).fetchone()[0]
print(f"\nclassified: {classified} / {total}")
if classified:
    print("by event_type:")
    cur = conn.execute("""
        SELECT json_extract(classification_json, '$.event_type') t, COUNT(*) c
        FROM events WHERE classified_at IS NOT NULL GROUP BY t ORDER BY c DESC""")
    for row in cur:
        print(f"  {row['t'] or '(null)':20s} {row['c']:5d}")

# trades by module
print("\ntrades:")
cur = conn.execute("""
    SELECT module, status, COUNT(*) c,
           ROUND(COALESCE(SUM(pnl_usd), 0), 2) pnl
    FROM trades GROUP BY module, status ORDER BY module, status""")
for row in cur:
    pnl_str = f"  pnl=${row['pnl']:+.2f}" if row["status"] == "closed" else ""
    print(f"  Module {row['module']}  {row['status']:8s} x{row['c']}{pnl_str}")

# current open positions detail
opens = conn.execute("""
    SELECT module, symbol, quantity, entry_price, entry_at,
           json_extract(metadata_json, '$.quote_spent_usd') quote_usd
    FROM trades WHERE status='open' ORDER BY entry_at DESC""").fetchall()
if opens:
    print(f"\nopen positions ({len(opens)}):")
    now = time.time()
    for row in opens:
        held = (now - row["entry_at"]) / 60
        q = row["quote_usd"] or 0
        print(f"  {row['module']}  {row['symbol']:30s} qty={row['quantity']:.4g} "
              f"entry={row['entry_price']:.6g} held={held:.0f}min ${q:.2f}")

# daily PnL summary
print("\npnl by date (UTC):")
cur = conn.execute("""
    SELECT date, SUM(realized_pnl_usd) pnl, SUM(trades_count) trades,
           SUM(wins) w, SUM(losses) l
    FROM pnl_daily GROUP BY date ORDER BY date DESC LIMIT 7""")
for row in cur:
    print(f"  {row['date']}  ${row['pnl']:+8.2f}  trades={row['trades']}  W/L={row['w']}/{row['l']}")

# llm spend today
spent = conn.execute(
    "SELECT value FROM kv WHERE key LIKE 'llm_spend_%' ORDER BY key DESC LIMIT 1"
).fetchone()
if spent:
    print(f"\nLLM spend today: ${float(spent[0]):.4f}")
PY

echo ""
echo "═══ How to act ═══"
echo "  view live log:   tail -f catalyst.log"
echo "  stop cleanly:    touch STOP   (bot exits within 1s)"
echo "  restart:         rm STOP && nohup .venv/bin/python -m catalyst.main >/dev/null 2>&1 & disown"
