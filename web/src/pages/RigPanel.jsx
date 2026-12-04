import { useCallback, useEffect, useRef, useState } from 'react';
import { getRigState, getRigLog, rigExec, jpost, getRigPoll, setRigPoll, getRigRefresh,
  getCapture, getCaptureSession, captureStart, captureStop, captureStep,
  getCaptureList, captureDelete, toggleHeadPower } from '../lib/api.js';
import { fmtFreqHz, fmtOffsetHz, mhzToHz, fmtRate, fmtCount, fmtTs } from '../lib/format.js';
import { Pill, Panel, Kpi, Empty } from '../components/ui.jsx';
import SchedulerPanel from './SchedulerPanel.jsx';

/**
 * RADIO HEAD — the single unified control-head display.
 *
 * One panel = the whole head unit, top to bottom, like the physical radio:
 * the live display (on-screen buffer decoded from the base's ASCII frames —
 * main/alt freq, datetime, softkeys, RPT blink + status line),
 * and the control deck beneath it: tuning knob, frequency entry, mode/VFO,
 * repeater duplex, cross-band repeater ON/OFF, CTCSS/DCS, functions, levels,
 * power, PTT, and the rigctl op log.
 *
 * CI-V plane (rigctl/rigctld on the edge box, model 3071 ID-5100):
 *   - frequency: whole Hz; CTCSS tone+SQL: Hz x 10 (670 = 67.0 Hz), 0 = off
 *   - DCS: raw 0-767; levels 0..1 (RFPOWER floor ~5 W of 25 W)
 *   - repeater duplex: shift None|Norm|+|-|Var + rptr_offs Hz
 * Repeater MODE (cross-band) is a head-screen option, not a CI-V register:
 * toggled with the verified XBAND RPT ON/OFF macros. While engaged CI-V is
 * locked out — the DISPLAY KEEPS WORKING (it rides the base UART, not CI-V)
 * and the deck becomes the lockout card with exactly the actions that matter.
 */

const MODES = [
  ['FM', 'FM (wide)'], ['FMN', 'FM-N (narrow)'], ['AM', 'AM'], ['AMN', 'AM-N'], ['D-STAR', 'D-STAR'],
];
const WIDTHS = [['12000', '12k wide'], ['5000', '5k narrow']];
const RPT_SHIFT = [['None', 'None (simplex)'], ['Norm', 'Norm'], ['+', '+ shift'], ['-', '- shift'], ['Var', 'Var (manual offs)']];
const RF_OFFSETS = [['-4600000', '-4.6'], ['-4500000', '-4.5'], ['-600000', '-0.6'], ['0', '0'], ['600000', '+0.6'], ['4500000', '+4.5'], ['4600000', '+4.6']];
const CTSS_TONES = ['67.0','69.3','71.9','74.4','77.0','79.7','82.5','85.4','88.5','91.5','94.8','97.4','100.0','103.5','107.2','110.9','114.8','118.8','123.0','127.3','131.8','136.5','141.3','146.2','151.4','156.7','159.8','162.2','165.5','167.9','171.3','173.8','177.3','179.9','183.5','186.2','189.9','192.8','196.6','199.5','203.5','206.5','210.7','218.1','225.7','229.1','233.6','241.8','250.3','254.1'];
const DCS_CODES = ['023','025','026','031','032','036','043','047','050','051','053','054','065','071','072','073','074','114','115','116','122','125','131','132','134','143','145','152','155','156','162','165','172','174','205','212','223','225','226','243','244','245','246','251','252','255','261','263','265','266','271','274','306','311','315','325','331','332','343','346','351','356','364','365','371','411','412','413','423','431','432','445','446','452','454','455','462','464','465','466','503','506','516','523','526','532','546','565','606','612','624','627','631','632','654','662','664','703','712','723','731','732','734','743','754'];
const LEVELS = [['AF', 'AF gain'], ['SQL', 'Squelch level'], ['RFPOWER', 'RF power (5-25 W)']];
// VFO2 (2nd band) per-band levels, shown in the strip to the RIGHT of the
// display — mirrors the radio's physical layout (right-side controls drive
// the 2nd band in Dualwatch). The CI-V plane can only set the 2nd band's
// levels by flipping to Sub, so the bridge does flip-write-restore
// (sub_level op) and these are seeded once on dual-watch entry.
const SUB_LEVELS = [['AF', 'Volume'], ['SQL', 'Squelch'], ['RFPOWER', 'RF power']];
const MODE_SHORT = { FM: 'FM', FMN: 'FM-N', AM: 'AM', AMN: 'AM-N', 'D-STAR': 'D-STAR' };

/* The 5 top-level chips: VOX, TONE, SQL TYPE, DUAL WATCH, XBAND RPT.
   TONE/SQL TYPE hang their own tone/DCS selectors while ON (verified against
   the live rig):
     TONE emits a tx CTCSS tone or DCS code;
     SQL TYPE picks an rx sub-carrier: TSQL (tx+rx CTCSS), CSQL (rx CTCSS),
     DSQL (rx DCS code). */
const SQL_TYPES = ['TSQL', 'CSQL', 'DSQL'];
const MODE_OPTIONS = ['FM', 'FMN', 'AM', 'AMN', 'D-STAR'];
const FN_SELECTORS = {
  TONE:  [{ label: 'tx tone', kind: 'ctcss', field: 'ctcss_tone' },
          { label: 'tx code', kind: 'dcs', field: 'dcs_code' }],
  TSQL:  [{ label: 'tx tone', kind: 'ctcss', field: 'ctcss_tone' },
          { label: 'rx tone', kind: 'ctcss', field: 'ctcss_sql' }],
  CSQL:  [{ label: 'rx tone', kind: 'ctcss', field: 'ctcss_sql' }],
  DSQL:  [{ label: 'rx code', kind: 'dcs', field: 'dcs_sql' }],
};
/* Which of the 3 SQL types is "active" from the live rig state (at most one
   is set on the radio at a time). */
const activeSqlType = (st) =>
  SQL_TYPES.find((t) => st && truthy(st[t.toLowerCase()])) || null;

/* fixed display slots — row count (and panel height) is CONSTANT as fields
   flash in and out; empty fields render a dim dash, the way a real LCD
   leaves blank characters. Fields arrive ON CHANGE from the base, so a
   time-based prune would blank a stable display. */
const LCD_SLOTS = [
  { key: 'main', k: 'main' },
  { key: 'alt', k: 'alt' },
  { key: 'status', k: 'status' },
  { key: 'act', k: 'action' },
];

/* tuning step options (Hz) for the VFO wheel; persisted per browser. */
const STEP_KEY = 'radio_head_tune_step_hz';
const STEP_OPTIONS = [
  [250000, '250 kHz'], [100000, '100 kHz'], [25000, '25 kHz'],
  [10000, '10 kHz'], [5000, '5 kHz'], [1000, '1 kHz'],
];

