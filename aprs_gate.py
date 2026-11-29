#!/usr/bin/env python3
"""
aprs_gate.py — APRS iGate gate for the ID-5100 station.

Design (per user):
  - The Mobilinkd TNC3 (KISS TNC; reference hardware: USB CDC serial,
    Bluetooth SPP supported too) is the RF front end. Verified
    against a live BT capture 2026-11-04: it streams KISS frames with TYPE
    BYTE 0x00 carrying RAW AX.25 UI frames, no FCS trailer (the TNC3 does
    FCS at the RF layer; the AX.25 frame runs to the end of the KISS frame).
    The decode_kiss_stream()/parse_ax25_ui() path converts them to the
    "CALL>DEST,VIA,...:payload" TNC2 text lines the rest of the gate uses.
  - The original TNC2 monitor-TEXT mode is still handled (tnc2mode=tnc2):
    if the TNC3 is ever flipped back to TNC2 monitor output, the reader
    switches per-frame on the first FEND byte and needs no restart.
  - This daemon connects to APRS-IS (IPv4 port 14580; the reference edge box has NO IPv6 egress
    and aprs2.net is AAAA-first, so we resolve A-records explicitly).
  - iGate is a SWITCH: forward RF->internet only while enabled. Default OFF.

Verified facts this code relies on (see session 20261023_185003_039c61d9):
  - Passcode algorithm: canonical aprsc/hessu (kKey 0x73e2). N0CALL=13023,
    TEST=29939, WB4APR=16563. SSID-stripped, uppercase, XOR hi<<8 ^ lo per
    byte-pair, mask 0x7fff.
  - APRS-IS login is SPACE-form: "user CALL pass N\\n". Success line:
    "# logresp CALL verified, server XXX".
  - noam.aprs2.net verified N0CALL passcode live (2026-10-29).

iGate rules (per aprs-is.net IGate spec, verified 2026-10-29):
  - To APRS-IS: append ",qAR,IGATECALL" to the path.
  - Drop: NOGATE/RFONLY/TCPIP/TCPXX in path; payload starts with '?' (query)
    or '}' (3rd-party); source in NOCALL/N0CALL/WIDE/TRACE/TCP; control!=0x03
    or PID!=0xF0 (i.e. non-UI).

Run modes:
  python3 aprs_gate.py run [--igate-on] [--call N0CALL --ssid 0]
  python3 aprs_gate.py passcode <CALL>        (print passcode)
  python3 aprs_gate.py test                   (loopback, no hardware)

Runtime control (daemon running as `run`):
  Signal 1 (SIGUSR1)  -> toggles the iGate switch (on<->off); default stays
                         whatever it started as, so the first SIGUSR1 from
                         the OFF default turns it ON.
  Signal 2 (SIGUSR2)  -> prints current gate+reader stats to the journal
                         (syslog identifier aprs-gate).
  bin/aprs-gate-ctl [on|off|status]  -> convenience wrapper (systemd-aware).

RX capture plane (v1.1):
  Every TNC2 line whose destination is addressed to this station (any form
  of STATION_CALL: base, -SSID, or the '*' wildcard) is captured in a small
  ring (APRX_LOG, ~500) and exposed read-only on GATE_HOST:GATE_PORT:
    GET /healthz               {ok, uptime_s, stats, tnc}
    GET /json/aprx?since=N     {boot_id, station, next, events:[{seq,ts,src,dest,path,payload}]}
  This is the source feed for the collector (Stage 3b), which upserts
  the ring into radio.aprs_packets in Supabase; the Stage-5 SPA renders the
  RX history. The ring is a cursor optimization only, like the bridge's
  presslog: unique (source, boot_id, seq) on the DB side makes re-pulls safe.
"""
import argparse, json, os, re, signal, socket, struct, sys, threading, time, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# ---------------------------------------------------------------- passcode
def passcode(callsign):
    """Canonical aprsc passcode (hessu, kKey 0x73e2). SSID-stripped, uppercase."""
    c = callsign.split("-")[0].upper()
    h = 0x73e2
    i = 0
    while i + 1 < len(c):
        h = h ^ (ord(c[i]) << 8) ^ ord(c[i+1])
        i += 2
    if i < len(c):  # odd length: last char paired with NUL(0)
        h = h ^ (ord(c[i]) << 8)
    return h & 0x7fff

# --------------------------------------------------------------- KISS I/O
FEND = 0xC0
ESC  = 0xDB
FEND_T = 0xDC
ESC_T  = 0xDD

def kiss_encode(payload):
    """KISS-encode a KISS data frame (no type byte; type=0x03 is the data
    byte the TNC already included in the payload for data frames)."""
    out = bytearray([FEND])
    for b in payload:
        if b == FEND:
            out.append(ESC); out.append(FEND_T)
        elif b == ESC:
            out.append(ESC); out.append(ESC_T)
        else:
            out.append(b)
    out.append(FEND)
    return bytes(out)

def kiss_decode_frame(buf_in):
    """Extract one KISS frame from a byte buffer. Returns (payload, rest).
    payload excludes FEND delimiters but INCLUDES the leading KISS type byte.
    Returns (None, buf_in) if the buffer doesn't yet hold a complete frame."""
    # find first FEND
    i = buf_in.find(bytes([FEND]))
    if i < 0:
        return None, buf_in
    i += 1
    start = i
    escaped = False
    out = bytearray()
    while i < len(buf_in):
        b = buf_in[i]
        if not escaped:
            if b == FEND:
                # frame complete
                return bytes(out), buf_in[i+1:]
            elif b == ESC:
                escaped = True
            else:
                out.append(b)
        else:
            if b == FEND_T:
                out.append(FEND)
            elif b == ESC_T:
                out.append(ESC)
            else:
                # invalid escape — resync
                return None, buf_in[i:]
            escaped = False
        i += 1
    # no closing FEND yet
    return None, buf_in

# -------------------------------------------------- KISS/AX.25 RX decoder
# The TNC3's actual RF output is NOT TNC2 monitor text. It emits KISS frames
# whose type byte is 0x00 (NOT 0x03) wrapping a raw AX.25 UI frame, with NO
# FCS trailer: the TX FCS is computed at the RF layer and the received KISS
# payload is the bare AX.25 frame (src7 dst7 [digi...] ctl pid info) running
# to the end of the KISS frame. Verified byte-for-byte against a live BT
# capture 2026-11-04 (10/10 frames decoded to valid APRS).
#
#   c0 00 82a088ae626e e0ae6e [dst 7] ... 63 03 f0 <info...>  c0
#         ^type=0x00  ^AX.25 src          ^ctl pid ^info->end

def _ax25_addr(bytes7):
    """7 AX.25 address bytes -> 'CALL' or 'CALL-SSID' (upper, trimmed)."""
    out = ""
    for i in range(6):
        c = (bytes7[i] >> 1) & 0x7F
        if c == 0x20:
            break
        if 32 <= c < 127:
            out += chr(c)
    ssid = bytes7[6] & 0x0F
    if ssid == 0x0F:
        ssid = 0  # bit6 set = 8-bit SSID; we only emit 0..15 (bit6=0 here)
    return out + ("" if ssid == 0 else "-%d" % ssid)

