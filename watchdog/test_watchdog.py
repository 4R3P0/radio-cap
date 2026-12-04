#!/usr/bin/env python3
"""Unit tests for radio_link_watchdog. Drives the REAL wdg.step() + the
main()-equivalent decision handling (fix/break/trip), stubbing only the
hardware-facing bits (read_rates, bridge_alive, classify, attempt_fix, alert).
Ladder contract: per incident L1 once -> L2 once -> breaker trips; fix_seq
resets on every fresh incident and on recovery."""
import importlib.util, os, sys, time, tempfile

WD = os.path.join(os.path.dirname(os.path.abspath(__file__)), "radio_link_watchdog.py")
_spec = importlib.util.spec_from_file_location("wdg", WD)
wdg = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(wdg)

tmp = tempfile.mkdtemp()
wdg.STATE_FILE = os.path.join(tmp, "state.json")
wdg.MATRIX_NOTIFY_FILE = os.path.join(tmp, "notify.json")
wdg.ALERT_LOG = os.path.join(tmp, "alerts.jsonl")
wdg.LOCK_FILE = os.path.join(tmp, "lock")
wdg._REAL_ALERT = wdg.alert                # capture real alert before stub
wdg._REAL_MATRIX_NOTIFY = wdg.matrix_notify
wdg._REAL_ATTEMPT_FIX = wdg.attempt_fix    # captured before the fake below
wdg._REAL_SCAN_PATTERN = wdg.scan_base_pattern  # same (stubbed for T0-T9)
wdg.alert = lambda st, name, **d: None

class FakeBridge:
    def __init__(self): self.base=300.0; self.head=40.0; self.up=True
    def read_rates(self):
        if not self.up: raise OSError("http down")
        return (self.base, self.head)
fb = FakeBridge()
wdg.read_rates = lambda: fb.read_rates()
wdg.bridge_alive = lambda: fb.up
wdg.classify = lambda t: "test-classification"
wdg.scan_base_pattern = lambda w: (0, 0, "stub")
fixes_run = []
def fake_fix(st, now):
    seq = st.get("fix_seq", 0)
    if seq >= wdg.LADDER_LEN: return None
    level = 1 + seq
    fixes_run.append(level)
    st["last_fix"] = {"level": level, "at": now, "ok": True, "detail": "fake"}
    st["fixes"].append(now)
    st["fix_seq"] = seq + 1
    return level
wdg.attempt_fix = fake_fix

CURSOR = [1000.0]
def fresh():
    fixes_run.clear()
    CURSOR[0] = 1000.0
    return dict(wdg.DEFAULT)

def drive(st, n_steps, dt=wdg.SAMPLE_S, mut=None):
    """Emulate main()'s per-iteration work: read, breaker-rearm, real step(),
    then act on the decision exactly as main() does. Time is CONTINUOUS
    across consecutive drive() calls (CURSOR), so segments chain like the
    real 10s loop."""
    for i in range(n_steps):
        now = CURSOR[0] + i*dt
        if mut: mut(i, now)
        try:
            base, head = wdg.read_rates(); http_down=False
        except Exception:
            base, head, http_down = 0.0, 0.0, True
        if st["tripped"] and now - st["tripped_at"] > wdg.BREAKER_HOLD_S:
            st["tripped"]=False; st["tripped_at"]=0.0
        decision = wdg.step(st, base, head, now, http_down)
        if decision == "fix": wdg.attempt_fix(st, now)
        elif decision == "break":
            st["tripped"]=True; st["tripped_at"]=now
    CURSOR[0] += n_steps*dt
    return st

PASS=FAIL=0
def check(n,c):
    global PASS,FAIL
    print(("PASS" if c else "FAIL"), n)
    if c: PASS+=1
    else: FAIL+=1

# T0 REGRESSION: idle radio (base ~24 B/s, no active VFO) must NEVER wedge.
#    This is the exact bug the old 25/60 threshold hit: it sat above the idle
#    floor and false-tripped, churning the bridge. base=24 is above
#    BASE_RX_DEAD_BPS=12, so it must stay "ok" indefinitely.
fb.base = 24.0; fb.head = 40.0
st = fresh()
drive(st, int(180/wdg.SAMPLE_S))   # 3 full minutes of idle traffic
check("T0 idle 24 B/s never wedges", st["mode"] == "ok" and fixes_run == [])

