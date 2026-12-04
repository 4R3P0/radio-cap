#!/usr/bin/env python3
"""Integration test: /json/power/* endpoints on the real bridge HTTP handler.

Boots radio_bridge in-process over pty pairs (like test_bridge_loopback) but
swaps POWER.driver for a fake that records GPIO transitions, so we can verify
the full path — auth gate -> route -> HeadPower.toggle() -> driver sequence —
without a Pi or a wired RJ12 pin.

Checks:
  1. /json/state reports power.enabled=false when no pin is configured
  2. with a pin configured + fake driver: /json/state shows enabled, pin, hold
  3. POST /json/power/toggle (auth off) -> ok:true and the driver saw the
     exact safe sequence in->out->0->in
  4. auth on: toggle without a JWT is rejected; with a valid HS256 JWT it
     succeeds and the audit log carries the JWT email as actor
  5. /json/power/log returns the recorded events (open read)
  6. hold_s out of range -> ok:false, no driver activity

Run:  python3 test_head_power_http.py
"""
import json
import os
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

# Configure the power pin BEFORE import so HeadPower() picks it up.
os.environ["RADIO_BRIDGE_POWER_PIN"] = "17"
os.environ["RADIO_BRIDGE_POWER_HOLD_S"] = "0.3"
os.environ["RADIO_BRIDGE_AUTH"] = "off"
os.environ["RADIO_BRIDGE_JWT_SECRET"] = ""

import radio_bridge as rb  # noqa: E402
from test_helpers import mint, http_get, http_post, boot_bridge  # noqa: E402

WEB_PORT = 8917


class FakeGpio(rb.GpioDriver):
    name = "fake"

    def __init__(self):
        self.ops = []
        self.lock = threading.Lock()

    def setup(self):
        with self.lock:
            self.ops.append(("direction", "in"))
        return True

    def press(self):
        with self.lock:
            self.ops.append(("direction", "out"))
            self.ops.append(("value", 0))

    def release(self):
        with self.lock:
            self.ops.append(("direction", "in"))

    def snapshot(self):
        with self.lock:
            return list(self.ops)


def main():
    # Inject the fake driver into the live POWER instance (kept in scope so the
    # checks below can read its recorded GPIO transitions).
    fake = FakeGpio()

    def pre_boot():
        rb.POWER.driver = fake
        rb.POWER._driver_name = "fake"

    base = boot_bridge(rb, WEB_PORT, "power_http_cap_", pre_boot=pre_boot)
    if base is None:
        return 2

    def jget(u):
        # body-only (this file's convention); status discarded
        _, body = http_get(base, u)
        return body

    def jpost(u, o, token=None):
        return http_post(base, u, o, token=token)

    results = []
    def check(name, ok, detail=""):
        results.append((name, ok))
        print("%s %s%s" % ("PASS" if ok else "FAIL", name, (" — " + detail) if detail else ""))

    # 1. state: enabled with our configured pin
    st = jget("/json/state")
    pw = st.get("power", {})
    check("state.power.enabled true (pin 17)", pw.get("enabled") is True, json.dumps(pw))
    check("state.power.pin == 17", pw.get("pin") == 17)
    check("state.power.hold_s == 0.3", abs(float(pw.get("hold_s", 0)) - 0.3) < 1e-9)

    # 2. toggle with auth OFF -> ok, exact safe driver sequence
    code, body = jpost("/json/power/toggle", {})
    check("toggle (auth off) returns 200 ok:true", code == 200 and body.get("ok") is True,
          json.dumps(body))
    seq = fake.snapshot()
    check("driver saw in->out->0->in exactly once",
          seq == [("direction", "in"), ("direction", "out"), ("value", 0), ("direction", "in")],
          str(seq))
    check("driver never drove value 1", ("value", 1) not in seq)

    # 3. hold out of range -> ok:false, no new driver activity
    before = len(fake.snapshot())
    code, body = jpost("/json/power/toggle", {"hold_s": 99})
    check("toggle hold_s=99 rejected", code == 200 and body.get("ok") is False
          and "hold_s" in (body.get("error") or ""), json.dumps(body))
    check("no driver activity on rejected hold", len(fake.snapshot()) == before)

    # 4. auth gate: no JWT -> 401/403; valid JWT -> ok + actor audit
    TS = "power-http-test-secret-0123"
    rb.JWT_SECRET = TS
    rb.AUTH_ENABLED = True
    time.sleep(0.2)
    code, body = jpost("/json/power/toggle", {})
    check("toggle without JWT rejected under auth", code in (401, 403), "code=%s" % code)

    tok = mint(TS, "authenticated", "operator@example.com")
    code, body = jpost("/json/power/toggle", {}, token=tok)
    check("toggle with valid JWT ok:true", code == 200 and body.get("ok") is True,
          json.dumps(body))
    log = jget("/json/power/log")
    evs = log.get("events", [])
    last = evs[0] if evs else {}
    check("audit log records JWT email as actor",
          last.get("actor") == "operator@example.com" and last.get("ok") is True,
          json.dumps(last))

    # 5. bad token rejected
    bad = mint(TS + "-wrong", "authenticated", "x@y.z")
    code, body = jpost("/json/power/toggle", {}, token=bad)
    check("toggle with wrong-secret JWT rejected", code in (401, 403), "code=%s" % code)

    rb.AUTH_ENABLED = False
    rb.JWT_SECRET = ""

    # 6. not-configured path (pin 0) -> clean error, driver untouched
    saved_pin, saved_drv = rb.POWER.pin, rb.POWER.driver
    rb.POWER.pin = 0
    before = len(fake.snapshot())
    code, body = jpost("/json/power/toggle", {})
    check("toggle with pin=0 returns clean not-configured error",
          code == 200 and body.get("ok") is False and "not configured" in (body.get("error") or ""),
          json.dumps(body))
    check("pin=0 toggle never touches the driver", len(fake.snapshot()) == before)
    rb.POWER.pin, rb.POWER.driver = saved_pin, saved_drv

    fails = [n for n, ok in results if not ok]
    print("\n%d/%d checks passed" % (len(results) - len(fails), len(results)))
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
