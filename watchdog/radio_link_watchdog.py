#!/usr/bin/env python3
"""
radio-link-watchdog — deterministic watchdog for the ID-5100 base/head USB link.

WHAT IT WATCHES
  The CP210x EPROTO wedge (kernel logs "failed to get comm status: -121")
  in which /json/state still reports ports.base_up=true while every frame
  on the base adapter silently dies — the failure that makes web-chip
  macros "break" while passive mirroring looks fine.

SIGNAL (the base's *activity* is NOT constant: an idle/RPT radio emits
  ~24 B/s, an actively-used VFO far more — so "high rate" is not required for
  health, and "rate below the active number" is not a fault. Only a DARK base
  is a link fault; a FLAPPING base is degraded hardware that needs a human):
  WEDGE  (dead serial side, auto-fix)   = base_rx < BASE_RX_DEAD_BPS (=12,
           under the 24 B/s idle floor) sustained FAIL_WINDOW_S while
           head_rx > HEAD_RX_ON_BPS (head still polling at 40 B/s => the base
           unit is powered, its serial side is simply not delivering). This is
           the "web macros break" failure: ports.base_up=true but the base
           serial is dark.
  MARGINAL (flapping hardware, ADVISORY, no fix ladder) = link is passing
           (base_rx >= 12) but the kernel ring shows a PATTERN of base-side
           `cp210x ttyUSBx: failed to get comm status: -121` (>=3 in
           MARGINAL_WINDOW_S) and/or unplanned base re-enumeration. A single
           sporadic -121 is normal wear and does not alert. Restart/re-plug
           does not cure a marginal cable, so this only surfaces a
           "reseat/swap base USB cable or adapter" advisory (MARGINAL_COOLDOWN_S
           between repeats).
  RADIO-OFF = both < HEAD_RX_ON_BPS for OFF_WINDOW_S  -> silent, no fault.
  BRIDGE-DOWN = /json/state itself unreachable  -> L1-first ladder.

FAULT CLASSIFICATION (answers "enumeration or cable?" for every event)
  On wedge confirmation the kernel ring is inspected for events since the
  failure began:
    new `failed to get comm status: -121` on the cp210x leaves  -> "eprotocable-flap"
    `new device` / `reset` / `disconnect` on the adapter leaves -> "re-enumeration"
    both/none -> labelled accordingly (both = flap with re-sniff).

REMEDIES (only on confirmed wedge; each verified by the signal itself)
  L1: sudo -n systemctl restart radio-bridge        (fresh fds)
  L2: base-adapter soft re-plug: `sudo` authorized 0/1 toggle on
       /sys/bus/usb/devices/<base_leaf>/authorized (this kernel exposes no
       reset file and usbreset BBB/DDD has no devfs node; the toggle yields a
       genuine disconnect->detect->attach->authorize cycle, verified in dmesg).
       The bridge is stopped first and restarted after — every exit path of
       do_usb_reset() restores the bridge (hard invariant: L2 must never leave
       radio-bridge down).
       TOPOLOGY-AWARE: L2 only applies when the base role is a USB CP210x.
       When the bridge pins RADIO_BRIDGE_BASE_DEVICE (native UART, e.g.
       /dev/ttyAMA0) there is no USB leaf to re-plug — the ladder is [L1]
       only and the breaker fires after a failed L1 with a UART-specific
       physical-fault message.
  BREAKER: per incident the ladder runs its levels (one each, VERIFY_S apart).
  If the link is still down after the ladder, the breaker trips: auto-fix
  stops, "physical fault suspected" alert fires, and it re-arms after
  BREAKER_HOLD_S (or immediately on recovery); a brand-new incident always
  restarts at L1.

STATE (persisted to STATE_FILE so restarts don't reset the breaker)
  {mode, wedge_since, fixes:[epoch], fixes_hour_start, tripped,
   tripped_at, last_fix:{level,at,ok}, events:[… 100 last alerts]}

ALERTS (one JSON object per line in ALERT_LOG + journal)
  link-wedge        {"classification":…, "base_rx":…, "head_rx":…}
  fix-attempted     {"level":1|2, "action":…, "ok":…, "detail":…}
  link-recovered    {"downtime_s":…, "fix_used":"L1|L2|none"}
  link-breaker      {"fixes_in_window":N, "detail":"physical fault suspected — reseat/swap base USB cable or adapter"}
  mode-change       {"from":"ok","to":"radio-off"} / {"to":"ok"}
"""
import json, os, re, time, fcntl, subprocess, urllib.request, urllib.error, urllib.parse

