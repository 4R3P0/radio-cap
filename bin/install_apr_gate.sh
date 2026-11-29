#!/usr/bin/env bash
# Install the aprs-gate systemd service (idempotent — re-runnable).
#   bin/install_apr_gate.sh   # copy code+unit+udev+ctl to stable paths,
#                             # daemon-reload, enable (start on boot) + start now.
# iGate starts in rx mode (forwarding OFF); flip with aprs-gate-ctl on|off.
#
# TNC3 transport: USB CDC serial. The udev rule (99-z-tnc3.rules) gives the
# TNC the stable /dev/tnc3 symlink (root:dialout 0660), so the unit never
# depends on ttyACM numbering and the gate (dialout member) opens it
# directly. For a Bluetooth SPP transport, point the unit's TNC_PORT at
# /dev/rfcommN and keep whatever binds that channel up.
#
# CI-V (ID-5100) is owned by rigctld on the FTDI by-id symlink
# (usb-FTDI_FT232R_USB_UART_<SERIAL>-...), never /dev/ttyUSBX.
set -euo pipefail
REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
INSTALL_DIR=/usr/local/lib/aprs-gate
UNIT=aprs-gate.service
[[ -f "$REPO/deploy/$UNIT" ]] || { echo "missing $REPO/deploy/$UNIT (repo working tree may be mid-sync; restore: git -C $REPO checkout -- deploy/ bin/)" >&2; exit 1; }
[[ -f "$REPO/aprs_gate.py" ]] || { echo "missing $REPO/aprs_gate.py (same remedy)" >&2; exit 1; }
sudo mkdir -p "$INSTALL_DIR"
# stable runtime code (independently of the repo working tree)
INSTALL_USER="${SUDO_USER:-$USER}"
sudo install -o "$INSTALL_USER" -g "$INSTALL_USER" -m 644 "$REPO/aprs_gate.py" "$INSTALL_DIR/aprs_gate.py"
# udev rule: TNC3 (USB CDC, idVendor 0483 idProduct 5740) -> /dev/tnc3,
# root:dialout 0660. The gate user must be in dialout to open it directly.
sudo install -o root -g root -m 644 "$REPO/deploy/99-z-tnc3.rules" /etc/udev/rules.d/99-z-tnc3.rules
sudo udevadm control --reload-rules
# units + ctl to stable system paths
sudo install -o root -g root -m 644 "$REPO/deploy/$UNIT" /etc/systemd/system/$UNIT
sudo install -m 755 "$REPO/bin/aprs-gate-ctl" /usr/local/bin/aprs-gate-ctl
# remove any stale/typo unit (e.g. 'apr-gate.service')
for stale in apr-gate.service; do
  [ -e "/etc/systemd/system/$stale" ] && sudo rm -f "/etc/systemd/system/$stale"
done
sudo systemctl daemon-reload
sudo systemctl enable aprs-gate.service
sudo systemctl restart aprs-gate.service
echo "installed + enabled + started aprs-gate (TNC3 on USB CDC /dev/tnc3, KISS mode)"
echo
echo "rx mode: APRS-IS connection held, TNC read, nothing forwarded."
echo
echo "Control:"
echo "  aprs-gate-ctl status|on|off"
echo
echo "Verify: journalctl -u aprs-gate -f"
echo "  expect 'reading kiss from /dev/tnc3' + 'logresp <YOURCALL-SSID> verified'"
echo "  and tnc={\"fed\": N ...} climbing as live APRS passes the antenna"
