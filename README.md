# ID-5100 Web Head — base/head bridge, emulator & remote control for the Icom ID-5100

The Icom ID-5100 is a two-piece radio: a **base unit** and a **remote head unit**
joined by an RJ12 serial link (38400 8N1). This project taps that link with two
in-line USB-UART adapters, **emulates the head** (injects verified button presses
and tap macros over the air of your own bench), **bridges the live link to a web
UI**, and gives you APRS tooling for the same station.

![img-01](media/img-01.jpg)
![img-07](media/img-07.jpg)
![img-03](media/img-03.jpg)

Everything here is derived from real captures of a real radio, with a hardware-free
test suite that gates every change. If you have the same radio, this is the set of
tools to get the absolute most out of it.

## What you get

| Piece | What it does |
|---|---|
| `radio_bridge.py` | Active base/head bridge + head emulation. Owns the two serial taps, mirrors both directions to a JSON API, injects key presses / hex / verified macros. Runs as a systemd service or in the foreground. |
| `head_link_server.py` | Optional second box: streams the head CP210x over TCP (`:8901`) so the head can live away from the edge box; unit in `deploy/head-link-server.service`. |
| `test_bridge_loopback.py` | Hardware-free end-to-end gate (pty-pair fakes for both units, 21 checks). **Must pass before any injection/mirror change is trusted.** |
| `web/` | React SPA: live screen text, RPT state, frequencies, quick-press buttons, macro player, both-direction capture, press log, CI-V panel (via rigctl/rigctld), and APRS RX history. PWA (installable on a phone). |
| `button_map.json`, `button_map_remote.json`, `macros.json` | Human-verified code→button maps and tap sequences (e.g. `XBAND RPT ON/OFF`) — the ground truth the UI plays. |
| `FINDINGS.md` | The protocol reference: frame format, display-buffer semantics, every quirk verified against the hardware. **Read this first.** |
| `aprs_gate.py` + `collector/` | APRS side: an iGate daemon for a TNC modem (APRS-IS login, RF→internet forwarding behind an off-by-default switch, station-addressed RX history) and the collector/read-surface daemons that persist bridge + gate data to Postgres. |
| `deploy/`, `bin/` | systemd units, udev rules (stable TNC symlink + native-UART permissions), and idempotent install scripts. |
| `watchdog/` | Optional edge-box link watchdog: detects the CP210x EPROTO wedge (dead base serial side) and auto-repairs through a capped ladder (bridge restart → USB soft re-plug); optional Matrix alerting. |
| `db/` | Postgres migrations for the `radio` schema (epoch-safe idempotent ingest, retention purging). |

## Architecture (reference deployment)

Two boxes, one trust boundary each:

- **Edge box** (a Raspberry Pi or any Linux box with the USB adapters): owns the
  base serial port and the CI-V link. Runs `radio_bridge.py` (JSON API on
  `:8891`), `rigctld` (CI-V, localhost-only), `aprs_gate.py` (APRS-IS + TNC
  + RX JSON on `:8310`), and optionally the `watchdog/` link watchdog. The **head adapter does not have to be on this box** —
  it can sit on a second box that streams it over LAN with
  `head_link_server.py` (`tcp://<that box>:8901`,
  `deploy/head-link-server.service`), so the head can live away from the base.
  See DEPLOY.md for the full runbook and the radio-side prerequisite (Touch
  Operation = Brighten & Action).
- **Center box** (anything that can reach the edge box + a Postgres database):
  runs `collector/radio_collector.py` (polls edge JSON, upserts `radio_*` tables
  — any Postgres; Supabase in the reference build) and `collector/read_server.py`
  (read-only JSON + static UI). Serves the SPA.

The split exists so the cheap edge box never needs to be a k8s node or touch the
database, and so the whole persistence layer is swappable. A single-box
deployment (edge == center, collectors on loopback) works too.

## Quickstart

Get live head display + remote button control on your own ID-5100 in ~10 minutes.
Everything below is config-driven: no deployment-specific values are baked in.

### Hardware

- Your ID-5100: **base unit + remote head**, normally linked by the RJ12 display
  cable.
