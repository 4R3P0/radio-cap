#!/usr/bin/env python3
"""
radio_bridge.py — ACTIVE SERIAL BRIDGE between the radio's BASE unit and
REMOTE HEAD unit, with head emulation (command injection).

WIRING (one CP2102 per unit; the crossing is done IN SOFTWARE by this program):

  Adapter "base" (sits on the BASE unit):
      RX(3) <-- base unit TX
      TX(2) --> base unit RX
      GND(5) -+
  Adapter "head" (sits on the HEAD unit):
      RX(3) <-- head unit TX
      GND    -+-- common GND
      TX(2) --> head unit RX

  The factory base-TX->head-RX and head-TX->base-RX wires are cut; each
  unit keeps its own dedicated TX line (no sharing, no contention).

  Software crossing:
      bytes read on the base adapter (base unit is talking)
          -> written to the HEAD adapter  (head unit receives them)
      bytes read on the head adapter (head unit is talking)
          -> written to the BASE adapter  (base unit receives them)
      injection (emulate the head)
          -> written to the BASE adapter, interleaved with the mirrored
             head traffic, after an idle-gap wait on the head TX.

  Result: an electrically clean 2-node UART link where both factory units
  stay fully functional, and this program sits in the middle as the wire.

Features:
  * both-direction real-time mirror (raw bytes, stream-continuous),
  * frame scan: RPT status, frequencies, softkey text, poll/key counts,
  * injection as the head: single press (code+screen), raw frames, and
    verified tap-sequence macros from macros.json (XBAND RPT ON/OFF),
  * both-direction jsonl capture (same format as earlier captures), with
    injected bytes recorded into the base-side file (what the base got),
  * auto-detection of which port is the base adapter vs head adapter,
  * web UI + JSON API on port 8891.

Protocol reference (verified against captures; see FINDINGS.md):
  head->base:  press FE 10 <screen> <code> 00 FD ; release FE 10 00 00 00 FD
               poll  FE 00 00 FD @10 Hz
  base->head:  00 67 <code> echo ; 01 94 <3ch> RPT blink ; 02 AC 03 76/77
               dialogs ; 02 AC 00 00 execute ; 00 E1 telemetry ~17 Hz ;
               04 40 seq ; 01 64 softkey-row text ; display buffers with
               ASCII frequencies.

Usage (on the edge box that owns the serial taps):
  python3 radio_bridge.py detect [ports...]
  python3 radio_bridge.py run --port-base /dev/ttyUSB0 --port-head /dev/ttyUSB1
  python3 radio_bridge.py run --auto [--capture]
"""
import argparse, ctypes, fcntl, json, os, re, socket, shutil, subprocess, sys, threading, time, uuid
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    import serial
except ImportError:
    sys.exit("pyserial required: pip3 install pyserial")

import base64, hashlib, hmac as _hmac
import radio_scheduler as rs
from datetime import datetime as _sched_dt   # scheduler: next_fire computation


def _load_env_file(path):
    """Tiny KEY=value reader for the git-ignored ~/.radio-bridge.env."""
    try:
        for line in open(path):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())
    except Exception:
        pass


# ---- Supabase JWT auth for the CONTROL endpoints (press/inject/macro/capture)
# Read endpoints stay open (telemetry, the edge box's local panel). The HMAC secret is the
# shared Supabase jwt secret (RADIO_BRIDGE_JWT_SECRET env or .env file), so
# validation is local — no per-request network hop to GoTrue.
# RADIO_BRIDGE_AUTH=off disables the gate (loopback test / lab use)
_load_env_file(os.path.expanduser("~/.radio-bridge.env"))
JWT_SECRET = os.environ.get("RADIO_BRIDGE_JWT_SECRET", "")
AUTH_ENABLED = os.environ.get("RADIO_BRIDGE_AUTH", "on").lower() in ("on", "1", "true")


def _b64url_json(seg):
    pad = "=" * (-len(seg) % 4)
    return json.loads(base64.urlsafe_b64decode(seg + pad))


def verify_supabase_jwt(token):
    """Validate a Supabase HS256 session JWT.

    Returns (role, email) on success, None on any failure.
    Accepts `authenticated` and `service_role` (the two login-capable
    roles); anon is rejected -- the radio control surface is auth-gated.
    """
    if not JWT_SECRET:
        return None
    try:
        header, payload, sig = token.split(".")
    except ValueError:
        return None
    try:
        hdr = _b64url_json(header)
    except Exception:
        return None
    if hdr.get("alg") != "HS256":
        return None
    expected = _hmac.new(JWT_SECRET.encode(),
                         (header + "." + payload).encode(), hashlib.sha256).digest()
    try:
        given = base64.urlsafe_b64decode(sig + "=" * (-len(sig) % 4))
    except Exception:
        return None
    if not _hmac.compare_digest(expected, given):
        return None
    try:
        cl = _b64url_json(payload)
    except Exception:
        return None
    if cl.get("role") not in ("authenticated", "service_role"):
        return None
    exp = cl.get("exp")
    if exp is not None and exp < time.time():
        return None
    sub = cl.get("sub") or ""
    return cl.get("role"), (sub if sub.isdigit() else cl.get("email", ""))

SOH, EOH = 0xFE, 0xFD
BAUD = 38400
HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_PORTS = ["/dev/ttyUSB0", "/dev/ttyUSB1"]
# Stable identity of the CI-V FTDI (rigctld's single owner of it). It is NOT
# a head/base tap, so auto-detect must never sniff it — and the two CP2102
# taps can land on ANY ttyUSBx, so the candidate list is built by
# enumeration, never hardcoding a pair.
CIV_NODE_BYID = os.environ.get("RADIO_BRIDGE_CIV_NODE",
                              "/dev/serial/by-id/usb-FTDI_FT232R_USB_UART_<SERIAL>-if00-port0")
# Durable role memory: maps each tap's STABLE USB physical port (leaf) to its
# role. The ttyUSBx number re-rolls on every USB re-enumberation (both CP210x
# clones share serial 0001 and the hub flaps), so the number is NOT identity;
# the physical hub port is. Persisting role<->leaf here is what stops base/
# head silently swapping after a rename (the "XBAND RPT button stopped working"
# fault, 2026-11-06) and lets a boot pick the right roles even when the radio
# is off and sniff can't classify.
ROLE_FILE = os.path.join(HERE, "port_roles.json")


def usb_leaf_id(node):
    """Stable USB physical port (e.g. 'usb1/1-1.1') for a /dev/ttyUSB* node,
    read from sysfs. The ttyUSBx NUMBER re-rolls on every USB re-enumeration
    (both CP210x clones share serial 0001, and the hub flaps), so the number is
    not a stable identity — the physical hub port is. Returns None for
    non-USB nodes (the pty pairs in the loopback test), so callers treat that
    port by its fixed path instead of following a leaf."""
    try:
        import re as _re
        dev = os.path.realpath(
            os.path.join("/sys/class/tty", os.path.basename(node), "device"))
    except OSError:
        return None
    m = _re.search(r"/usb(\d+)", dev)
    if not m:
        return None
    tokens = _re.findall(r"/\d+-\d+(?:\.\d+)*", dev)
    if not tokens:
        return None
    return "usb%s/%s" % (m.group(1), tokens[-1].lstrip("/"))


def find_node_for_leaf(leaf):
    """The current /dev/ttyUSB* node backing `leaf`, or None if it is gone.
    Used to (re)resolve a role's ttyUSBx name after a re-enumeration renames
    it. Returns None for an empty/falsy leaf (pty loopback)."""
    if not leaf:
        return None
    import glob
    for p in sorted(glob.glob("/dev/ttyUSB*")):
        if usb_leaf_id(p) == leaf:
            return p
    return None


def load_role_map():
    """role->leaf persistence. Returns {role: leaf} or {} if absent/corrupt.
    Never fatal: a bad file just means 'no memory', and sniff re-establishes it."""
    try:
        d = json.load(open(ROLE_FILE))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def save_role_map(m):
    """Persist {role: leaf}. Only writes when there is at least one real USB
    leaf (pty loopback has none and must not create the file). Best-effort."""
    if not any(v for v in m.values()):
        return
    try:
        open(ROLE_FILE, "w").write(json.dumps(m, indent=2) + "\n")
    except Exception:
        pass


def discover_serial_ports():
    """All candidate head/base tap nodes, sorted.

    The ttyUSBx numbering re-rolls on every USB re-enumeration — a plain
    reboot re-orders the adapters (2026-11-04: they landed on ttyUSB1/2 and
    ttyUSB0 did not exist at all), so a hardcoded pair is a landmine.
    Enumerate everything and drop the CI-V FTDI by its stable by-id identity
    (it is owned by rigctld and carries no head/base link traffic)."""
    import glob
    ftdi = os.path.realpath(CIV_NODE_BYID) if os.path.exists(CIV_NODE_BYID) else None
    out = []
    for p in sorted(glob.glob("/dev/ttyUSB*")):
        if ftdi and os.path.realpath(p) == ftdi:
            continue
        out.append(p)
    return out
LISTEN_PORT = int(os.environ.get("RADIO_BRIDGE_LISTEN_PORT", "8891") or 8891)
MAP_FILE = os.path.join(HERE, "button_map.json")
MACRO_FILE = os.path.join(HERE, "macros.json")
CAP_BASE = os.path.join(HERE, "captures")

FREQ_RE = re.compile(rb"(\d{2,3}\.\d{3})")
FREQ_RE_STR = re.compile(r"\b\d{2,3}\.\d{3}\b")
# date-time as shown on the clock screen / packed freq frame. The base
# scatters 0f blanks inside the field (verified: "2  1/ 8/172:37:56" ==
# screen "21/8/17 2:37:56"), so match on the whitespace-stripped form.
DT_COMPACT_RE = re.compile(r"\d{1,2}/\d{1,2}/\d{2}\d{1,2}:\d{2}:\d{2}")


def frame(payload):
    return bytes([SOH]) + bytes(payload) + bytes([EOH])


def press_frame(code, screen=0x03):
    return frame(bytes([0x10, screen & 0xFF, code & 0xFF, 0x00]))


def release_frame():
    return frame(bytes([0x10, 0x00, 0x00, 0x00]))


def load_map():
    try:
        return json.load(open(MAP_FILE))
    except Exception:
        return {}


def load_macros():
    try:
        return json.load(open(MACRO_FILE))
    except Exception:
        return {}


# ---------------------------------------------------------------- scanning
def ascii_runs(b, minlen=3):
    out, cur = [], ""
    for c in b:
        if 32 <= c < 127:
            cur += chr(c)
        else:
            if len(cur) >= minlen:
                out.append(cur)
            cur = ""
    if len(cur) >= minlen:
        out.append(cur)
    return out


def asc(b):
    """Bytes -> printable string (non-printable -> space)."""
    return "".join((chr(x) if 32 <= x < 127 else " ") for x in b)


def _split_mem_line(line):
    """Split a memory-channel line into (name, idx).

    Both the 00/99 dial-step handler and the 00/90 V/M-state handler receive
    an ASCII run of the form "<name>   <idx>" where <idx> is a zero-padded
    2-4 digit memory index. A name part WITH a letter is the held name; an
    index-only run (no letter) is the VFO condition. Returns (name, idx) with
    either possibly None/empty — the caller decides what each case means.
    """
    parts = line.rsplit(None, 1)
    if len(parts) == 2 and re.fullmatch(r"0*\d{2,4}", parts[1]):
        return parts[0].strip(), int(parts[1])
    return line, None


def datetime_clean(text):
    """Collapse a 0f-blank-scattered date-time field to its on-screen form.
    The base sends the datetime with 0f blanks INSIDE the digit fields
    (verified bytes: '2  1/ 8/172:37:56' == the screen's '21/8/17 2:37:56'),
    so stripping whitespace then anchoring on the D/M/YY + HH:MM:SS tokens
    reconstructs the shown value. Returns the text unchanged if no
    date-time pattern matches (it isn't a datetime field)."""
    compact = re.sub(r"\s+", "", text)
    m = re.search(r"(\d{1,2}/\d{1,2}/\d{2})(\d{1,2}:\d{2}:\d{2})", compact)
    if m:
        return "%s %s" % (m.group(1), m.group(2))
    return text.strip()


def decode_base_fields(ctx, pl, now):
    """Decode base->head display frames into the structured ctx['screen'].
    Every branch is grounded in a frame observed in the captures; unknown
    sub-frames are ignored (never guessed). Field semantics were each
    verified against capture content (see FINDINGS.md):

      03/5d  main freq line "145.545 FM-N  : 2"; long variant packs the
             on-change full screen: main, then 0x00 pad, then the date-time
             "21/8/17 2:38:27" (blanks as 0f), spaces, then the alt line.
      03/99  alt freq line (same format).
      00/68  full-screen display buffer (330-byte body), sent on change.
             Fixed-layout: memory-channel name in ASCII at body[62:78]
             (all 0x00 in VFO mode), memory index at body[78:84] (holds a
             value in BOTH modes — e.g. "004" — so it is NOT the memory
             indicator; only the non-blank name zone is). Softkey labels
             ride the tail (body[288+]). Verified against the 1031/1031/
             1103 captures (named: "<memory name>", ...) and
             the 1103/1106 VFO frames (0x00 name zone).
      00/99  COMPACT memory-channel line, fired by the base on EVERY
             main-dial step while parked on a memory. Binary preamble then
             ASCII "name   <n>" (2-3 digit memory index). This is the name
             source that actually tracks live dial steps — 00/68 does NOT
             retransmit on a dial step (only on bigger screen changes),
             which is why relying on 00/68 alone left the held name stale
             until the next full-screen update. Verified bridge_20261107_
             153513: dial DOWN -> 00/99 "<name> 003", dial UP ->
             00/99 "<name> 004".
      00/90  V/M channel-line STATE frame, 83-byte body, fired on EVERY
             V/M softkey toggle (VFO <-> named memory). ASCII run
             "name   <idx>" in memory mode, "<idx>   " (index only, no
             name) in VFO mode. The V/M toggle sends NO 00/68 and NO
             00/99, so this is the only frame that keeps the held name
             fresh across a V/M flip — drives the web head's big line
             (memory name vs manual freq) and the V/M chip's green side.
             Verified against a labeled capture: VFO frame index-only
             "005", MEM frame "<memory name>  005".
      03/45  a scrolling screen line — content depends on the visible
             screen (clock, zone list, ...). Collected into the 'lines' ring.
      03/46  3-column memory/channel list line (city, callsign, name).
      01/1c  01/1d  memory-list row (name + counter, ASCII at row end).
      01/64  softkey row, ASCII "dF-1 V/M CALL MW SCAN MONI".
      01/94  blinking 3-char status field "RPT" / "   ".

    NOT decoded (verified to be meters/animation, not content):
      00/55 00/57 7-seg animation register; 00/94 00/6d 7-seg date/digit
      fields (segment-encoded, no reliable digit map beyond the freqs that
      03/5d already gives us as ASCII); 0x14-0x18 one-shot font-ROM walk.
    """
    sc = ctx["screen"]
    if len(pl) < 4:
        return
    c, sub = pl[0], pl[1]
    body = pl[2:]

    def line_ring(key, text):
        """Latest-N scrolling screen lines, deduped on (src, text)."""
        ring = sc.setdefault("lines", [])
        for e in ring:
            if e["src"] == key and e["text"] == text:
                e["ts"] = now
                return
        ring.append({"src": key, "text": text, "ts": now})
        if len(ring) > 10:
            del ring[:len(ring) - 10]
        sc["ts_lines"] = now

    if c == 0x03 and sub == 0x5d:
        # split the packed frame on 0x00 runs; each non-blank section is a
        # screen line (short frames have exactly one section)
        sections = [s for s in re.split(rb"\x00+", body) if s.strip()]
        if not sections:
            return
        txt = asc(sections[0]).strip()
        if txt:
            sc["main_freq_line"] = txt
            sc["ts_main"] = now
        if len(sections) > 1:
            # packed frame: section 2 holds datetime + alt freq line. There
            # is no 0x00 between them (only spaces) — anchor on the alt
            # frequency (the only freq-looking token after the datetime).
            rest = asc(sections[1])
            m = FREQ_RE_STR.search(rest)
            if m:
                dt = rest[:m.start()].strip()
                alt = rest[m.start():].strip()
                if dt:
                    sc["datetime_line"] = datetime_clean(dt)
                    sc["ts_dt"] = now
                if alt:
                    sc["alt_freq_line"] = alt
                    sc["ts_alt"] = now
            else:
                dt = rest.strip()
                if dt:
                    sc["datetime_line"] = datetime_clean(dt)
                    sc["ts_dt"] = now
    elif c == 0x03 and sub == 0x99:
        txt = asc(body).strip()
        if txt:
            sc["alt_freq_line"] = txt
            sc["ts_alt"] = now
    elif c == 0x00 and sub == 0x68:
        # full-screen display buffer — the memory-channel name is the ONLY
        # field that differs between a memory and a VFO screen (byte diff
        # of named vs VFO frames: name zone body[62:78] is ASCII in memory
        # mode, all 0x00 in VFO mode). The frames are sent on change, so a
        # blank-zone frame must CLEAR the held name, not leave it stale —
        # the UI falls back to the freq display when it is gone.
        if len(body) >= 84:
            zone = body[62:78]
            name = "".join(chr(x) if 32 <= x < 127 else " " for x in zone).strip()
            if name:
                sc["mem_name"] = name
                idx = asc(body[78:84]).strip()
                m = re.search(r"0*(\d+)", idx)
                if m:
                    sc["mem_index"] = int(m.group(1))
            else:
                sc.pop("mem_name", None)
                sc.pop("mem_index", None)
            sc["ts_mem_name"] = now
    elif c == 0x00 and sub == 0x99:
        # compact memory-channel line — the base fires it on EVERY main-dial
        # step while parked on a memory (00/68 does NOT retransmit on a dial
        # step, so this is what keeps the name tracking the live dial). Body
        # is a binary preamble + one ASCII run "name   <idx>" where <idx> is
        # the zero-padded 2-3 digit memory index. Longest ASCII run = that
        # line. A VFO-mode dial step would send a FREQ line in this slot
        # ("145.550 FM-N ...") instead — reject anything with a
        # ddd.ddd frequency pattern (memory names never carry one), and
        # require the trailing index to be zero-padded (a bare single digit
        # is the freq line's VFO label, not a memory index).
        runs = ascii_runs(body)
        if runs:
            line = max(runs, key=len).strip()
            # A freq dial line in this slot ("145.550 FM-N  2") would otherwise
            # pass the letter check (the "FM-N"/"AM-N" mode tag) and be mis-set
            # as a name; a memory name never carries a ddd.ddd freq pattern, so
            # reject on that (boundary-free so glued or spaced forms both match).
            if re.search(r"\d{2,3}\.\d{3}", line):
                return
            name, idx = _split_mem_line(line)
            if name and re.search(r"[A-Za-z]", name):
                sc["mem_name"] = name
                if idx is not None:
                    sc["mem_index"] = idx
                sc["ts_mem_name"] = now
    elif c == 0x00 and sub == 0x90:
        # V/M channel-line STATE frame — fired by the base on EVERY V/M
        # softkey toggle (VFO <-> named memory). 83-byte body = binary
        # preamble + one ASCII run: "name   <idx>" in MEMORY mode, or just
        # "<idx>   " (index digits, NO name) in VFO mode. This is the
        # authoritative V/M state that the 00/68 (full screen) and 00/99
        # (dial step) handlers do NOT cover — a V/M toggle sends neither of
        # those, so without 00/90 the held name would go stale the instant
        # the operator flips V<->M (the big line + the V/M chip would not
        # repick the memory name vs the manual frequency). Verified
        # bridge_20261107_190823 'V/M' @19:08:23: VFO frame name zone
        # index-only "005", MEM frame name zone "<memory name>  005" (the
        # index digits sit in the same tail in both). Longest ASCII run =
        # the line; split off the trailing zero-padded index; a name part
        # WITH a letter sets the held name, an index-ONLY run has no letter
        # -> that IS the VFO condition, so clear it (the UI falls back to
        # the frequency display when mem_name is gone).
        runs = ascii_runs(body)
        if runs:
            line = max(runs, key=len).strip()
            name, idx = _split_mem_line(line)
            if name and re.search(r"[A-Za-z]", name):
                sc["mem_name"] = name
                if idx is not None:
                    sc["mem_index"] = idx
            else:
                # index-only run = VFO mode (no named memory up) — clear the
                # held name so the big line reverts to the manual frequency.
                sc.pop("mem_name", None)
                sc.pop("mem_index", None)
            sc["ts_mem_name"] = now
    elif c == 0x01 and sub == 0x64:
        txt = asc(body).strip()
        if txt:
            toks = txt.split()
            if toks:
                sc["softkeys"] = toks
                sc["ts_soft"] = now
    elif c == 0x01 and sub == 0x94:
        sc["status_blink"] = asc(body).strip()
        sc["ts_status"] = now
    elif c == 0x01 and sub in (0x1c, 0x1d):
        # memory-list row: binary preamble (glyph indices) + ASCII
        # "name   counter". Take the longest ASCII run = the row text.
        runs = ascii_runs(body)
        if runs:
            text = max(runs, key=len).strip()
            if len(text) > 3:
                sc.setdefault("mem_lines", {})[sub] = text
                sc["ts_mem"] = now
    elif c == 0x03 and sub == 0x45:
        # scrolling screen line — content depends on the visible screen
        # (zone list, ...); when the clock screen is up this carries the
        # date-time "21/8/17 2:37:56" (0f blanks), which also promotes to
        # the dedicated datetime field
        text = asc(body).strip()
        if text:
            line_ring("1c", text)
            if DT_COMPACT_RE.search(re.sub(r"\s+", "", text)):
                sc["datetime_line"] = datetime_clean(text)
                sc["ts_dt"] = now
    elif c == 0x03 and sub == 0x46:
        # 3-column memory/channel list line (city, callsign, name)
        text = asc(body).strip()
        if len(text) > 3:
            line_ring("1d", text)


def _screen_for_json(ctx, now):
    """Return the decoded screen with per-field age in seconds, so the UI
    can show how fresh each line is. Fields are sent ON CHANGE and then held
    (min to hrs on a stable display), so they are never dropped by age —
    the bridge only ever has what the radio last told it."""
    sc = ctx.get("screen") or {}
    out = {}
    for k, ts in (("main_freq_line", "ts_main"),
                  ("alt_freq_line", "ts_alt"),
                  ("datetime_line", "ts_dt"),
                  ("softkeys", "ts_soft"),
                  ("status_blink", "ts_status")):
        if k in sc:
            out[k] = sc[k]
            t = sc.get(ts)
            if t is not None:
                out[k + "_age_s"] = round(now - t, 1)
    # memory-channel name (00/68 name zone): present only while the radio is
    # parked on a named memory — a blank-zone frame removes it from ctx, so
    # absence in the JSON IS the VFO condition the UI falls back on.
    if "mem_name" in sc:
        out["mem_name"] = sc["mem_name"]
        if "mem_index" in sc:
            out["mem_index"] = sc["mem_index"]
        t = sc.get("ts_mem_name")
        if t is not None:
            out["mem_name_age_s"] = round(now - t, 1)
    lines = sc.get("mem_lines")
    if lines:
        out["mem_lines"] = list(lines.values())
        t = sc.get("ts_mem")
        if t is not None:
            out["mem_lines_age_s"] = round(now - t, 1)
    lines = sc.get("lines")
    if lines:
        out["lines"] = [{"src": e["src"], "text": e["text"],
                         "age_s": round(now - e["ts"], 1)}
                        for e in lines]
        out["lines_age_s"] = round(now - sc.get("ts_lines", now), 1)
    return out


