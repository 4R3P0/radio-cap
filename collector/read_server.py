#!/usr/bin/env python3
"""Stage 4 read surface: serve the Supabase `radio` schema as a small read API
+ static UI, as a standalone daemon (independent of the collector).

Design constraints (kept deliberately tight):
  - READ-ONLY. Opens its own `postgres` connection (already holds SELECT on the
    radio.* tables — no grants, no functions, no PostgREST, no Supabase change).
    Nothing here writes to the DB.
  - Independent project: lives in this repo (radio-collector), reads the SAME
    database the collector wrote to, but is a separate process + unit. It does
    not import or depend on radio_collector.py.
  - No image, no registry: stdlib http.server + psycopg (the repo venv). Serves
    a single-file static UI from ./web/.
  - Binds READ_BIND:READ_PORT (default 127.0.0.1:8892). Stage 5 owns public
    rollout/domain; this is the local read surface.

Endpoints:
  GET /json/state            -> latest radio_state snapshot for SOURCE
  GET /json/events?after_id= -> events with id > after_id (ascending, live tail)
  GET /json/events?limit=N   -> N most recent events (initial load; default 100)
  GET /healthz               -> {ok, source, state_age_s, last_event_id}
  GET /                      -> web/index.html
  GET /<file>                -> static file from ./web/
Env (same DSN the collector uses): DB_HOST DB_PORT DB_USER DB_PASS DBNAME SOURCE
     plus READ_PORT (default 8892) READ_BIND (default 127.0.0.1)
"""
import datetime as dt
import json
import os
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import psycopg

DB_HOST    = os.environ["DB_HOST"]
DB_PORT    = os.environ.get("DB_PORT", "5432")
DB_USER    = os.environ.get("DB_USER", "postgres")
DB_PASS    = os.environ["DB_PASS"]
DBNAME     = os.environ.get("DBNAME", "postgres")
SOURCE     = os.environ.get("SOURCE", "edge")
READ_PORT  = int(os.environ.get("READ_PORT", "8892"))
READ_BIND  = os.environ.get("READ_BIND", "127.0.0.1")
WEB_DIR    = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")

EVENT_COLS = ("id, ts, kind, name, code, screen, hex, payload, cmd, injected")
EVENT_KEYN = ("id", "ts", "kind", "name", "code", "screen", "hex",
               "payload", "cmd", "injected")

# Re-entrant: fetch_* hold this across get_conn()+query so two concurrent
# handler threads can't interleave cursor/execute on the shared psycopg3
# connection (not thread-safe). Low-traffic local read surface, so serializing
# reads is the correct trade.
_db_lock = threading.RLock()
_conn = None


def log(msg):
    print(dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), msg,
          flush=True)


def connect():
    return psycopg.connect(
        host=DB_HOST, port=int(DB_PORT), user=DB_USER, password=DB_PASS,
        dbname=DBNAME, connect_timeout=10, autocommit=True)


def get_conn():
    """Thread-safe lazy connection with one reconnect attempt on failure.
    Read-only + autocommit, so a dropped conn just needs a fresh connect."""
    global _conn
    with _db_lock:
        if _conn is not None and _conn.closed == 0:
            return _conn
        if _conn is not None:
            try: _conn.close()
            except Exception: pass
        _conn = connect()
        return _conn


def drop_conn():
    """Discard the shared connection after a DB error; next request reconnects."""
    global _conn
    with _db_lock:
        if _conn is not None:
            try: _conn.close()
            except Exception: pass
        _conn = None


def rows_to_dicts(rows, keys):
    out = []
    for r in rows:
        d = dict(zip(keys, r))
        d["ts"] = r[1].isoformat() if isinstance(r[1], dt.datetime) else r[1]
        out.append(d)
    return out


def fetch_state():
    with _db_lock:
        conn = get_conn()
        with conn.cursor() as c:
            c.execute("""
                select source, minute, payload
                from radio.radio_state where source=%s
                order by minute desc limit 1
            """, (SOURCE,))
            row = c.fetchone()
            if not row:
                return None
            src, minute, payload = row
            last = c.execute("""
                select max(id) from radio.radio_events where source=%s
            """, (SOURCE,)).fetchone()[0]
    return {
        "source": src,
        "state_minute": minute.isoformat() if isinstance(minute, dt.datetime) else None,
        "last_event_id": last,
        "state": payload,
    }


