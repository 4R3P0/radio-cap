#!/usr/bin/env python3
"""Smoke test: head_link_server over a PTY pair + radio_bridge NetPort.

No hardware needed. The pty stands in for the head CP210x (both sides raw —
a cooked master mangles 0xFE, which is a line-discipline artifact, not a
server bug). Verifies: handshake, auth rejection, busy rejection, raw byte
pump both directions, NetPort read_avail/read/write surface, reconnect, and
dead-socket detection."""
import os, pty, socket, subprocess, sys, time, tty

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

# --- fake serial via pty pair (BOTH sides raw) -----------------------------
master, slave = pty.openpty()
tty.setraw(master)      # a cooked master would mangle 0xFE bytes
tty.setraw(slave)
slave_path = os.ttyname(slave)

TOKEN = "smoketest-token-1234"
env = dict(os.environ, HEAD_LINK_SERIAL=slave_path, HEAD_LINK_PORT="18901",
           HEAD_LINK_TOKEN=TOKEN, HEAD_LINK_BAUD="38400")

srv = subprocess.Popen(
    [sys.executable, os.path.join(HERE, "head_link_server.py"), "run"],
    env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
time.sleep(0.7)

fails = []
def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        fails.append(name)

def np_read_until(np_, timeout=3.0):
    """Read from a NetPort until some bytes arrive or the deadline passes.

    Sections 4 and 7 both pump the head->bridge direction and used to carry
    this identical poll loop; it lives here once."""
    deadline = time.time() + timeout
    got = b""
    while time.time() < deadline and not got:
        n = np_.read_avail()
        if n:
            got = np_.read(n)
        else:
            time.sleep(0.02)
    return got

# --- 1. bad token rejected -------------------------------------------------
s = socket.create_connection(("127.0.0.1", 18901), timeout=3)
s.sendall(b"HEADLINK v1 wrong\n")
r = s.recv(64)
check("bad token -> ERR", r.startswith(b"ERR"))
s.close()

# --- 2. good handshake -----------------------------------------------------
import types
sys.modules.setdefault("serial", types.ModuleType("serial"))  # pyserial not needed for NetPort
import radio_bridge as rb
os.environ["HEAD_LINK_TOKEN"] = TOKEN  # NetPort reads the env (same as on the edge box)
np_ = rb.NetPort("head", "tcp://127.0.0.1:18901", rb.Stats())
h = np_.ensure()
check("handshake OK (handle up)", h is not None)
time.sleep(0.3)

# --- 3. busy rejection (second concurrent client) ---------------------------
s2 = socket.create_connection(("127.0.0.1", 18901), timeout=3)
s2.sendall(b"HEADLINK v1 " + TOKEN.encode() + b"\n")
r = s2.recv(64)
check("second client -> ERR busy", r.startswith(b"ERR") and b"busy" in r)
s2.close()

# --- 4. serial -> client (fake head TX to bridge) --------------------------
os.write(master, b"\xfe\x00\x00\xfd")          # a poll frame "from the head"
check("serial->client pump (poll frame intact)",
      np_read_until(np_) == b"\xfe\x00\x00\xfd")

# --- 5. client -> serial (bridge write to head RX) -------------------------
ok = np_.write(b"\xfe\x10\x03\x01\x00\xfd")    # a press "from the bridge"
check("client->serial write returns True", ok)
import select as sel
deadline = time.time() + 3
d = b""
while time.time() < deadline and not d:
    r, _, _ = sel.select([master], [], [], 0.2)
    if r:
        d = os.read(master, 512)
check("client->serial pump (press frame intact)", b"\xfe\x10\x03\x01\x00\xfd" in d)

# --- 6. stats surface -------------------------------------------------------
st = np_.stats
check("tx counted", st.tx_bytes["head"] >= 6)
check("up flag", st.up["head"] is True)

# --- 7. detach + reconnect ---------------------------------------------------
np_.close()
time.sleep(0.8)
h2 = np_.ensure()
check("reconnect after close", h2 is not None and not h2.dead)
os.write(master, b"\xfe\x04\x40\xfd")
check("pump alive after reconnect", np_read_until(np_) == b"\xfe\x04\x40\xfd")

# --- 8. server crash -> NetPort detects dead link ----------------------------
srv.terminate()
srv.wait(timeout=5)
time.sleep(1.0)
avail = np_.read_avail()
check("dead socket detected (read_avail 0, dropped)", avail == 0 and not np_.stats.up["head"])

srv_log = srv.stdout.read().decode(errors="replace")
os.close(master); os.close(slave)
print("\n--- server log ---\n" + srv_log)
print("%d checks failed" % len(fails))
sys.exit(1 if fails else 0)
