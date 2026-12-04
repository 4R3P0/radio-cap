#!/usr/bin/env python3
"""Unit tests for radio_scheduler.py.

Run:  python3 test_scheduler.py -v
No hardware, no radio_bridge import — the engine is driven with a fake
RIGCTL / INJ and an injectable clock.
"""
import os
import tempfile
import unittest
from datetime import datetime

import radio_scheduler as rs


# ---------------------------------------------------------------------------
# fakes
# ---------------------------------------------------------------------------
class FakeRigctl(object):
    def __init__(self, state=None, fail_ops=(), fail_macros=()):
        self.auto_poll = True
        self.poll_log = []
        self.writes = []          # (op, args) or ("argv", [...])
        self.fail_ops = set(fail_ops)
        self.fail_macros = set(fail_macros)
        self._state = state or {}

    def write(self, op, args):
        self.writes.append((op, dict(args)))
        if op in self.fail_ops:
            return False, {"msg": "simulated failure for %s" % op}
        return True, {"msg": ""}

    def write_argv(self, argv):
        self.writes.append(("argv", list(argv)))
        # a sub-batch fails if any of its inner ops is in fail_ops
        inner = [a for a in argv if a not in ("set_vfo", "Sub", "Main")]
        if any(x in self.fail_ops for x in inner):
            return False, {"msg": "simulated sub-batch failure"}
        return True, {"msg": ""}

    def set_auto_poll(self, on, actor_op=None):
        self.auto_poll = bool(on)
        self.poll_log.append(bool(on))

    def wait_idle(self):
        pass

    def snapshot(self, force=False):
        return {"state": dict(self._state), "live": True}


class FakeInj(object):
    def __init__(self, fail_macros=()):
        self.played = []
        self.fail_macros = set(fail_macros)

    def play_macro(self, name):
        self.played.append(name)
        if name in self.fail_macros:
            return False, "head line dead (simulated)"
        return True, None


def make_op_builder():
    """A minimal RIG_OP-shaped builder covering every op compile_apply emits."""
    def b_freq(a):   return ["f", str(a["freq_hz"])]
    def b_mode(a):   return ["m", a["mode"], "w", str(a.get("passband") or 5000)]
    def b_tone(a):   return ["t", str(int(a["hz"]))]
    def b_dcs(a):    return ["d", str(a["code"])]
    def b_ctsql(a):  return ["T", "1" if a["hz"] else "0"]
    def b_dcssql(a): return ["D", "1" if a["code"] else "0"]
    def b_level(a):  return ["L", a["level"], str(int(a["value"]))]
    def b_vfo(a):    return ["V", a["vfo"]]
    def b_pwr(a):    return ["p", "1" if a["on"] else "0"]
    def b_split(a):  return ["F", str(a["freq_hz"])]
    def b_rsh(a):    return ["R", a["shift"]]
    def b_roff(a):   return ["O", str(a["hz"])]
    def b_func(a):   return ["F", a["func"], "1" if a["on"] else "0"]
    return {"freq": b_freq, "mode": b_mode, "ctcss_tone": b_tone,
            "dcs_code": b_dcs, "ctcss_sql": b_ctsql, "dcs_sql": b_dcssql,
            "level": b_level, "vfo": b_vfo, "powerstat": b_pwr,
            "split_freq": b_split, "rptr_shift": b_rsh, "rptr_offs": b_roff,
            "func": b_func}


class FakeClock(object):
    def __init__(self, start="2026-11-30T14:00:00"):
        self.dt = datetime.strptime(start, "%Y-%m-%dT%H:%M:%S")

    def __call__(self):
        return self.dt.timestamp()

    def advance(self, minutes=0, seconds=0):
        from datetime import timedelta
        self.dt += timedelta(minutes=minutes, seconds=seconds)


def tmp_store(cls, **kw):
    d = tempfile.mkdtemp()
    path = os.path.join(d, "x.json")
    return cls(path=path), path