- **Two USB-UART adapters** (CP2102 works), wired **in-line** on that base↔head
  link: each adapter sees one direction — one hears the head unit, the other
  hears the base unit.
- Optional: a Mobilinkd-class TNC modem for the APRS pieces, and a USB-serial on
  the CI-V port for the rigctl panel.

### Run the bridge

```sh
pip install pyserial
python3 radio_bridge.py detect        # labels which adapter is base vs head
python3 radio_bridge.py run --auto    # foreground; re-detects roles on every start
```

Open **`http://<edge>:8891/`** — live screen text, RPT state, frequencies,
quick-press buttons, macro player, both-direction capture, live press log.

- `--auto` sniffs both ports, so it survives the adapters' `ttyUSB0/1` swap
  across reboots. With the radio unpowered it exits low-confidence; under
  systemd the unit backs off and retries.
- **Drain the ports continuously.** A CP2102 left unread buffers, then replays
  in a ~12 kHz burst — the bridge polls every ~2 ms for exactly this reason.
- Durable service: `bin/install_radio_bridge.sh` stages + enables
  `deploy/radio-bridge.service`. The switchover from a bare process is a
  printed, by-PID manual step (it never pattern-kills).

### Use the API

```
GET  /json/state                decoded screen, freqs, RPT, VFO state (+ power status)
GET  /json/presslog?since=N     press/injection events
GET  /json/capture              both-direction byte capture
POST /json/press    {code,screen,hold_ms}   emulate one head button press
POST /json/inject   {hex}                   raw frame payload
POST /json/macro    {name}                  play a verified tap sequence
POST /json/capture/start | /json/capture/stop
GET  /json/capture/session    active capture session metadata
GET  /json/capture/list       stored capture sessions
POST /json/capture/step {text}   append a step to the capture (auth-gated)
POST /json/capture/delete {name} delete a stored capture (auth-gated)
GET  /json/rig/state            CI-V rig state via rigctld (freq, mode, live)
POST /json/rig/exec {cmd}       run one rigctl command (auth-gated)
POST /json/rig/poll {on:bool}   park/resume the CI-V auto-poll gate
GET  /json/rig/refresh          force a fresh rigctld read
GET  /json/rig/log             recent rigctl command log
POST /json/power/toggle         emulate the head power-button press (GPIO, DEPLOY.md §6)
GET  /json/power/log            power-toggle audit trail (authenticated actor)
POST /json/head_status/toggle   enable/disable the COM softkey blink at runtime (auth-gated)
# Scheduler (radio_scheduler engine; auth-gated writes, open reads)
GET  /json/scheduler/profiles           stored VFO profiles
POST /json/scheduler/profiles/capture   capture the live rig state as a profile
POST /json/scheduler/profiles/delete {name}  delete a profile (orphaned schedules disabled)
GET  /json/scheduler/schedules          stored schedules
POST /json/scheduler/schedules/delete {id}   delete a schedule
POST /json/scheduler/schedules/toggle {id,enabled}  enable/disable a schedule
POST /json/scheduler/apply-now {id}     fire one schedule entry immediately
POST /json/scheduler/revert             revert the last apply-now (auth-gated)
POST /json/scheduler/revert/cancel      cancel a pending revert (auth-gated)
```

Two optional hardware additions have full runbooks in **DEPLOY.md** — the
README deliberately stops at what they do:
- **Wireless-head display power** (DEPLOY.md §6): one edge-box GPIO emulates
  the head's physical power-button press, so the web UI toggles the head
  display on/off. Off by default; `RADIO_BRIDGE_POWER_PIN` enables it.
- **Native UART** (DEPLOY.md §7): pin the base to the Pi's built-in
  `/dev/ttyAMA0` instead of a CP210x adapter. Opt-in via
  `RADIO_BRIDGE_BASE_DEVICE`; unset keeps the CP210x path byte-for-byte.

### Web SPA (the UI is the bridge's — this is for rebuilds)

```sh
cd web && npm ci && npm run dev     # dev server, proxies /bridge-api -> bridge
npm run build                       # production bundle in web/dist
```

