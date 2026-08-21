#!/usr/bin/env bash
# Catalyst watchdog — run from cron every 5 minutes.
#
# Restarts the bot if it is not running, UNLESS a STOP file exists
# (STOP = operator intentionally halted the bot; watchdog must respect it).
#
# 2026-08-07 (server migration to LXC): rewritten to drive systemd instead of
# launching the bot itself. The bot now runs as catalyst.service. The old
# version started it with `nohup .venv/bin/python -m catalyst.main &`, which on
# this host would spawn a SECOND bot outside systemd's control — two processes
# on one DB and one Bybit account. systemctl is idempotent and cannot do that.
#
# Why a watchdog at all when systemd already supervises: the unit is
# Restart=on-failure (deliberately — a STOP-file exit must NOT be restarted).
# A clean exit with status 0 is therefore NOT restarted, and that is exactly
# how the 2026-06-10 outage happened: a stray SIGTERM killed the bot, it exited
# 0, and it stayed dead. This script covers that gap: not running + no STOP
# file = start it, whatever the exit code was.
#
# Logs restarts to watchdog.log so outages are visible after the fact.

set -u
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$DIR"

# Operator halt — do nothing.
[ -f STOP ] && exit 0

# Already running — do nothing.
systemctl is-active --quiet catalyst.service && exit 0

echo "[$(date '+%Y-%m-%d %H:%M:%S')] service not active -> systemctl start" >> watchdog.log
sudo -n systemctl start catalyst.service
sleep 5
if systemctl is-active --quiet catalyst.service; then
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] restart OK (pid $(systemctl show catalyst.service -p MainPID --value))" >> watchdog.log
else
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] restart FAILED — check catalyst.log / journalctl -u catalyst" >> watchdog.log
fi
