#!/usr/bin/env bash
# Install the radio-bridge systemd service.
#   bin/install_radio_bridge.sh   # copy unit + daemon-reload + enable (STAGED)
#                                 # starts nothing; never touches a running bridge.
set -euo pipefail
REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
SRC="$REPO/deploy/radio-bridge.service"
DST=/etc/systemd/system/radio-bridge.service
[[ -f "$SRC" ]] || { echo "missing $SRC" >&2; exit 1; }
sudo cp "$SRC" "$DST"
sudo chmod 644 "$DST"
sudo systemctl daemon-reload
sudo systemctl enable radio-bridge
echo "installed + enabled radio-bridge unit at $DST"
echo
echo "STAGED: service NOT started (a running bridge is not disturbed)."
echo
echo "Coordinated rollout (manual, by explicit PID -- never a pattern-kill):"
echo "  1) pgrep -af \"radio_bridge.py run\"      # find the bare bridge process"
echo "  2) kill <PID>                            # graceful stop (releases the ports)"
echo "  3) sudo systemctl start radio-bridge"
echo "  4) systemctl status radio-bridge --no-pager"
echo "  5) curl -s --max-time 4 http://127.0.0.1:8891/json/state"
echo "  After a reboot the bare process is gone and the service starts on its own."
