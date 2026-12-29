#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MAC="$(python -c 'from bt.client import DEVICE_ADDRESS; print(DEVICE_ADDRESS)')"

PTY="/tmp/ttyESP32"
DEV="/dev/rfcomm9"
RESCUE=0

if [[ "${1:-}" == "-r" || "${1:-}" == "--rescue" ]]; then
    RESCUE=1
fi

if [[ -L "$PTY" ]] && ! pgrep -x ble-serial >/dev/null; then
    rm -f "$PTY"
fi

CMD=(ble-serial -d "$MAC" -p "$PTY" -t 60)

if [[ "$RESCUE" -eq 0 ]]; then
    exec "${CMD[@]}"
fi

"${CMD[@]}" &
PID=$!
trap 'kill "$PID" 2>/dev/null; wait "$PID" 2>/dev/null; rm -f "$PTY" || true' EXIT

echo "Waiting up to 60s for $MAC to connect..."
until bluetoothctl info "$MAC" 2>/dev/null | grep -q "Connected: yes"; do
    kill -0 "$PID" 2>/dev/null || exit 1
    sleep 0.2
done

# Give ble-serial a brief moment to finish GATT service discovery after ACL connect
sleep 0.5
printf '\x03' > "$DEV"
echo "Rescue trigger sent to $MAC; ready on $DEV"
wait "$PID"