SAMPLE_STATE = {
    "freq": "145500000", "mode": "FM", "width": "5000",
    "ctcss_tone": "100.0", "dcs_code": "023", "tsql": "1", "csql": "0",
    "dsql": "0", "af": "10", "sql": "5", "rfpower": "8",
    "sub_freq": "146520000", "sub_mode": "FM", "sub_width": "5000",
    "sub_af": "9", "sub_sql": "5", "sub_rfpower": "7",
    "powerstat": "1", "split_freq": "", "rptr_shift": "0", "rptr_offs": "-600000",
    "vox": "1", "tone": "0", "dual_watch": "0", "micgain": "4", "vfoxgain": "3",
}


# ---------------------------------------------------------------------------
# cron
# ---------------------------------------------------------------------------
class TestCron(unittest.TestCase):
    def test_star_step(self):
        self.assertTrue(rs.cron_matches("*/30 * * * *", datetime(2026, 11, 30, 14, 0)))
        self.assertTrue(rs.cron_matches("*/30 * * * *", datetime(2026, 11, 30, 14, 30)))
        self.assertFalse(rs.cron_matches("*/30 * * * *", datetime(2026, 11, 30, 14, 15)))

    def test_specific(self):
        self.assertTrue(rs.cron_matches("0 6 * * *", datetime(2026, 11, 30, 6, 0)))
        self.assertFalse(rs.cron_matches("0 6 * * *", datetime(2026, 11, 30, 6, 1)))

    def test_weekday_range(self):
        # 2026-11-30 is Monday; 2026-12-05 is Saturday.
        self.assertTrue(rs.cron_matches("0 9 * * 1-5", datetime(2026, 11, 30, 9, 0)))
        self.assertFalse(rs.cron_matches("0 9 * * 1-5", datetime(2026, 12, 5, 9, 0)))

    def test_dow_sunday_7(self):
        # 2026-12-06 is Sunday; both 0 and 7 mean Sunday.
        self.assertTrue(rs.cron_matches("0 0 * * 0", datetime(2026, 12, 6, 0, 0)))
        self.assertTrue(rs.cron_matches("0 0 * * 7", datetime(2026, 12, 6, 0, 0)))

    def test_dom(self):
        self.assertTrue(rs.cron_matches("0 0 1 * *", datetime(2026, 12, 1, 0, 0)))
        self.assertFalse(rs.cron_matches("0 0 1 * *", datetime(2026, 12, 2, 0, 0)))

    def test_dom_dow_or_rule(self):
        # dom=15 OR dow=Mon. 2026-01-15 is Thursday (dom hit), 2026-11-30 Mon (dow hit).
        self.assertTrue(rs.cron_matches("0 0 15 * 1", datetime(2026, 1, 15, 0, 0)))
        self.assertTrue(rs.cron_matches("0 0 15 * 1", datetime(2026, 11, 30, 0, 0)))
        # neither: 2026-02-14 (Sat, not 15th)
        self.assertFalse(rs.cron_matches("0 0 15 * 1", datetime(2026, 2, 14, 0, 0)))

    def test_bad_spec_never_matches(self):
        self.assertFalse(rs.cron_matches("not a spec", datetime(2026, 1, 1, 0, 0)))
        self.assertFalse(rs.cron_matches("* * * * * *", datetime(2026, 1, 1, 0, 0)))

    def test_next_fire_next_day(self):
        self.assertEqual(rs.next_cron_fire("0 6 * * *", datetime(2026, 11, 30, 14, 5)),
                         datetime(2026, 12, 1, 6, 0))

    def test_next_fire_same_day(self):
        self.assertEqual(rs.next_cron_fire("*/30 * * * *", datetime(2026, 11, 30, 14, 1)),
                         datetime(2026, 11, 30, 14, 30))

    def test_next_fire_strictly_after(self):
        # at exactly 14:00 the next */30 fire is 14:30 (strictly after)
        self.assertEqual(rs.next_cron_fire("*/30 * * * *", datetime(2026, 11, 30, 14, 0)),
                         datetime(2026, 11, 30, 14, 30))

    def test_next_fire_bad_spec_none(self):
        self.assertIsNone(rs.next_cron_fire("bad", datetime(2026, 1, 1)))


