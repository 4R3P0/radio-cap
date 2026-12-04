#!/usr/bin/env python3
"""
radio_scheduler.py — scheduled radio states (macro/event scheduler).

This module is the *logic* half of the
scheduler; it lives in its own file so the pure parts (cron matching, profile
compilation) and the engine are unit-testable WITHOUT importing the 3.5k-line
radio_bridge or touching a radio. The bridge process (the single owner of the
persistent rigctl session and the head-wire injector) instantiates the engine
and hands it its RIGCTL + INJ objects, so timed fires still run with no browser
tab open — the whole point.

What's here:
  * cron_matches(spec, dt) / next_cron_fire(spec, after_dt)   — pure, stdlib only
  * ProfileStore / ScheduleStore                              — atomic JSON (corrupt-safe)
  * compile_apply(profile) -> [step]                          — pure ordering compiler
  * apply_profile(rigctl, inj, profile, actor)                — the shared apply path
  * snapshot_to_profile(st, ...)                              — live state -> profile
  * SchedulerEngine                                           — background thread + revert bookkeeping

No external dependency (no croniter / APScheduler): stdlib time/datetime only.
"""
import json
import os
import threading
import time
from datetime import datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))

PROFILES_PATH = os.environ.get(
    "RADIO_SCHEDULER_PROFILES", os.path.join(HERE, "radio_profiles.json"))
SCHEDULES_PATH = os.environ.get(
    "RADIO_SCHEDULER_SCHEDULES", os.path.join(HERE, "radio_schedules.json"))

# The two head-wire macros that are the ONLY path to repeater (XBAND RPT) mode.
XPT_ON = "XBAND RPT ON"
XPT_OFF = "XBAND RPT OFF"


# ---------------------------------------------------------------------------
# cron evaluation (pure, stdlib only)
# ---------------------------------------------------------------------------
# Standard 5-field cron: minute hour day-of-month month day-of-week.
#   *        any
#   a        single value
#   a,b,c    list
#   a-b      range
#   */n      every n (from the field's low bound)
#   a-b/n    every n within a range
# dom/dow OR-rule: when BOTH dom and dow are restricted (neither is '*'), a
# day matches if EITHER matches; when only one is restricted, that one decides.
# dow uses cron numbering (0=Sun..6=Sat, 7 also = Sun).

_FIELD_RANGE = {
    "minute": (0, 59),
    "hour": (0, 23),
    "dom": (1, 31),
    "month": (1, 12),
    "dow": (0, 7),     # 7 normalized to 0 (Sun)
}


def _parse_field(field, name):
    """Expand one cron field into a set of ints. Raises ValueError on junk."""
    lo, hi = _FIELD_RANGE[name]
    vals = set()
    for part in field.split(","):
        part = part.strip()
        if not part:
            raise ValueError("empty cron field element")
        step = 1
        if "/" in part:
            part, step_s = part.split("/", 1)
            try:
                step = int(step_s)
            except ValueError:
                raise ValueError("bad cron step %r" % step_s)
            if step < 1:
                raise ValueError("cron step must be >= 1")
        if part == "*":
            a, b = lo, hi
        elif "-" in part:
            a_s, b_s = part.split("-", 1)
            try:
                a, b = int(a_s), int(b_s)
            except ValueError:
                raise ValueError("bad cron range %r" % part)
        else:
            try:
                a = b = int(part)
            except ValueError:
                raise ValueError("bad cron value %r" % part)
        if a < lo or b > hi or a > b:
            raise ValueError("cron field out of range: %r" % part)
        for v in range(a, b + 1, step):
            vals.add(v)
    if name == "dow":
        vals = {0 if v == 7 else v for v in vals}   # 7 -> Sun(0)
    return vals


def _parse_spec(spec):
    parts = str(spec).split()
    if len(parts) != 5:
        raise ValueError("cron spec must have 5 fields, got %r" % spec)
    f_min = _parse_field(parts[0], "minute")
    f_hour = _parse_field(parts[1], "hour")
    f_dom = _parse_field(parts[2], "dom")
    f_mon = _parse_field(parts[3], "month")
    f_dow = _parse_field(parts[4], "dow")
    dom_restricted = parts[2] != "*"
    dow_restricted = parts[4] != "*"
    return f_min, f_hour, f_dom, f_mon, f_dow, dom_restricted, dow_restricted