def parse_frames(buf):
    """Stateful FE..FD splitter over a bytearray. Yields (payload, end_idx)."""
    i = 0
    while i < len(buf) - 3:
        if buf[i] == SOH:
            j = buf.find(EOH, i + 1)
            if j == -1:
                break
            yield bytes(buf[i + 1:j]), j
            i = j + 1
        else:
            i += 1


def extract_frames(data):
    """One-shot: all (payload, end_idx) frames inside a byte string."""
    return list(parse_frames(bytearray(data)))


# ---------------------------------------------------------------- context
def make_context():
    return {
        "status_line": "", "status_hex": "", "last_status_t": 0.0,
        "last_rpt_lit_t": 0.0, "freqs": [], "text": [], "log": [],
        "screen": {},   # decoded base->head display fields (see decode_base_fields)
    }


PRESS_LOG = {"next": 1, "events": []}

# Which VFO (A = Main / B = Sub) the radio has ACTIVE right now. CI-V cannot
# read it on the 3071 backend (get_vfo = "Feature not available", probed
# 2026-11-04 live), so the bridge tracks it from the two sources that can
# change it: the captured A/B head-button macros this bridge injects
# (macros.json "VFO A" / "VFO B") and the operator's own presses of the
# physical A/B head buttons (same (screen, code) identities, from the
# annotated capture bridge_20261103_205551 'SWITCH TO VFO B'). The SPA's
# A/B switch chip paints from /json/state "active_vfo" and thus follows
# both the web UI and the physical head.
PHYSICAL_VFO_KEYS = {
    (0x01, 0x06): "B",    # physical B button press (scr 01, code 06)
    (0x02, 0x05): "A",    # physical A button press (scr 02, code 05; the
                          # scr 01 code 05 bounce ghost maps to the same
                          # button but is not tracked on its own)
}
ACTIVE_VFO = {"vfo": None}   # "A" | "B" | None (unknown since bridge start)  # type: dict


def _track_vfo(screen, code, vfo):
    """Record an active-VFO change (injected macro or physical press)."""
    if vfo in ("A", "B"):
        ACTIVE_VFO["vfo"] = vfo
PRESS_LOG_LOCK = threading.Lock()

# Fresh per process start: the persistence layer keys events on
# (source, boot_id, seq), so a bridge restart is a new epoch, never a gap.
BOOT_ID = str(uuid.uuid4())   # str: kept JSON-serializable for /json endpoints


def _log_event(ev):
    with PRESS_LOG_LOCK:
        seq = PRESS_LOG.get("next", 1)
        ev["seq"] = seq
        ev["ts"] = time.time()
        ev["boot_id"] = BOOT_ID
        PRESS_LOG["events"].append(ev)
        PRESS_LOG["next"] = seq + 1
        PRESS_LOG["events"] = PRESS_LOG["events"][-200:]


def ctx_head_event(ctx, ev):
    if (ev.get("kind") == "key" and not ev.get("release")
            and not ev.get("injected") and ev.get("code") is not None):
        _track_vfo(ev.get("screen"), ev.get("code"),
                   PHYSICAL_VFO_KEYS.get((ev.get("screen"), ev.get("code"))))
        _log_event({
            "wall": ev["t"], "code": ev["code"], "hex": ev["hex"],
            "screen": ev["screen"],
            "name": load_map().get(ev["hex"], {}).get("name", ""),
            "injected": False, "source": "head-tap",
        })


def ctx_base_event(ctx, ev):
    if ev.get("kind") == "cmd":
        _log_event({
            "wall": ev["t"], "kind": "base-cmd", "cmd": ev["cmd"],
            "desc": ev.get("desc", ""), "injected": False, "source": "base",
        })


# ---------------------------------------------------------------- stats
class Stats:
    def __init__(self):
        self.t0 = time.monotonic()
        self.rx_bytes = {"base": 0, "head": 0}
        self.tx_bytes = {"base": 0, "head": 0}
        self.frames = {"base": 0, "head": 0}
        self.polls = 0
        self.keys = 0
        self.injects = 0
        self.up = {"base": False, "head": False}
        self.err = {"base": "", "head": ""}
        self.sample = deque()   # (t, side, n)  rx bytes

    def add_rate(self, side, n):
        now = time.monotonic()
        self.sample.append((now, side, n))
        while self.sample and now - self.sample[0][0] > 5:
            self.sample.popleft()

    def rate(self, side):
        now = time.monotonic()
        return sum(n for t, s, n in self.sample if s == side and now - t <= 5) / 5.0


# ---------------------------------------------------------------- head status
# On-head link-health indicators. Gated OFF
# by default; RADIO_BRIDGE_HEAD_STATUS=on enables in-transit label surgery on
# the base->head display chunks (Half A). The pure functions below are the
# only logic in the feature — anything they don't fully understand is
# returned byte-identical, so a bug here can never corrupt the radio's
# display (worst case: the slots stay blank).
#
# Design (rev 6, 2026-12-01): a single label BLINKS in ONE softkey slot only —
# exactly like the RPT indicator. By default it occupies the LAST slot
# (HEAD_STATUS_SLOT_IDX = LABEL_SLOTS-1, i.e. "slot 6" on the head) so it sits
# out of the way of the primary function keys; set HEAD_STATUS_SLOT_IDX to 0
# for the original first-slot position. Every HEAD_STATUS_BLINK_S seconds that
# slot alternates between the radio's own label and our text (default "COM");
# all other slots are NEVER touched, so the rest of the row stays intact.
# Because the surgery is in-transit, the "original" is always the incoming
# chunk itself — no stored state, no race with live screen updates. The label,
# blink period and slot index are configurable; the feature is OFF unless
# RADIO_BRIDGE_HEAD_STATUS=on.
HEAD_STATUS_ENABLED = os.environ.get("RADIO_BRIDGE_HEAD_STATUS", "off").lower() in ("on", "1", "true")
# 5 == LABEL_SLOT_W (defined below); a longer label is truncated to one slot.
HEAD_STATUS_LABEL = (os.environ.get("RADIO_BRIDGE_HEAD_STATUS_LABEL", "COM") or "COM").strip()[:5]
try:
    HEAD_STATUS_BLINK_S = float(os.environ.get("RADIO_BRIDGE_HEAD_STATUS_BLINK_S", "1") or 1)
except ValueError:
    HEAD_STATUS_BLINK_S = 1.0
if HEAD_STATUS_BLINK_S < 0.2:
    HEAD_STATUS_BLINK_S = 0.2
# Pause the whole indicator (both Half A in-transit surgery AND Half B forced
# repaints) while the operator is using the radio: any head->base input frame
# (button press, knob turn, menu nav — anything that is not the 10 Hz idle
# poll) arms a HEAD_STATUS_PAUSE_S countdown. The forced repaints fight the
# base's own repaints while the dial is turning (frequency jumps around), so
# the indicator must stand down during active use and resume on its own after
# HEAD_STATUS_PAUSE_S of no head input.
HEAD_STATUS_PAUSE_S = 30.0

# The softkey label row is a fixed grid of 6 slots x 5 chars at the tail of
# the main-screen `FE 00 68 <332> FD` full-screen chunk (334 bytes total):
#   slot n occupies [LABEL_GRID_OFF + 5n : LABEL_GRID_OFF + 5n + 5]
# Verified against 19 captured chunks (2026-12-01): the main VFO screen fills
# all six slots (`F-1  V/M  CALL MW   SCAN MONI`), RPT mode leaves slots 3-6
# blank (`RPT  MONI                     `). A trailing space follows the grid.
LABEL_GRID_OFF = 303
LABEL_SLOTS = 6
LABEL_SLOT_W = 5
# Total length of the main-screen full-screen chunk (`FE 00 68 <332> FD`).
# This is the only screen whose softkey grid we have fully tabulated, so it
# doubles as the "verified main screen" gate for features that depend on a
# known slot->function mapping (e.g. the inverted blink).
MAIN_SCREEN_CHUNK_LEN = 334
# Which softkey slot the blinking label occupies (0-indexed). Default is the
# LAST slot (index LABEL_SLOTS-1 = "slot 6" on the head) so it sits out of the
# way of the primary function keys; set to 0 for the original first-slot
# position. The label is always padded/truncated to LABEL_SLOT_W.
HEAD_STATUS_SLOT_IDX = LABEL_SLOTS - 1

# Inverted (light-on-dark) blink, matching the RPT flash aesthetic. The head
# inverts a softkey when it receives `FE 00 67 <code> FD` with a non-zero code
# and clears it on `FE 00 67 00 FD` (verified from captures: a MONI press makes
# the base send fe006717fd, release sends fe006700fd — and NO display chunk, so
# the head inverts its existing screen in place). The code is FUNCTION-coded,
# not position-coded: 0x17 = MONI, which occupies slot 6 on the main VFO screen
# — exactly our default status slot. We only emit the inversion when the stored
# screen is a verified main-screen chunk (334 bytes), so a parked menu/list
# screen never lights a stray softkey whose function isn't in our slot.
# Gated off with RADIO_BRIDGE_HEAD_STATUS_INVERT=off; the code is overridable in
# case the status slot ever moves to a different function.
HEAD_STATUS_INVERT = os.environ.get("RADIO_BRIDGE_HEAD_STATUS_INVERT", "on").lower() in ("on", "1", "true")
try:
    HEAD_STATUS_INVERT_CODE = int(os.environ.get("RADIO_BRIDGE_HEAD_STATUS_INVERT_CODE", "0x17"), 0) & 0xFF
except ValueError:
    HEAD_STATUS_INVERT_CODE = 0x17
# The softkey FUNCTION whose code we know, as it appears in the label grid.
# The inversion is only emitted when this function occupies the status slot —
# on other screens (e.g. RPT mode, where MONI sits in slot 2) the same code
# would light a DIFFERENT slot than our text, so we skip the inversion and
# fall back to plain text blinking.
HEAD_STATUS_INVERT_LABEL = os.environ.get("RADIO_BRIDGE_HEAD_STATUS_INVERT_LABEL", "MONI").strip() or "MONI"


def _label_grid_off(chunk):
    """Offset of the 6-slot label grid inside a display chunk, or None.

    The 334-byte main-screen chunk uses the verified fixed offset. Other
    chunk lengths (menu/list screens — to be tabulated in spike step 4) fall
    back to content search: the grid is the last run of printable-ASCII-plus-
    spaces that is at least one full grid long and sits in the chunk tail.
    None => 'don't understand this chunk' => caller passes it through."""
    if len(chunk) == MAIN_SCREEN_CHUNK_LEN:
        return LABEL_GRID_OFF
    grid = LABEL_SLOTS * LABEL_SLOT_W          # 30 bytes
    lo = max(0, len(chunk) - grid - 16)        # the grid lives at the tail
    for off in range(len(chunk) - grid, lo - 1, -1):
        seg = chunk[off:off + grid]
        if all(b == 0x20 or 0x30 <= b < 0x7f for b in seg):
            # require at least one non-space (an all-space tail is not a row)
            if any(b != 0x20 for b in seg):
                return off
    return None


def head_status_phase(now=None):
    """Blink phase: 1 = show our label in the status slot, 0 = show the radio's own.

    First half of each HEAD_STATUS_BLINK_S window shows the label (the point
    of the feature), second half restores the radio's own row. `now` is
    injectable for tests; defaults to time.monotonic()."""
    t = time.monotonic() if now is None else float(now)
    return 1 if (t % HEAD_STATUS_BLINK_S) < (HEAD_STATUS_BLINK_S / 2.0) else 0


def surgery_display_chunk(chunk, label, show_status=True):
    """Blink a single label into the status slot of a display chunk's softkey row.

    Pure and total: returns the input byte-identical unless `chunk` is a
    well-formed `FE 00 68 … FD` frame whose label grid we can locate AND
    show_status is true AND label is non-empty. Exactly ONE slot is written —
    HEAD_STATUS_SLOT_IDX (default: the last slot), padded to LABEL_SLOT_W (a
    longer label was already truncated at config time); every other slot keeps
    whatever the radio sent. show_status=False (blink off-phase) or an empty
    label returns the chunk untouched."""
    if not label or not show_status:
        return chunk
    if not isinstance(chunk, (bytes, bytearray)) or len(chunk) < 8:
        return chunk
    if chunk[0] != SOH or chunk[-1] != EOH or chunk[1:3] != b"\x00\x68":
        return chunk
    off = _label_grid_off(bytes(chunk))
    if off is None:
        return chunk
    slot = off + HEAD_STATUS_SLOT_IDX * LABEL_SLOT_W
    if slot + LABEL_SLOT_W > len(chunk) - 1:      # keep the trailing byte
        return chunk
    out = bytearray(chunk)
    out[slot:slot + LABEL_SLOT_W] = (label[:LABEL_SLOT_W].ljust(LABEL_SLOT_W)).encode("ascii", "replace")
    return bytes(out)


def apply_head_status(data, now=None):
    """Half A pump hook: blink the label into slot 0 of every complete display
    chunk in `data` while the blink phase shows it.

    Runs on the base->head path only, BEFORE dst.write and capture (captures
    must record what the head actually saw). Returns data unchanged when the
    feature is off, the blink is in its original-label half, or no chunk was
    modified — zero diff for the common case. Incomplete trailing bytes (a
    chunk still arriving) are passed through untouched."""
    if not head_status_active():
        return data
    if head_status_paused(now):
        return data
    if head_status_phase(now) != 1:
        return data
    data = bytes(data)
    out = bytearray()
    i = 0
    changed = False
    while True:
        s = data.find(b"\xfe\x00\x68", i)
        if s < 0:
            out += data[i:]
            break
        e = data.find(b"\xfd", s + 1)
        if e < 0:
            out += data[s:]                          # incomplete — forward as-is
            break
        frame = data[s:e + 1]
        new = surgery_display_chunk(frame, HEAD_STATUS_LABEL, show_status=True)
        if new != frame:
            changed = True
        out += new
        i = e + 1
    return bytes(out) if changed else data


# Half B state: the last ORIGINAL base->head display chunk (pre-surgery) so a
# silence self-refresh can re-send it with the current blink phase. An idle
# radio sends NO new display chunks (only small status/freq frames), so
# without this the blink would freeze on an idle screen. Guarded by a lock;
# only touched on the pump thread (write) and the refresh thread (read).
HEAD_STATUS = {"last_chunk": None, "last_chunk_t": 0.0, "lock": threading.Lock(),
               "acc": bytearray(), "seq": 0}
HEAD_STATUS_SILENCE_S = 5.0     # no display chunk this long -> self-refresh takes over
HEAD_STATUS_RESEND_S = 0.2      # tick cadence (tracks the 1 s phase edge cleanly)
# Runtime on/off: env RADIO_BRIDGE_HEAD_STATUS is the BOOT default; the web
# RigPanel "COM Status" toggle flips `active` at runtime without a restart.
HEAD_STATUS_ACTIVE = HEAD_STATUS_ENABLED
# Last head->base INPUT frame (anything but the idle poll): arms the pause.
HEAD_STATUS_LAST_INPUT_T = 0.0


def head_status_active():
    """Runtime gate: env-enabled AND not web-toggled-off."""
    return HEAD_STATUS_ENABLED and HEAD_STATUS_ACTIVE


def set_head_status_active(on, actor=""):
    """Web toggle: turn the COM indicator on/off at runtime (no restart)."""
    global HEAD_STATUS_ACTIVE
    if not HEAD_STATUS_ENABLED:
        return False, "feature disabled by env (RADIO_BRIDGE_HEAD_STATUS)"
    HEAD_STATUS_ACTIVE = bool(on)
    print("head status: %s by %s" % ("ON" if on else "OFF", actor or "web"), flush=True)
    return True, None


def head_status_paused(now=None):
    """True while the operator is using the radio (any non-poll head input
    within HEAD_STATUS_PAUSE_S). Both Half A and Half B stand down."""
    t = time.monotonic() if now is None else float(now)
    last = HEAD_STATUS_LAST_INPUT_T
    return bool(last) and (t - last) < HEAD_STATUS_PAUSE_S


def note_head_input():
    """Record a head->base input frame (press/knob/menu). The 10 Hz idle poll
    is NOT input — it must not arm the pause."""
    global HEAD_STATUS_LAST_INPUT_T
    HEAD_STATUS_LAST_INPUT_T = time.monotonic()


# Last screen buffer survives bridge restarts: a parked base sends no new
# chunks, so without persistence the blink dies on every restart until the
# operator touches the radio again.
HEAD_STATUS_STORE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                 "head_status_last_chunk.hex")


def _persist_last_chunk(chunk):
    """Best-effort: keep the last screen buffer across bridge restarts."""
    try:
        with open(HEAD_STATUS_STORE, "w") as f:
            f.write(chunk.hex())
    except OSError:
        pass


def _load_persisted_chunk():
    """Boot seed: a chunk saved before the last restart.

    Returns (bytes, True) if a persisted buffer was loaded. It is marked
    already-stale so Half B starts replaying it right after the silence gate;
    a real base chunk arriving any time supersedes it immediately."""
    try:
        with open(HEAD_STATUS_STORE) as f:
            b = bytes.fromhex(f.read().strip())
        if (len(b) >= 8 and b[:3] == b"\xfe\x00\x68" and b[-1:] == b"\xfd"):
            return b, True
    except (OSError, ValueError):
        pass
    return None, False


def note_base_chunk(data):
    """Record the last complete original `00 68` chunk seen on the base side.

    Called by the pump before surgery, on EVERY base read. Chunks can span
    two reads (334 bytes at 38400 baud vs. whatever was buffered), so a small
    bounded accumulator reassembles across calls. Stores pre-surgery bytes so
    Half B always has the freshest real screen buffer to re-send. Also tracks
    the base's own refresh sequence counter (`FE 04 40 <n> FD`) so Half B can
    continue it without colliding with a value the base just used."""
    if not HEAD_STATUS_ENABLED:
        return
    acc = HEAD_STATUS["acc"]
    acc += data
    last = None
    i = 0
    while True:
        s = acc.find(b"\xfe\x00\x68", i)
        if s < 0:
            del acc[:max(0, len(acc) - 2)]   # keep a possible chunk start
            break
        e = acc.find(b"\xfd", s + 1)
        if e < 0:
            del acc[:s]                      # wait for the rest of the chunk
            break
        last = bytes(acc[s:e + 1])
        i = e + 1
    # refresh counter frame (may be before or after the chunk in the stream)
    s = acc.find(b"\xfe\x04\x40")
    if s >= 0:
        e = acc.find(b"\xfd", s + 1)
        if e >= 0 and e - s == 5:
            with HEAD_STATUS["lock"]:
                HEAD_STATUS["seq"] = (acc[s + 3] + 1) & 0xFF
    if i > 0:
        del acc[:i]
    if len(acc) > 4096:
        del acc[:len(acc) - 2]               # bound a runaway (no FE seen)
    if last is not None:
        with HEAD_STATUS["lock"]:
            HEAD_STATUS["last_chunk"] = last
            HEAD_STATUS["last_chunk_t"] = time.monotonic()
        _persist_last_chunk(last)


def next_refresh_counter():
    """The next `FE 04 40 <n> FD` refresh-counter frame, incrementing.

    The head commits a display chunk only when it is accompanied by a FRESH
    sequence counter (verified: real repaints are always `00 68` + `fe0440 n`;
    a replayed bare chunk with no new counter is ignored — that is why the
    blink only appeared while the operator jogged the dial). Wraps 0-255."""
    with HEAD_STATUS["lock"]:
        n = HEAD_STATUS["seq"]
        HEAD_STATUS["seq"] = (n + 1) & 0xFF
    return b"\xfe\x04\x40" + bytes([n]) + b"\xfd"


def inversion_frame(phase):
    """Pure: the `FE 00 67 <code> FD` softkey-inversion frame for a blink phase.

    The head inverts its already-shown screen in place from this frame alone
    (a real MONI press sends exactly fe006717fd with no display chunk), so it
    is appended AFTER the replayed chunk + refresh counter, matching the
    base's own ordering.

    Which phase carries the code is a PHASE-OFFSET correction, not the naive
    "light while our text shows": the head applies the softkey inversion half
    a blink-period out of step with the text repaint, so an 'on' emitted during
    the label (COM) half visually lands on the ORIGINAL (MONI) half. We
    therefore emit the code on phase 0 and clear it on phase 1 — after that
    offset the dark background follows COM (our label), which is the intended
    look (light COM text on a dark slot, MONI normal). Verified against the
    live head: with the code on phase 1 the dark bg sat on MONI instead."""
    code = HEAD_STATUS_INVERT_CODE if phase == 0 else 0x00
    return b"\xfe\x00\x67" + bytes([code]) + b"\xfd"


def half_b_inversion(chunk, phase):
    """Pure: the inversion frame to append after a Half B replay, or b''.

    Emitted only when ALL of these hold (the pure functions are the only
    logic in the feature — anything they don't fully understand is skipped):
      * the inverted blink is enabled;
      * the stored screen is a verified main-screen chunk (334 bytes);
      * the status slot of that ORIGINAL chunk holds the known function
        (HEAD_STATUS_INVERT_LABEL, default "MONI"). The inversion code is
        FUNCTION-coded, not position-coded: on a screen where MONI sits in a
        different slot (e.g. RPT mode — MONI is slot 2 there), sending the
        same code would light a DIFFERENT softkey than our text, so we skip
        the inversion and fall back to plain text blinking.
    phase 1 lights the status softkey, phase 0 clears it."""
    if not HEAD_STATUS_INVERT:
        return b""
    if chunk is None or len(chunk) != MAIN_SCREEN_CHUNK_LEN:
        return b""
    off = _label_grid_off(bytes(chunk))
    if off is None:
        return b""
    slot = off + HEAD_STATUS_SLOT_IDX * LABEL_SLOT_W
    label = chunk[slot:slot + LABEL_SLOT_W].decode("ascii", "replace").strip()
    if label != HEAD_STATUS_INVERT_LABEL:
        return b""
    return inversion_frame(phase)


def half_b_outbound(last_chunk, age, now):
    """Pure decision for one Half B tick: the bytes to re-send, or None.

    Fires when a display chunk has been STALE (no new `00 68` from the base
    for HEAD_STATUS_SILENCE_S) — NOT on byte-rate silence: an idle base still
    streams small status frames forever, it just stops sending screens. The
    re-sent buffer is the last real chunk with labels set to the current blink
    phase (label half -> rewritten slot 0, original half -> untouched).
    Once a chunk has been seen it is replayed INDEFINITELY (a parked base
    never sends another, so there is no staleness cap — the radio's own
    repaints stay authoritative because any new real chunk re-enters the
    store and resets the silence gate). None only when we have never seen a
    chunk at all (boot edge case: the head already shows the pre-restart
    screen; replaying a template would paint wrong frequencies)."""
    if last_chunk is None or age is None:
        return None
    if age < HEAD_STATUS_SILENCE_S:
        return None
    phase = head_status_phase(now)
    return surgery_display_chunk(last_chunk, HEAD_STATUS_LABEL,
                                 show_status=(phase == 1))


