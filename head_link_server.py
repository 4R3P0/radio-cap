#!/usr/bin/env python3
"""head_link_server.py — LAN serial forwarder for the wireless radio head.

Topology: the ID-5100 head's CP210x sits on a second Raspberry Pi (the head-link box).
This daemon is the SOLE owner of that adapter and exposes it as a raw TCP
stream to the radio bridge on the edge box, which connects with its NetPort
(``--port-head tcp://<host>:<port>`` or RADIO_BRIDGE_HEAD_REMOTE).

Stdlib only — no pyserial. The tty is opened with termios (raw mode + baud),
which is exactly what the CP210x needs and keeps the head-link box dependency-free.

Wire format (the ONLY protocol on this link):
    client -> server:  b"HEADLINK v1 <token>\n"     auth, must be first bytes
    server -> client:  b"OK\n"                      handshake done, raw bytes flow
                       b"ERR <reason>\n"            rejected; connection closed
    then: raw bidirectional byte pump. No framing, no length prefixes — the
    bridge reassembles FE..FD frames from the stream exactly as it does for a
    local tty, so nothing about the radio protocol changes.

Single client at a time (the bridge). A second concurrent connection is
rejected with BUSY. If the client drops, the serial side stays open and the
next connection re-attaches; bytes that arrive while NO client is attached
are dropped (head polls at 10 Hz — nothing of consequence is lost).

Config: env vars or ~/.head-link.env (KEY=value, same format as the bridge's
~/.radio-bridge.env):
    HEAD_LINK_SERIAL   tty to own            (default: first /dev/ttyUSB*)
    HEAD_LINK_BAUD     baud rate             (default 38400)
    HEAD_LINK_PORT     TCP listen port       (default 8901)
    HEAD_LINK_TOKEN    shared auth token     (auto-generated on first run,
                                             written back to the env file —
                                             copy it to the edge box's ~/.radio-bridge.env
                                             as HEAD_LINK_TOKEN)

Subcommands:
    run        start the server (default)
    selftest   open the serial port, report what it sees, close it
    token      print a fresh token (secrets.token_hex(16))
"""
import glob
import json
import os
import secrets
import select
import socket
import sys
import termios
import threading
import time
import tty

BAUD_DEFAULT = 38400
PORT_DEFAULT = 8901
ENV_FILE = os.path.expanduser("~/.head-link.env")
STATE_FILE = os.path.expanduser("~/.head-link.state.json")
MAGIC = b"HEADLINK v1 "
HANDSHAKE_TIMEOUT = 5.0
BUCKET_S = 30.0


def _load_env_file(path):
    """Tiny KEY=value reader (same convention as radio_bridge.py)."""
    try:
        for line in open(path):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())
    except Exception:
        pass


def _log(msg):
    print("%s %s" % (time.strftime("%Y-%m-%dT%H:%M:%S"), msg), flush=True)