The SPA talks to the bridge same-origin through a `/bridge-api/` reverse proxy
(nginx in the reference deployment; Vite dev proxy in development). Optional
history plane: point it at a Supabase project via `web/.env` (see
`web/.env.example`) — without it the UI runs fully and the history panel just
shows "not configured".

### APRS (optional)

```sh
python3 aprs_gate.py test              # hardware-free loopback, no modem needed
python3 aprs_gate.py run --no-tnc      # proves APRS-IS login without a modem
```

Set `IGATE_CALL` to **your licensed callsign** (default `N0CALL`) — the APRS-IS
passcode is derived from the callsign by the standard algorithm (implemented
here, verified against known vectors). iGate forwarding is **off by default**;
flip it with `aprs-gate-ctl on|off` (SIGUSR1, no restart). Transport: USB CDC
serial (stable `/dev/tnc3` symlink via `deploy/99-z-tnc3.rules`) or Bluetooth
SPP.

### Persistence (optional)

Apply `db/01_radio_schema.sql` then `db/02_aprs_packets.sql` to any Postgres
(Supabase in the reference build), drop `collector/.env` (from `.env.example`)
in place, and run the two collector daemons. Ingest is epoch-safe: every event
is keyed `(source, boot_id, seq)` where `boot_id` is fresh per process start, so
restarts and re-polls are idempotent by construction.

## Radio prerequisites (HARD REQUIREMENT)
The radio's dimmed-display touch behavior must be set to **Brighten & Action**:

    Menu > Display > Auto Dimmer Setting > Touch Operation (Dimmed)
        -> Brighten & Action      (NOT "Brighten")

With `Brighten`, a press on a dimmed display only wakes it — the actual
function needs a SECOND press. The macros in `macros.json` are written for
**one** first press that both wakes and performs, which is only true under
`Brighten & Action`. Under `Brighten`, the extra wake press would be needed
and the single-press macros would silently no-op on a dimmed display (and the
old double-press workaround breaks the other way: with the screen already lit,
a second MENU press closes the menu it just opened — the root cause of the
intermittent XBAND RPT ON failures). If the radio is re-provisioned or
factory-reset, verify this setting before testing macros.

## Protocol (base↔head display link)

Full evidence and every decoded quirk lives in **[FINDINGS.md](FINDINGS.md)**
(capture data, timing measurements, the direction-correction proof) — this
section is the design overview.

### Physical layer

| | |
|---|---|
| Baud / framing | **38400 8N1**, standard UART polarity |
| Frame | `FE <payload> FD` — `0xFE` start, `0xFD` end |
| Checksum | **none** (see design notes) |
| Link | RJ12 display cable, tapped with two in-line USB-UART adapters |

One direction per adapter; the roles are physical (which unit's TX you're
sitting on), which is why `radio_bridge.py detect` sniffs them at startup
instead of trusting port names.

### Directions and the frame catalog

**Head → base** (this is the *input* side — what emulation writes):

| Frame | Meaning |
|---|---|
| `FE 10 <screen> <code> 00 FD` | button **press** |
| `FE 10 00 00 00 FD` | button **release** |
| `FE 00 00 FD` | idle **poll** — a 10 Hz (100 ms) heartbeat |
| `FE 04 40 <n> FD` | sequence counter, wraps 0–255 per head refresh |
| `FE 22 … FD`, `FE 00 88 …` etc. | state/config frames (non-input) |

**Base → head** (the *display/ack* side):

| Frame | Meaning |
|---|---|
| `FE 00 67 <code> FD` | **press echo/ack** — 3–6 ms after the head's press, `code` matches 1:1 |
| `FE 01 94 <3 ascii> FD` | 3-char status field (e.g. `RPT`, blinks ~1 s in cross-band-repeat mode) |
| `FE 01 … FD` / `FE 03 … FD` / `FE 00 … FD` | **display-buffer chunks** — the real screen content, ASCII |
| `FE 14 <col>` / `FE 15–18 <b>` | glyph/font-table stream (see below — *not* the pixels) |
| `FE 1A <seq> … FD` | GPS pass-through: reassembled `0x01..0x7E` chunks are standard NMEA sentences |

