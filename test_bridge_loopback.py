#!/usr/bin/env python3
"""
test_bridge_loopback.py — verify radio_bridge.py end-to-end over pty pairs
(stdlib + pyserial only; no hardware needed — runs anywhere with a pty).

Topology mirrors the real wiring:
  fake HEAD  <--masterA-- ptyA --slaveA --> bridge --port-head
  fake BASE  <--masterB-- ptyB --slaveB --> bridge --port-base
  The bridge must mirror head->base onto masterB and base->head onto masterA,
  and inject macros into the head->base stream with a pre-injection gap wait.

Checks (each prints PASS/FAIL):
  1. both-direction pass-through (head poll reaches fake base; base frames
     reach fake head)
  2. frame integrity on both sides (no torn FE..FD — every stream must
     parse cleanly)
  3. live RPT status from the base blink
  4. capture writes both jsonl files
  5. macro playback: fake base receives all 13 frames in exact order
  6. press log marks injections [bridge] distinct from physical presses
  7. physical press from fake head shows up in press log as [physical]
"""
import json, os, pty, shutil, signal, sys, tempfile, threading, time, termios

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import radio_bridge as rb

WEB_PORT = 8899


def raw_pty_pair():
    m, s = pty.openpty()
    iflag, oflag, cflag, lflag, ispeed, ospeed, cc = termios.tcgetattr(s)
    iflag &= ~(termios.IGNBRK | termios.BRKINT | termios.PARMRK | termios.ISTRIP
               | termios.INLCR | termios.IGNCR | termios.ICRNL | termios.IXON)
    oflag &= ~termios.OPOST
    cflag = (cflag & ~(termios.CSIZE | termios.CSTOPB | termios.PARENB)) | termios.CS8
    lflag &= ~(termios.ICANON | termios.ECHO | termios.ECHOE | termios.ECHOK
               | termios.ECHONL | termios.IEXTEN)
    cc[termios.VMIN] = 0
    cc[termios.VTIME] = 0
    termios.tcsetattr(s, termios.TCSANOW, [iflag, oflag, cflag, lflag, ispeed, ospeed, cc])
    with os.fdopen(s) as f:
        path = os.ttyname(s)
    return m, path


def parse_all(buf):
    """parse a full byte string into (n_frames, torn: bool)"""
    raw = bytearray(buf)
    i = 0
    n = 0
    while i < len(raw) - 3:
        if raw[i] == rb.SOH:
            j = raw.find(rb.EOH, i + 1)
            if j == -1:
                return n, True
            n += 1
            i = j + 1
        else:
            i += 1
    return n, (len(raw[raw.find(rb.SOH):]) and rb.EOH not in raw[raw.find(rb.SOH):]) if rb.SOH in raw else False