# T0b: active-use rate (180 B/s) also healthy
fb.base = 180.0; fb.head = 40.0
st = fresh()
drive(st, 10)
check("T0b active 180 B/s healthy", st["mode"] == "ok")

# T0c: a TRULY dead base (8 B/s, below the 12 floor) with live head MUST
#      still wedge — lowering the threshold must not blind real faults.
fb.base = 8.0; fb.head = 40.0
st = fresh()
drive(st, 6)
check("T0c dead base 8 B/s still wedges", st["mode"] == "wedge")

# T1 healthy stays ok
fb.base = 300.0
st=fresh(); drive(st,10)
check("T1 healthy stays ok", st["mode"]=="ok")

# T2 wedge -> L1 fires immediately on declaration, L2 at t0+110, breaker at
#    t0+170 (L1@50, L2@110, break@170 => need to reach t0+170 = 18 steps)
fb.base=5.0; fb.head=40.0
st=fresh()
drive(st, 6)                                   # 50s span > 45s window
check("T2 wedge declared", st["mode"]=="wedge" and st["fix_seq"]==1 and fixes_run==[1])
drive(st, int(110/wdg.SAMPLE_S))               # total 110s: L2 due
check("T2 L2 ran", fixes_run==[1,2] and st["fix_seq"]==2)
drive(st, int(170/wdg.SAMPLE_S)-int(110/wdg.SAMPLE_S))  # total 170s: break due
check("T2 breaker tripped after L1+L2", st["tripped"] is True and len(fixes_run)==2)

# T3 recovery
fb.base=300.0
drive(st,2)
check("T3 recovered to ok", st["mode"]=="ok" and st["fix_seq"]==0)

# T4 both low -> radio-off, no fixes
fb.base=5.0; fb.head=0.0
st=fresh(); fixes_run.clear()
drive(st, int(wdg.OFF_WINDOW_S/wdg.SAMPLE_S)+2)
check("T4 radio-off", st["mode"]=="radio-off")
check("T4 no fixes", fixes_run==[])

# T4b clears on return
fb.base=300.0; fb.head=40.0
drive(st,2)
check("T4b back to ok", st["mode"]=="ok")

# T5 single 1-sample dip no wedge
st=fresh()
fb.base=300.0; fb.head=40.0
def dip(i,now):
    fb.base = 5.0 if i==3 else 300.0
drive(st,10,mut=dip)
check("T5 brief dip no wedge", st["mode"]=="ok")

# T6 full incident timing: exactly 2 fixes then trip (no 3rd)
#    entry@50 -> L1@50, L2@110, break@170  => must drive to t0+170 (18 steps)
fb.base=5.0; fb.head=40.0
st=fresh(); fixes_run.clear()
drive(st, 18)
check("T6 exactly L1+L2 fixes", fixes_run==[1,2])
check("T6 breaker tripped", st["tripped"] is True)

# T6b breaker auto-clears after HOLD
st=fresh(); st["tripped"]=True; st["tripped_at"]=1000.0
fb.base=300.0; fb.head=40.0
CURSOR[0] = 1000.0 + wdg.BREAKER_HOLD_S + 20
drive(st,2)
check("T6b breaker auto-cleared", st["tripped"] is False)

# T6c NEW incident after recovery restarts ladder at L1
st=fresh(); fixes_run.clear()
fb.base=5.0; fb.head=40.0
drive(st, 8)            # incident 1: L1 (+L2)
check("T6c incident1 L1 first", fixes_run and fixes_run[0]==1)
fb.base=300.0
drive(st,2)             # recover
check("T6c recovered", st["mode"]=="ok")
fb.base=5.0
fixes_run.clear()
drive(st, 6)            # incident 2, fresh
check("T6c incident2 starts at L1 again", fixes_run==[1] and st["fix_seq"]==1)

# T7 state round-trips with new keys
st3=dict(wdg.DEFAULT, tripped=True, fixes=[999.0], http_since=123.0, fix_seq=1)
wdg.save_state(st3)
st4=wdg.load_state()
check("T7 round-trip", st4["tripped"] and st4["fixes"]==[999.0]
      and st4["http_since"]==123.0 and st4["fix_seq"]==1)

