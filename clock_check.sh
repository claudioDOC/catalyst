#!/usr/bin/env bash
# Clock-drift guard. We run inside an LXC container: the clock is the Proxmox
# host's and systemd-timesyncd is skipped (ConditionVirtualization=!container),
# so drift can NOT be corrected from in here. It can only be detected — and it
# matters, because Bybit rejects signed requests whose timestamp is too far off
# (recv_window), which silently kills live execution.
# Cron: hourly. Warns into catalyst.log so it shows up in the normal log review.
set -u
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
THRESHOLD_MS=2000

remote_ms="$(curl -s -m 10 https://api.bybit.com/v5/market/time | grep -oE '"time":[0-9]+' | cut -d: -f2)"
[ -z "${remote_ms:-}" ] && exit 0   # network hiccup: not a drift signal, stay quiet

local_ms=$(($(date +%s%N) / 1000000))
drift=$((local_ms - remote_ms))
abs=${drift#-}

if [ "$abs" -gt "$THRESHOLD_MS" ]; then
    echo "[$(date -u '+%Y-%m-%d %H:%M:%S')] [WARN] [CLOCK] drift vs Bybit = ${drift}ms (>${THRESHOLD_MS}ms) — fix NTP on the Proxmox HOST; the container cannot set its own clock" >> "$DIR/catalyst.log"
fi
