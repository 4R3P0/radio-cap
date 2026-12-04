import { useCallback, useEffect, useRef, useState } from 'react';
import {
  getState, getPressLog, jpost,
  getRecentEvents, getLatestState, getIngestCheckpoints, getAprsRx,
} from '../lib/api.js';
import { HISTORY_CONFIGURED } from '../lib/config.js';
import { supabase } from '../lib/supabase.js';
import { fmtTs, fmtCount, timeAgo } from '../lib/format.js';
import { Pill, Kpi, Panel, Empty } from '../components/ui.jsx';
import RadioHead from './RigPanel.jsx';

// The edge box's radio bridge (live plane). Poll cadence:
//  state    1 s   — status/rates/RPT tick over
//  presslog 0.5 s — the event log is the whole point; near-realtime.
const STATE_MS = 1000;
const LOG_MS = 500;

const QUICK = [
  ['0x01', '0x03'], ['0x05', '0x05'], ['0x07', '0x05'],
  ['0x09', '0x06'], ['0x12', '0x03'], ['0x9b', '0x03'],
];

export default function RadioPage() {
  const [state, setState] = useState(null);
  const [stateErr, setStateErr] = useState(null);
  const [stateBusy, setStateBusy] = useState(false);

  const [events, setEvents] = useState([]);
  const [logErr, setLogErr] = useState(null);
  const cursor = useRef(0);        // last seq seen (poll cursor)
  const booted = useRef(false);    // first fetch primes the cursor

  const [busy, setBusy] = useState(null);   // in-flight action label
  const [flash, setFlash] = useState(null); // {ok, msg} transient action result
  const flashTimer = useRef(null);

  const notify = useCallback((ok, msg) => {
    setFlash({ ok, msg });
    if (flashTimer.current) clearTimeout(flashTimer.current);
    flashTimer.current = setTimeout(() => setFlash(null), 4000);
  }, []);

  /* ---------------- live: bridge state ---------------- */
  // Self-scheduling poller (see useLivePoll note below the press-log effect).
  useEffect(() => {
    let active = true;
    let timer = null;
    let inFlight = false;
    const load = async () => {
      if (inFlight) return;
      if (timer) { clearTimeout(timer); timer = null; } // coalesce with a pending tick
      inFlight = true;
      const first = !booted.current;
      if (!first) setStateBusy(true);
      try {
        const s = await getState();
        if (!active) return;
        setState(s); setStateErr(null);
        booted.current = true;
      } catch (e) {
        if (active) { setStateErr(e.message); if (first) booted.current = false; }
      } finally {
        inFlight = false;
        if (active) {
          if (!first) setStateBusy(false);
          timer = setTimeout(load, STATE_MS);
        }
      }
    };
    load();
    const onVis = () => { if (!document.hidden) load(); };
    document.addEventListener('visibilitychange', onVis);
    return () => {
      active = false;
      if (timer) clearTimeout(timer);
      document.removeEventListener('visibilitychange', onVis);
    };
  }, []);
  /* ---------------- live: press log (newest first) ---------------- */
  // Same polling pattern as the state effect: reschedule from each fetch
  // completion instead of setInterval, and re-poll immediately the moment
  // the tab becomes visible again. Browsers clamp setInterval to ~1/min in
  // backgrounded tabs, so a plain timer left the tiles frozen in the
  // background — they only looked "fixed" after a manual refresh (which
  // re-activates the tab). The visibility handler removes that refresh step.
  useEffect(() => {
    let active = true;
    let timer = null;
    let inFlight = false;
    const load = async () => {
      if (inFlight) return;
      if (timer) { clearTimeout(timer); timer = null; }
      inFlight = true;
      try {
        const { events: evs, next } = await getPressLog(cursor.current);
        if (!active) return;
        if (evs.length) {
          // The bridge returns each poll batch oldest-first (ring order off
          // the seq filter), so a naive [...evs, ...prev] prepends the batch
          // with its own most-recent at the BOTTOM of the batch — wrong when
          // >1 event lands in one 500 ms tick. Sort the merged buffer by
          // ts (sub-second epoch — the true event time, and it survives a
          // bridge restart's seq reset) descending, with seq as tiebreak, so
          // the table is strictly newest-first at all times.
          setEvents((prev) =>
            [...evs, ...prev]
              .sort((a, b) => ((b.ts || 0) - (a.ts || 0)) || ((b.seq || 0) - (a.seq || 0)))
              .slice(0, 120));
        }
        if (next) cursor.current = next;
        setLogErr(null);
      } catch (e) { if (active) setLogErr(e.message); }
      finally {
        inFlight = false;
        if (active) timer = setTimeout(load, LOG_MS);
      }
    };
    load();
    const onVis = () => { if (!document.hidden) load(); };
    document.addEventListener('visibilitychange', onVis);
    return () => {
      active = false;
      if (timer) clearTimeout(timer);
      document.removeEventListener('visibilitychange', onVis);
    };
  }, []);

  /* ---------------- actions (injected into the bridge, JWT carried) -------- */
  async function doPress(code, screen) {
    setBusy(`press ${code}`);
    try {
      const c = code.toLowerCase().startsWith('0x') ? code : '0x' + code;
      const res = await jpost('/json/press', {
        code: parseInt(c, 16),
        screen: (screen || '0x03').startsWith('0x') ? screen : '0x' + screen,
        hold_ms: 160,
      });
      notify(res.ok !== false, res.ok === false ? `inject failed: ${res.error}` : `injected ${c}`);
    } catch (e) { notify(false, e.message); }
    finally { setBusy(null); }
  }

  async function doMacro(name) {
    if (!window.confirm(`Play macro "${name}" onto the live bus?`)) return;
    setBusy(`macro ${name}`);
    try {
      const res = await jpost('/json/macro', { name });
      notify(res.ok !== false, res.ok === false ? `play failed: ${res.error}` : `macro ${name} done`);
    } catch (e) { notify(false, e.message); }
    finally { setBusy(null); }
  }

  /* ---------------- derived live values ---------------- */
  const up = state && state.ports && state.ports.base_up && state.ports.head_up;
  const rpt = state ? state.rpt : null;
  const names = (state && state.names) || {};
  const macros = (state && state.macros) || [];

  return (
    <div className="page">
      {/* the unified head unit: live display + every control in one panel.
          transient action text (busy / macro playing / done) renders on the
          fixed "action" row of the head LCD, so nothing below shifts. */}
      <RadioHead state={state} up={up} busy={busy} setBusy={setBusy} notify={notify} flash={flash}
                 events={events} logErr={logErr} stateErr={stateErr} />

        <KpiRow state={state} up={up} rpt={rpt} />

        {/* Scheduler panel now lives inside the radio head (RigPanel),
            directly above the Live event log. */}

        <Panel title="Inject as head" className="section-gap">
          <div className="note" style={{ marginTop: 0, marginBottom: 10 }}>
            Quick-press by code (screen context is part of the key id).
            Injection waits for an idle gap on the head line before writing.
            (The Live event log and Annotated capture now stream inside the
            radio head, just under the base→head / head→base cards.)
          </div>
          <div className="chip-grid">
            {QUICK.map(([code, screen]) => (
              <button key={code} className="chip" disabled={busy !== null}
                title={`Inject ${code} on screen ${screen}`}
                onClick={() => doPress(code, screen)}>
                {names[code] ? names[code].split(' (')[0] : code}
                <small>{code} · scr {screen}</small>
              </button>
            ))}
          </div>
          <div className="controls" style={{ marginTop: 12 }}>
            <span className="muted small">Macros (verified tap sequences):</span>
          </div>
          <div className="chip-grid">
            {macros.map((m) => (
              <button key={m} className="chip" disabled={busy !== null} onClick={() => doMacro(m)}>
                ▶ {m}
              </button>
            ))}
          </div>
        </Panel>

        <HistorySection />
    </div>
  );
}