# ---------------------------------------------------------------- serial side
class SerialSide:
    """Owns the head adapter's tty. Reopens on error and detects re-plug by
    inode (same fault class as the CP210x wedges that motivated the the edge box
    watchdog — a fresh fd on a gone node reads empty forever)."""

    def __init__(self, path, baud):
        self.path = path
        self.baud = baud
        self.fd = None
        self._lock = threading.Lock()
        self._last_ino_check = 0.0
        self._last_err_log = 0.0
        self.err = ""

    def _open(self):
        fd = os.open(self.path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        tty.setraw(fd)                      # cfmakeraw-equivalent, VMIN=1/VTIME=0
        # Baud is deliberately NOT set here. On this hardware the Python
        # termios constants are broken (CBAUD=0x100f, not 0xf), so tcsetattr
        # silently no-ops the baud: the CP210x stays at its 9600 default and
        # every frame is garbage (blank display, LEDs still blinking). The
        # systemd unit sets it with `stty -F $HEAD_LINK_SERIAL 38400` in
        # ExecStartPre before this code runs.
        return fd

    def ensure(self):
        """Open/reopen as needed. Returns the fd, or None (self.err set)."""
        with self._lock:
            if self.fd is not None:
                now = time.monotonic()
                if now - self._last_ino_check >= 1.0:
                    self._last_ino_check = now
                    try:
                        node_ino = os.stat(self.path).st_ino
                        fd_ino = os.fstat(self.fd).st_ino
                    except OSError:
                        node_ino = fd_ino = None
                    if node_ino is None or node_ino != fd_ino:
                        _log("serial %s: device re-plugged/gone; reopening" % self.path)
                        self._close_locked()
                    else:
                        self.err = ""
                        return self.fd
                else:
                    self.err = ""
                    return self.fd
            try:
                # open INSIDE the lock: two pump threads can race in here on
                # attach and a double-open would leave one fd leaked.
                self.fd = self._open()
                self.err = ""
                _log("serial %s opened (baud %d)" % (self.path, self.baud))
                return self.fd
            except Exception as e:
                self.fd = None
                self.err = "open %s: %s" % (self.path, e)
                now = time.monotonic()
                if now - self._last_err_log >= 5.0:   # don't spam while unplugged
                    self._last_err_log = now
                    _log("serial %s not open: %s" % (self.path, e))
                return None

    def _close_locked(self):
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None

    def close(self):
        with self._lock:
            self._close_locked()

    def read(self, n=65536):
        """Non-blocking read. Returns bytes (possibly empty), never raises."""
        fd = self.ensure()
        if fd is None:
            return b""
        try:
            d = os.read(fd, n)
            return d if d else b""
        except BlockingIOError:
            return b""
        except OSError as e:
            _log("serial read error: %s; reopening" % e)
            with self._lock:
                self._close_locked()
            return b""

    def write(self, data):
        fd = self.ensure()
        if fd is None:
            return False
        try:
            view = memoryview(data)
            while view:
                n = os.write(fd, view)
                view = view[n:]
            return True
        except OSError as e:
            _log("serial write error: %s; reopening" % e)
            with self._lock:
                self._close_locked()
            return False


# ---------------------------------------------------------------- client pump
class Client:
    """One attached bridge connection: two raw pump threads, serial<->socket."""

    def __init__(self, sock, addr, ser):
        self.sock = sock
        self.addr = addr
        self.ser = ser
        self.stop_evt = threading.Event()
        self.done = threading.Event()   # set by the first pump thread to exit
        self.b_s2t = 0      # serial -> client (head TX to the bridge)
        self.b_t2s = 0      # client -> serial (bridge writes to head RX)
        self._threads = []

    def _pump_exit(self):
        """Either pump dying means the link is dead — signal the server."""
        if not self.done.is_set():
            self.stop_evt.set()
            self.done.set()

    def start(self):
        for target, name in ((self._pump_s2t, "s2t"), (self._pump_t2s, "t2s")):
            t = threading.Thread(target=target, name="client-" + name, daemon=True)
            t.start()
            self._threads.append(t)

    def stop(self):
        self.stop_evt.set()
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass
        for t in self._threads:
            t.join(timeout=2)

    def _pump_s2t(self):
        while not self.stop_evt.is_set():
            fd = self.ser.ensure()
            if fd is None:
                time.sleep(1.0)
                continue
            try:
                r, _, _ = select.select([fd], [], [], 0.2)
            except OSError:
                break
            if not r:
                continue
            d = self.ser.read()
            if not d:
                continue
            try:
                self.sock.sendall(d)
                self.b_s2t += len(d)
            except OSError:
                break
        self._pump_exit()

    def _pump_t2s(self):
        while not self.stop_evt.is_set():
            try:
                d = self.sock.recv(65536)
            except OSError:
                break
            if not d:
                break
            if not self.ser.write(d):
                time.sleep(0.2)      # serial mid-reopen; retry the bytes? no —
                continue             # dropped (documented); keep draining socket
            self.b_t2s += len(d)
        self._pump_exit()


# ---------------------------------------------------------------- server
class HeadLinkServer:
    def __init__(self, ser, port, token):
        self.ser = ser
        self.port = port
        self.token = token.encode()
        self.client = None
        self._client_lock = threading.Lock()
        self.started = time.time()

    def serve(self):
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("0.0.0.0", self.port))
        srv.listen(4)
        _log("head link server up: %s -> tcp :%d (token %s…)"
             % (self.ser.path, self.port, self.token[:6].decode()))
        # State file is written by a dedicated thread on a fixed cadence — NOT
        # from the accept loop. With a single persistent bridge connection
        # accept() never fires again, so piggybacking the state tick on it left
        # the file frozen at its first (pre-connection) snapshot: client=null,
        # bytes=0, forever — a dashboard that lied while the link was fine.
        threading.Thread(target=self._state_writer, daemon=True).start()
        try:
            while True:
                conn, addr = srv.accept()
                # Detect a hard-dead peer (the edge box SIGKILL / power loss leaves no
                # FIN): probe after 10 s idle, every 5 s, 6 times dead. Without
                # this the recv() in the t2s pump would block ~2 h on the
                # kernel default and self.client would stay set (BUSY) the whole
                # time. A clean bridge close still returns b"" immediately.
                conn.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
                if hasattr(socket, "TCP_KEEPIDLE"):
                    conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, 10)
                if hasattr(socket, "TCP_KEEPINTVL"):
                    conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 5)
                if hasattr(socket, "TCP_KEEPCNT"):
                    conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, 6)
                threading.Thread(target=self._handle, args=(conn, addr),
                                 daemon=True).start()
        except KeyboardInterrupt:
            pass
        finally:
            srv.close()
            with self._client_lock:
                if self.client:
                    self.client.stop()

    def _state_writer(self):
        """Refresh the state file on a fixed cadence, independent of accepts."""
        while True:
            time.sleep(BUCKET_S)
            self._state_line()

    def _handshake(self, conn):
        """Read the first line; verify the token. Returns (ok, reason)."""
        conn.settimeout(HANDSHAKE_TIMEOUT)
        buf = b""
        while not buf.endswith(b"\n"):
            try:
                c = conn.recv(1)
            except OSError:
                return False, "handshake timeout"
            if not c:
                return False, "client gone before handshake"
            buf += c
            if len(buf) > 512:
                return False, "handshake too long"
        line = buf.strip()
        if not line.startswith(MAGIC):
            return False, "bad magic"
        tok = line[len(MAGIC):]
        if not self.token or not hmac_compare(tok, self.token):
            return False, "bad token"
        conn.settimeout(None)
        return True, ""

    def _handle(self, conn, addr):
        try:
            ok, why = self._handshake(conn)
            if not ok:
                conn.sendall(b"ERR %s\n" % why.encode())
                _log("rejected %s: %s" % (addr[0], why))
                return
            with self._client_lock:
                cur = self.client
                if cur is not None and not cur.done.is_set():
                    # a LIVE client owns the head link — never two readers.
                    conn.sendall(b"ERR busy\n")
                    _log("rejected %s: client already attached" % addr[0])
                    return
                # No client, or the previous one already died (done set) and its
                # _handle is winding down in finally — take over now instead of
                # making the new bridge retry for a second. The old finally's
                # identity guard (self.client.sock is conn) won't clear us.
                self.client = Client(conn, addr, self.ser)
            conn.sendall(b"OK\n")
            _log("client attached from %s" % addr[0])
            self.client.start()
            # Block until a pump thread reports death. Each pump calls
            # _pump_exit() (sets done) the moment it sees the client go —
            # recv()==b"" on a clean close, or an OSError once TCP keepalive
            # (set in serve()) proves a hard-dead peer — so this returns within
            # ~60 s of any real disconnect and never wedges re-attach. The
            # finally below clears self.client unconditionally either way.
            # (Do NOT poll with a shutdown() here: that kills a healthy link.)
            self.client.done.wait()
        finally:
            c = self.client
            with self._client_lock:
                if self.client and self.client.sock is conn:
                    self.client = None
            try:
                conn.close()
            except OSError:
                pass
            _log("client detached (%s: s2t=%d t2s=%d)"
                 % (addr[0], c.b_s2t if c else 0, c.b_t2s if c else 0))

    def _state_line(self):
        c = self.client
        st = {
            "up": time.time() - self.started,
            "serial": self.ser.path,
            "serial_err": self.ser.err,
            "client": (c.addr[0] if c else None),
            "bytes_s2t": c.b_s2t if c else 0,
            "bytes_t2s": c.b_t2s if c else 0,
        }
        try:
            tmp = STATE_FILE + ".tmp"
            open(tmp, "w").write(json.dumps(st) + "\n")
            os.replace(tmp, STATE_FILE)
        except Exception:
            pass
        _log("state: client=%s s2t=%d t2s=%d serial_err=%r"
             % (st["client"], st["bytes_s2t"], st["bytes_t2s"], st["serial_err"]))