def head_status_refresh_loop(br):
    """Half B: keep the blink alive when the base stops sending screens.

    A daemon thread ticking every HEAD_STATUS_RESEND_S (0.2 s — tracks the
    1 s phase edge cleanly). While no display chunk has arrived for
    HEAD_STATUS_SILENCE_S, it re-sends the last original chunk through the SAME
    head-side write path the pump uses — but only on a PHASE EDGE (label<->
    original), so each blink cycle produces exactly two redraws: a clean blink
    with minimal wire traffic. A new real chunk resets the staleness timer and
    the live in-transit path (Half A) takes over again. Once a chunk has been
    seen it is replayed indefinitely (a parked base never sends another); the
    boot seed from _load_persisted_chunk() covers restarts."""
    last_phase = None
    while True:
        time.sleep(HEAD_STATUS_RESEND_S)
        now = time.monotonic()
        # Stand down entirely when the operator has toggled it off in the web
        # UI, or is actively using the radio (any non-poll head input within
        # HEAD_STATUS_PAUSE_S). Reset last_phase so a resume starts clean.
        if not head_status_active() or head_status_paused(now):
            last_phase = None
            continue
        with HEAD_STATUS["lock"]:
            chunk = HEAD_STATUS["last_chunk"]
            age = (now - HEAD_STATUS["last_chunk_t"]) if HEAD_STATUS["last_chunk_t"] else None
        out = half_b_outbound(chunk, age, now)
        if out is None:
            last_phase = None
            continue
        phase = head_status_phase(now)
        if phase == last_phase:
            continue                        # already showing this half — no redraw
        try:
            # The head commits a redraw only on a FRESH sequence counter, so
            # each replayed screen must be followed by an incrementing
            # `FE 04 40 <n> FD` exactly as the real base sends it. When the
            # inverted blink is enabled and the stored screen is one we fully
            # understand (main screen with MONI in the status slot), also
            # append the softkey-inversion frame so the label half shows
            # light-on-dark like the RPT flash. Pure decision — see
            # half_b_inversion(); b'' leaves the payload exactly as before.
            payload = out + next_refresh_counter()
            payload += half_b_inversion(chunk, phase)
            br.head.write(payload)
        except Exception:
            pass
        try:
            off = _label_grid_off(out)
            sl = (out[off + HEAD_STATUS_SLOT_IDX * LABEL_SLOT_W:
                     off + HEAD_STATUS_SLOT_IDX * LABEL_SLOT_W + LABEL_SLOT_W]
                  .decode("ascii", "replace")) if off is not None else ""
        except Exception:
            sl = ""
        print("head status: resend %s (age %.0fs) slot%d=%r"
              % ("LABEL" if phase == 1 else "ORIGINAL", age,
                 HEAD_STATUS_SLOT_IDX + 1, sl), flush=True)
        last_phase = phase


# ---------------------------------------------------------------- capture
class BridgeCapture:
    def __init__(self):
        self.active = False
        self.dir = ""
        self.label = ""
        self.start_wall = ""
        self._t0 = 0.0
        self.nbytes = {"base": 0, "head": 0}
        self._files = {}
        self._lock = threading.Lock()
        self.steps = []            # annotated capture steps (see .step)
        self.last_step_n = 0       # highest step id in the current session
        self.last_dir = ""         # most recent finished session dir
        self.last_meta = None      # most recent finished session meta

    def start(self, label=""):
        with self._lock:
            if self.active:
                return False, "already capturing"
            ts = time.strftime("%Y%m%d_%H%M%S")
            self.dir = os.path.join(CAP_BASE, "bridge_" + ts)
            os.makedirs(self.dir, exist_ok=True)
            self._files = {
                "base": open(os.path.join(self.dir, "base.jsonl"), "w"),
                "head": open(os.path.join(self.dir, "head.jsonl"), "w"),
            }
            self.label = (label or "").strip()[:80]
            self.start_wall = time.strftime("%H:%M:%S")
            self._t0 = time.monotonic()
            self.nbytes = {"base": 0, "head": 0}
            self.steps = []
            self.last_step_n = 0
            self.active = True
            return True, self.dir

    def write(self, side, now, data):
        with self._lock:
            if not self.active or side not in self._files:
                return
            try:
                self._files[side].write("%.6f\t%s\n" % (now, data.hex()))
                self._files[side].flush()
                self.nbytes[side] += len(data)
            except Exception:
                pass

    def step(self, text, who=""):
        """Record one annotated step ('I am pressing the VFO button now').
        Timestamped with the same wall clock the press log uses, so the raw
        frames captured in the window can be aligned to the annotations."""
        with self._lock:
            if not self.active:
                return None
            n = len(self.steps) + 1
            st = {"n": n, "wall": time.strftime("%H:%M:%S"),
                  "epoch": round(time.time(), 3), "actor": who,
                  "text": str(text)[:300]}
            self.steps.append(st)
            self.last_step_n = n
            return st

    def stop(self):
        with self._lock:
            if not self.active:
                return None
            dur = round(time.monotonic() - self._t0, 1)
            meta = {"dir": self.dir, "label": self.label,
                    "start_wall": self.start_wall, "duration_s": dur,
                    "bytes": dict(self.nbytes), "bridge": True,
                    "steps": list(self.steps)}
            self.last_dir = self.dir
            self.last_meta = meta
            for f in self._files.values():
                f.close()
            self._files = {}
            self.active = False
            try:
                json.dump(meta, open(os.path.join(self.dir, "meta.json"), "w"), indent=1)
            except Exception:
                pass
            return meta

    def info(self):
        with self._lock:
            return {"active": self.active, "label": self.label,
                    "dur": round(time.monotonic() - self._t0, 1) if self.active else 0,
                    "nbytes": dict(self.nbytes),
                    "steps": list(self.steps),
                    "last_step_n": self.last_step_n}


def capture_list():
    """Index every finished capture session in CAP_BASE (newest first).
    Reads each dir's meta.json (label, start, duration, step count, bytes)."""
    out = []
    try:
        names = os.listdir(CAP_BASE)
    except OSError:
        return out
    for n in names:
        d = os.path.join(CAP_BASE, n)
        if not os.path.isdir(d):
            continue
        meta = {}
        try:
            meta = json.load(open(os.path.join(d, "meta.json")))
        except Exception:
            pass
        try:
            size = 0
            for f in os.listdir(d):
                p = os.path.join(d, f)
                if os.path.isfile(p):
                    size += os.path.getsize(p)
        except OSError:
            size = None
        out.append({"name": n,
                    "label": str(meta.get("label", "")),
                    "start_wall": str(meta.get("start_wall", "")),
                    "duration_s": meta.get("duration_s", 0) or 0,
                    "steps": len(meta.get("steps") or []),
                    "bytes": meta.get("bytes") or {},
                    "size": size})
    # Dir names embed the creation date (bridge_YYYYMMDD_HHMMSS), so a
    # plain name sort IS a true newest-first across days (start_wall only
    # carries the time-of-day and would misorder multi-day archives).
    def sortkey(r):
        stem = r["name"]
        for pref in ("bridge_", "cap_"):
            if stem.startswith(pref):
                stem = stem[len(pref):]
        return stem
    out.sort(key=sortkey, reverse=True)
    return out


def capture_delete(name):
    """Remove one capture session dir. Name must be a real entry directly
    inside CAP_BASE (no traversal); never deletes the live session dir."""
    if not name or "/" in name or "\\" in name or name in (".", ".."):
        return False, "invalid name"
    d = os.path.realpath(os.path.join(CAP_BASE, name))
    if os.path.realpath(CAP_BASE) != os.path.dirname(d):
        return False, "invalid name"
    if not os.path.isdir(d):
        return False, "not found"
    with CAP._lock:
        if CAP.active and os.path.realpath(CAP.dir) == d:
            return False, "session is recording — stop it first"
    try:
        shutil.rmtree(d)
    except OSError as e:
        return False, str(e)
    return True, name


# ---------------------------------------------------------------- ports
class _PortBase:
    """Shared surface for Port (serial) and NetPort (TCP stream): the two
    transport classes differ only in how ensure()/read_avail()/read() reach
    their bytes, but drop() and write() are byte-for-byte identical — same
    lock/ensure/close/stats shape. Kept here so a change to one can't drift
    from the other (they were copy-pasted and had started to)."""

    def drop(self, why):
        with self._lock:
            s, self.ser = self.ser, None
        if s is not None:
            try:
                s.close()
            except Exception:
                pass
        self.stats.err[self.name] = why
        self.stats.up[self.name] = False

    def write(self, data, count_tx=True):
        with self._wl:
            s = self.ensure()
            if s is None:
                return False
            try:
                s.write(data)
                s.flush()
                if count_tx:
                    self.stats.tx_bytes[self.name] += len(data)
                return True
            except Exception as e:
                self.drop("tx: %s" % e)
                return False


class Port(_PortBase):
    """One CP2102 adapter = one serial port. name = which unit it sits on:
    'base' adapter wires to the BASE unit's pins, 'head' adapter to the
    HEAD unit's pins. Auto-reconnects; all writes to a port share _wl."""

    def __init__(self, name, path, stats, leaf=None):
        self.name = name
        self.path = path
        self.stats = stats
        self.leaf = leaf    # stable USB physical port (usb1/1-1.x); None for pty
        self.ser = None
        self._lock = threading.Lock()   # protects self.ser
        self._wl = threading.Lock()     # serializes all writes to the port
        self._last_check = 0.0          # throttle for the inode-staleness check

    def _resolve_open_path(self):
        global PORT_BASE, PORT_HEAD
        """Where to open, following the STABLE leaf if one is set. A USB
        re-enumeration can rename (swap) the ttyUSBx NUMBER our path holds
        without the fd inode change ever triggering a useful reopen onto the
        right device — the name can now belong to the OTHER tap (base/head
        silently inverted, 2026-11-06 "XBAND RPT broken" fault). Following
        the physical port keeps the role on the right adapter no matter what
        the kernel numbers it. Returns (path, ok): ok=False means 'my adapter
        is not where it should be — wait rather than open the wrong device'."""
        if not self.leaf:
            return self.path, True
        node = find_node_for_leaf(self.leaf)
        if node:
            if node != self.path:
                print("port %s: leaf %s now on %s (was %s); following the adapter"
                      % (self.name, self.leaf, node, self.path))
            self.path = node
            if self.name == "base":
                PORT_BASE = node
            else:
                PORT_HEAD = node
            return node, True
        # My leaf is not enumerated (adapter mid-flap / off). If the path we
        # hold now belongs to a DIFFERENT physical adapter, opening it would
        # wire this role onto the wrong unit — refuse and wait for our adapter.
        pl = usb_leaf_id(self.path)
        if pl is not None and pl != self.leaf:
            self.stats.err[self.name] = "waiting for leaf %s (%s now %s)" % (self.leaf, self.path, pl)
            self.stats.up[self.name] = False
            return self.path, False
        return self.path, True

    def ensure(self):
        now = time.monotonic()
        with self._lock:
            s = self.ser
        if s is not None:
            # Fast path: handle exists and was verified <1 s ago. The periodic
            # check below catches a CP210x that was pulled and re-plugged: the
            # /dev node gets a NEW inode while our fd still points at the old,
            # disconnected one. pyserial then returns EMPTY READS with NO
            # exception, so `up` stays True and every injected frame (macros)
            # silently dies -- the "RPT button stopped working" fault. We
            # detect it by comparing the open fd's inode to the live node's.
            if now - self._last_check >= 1.0:
                self._last_check = now
                if self._inode_changed(s):
                    self.drop("device re-plugged (inode changed); reopening")
                    with self._lock:
                        s = self.ser  # now None -> fall through to (re)open
            if s is not None:
                return s
        # (Re)open. Follow the stable USB leaf first: a re-enumeration can
        # have renamed (even swapped) the ttyUSBx we hold, so the path may no
        # longer be our adapter. _resolve_open_path returns our path (updated
        # if the leaf moved) or signals 'not my adapter, wait'.
        path, _ok = self._resolve_open_path()
        if not _ok:
            return None
        try:
            s = serial.Serial(path, BAUD, timeout=0)
        except Exception as e:
            self.stats.err[self.name] = "open: %s" % e
            self.stats.up[self.name] = False
            return None
        with self._lock:
            self.ser = s
        self.stats.err[self.name] = ""
        self.stats.up[self.name] = True
        return s

    def _inode_changed(self, s):
        """True if the live /dev node is a different device than the one our
        open handle points at (re-plug / re-enumeration), or if the node is
        gone. False on a match. A non-Filenotfound stat error -> False (keep
        the handle; we'll re-check next second)."""
        try:
            node_ino = os.stat(self.path).st_ino
        except FileNotFoundError:
            return True    # node vanished -> force a (re)open attempt
        except OSError:
            return False
        try:
            return node_ino != os.fstat(s.fileno()).st_ino
        except OSError:
            return True    # our fd is no longer open -> reopen

    def read_avail(self):
        with self._lock:
            s = self.ser
        if s is None:
            return 0
        try:
            return s.in_waiting or 0
        except Exception:
            self.drop("rx probe failed")
            return 0

    def read(self, n):
        with self._lock:
            s = self.ser
        if s is None or n <= 0:
            return b""
        try:
            return s.read(n)
        except Exception as e:
            self.drop("rx: %s" % e)
            time.sleep(0.3)
            return b""

    def close(self):
        self.drop("stopped")


# ---------------------------------------------------------------- net port
# Wireless-head topology: the head's CP210x sits on a second Raspberry Pi
# (the head-link box) owned by head_link_server.py, which streams it as raw TCP bytes.
# The bridge connects to that stream with a NetPort — the SAME Port surface
# (ensure/write/read_avail/read/drop/close), so the pump, frame scan,
# injection gap-wait and capture all work unchanged. Reconnect cadence is
# the pump loop's existing 1 s backoff on a dead port.
HEAD_LINK_MAGIC = b"HEADLINK v1 "


def _net_token():
    return os.environ.get("HEAD_LINK_TOKEN", "").strip()


class _NetHandle:
    """socket + recv buffer mimicking the pyserial surface Port uses
    (.write/.flush/.in_waiting/.read/.close). A background thread moves
    socket bytes into the buffer so read_avail() is a pure peek and the
    pump loop never blocks on a recv."""

    def __init__(self, sock):
        self.sock = sock
        self.buf = bytearray()
        self._lock = threading.Lock()
        self.dead = False
        self.t = threading.Thread(target=self._reader, daemon=True)
        self.t.start()

    def _reader(self):
        try:
            while not self.dead:
                self.sock.settimeout(0.5)      # wake periodically so close() wins
                try:
                    d = self.sock.recv(65536)
                except socket.timeout:
                    continue
                if not d:
                    break
                with self._lock:
                    self.buf += d
                    if len(self.buf) > (1 << 20):   # runaway cap
                        del self.buf[:len(self.buf) - (1 << 20)]
        except OSError:
            pass
        finally:
            self.dead = True

    def write(self, data):
        self.sock.sendall(data)

    def flush(self):
        pass

    @property
    def in_waiting(self):
        if self.dead:
            return 0
        with self._lock:
            return len(self.buf)

    def read(self, n):
        if self.dead:
            return b""
        with self._lock:
            d = bytes(self.buf[:n])
            del self.buf[:n]
        return d

    def close(self):
        # shutdown() BEFORE close(): close() alone does not reliably send the
        # FIN or wake a peer-side recv() blocked on the socket, so a clean
        # bridge stop would leave head_link_server holding a half-open client
        # (BUSY) until TCP keepalive fired ~60 s later. shutdown(SHUT_RDWR)
        # sends the FIN and unblocks both ends promptly.
        self.dead = True
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


class NetPort(_PortBase):
    """A Port whose bytes ride a TCP connection to head_link_server.py on
    another machine. path is 'tcp://host:port'; auth is the shared
    HEAD_LINK_TOKEN (env / ~/.radio-bridge.env)."""

    def __init__(self, name, path, stats, leaf=None):
        self.name = name
        self.path = path
        self.stats = stats
        self.leaf = None
        self.ser = None           # _NetHandle (same slot Port uses)
        self._lock = threading.Lock()   # protects self.ser
        self._wl = threading.Lock()     # serializes all writes to the port

    def _resolve_open_path(self):
        return self.path, True

    def ensure(self):
        with self._lock:
            s = self.ser
        if s is not None and not s.dead:
            return s
        if s is not None:
            self.drop("net link lost")
        hostport = self.path[len("tcp://"):]
        host, _, port_s = hostport.partition(":")
        token = _net_token()
        if not token:
            self.stats.err[self.name] = "HEAD_LINK_TOKEN missing (~/.radio-bridge.env)"
            self.stats.up[self.name] = False
            return None
        try:
            sock = socket.create_connection((host, int(port_s)), timeout=5)
            sock.settimeout(3.0)
            sock.sendall(HEAD_LINK_MAGIC + token.encode() + b"\n")
            buf = b""
            while not buf.endswith(b"\n"):
                c = sock.recv(1)
                if not c:
                    raise OSError("server closed during handshake")
                buf += c
                if len(buf) > 512:
                    raise OSError("bad handshake reply")
            if not buf.startswith(b"OK\n"):
                raise OSError("server rejected: %s" % buf.strip().decode(errors="replace"))
            sock.settimeout(None)
        except Exception as e:
            self.stats.err[self.name] = "net: %s" % e
            self.stats.up[self.name] = False
            return None
        h = _NetHandle(sock)
        with self._lock:
            self.ser = h
        self.stats.err[self.name] = ""
        self.stats.up[self.name] = True
        print("port %s: linked to %s" % (self.name, self.path), flush=True)
        return h

    def read_avail(self):
        with self._lock:
            s = self.ser
        if s is None or s.dead:
            if s is not None:
                self.drop("net link lost")
            return 0
        try:
            return s.in_waiting or 0
        except Exception:
            self.drop("rx probe failed")
            return 0

    def read(self, n):
        with self._lock:
            s = self.ser
        if s is None or n <= 0 or s.dead:
            return b""
        try:
            return s.read(n)
        except Exception as e:
            self.drop("rx: %s" % e)
            time.sleep(0.3)
            return b""

    def close(self):
        self.drop("stopped")


def make_port(name, path, stats):
    """Local CP210x -> Port (leaf-following); tcp:// -> NetPort."""
    if isinstance(path, str) and path.startswith("tcp://"):
        return NetPort(name, path, stats)
    return Port(name, path, stats, leaf=usb_leaf_id(path))


# ---------------------------------------------------------------- bridge
class Bridge:
    """Cross-wires the two Ports IN SOFTWARE (the wiring only connects
    unit-pin <-> adapter-pin):
        RX(base adapter) -> TX(head adapter)   base unit talks to head unit
        RX(head adapter) -> TX(base adapter)   head unit talks to base unit
    Both directions are scanned for context and capture."""

    def __init__(self, base_port, head_port, ctx, stats, capture):
        self.base = base_port
        self.head = head_port
        self.ctx = ctx
        self.stats = stats
        self.capture = capture
        self.buf_base = bytearray()
        self.buf_head = bytearray()
        self._stop = threading.Event()
        self._tb = threading.Thread(target=self._pump, args=("base",), daemon=True)
        self._th = threading.Thread(target=self._pump, args=("head",), daemon=True)

    def start(self):
        self._tb.start()
        self._th.start()

    def stop(self):
        self._stop.set()
        self._tb.join(timeout=3)
        self._th.join(timeout=3)
        self.base.close()
        self.head.close()

    def _pump(self, side):
        src = self.base if side == "base" else self.head
        dst = self.head if side == "base" else self.base
        buf = self.buf_base if side == "base" else self.buf_head
        while not self._stop.is_set():
            if not src.ensure():
                time.sleep(1.0)
                continue
            n = src.read_avail()
            if not n:
                time.sleep(0.0005)
                continue
            d = src.read(n)
            if not d:
                continue
            now = time.monotonic()
            self.stats.rx_bytes[side] += len(d)
            self.stats.add_rate(side, len(d))
            # Half A: rewrite display-chunk
            # softkey labels on the base->head path ONLY, before dst.write and
            # capture (captures must record what the head actually saw). No-op
            # byte-for-byte when the feature is off or nothing changed.
            if side == "base":
                note_base_chunk(d)
                d = apply_head_status(d)
            # cross to the OTHER unit FIRST — lowest latency, nothing lost
            dst.write(d)
            self._scan(side, now, d, buf, injected=False)
            if self.capture:
                self.capture.write(side, now, d)

    def _scan(self, side, now, data, buf, injected):
        buf += data
        consumed = 0
        for pl, j in parse_frames(buf):
            self._event(side, now, pl, injected)
            consumed = j + 1
        if consumed:
            del buf[:consumed]
        while buf and buf[0] != SOH:
            del buf[0]
        if len(buf) > 16384:
            del buf[:-1]

    def _event(self, side, now, pl, injected):
        st = self.stats
        st.frames[side] += 1
        if side == "head":
            is_poll = (pl == b"\x00\x00")
            if is_poll:
                st.polls += 1
            else:
                # Any NON-poll head->base frame is operator input (button
                # press, knob turn, menu nav). Arms the COM-indicator pause so
                # the forced repaints stand down while the radio is in use.
                # The 10 Hz idle poll above deliberately does NOT arm it.
                if head_status_active():
                    note_head_input()
            if (not is_poll) and len(pl) >= 4 and pl[0] == 0x10 and pl[1] != 0x00:
                st.keys += 1
            ev = {
                "t": time.strftime("%H:%M:%S"),
                "side": side,
                "kind": "key" if (len(pl) >= 4 and pl[0] == 0x10) else "head",
                "payload": pl.hex(),
                "injected": bool(injected),
            }
            if ev["kind"] == "key" and len(pl) >= 4:
                ev["screen"] = pl[1]
                ev["code"] = pl[2]
                ev["hex"] = "0x%02x" % pl[2]
                ev["release"] = (pl[2] == 0)
            ctx_head_event(self.ctx, ev)
        else:
            ev = {
                "t": time.strftime("%H:%M:%S"),
                "side": "base",
                "kind": "base",
                "payload": pl.hex(),
                "injected": bool(injected),
            }
            if len(pl) >= 3 and pl[:2] == b"\x00\x67":
                ev["kind"] = "echo"
                ev["code"] = pl[2]
                ev["hex"] = "0x%02x" % pl[2]
            elif pl[:2] == b"\x01\x94":
                st = self.ctx
                st["status_line"] = "".join(chr(c) if 32 <= c < 127 else " " for c in pl[2:5])
                st["last_status_t"] = now
                st["status_hex"] = pl.hex()
                if pl[2:5] == b"RPT":
                    st["last_rpt_lit_t"] = now
            elif pl[:2] == b"\x02\xac":
                ev["kind"] = "cmd"
                ev["cmd"] = pl.hex()
                ev["desc"] = {
                    "02ac0376": "repeater-ON confirm dialog",
                    "02ac0377": "repeater-OFF confirm dialog",
                    "02ac0000": "execute",
                }.get(pl.hex(), "")
            decode_base_fields(self.ctx, pl, now)
            for a in ascii_runs(pl[2:]):
                if a not in self.ctx["text"]:
                    self.ctx["text"].append(a)
                self.ctx["text"] = self.ctx["text"][-12:]
            for m in FREQ_RE.finditer(pl):
                f = m.group(1).decode()
                if f not in self.ctx["freqs"]:
                    self.ctx["freqs"].append(f)
                self.ctx["freqs"] = self.ctx["freqs"][-6:]
            ctx_base_event(self.ctx, ev)
        self.ctx["log"].append(ev)
        self.ctx["log"] = self.ctx["log"][-400:]