# ------------------------------ config ---------------------------------
# Repo root = the directory holding the parent of this watchdog/ package,
# derived from __file__ so the unit is location-agnostic (works under any
# user and any clone dir name). Runtime artifacts (watchdog_state.json,
# watchdog_alerts.jsonl, .watchdog.lock, watchdog_notify.json) live in the
# repo root next to port_roles.json and are git-ignored.
BASE_DIR    = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BRIDGE_URL  = "http://127.0.0.1:8891"
BRIDGE_UNIT = "radio-bridge"
ROLE_FILE   = os.path.join(BASE_DIR, "port_roles.json")

SAMPLE_S        = 10.0   # how often /json/state is read
BASE_RX_DEAD_BPS = 12.0  # wedge threshold: base must be DARK. Idle baseline is
                         # ~24 B/s (RPT, no VFO active); actively-used VFO is
                         # 180-540 B/s. 12 sits well under the idle floor: a
                         # healthy-but-idle radio never trips, a dead serial
                         # side (0-5 B/s) always does.
HEAD_RX_ON_BPS    = 15.0 # head polls 40 B/s at 10 Hz when powered; 15 covers dips
FAIL_WINDOW_S     = 45.0 # sustained below-threshold before wedge is declared
VERIFY_S          = 60.0 # after a fix this long of healthy base traffic = recovered
OFF_WINDOW_S      = 300.0# both directions quiet this long = "radio off" (no fault)
# LADDER_LEN: fixes per incident before the breaker trips (L1 + L2)
LADDER_LEN       = 2
BREAKER_HOLD_S     = 1800.0
# MARGINAL (flapping-hardware) advisory: kernel -121 PATTERN on the base leaf
# while the link still passes. A single sporadic -121 is normal wear.
MARGINAL_WINDOW_S   = 600.0  # look-back window for the pattern
MARGINAL_MIN_EPROTO = 3      # >= this many base -121 in the window => advisory
MARGINAL_REENUM     = 3      # ...or >= this many spontaneous base re-enum events
                             # (3, not 1: a single disconnect may be the user
                             #  re-plugging, and our own L2 re-plug logs 2-3)
MARGINAL_COOLDOWN_S = 900.0  # no repeat advisory within this long
MARGINAL_SUPPRESS_AFTER_L2 = 600.0  # L2's own re-enum log lines are not a fault
MARGINAL_SCAN_PERIOD_S = 60.0# how often to refresh the kernel-ring scan
DMESG_SCAN_LINES   = 3000

STATE_FILE = os.path.join(BASE_DIR, "watchdog_state.json")
ALERT_LOG  = os.path.join(BASE_DIR, "watchdog_alerts.jsonl")
LOCK_FILE  = os.path.join(BASE_DIR, ".watchdog.lock")

log = lambda *a: print(time.strftime("%Y-%m-%dT%H:%M:%S"), *a, flush=True)

# ------------------------------ state ----------------------------------
DEFAULT = {"mode": "ok", "wedge_since": 0.0, "below_since": 0.0,
           "off_since": 0.0, "http_since": 0.0, "fix_seq": 0, "fixes": [],
           "tripped": False, "tripped_at": 0.0, "last_marginal_at": 0.0,
           "last_marginal_scan": 0.0,
           "last_fix": None, "events": []}

