-- radio_cap Stage 3: radio schema in the shared Supabase DB (isolated from the `public` schema).
-- Idempotent: safe to re-run. Apply as supabase_admin -d postgres (ON_ERROR_STOP=1).
\set ON_ERROR_STOP on
begin;

create schema if not exists radio;

create table if not exists radio.radio_ingest_checkpoints (
  source     text primary key,
  last_seq   bigint      not null default 0,
  last_boot  text,
  last_state_min timestamptz,
  updated_at timestamptz not null default now()
);

create table if not exists radio.radio_events (
  id         bigserial primary key,
  source     text        not null,   -- edge name (your edge box's host label)
  boot_id    uuid        not null,   -- bridge process epoch (new per bridge start)
  seq        bigint      not null,   -- bridge PRESS_LOG seq (per epoch)
  ts         timestamptz,            -- absolute time from the bridge
  kind       text        not null,   -- key / raw / inject-key / inject-raw / base-cmd
  hex        text,
  screen     int,
  code       int,
  payload    text,
  name       text,
  cmd        text,
  injected   boolean     not null default false,
  received_at timestamptz not null default now(),
  unique (source, boot_id, seq)
);
create index if not exists radio_events_ts_idx on radio.radio_events (ts);

create table if not exists radio.radio_state (
  id      bigserial primary key,
  source  text        not null,
  minute  timestamptz not null,      -- collector sample minute (floored)
  payload jsonb       not null
);
create unique index if not exists radio_state_minute_uq
  on radio.radio_state (source, minute);   -- one sample per source-minute (retention deletes prune)

-- grants: authenticated (future Stage-4 UI session) + postgres read; anon/public hold nothing.
-- postgres (the collector's connection role) gets write on all three + sequence usage:
-- GRANT is a no-op when re-run as a non-grantor, applied as supabase_admin.
grant select on radio.radio_events, radio.radio_state, radio.radio_ingest_checkpoints
  to authenticated, postgres;
grant insert, update, delete on radio.radio_events, radio.radio_state, radio.radio_ingest_checkpoints
  to postgres;
grant usage on schema radio to authenticated, postgres;
grant usage, select on radio.radio_events_id_seq, radio.radio_state_id_seq to postgres;
revoke all on radio.radio_events, radio.radio_state, radio.radio_ingest_checkpoints
  from public, anon;

drop function if exists radio.retention_purge();
create function radio.retention_purge() returns integer
  language plpgsql volatile
as $$
declare n int := 0; m int := 0;
begin
  set local lock_timeout = '60s';
  delete from radio.radio_events where ts < now() - interval '120 days';
  get diagnostics n = row_count;
  delete from radio.radio_state where minute < now() - interval '24 hours';
  get diagnostics m = row_count;
  return n + m;
end $$;
grant execute on function radio.retention_purge() to postgres;
revoke execute on function radio.retention_purge() from public, anon;

commit;

-- pg_cron (outside the migration transaction): nightly retention.
-- pg_cron 1.x on this deployment: cron.job requires nodename/nodeport NOT NULL.
select cron.unschedule('radio_retention_purge')
  where exists (select 1 from cron.job where jobname = 'radio_retention_purge');
delete from cron.job where jobname = 'radio_retention_purge';
insert into cron.job (schedule, command, nodename, nodeport, database, username, jobname)
  values ('47 3 * * *', 'select radio.retention_purge()',
          'localhost', '5432', 'postgres', 'supabase_admin', 'radio_retention_purge');
