#!/usr/bin/env python3
"""Unit tests for the wireless-head power toggle (HeadPower + GpioDriver).

The GPIO is abstracted behind GpioDriver so the press state machine can be
verified without a Pi: a FakeGpio records every transition and asserts the
exact, safe contract —

    setup()          -> direction "in"   (idle = Hi-Z, zero current)
    press()          -> direction "out" then value "0"  (pin 1 to ground)
    release()        -> direction "in"   (Hi-Z again, pin 1 floats high)

and, critically, that the driver is NEVER asked to drive the line high
(value "1") — the base's pull-up owns the high state.

Run:  python3 test_head_power.py
"""
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import radio_bridge as rb  # noqa: E402


class FakeGpio(rb.GpioDriver):
    """Records the exact transition sequence HeadPower emits."""
    name = "fake"

    def __init__(self, fail_setup=False, fail_press=False):
        self.ops = []            # list of (op, arg) in order
        self.fail_setup = fail_setup
        self.fail_press = fail_press

    def setup(self):
        if self.fail_setup:
            raise OSError("no such pin")
        self.ops.append(("direction", "in"))
        return True

    def press(self):
        if self.fail_press:
            raise OSError("write failed")
        self.ops.append(("direction", "out"))
        self.ops.append(("value", 0))

    def release(self):
        self.ops.append(("direction", "in"))


class HeadPowerTest(unittest.TestCase):
    def _mk(self, pin=17, hold=2.0, driver=None):
        os.environ["RADIO_BRIDGE_POWER_PIN"] = str(pin)
        os.environ["RADIO_BRIDGE_POWER_HOLD_S"] = str(hold)
        return rb.HeadPower(driver=driver or FakeGpio())

    # -- not configured ----------------------------------------------------
    def test_not_configured_clean_error(self):
        os.environ.pop("RADIO_BRIDGE_POWER_PIN", None)
        p = rb.HeadPower(driver=FakeGpio())
        ok, err = p.toggle(actor="alice")
        self.assertFalse(ok)
        self.assertIn("not configured", err)
        st = p.state()
        self.assertFalse(st["enabled"])
        self.assertIsNone(st["pin"])
        # nothing touched the driver
        self.assertEqual(p.driver.ops, [])

    # -- happy path: exact safe sequence -----------------------------------
    def test_toggle_emits_safe_sequence(self):
        drv = FakeGpio()
        p = self._mk(pin=17, hold=0.3, driver=drv)
        t0 = time.monotonic()
        ok, err = p.toggle(actor="operator@example.com")
        dt = time.monotonic() - t0
        self.assertTrue(ok, err)
        # setup(in) -> press(out,0) -> release(in); never value 1
        self.assertEqual(drv.ops,
                         [("direction", "in"),
                          ("direction", "out"),
                          ("value", 0),
                          ("direction", "in")])
        self.assertNotIn(("value", 1), drv.ops)
        # held for roughly the requested duration
        self.assertGreaterEqual(dt, 0.3)
        self.assertLess(dt, 1.5)
        # state reflects a completed toggle + actor
        st = p.state()
        self.assertTrue(st["enabled"])
        self.assertEqual(st["pin"], 17)
        self.assertFalse(st["busy"])
        self.assertEqual(st["last_actor"], "operator@example.com")
        self.assertGreater(st["last_toggle_wall"], 0)
        # audit log captured it
        self.assertTrue(any(e["op"] == "toggle" and e["ok"] for e in p.log))

    # -- hold clamping -----------------------------------------------------
    def test_hold_out_of_range_rejected(self):
        for bad in (0.1, 11.0, -1):
            p = self._mk(pin=17, driver=FakeGpio())
            ok, err = p.toggle(hold_s=bad)
            self.assertFalse(ok)
            self.assertIn("hold_s", err)

    def test_hold_none_uses_default(self):
        drv = FakeGpio()
        p = self._mk(pin=17, hold=0.3, driver=drv)
        ok, _ = p.toggle()          # no explicit hold -> default 0.3
        self.assertTrue(ok)
        self.assertEqual(drv.ops[-1], ("direction", "in"))

    # -- fault handling: always returns to Hi-Z ----------------------------
    def test_setup_fault_returns_clean_error(self):
        drv = FakeGpio(fail_setup=True)
        p = self._mk(pin=99, driver=drv)
        ok, err = p.toggle()
        self.assertFalse(ok)
        self.assertIn("could not open", err)
        self.assertFalse(p.busy)    # lock released

    def test_press_fault_releases_to_input(self):
        drv = FakeGpio(fail_press=True)
        p = self._mk(pin=17, hold=0.25, driver=drv)
        ok, err = p.toggle()
        self.assertFalse(ok)
        self.assertIn("gpio fault", err)
        # after a mid-press fault the line must be back to input (Hi-Z)
        self.assertEqual(drv.ops[-1], ("direction", "in"))
        self.assertFalse(p.busy)

    # -- busy flag lifecycle -----------------------------------------------
    def test_busy_cleared_after_toggle(self):
        p = self._mk(pin=17, hold=0.25, driver=FakeGpio())
        p.toggle()
        self.assertFalse(p.busy)

    # -- reserved pins (native-UART migration keeps 8/10 free) -------------
    def test_reserved_pins_rejected(self):
        for pin, hdr in ((14, 8), (15, 10)):
            drv = FakeGpio()
            p = self._mk(pin=pin, driver=drv)
            ok, err = p.toggle(actor="x")
            self.assertFalse(ok)
            self.assertIn("reserved", err)
            self.assertIn(str(hdr), err)
            self.assertEqual(drv.ops, [])   # driver never touched

    def test_station_pin_27_works(self):
        drv = FakeGpio()
        p = self._mk(pin=27, hold=0.25, driver=drv)
        ok, err = p.toggle(actor="operator@example.com")
        self.assertTrue(ok, err)
        self.assertEqual(drv.ops,
                         [("direction", "in"), ("direction", "out"),
                          ("value", 0), ("direction", "in")])


class SysfsGpioPathTest(unittest.TestCase):
    """The real driver must target the right sysfs node and never drive high."""

    def test_paths_and_no_high(self):
        g = rb.SysfsGpio(17)
        self.assertEqual(g.base, "/sys/class/gpio/gpio17")
        # Stub the writer to capture what press/release emit.
        seen = []

        class G(rb.SysfsGpio):
            def _w(self, rel, val):
                seen.append((rel, val))

        gg = G(17)
        gg.press()
        gg.release()
        self.assertEqual(seen,
                         [("direction", "out"), ("value", 0), ("direction", "in")])
        self.assertNotIn(("value", 1), seen)


if __name__ == "__main__":
    unittest.main(verbosity=2)