def main():
    tmp = tempfile.mkdtemp(prefix="bridge_loopback_")
    ma, pathA = raw_pty_pair()   # A: head side
    mb, pathB = raw_pty_pair()   # B: base side
    gotA = bytearray()           # fake head receives (mirror of base traffic)
    gotB = bytearray()           # fake base receives (real head traffic + injections)
    A_lock, B_lock = threading.Lock(), threading.Lock()

    class FakeRadio:
        def __init__(self):
            self.stop = threading.Event()

        def pump(self, fd, sink, lock):
            eio = 0
            while not self.stop.is_set():
                try:
                    d = os.read(fd, 4096)
                except OSError:
                    # EIO while the slave (bridge) port isn't open yet — retry
                    eio += 1
                    if eio > 300:   # ~15s of continuous EIO = real problem
                        break
                    time.sleep(0.05)
                    continue
                eio = 0
                if d:
                    with lock:
                        sink += d
                else:
                    time.sleep(0.002)

        def head_tx(self):  # 10 Hz poll
            while not self.stop.is_set():
                os.write(ma, bytes([0xFE, 0x00, 0x00, 0xFD]))
                time.sleep(0.1)

        def base_tx(self):  # RPT blink @1.6s + seq
            on = True
            seq = 0
            while not self.stop.is_set():
                os.write(mb, bytes([0xFE, 0x04, 0x40, seq & 0xFF, 0xFD]))
                seq += 1
                os.write(mb, bytes([0xFE, 0x01, 0x94]) + (b"RPT" if on else b"   ") + bytes([0xFD]))
                on = not on
                time.sleep(0.8)

    fr = FakeRadio()
    for t, f in (("pA", lambda: fr.pump(ma, gotA, A_lock)),
                 ("pB", lambda: fr.pump(mb, gotB, B_lock)),
                 ("hTX", fr.head_tx), ("bTX", fr.base_tx)):
        threading.Thread(target=f, daemon=True).start()

    # ---- run the bridge in-process -----------------------------------------
    class A:  # args namespace
        pass
    args = A()
    args.port_base, args.port_head = pathB, pathA
    args.auto = False
    args.capture = False
    rb.LISTEN_PORT = WEB_PORT
    # redirect capture base dir to tmp
    rb.CAP_BASE = os.path.join(tmp, "captures")
    # point at local macro/map copies if present
    for f in ("macros.json", "button_map.json"):
        if not os.path.exists(os.path.join(HERE, f)):
            src = os.path.join(os.environ.get("RADIOCAP", os.path.dirname(os.path.abspath(__file__))), f)
            if os.path.exists(src):
                shutil.copy(src, os.path.join(HERE, f))
    # default: auth gate OFF for the mirror/inject checks (the auth section
    # below re-enables it with a test secret, exercises the gate, then flips
    # it back off). The module may have loaded the real edge secret from
    # ~/.radio-bridge.env at import — override whatever it loaded.
    os.environ["RADIO_BRIDGE_AUTH"] = "off"
    os.environ["RADIO_BRIDGE_JWT_SECRET"] = ""
    rb.JWT_SECRET = ""
    rb.AUTH_ENABLED = False

    errors = []
    def bridge_main():
        try:
            rb.run(args)
        except Exception as e:
            errors.append(repr(e))
    bt = threading.Thread(target=bridge_main, daemon=True)
    bt.start()
    time.sleep(2.0)
    if errors:
        print("bridge failed to start:", errors[0])
        return 2

    import urllib.request
    import urllib.error
    def jget(u):
        with urllib.request.urlopen(u, timeout=5) as r:
            return json.load(r)
    def jpost(u, o, token=None):
        req = urllib.request.Request(u, data=json.dumps(o).encode())
        if token:
            req.add_header("Authorization", "Bearer " + token)
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.load(r)
    def jpost_raw(u, o):
        """Returns (status, parsed-body) without raising on 4xx."""
        req = urllib.request.Request(u, data=json.dumps(o).encode())
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            try:
                return e.code, json.load(e)
            except Exception:
                return e.code, None

    results = []
    def check(name, ok, detail=""):
        results.append((name, ok, detail))
        print("%-4d %s %s" % (len(results), "PASS" if ok else "FAIL", name), ("— " + detail) if detail else "")

    # ---- 1+2: pass-through + integrity --------------------------------------
    time.sleep(6.0)
    with A_lock:
        a_data = bytes(gotA)
    with B_lock:
        b_data = bytes(gotB)
    poll_seen = a_data.count(bytes([0xFE, 0x10])) + b_data.count(bytes([0xFE, 0x00, 0x00, 0xFD]))
    head_traffic_on_B = b_data.count(bytes([0xFE, 0x00, 0x00, 0xFD]))
    base_traffic_on_A = a_data.count(bytes([0xFE, 0x01, 0x94]))
    check("head poll mirrored to base side", head_traffic_on_B >= 5,
          "%d polls received by fake base in ~8s" % head_traffic_on_B)
    check("base frames mirrored to head side", base_traffic_on_A >= 5,
          "%d status frames received by fake head" % base_traffic_on_A)
    n_a, torn_a = parse_all(a_data)
    n_b, torn_b = parse_all(b_data)
    check("frame integrity base->head stream", not torn_a, "%d frames, torn=%s" % (n_a, torn_a))
    check("frame integrity head->base stream (pre-inject)", not torn_b,
          "%d frames, torn=%s" % (n_b, torn_b))

    # ---- 3: RPT status -------------------------------------------------------
    st = jget("http://127.0.0.1:%d/json/state" % WEB_PORT)
    check("RPT status live", st.get("rpt") is True, "rpt=%s" % st.get("rpt"))
    check("ports both up", st["ports"]["base_up"] and st["ports"]["head_up"],
          "base_err=%r head_err=%r" % (st["ports"]["base_err"], st["ports"]["head_err"]))

    # ---- 4: capture ----------------------------------------------------------
    r = jpost("http://127.0.0.1:%d/json/capture/start" % WEB_PORT, {"label": "loopback-test"})
    check("capture start", r.get("ok"), r.get("msg", ""))
    time.sleep(2.0)

    # ---- 5: macro playback ---------------------------------------------------
    with B_lock:
        mark = len(gotB)
    r = jpost("http://127.0.0.1:%d/json/macro" % WEB_PORT, {"name": "XBAND RPT OFF"})
    check("macro play reported ok", r.get("ok"), r.get("error", ""))
    time.sleep(0.5)
    with B_lock:
        injected = bytes(gotB[mark:])
    macros = json.load(open(os.path.join(HERE, "macros.json")))
    want = [bytes.fromhex(e["hex"]) for e in macros["XBAND RPT OFF"]["frames"]]
    # extract payloads from injected
    got_payloads, i = [], 0
    raw2 = bytearray(injected)
    while i < len(raw2) - 3:
        if raw2[i] == rb.SOH:
            j = raw2.find(rb.EOH, i + 1)
            if j == -1:
                break
            got_payloads.append(bytes(raw2[i + 1:j]))
            i = j + 1
        else:
            i += 1
    # macro frames must all arrive, in relative order (polls interleave)
    k = 0
    for got in got_payloads:
        if k < len(want) and got == want[k]:
            k += 1
    check("macro: all %d frames delivered in exact order" % len(want), k == len(want),
          "matched %d/%d in order out of %d total (interleaved polls ok)" % (k, len(want), len(got_payloads)))
    n_b2, torn_b2 = parse_all(injected)
    check("frame integrity head->base stream (post-inject)", not torn_b2,
          "%d frames, torn=%s" % (n_b2, torn_b2))

    # ---- 6: auth gate (Supabase JWT on control endpoints) ---------------------
    # Mint a real HS256 token with a test secret (same algorithm GoTrue signs),
    # flip the module-level gate on, exercise it, flip off.
    import base64, hashlib, json as _json

    def b64u(b):
        return base64.urlsafe_b64encode(b).rstrip(b"=").decode()

    def mint(secret, role, email, ttl=300, extra=None):
        now = int(time.time())
        hdr = {"alg": "HS256", "typ": "JWT"}
        pl = {"role": role, "email": email, "sub": "test-sub-123",
              "iss": "supabase", "iat": now, "exp": now + ttl}
        if extra:
            pl.update(extra)
        h, p = b64u(_json.dumps(hdr).encode()), b64u(_json.dumps(pl).encode())
        import hmac as _hmac_mod
        sig = b64u(_hmac_mod.new(secret.encode(), (h + "." + p).encode(),
                                 hashlib.sha256).digest())
        return "%s.%s.%s" % (h, p, sig)

    TS = "loopback-test-secret-0123456789"
    tok_ok   = mint(TS, "authenticated", "tester@example.com")
    tok_srk  = mint(TS, "service_role", "")
    tok_anon = mint(TS, "anon", "")
    tok_badsig = tok_ok[:-3] + ("aaa" if not tok_ok.endswith("aaa") else "bbb")

    rb.JWT_SECRET = TS
    rb.AUTH_ENABLED = True
    try:
        st = jget("http://127.0.0.1:%d/json/state" % WEB_PORT)
        check("auth on: read state stays open", st.get("ports") is not None)
        code, body = jpost_raw("http://127.0.0.1:%d/json/press" % WEB_PORT, {"code": 0x12})
        check("auth on: press without token -> 401", code == 401, "got %s" % code)

        def raw_with_tok(u, o, tok):
            req = urllib.request.Request(u, data=json.dumps(o).encode())
            req.add_header("Authorization", "Bearer " + tok)
            try:
                with urllib.request.urlopen(req, timeout=10) as r:
                    return r.status, json.load(r)
            except urllib.error.HTTPError as e:
                try:
                    return e.code, json.load(e)
                except Exception:
                    return e.code, None
        code, body = raw_with_tok("http://127.0.0.1:%d/json/press" % WEB_PORT,
                                  {"code": 0x12}, tok_anon)
        check("auth on: anon role rejected -> 401", code == 401, "got %s" % code)
        code, body = raw_with_tok("http://127.0.0.1:%d/json/press" % WEB_PORT,
                                  {"code": 0x12}, tok_badsig)
        check("auth on: bad signature -> 401", code == 401, "got %s" % code)
        code, body = raw_with_tok("http://127.0.0.1:%d/json/macro" % WEB_PORT,
                                  {"name": "XBAND RPT OFF"}, tok_ok)
        check("auth on: authenticated JWT accepted", code == 200 and body.get("ok"),
              "code=%s ok=%s" % (code, (body or {}).get("ok")))
        code, body = raw_with_tok("http://127.0.0.1:%d/json/press" % WEB_PORT,
                                  {"code": 0x12}, tok_srk)
        check("auth on: service_role accepted", code == 200 and body.get("ok"),
              "code=%s" % code)
        # audit stamp: injections by an authenticated caller carry the email
        pl = jget("http://127.0.0.1:%d/json/presslog?since=0" % WEB_PORT)
        stamped = [e for e in pl["events"]
                   if e.get("injected") and e.get("actor") == "tester@example.com"]
        check("auth on: injection audit carries actor email", len(stamped) >= 1,
              "stamped=%d" % len(stamped))
    finally:
        rb.JWT_SECRET = ""
        rb.AUTH_ENABLED = False
    code, body = jpost_raw("http://127.0.0.1:%d/json/press" % WEB_PORT, {"code": 0x12})
    check("auth off: control open again (gate toggled)", code == 200 and body.get("ok"),
          "code=%s" % code)

    # ---- 7: physical press from fake head ------------------------------------
    seq0 = jget("http://127.0.0.1:%d/json/presslog" % WEB_PORT)["next"]
    os.write(ma, bytes([0xFE, 0x10, 0x03, 0x12, 0x00, 0xFD]))
    time.sleep(0.05)
    os.write(ma, bytes([0xFE, 0x10, 0x00, 0x00, 0x00, 0xFD]))
    time.sleep(0.5)
    pl = jget("http://127.0.0.1:%d/json/presslog?since=%d" % (WEB_PORT, seq0 - 1))
    evs = pl["events"]
    phys = [e for e in evs if e.get("source") == "head-tap" and e.get("code") == 0x12]
    allpl = jget("http://127.0.0.1:%d/json/presslog?since=0" % WEB_PORT)
    inj = [e for e in allpl["events"] if e.get("injected")]
    check("physical press logged (head tap)", len(phys) >= 1, "events=%d phys=%d" % (len(evs), len(phys)))
    check("injections marked distinct", len(inj) >= len(want), "injected events=%d (macro=%d)" % (len(inj), len(want)))

    # ---- 4b: capture files ----------------------------------------------------
    r = jpost("http://127.0.0.1:%d/json/capture/stop" % WEB_PORT, {})
    meta = r.get("meta") or {}
    capdir = meta.get("dir", "")
    ok_files = (capdir and os.path.exists(os.path.join(capdir, "base.jsonl"))
                and os.path.exists(os.path.join(capdir, "head.jsonl"))
                and os.path.getsize(os.path.join(capdir, "head.jsonl")) > 200)
    check("capture wrote both jsonl", ok_files,
          "head=%d base=%d bytes" % ((meta.get("bytes") or {}).get("head", 0), (meta.get("bytes") or {}).get("base", 0)))

    # ---- teardown -------------------------------------------------------------
    fr.stop.set()
    os.close(ma); os.close(mb)
    fails = [n for n, ok, _ in results if not ok]
    print("\n%d/%d passed; fails: %s" % (len(results) - len(fails), len(results), fails or "none"))
    # bridge threads are daemons; process exit kills it
    time.sleep(0.2)
    os._exit(0 if not fails else 1)


if __name__ == "__main__":
    sys.exit(main())
