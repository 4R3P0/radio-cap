/** Typed fetchers for the radio UI.
 *
 * Two planes, deliberately separate:
 *  - LIVE: the edge radio-bridge JSON API, reached same-origin through the
 *    nginx reverse proxy (/bridge-api/ -> <edge bridge>:8891). No CORS — the SPA and
 *    the API are served under one host by the radio pod. Control calls
 *    (POST press/inject/macro/capture) carry the Supabase session JWT
 *    (Authorization: Bearer); the bridge verifies it against the shared
 *    Supabase secret and stamps the actor on injected frames.
 *  - HISTORY: the `radio` schema in the shared Supabase DB (Stage 3).
 *    Read via PostgREST as the logged-in `authenticated` user; the shipper
 *    (Stage 4) writes it. Absent until Stage 4 lands -> the panel degrades
 *    to a hint instead of an error.
 */
import { supabase, } from './supabase.js';
import { HISTORY_CONFIGURED } from './config.js';

const API = '/bridge-api';

// Supabase access-token, registered by App on every session change. The
// bridge's control endpoints require it; read endpoints ignore it.
let _token = null;
export function setAccessToken(t) { _token = t || null; }

function authHeaders() {
  return _token ? { Authorization: 'Bearer ' + _token } : {};
}

async function jget(path, params) {
  const qs = params ? `?${new URLSearchParams(params)}` : '';
  const r = await fetch(`${API}${path}${qs}`, {
    cache: 'no-store',
    headers: authHeaders(),
  });
  if (!r.ok) throw new Error(`${path} ${r.status}`);
  return r.json();
}

/** Control call (inject/macro/press/capture). Bridge returns 401 without a
 *  valid session JWT; the SPA gate means a token is normally present. */
