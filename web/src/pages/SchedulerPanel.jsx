/** Scheduler — scheduled radio states.
 *
 * A sibling panel to the radio head: manage complete dual-VFO "profiles"
 * and the schedules that fire them on a one-shot or cron time. The bridge
 * thread does the timed firing — this UI only manages profiles/schedules
 * and can force an apply ("Apply now"). It polls /json/scheduler/* on an
 * interval exactly like the rest of the console (self-scheduling
 * setTimeout, not setInterval, so a backgrounded tab doesn't freeze it).
 *
 * Two sub-panels:
 *   - Profiles: "Capture current state" is the primary authoring path
 *     (fills both VFOs + radio-level + XBAND RPT from the live radio); then
 *     edit any field, delete.
 *   - Schedules: create from a profile (one-shot or recurring preset /
 *     custom cron), enable/disable, delete, "Apply now", and an optional
 *     auto-revert ("revert after N minutes") with a live armed indicator.
 */
import { useCallback, useEffect, useState } from 'react';
import { Panel, Pill, Empty } from '../components/ui.jsx';
import {
  getProfiles, saveProfile, deleteProfile, captureProfile,
  getSchedules, saveSchedule, deleteSchedule, toggleSchedule,
  applyNow, getReverts, cancelRevert,
} from '../lib/api.js';
import { fmtFreqHz, mhzToHz } from '../lib/format.js';

const POLL_MS = 3000;
const MODES = ['FM', 'AM', 'WFM', 'CW', 'RTTY', 'PSK31', 'FSK', 'DATA'];
// Standard CTCSS / DCS value lists (same as the head's function chips).
const CTSS_TONES = ['67.0','69.3','71.9','74.4','77.0','79.7','82.5','85.4','88.5','91.5','94.8','97.4','100.0','103.5','107.2','110.9','114.8','118.8','123.0','127.3','131.8','136.5','141.3','146.2','151.4','156.7','159.8','162.2','165.5','167.9','171.3','173.8','177.3','179.9','183.5','186.2','189.9','192.8','196.6','199.5','203.5','206.5','210.7','218.1','225.7','229.1','233.6','241.8','250.3','254.1'];
const DCS_CODES = ['023','025','026','031','032','036','043','047','050','051','053','054','065','071','072','073','074','114','115','116','122','125','131','132','134','143','145','152','155','156','162','165','172','174','205','212','223','225','226','243','244','245','246','251','252','255','261','263','265','266','271','274','306','311','315','325','331','332','343','346','351','356','364','365','371','411','412','413','423','431','432','445','446','452','454','455','462','464','465','466','503','506','516','523','526','532','546','565','606','612','624','627','631','632','654','662','664','703','712','723','731','732','734','743','754'];
const DOW = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];

/* ---------------- small formatting helpers ---------------- */

/** Human next-fire line: "Mon 19:00" / "one-shot Dec 1 19:00". */
function fmtNextFire(s) {
  if (!s) return '—';
  const nf = s.next_fire || (s.once ? s.once : null);
  if (!nf) return s.enabled ? 'pending' : 'disabled';
  const d = new Date(nf);
  if (Number.isNaN(d.getTime())) return String(nf);
  const hm = `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`;
  const label = s.once ? `one-shot ${DOW[d.getDay()]} ${d.getMonth() + 1}/${d.getDate()} ${hm}`
                       : `${DOW[d.getDay()]} ${hm}`;
  return s.enabled ? label : `disabled (${label})`;
}

/** cron spec -> short human line ("daily 19:00", "Mon/Wed 19:00", raw). */
function fmtCron(spec) {
  if (!spec) return '';
  const p = String(spec).trim().split(/\s+/);
  if (p.length !== 5) return spec;
  const [mi, hr, dom, mon, dow] = p;
  const t = `${hr.padStart(2, '0')}:${mi.padStart(2, '0')}`;
  if (dom === '*' && mon === '*') {
    if (dow === '*') return `daily ${t}`;
    const days = [];
    for (let i = 0; i < 7; i++) if (dow.split(',').includes(String(i))) days.push(DOW[i]);
    return `${days.join('/')} ${t}`;
  }
  return spec;
}