def cron_matches(spec, dt):
    """True when the 5-field cron `spec` fires at datetime `dt` (naive local)."""
    try:
        f_min, f_hour, f_dom, f_mon, f_dow, dom_r, dow_r = _parse_spec(spec)
    except ValueError:
        return False
    if dt.minute not in f_min or dt.hour not in f_hour or dt.month not in f_mon:
        return False
    # cron dow: 0=Sun. Python weekday(): Mon=0..Sun=6 -> (weekday+1)%7.
    cron_dow = (dt.weekday() + 1) % 7
    dom_ok = dt.day in f_dom
    dow_ok = cron_dow in f_dow
    if dom_r and dow_r:
        return dom_ok or dow_ok          # OR-rule
    if dom_r:
        return dom_ok
    if dow_r:
        return dow_ok
    return True


def next_cron_fire(spec, after_dt):
    """First datetime STRICTLY AFTER `after_dt` (naive local) matching `spec`.

    Bounded to ~5 years (covers a Feb-29 schedule). Returns None when nothing
    matches in the window (shouldn't happen for a valid spec)."""
    try:
        f_min, f_hour, f_dom, f_mon, f_dow, dom_r, dow_r = _parse_spec(spec)
    except ValueError:
        return None
    start = (after_dt + timedelta(minutes=1)).replace(second=0, microsecond=0)
    for day_off in range(366 * 5):
        day = start + timedelta(days=day_off)
        if day.month not in f_mon:
            continue
        cron_dow = (day.weekday() + 1) % 7
        dom_ok = day.day in f_dom
        dow_ok = cron_dow in f_dow
        if dom_r and dow_r:
            if not (dom_ok or dow_ok):
                continue
        elif dom_r:
            if not dom_ok:
                continue
        elif dow_r:
            if not dow_ok:
                continue
        # First day of the search starts at `start`'s hour/minute; later days
        # start at 00:00.
        start_hour = start.hour if day_off == 0 else 0
        for h in range(start_hour, 24):
            if h not in f_hour:
                continue
            start_min = start.minute if (day_off == 0 and h == start_hour) else 0
            for m in range(start_min, 60):
                if m in f_min:
                    return day.replace(hour=h, minute=m)
    return None


# ---------------------------------------------------------------------------
# atomic JSON stores (corrupt-safe; same pattern as vfo_state.json)
# ---------------------------------------------------------------------------
class _JsonStore(object):
    """A dict-of-dicts persisted to a JSON file with atomic tmp+rename.

    A missing or corrupt file yields an empty store — it must never take the
    bridge down. All access is under a lock; save() only writes on change."""

    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.data = self._load()

    def _load(self):
        try:
            with open(self.path) as f:
                d = json.load(f)
            return d if isinstance(d, dict) else {}
        except Exception:
            return {}

    def _save_locked(self):
        if not self.path:
            return
        try:
            tmp = self.path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(self.data, f, indent=1)
                f.write("\n")
            os.replace(tmp, self.path)
        except Exception:
            pass      # persistence is best-effort; a write error is not fatal

    def view(self):
        with self.lock:
            return {k: (dict(v) if isinstance(v, dict) else v)
                    for k, v in self.data.items()}

    def get(self, key):
        with self.lock:
            v = self.data.get(key)
            return dict(v) if isinstance(v, dict) else None

    def upsert(self, key, obj):
        with self.lock:
            before = json.dumps(self.data.get(key), sort_keys=True)
            self.data[key] = obj
            after = json.dumps(self.data.get(key), sort_keys=True)
            if before != after:
                self._save_locked()

    def update_fields(self, key, fields):
        """Merge `fields` into the record at `key` (create if absent)."""
        with self.lock:
            rec = dict(self.data.get(key) or {})
            rec.update(fields)
            before = json.dumps(self.data.get(key), sort_keys=True)
            self.data[key] = rec
            after = json.dumps(rec, sort_keys=True)
            if before != after:
                self._save_locked()
            return rec

    def delete(self, key):
        with self.lock:
            if key in self.data:
                del self.data[key]
                self._save_locked()
                return True
            return False


