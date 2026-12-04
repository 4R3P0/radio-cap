# Radio-Cap Roadmap

Living list of upcoming features and planned work for the ID-5100 base/head
bridge project. Each entry carries a status:

- **spec** — design written, not started
- **in-progress** — being built on a feature branch
- **done** — merged to `main` / released
- **parked** — deferred, reason noted

Keep this file current as features move between states. The most recent work is
at the top of each section.

---

## Planned

- **Deploy-parity / version-skew detection** — stamp the bridge's own build hash
  into `/json/state`; a read-server or gate step compares the deployed edge-box
  build against the committed release tip and flags skew. Directly prevents the
  "bridge offline" 404 incident documented in `specs/scheduler-deploy-gap.md`
  (k3s SPA running ahead of the edge bridge). **status: spec**
- **Scheduler store → shared Postgres** — move `ProfileStore`/`ScheduleStore` off
  local `_JsonStore` files (`radio_profiles.json`, `radio_schedules.json`) into the
  shared `radio` schema, so a schedule/profile created on one box is visible from
  any console and survives an edge re-provision. This is what actually delivers the
  "multi-edge sync" backlog item (promoted here). **status: spec**
- **Event-based scheduler triggers** — extend the macro/event scheduler beyond
  5-field cron time triggers to condition triggers (fire on RPT state change, VFO
  frequency hit, sunrise/sunset). Absorbs the "follow-me per day-of-week" backlog
  item as a cheap `dow` subset. **status: spec**

---

## Backlog (ideas, not yet specced)

_(add candidate features here as one-liners; promote to "Planned" once a spec is
started)_

- Surface decoded GPS/NMEA: FINDINGS marks the `FE 1A` → NMEA decode as solved and
  verified, but nothing reaches `/json/state` or the UI; parse GPRMC to lat/lon and
  add a map pin.
- Dedicated `/json/health` endpoint: ports up/err, rx rates, uptime on a cheap route
  (currently buried in the full-screen `/json/state` decode); cleaner target for the
  watchdog + k8s liveness probes.
- IS→RF gate + forward filtering: true internet→RF (3rd-party wrap) is not
  implemented; add a UI to pick which callsigns to forward/drop.
- Optional static-token auth mode: control endpoints are Supabase-JWT-only or fully
  open (`RADIO_BRIDGE_AUTH=*** a single-box/LAN deployment with no Supabase can't
  gate the control surface.
- Complete the button map: only a verified `(screen, code)` → button subset is
  mapped; a systematic capture/labeling pass for arbitrary macro authoring.

---

## Done (recent)

- **On-head COM softkey status indicator** — the idle head's last softkey slot
  blinks `COM` (inverted light-on-dark, RPT-flash style) as a link-health cue,
  paused for 30 s on any head input, with a web toggle. Hybrid in-transit label
  surgery + silence self-refresh; inverted blink driven by the `FE 00 67 <code>
  FD` softkey-inversion frame with a function-coded gate.
- **Scheduled radio states (macro/event scheduler)** — auto-apply a complete
  dual-VFO snapshot (both bands' freq/mode/tone/DCS/squelch + radio-level +
  XBAND RPT) at a set time, one-shot or recurring, on the edge box's local
  clock; optional auto-revert. Web panel for profiles/schedules + force-apply.
  Includes the name-keyed profile store fixes (delete/rename by name) and
  server-minted schedule ids.

_(both above are on `public-release`, user-verified on the live radio, and in
the squash/review queue)_

- Wireless-head display power toggle via edge GPIO; optional native-UART
  (`/dev/ttyAMA0`) parallel path for the base role.
- Persistent `rigctl -m 2` session (no per-poll VFO yank).
- A/B VFO switch, V/M soft-key, main-dial up/down head-wire macros.
- XBAND RPT ON/OFF macros (single-first-press wake fix, 2026-11-28).