/** datetime-local value ("2026-12-01T19:00") from an ISO string, local tz. */
function toLocalInput(iso) {
  if (!iso) return '';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return '';
  const p = (n) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}T${p(d.getHours())}:${p(d.getMinutes())}`;
}

/* ---------------- profile editor ---------------- */

function emptyVfo() {
  return { freq_hz: null, mode: 'FM', passband: null, ctcss_tone_hz: null,
           ctcss_sql: 0, dcs_code: null, dcs_sql: 0, af: null, sql: null, rfpower: null };
}
function emptyProfile(name) {
  return { name, description: '', vfo_a: emptyVfo(), vfo_b: emptyVfo(),
           radio: { active_vfo: 'A', powerstat: 1, split: null, rptr_shift: null,
                    rptr_offs_hz: null, func_vox: 0, func_tone: 0, func_dual_watch: 1,
                    level_micgain: null, level_voxgain: null },
           xband_rpt: null, macros: [] };
}

/** One per-VFO field group (freq/mode/width + sub-audible + per-band levels). */
function VfoFields({ label, v, set }) {
  const setF = (k, val) => set({ ...v, [k]: val });
  // sub-audible type derived from which value+flag is active
  const sqlType = v.dcs_code && v.dcs_sql ? 'DSQL' : v.ctcss_tone_hz && v.ctcss_sql ? 'TSQL'
                 : v.ctcss_tone_hz ? 'TONE' : 'none';
  const setSql = (type) => {
    if (type === 'none') set({ ...v, ctcss_tone_hz: null, ctcss_sql: 0, dcs_code: null, dcs_sql: 0 });
    else if (type === 'TONE') set({ ...v, dcs_code: null, dcs_sql: 0, ctcss_sql: 1 });
    else if (type === 'TSQL') set({ ...v, dcs_code: null, dcs_sql: 0, ctcss_sql: 1 });
    else if (type === 'DSQL') set({ ...v, ctcss_tone_hz: null, ctcss_sql: 0, dcs_sql: 1 });
  };
  return (
    <div className="sched-vfo">
      <div className="sched-vfo-h">{label}</div>
      <div className="fieldrow">
        <label className="field inline"><span>Freq MHz</span>
          <input inputMode="decimal" value={v.freq_hz ? (v.freq_hz / 1e6) : ''} placeholder="145.550"
            onChange={(e) => { const hz = mhzToHz(e.target.value); setF('freq_hz', hz); }} /></label>
        <label className="field inline"><span>Mode</span>
          <select value={v.mode} onChange={(e) => setF('mode', e.target.value)}>
            {MODES.map((m) => <option key={m}>{m}</option>)}
          </select></label>
        <label className="field inline"><span>Width kHz</span>
          <input inputMode="decimal" value={v.passband != null ? (v.passband / 1000) : ''} placeholder="15"
            onChange={(e) => setF('passband', e.target.value === '' ? null : Math.round(Number(e.target.value) * 1000))} /></label>
      </div>
      <div className="fieldrow">
        <label className="field inline"><span>Sub-audible</span>
          <select value={sqlType} onChange={(e) => setSql(e.target.value)}>
            <option value="none">none</option><option value="TONE">tx tone (TONE)</option>
            <option value="TSQL">rx+tx CTCSS (TSQL)</option><option value="DSQL">rx DCS (DSQL)</option>
          </select></label>
        {(sqlType === 'TONE' || sqlType === 'TSQL') && (
          <label className="field inline"><span>Tone Hz</span>
            <select value={v.ctcss_tone_hz ? String(v.ctcss_tone_hz) : ''}
              onChange={(e) => setF('ctcss_tone_hz', e.target.value === '' ? null : Number(e.target.value))}>
              <option value="">—</option>
              {CTSS_TONES.map((t) => <option key={t} value={Number(t)}>{t}</option>)}
            </select></label>)}
        {sqlType === 'DSQL' && (
          <label className="field inline"><span>DCS code</span>
            <select value={v.dcs_code ?? ''}
              onChange={(e) => setF('dcs_code', e.target.value === '' ? null : Number(e.target.value))}>
              <option value="">—</option>
              {DCS_CODES.map((c) => <option key={c} value={Number(c)}>{c}</option>)}
            </select></label>)}
      </div>
      <div className="fieldrow">
        <label className="field inline"><span>AF lvl</span>
          <input inputMode="decimal" step="0.05" value={v.af ?? ''} placeholder="leave as-is"
            onChange={(e) => setF('af', e.target.value === '' ? null : Number(e.target.value))} /></label>
        <label className="field inline"><span>Squelch</span>
          <input inputMode="decimal" step="0.05" value={v.sql ?? ''} placeholder="leave as-is"
            onChange={(e) => setF('sql', e.target.value === '' ? null : Number(e.target.value))} /></label>
        <label className="field inline"><span>RF power</span>
          <input inputMode="decimal" step="0.05" value={v.rfpower ?? ''} placeholder="leave as-is"
            onChange={(e) => setF('rfpower', e.target.value === '' ? null : Number(e.target.value))} /></label>
      </div>
    </div>
  );
}

function ProfileEditor({ initial, profiles, onDone, onCancel, notify }) {
  const [p, setP] = useState(initial);
  const [saving, setSaving] = useState(false);
  const setVfoA = (v) => setP((x) => ({ ...x, vfo_a: v }));
  const setVfoB = (v) => setP((x) => ({ ...x, vfo_b: v }));
  const setRadio = (k, val) => setP((x) => ({ ...x, radio: { ...x.radio, [k]: val } }));

  const save = async () => {
    if (!p.name.trim()) { notify(false, 'Profile needs a name'); return; }
    setSaving(true);
    try {
      // The store keys profiles by name (name is not stored in the object).
      // If the name changed, tell the server the old key so it renames
      // instead of cloning (and re-points dependent schedules).
      const body = { ...p, name: p.name.trim() };
      if (initial && initial.name && initial.name !== body.name) {
        body.prev_name = initial.name;
      }
      await saveProfile(body);
      notify(true, `Saved profile “${body.name}”`);
      onDone();
    } catch (e) { notify(false, `Save: ${e.message}`); }
    finally { setSaving(false); }
  };

  return (
    <div className="sched-editor">
      <div className="fieldrow">
        <label className="field inline"><span>Name</span>
          <input value={p.name} onChange={(e) => setP({ ...p, name: e.target.value })} placeholder="Monday Net" /></label>
        <label className="field inline grow"><span>Description</span>
          <input value={p.description || ''} onChange={(e) => setP({ ...p, description: e.target.value })}
            placeholder="A: 145.550 FM CTCSS 100.0 / B: 445.925 FM DCS 233 — XBAND RPT ON" /></label>
      </div>
      <VfoFields label="VFO A (Main)" v={p.vfo_a} set={setVfoA} />
      <VfoFields label="VFO B (Sub)" v={p.vfo_b} set={setVfoB} />
      <div className="sched-vfo">
        <div className="sched-vfo-h">Radio-level</div>
        <div className="fieldrow">
          <label className="field inline"><span>Active VFO</span>
            <select value={p.radio.active_vfo} onChange={(e) => setRadio('active_vfo', e.target.value)}>
              <option value="A">A (Main)</option><option value="B">B (Sub)</option>
            </select></label>
          <label className="field inline"><span>Power</span>
            <select value={p.radio.powerstat} onChange={(e) => setRadio('powerstat', Number(e.target.value))}>
              <option value={1}>on</option><option value={0}>off</option>
            </select></label>
          <label className="field inline"><span>Rptr shift</span>
            <select value={p.radio.rptr_shift ?? ''} onChange={(e) => setRadio('rptr_shift', e.target.value || null)}>
              <option value="">leave as-is</option><option value="-">-</option><option value="+">+</option>
            </select></label>
          <label className="field inline"><span>Rptr offset Hz</span>
            <input inputMode="numeric" value={p.radio.rptr_offs_hz ?? ''} placeholder="leave as-is"
              onChange={(e) => setRadio('rptr_offs_hz', e.target.value === '' ? null : Number(e.target.value))} /></label>
        </div>
        <div className="fieldrow">
          {['func_vox', 'func_tone', 'func_dual_watch'].map((k) => (
            <label key={k} className="sched-check">
              <input type="checkbox" checked={!!p.radio[k]}
                onChange={(e) => setRadio(k, e.target.checked ? 1 : 0)} />
              {k === 'func_vox' ? 'VOX' : k === 'func_tone' ? 'TONE' : 'Dual watch'}
            </label>
          ))}
        </div>
      </div>
      <div className="sched-vfo">
        <div className="sched-vfo-h">Head-wire (macro-driven)</div>
        <div className="fieldrow">
          <label className="field inline"><span>XBAND RPT</span>
            <select value={p.xband_rpt === null ? '' : String(p.xband_rpt)}
              onChange={(e) => setP({ ...p, xband_rpt: e.target.value === '' ? null : (e.target.value === 'true') })}>
              <option value="">leave as-is</option><option value="true">ON</option><option value="false">OFF</option>
            </select></label>
          <label className="field inline grow"><span>Extra macros (comma-sep)</span>
            <input value={(p.macros || []).join(', ')}
              onChange={(e) => setP({ ...p, macros: e.target.value.split(',').map((s) => s.trim()).filter(Boolean) })}
              placeholder="XBAND RPT ON" /></label>
        </div>
      </div>
      <div className="sched-editor-actions">
        <button className="btn primary" disabled={saving} onClick={save}>{saving ? 'Saving…' : 'Save profile'}</button>
        <button className="btn" onClick={onCancel}>Cancel</button>
      </div>
    </div>
  );
}

/* ---------------- schedule editor ---------------- */

function emptySchedule(profileName) {
  return { id: '', profile: profileName || '', enabled: true, type: 'cron',
           cron: '0 19 * * 1', once: '', revert_after_min: null, revert_profile: '' };
}

function ScheduleEditor({ initial, profiles, onDone, onCancel, notify }) {
  const [s, setS] = useState(initial);
  const [saving, setSaving] = useState(false);
  const set = (k, v) => setS((x) => ({ ...x, [k]: v }));

  // recurring presets just set the cron expression (always editable for custom)
  const applyPreset = (kind) => {
    if (kind === 'daily') set('cron', '0 19 * * *');
    else if (kind === 'weekly') set('cron', '0 19 * * 1');
    // 'custom' -> nothing to set; the cron field is always editable below
  };

  const save = async () => {
    if (!s.profile) { notify(false, 'Pick a profile to apply'); return; }
    if (s.type === 'once' && !s.once) { notify(false, 'Set the one-shot time'); return; }
    if (s.type !== 'once' && !String(s.cron || '').trim()) { notify(false, 'Enter a cron expression'); return; }
    setSaving(true);
    try {
      const body = {
        id: s.id || null,
        profile: s.profile,
        enabled: !!s.enabled,
        once: s.type === 'once' ? new Date(s.once).toISOString() : null,
        cron: s.type === 'once' ? null : s.cron.trim(),
        revert: s.revert_after_min ? { after_min: Number(s.revert_after_min), profile: s.revert_profile || null } : null,
      };
      await saveSchedule(body);
      notify(true, `Saved schedule for “${s.profile}”`);
      onDone();
    } catch (e) { notify(false, `Save: ${e.message}`); }
    finally { setSaving(false); }
  };

  return (
    <div className="sched-editor">
      <div className="fieldrow">
        <label className="field inline"><span>Profile</span>
          <select value={s.profile} onChange={(e) => set('profile', e.target.value)}>
            <option value="">— pick —</option>
            {profiles.map((p) => <option key={p.name}>{p.name}</option>)}
          </select></label>
        <label className="field inline"><span>Repeat</span>
          <select value={s.type} onChange={(e) => set('type', e.target.value)}>
            <option value="cron">recurring</option><option value="once">one-shot</option>
          </select></label>
      </div>
      {s.type === 'once' ? (
        <div className="fieldrow">
          <label className="field inline"><span>Fire at (local)</span>
            <input type="datetime-local" value={toLocalInput(s.once)}
              onChange={(e) => set('once', e.target.value)} /></label>
        </div>
      ) : (
        <div className="fieldrow">
          <div className="chip-grid" style={{ flexWrap: 'nowrap' }}>
            {[['daily', '0 19 * * *'], ['weekly', '0 19 * * 1'], ['custom', '']].map(([k, val]) => (
              <button key={k} className={`chip ${s.cron === val ? 'chip-on' : ''}`} onClick={() => applyPreset(k)}>
                {k === 'daily' ? 'Daily 19:00' : k === 'weekly' ? 'Mon 19:00' : 'Custom cron'}
              </button>
            ))}
          </div>
          <label className="field inline grow"><span>Cron (5-field, local TZ)</span>
            <input value={s.cron} onChange={(e) => set('cron', e.target.value)} placeholder="0 19 * * 1" /></label>
        </div>
      )}
      <div className="fieldrow">
        <label className="sched-check"><input type="checkbox" checked={!!s.enabled}
          onChange={(e) => set('enabled', e.target.checked)} /> enabled</label>
      </div>
      <div className="sched-vfo">
        <div className="sched-vfo-h">Auto-revert (optional)</div>
        <div className="fieldrow">
          <label className="field inline"><span>Revert after (min)</span>
            <input inputMode="numeric" value={s.revert_after_min ?? ''} placeholder="off"
              onChange={(e) => set('revert_after_min', e.target.value === '' ? null : Number(e.target.value))} /></label>
          {s.revert_after_min && (
            <label className="field inline grow"><span>Restore to</span>
              <select value={s.revert_profile || ''} onChange={(e) => set('revert_profile', e.target.value)}>
                <option value="">pre-apply baseline (default)</option>
                {profiles.map((p) => <option key={p.name} value={p.name}>{p.name}</option>)}
              </select></label>
          )}
        </div>
      </div>
      <div className="sched-editor-actions">
        <button className="btn primary" disabled={saving} onClick={save}>{saving ? 'Saving…' : 'Save schedule'}</button>
        <button className="btn" onClick={onCancel}>Cancel</button>
      </div>
    </div>
  );
}

/* ---------------- main panel ---------------- */

export default function SchedulerPanel({ notify }) {
  const [profiles, setProfiles] = useState([]);
  const [schedules, setSchedules] = useState([]);
  const [reverts, setReverts] = useState([]);
  const [err, setErr] = useState(null);
  const [busy, setBusy] = useState(null);
  const [editingProfile, setEditingProfile] = useState(null);   // profile obj or null
  const [newProfileName, setNewProfileName] = useState('');
  const [editingSched, setEditingSched] = useState(null);       // schedule obj or null

  const refresh = useCallback(async () => {
    try {
      const [pr, sc, rv] = await Promise.all([getProfiles(), getSchedules(), getReverts()]);
      const profList = Object.values(pr.profiles || pr || {});
      const schedList = Object.values(sc.schedules || sc || {});
      setProfiles(Array.isArray(profList) ? profList : []);
      setSchedules(Array.isArray(schedList) ? schedList : []);
      setReverts(Array.isArray(rv.reverts || rv) ? (rv.reverts || rv) : []);
      setErr(null);
    } catch (e) {
      // 401/404 before the bridge routes land -> degrade to a hint, not an error.
      setErr(e.message);
    }
  }, []);

  // self-scheduling poll (see RadioPage): reschedule from completion so a
  // backgrounded tab (where timers are clamped) doesn't freeze the panel.
  useEffect(() => {
    let active = true, timer = null, inFlight = false;
    const load = async () => {
      if (inFlight) return;
      if (timer) { clearTimeout(timer); timer = null; }
      inFlight = true;
      try { await refresh(); } catch { /* keep last */ }
      finally { inFlight = false; if (active) timer = setTimeout(load, POLL_MS); }
    };
    load();
    const onVis = () => { if (!document.hidden) load(); };
    document.addEventListener('visibilitychange', onVis);
    return () => { active = false; if (timer) clearTimeout(timer); document.removeEventListener('visibilitychange', onVis); };
  }, [refresh]);

  const doCapture = async () => {
    const name = newProfileName.trim();
    if (!name) { notify(false, 'Give the captured profile a name first'); return; }
    setBusy(`Capturing “${name}”`);
    try { await captureProfile(name); notify(true, `Captured live state → “${name}”`); setNewProfileName(''); refresh(); }
    catch (e) { notify(false, `Capture: ${e.message}`); }
    finally { setBusy(null); }
  };

  const doDeleteProfile = async (name) => {
    if (!window.confirm(`Delete profile “${name}”? Its schedules will be disabled.`)) return;
    setBusy(`Deleting “${name}”`);
    try { await deleteProfile(name); notify(true, `Deleted “${name}”`); refresh(); }
    catch (e) { notify(false, `Delete: ${e.message}`); }
    finally { setBusy(null); }
  };

  const doToggle = async (id, enabled) => {
    try { await toggleSchedule(id, enabled); refresh(); }
    catch (e) { notify(false, `Toggle: ${e.message}`); }
  };
  const doDeleteSched = async (id) => {
    if (!window.confirm(`Delete schedule ${id}?`)) return;
    try { await deleteSchedule(id); notify(true, 'Deleted schedule'); refresh(); }
    catch (e) { notify(false, `Delete: ${e.message}`); }
  };
  const doApplyNow = async (profile) => {
    if (!window.confirm(`Apply profile “${profile}” to the radio now?`)) return;
    setBusy(`Applying “${profile}”`);
    try { await applyNow({ profile }); notify(true, `Applied “${profile}”`); refresh(); }
    catch (e) { notify(false, `Apply: ${e.message}`); }
    finally { setBusy(null); }
  };
  const doCancelRevert = async (id) => {
    try { await cancelRevert(id); notify(true, 'Cleared pending revert'); refresh(); }
    catch (e) { notify(false, `Revert: ${e.message}`); }
  };

  const revertBySched = {};
  reverts.forEach((r) => { if (r && r.id) revertBySched[r.id] = r; });

  return (
    <Panel title="Scheduler" className="section-gap"
      action={<Pill cls={err ? 'red' : 'green'}>{err ? 'bridge offline' : `${schedules.length} schedule${schedules.length === 1 ? '' : 's'}`}</Pill>}>
      <div className="note" style={{ marginTop: 0, marginBottom: 12 }}>
        Auto-applies a saved radio state (both VFOs + radio-level + XBAND RPT) at a set time —
        one-shot or recurring, on the edge box's local clock. The bridge fires it; this panel
        only manages profiles/schedules and can force an apply.
      </div>

      {err && <div className="login-err">Scheduler endpoints not reachable: {err}</div>}

      {/* ---- profiles ---- */}
      <div className="sched-sub">
        <div className="sched-sub-h">Profiles</div>
        {editingProfile ? (
          <ProfileEditor initial={editingProfile} onDone={() => { setEditingProfile(null); refresh(); }}
            onCancel={() => setEditingProfile(null)} notify={notify} />
        ) : (
          <>
            <div className="fieldrow" style={{ marginBottom: 10 }}>
              <label className="field inline grow"><span>Capture current state into profile</span>
                <input value={newProfileName} onChange={(e) => setNewProfileName(e.target.value)}
                  placeholder="name, e.g. Monday Net" disabled={busy !== null} /></label>
              <button className="btn primary" onClick={doCapture} disabled={busy !== null}>
                {busy === `Capturing “${newProfileName.trim()}”` ? 'Capturing…' : '⊕ Capture live state'}
              </button>
            </div>
            {profiles.length === 0
              ? <Empty title="No profiles yet" hint="Capture the current radio state to create the first one." />
              : (
                <table className="data">
                  <thead><tr><th>Name</th><th>VFO A</th><th>VFO B</th><th>XBAND RPT</th><th /></tr></thead>
                  <tbody>
                    {profiles.map((p) => (
                      <tr key={p.name}>
                        <td><strong>{p.name}</strong>{p.description ? <div className="muted small">{p.description}</div> : null}</td>
                        <td>{fmtFreqHz(p.vfo_a && p.vfo_a.freq_hz)} {p.vfo_a && p.vfo_a.mode ? <span className="muted small">{p.vfo_a.mode}</span> : ''}</td>
                        <td>{fmtFreqHz(p.vfo_b && p.vfo_b.freq_hz)} {p.vfo_b && p.vfo_b.mode ? <span className="muted small">{p.vfo_b.mode}</span> : ''}</td>
                        <td>{p.xband_rpt === true ? <Pill cls="green">ON</Pill> : p.xband_rpt === false ? <Pill cls="offline">OFF</Pill> : '—'}</td>
                        <td className="row-actions">
                          <button className="btn sm" onClick={() => setEditingProfile(p)}>Edit</button>
                          <button className="btn sm danger" onClick={() => doDeleteProfile(p.name)} disabled={busy !== null}>Del</button>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              )}
          </>
        )}
      </div>

      {/* ---- schedules ---- */}
      <div className="sched-sub">
        <div className="sched-sub-h">Schedules</div>
        {editingSched ? (
          <ScheduleEditor initial={editingSched} profiles={profiles}
            onDone={() => { setEditingSched(null); refresh(); }} onCancel={() => setEditingSched(null)} notify={notify} />
        ) : (
          <>
            <div style={{ marginBottom: 10 }}>
              <button className="btn" onClick={() => setEditingSched(emptySchedule(profiles[0] && profiles[0].name))}
                disabled={!profiles.length}>+ New schedule</button>
            </div>
            {schedules.length === 0
              ? <Empty title="No schedules yet" hint={profiles.length ? 'Create one from a profile.' : 'Capture a profile first, then create a schedule.'} />
              : (
                <table className="data">
                  <thead><tr><th>Profile</th><th>When</th><th>Revert</th><th>Status</th><th /></tr></thead>
                  <tbody>
                    {schedules.map((s) => {
                      const rv = revertBySched[s.id];
                      return (
                        <tr key={s.id} className={s.enabled ? '' : 'row-off'}>
                          <td><strong>{s.profile}</strong></td>
                          <td title={s.cron || s.once}>
                            {s.cron ? <span className="muted small">{fmtCron(s.cron)} · </span> : null}
                            {fmtNextFire(s)}
                          </td>
                          <td>
                            {rv && rv.revert_due
                              ? <><Pill cls="amber">reverts {new Date(rv.revert_due).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}</Pill>{' '}
                                <button className="btn sm" onClick={() => doCancelRevert(s.id)}>cancel</button></>
                              : s.revert && s.revert.after_min ? <span className="muted small">after {s.revert.after_min}m</span> : '—'}
                          </td>
                          <td>{s.enabled ? <Pill cls="green">on</Pill> : <Pill cls="offline">off</Pill>}</td>
                          <td className="row-actions">
                            <button className="btn sm" onClick={() => doToggle(s.id, !s.enabled)}>{s.enabled ? 'Disable' : 'Enable'}</button>
                            <button className="btn sm primary" onClick={() => doApplyNow(s.profile)} disabled={busy !== null}>Apply now</button>
                            <button className="btn sm" onClick={() => setEditingSched({ ...s, type: s.once ? 'once' : 'cron', once: s.once || '', cron: s.cron || '', revert_after_min: (s.revert && s.revert.after_min) || null, revert_profile: (s.revert && s.revert.profile) || '' })}>Edit</button>
                            <button className="btn sm danger" onClick={() => doDeleteSched(s.id)}>Del</button>
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              )}
          </>
        )}
      </div>
    </Panel>
  );
}