### Design notes

- **No checksum, and that's fine.** The link is a short, shielded, low-noise
  cable and the protocol is *streaming and re-entrant*: a corrupt frame just
  costs one frame. Resync is by scanning for the next `FE`, and the 10 Hz poll
  gives a known-good cadence forever. `parse_frames()` is a small stateful
  `FE…FD` splitter built exactly for mid-stream recovery — it discards to the
  next marker rather than failing.
- **10 Hz idle poll** is the protocol's heartbeat and the bridge's liveness
  signal: "alive" is defined as "a frame within N ms", not a connection state.
- **The `<screen>` byte is part of the key id.** The same `<code>` means
  different things on different screens (e.g. `0x03` = main, `0x06` = Others
  menu, `0x05` = repeater submenu). So `button_map*.json` and `macros.json` key
  presses as `(screen, code)` pairs, not bare codes.
- **Screen text comes from the ASCII buffer, not a pixel stream.** The
  `0x14–0x18` glyph stream is dominated by periodic full-range *font-table
  sweeps* (that's why its byte histogram is uniform) — it is not a 1:1
  char→pixel map. The on-screen characters (menus, callsigns, frequencies like
  `145.545`) reliably appear as plain ASCII inside the `0x01`/`0x03`/`0x00`
  display chunks, so the bridge decodes those into `/json/state` `screen` and
  regex-extracts frequencies. A byte-faithful pixel mirror is intentionally
  *not* the design.
- **Press/echo is the control loop.** Head sends `10 <screen> <code> 00`; base
  answers `00 67 <code>` ~3–6 ms later. The bridge uses that echo to confirm
  injected presses landed, and the loopback test asserts it.
- **Verified tap sequences.** Multi-step operations (e.g. turning repeater mode
  on/off) are recorded as ordered press/release sequences in `macros.json` with
  the capture evidence in FINDINGS.md — the UI replays them verbatim.

> The APRS TNC (KISS modem, `aprs_gate.py`) is a separate 9600-baud serial or
> BT-SPP link — it is not part of this display protocol.

## Testing

```sh
python3 test_bridge_loopback.py   # bridge gate: 21/21 required, no hardware
python3 aprs_gate.py test         # gate loopback: 24 checks, no hardware
python3 test_head_power.py        # power-toggle state machine + GPIO contract (10 tests)
python3 test_head_power_http.py   # /json/power/* endpoints over the real HTTP handler (14 checks)
python3 test_native_uart.py       # /dev/ttyAMA0 parallel path, pty stand-ins (no hardware)
python3 test_head_link.py         # head_link_server + NetPort smoke test (no hardware)
```

All run pure stdlib + pyserial on pty pairs — no radio, no TNC, no network.
CI (`.github/workflows/ci.yml`) runs the gates on every push, plus the web
build and a manifest sanity pass.

## Layout

```
radio_bridge.py          active base/head bridge + head emulation
head_link_server.py      optional 2nd box: streams the head CP210x over TCP (:8901)
aprs_gate.py             APRS iGate daemon (TNC + APRS-IS + station RX ring)
test_*.py                hardware-free gates (bridge, power, native UART, head link)
button_map*.json         verified code → button maps
macros.json              verified tap sequences
FINDINGS.md              protocol reference + hardware evidence
web/                     React SPA (PWA) + /bridge-api proxy config
collector/               persistence daemons (Postgres) + read surface
db/                      `radio` schema migrations
deploy/                  systemd units + udev rules
bin/                     installers + build script + gate control CLI
watchdog/                edge-box link watchdog (EPROTO-wedge auto-repair)
```

## License

MIT — see [LICENSE](LICENSE). Built from a real ID-5100 and a lot of bench time;
take it, use it, break it, and send fixes back.

## Photos

![img-04](media/img-04.jpg)
![img-02](media/img-02.jpg)
![img-05](media/img-05.jpg)
![img-06](media/img-06.jpg)
![img-08](media/img-08.jpg)
