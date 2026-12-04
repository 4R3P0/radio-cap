# ID-5100 base/head display link — protocol findings

The Icom ID-5100 is a two-piece radio: a **base unit** and a **remote head**
joined by an RJ12 serial link. This project taps that link with two in-line
USB-UART adapters (one per direction) and emulates the head by writing
button-press frames to the head-side tap.

Everything below was derived from real captures of a real radio and is gated
by a hardware-free test suite.

## Physical layer

- Baud: **38400 8N1**, standard UART polarity (not inverted).
- Frame: `FE <payload> FD` — `0xFE` start, `0xFD` end. **No checksum.**
- Heartbeat: a 10 Hz idle poll (`FE 00 00 FD`) is the liveness signal.
  "Alive" means "a frame within N ms", not a connection state.
- The link is streaming and re-entrant: a corrupt frame just costs one frame;
  resync is by scanning for the next `FE`.
- **Drain continuously.** A CP210x left unread buffers, then replays in a burst
  (~12 kHz). Poll at ~2 ms.

## Direction model

| Tap | Carries | Role |
|-----|---------|------|
| Head → base | key input (press / release / poll) | what emulation writes |
| Base → head | display + press echoes/acks | what the UI mirrors |

Direction was confirmed by cross-aligning a long capture with a labeled button
log: the input frame leads its echo by ~3 ms, so the side that sends `10`-frames
is the head. The adapters' port names are physical — which unit's TX you sit on
— which is why the bridge sniffs roles at startup instead of trusting `ttyUSBn`.

## Frame catalog

**Head → base** (input side — the emulation target):

| Frame | Meaning |
|-------|---------|
| `FE 10 <screen> <code> 00 FD` | button **press** |
| `FE 10 00 00 00 FD` | button **release** |
| `FE 00 00 FD` | idle **poll** (10 Hz heartbeat) |
| `FE 04 40 <n> FD` | sequence counter, wraps 0–255 per refresh |

**Base → head** (display/ack side):

| Frame | Meaning |
|-------|---------|
| `FE 00 67 <code> FD` | press **echo/ack** — 3–6 ms after the press, `code` matches 1:1 |
| `FE 01 94 <3 ascii> FD` | 3-char status field (e.g. `RPT`, ~1 s blink cadence) |
| `FE 01/03/00 … FD` | **display-buffer chunks** — the real screen text, ASCII |
| `FE 14 <col>` / `FE 15–18 <b>` | glyph/font-table stream (see below — *not* the pixels) |
| `FE 1A <seq> … FD` | GPS pass-through: reassembled chunks are standard NMEA sentences |

## The screen text is in the ASCII buffer

The on-screen characters — frequencies, menus, softkey labels, the memory list
— arrive as **plain ASCII** inside the display-buffer chunks. A byte-faithful
pixel mirror is *not* the design; reading the ASCII path recovers everything
that matters.

Field map (decoded live by `radio_bridge.py` into `/json/state` `screen`):

| cmd/sub | Meaning |
|---------|---------|
| `03 5d` | main VFO frequency line (long variant packs the whole on-change screen) |
| `03 99` | alt VFO frequency line |
| `03 45` | scrolling screen line (zone list, date-time, etc.) |
| `03 46` | 3-column channel/memory list line |
| `01 1c` / `01 1d` | memory-list rows: name + counter |
| (softkey row) | **not a dedicated frame** — see below; it is the tail of a `00 68` full-screen display-buffer chunk |
| `01 94` | blinking 3-char status field (`RPT` / blank) |

- Frequencies are just decimal strings in a chunk — `\b\d{2,3}\.\d{3}\b` against
  the base stream extracts them with no font map.
- **Correction (verified 2026-11-30):** the softkey row is *not* a `FE 01 64 … FD`
  frame — there are zero such frames in any capture. The softkey labels
  (`RPT  MONI` + trailing spaces) sit at the **tail of a large `FE 00 68 <~330 B> FD`
  full-screen display-buffer chunk** that also carries the memory name, index and
  meter fields (capture `bridge_20261128_234236`: 334-byte frame, label region at
  offset ~303). The earlier `01 64` entry was an over-reading of the ASCII runs.
- The `0x14–0x18` glyph stream is a one-shot full-range **font-ROM walk** (a
  self-test), not a live character channel: it sweeps the whole index space in a
  single episode, so its byte histogram is flat by construction. It contributes
  only the font-ROM *ordering*, never the on-screen text.
- `00 55` / `00 57` are free-running 7-segment animation registers, not the
  frequency digits.

## Emulation target

To emulate the head, write press/release frames to the head-side tap:

```
press:   FE 10 <screen> <code> 00 FD
release: FE 10 00 00 00 FD
```

- **The `<screen>` byte is part of the key id.** The same `<code>` means
  different buttons on different screens (e.g. `0x03` = main, `0x06` = Others
  menu, `0x05` = repeater submenu). So the maps in `button_map*.json` and
  `macros.json` key presses as `(screen, code)` pairs, not bare codes.
- Multi-step operations (e.g. turning cross-band repeat on/off) are recorded as
  ordered press/release sequences in `macros.json`; the UI replays them verbatim.

## Dialogs and confirmations

The base uses a `CMD` byte to drive confirm dialogs:

| Frame | Meaning |
|-------|---------|
| `02 AC 03 76` | repeater-**ON** confirm dialog |
| `02 AC 03 77` | repeater-**OFF** confirm dialog |
| `02 AC 00 00` | execute (dialog accepted) |

`0x9b` = YES/OK confirm on the status screen. RPT ON and OFF share the same
confirm code; the entry softkey differs.

## APRS iGate (TNC + APRS-IS)

The APRS side is a separate link, not part of the display protocol:

- **TNC modem** (a Mobilinkd TNC3-class KISS/TNC2 front-end) on a stable USB CDC
  device (`/dev/tnc3` via udev). It streams CRLF-terminated TNC2 monitor lines —
  already-decoded AX.25, no KISS framing to strip.
- **APRS-IS login** is the space form `user CALL[-SSID] pass N vers STR\n` (the
  `=` form is rejected). The accept token is `verified`, and the reply is the
  line *after* the server banner.
- **Passcode** uses the canonical aprsc/hessu algorithm (kKey `0x73e2`, strip
  SSID at `-`, toupper, XOR-pair, mask `0x7fff`), verified against known vectors.
- **iGate switch is off by default.** The gate holds the APRS-IS connection
  always but forwards RF→internet only when enabled, appending `,qAR,<igate>` to
  the path. v1 is RF→IS only; a true IS→RF gate (3rd-party wrap) is not
  implemented.

## Solved vs open

**Solved and verified:**

- Physical layer + framing.
- The exact press/release wire format emulation needs.
- Where screen text lives (the ASCII buffer) and how to extract frequencies.
- Base→head control echo, the status field, and GPS pass-through.
- APRS-IS login + passcode, iGate forward/drop rules, and the RX-history pipeline.
- **Live display injection (2026-11-30):** a well-formed `FE 00 68 … FD`
  full-screen chunk written to the head unit's RX renders on the head **verbatim,
  with no state validation** — a replayed frame captured in RPT mode showed
  `RPT` in slot 1 while the radio was *not* in RPT mode, and an edited label
  (`MONI`→`OPEN`) appeared in place of the original. The head renders whatever
  buffer it last received; it does not cross-check against radio state. This is
  the mechanism behind the on-head COM status indicator design.

**Still open (needs more capture/labeling, not more code):**

- Full mapping of every press code to a physical button (the verified subset is
  in `button_map*.json`).
- A pixel-level screen mirror, if ever wanted (the ASCII path covers number and
  text reading).
