#!/usr/bin/env bash
# Install the radio-watchdog systemd service (edge box).
#   bin/install_radio_watchdog.sh   # render + copy unit + daemon-reload +
#                                   # enable (STAGED); starts nothing; never
#                                   # touches a running watchdog or bridge.
#
# Prereqs (passwordless sudo for the service user), e.g.
# /etc/sudoers.d/radio-watchdog:
#   <user> ALL=(root) NOPASSWD: /bin/systemctl restart radio-bridge, \
#                               /bin/systemctl stop radio-bridge, \
#                               /bin/systemctl start radio-bridge, /bin/dmesg
#   # L2 (base-adapter soft re-plug) writes the USB 'authorized' node:
#   <user> ALL=(root) NOPASSWD: /usr/bin/tee /sys/bus/usb/devices/*/authorized
# Without them the watchdog still runs: L1/L2 report failed, the breaker
# trips after the ladder, and the alert journal records every attempt.
#
# Optional Matrix high-severity alerting (absent => silent no-op):
#   cp watchdog/watchdog_notify.example.json watchdog_notify.json
#   # fill in homeserver/room_id/bot token (chmod 600); git-ignored.
set -euo pipefail
REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
SRC="$REPO/deploy/radio-watchdog.service"
DST=/etc/systemd/system/radio-watchdog.service
INSTALL_USER="${INSTALL_USER:-$(id -un)}"
INSTALL_DIR="${INSTALL_DIR:-$REPO}"
[[ -f "$SRC" ]] || { echo "missing $SRC" >&2; exit 1; }
sed -e "s|\$INSTALL_USER|$INSTALL_USER|g" -e "s|\$INSTALL_DIR|$INSTALL_DIR|g" "$SRC" | sudo tee "$DST" >/dev/null
sudo chmod 644 "$DST"
sudo systemctl daemon-reload
sudo systemctl enable radio-watchdog
echo "installed + enabled radio-watchdog unit at $DST (user=$INSTALL_USER dir=$INSTALL_DIR)"
echo
echo "STAGED: service NOT started (a running watchdog is not disturbed)."
echo
echo "Coordinated rollout (manual, by explicit PID -- never a pattern-kill):"
echo "  1) pgrep -af 'radio_link_watchdog.py'          # find a bare watchdog process"
echo "  2) kill <PID>                                  # graceful stop (releases the lock)"
echo "  3) sudo systemctl start radio-watchdog"
echo "  4) systemctl status radio-watchdog --no-pager"
echo "  5) sudo journalctl -u radio-watchdog -n 20 --no-pager"
echo "  After a reboot the service starts on its own."