def hmac_compare(a, b):
    import hmac as _hmac
    return _hmac.compare_digest(bytes(a), bytes(b))


# ---------------------------------------------------------------- commands
def resolve_serial():
    p = os.environ.get("HEAD_LINK_SERIAL", "").strip()
    if p:
        return p
    cands = sorted(glob.glob("/dev/ttyUSB*"))
    return cands[0] if cands else None


def cmd_run(_args):
    _load_env_file(ENV_FILE)
    port = int(os.environ.get("HEAD_LINK_PORT", PORT_DEFAULT))
    baud = int(os.environ.get("HEAD_LINK_BAUD", BAUD_DEFAULT))
    token = os.environ.get("HEAD_LINK_TOKEN", "").strip()
    if not token:
        token = secrets.token_hex(16)
        try:
            with open(ENV_FILE, "a") as f:
                f.write("\n# auto-generated first run — copy to the edge box ~/.radio-bridge.env\n"
                        "HEAD_LINK_TOKEN=%s\n" % token)
            os.chmod(ENV_FILE, 0o600)
        except Exception:
            pass
        _log("generated HEAD_LINK_TOKEN=%s (saved to %s — add it to the edge box's "
             "~/.radio-bridge.env)" % (token, ENV_FILE))
    path = resolve_serial()
    if not path:
        _log("no /dev/ttyUSB* yet; waiting for the head adapter…")
        while not path:
            time.sleep(2.0)
            path = resolve_serial()
    ser = SerialSide(path, baud)
    HeadLinkServer(ser, port, token).serve()