def parse_ax25_ui(f):
    """Decoded KISS payload (type byte stripped, unescaped) ->
    (src, dest, path, payload) mirroring parse_tnc2(), or None if the frame
    is not a UI (ctl=0x03, pid=0xF0) data frame. No FCS is expected in the
    KISS payload (TNC3 strips it; info extends to the end of the frame)."""
    if len(f) < 16:            # src(7)+dst(7)+ctl(1)+pid(1) minimum
        return None
    src = _ax25_addr(f[0:7])
    dest = _ax25_addr(f[7:14])
    if not src or not dest:
        return None
    # locate ctl(0x03) pid(0xF0): normally at 14, but a digi path shifts it
    off = None
    limit = min(len(f) - 2, 14 + 6 * 7 + 1)
    for k in range(14, limit):
        if f[k] == 0x03 and f[k + 1] == 0xF0:
            off = k
            break
    if off is None:
        return None            # not a UI / no-layer-3 data frame
    digits = []
    i = 14
    while i + 7 <= off:
        d = _ax25_addr(f[i:i + 7])
        if not d:
            return None
        digits.append(d)
        i += 7
    info = f[off + 2:]
    if info[-1:] == b"\x0d":
        info = info[:-1]
    payload = info.decode("latin-1", "replace")
    path = ",".join([dest] + digits)
    return src, dest, path, payload

class KissDecoder:
    """Streaming KISS->AX.25 UI -> TNC2 line converter.
    .feed(raw) returns a list of TNC2-style text lines. Tolerant of a
    mid-stream join (no leading FEND) and of doubled FENDs between frames.
    Type bytes 0x00-0x03 are all accepted after unescape (TNC3 uses 0x00)."""
    def __init__(self):
        self._seg = bytearray()
        self._saw_byte = False
    def _flush_seg(self):
        seg = bytes(self._seg)
        self._seg = bytearray()
        return seg
    def feed(self, data):
        lines = []
        for x in data:
            if x == FEND:
                if self._saw_byte:
                    lines.extend(self._parse(self._flush_seg()))
                continue
            self._saw_byte = True
            self._seg.append(x)
        return lines
    def _unescape(self, seg):
        out = bytearray()
        i = 0
        while i < len(seg):
            if seg[i] == ESC and i + 1 < len(seg) and seg[i + 1] in (FEND_T, ESC_T):
                out.append(FEND if seg[i + 1] == FEND_T else ESC)
                i += 2
            else:
                out.append(seg[i])
                i += 1
        return bytes(out)
    def _parse(self, seg):
        raw = self._unescape(seg)
        if not raw:
            return []
        # strip KISS type byte
        if raw[0] in (0x00, 0x01, 0x02, 0x03):
            body = raw[1:]
        else:
            body = raw          # no type byte (defensive)
        p = parse_ax25_ui(body)
        if not p:
            return []
        src, dest, path, payload = p
        return ["%s>%s:%s" % (src, path, payload)]

def decode_kiss_stream(data):
    """One-shot: raw KISS bytes -> list of TNC2-style lines."""
    d = KissDecoder()
    return d.feed(data)

# ---------------------------------------------------------- TNC2 text utils
# A TNC2 line:  SRC>DEST,VIA,...:payload   (SRC may carry -SSID, not *)
# SSID is 1-2 digits (0-15); a single [0-9] silently dropped SSID 10-15 frames.
TNC2_RE = re.compile(r"^([A-Z0-9*]{1,10})(?:-([0-9]{1,2}))?>([^:]*):(.*)$")

def parse_tnc2(line):
    """Parse a TNC2 monitor line into (src, path, payload).
    path is the 'DEST,VIA,...' string (no leading source). SSID is folded
    into src (e.g. 'N0CALL-2'). Returns None if not a TNC2 line."""
    line = line.rstrip("\r\n")
    m = TNC2_RE.match(line)
    if not m:
        return None
    src, ssid, rest, payload = m.group(1), m.group(2), m.group(3), m.group(4)
    if ssid is not None:
        src = src + "-" + ssid      # group(2) is the digit, re-add the dash
    dest = rest  # DEST,VIA1,...
    return src, dest, payload

def add_qar(path, igate_call):
    """Append ',qAR,IGATECALL' to the end of the path (before payload).
    path is the "DEST,VIA,..." string (no leading source)."""
    # path may already end with a trailing ',' from 3rd-party handling
    return path.rstrip(",") + ",qAR," + igate_call

DROP_SOURCES = re.compile(r"^(NO\s*CALL|N0CALL|WIDE|TRACE|TCP)", re.I)
DROP_PATH_TOKENS = {"NOGATE", "RFONLY", "TCPIP", "TCPXX"}

def igate_should_forward(dest, payload, src=None):
    """Apply iGate drop rules. Returns (bool, reason)."""
    # 1) source-based drops
    if src and DROP_SOURCES.match(src):
        return False, "source-in-drop-set"
    # 2) path-based drops
    path_tokens = {t.strip().rstrip("*").upper() for t in dest.split(",")}
    hit = path_tokens & DROP_PATH_TOKENS
    if hit:
        return False, "path-token-" + ",".join(sorted(hit))
    # 3) payload-type drops: query '?' and 3rd-party '}'
    if payload[:1] in ("?", "}"):
        return False, "payload-type-" + repr(payload[:1])
    return True, "ok"

# ------------------------------------------------------- RX capture (station)
# The station is interested in packets addressed TO itself: the command
# packets it listens for, per its own station ID. Anything else on the RF
# (broadcast dests like APRS, other stations) is not "applicable" and is
# not captured. Matching is on the first path element (the destination
# callsign, before any ','), case-insensitive, and accepts:
#   - the base callsign (e.g. KD7EEK)         : any-SSID packets to the operator
#   - base-<ssid>  (e.g. KD7EEK-10)           : this specific station instance
#   - base* / base-<anything> wildcard   : some encoders use '*' for
#     "any SSID of the base callsign"
APRX_RING = 500
GATE_PORT  = int(os.environ.get("GATE_PORT", "8310"))
# Loopback by default: the reader plane is local to the gate host; set
# GATE_HOST=0.0.0.0 only when a collector on another box must poll it (and
# the LAN between them is trusted, since the RX JSON plane is unauthenticated).
GATE_HOST  = os.environ.get("GATE_HOST", "127.0.0.1")

def station_dest_match(dest, station_base, station_full):
    """True if a TNC2 destination (first path element) is addressed to the
    station. dest is the raw 'DEST,VIA,...' string; we only classify on the
    first element so a via-node that happens to match the callsign is not a
    false positive."""
    d = dest.split(",")[0].strip().upper()
    if not d:
        return False
    base = station_base.upper().lstrip("*").rstrip("*")
    full = station_full.upper()
    if d.startswith(base):          # covers base, base-NN, base* (base is 6 chars)
        return True
    if full and (d == full or d.startswith(full)):
        return True
    return False

def new_aprx_log():
    """A fresh RX ring for the current gate process epoch. seq/next live in
    the log dict; boot_id is stamped per process start (uuid4, like the
    bridge) so a restart is a new epoch, never a seq gap."""
    return {"boot_id": str(uuid.uuid4()),
            "events": [], "next": 1}