/* ================= KPI row ================= */
function KpiRow({ state, up, rpt }) {
  if (!state) {
    return (
      <div className="grid cols-2">
        {['Bridge', 'RPT state'].map((l) => (
          <div className="card kpi" key={l}>
            <div className="label">{l}</div>
            <div className="value" style={{ opacity: .4 }}>—</div>
            <div className="sub">connecting…</div>
          </div>
        ))}
      </div>
    );
  }
  return (
    <div className="grid cols-2">
      <Kpi
        label="Bridge"
        tip="Both CP2102 adapters up and the software cross-wire is forwarding in both directions."
        value={up ? 'LIVE' : 'DOWN'}
        valueCls={up ? 'value' : 'value'}
        sub={
          up
            ? <span style={{ color: 'var(--green)' }}>base {state.port_base} · head {state.port_head}</span>
            : <span style={{ color: 'var(--red)' }}>{state.ports.base_err || state.ports.head_err || 'port issue'}</span>
        }
      />
      <Kpi
        label="RPT (repeater)"
        tip="Cross-band repeater mode, decoded live from the base 01 94 status blink."
        value={rpt === null ? '—' : rpt ? 'ON' : 'OFF'}
        sub={rpt === true ? 'repeating other-band' : 'normal mode'}
      />
    </div>
  );
}