def load_state():
    try:
        with open(STATE_FILE) as f:
            return dict(DEFAULT, **json.load(f))
    except Exception:
        return dict(DEFAULT)

def save_state(st):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f)
        os.fchmod(f.fileno(), 0o600)
    os.replace(tmp, STATE_FILE)

def alert(st, name, **detail):
    rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "epoch": int(time.time()),
           "alert": name}
    rec.update(detail)
    log("ALERT:", json.dumps(rec))
    try:
        with open(ALERT_LOG, "a") as f:
            f.write(json.dumps(rec) + "\n")
    except OSError:
        pass
    if name in MATRIX_NOTIFY_NAMES:
        last = st.get("last_notify") or {}
        if rec["epoch"] - last.get(name, 0) >= MATRIX_NOTIFY_COOLDOWN_S:
            if matrix_notify(rec):
                last[name] = rec["epoch"]
                st["last_notify"] = last
    st["events"].append(rec)
    del st["events"][:-100]
    save_state(st)

# ------------------------------ matrix notification --------------------
# Post high-severity alerts to a Matrix room with a bot access token.
# Config (JSON, 0600): {"homeserver","room_id","token","user_id"}
# Missing/invalid config or token => silent no-op (logged at debug level);
# the alert journal is still the system of record. Dedup per alert name via
# st["last_notify"] so a stuck incident can't message-spam past the cooldown.
MATRIX_NOTIFY_FILE = os.path.join(BASE_DIR, "watchdog_notify.json")
MATRIX_NOTIFY_NAMES = ("link-breaker",)
MATRIX_NOTIFY_COOLDOWN_S = 900.0

def _load_notify_cfg():
    try:
        with open(MATRIX_NOTIFY_FILE) as f:
            c = json.load(f)
        if all(c.get(k) for k in ("homeserver", "room_id", "token")):
            return c
    except (OSError, ValueError):
        pass
    return None

