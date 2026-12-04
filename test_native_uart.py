#!/usr/bin/env python3
"""test_native_uart.py — native /dev/ttyAMA0 parallel path in radio_bridge.py.

The base unit can be wired to a Raspberry Pi's built-in UART (/dev/ttyAMA0)
instead of a CP210x. That is an OPT-IN, hardware-dependent parallel path:
  RADIO_BRIDGE_BASE_DEVICE=/dev/ttyAMA0   (pin the base role)
  RADIO_BRIDGE_HEAD_DEVICE=...            (pin the head role, e.g. a local pty)
Unset = today's CP210x auto-detect behavior, byte-for-byte.

The production topology is: base pinned to /dev/ttyAMA0 + head on the LAN link
(RADIO_BRIDGE_HEAD_REMOTE=tcp://<head-link box>:8901). This test proves that combination
skips sniffing entirely (a built-in UART must never be auto-classified), wires
the right roles, and passes frames both directions — using pty pairs as
stand-ins for the real UART / CP210x (no hardware needed).

Checks:
  unit   resolve_port_pins: unset is a no-op; env fills only unset roles;
         CLI wins over env; whitespace/empty ignored.
  unit   usb_leaf_id(pty) is None -> a pinned port opens by fixed path, no
         leaf-following (and no role file is written for non-USB ports).
  integ  base pinned + remote head: bridge starts WITHOUT sniffing (no "auto:"
         in the log), PORT_BASE == the pinned pty, PORT_HEAD == tcp://..., and a
         base frame reaches the fake head over the LAN link.
"""
import json, os, shutil, subprocess, sys, tempfile, time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import radio_bridge as rb  # noqa: E402
from test_helpers import raw_pty_pair  # noqa: E402

WEB_PORT = 8897
LINK_PORT = 18907
TOKEN = "native-uart-test-token"
fails = []


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        fails.append(name)


# ---------------------------------------------------------------------------
# unit: resolve_port_pins
# ---------------------------------------------------------------------------
def _args(base=None, head=None):
    class A:
        pass
    a = A()
    a.port_base, a.port_head = base, head
    return a


def test_resolve_pins():
    for k in ("RADIO_BRIDGE_BASE_DEVICE", "RADIO_BRIDGE_HEAD_DEVICE"):
        os.environ.pop(k, None)

    # unset -> no-op, nothing pinned
    a = _args()
    bfe, hfe = rb.resolve_port_pins(a)
    check("unit: unset env is a no-op (byte-for-byte)",
          a.port_base is None and a.port_head is None and not bfe and not hfe)

    # env fills only the role the CLI left unset
    os.environ["RADIO_BRIDGE_BASE_DEVICE"] = "/dev/ttyAMA0"
    a = _args()
    bfe, hfe = rb.resolve_port_pins(a)
    check("unit: env pins base when CLI unset",
          a.port_base == "/dev/ttyAMA0" and bfe and a.port_head is None and not hfe)

    # CLI wins over env (explicit --port-base must not be overridden)
    a = _args(base="/dev/ttyUSB3")
    bfe, hfe = rb.resolve_port_pins(a)
    check("unit: CLI --port-base wins over env pin",
          a.port_base == "/dev/ttyUSB3" and not bfe)

    # whitespace/empty ignored
    os.environ["RADIO_BRIDGE_BASE_DEVICE"] = "   "
    os.environ["RADIO_BRIDGE_HEAD_DEVICE"] = ""
    a = _args()
    bfe, hfe = rb.resolve_port_pins(a)
    check("unit: blank env values ignored",
          a.port_base is None and a.port_head is None and not bfe and not hfe)

    # both pins at once (full local native topology)
    os.environ["RADIO_BRIDGE_BASE_DEVICE"] = "/dev/ttyAMA0"
    os.environ["RADIO_BRIDGE_HEAD_DEVICE"] = "/dev/ttyAMA1"
    a = _args()
    bfe, hfe = rb.resolve_port_pins(a)
    check("unit: both roles can be pinned",
          a.port_base == "/dev/ttyAMA0" and a.port_head == "/dev/ttyAMA1"
          and bfe and hfe)

    for k in ("RADIO_BRIDGE_BASE_DEVICE", "RADIO_BRIDGE_HEAD_DEVICE"):
        os.environ.pop(k, None)


def test_leaf_none_for_non_usb():
    # A pinned native UART / pty has no USB leaf -> opened by fixed path, no
    # leaf-following, and save_role_map must not persist it (no real file).
    m, path = raw_pty_pair(mode="tty")
    os.close(m)
    check("unit: usb_leaf_id(pty/ttyAMA0 stand-in) is None",
          rb.usb_leaf_id(path) is None)
    tmp_role = tempfile.mktemp(prefix="role_test_")
    real_role = rb.ROLE_FILE
    rb.ROLE_FILE = tmp_role
    try:
        rb.save_role_map({"base": rb.usb_leaf_id(path), "head": None})
        check("unit: no role file written for non-USB ports",
              not os.path.exists(tmp_role))
    finally:
        rb.ROLE_FILE = real_role
        if os.path.exists(tmp_role):
            os.remove(tmp_role)


