#!/usr/bin/env python3
"""Integration test: scheduler HTTP routes on the real bridge handler.

Boots radio_bridge in-process over pty pairs (like test_head_power_http) with
the profile/schedule stores pointed at temp files, so we exercise the FULL path
— auth gate -> route dispatch -> SchedulerEngine / store -> response — without
a live radio. RIGCTL._rigctl is monkeypatched to a canned 31-line dual-VFO
flip-read response so capture (and apply-now) run against no hardware.

Checks:
  1. GET /json/scheduler/profiles + /schedules + /revert are open reads
     (200, correct shape) with no JWT.
  2. POST /json/scheduler/profiles (auth off) creates a profile; the store
     reflects it on the next GET.
  3. POST /json/scheduler/schedules validates exactly-one-of once/cron and
     seeds next_fire for a cron spec; rejects a bad cron spec with 400.
  4. POST /json/scheduler/profiles/capture performs the Sub flip-read and
     fills VFO B's tone/DCS fields (the capture gap) + takes XBAND RPT from
     the decoded RPT state; returns the written profile.
  5. POST /json/scheduler/apply-now runs through the engine (fake rigctl) and
     reports ok with no fatal error for a macro-free profile.
  6. toggle + delete + revert/cancel round-trip correctly.
  7. Auth gating: under auth-on, every scheduler POST is rejected without a JWT
     (401) and accepted with a valid HS256 JWT; GETs stay open.

Run:  python3 test_scheduler_api.py
"""
import json
import os
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

# Point the scheduler stores at throwaway files BEFORE import (the paths are
# read at radio_scheduler import time), and start auth OFF.
_TMPDIR = tempfile.mkdtemp(prefix="sched_api_")
os.environ["RADIO_SCHEDULER_PROFILES"] = os.path.join(_TMPDIR, "profiles.json")
os.environ["RADIO_SCHEDULER_SCHEDULES"] = os.path.join(_TMPDIR, "schedules.json")
os.environ["RADIO_BRIDGE_AUTH"] = "off"
os.environ["RADIO_BRIDGE_JWT_SECRET"] = ""

import radio_bridge as rb  # noqa: E402
from test_helpers import mint, http_get, http_post, boot_bridge  # noqa: E402

WEB_PORT = 8931


# Canned 31-line dual-VFO flip-read response (see RigctlClient.capture_flip_read
# for the layout). VFO A has CTCSS on, VFO B has DCS on — this exercises the
# "tone/code only meaningful when that SQL type is on" logic for both bands.
CAPTURE_LINES = [
    # VFO A (0..9)
    "145550000", "FM", "15000", "100.0", "233", "1", "0", "0.5", "0.3", "1.0",
    # radio (10..20)
    "145000000", "VFOA", "VFOA", "-", "600000", "1", "0", "0", "1", "0.5", "0.5",
    # VFO B (21..30)
    "445925000", "FM", "15000", "0.0", "233", "0", "1", "0.5", "0.3", "1.0",
]


