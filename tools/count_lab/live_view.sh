#!/usr/bin/env bash
# Live pages for the Step 11 boards, over Wi-Fi:
#   bash tools/count_lab/live_view.sh [start|stop|status]
# One lab_server.py per board in ~/.config/esp32c5_csi/boards ("NAME MAC" per
# line; ports 8811, 8812, ...), then range_dashboard.py (8820) and
# presence_dashboard.py (8830). All pages are on 127.0.0.1 only. Nothing is
# recorded until a session is started on a lab_server page.
set -euo pipefail
H="$(cd "$(dirname "$0")" && pwd)"
BOARDS="$HOME/.config/esp32c5_csi/boards"
ROOT="$HOME/ESP32C5_CSI_logs"
RUN="$ROOT/live_view"; mkdir -p "$RUN"

alive() { # pidfile script: the pid still runs that script
  [ -f "$1" ] && tr '\0' ' ' 2>/dev/null < "/proc/$(cat "$1")/cmdline" | grep -q "$2"
}
run() { # name port script args...
  local n=$1 port=$2 s=$3; shift 3
  if alive "$RUN/$n.pid" "$s"; then echo "$n: already running"; return; fi
  if ss -ltnH "sport = :$port" | grep -q .; then
    echo "$n: port $port is used by another program - not started"; return 1; fi
  setsid nohup python3 "$H/$s" "$@" > "$RUN/$n.log" 2>&1 < /dev/null &
  echo $! > "$RUN/$n.pid"
}
names=(); macs=()
while read -r n m _; do
  case "$n" in ''|\#*) continue;; esac
  names+=("$n"); macs+=("$m")
done < "$BOARDS"

case "${1:-start}" in
start)
  b=()
  for i in "${!names[@]}"; do
    p=$((8811 + i)); d="$ROOT/count_lab"; [ "$i" = 0 ] || d="${d}_b$((i + 1))"
    run "lab_${names[$i]}" $p lab_server.py --board-mac "${macs[$i]}" --http-port $p --root "$d" \
      --multiref "$HOME/ESP32C5_CSI_logs_local/central/multiref_${names[$i]}.json" \
      --learned "$HOME/ESP32C5_CSI_logs_local/central/learned.json" --board-index "$i"
    b+=(--board "board $((i + 1))=http://127.0.0.1:$p")
  done
  sleep 2
  run range 8820 range_dashboard.py "${b[@]}"
  run presence 8830 presence_dashboard.py "${b[@]}"
  sleep 1
  echo "range view:    http://localhost:8820/"
  echo "presence view: http://localhost:8830/"
  echo "CENTRAL:       http://localhost:8820/central  (3D room + waves + 24 h replay)"
  echo "stop with:     bash tools/count_lab/live_view.sh stop" ;;
stop)
  for f in "$RUN"/*.pid; do
    [ -f "$f" ] || continue
    n=$(basename "$f" .pid)
    if alive "$f" "$H/"; then kill "$(cat "$f")" && echo "$n: stopped"; fi
    rm -f "$f"
  done ;;
status)
  for f in "$RUN"/*.pid; do
    [ -f "$f" ] || continue
    if alive "$f" "$H/"; then echo "$(basename "$f" .pid): running"; else echo "$(basename "$f" .pid): NOT running"; fi
  done ;;
*) echo "usage: live_view.sh [start|stop|status]"; exit 2 ;;
esac