# ---------------------------------------------------------------- injector
class Injector:
    """Emulate the head: write frames into the head->base stream, which
    physically means writing the BASE unit's adapter (that's what the base
    unit's RX is wired to). A gap-wait on the head unit's line keeps our
    frames from interleaving mid-frame with the real head's transmissions."""

    def __init__(self, br, stats):
        self.br = br
        self.stats = stats
        self._busy = threading.Lock()
        self._actor_lock = threading.Lock()
        self._actor = ""          # authenticated email of the current injection


    def set_actor(self, who):
        """The caller (from the authenticated request), stamped on every
        frame injected during the window (audit trail in PRESS_LOG)."""
        with self._actor_lock:
            self._actor = (who or "")[:120]

    def _actor_now(self):
        with self._actor_lock:
            return self._actor

    def _wait_gap(self, timeout_ms=120):
        """Idle slot = the head unit's adapter has nothing pending on RX
        (the head is not transmitting). The head polls every ~100 ms, so an
        idle slot is normally available well inside the timeout."""
        deadline = time.time() + timeout_ms / 1000.0
        while time.time() < deadline:
            if self.br.head.read_avail() == 0:
                time.sleep(0.002)
                return True
            time.sleep(0.001)
        return False

    def _inject(self, data):
        if not self.br.base.write(data):
            return False
        self.stats.injects += 1
        if self.br.capture:
            # record our own TX into the base-side capture = what the base got
            self.br.capture.write("base", time.monotonic(), data)
        with PRESS_LOG_LOCK:
            seq = PRESS_LOG.get("next", 1)
            for pl, _j in extract_frames(data):
                kind = "key" if (len(pl) >= 4 and pl[0] == 0x10 and pl[1] != 0) else "raw"
                PRESS_LOG["events"].append({
                    "seq": seq, "wall": time.strftime("%H:%M:%S"), "ts": time.time(),
                    "boot_id": BOOT_ID, "kind": "inject-" + kind,
                    "actor": self._actor_now(),
                    "payload": pl.hex(),
                    "hex": ("0x%02x" % pl[2]) if kind == "key" else "",
                    "screen": (pl[1] if kind == "key" else None),
                    "code": (pl[2] if kind == "key" else None),
                    "name": (load_map().get("0x%02x" % pl[2], {}).get("name", "")
                             if kind == "key" else ""),
                    "injected": True, "source": "bridge",
                })
            PRESS_LOG["next"] = seq + 1
            PRESS_LOG["events"] = PRESS_LOG["events"][-200:]
        return True

    def press(self, code, screen=0x03, hold_ms=160):
        if not self._busy.acquire(False):
            return False, "another injection in progress"
        try:
            if not self._wait_gap():
                return False, "could not reach an idle gap on the head line"
            if not self._inject(press_frame(code, screen)):
                return False, "write failed (base adapter down?)"
            time.sleep(hold_ms / 1000.0)
            if not self._wait_gap(60):
                return False, "no idle gap before release"
            return self._inject(release_frame()), ""
        finally:
            self._busy.release()

    def inject_raw(self, hexstr):
        hx = re.sub(r"[\s,]", "", hexstr).lower()
        try:
            if hx.startswith("fe") and hx.endswith("fd") and len(hx) >= 6:
                data = bytes.fromhex(hx)
            else:
                data = frame(bytes.fromhex(hx))
        except ValueError:
            return False, "bad hex: %r" % hexstr
        if not self._wait_gap(60):
            return False, "could not reach an idle gap on the head line"
        return self._inject(data), ""

    def play_macro(self, name):
        macros = load_macros()
        if name not in macros:
            return False, "unknown macro (have: %s)" % (", ".join(macros) or "-")
        seq = [(e["dt_ms"], e["hex"]) for e in macros[name]["frames"]]
        if not self._busy.acquire(False):
            return False, "another injection in progress"
        try:
            if not self._wait_gap():
                return False, "could not reach an idle gap on the head line"
            t0 = time.time()
            for dt, hx in seq:
                target = t0 + dt / 1000.0
                d = target - time.time()
                if d > 0:
                    time.sleep(d)
                if not self._wait_gap(80):
                    return False, "head TX never became idle mid-macro"
                if not self._inject(frame(bytes.fromhex(hx))):
                    return False, "write failed mid-macro"
            # Track the active VFO for the A/B switch chip: the VFO A /
            # VFO B macros are single-purpose (each plays exactly one
            # physical A or B button press), so the macro name decides.
            if name in ("VFO A", "VFO B"):
                _track_vfo(None, None, name[4])
            return True, ""
        finally:
            self._busy.release()


# ---------------------------------------------------------------- rigctl client
# All CI-V control runs through ONE PERSISTENT `rigctl -m 2` interactive
# client owned by the bridge (SESSION, defined below), which speaks to the
# local rigctld daemon (deploy/rigctld.service — the single owner of
# /dev/ttyUSB2). The client is spawned on first use and kept alive for the
# bridge's lifetime, so the daemon's current-VFO state survives between
# ops: no per-refresh `V VFOA` yank (the per-connection A-force that broke
# the old one client per call design), and chip reads/writes follow the
# tracked active VFO instead of an unknown (=> default A) one.
#
# Read protocol verified live against the ID-5100 (2026-10-28, re-verified
# byte-for-byte in interactive mode 2026-11-04 — final_probe.py): ONE
# multi-command batch returns the fixed line layout (STATE_CMDS order);
# writes produce no output line on success and keep the daemon in sync. get_clock
# and the 0xf0-0xf5 "rigctld-only" codes are NOT used here — they either dump
# garbage on this backend or terminate the daemon session.
#
# Availability: a get_freq that does not answer within RIGCTL_LIVENESS_S is
# "unavailable" — with this radio that means repeater mode is engaged (CI-V
# locked out) or the rig is unpowered. The UI treats it as an actionable
# state (play the repeater-OFF macro) rather than a hard fault.
RIGCTL_BIN = os.environ.get("RADIO_BRIDGE_RIGCTL", "rigctl")
RIGCTL_HOST = os.environ.get("RADIO_BRIDGE_RIGCTL_HOST", "127.0.0.1:4532")
RIGCTL_LIVENESS_S = 3.0    # CI-V read must answer within this or = unavailable
RIGCTL_CMD_S = 15.0        # hard cap per write (power ops take ~6 s)

# The state snapshot: fixed command sequence -> fixed line layout, verified
# byte-for-byte against the live rig. `m` yields 2 lines, `s` yields 2.
STATE_CMDS = [["f"], ["m"], ["i"], ["s"], ["r"], ["o"], ["c"], ["d"],
              ["get_ctcss_sql"], ["get_dcs_sql"], ["get_powerstat"],
              ["get_dcd"], ["t"],
              ["u", "VOX"], ["u", "TONE"], ["u", "TSQL"], ["u", "CSQL"],
              ["u", "DUAL_WATCH"], ["u", "DSQL"],
              ["l", "AF"], ["l", "SQL"], ["l", "RFPOWER"],
              ["l", "MICGAIN"], ["l", "VOXGAIN"]]
STATE_LABELS = ["freq", "mode", "width", "split_freq", "split_vfo",
                "split_txvfo", "rptr_shift", "rptr_offs",
                "ctcss_tone", "dcs_code", "ctcss_sql", "dcs_sql",
                "powerstat", "dcd", "ptt",
                "vox", "tone", "tsql", "csql", "dual_watch", "dsql",
                "af", "sql", "rfpower", "micgain", "vfoxgain"]
STATE_LINECOUNT = 26


# ---------------------------------------------------------------- persistent
# rigctl session (Option 1 — 2026-11-04, replaces one-shot client churn)
#
# Why this exists: a FRESH `rigctl -m 2` client (the old one-per-call design)
# has unknown "current VFO" state, and for the ID-5100 backend (non-targetable,
# no XCHG, get_vfo unavailable) hamlib satisfies that unknown by SENDING a real
# `V VFOA` frame to the radio before its first read — every refresh yanked the
# display back to VFO A (verified live from rigctld's own -vvvv frame log,
# 2026-11-04: `id5100_set_vfo` -> C_SET_VFO frame -> read -> no-op restore).
# The daemon's per-rig current-VFO state resets on client disconnect, so EVERY
# one-shot connection re-did it.
#
# A PERSISTENT interactive client (stdin left open) keeps the daemon's VFO
# state known across commands, so within one session:
#   - a pin `V Main|Sub` costs a real frame ONLY when the side actually
#     differs from the daemon's tracked side (redundant pin = 0 frames)
#   - every later read/write is flip-free (verified live both ways (edge box):
#     0 wire C_SET_VFO frames for reads and idempotent writes while pinned;
#     exactly 1 frame when the operator genuinely switched side)
# When the session dies (rigctld restart, daemon hang recovery, client EOF),
# the next op respawns it and re-pins the tracked side — one frame, once.
#
# Mode: interactive (commands newline-terminated one per line). In this mode
# the multi-word long op names must be backslash-escaped — verified live:
# a bare `get_dcs_sql` line desynced the daemon and ate the NEXT TWO
# commands as "Scan Channel: error". Short forms (`l AF`, `u TSQL`,
# `M FMN 5000`, `F 145550000`, `V Main`) parse as-is.
# Response shape (verified byte-for-byte against the live daemon): one
# `Rig command: ` prompt after EVERY command; each response is
# `Label: value` lines (m -> Mode + Passband; s -> Split + TX VFO; writes ->
# an empty segment; an error -> `error = …` lines, still prompt-delimited).
#
# Failure model: a batch is usable iff one prompt arrived per command AND no
# segment carried an error. An INCOMPLETE batch (radio locked out long
# enough to time out the batch, rigctld hung/killed) POISONS the session —
# the response stream can't be re-synced — and the next op respawns the
# client. A COMPLETE batch with `error =` lines (rig locked out, repeater
# mode) is NOT poison: the session is in sync; liveness simply reads false,
# exactly like the old per-call rc!=0 + error stdout path.
import os as _os
import select as _select


# interactive-mode response label prefixes (stripped to bare value lines,
# the exact shape one-shot rigctl printed to stdout). Passband: / TX VFO:
# are the 2nd lines of m / s — without them the state parse would keep the
# label in the value field.
INTERACTIVE_LABELS = (
    "Frequency:", "Mode:", "Passband:", "TX Frequency:", "TX VFO:", "Split:",
    "Repeater Shift:", "Repeater Offset:", "CTCSS Tone:", "DCS Code:",
    "CTCSS Squelch:", "DCS Squelch:", "Power Status:", "DCD:", "PTT:",
    "Func:", "Level Value:",
)

# one-shot argv name -> interactive line form.
#
# Interactive mode parses the FIRST CHARACTER of a line as the command
# (tests/rigctl_parse.c: single-letter table + backslash-named lookup), so
# a line "set_freq …" would parse as "s" (set_split_vfo!) + junk and desync
# the stream. Every command the bridge sends must be in this exact form.
# High-bit table codes (no printable letter) take the backslash form:
# \set_powerstat (0x87), \get_dcd (0x8b), \get_ctcss_sql (0x91),
# \get_dcs_sql (0x93); setters 0x90/0x92 likewise. All forms verified live
# on the reference edge box 2026-11-04 (14/14 round trips, 0 fails).
INTERACTIVE_CMD = {
    "set_freq": "F",
    "set_mode": "M",
    "set_split_freq": "I",
    "set_rptr_shift": "R",
    "set_rptr_offs": "O",
    "set_ctcss_tone": "C",
    "set_dcs_code": "D",
    "set_func": "U",
    "set_level": "L",
    "set_ptt": "T",
    "set_vfo": "V",
    "set_ctcss_sql": r"\set_ctcss_sql",
    "set_dcs_sql": r"\set_dcs_sql",
    "set_powerstat": r"\set_powerstat",
    "get_ctcss_sql": r"\get_ctcss_sql",
    "get_dcs_sql": r"\get_dcs_sql",
    "get_dcd": r"\get_dcd",
    "get_rptr_shift": "r",
    "get_rptr_offs": "o",
    "get_ctcss_tone": "c",
    "get_dcs_code": "d",
    "get_split_freq": "i",
    "get_split_vfo": "s",
    "get_powerstat": r"\get_powerstat",
}

# Every token that can START a command line (grouping rule): the one-shot
# long names (INTERACTIVE_CMD keys) plus ALL short-letter commands the
# bridge emits. Consecutive single-letter reads (f m i s r o c d t) are
# distinct commands — each gets its own line; if a letter were missing here
# it would be swallowed as the previous command's argument ("f m" -> the
# parser reads 'f', then 'm' becomes junk). Verified against the interactive
# table in rigctl_parse.c (the letter column) and the bridge's own argv.
_SHORT_LETTERS = frozenset(
    "fmi srocdt"          # reads (lowercase table letters)
    "V"                   # set_vfo
    "F"                   # set_freq
    "M"                   # set_mode
    "I"                   # set_split_freq
    "R"                   # set_rptr_shift
    "O"                   # set_rptr_offs
    "C"                   # set_ctcss_tone
    "D"                   # set_dcs_code
    "U"                   # set_func
    "L"                   # set_level
    "T"                   # set_ptt
    "u"                   # get_func (arg: name)
    "l"                   # get_level (arg: name)
    "S")                  # set_split_vfo (unused by the bridge, but a name)
_CMD_NAMES = frozenset(INTERACTIVE_CMD) | _SHORT_LETTERS


def session_lines(argv):
    """Group a one-shot-form token argv into interactive command lines.

    A token in _CMD_NAMES starts a new line (mapped via INTERACTIVE_CMD
    when it has an interactive form); the following non-name tokens are its
    arguments. So:
        ['f','m','i']                 -> ['f','m','i']
        ['u','VOX']                   -> ['u VOX']
        ['set_vfo','Sub','f']         -> ['V Sub','f']
        ['set_freq','145550000']      -> ['F 145550000']
        ['set_ctcss_sql','1035']      -> ['\\set_ctcss_sql 1035']
    Returns None on the invalid shape (a bare leading arg token)."""
    groups, cur = [], None
    for t in argv:
        if t in _CMD_NAMES:
            if cur is not None:
                groups.append(" ".join(cur))
            cur = [INTERACTIVE_CMD.get(str(t), str(t))]
        else:
            if cur is None:
                return None
            cur.append(str(t))
    if cur is None:
        return None
    groups.append(" ".join(cur))
    return groups

# commands that pin the session side (and which side)
_PIN_CMDS = {}
for _s in ("Main", "A"):
    _PIN_CMDS["V " + _s] = "main"
for _s in ("Sub", "B"):
    _PIN_CMDS["V " + _s] = "sub"

_SIDE_NAME = {"main": "Main", "sub": "Sub"}


class RigctlSession(object):
    """Drives ONE persistent interactive `rigctl` client for the bridge's
    lifetime, auto-respawning on death. All ops run under RigctlClient.lock —
    one in-flight batch at a time, so prompt accounting stays exact."""

    def __init__(self):
        self.proc = None
        self.rfd = None
        self.wfd = None
        self._buf = b""          # trailing prompt + partial next segment
        self.spawned_wall = 0.0  # when the current client was spawned

    def spawn(self):
        try:
            p = subprocess.Popen(
                [RIGCTL_BIN, "-m", "2", "-r", RIGCTL_HOST, "--no-restore-ai"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        except (FileNotFoundError, OSError):
            p = None
        if p is None:
            return None
        self.proc = p
        try:
            self.rfd, self.wfd = p.stdout.fileno(), p.stdin.fileno()
        except (AttributeError, ValueError):
            p = None
            self.proc = self.rfd = self.wfd = None
            return None
        # Wait for the first prompt: the NET handshake (chk_vfo, dump_state,
        # stream_caps) finishes without CI-V wire traffic, and its final
        # prompt marks the client command-ready.
        self._buf = b""
        deadline = time.time() + 4.0
        while time.time() < deadline:
            if b"Rig command:" in self._buf:
                break
            r, _, _ = _select.select([self.rfd], [], [], 0.25)
            if not r:
                continue
            try:
                chunk = _os.read(self.rfd, 65536)
            except OSError:
                chunk = b""
            if not chunk:
                break
            self._buf += chunk
        if b"Rig command:" not in self._buf:
            self.teardown()
            return None
        self.spawned_wall = time.time()
        return self

    def teardown(self):
        p = self.proc
        self.proc = self.rfd = self.wfd = None
        self._buf = b""
        # A dead client means its VFO pin history is gone — the next spawn
        # must re-pin (last_side reset to None forces that in execute).
        self.last_side = None
        if p is None:
            return
        if p.poll() is None:
            try:
                p.kill()
            except OSError:
                pass
            try:
                p.wait(timeout=2)
            except Exception:
                pass

    def alive(self):
        return self.proc is not None and self.proc.poll() is None

    def _send(self, lines):
        """Write one command per line. Returns None on success or 'pipe'."""
        try:
            _os.write(self.wfd, ("\n".join(lines) + "\n").encode())
            return None
        except (BrokenPipeError, OSError):
            time.sleep(0.2)   # let the dying client release its daemon slot
            self.teardown()
            return "pipe"

    def execute(self, argv, timeout=RIGCTL_CMD_S, side="main"):
        """Run a batch of one-shot-form commands; return the same contract as
        the old subprocess `_rigctl`: (rc, out, err).

        `out` is the flat, label-stripped response lines (one line per
        rigctl output line, in command order — m yields 2, s yields 2,
        writes yield none), exactly the shape snapshot()/write() parse.
        If the session had to be (re)established on a side that differs
        from `side`, a `V <side>` pin is prepended to the wire batch; its
        EMPTY response segment is dropped from `out`, so the positional
        shape callers expect is unchanged.
        rc: 0 = complete, no error lines · -1 = complete but an error
        response was in the batch (rig locked out) · -2 = no client ·
        -9 = pipe death · -11 = incomplete batch (session poisoned; the
        next op respawns)."""
        argv = list(argv)
        if not argv:
            return -1, "", ""
        if not self.alive():
            if self.spawn() is None:
                return -2, "", ""
        # Group the tokens into command lines: each known command name
        # starts a line and swallows the following non-name tokens as args
        # ("u","VOX" -> "u VOX"; a bare leading arg is invalid rigctl input
        # — reject rather than strand it as a command). Long names map to
        # their interactive short-letter / backslash form (INTERACTIVE_CMD)
        # — a literal "set_freq …" line would parse as "s"+junk and wedge
        # the stream.
        groups = session_lines(argv)
        if groups is None:
            return -1, "", ""
        # Side pinning. Track which side this batch ENDS on: the LAST pin
        # (V <side>) in the batch — a mid-batch flip-write-restore
        # (sub_freq/sub_level: V Sub, …, V Main) ends back on Main — or the
        # requested `side` when the batch pins itself nowhere (reads/writes
        # act on whatever VFO the session is already on). If the batch does
        # not itself begin with a pin and the session's current side differs
        # from the side it must read/write on, inject a pin as command 0.
        # A redundant pin costs 0 wire frames, but a fresh/respawned client
        # whose current-VFO is unknown would otherwise let hamlib's A-force
        # send a real C_SET_VFO frame (the per-connection VFO-A yank this
        # class exists to kill). The pin's empty response segment is dropped
        # from `out` below so the positional shape is unchanged.
        end_side = None
        for g in groups:
            _p = _PIN_CMDS.get(g.strip())
            if _p is not None:
                end_side = _p
        if end_side is None:
            end_side = side
        pin_injected = False
        if (_PIN_CMDS.get(groups[0].strip()) is None
                and getattr(self, "last_side", None) != side):
            groups = ["V " + _SIDE_NAME[side]] + groups
            pin_injected = True
        self.last_side = end_side
        n = len(groups)
        err_kind = self._send(groups)
        if err_kind:
            return (-9 if err_kind == "pipe" else -11), "", err_kind

        # collect exactly n FRESH prompt terminations; _buf already holds the
        # ready prompt from the previous batch (or the spawn banner), so
        # count relative to its existing occurrence base.
        base = self._buf.count(b"\nRig command:")
        need = base + n
        t0 = time.time()
        while self._buf.count(b"\nRig command:") < need:
            if time.time() - t0 > timeout:
                self.poison()
                return -11, "", "incomplete batch (%d/%d prompts in %.0fs)" % (
                    self._buf.count(b"\nRig command:") - base, n, timeout)
            r, _, _ = _select.select([self.rfd], [], [], 0.25)
            if not r:
                continue
            try:
                chunk = _os.read(self.rfd, 65536)
            except OSError:
                chunk = b""
            if not chunk:
                self.poison()
                return -11, "", "client EOF mid-batch (%d/%d)" % (
                    self._buf.count(b"\nRig command:") - base, n)
            self._buf += chunk

        parts = self._buf.split(b"\nRig command:")
        # parts[0] is stale text before the ready prompt; the n responses are
        # parts[1..n]; everything after that is the fresh ready prompt (+ any
        # early bytes of a later response — kept in the buffer verbatim). The
        # pin (when we injected one) is line 0 and its response is an empty
        # segment — drop it so `out` is exactly the caller's commands' lines
        # (the pin's VFO flip still happens on the wire, which is the point).
        segments = parts[2:1 + n] if pin_injected else parts[1:1 + n]
        self._buf = b"\nRig command: " + b"\nRig command: ".join(parts[1 + n:])
        vals = []
        had_error = False
        errbuf = []
        for seg in segments:
            for line in seg.decode("utf-8", "replace").splitlines():
                line = line.strip()
                if not line:
                    continue
                if line.startswith("error") and "=" in line:
                    # an error response is ONE logical value even though the
                    # daemon pads it with debug lines — fold so the
                    # positional state parse stays aligned
                    had_error = True
                    if errbuf:
                        vals.append(" ".join(errbuf))
                    errbuf = [line]
                    continue
                if errbuf:
                    errbuf.append(line)
                    continue
                for prefix in INTERACTIVE_LABELS:
                    if line.startswith(prefix):
                        vals.append(line[len(prefix):].strip())
                        break
                else:
                    vals.append(line)      # unknown label: keep verbatim
        if errbuf:
            vals.append(" ".join(errbuf))
        out = "\n".join(vals)
        rc = -1 if had_error else 0
        return rc, out, ""

    def poison(self):
        """Mark the response stream unsyncable: the next op respawns."""
        self.teardown()


SESSION = RigctlSession()

# The Sub VFO is read from the DECODED BASE->HEAD DISPLAY LINE, never by
# flipping the CI-V display VFO. The old read ran "V Sub, f, m, V Main"
# once per ~4 s poll while dual watch was on — that physically flips the
# radio's screen to Sub and back, which interrupts operator action (e.g.
# during annotated button-press capture). The base transmits its alt line
# (03/99, and on-change packed in 03/5d) exactly when the Sub VFO changes,
# so scraping ctx["screen"]["alt_freq_line"] gives the same value with zero
# display disturbance. Line format (verified, see decode_base_fields):
# "145.545 FM-N  : 2"  ->  MHz.ddd  + display mode token.
DISP2CIV_MODE = {"FM": "FM", "FMN": "FMN", "FM-N": "FMN",
                 "AM": "AM", "AMN": "AMN", "AM-N": "AMN",
                 "WFM": "WFM", "AMW": "AMW",
                 "D-STAR": "D-STAR", "DV": "D-STAR"}


def sub_from_display(ctx):
    """Scrape (freq_hz, mode, epoch) of the Sub VFO from the decoded display.
    None when no alt line has been seen (single-watch, other screen, or the
    base has not transmitted it yet)."""
    sc = ctx["screen"]
    line = sc.get("alt_freq_line")
    ts = sc.get("ts_alt")
    if not line or not ts:
        return None
    # \d{2,4}: the 1200–1300 MHz band prints four integer digits
    # ("1219.000"), which the shared FREQ_RE_STR (\d{2,3}) would miss.
    m = re.search(r"\b\d{2,4}\.\d{3}\b", line)
    if not m:
        return None
    hz = int(round(float(m.group(0)) * 1e6))
    mode = ""
    toks = line[m.end():].split()
    if toks and toks[0] in DISP2CIV_MODE:
        mode = DISP2CIV_MODE[toks[0]]
    return hz, mode, ts


# A rigctl argv token is a single word. session_lines() keeps a non-command
# token as an argument and _send() joins lines with "\n", so a string arg that
# carries a newline (or any whitespace/control char) would split into a second
# rigctl command — an injection primitive. Reject any such arg up front; the
# dispatch's except (KeyError, ValueError, TypeError) turns this into a clean
# 400 "bad args" rather than a 500.
def _rig_arg(name, val):
    s = str(val)
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7f for ch in s):
        raise ValueError("%s: invalid rigctl arg %r" % (name, s))
    return s


# Write op names accepted by /json/rig/exec -> rigctl argv.
RIG_OP = {
    "freq":         lambda a: ["set_freq", str(int(float(a["freq_hz"])))],
    # Tune the Sub VFO (VFO2) from the second wheel. set_freq acts on the
    # *selected* VFO, so select Sub, write, then restore Main — all in one
    # batched rigctl call (the display flips to Sub for a couple of hundred
    # ms then back only while the user is actively turning the VFO2 wheel).
    # Restoring Main keeps the main wheel unambiguously on VFO1.
    "sub_freq":     lambda a: ["set_vfo", "Sub", "set_freq",
                               str(int(float(a["freq_hz"]))), "set_vfo", "Main"],
    # Set a level on the Sub VFO (VFO2 / 2nd channel). The rigctld plane here
    # runs WITHOUT --vfo, so set_level acts on the *active* VFO — flip to Sub,
    # write the level, restore Main, all in one atomic batched call (same
    # flip-write-restore the sub_freq wheel uses). The radio has per-band
    # volume/squelch/power in Dualwatch; this reaches the 2nd band's.
    "sub_level":    lambda a: ["set_vfo", "Sub", "set_level", _rig_arg("level", a["level"]),
                               str(round(float(a["value"]), 6)),
                               "set_vfo", "Main"],
    "mode":         lambda a: ["set_mode", _rig_arg("mode", a["mode"]), str(int(a.get("passband", 5000)))],
    "split_freq":   lambda a: ["set_split_freq", str(int(float(a["freq_hz"])))],
    "rptr_shift":   lambda a: ["set_rptr_shift", _rig_arg("shift", a["shift"])],
    "rptr_offs":    lambda a: ["set_rptr_offs", str(int(float(a["hz"])))],
    "ctcss_tone":   lambda a: ["set_ctcss_tone", str(int(float(a["hz"])))],
    "dcs_code":     lambda a: ["set_dcs_code", str(int(float(a["code"])))],
    "ctcss_sql":    lambda a: ["set_ctcss_sql", str(int(float(a["hz"])))],
    "dcs_sql":      lambda a: ["set_dcs_sql", str(int(float(a["code"])))],
    "func":         lambda a: ["set_func", _rig_arg("func", a["func"]), str(int(a["on"] not in (False, 0, "0", "off")))],
    "level":        lambda a: ["set_level", _rig_arg("level", a["level"]), str(round(float(a["value"]), 6))],
    "powerstat":    lambda a: ["set_powerstat", str(int(a.get("on", 1)))],
    "ptt":          lambda a: ["set_ptt", "1" if a.get("on", True) else "0"],
    "vfo":          lambda a: ["set_vfo", _rig_arg("vfo", a["vfo"])],
}


# ---------------------------------------------------------------- per-VFO
# last-state persistence (the "Alt" band's known frequency in single watch)
#
# The CI-V plane (3071 ID-5100) reads and writes only the SELECTED VFO, and we
# never flip the display per poll — a flip yanks the operator's screen to VFO
# A and disturbs the display (the exact pattern the persistent session was
# introduced to remove). So the bridge keeps the LAST KNOWN (freq, mode, width)
# of BOTH VFOs in a tiny JSON file. The active band is refreshed from every
# live snapshot (its CI-V values are authoritative); the other band is carried
# forward unchanged and written through whenever a write op or the dual-watch
# display line updates it. That lets the head's "Alt" slot render the other
# band's known frequency in single watch WITHOUT ever flipping the radio to
# read it. The file is corrupt/torn-safe (atomic tmp+rename; a bad file
# degrades to empty, never a crash).
VFO_STATE_PATH = os.environ.get(
    "RADIO_BRIDGE_VFO_STATE",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "vfo_state.json"))