/* ================= history plane (Supabase radio schema) ================= */
function HistorySection() {
  const [session, setSession] = useState(null);
  const [auth, setAuth] = useState('loading'); // loading | anon | authed
  const [email, setEmail] = useState('');
  const [pw, setPw] = useState('');
  const [authErr, setAuthErr] = useState(null);
  const [authBusy, setAuthBusy] = useState(false);

  const [events, setEvents] = useState(null);
  const [evErr, setEvErr] = useState(null);
  const [aprx, setAprx] = useState(null);
  const [aprxErr, setAprxErr] = useState(null);
  const [cp, setCp] = useState(null);      // checkpoints
  const [latest, setLatest] = useState(null); // newest radio_state per source

  const historyEnabled = HISTORY_CONFIGURED;

  // Track auth session.
  useEffect(() => {
    if (!supabase) { setAuth('anon'); return; }
    let unsub = null;
    supabase.auth.getSession().then(({ data }) => {
      if (!unsub) unsub = supabase.auth.onAuthStateChange((_e, s) => setSession(s));
      setSession(data.session);
      setAuth(data.session ? 'authed' : 'anon');
    });
    return () => { if (unsub && unsub.data) unsub.data.subscription.unsubscribe(); };
  }, []);

  // Fetch history only when we have a session (or anon to surface the RLS hint).
  useEffect(() => {
    if (!historyEnabled) return;
    let active = true;
    const load = async () => {
      const [ev, rx, ck] = await Promise.all([getRecentEvents(50), getAprsRx(100), getIngestCheckpoints()]);
      if (!active) return;
      setEvents(ev.data); setEvErr(ev.error);
      setAprx(rx.data); setAprxErr(rx.error);
      if (ck.data) setCp(ck.data);
    };
    load();
    const t = setInterval(load, 15000);
    return () => { active = false; clearInterval(t); };
  }, [historyEnabled, auth, session]);

  async function login() {
    if (!supabase) return;
    setAuthBusy(true); setAuthErr(null);
    try {
      const { error } = await supabase.auth.signInWithPassword({ email, password: pw });
      if (error) setAuthErr(error.message);
    } catch (e) { setAuthErr(e.message); }
    finally { setAuthBusy(false); }
  }
  async function logout() {
    if (supabase) await supabase.auth.signOut();
  }

  const who = session && session.user && session.user.email;

  return (
    <Panel title="History (Supabase radio schema)" className="section-gap"
      action={
        historyEnabled
          ? auth === 'authed'
            ? <button className="btn" onClick={logout} title={who}>sign out · {who ? who.split('@')[0] : ''}</button>
            : <Pill cls="amber">login required</Pill>
          : <Pill cls="offline">not configured</Pill>
      }
    >
      {!historyEnabled ? (
        <Empty title="History not configured" hint={<>The build has no <code>VITE_SUPABASE_URL</code> / <code>VITE_SUPABASE_ANON_KEY</code>. The live plane above is fully functional; history (shipped events) appears once the build env is set.</>} />
      ) : auth === 'loading' ? (
        <Empty title="Checking session…" />
      ) : auth === 'anon' ? (
        <div className="login-form" style={{ margin: '0 auto' }}>
          <div className="note">
            The live radio events are RLS-scoped to <b>authenticated</b> (email login).
            Sign in to see the shipped history. The live panel above does not require login.
          </div>
          {authErr && <div className="login-err">{authErr}</div>}
          <label className="field"><span>Email</span>
            <input type="email" value={email} onChange={(e) => setEmail(e.target.value)} placeholder="you@example.com" autoComplete="username" />
          </label>
          <label className="field"><span>Password</span>
            <input type="password" value={pw} onChange={(e) => setPw(e.target.value)} placeholder="••••••••" autoComplete="current-password" onKeyDown={(e) => e.key === 'Enter' && login()} />
          </label>
          <button className="btn primary" style={{ width: '100%' }} disabled={authBusy || !email || !pw} onClick={login}>
            {authBusy ? 'signing in…' : 'sign in'}
          </button>
        </div>
      ) : (
        <>
          <ShipperLiveness cp={cp} latest={latest} />
          <div className="section-gap">
            <AprsRxTable packets={aprx || []} err={aprxErr} />
          </div>
          <div className="section-gap">
            {evErr && evErr.kind === 'empty' ? (
              <Empty title="No shipped events yet" hint={<>The shipper (Stage 4) has not written the <code>radio.radio_events</code> table. Live activity is visible in the log above; it will land here once the collector starts shipping.</>} />
            ) : evErr ? (
              <Empty title="History unavailable" hint={<><code>{evErr.kind}</code><br/>{evErr.message}</>} />
            ) : (
              <HistoryTable events={events || []} />
            )}
          </div>
        </>
      )}
    </Panel>
  );
}

