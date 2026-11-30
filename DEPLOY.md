# DEPLOY — ID-5100 base/head bridge

Deployment runbook for every box in the current topology. Read README.md first;
this file is about getting a fresh (or reset) environment running.

## 0. Radio prerequisites (HARD REQUIREMENT — do this first)

The radio must be configured so a single press on a dimmed display both wakes
it AND performs the function:

    Menu > Display > Auto Dimmer Setting > Touch Operation (Dimmed)
        -> Brighten & Action      (NOT "Brighten")

Why this is a project requirement, not a preference: every macro in
`macros.json` encodes exactly ONE first press. Under `Brighten`, that press
only wakes the display and the real action never happens (silent no-op on a
dimmed screen). The historical workaround — a double MENU press ("wake, then
open") — breaks the other way: if the screen is already lit, the second press
closes the menu it just opened, derailing the rest of the sequence. That was
the root cause of the intermittent XBAND RPT ON failures, fixed by setting
`Brighten & Action` and reducing the macro to a single first press (verified
against an annotated capture).

If the radio is re-provisioned or factory-reset, verify this setting before
testing any macro. Symptom of a wrong setting: macros work from a lit screen
but silently do nothing after the display dims.

## 1. Edge box (owns the serial ports)

- `radio_bridge.py` runs as `radio-bridge.service` (`deploy/radio-bridge.service`),
  `Restart=on-failure`. Config in the bridge env file:
  - `RADIO_BRIDGE_HEAD_REMOTE=tcp://<head-link box>:8901` — the head adapter is
    NOT on the edge box; it streams over LAN from the head-link box (see §2).
    Use the hostname, not an IP.
  - `RADIO_BRIDGE_JWT_SECRET` — HS256 secret shared with Supabase GoTrue.
- `aprs_gate.service` (APRS iGate; TNC modem on `/dev/rfcomm0`).
- `rigctld.service` — single owner of the base CI-V adapter (`/dev/ttyUSB2`,
  `-m 3071 -s 19200`); the bridge talks to it over TCP, never the port directly.
- Baud: both CP210x adapters must be at 38400. If a port re-plugs and comes
  back at 9600 (garbage frames, blank display, LEDs still blinking), set it
  with `stty -F /dev/ttyUSBn 38400` — Python termios cannot set the baud on
  this hardware (see §3).

## 2. Head-link box (wireless head link)

Streams the head CP210x over TCP so the head can live away from the edge box.

- `head_link_server.py` runs as `head-link-server.service`
  (`deploy/head-link-server.service`), listens on `:8901`.
- Config in `~/.head-link.env`: `HEAD_LINK_SERIAL=/dev/ttyUSB0` (the head
  adapter), `HEAD_LINK_TOKEN` (must match the edge box's env). For the
  native-UART variant, `HEAD_LINK_SERIAL=/dev/ttyAMA0` — see §7.
- **The unit's `ExecStartPre` sets the baud**: `sudo -n sh -c '. ~/.head-link.env;
  stty -F "${HEAD_LINK_SERIAL:-/dev/ttyUSB0}" 38400'`. This is load-bearing — the
  CP210x enumerates at 9600 and Python termios on this box cannot change it. Do
  not remove it, and do not "fix" the baud by re-adding termios code to
  `head_link_server.py _open()`. The env file is sourced *inside* the shell
  because systemd does not expand `${VAR:-default}` in `Exec*` lines — relying on
  `EnvironmentFile` for this line silently falls back to `/dev/ttyUSB0`.
- Known edge: ExecStartPre runs only at service start. If the head adapter
  re-plugs/flaps and the server reopens the port, the baud can revert to 9600
  until `systemctl restart head-link-server`.
- Verify: `stty -F <port> | grep baud` (want 38400), then on the edge box
  `curl -s localhost:8891/json/state` — `head_up:true` and a non-zero
  `head_rx` rate mean the link is flowing.

## 3. Baud-rate pitfall (CP210x boxes)

On these boxes (32-bit trixie, CPython 3.13.5) `tcsetattr` with the cflag
baud mask silently no-ops — `termios.CBAUD` is `0x100f`, not the standard
`0xf` — so code that "sets" the baud leaves the chip at its 9600 default even
when a cflag readback looks correct. `stty -F <port> 38400` works. Set bauds
in systemd `ExecStartPre` lines, never in Python.

## 4. Center box (persistence + web)

- `radio-collector.service` ingests edge-box capture sessions into Supabase
  (`radio` schema). It stores full UUID boot IDs and uses literal SQL for
  cursor resets — do not "simplify" the bindings back to parameterized
  `greatest(...)`.
- Web UI: `web/dist` served by the k3s nginx pod via hostPath; build with
  `bin/build_radio_web.sh`.

## 5. Post-deploy verification checklist

1. Head-link box: `systemctl is-active head-link-server` → active; port at 38400.
2. Edge box: `/json/state` → `head_up:true`, `base_up:true`, `head_rx` ~39 B/s
   (10 Hz poll), decoded text non-empty after a knob turn.
3. Radio: `Touch Operation (Dimmed)` = `Brighten & Action` (§0).
4. Play `XBAND RPT OFF` if RPT is on, then `XBAND RPT ON` from the web head;
   expect base answers `FE 02 AC 03 76 FD` (confirm dialog) then
   `FE 02 AC 00 00 FD` (execute) and the RPT blink. Test once from a DIMMED
   display specifically — that is the case that regresses if §0 is violated.
5. After any macro test, unpark the CI-V auto-poll gate: `POST /json/rig/poll
   {on:true}` + `GET /json/rig/refresh`, confirm `live:true`.

## 6. Wireless-head display power (edge-box GPIO, optional)

The wireless head carries its own battery pack, so RJ12 pin 1 (the head
power-switch line) is no longer wired to the head — the base's power-button
circuit is open. Pin 1 floats HIGH via the base's internal pull-up; a physical
head press simply SHORTS it to ground for ~2 s. The edge box emulates that
press through one GPIO, so "head display on/off" becomes a remote function
(web head button and, later, the APRS command plane).

Wiring (measure before connecting):
- Confirm pin 1 floats at **≤3.3 V** with the base on and the head unplugged.
  If it runs ~5 V, do NOT tie it to a GPIO — use a 2N7002 N-MOSFET (drain on
  pin 1, source to GND, gate via 1 kΩ from the GPIO) instead; the code contract
  is identical.
- Confirm the edge box's GND and base ground are common (the UART taps already share it).
- Series resistor (470 Ω–1 kΩ) between pin 1 and the GPIO is optional insurance,
  not required — the physical button is a plain short and the base's pull-up is
  the current limiter.

Contract enforced by the code (never violated): idle = GPIO **input** (Hi-Z,
zero current, safe at boot); press = **output low** for `HOLD_S`; release =
back to **input**. The line is never driven high — the base's pull-up owns the
high state.

Enable on the edge box (off by default; unset = `/json/power/*` report `enabled:false`):
```
# append to ~/.radio-bridge.env, then: sudo systemctl restart radio-bridge
RADIO_BRIDGE_POWER_PIN=27        # BCM 27 = header pin 13 (station choice)
RADIO_BRIDGE_POWER_HOLD_S=2.0    # seconds held low (match the physical press)
```

Verify (no hardware needed for the logic; `test_head_power.py` +
`test_head_power_http.py` cover the state machine and endpoints):
- `curl -s localhost:8891/json/state | jq .power` → `enabled:true`, your pin.
- Web head: the "head display power" panel appears (hidden when disabled);
  pressing **toggle** holds the line low, then reports "pressed — check the
  head". The head display toggles off/on.
- Audit: `curl -s localhost:8891/json/power/log` → each toggle with the
  authenticated actor (JWT email).

GPIO note: `RADIO_BRIDGE_POWER_PIN` is a BCM number; on the Pi the main
gpiochip0 exposes lines 0–27 which map 1:1 to BCM 0–27, so the same number is
valid in `/sys/class/gpio`. **BCM 14/15 (pins 8/10) are reserved** for the
planned native-UART migration (replacing the CP210x USB adapters) — the code
rejects them with a clear error. BCM 27 (pin 13) has no default function on
the Pi 4 and is clear of SPI0/I2C/UART, so it is the station choice.

## 7. Native UART migration (CP210x → /dev/ttyAMA0, optional)

Both the edge box (base) and the head-link box run this now. Steps are per-Pi;
leaving the env pins unset keeps the legacy CP210x path byte-for-byte.

**Two prerequisites that are easy to miss:**
- `/dev/ttyAMA*` defaults to `root:tty 0600` (the CP210x `ttyUSB*` nodes were
  `dialout:0660`, which is why the USB setup never needed this). Install
  `deploy/99-serial-ttyama.rules` or the service gets EACCES on open.
- If the serial console is still routed to `ttyAMA0`, the kernel console/getty
  holds the port at 115200 and reverts baud changes — `stty` appears to no-op
  and the far end decodes garbage. **Disable the console on that port first.**

### 7.1 Edge box — base role (radio-bridge)
1. Wire the base RJ12 to pins 8/10 (BCM 14/15 = UART0 TX/RX); unplug the CP210x.
2. One-time, host-level: `sudo systemctl disable serial-getty@ttyAMA0.service`,
   remove `console=ttyAMA0` from `/boot/cmdline.txt`, reboot.
3. `sudo install -m 644 deploy/99-serial-ttyama.rules /etc/udev/rules.d/ && sudo udevadm control --reload-rules`
4. Append to `~/.radio-bridge.env`: `RADIO_BRIDGE_BASE_DEVICE=/dev/ttyAMA0`,
   then `sudo systemctl restart radio-bridge`.
5. Verify: `curl -s localhost:8891/json/state` → `port_base:/dev/ttyAMA0`,
   `ports.base_up:true`, `base_rx` climbing; journal shows "native/pinned port(s)
   active (auto-detect bypassed)" and no `auto:` classification line.

### 7.2 Head-link box — head link role (head-link-server)
1. Wire the head RJ12 to pins 8/10; unplug the CP210x (`ttyUSB0`).
2. Same console disable + reboot as 7.1.2.
3. Install the udev rule (same command as 7.1.3).
4. Edit `~/.head-link.env`: `HEAD_LINK_SERIAL=/dev/ttyAMA0`. The unit's
   `ExecStartPre` sources that file, so stty now targets the right port.
5. `sudo systemctl restart head-link-server`.
6. Verify: on the head-link box `stty -F /dev/ttyAMA0 | grep baud` → 38400 and
   the state file shows `bytes_s2t > 0`; on the edge box `head_up:true` with
   `head_rx` climbing (~40 B/s while the head polls).

### 7.3 Revert to CP210x
- Base: comment out `RADIO_BRIDGE_BASE_DEVICE`, re-plug the CP210x, restart
  `radio-bridge`.
- Head link: set `HEAD_LINK_SERIAL=/dev/ttyUSB0`, re-plug the CP210x, restart
  `head-link-server`.
