#!/bin/bash
# Nightly recalibration of the Step 11 boards (user's request 2026-12-10).
#
# Run by cron every hour (see tools/count_lab/README.md). Each run is
# idempotent:
#   - outside 03:00-06:59, every board in `detect` with no calibration
#     scheduled is told to calibrate at the next 04:00 (not after 06:00);
#     a board that is booting, calibrating, without a clock (just powered
#     on) or unreachable is left alone and retried an hour later;
#   - at 03:xx the live view is stopped if it runs (CSI must not be
#     streamed to the laptop during a calibration).
# The room must be empty at 04:00 (the user's account: surely empty 00-06).
# Log: ~/ESP32C5_CSI_logs_local/nightly_cal/log.txt
# Boards: the names in ~/ESP32C5_CSI_logs_local/nightly_cal/boards (one line,
# e.g. "b1") if that file exists, else "b1 b2". A board left out keeps its
# baseline (e.g. to test the D-184 re-anchor shadow on it).
# Turn off: remove the nightly_calibrate.sh line with `crontab -e`, then
# `python3 tools/count_lab/board_ctl.py calibrate --cancel`.

REPO="$(cd "$(dirname "$0")/../.." && pwd)"
LOG="$HOME/ESP32C5_CSI_logs_local/nightly_cal"
mkdir -p "$LOG"
exec >>"$LOG/log.txt" 2>&1
exec 9>"$LOG/.lock"
flock -n 9 || exit 0
cd "$REPO" || exit 1

BOARDS="b1 b2"
[ -s "$LOG/boards" ] && BOARDS=$(tr -cs 'a-zA-Z0-9_' ' ' < "$LOG/boards")
H=$(date +%H)
echo "=== $(date '+%F %T') boards: $BOARDS"
if [ "$H" = "03" ]; then
    if pgrep -f "count_lab/(lab_server|range_dashboard|presence_dashboard)\.py" >/dev/null; then
        echo "live view running before the 04:00 calibration: stopping it"
        bash tools/count_lab/live_view.sh stop
    fi
    exit 0
fi
case "$H" in 04|05|06) echo "calibration hours: nothing to do"; exit 0 ;; esac

for b in $BOARDS; do
    st=$(timeout 90 python3 tools/count_lab/board_ctl.py status --board "$b" 2>&1)
    first=$(printf '%s\n' "$st" | sed -n 2p | sed 's/^ *//')
    if printf '%s\n' "$st" | grep -q "next calibration"; then
        echo "$b: already scheduled: $(printf '%s\n' "$st" | grep 'next calibration' | sed 's/^ *//')"
    elif ! printf '%s\n' "$first" | grep -q "^detect"; then
        echo "$b: not in detect, retry next hour: ${first:-$(printf '%s' "$st" | tail -1)}"
    else
        timeout 90 python3 tools/count_lab/board_ctl.py calibrate --board "$b" --at 04:00 --until 06:00
    fi
done