function ShipperLiveness({ cp, latest }) {
  if (!cp || !cp.length) {
    return <div className="note">Waiting for the first collector checkpoint in <code>radio.radio_ingest_checkpoints</code>.</div>;
  }
  return (
    <div style={{ display: 'flex', gap: 18, flexWrap: 'wrap' }}>
      {cp.map((c) => (
        <div key={c.source} className="muted small">
          <b style={{ color: 'var(--text)' }}>{c.source}</b> · last_seq {fmtCount(c.last_seq)} · updated {timeAgo(c.updated_at)}
        </div>
      ))}
    </div>
  );
}

function HistoryTable({ events }) {
  if (!events.length) return null;
  return (
    <div className="scroll-y">
      <table className="data">
        <thead>
          <tr>
            <th>ts</th><th>source</th><th>type</th><th>code/cmd</th><th>name</th><th className="num">seq</th>
          </tr>
        </thead>
        <tbody>
          {events.map((e, i) => (
            <tr key={`${e.source}-${e.seq}-${i}`}>
              <td className="muted">{fmtTs(e.ts)}</td>
              <td className="muted">{e.source}</td>
              <td>
                {e.kind === 'base-cmd' ? <span className="tag cmd">base cmd</span>
                  : e.injected ? <span className="tag inj">inject</span>
                    : <span className="tag phys">key</span>}
              </td>
              <td className="mono">{e.kind === 'base-cmd' ? (e.cmd || e.payload) : (e.hex || (e.code ?? '—'))}</td>
              <td className="muted">{e.name ? e.name.split(' (')[0] : (e.desc || '')}</td>
              <td className="num muted">{fmtCount(e.seq)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

/** APRS RX history (Stage 3b): the TNC2 packets addressed to the station
 *  that the edge gate captured (radio.aprs_packets). Distinct from the radio
 *  event log above — this is radio-traffic received on the air, not serial
 *  bridge events. Empty state explains the pipeline; the table is the
 *  deliverable. */
function AprsRxTable({ packets, err }) {
  if (err && err.kind === 'not-exposed') {
    return <Empty title="APRS RX not exposed" hint={<>PostgREST has not exposed <code>radio.aprs_packets</code> yet. <code>{err.message}</code></>} />;
  }
  if (err && err.kind === 'other') {
    return <Empty title="APRS RX unavailable" hint={<><code>{err.kind}</code><br/>{err.message}</>} />;
  }
  if (!packets.length) {
    return (
      <Empty title="No APRS packets received yet"
        hint={<>Station-directed packets the gate captures into <code>radio.aprs_packets</code>
        appear here (dest = your station callsign + SSID). The gate must be
        running in RX mode on the edge box and the collector shipping them; broadcast / 3rd-party
        traffic is intentionally not recorded.</>} />
    );
  }
  return (
    <div>
      <div className="note" style={{ marginBottom: 8 }}>
        <b style={{ color: 'var(--text)' }}>APRS RX history</b> — {fmtCount(packets.length)} packet(s),
        newest first. Destinations matched to the station.
      </div>
      <div className="scroll-y">
        <table className="data">
          <thead>
            <tr>
              <th>ts</th><th>from</th><th>to</th><th>path</th><th>payload</th>
            </tr>
          </thead>
          <tbody>
            {packets.map((p, i) => (
              <tr key={`${p.source}-${p.src}-${p.ts}-${i}`}>
                <td className="muted">{fmtTs(p.ts)}</td>
                <td className="mono">{p.src || '—'}</td>
                <td className="mono">{p.dest || '—'}</td>
                <td className="mono muted">{(p.path && p.path !== p.dest) ? p.path : ''}</td>
                <td className="mono">{p.payload || '—'}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}