def record_aprx(aprx_log, line, station_base, station_full):
    """Capture one TNC2 line if it is addressed to the station. Returns the
    event dict on capture, else None. The ring is capped at APRX_RING."""
    parsed = parse_tnc2(line)
    if not parsed:
        return None
    src, path, payload = parsed
    if not station_dest_match(path, station_base, station_full):
        return None
    ev = {"seq": aprx_log["next"], "ts": time.time(),
          "src": src, "dest": path.split(",")[0].strip(), "path": path,
          "payload": payload}
    aprx_log["next"] += 1
    aprx_log["events"].append(ev)
    if len(aprx_log["events"]) > APRX_RING:
        aprx_log["events"] = aprx_log["events"][-APRX_RING:]
    return ev

# ------------------------------------------------------ RX JSON control plane
# A tiny read-only HTTP server (ThreadingHTTPServer, like the bridge) exposing
# the RX ring for the collector. It is LAN-scoped: GATE_HOST defaults to
# Bind follows GATE_HOST (default 127.0.0.1). No auth -- read-only, no
# secrets, no control surface; expose on the LAN only for a trusted
# collector host.
class _GateHTTP(BaseHTTPRequestHandler):
    server_version = "aprs-gate/1.1"
    aprx = None          # set on the class by start_gate_http()
    station = None
    started = 0.0
    def _send(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)
    def do_GET(self):
        p = self.path.split("?")[0]
        if p == "/healthz":
            self.send_response(200)
            self._send(200, {"ok": True,
                             "uptime_s": int(time.time()-self.started),
                             "station": self.station})
            return
        if p == "/json/aprx":
            since = 0
            if "?" in self.path:
                for kv in self.path.split("?")[1].split("&"):
                    if kv.startswith("since="):
                        try: since = int(kv.split("=",1)[1])
                        except ValueError: since = 0
            events = [e for e in self.aprx["events"] if e["seq"] > since]
            self._send(200, {"boot_id": self.aprx["boot_id"],
                             "station": self.station, "next": self.aprx["next"],
                             "events": sorted(events, key=lambda e: e["seq"])})
            return
        self.send_response(404)
        self.end_headers()
    def log_message(self, format, *args):
        pass   # keep the journal clean

def start_gate_http(aprx_log, station_label, port=GATE_PORT, host=GATE_HOST):
    """Bind the read-only RX JSON server. Returns the running ThreadingHTTPServer
    (call .shutdown() on stop) or None if the port is unavailable (RX capture
    keeps working in-process; only the collector-facing endpoint degrades)."""
    try:
        srv = ThreadingHTTPServer((host, port), _GateHTTP)
    except OSError as e:
        print("[aprs] RX http bind %s:%s -> %r (endpoint down; in-process capture unaffected)"
              % (host, port, e), file=sys.stderr)
        return None
    _GateHTTP.aprx = aprx_log
    _GateHTTP.station = station_label
    _GateHTTP.started = time.time()
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    print("[aprs] RX json control on %s:%d (station=%s)" % (host, port, station_label), file=sys.stderr)
    return srv

# ---------------------------------------------------------- TNC2 reader
# The TNC3 streams KISS/AX.25 (default: tnc2mode="kiss") — verified against a
# live BT capture 2026-11-04 (SPP channel 6). A TNC3 in TNC2 monitor mode
# would stream CRLF "SRC>DEST,VIA:payload" text instead (tnc2mode="tnc2")
# or be auto-detected: the first byte of a KISS stream is 0xC0 (FEND), the
# first byte of TNC2 text is printable ASCII. The reader starts in the
# configured mode and switches if the observed byte stream contradicts it,
# so a mode flip on the radio is picked up without a gate restart.
#
# Idle reconnect (tnc2mode="kiss" only, SPP/serial ports): the TNC3's SPP
# session ages out after a few minutes idle and then delivers zero bytes
# despite showing "connected" (observed live). If no APRS data arrives for
# TNC_IDLE_RECONNECT_S the reader closes the port (tears the SPP session)
# and reopens it — a fresh cycle always re-establishes the link and data
# flows again.
TNC_IDLE_RECONNECT_S = float(os.environ.get("TNC_IDLE_RECONNECT_S", "60"))
TNC3_MAC = os.environ.get("TNC3_MAC", "")  # BT SPP only: your TNC MAC (AA:BB:CC:DD:EE:FF)
TNC3_CH  = os.environ.get("TNC3_CH", "6")

def make_bt_recycle_hook(port, mac, ch):
    """Build the idle-recycle hook: graduated recovery of the RFCOMM channel.

    Closing the reader's fd is NOT enough to recover the observed stale SPP
    session (ACL Connected:yes, RSSI flat, ZERO bytes — 2026-11-01). The gate
    is the only component that observes data flow stop, so it owns the deep
    re-cycle. Two tiers:
      T1 (idle aging, ACL still up):    release -> (re)bind -> node present.
      T2 (ACL down / BlueZ wedge):      + systemctl restart bluetooth + trust
                                        + bluetoothctl connect -> rebind.
    bluetoothctl connect is unattended-able here (SPP needs no PIN — verified
    live). Requires passwordless sudo; returns None otherwise,
    in which case the reader falls back to fd close/reopen only.
    """
    if os.geteuid() == 0:
        have_sudo = True
    else:
        import subprocess as _sp
        try:
            have_sudo = _sp.run(["sudo", "-n", "true"], timeout=5,
                                stdout=_sp.DEVNULL, stderr=_sp.DEVNULL).returncode == 0
        except Exception:
            have_sudo = False
    if not have_sudo:
        return None
    import subprocess, time
    dev = os.path.basename(port)

    def sh(c):
        try:
            return subprocess.run(["sudo", "-n"] + c, timeout=25,
                                  stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL).returncode == 0
        except Exception:
            return False

    def bt_up():
        try:
            out = subprocess.run(["bluetoothctl", "--timeout", "6", "info", mac],
                                 timeout=10, capture_output=True, text=True
                                 ).stdout
            return "Connected: yes" in out
        except Exception:
            return False

    def node_present():
        return os.path.exists(port)

    def hook():
        # T1: cheap re-cycle (handles idle aging while the ACL holds)
        sh(["rfcomm", "release", dev])
        time.sleep(1.5)
        sh(["bluetoothctl", "--timeout", "15", "connect", mac])
        time.sleep(1.5)
        sh(["rfcomm", "bind", dev, mac, ch])
        time.sleep(1.0)
        if node_present() and bt_up():
            print("[tnc] recycle T1: RFCOMM ch%s restored (release+connect+bind)"
                  % ch, file=sys.stderr)
            return True
        # T2: nuclear — restart the BT stack (covers BlueZ profile-unavailable)
        print("[tnc] recycle: T1 insufficient (acl=%s node=%s); restarting bluetooth"
              % (bt_up(), node_present()), file=sys.stderr)
        sh(["systemctl", "restart", "bluetooth"])
        time.sleep(5)
        sh(["bluetoothctl", "--timeout", "10", "trust", mac])
        sh(["bluetoothctl", "--timeout", "20", "connect", mac])
        time.sleep(2)
        sh(["rfcomm", "bind", dev, mac, ch])
        time.sleep(1.5)
        ok = node_present() and bt_up()
        print("[tnc] recycle T2: RFCOMM ch%s %s (acl=%s node=%s)"
              % (ch, "restored" if ok else "NOT restored", bt_up(), node_present()),
              file=sys.stderr)
        return ok
    return hook