def fetch_events(after_id=None, limit=100):
    limit = max(1, min(500, int(limit)))
    with _db_lock:
        conn = get_conn()
        with conn.cursor() as c:
            if after_id:
                c.execute(f"""
                    select {EVENT_COLS} from radio.radio_events
                    where source=%s and id > %s
                    order by id asc limit %s
                """, (SOURCE, int(after_id), limit))
            else:
                c.execute(f"""
                    select {EVENT_COLS} from radio.radio_events
                    where source=%s
                    order by id desc limit %s
                """, (SOURCE, limit))
            rows = [r for r in c.fetchall()]
            mx = c.execute("select max(id) from radio.radio_events where source=%s",
                           (SOURCE,)).fetchone()[0]
    if after_id:
        rows = rows  # already asc
    else:
        rows = list(reversed(rows))  # newest-first -> chronological
    return {"events": rows_to_dicts(rows, EVENT_KEYN), "last_event_id": mx}


class Handler(BaseHTTPRequestHandler):
    server_version = "radio-read/1.0"

    def _send(self, code, body, ctype):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj), "application/json")

    def log_message(self, *a):  # keep stdout = our own log lines only
        pass

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        path = u.path
        try:
            if path == "/json/state":
                st = fetch_state()
                if st is None:
                    self._json({"error": "no state yet"}, 200)
                else:
                    age = None
                    if st["state_minute"]:
                        try:
                            m = dt.datetime.fromisoformat(st["state_minute"])
                            age = round((dt.datetime.now(dt.timezone.utc) - m).total_seconds(), 1)
                        except Exception:
                            age = None
                    st["state_age_s"] = age
                    self._json(st)
                    return
            if path == "/json/events":
                after_id = q.get("after_id", [None])[0]
                limit = q.get("limit", ["100"])[0]
                try:
                    limit = int(limit)
                except (TypeError, ValueError):
                    limit = 100
                self._json(fetch_events(after_id=after_id, limit=limit))
                return
            if path == "/healthz":
                try:
                    st = fetch_state()
                    mx = st.get("last_event_id") if st else None
                    self._json({"ok": True, "source": SOURCE,
                                 "state_present": st is not None,
                                 "last_event_id": mx})
                except Exception as e:
                    self._json({"ok": False, "error": repr(e)}, 500)
                return
            # static
            self._serve_static(path)
        except psycopg.OperationalError as e:
            log(f"DB error on {path}: {e!r}")
            drop_conn()
            self._json({"error": "db unavailable"}, 503)
        except Exception as e:
            log(f"handler error on {path}: {e!r}")
            self._json({"error": "internal"}, 500)

    def _serve_static(self, path):
        if path in ("/", ""):
            path = "/index.html"
        safe = os.path.normpath(path).lstrip("/")
        fp = os.path.join(WEB_DIR, safe)
        if os.path.commonpath([WEB_DIR, os.path.abspath(fp)]) != WEB_DIR:
            self._send(403, "forbidden", "text/plain"); return
        if not os.path.isfile(fp):
            self._send(404, "not found", "text/plain"); return
        ctype = "text/html" if fp.endswith(".html") else (
            "text/css" if fp.endswith(".css") else (
            "application/javascript" if fp.endswith(".js") else "application/octet-stream"))
        with open(fp, "rb") as f:
            self._send(200, f.read(), ctype)


def main():
    log(f"read server start: source={SOURCE} bind={READ_BIND}:{READ_PORT} "
        f"db={DB_HOST}:{DB_PORT}/{DBNAME} web={WEB_DIR}")
    if not os.path.isdir(WEB_DIR):
        log(f"ERROR: web dir missing at {WEB_DIR}")
    httpd = ThreadingHTTPServer((READ_BIND, READ_PORT), Handler)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