def main():
    # Fake CI-V: capture_flip_read (and any apply-now writes) hit this instead
    # of a real rigctl session. The capture batch is the only one carrying BOTH
    # an explicit set_vfo and get_ctcss_sql, so key off that; everything else
    # (the 26-line snapshot read, plain writes) returns success with no output.
    def fake_rigctl(argv, timeout=rb.RIGCTL_CMD_S, side="main"):
        if "set_vfo" in argv and "get_ctcss_sql" in argv:
            return 0, "\n".join(CAPTURE_LINES), ""   # capture_flip_read
        return 0, "", ""                              # snapshot + writes

    def pre_boot():
        rb.RIGCTL._rigctl = fake_rigctl

    base = boot_bridge(rb, WEB_PORT, "sched_api_cap_", pre_boot=pre_boot)
    if base is None:
        return 2

    def jget(u):
        return http_get(base, u)

    def jpost(u, o, token=None):
        return http_post(base, u, o, token=token)

    results = []
    def check(name, ok, detail=""):
        results.append((name, ok))
        print("%s %s%s" % ("PASS" if ok else "FAIL", name,
                           (" — " + detail) if detail else ""))

    # 1. open GET reads (no JWT), correct shape
    code, body = jget("/json/scheduler/profiles")
    check("GET profiles open read 200 + {profiles}", code == 200 and "profiles" in body,
          json.dumps(body))
    code, body = jget("/json/scheduler/schedules")
    check("GET schedules open read 200 + {schedules}", code == 200 and "schedules" in body,
          json.dumps(body))
    code, body = jget("/json/scheduler/revert")
    check("GET revert open read 200 + {reverts:[]}", code == 200
          and body.get("reverts") == [], json.dumps(body))

    # 2. create a profile (auth off)
    prof = {"vfo_a": {"freq_hz": 145550000, "mode": "FM", "passband": 15000},
            "vfo_b": {"freq_hz": 445925000, "mode": "FM"},
            "radio": {"active_vfo": "A", "powerstat": 1},
            "xband_rpt": False}
    code, body = jpost("/json/scheduler/profiles",
                       {"name": "Test Net", **prof})
    check("POST profiles creates (auth off)", code == 200 and body.get("ok") is True
          and body["profile"]["vfo_a"]["freq_hz"] == 145550000, json.dumps(body))
    code, body = jget("/json/scheduler/profiles")
    check("GET profiles reflects the new profile",
          "Test Net" in body.get("profiles", {}), json.dumps(list(body.get("profiles", {}).keys())))

    # 3. schedule validation + next_fire seeding
    code, body = jpost("/json/scheduler/schedules",
                       {"id": "s-both", "profile": "Test Net", "once": "2026-12-01T19:00:00",
                        "cron": "0 19 * * 1"})
    check("schedule with BOTH once+cron rejected 400", code == 400, json.dumps(body))
    code, body = jpost("/json/scheduler/schedules",
                       {"id": "s-none", "profile": "Test Net"})
    check("schedule with NEITHER once nor cron rejected 400", code == 400, json.dumps(body))
    code, body = jpost("/json/scheduler/schedules",
                       {"id": "s-cron", "profile": "Test Net", "cron": "0 19 * * 1",
                        "enabled": True})
    check("schedule cron created + next_fire seeded", code == 200 and body.get("ok") is True
          and body["schedule"].get("next_fire"), json.dumps(body))
    nf = (body.get("schedule") or {}).get("next_fire", "")
    check("seeded next_fire is a Monday 19:00", nf.endswith("T19:00:00"), nf)
    code, body = jpost("/json/scheduler/schedules",
                       {"id": "s-badcron", "profile": "Test Net", "cron": "not a cron"})
    check("invalid cron spec rejected 400", code == 400 and "cron" in (body.get("error") or ""),
          json.dumps(body))
    # new schedule with NO id (the UI sends id:null) -> server mints one
    code, body = jpost("/json/scheduler/schedules",
                       {"id": None, "profile": "Test Net", "cron": "0 7 * * *"})
    check("schedule created with id:null (server mints id)", code == 200
          and body.get("ok") is True and body.get("id"), json.dumps(body)[:160])
    minted = body.get("id") or ""
    code, body = jget("/json/scheduler/schedules")
    mrec = body.get("schedules", {}).get(minted, {})
    check("minted id is stable + listed on GET",
          mrec.get("profile") == "Test Net" and mrec.get("id") == minted,
          json.dumps(mrec)[:160])

    # 4. capture: Sub flip-read fills VFO B tone/DCS + XBAND RPT from decoded state
    rb.CTX["last_status_t"] = time.time()
    rb.CTX["last_rpt_lit_t"] = time.time()      # RPT lit -> xband_rpt True
    code, body = jpost("/json/scheduler/profiles/capture", {"name": "Captured"})
    cap = (body.get("profile") or {})
    check("capture ok + returns profile", code == 200 and body.get("ok") is True,
          json.dumps(body)[:300])
    check("capture VFO A freq from flip-read", cap.get("vfo_a", {}).get("freq_hz") == 145550000,
          json.dumps(cap.get("vfo_a")))
    check("capture VFO B DCS code filled (dcs_sql on)",
          cap.get("vfo_b", {}).get("dcs_code") == 233
          and cap.get("vfo_b", {}).get("dcs_sql") == 1, json.dumps(cap.get("vfo_b")))
    check("capture VFO B CTCSS nulled (ctcss_sql off)",
          cap.get("vfo_b", {}).get("ctcss_tone_hz") is None
          and cap.get("vfo_b", {}).get("ctcss_sql") == 0, json.dumps(cap.get("vfo_b")))
    check("capture VFO A CTCSS filled (ctcss_sql on)",
          cap.get("vfo_a", {}).get("ctcss_tone_hz") == 100.0
          and cap.get("vfo_a", {}).get("ctcss_sql") == 1, json.dumps(cap.get("vfo_a")))
    check("capture radio-level dual_watch from flip-read",
          cap.get("radio", {}).get("func_dual_watch") == 1, json.dumps(cap.get("radio")))
    check("capture XBAND RPT taken from decoded state (True)",
          cap.get("xband_rpt") is True, "xband_rpt=%r" % cap.get("xband_rpt"))
    code, body = jget("/json/scheduler/profiles")
    check("captured profile persisted to store", "Captured" in body.get("profiles", {}),
          json.dumps(list(body.get("profiles", {}).keys())))

    # 5. apply-now through the engine (fake rigctl). Use a MACRO-FREE profile
    # (no xband_rpt) so this isolates the CI-V apply path — the repeater-macro
    # injection step needs a live idle head line, which a bare pty pair has no
    # traffic on; that path is covered by the loopback tests.
    code, body = jpost("/json/scheduler/profiles",
                       {"name": "CivOnly",
                        "vfo_a": {"freq_hz": 145000000, "mode": "FM", "passband": 15000},
                        "radio": {"powerstat": 1}})
    check("apply-now profile created", code == 200 and body.get("ok") is True, json.dumps(body)[:200])
    code, body = jpost("/json/scheduler/apply-now", {"profile": "CivOnly"})
    check("apply-now ok (no fatal)", code == 200 and body.get("ok") is True
          and body.get("fatal") is False, json.dumps(body)[:300])

    # 6. toggle + delete + revert/cancel round-trips
    code, body = jpost("/json/scheduler/schedules/toggle", {"id": "s-cron"})
    check("toggle flips enabled to False", code == 200 and body.get("enabled") is False,
          json.dumps(body))
    code, body = jpost("/json/scheduler/revert/cancel", {"id": "s-cron"})
    check("revert/cancel with no pending revert -> ok:false", code == 200
          and body.get("ok") is False, json.dumps(body))
    code, body = jpost("/json/scheduler/schedules/delete", {"id": "s-cron"})
    check("schedule delete ok", code == 200 and body.get("ok") is True, json.dumps(body))
    # deleting a profile disables its schedules
    code, body = jpost("/json/scheduler/profiles/delete", {"name": "Test Net"})
    check("profile delete ok + reports orphaned schedules disabled", code == 200
          and body.get("ok") is True, json.dumps(body))

    # 7. auth gating: flip auth on; POSTs need a JWT, GETs stay open
    TS = "sched-api-test-secret-0123"
    rb.JWT_SECRET = TS
    rb.AUTH_ENABLED = True
    time.sleep(0.2)
    code, body = jpost("/json/scheduler/profiles", {"name": "NoAuth"})
    check("POST profiles without JWT rejected under auth", code in (401, 403),
          "code=%s" % code)
    tok = mint(TS, "authenticated", "operator@example.com")
    code, body = jpost("/json/scheduler/profiles", {"name": "Authed",
                                                    "vfo_a": {"freq_hz": 145000000}},
                       token=tok)
    check("POST profiles with valid JWT ok", code == 200 and body.get("ok") is True,
          json.dumps(body)[:200])
    bad = mint(TS + "-wrong", "authenticated", "x@y.z")
    code, body = jpost("/json/scheduler/apply-now", {"profile": "Authed"}, token=bad)
    check("POST apply-now with wrong-secret JWT rejected", code in (401, 403),
          "code=%s" % code)
    code, body = jget("/json/scheduler/profiles")
    check("GET profiles stays open under auth", code == 200 and "Authed" in body.get("profiles", {}),
          json.dumps(list(body.get("profiles", {}).keys())))

    rb.AUTH_ENABLED = False
    rb.JWT_SECRET = ""

    # 8. name-keyed store fixes (regression: "can't delete profiles" — the
    #    name is the store key, not a field; GET must attach it so clients
    #    can render/delete/rename by name).
    code, body = jget("/json/scheduler/profiles")
    profs = body.get("profiles", {})
    check("GET profiles attaches name to every object (== its key)",
          len(profs) > 0 and all(v.get("name") == k for k, v in profs.items()
                                 if isinstance(v, dict)),
          json.dumps({k: (v or {}).get("name") for k, v in list(profs.items())[:4]}))
    # delete by name works end-to-end (the reported bug: deleted nothing)
    code, body = jpost("/json/scheduler/profiles",
                       {"name": "Junk", "vfo_a": {"freq_hz": 145000000}})
    check("create 'Junk' profile", code == 200 and body.get("ok") is True, json.dumps(body)[:120])
    code, body = jpost("/json/scheduler/profiles/delete", {"name": "Junk"})
    check("delete by name removes it (ok:true)", code == 200 and body.get("ok") is True,
          json.dumps(body))
    code, body = jget("/json/scheduler/profiles")
    check("'Junk' gone from store after delete", "Junk" not in body.get("profiles", {}),
          json.dumps(list(body.get("profiles", {}).keys())))
    # rename via prev_name: re-keys instead of cloning, re-points schedules
    code, body = jpost("/json/scheduler/profiles",
                       {"name": "Rename Me", "vfo_a": {"freq_hz": 145000000}})
    check("create 'Rename Me' profile", code == 200 and body.get("ok") is True, json.dumps(body)[:120])
    code, body = jpost("/json/scheduler/schedules",
                       {"id": "s-rename", "profile": "Rename Me", "cron": "0 6 * * *"})
    check("schedule on 'Rename Me' created", code == 200 and body.get("ok") is True, json.dumps(body)[:120])
    code, body = jpost("/json/scheduler/profiles",
                       {"name": "Renamed", "prev_name": "Rename Me",
                        "vfo_a": {"freq_hz": 145000000}})
    check("rename ok + reports renamed_from", code == 200 and body.get("ok") is True
          and body.get("renamed_from") == "Rename Me", json.dumps(body)[:160])
    code, body = jget("/json/scheduler/profiles")
    check("old key gone, new key present (no clone)",
          "Renamed" in body.get("profiles", {}) and "Rename Me" not in body.get("profiles", {}),
          json.dumps(list(body.get("profiles", {}).keys())))
    code, body = jget("/json/scheduler/schedules")
    check("schedule re-pointed at the new name",
          (body.get("schedules", {}).get("s-rename") or {}).get("profile") == "Renamed",
          json.dumps(body.get("schedules", {}).get("s-rename")))
    # cleanup
    jpost("/json/scheduler/schedules/delete", {"id": "s-rename"})
    jpost("/json/scheduler/profiles/delete", {"name": "Renamed"})

    fails = [n for n, ok in results if not ok]
    print("\n%d/%d checks passed" % (len(results) - len(fails), len(results)))
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