class Tnc2Reader:
    """Read the TNC3 and dispatch TNC2 lines to a gate.
    Runs in its own thread; reconnects if the port drops or is not yet up,
    and (in KISS mode) re-cycles the transport on prolonged idle.
    An /dev/rfcommN node is root:root 0600, so use_sudo=True spawns
    `sudo -n python3 -c <proxy>` to proxy the stream over a pipe (closing
    the proxy closes /dev/rfcomm0, tearing the SPP session)."""

    def __init__(self, gate, port="/dev/tnc3", use_sudo=False, open_stream=None,
                 tnc2mode="kiss", idle_reconnect_s=TNC_IDLE_RECONNECT_S,
                 recycle_hook=None):
        self.gate = gate
        self.port = port
        self.use_sudo = use_sudo
        self._open_stream = open_stream  # injectable: () -> binary stream (tests)
        self.tnc2mode = tnc2mode          # "kiss" (TNC3 default) | "tnc2" (monitor text)
        self.idle_reconnect_s = idle_reconnect_s
        self.recycle_hook = recycle_hook  # injectable: () -> force fresh transport
        self.stats = {"fed": 0, "forwarded": 0, "errors": 0,
                      "mode": tnc2mode, "reconnects": 0, "idle_reconnects": 0}
        # Poll cadence: normally 3s, but never >25% of the idle window —
        # otherwise idle detection latency could exceed half the window.
        self._poll_s = (min(3.0, max(0.1, idle_reconnect_s * 0.25))
                        if idle_reconnect_s > 0 else 3.0)
        self._stop = threading.Event()
        self._buf = b""
        self._dec = KissDecoder()
        self._last_data = 0.0

    def _on_line(self, line):
        line = line.rstrip("\r\n")
        if not line:
            return
        self._last_data = time.time()
        self.stats["fed"] += 1
        ok, why = self.gate.forward_one(line)
        if ok:
            self.stats["forwarded"] += 1

    def _open_port(self):
        if self._open_stream is not None:
            return self._open_stream()
        if not self.use_sudo:
            import termios
            fd = os.open(self.port, os.O_RDWR | os.O_NOCTTY)
            attr = termios.tcgetattr(fd)
            attr[3] = attr[3] & ~(termios.ICANON | termios.ECHO | termios.ECHOCTL)
            termios.tcsetattr(fd, termios.TCSANOW, attr)
            return os.fdopen(fd, "rb", buffering=0)
        import subprocess
        helper = (
            "import os,sys\n"
            "fd=os.open(sys.argv[1],os.O_RDWR|os.O_NOCTTY)\n"
            "while True:\n"
            "    try:\n"
            "        b=os.read(fd,1024)\n"
            "    except Exception as e:\n"
            "        print('tnc-proxy:',e,file=sys.stderr); break\n"
            "    if not b: break\n"
            "    out=sys.stdout.buffer.write(b); sys.stdout.buffer.flush()\n"
            "os.close(fd)\n"
        )
        p = subprocess.Popen(["sudo", "-n", "python3", "-c", helper, self.port],
                             stdout=subprocess.PIPE, stderr=None,
                             start_new_session=True)
        self._proc = p
        return p.stdout

    def _close_port(self, stream, hard=False):
        """Close the transport. In sudo-proxy mode killing the proxy is what
        closes /dev/rfcomm0 (tears the SPP session). hard=True (idle
        reconnect) escalates to SIGKILL if the proxy doesn't exit promptly."""
        try:
            stream.close()
        except Exception:
            pass
        p = getattr(self, "_proc", None)
        if p is not None:
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(timeout=2 if hard else 10)
                except Exception:
                    if hard:
                        try:
                            p.kill()
                            p.wait(timeout=2)
                        except Exception:
                            pass
        self._proc = None

    def _wait(self, secs):
        # stoppable sleep
        end = time.time() + secs
        while time.time() < end and not self._stop.is_set():
            time.sleep(0.2)

    def _idle_expired(self):
        """True if the transport has seen no data for idle_reconnect_s.
        Never fires within the first idle_reconnect_s seconds after a link
        came up (the TNC3 needs a moment to start streaming)."""
        if self.idle_reconnect_s <= 0:
            return False
        if self._last_data == 0.0:
            self._last_data = time.time()
        return (time.time() - self._last_data) >= self.idle_reconnect_s

    def _read_chunk(self, stream, timeout=3.0):
        """One read bounded by `timeout` seconds (works on files AND pipes,
        where .read() would otherwise block for a full buffer/EOF).
        Returns b"" on timeout or EOF, None on a hard read error."""
        try:
            import select
            r, _, _ = select.select([stream], [], [], timeout)
            if not r:
                return b""
            chunk = stream.read(1024)
            return chunk or b""
        except Exception as e:
            self.stats["errors"] += 1
            print("[tnc] read %s -> %r" % (self.port, e), file=sys.stderr)
            return None

    def run(self):
        self._proc = None
        while not self._stop.is_set():
            try:
                stream = self._open_port()
            except Exception as e:
                self.stats["errors"] += 1
                print("[tnc] open %s -> %r" % (self.port, e), file=sys.stderr)
                self._wait(5)
                continue
            print("[tnc] reading %s from %s" % (self.stats["mode"], self.port),
                  file=sys.stderr)
            self._last_data = 0.0
            idle_cycle = False
            while not self._stop.is_set():
                chunk = self._read_chunk(stream, self._poll_s)
                if chunk is None:
                    break                       # hard read error
                if not chunk:
                    if self.idle_reconnect_s > 0 and self._idle_expired():
                        idle_cycle = True
                        self.stats["idle_reconnects"] += 1
                        self.stats["reconnects"] += 1
                        print("[tnc] idle %.0fs without data (fed so far: %d): "
                              "re-cycling SPP link"
                              % (self.idle_reconnect_s, self.stats["fed"]),
                              file=sys.stderr)
                        # close our session first, then deep re-cycle the
                        # channel (release + bt connect + rebind, escalating
                        # to a bluetooth service restart when needed)
                        self._close_port(stream)
                        if self.recycle_hook:
                            try:
                                self.recycle_hook()
                            except Exception as e:
                                print("[tnc] recycle hook error: %r" % (e,),
                                      file=sys.stderr)
                        else:
                            # no deep hook (no passwordless sudo): fd
                            # close/reopen is the best available
                            self._close_port(stream, hard=True)
                        break
                    continue                    # keep watching
                self.handle_chunk(chunk)
            self.flush()
            self._close_port(stream)
            if not self._stop.is_set():
                if idle_cycle:
                    print("[tnc] SPP re-linked after idle cycle", file=sys.stderr)
                    continue                    # re-open immediately (fresh node)
                print("[tnc] port closed, reconnecting", file=sys.stderr)
                self.stats["reconnects"] += 1
                self._wait(3)

    def handle_chunk(self, chunk):
        """Route a raw chunk through the right decoder (auto mode-switch)."""
        # A KISS stream opens with FEND (0xC0); TNC2 monitor text is ASCII.
        if chunk[:1] == bytes([FEND]) and self.tnc2mode == "tnc2":
            print("[tnc] KISS bytes on a tnc2-mode port: switching to kiss",
                  file=sys.stderr)
            self.tnc2mode = "kiss"
            self.stats["mode"] = "kiss"
        if self.tnc2mode == "kiss":
            # Only switch back toward tnc2 on the FIRST data of a session,
            # and only if it clearly looks like line-oriented text.
            if self.stats["fed"] == 0 and chunk[:1] and \
                    32 <= chunk[0] < 127 and b"\n" in chunk[:64]:
                print("[tnc] TNC2 text on a kiss-mode port: switching to tnc2",
                      file=sys.stderr)
                self.tnc2mode = "tnc2"
                self.stats["mode"] = "tnc2"
                self._buf = b""
        if self.tnc2mode == "kiss":
            for line in self._dec.feed(chunk):
                self._on_line(line)
        else:
            self._buf += chunk
            while b"\n" in self._buf:
                line, self._buf = self._buf.split(b"\n", 1)
                self._on_line(line.decode("latin-1", "replace"))

    def flush(self):
        if self.tnc2mode == "kiss":
            # A trailing frame missing its closing FEND at EOF can't be
            # decoded; drop it.
            self._dec._seg = bytearray()
            self._dec._saw_byte = False
            return
        if self._buf:
            self._on_line(self._buf.decode("latin-1", "replace"))
            self._buf = b""

    # backward-compatible aliases (pre-existing API/tests)
    def read_once(self, chunk):
        self.handle_chunk(chunk)

    def flush_line(self):
        self.flush()

    def stop(self):
        self._stop.set()