export async function jpost(path, body) {
  const r = await fetch(`${API}${path}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', ...authHeaders() },
    body: JSON.stringify(body || {}),
  });
  const out = await r.json().catch(() => ({}));
  if (!r.ok) {
    const e = new Error(out.error || `${path} ${r.status}`);
    e.status = r.status;
    throw e;
  }
  return out;
}

/* ------------------------------------------------------------------ *
 * LIVE plane — radio-bridge (edge)
 * ------------------------------------------------------------------ */

/** /json/state snapshot: ports, RPT, status line, freqs, rates, uptime. */
export const getState = () => jget('/json/state');

/** /json/presslog since a seq (poll cursor). events + next. */
export const getPressLog = (since = 0) =>
  jget('/json/presslog', { since: String(since) });

/** /json/capture — capture session state (active, label, dur, bytes, steps). */
export const getCapture = () => jget('/json/capture');

/** /json/capture/session — the most recent FINISHED session (dir + steps). */
export const getCaptureSession = () => jget('/json/capture/session');

/** POST /json/capture/start {label} — begin recording both raw directions. */
export const captureStart = (label) => jpost('/json/capture/start', { label });

/** POST /json/capture/stop — end the session; returns meta (dir, steps). */
export const captureStop = () => jpost('/json/capture/stop', {});

/** POST /json/capture/step {text} — timestamp an annotation ('pressed VFO').
 *  Returns the step {n, wall, epoch, text, actor} or ok:false. */
export const captureStep = (text) => jpost('/json/capture/step', { text });

/** /json/capture/list — every stored session, newest first
 *  {name, label, start_wall, duration_s, steps, bytes, size}. */
export const getCaptureList = () => jget('/json/capture/list');

/** POST /json/capture/delete {name} — remove one stored session (JWT-gated). */
export const captureDelete = (name) => jpost('/json/capture/delete', { name });

/* ------------------------------------------------------------------ *
 * RIG plane — rigctl / rigctld (CI-V) proxied by the radio-bridge
 * ------------------------------------------------------------------ */

/** GET /json/rig/state — full CI-V snapshot (live, freq, mode, rptr,
 *  ctcss/dcs, functions, levels…). `live=false` means CI-V is locked out
 *  (repeater mode engaged) or the rig is unpowered. Serves the cached
 *  snapshot (no CI-V read) while the auto-poll gate is OFF. */
export const getRigState = () => jget('/json/rig/state');

/** GET /json/rig/poll — auto-poll gate status {auto_poll, poll_wall}.
 *  Open read; the gate is SERVER-side (survives reloads and holds for
 *  background-paused tabs). */
export const getRigPoll = () => jget('/json/rig/poll');

/** POST /json/rig/poll {on} — start/stop the auto CI-V read loop.
 *  OFF = zero automated rigctl commands (clean button-press capture);
 *  single reads/writes via buttons still reach the rig. */
export const setRigPoll = (on) => jpost('/json/rig/poll', { on: !!on });

/** GET /json/rig/refresh — Manual Refresh: one forced fresh CI-V read,
 *  works whether or not the auto loop is running. */
export const getRigRefresh = () => jget('/json/rig/refresh');

/** GET /json/rig/log — newest-first ring of rigctl operations + actor. */
export const getRigLog = () => jget('/json/rig/log');

/** POST /json/rig/exec {op, args} — one CI-V write (JWT-gated).
 *  ops: freq | mode | split_freq | rptr_shift | rptr_offs | ctcss_tone |
 *       dcs_code | ctcss_sql | dcs_sql | func | level | powerstat | ptt | vfo */
export const rigExec = (op, args) => jpost('/json/rig/exec', { op, args });

/* ------------------------------------------------------------------ */
/* HEAD POWER — wireless-head display power via the edge GPIO          */
/* ------------------------------------------------------------------ */

/** POST /json/power/toggle {hold_s} — press the head's RJ12 pin 1 to ground
 *  for hold_s seconds (JWT-gated; actor stamped from the session). The head
 *  distinguishes press duration: a SHORT press (~2 s) powers it OFF, a LONG
 *  press (~4 s) powers it ON. Returns {ok, error, ...power state}. */
export const toggleHeadPower = (hold_s) =>
  jpost('/json/power/toggle', hold_s != null ? { hold_s } : {});

/** Recent shipped events (newest first).
 *  error.kind:
 *   'not-configured'  - build env missing (panel shows a setup hint)
 *   'unauthenticated' - RLS 403: history requires an email login
 *   'not-exposed'     - PostgREST has not exposed schema `radio` yet
 *   'empty'           - no events shipped yet (Stage 4 pending/idle)
 *
 *  NOTE: the `radio` schema is exposed to PostgREST only as an alternate
 *  schema, so it must be addressed with client.schema('radio').from(<table>)
 *  (-> Accept-Profile: radio + unqualified name). A schema-qualified path
 *  'radio.radio_events' 404s PGRST205 ("table 'public.radio.radio_events'").
 */
export async function getRecentEvents(limit = 50) {
  if (!HISTORY_CONFIGURED || !supabase)
    return { data: [], error: { kind: 'not-configured' } };
  const { data, error } = await supabase
    .schema('radio')
    .from('radio_events')
    .select('ts, source, seq, kind, hex, screen, code, name, cmd, injected')
    .order('ts', { ascending: false })
    .limit(limit);
  if (error) {
    if (/403|row-level|RLS|permission|pgrst.*insufficient/.test(String(error.message)))
      return { data: [], error: { kind: 'unauthenticated', message: error.message } };
    if (/404|does not exist|could not find/i.test(String(error.message)))
      return { data: [], error: { kind: 'not-exposed', message: error.message } };
    return { data: [], error: { kind: 'other', message: error.message } };
  }
  if (!data || !data.length)
    return { data: [], error: { kind: 'empty' } };
  return { data, error: null };
}

/** Newest collector sample per source (radio_state). */
export async function getLatestState() {
  if (!HISTORY_CONFIGURED || !supabase)
    return { data: [], error: { kind: 'not-configured' } };
  // radio_state is unique per (source, minute); one row per source-minute.
  // Fetch the recent slice and reduce client-side — the table is pruned
  // nightly to 24 h, so this stays tiny.
  const { data, error } = await supabase
    .schema('radio')
    .from('radio_state')
    .select('source, minute, payload')
    .order('minute', { ascending: false })
    .limit(200);
  if (error)
    return { data: [], error: { kind: 'other', message: error.message } };
  const bySource = new Map();
  for (const row of data || [])
    if (!bySource.has(row.source)) bySource.set(row.source, row);
  return { data: [...bySource.values()], error: null };
}

/** Newest ingest checkpoint (shipper liveness: last_seq / updated_at). */
export async function getIngestCheckpoints() {
  if (!HISTORY_CONFIGURED || !supabase)
    return { data: [], error: { kind: 'not-configured' } };
  const { data, error } = await supabase
    .schema('radio')
    .from('radio_ingest_checkpoints')
    .select('source, last_seq, updated_at')
    .order('updated_at', { ascending: false })
    .limit(5);
  if (error)
    return { data: [], error: { kind: 'other', message: error.message } };
  return { data: data || [], error: null };
}

/** Station APRS RX history (radio.aprs_packets, Stage 3b). Newest first.
 *  Rows are the TNC2 frames the aprs-gate captured whose destination is
 *  the station (IGATE_CALL-SSID by default, or the base call) -- i.e. the
 *  directed commands the station listens for, not the full RF broadcast
 *  stream. error.kind mirrors getRecentEvents:
 *   'not-configured' | 'unauthenticated' | 'not-exposed' | 'empty' | 'other'
 */
export async function getAprsRx(limit = 100) {
  if (!HISTORY_CONFIGURED || !supabase)
    return { data: [], error: { kind: 'not-configured' } };
  const { data, error } = await supabase
    .schema('radio')
    .from('aprs_packets')
    .select('ts, source, src, dest, path, payload')
    .order('ts', { ascending: false })
    .limit(limit);
  if (error) {
    if (/403|row-level|RLS|permission|pgrst.*insufficient/.test(String(error.message)))
      return { data: [], error: { kind: 'unauthenticated', message: error.message } };
    if (/404|does not exist|could not find/i.test(String(error.message)))
      return { data: [], error: { kind: 'not-exposed', message: error.message } };
    return { data: [], error: { kind: 'other', message: error.message } };
  }
  if (!data || !data.length)
    return { data: [], error: { kind: 'empty' } };
  return { data, error: null };
}

/* ------------------------------------------------------------------ *\
 * SCHEDULER — scheduled radio states
 *
 * Profiles are complete dual-VFO snapshots; schedules fire them on a
 * one-shot or cron time (edge-box local). The bridge thread does the
 * timed firing; this UI only manages profiles/schedules and can force
 * an apply. GETs are open reads; POSTs carry the session JWT via jpost.
 * ------------------------------------------------------------------ */

/** List saved profiles (complete dual-VFO snapshots). */
export const getProfiles = () => jget('/json/scheduler/profiles');

/** Create or update a profile (body = the full profile object, keyed by name). */
export const saveProfile = (profile) => jpost('/json/scheduler/profiles', profile);

/** Delete a profile by name (its schedules are disabled, not deleted). */
export const deleteProfile = (name) =>
  jpost('/json/scheduler/profiles/delete', { name });

/** Snapshot the full live state into a new/edited profile — the primary
 *  authoring path. Performs the one-shot Sub flip-read to fill VFO B's
 *  tone/DCS + per-band levels, reads radio-level fields, and takes XBAND RPT
 *  from the current decoded RPT state. Returns the written profile. */
export const captureProfile = (name) =>
  jpost('/json/scheduler/profiles/capture', { name });

/** List schedules (each carries a computed next_fire). */
export const getSchedules = () => jget('/json/scheduler/schedules');

/** Create or update a schedule (body = schedule object). */
export const saveSchedule = (schedule) => jpost('/json/scheduler/schedules', schedule);

/** Delete a schedule by id. */
export const deleteSchedule = (id) =>
  jpost('/json/scheduler/schedules/delete', { id });

/** Enable/disable a schedule. */
export const toggleSchedule = (id, enabled) =>
  jpost('/json/scheduler/schedules/toggle', { id, enabled });

/** Apply a profile immediately — test / "I'm here but want to force it".
 *  Body: { profile } or { schedule_id }. */
export const applyNow = (body) => jpost('/json/scheduler/apply-now', body);

/** List schedules with a pending auto-revert (revert_due + what restores). */
export const getReverts = () => jget('/json/scheduler/revert');

/** Clear a schedule's pending revert. */
export const cancelRevert = (id) =>
  jpost('/json/scheduler/revert/cancel', { id });