# ---------------------------------------------------------------------------
# integration: base pinned (native UART stand-in) + remote head over the LAN
# ---------------------------------------------------------------------------
def test_integration_native_base_remote_head():
    tmp = tempfile.mkdtemp(prefix="native_uart_")

    # base "UART" = a pty pair; the bridge opens the slave, we drive the master
    base_master, base_path = raw_pty_pair(mode="tty")

    # fake head_link_server over its own pty (stands in for the head-link box CP210x)
    head_master, head_slave = raw_pty_pair(mode="tty")
    srv_env = dict(os.environ)
    srv_env.update(HEAD_LINK_SERIAL=head_slave, HEAD_LINK_PORT=str(LINK_PORT),
                   HEAD_LINK_TOKEN=TOKEN, HEAD_LINK_BAUD="38400")
    srv = subprocess.Popen(
        [sys.executable, os.path.join(HERE, "head_link_server.py"), "run"],
        env=srv_env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    time.sleep(0.7)

    # ---- launch the real bridge: base pinned, head on the LAN link ---------
    bridge_env = dict(os.environ)
    for k in ("RADIO_BRIDGE_BASE_DEVICE", "RADIO_BRIDGE_HEAD_DEVICE",
              "RADIO_BRIDGE_HEAD_REMOTE"):
        bridge_env.pop(k, None)
    bridge_env["RADIO_BRIDGE_BASE_DEVICE"] = base_path      # the native pin
    bridge_env["RADIO_BRIDGE_HEAD_REMOTE"] = "tcp://127.0.0.1:%d" % LINK_PORT
    bridge_env["HEAD_LINK_TOKEN"] = TOKEN
    bridge_env["RADIO_BRIDGE_LISTEN_PORT"] = str(WEB_PORT)  # subprocess binds this

    logf = open(os.path.join(tmp, "bridge.log"), "wb")
    proc = subprocess.Popen(
        [sys.executable, os.path.join(HERE, "radio_bridge.py"), "run", "--auto"],
        env=bridge_env, stdout=logf, stderr=subprocess.STDOUT)

    def get_state():
        # urllib handles HTTP framing (headers + body across however many
        # packets TCP delivers). A raw single recv() here used to return only
        # the header packet on a loaded runner, json.loads blew up, and the
        # test reported "bridge came up: FAIL" while the bridge was fine.
        try:
            with urllib.request.urlopen(
                    "http://127.0.0.1:%d/json/state" % WEB_PORT, timeout=2) as r:
                return json.load(r)
        except Exception:
            return None

    state = None
    deadline = time.time() + 30          # slow CI runners: give it real time
    while time.time() < deadline and not state:
        if proc.poll() is not None:
            break
        state = get_state()
        if not state:
            time.sleep(0.3)

    log = open(os.path.join(tmp, "bridge.log")).read()
    try:
        check("integ: bridge came up", bool(state))
        if state:
            # The head link connects asynchronously (NetPort.ensure on first
            # pump); wait for it to latch before asserting port states so a
            # slow runner doesn't flake the "head link up" check.
            d2 = time.time() + 10
            while time.time() < d2 and not state.get("ports", {}).get("head_up"):
                st2 = get_state()
                if st2:
                    state = st2
                else:
                    break
                time.sleep(0.3)
            check("integ: PORT_BASE == pinned native path (no sniff)",
                  state.get("port_base") == base_path)
            check("integ: PORT_HEAD == LAN link",
                  str(state.get("port_head", "")).startswith(
                      "tcp://127.0.0.1:%d" % LINK_PORT))
            check("integ: base port up (native UART opened by fixed path)",
                  state.get("ports", {}).get("base_up") is True)
            check("integ: head link up",
                  state.get("ports", {}).get("head_up") is True)

        # The native pin must have BYPASSED auto-detect: the log announces the
        # pin and never runs a sniff ("auto:" prefix only appears from sniff).
        check("integ: pin announced in log",
              "native/pinned port(s) active" in log)
        check("integ: no auto-detect ran (no 'auto:' classification line)",
              "\nauto:" not in ("\n" + log) and "auto:" not in log.split("native/pinned")[0])

        # base -> head: a frame we write to the base UART reaches the fake head
        os.write(base_master, b"\xfe\x04\x40\x12\xfd")
        got = b""
        d = time.time() + 6
        while time.time() < d and b"\xfe\x04\x40\x12\xfd" not in got:
            try:
                chunk = os.read(head_master, 4096)
                if chunk:
                    got += chunk
            except OSError:
                time.sleep(0.05)
        check("integ: base frame -> head over LAN link",
              b"\xfe\x04\x40\x12\xfd" in got)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
        srv.terminate()
        try:
            srv.wait(timeout=5)
        except Exception:
            srv.kill()
        logf.close()
        os.close(base_master)
        os.close(head_master)
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    test_resolve_pins()
    test_leaf_none_for_non_usb()
    test_integration_native_base_remote_head()
    print("\n%d checks failed" % len(fails))
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