# the radio's ACTIVE letter (A/B, from ACTIVE_VFO) -> CI-V VFO key
_VFO_KEY_OF = {"A": "Main", "B": "Sub"}


def vfo_key_for_active(active):
    """'A'/'B' active letter -> 'Main'/'Sub' VFO key (None if unknown)."""
    return _VFO_KEY_OF.get(active)


class VfoStateStore:
    """Last-known (freq_hz, mode, width) per VFO, persisted to JSON.

    Keys 'Main' (VFO A) / 'Sub' (VFO B). Each entry: {freq, mode, width,
    wall(epoch-s)}. Thread-safe. set() merges the provided fields (absent
    args leave the stored values intact) and persists only on change. A
    corrupt or missing file simply yields an empty store — it must never
    take the bridge down."""

    def __init__(self, path=VFO_STATE_PATH):
        self.path = path
        self.lock = threading.Lock()
        self.data = self._load()

    def _load(self):
        try:
            with open(self.path) as f:
                d = json.load(f)
            if isinstance(d, dict):
                out = {}
                for k in ("Main", "Sub"):
                    v = d.get(k)
                    if isinstance(v, dict):
                        try:
                            fq = int(v.get("freq", 0) or 0)
                        except (TypeError, ValueError):
                            fq = 0
                        if fq > 0:
                            try:
                                w = int(v.get("width", 0) or 0)
                            except (TypeError, ValueError):
                                w = 0
                            e = {"freq": fq, "mode": str(v.get("mode", "")),
                                 "width": w, "wall": v.get("wall")}
                            # SQL rx fields: raw pass-through ('0'/'1' and
                            # Hz-x10 / raw-code strings); absent in old files.
                            for f in ("tsql", "csql", "dsql", "ctcss_sql",
                                      "dcs_sql"):
                                if v.get(f) is not None:
                                    e[f] = str(v.get(f))
                            out[k] = e
                        else:
                            out[k] = None
                    else:
                        out[k] = None
                return out
        except Exception:
            return {"Main": None, "Sub": None}
        return {"Main": None, "Sub": None}

    def _save_locked(self):
        if not self.path:
            return
        try:
            tmp = self.path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(self.data, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
        except Exception:
            pass      # persistence is best-effort; a write error is not fatal

    def get(self, vfo):
        with self.lock:
            return dict(self.data.get(vfo) or {})

    def set(self, vfo, freq=None, mode=None, width=None, sql=None):
        """Merge known fields into vfo's last-state; persist if changed.

        None/empty args leave the existing stored field untouched, so a
        partial refresh (e.g. only freq) never wipes mode/width. `sql` is a
        mapping of SQL rx fields (tsql/csql/dsql flags + ctcss_sql/dcs_sql
        values) to merge in — the active band's SQL settings are read on
        every snapshot, so they ride along and survive band switches."""
        with self.lock:
            prev = self.data.get(vfo) or {}
            cur = dict(prev)          # copy — mutate, then diff against prev
            if freq is not None:
                try:
                    fq = int(freq)
                except (TypeError, ValueError):
                    fq = 0
                if fq > 0:
                    cur["freq"] = fq
            if mode:
                cur["mode"] = str(mode)
            if width:
                try:
                    w = int(width)
                except (TypeError, ValueError):
                    w = 0
                if w > 0:
                    cur["width"] = w
            if sql:
                for f, val in sql.items():
                    if val is not None:
                        cur[f] = str(val)
            if cur.get("freq") and not cur.get("wall"):
                cur["wall"] = time.time()
            changed = cur != prev
            self.data[vfo] = cur or None
            if changed:
                self._save_locked()
            return dict(self.data.get(vfo) or {})

    def view(self):
        """{Main: {..., age_s}, Sub: {..., age_s}} for JSON exposure. A None
        entry (never known) stays null; age_s is null when there's no wall."""
        now = time.time()
        out = {}
        with self.lock:
            for k in ("Main", "Sub"):
                d = self.data.get(k)
                if not d:
                    out[k] = None
                else:
                    e = dict(d)
                    e["age_s"] = round(now - d["wall"], 1) if d.get("wall") else None
                    del e["wall"]
                    out[k] = e
        return out


VFO_STATE = VfoStateStore()


class RigctlClient:
    """Serializes rigctl writes and serves cached state snapshots.

    The rigctld daemon is single-rig, so concurrent writes would race on the
    CI-V line; the lock makes ops atomic. State reads ride the same lock (they
    are cheap against a live rig: a full snapshot is ~1 s)."""

    def __init__(self):
        self.lock = threading.Lock()
        self._reading = False
        self.state = None          # last good snapshot
        self.state_wall = 0.0
        self.live = None           # None unknown, True/False last liveness
        self.live_wall = 0.0
        self.err = ""
        self.cmdlog = []           # ring of {wall, op, ok, msg}
        self.cmdlog_lock = threading.Lock()
        # Auto CI-V snapshot loop (UI-togglable). The default is env-overridable:
        # RADIO_BRIDGE_AUTO_POLL=off starts it parked. On the reference rig the
        # continuous rigctl reads kept the marginal base CP210x in a
        # "failed to get comm status: -121" storm and the base link flapped
        # dead seconds at a time, silently killing macro/key injection
        # (2026-11-03). The UI toggle still works in both directions.
        self.auto_poll = os.environ.get(
            "RADIO_BRIDGE_AUTO_POLL", "on").lower() in ("on", "1", "true")
        self.poll_wall = 0.0       # when the auto-poll gate last changed
        # Wall time of the last Sub-level flip-READ attempt. Per-band (VFO2)
        # levels are seeded by a flip-read only when we actually need fresh
        # values: the first read (bootstrap), or while in dual watch with none
        # of the level values to carry (e.g. the operator cycled dual watch
        # off/on and the single-watch snapshots dropped them). Otherwise they
        # are carried forward flip-free. A 10 s cooldown bounds a retry so a
        # persistently-failing Sub read degrades to one flip per 10 s, never
        # a per-poll flip loop (the banned pattern that disturbs the operator
        # and corrupts annotated captures).
        self._sub_lvl_try_wall = 0.0

    def _rigctl(self, argv, timeout, side="main"):
        """One command batch via the PERSISTENT session (Option 1). Returns
        the same (rc, out, err) contract the one-shot rigctl subprocess
        used to: out is one line per rigctl output, label-stripped, in
        command order (m yields 2, s yields 2, writes yield none).
        `side` is the session side the batch must run on (the caller's
        tracked active VFO); a side change costs one pin, redundant side
        costs zero wire frames."""
        try:
            return SESSION.execute(argv, timeout, side=side)
        except Exception as e:      # defensive: session bugs must not kill
            return -11, "", str(e)[:160]     # the bridge

    def _cur_side(self):
        """The side chip ops must target right now: the tracked active VFO
        (A/B chip macro plays + physical head presses; see ACTIVE_VFO).
        Unknown since bridge start => Main (the display default)."""
        return "sub" if ACTIVE_VFO.get("vfo") == "B" else "main"

    @staticmethod
    def _track_side_of(argv):
        """Which side a batch of one-shot argv ENDS on, or None when the
        batch doesn't pin one itself: the LAST set_vfo in the batch (the
        sub_freq/sub_level flip-write-restore batches end back on Main)."""
        end = None
        for i, t in enumerate(argv):
            if t == "set_vfo" and i + 1 < len(argv):
                end = _PIN_CMDS.get("V " + str(argv[i + 1]))
        return end

    def _live_once(self):
        """One get_freq: fast answer => live. Result cached in self.

        Runs on the TRACKED side (not a blind Main): the session is pinned
        there exactly when the side actually changed (0 wire frames
        otherwise), so a liveness probe of a B-watching radio never flips
        it back to A."""
        rc, out, err = self._rigctl(["f"], RIGCTL_LIVENESS_S,
                                    side=self._cur_side())
        self.live = rc == 0 and out.strip().isdigit()
        self.live_wall = time.time()
        self.err = "" if self.live else (out.strip()[:120] or err[:120] or "no reply")
        return self.live

    def _log_op(self, op, ok, msg=""):
        with self.cmdlog_lock:
            self.cmdlog.append({"wall": time.strftime("%H:%M:%S"),
                                "op": op, "ok": ok, "msg": msg[:160]})
            self.cmdlog = self.cmdlog[-100:]
        return dict(self.cmdlog[-1])

    def snapshot(self, force=False):
        """Full state read in ONE rigctl invocation, no display disturbance.

        `force` decides whether this call may reach the wire:
          - force=False (the UI's periodic /json/rig/state loop) shells to
            rigctl only while the auto-poll gate is ON (POST /json/rig/poll).
            With the gate OFF it serves the last good snapshot (advancing
            stale age) and NO rigctl process is ever spawned — server-side,
            so it holds for every open tab including background-paused ones,
            where a browser-side stop would never fully stop the loop.
          - force=True (the Manual Refresh button) always performs a fresh
            wire read, even while the loop is parked: one operator-commanded
            read, never a loop.

        Main VFO freq/mode come from CI-V (f/m read the selected display VFO,
        which we never flip). The Sub VFO is NOT read via CI-V -- the old read
        appended "V Sub, f, m, V Main" per poll, which physically flips the
        radio's screen to Sub and back and interrupts the operator (notably
        during annotated button-press capture). Instead the Sub line is
        scraped from the decoded base->head display the bridge already
        receives passively (sub_from_display): zero CI-V traffic to the Sub
        VFO, and the same value the operator sees, updated on every Sub
        change.

        Non-blocking for the UI poller: if a read is already in flight (which
        against a dead rig takes up to RIGCTL_CMD_S), serve the last good
        snapshot immediately instead of queueing. A failed/timed-out read
        means the rig is unavailable (repeater mode engaged or unpowered) --
        the cached state is returned marked stale, and live=False lets the UI
        offer the actionable fix (repeater-OFF macro)."""
        if not force and not self.auto_poll:
            return self.cached_state()
        if self._reading:
            return self.cached_state()
        self._reading = True
        try:
            with self.lock:
                if (not force and self.state is not None and self.live
                        and time.time() - self.state_wall < 4.0):
                    return self.cached_state()
                # One-time bootstrap on the FIRST read after a bridge start:
                # the decoded display lines are still empty at that point
                # (the base transmits them only on change, and none has
                # happened since boot), so read the Sub VFO over CI-V once
                # to seed the state. Every subsequent poll is flip-free:
                # Sub then comes from the passively-decoded display line.
                # Never done while a capture session is live — a capture is
                # exactly the moment the display must not flip; the Sub
                # value simply waits for the first decoded display line.
                bootstrap = (self.state is None
                             and not (CAP is not None and CAP.active))
                prev_dual = bool(self.state and
                                 self.state.get("dual_watch") in ("1", 1))
                # Carry the previous snapshot's per-band (VFO2) levels forward.
                # In single VFO the Sub level fields drop out of the snapshot,
                # so the carry is what keeps the last set values — the CI-V
                # plane reads levels only on the *active* VFO and we never
                # re-read them per poll.
                _carry = {k: (self.state.get(k) if self.state else None)
                          for k in ("sub_af", "sub_sql", "sub_rfpower")}
                # Flip-read the Sub VFO (freq, mode, width + per-band levels)
                # only when we actually need fresh values: the first read
                # (bootstrap), or while in dual watch with none of the three
                # levels carried from the previous snapshot (e.g. the operator
                # cycled dual watch off/on and the intervening single-watch
                # polls dropped them). Otherwise the per-band levels ride the
                # carry. A 10 s cooldown bounds a retry so a persistently
                # failing Sub read degrades to one flip per 10 s, never a
                # per-poll flip loop — the banned pattern that disturbs the
                # operator and corrupts annotated captures.
                # The decoded display alt line is a passive pre-read signal of
                # dual watch (the base transmits it whenever the Sub VFO is
                # showing), so use it together with the previous snapshot's
                # dual flag to know we're in a dual-watch context before the
                # wire read tells us.
                in_dual_ctx = prev_dual or bool(sub_from_display(CTX))
                _prev_levels_ok = (all(v is not None for v in _carry.values()))
                want_subread = (
                    not (CAP is not None and CAP.active)
                    and (time.time() - self._sub_lvl_try_wall) >= 10.0
                    and (bootstrap or (in_dual_ctx and not _prev_levels_ok)))
                sub_argv = (["V", "Sub", "f", "m", "l", "AF", "l", "SQL",
                             "l", "RFPOWER", "V", "Main"] if want_subread else [])
                # Read on the TRACKED active VFO: the session pins there
                # only when its side actually differs (0 wire frames while
                # the operator stays put), so a refresh of a radio the
                # operator is looking at B no longer flips the display to A.
                rc, out, err = self._rigctl(
                    [a for c in STATE_CMDS for a in c] + sub_argv,
                    RIGCTL_CMD_S, side=self._cur_side())
                lines = out.splitlines()
                if rc == 0 and len(lines) >= STATE_LINECOUNT and \
                        not lines[0].startswith("error"):
                    st = dict(zip(STATE_LABELS, lines[:STATE_LINECOUNT]))
                    dual = st.get("dual_watch") in ("1", 1)
                    # The radio is reachable, so a flip-read actually happened:
                    # stamp the cooldown. A FAILED read (rig down / repeater
                    # mode) does NOT consume the window — an unreachable radio
                    # can't be disturbed by our flip, and there is no per-poll
                    # loop risk while it is down — so the first reachable read
                    # after downtime still seeds immediately.
                    if want_subread:
                        self._sub_lvl_try_wall = time.time()
                    # Per-band (VFO2) levels: prefill from the carry; the
                    # flip-read overwrites them with fresh values below.
                    for k in ("sub_af", "sub_sql", "sub_rfpower"):
                        st[k] = _carry[k]
                    # Sub VFO values from the flip-read batch (f, m, and the
                    # per-band l AF/SQL/RFPOWER). `m` yields 2 lines, so:
                    #   +0 freq, +1 mode, +2 width, +3 AF, +4 SQL, +5 RFPOWER
                    if want_subread and len(lines) > STATE_LINECOUNT \
                            and lines[STATE_LINECOUNT].strip().isdigit():
                        st["sub_freq"] = lines[STATE_LINECOUNT].strip()
                        if len(lines) > STATE_LINECOUNT + 1:
                            mm = lines[STATE_LINECOUNT + 1].strip()
                            if mm and not mm.lower().startswith("error"):
                                st["sub_mode"] = mm
                        if len(lines) > STATE_LINECOUNT + 2:
                            w = lines[STATE_LINECOUNT + 2].strip()
                            if w.isdigit():
                                st["sub_width"] = w
                        for lbl, idx in (("sub_af", STATE_LINECOUNT + 3),
                                         ("sub_sql", STATE_LINECOUNT + 4),
                                         ("sub_rfpower", STATE_LINECOUNT + 5)):
                            if len(lines) > idx:
                                lv = lines[idx].strip()
                                if lv and not lv.lower().startswith("error"):
                                    st[lbl] = lv
                    # Sub VFO from the decoded display line (no display flip).
                    if dual:
                        disp = sub_from_display(CTX)
                        if disp:
                            st["sub_freq"] = str(disp[0])
                            if disp[1]:
                                st["sub_mode"] = disp[1]
                        elif self.state and "sub_freq" in self.state:
                            # No alt line decoded yet (e.g. just switched
                            # into dual watch) -- carry the last known value.
                            st["sub_freq"] = self.state["sub_freq"]
                            if self.state.get("sub_mode"):
                                st["sub_mode"] = self.state["sub_mode"]
                        # Sub passband: the display line carries no width, so
                        # keep the last known one (or default).
                        if self.state and self.state.get("sub_width"):
                            st["sub_width"] = self.state["sub_width"]
                    # Per-VFO last-state persistence (the "Alt" band in single
                    # watch). The ACTIVE band is the one CI-V just read (its
                    # freq/mode are authoritative); in dual watch the Sub line
                    # was also resolved from the display, so persist it too.
                    # In single watch we only know the active band this poll —
                    # the other band is carried forward from the file (never
                    # re-read without a display flip).
                    _active_key = vfo_key_for_active(ACTIVE_VFO.get("vfo"))
                    # SQL rx settings of the active band: read on every
                    # snapshot (tsql/csql/dsql flags + ctcss_sql/dcs_sql
                    # values) — stored so the Alt slot can show the other
                    # band's sub-audible in single watch.
                    _sql = {f: st.get(f) for f in ("tsql", "csql", "dsql",
                                                   "ctcss_sql", "dcs_sql")}
                    if _active_key in ("Main", "Sub"):
                        VFO_STATE.set(_active_key, freq=st.get("freq"),
                                      mode=st.get("mode"), width=st.get("width"),
                                      sql=_sql)
                    else:
                        # Active side unknown since bridge start: assume Main
                        # (the display default) so Main still gets a seed.
                        VFO_STATE.set("Main", freq=st.get("freq"),
                                      mode=st.get("mode"), width=st.get("width"),
                                      sql=_sql)
                    if dual:
                        _subf = st.get("sub_freq")
                        if _subf and str(_subf).isdigit():
                            VFO_STATE.set("Sub", freq=int(_subf),
                                          mode=st.get("sub_mode"),
                                          width=st.get("sub_width"))
                    self.state = st
                    self.state_wall = time.time()
                    self._live_once_cached()
                else:
                    self._live_once()
                    if not self.live:
                        self.err = (err or out[:160]).strip()[:160] or self.err
        finally:
            self._reading = False
        return self.cached_state()


    def _live_once_cached(self):
        if self.live is None or time.time() - self.live_wall > 4.0:
            self._live_once()

    def poll_state(self):
        """Auto-poll gate status (GET /json/rig/poll, open read)."""
        return {"auto_poll": bool(self.auto_poll),
                "poll_wall": self.poll_wall}

    def set_auto_poll(self, on, actor_op=""):
        """Toggle the auto CI-V snapshot loop (POST /json/rig/poll, JWT-gated).

        OFF parks the loop server-side: /json/rig/state then serves the last
        good snapshot forever (advancing stale age) and no rigctl process is
        spawned — the clean CI-V silence an annotated button-press capture
        needs, from ANY open tab (a paused background tab still schedules
        its 2.5 s fetch, browser-clamped to ~1/min, so a browser-side stop
        alone would never fully stop the loop). Manual refresh and
        operator writes still reach the rig through their own paths.
        `actor_op` is an alternate op name for the ring log when the toggle
        is driven by something other than the button (capture start/stop)."""
        on = bool(on)
        if on != self.auto_poll:
            with self.lock:
                self.auto_poll = on
                self.poll_wall = time.time()
        self._log_op(actor_op if actor_op else ("poll_on" if on else "poll_off"), True)
        return self.auto_poll

    def wait_idle(self, timeout_s=5.0):
        """Block until no CI-V read is in flight (bounded).

        set_auto_poll(False) only stops the NEXT poll from reaching the
        wire; a read already mid-flight (up to ~1 s against a live rig)
        would otherwise overlap the first injected frame. A macro is
        exactly a clean button-press sequence, so wait it out — capped,
        because against a dead rig a read can run to RIGCTL_CMD_S."""
        deadline = time.time() + timeout_s
        while self._reading and time.time() < deadline:
            time.sleep(0.02)
        return True

    def cached_state(self):
        return {
            "live": bool(self.live),
            "stale": self.state is not None and
                     time.time() - self.state_wall > 10.0,
            "age_s": round(time.time() - self.state_wall, 1)
                     if self.state else None,
            "error": self.err if not self.live else "",
            "host": RIGCTL_HOST,
            "state": self.state,
            # Last-known (freq/mode/width) per VFO, persisted across the
            # single-watch gaps where CI-V can't read the non-selected band
            # without a display flip. The head's Alt slot renders the OTHER
            # band from here.
            "vfo_state": VFO_STATE.view(),
        }

    def write(self, op, args):
        """Run one write op. Returns (ok, {op, msg})."""
        if op not in RIG_OP:
            return False, self._log_op(op, False, "unknown op")
        try:
            argv = RIG_OP[op](args)
        except (KeyError, ValueError, TypeError) as e:
            return False, self._log_op(op, False, "bad args: %s" % e)
        # Chip ops target the tracked active VFO — the single-watch A/B
        # feature: with the radio on B, "set the TSQL tone" must reach B,
        # not A. (sub_freq/sub_level pin their own side mid-batch and so
        # are unaffected; a bare write runs on the tracked side.)
        side = self._track_side_of(argv) or self._cur_side()
        with self.lock:
            rc, out, err = self._rigctl(argv, RIGCTL_CMD_S, side=side)
        ok = rc == 0
        msg = (out.strip() or err).strip()
        if ok and op == "sub_level":
            # Keep the VFO2 level cache honest so the flip-free carry (which
            # reads self.state, never the wire, between dual-watch entries)
            # reflects the write immediately instead of the pre-write value.
            with self.lock:
                if self.state is None:
                    self.state = {}
                self.state["sub_" + str(args.get("level", "")).lower()] = \
                    str(round(float(args["value"]), 6))
        if op in ("ptt", "powerstat"):
            # confirm the radio actually took it (stateful ops)
            with self.lock:
                rc2, out2, _ = self._rigctl(["t"] if op == "ptt"
                                            else ["get_powerstat"], 5.0)
            if rc2 == 0 and out2.strip():
                msg = msg or "confirmed: " + out2.strip()[:40]
        # keep the state cache honest after a write
        self.state_wall = 0.0
        # Persist the write to the target VFO's last-state immediately, so the
        # head's Alt/Main slot reflects a single-watch change the moment the
        # operator makes it — even if they switch bands before the next
        # auto-poll snapshot lands. A bare freq/mode write runs on the tracked
        # active side; sub_* batches self-pin (they end on Main).
        if ok:
            wkey = self._target_vfo_key(argv)
            if op == "freq":
                try:
                    VFO_STATE.set(wkey, freq=int(float(args.get("freq_hz"))))
                except (TypeError, ValueError):
                    pass
            elif op == "mode":
                # keep the stored width; width itself rides the mode op too
                VFO_STATE.set(wkey, mode=args.get("mode"),
                              width=args.get("passband"))
            elif op in ("ctcss_sql", "dcs_sql"):
                # rx sub-audible value write (the SQL TYPE chip's tone/code):
                # persist the value for the band it was written to. The TYPE
                # flags (tsql/csql/dsql) are owned by the func ops + snapshots
                # — a tone write happens under TSQL *or* CSQL, so it must not
                # guess which flag is the live one.
                try:
                    VFO_STATE.set(wkey, sql={op: int(float(args.get("hz" if op == "ctcss_sql" else "code")))})
                except (TypeError, ValueError):
                    pass
            elif op == "func" and args.get("func") in ("TSQL", "CSQL", "DSQL"):
                # SQL type toggle: store the flag state (on -> "1", off -> "0").
                on = str(1 if args.get("on") not in (False, 0, "0", "off") else 0)
                VFO_STATE.set(wkey, sql={args.get("func").lower(): on})
        return ok, self._log_op(op, ok, msg)

    def write_argv(self, argv, op="batch"):
        """Run a pre-built rigctl argv batch in one session call. Returns
        (ok, {op, msg}) like write(). Used by the scheduler's VFO-B sub-batch:
        the batch is self-pinning (starts `set_vfo Sub`, ends `set_vfo Main`),
        so it reaches the Sub VFO without disturbing the operator's display —
        the same flip-write-restore the sub_freq wheel uses, just multi-op."""
        if not argv:
            return False, self._log_op(op, False, "empty batch")
        side = self._cur_side()
        with self.lock:
            rc, out, err = self._rigctl(list(argv), RIGCTL_CMD_S, side=side)
        ok = rc == 0
        msg = (out.strip() or err).strip()
        if ok:
            # keep the state cache honest after a write (same as write())
            self.state_wall = 0.0
        return ok, self._log_op(op, ok, msg)

    def capture_flip_read(self):
        """One-shot dual-VFO flip-read for profile CAPTURE.

        The CI-V plane reads only the SELECTED VFO, and we never flip per poll
        (a flip yanks the operator's screen). Capture is operator-initiated, so
        a brief display flip to read BOTH bands' full per-channel state —
        including VFO B's CTCSS/DCS tone + squelch, the documented capture gap
        that a normal snapshot leaves null — is acceptable. One batched call:
        pin Main, read VFO A + radio-level; pin Sub, read VFO B; restore the
        operator's current side (the display ends where it started). Returns a
        profile-shaped dict {vfo_a, vfo_b, radio, xband_rpt, macros}; the
        caller fills xband_rpt from the decoded RPT state. None on a failed
        read (e.g. repeater mode locking CI-V out — turn it off and retry)."""
        restore = "Sub" if ACTIVE_VFO.get("vfo") == "B" else "Main"
        vfo_read = ["f", "m", "c", "d", "get_ctcss_sql", "get_dcs_sql",
                    "l", "AF", "l", "SQL", "l", "RFPOWER"]      # 10 lines
        radio_read = ["i", "s", "r", "o", "get_powerstat",
                      "u", "VOX", "u", "TONE", "u", "DUAL_WATCH",
                      "l", "MICGAIN", "l", "VOXGAIN"]            # 11 lines
        argv = (["set_vfo", "Main"] + vfo_read + radio_read +
                ["set_vfo", "Sub"] + vfo_read +
                ["set_vfo", restore])                            # 31 out lines
        with self.lock:
            rc, out, err = self._rigctl(argv, RIGCTL_CMD_S,
                                        side=self._cur_side())
        lines = [l.strip() for l in out.splitlines()]
        if rc != 0 or len(lines) < 31:
            self._log_op("capture_flip_read", False,
                         (err or out[:120]).strip() or "short read")
            return None

        def num(i):
            v = lines[i].strip()
            if not v or v.lower().startswith("error"):
                return None
            try:
                f = float(v)
                return int(f) if f == int(f) else f
            except ValueError:
                return v

        def flag(i):
            return 1 if lines[i].strip() in ("1", 1, True) else 0

        def tone_block(base):
            ct = num(base + 3)
            dc = num(base + 4)
            ctcss_sql = flag(base + 5)
            dcs_sql = flag(base + 6)
            return {
                "freq_hz": num(base),
                "mode": lines[base + 1] or None,
                "passband": num(base + 2),
                # tone/code only meaningful when that SQL type is on
                "ctcss_tone_hz": (float(ct) if isinstance(ct, (int, float))
                                  else None) if ctcss_sql else None,
                "dcs_code": (int(dc) if isinstance(dc, (int, float))
                             else None) if dcs_sql else None,
                "ctcss_sql": ctcss_sql,
                "dcs_sql": dcs_sql,
                "af": num(base + 7),
                "sql": num(base + 8),
                "rfpower": num(base + 9),
            }

        vfo_a = tone_block(0)      # Main block: lines 0..9
        vfo_b = tone_block(21)     # Sub block:  lines 21..30
        split = {"freq_hz": num(10)} if num(10) is not None else None
        radio = {
            "active_vfo": ACTIVE_VFO.get("vfo"),
            "powerstat": flag(15),
            "split": split,
            "rptr_shift": (lines[13] or None),
            "rptr_offs_hz": num(14),
            "func_vox": flag(16),
            "func_tone": flag(17),
            "func_dual_watch": flag(18),
            "level_micgain": num(19),
            "level_voxgain": num(20),
        }
        prof = {"vfo_a": vfo_a, "vfo_b": vfo_b, "radio": radio,
                "xband_rpt": None, "macros": []}
        self._log_op("capture_flip_read", True)
        return prof

    def _target_vfo_key(self, argv):
        """Which VFO key ('Main'/'Sub') a write batch targets: the LAST
        set_vfo in the batch (the sub_* flip-batches end on Main); otherwise
        the tracked active side. Unknown -> 'Main' (the display default)."""
        end = None
        for i, t in enumerate(argv):
            if t == "set_vfo" and i + 1 < len(argv):
                nxt = str(argv[i + 1]).lower()
                if nxt == "main":
                    end = "Main"
                elif nxt == "sub":
                    end = "Sub"
                else:
                    end = None
        if end in ("Main", "Sub"):
            return end
        return "Sub" if ACTIVE_VFO.get("vfo") == "B" else "Main"


RIGCTL = RigctlClient()

# ---------------------------------------------------------------- detection
BASE_SIG = {b"\x00\xe1": "telemetry", b"\x01\x94": "status", b"\x04\x40": "seq",
            b"\x01\x64": "softkeys", b"\x02\xac": "cmd", b"\x00\x88": "display",
            b"\x00\x55": "display", b"\x00\x57": "display"}


def sniff(port, seconds=2.5):
    res = {"port": port, "bytes": 0, "sign": {},
           "base_score": 0, "head_score": 0, "err": ""}
    try:
        s = serial.Serial(port, BAUD, timeout=0)
    except Exception as e:
        res["err"] = str(e)
        return res
    buf = bytearray()
    t0 = time.time()
    while time.time() - t0 < seconds:
        try:
            n = s.in_waiting
            if n:
                d = s.read(n)
                res["bytes"] += len(d)
                buf += d
                for pl, _j in parse_frames(buf):
                    sig = pl[:2] if len(pl) >= 2 else b""
                    if sig in BASE_SIG:
                        res["sign"][BASE_SIG[sig]] = res["sign"].get(BASE_SIG[sig], 0) + 1
                    elif pl == b"\x00\x00":
                        res["sign"]["poll"] = res["sign"].get("poll", 0) + 1
                    elif sig == b"\x10" and len(pl) >= 4 and pl[1] != 0:
                        res["sign"]["key"] = res["sign"].get("key", 0) + 1
        except Exception as e:
            res["err"] = str(e)
            break
    s.close()
    res["base_score"] = sum(v for k, v in res["sign"].items() if k not in ("poll", "key"))
    res["head_score"] = res["sign"].get("poll", 0) + res["sign"].get("key", 0)
    return res


def cmd_detect(ports):
    print("sniffing %s for 2.5 s each ..." % ", ".join(ports))
    results = [sniff(p) for p in ports]
    for r in results:
        print("\n%s  bytes=%d  sig=%s  %s" % (
            r["port"], r["bytes"], r["sign"] or "-", r["err"] or ""))
        if r["bytes"] == 0:
            print("   -> idle/no traffic")
            continue
        if r["base_score"] > r["head_score"] and r["base_score"] > 0:
            print("   -> BASE adapter (hears base unit TX)  -> --port-base")
        elif r["head_score"] > 0:
            print("   -> HEAD adapter (hears head unit TX)  -> --port-head")
        else:
            print("   -> unrecognized traffic")
    total = sum(r["base_score"] + r["head_score"] for r in results)
    if total == 0:
        print("\nNo recognizable traffic on either port. Is the radio cabled "
              "and powered? Specify manually: run --port-base ... --port-head ...")
        return 2
    base = max(results, key=lambda r: r["base_score"])
    head = max(results, key=lambda r: r["head_score"])
    print("\nsuggested:  --port-base %s  --port-head %s" % (base["port"], head["port"]))
    return 0


# ---------------------------------------------------------------- http
HTML = r"""<!doctype html>
<html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Radio Bridge</title>
<style>
:root{--bg:#0d1117;--panel:#161b22;--line:#30363d;--txt:#e6edf3;--dim:#8b949e;--acc:#58a6ff;--ok:#3fb950;--warn:#f85149;}
*{box-sizing:border-box}body{background:var(--bg);color:var(--txt);font:13px/1.45 ui-monospace,Menlo,Consolas,monospace;margin:0;padding:14px}
h1{font-size:16px;margin:0 0 10px}.top{display:flex;gap:10px;flex-wrap:wrap;align-items:center;margin-bottom:10px}
.pill{background:var(--panel);border:1px solid var(--line);border-radius:16px;padding:3px 10px;font-size:12px;color:var(--dim)}
.pill.big{font-size:15px;font-weight:bold;color:var(--txt);border-color:var(--acc)}
.pill.on{border-color:var(--ok);color:var(--ok)}.pill.off{color:var(--dim)}
.pill.err{border-color:var(--warn);color:var(--warn)}
button{background:var(--panel);color:var(--txt);border:1px solid var(--line);border-radius:6px;padding:5px 10px;font:inherit;cursor:pointer}
button:hover{border-color:var(--acc)}button.danger{border-color:var(--warn);color:var(--warn)}
.grid{display:flex;gap:14px;flex-wrap:wrap;align-items:flex-start}
.col{display:flex;flex-direction:column;gap:10px;flex:1 1 340px;min-width:320px}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:10px}
.panel h2{font-size:12px;margin:0 0 8px;color:var(--dim);text-transform:uppercase;letter-spacing:.07em}
.ev{border-top:1px solid var(--line);padding:5px 0}.ev:first-child{background:rgba(88,166,255,.12)}
.ev .t{color:var(--dim);font-size:12px}.ev .c{color:var(--acc)}.ev .n{color:var(--ok)}
.ev .inj{color:var(--warn);font-size:11px}
input{background:var(--bg);color:var(--txt);border:1px solid var(--line);border-radius:5px;padding:4px 6px;font:inherit;width:100%}
.row{display:flex;gap:6px;align-items:center;margin:6px 0;flex-wrap:wrap}
.note{color:var(--dim);font-size:11px;margin-top:6px}
</style></head>
<body>
<h1>Radio Bridge &mdash; base &harr; head (emulate the head)
 <span class="pill" id="st">connecting&hellip;</span></h1>
<div class="top">
  <span class="pill big" id="rpt" style="display:none"></span>
  <span class="pill">status <b id="stline">&mdash;</b></span>
  <span class="pill">freqs <b id="freqs">&mdash;</b></span>
  <span class="pill" id="rates">&mdash;</span>
  <span class="pill" id="ports"></span>
</div>
<div class="grid">
 <div class="col">
  <div class="panel"><h2>inject as head (delivered to the base)</h2>
    <div class="row">
      <input id="icode" placeholder="code 0xNN" size="9">
      <input id="iscreen" placeholder="screen" size="7" value="0x03">
      <input id="ihold" placeholder="hold ms" size="7" value="160">
      <button onclick="pressCode()">press</button>
    </div>
    <div class="row" id="quick"></div>
    <h2 style="margin-top:10px">macros (verified tap sequences)</h2>
    <div id="macros"></div>
    <div class="note">Injection waits for an idle gap on the head unit's TX;
    every injected byte is logged below <span style="color:var(--warn)">[bridge]</span>.</div>
  </div>
  <div class="panel"><h2>capture both directions</h2>
    <input id="caplabel" placeholder="label (e.g. scan mode on)">
    <div class="row">
      <button id="capstart" onclick="capStart()">&#9679; start</button>
      <button id="capstop" class="danger" onclick="capStop()" style="display:none">&#9632; done</button>
      <span class="pill" id="capst"></span>
    </div>
    <div class="note" id="capinfo"></div>
  </div>
  <div class="panel" id="powerpanel" style="display:none"><h2>head display power</h2>
    <div class="row">
      <button id="powbtn" onclick="powerToggle()">&#9211; toggle display</button>
      <span class="pill" id="powst"></span>
    </div>
    <div class="note" id="powinfo">Wireless head: shorts RJ12 pin 1 to ground via the
    edge GPIO (the physical power-button press), then releases.</div>
  </div>
 </div>
 <div class="col">
  <div class="panel"><h2>live log &mdash; physical presses &middot; injections &middot; base cmds</h2>
    <div id="log" style="max-height:440px;overflow-y:auto"></div>
  </div>
 </div>
</div>
<script>
let lastSeq=0;
const quick=[["0x01","0x03"],["0x12","0x03"],["0x09","0x06"],["0x07","0x05"],["0x05","0x05"],["0x9b","0x03"]];
async function jget(u){const r=await fetch(u);return r.json();}
async function jpost(u,o){const r=await fetch(u,{method:"POST",body:JSON.stringify(o)});return r.json();}
function esc(s){return String(s).replace(/</g,"&lt;");}
async function pressCode(){
 const c=document.getElementById("icode").value.trim()||"0x12";
 const s=document.getElementById("iscreen").value.trim()||"0x03";
 const h=parseInt(document.getElementById("ihold").value||"160",10);
 const code=(c.toLowerCase().startsWith("0x"))?parseInt(c.slice(2),16):parseInt(c,16);
 const r=await jpost("/json/press",{code:code,screen:s,hold_ms:h});
 if(!r.ok)alert("inject failed: "+(r.error||""));
}
async function pressQuick(hex,screen){
 const r=await jpost("/json/press",{code:parseInt(hex.slice(2),16),screen:screen,hold_ms:160});
 if(!r.ok)alert("inject failed: "+(r.error||""));
}
async function playMacro(n){
 if(!confirm('Play "'+n+'" onto the bus?'))return;
 const r=await jpost("/json/macro",{name:n});
 if(!r.ok)alert("play failed: "+(r.error||""));
}
function capStart(){jpost("/json/capture/start",{label:document.getElementById("caplabel").value});}
async function capStop(){const r=await jpost("/json/capture/stop",{});if(r.ok)alert("saved "+r.meta.duration_s+"s. Tell the agent to analyze it.");}
async function powerToggle(){
 const b=document.getElementById("powbtn");b.disabled=true;
 const r=await jpost("/json/power/toggle",{});
 if(!r.ok){alert("power toggle failed: "+(r.error||""));b.disabled=false;}
 else{document.getElementById("powst").textContent="pressed \u2014 check the head";setTimeout(()=>{b.disabled=false;},1500);}
}
let names={};
function evHtml(e){
 if(e.kind==="base-cmd")
   return '<div class="ev"><span class="t">'+e.wall+'</span> <span class="c">BASE CMD '+esc(e.cmd)+'</span> <span class="n">'+esc(e.desc)+'</span></div>';
 const inj=e.injected?' <span class="inj">[bridge]</span>':' <span class="t">['+esc(e.source||"?")+']</span>';
 const nm=e.name?' <span class="n">'+esc(e.name)+'</span>':'';
 const scr=(e.screen!=null?(' scr 0x'+e.screen.toString(16)):'');
 return '<div class="ev"><span class="t">'+e.wall+'</span> <span class="c">'+(e.hex||e.payload)+'</span>'+scr+nm+inj+'</div>';
}
async function poll(){
 try{
  const st=await jget("/json/state");
  const both=st.ports.base_up&&st.ports.head_up;
  document.getElementById("st").textContent=both?"bridging":"PORT ISSUE "+(st.ports.base_err||st.ports.head_err||"");
  document.getElementById("st").className="pill "+(both?"on":"err");
  const rpt=document.getElementById("rpt");
  if(st.rpt!=null){rpt.style.display="";rpt.textContent="RPT "+(st.rpt?"ON":"OFF");rpt.className="pill big "+(st.rpt?"on":"off");}
  document.getElementById("stline").textContent=st.status_line||"-";
  document.getElementById("freqs").textContent=(st.freqs&&st.freqs.length)?st.freqs.join(", "):"-";
  document.getElementById("rates").textContent=
   "base&rarr;head "+Math.round(st.rates.base_rx)+"B/s &nbsp; head&rarr;base "+Math.round(st.rates.head_rx)+"B/s";
  document.getElementById("ports").textContent=
   "base-adapter:"+st.port_base+"  head-adapter:"+st.port_head+"  injects:"+st.injects+"  polls:"+st.polls+(st.opener_warn?" \u26a0other-opener!":"");
  names=st.names||{};
  const q=document.getElementById("quick");
  if(!q.children.length) q.innerHTML=quick.map(x=>'<button onclick="pressQuick(\''+x[0]+'\',\''+x[1]+'\')">'+(names[x[0]]||x[0])+'</button>').join("");
  const m=document.getElementById("macros");
  if(st.macros&&st.macros.length) m.innerHTML=st.macros.map(n=>'<div class="row"><button onclick="playMacro('+JSON.stringify(n)+')">\u25b6 '+esc(n)+'</button></div>').join("");
  const pl=await jget("/json/presslog?since="+lastSeq);
  lastSeq=pl.next||lastSeq;
  const box=document.getElementById("log");
  for(const e of pl.events){const d=document.createElement("div");d.innerHTML=evHtml(e);box.insertBefore(d.firstElementChild,box.firstChild);}
  while(box.children.length>80)box.removeChild(box.lastChild);
  const cap=await jget("/json/capture");
  document.getElementById("capstart").style.display=cap.active?"none":"";
  document.getElementById("capstop").style.display=cap.active?"":"none";
  document.getElementById("capst").textContent=cap.active?("REC "+cap.dur.toFixed(0)+"s base "+cap.nbytes.base+" head "+cap.nbytes.head):"";
  document.getElementById("capinfo").textContent=cap.active?"capturing both directions\u2026":"injected bytes are recorded in the base-side file.";
  const pw=st.power||{};
  document.getElementById("powerpanel").style.display=pw.enabled?"":"none";
  if(pw.enabled){
   document.getElementById("powbtn").disabled=!!pw.busy;
   document.getElementById("powinfo").textContent="GPIO "+pw.pin+" \u00b7 hold "+pw.hold_s+"s"+(pw.last_actor?(" \u00b7 last: "+esc(pw.last_actor)):"")+(pw.busy?" \u2014 pressing\u2026":"");
  }
 }catch(e){document.getElementById("st").textContent="OFFLINE";document.getElementById("st").className="pill err";}
}
poll();setInterval(poll,500);
</script></body></html>
"""


def opener_check(ports):
    me = os.getpid()
    found = []
    for pid in os.listdir("/proc"):
        if not pid.isdigit() or int(pid) == me:
            continue
        try:
            fds = os.listdir("/proc/%s/fd" % pid)
        except Exception:
            continue
        for fd in fds:
            try:
                tgt = os.readlink("/proc/%s/fd/%s" % (pid, fd))
            except Exception:
                continue
            if tgt in ports:
                try:
                    cmd = open("/proc/%s/comm" % pid).read().strip()
                except Exception:
                    cmd = "?"
                found.append((pid, cmd, tgt))
    return found


def _to_int(v, default):
    if isinstance(v, str):
        try:
            return int(v.strip(), 16)
        except ValueError:
            return default
    return int(v) if v is not None else default


# ---------------------------------------------------------------- head power
# Wireless-head topology: the head's battery pack means RJ12 pin 1 (the head
# power-switch line) is no longer wired to the head — so the base's power
# button circuit is open. Pin 1 floats HIGH via the base's internal pull-up
# and a physical head press simply SHORTS it to ground for ~2 s. The edge box
# emulates that press through one GPIO:
#
#     RJ12 pin 1 ──[optional 470Ω–1kΩ]── edge-box GPIO (station: BCM 27)
#     edge GND already common with base GND (the UART taps share it)
#
# Contract (mirrors the physical switch, and is the ONLY safe contract):
#   idle  = line INPUT (Hi-Z) — zero current, safe at boot, pin floats high
#   press = line OUTPUT LOW for ~2 s — sinks the pull-up current, ~0V at pin 1
#   NEVER drive the line output-high: the base's pull-up owns the high state;
#   fighting it would source current into another driver. toggle() enforces
#   this by construction (it only ever emits direction=OUT/level=LOW then
#   direction=IN).
#
# The GPIO is driven through the sysfs interface (/sys/class/gpio) — plain
# file I/O, no RPi.GPIO dependency, stdlib only (same posture as the rest of
# the bridge). The driver is injectable so the press state machine is unit-
# testable without hardware. Disabled by default: RADIO_BRIDGE_POWER_PIN
# unset -> endpoints report enabled:false and the local topology (head wired
# to base) is untouched.
#
# Pin numbering: RADIO_BRIDGE_POWER_PIN is a BCM number. Station choice:
# BCM 27 (header pin 13) — no default function on the Pi 4, clear of SPI0/I2C/
# UART. BCM 14/15 (pins 8/10) are RESERVED for the planned native-UART
# migration (replacing the CP210x USB adapters) and are rejected below so a
# stray env value can never claim them. On the Pi the main gpiochip0 exposes
# lines 0-27 which map 1:1 to BCM 0-27, so the same number is valid in
# /sys/class/gpio for any pin on the main bank.

_RESERVED_PINS = (14, 15)   # header pins 8/10 — reserved for native UART


class GpioDriver(object):
    """Minimal interface the power toggle drives. Real = SysfsGpio; tests
    inject a fake that records the transition sequence."""

    name = "abstract"

    def setup(self):  # noqa: B027 - overridden
        raise NotImplementedError

    def press(self):  # noqa: B027 - overridden
        raise NotImplementedError

    def release(self):  # noqa: B027 - overridden
        raise NotImplementedError


class SysfsGpio(GpioDriver):
    """Drives one pin via /sys/class/gpio. Idle = direction "in" (Hi-Z); a
    press sets direction "out" then value "0" (hard low -> pin 1 to ground);
    release returns direction to "in". It NEVER writes value "1" — the base's
    pull-up owns the high state."""

    name = "sysfs"

    def __init__(self, pin):
        self.pin = int(pin)
        self.base = "/sys/class/gpio/gpio%d" % self.pin
        self.err = ""

    def _w(self, rel, val):
        with open(os.path.join(self.base, rel), "w") as f:
            f.write(str(val))

    def setup(self):
        try:
            if not os.path.isdir(self.base):
                with open("/sys/class/gpio/export", "w") as f:
                    f.write(str(self.pin))
                # export is async; wait for the dir to appear (bounded).
                for _ in range(100):
                    if os.path.isdir(self.base):
                        break
                    time.sleep(0.02)
            self._w("direction", "in")   # idle = Hi-Z
            return True
        except OSError as e:
            self.err = "%s" % e
            return False

    def press(self):
        self._w("direction", "out")
        self._w("value", 0)             # low -> pin 1 to ground

    def release(self):
        self._w("direction", "in")      # Hi-Z -> pin 1 floats high


class GpioLineHandle(GpioDriver):
    """Drives one pin via the gpiod v1 line-handle ABI (/dev/gpiochipN).

    Kernels >= 6.6 (Raspberry Pi OS bookworm, 6.6.x+rpt-rpi-v8) removed the
    legacy /sys/class/gpio export interface, so SysfsGpio no longer works
    there. This driver speaks the same ABI `gpioset`/`gpioget` use (verified by
    strace on the edge box): GPIO_GET_LINEHANDLE_IOCTL to request an OUTPUT line once,
    then GPIOHANDLE_SET_CONFIG_IOCTL to change its level IN PLACE while the
    handle stays open.

    Why in-place SET_CONFIG (and NOT re-request per value): closing the handle
    to change level opens a Hi-Z gap between close and re-open. On this station
    wiring that gap is exactly where a clean high->low edge gets lost, so the
    head misses the press. Requesting once and toggling in place gives a
    glitch-free edge every time (verified on a spare pin: SET_CONFIG accepted
    for both 0 and 1 with no error).

    The head toggles on the HIGH->LOW transition. setup() drives the line HIGH
    (the released/idle state) so that even if a previous run left it low, the
    first press still has a clean falling edge. Driving high is safe: it is the
    released state and can never toggle the head.

    setup()   -> open chip, request OUTPUT default HIGH, keep handle open
                 (idempotent: if already claimed, just re-assert high)
    press()   -> SET_CONFIG in place -> LOW  (clean high->low edge)
    release() -> SET_CONFIG in place -> HIGH (back to released state)
    close()   -> release the handle and the chip

    Stdlib only (ctypes + fcntl), no pygpiod.
    """

    name = "gpiod"
    _MAGIC = 0xB4          # gpiod v1 ioctl magic (linux/gpio.h)
    _REQ_OUTPUT = 2        # GPIOHANDLE_REQUEST_OUTPUT = (1 << 1)

    class _Req(ctypes.Structure):
        # struct gpiohandle_request (linux/gpio.h). Size is derived at runtime
        # via ctypes so the ioctl number always matches this platform's layout.
        _fields_ = [
            ("lineoffsets", ctypes.c_uint32 * 64),
            ("flags", ctypes.c_uint32),
            ("default_values", ctypes.c_uint8 * 64),
            ("consumer_label", ctypes.c_char * 32),
            ("lines", ctypes.c_uint32),
            ("fd", ctypes.c_int),
        ]

    class _Cfg(ctypes.Structure):
        # struct gpiohandle_config (linux/gpio.h).
        _fields_ = [
            ("flags", ctypes.c_uint32),
            ("default_values", ctypes.c_uint8 * 64),
            ("padding", ctypes.c_uint32 * 4),
        ]

    def __init__(self, pin, chip="/dev/gpiochip0"):
        self.pin = int(pin)
        self.chip = chip
        self.err = ""
        self._chip_fd = None
        self._handle_fd = None
        # GPIO_GET_LINEHANDLE_IOCTL = _IOWR(0xB4, 3, struct gpiohandle_request)
        self._ioc_get = (3 << 30) | ((ctypes.sizeof(self._Req) & 0x3FFF) << 16) \
            | (self._MAGIC << 8) | 3
        # GPIOHANDLE_SET_CONFIG_IOCTL = _IOWR(0xB4, 0x0A, struct gpiohandle_config)
        self._ioc_set = (3 << 30) | ((ctypes.sizeof(self._Cfg) & 0x3FFF) << 16) \
            | (self._MAGIC << 8) | 0x0A

    def _set_level(self, value):
        """Change the line level IN PLACE (handle stays open, no Hi-Z gap)."""
        if self._handle_fd is None:
            raise OSError("no handle open; call setup() first")
        cfg = self._Cfg(flags=self._REQ_OUTPUT)
        cfg.default_values[0] = 1 if value else 0
        fcntl.ioctl(self._handle_fd, self._ioc_set, cfg)

    def setup(self):
        # Claim the line as OUTPUT default HIGH (released/idle state). Holding
        # it high guarantees a clean falling edge on every press even if the
        # line was left low by a previous run. Safe: high = released state.
        try:
            if self._handle_fd is not None:
                # Already claimed from a prior toggle; just re-assert high so
                # the next press has a clean edge. No re-request (avoids EBUSY
                # and any Hi-Z gap).
                self._set_level(1)
                self.err = ""
                return True
            self._chip_fd = os.open(self.chip, os.O_RDWR)
            req = self._Req(flags=self._REQ_OUTPUT, lines=1)
            req.lineoffsets[0] = self.pin
            req.default_values[0] = 1          # released state = high
            req.consumer_label = b"radio-bridge"
            fcntl.ioctl(self._chip_fd, self._ioc_get, req)
            self._handle_fd = req.fd
            self.err = ""
            return True
        except OSError as e:
            self.err = "%s" % e
            self.close()
            return False

    def press(self):
        # high -> low : the falling edge the head sees as a power-switch press.
        self._set_level(0)

    def release(self):
        # low -> high : back to the released state (in place, no gap).
        if self._handle_fd is not None:
            self._set_level(1)

    def close(self):
        try:
            if self._handle_fd is not None:
                os.close(self._handle_fd)
        except OSError:
            pass
        self._handle_fd = None
        try:
            if self._chip_fd is not None:
                os.close(self._chip_fd)
        except OSError:
            pass
        self._chip_fd = None


class HeadPower(object):
    """Emulates the head's RJ12 power-switch press via one edge-box GPIO.

    toggle() is serialized (a double-press mid-hold would be a second
    toggle at the base), clamps the hold, and NEVER drives the line high —
    idle is input, active is output-low. A ring log records every attempt
    with the authenticated actor for audit. No pin configured -> every op
    returns a clean 'not configured' error (endpoints stay reachable)."""

    def __init__(self, driver=None):
        self.pin = int(os.environ.get("RADIO_BRIDGE_POWER_PIN", "0") or 0)
        self.hold_s = float(os.environ.get("RADIO_BRIDGE_POWER_HOLD_S", "2.0") or 2.0)
        self.chip = os.environ.get("RADIO_BRIDGE_POWER_CHIP", "/dev/gpiochip0")
        # auto (default): gpiod line-handle when /dev/gpiochipN exists, else
        # sysfs. Explicit override: RADIO_BRIDGE_POWER_DRIVER=gpiod|sysfs.
        self.driver_kind = os.environ.get("RADIO_BRIDGE_POWER_DRIVER", "auto")
        self.driver = driver            # injectable (tests); default lazy pick
        self._driver_name = getattr(driver, "name", None)
        self.lock = threading.Lock()
        self.busy = False
        self.last_toggle_wall = 0.0
        self.last_actor = ""
        self.log = []
        self.log_lock = threading.Lock()

    # -- state -------------------------------------------------------------
    def state(self):
        return {"enabled": self.pin > 0, "pin": self.pin if self.pin > 0 else None,
                "hold_s": self.hold_s, "busy": self.busy,
                "driver": self._driver_name or ("gpiod" if self.pin > 0 else None),
                "last_toggle_wall": self.last_toggle_wall,
                "last_actor": self.last_actor}

    def _log(self, op, ok, msg="", actor=""):
        with self.log_lock:
            self.log.append({"wall": time.time(), "op": op, "ok": ok,
                             "msg": str(msg)[:200], "actor": (actor or "")[:120]})
            del self.log[:-60]

    def _get_driver(self):
        if self.driver is not None:
            return self.driver
        kind = (self.driver_kind or "auto").lower()
        if kind == "sysfs":
            self.driver = SysfsGpio(self.pin)
        elif kind == "gpiod":
            self.driver = GpioLineHandle(self.pin, self.chip)
        else:  # auto: prefer the gpiod char device on modern kernels
            if os.path.exists(self.chip):
                self.driver = GpioLineHandle(self.pin, self.chip)
            else:
                self.driver = SysfsGpio(self.pin)
        self._driver_name = self.driver.name
        return self.driver

    # -- op ----------------------------------------------------------------
    def toggle(self, actor="", hold_s=None):
        if self.pin <= 0:
            self._log("toggle", False, "not configured (RADIO_BRIDGE_POWER_PIN)",
                      actor)
            return False, "head power not configured on the edge " \
                          "(RADIO_BRIDGE_POWER_PIN unset)"
        if self.pin in _RESERVED_PINS:
            hdr = 8 if self.pin == 14 else 10
            self._log("toggle", False, "pin %d reserved for native UART"
                      % self.pin, actor)
            return False, ("BCM %d (header pin %d) is reserved for the "
                           "native-UART migration — pick another pin"
                           % (self.pin, hdr))
        h = self.hold_s if hold_s is None else float(hold_s)
        if not (0.25 <= h <= 10.0):
            self._log("toggle", False, "hold %r out of range" % h, actor)
            return False, "hold_s must be 0.25..10 s"
        with self.lock:
            if self.busy:
                return False, "a power toggle is already in progress"
            self.busy = True
        drv = self._get_driver()
        try:
            try:
                opened = drv.setup()
            except OSError as e:
                opened = False
                drv.err = "%s" % e
            if not opened:
                # Config/open problem (bad pin, no gpio sysfs, perms) —
                # distinct from a transient mid-press I/O fault.
                self._log("open", False, drv.err or "setup failed", actor)
                return False, "could not open the GPIO line (%s)" % (drv.err or "setup failed")
            t0 = time.monotonic()
            drv.press()                 # out/low -> pin 1 to ground
            time.sleep(h)               # hold (the "press")
            drv.release()               # in -> release, float high
            dt = time.monotonic() - t0
            self.last_toggle_wall = time.time()
            self.last_actor = (actor or "")[:120]
            self._log("toggle", True, "held %.2fs" % dt, actor)
            return True, None
        except OSError as e:
            # Mid-press I/O fault: return the line to INPUT so worst case pin
            # 1 floats high (the safe state), never stuck-low or driven-high.
            try:
                drv.release()
            except OSError:
                pass
            self._log("toggle", False, repr(e), actor)
            return False, "gpio fault: %s" % e
        finally:
            with self.lock:
                self.busy = False


POWER = HeadPower()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):  # noqa: A002
        pass

    def _json(self, obj, code=200):
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(b)

    def do_OPTIONS(self):
        # CORS preflight for the /bridge-api reverse proxy (same-origin for the
        # SPA, but keep the headers so direct <edge>:8891 calls stay usable).
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.end_headers()

    def _auth_ok(self):
        """Control endpoints (POST /json/press|inject|macro|capture/*) need a
        valid Supabase session JWT. Read endpoints stay open."""
        if not AUTH_ENABLED:
            return True, ""
        if not JWT_SECRET:
            # Auth requested but no secret configured: fail CLOSED (and loudly).
            return False, "auth requested (RADIO_BRIDGE_AUTH=on) but no " \
                          "RADIO_BRIDGE_JWT_SECRET configured on the edge"
        raw = (self.headers.get("Authorization") or "").strip()
        tok = raw[7:].strip() if raw.lower().startswith("bearer ") else raw
        who = verify_supabase_jwt(tok) if tok else None
        if not who:
            return False, "401: a Supabase session JWT is required to control " \
                          "the radio (sign in via the web UI / /auth)"
        return True, who[1]

    def ctx_snapshot(self):
        ctx = CTX
        st = STATS
        rpt = None
        now = time.monotonic()
        if ctx["last_status_t"]:
            # RPT blinks lit ~0.64 s / blank ~0.36 s on a ~1 s cadence.
            rpt = (now - ctx["last_rpt_lit_t"]) < 1.2
        return {
            "ports": {"base_up": st.up["base"], "head_up": st.up["head"],
                      "base_err": st.err["base"], "head_err": st.err["head"]},
            "port_base": PORT_BASE, "port_head": PORT_HEAD,
            "rates": {"base_rx": st.rate("base"), "head_rx": st.rate("head"),
                      "base_tx": st.tx_bytes["base"], "head_tx": st.tx_bytes["head"]},
            "rpt": rpt, "status_line": ctx["status_line"],
            "screen": _screen_for_json(ctx, now),
            "freqs": ctx["freqs"], "text": ctx["text"][-6:],
            "injects": st.injects, "polls": st.polls, "keys": st.keys,
            "uptime": round(time.monotonic() - st.t0, 1),
            "boot_id": BOOT_ID,
            "active_vfo": ACTIVE_VFO["vfo"],
            "macros": list(load_macros()),
            "names": {k: v.get("name", "") for k, v in load_map().items()},
            "opener_warn": bool(OPENER_WARN),
            "power": POWER.state(),
            "head_status": {
                "enabled": HEAD_STATUS_ENABLED,
                "active": HEAD_STATUS_ACTIVE,
                "paused": head_status_paused(now),
                "label": HEAD_STATUS_LABEL,
            },
        }

    def do_GET(self):
        p = self.path.split("?")[0]
        if p in ("/", "/index.html"):
            b = HTML.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)
        elif p == "/json/state":
            self._json(self.ctx_snapshot())
        elif p.startswith("/json/presslog"):
            since = 0
            if "?" in self.path:
                for kv in self.path.split("?")[1].split("&"):
                    if kv.startswith("since="):
                        since = int(kv[6:])
            with PRESS_LOG_LOCK:
                evs = [e for e in PRESS_LOG["events"] if e.get("seq", -1) > since]
                nxt = PRESS_LOG["next"]
            self._json({"events": evs, "next": nxt})
        elif p == "/json/capture":
            self._json(CAP.info())
        elif p == "/json/capture/session":
            with CAP._lock:
                self._json({"ok": CAP.last_meta is not None,
                            "dir": CAP.last_dir, "meta": CAP.last_meta})
        elif p == "/json/capture/list":
            self._json({"sessions": capture_list()})
        elif p == "/json/rig/state":
            self._json(RIGCTL.snapshot())
        elif p == "/json/rig/poll":
            # auto-poll gate status — open read (the UI needs it to paint
            # the poll button state even for a logged-out tab)
            self._json(RIGCTL.poll_state())
        elif p.startswith("/json/rig/refresh"):
            # manual refresh: a forced single CI-V read regardless of the
            # auto-poll gate (the Manual Refresh button in the UI).
            self._json(RIGCTL.snapshot(force=True))
        elif p.startswith("/json/rig/log"):
            with RIGCTL.cmdlog_lock:
                log = list(reversed(RIGCTL.cmdlog))
            self._json({"events": log[:60]})
        elif p.startswith("/json/power/log"):
            # head-power toggle history — open read (same class as the rig
            # op log; the action itself is JWT-gated).
            with POWER.log_lock:
                log = list(reversed(POWER.log))
            self._json({"events": log[:60]})
        elif p == "/json/scheduler/profiles":
            # Profile list — open read (the UI paints the panel for a logged-in
            # tab; mutation is JWT-gated below). The name is the store KEY and
            # is deliberately not stored inside the object, so attach it here:
            # clients iterate Object.values() and need `p.name` to render,
            # delete, and re-key (rename) each profile.
            if SCHED is None:
                self._json({"profiles": {}})
            else:
                out = {}
                for k, v in SCHED.profiles.view().items():
                    if isinstance(v, dict):
                        v = dict(v)
                        v["name"] = k
                    out[k] = v
                self._json({"profiles": out})
        elif p == "/json/scheduler/schedules":
            # Schedule list with a computed next_fire so the UI can show a
            # human line ("Mon 19:00") without re-deriving cron. A cron
            # schedule missing next_fire (freshly added, engine not yet ticked)
            # gets one here from now; the stored value is left untouched.
            if SCHED is None:
                self._json({"schedules": {}})
            else:
                now = _sched_dt.fromtimestamp(time.time())
                out = {}
                for sid, s in SCHED.schedules.view().items():
                    s = dict(s)
                    if s.get("cron") and not s.get("next_fire"):
                        nf = rs.next_cron_fire(s["cron"], now)
                        if nf:
                            s["next_fire"] = nf.strftime("%Y-%m-%dT%H:%M:%S")
                    out[sid] = s
                self._json({"schedules": out})
        elif p == "/json/scheduler/revert":
            # Pending auto-reverts (the "will revert at HH:MM" indicator).
            self._json({"reverts": SCHED.pending_reverts() if SCHED else []})
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self):
        p = self.path
        ok, who = self._auth_ok()
        if not ok:
            self._json({"ok": False, "error": who}, 401)
            return
        if INJ is not None:
            INJ.set_actor(who)       # audit: every injected frame stamps the caller
        ln = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(ln).decode() if ln else "{}"
        try:
            req = json.loads(body or "{}")
        except Exception:
            req = {}
        if who:
            req["_user"] = who
        try:
            if p == "/json/press":
                code = _to_int(req.get("code"), 0)
                screen = _to_int(req.get("screen"), 0x03)
                hold = int(req.get("hold_ms", 160))
                ok, err = INJ.press(code, screen, hold)
                self._json({"ok": ok, "error": err})
            elif p == "/json/inject":
                ok, err = INJ.inject_raw(req.get("hex", ""))
                self._json({"ok": ok, "error": err})
            elif p == "/json/macro":
                name = str(req.get("name", ""))
                # Park the CI-V auto-read loop while a macro plays: the macro
                # IS a multi-press button sequence, same interference class as
                # a capture. Restore the gate afterwards (op log: macro:ci-v
                # off / on) so the UI re-reads the gate on its next poll and
                # repaints the auto-read pill.
                was_poll = RIGCTL.auto_poll
                if was_poll:
                    RIGCTL.set_auto_poll(False, actor_op="macro:ci-v off")
                    # The gate stops the NEXT poll; a read already in flight
                    # would still touch the wire for its last fraction of a
                    # second and could corrupt the first injected frame.
                    RIGCTL.wait_idle()
                ok, err = INJ.play_macro(name)
                if was_poll:
                    RIGCTL.set_auto_poll(True, actor_op="macro:ci-v on")
                self._json({"ok": ok, "error": err})
            elif p == "/json/capture/start":
                ok, msg = CAP.start(req.get("label", ""))
                if ok:
                    # A clean button-press capture needs a silent CI-V line —
                    # park the auto-read loop with the capture so no
                    # background rigctl read can interleave with the presses.
                    RIGCTL.set_auto_poll(False, actor_op="capture:ci-v off")
                self._json({"ok": ok, "msg": msg, "dir": msg if ok else None})
            elif p == "/json/capture/stop":
                meta = CAP.stop()
                if meta is not None:
                    # loop was parked by the capture — restore the normal
                    # auto-read loop after the session (the UI re-reads the
                    # gate on the next poll and repaints the button).
                    RIGCTL.set_auto_poll(True, actor_op="capture:ci-v on")
                self._json({"ok": meta is not None, "meta": meta})
            elif p == "/json/capture/step":
                st = CAP.step(str(req.get("text", "")), who)
                self._json({"ok": st is not None, "step": st,
                            "error": None if st else "not capturing"})
            elif p == "/json/capture/delete":
                ok, msg = capture_delete(str(req.get("name", "")))
                self._json({"ok": ok, "error": None if ok else msg,
                            "name": str(req.get("name", ""))})
            elif p == "/json/rig/exec":
                ok, ev = RIGCTL.write(str(req.get("op", "")),
                                      req.get("args") or {})
                ev["actor"] = who
                self._json({"ok": ok, "op": ev.get("op"),
                            "msg": ev.get("msg", "")})
            elif p == "/json/rig/poll":
                RIGCTL.set_auto_poll(bool(req.get("on")))
                self._json(dict(ok=True, **RIGCTL.poll_state()))
            elif p == "/json/power/toggle":
                # Head display power (wireless-head topology): short RJ12 pin 1
                # to ground for ~hold_s via the edge GPIO, then release. The
                # toggle runs inline so the response reflects the completed
                # press (the hold is at most ~2 s; clamped 0.25..10 s).
                hold = req.get("hold_s", None)
                ok, err = POWER.toggle(actor=who or "", hold_s=hold)
                self._json({"ok": ok, "error": err, **POWER.state()})
            elif p in _SCHED_ROUTES:
                # Scheduler console routes share one dispatch shape
                # (path -> self._sched_X(req, who)); a table keeps adding a
                # route to a one-line change instead of another elif.
                getattr(self, "_sched_" + _SCHED_ROUTES[p])(req, who)
            elif p == "/json/head_status/toggle":
                on = bool(req.get("on"))
                ok, err = set_head_status_active(on, actor=who or "web")
                self._json({"ok": ok, "error": err,
                            "active": HEAD_STATUS_ACTIVE,
                            "enabled": HEAD_STATUS_ENABLED})
            else:
                self._json({"error": "not found"}, 404)
        except Exception as e:
            self._json({"ok": False, "error": str(e)}, 500)

    # -- scheduler handlers (console side) --------------------------------
    # All of these are JWT-gated by do_POST before dispatch. Console-driven
    # calls stamp the caller's identity (`who`) as the actor so a human can see
    # what they did in the op log, alongside scheduler-fired applies.

    def _sched_require(self):
        """503 when the engine isn't up (run() hasn't started it yet)."""
        if SCHED is None:
            self._json({"ok": False, "error": "scheduler not running"}, 503)
            return False
        return True

    def _sched_key(self, req, field, label):
        """Extract + validate a non-empty string key (`name`/`id`) from req.

        Shared by the profile/schedule save+delete+toggle handlers: they all
        start with 'pull field off the body, 400 if empty'. Returns the
        stripped key, or None after sending the 400 (caller returns
        immediately). `label` is the human noun for the error ("profile name",
        "schedule id") so messages stay exactly as before.
        """
        key = str(req.get(field) or "").strip()
        if not key:
            self._json({"ok": False, "error": "%s required" % label}, 400)
            return None
        return key

    def _sched_upsert_stamped(self, store, key, obj):
        """Shared stamp+upsert tail for the save handlers: preserve an existing
        created_at, stamp updated_at, upsert into the given store. Both profile
        and schedule saves do exactly this, so it lives here once."""
        now = _sched_dt.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
        existing = store.get(key)
        if existing and existing.get("created_at"):
            obj["created_at"] = existing["created_at"]
        obj["updated_at"] = now
        store.upsert(key, obj)

    def _sched_profile_save(self, req, who):
        if not self._sched_require():
            return
        name = self._sched_key(req, "name", "profile name")
        if name is None:
            return
        # body = the profile object; `name` keys the store and is not stored.
        prof = {k: v for k, v in req.items() if k not in ("name", "prev_name", "_user")}
        prev = str(req.get("prev_name") or "").strip()
        self._sched_upsert_stamped(SCHED.profiles, name, prof)
        renamed = False
        if prev and prev != name:
            # Rename (edit changed the name field): drop the old key so the
            # profile isn't cloned, and re-point any schedules at it so they
            # keep firing instead of silently orphaning.
            existed = SCHED.profiles.delete(prev)
            renamed = bool(existed)
            for sid, s in list(SCHED.schedules.view().items()):
                if s.get("profile") == prev:
                    SCHED.schedules.update_fields(sid, {"profile": name})
        self._json({"ok": True, "name": name, "renamed_from": prev if renamed else None,
                    "profile": prof})

    def _sched_profile_delete(self, req, who):
        if not self._sched_require():
            return
        name = self._sched_key(req, "name", "profile name")
        if name is None:
            return
        deleted = SCHED.profiles.delete(name)
        # Deleting a profile orphans its schedules: disable (not delete) each.
        disabled = []
        for sid, s in list(SCHED.schedules.view().items()):
            if s.get("profile") == name and s.get("enabled"):
                SCHED.schedules.update_fields(sid, {"enabled": False})
                disabled.append(sid)
        self._json({"ok": deleted, "name": name, "disabled_schedules": disabled,
                    "error": None if deleted else "unknown profile"})

    def _sched_capture(self, req, who):
        """Snapshot the full live state into a new/edited profile — the primary
        authoring path. Runs the one-shot dual-VFO flip-read (fills VFO B's
        tone/DCS + per-band levels, the capture gap), takes XBAND RPT from
        the current decoded RPT state, writes the profile, returns it."""
        if not self._sched_require():
            return
        name = self._sched_key(req, "name", "profile name")
        if name is None:
            return
        prof = RIGCTL.capture_flip_read()
        if prof is None:
            # CI-V locked out (repeater mode on) or rig down — surface the
            # actionable reason; do NOT write a half profile.
            self._json({"ok": False,
                        "error": "capture failed — CI-V unavailable "
                                 "(is repeater/XBAND RPT on, or the radio off?)"})
            return
        # XBAND RPT is head-wire-only: take it from the decoded RPT state.
        if CTX["last_status_t"]:
            prof["xband_rpt"] = (time.time() - CTX["last_rpt_lit_t"]) < 1.2
        now = _sched_dt.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
        existing = SCHED.profiles.get(name)
        if existing and existing.get("created_at"):
            prof["created_at"] = existing["created_at"]
        prof["updated_at"] = now
        if req.get("description"):
            prof["description"] = str(req["description"])
        elif existing and existing.get("description"):
            prof["description"] = existing["description"]
        SCHED.profiles.upsert(name, prof)
        self._json({"ok": True, "name": name, "profile": prof})

    def _sched_schedule_save(self, req, who):
        if not self._sched_require():
            return
        # A new schedule may omit `id` (the UI sends null) — mint a short
        # unique one. An explicit id is still honored (edit/replace).
        sid = str(req.get("id") or "").strip()
        if not sid:
            sid = "s-" + uuid.uuid4().hex[:8]
        once = req.get("once")
        cron = req.get("cron")
        has_once = bool(once and str(once).strip())
        has_cron = bool(cron and str(cron).strip())
        if has_once == has_cron:
            self._json({"ok": False,
                        "error": "exactly one of `once` or `cron` is required"}, 400)
            return
        sched = {k: v for k, v in req.items() if k != "_user"}
        sched["id"] = sid          # the store key is authoritative (UI may send null)
        if has_cron:
            # Validate the cron spec (next_cron_fire returns None on a bad
            # spec or no match in ~5 years) and seed next_fire so the UI can
            # show it immediately instead of waiting for the engine's first tick.
            nf = rs.next_cron_fire(str(cron).strip(),
                                   _sched_dt.fromtimestamp(time.time()))
            if nf is None:
                self._json({"ok": False, "error": "invalid cron spec %r" % cron}, 400)
                return
            sched["cron"] = str(cron).strip()
            sched["once"] = None
            sched["next_fire"] = nf.strftime("%Y-%m-%dT%H:%M:%S")
        else:
            sched["once"] = str(once).strip()
            sched["cron"] = None
            sched["next_fire"] = None
        self._sched_upsert_stamped(SCHED.schedules, sid, sched)
        self._json({"ok": True, "id": sid, "schedule": sched})

    def _sched_schedule_delete(self, req, who):
        if not self._sched_require():
            return
        sid = self._sched_key(req, "id", "schedule id")
        if sid is None:
            return
        deleted = SCHED.schedules.delete(sid)
        self._json({"ok": deleted, "id": sid,
                    "error": None if deleted else "unknown schedule"})

    def _sched_schedule_toggle(self, req, who):
        if not self._sched_require():
            return
        sid = self._sched_key(req, "id", "schedule id")
        if sid is None:
            return
        s = SCHED.schedules.get(sid)
        if not s:
            self._json({"ok": False, "id": sid, "error": "unknown schedule"})
            return
        # Explicit `enabled` wins; otherwise flip the current value.
        enabled = req.get("enabled")
        if enabled is None:
            enabled = not s.get("enabled")
        else:
            enabled = bool(enabled)
        SCHED.schedules.update_fields(sid, {"enabled": enabled})
        self._json({"ok": True, "id": sid, "enabled": enabled})

    def _sched_apply_now(self, req, who):
        if not self._sched_require():
            return
        # Body: {profile} or {schedule_id}. Actor = the caller's identity so a
        # forced apply is distinguishable from a scheduler-fired one in the log.
        res = SCHED.apply_now(profile_name=req.get("profile"),
                              schedule_id=req.get("schedule_id"),
                              actor=who or "manual")
        self._json({"ok": bool(res.get("ok")),
                    "fatal": bool(res.get("fatal")),
                    "errors": res.get("errors", []),
                    "error": res.get("error")})

    def _sched_revert_cancel(self, req, who):
        if not self._sched_require():
            return
        sid = str(req.get("id") or "").strip()
        if not sid:
            self._json({"ok": False, "error": "schedule id required"}, 400)
            return
        res = SCHED.cancel_revert(sid)
        self._json({"ok": bool(res.get("ok")), "id": sid,
                    "error": res.get("error")})