class ProfileStore(_JsonStore):
    def __init__(self, path=PROFILES_PATH):
        super(ProfileStore, self).__init__(path)


class ScheduleStore(_JsonStore):
    def __init__(self, path=SCHEDULES_PATH):
        super(ScheduleStore, self).__init__(path)


# ---------------------------------------------------------------------------
# profile compilation (pure — no hardware)
# ---------------------------------------------------------------------------
# A step is one of:
#   {"kind":"select", "vfo":"Main"|"Sub"}
#   {"kind":"civ", "op":<RIG_OP key>, "args":{...}}         # single CI-V write
#   {"kind":"civ_sub_batch", "ops":[(op,args), ...]}        # one flip-write-restore
#   {"kind":"macro", "name":"XBAND RPT ON"}                 # head-wire macro

# field order inside a VFO block: freq -> mode/width -> tone/dcs +
# sql flags -> per-band levels. The order is baked into _vfo_field_ops() and
# the web form layout; there is no shared constant for it.


def _vfo_field_ops(vfo):
    """Yield (op, args) for each PRESENT (non-null) per-VFO field in order."""
    ops = []
    if not isinstance(vfo, dict):
        return ops
    freq = vfo.get("freq_hz")
    mode = vfo.get("mode")
    passband = vfo.get("passband")
    if freq is not None:
        ops.append(("freq", {"freq_hz": freq}))
    # set_mode needs both a mode and a width; there is no width-only op, so the
    # two profile fields feed one step. A passband-only partial profile cannot
    # be applied safely (we don't know the current mode) -> skipped at exec.
    if mode is not None:
        ops.append(("mode", {"mode": mode, "passband": passband or 5000}))
    elif passband is not None:
        ops.append(("_skip_width_only", {"reason": "passband needs a mode"}))
    tone = vfo.get("ctcss_tone_hz")
    if tone is not None:
        ops.append(("ctcss_tone", {"hz": tone}))
    dcs = vfo.get("dcs_code")
    if dcs is not None:
        ops.append(("dcs_code", {"code": dcs}))
    if vfo.get("ctcss_sql") is not None:
        ops.append(("ctcss_sql", {"hz": int(bool(vfo["ctcss_sql"]))}))
    if vfo.get("dcs_sql") is not None:
        ops.append(("dcs_sql", {"code": int(bool(vfo["dcs_sql"]))}))
    for lvl in ("af", "sql", "rfpower"):
        if vfo.get(lvl) is not None:
            ops.append(("level", {"level": lvl.upper(), "value": vfo[lvl]}))
    return ops


def _radio_ops(radio):
    """Yield (op, args) for present radio-level fields (not active_vfo)."""
    ops = []
    if not isinstance(radio, dict):
        return ops
    if radio.get("powerstat") is not None:
        ops.append(("powerstat", {"on": int(bool(radio["powerstat"]))}))
    split = radio.get("split")
    if isinstance(split, dict) and split.get("freq_hz") is not None:
        ops.append(("split_freq", {"freq_hz": split["freq_hz"]}))
    if radio.get("rptr_shift") is not None:
        ops.append(("rptr_shift", {"shift": radio["rptr_shift"]}))
    if radio.get("rptr_offs_hz") is not None:
        ops.append(("rptr_offs", {"hz": radio["rptr_offs_hz"]}))
    for fname, func in (("func_vox", "VOX"), ("func_tone", "TONE"),
                        ("func_dual_watch", "DUAL_WATCH")):
        if radio.get(fname) is not None:
            ops.append(("func", {"func": func, "on": int(bool(radio[fname]))}))
    for fname, lvl in (("level_micgain", "MICGAIN"), ("level_voxgain", "VOXGAIN")):
        if radio.get(fname) is not None:
            ops.append(("level", {"level": lvl, "value": radio[fname]}))
    return ops