export default function RadioHead({ state, up, busy, setBusy, notify, flash,
                                     events = [], logErr = null, stateErr = null }) {
  const [rs, setRs] = useState(null);          // {live, state, age_s, error, stale}
  const [rptBusy, setRptBusy] = useState(null);
  const [ops, setOps] = useState([]);          // rigctl op log (newest first)
  const [autoPoll, setAutoPollState] = useState(true); // CI-V auto-read loop gate (server-side)
  const [pollBusy, setPollBusy] = useState(false);     // toggling the gate
  const [headPwrBusy, setHeadPwrBusy] = useState(false); // Head Power press in flight
  const [refreshing, setRefreshing] = useState(false); // Manual Refresh in flight
  const [knobStatus, setKnobStatus] = useState(null); // VFO wheel write/hint → action row
  const onKnobStatus = useCallback((s) => setKnobStatus(s), []);
  const inFlight = useRef(false);
  const pollInFlight = useRef(false);
  const s = rs && rs.state;
  const live = rs && rs.live;
  const expand = useExpandAll();   // "Expand All" → forces every chip's sub-menu open

  /* ---- tuning step size (per-operator, persisted in the browser) ---------
   * The 3071 CI-V backend exposes no freq-step register (id5100.c: vfo_ops
   * = NONE), so the step lives here in the head: one wheel detent = step,
   * and every wheel/arrow increment is pinned to it (shift/scroll-fast =
   * step x 100). The radio accepts whole-Hz writes, so any step is legal. */
  const [stepSize, setStepSize] = useState(() => {
    const v = Number(window.localStorage.getItem(STEP_KEY) || 1000);
    return STEP_OPTIONS.some(([h]) => h === v) ? v : 1000;
  });
  const setStep = useCallback((hz) => {
    setStepSize(hz);
    try { window.localStorage.setItem(STEP_KEY, String(hz)); } catch (_) {}
  }, []);

  /* Remember the last good CI-V snapshot so that when the rig takes itself out
     of CI-V (X-band RPT), the head display holds the last VFO/mode data instead
     of blanking — shown dimmed (below), not cleared. */
  const lastGood = useRef(null);
  if (s && live && s.freq) lastGood.current = s;
  const stale = live ? false : !!lastGood.current;   // display is showing remembered CI-V data
  const showHead = (live && s) || stale;             // have VFO data to draw (live or remembered)
  const dim = showHead && !live;                     // showing remembered data, not live
  const ds = live && s ? s : (stale ? lastGood.current : null); // snapshot to display

  /* ---- live CI-V snapshot (self-scheduling, coalesced, visibility-aware) --
   * The /json/rig/state fetch stays on its cadence always — the server only
   * does the ~0.3-1 s CI-V read while the auto-poll gate is ON; with the
   * gate OFF it serves the frozen snapshot with no rigctl traffic, so the
   * age/stale display keeps moving without touching the radio. The gate
   * itself is server-side: it survives reloads and holds even for
   * background-paused tabs (browser-clamped timers would not). */
  useEffect(() => {
    let active = true, timer = null, ticks = 0;
    const load = async () => {
      if (inFlight.current) return;
      inFlight.current = true;
      try {
        const r = await getRigState();
        if (active) {
          setRs(r);
          getRigLog().then((d) => setOps(d.events || [])).catch(() => {});
        }
      } catch (e) { /* keep last; bridge itself may be down */ }
      finally {
        inFlight.current = false;
        // rescheduling lives in loop() below — load is fire-and-forget
      }
    };
    // The poll gate is server-side and can change without this tab (capture
    // start/stop flips it, another operator's browser toggles it), so the
    // button's paint re-syncs periodically — every 5th state tick (~12 s) —
    // in addition to mount and visibility change.
    const loadPoll = async () => {
      if (pollInFlight.current) return;
      pollInFlight.current = true;
      try { if (active) setAutoPollState(!!(await getRigPoll()).auto_poll); }
      catch (e) { /* keep last */ }
      finally { pollInFlight.current = false; }
    };
    const loop = () => {
      if (!active) return;
      load();
      if (++ticks % 5 === 0 || ticks === 1) loadPoll();
      timer = setTimeout(loop, 2500);
    };
    loop();
    const onVis = () => { if (!document.hidden) { ticks = 0; load(); loadPoll(); } };
    document.addEventListener('visibilitychange', onVis);
    return () => { active = false; if (timer) clearTimeout(timer); document.removeEventListener('visibilitychange', onVis); };
  }, []);

  /* ---- CI-V auto-read loop on/off (server-side gate) --------------------- */
  const toggleAutoPoll = useCallback(async () => {
    if (pollBusy) return;
    setPollBusy(true);
    const next = !autoPoll;
    try {
      const r = await setRigPoll(next);
      setAutoPollState(!!(r && r.auto_poll));
      notify(true, next ? 'ci-v auto-read: on' : 'ci-v auto-read: off (manual mode)');
      if (next) { // re-enable -> pull a fresh snapshot right away
        getRigRefresh().then(setRs).catch(() => {});
        getRigLog().then((d) => setOps(d.events || [])).catch(() => {});
      }
    } catch (e) { notify(false, `ci-v auto-read: ${e.message}`); }
    finally { setPollBusy(false); }
  }, [autoPoll, pollBusy, notify]);

  /* ---- Head Power: press the wireless head's RJ12 pin 1 via the edge GPIO.
   * The head distinguishes press DURATION — a short press (~2 s) powers it
   * OFF, a long press (~4 s) powers it ON (verified on the ID-5100). So we
   * pick the hold from the head's current live state: live -> off-press,
   * dead -> on-press. The bridge endpoint is JWT-gated and stamps the actor;
   * it holds the line for the full duration before responding (~2-4 s), so
   * the button stays busy until the press completes. */
  const headPower = state && state.power;
  const toggleHeadPwr = useCallback(async () => {
    if (headPwrBusy) return;
    setHeadPwrBusy(true);
    const turningOn = !live;   // head currently dead -> long press to wake it
    const hold = turningOn ? 4.0 : 2.0;
    try {
      const r = await toggleHeadPower(hold);
      if (r && r.ok) notify(true, `head power: ${turningOn ? 'on' : 'off'} press sent — check the head`);
      else notify(false, `head power: ${(r && r.error) || 'toggle failed'}`);
    } catch (e) { notify(false, `head power: ${e.message}`); }
    finally { setHeadPwrBusy(false); }
  }, [headPwrBusy, live, notify]);

  /* ---- Manual Refresh: one forced fresh CI-V read ------------------------ */
  const doRefresh = useCallback(async () => {
    if (refreshing) return;
    setRefreshing(true);
    try {
      const r = await getRigRefresh();
      setRs(r);
      getRigLog().then((d) => setOps(d.events || [])).catch(() => {});
      notify(true, 'refresh: fresh read ok');
    } catch (e) { notify(false, `refresh: ${e.message}`); }
    finally { setRefreshing(false); }
  }, [refreshing, notify]);

  /* ---- one CI-V write; the next snapshot refreshes the value back -------- */
  const exec = useCallback(async (op, args, label) => {
    setBusy(label || op);
    try {
      const r = await rigExec(op, args);
      if (r.ok) notify(true, `${label || op}: ok`);
      else notify(false, `${label || op}: ${r.msg || 'failed'}`);
      return r;
    } catch (e) { notify(false, `${label || op}: ${e.message}`); return { ok: false }; }
    finally { setBusy(null); }
  }, [notify, setBusy]);

  const playMacro = useCallback(async (name) => {
    setRptBusy(name);
    try {
      const r = await jpost('/json/macro', { name });
      if (r.ok !== false) notify(true, `macro "${name}" played`);
      else notify(false, `macro ${name}: ${r.error}`);
    } catch (e) { notify(false, `macro ${name}: ${e.message}`); }
    finally { setRptBusy(null); }
  }, [notify]);

  /* ---------------- display (base UART screen buffer, on change) ---------- */
  const sc = (state && state.screen) || {};
  const rpt = state ? state.rpt : null;
  const names = (state && state.names) || {};

  // Main frequency: authoritative from the live CI-V snapshot when available —
  // the base only transmits its main line ON CHANGE, so on a stable display
  // (hours long) the base value is stale; the CI-V read is always fresh.
  const ciMain = (ds && ds.freq)
      ? `${(Number(ds.freq) / 1e6).toFixed(3)} ${MODE_SHORT[ds.mode] || ds.mode || ''}`.trim()
      : null;

  // Memory channel: the base's 00/68 full-screen frame carries the memory
  // name in a fixed ASCII zone (blank while tuned to a VFO). When present,
  // the big main line shows the NAME instead of the frequency — the mode
  // drops out of that line entirely, because the green MODE chip below
  // already shows it.
  const memName = sc.mem_name || null;

  // The OTHER band's last-known state from the bridge's per-VFO store — the
  // band we're not on in single watch, held across the gap where CI-V can't
  // read it without a display flip. active A -> Sub (B), active B -> Main (A).
  const vfoState = (rs && rs.vfo_state) || null;
  const activeLetter = (state && state.active_vfo) || null;   // 'A' | 'B' | null
  const inactiveKey = activeLetter === 'A' ? 'Sub'
      : activeLetter === 'B' ? 'Main' : 'Sub';
  const storeAlt = (vfoState && vfoState[inactiveKey]) || null;
  // The ACTIVE band's last-known mode from the per-VFO store. Fresh for the
  // band we're on (read on every snapshot) and persisted to disk, so it
  // survives a CI-V lockout with no live snapshot AND a page reload.
  // The MODE chip falls back to it when neither display snapshot has a mode.
  const activeKey = activeLetter === 'A' ? 'Main'
      : activeLetter === 'B' ? 'Sub' : 'Main';
  const storeActiveMode = (vfoState && vfoState[activeKey]
      && vfoState[activeKey].mode) || '';
  // Chip mode: display snapshot first, then the BRIDGE's own cached snapshot
  // (rs.state — the bridge's last-good state, still present while locked out,
  // which is what a fresh page load during X-band RPT sees: ds is null until
  // this tab's own session has a live snapshot), then the per-VFO store.
  const chipMode = (ds && ds.mode) || (s && s.mode) || storeActiveMode || '';
  const fmtStoreAlt = (e) => (e && e.freq)
      ? `${(Number(e.freq) / 1e6).toFixed(3).replace(/0+$/, '').replace(/\.$/, '.0')} `
          + `${MODE_SHORT[e.mode] || (e.mode ? e.mode : '')}`.trim()
      : null;

  // Alt: in dual watch, the live Sub VFO (bridge scrapes it from the decoded
  // base->head display line — no CI-V VFO flip). In single watch, the OTHER
  // band's last-known freq from the per-VFO store (populated on every snapshot
  // of the band we're on + every write; persisted so it survives band
  // switches), falling back to whatever the base last transmitted as its alt
  // line (on change).
  const ciAlt = (ds && truthy(ds.dual_watch) && ds.sub_freq)
      ? `${(Number(ds.sub_freq) / 1e6).toFixed(3).replace(/0+$/, '').replace(/\.$/, '.0')} `
          + `${MODE_SHORT[ds.sub_mode] || (ds.sub_mode ? ds.sub_mode : '')}`.trim()
      : fmtStoreAlt(storeAlt);
  // The other band's SQL sub-audible (last known, from the per-VFO store —
  // the active band's SQL rides every snapshot, and SQL writes persist to
  // the band they're written to). Shown as "TSQL 103.5" / "DSQL 023".
  // The store holds the rx flags + rx values; a TSQL band stores ctcss_sql
  // under the same rx field the radio reports, so one value covers both.
  const sqlEntry = storeAlt || null;
  const altSql = (() => {
    if (!sqlEntry) return '';
    const flag = (f) => sqlEntry[f] === '1' || sqlEntry[f] === 1;
    if (flag('tsql')) {
      const v = Number(sqlEntry.ctcss_sql);
      return `TSQL ${v ? (v / 10).toFixed(1) : 'off'}`;
    }
    if (flag('csql')) {
      const v = Number(sqlEntry.ctcss_sql);
      return `CSQL ${v ? (v / 10).toFixed(1) : 'off'}`;
    }
    if (flag('dsql')) {
      const v = Number(sqlEntry.dcs_sql);
      return v ? `DSQL ${String(v).padStart(3, '0')}` : 'DSQL';
    }
    return '';
  })();
  // Which band's LEVELS are live now. (The violet active-band highlight was
  // removed — the A/B channel switch chip now shows the active side.)
  const slot = {
    main: { value: memName || ciMain || sc.main_freq_line,
            cls: memName ? 'big mem' : 'big',
            age: memName ? sc.mem_name_age_s
               : ciMain ? (live ? (rs && rs.age_s) : null) : sc.main_freq_line_age_s },
    alt: { value: [ciAlt || sc.alt_freq_line, altSql].filter(Boolean).join('  ·  '),
           age: ciAlt && ciAlt === fmtStoreAlt(storeAlt)
              ? storeAlt.age_s
              : (ciAlt ? (live ? (rs && rs.age_s) : null) : sc.alt_freq_line_age_s) },
    status: {},
  };
  // The VFO wheel's write/hint status (knobStatus) briefly rides the action
  // row — the dial no longer carries its own "writing… / sent / failed" line
  // or "(shift = fast)" hint (knob-sent / knob-hint removed).
  const actMsg = busy
      ? `busy ${busy}…`
      : rptBusy
        ? `playing ${rptBusy}…`
        : (knobStatus && knobStatus.text)
          ? knobStatus.text
          : (flash ? flash.msg : null);
  const actCls = rptBusy
      ? 'act rpt-on'
      : busy
        ? 'act'
        : knobStatus
          ? (knobStatus.err ? 'act-err' : (knobStatus.ok ? 'act-ok' : 'act'))
          : flash
            ? (flash.ok ? 'act' : 'act rpt-on')
            : 'act';
  const body = LCD_SLOTS.map((r) => {
    if (r.key === 'act') {
      return (
        <div className="lcd-row" key={r.key}>
          <span className="k">action</span>
          <span className={`v ${actMsg ? actCls : 'ph'}`}>
            {busy || rptBusy ? <span className="pulse">●</span> : null}{' '}
            {actMsg || '·'}
          </span>
          <span className="age" />
        </div>
      );
    }
    if (r.key === 'status') {
      // Status line: the four status pills that previously sat in the panel's
      // top-right action slot, now rendered in-line as an LCD row.
      return (
        <div className="lcd-row lcd-row-status" key={r.key}>
          <span className="k">status</span>
          <span className="v statusrow">
            {up ? <Pill cls="green" pulse>head live</Pill> : <Pill cls="red">head offline</Pill>}
            {rs ? <Pill cls={live ? 'green' : 'amber'} pulse={live}>
              {live ? 'ci-v live' : 'ci-v locked'}</Pill> : null}
            {/* auto-read + RPT pills removed — the power/auto-read control in
                the deck and the XBAND RPT chip below already show those. */}
            {/* BUSY: CI-V get_dcd over the persistent session — squelch open = carrier. */}
            {s && s.dcd === '1' ? <Pill cls="green" pulse>BUSY (carrier)</Pill> : null}
          </span>
          <span className="age" />
        </div>
      );
    }
    const f = slot[r.key];
    return (
      <div className={`lcd-row${r.key === 'main' ? ' lcd-row-main' : ''}`} key={r.key}>
        <span className="k">{r.k}</span>
        {f.soft ? (
          <span className="v"><span className="softrow">
            {f.soft.map((x, i) => <span className="softkey" key={i}>{x}</span>)}
          </span></span>
        ) : (
          <span className={`v ${f.cls || ''} ${f.value ? '' : 'ph'}`}>{f.value || '—'}</span>
        )}
        {/* age indicator removed — the "upd now / upd 5s" text flashed at the
            right of the display on every poll. */}
        <span className="age" />
      </div>
    );
  });

  return (
    <Panel className="onscreen headunit">
      {/* -------- head: display (left) + level knobs (middle) + tuning knob (right) -------- */}
      <div className="head-top">
        {/* Levels sit LEFT: compact vertical strip, first item in the row.
            The MICGAIN knob's slot is now the MAIN-DIAL up/down switch —
            the web head's stand-in for the physical main dial, which on the
            radio steps the main (A) channel one memory at a time. Mirrors
            the A/B channel switch (same two-button form, same macro path). */}
        <div className={`levels-strip${dim ? ' stale' : ''}`} title="Levels — rotate to set (2% per detent)">
          {LEVELS.map(([name, label]) => (
            showHead
              ? <LevelKnob key={name} name={name} label={label}
                  value={Number(ds[name.toLowerCase()]) || 0}
                  min={name === 'RFPOWER' ? 0.05 : 0}
                  onSet={(v) => exec('level', { level: name, value: v })}
                  disabled={!live || busy !== null} />
              : <div key={name} className="miniskip" />
          ))}
          {/* V/M soft-key toggle: sits at the bottom of this (VFO1) strip —
              the slot the Up/Down (main-dial) chip used to take — so it now
              sits exactly where Up/Down was. Same two-button form as
              A/B (v2 strip). M glows while the main VFO A is on a named
              memory, V while it's on a manual frequency. */}
          <div className="sels">
            <VMChip live={live} busy={busy} rptBusy={rptBusy}
              active={memName ? 'M' : 'V'}
              playMacro={playMacro} notify={notify} />
          </div>
        </div>
        <div className="hud">
          <div className={`lcd${dim ? ' lcd-stale' : ''}`}>{body}</div>
          <div className={`chipgrid${dim ? ' stale' : ''}`}>
            <ModeChip state={ds} mode={chipMode} live={live} busy={busy} rptBusy={rptBusy} exec={exec} expanded={expand.on} />
            {/* VOX chip hidden (not used) — delete the comment braces to restore:
            <FnChip fn="VOX" state={ds} live={live} busy={busy} rptBusy={rptBusy} exec={exec} />
            */}
            <FnChip fn="TONE" state={ds} live={live} busy={busy} rptBusy={rptBusy}
              exec={exec} selectors={FN_SELECTORS.TONE} expanded={expand.on} />
            <SqlTypeChip state={ds} live={live} busy={busy} rptBusy={rptBusy} exec={exec} expanded={expand.on} />
            <FnChip fn="DUAL_WATCH" state={ds} live={live} busy={busy} rptBusy={rptBusy} exec={exec} />
            <div className={`chipcol${rpt === true ? ' on' : ''}${dim ? ' stale' : ''}`}>
              <button className="cbtn"
                disabled={rptBusy !== null || busy !== null}
                title="Cross-band repeater ON/OFF (head macro — locks CI-V while ON)"
                onClick={() => playMacro(rpt !== true ? 'XBAND RPT ON' : 'XBAND RPT OFF')}>
                XBAND RPT <small>{rptBusy !== null
                  ? '…' : rpt === true ? 'ON' : rpt === false ? 'off' : 'ON / OFF'}</small>
              </button>
              {/* reserved band: the V/M toggle was moved out of this column
                  (bottom of the VFO1 levels strip, where Up/Down used to
                  live). Keep an empty fixed-height .sels so the column
                  height — and the whole chip row — never changes. */}
              <div className="sels" />
            </div>
          </div>
        </div>
        {/* VFO2 per-band levels: mirror the radio's physical layout (right-side
            controls drive the 2nd band in Dualwatch). Sits RIGHT of the
            display, next to the A/B channel switch. Same height as the VFO1
            strip (always rendered) so the head never shifts; knobs disable
            out-of-dual-watch. Values are
            seeded by a one-time flip-read on dual-watch entry, then carried
            forward flip-free (updated on each write). */}
        <div className={`levels-strip v2${dim ? ' stale' : ''}`}
          title="VFO2 levels (2nd band) — rotate to set (2% per detent). Active in Dualwatch. The A/B switch below toggles the radio's active channel in SINGLE watch (head-macro injection of the captured physical A/B buttons).">
          {SUB_LEVELS.map(([name, label]) => (
            showHead ? (
              <LevelKnob key={name} name={name} label={label}
                value={Number(ds['sub_' + name.toLowerCase()]) || 0}
                min={name === 'RFPOWER' ? 0.05 : 0}
                onSet={(v) => exec('sub_level', { level: name, value: v })}
                disabled={!live || !truthy(ds.dual_watch) || busy !== null} />
            ) : <div key={name} className="miniskip" />
          ))}
          <ABChip live={live} busy={busy} rptBusy={rptBusy}
            active={(state && state.active_vfo) || null}
            dualWatch={!!(ds && truthy(ds.dual_watch))}
            playMacro={playMacro} notify={notify} />
        </div>
        {/* Numeric frequency entry keypad: sits RIGHT of the VFO2 (sub) levels
            strip — the right edge of the head top. Same height as the main
            VFO levels column on the far left (see .keypad-strip height), 3x4
            grid of 10 keys + a footer + a small status line. Types MHz, SET
            writes it via CI-V (same path as the wheel and deck input). */}
        <div className={`keypad-strip${dim ? ' stale' : ''}`}>
          <FreqKeypad disabled={!live || busy !== null}
            live={live} busy={busy} rptBusy={rptBusy}
            playMacro={playMacro} notify={notify}
            onSet={(hz, lbl) => exec('freq', { freq_hz: hz }, lbl)} />
        </div>
        {/* Main VFO tuning wheel column: FIRST column (far left of the head).
            The Power button sits at its TOP (above the wheel): it enables /
            disables auto-read — the serial bridge can't cycle the radio's
            mains, so "power" here means the head's auto-read gate. ON = the
            head is live and refreshing; OFF = frozen, no automated reads
            (Manual Refresh / writes still work, same as the read-loop toggle). */}
        <div className={`head-knob head-knob-main${dim ? ' stale' : ''}`}>
          {/* Power button at the top of this column (auto-read gate). The
              main-dial (Up/Down) chip that used to sit here has moved to
              the bottom of the numeric keypad. */}
          <div className="power-row">
            <button className={`power-btn ${autoPoll ? 'on' : 'off'}${pollBusy ? ' busy' : ''}`}
              disabled={pollBusy}
              title={autoPoll
                ? 'Power ON — auto-read is running. Click to disable auto-read (frozen head).'
                : 'Power OFF — auto-read is disabled (manual/frozen). Click to enable auto-read.'}
              onClick={toggleAutoPoll}>
              ⏻ <span>{autoPoll ? 'ON' : 'OFF'}</span>
            </button>
            {/* Head Power: the wireless head's display power, driven by the
                edge GPIO (RJ12 pin 1 pull-down). Same size as the auto-read
                button; long-press semantics handled in toggleHeadPwr. */}
            <button className={`power-btn ${live ? 'on' : 'off'}${headPwrBusy ? ' busy' : ''}`}
              disabled={headPwrBusy || !(headPower && headPower.enabled)}
              title={!(headPower && headPower.enabled)
                ? 'Head power not configured on the edge (RADIO_BRIDGE_POWER_PIN unset)'
                : headPwrBusy
                  ? `Head power: pressing pin ${headPower.pin}…`
                  : live
                    ? 'Head Power ON — click to send a short press (~2 s) and power the head OFF.'
                    : 'Head Power OFF — click to send a long press (~4 s) and power the head ON.'}
              onClick={toggleHeadPwr}>
              <span>Head Power</span>
            </button>
          </div>
          {showHead ? (
            <FreqKnob current={Number(ds.freq)} label="VFO"
              disabled={!live} stepHz={stepSize}
              onTune={(hz) => rigExec('freq', { freq_hz: hz })}
              onStatus={onKnobStatus} />
          ) : (
            <div className="knob-off mono">ci-v locked</div>
          )}
          {/* tuning step size: pins the wheel's detent (shift = step x 100).
              3071 backend has no step register — this is the head's setting. */}
          <label className="tune-step" title="Frequency tuning step — one wheel detent (drag, scroll, or arrow key) moves by this size; shift/wheel-fast = step × 100.">
            <span className="tune-step-name">STEP</span>
            <select value={stepSize} onChange={(e) => setStep(Number(e.target.value))}>
              {STEP_OPTIONS.map(([hz, l]) => <option key={hz} value={hz}>{l}</option>)}
            </select>
          </label>
          <button type="button" className={`expandbtn${expand.on ? ' on' : ''}`}
            title="Expand/collapse every chip's sub-menu (Mode, Tone, SQL Type) so all options are visible at once"
            onClick={() => expand.toggle()}>
            ▤ {expand.on ? 'Collapse all' : 'Expand all'}
          </button>
          {/* COM Status: the on-head blinking "COM" softkey indicator. Toggles
              the bridge's runtime gate (no restart). While ON it blinks in
              softkey slot 1 every second and stands down automatically for
              30 s whenever you touch the radio (button / knob / menu), so it
              never fights the dial. OFF stops the injection entirely. */}
          <ComStatusToggle state={state} notify={notify} />
        </div>
      </div>

      {/* Link-rate cards — moved up from the KPI row (RadioPage) to sit
          directly under the head display, above the control deck. RadioHead
          already receives the full bridge state, so no new prop. */}
      <div className="link-rate-kpis">
        <Kpi
          label="base → head"
          tip="Bytes/s currently mirrored from the base unit to the head unit."
          value={fmtRate((state && state.rates) ? state.rates.base_rx : null)}
          sub={state ? `injected ${fmtCount(state.injects)} · keys ${fmtCount(state.keys)}` : 'connecting…'}
        />
        <Kpi
          label="head → base"
          tip="Bytes/s currently mirrored from the head unit (incl. its 10 Hz poll) to the base unit."
          value={fmtRate((state && state.rates) ? state.rates.head_rx : null)}
          sub={state ? `${fmtCount(state.polls)} polls seen` : 'connecting…'}
        />
      </div>

      {/* Scheduled radio states — moved up from the page row (RadioPage) to
          sit directly above the Live event log, under the link-rate cards.
          Self-polls; needs only notify (shared toast channel). */}
      <SchedulerPanel notify={notify} />

      {/* Streaming panels — moved up from the page row (RadioPage) to sit
          directly under the base→head / head→base cards, above the control
          deck. The live event log (bridge UART) and the annotated capture
          session are the radio's "stream" — kept together here. */}
      <div className="head-stream">
        <Panel title="Live event log" action={<Pill cls={stateErr ? 'red' : 'green'}>{stateErr ? 'bridge offline' : 'streaming'}</Pill>}>
          {logErr ? (
            <Empty title="Event log unavailable" hint={<><code>{logErr}</code><br/>The bridge is not reachable through the proxy right now.</>} />
          ) : events.length === 0 ? (
            <Empty title="No events yet" hint="Presses, injections and base commands will stream here as they happen." />
          ) : (
            <EventLog events={events} names={names} />
          )}
        </Panel>

        <CaptureSession busy={busy} setBusy={setBusy} notify={notify} />
      </div>

      {/* ================= control deck ================= */}
      <div className="deck">
        {/* CI-V read loop — park the automatic rigctl snapshot reads while
            doing clean button-press sequences; single reads/writes still
            reach the rig (Manual Refresh, knobs, chips, macros). */}
        <div className="rig-sec">
          <h3>CI-V read loop</h3>
          <div className="controls">
            <button className={`btn ${autoPoll ? '' : 'primary'}`}
              disabled={pollBusy}
              title="Start/stop the automatic CI-V snapshot reads (~1 per 5 s). OFF = zero automated rigctl commands on the radio — use while capturing clean button-press sequences. Writes and manual reads still work."
              onClick={toggleAutoPoll}>
              {pollBusy ? '…' : autoPoll ? '⏸ Auto-read ON (click to stop)' : '▶ Auto-read OFF (click to start)'}
            </button>
            <button className="btn"
              disabled={refreshing}
              title="Run one fresh CI-V read now (works either way)"
              onClick={doRefresh}>
              {refreshing ? '…' : '⟳ Manual Refresh'}
            </button>
            {rs && !autoPoll && (
              <span className="muted small">manual mode — display frozen, age {rs.age_s != null ? `${rs.age_s}s` : '—'} · one read per click</span>
            )}
          </div>
        </div>
        {live && s ? (
        <div className="deck-inner">
          {/* frequency & mode */}
          <div className="rig-sec">
            <h3>Frequency & mode (current VFO)</h3>
            <div className="controls">
              <FreqInput current={Number(s.freq)} onSet={(hz, lbl) => exec('freq', { freq_hz: hz }, lbl)} disabled={busy !== null} />
              {/* mode moved to the MODE chip in the chip row */}
              <Sel label="width" value={s.width} options={WIDTHS}
                onSet={(v) => exec('mode', { mode: s.mode, passband: Number(v) })} disabled={busy !== null} />
              <Sel label="VFO" value="Main" options={[['Main', 'Main'], ['Sub', 'Sub']]}
                onSet={(v) => exec('vfo', { vfo: v })} disabled={busy !== null} />
            </div>
          </div>

          {/* CTCSS/DCS tones now live under their function chips
              (TONE / TSQL / CSQL / DSQL reveal the matching selector
              while ON) — no separate section */}

          {/* levels now live as the small knob strip on the radio head
              (between the display and the tuning knob) */}

          {/* repeater duplex */}
          <div className="rig-sec">
            <h3>Repeater (duplex)</h3>
            <div className="controls">
              <Sel label="shift" value={s.rptr_shift} options={RPT_SHIFT}
                onSet={(v) => exec('rptr_shift', { shift: v })} disabled={busy !== null} />
              <Sel label="offset" value={s.rptr_offs} options={RF_OFFSETS}
                onSet={(v) => exec('rptr_offs', { hz: Number(v) })} disabled={busy !== null} />
              <button className="btn" disabled={busy !== null}
                title="Clear duplex: shift None (simplex)"
                onClick={() => exec('rptr_shift', { shift: 'None' }, 'duplex off (shift)')}>
                Simplex
              </button>
            </div>
            <div className="note">Now {s.rptr_shift === 'None' ? 'simplex (no shift)' : `shift ${s.rptr_shift}, offset ${fmtOffsetHz(Number(s.rptr_offs))}`}.
              This is the <b>repeater duplex</b> on one band — distinct from the cross-band repeater mode below.</div>
          </div>

          {/* cross-band repeater mode */}
          <div className="rig-sec">
            <h3>Cross-band repeater mode</h3>
            <div className="note" style={{ marginTop: 0 }}>
              Toggled via the verified head-unit macros (not a CI-V register).
              While ON, CI-V locks out — this panel stays up (the display still
              works, it rides the base link) and the deck becomes the lockout
              card until Repeater OFF is played.
            </div>
            <div className="chip-grid" style={{ marginTop: 8 }}>
              <button className="chip" disabled={busy !== null}
                onClick={() => playMacro('XBAND RPT ON')}>🔁 Repeater ON</button>
              <button className="chip" disabled={busy !== null}
                onClick={() => playMacro('XBAND RPT OFF')}>🔁 Repeater OFF</button>
            </div>
          </div>

          {/* power + ptt */}
          <div className="rig-sec">
            <h3>Power & PTT</h3>
            <div className="controls">
              <button className={`btn ${s.powerstat === '1' ? 'primary' : 'danger'}`}
                disabled={busy !== null}
                onClick={() => {
                  const on = s.powerstat === '1';
                  if (on) {
                    if (!window.confirm('Power the ID-5100 OFF (powerstat 0)?')) return;
                    exec('powerstat', { on: 0 }, 'power off');
                  } else exec('powerstat', { on: 1 }, 'power on');
                }}>
                {s.powerstat === '1' ? '⏻ Power ON (click to off)' : '⏻ Power OFF (click to on)'}
              </button>
              <button className={`btn ${s.ptt === '1' ? 'primary' : ''}`}
                disabled={busy !== null}
                onClick={() => exec('ptt', { on: s.ptt !== '1' }, `PTT ${s.ptt !== '1' ? 'on' : 'off'}`)}>
                📣 PTT {s.ptt === '1' ? 'DOWN (release)' : 'up (key down)'}
              </button>
              <span className="muted small">DCD {s.dcd === '1' ? 'carrier' : 'idle'} · DUAL WATCH {truthy(s.dual_watch) ? 'on' : 'off'}</span>
            </div>
          </div>

          {/* op log */}
          {ops.length > 0 && (
            <div className="rig-sec">
              <h3>Rigctl log</h3>
              <div className="scroll-y" style={{ maxHeight: 130 }}>
                <table className="data">
                  <thead><tr><th>time</th><th>op</th><th>result</th></tr></thead>
                  <tbody>
                    {ops.slice(0, 10).map((e, i) => (
                      <tr key={i}>
                        <td className="muted">{e.wall}</td>
                        <td className="mono">{e.op}</td>
                        <td className={e.ok ? '' : 'note warn'}>{e.ok ? 'ok' : e.msg}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          )}
        </div>
        ) : (
        /* ------- CI-V locked out (repeater mode / unpowered): the display
           above keeps working; the deck swaps to the lockout card ------- */
        <div className="deck-inner">
          <div className="lockout">
            <div className="note warn" style={{ marginTop: 0 }}>
              <b>CI-V is locked out.</b> On this radio that means
              <b> repeater mode is engaged</b> (or the radio is powered off).
              Repeater mode blocks the CI-V link by design.
              {rs && rs.error ? <> Bridge: <span className="mono">{rs.error}</span></> : null}
            </div>
            <div className="chip-grid" style={{ marginTop: 10 }}>
              <button className="chip" disabled={rptBusy !== null}
                title="Cross-band repeater ON (head macro)"
                onClick={() => playMacro('XBAND RPT ON')}>
                🔁 Repeater ON <small>XBAND RPT ON macro</small>
              </button>
              <button className="chip" disabled={rptBusy !== null}
                title="Cross-band repeater OFF — restores CI-V (head macro)"
                onClick={() => playMacro('XBAND RPT OFF')}>
                🔁 Repeater OFF <small>XBAND RPT OFF macro</small>
              </button>
            </div>
            {s && (
              <div className="status-line small" style={{ marginTop: 10 }}>
                last known: ƒ {fmtFreqHz(Number(s.freq))} · {s.mode}/{Number(s.width) / 1000}k · RPT {s.rptr_shift === 'None' ? 'off' : s.rptr_shift}
              </div>
            )}
          </div>
        </div>
        )}
      </div>
    </Panel>
  );
}

function truthy(v) { return v === '1' || v === 1 || v === true; }

/* ================= live event log (streaming, moved from RadioPage) ====== */
// The bridge UART press-log: keys, injections and base commands as they
// happen. Polling/state lives in RadioPage (the owner); only rendering is
// here so the panel can sit under the head's link-rate cards.
function EventLog({ events, names }) {
  return (
    <div className="scroll-y">
      <table className="data">
        <thead>
          <tr>
            <th>time</th>
            <th>type</th>
            <th>code / cmd</th>
            <th>name</th>
            <th className="num">src</th>
          </tr>
        </thead>
        <tbody>
          {events.map((e, i) => (
            <EventRow key={`${e.seq}-${i}`} e={e} names={names} />
          ))}
        </tbody>
      </table>
    </div>
  );
}

function EventRow({ e, names }) {
  const isCmd = e.kind === 'base-cmd';
  const injected = e.injected === true;
  const tag = isCmd ? <span className="tag cmd">base cmd</span>
    : injected ? <span className="tag inj">inject</span>
      : <span className="tag phys">key</span>;
  const code = isCmd ? (e.cmd || e.payload) : (e.hex || (e.code ?? '—'));
  const name = isCmd
    ? (e.desc || '')
    : (names[e.hex] ? names[e.hex].split(' (')[0] : (e.name ? e.name.split(' (')[0] : ''));
  return (
    <tr>
      <td className="muted">{e.wall || fmtTs(e.ts)}</td>
      <td>{tag}</td>
      <td className="mono">{code}</td>
      <td className="muted">{name}</td>
      <td className="num muted">{e.source || (injected ? 'bridge' : isCmd ? 'base' : 'head')}</td>
    </tr>
  );
}

/* ================= annotated capture session ================= */
// "Tell it what I'm doing": run a raw both-direction capture, and while it
// runs, log timestamped steps ("pressed VFO", "dual watch on") right before
// each button press. On stop, the session is saved (raw jsonl + meta.json with
// the annotations) and the directory path is shown so the agent can pull it
// and align every captured physical press to the step that preceded it.
function CaptureSession({ busy, setBusy, notify }) {
  const [cap, setCap] = useState(null);        // live /json/capture
  const [last, setLast] = useState(null);      // last finished session
  const [sessions, setSessions] = useState(null); // stored sessions table
  const [label, setLabel] = useState('');
  const [note, setNote] = useState('');
  const [acting, setActing] = useState(false);

  const active = !!(cap && cap.active);

  // Poll capture state + last session + stored list.
  useEffect(() => {
    let stop = false;
    const load = async () => {
      try {
        const [c, s, l] = await Promise.all([
          getCapture(),
          getCaptureSession().catch(() => null),
          getCaptureList().catch(() => null),
        ]);
        if (stop) return;
        setCap(c);
        if (s && s.ok) setLast(s);
        if (l && l.sessions) setSessions(l.sessions);
      } catch { /* bridge offline; retry next tick */ }
      setTimeout(load, active ? 1000 : 3000);
    };
    load();
    return () => { stop = true; };
  }, [active]);

  const refreshSessions = () => getCaptureList().then((l) => l.sessions && setSessions(l.sessions)).catch(() => {});

  async function startCap() {
    setActing(true); setBusy('start capture');
    try {
      const r = await captureStart(label.trim());
      notify(r.ok !== false, r.ok === false ? `start failed: ${r.error || r.msg}` : `recording ${r.dir || ''}`);
      if (r.ok) setLabel('');
    } catch (e) { notify(false, e.message); }
    finally { setActing(false); setBusy(null); }
  }

  async function stopCap() {
    setActing(true); setBusy('finish capture');
    try {
      const r = await captureStop();
      if (r.ok && r.meta) {
        setLast({ ok: true, dir: r.meta.dir, meta: r.meta });
        refreshSessions();
        notify(true, `saved ${r.meta.duration_s}s · ${r.meta.steps ? r.meta.steps.length : 0} steps → ${r.meta.dir}`);
      } else {
        notify(false, 'nothing was recording');
      }
    } catch (e) { notify(false, e.message); }
    finally { setActing(false); setBusy(null); }
  }

  async function delSession(name) {
    if (!window.confirm(`Delete capture session "${name}"? This removes its raw frame files too.`)) return;
    setActing(true); setBusy('delete capture');
    try {
      const r = await captureDelete(name);
      notify(r.ok, r.ok ? `deleted ${name}` : `delete failed: ${r.error || ''}`);
      refreshSessions();
    } catch (e) { notify(false, e.message); }
    finally { setActing(false); setBusy(null); }
  }

  async function addStep(e) {
    e.preventDefault();
    const text = note.trim();
    if (!text || !active) return;
    setActing(true);
    try {
      const r = await captureStep(text);
      if (r.ok && r.step) setNote('');
      else notify(false, r.error || 'no capture session running');
    } catch (err) { notify(false, err.message); }
    finally { setActing(false); }
  }

  const steps = (cap && cap.steps) || [];

  return (
    <Panel
      title="Annotated capture"
      action={active
        ? <Pill cls="red"><span className="pulse">●</span> REC {(cap && cap.dur) || 0}s</Pill>
        : <Pill cls="offline">idle</Pill>}
    >
      <div className="note" style={{ marginTop: 0, marginBottom: 10 }}>
        Start a session, then before each button press on the <b>physical radio</b>
        type what you are about to do and hit <b>annotate</b>. Every press the bridge
        sees during the window is captured raw and timestamped, so the exact frame
        for each button can be matched to your note.
      </div>

      {!active ? (
        <div className="row" style={{ marginBottom: 10 }}>
          <input value={label} onChange={(e) => setLabel(e.target.value)}
            placeholder="label (e.g. find VFO toggle)" style={{ flex: 1 }} />
          <button className="btn primary" disabled={busy !== null || acting} onClick={startCap}>
            ● start
          </button>
        </div>
      ) : (
        <form className="row" style={{ marginBottom: 10 }} onSubmit={addStep}>
          <input value={note} onChange={(e) => setNote(e.target.value)}
            placeholder={'what you\'re about to do (e.g. "pressing VFO")'} style={{ flex: 1 }}
            autoFocus />
          <button type="submit" className="btn primary" disabled={acting || !note.trim()}>annotate</button>
          <button type="button" className="btn danger" disabled={busy !== null || acting} onClick={stopCap}>
            ■ done
          </button>
        </form>
      )}

      {active && steps.length > 0 && (
        <div className="scroll-y" style={{ maxHeight: 140, margin: '8px 0' }}>
          <table className="data">
            <thead><tr><th>time</th><th>step</th></tr></thead>
            <tbody>
              {[...steps].reverse().map((s) => (
                <tr key={s.n}>
                  <td className="muted">{s.wall}</td>
                  <td>{s.text}{s.actor ? <span className="muted small"> · {s.actor}</span> : null}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      <div className="section-gap" style={{ marginTop: 4 }}>
        <div className="controls" style={{ marginBottom: 6, display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
          <span className="muted small">Saved sessions (newest first)</span>
          <button className="btn" style={{ padding: '2px 8px' }} onClick={refreshSessions}>refresh</button>
        </div>
        {sessions === null ? (
          <div className="note">loading…</div>
        ) : sessions.length === 0 ? (
          <div className="note">No capture sessions stored on the bridge yet.</div>
        ) : (
          <div className="scroll-y" style={{ maxHeight: 220 }}>
            <table className="data">
              <thead>
                <tr>
                  <th>session</th><th>label</th><th>started</th>
                  <th className="num">dur</th><th className="num">steps</th><th className="num">size</th><th></th>
                </tr>
              </thead>
              <tbody>
                {sessions.map((s) => (
                  <tr key={s.name}>
                    <td className="mono small">{s.name.replace('bridge_', '').replace('cap_', '')}</td>
                    <td className="muted">{s.label || '—'}</td>
                    <td className="muted">{s.start_wall || '—'}</td>
                    <td className="num muted">{s.duration_s}s</td>
                    <td className="num">{s.steps > 0 ? s.steps : <span className="muted">—</span>}</td>
                    <td className="num muted">{s.size != null ? (s.size >= 1048576 ? (s.size / 1048576).toFixed(1) + ' MB' : (s.size / 1024).toFixed(0) + ' KB') : '—'}</td>
                    <td className="num">
                      <button className="btn danger" style={{ padding: '2px 8px' }}
                        disabled={acting}
                        title={`Delete ${s.name} and its raw frame files`}
                        onClick={() => delSession(s.name)}>
                        ✕
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>
    </Panel>
  );
}

/* ---- "Expand All" sub-menu store ------------------------------------------
 * A single boolean shared between the expand/collapse button (head-top) and
 * the three selector-bearing chips (Mode / Tone / SQL Type). When on, every
 * chip is forced to show its sub-menu, so all mode / tone / SQL-type options
 * are visible at once instead of one-at-a-time (only one dropdown is open at
 * a time by default). Implemented as a subscribe() over useState so the value
 * lives at module scope and the button + all chips stay in sync. */
const expandAllStore = (function () {
  // tiny pub/sub so the button and the chips share one boolean without a
  // prop-drilling chain through the chip grid.
  let val = false;
  const subs = new Set();
  return {
    get: () => val,
    set: (v) => { val = v; subs.forEach((f) => f(v)); },
    subscribe: (f) => { subs.add(f); return () => subs.delete(f); },
  };
})();
function useExpandAll() {
  const [on, force] = useState(false);
  useEffect(() => expandAllStore.subscribe(force), []);
  return {
    on,
    setOn: (v) => expandAllStore.set(v),
    toggle: () => expandAllStore.set(!expandAllStore.get()),
  };
}

/* ================= COM Status toggle (on-head blinking label) ============
 * The web switch for the bridge's COM softkey indicator. `state.head_status`
 * comes from /json/state: { enabled, active, paused, label }. `enabled` is
 * the env boot gate (RADIO_BRIDGE_HEAD_STATUS); when it is false the whole
 * feature is off and this toggle is inert (the bridge refuses the POST).
 * `active` is the runtime on/off this button drives. The blink also pauses
 * itself for 30 s whenever the operator touches the radio, so the button's
 * ON state is "armed", not "blinking right now" — the title explains that. */
function ComStatusToggle({ state, notify }) {
  const hs = (state && state.head_status) || null;
  const enabled = !!(hs && hs.enabled);
  const active = !!(hs && hs.active);
  const label = (hs && hs.label) || 'COM';
  const [busy, setBusy] = useState(false);
  const toggle = useCallback(async () => {
    if (busy) return;
    setBusy(true);
    try {
      const r = await jpost('/json/head_status/toggle', { on: !active });
      if (r && r.ok !== false) {
        notify(true, `com status "${label}": ${!active ? 'on' : 'off'}`);
      } else {
        notify(false, `com status: ${(r && r.error) || 'toggle failed'}`);
      }
    } catch (e) { notify(false, `com status: ${e.message}`); }
    finally { setBusy(false); }
  }, [active, busy, label, notify]);
  return (
    <button type="button"
      className={`expandbtn comstatus${active ? ' on' : ''}${!enabled ? ' disabled' : ''}`}
      disabled={!enabled || busy}
      title={enabled
        ? active
          ? `COM status "${label}" is ON — blinking in softkey slot 1 every second. It pauses automatically for 30 s whenever you touch the radio (button / knob / menu) so it never fights the dial. Click to stop.`
          : `COM status "${label}" is OFF. Click to start the on-head blinking indicator.`
        : 'COM status is disabled on the edge (RADIO_BRIDGE_HEAD_STATUS not set).'}>
      COM Status <small>{!enabled ? 'off' : active ? 'ON' : 'OFF'}</small>
    </button>
  );
}

/* ================= numeric frequency keypad =================
 * A 10-key pad (7-8-9 / 4-5-6 / 1-2-3 / .0⌫) that lets the operator type a
 * frequency directly, instead of only turning the VFO wheel. The display
 * shows a running MHz entry; "SET" writes it to the radio via the same CI-V
 * freq op the wheel and the deck input use. The pad is a fixed-height
 * (.keypad-strip, 275px, matching the main-VFO levels column) flex column:
 * display, the flexing 3x4 grid, SET/CLR footer, status line, and — at the
 * bottom — the main-dial (Up/Down) chip, which lives here now (it used to
 * sit in the power row above the VFO wheel). */
function FreqKeypad({ disabled, live, busy, rptBusy, playMacro, notify, onSet }) {
  const [buf, setBuf] = useState('');
  const [ok, setOk] = useState(null);
  const flashTimer = useRef(null);
  const flash = (t) => {
    setOk(t);
    if (flashTimer.current) clearTimeout(flashTimer.current);
    flashTimer.current = setTimeout(() => setOk(null), 1500);
  };
  const press = (d) => {
    if (disabled) return;
    setBuf((b) => {
      if (d === '.' && b.includes('.')) return b;   // one decimal point max
      const next = b + d;
      return next.slice(0, d === '.' ? 12 : 9);
    });
  };
  const back = () => setBuf((b) => b.slice(0, -1));
  const clear = () => setBuf('');
  const setFreq = () => {
    if (disabled) return;
    if (!buf) return;
    const hz = mhzToHz(buf);
    if (hz === null) { flash('bad MHz'); return; }
    onSet(hz, `freq ${fmtFreqHz(hz)}`);
    flash('SET ' + fmtFreqHz(hz));
    setBuf('');
  };
  useEffect(() => () => { if (flashTimer.current) clearTimeout(flashTimer.current); }, []);
  const D = ({ c, k, cls = '' }) => (
    <button className={`nkey ${cls}`} disabled={disabled} onClick={c}>{k}</button>
  );
  return (
    <div className="numkey" title="Numeric frequency entry — type MHz (e.g. 145.550) then SET; writes via CI-V">
      <div className="numkey-disp mono">{buf ? buf : 'enter MHz'}</div>
      <div className="numkey-grid">
        <D c={() => press('7')} k="7" /> <D c={() => press('8')} k="8" /> <D c={() => press('9')} k="9" />
        <D c={() => press('4')} k="4" /> <D c={() => press('5')} k="5" /> <D c={() => press('6')} k="6" />
        <D c={() => press('1')} k="1" /> <D c={() => press('2')} k="2" /> <D c={() => press('3')} k="3" />
        <D c={() => press('.')} k="." /> <D c={() => press('0')} k="0" /> <D c={back} k="⌫" cls="util" />
      </div>
      <div className="numkey-foot">
        <button className="nkey set" disabled={disabled || !buf} onClick={setFreq}>SET</button>
        <button className="nkey util" disabled={disabled || !buf} onClick={clear}>CLR</button>
      </div>
      <div className={`numkey-status${ok ? (ok.startsWith('SET') ? ' ok' : ' err') : ''}`}>{ok || ''}</div>
      <DialChip live={live} busy={busy} rptBusy={rptBusy}
        playMacro={playMacro} notify={notify} />
    </div>
  );
}

/* ================= the 5-chip row =================
 * One grid of five fixed-width columns. EVERY column reserves the same
 * fixed-height selector band under its button (.sels, always present), so a
 * tone/DCS dropdown opening under one chip never changes a sibling's width
 * or the row's height — the grid stays a constant shape and nothing below it
 * (the control deck) jumps, whatever is toggled. */
function FnChip({ fn, state, live, busy, rptBusy, exec, selectors, expanded = false }) {
  const on = live && state && truthy(state[fn.toLowerCase()]);
  const label = fn === 'DUAL_WATCH' ? 'DUAL WATCH' : fn;
  return (
    <div className={`chipcol ${on ? 'on' : ''}`}>
      <button className={`cbtn ${on ? 'is-on' : ''}`}
        disabled={!live || busy !== null || rptBusy !== null}
        title={`Toggle ${label} (CI-V)`}
        onClick={() => exec('func', { func: fn, on: !on }, `${fn} ${on ? 'off' : 'on'}`)}>
        {label} <small>{on ? 'ON' : 'off'}</small>
      </button>
      <div className="sels">
        {(on || expanded) && (selectors || []).map((sel) => (
          sel.kind === 'ctcss'
            ? <ChipTone key={sel.field} label={sel.label} tones={CTSS_TONES}
                current={Number(state[sel.field])} disabled={busy !== null}
                onSet={(hz, lbl) => exec(sel.field, { hz }, `${label} ${lbl}`)} />
            : <ChipDcs key={sel.field} label={sel.label} codes={DCS_CODES}
                current={Number(state[sel.field])} disabled={busy !== null}
                onSet={(code) => exec(sel.field, { code }, `${label} code ${code}`)} />
        ))}
      </div>
    </div>
  );
}

/* ================= MAIN-DIAL up/down switch (mirrors A/B) ========
 * The web head's stand-in for the radio's physical main dial. On the real
 * radio the main dial is a rotary encoder; when parked on a memory it steps
 * the MAIN (A) channel one channel at a time. Each click emits ONE 2-byte
 * encoder-event frame on the head wire (type 0x13, dir 0xef down / 0xf0 up)
 * — no press/release, no release frame. Captured verbatim bridge_20261107_
 * 153513. This chip plays the captured frames through the SAME head-macro
 * injection path as the A/B switch (POST /json/macro), so it works in single
 * AND dual watch and even while CI-V is locked. CI-V has no memory-step op
 * (3071 backend exposes no memory function at all). It sits at the bottom of
 * the numeric keypad (below SET/CLR) — it used to take the MICGAIN knob's
 * slot in the left (VFO1) levels strip.
 */
function DialChip({ live, busy, rptBusy, playMacro, notify }) {
  const dis = !live || !!busy || rptBusy !== null;
  const step = (dir) => {
    const m = dir === 'UP' ? 'MAIN DIAL UP' : 'MAIN DIAL DOWN';
    notify(true, `main dial ${dir.toLowerCase()}: playing "${m}" macro`);
    playMacro(m);
  };
  return (
    <div className="abchip"
      title={'Step the MAIN (A) channel up/down one. Plays the captured physical main-dial encoder macro (single 0x13 event per click) — the same base↔head injection path as the A/B switch. Works in single AND dual watch, even while CI-V is locked.'}>
      <button className="cbtn abbtn" disabled={dis}
        title="Dial UP (main channel +1; plays the physical dial's UP encoder event)"
        onClick={() => step('UP')}>{'\u2303'}</button>
      <button className="cbtn abbtn" disabled={dis}
        title="Dial DOWN (main channel -1; plays the physical dial's DOWN encoder event)"
        onClick={() => step('DOWN')}>{'\u2304'}</button>
    </div>
  );
}

/* ================= A/B channel switch (single watch) =================
 * Toggles the radio's ACTIVE channel between A (Main) and B (Sub) when the
 * radio is OUT of dual watch. It is pure head-macro injection of the
 * captured physical A/B head buttons (macros.json "VFO A" / "VFO B") — the
 * same path as XBAND RPT. rigctl is NOT used to switch (3071 backend has
 * no working cross-call VFO select; probed 2026-11-04 live).
 * The active letter is painted from /json/state active_vfo, which the
 * bridge tracks from both sources that can change it: the macros this
 * chip plays and the operator's own physical A/B presses on the head.
 * The physical buttons are idempotent, so playing the current band is a
 * radio-side no-op — no confirm dialog, the result is surfaced in place. */
function ABChip({ live, busy, rptBusy, active, dualWatch, playMacro, notify }) {
  const dis = !live || !!busy || rptBusy !== null || !!dualWatch;
  const pick = (letter) => {
    // optimistic paint; the bridge's next active_vfo poll confirms or
    // corrects it (e.g. if the base link was down and injection failed)
    notify(true, `vfo ${letter}: playing "${letter === 'A' ? 'VFO A' : 'VFO B'}" macro`);
    playMacro(letter === 'A' ? 'VFO A' : 'VFO B');
  };
  return (
    <div className="abchip"
      title={dualWatch
        ? 'A/B switch is single-watch only — turn DUAL WATCH off first (in dual watch both channels are already live)'
        : 'Switch the ACTIVE channel (single watch). Plays the captured physical A/B head-button macro.'}>
      <button className={`cbtn abbtn ${active === 'A' ? 'is-on' : ''}`}
        disabled={dis}
        title={active === 'A' ? 'A (Main) is the active channel' : 'Make A (Main) the active channel'}
        onClick={() => pick('A')}>A</button>
      <button className={`cbtn abbtn ${active === 'B' ? 'is-on' : ''}`}
        disabled={dis}
        title={active === 'B' ? 'B (Sub) is the active channel' : 'Make B (Sub) the active channel'}
        onClick={() => pick('B')}>B</button>
    </div>
  );
}

/* ================= V/M soft-key toggle (mirrors A/B) =================
 * The web head's stand-in for the radio's physical V/M softkey — the one key
 * on the head that flips the MAIN (A) channel between MANUAL VFO (V) and the
 * last NAMED MEMORY channel (M). It is a single true-toggle softkey (not two
 * discrete buttons like A/B): the physical key plays ONE captured
 * press/release macro ("V/M TOGGLE") regardless of which side you're coming
 * from. Captured verbatim bridge_20261107_190823 'V/M' @19:08:23 (press
 * scr=0x03 code=0x13 + release; both the VFO->MEM and MEM->VFO presses are
 * byte-identical). Like A/B and the Dial chip it is pure head-macro injection
 * (POST /json/macro), so CI-V has no V/M op (3071 backend exposes no memory
 * function) and this works in single AND dual watch, even while CI-V is
 * locked.
 * Which side glows green is painted from the live base display state, NOT
 * from the button press: `active` is 'M' when a memory-channel name is
 * currently up (sc.mem_name, set by the base's 00/68 full-screen, 00/99
 * dial-step and 00/90 V/M-toggle frames) and 'V' when the main VFO is on a
 * manual frequency (mem_name absent). Clicking the side you're NOT already
 * on plays the toggle macro to move there; clicking the side you're already
 * on is a no-op (mirrors A/B's idempotent "you're already there" behavior) —
 * so the operator never accidentally double-toggles. */
function VMChip({ live, busy, rptBusy, active, playMacro, notify }) {
  const dis = !live || !!busy || rptBusy !== null;
  const pick = (side) => {
    if (side === active) {
      notify(true, `v/m already on ${side} — no change (pressing the ${side} side when ${side} is already active does nothing, like A/B)`);
      return;
    }
    const to = side === 'M' ? 'memory' : 'VFO';
    notify(true, `v/m: moving to ${to} — playing "V/M TOGGLE" macro`);
    playMacro('V/M TOGGLE');
  };
  return (
    <div className="vmchip"
      title={'V/M softkey — flip the main (A) channel between manual VFO and the last named memory. Plays the captured physical V/M soft-key macro (head-wire injection, same path as A/B). M glows green while a memory is up, V while on a manual frequency.'}>
      <button className={`vmbtn ${active === 'V' ? 'is-on' : ''}`}
        disabled={dis}
        title={active === 'V' ? 'V (manual VFO) is current' : 'Go to manual VFO (play the V/M toggle)'}
        onClick={() => pick('V')}>V</button>
      <button className={`vmbtn ${active === 'M' ? 'is-on' : ''}`}
        disabled={dis}
        title={active === 'M' ? 'M (named memory) is current' : 'Go to the last named memory (play the V/M toggle)'}
        onClick={() => pick('M')}>M</button>
    </div>
  );
}

/* ================= the 6-chip row
 * (MODE · VOX · TONE · SQL TYPE · DUAL WATCH · XBAND RPT) =================
 * One grid of six equal fluid columns. EVERY column reserves the same
 * fixed-height selector band under its button (.sels, always present), so a
 * tone/DCS/mode dropdown opening under one chip never changes a sibling's
 * width or the row's height — the grid stays a constant shape and nothing
 * below it (the control deck) jumps, whatever is toggled. */

/* MODE — the VFO transmit mode as a chip. Always has a value, so the button
 * label IS the current mode (FM / FM-N / AM / AM-N / D-STAR). Clicking drops
 * the mode list; picking one writes it (keeping the current width passband)
 * and the label updates to the new mode. */
function ModeChip({ state, mode: modeProp, live, busy, rptBusy, exec, expanded = false }) {
  // mode comes from the CI-V snapshot when present; otherwise from the prop
  // the parent derived (bridge's cached snapshot -> per-VFO store, in that
  // order) — the value is known server-side even on a cold load or during a
  // CI-V lockout, so the chip never greys out for want of a snapshot.
  const mode = (state && state.mode) || modeProp || '';
  const [menu, setMenu] = useState(false);
  const shown = menu || expanded;   // Expand All forces the menu open
  const rootRef = useRef(null);

  useEffect(() => {
    if (!menu) return;
    const close = (e) => { if (rootRef.current && !rootRef.current.contains(e.target)) setMenu(false); };
    const key = (e) => { if (e.key === 'Escape') setMenu(false); };
    document.addEventListener('mousedown', close);
    document.addEventListener('keydown', key);
    return () => { document.removeEventListener('mousedown', close); document.removeEventListener('keydown', key); };
  }, [menu]);

  const setMode = (m) => {
    setMenu(false);
    // keep the current width passband; the width chip/select owns that axis.
    // Cold load: no snapshot yet has a width — omit passband and the bridge
    // defaults to 5000 (the narrow/FM default) rather than erroring on NaN.
    const pb = Number((state && state.width));
    const args = { mode: m };
    if (Number.isFinite(pb) && pb > 0) args.passband = pb;
    exec('mode', args, `mode ${MODE_SHORT[m] || m}`);
  };

  const dis = !live || busy !== null || rptBusy !== null;
  const label = mode ? (MODE_SHORT[mode] || mode) : 'MODE';
  // green (like the dual-watch ON / xband RPT ON chips): "on = has a value",
  // the same semantics as the dual-watch chip — no `live` gate. The chip must
  // stay prominent while it's the place the mode is visible (on a memory
  // channel the MAIN line drops its mode text, including the CI-V-locked /
  // X-band-RPT case where ds is the last-good snapshot; the whole grid is
  // dimmed by .chipgrid.stale — not this chip).
  const on = !!mode;

  return (
    <div className={`chipcol${on ? ' on' : ''}`} ref={rootRef}>
      <button className="cbtn" disabled={dis}
        title={`${label} — click to change mode`}
        onClick={() => setMenu((v) => !v)}>
        {label} <small>{shown ? '↑ pick' : 'mode'}</small>
      </button>
      <div className="sels">
        {shown ? (
          <div className="seltypes">
            {MODE_OPTIONS.map((m) => (
              <button key={m} className={`seltype-opt ${m === mode ? 'seltype-act' : ''}`}
                disabled={dis}
                title={`${MODE_SHORT[m] || m} (write to rig, keeps current width)`}
                onClick={() => setMode(m)}>{MODE_SHORT[m] || m}</button>
            ))}
          </div>
        ) : null}
      </div>
    </div>
  );
}

/* SQL TYPE — the three rx sub-carrier functions (TSQL / CSQL / DSQL) folded
 * into one chip. Clicking it opens the 3-type picker; selecting a type turns
 * it on (and the others off), the button label becomes that type, and its
 * tone/code selectors appear under it. */
function SqlTypeChip({ state, live, busy, rptBusy, exec, expanded = false }) {
  const act = activeSqlType(state);
  const [menu, setMenu] = useState(false);        // is the type list open?
  const shown = menu || expanded;                 // Expand All forces the picker
  const [applying, setApplying] = useState(null); // type being switched in
  const rootRef = useRef(null);

  // close the type picker on outside click or Escape
  useEffect(() => {
    if (!menu) return;
    const close = (e) => { if (rootRef.current && !rootRef.current.contains(e.target)) setMenu(false); };
    const key = (e) => { if (e.key === 'Escape') setMenu(false); };
    document.addEventListener('mousedown', close);
    document.addEventListener('keydown', key);
    return () => { document.removeEventListener('mousedown', close); document.removeEventListener('keydown', key); };
  }, [menu]);

  const applyType = (choice) => {
    setMenu(false);
    setApplying(choice);
    // exactly one of the three is ever on: the chosen type (or none, for
    // 'OFF' — the way to turn SQL back off)
    const jobs = SQL_TYPES.map((x) => exec(
      'func', { func: x, on: choice !== 'OFF' && x === choice },
      `${x} ${choice !== 'OFF' && x === choice ? 'on' : 'off'}`).catch(() => {}));
    Promise.all(jobs).finally(() => setApplying(null));
  };

  const on = !!act;
  const label = act || 'SQL TYPE';
  const dis = !live || busy !== null || rptBusy !== null || applying !== null;

  return (
    <div className={`chipcol sql ${on ? 'on' : ''}`} ref={rootRef}>
      <button className={`cbtn ${on ? 'is-on' : ''}`}
        disabled={!live || busy !== null || rptBusy !== null}
        title={on ? `${label} active — click to change SQL type` : 'Choose a SQL type'}
        onClick={() => setMenu((v) => !v)}>
        {label} <small>{shown ? '↑ pick' : on ? 'active' : 'choose'}</small>
      </button>
      <div className="sels">
        {shown ? (
          <div className="seltypes">
            {[...SQL_TYPES, 'OFF'].map((t) => (
              <button key={t}
                className={`seltype-opt ${t === act ? 'seltype-act' : t === 'OFF' ? 'seltype-off' : ''}`}
                disabled={dis || (t === 'OFF' && !act)}
                title={t === 'TSQL' ? 'CTCSS sub-audible, keys tx + rx'
                      : t === 'CSQL' ? 'CTCSS decode on rx'
                      : t === 'DSQL' ? 'DCS code decode on rx'
                      : 'Turn SQL off (clear TSQL/CSQL/DSQL)'}
                onClick={() => applyType(t)}>{t}</button>
            ))}
          </div>
        ) : (
          act && FN_SELECTORS[act].map((sel) => (
            sel.kind === 'ctcss'
              ? <ChipTone key={sel.field} label={sel.label} tones={CTSS_TONES}
                  current={Number(state[sel.field])} disabled={busy !== null}
                  onSet={(hz, lbl) => exec(sel.field, { hz }, `${act} ${lbl}`)} />
              : <ChipDcs key={sel.field} label={sel.label} codes={DCS_CODES}
                  current={Number(state[sel.field])} disabled={busy !== null}
                  onSet={(code) => exec(sel.field, { code }, `${act} code ${code}`)} />
          ))
        )}
      </div>
    </div>
  );
}

/* Tone picker inside a chip's selector band; bound to the field its caller
   dispatches (ctcss_tone or ctcss_sql). */
function ChipTone({ label, tones, current, onSet, disabled }) {
  const curLabel = tones.find((t) => Math.round(parseFloat(t) * 10) === current)
    || (current === 0 ? '0' : (current / 10).toFixed(1));
  return (
    <label className="selwrap" title={`${label} (Hz, 0 = none)`}>
      <span>{label}</span>
      <select value={String(curLabel)} disabled={disabled}
        onChange={(e) => {
          const t = e.target.value;
          if (t === '0') onSet(0, `${label} off`);
          else onSet(Math.round(parseFloat(t) * 10), `${label} ${t} Hz`);
        }}>
        <option value="0">—</option>
        {tones.map((t) => <option key={t} value={t}>{t}</option>)}
      </select>
    </label>
  );
}

function ChipDcs({ label, codes, current, onSet, disabled }) {
  const curLabel = current ? String(current).padStart(3, '0') : '0';
  return (
    <label className="selwrap" title={`${label} (DCS, 000 = none)`}>
      <span>{label}</span>
      <select value={curLabel} disabled={disabled}
        onChange={(e) => onSet(Number(e.target.value))}>
        <option value="0">—</option>
        {codes.map((c) => <option key={c} value={c}>{c}</option>)}
      </select>
    </label>
  );
}

/* ================= small controls ================= */

function FreqInput({ current, onSet, disabled }) {
  const clean = (hz) => (hz / 1e6).toFixed(4).replace(/(\.\d*?)0+$/, '$1').replace(/\.0*$/, '');
  const [val, setVal] = useState(clean(current));
  // resync when the radio value changes and we're not editing
  useEffect(() => {
    if (document.activeElement?.tagName !== 'INPUT') setVal(clean(current));
  }, [current]);
  const commit = () => {
    const hz = mhzToHz(val);
    if (hz === null) { setVal(clean(current)); return; }
    onSet(hz, `freq ${fmtFreqHz(hz)}`);
  };
  return (
    <label className="field inline" title="Type MHz (e.g. 145.55, 430.125)">
      <span>frequency (MHz)</span>
      <span className="freqrow">
        <input className="mono" value={val} disabled={disabled}
          onChange={(e) => setVal(e.target.value)}
          onBlur={commit}
          onKeyDown={(e) => e.key === 'Enter' && commit()} />
        <button className="btn" disabled={disabled} onClick={commit}>set</button>
      </span>
    </label>
  );
}

function Sel({ label, value, options, onSet, disabled }) {
  return (
    <label className="field inline">
      <span>{label}</span>
      <select value={value} disabled={disabled}
        onChange={(e) => onSet(e.target.value)}>
        {options.map(([v, l]) => <option key={v} value={v}>{l}</option>)}
      </select>
    </label>
  );
}

/* ================= small level knob =================
 * The five level controls as mini versions of the frequency dial: rotate
 * to set. One detent (18°) = 2%; a full turn = 20%. Wheel/keys work too
 * (shift = 10%). Drag commits once on release; wheel/each-key commits per
 * step (writes are last-wins serialized, so a burst only sends the final
 * value). */
const LVL_DETENT = 0.02;          // 2% per detent
const LVL_DEG_PER_DETENT = 18;    // 20 detents per full turn

function LevelKnob({ name, label, value, min, onSet, disabled }) {
  const clamp = (n) => Number.isFinite(n) ? Math.max(min, Math.min(1, n)) : null;
  const [v, setV] = useState(() => clamp(value) ?? 0);          // local 0..1 (finite)
  const [angle, setAngle] = useState((clamp(value) ?? 0) * 360 / LVL_DETENT);
  const [writing, setWriting] = useState(false);
  const vRef = useRef(v);
  const pendingRef = useRef(null);
  const inflightRef = useRef(false);
  const engagedRef = useRef(false);
  const elRef = useRef(null);
  vRef.current = v;

  /* resync from the radio's value when idle and out of step. A missing value
     (first snapshot before the bridge had the level) must NOT poison the
     local state — hold the last known value until a real one arrives. */
  useEffect(() => {
    if (!engagedRef.current && pendingRef.current === null && !inflightRef.current
        && Number.isFinite(value)
        && Math.abs(value - vRef.current) > 0.0005) {
      setV(value);
      setAngle(value * 360 / LVL_DETENT);
    }
  }, [value]);

  const commit = useCallback((nv) => {
    const target = Math.max(min, Math.min(1, Math.round(nv / 0.001) * 0.001));
    pendingRef.current = target;
    setV(target);
    if (inflightRef.current) return;           // last-wins; the chain flushes it
    inflightRef.current = true;
    setWriting(true);
    Promise.resolve()
      .then(() => { const send = pendingRef.current; pendingRef.current = null; return onSet(send); })
      .finally(() => {
        inflightRef.current = false;
        setWriting(false);
        if (pendingRef.current !== null) commit(pendingRef.current);
      });
  }, [min, onSet]);

  const startDrag = useCallback((e) => {
    if (disabled) return;
    e.preventDefault();
    engagedRef.current = true;
    setWriting(false);
    const el = elRef.current;
    if (!el) return;
    el.setPointerCapture(e.pointerId);
    const rect = el.getBoundingClientRect();
    const cx = rect.left + rect.width / 2;
    const cy = rect.top + rect.height / 2;
    let lastAng = Math.atan2(e.clientY - cy, e.clientX - cx) * 180 / Math.PI;
    let total = 0;
    let lastDet = 0;
    const onMove = (ev) => {
      const a = Math.atan2(ev.clientY - cy, ev.clientX - cx) * 180 / Math.PI;
      let d = a - lastAng;
      if (d > 180) d -= 360; if (d < -180) d += 360;
      lastAng = a;
      total += d;
      setAngle((x) => x + d);
      const det = Math.round(total / LVL_DEG_PER_DETENT);
      const nd = det - lastDet;
      if (nd !== 0) { lastDet = det; setV(Math.max(min, Math.min(1, vRef.current + nd * LVL_DETENT))); }
    };
    const onUp = (ev) => {
      engagedRef.current = false;
      el.removeEventListener('pointermove', onMove);
      el.removeEventListener('pointerup', onUp);
      el.removeEventListener('pointercancel', onUp);
      try { el.releasePointerCapture(ev.pointerId); } catch (_) {}
      commit(vRef.current);                    // one write per turn gesture
    };
    el.addEventListener('pointermove', onMove);
    el.addEventListener('pointerup', onUp);
    el.addEventListener('pointercancel', onUp);
  }, [commit, disabled, min]);

  const onWheel = useCallback((e) => {
    if (disabled) return;
    e.preventDefault();
    commit(vRef.current + (e.deltaY < 0 ? 1 : -1) * (e.shiftKey ? 0.1 : LVL_DETENT));
  }, [commit, disabled]);

  const onKey = useCallback((e) => {
    if (disabled) return;
    let d = 0;
    if (e.key === 'ArrowUp' || e.key === 'ArrowRight') d = e.shiftKey ? 0.1 : LVL_DETENT;
    else if (e.key === 'ArrowDown' || e.key === 'ArrowLeft') d = -(e.shiftKey ? 0.1 : LVL_DETENT);
    else return;
    e.preventDefault();
    commit(vRef.current + d);
  }, [commit, disabled]);

  return (
    <div className="level-knob-wrap" title={`${label} — rotate (2%/detent, shift = 10%)`}>
      <div className={`miniknob ${writing ? 'miniknob-writ' : ''}`}
        ref={elRef} onPointerDown={startDrag} onWheel={onWheel} onKeyDown={onKey}
        tabIndex={0} role="slider" aria-label={`${label} level knob`}
        aria-valuenow={Math.round(v * 100)} aria-valuemin={Math.round(min * 100)} aria-valuemax={100}>
        <div className="miniknob-rot" style={{ transform: `rotate(${angle}deg)` }}>
          <span className="miniknob-pointer" />
        </div>
        <div className="miniknob-face mono">{Math.round(v * 100)}</div>
      </div>
      <div className="level-knob-name">{name} <span>%</span></div>
    </div>
  );
}

/* ================= rotating frequency knob =================
 * The main tuning dial. Tune by rotation: drag around the center, scroll
 * wheel, or arrow keys (shift = fast). Relative, unbounded dial.
 *
 * Steps are sized to the DISPLAY, not the radio's 10 Hz CI-V granularity:
 * one detent = 1 kHz, so every notch visibly moves the 3-decimal MHz readout
 * (an earlier 50 Hz detent sat one digit below the display — the radio moved
 * but nothing the user could see moved, which read as "not working").
 * Shift / wheel-fast = 100 kHz. The text field beside it is still there for
 * exact 1 kHz / 10 Hz entries.
 *
 * CI-V latency shapes the write path: one rigctl round-trip is ~0.45 s, so a
 * 60 Hz pointermove stream must not produce one write per event.
 *   - local frequency updates instantly (the readout is always live)
 *   - writes are serialized: at most one in flight; a newer target supersedes
 *     the pending one (last-wins) — no queue, no write storm
 *   - every completed (or failed) send is reported under the knob: a 401
 *     (no logged-in session), timeout, or dead rigctld is SURFACED now,
 *     never swallowed
 * Resync rule: while idle (nothing dragging, no write in flight) and the
 * radio's value differs, adopt the radio's value — tracks the text field,
 * on-rig keys, or another client, and a stale in-tune snapshot can't bounce
 * the dial while a write is still landing.
 */
const KNOB_FAST_FACTOR = 100;    // fast step = step * 100 (bounded below)
const KNOB_DETENTS_PER_TURN = 10;
const KNOB_STEP_DEG = 360 / KNOB_DETENTS_PER_TURN;   // 36°
const KNOB_MIN_HZ = 118e6;       // ID-5100 RX range lower edge
const KNOB_MAX_HZ = 550e6;

function FreqKnob({ current, onTune, label = 'VFO', size = 'main', disabled = false,
                   stepHz = 1000, onStatus, onTyping }) {
  // one detent = the operator's chosen tune step (persisted in the UI);
  // fast (shift / wheel-shift) = step * 100, floored at 1 kHz so a tiny
  // step never makes "fast" useless.
  const detentHz = Math.max(100, Math.round(stepHz) || 1000);
  const fastHz = Math.max(1000, Math.round(detentHz * KNOB_FAST_FACTOR));
  const [freq, setFreq] = useState(current);       // local display freq (Hz)
  const [angle, setAngle] = useState(0);           // knob rotation (degrees)
  const [engaged, setEngaged] = useState(false);   // pointer down / mid-turn
  const [writing, setWriting] = useState(false);
  const [sent, setSent] = useState(null);          // {hz, ok, msg} last completed write
  const [active, setActive] = useState(false);     // actively turning/wheeling right now
  // tap-to-type: a plain (non-rotating) TAP opens this input over the knob;
  // on a phone it brings up the 10-key pad (inputmode=decimal). Enter or a
  // second tap commits (same CI-V write path as the wheel); Escape / the
  // outside-tap closes it. Dragging still rotates — a tap is a pointerdown
  // followed by pointerup with no detent committed, which is the ONLY thing
  // that opens this (see startDrag's onUp).
  const [typing, setTyping] = useState(false);
  const [draft, setDraft] = useState('');
  const typeRef = useRef(null);
  const typeCommittedRef = useRef(false); // Enter already committed — blur is a no-op
  const typeFocusRef = useRef(false);    // input was actually focused this session
  const typeSeedRef = useRef('');        // draft as opened — unchanged blur = cancel
  const typeJustClosedRef = useRef(false); // blur closed it this gesture — the same gesture's pointerup must not re-open
  // live mirror of `typing` for the persistent event listeners (startDrag /
  // onWheel / onKey) — those closures must not capture a stale state value:
  // the overlay's open is driven from the drag's onUp, and a stale `true`
  // there is exactly what blocks a legitimate re-open tap.
  const typingRef = useRef(false);
  typingRef.current = typing;

  const freqRef = useRef(freq);
  const pendingRef = useRef(null);                 // target Hz not yet sent
  const inflightRef = useRef(false);
  const engagedRef = useRef(false);
  const elRef = useRef(null);
  const activeTimerRef = useRef(null);
  freqRef.current = freq;

  /* keep the "(shift = fast)" hint up while rotating; it hides again a
     moment after the last input — the dial stays clean when idle */
  const flashActive = useCallback((ms = 1500) => {
    if (activeTimerRef.current) clearTimeout(activeTimerRef.current);
    setActive(true);
    activeTimerRef.current = setTimeout(() => setActive(false), ms);
  }, []);
  useEffect(() => () => { if (activeTimerRef.current) clearTimeout(activeTimerRef.current); }, []);

  /* at most one in-flight write; a newer target supersedes the pending one */
  const push = useCallback((hz) => {
    if (disabled) return;
    const target = Math.max(KNOB_MIN_HZ, Math.min(KNOB_MAX_HZ, Math.round(hz)));
    pendingRef.current = target;
    setFreq(target);
    if (inflightRef.current) return;               // newer target supersedes
    inflightRef.current = true;
    setWriting(true);
    Promise.resolve()
      .then(() => {
        const send = pendingRef.current;
        pendingRef.current = null;
        return onTune(send);
      })
      .then((res) => {
        setSent({ hz: target, ok: !!(res && res.ok), msg: res ? (res.msg || '') : '', wall: Date.now() });
      })
      .catch((e) => {
        // NEVER silent: a 401 (no session), a dead rigctld, or a timeout used
        // to vanish in this catch and the knob looked broken while turning.
        setSent({ hz: target, ok: false, msg: (e && e.message) || String(e), wall: Date.now() });
      })
      .finally(() => {
        inflightRef.current = false;
        setWriting(false);
        // chain-flush if a new target arrived mid-write (fast continuous turn)
        if (pendingRef.current !== null) push(pendingRef.current);
      });
  }, [onTune, disabled]);

  /* ---- tap-to-type: open / commit / cancel ------------------------------
   * A plain tap (pointerdown+up, no detent committed) opens the input; on a
   * phone inputmode=decimal brings up the 10-key pad (digits + dot). The
   * value is MHz with an optional decimal — same units the display shows.
   * Commit runs the same serialized push() path as a drag detent.
   *   Enter / "done" key        -> ALWAYS commit (explicit intent, writes)
   *   Escape                    -> cancel (no write)
   *   blur (iOS "Cancel", focus lost), draft UNCHANGED -> cancel (no write —
   *       an unchanged write on a memory channel would detune it)
   *   blur, draft CHANGED       -> commit
   *   tap while open            -> hits the overlay (it covers the knob), so
   *       the dial can't grab the drag; only a corner tap (outside the
   *       overlay's rounded shape) reaches the knob, which just blurs/cancels. */
  const closeType = useCallback(() => {
    typeJustClosedRef.current = true;
    setTyping(false);
  }, []);
  const openType = useCallback(() => {
    if (disabled) return;   // locked CI-V: nothing to write (same as the keypad)
    // Start BLANK, not with the current frequency: typing a new frequency
    // should not require backspacing out the old one first. An empty draft
    // is treated as unchanged on blur (cancel), so tapping open and tapping
    // away writes nothing. Commit accepts partial entries — "145" and
    // "145.5" are valid (commitType pads the decimal: 145 -> 145.000 MHz).
    setDraft('');
    typeSeedRef.current = '';
    typeCommittedRef.current = false;
    typeJustClosedRef.current = false;   // a fresh open: the next blur-closing gesture may re-open freely
    setTyping(true);
    // The input is ALWAYS mounted (.knob-type is opacity-hidden unless .open),
    // so focus() runs SYNCHRONOUSLY inside the tap's user-activation window:
    // a setTimeout/focus-on-mount would lose the window and iOS would not
    // bring up the keyboard. The field opens empty (the placeholder shows the
    // MHz format the user should type).
    const el = typeRef.current;
    if (el) { el.focus(); typeFocusRef.current = true; }
  }, [disabled]);
  const commitType = useCallback(() => {
    const m = /^\s*(\d{1,4})(?:\.(\d{1,6}))?\s*$/.exec(draft);
    typeCommittedRef.current = true;
    typeJustClosedRef.current = true;
    setTyping(false);
    if (!m) return;   // unparseable draft -> just close, no write
    const frac = m[2] ? Number(m[2].padEnd(3, '0')) : 0;
    push(Math.round((Number(m[1]) + frac / 1000) * 1e6));
  }, [draft, push]);
  const onTypeBlur = () => {
    if (typeCommittedRef.current) return;   // Enter already committed
    if (!typeFocusRef.current) { closeType(); return; }  // never focused (the opening tap blurred the knob)
    if (draft.trim() === typeSeedRef.current) { closeType(); return; }  // unchanged = cancel
    commitType();
  };
  const onTypeChange = (e) => {
    let d = e.target.value.replace(/[^0-9.]/g, '');
    const dot = d.indexOf('.');
    if (dot !== -1) d = d.slice(0, dot + 1) + d.slice(dot + 1).replace(/\./g, '');
    setDraft(d);
  };
  const onTypeKey = (e) => {
    if (e.key === 'Enter') { e.preventDefault(); e.stopPropagation(); commitType(); }
    else if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); closeType(); }
  };
  const onTypePointerDown = (e) => {
    // the tap must NOT fall through to the knob's rotation drag
    e.stopPropagation();
    if (typeRef.current) typeRef.current.focus();
  };


  /* resync from the radio when idle, nothing in flight, and out of step */
  useEffect(() => {
    if (!engagedRef.current && pendingRef.current === null && !inflightRef.current
        && Math.abs(current - freqRef.current) > 0) {
      setFreq(current);
    }
  }, [current]);

  /* ---- report write/hint status to the parent (LCD action row) ----------
   * The dial no longer carries its own "writing… → sent / failed" line or the
   * "(shift = fast)" hint — both surface briefly on the display's action row
   * instead. writing = live while a write is in flight; ok/err = transient
   * (auto-cleared after a beat); active = the fast hint lingers briefly after
   * the last input. The parent renders it; we only push + own the timeout. */
  const statusTimer = useRef(null);
  useEffect(() => {
    if (typeof onStatus !== 'function') return;
    if (writing) {
      if (statusTimer.current) { clearTimeout(statusTimer.current); statusTimer.current = null; }
      onStatus({ text: `writing to radio…${active ? ' · (shift = fast)' : ''}`, busy: true });
      return;
    }
    if (sent) {
      onStatus({ text: sent.ok ? `→ ${fmtFreqHz(sent.hz)} sent` : `send failed: ${sent.msg || 'unknown error'}`,
                 ok: sent.ok, err: !sent.ok });
      if (statusTimer.current) clearTimeout(statusTimer.current);
      statusTimer.current = setTimeout(() => { statusTimer.current = null; onStatus(null); }, sent.ok ? 2600 : 3500);
      return;
    }
    if (active) { onStatus({ text: '(shift = fast)', busy: true }); return; }
    if (statusTimer.current) { clearTimeout(statusTimer.current); statusTimer.current = null; }
    onStatus(null);
  }, [writing, sent, active, onStatus]);
  useEffect(() => () => {
    if (statusTimer.current) clearTimeout(statusTimer.current);
    if (typeof onStatus === 'function') onStatus(null);
  }, [onStatus]);

  /* type-in hint on the display action row: brief "type MHz · Enter = set"
     while the overlay is open (auto-cleared when it closes). Same transient
     channel as the write status — the LCD action row is where transient
     head feedback lives. */
  const hintTimer = useRef(null);
  useEffect(() => {
    if (typeof onStatus !== 'function') return;
    if (typing) {
      onStatus({ text: 'type MHz · Enter = set', busy: true });
      return;
    }
    if (hintTimer.current) { clearTimeout(hintTimer.current); hintTimer.current = null; }
  }, [typing, onStatus]);

  /* ---- pointer rotation: angle delta -> detent delta (symmetric) -------- */
  const startDrag = useCallback((e) => {
    e.preventDefault();
    engagedRef.current = true;
    setEngaged(true);
    setSent(null);
    typeJustClosedRef.current = false;   // a fresh gesture begins
    const el = elRef.current;
    if (!el) return;
    el.setPointerCapture(e.pointerId);
    const rect = el.getBoundingClientRect();
    const cx = rect.left + rect.width / 2;
    const cy = rect.top + rect.height / 2;
    let lastAng = Math.atan2(e.clientY - cy, e.clientX - cx) * 180 / Math.PI;
    let total = 0;                                  // unwrapped rotation, degrees
    let lastDet = 0;                                // detents already committed
    const onMove = (ev) => {
      const a = Math.atan2(ev.clientY - cy, ev.clientX - cx) * 180 / Math.PI;
      let d = a - lastAng;
      if (d > 180) d -= 360; if (d < -180) d += 360;   // unwrap across ±180
      lastAng = a;
      total += d;
      setAngle((v) => v + d);
      flashActive();
      const det = Math.round(total / KNOB_STEP_DEG);   // symmetric both ways
      const nd = det - lastDet;
      if (nd !== 0) {
        lastDet = det;
        push(freqRef.current + nd * detentHz);
      }
    };
  const onUp = (ev) => {
      engagedRef.current = false;
      setEngaged(false);
      el.removeEventListener('pointermove', onMove);
      el.removeEventListener('pointerup', onUp);
      el.removeEventListener('pointercancel', onUp);
      try { el.releasePointerCapture(ev.pointerId); } catch (_) {}
      // the final value was already queued inside push() and flushes itself.
      // A plain tap — down then up with NO detent committed — opens the
      // type-in overlay (dragging is the only other pointerdown behavior).
      // while the overlay is open the knob can't be the hit target (it
      // covers the face); typingRef (live) covers the corner-tap case where
      // the tap's blur just closed the overlay and this same pointerup must
      // not immediately re-open it — the next gesture re-arms via startDrag.
      if (!typingRef.current && !lastDet && !typeJustClosedRef.current) openType();
    };
    el.addEventListener('pointermove', onMove);
    el.addEventListener('pointerup', onUp);
    el.addEventListener('pointercancel', onUp);
  }, [push, detentHz, openType]);

  /* wheel: one detent per notch (shift = fast); no page scroll on knob.
     While the type-in overlay is open the knob stays inert — the input is
     active, not the dial. */
  const onWheel = useCallback((e) => {
    e.preventDefault();
    if (typingRef.current) return;
    const step = e.shiftKey ? fastHz : detentHz;
    flashActive();
    push(freqRef.current + (e.deltaY < 0 ? step : -step));
  }, [push, flashActive, detentHz, fastHz]);

  /* keys: arrows = tune step, shift + arrows = fast; inert while typing */
  const onKey = useCallback((e) => {
    if (typingRef.current) return;
    const step = e.shiftKey ? fastHz : detentHz;
    let d = 0;
    if (e.key === 'ArrowRight' || e.key === 'ArrowUp') d = step;
    else if (e.key === 'ArrowLeft' || e.key === 'ArrowDown') d = -step;
    else return;
    e.preventDefault();
    flashActive();
    push(freqRef.current + d);
  }, [push, flashActive, detentHz, fastHz]);

  /* short human label for a step size (Hz/kHz) for the knob face */
  const stepLabel = (hz) => (hz >= 1e3
      ? (hz % 1e3 === 0 ? `${hz / 1e3}k` : `${(hz / 1e3).toFixed(1)}k`)
      : `${hz}`);

  const mhz = (freq / 1e6).toFixed(3);
  return (
    <div className={`knob-wrap ${size === 'sm' ? 'knob-wrap-sm' : ''} ${typing ? 'knob-wrap-typing' : ''}`} ref={elRef}>
      <div className={`knob ${size === 'sm' ? 'knob-sm' : ''} ${engaged ? 'knob-on' : ''} ${writing ? 'knob-writ' : ''} ${disabled ? 'knob-disabled' : ''} ${typing ? 'knob-typing' : ''}`}
        onPointerDown={startDrag} onWheel={onWheel} onKeyDown={onKey}
        tabIndex={disabled ? -1 : 0} role="slider" aria-label={`${label} frequency knob`}
        aria-disabled={disabled || undefined}
        aria-valuenow={freq / 1e3} aria-valuemin={KNOB_MIN_HZ / 1e3} aria-valuemax={KNOB_MAX_HZ / 1e3}
        aria-valuetext={fmtFreqHz(freq)}
        title={disabled ? `${label} — enable dual watch to tune`
                        : `Drag to rotate · scroll wheel (shift = ×${KNOB_FAST_FACTOR}) · arrow keys. Step: ${stepLabel(detentHz)} per detent.`}>
        <div className="knob-rot" style={{ transform: `rotate(${angle}deg)` }}>
          <span className="knob-pointer" />
          {Array.from({ length: KNOB_DETENTS_PER_TURN }, (_, i) => (
            <span key={i} className="knob-tick" style={{ transform: `rotate(${i * KNOB_STEP_DEG}deg)` }} />
          ))}
        </div>
        <div className="knob-face">
          <span className={`knob-mhz mono ${size === 'sm' ? 'knob-mhz-sm' : ''}`}>{mhz}</span>
          <span className="knob-unit">{label}{size !== 'sm' ? ` · ${stepLabel(detentHz)}` : ''}</span>
        </div>
        {/* always mounted so openType() can focus() inside the tap's user
            activation window; .knob-type is opacity-hidden unless .open */}
        <div className={`knob-type${typing ? ' open' : ''}`} onPointerDown={onTypePointerDown} aria-hidden={!typing}>
            <input ref={typeRef} className="knob-type-input mono"
              inputMode="decimal" autoComplete="off" maxLength={9}
              spellCheck={false} enterKeyHint="done"
              value={typing ? draft : ''}
              onFocus={(e) => { typeFocusRef.current = true; if (typing) e.target.select(); }}
              onChange={onTypeChange} onKeyUp={onTypeKey} onBlur={onTypeBlur}
              tabIndex={typing ? 0 : -1}
              placeholder="0.000" aria-label={`${label} frequency in MHz — type and press Enter to set`} />
            <small>MHz · Enter = set</small>
          </div>
      </div>
    </div>
  );
}