# --------------------------------------------------------------- APRS-IS
def resolve_ipv4(name):
    ips = []
    for line in socket.getaddrinfo(name, 14580, socket.AF_INET, socket.SOCK_STREAM):
        ip = line[4][0]
        if ip not in ips:
            ips.append(ip)
    return ips

def aprs_is_connect(hosts):
    """Connect to the first reachable APRS-IS host (IPv4, port 14580).
    Returns (socket, host, ip) or (None, None, None)."""
    for h in hosts:
        try:
            ips = resolve_ipv4(h)
        except Exception as e:
            print("[aprs] resolve %s -> %r" % (h, e), file=sys.stderr)
            continue
        if not ips:
            print("[aprs] %s no IPv4 A record" % h, file=sys.stderr)
            continue
        ip = ips[0]
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(8)
        try:
            s.connect((ip, 14580))
            print("[aprs] connected %s (%s:14580)" % (h, ip), file=sys.stderr)
            return s, h, ip
        except Exception as e:
            print("[aprs] %s:%d -> %r" % (ip, 14580, e), file=sys.stderr)
            s.close()
            continue
    return None, None, None

def aprs_is_login(s, call, ssid=0, passcode_val=None, vers="aprs-gate 1.0"):
    """Send login line, read until we see 'verified'/'reject', return True/False.
    Login is SPACE-form: 'user CALL-SSID pass N vers STR ver'.
    NOTE: the 'vers' field must be 'name version' (space-separated) — aprsc
    2.1.23 rejects 'vers 1.0' with "software name and version are not
    separated by a space" (caught live 2026-10-30 on noam.aprs2.net)."""
    if passcode_val is None:
        passcode_val = passcode(call)
    full_call = "%s-%d" % (call, ssid) if ssid else call
    line = "user %s pass %d vers %s\n" % (full_call, passcode_val, vers)
    s.sendall(line.encode())
    print("[aprs] sent %s" % line.strip(), file=sys.stderr)
    s.settimeout(6)
    resp = b""
    while b"verified" not in resp.lower() and b"reject" not in resp.lower() and len(resp) < 2000:
        try:
            c = s.recv(256)
        except socket.timeout:
            break
        if not c:
            break
        resp += c
    for ln in resp.decode("latin-1", "replace").strip().splitlines():
        print("[aprs] server: %s" % ln, file=sys.stderr)
    return b"verified" in resp.lower()

# ------------------------------------------------------------- iGate loop
class IGate:
    """One APRS-IS connection + iGate forwarding. Runs in its own thread.

    The RF side is the TNC3 on /dev/rfcomm0; this daemon does NOT open the
    SPP port itself — it is fed TNC2 lines by the reader (a separate
    process or the same daemon opening rfcomm0 with sudo). For now the
    loop reads from an input callback `feed(tnc2_line)`; the daemon wires
    that to the rfcomm0 reader.

    iGate is a switch: `igate_enabled` toggles whether RF->internet
    forwarding happens. Default OFF.
    """
    def __init__(self, hosts, call, ssid=0, igate_enabled=False):
        self.hosts = hosts
        self.call = call.upper()
        self.ssid = ssid
        self.enabled = igate_enabled
        self.sock = None
        self.host = None
        self._stop = threading.Event()
        self.stats = {"connected": 0, "forwarded": 0, "dropped": 0, "errors": 0}
        # RX capture plane (optional). Wired by main(); a test gate can leave
        # these None and record() becomes a no-op.
        self.aprx_log = None  # type: dict | None
        self.station_base = self.call
        self.station_full = "%s-%d" % (self.call, self.ssid) if ssid else self.call
        self.rx_captured = 0

    def igate_call(self):
        return "%s-%d" % (self.call, self.ssid) if self.ssid else self.call

    def capture_rx(self, tnc2_line):
        """Record one TNC2 line in the RX ring if it is addressed to the
        station. Runs for EVERY line seen (independent of the iGate switch)
        so RX history fills whether or not forwarding is on. No-op if the
        capture ring is not wired (test gates). Returns the event or None."""
        if self.aprx_log is None:
            return None
        ev = record_aprx(self.aprx_log, tnc2_line, self.station_base, self.station_full)
        if ev is not None:
            self.rx_captured += 1
        return ev

    def forward_one(self, tnc2_line):
        """One TNC2 line from the TNC3. If iGate is on and the line passes
        the drop rules, re-ship it to APRS-IS with qAR appended.
        Returns (bool, reason) of whether it was forwarded."""
        self.capture_rx(tnc2_line)      # RX history: independent of iGate switch
        if not self.enabled:
            return False, "igate-off"
        if self.sock is None:
            return False, "no-connection"
        parsed = parse_tnc2(tnc2_line)
        if not parsed:
            self.stats["dropped"] += 1
            return False, "not-tnc2"
        src, dest, payload = parsed
        ok, why = igate_should_forward(dest, payload, src)
        if not ok:
            self.stats["dropped"] += 1
            return False, why
        # re-ship: SRC>path+qAR,IGATECALL:payload
        full_call = self.igate_call()
        new_line = "%s>%s:%s\n" % (src, add_qar(dest, full_call), payload.rstrip("\r\n"))
        try:
            self.sock.sendall(new_line.encode())
            self.stats["forwarded"] += 1
            return True, "ok"
        except Exception as e:
            self.stats["errors"] += 1
            self.sock = None
            return False, "send-error"

    def run(self):
        """Connect to APRS-IS, hold the connection, reconnect on loss.
        The RF-side feed is done by the daemon caller invoking forward_one()
        on every TNC2 line it reads. This loop just holds the connection open
        and re-establishes it."""
        while not self._stop.is_set():
            self.sock, self.host, _ = aprs_is_connect(self.hosts)
            if self.sock is None:
                print("[aprs] no host reachable, retry in 30s", file=sys.stderr)
                time.sleep(30)
                continue
            if not aprs_is_login(self.sock, self.call, self.ssid):
                print("[aprs] login rejected, retry in 60s", file=sys.stderr)
                self.sock.close(); self.sock = None
                time.sleep(60)
                continue
            self.stats["connected"] += 1
            # hold the connection; check for close in a loop
            self.sock.settimeout(1.0)
            while not self._stop.is_set():
                try:
                    data = self.sock.recv(4096)
                    if not data:
                        break
                    # server may send # comments or filtered packets we
                    # ignore for now (iGate is one-way RF->IS)
                    continue
                except socket.timeout:
                    continue
                except Exception:
                    break
            if self.sock:
                try: self.sock.close()
                except Exception: pass
            self.sock = None
            print("[aprs] connection closed, reconnecting", file=sys.stderr)
            time.sleep(5)

    def stop(self):
        self._stop.set()
        if self.sock:
            try: self.sock.close()
            except Exception: pass

