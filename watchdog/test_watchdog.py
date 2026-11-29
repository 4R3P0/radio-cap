#!/usr/bin/env python3
"""Unit tests for radio_link_watchdog. Drives the REAL wdg.step() + the
main()-equivalent decision handling (fix/break/trip), stubbing only the
hardware-facing bits (read_rates, bridge_alive, classify, attempt_fix, alert).
Ladder contract: per incident L1 once -> L2 once -> breaker trips; fix_seq
resets on every fresh incident and on recovery."""
import importlib.util, json, os, sys, time, tempfile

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
drive(st,10)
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

print("\nTOTAL: %d passed, %d failed" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
