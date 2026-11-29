#!/usr/bin/env python3
"""Collector: radio_bridge JSON API -> Postgres `radio` schema.
Stage 3b: aprs_gate /json/aprx -> radio.aprs_packets (station RX history).

Runs as a daemon on a second box (the "center") that can reach the edge
bridge (:8891), the edge gate JSON control endpoint (:8310, GATE_URL), and
a Postgres database (any Postgres; Supabase in the reference deployment).

Idempotency model (epoch-safe):
  - bridge stamps every event with (boot_id, seq): boot_id is a fresh uuid per
    bridge process start, seq increments within the process (log rolls at 200).
  - unique (source, boot_id, seq) + ON CONFLICT DO NOTHING makes any re-pull
    safe: buffer rollover, bridge restarts, collector restarts, duplicate polls.
  - cursor (checkpoints.last_seq) is only an optimization (since= for HTTP),
    never a correctness gate.
  - /json/state is upserted once per started minute (unique source,minute within
    the 48h partial unique index).
  - retention: pg_cron (nightly) + defensive purge here every 6h as postgres.
Env (from EnvironmentFile in the unit): DB_HOST DB_PORT DB_USER DB_PASS DBNAME
BRIDGE_URL GATE_URL SOURCE
"""
import datetime as dt
import json
import os
import time
import urllib.request

import psycopg

DB_HOST    = os.environ["DB_HOST"]
DB_PORT    = os.environ.get("DB_PORT", "5432")
DB_USER    = os.environ.get("DB_USER", "postgres")
DB_PASS    = os.environ["DB_PASS"]
DBNAME     = os.environ.get("DBNAME", "postgres")
BRIDGE_URL = os.environ.get("BRIDGE_URL", "http://127.0.0.1:8891")
GATE_URL   = os.environ.get("GATE_URL", "http://127.0.0.1:8310")
SOURCE     = os.environ.get("SOURCE", "edge")

POLL_INTERVAL_S = float(os.environ.get("POLL_INTERVAL_S", "10"))
PURGE_INTERVAL_S = float(os.environ.get("PURGE_INTERVAL_S", "21600"))
REQUEST_TIMEOUT_S = 8


def log(msg):
    print(dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), msg, flush=True)


def http_json(path):
    with urllib.request.urlopen(BRIDGE_URL + path, timeout=REQUEST_TIMEOUT_S) as r:
        return json.loads(r.read().decode())


def connect():
    return psycopg.connect(
        host=DB_HOST, port=int(DB_PORT), user=DB_USER, password=DB_PASS,
        dbname=DBNAME, connect_timeout=10, autocommit=False)


def get_cursor(conn):
    with conn.cursor() as c:
        c.execute("select last_seq from radio.radio_ingest_checkpoints where source=%s",
                  (SOURCE,))
        row = c.fetchone()
    return row[0] if row else 0


def set_cursor(conn, last_seq, last_boot, state_min):
    with conn.cursor() as c:
        c.execute("""
            insert into radio.radio_ingest_checkpoints (source, last_seq, last_boot, last_state_min, updated_at)
            values (%s, %s, %s, %s, now())
            on conflict (source) do update
              set last_seq = greatest(excluded.last_seq, radio.radio_ingest_checkpoints.last_seq),
                  last_boot = coalesce(excluded.last_boot, radio.radio_ingest_checkpoints.last_boot),
                  last_state_min = coalesce(excluded.last_state_min,
                                            radio.radio_ingest_checkpoints.last_state_min),
                  updated_at = now()
        """, (SOURCE, last_seq, last_boot, state_min))
    conn.commit()


def norm_ev(ev, boot_id):
    ts = ev.get("ts")
    try:
        tsdt = dt.datetime.fromtimestamp(float(ts), tz=dt.timezone.utc)
    except (TypeError, ValueError):
        tsdt = dt.datetime.now(dt.timezone.utc)
    return (SOURCE, boot_id, int(ev["seq"]), tsdt,
            ev.get("kind", "raw"), ev.get("hex") or None,
            ev.get("screen"), ev.get("code"), ev.get("payload"),
            ev.get("name"), ev.get("cmd"), bool(ev.get("injected")), tsdt)


