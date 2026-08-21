#!/usr/bin/env bash
# Nightly online backup of the live trading DB. Motivated by the 2026-08-07
# migration, which live-copied the DB mid-write and corrupted the events
# UNIQUE index (repaired via REINDEX — but only because the damage was
# repairable). sqlite3 .backup uses the online-backup API: consistent
# snapshots even while the bot is writing, no stop needed.
# Rotation: one slot per weekday (catalyst-1.db .. catalyst-7.db), so a bad
# DB has up to 6 days to be noticed before its last good copy is overwritten.
# Cron: daily 03:30 UTC.
set -u
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$DIR"
mkdir -p data/backup
slot="data/backup/catalyst-$(date -u +%u).db"
if sqlite3 data/catalyst.db ".backup '$slot.tmp'" \
   && [ "$(sqlite3 "$slot.tmp" 'PRAGMA quick_check;')" = "ok" ]; then
    mv "$slot.tmp" "$slot"
else
    rm -f "$slot.tmp"
    echo "[$(date -u '+%Y-%m-%d %H:%M:%S')] [WARN] [BACKUP] nightly DB backup FAILED — check data/cron.log" >> catalyst.log
fi