# T8 BRIDGE HTTP DOWN -> bridge-down, L1-first, recovers
#    entry@50 -> L1@50, L2@110, break@170 => 18 steps like T6
fb.base=300.0; fb.head=40.0; fb.up=False
st=fresh(); fixes_run.clear()
drive(st, 18)
check("T8 bridge-down declared", st["mode"]=="bridge-down")
check("T8 ladder ran L1 then L2", fixes_run==[1,2])
check("T8 breaker after ladder", st["tripped"] is True)
fb.up=True; fb.base=300.0; fb.head=40.0
drive(st,2)   # bridge back up
check("T8 recovers to ok", st["mode"]=="ok")

# --- T9 matrix-notify wiring: the REAL alert() (captured as wdg._REAL_ALERT
# before the stub), with the matrix_notify seam stubbed. The real alert()
# stamps rec["epoch"] from wall time, so the cooldown gate is exercised with
# a pre-seeded last_notify timestamp, not a synthetic clock.
_real_alert = wdg._REAL_ALERT
wdg.MATRIX_NOTIFY_FILE = os.path.join(tmp, "nope_notify.json")
_notify_calls = []
wdg.matrix_notify = lambda rec: (_notify_calls.append(rec), False)[1]

st9 = dict(wdg.DEFAULT)
_real_alert(st9, "mode-change", detail="not a notify name")
check("T9a non-notify alert: no post, no last_notify",
      len(_notify_calls) == 0 and "last_notify" not in st9)

_real_alert(st9, "link-breaker", detail="notify failed")
check("T9b notify invoked for link-breaker", len(_notify_calls) == 1)
check("T9b failed notify not recorded", "last_notify" not in st9)

# succeed: records the epoch, one post
_notify_calls.clear()
def ok_notify(rec):
    _notify_calls.append(rec)
    return True
wdg.matrix_notify = ok_notify
_notify_calls.clear()
_real_alert(st9, "link-breaker", detail="one")
check("T9c successful notify recorded", bool(st9.get("last_notify", {}).get("link-breaker")))
check("T9d exactly one post", len(_notify_calls) == 1)

# cooldown: pre-seed last_notify 100s ago (< 900s) => suppressed
_notify_calls.clear()
st9["last_notify"] = {"link-breaker": time.time() - 100}
_real_alert(st9, "link-breaker", detail="two-suppressed")
check("T9e within-cooldown suppressed (no post)", len(_notify_calls) == 0)

# past cooldown: pre-seed 1000s ago => posts again and refreshes the stamp
_notify_calls.clear()
st9["last_notify"] = {"link-breaker": time.time() - 1000}
before = st9["last_notify"]["link-breaker"]
_real_alert(st9, "link-breaker", detail="three-again")
check("T9f past-cooldown posts again", len(_notify_calls) == 1)
check("T9g timestamp advanced", st9["last_notify"]["link-breaker"] > before)

# _load_notify_cfg: missing -> None; valid -> dict; malformed -> None
wdg.MATRIX_NOTIFY_FILE = os.path.join(tmp, "cfg_none.json")
check("T9h missing cfg -> None", wdg._load_notify_cfg() is None)
import json as _j
p = os.path.join(tmp, "cfg_ok.json")
_j.dump({"homeserver": "h", "room_id": "r", "token": "t"}, open(p, "w"))
wdg.MATRIX_NOTIFY_FILE = p
check("T9i valid cfg -> dict", isinstance(wdg._load_notify_cfg(), dict))
p2 = os.path.join(tmp, "cfg_bad.json"); open(p2, "w").write("{not json")
wdg.MATRIX_NOTIFY_FILE = p2
check("T9j malformed cfg -> None", wdg._load_notify_cfg() is None)
# the REAL matrix_notify with no cfg returns False, never raises
wdg.MATRIX_NOTIFY_FILE = os.path.join(tmp, "nope2.json")
check("T9k real matrix_notify no-cfg -> False, no raise",
      wdg._REAL_MATRIX_NOTIFY({"alert": "x"}) is False)

# --- T10 TOPOLOGY-AWARE L2 (native UART base role). Regression for the
# edge-box restart-loop incident: base moved to /dev/ttyAMA0 (pinned via
# RADIO_BRIDGE_BASE_DEVICE), port_roles.json still held a stale USB leaf,
# and L2's "authorized node missing" early return left radio-bridge STOPPED
# every cycle -> bridge-down -> L1 restart -> wedge -> ... forever.
_real_sub_run = wdg.subprocess.run
def _env_file(content):
    p = os.path.join(tmp, "env_t10")
    open(p, "w").write(content)
    return p