def compile_apply(profile):
    """Compile a profile into an ordered list of steps.

    Ordering: repeater-OFF first (so CI-V is available), then VFO A,
    then the VFO B flip-write-restore batch, then radio-level, then final active
    VFO, then extra macros, and repeater-ON strictly last (once on, CI-V is
    locked out). Null/absent fields produce no steps. Pure — no hardware."""
    if not isinstance(profile, dict):
        return []
    steps = []
    xpt = profile.get("xband_rpt")

    if xpt is False:                       # repeater-OFF before any CI-V write
        steps.append({"kind": "macro", "name": XPT_OFF})

    a_ops = [op for op in _vfo_field_ops(profile.get("vfo_a"))
             if op[0] != "_skip_width_only"]
    b_ops = [op for op in _vfo_field_ops(profile.get("vfo_b"))
             if op[0] != "_skip_width_only"]

    if a_ops:                              # anchor on Main before VFO-A writes
        steps.append({"kind": "select", "vfo": "Main"})
        for op, args in a_ops:
            steps.append({"kind": "civ", "op": op, "args": args})

    if b_ops:                              # self-contained flip-write-restore
        steps.append({"kind": "civ_sub_batch", "ops": list(b_ops)})

    for op, args in _radio_ops(profile.get("radio")):
        steps.append({"kind": "civ", "op": op, "args": args})

    active = (profile.get("radio") or {}).get("active_vfo")
    if active is not None:                 # final active-VFO select
        steps.append({"kind": "select", "vfo": "Sub" if active == "B" else "Main"})

    for name in (profile.get("macros") or []):
        steps.append({"kind": "macro", "name": name})

    if xpt is True:                        # repeater-ON strictly last
        steps.append({"kind": "macro", "name": XPT_ON})
    return steps


# ---------------------------------------------------------------------------
# live state -> profile (capture / baseline)
# ---------------------------------------------------------------------------
def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def _i(x):
    try:
        return int(float(x))
    except (TypeError, ValueError):
        return None


def snapshot_to_profile(st, active_vfo=None, xband_rpt=None):
    """Map a RIGCTL snapshot `state` dict (STATE_LABELS keys) to a profile.

    This is the baseline for auto-revert and the seed for capture. The
    CI-V plane only reads the SELECTED VFO's tone/DCS, so VFO B's tone fields
    come out null here (the documented baseline gap); capture fills them with a
    one-shot Sub flip-read in the bridge. `active_vfo` ('A'/'B') and
    `xband_rpt` (bool/None) are not in the snapshot and are passed in."""
    st = st or {}
    tsql = st.get("tsql") in ("1", 1, True)
    csql = st.get("csql") in ("1", 1, True)
    dsql = st.get("dsql") in ("1", 1, True)
    ctcss_sql = int(bool(tsql or csql))
    dcs_sql = int(bool(dsql))
    vfo_a = {
        "freq_hz": _i(st.get("freq")),
        "mode": st.get("mode"),
        "passband": _i(st.get("width")),
        "ctcss_tone_hz": (_f(st.get("ctcss_tone")) if ctcss_sql else None),
        "dcs_code": (_i(st.get("dcs_code")) if dcs_sql else None),
        "ctcss_sql": ctcss_sql,
        "dcs_sql": dcs_sql,
        "af": _f(st.get("af")),
        "sql": _f(st.get("sql")),
        "rfpower": _f(st.get("rfpower")),
    }
    vfo_b = {
        "freq_hz": _i(st.get("sub_freq")),
        "mode": st.get("sub_mode"),
        "passband": _i(st.get("sub_width")),
        # tone/DCS not read for the non-selected VFO (baseline gap) -> null
        "ctcss_tone_hz": None,
        "dcs_code": None,
        "ctcss_sql": 0,
        "dcs_sql": 0,
        "af": _f(st.get("sub_af")),
        "sql": _f(st.get("sub_sql")),
        "rfpower": _f(st.get("sub_rfpower")),
    }
    split = None
    if st.get("split_freq"):
        split = {"freq_hz": _i(st.get("split_freq"))}
    radio = {
        "active_vfo": active_vfo,
        "powerstat": _i(st.get("powerstat")),
        "split": split,
        "rptr_shift": st.get("rptr_shift") or None,
        "rptr_offs_hz": _i(st.get("rptr_offs")),
        "func_vox": int(bool(st.get("vox") in ("1", 1, True))),
        "func_tone": int(bool(st.get("tone") in ("1", 1, True))),
        "func_dual_watch": int(bool(st.get("dual_watch") in ("1", 1, True))),
        "level_micgain": _f(st.get("micgain")),
        "level_voxgain": _f(st.get("vfoxgain")),
    }
    return {
        "vfo_a": vfo_a,
        "vfo_b": vfo_b,
        "radio": radio,
        "xband_rpt": xband_rpt,
        "macros": [],
    }