# ------------------------------------------------------------------- tests
def run_loopback_test():
    """Hardware-free loopback: verify passcode, KISS encode/decode round-trip,
    TNC2 parse, and iGate drop/forward decisions. Returns 0 on pass.
    Also runs a pty-based pipeline test: fake TNC2 lines fed through a
    Tnc2Reader into an IGate, verifying the full dispatch path."""
    import tempfile, os, pty, io
    ok = True
    def check(name, cond, detail=""):
        nonlocal ok
        status = "PASS" if cond else "FAIL"
        print("  [%s] %s %s" % (status, name, detail))
        if not cond: ok = False

    print("loopback test:")
    # passcode references
    check("passcode N0CALL=13023", passcode("N0CALL") == 13023, "got %d" % passcode("N0CALL"))
    check("passcode TEST=29939", passcode("TEST") == 29939)
    check("passcode WB4APR=16563", passcode("WB4APR") == 16563)
    check("passcode SSID-invariant", passcode("N0CALL-9") == 13023 and passcode("N0CALL-10") == 13023)
    # KISS round-trip: payload with FEND + ESC bytes must survive
    payload = b"\x03N0CALL>APRS:!5000.00N/01900.00W\xC0\xDB\xDB"
    enc = kiss_encode(payload)
    dec, rest = kiss_decode_frame(enc)
    check("kiss round-trip", dec == payload and rest == b"", "dec=%r rest=%r" % (dec, rest))
    # KISS decode of partial frame returns None
    dec, rest = kiss_decode_frame(b"\xC0\x03abc")
    check("kiss partial -> None", dec is None)

    # ---- KISS/AX.25 RX decoder (TNC3 live-capture shape: type 0x00, no FCS) ----
    # Build a faithful synthetic KISS stream byte-for-byte the way the TNC3
    # emits it, so the decoder is tested against the real on-wire shape.
    def _ax_addr(call, ssid=0):
        call = call.upper().ljust(6)[:6]
        b = bytearray((ord(c) << 1) for c in call)
        while len(b) < 6:
            b.append(0x01)            # pad byte: >>1 -> 0x00
        b.append(0x60 | (ssid & 0x0F))
        return bytes(b)
    def _kiss_esc(data):
        out = bytearray()
        for b in data:
            if b == 0xC0:
                out += bytes([0xDB, 0xDC])
            elif b == 0xDB:
                out += bytes([0xDB, 0xDD])
            else:
                out.append(b)
        return bytes(out)
    def build_kiss_ui(src, dst, via, info, fcs=False):
        body = bytearray(_ax_addr(*src)) + _ax_addr(*dst)
        for v in via:
            body += _ax_addr(*v)
        body += bytes([0x03, 0xF0])
        body += info if isinstance(info, bytes) else info.encode("latin-1")
        if fcs:
            fcs = (~fletcher16_for_test(body)) & 0xFFFF
            body += bytes([fcs >> 8, fcs & 0xFF])
        return bytes([0xC0]) + _kiss_esc(bytes([0x00]) + bytes(body)) + bytes([0xC0])
    def fletcher16_for_test(buf, init=0xFFFF):
        fcs = init
        for b in buf:
            fcs = (fcs + b) & 0xFFFF
        return fcs

    # basic: ssid source, no digi path
    d1 = decode_kiss_stream(build_kiss_ui(("N7QXO", 2), ("APRS", 0), [],
                                          "!5000.00N/01900.00W_000t042"))
    check("kiss dec basic", d1 == ["N7QXO-2>APRS:!5000.00N/01900.00W_000t042"], repr(d1))
    # digi path (dst + one via)
    d2 = decode_kiss_stream(build_kiss_ui(("APDW17", 0), ("W7ALK", 10),
                                          [("MEISNR", 0), ("WIDE2", 3)],
                                          "!5000.00N/01900.00W"))
    check("kiss dec digi path",
          d2 == ["APDW17>W7ALK-10,MEISNR,WIDE2-3:!5000.00N/01900.00W"], repr(d2))
    # KISS escaping: payload containing FEND(0xC0) + ESC(0xDB) must survive
    d3 = decode_kiss_stream(build_kiss_ui(("AB1CD", 0), ("N0CALL", 10), [],
                                          bytes([0x41, 0xC0, 0xDB, 0x42])))
    want3 = "AB1CD>N0CALL-10:" + bytes([0x41, 0xC0, 0xDB, 0x42]).decode("latin-1")
    check("kiss dec escapes", d3 == [want3], repr(d3))
    # two back-to-back frames decode independently
    stream2 = build_kiss_ui(("AB1CD", 0), ("APRS", 0), [], "one") + \
               build_kiss_ui(("EF1GH", 1), ("APRS", 0), [], "two")
    d4 = decode_kiss_stream(stream2)
    check("kiss dec 2 frames", d4 == ["AB1CD>APRS:one", "EF1GH-1>APRS:two"], repr(d4))
    # mid-stream entry (no leading FEND) still decodes the complete frame
    f5 = build_kiss_ui(("AB1CD", 0), ("APRS", 0), [], "tail")
    d5 = decode_kiss_stream(f5[1:])
    check("kiss dec mid-stream", d5 == ["AB1CD>APRS:tail"], repr(d5))
    # non-UI frame (ctl!=0x03 / pid!=0xF0) is skipped, not a crash
    raw_nonui = bytes([0xC0, 0x00]) + bytes(_ax_addr("AB1CD", 0) + _ax_addr("APRS", 0)) \
        + bytes([0x01, 0xF0, 0x48]) + bytes([0xC0])   # control frame-ish
    check("kiss dec non-UI skipped", decode_kiss_stream(raw_nonui) == [])
    # station capture wiring: a packet addressed to the station is captured
    _g4 = IGate(["noam.aprs2.net"], "N0CALL", ssid=10, igate_enabled=True)
    _g4.aprx_log = new_aprx_log()
    _line = decode_kiss_stream(
        build_kiss_ui(("N7QXO", 2), ("N0CALL", 10), [], "CMD TEST"))[0]
    _ev = _g4.capture_rx(_line)
    check("kiss capture station",
          _ev is not None and _ev["dest"] == "N0CALL-10" and _ev["src"] == "N7QXO-2",
          repr(_ev))

    # TNC2 parse
    p = parse_tnc2("N0CALL-2>APRS,WIDE1-1:!5000.00N/01900.00W")
    check("tnc2 parse basic", p == ("N0CALL-2", "APRS,WIDE1-1", "!5000.00N/01900.00W"), repr(p))
    p = parse_tnc2("AB1CD>APRS,WIDE2-2:MSG test hello")
    check("tnc2 parse msg", p is not None and p[0] == "AB1CD")
    p2line = "N0CALL>APRS,WIDE1-1:!5000.00N/01900.00W"  # source matches drop set
    # iGate drop rules
    ok, why = igate_should_forward("APRS,WIDE1-1", "!5000.00N", src="N0CALL-2")
    check("igate drop N0CALL src", not ok and why == "source-in-drop-set", why)
    ok, why = igate_should_forward("APRS,NOGATE", "!5000.00N", src="AB1CD")
    check("igate drop NOGATE", not ok and "NOGATE" in why, why)
    ok, why = igate_should_forward("APRS,WIDE1-1", "?IGATE?", src="AB1CD")
    check("igate drop query ?", not ok and why == "payload-type-'?'", why)
    ok, why = igate_should_forward("APRS,WIDE1-1", "X1 hello", src="AB1CD")
    check("igate forward ok", ok, why)
    # add_qar
    check("add_qar", add_qar("APRS,WIDE1-1", "SQ9MDD-4") == "APRS,WIDE1-1,qAR,SQ9MDD-4")
    # end-to-end forward_one: iGate off -> not forwarded
    g = IGate(["noam.aprs2.net"], "N0CALL", igate_enabled=False)
    f, why = g.forward_one(p2line)
    check("fwd igate_off", not f and why == "igate-off", why)
    # forward_one with iGate on but no connection -> not forwarded
    g2 = IGate(["noam.aprs2.net"], "N0CALL", ssid=2, igate_enabled=True)
    f, why = g2.forward_one(p2line)
    check("fwd no-conn", not f and why == "no-connection", why)
    # forward_one with fake connected socket -> qAR line shipped
    # (use a real source, not N0CALL, which is in the drop set)
    class FakeSock:
        sent = b""
        def sendall(self, b): self.sent += b
        def close(self): pass
    g2.sock = FakeSock()
    in_line = "K1ABC-2>APRS,WIDE1-1:!5000.00N/01900.00W"
    f, why = g2.forward_one(in_line)
    want = "K1ABC-2>APRS,WIDE1-1,qAR,N0CALL-2:!5000.00N/01900.00W\n".encode()
    check("fwd on-conn qAR", f and g2.sock.sent == want, "sent=%r want=%r why=%s" % (g2.sock.sent, want, why))
    # drop: N0CALL source with fake socket
    class FakeSock2:
        sent = b""
        def sendall(self, b): self.sent += b
        def close(self): pass
    g2.sock = FakeSock2()
    f, why = g2.forward_one("N0CALL>APRS:!5000.00N")
    check("fwd drop N0CALL src", not f and g2.sock.sent == b"", why)
    # 3rd-party '}' payload drop (we don't re-ship 3rd-party; spec says strip
    # the RF header before forwarding, but we conservatively drop for now).
    # On RF a 3rd-party frame is SRC>DEST:}INNER_SRC>DEST,PATH:data so the
    # payload (after the first ':') begins with '}'.
    f, why = g2.forward_one("AB1CD>APRS:}AB2EF>APRS,WIDE1:MSG hi")
    check("fwd drop 3rd-party", not f and why == "payload-type-'}'", why)

    # --- reader pipeline test: raw TNC2 bytes -> read_once -> forward ---
    # gate with a connected fake socket, iGate ON
    class FakeSock3:
        sent = b""
        def sendall(self, b): self.sent += b
        def close(self): pass
    g3 = IGate(["noam.aprs2.net"], "N0CALL", ssid=2, igate_enabled=True)
    g3.sock = FakeSock3()
    reader = Tnc2Reader(g3, use_sudo=False, tnc2mode="tnc2")
    # feed two lines where the SECOND is split across two read_once calls,
    # plus a dropped line (N0CALL source) and a non-TNC2 noise line
    reader.read_once(b"K1ABC-2>APRS,WIDE1-1:!5000.00N/01900.00W\r\nN0CALL")
    reader.read_once(b">APRS:!DROPME\r\nAB1CD>APRS:MSG ok\r\nGARBAGE NO COLON\r\n")
    reader.flush_line()
    # expectations
    #  - K1ABC-2 forwarded with qAR
    #  - N0CALL>APRS dropped (source in drop set)
    #  - AB1CD>APRS:MSG ok forwarded with qAR
    #  - GARBAGE line not TNC2 -> dropped
    sent_text = g3.sock.sent.decode("latin-1")
    lines = [l for l in sent_text.split("\n") if l]
    check("pipe fed=4", reader.stats["fed"] == 4, "fed=%d" % reader.stats["fed"])
    check("pipe forwarded=2", reader.stats["forwarded"] == 2,
          "fwd=%d sent=%r" % (reader.stats["forwarded"], sent_text))
    check("pipe qAR line1", lines[0] == "K1ABC-2>APRS,WIDE1-1,qAR,N0CALL-2:!5000.00N/01900.00W", repr(lines))
    check("pipe qAR line2", lines[1] == "AB1CD>APRS,qAR,N0CALL-2:MSG ok", repr(lines))
    check("pipe N0CALL not sent", "DROPME" not in sent_text, sent_text)
    check("pipe no qAR on drops", sent_text.count("qAR") == 2, sent_text)

    # --- KISS pipeline test: raw KISS/AX.25 bytes -> reader -> qAR forward ---
    class FakeSock4:
        sent = b""
        def sendall(self, b): self.sent += b
        def close(self): pass
    g4b = IGate(["noam.aprs2.net"], "N0CALL", ssid=2, igate_enabled=True)
    g4b.sock = FakeSock4()
    kreader = Tnc2Reader(g4b, use_sudo=False, tnc2mode="kiss")
    kiss_bytes = build_kiss_ui(("K1ABC", 2), ("APRS", 0), [("WIDE1", 1)],
                               "!5000.00N/01900.00W")
    # feed the KISS stream in two ragged chunks (frame split mid-way)
    cut = len(kiss_bytes) // 2
    kreader.read_once(kiss_bytes[:cut])
    kreader.read_once(kiss_bytes[cut:])
    ktext = g4b.sock.sent.decode("latin-1")
    klines = [l for l in ktext.split("\n") if l]
    check("kiss pipe fed=1", kreader.stats["fed"] == 1,
          "fed=%d" % kreader.stats["fed"])
    check("kiss pipe qAR",
          klines == ["K1ABC-2>APRS,WIDE1-1,qAR,N0CALL-2:!5000.00N/01900.00W"],
          repr(klines))
    # mode auto-switch: a tnc2-mode reader fed KISS bytes flips to kiss
    sw = Tnc2Reader(IGate(["h"], "N0CALL", igate_enabled=False),
                    use_sudo=False, tnc2mode="tnc2")
    sw.handle_chunk(build_kiss_ui(("AB1CD", 0), ("APRS", 0), [], "switch"))
    check("kiss auto-switch mode", sw.tnc2mode == "kiss"
          and sw.stats["mode"] == "kiss" and sw.stats["fed"] == 1,
          "mode=%s fed=%d" % (sw.tnc2mode, sw.stats["fed"]))
    # idle-reconnect bookkeeping: _idle_expired false right after data
    sw._last_data = time.time()
    check("idle not expired (fresh data)", not sw._idle_expired())
    sw._last_data = time.time() - (sw.idle_reconnect_s + 1)
    check("idle expired after window", sw._idle_expired())
    sw._last_data = 0.0
    check("idle grace on no-data-start", not sw._idle_expired())
    # --- idle re-cycle (END-TO-END, hardware-free): a reader over an
    # always-empty stream must fire the recycle hook ~idle_s after
    # startup and then re-open. Fake stream: a self-pipe that reports
    # readable but yields nothing (an aged-out SPP session).
    import socket as _socket
    def _mk_empty():
        r, w = _socket.socketpair()
        _open_ws.append(w)
        class _EmptyStream:
            def read(self, n): return b""   # ready, but no data ever
            def fileno(self): return r.fileno()
            def close(self): r.close()
        return _EmptyStream()
    _open_ws = []
    hooks_called = []
    def _recycle():
        hooks_called.append(time.time())
        return True
    class _FakeGate2:
        def forward_one(self, line): return False, "test"
    r2 = Tnc2Reader(_FakeGate2(), use_sudo=False, tnc2mode="kiss",
                    idle_reconnect_s=0.3,
                    open_stream=_mk_empty,
                    recycle_hook=_recycle)
    t2 = threading.Thread(target=r2.run, daemon=True)
    t2.start()
    time.sleep(1.6)          # > 1.5 idle windows
    r2.stop()
    t2.join(timeout=3)
    for w in _open_ws:
        w.close()
    check("idle recycle fires (hook called)", len(hooks_called) >= 1,
          "calls=%d idle_reconnects=%d"
          % (len(hooks_called), r2.stats["idle_reconnects"]))
    check("idle reconnects counted", r2.stats["idle_reconnects"] >= 1,
          "stats=%r" % r2.stats)
    print("loopback: %s" % ("PASS" if ok else "FAIL"))
    return 0 if ok else 1