# ---------------------------------------------------------------------------
# compile_apply
# ---------------------------------------------------------------------------
class TestCompile(unittest.TestCase):
    def test_ordering_xpt_on_last(self):
        prof = {"xband_rpt": True,
                "vfo_a": {"freq_hz": 145500000, "mode": "FM", "passband": 5000,
                          "ctcss_tone_hz": 100.0, "ctcss_sql": 1},
                "vfo_b": {"freq_hz": 146520000, "mode": "FM"},
                "radio": {"active_vfo": "B", "powerstat": 1, "func_vox": 1}}
        steps = rs.compile_apply(prof)
        self.assertEqual((steps[0]["kind"], steps[0]["vfo"]), ("select", "Main"))
        self.assertEqual(steps[-1], {"kind": "macro", "name": "XBAND RPT ON"})
        self.assertEqual(sum(1 for s in steps if s["kind"] == "civ_sub_batch"), 1)
        # active B -> final select Sub
        selects = [s["vfo"] for s in steps if s["kind"] == "select"]
        self.assertEqual(selects[-1], "Sub")

    def test_xpt_off_first(self):
        steps = rs.compile_apply({"xband_rpt": False, "vfo_a": {"freq_hz": 100}})
        self.assertEqual(steps[0], {"kind": "macro", "name": "XBAND RPT OFF"})

    def test_no_xpt_no_macro(self):
        steps = rs.compile_apply({"xband_rpt": None, "vfo_a": {"freq_hz": 100}})
        self.assertEqual([s for s in steps if s["kind"] == "macro"], [])

    def test_null_fields_produce_no_steps(self):
        prof = {"vfo_a": {"freq_hz": 145500000, "mode": None, "ctcss_tone_hz": None,
                          "dcs_code": None, "af": None},
                "radio": {}}
        steps = rs.compile_apply(prof)
        civs = [s["op"] for s in steps if s["kind"] == "civ"]
        self.assertEqual(civs, ["freq"])   # only freq survived

    def test_extra_macros_before_xpt_on(self):
        steps = rs.compile_apply({"xband_rpt": True, "macros": ["SCAN"]})
        kinds = [(s["kind"], s.get("name")) for s in steps]
        self.assertEqual(kinds[-2], ("macro", "SCAN"))
        self.assertEqual(kinds[-1], ("macro", "XBAND RPT ON"))

    def test_empty_profile(self):
        self.assertEqual(rs.compile_apply({}), [])


# ---------------------------------------------------------------------------
# snapshot_to_profile
# ---------------------------------------------------------------------------
class TestSnapshotToProfile(unittest.TestCase):
    def test_maps_fields(self):
        p = rs.snapshot_to_profile(SAMPLE_STATE, active_vfo="A", xband_rpt=False)
        a = p["vfo_a"]
        self.assertEqual(a["freq_hz"], 145500000)
        self.assertEqual(a["mode"], "FM")
        self.assertEqual(a["ctcss_tone_hz"], 100.0)   # tsql on -> tone captured
        self.assertEqual(a["ctcss_sql"], 1)
        self.assertEqual(p["radio"]["active_vfo"], "A")
        self.assertEqual(p["xband_rpt"], False)
        # sub freq present, but tone is the documented baseline gap (null)
        self.assertEqual(p["vfo_b"]["freq_hz"], 146520000)
        self.assertIsNone(p["vfo_b"]["ctcss_tone_hz"])

    def test_tone_off_drops_tone_value(self):
        st = dict(SAMPLE_STATE); st["tsql"] = "0"
        p = rs.snapshot_to_profile(st, active_vfo="A")
        self.assertIsNone(p["vfo_a"]["ctcss_tone_hz"])
        self.assertEqual(p["vfo_a"]["ctcss_sql"], 0)


