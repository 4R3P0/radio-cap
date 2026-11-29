-- radio_cap Stage 3b: APRS RX history table (packets addressed to the station).
-- Idempotent: safe to re-run. Apply as supabase_admin -d postgres (ON_ERROR_STOP=1).
--
-- Captures only TNC2 frames the gate sees whose DESTINATION is the station
-- (IGATE_CALL-SSID by default, or the base call) -- i.e. the command/directed
-- packets the station listens for, not the full RF broadcast stream. The gate
-- filters by destination and tags each with (boot_id, seq); the center collector
-- polls the gate's /json/aprx and upserts here with the same epoch-safe
-- idempotency model as radio_events.
\set ON_ERROR_STOP on
begin;

create table if not exists radio.aprs_packets (
  id          bigserial primary key,
  source      text        not null,   -- edge name (your edge box's host label)
  boot_id     uuid        not null,   -- gate process epoch (new per gate start)
  seq         bigint      not null,   -- gate APRX_LOG seq (per epoch)
  ts          timestamptz,            -- absolute time of the packet on the gate
  src         text,                   -- sender callsign
  dest        text,                   -- destination callsign (station-matched)
  path        text,                   -- full 'DEST,VIA,...' string
  payload     text,                   -- packet payload (after the colon)
  received_at timestamptz not null default now(),
  unique (source, boot_id, seq)
);
create index if not exists aprs_packets_ts_idx on radio.aprs_packets (ts);

-- grants: mirror radio_events -- authenticated (Stage-5 UI session) + postgres
-- read; postgres write + sequence usage; anon/public hold nothing.
grant select on radio.aprs_packets to authenticated, postgres;
grant insert, update, delete on radio.aprs_packets to postgres;
grant usage, select on radio.aprs_packets_id_seq to postgres;
revoke all on radio.aprs_packets from public, anon;

-- extend nightly retention to also bound the APRS RX table (90 days).
drop function if exists radio.retention_purge();
create function radio.retention_purge() returns integer
  language plpgsql volatile
as $$
declare n int := 0; m int := 0; a int := 0;
begin
  set local lock_timeout = '60s';
  delete from radio.radio_events where ts < now() - interval '120 days';
  get diagnostics n = row_count;
  delete from radio.radio_state where minute < now() - interval '24 hours';
  get diagnostics m = row_count;
  delete from radio.aprs_packets where ts < now() - interval '90 days';
  get diagnostics a = row_count;
  return n + m + a;
end $$;
grant execute on function radio.retention_purge() to postgres;
revoke execute on function radio.retention_purge() from public, anon;

commit;

-- Separate ingest cursor for the GATE RX feed. The gate process has its own
-- boot_id/seq epoch (independent of the bridge's), so its cursor cannot share
-- the events last_seq/last_boot columns. Idempotent column adds.
alter table radio.radio_ingest_checkpoints
  add column if not exists aprx_last_seq    bigint;
alter table radio.radio_ingest_checkpoints
  add column if not exists aprx_last_boot   uuid;
alter table radio.radio_ingest_checkpoints
  add column if not exists aprx_updated_at  timestamptz;

-- pg_cron job already exists (radio_retention_purge) and calls this function;
-- no new job needed -- the function now also prunes radio.aprs_packets.