_orig_expanduser = wdg.os.path.expanduser
def _set_env(content):
    wdg.os.path.expanduser = lambda p: _env_file(content) if "radio-bridge.env" in p else p
def _clear_env():
    wdg.os.path.expanduser = _orig_expanduser
    wdg.subprocess.run = _real_sub_run
    wdg.time.sleep = _real_sleep

# T10a native UART: base_device() reports the pinned device, base_leaf() is
#      None, and do_usb_reset() is a no-op that does NOT touch the bridge.
_real_sleep = wdg.time.sleep
wdg.time.sleep = lambda s: None     # L2 paths sleep 3-10s; keep tests fast
_set_env("RADIO_BRIDGE_BASE_DEVICE=/dev/ttyAMA0\n")
check("T10a base_device uart", wdg.base_device() == "uart:/dev/ttyAMA0")
check("T10a base_leaf None", wdg.base_leaf() is None)
calls = []
wdg.subprocess.run = lambda *a, **k: calls.append(a) or type("R", (), {"returncode": 0})()
ok, detail = wdg.do_usb_reset()
check("T10a L2 no-op on UART", ok is False and "not applicable" in detail and calls == [])

# T10b stale USB leaf: L2 must still restore the bridge before returning.
_set_env("")                       # no pin -> USB topology
p = os.path.join(tmp, "roles_stale.json")
_j.dump({"base": "usb9/9-9.9", "head": None}, open(p, "w"))
wdg.ROLE_FILE = p
calls = []
wdg.subprocess.run = lambda *a, **k: calls.append(a) or type("R", (), {"returncode": 0})()
ok, detail = wdg.do_usb_reset()
def _ctl_action(argv):
    return argv[argv.index("systemctl") + 1] if "systemctl" in argv else None
acts = [_ctl_action(c[0]) for c in calls]
check("T10b stale leaf: bridge restored before return",
      ok is False and "stale base leaf" in detail and acts == ["stop", "start"])

# T10c attempt_fix on UART topology: ladder is [L1] only — after a failed L1
#      the next call returns None (breaker) WITHOUT running any L2. Uses the
#      REAL attempt_fix (captured above; wdg.attempt_fix is the fake for T0-T9).
_set_env("RADIO_BRIDGE_BASE_DEVICE=/dev/ttyAMA0\n")
wdg.attempt_fix = wdg._REAL_ATTEMPT_FIX
fixes_t10 = []
wdg.do_bridge_restart = lambda: fixes_t10.append(1) or (False, "no traffic")
wdg.do_usb_reset = lambda: fixes_t10.append(2) or (False, "should not run")
stt = dict(wdg.DEFAULT, mode="wedge", fix_seq=0, wedge_since=900.0)
r1 = wdg.attempt_fix(stt, 1000.0)
check("T10c L1 ran once", r1 == 1 and fixes_t10 == [1])
r2 = wdg.attempt_fix(stt, 1060.0)
check("T10c ladder exhausted on UART (no L2)",
      r2 is None and stt["fix_seq"] == 2 and fixes_t10 == [1])

# T10d USB topology still runs the full L1->L2 ladder (no regression).
_set_env("")
p = os.path.join(tmp, "roles_usb.json")
_j.dump({"base": "usb1/1-1", "head": None}, open(p, "w"))
wdg.ROLE_FILE = p
fixes_t10.clear()
stt = dict(wdg.DEFAULT, mode="wedge", fix_seq=0, wedge_since=900.0)
r1 = wdg.attempt_fix(stt, 2000.0)
r2 = wdg.attempt_fix(stt, 2060.0)
check("T10d USB ladder L1 then L2", r1 == 1 and r2 == 2 and fixes_t10 == [1, 2])

# T10e marginal scan is a no-op on UART topology (no dmesg, no sysfs). Uses
#      the REAL scan_base_pattern (wdg.scan_base_pattern is the stub for T0-T9).
_set_env("RADIO_BRIDGE_BASE_DEVICE=/dev/ttyAMA0\n")
n_e, n_r, det = wdg._REAL_SCAN_PATTERN(600.0)
check("T10e marginal scan N/A on UART",
      (n_e, n_r) == (0, 0) and "not applicable" in det)

_clear_env()

print("\nTOTAL: %d passed, %d failed" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