# ---------------------------------------------------------------------------
# the shared apply path (also used by auto-revert)
# ---------------------------------------------------------------------------
def _build_sub_argv(ops, op_builder):
    """Compose the single flip-write-restore argv for a VFO-B batch."""
    argv = ["set_vfo", "Sub"]
    for op, args in ops:
        try:
            argv.extend(op_builder[op](args))
        except (KeyError, ValueError, TypeError):
            raise ValueError("bad sub-batch op %r" % op)
    argv.extend(["set_vfo", "Main"])
    return argv


def _exec_step(rigctl, inj, step, op_builder):
    """Execute one compiled step. Returns (ok, msg). A macro failure is FATAL
    (head line dead); a CI-V field failure is non-fatal (record + continue)."""
    kind = step.get("kind")
    if kind == "select":
        ok, ev = rigctl.write("vfo", {"vfo": step["vfo"]})
        return bool(ok), str(ev.get("msg", ""))
    if kind == "civ":
        ok, ev = rigctl.write(step["op"], step["args"])
        return bool(ok), str(ev.get("msg", ""))
    if kind == "civ_sub_batch":
        try:
            argv = _build_sub_argv(step["ops"], op_builder)
        except ValueError as e:
            return False, str(e)
        ok, ev = rigctl.write_argv(argv)
        return bool(ok), str(ev.get("msg", ""))
    if kind == "macro":
        ok, err = inj.play_macro(step["name"])
        return bool(ok), str(err or "")
    return False, "unknown step kind %r" % kind


def apply_profile(rigctl, inj, profile, actor, op_builder=None,
                  active_vfo_getter=None, xband_getter=None):
    """Apply a profile to the radio. Returns a result dict:

      {"ok":bool, "fatal":bool, "steps":[...], "errors":[...], "baseline":{...}}

    - Parks the CI-V auto-poll for the duration (finally-block restores it).
    - Captures the pre-apply baseline snapshot (for audit + auto-revert).
    - Runs steps in order; a CI-V field error is recorded but does not abort;
      a macro error is fatal (head line dead) and aborts remaining steps.
    - Repeater-ON is already last by construction, so it never runs after a
      fatal earlier step."""
    if op_builder is None:
        # default to the bridge's RIG_OP when imported there; in tests the
        # caller passes a fake builder.
        try:
            import radio_bridge as _rb
            op_builder = _rb.RIG_OP
        except Exception:
            op_builder = {}
    steps = compile_apply(profile)

    was_poll = bool(getattr(rigctl, "auto_poll", False))
    if was_poll and hasattr(rigctl, "set_auto_poll"):
        rigctl.set_auto_poll(False, actor_op="sched:ci-v off")
        if hasattr(rigctl, "wait_idle"):
            rigctl.wait_idle()

    baseline = None
    errors = []
    fatal = False
    try:
        snap = {}
        if hasattr(rigctl, "snapshot"):
            try:
                snap = rigctl.snapshot(force=True) or {}
            except Exception:
                snap = {}
        st = snap.get("state") if isinstance(snap, dict) else None
        if st:
            # Persist the live VFO + RPT-lit state into the baseline so a
            # later auto-revert restores them (they aren't in the CI-V state).
            av = active_vfo_getter() if active_vfo_getter else None
            xr = xband_getter() if xband_getter else None
            baseline = snapshot_to_profile(st, active_vfo=av, xband_rpt=xr)

        for step in steps:
            if fatal:
                break
            ok, msg = _exec_step(rigctl, inj, step, op_builder)
            if not ok:
                errors.append({"step": step.get("kind"),
                               "op": step.get("op") or step.get("name"),
                               "msg": msg[:160]})
                # A macro (head-wire) failure means the head line is dead —
                # nothing more can be injected reliably, and a CI-V write into
                # a wedged radio is worse than stopping. Abort.
                if step.get("kind") == "macro":
                    fatal = True
    finally:
        if was_poll and hasattr(rigctl, "set_auto_poll"):
            rigctl.set_auto_poll(True, actor_op="sched:ci-v on")

    return {"ok": not errors, "fatal": fatal, "steps": steps,
            "errors": errors, "baseline": baseline, "actor": actor}