# ---------------------------------------------------------------------------
# atomic JSON store
# ---------------------------------------------------------------------------
class TestJsonStore(unittest.TestCase):
    def test_upsert_persists_and_reloads(self):
        st, path = tmp_store(rs.ProfileStore)
        st.upsert("net", {"vfo_a": {"freq_hz": 1}})
        reloaded = rs.ProfileStore(path=path)
        self.assertEqual(reloaded.get("net"), {"vfo_a": {"freq_hz": 1}})

    def test_corrupt_file_yields_empty(self):
        st, path = tmp_store(rs.ScheduleStore)
        with open(path, "w") as f:
            f.write("{ this is not json ]")
        fresh = rs.ScheduleStore(path=path)
        self.assertEqual(fresh.view(), {})

    def test_missing_file_yields_empty(self):
        st, _ = tmp_store(rs.ProfileStore)
        self.assertEqual(st.view(), {})

    def test_update_fields_merges(self):
        st, _ = tmp_store(rs.ScheduleStore)
        st.upsert("s1", {"enabled": True, "profile": "net"})
        st.update_fields("s1", {"last_fired": "2026-11-30T14:00:00"})
        got = st.get("s1")
        self.assertEqual(got["profile"], "net")          # preserved
        self.assertEqual(got["last_fired"], "2026-11-30T14:00:00")

    def test_delete(self):
        st, _ = tmp_store(rs.ProfileStore)
        st.upsert("a", {})
        self.assertTrue(st.delete("a"))
        self.assertFalse(st.delete("a"))


# ---------------------------------------------------------------------------
# apply_profile (the shared path)
# ---------------------------------------------------------------------------
class TestApplyProfile(unittest.TestCase):
    def _engine(self, **kw):
        return rs.apply_profile(FakeRigctl(state=SAMPLE_STATE), FakeInj(),
                                kw.pop("profile", {}), "scheduler:t",
                                op_builder=make_op_builder())

    def test_happy_path_parks_poll(self):
        rig = FakeRigctl(state=SAMPLE_STATE)
        inj = FakeInj()
        prof = {"xband_rpt": True,
                "vfo_a": {"freq_hz": 145500000, "mode": "FM", "passband": 5000},
                "radio": {"active_vfo": "A"}}
        res = rs.apply_profile(rig, inj, prof, "scheduler:t", op_builder=make_op_builder())
        self.assertTrue(res["ok"])
        self.assertFalse(res["fatal"])
        # poll parked then restored
        self.assertEqual(rig.poll_log, [False, True])
        self.assertEqual(inj.played, ["XBAND RPT ON"])
        # baseline captured
        self.assertIsNotNone(res["baseline"])
        self.assertEqual(res["baseline"]["vfo_a"]["freq_hz"], 145500000)

    def test_civ_failure_nonfatal_continues(self):
        rig = FakeRigctl(state=SAMPLE_STATE, fail_ops={"freq"})
        inj = FakeInj()
        prof = {"vfo_a": {"freq_hz": 1, "mode": "FM", "passband": 5000},
                "radio": {}}
        res = rs.apply_profile(rig, inj, prof, "a", op_builder=make_op_builder())
        self.assertFalse(res["ok"])          # had an error
        self.assertFalse(res["fatal"])       # but not fatal
        self.assertTrue(any(e["op"] == "freq" for e in res["errors"]))
        # mode still applied after the freq failure
        self.assertTrue(("mode", {"mode": "FM", "passband": 5000}) in rig.writes)

    def test_macro_failure_fatal_stops(self):
        rig = FakeRigctl(state=SAMPLE_STATE)
        inj = FakeInj(fail_macros={"XBAND RPT ON"})
        prof = {"xband_rpt": True, "vfo_a": {"freq_hz": 1},
                "radio": {"active_vfo": "A"}}
        res = rs.apply_profile(rig, inj, prof, "a", op_builder=make_op_builder())
        self.assertTrue(res["fatal"])
        self.assertFalse(res["ok"])
        # a macro failure aborts; nothing after it (there is nothing after XPT ON)

    def test_xpt_off_macro_fatal_skips_civ(self):
        rig = FakeRigctl(state=SAMPLE_STATE)
        inj = FakeInj(fail_macros={"XBAND RPT OFF"})
        prof = {"xband_rpt": False, "vfo_a": {"freq_hz": 1}}
        res = rs.apply_profile(rig, inj, prof, "a", op_builder=make_op_builder())
        self.assertTrue(res["fatal"])
        # the freq write must NOT have run (macro failed first)
        self.assertFalse(any(w[0] == "freq" for w in rig.writes))

    def test_poll_restored_even_on_fatal(self):
        rig = FakeRigctl(state=SAMPLE_STATE)
        inj = FakeInj(fail_macros={"XBAND RPT ON"})
        prof = {"xband_rpt": True, "vfo_a": {"freq_hz": 1}}
        rs.apply_profile(rig, inj, prof, "a", op_builder=make_op_builder())
        self.assertEqual(rig.poll_log[-1], True)   # restored in finally

    def test_poll_not_touched_when_off(self):
        rig = FakeRigctl(state=SAMPLE_STATE); rig.auto_poll = False
        rs.apply_profile(rig, FakeInj(), {"vfo_a": {"freq_hz": 1}}, "a",
                         op_builder=make_op_builder())
        self.assertEqual(rig.poll_log, [])          # never touched the gate