def matrix_notify(rec):
    """Fire a high-severity alert to the configured Matrix room. Never raises."""
    cfg = _load_notify_cfg()
    if not cfg:
        return False
    url = cfg["homeserver"].rstrip("/") + "/_matrix/client/v3/rooms/%s/send/" \
          "m.room.message/%s" % (urllib.parse.quote(cfg["room_id"]),
                                ("wd-%d" % int(time.time())))
    body = json.dumps({"msgtype": "m.text",
                       "format": "org.matrix.custom.html",
                       "body": "radio-watchdog: %s — %s" % (rec.get("alert"), rec.get("detail", "")),
                       "formatted_body":
                           "%s <br><small>%s</small> <br>%s" % (
                               "**radio-watchdog: %s**" % rec.get("alert"),
                               rec.get("ts", ""),
                               rec.get("detail", "")
                           )}).encode()
    req = urllib.request.Request(url, data=body, method="PUT", headers={
        "Authorization": "Bearer " + cfg["token"],
        "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            r.read()
            return True
    except urllib.error.HTTPError as e:
        log("matrix_notify: HTTP", e.code, e.read()[:120],
            ("— token expired? regenerate in Element (Settings → Advanced → "
             "Use in developer tools)." if e.code in (401, 403) else ""))
        return False
    except Exception as e:
        log("matrix_notify: %s %s" % (type(e).__name__, e))
        return False

# ------------------------------ bridge ---------------------------------
def read_rates():
    with urllib.request.urlopen(BRIDGE_URL + "/json/state", timeout=8) as r:
        j = json.loads(r.read().decode() or "{}")
    return float(j.get("rates", {}).get("base_rx", 0.0)), \
           float(j.get("rates", {}).get("head_rx", 0.0))

def bridge_alive():
    try:
        read_rates()
        return True
    except Exception:
        return False

# ------------------------------ dmesg ----------------------------------
MONO_RE = re.compile(r"^\[(\d+\.\d+)\]")
EPROTO_RE = re.compile(r"cp210x ttyUSB\d: failed to get comm status: -121")
REENUM_RE = re.compile(r"usb .* (reset|disconnect)|new (USB )?device|disconnect, reason|1-1\.[12]: ")
ADAPTER_RE = re.compile(r"ttyUSB|cp210x|1-1\.[12]\b")

def _bootnow():
    """Seconds since boot (same clock as bare `dmesg` timestamps)."""
    try:
        return float(open("/proc/uptime").read().split()[0])
    except Exception:
        return None

def _mono_dmesg():
    """(boot_now, [(mono_ts, line), ...]) or (None, []) — bare dmesg gives
    boot-relative timestamps with no TZ/locale parsing involved."""
    boot = _bootnow()
    try:
        out = subprocess.run(["sudo", "-n", "dmesg"],
                             capture_output=True, text=True, timeout=20).stdout
    except Exception as e:
        log("dmesg unreadable:", repr(e))
        return (None, [])
    rows = []
    for line in out.splitlines()[-DMESG_SCAN_LINES:]:
        m = MONO_RE.match(line)
        if m:
            rows.append((float(m.group(1)), line))
    return (boot, rows)

def dmesg_since(epoch_wall):
    """Classify kernel events after `epoch_wall` (time.time()).
    Returns (eprot_n, reenum_n)."""
    boot_now, rows = _mono_dmesg()
    if boot_now is None:
        return (0, 0)
    boot_cutoff = boot_now - (time.time() - epoch_wall) + 60.0  # tolerance
    eprot_n = reenum_n = 0
    for ts, line in rows:
        if ts < boot_cutoff:
            continue
        if EPROTO_RE.search(line):
            eprot_n += 1
        elif REENUM_RE.search(line) and ADAPTER_RE.search(line):
            reenum_n += 1
    return eprot_n, reenum_n

def classify(fault_start):
    e, r = dmesg_since(fault_start)
    if e and r:
        return "eprotocable-flap+re-enumeration (%d x -121, %d reenum)" % (e, r)
    if e:
        return "eprotocable-flap (%d x -121 since %s)" % (
            e, time.strftime("%H:%M:%S", time.localtime(fault_start)))
    if r:
        return "re-enumeration (%d events since %s)" % (
            r, time.strftime("%H:%M:%S", time.localtime(fault_start)))
    return "silent-wedge (no new kernel events; adapter wedged without logging)"

# base-adapter leaf segment (e.g. '1-1.1'); used to scope -121 / re-enum
# patterns to the BASE side only (the head has its own separate adapter).
def _base_ttyusb_id():
    """ttyUSB id of the base adapter (e.g. '0') by listing the base leaf's
    interface directory for its `ttyUSB<n>` symlink. '0' is falsy in Python,
    so callers must test `is not None`. None when the base role has no USB
    leaf (native UART)."""
    leaf = base_leaf()
    if not leaf:
        return None
    devdir = os.path.join("/sys/bus/usb/devices", leaf.split("/")[-1])
    try:
        entries = os.listdir(devdir)
    except OSError:
        return None
    for e in entries:
        if ":" in e:                       # interface dir, e.g. '1-1.1:1.0'
            try:
                ifaces = os.listdir(os.path.join(devdir, e))
            except OSError:
                continue
            for f in ifaces:
                if f.startswith("ttyUSB"):
                    return f.replace("ttyUSB", "")
    return None

def scan_base_pattern(window_s):
    """Count base-adapter EPROTO (-121) and re-enum events in the last
    window_s seconds. Returns (n_eprot, n_reenum, details).
    Only the BASE-side leaf is counted (the head's cp210x has its own ttyUSB).
    A single sporadic -121 while the link still passes is normal wear; the
    caller compares against MARGINAL_MIN_EPROTO / MARGINAL_REENUM.
    Returns (0, 0, 'not applicable') when the base role has no USB leaf
    (native UART) — there is nothing to scan for."""
    if not base_leaf():
        return (0, 0, "not applicable (base role is %s)" % base_device())
    try:
        boot_now, rows = _mono_dmesg()
        if boot_now is None:
            return (0, 0, "dmesg unreadable")
    except Exception:
        return (0, 0, "dmesg unreadable")
    base_id = _base_ttyusb_id()
    seg = (base_leaf() or "").split("/")[-1]
    if not seg:
        return (0, 0, "not applicable (no base USB leaf)")
    cutoff = boot_now - window_s
    n_eprot = n_reenum = 0
    for ts, line in rows:
        if ts < cutoff or ts > boot_now + 120:
            continue
        is_base = (seg in line) or (base_id is not None and
                                    ("ttyUSB%s" % base_id) in line)
        if not is_base:
            continue
        if "-121" in line:
            n_eprot += 1
        elif "disconnected" in line or "attached" in line or \
             "authorized to connect" in line or "converter detected" in line:
            n_reenum += 1
    detail = "base=-121:%d reenum:%d in last %.0fs (ttyUSB%s)" % (
        n_eprot, n_reenum, window_s, base_id or "?")
    return (n_eprot, n_reenum, detail)

# ------------------------------ remedies -------------------------------
def _read_bridge_env():
    """Best-effort parse of the radio-bridge unit's EnvironmentFile
    (~/.radio-bridge.env; the unit runs as the edge-box service user). Returns a dict; {} on any
    read error. Used to learn how the base role is wired (native UART vs USB)
    WITHOUT importing bridge code."""
    out = {}
    try:
        for line in open(os.path.expanduser("~/.radio-bridge.env")):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip()
    except OSError:
        pass
    return out

def base_device():
    """What the base role is actually wired to. 'uart:<path>' when the bridge
    pins RADIO_BRIDGE_BASE_DEVICE (native UART — no USB leaf exists), else
    'usb' (the original CP210x topology, leaf from port_roles.json)."""
    dev = _read_bridge_env().get("RADIO_BRIDGE_BASE_DEVICE", "")
    return ("uart:%s" % dev) if dev else "usb"

def base_leaf():
    """Stable USB leaf of the BASE adapter (e.g. 'usb1/1-1.1') from
    port_roles.json. None when the base role is not a USB device (native
    UART — there is no leaf to re-plug) or the file is unreadable. Callers
    must treat None as 'L2 not applicable'."""
    if base_device() != "usb":
        return None
    try:
        m = json.load(open(ROLE_FILE))
        return m.get("base") or None
    except Exception:
        return None

def do_bridge_restart():
    try:
        p = subprocess.run(["sudo", "-n", "systemctl", "restart", BRIDGE_UNIT],
                           capture_output=True, text=True, timeout=30)
        time.sleep(15)          # bridge reopens its ttys
        ok = bridge_alive()
        return (p.returncode == 0 and ok), \
               ("rc=%d bridge_http_up=%s %s" % (p.returncode, ok,
                                                (p.stderr or p.stdout)[:120].strip()))
    except Exception as e:
        return False, "restart exception: %r" % e

def do_usb_reset():
    """Soft full re-plug of the BASE adapter via a sudo authorized 0/1 toggle.
    Verified on this box: the kernel exposes no /sys/.../reset file and
    /usr/bin/usbreset BBB/DDD fails ('Permission denied' — no udev devfs
    node), but the authorized toggle produces a genuine
    disconnect->detect->attach->authorize cycle in dmesg. The bridge is
    stopped BEFORE the re-plug (its open fd + reconnect churn fights it) and
    restarted after. ok = device node present AND bridge HTTP back — a real
    success criterion, not just 'HTTP was already up'.

    HARD INVARIANT: this function must NEVER leave radio-bridge stopped —
    every exit path restarts it (an L2 that kills the bridge turns one fault
    into a 45 s outage per attempt and masks the real signal)."""
    leaf = base_leaf()
    if not leaf:
        # native UART (or unreadable roles): there is no USB device to
        # re-plug. L2 is a no-op on this topology — report it, do nothing.
        return False, "L2 not applicable: base role is %s (no USB leaf to re-plug)" \
               % base_device()
    seg = leaf.split("/")[-1]
    devdir = "/sys/bus/usb/devices/%s" % seg
    auth = devdir + "/authorized"
    def wauth(v):
        subprocess.run(["sudo", "-n", "tee", auth], input=v, text=True,
                       capture_output=True, timeout=10)
    def restart_bridge():
        subprocess.run(["sudo", "-n", "systemctl", "start", BRIDGE_UNIT],
                       capture_output=True, timeout=30)
        time.sleep(10)           # bridge re-binds the ttys
    try:
        try:
            subprocess.run(["sudo", "-n", "systemctl", "stop", BRIDGE_UNIT],
                           capture_output=True, timeout=30)
        except Exception:
            pass
        if not os.path.exists(auth):
            # stale leaf in port_roles.json (device moved / repowered) — the
            # re-plug cannot happen; restore the bridge and report.
            restart_bridge()
            return False, "authorized node missing: %s (stale base leaf?)" % auth
        wauth("0")
        time.sleep(3)
        wauth("1")               # re-authorize; the port re-detects the adapter
        time.sleep(10)
        restart_bridge()
        ok = bridge_alive() and os.path.exists(devdir)
        return ok, "authorized-toggle %s -> dev_present=%s bridge_up=%s" % (
            seg, os.path.exists(devdir), bridge_alive())
    except Exception as e:
        try:                     # best-effort: never leave the bridge stopped
            restart_bridge()
        except Exception:
            pass
        return False, "authorized toggle exception: %r (bridge restart attempted)" % e

# ------------------------------ fix ladder -----------------------------
def attempt_fix(st, now):
    """Run the next remedy in the per-incident ladder: L1 once, then L2 once.
    fix_seq resets to 0 on every NEW wedge/bridge-down entry (in step()), so a
    fresh incident always starts at L1 again.
    Returns the level run (1|2), or None when the ladder is exhausted
    (L1+L2 already used and link still down) — main() then trips the breaker.
    On topologies where L2 cannot apply (base role = native UART: no USB leaf
    to re-plug), the ladder is [L1] only — after a failed L1 it returns None
    immediately so the breaker (with its physical-fault alert) fires without
    waiting out a no-op L2."""
    seq = st.get("fix_seq", 0)
    if seq >= 2:
        return None
    level = 1 if seq == 0 else 2
    if level == 2 and not base_leaf():
        # nothing to re-plug on this topology; the failed L1 already proves
        # a restart won't cure it — hand back to the breaker.
        st["fix_seq"] = seq + 1
        alert(st, "ladder-exhausted",
              detail="L2 not applicable (base role is %s); L1 failed"
                     % base_device())
        return None
    if level == 1:
        ok, detail = do_bridge_restart()
        action = "systemctl restart %s" % BRIDGE_UNIT
    else:
        ok, detail = do_usb_reset()
        action = "sudo authorized 0/1 toggle on %s (base adapter soft re-plug)" % base_leaf()
    st["last_fix"] = {"level": level, "at": now, "ok": ok, "detail": detail}
    st["fixes"].append(now)
    st["fix_seq"] = seq + 1
    alert(st, "fix-attempted", level=level, action=action, ok=ok, detail=detail)
    log("L%d %s -> ok=%s (%s)" % (level, action, ok, detail))
    return level

# ------------------------------ mode machine (pure) --------------------
def step(st, base_rx, head_rx, now, http_down=False):
    """Advance the mode machine one sample. Pure w.r.t. hardware: mutates st
    (mode/timestamps/last_fix bookkeeping) and returns a *decision*:
      "fix"        -> main() should run the next remedy now
      "break"      -> main() should trip the breaker (limit reached)
      None         -> nothing to act on
    All external side-effects (bridge restart, USB reset, dmesg, alerts for
    classification) are done by main() based on the returned decision + st, so
    unit tests drive the exact code path main() runs (no drift)."""
    st["fixes"] = [t for t in st["fixes"] if now - t < 3600]
    last_fix = st.get("last_fix") or {}
    since_fix = now - last_fix.get("at", 0) if last_fix else float("inf")
    ladder_due = since_fix >= VERIFY_S

    # ---- bridge HTTP unreachable: no rate data. L1 (restart) is always the
    #      right first remedy; never reach for USB while we can't even talk to
    #      the process that owns the ttys. Same ladder as wedge (L1 then L2).
    if http_down:
        if st["mode"] != "bridge-down":
            st["http_since"] = st.get("http_since") or now
            st["below_since"] = 0.0
            st["off_since"] = 0.0
            if st["http_since"] and now - st["http_since"] >= FAIL_WINDOW_S:
                st["mode"] = "bridge-down"
                st["wedge_since"] = st["http_since"]
                st["fix_seq"] = 0          # fresh incident -> ladder starts over
        if st["mode"] == "bridge-down" and ladder_due and not st["tripped"]:
            if st.get("fix_seq", 0) >= LADDER_LEN:
                return "break"
            return "fix"
        return None

    # bridge reachable again -> clear the outage bookkeeping
    st["http_since"] = 0.0
    if st["mode"] == "bridge-down":
        st["mode"] = "ok"            # recovered; rates decide what's real now
        st["wedge_since"] = 0.0
        st["fix_seq"] = 0

    if st["mode"] == "ok":
        if base_rx < BASE_RX_DEAD_BPS:
            st["below_since"] = st["below_since"] or now
        else:
            st["below_since"] = 0.0
        if head_rx < HEAD_RX_ON_BPS and base_rx < HEAD_RX_ON_BPS:
            st["off_since"] = st["off_since"] or now
        else:
            st["off_since"] = 0.0
        if st["below_since"] and now - st["below_since"] >= FAIL_WINDOW_S \
                and head_rx > HEAD_RX_ON_BPS:
            st["mode"] = "wedge"; st["wedge_since"] = st["below_since"]
            st["below_since"] = 0.0
            st["fix_seq"] = 0          # fresh incident -> ladder starts over
            return "fix"               # run L1 immediately; main() also classifies
        if st["off_since"] and now - st["off_since"] >= OFF_WINDOW_S:
            st["mode"] = "radio-off"; st["wedge_since"] = 0.0
            st["below_since"] = 0.0
        return None

    if st["mode"] == "radio-off":
        if base_rx >= BASE_RX_DEAD_BPS or head_rx >= HEAD_RX_ON_BPS:
            st["mode"] = "ok"; st["off_since"] = 0.0
        return None

    if st["mode"] == "wedge":
        if base_rx >= BASE_RX_DEAD_BPS:
            st["mode"] = "ok"          # main() alerts recovery using st fields
            st["fix_seq"] = 0
            return None
        if ladder_due and not st["tripped"]:
            if st.get("fix_seq", 0) >= LADDER_LEN:
                return "break"         # L1 and L2 both ran and failed
            return "fix"
        return None

    return None

# ------------------------------ main -----------------------------------
def main():
    lock = open(LOCK_FILE, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log("another watchdog holds the lock; exiting")
        return

    st = load_state()
    log("watchdog up: mode=%s tripped=%s base=%s leaf=%s"
        % (st["mode"], st["tripped"], base_device(), base_leaf()))
    prev_mode = st["mode"]
    if not bridge_alive():
        log("WARNING: bridge HTTP not reachable at %s — will keep monitoring" % BRIDGE_URL)

    while True:
        now = time.time()
        try:
            base_rx, head_rx = read_rates()
            http_down = False
        except Exception:
            base_rx, head_rx, http_down = 0.0, 0.0, True

        # breaker auto-clear after a quiet hold period (re-arm)
        if st["tripped"] and now - st["tripped_at"] > BREAKER_HOLD_S:
            st["tripped"] = False
            st["tripped_at"] = 0.0
            alert(st, "breaker-rearmed",
                  detail="breaker auto-cleared after %ds hold" % BREAKER_HOLD_S)

        mode_before = st["mode"]
        decision = step(st, base_rx, head_rx, now, http_down)
        mode_after = st["mode"]

        # ---- alerts on mode ENTRY (classification needs dmesg, so in main) ----
        if mode_after == "wedge" and mode_before != "wedge":
            cls = classify(st["wedge_since"])
            alert(st, "link-wedge", classification=cls,
                  base_rx=round(base_rx, 1), head_rx=round(head_rx, 1))
        elif mode_after == "bridge-down" and mode_before != "bridge-down":
            alert(st, "bridge-down",
                  detail="bridge HTTP unreachable for %+.0fs"
                         % (now - st["wedge_since"]))
        elif mode_after == "ok" and mode_before in ("wedge", "radio-off", "bridge-down"):
            dt = round(now - (st["wedge_since"] or now))
            lf = st.get("last_fix") or {}
            fix_used = ("L%d" % lf["level"]) \
                       if lf and now - lf.get("at", 0) < 900 else "none"
            alert(st, "link-recovered" if mode_before in ("wedge", "bridge-down")
                  else "mode-change", from_=mode_before, to="ok",
                  downtime_s=dt, fix_used=fix_used)
        elif mode_after == "radio-off" and mode_before != "radio-off":
            alert(st, "mode-change", frm="ok", to="radio-off")

        # ---- act on the decision ----
        if decision == "fix":
            attempt_fix(st, now)
        elif decision == "break":
            st["tripped"] = True
            st["tripped_at"] = now
            if base_leaf():
                bdetail = ("L1 bridge restart and L2 USB re-plug both failed to "
                           "recover the link — physical fault suspected; "
                           "reseat/swap the base USB cable or adapter, or check "
                           "the hub port.")
            else:
                bdetail = ("L1 bridge restart failed to recover the link and L2 "
                           "cannot apply (base role is %s — no USB adapter to "
                           "re-plug). Physical fault suspected on the native "
                           "UART base link; check the UART wiring/power."
                           % base_device())
            alert(st, "link-breaker",
                  detail=bdetail + (" Auto-fix paused %ds." % int(BREAKER_HOLD_S)))

        if mode_after != prev_mode:
            log("mode: %s -> %s (base=%s head=%s http_down=%s)"
                % (prev_mode, mode_after,
                   "-" if http_down else round(base_rx, 1),
                   "-" if http_down else round(head_rx, 1), http_down))
            prev_mode = mode_after

        # ---- marginal/faulted hardware advisory (link still passing, but the
        #      base adapter is EPROTO-flapping in the kernel ring). Scans the
        #      kernel ring at most every MARGIN_SCAN_PERIOD_S. No fix ladder —
        #      a restart won't cure a marginal cable; this is a human action.
        if (not http_down and mode_after == "ok" and base_rx > 0
                and now - st["last_marginal_scan"] >= MARGINAL_SCAN_PERIOD_S
                and not ((st.get("last_fix") or {}).get("level") == 2
                         and now - (st.get("last_fix") or {}).get("at", 0)
                            < MARGINAL_SUPPRESS_AFTER_L2)):
            st["last_marginal_scan"] = now
            n_epro, n_reen, det = scan_base_pattern(MARGINAL_WINDOW_S)
            if (n_epro >= MARGINAL_MIN_EPROTO or n_reen >= MARGINAL_REENUM) \
                    and now - st.get("last_marginal_at", 0) >= MARGINAL_COOLDOWN_S:
                st["last_marginal_at"] = now
                alert(st, "marginal-hardware",
                      detail="link is passing (base_rx=%.1f) but the base adapter "
                             "is flapping: %s. A restart/re-plug will not cure a "
                             "marginal connection — reseat or swap the base USB "
                             "cable/adapter, or try a different hub port."
                             % (base_rx, det))

        save_state(st)
        time.sleep(SAMPLE_S)

if __name__ == "__main__":
    main()