def upsert_events(conn, evs, boot_id):
    if not evs:
        return 0
    rows = [norm_ev(e, boot_id) for e in evs
            if e.get("kind", "raw") not in ("poll", "release")]
    if not rows:
        return 0
    sql = """
        insert into radio.radio_events
          (source, boot_id, seq, ts, kind, hex, screen, code,
           payload, name, cmd, injected, received_at)
        values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        on conflict (source, boot_id, seq) do nothing
    """
    with conn.cursor() as c:
        n = 0
        for r in rows:
            c.execute(sql, r)
            n += c.rowcount
    conn.commit()
    return n


def upsert_state(conn, st):
    minute = dt.datetime.now(dt.timezone.utc).replace(second=0, microsecond=0)
    with conn.cursor() as c:
        c.execute("""
            insert into radio.radio_state (source, minute, payload)
            values (%s, %s, %s::jsonb)
            on conflict (source, minute) do nothing
        """, (SOURCE, minute, json.dumps(st)))
        n = c.rowcount
    conn.commit()
    return n


# ---------------------------------------------------------- gate APRS RX feed
# The gate (aprs_gate.py on the edge box) captures, in its own process epoch, every
# TNC2 frame addressed to the station and serves them at /json/aprx. Same
# idempotency model as the bridge presslog: unique (source, boot_id, seq),
# cursor only optimizes the since= pull. Gate down (unit not installed) or a
# transient LAN blip must not fail the bridge poll -- degrade to 0 ingested.

def get_aprx_cursor(conn):
    # aprx_last_boot is a `uuid` column: return it in full (str) so it can
    # be written back unchanged. None when no row / never ingested.
    with conn.cursor() as c:
        c.execute("select aprx_last_seq, aprx_last_boot from radio.radio_ingest_checkpoints where source=%s",
                  (SOURCE,))
        row = c.fetchone()
    if not row or row[0] is None:
        return 0, None
    return row[0], (str(row[1]) if row[1] else None)


def set_aprx_cursor(conn, last_seq, last_boot, force_reset=False):
    # force_reset: boot epoch changed on the gate -> seq restarted, the old
    # (max of a different epoch) cursor must NOT survive via greatest().
    # (the seq expression must be literal SQL, not a bound param)
    if force_reset:
        sql = """
            insert into radio.radio_ingest_checkpoints (source, aprx_last_seq, aprx_last_boot, aprx_updated_at)
            values (%s, %s, %s, now())
            on conflict (source) do update
              set aprx_last_seq = excluded.aprx_last_seq,
                  aprx_last_boot = coalesce(excluded.aprx_last_boot,
                                            radio.radio_ingest_checkpoints.aprx_last_boot),
                  aprx_updated_at = now()
        """
    else:
        sql = """
            insert into radio.radio_ingest_checkpoints (source, aprx_last_seq, aprx_last_boot, aprx_updated_at)
            values (%s, %s, %s, now())
            on conflict (source) do update
              set aprx_last_seq = greatest(excluded.aprx_last_seq,
                                           coalesce(radio.radio_ingest_checkpoints.aprx_last_seq, 0)),
                  aprx_last_boot = coalesce(excluded.aprx_last_boot,
                                            radio.radio_ingest_checkpoints.aprx_last_boot),
                  aprx_updated_at = now()
        """
    with conn.cursor() as c:
        c.execute(sql, (SOURCE, last_seq, last_boot))
    conn.commit()


def upsert_aprx(conn, evs, boot_id):
    rows = []
    for e in evs:
        seq = int(e.get("seq", 0))
        if not seq:
            continue
        try:
            tsdt = dt.datetime.fromtimestamp(float(e["ts"]), tz=dt.timezone.utc)
        except (KeyError, TypeError, ValueError):
            tsdt = dt.datetime.now(dt.timezone.utc)
        rows.append((SOURCE, boot_id, seq, tsdt,
                     e.get("src"), e.get("dest"), e.get("path"), e.get("payload"), tsdt))
    if not rows:
        return 0
    sql = """
        insert into radio.aprs_packets
          (source, boot_id, seq, ts, src, dest, path, payload, received_at)
        values (%s,%s,%s,%s,%s,%s,%s,%s,%s)
        on conflict (source, boot_id, seq) do nothing
    """
    with conn.cursor() as c:
        n = 0
        for r in rows:
            c.execute(sql, r)
            n += c.rowcount
    conn.commit()
    return n