# ---------------------------------------------------------------------------
# the engine (background thread + revert bookkeeping)
# ---------------------------------------------------------------------------
class SchedulerEngine(object):
    """Timed firing of profiles. One worker applies at a time (never two — they
    would race the rigctl session and the head line). Re-reads the schedules
    file every tick so an on-disk edit takes effect without a restart.

    `rigctl` / `inj` are the bridge's RIGCTL + INJ objects (injected so this is
    testable with fakes). `now_fn` is injectable for the fake-clock tests."""

    def __init__(self, rigctl, inj, profiles, schedules,
                 op_builder=None, active_vfo_getter=None, xband_getter=None,
                 now_fn=time.time, tick_s=20.0):
        self.rigctl = rigctl
        self.inj = inj
        self.profiles = profiles
        self.schedules = schedules
        self.op_builder = op_builder
        self.active_vfo_getter = active_vfo_getter or (lambda: None)
        self.xband_getter = xband_getter or (lambda: None)
        self.now_fn = now_fn
        self.tick_s = tick_s
        self._stop = threading.Event()
        self._worker = threading.Lock()     # serializes applies + reverts
        self._thread = None

    # -- lifecycle -----------------------------------------------------------
    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="scheduler")
        self._thread.daemon = True
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2.0)
            self._thread = None

    # -- clock helpers -------------------------------------------------------
    def _now_dt(self):
        return datetime.fromtimestamp(self.now_fn())

    def _iso(self, dt):
        return dt.strftime("%Y-%m-%dT%H:%M:%S")

    @staticmethod
    def _parse_iso(s):
        if not s:
            return None
        try:
            return datetime.strptime(str(s), "%Y-%m-%dT%H:%M:%S")
        except ValueError:
            return None

    # -- due evaluation ------------------------------------------------------
    def _ensure_next_fire(self, s):
        """Fill/refresh a cron schedule's next_fire (naive local)."""
        if s.get("cron"):
            base = self._parse_iso(s.get("last_fired")) or self._now_dt()
            nf = next_cron_fire(s["cron"], base)
            if nf:
                s["next_fire"] = self._iso(nf)
        return s

    def _is_due(self, s, now):
        """Return True when the schedule should fire now."""
        if not s.get("enabled"):
            return False
        if s.get("once"):
            t = self._parse_iso(s["once"])
            if t is None:
                return False
            # already fired? (last_fired set => done)
            return s.get("last_fired") is None and now >= t
        if s.get("cron"):
            nf = self._parse_iso(s.get("next_fire"))
            if nf is None:
                return False
            return now >= nf
        return False

    # -- firing --------------------------------------------------------------
    def _fire(self, sid, s):
        """Run one apply for a schedule (serial under the worker lock)."""
        pname = s.get("profile")
        prof = self.profiles.get(pname)
        if not prof:
            # profile deleted -> orphaned schedule: disable, log, move on
            self.schedules.update_fields(sid, {"enabled": False})
            return None
        actor = "scheduler:%s" % sid
        with self._worker:
            res = apply_profile(self.rigctl, self.inj, prof, actor,
                                op_builder=self.op_builder,
                                active_vfo_getter=self.active_vfo_getter,
                                xband_getter=self.xband_getter)
        now = self._now_dt()
        upd = {"last_fired": self._iso(now),
               "last_result": {"ok": res["ok"], "fatal": res["fatal"],
                               "errors": res["errors"]}}
        revert = s.get("revert")
        if s.get("once"):
            upd["enabled"] = False
        elif s.get("cron"):
            nf = next_cron_fire(s["cron"], now)
            upd["next_fire"] = self._iso(nf) if nf else None
        # Arm / replace a revert only on a SUCCESSFUL fire (a failed fire arms
        # nothing — there was no change to undo — and leaves any prior revert).
        if res["ok"] and isinstance(revert, dict):
            after_min = revert.get("after_min")
            try:
                after_min = float(after_min) if after_min else 0
            except (TypeError, ValueError):
                after_min = 0
            if after_min > 0:
                upd["revert_due"] = self._iso(now + timedelta(minutes=after_min))
                upd["last_baseline"] = res.get("baseline")
            # A successful fire REPLACES any prior pending revert (a new
            # baseline now owns the restore). Clear a stale one.
            elif s.get("revert_due"):
                upd["revert_due"] = None
                upd["last_baseline"] = None
        # A failed fire arms nothing and leaves any prior revert untouched:
        # `upd` simply omits revert_due/last_baseline, so the merge preserves
        # whatever was already there.
        self.schedules.update_fields(sid, upd)
        return res

    def _run_revert(self, sid, s):
        """Run a due auto-revert: an apply of the stored baseline (or a named
        home profile) through the SAME path as a normal fire."""
        revert = s.get("revert") or {}
        pname = revert.get("profile")
        if pname:
            prof = self.profiles.get(pname)
        else:
            prof = s.get("last_baseline")
        if not prof:
            # nothing to restore (baseline missing) — clear the timer
            self.schedules.update_fields(sid, {"revert_due": None})
            return None
        actor = "scheduler:%s:revert" % sid
        with self._worker:
            res = apply_profile(self.rigctl, self.inj, prof, actor,
                                op_builder=self.op_builder,
                                active_vfo_getter=self.active_vfo_getter,
                                xband_getter=self.xband_getter)
        self.schedules.update_fields(sid, {
            "revert_due": None, "last_baseline": None,
            "last_revert": {"ok": res["ok"], "fatal": res["fatal"],
                            "errors": res["errors"]},
        })
        return res

    # -- the tick ------------------------------------------------------------
    def _tick(self):
        now = self._now_dt()
        for sid, s in list(self.schedules.view().items()):
            if not s.get("enabled"):
                continue
            # A cron schedule with no computed next_fire (freshly added) gets
            # one now, based on the current time.
            if s.get("cron") and not s.get("next_fire"):
                self._ensure_next_fire(s)
                self.schedules.update_fields(sid, {"next_fire": s.get("next_fire")})
            if self._is_due(s, now):
                self._fire(sid, s)
        # reverts (re-read: a fire above may have armed one)
        for sid, s in list(self.schedules.view().items()):
            due = self._parse_iso(s.get("revert_due"))
            if due and now >= due:
                self._run_revert(sid, s)

    def _loop(self):
        while not self._stop.is_set():
            try:
                self._tick()
            except Exception:
                pass      # a bad tick must never kill the thread
            self._stop.wait(self.tick_s)

    # -- manual control (HTTP) ----------------------------------------------
    def apply_now(self, profile_name=None, schedule_id=None, actor="manual"):
        """Force an immediate apply (test / 'I'm here but want to force it')."""
        if schedule_id:
            s = self.schedules.get(schedule_id)
            if not s:
                return {"ok": False, "error": "unknown schedule"}
            profile_name = s.get("profile")
            actor = "scheduler:%s:manual" % schedule_id
        if not profile_name:
            return {"ok": False, "error": "profile or schedule_id required"}
        prof = self.profiles.get(profile_name)
        if not prof:
            return {"ok": False, "error": "unknown profile %r" % profile_name}
        with self._worker:
            res = apply_profile(self.rigctl, self.inj, prof, actor,
                                op_builder=self.op_builder,
                                active_vfo_getter=self.active_vfo_getter,
                                xband_getter=self.xband_getter)
        return {"ok": res["ok"], "fatal": res["fatal"],
                "steps": res["steps"], "errors": res["errors"]}

    def cancel_revert(self, schedule_id):
        s = self.schedules.get(schedule_id)
        if not s or not s.get("revert_due"):
            return {"ok": False, "error": "no pending revert"}
        self.schedules.update_fields(schedule_id,
                                     {"revert_due": None, "last_baseline": None})
        return {"ok": True}

    def pending_reverts(self):
        out = []
        for sid, s in self.schedules.view().items():
            if s.get("revert_due"):
                out.append({"id": sid, "profile": s.get("profile"),
                            "revert_due": s["revert_due"],
                            "restores": ("named:" + s["revert"]["profile"])
                            if (s.get("revert") or {}).get("profile")
                            else "pre-apply baseline"})
        return out