def cmd_selftest(_args):
    _load_env_file(ENV_FILE)
    baud = int(os.environ.get("HEAD_LINK_BAUD", BAUD_DEFAULT))
    path = resolve_serial()
    if not path:
        print("no /dev/ttyUSB* found")
        return 1
    ser = SerialSide(path, baud)
    fd = ser.ensure()
    if fd is None:
        print("open failed:", ser.err)
        return 1
    time.sleep(2.0)
    n = 0
    buf = bytearray()
    t0 = time.time()
    while time.time() - t0 < 3.0:
        d = ser.read()
        if d:
            n += len(d)
            buf += d
    ser.close()
    print("serial %s opened OK (baud %d); %d bytes in 3 s" % (path, baud, n))
    if buf:
        print("sample:", bytes(buf[:64]).hex())
    return 0


def cmd_token(_args):
    print(secrets.token_hex(16))
    return 0


def main():
    ap = sys.argv[1:] if len(sys.argv) > 1 else ["run"]
    cmd, rest = ap[0], ap[1:]
    for c, fn in (("run", cmd_run), ("selftest", cmd_selftest), ("token", cmd_token)):
        if cmd == c:
            sys.exit(fn(rest))
    print(__doc__)
    sys.exit(2)


if __name__ == "__main__":
    main()