def _gate_get(path):
    with urllib.request.urlopen(GATE_URL + path, timeout=REQUEST_TIMEOUT_S) as r:
        return json.loads(r.read().decode())


def poll_aprx(conn):
    """One gate RX pull. Returns (fetched, ingested) or None if the gate is
    unreachable (pre-install / down) -- caller keeps polling the bridge.
    A gate restart is a new boot epoch with seq restarting at 1: if the
    stored cursor belongs to a different epoch, since=last-1 would silently
    drop this epoch's first packets, so we re-baseline (since=0)."""
    last, last_boot = get_aprx_cursor(conn)
    try:
        data = _gate_get(f"/json/aprx?since={max(last - 1, 0)}")
    except Exception as e:
        log(f"gate rx: unreachable ({e.__class__.__name__}); skipping")
        return None
    boot = data.get("boot_id")
    # full uuid comparison (column is uuid-typed); both are lowercase hex
    force_reset = bool(boot and last_boot and boot.lower() != last_boot.lower())
    if force_reset:
        # new epoch: seq restarts at 1; re-pull the whole ring, the
        # (source, boot_id, seq) unique keeps the upsert idempotent
        try:
            data = _gate_get("/json/aprx?since=0")
            last = 0
        except Exception:
            return None
    evs = sorted(data.get("events", []), key=lambda x: x.get("seq", 0))
    if not evs:
        return 0, 0
    if not boot:
        log("WARN: gate events without boot_id; skipping ingest")
        return len(evs), 0
    ins = upsert_aprx(conn, evs, boot)
    new_cursor = (max(e["seq"] for e in evs) if force_reset
                  else max(last, max(e["seq"] for e in evs)))
    set_aprx_cursor(conn, new_cursor, boot, force_reset=force_reset)
    return len(evs), ins


def purge(conn):
    with conn.cursor() as c:
        c.execute("select radio.retention_purge()")
        n = c.fetchone()[0]
    conn.commit()
    return n


def poll(conn):
    last = get_cursor(conn)
    data = http_json(f"/json/presslog?since={max(last - 1, 0)}")
    evs  = sorted(data.get("events", []), key=lambda x: x.get("seq", 0))
    st   = http_json("/json/state")
    boot = st.get("boot_id")

    if evs and boot:
        ins = upsert_events(conn, evs, boot)
    else:
        if evs:
            log("WARN: events without boot_id (bridge pre-stage3?); skipping ingest")
        ins = 0

    state_ins = upsert_state(conn, st)
    new_cursor = max(last, max([e.get("seq", 0) for e in evs] or [0]))
    set_cursor(conn, new_cursor, boot,
               dt.datetime.now(dt.timezone.utc).replace(second=0, microsecond=0))

    # Gate RX feed (station-addressed APRS packets) -- independent epoch,
    # independent cursor. Never let it break the bridge poll above.
    g = None
    if GATE_URL:
        try:
            g = poll_aprx(conn)
        except psycopg.OperationalError:
            raise   # let main()'s reconnection path handle it
        except Exception as e:
            log(f"gate rx poll error: {e!r}")
            try: conn.rollback()
            except Exception: pass
    log(f"fetched={len(evs)} events_ins={ins} state_ins={state_ins} "
        f"cursor={new_cursor} boot={str(boot)[:8]}"
        + (f" aprx_fetched={g[0]} aprx_ins={g[1]}" if g else ""))


def main():
    log(f"collector start: source={SOURCE} bridge={BRIDGE_URL} db={DB_HOST}:{DB_PORT}/{DBNAME}")
    conn = connect()
    last_purge = 0.0
    while True:
        t0 = time.time()
        try:
            poll(conn)
        except psycopg.OperationalError as e:
            log(f"DB error: {e!r}; reconnecting")
            try: conn.close()
            except Exception: pass
            time.sleep(5)
            conn = connect()
            continue
        except Exception as e:
            log(f"poll error: {e!r}")
            try: conn.rollback()   # aborted txn must end before the next poll
            except Exception: pass
        if time.time() - last_purge > PURGE_INTERVAL_S:
            try:
                n = purge(conn)
                if n: log(f"purge: removed {n} old rows")
                last_purge = time.time()
            except Exception as e:
                log(f"purge error: {e!r}")
        time.sleep(max(1.0, POLL_INTERVAL_S - (time.time() - t0)))


if __name__ == "__main__":
    main()