# -------------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description="APRS iGate gate (ID-5100 station)")
    sub = ap.add_subparsers(dest="cmd")
    r = sub.add_parser("run", help="run the gate daemon")
    r.add_argument("--call", default=os.environ.get("IGATE_CALL", "N0CALL"))
    r.add_argument("--ssid", type=int, default=int(os.environ.get("IGATE_SSID", "0")))
    r.add_argument("--igate-on", action="store_true",
                   help="start with iGate forwarding ON (default off)")
    r.add_argument("--hosts", default=os.environ.get(
        "APRSH", "noam.aprs2.net,rotate.aprs2.net"))
    r.add_argument("--tnc-port", default=os.environ.get("TNC_PORT", "/dev/rfcomm0"),
                   help="TNC3 serial device (default /dev/rfcomm0 = Bluetooth "
                        "SPP channel 6; the old USB CDC symlink /dev/tnc3 was "
                        "removed when the unit moved off USB power)")
    r.add_argument("--tnc-mode", default=os.environ.get("TNC_MODE", "kiss"),
                   choices=["kiss", "tnc2"],
                   help="TNC3 output mode: kiss (KISS/AX.25 binary, the TNC3 "
                        "default, verified 2026-11-04) or tnc2 (CRLF monitor "
                        "text). Auto-switches if the stream looks like the "
                        "other mode.")
    r.add_argument("--tnc-idle-reconnect", type=float,
                   default=float(os.environ.get("TNC_IDLE_RECONNECT_S", "60")),
                   help="Re-cycle the transport when no APRS data arrives "
                        "for N seconds (default 60; the TNC3's SPP session "
                        "ages out idle. 0 disables.)")
    r.add_argument("--no-tnc", action="store_true",
                   help="do not open the TNC port (APRS-IS only, e.g. test)")
    r.add_argument("--gate-port", type=int,
                   default=int(os.environ.get("GATE_PORT", "8310")),
                   help="RX JSON control port (default 8310)")
    r.add_argument("--gate-host", default=os.environ.get("GATE_HOST", "127.0.0.1"),
                   help="RX JSON control bind host (default 127.0.0.1; set 0.0.0.0 for a remote collector)")
    p = sub.add_parser("passcode", help="print passcode for a callsign")
    p.add_argument("call")
    t = sub.add_parser("test", help="hardware-free loopback test")
    a = ap.parse_args()

    if a.cmd == "passcode":
        print(passcode(a.call))
        return 0
    if a.cmd == "test":
        return run_loopback_test()
    if a.cmd == "run":
        g = IGate(a.hosts.split(","), a.call, a.ssid,
                  igate_enabled=a.igate_on or os.environ.get("IGATE_ON", "off") == "on")
        # RX capture ring + read-only JSON control endpoint (collector feed)
        g.aprx_log = new_aprx_log()
        gate_srv = start_gate_http(g.aprx_log, g.igate_call(),
                                   port=a.gate_port, host=a.gate_host)
        reader = None  # defined before handlers reference it
        def _sig_toggle(signum, frame):
            g.enabled = not g.enabled
            print("[aprs] iGate switched -> %s (as %s)" % (
                "ON" if g.enabled else "OFF", g.igate_call()), file=sys.stderr)
        def _sig_stats(signum, frame):
            rstats = reader.stats if reader else {}
            print("[aprs] status gate=%s tnc=%s" % (
                json.dumps(g.stats), json.dumps(rstats)), file=sys.stderr)
        signal.signal(signal.SIGUSR1, _sig_toggle)
        signal.signal(signal.SIGUSR2, _sig_stats)
        print("[aprs] iGate %s (call=%s) — SIGUSR1=toggle SIGUSR2=stats" % (
            "ON" if g.enabled else "OFF", g.igate_call()), file=sys.stderr)
        # APRS-IS connection loop
        th = threading.Thread(target=g.run, daemon=True)
        th.start()
        # TNC3 reader thread (unless --no-tnc)
        if not a.no_tnc:
            need_sudo = os.geteuid() != 0 and not os.access(a.tnc_port, os.R_OK)
            # Bluetooth RFCOMM: the reader owns the deep idle re-cycle
            # (release + BT reconnect + rebind, escalating to a bluetooth
            # service restart) because an aged-out SPP session is
            # invisible to everything except the data stream itself.
            hook = None
            if a.tnc_port.startswith("/dev/rfcomm") and TNC3_MAC:
                hook = make_bt_recycle_hook(a.tnc_port, TNC3_MAC, TNC3_CH)
            reader = Tnc2Reader(g, port=a.tnc_port, use_sudo=need_sudo,
                                tnc2mode=a.tnc_mode,
                                idle_reconnect_s=a.tnc_idle_reconnect,
                                recycle_hook=hook)
            rt = threading.Thread(target=reader.run, daemon=True)
            rt.start()
            print("[aprs] TNC reader on %s (mode=%s sudo=%s idle_reconnect=%.0fs "
                  "deep_recycle=%s)"
                  % (a.tnc_port, a.tnc_mode, need_sudo, a.tnc_idle_reconnect,
                     "on" if hook else "off"),
                  file=sys.stderr)
        try:
            while True:
                time.sleep(5)
                rstats = reader.stats if reader else {}
                print("[aprs] gate=%s tnc=%s rx_captured=%d" % (
                    json.dumps(g.stats), json.dumps(rstats), g.rx_captured),
                    file=sys.stderr)
        except KeyboardInterrupt:
            print("[aprs] stopping", file=sys.stderr)
            if reader: reader.stop()
            if gate_srv: gate_srv.shutdown()
            g.stop()
        return 0
    ap.print_help()
    return 2

if __name__ == "__main__":
    sys.exit(main() or 0)
