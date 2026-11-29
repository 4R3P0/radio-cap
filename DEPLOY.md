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
  adapter), `HEAD_LINK_TOKEN` (must match the edge box's env).
- **The unit's `ExecStartPre` sets the baud**: `sudo -n stty -F $HEAD_LINK_SERIAL
  38400`. This is load-bearing — the CP210x enumerates at 9600 and Python
  termios on this box cannot change it. Do not remove it, and do not "fix" the
  baud by re-adding termios code to `head_link_server.py _open()`.
- Known edge: ExecStartPre runs only at service start. If the head adapter
  re-plugs/flaps and the server reopens the port, the baud can revert to 9600
  until `systemctl restart head-link-server`.
- Verify: `stty -F /dev/ttyUSB0 | grep baud` (want 38400), then on the edge
  box `curl -s localhost:8891/json/state` — `head_up:true` and a non-zero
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
