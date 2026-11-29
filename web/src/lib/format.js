/** Time + value formatting for the radio remote UI. */

const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];

/** Timestamp -> 'HH:MM:SS' wall clock (local). Accepts epoch seconds,
 *  epoch ms, or ISO strings (PostgREST returns timestamptz as ISO). */
export function fmtTs(t) {
  if (!t) return '—';
  let ms;
  if (typeof t === 'number') ms = t < 1e12 ? t * 1000 : t;
  else ms = new Date(t).getTime();
  if (Number.isNaN(ms)) return '—';
  return new Date(ms).toLocaleTimeString('en-US', { hour12: false });
}

/** 'YYYY-MM-DD HH:MM' -> short date. */
export function fmtDay(day) {
  const [, m, d] = String(day).split('-');
  return `${MONTHS[Number(m) - 1] || '?'} ${d}`;
}

export function timeAgo(ts) {
  if (!ts) return '—';
  const ms = Date.now() - new Date(ts).getTime();
  const min = Math.round(ms / 60000);
  if (min < 1) return 'just now';
  if (min < 60) return `${min} min ago`;
  const h = Math.round(min / 60);
  if (h < 24) return `${h} h ago`;
  return `${Math.round(h / 24)} d ago`;
}

/** Uptime seconds (bridge monotonic) -> '3h 12m 05s'. */
export function fmtUptime(s) {
  if (!s || Number.isNaN(s)) return '—';
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), sec = Math.floor(s % 60);
  const pad = (n) => String(n).padStart(2, '0');
  return h > 0 ? `${h} h ${pad(m)} m ${pad(sec)} s` : `${m} m ${pad(sec)} s`;
}

/** Bytes/s -> '32 B/s' / '1.2 KB/s'. */
export function fmtRate(bps) {
  if (bps === null || bps === undefined || Number.isNaN(bps)) return '—';
  if (bps < 1024) return `${Math.round(bps)} B/s`;
  return `${(bps / 1024).toFixed(1)} KB/s`;
}

/** Seconds-ago -> 'now' / '42s' / '12m 05s' / '3h 12m' (per-field freshness
 *  of the decoded screen buffer; fields are sent on change, not per second). */
export function fmtAge(s) {
  if (s === null || s === undefined || Number.isNaN(s)) return '—';
  if (s < 5) return 'now';
  if (s < 90) return `${Math.round(s)}s`;
  if (s < 3600) return `${Math.floor(s / 60)}m ${String(Math.floor(s % 60)).padStart(2, '0')}s`;
  return `${Math.floor(s / 3600)}h ${String(Math.floor((s % 3600) / 60)).padStart(2, '0')}m`;
}

/** Compact big counter. */
export function fmtCount(n) {
  if (n === null || n === undefined) return '—';
  if (n >= 1e6) return `${(n / 1e6).toFixed(1)}M`;
  if (n >= 1e3) return `${(n / 1e3).toFixed(1)}k`;
  return String(n);
}

/** Hz (rigctl unit, whole number) -> '145.550 MHz' (145.550000 -> 145.550). */
export function fmtFreqHz(hz) {
  if (hz === null || hz === undefined || Number.isNaN(hz) || !Number(hz)) return '—';
  const n = Number(hz);
  const mhz = n / 1e6;
  const s = (mhz >= 100 ? mhz.toFixed(3) : mhz.toFixed(mhz >= 10 ? 3 : 4)).replace(/0+$/, '').replace(/\.$/, '.0');
  return `${s} MHz`;
}

/** MHz (user-typed, e.g. '145.55' or '430.125') -> Hz int. null if unparseable. */
export function mhzToHz(str) {
  const t = String(str).trim();
  if (!t || t.includes('.')) {
    const m = t.match(/^(\d{1,3})(?:\.(\d{1,5}))?$/);
    if (!m) return null;
    const whole = Number(m[1]);
    const frac = m[2] ? Number('0.' + m[2]) : 0;
    const hz = Math.round((whole + frac) * 1e6);
    return Number.isFinite(hz) && hz > 0 ? hz : null;
  }
  const n = Number(t);
  return Number.isFinite(n) && n > 0 ? Math.round(n * 1e6) : null;
}

/** Hz offset -> human '+0.6 MHz' / '-0.6 MHz' / '0 (none)'. */
export function fmtOffsetHz(hz) {
  const n = Number(hz);
  if (!n) return '0 (none)';
  const sign = n > 0 ? '+' : '−';
  return `${sign}${(Math.abs(n) / 1e6).toFixed(3)} MHz`;
}