# Scheduler console routes: path -> Handler method. do_POST dispatches the
# whole group through this table (one elif) instead of eight identical
# `elif p == ...: self._sched_X(req, who)` lines — adding a route is now a
# one-line change here. Values are the method suffix; do_POST resolves each to
# getattr(self, "_sched_" + name) and calls it as (req, who).
_SCHED_ROUTES = {
    "/json/scheduler/profiles": "profile_save",
    "/json/scheduler/profiles/delete": "profile_delete",
    "/json/scheduler/profiles/capture": "capture",
    "/json/scheduler/schedules": "schedule_save",
    "/json/scheduler/schedules/delete": "schedule_delete",
    "/json/scheduler/schedules/toggle": "schedule_toggle",
    "/json/scheduler/apply-now": "apply_now",
    "/json/scheduler/revert/cancel": "revert_cancel",
}


class QuietServer(ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        pass


# ---------------------------------------------------------------- globals / main
BRIDGE = None
INJ = None
CAP = None
SCHED = None
STATS = Stats()
CTX = make_context()
# Live view of which node each role currently holds. Seeded at startup and
# kept fresh by Port._resolve_open_path when a role follows its leaf across a
# re-enumeration — /json/state must report reality, because a STALE label is
# itself a fault: on 2026-11-06 the swapped-but-unlabeled labels sent the
# diagnosis down the wrong tap for over an hour.
PORT_BASE = None
PORT_HEAD = None
OPENER_WARN = []


def resolve_port_pins(args):
    """Apply the native-UART env pins to `args`. RADIO_BRIDGE_BASE_DEVICE /
    RADIO_BRIDGE_HEAD_DEVICE pin a role to a fixed path that BYPASSES auto-detect
    for that role: it is opened by that exact path with no USB leaf-following
    (usb_leaf_id returns None for a non-USB node, so Port just uses self.path).
    This lets a Raspberry Pi drive the base unit on its built-in /dev/ttyAMA0
    while the head still rides the CP210x/LAN link. Unset = today's CP210x
    behavior, byte-for-byte. An explicit CLI --port-* wins over the env pin (the
    env only fills a role the CLI left unset). Returns (base_from_env,
    head_from_env): True when an ENV pin filled that role (so callers can keep
    the pin authoritative even if auto-detect later runs for the other role)."""
    base_from_env = head_from_env = False
    pins = []
    if not args.port_base:
        b = os.environ.get("RADIO_BRIDGE_BASE_DEVICE", "").strip()
        if b:
            args.port_base, base_from_env = b, True
            pins.append("base=" + b)
    if not args.port_head:
        h = os.environ.get("RADIO_BRIDGE_HEAD_DEVICE", "").strip()
        if h:
            args.port_head, head_from_env = h, True
            pins.append("head=" + h)
    if pins:
        print("native/pinned port(s) active (auto-detect bypassed): "
              + ", ".join(pins))
    return base_from_env, head_from_env


def run(args):
    global BRIDGE, INJ, CAP, SCHED, PORT_BASE, PORT_HEAD, OPENER_WARN
    base_from_env, head_from_env = resolve_port_pins(args)
    ports = [p for p in (args.port_base, args.port_head) if p] or discover_serial_ports() or DEFAULT_PORTS
    # Wireless-head topology: an explicit/remote head (tcp://…) is NOT a local
    # candidate — it never goes through sniffing. The base still auto-detects
    # over the local taps exactly as before (local topology unchanged).
    head_remote = None
    if args.port_head and str(args.port_head).startswith("tcp://"):
        head_remote = args.port_head
        args.port_head = None
    elif (not args.port_head) and os.environ.get("RADIO_BRIDGE_HEAD_REMOTE", "").strip():
        # The LAN remote-head env is a topology DEFAULT for auto-detect, not an
        # override of an explicit choice. It only fills in when no local head
        # port was requested: production runs `run --auto` with no --port-head,
        # so the env applies; but an explicit local --port-head (the loopback
        # test's pty pair, or pinning a local adapter) must win — otherwise a
        # box with the env set would silently re-route its head to the LAN and
        # break every explicit-port local run.
        head_remote = os.environ["RADIO_BRIDGE_HEAD_REMOTE"].strip()
    # Candidates are only the roles still UNRESOLVED. A pinned/explicit path is
    # already decided — never sniff it (a built-in /dev/ttyAMA0 carries base-unit
    # traffic that would otherwise pollute the other role's classification).
    _resolved = {args.port_base, args.port_head} - {None}
    local_candidates = [p for p in ports
                        if not (isinstance(p, str) and p.startswith("tcp://"))
                        and p not in _resolved]

    # Which roles still need resolving? A role is already resolved when it has an
    # explicit/pinned path OR (for the head) a LAN remote link. If BOTH are
    # resolved — e.g. the production native-UART topology (base pinned to
    # /dev/ttyAMA0, head on the head-link box LAN link) — skip sniffing entirely: there is
    # nothing to classify and sniffing a built-in UART is both wasted time and a
    # risk of a spurious exit(2) when the radio is quiet.
    need_base = not args.port_base
    need_head = not (args.port_head or head_remote)

    if args.auto and (need_base or need_head):
        # Sniff every candidate tap (the ttyUSBx numbering re-rolls per boot;
        # the CI-V FTDI is already excluded in discover_serial_ports). Classify
        # by role, not by position: the base unit transmits only on change so
        # an idle radio scores it 0 while the head still polls at 10 Hz.
        results = [sniff(p, 1.2) for p in local_candidates]
        base = max(results, key=lambda r: r["base_score"])
        head = max(results, key=lambda r: r["head_score"]) if results else None
        # A port is only trustworthy if it actually exists/opens; a dead node
        # sniffs 0 bytes and must not win a role.
        def _live(r):
            return not r.get("err") and r["bytes"] > 0
        base_ok = base["base_score"] >= 3 and _live(base)
        head_ok = bool(head) and head["head_score"] >= 1 and _live(head)
        if head_remote:
            # Wireless-head topology: only the BASE needs local classification;
            # the head rides the LAN link. A quiet radio still leaves the base
            # score at 0, so fall back to the saved role<->leaf memory (base
            # leaf only — there is no local head adapter anymore).
            if not base_ok:
                mem = load_role_map()
                bn = find_node_for_leaf(mem.get("base"))
                if bn:
                    args.port_base = bn
                    print("auto (remote head, role memory): base adapter = %s "
                          "(leaf %s); head = %s"
                          % (bn, mem.get("base"), head_remote))
                else:
                    print("auto-detect: remote head set but no local base found. "
                          "Specify --port-base, or power the radio on and retry.")
                    for r in results:
                        print("  %s sig=%s bytes=%d err=%s" % (r["port"], r["sign"] or "-", r["bytes"], r["err"] or ""))
                    sys.exit(2)
        elif not (base_ok or head_ok):
            # Radio off / line quiet: sniff can't classify. Before giving up,
            # fall back to the saved role<->leaf memory — the physical hub
            # ports are stable, so if both adapters are enumerated we can wire
            # the right roles with zero traffic. Without this, a boot while
            # the radio is off exits(2) and restart-loops forever (and worse,
            # a later quiet sniff could never re-classify the pair).
            mem = load_role_map()
            bn = find_node_for_leaf(mem.get("base"))
            hn = find_node_for_leaf(mem.get("head"))
            if bn and hn and bn != hn:
                args.port_base, args.port_head = bn, hn
                print("auto (role memory, radio quiet): base adapter = %s (leaf %s), "
                      "head adapter = %s (leaf %s)"
                      % (bn, mem.get("base"), hn, mem.get("head")))
            else:
                print("auto-detect low confidence (base=%d head=%d). "
                      "Specify --port-base/--port-head, or run 'detect' first."
                      % (base["base_score"], head["head_score"]))
                print("  (no usable saved role memory — first run: power the radio "
                      "on and retry, or specify the ports manually)")
                for r in results:
                    print("  %s sig=%s bytes=%d err=%s" % (r["port"], r["sign"] or "-", r["bytes"], r["err"] or ""))
                sys.exit(2)
        if base_ok:
            if head_remote:
                # Wireless head: nothing local to pick for the head role.
                args.port_base = base["port"]
                print("auto: base adapter = %s, head = %s (LAN link)"
                      % (args.port_base, head_remote))
            elif head_ok and head["port"] == base["port"]:
                # same node won both — pick the other live port for head
                others = [r for r in results if r["port"] != base["port"] and _live(r)]
                head = max(others, key=lambda r: r["head_score"]) if others else head
            args.port_base, args.port_head = base["port"], head["port"]
            print("auto: base adapter = %s, head adapter = %s" % (args.port_base, args.port_head))
        elif not head_remote:
            # head-only (LOCAL topology): base is the single other live-and-silent
            # port (idle radio still leaves the head polling — roles are unambiguous).
            # Skipped for a remote head: the base was already resolved above (live
            # sniff or role memory) and there is no local head adapter to pick.
            head = max((r for r in results if _live(r)), key=lambda r: r["head_score"])
            others = [r for r in results if r["port"] != head["port"]]
            silent = [r for r in others if r["head_score"] == 0]
            if not silent:
                print("auto-detect: head found but no silent base port. "
                      "Specify --port-base/--port-head, or run 'detect' first.")
                for r in results:
                    print("  %s sig=%s bytes=%d" % (r["port"], r["sign"] or "-", r["bytes"]))
                sys.exit(2)
            base = max(silent, key=lambda r: r["base_score"])
            args.port_base, args.port_head = base["port"], head["port"]
            print("auto (idle-base fallback): base adapter = %s (silent), head = %s"
                  % (args.port_base, args.port_head))
    # An env pin is authoritative for its role: if auto-detect ran for the OTHER
    # role, its `args.port_base/head = …` assignments must not clobber a pinned
    # path (e.g. base pinned to /dev/ttyAMA0 while the head was still sniffed).
    # Re-assert here, after the whole classification block has had its say.
    if base_from_env:
        args.port_base = os.environ["RADIO_BRIDGE_BASE_DEVICE"].strip()
    if head_from_env:
        args.port_head = os.environ["RADIO_BRIDGE_HEAD_DEVICE"].strip()
    PORT_BASE = args.port_base or (ports[0] if ports else DEFAULT_PORTS[0])
    # With a remote head there is no local head adapter — never fall back to
    # a local node for the head role (that would latch onto the CI-V FTDI).
    PORT_HEAD = args.port_head or ((ports[1] if len(ports) > 1 else DEFAULT_PORTS[1])
                                   if not head_remote else None)
    if head_remote:
        # The remote head overrides any local fallback (e.g. base was given
        # explicitly and no local head exists at all).
        PORT_HEAD = head_remote
    if PORT_BASE == PORT_HEAD:
        sys.exit("--port-base and --port-head must differ")
    # Each role's stable USB physical port (None for pty/non-USB — loopback
    # test, and tcp:// remote heads). Passed to the Port so every (re)open
    # follows the leaf, not the re-rolling ttyUSBx number.
    base_leaf = usb_leaf_id(PORT_BASE) if not str(PORT_BASE).startswith("tcp://") else None
    head_leaf = usb_leaf_id(PORT_HEAD) if not str(PORT_HEAD).startswith("tcp://") else None
    if base_leaf and head_leaf and base_leaf == head_leaf:
        # Both resolved to the SAME physical port — impossible for two real
        # adapters; a stale node/alias. Never wire two roles to one adapter:
        # refuse so we fail loudly instead of cross-talking.
        sys.exit("port-base %s and port-head %s both resolve to leaf %s — "
                 "refusing to start" % (PORT_BASE, PORT_HEAD, base_leaf))
    # Durable memory: after ANY role assignment (live sniff or quiet
    # fallback), record role -> leaf so a future boot can recover the roles
    # with the radio off, and the runtime can follow a renamed adapter.
    # A fresh successful sniff here is ground truth — it overwrites the file.
    save_role_map({"base": base_leaf, "head": head_leaf})
    OPENER_WARN = opener_check({p for p in (PORT_BASE, PORT_HEAD)
                                if not str(p).startswith("tcp://")})
    for pid, cmd, tgt in OPENER_WARN:
        print("WARNING: pid %s (%s) also has %s open — bytes will split between "
              "readers! Stop it first (e.g. radio_web.py)." % (pid, cmd, tgt))
    CAP = BridgeCapture()
    if args.capture:
        ok, msg = CAP.start("auto-start")
        print("capture started ->", msg)
    pbase = make_port("base", PORT_BASE, STATS)
    phead = make_port("head", PORT_HEAD, STATS)
    BRIDGE = Bridge(pbase, phead, CTX, STATS, CAP)
    BRIDGE.start()
    if HEAD_STATUS_ENABLED:
        # Boot seed: a screen buffer saved before the last restart lets Half B
        # start blinking immediately instead of waiting for the operator to
        # touch the radio (a parked base sends no new chunks). A real chunk
        # arriving any time supersedes it.
        _seed, _had = _load_persisted_chunk()
        if _seed is not None:
            with HEAD_STATUS["lock"]:
                HEAD_STATUS["last_chunk"] = _seed
                # mark already-stale so the silence gate passes right away
                HEAD_STATUS["last_chunk_t"] = time.monotonic() - HEAD_STATUS_SILENCE_S - 1.0
            print("head status: boot-seeded last screen buffer (%d bytes)" % len(_seed))
        # Half B: silence self-refresh keeps the slot-0 label blink alive on an
        # idle radio (the base only sends new display chunks on change).
        threading.Thread(target=head_status_refresh_loop, args=(BRIDGE,),
                         daemon=True).start()
        print("head status indicator ON: '%s' blinking in softkey slot 1 "
              "(blink %.1fs; env RADIO_BRIDGE_HEAD_STATUS)"
              % (HEAD_STATUS_LABEL, HEAD_STATUS_BLINK_S))
    INJ = Injector(BRIDGE, STATS)
    print("bridge up (cross-wired in software):")
    print("  base adapter %s  (on the base unit)" % PORT_BASE)
    if str(PORT_HEAD).startswith("tcp://"):
        print("  head link    %s  (LAN stream from head_link_server.py; the head" % PORT_HEAD)
        print("               adapter sits on the remote pi and is owned there)")
    else:
        print("  head adapter %s  (on the head unit)" % PORT_HEAD)
    print("  base TX -> head unit RX | head TX -> base unit RX | inject -> base unit RX")
    print("web ui: http://0.0.0.0:%d" % LISTEN_PORT)
    if OPENER_WARN:
        print("!! fix the multi-opener warning above before relying on pass-through")
    # Scheduled radio state manager: drives RIGCTL through
    # RIG_OP, persists VFO + RPT-lit state into baselines for auto-revert.
    SCHED = rs.SchedulerEngine(
        RIGCTL, INJ, rs.ProfileStore(), rs.ScheduleStore(),
        op_builder=RIG_OP,
        active_vfo_getter=lambda: ACTIVE_VFO["vfo"],
        xband_getter=(lambda: None if not CTX["last_status_t"]
                      else (time.time() - CTX["last_rpt_lit_t"]) < 1.2),
    )
    SCHED.start()
    try:
        QuietServer(("0.0.0.0", LISTEN_PORT), Handler).serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        SCHED.stop()
        BRIDGE.stop()
        m = CAP.stop()
        if m:
            print("final capture: %s (%.1fs)" % (m["dir"], m["duration_s"]))
        print("bridge stopped")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="base <-> head active serial bridge with head-emulation injection")
    sub = ap.add_subparsers(dest="cmd")
    d = sub.add_parser("detect", help="sniff ports and identify base/head adapters")
    d.add_argument("ports", nargs="*", default=None,
                   help="candidates (default: every /dev/ttyUSB* except the CI-V FTDI)")
    r = sub.add_parser("run", help="start the bridge")
    r.add_argument("--port-base", help="adapter wired to the BASE unit (hears base TX)")
    r.add_argument("--port-head", help="adapter wired to the HEAD unit (hears head TX)")
    r.add_argument("--auto", action="store_true", help="auto-detect which is which from traffic")
    r.add_argument("--capture", action="store_true", help="start capturing immediately")
    a = ap.parse_args()
    if a.cmd == "detect":
        sys.exit(cmd_detect(a.ports or discover_serial_ports() or DEFAULT_PORTS))
    elif a.cmd == "run":
        run(a)
    else:
        ap.print_help()