# ---------------------------------------------------------------------------
# engine (fake clock)
# ---------------------------------------------------------------------------
class TestEngine(unittest.TestCase):
    def _mk(self, schedules=None, profiles=None, clock=None, **kw):
        profs, _ = tmp_store(rs.ProfileStore)
        for k, v in (profiles or {}).items():
            profs.upsert(k, v)
        scheds, _ = tmp_store(rs.ScheduleStore)
        for k, v in (schedules or {}).items():
            scheds.upsert(k, v)
        rig = FakeRigctl(state=SAMPLE_STATE)
        inj = FakeInj()
        clk = clock or FakeClock()
        eng = rs.SchedulerEngine(rig, inj, profs, scheds,
                                 op_builder=make_op_builder(), now_fn=clk)
        return eng, rig, inj, profs, scheds, clk

    def test_once_fires_then_disables(self):
        eng, rig, inj, profs, scheds, clk = self._mk(
            profiles={"net": {"vfo_a": {"freq_hz": 1}}},
            schedules={"t1": {"enabled": True, "once": "2026-11-30T14:05:00",
                              "profile": "net"}})
        self.assertFalse(eng._is_due(scheds.get("t1"), clk.dt))
        clk.advance(minutes=5)
        eng._tick()
        s = scheds.get("t1")
        self.assertEqual(s["last_fired"], "2026-11-30T14:05:00")
        self.assertFalse(s["enabled"])             # one-shot disabled after fire
        self.assertTrue(any(w[0] == "freq" for w in rig.writes))

    def test_once_already_fired_does_not_refire(self):
        eng, rig, inj, profs, scheds, clk = self._mk(
            profiles={"net": {"vfo_a": {"freq_hz": 1}}},
            schedules={"t1": {"enabled": True, "once": "2026-11-30T14:05:00",
                              "profile": "net", "last_fired": "2026-11-30T14:05:00"}})
        clk.advance(minutes=30)
        eng._tick()
        self.assertEqual(len([w for w in rig.writes if w[0] == "freq"]), 0)

    def test_cron_fires_and_advances(self):
        # cron fires at :05 each hour; start at 14:00 -> next_fire 14:05
        eng, rig, inj, profs, scheds, clk = self._mk(
            profiles={"net": {"vfo_a": {"freq_hz": 1}}},
            schedules={"c1": {"enabled": True, "cron": "5 * * * *", "profile": "net"}})
        # bootstrap next_fire
        eng._tick()
        self.assertEqual(scheds.get("c1")["next_fire"], "2026-11-30T14:05:00")
        clk.advance(minutes=5)          # now 14:05 -> due
        eng._tick()
        s = scheds.get("c1")
        self.assertEqual(s["last_fired"], "2026-11-30T14:05:00")
        self.assertEqual(s["next_fire"], "2026-11-30T15:05:00")   # advanced

    def test_revert_arms_and_fires(self):
        eng, rig, inj, profs, scheds, clk = self._mk(
            profiles={"net": {"vfo_a": {"freq_hz": 200000000}}},
            schedules={"t1": {"enabled": True, "once": "2026-11-30T14:05:00",
                              "profile": "net", "revert": {"after_min": 10}}})
        clk.advance(minutes=5)
        eng._tick()                     # fire net at 14:05, arm revert due 14:15
        s = scheds.get("t1")
        self.assertEqual(s["revert_due"], "2026-11-30T14:15:00")
        self.assertIsNotNone(s["last_baseline"])
        n_before = len([w for w in rig.writes if w[0] == "freq"])
        clk.advance(minutes=10)         # 14:15 -> revert due
        eng._tick()
        s = scheds.get("t1")
        self.assertIsNone(s["revert_due"])             # cleared after revert
        self.assertIsNotNone(s.get("last_revert"))
        n_after = len([w for w in rig.writes if w[0] == "freq"])
        self.assertGreater(n_after, n_before)          # revert wrote freq again

    def test_revert_named_profile(self):
        eng, rig, inj, profs, scheds, clk = self._mk(
            profiles={"net": {"vfo_a": {"freq_hz": 200000000}},
                      "home": {"vfo_a": {"freq_hz": 145500000}}},
            schedules={"t1": {"enabled": True, "once": "2026-11-30T14:05:00",
                              "profile": "net",
                              "revert": {"after_min": 5, "profile": "home"}}})
        clk.advance(minutes=5)
        eng._tick()
        clk.advance(minutes=5)
        eng._tick()
        # the revert applied the named 'home' profile -> freq 145500000 written
        self.assertTrue(any(w[0] == "freq" and w[1].get("freq_hz") == 145500000
                            for w in rig.writes))

    def test_cancel_revert(self):
        eng, rig, inj, profs, scheds, clk = self._mk(
            profiles={"net": {"vfo_a": {"freq_hz": 2}}},
            schedules={"t1": {"enabled": True, "once": "2026-11-30T14:05:00",
                              "profile": "net", "revert": {"after_min": 10}}})
        clk.advance(minutes=5)
        eng._tick()
        self.assertTrue(eng.cancel_revert("t1")["ok"])
        self.assertIsNone(scheds.get("t1")["revert_due"])
        clk.advance(minutes=10)
        n = len([w for w in rig.writes if w[0] == "freq"])
        eng._tick()
        self.assertEqual(len([w for w in rig.writes if w[0] == "freq"]), n)  # no revert

    def test_failed_fire_arms_nothing(self):
        eng, rig, inj, profs, scheds, clk = self._mk(
            profiles={"net": {"vfo_a": {"freq_hz": 1}}},
            schedules={"t1": {"enabled": True, "once": "2026-11-30T14:05:00",
                              "profile": "net", "revert": {"after_min": 10}}})
        rig.fail_ops.add("freq")        # make the fire fail
        clk.advance(minutes=5)
        eng._tick()
        s = scheds.get("t1")
        self.assertFalse(s["last_result"]["ok"])
        self.assertIsNone(s.get("revert_due"))       # nothing armed

    def test_orphaned_schedule_disabled(self):
        eng, rig, inj, profs, scheds, clk = self._mk(
            profiles={},   # no 'net' profile
            schedules={"t1": {"enabled": True, "once": "2026-11-30T14:05:00",
                              "profile": "net"}})
        clk.advance(minutes=5)
        eng._tick()
        self.assertFalse(scheds.get("t1")["enabled"])

    def test_apply_now(self):
        eng, rig, inj, profs, scheds, clk = self._mk(
            profiles={"net": {"vfo_a": {"freq_hz": 42}}},
            schedules={})
        res = eng.apply_now(profile_name="net")
        self.assertTrue(res["ok"])
        self.assertTrue(any(w[0] == "freq" and w[1].get("freq_hz") == 42
                            for w in rig.writes))

    def test_apply_now_unknown_profile(self):
        eng, *_ = self._mk(profiles={}, schedules={})
        self.assertFalse(eng.apply_now(profile_name="nope")["ok"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
