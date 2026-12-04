#!/usr/bin/env python3
"""Shared helpers for the hardware-free bridge test scripts.

The integration tests (test_bridge_loopback, test_head_power_http,
test_scheduler_api, test_native_uart) all boot radio_bridge in-process over
pty pairs and mint HS256 JWTs for the auth-gate checks. The pty setup and the
JWT minter were copy-pasted across those files; this module is the single
source so a change to one can't drift from the others.

Import it from a test with:
    sys.path.insert(0, HERE)          # HERE = repo root (already done by tests)
    from test_helpers import raw_pty_pair, mint
"""
import base64
import hashlib
import hmac
import json
import os
import pty
import shutil
import tempfile
import termios
import threading
import time
import tty
import urllib.error
import urllib.request


def raw_pty_pair(mode="termios"):
    """Open a pty pair and put the slave in raw mode.

    Returns (master_fd, slave_path). The caller keeps the master fd to drive
    the "other end" of the link; the slave path is what gets handed to
    radio_bridge as a port.

    mode="termios" configures raw 8N1 explicitly via tcgetattr/tcsetattr —
    the CP210x serial path, where the bridge's own termios handling matters.
    mode="tty" uses tty.setraw on both ends — simpler, for tests that only
    care about byte transport (test_native_uart).
    """
    m, s = pty.openpty()
    if mode == "tty":
        tty.setraw(m)
        tty.setraw(s)
    else:
        iflag, oflag, cflag, lflag, ispeed, ospeed, cc = termios.tcgetattr(s)
        iflag &= ~(termios.IGNBRK | termios.BRKINT | termios.PARMRK | termios.ISTRIP
                   | termios.INLCR | termios.IGNCR | termios.ICRNL | termios.IXON)
        oflag &= ~termios.OPOST
        cflag = (cflag & ~(termios.CSIZE | termios.CSTOPB | termios.PARENB)) | termios.CS8
        lflag &= ~(termios.ICANON | termios.ECHO | termios.ECHOE | termios.ECHOK
                   | termios.ECHONL | termios.IEXTEN)
        cc[termios.VMIN] = 0
        cc[termios.VTIME] = 0
        termios.tcsetattr(s, termios.TCSANOW, [iflag, oflag, cflag, lflag, ispeed, ospeed, cc])
    with os.fdopen(s) as f:
        path = os.ttyname(s)
    return m, path


def mint(secret, role, email, ttl=300):
    """Mint a valid HS256 JWT for the bridge auth gate.

    Payload carries only what the bridge verifies (role + email + iat/exp).
    Tests that need extra claims (e.g. sub/iss) build their own token — see
    test_bridge_loopback's nested minter.
    """
    b64u = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode()
    hdr = {"alg": "HS256", "typ": "JWT"}
    now = int(time.time())
    payload = {"role": role, "email": email, "iat": now, "exp": now + ttl}
    h = b64u(json.dumps(hdr).encode())
    p = b64u(json.dumps(payload).encode())
    sig = b64u(hmac.new(secret.encode(), (h + "." + p).encode(), hashlib.sha256).digest())
    return h + "." + p + "." + sig


def http_get(base, u, timeout=5):
    """GET base+u -> (status, parsed_json_body).

    Shared by the in-process HTTP tests (test_head_power_http,
    test_scheduler_api) that used to each carry their own copy. Callers that
    only want the body discard the status: `_, body = http_get(base, "/json/state")`.
    """
    with urllib.request.urlopen(base + u, timeout=timeout) as r:
        return r.status, json.load(r)


def http_post(base, u, o, token=None, timeout=10):
    """POST base+u with JSON body o -> (status, parsed_json_body).

    token, when given, is sent as a Bearer Authorization header. HTTPError is
    captured and its code + body returned (not raised), so tests can assert on
    4xx/5xx responses directly.
    """
    req = urllib.request.Request(base + u, data=json.dumps(o).encode())
    if token:
        req.add_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.load(e)
        except Exception:
            return e.code, None


def boot_bridge(rb, listen_port, cap_prefix, pre_boot=None):
    """Boot a fake in-process radio_bridge over two pty pairs (head + base).

    Shared by the HTTP integration tests (test_head_power_http,
    test_scheduler_api), which used to each carry this ~16-line bootstrap.
    Sets rb.LISTEN_PORT / rb.CAP_BASE, copies macros.json + button_map.json in
    if missing, spawns rb.run() on a daemon thread, and waits for startup.

    pre_boot, when given, is called after env setup (LISTEN_PORT/CAP_BASE/
    file copy) but before the bridge thread starts — that's where each test
    injects its fake driver (FakeGpio into POWER, or a fake rigctl).

    Returns "http://127.0.0.1:<listen_port>" on success, or None if the bridge
    raised during startup (the test then reports and returns non-zero).
    """
    ma, pathA = raw_pty_pair()   # head side
    mb, pathB = raw_pty_pair()   # base side
    os.close(ma); os.close(mb)   # bridge owns the slaves; masters unused

    class A:
        pass
    args = A()
    args.port_base, args.port_head = pathB, pathA
    args.auto = False
    args.capture = False

    rb.LISTEN_PORT = listen_port
    rb.CAP_BASE = tempfile.mkdtemp(prefix=cap_prefix)
    here = os.path.dirname(os.path.abspath(rb.__file__))
    for f in ("macros.json", "button_map.json"):
        if not os.path.exists(os.path.join(here, f)):
            src = os.path.join(os.environ.get("RADIOCAP", "/opt/radio-cap"), f)
            if os.path.exists(src):
                shutil.copy(src, os.path.join(here, f))

    if pre_boot is not None:
        pre_boot()

    errors = []
    def bridge_main():
        try:
            rb.run(args)
        except Exception as e:
            errors.append(repr(e))
    threading.Thread(target=bridge_main, daemon=True).start()
    time.sleep(2.0)
    if errors:
        print("bridge failed to start:", errors[0])
        return None
    return "http://127.0.0.1:%d" % listen_port
