#!/usr/bin/env python3
"""test_head_status_chunk.py — hardware-free unit tests for the on-head
blinking label indicator (a
single label — default "COM" — BLINKS in ONE softkey slot only, exactly like
RPT; by default that is the LAST slot (HEAD_STATUS_SLOT_IDX), all others are
never touched).

No serial ports, no bridge process: the surgery logic is exercised against
two REAL captured `FE 00 68 ... FD` main-screen chunks (334 bytes) from this
radio — one with a FULL softkey row (main VFO screen) and one with blank
slots (RPT mode). Run: python3 test_head_status_chunk.py
"""
import os, sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

# Real frames captured 2026-10/11 (see captures/bridge_20261031_091251 etc.).
# MAIN: main VFO screen — all six softkey slots filled: `F-1  V/M  CALL MW   SCAN MONI`
MAIN_HEX = "FE006840080290000000000000000000000000000000000000000000000000000000004000000000000000900000000000000008ACEAB08000000001000000000044616453696D706C6578353530202020303034202020000000000000000000000000000000000000000000000000000000000000000000000000180400000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000199FC0E08000000001000003080000000000000000000000000000000000303030202020000000000000000000000000000000000000000000000000000000000000000000000000000400000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000462D312020562F4D202043414C4C204D572020205343414E204D4F4E4920FD"

# RPT: cross-band repeat engaged — slots 3-6 blank: `RPT  MONI                     `
RPT_HEX = "FE006840080290000000000000000000000000000000000000000000000000000000004000000000000000900000000000000008BBB7C0800000000100000000004135322D4C4F572D4E4152524F572020303031202020000000000000000000000000000000000000000000000000000000000000000000000000080400000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000199FC0E0800000000100000308000000000000000000000000000000000030303020202000000000000000000000000000000000000000000000000000000000000000000000000008040000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000052505420204D4F4E49202020202020202020202020202020202020202020FD"

fails = []


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        fails.append(name)


import radio_bridge as rb  # noqa: E402

MAIN = bytes.fromhex(MAIN_HEX)
RPT = bytes.fromhex(RPT_HEX)
G = rb.LABEL_GRID_OFF          # 303
W = rb.LABEL_SLOT_W            # 5
SI = rb.HEAD_STATUS_SLOT_IDX   # which slot the label occupies (default: last)
SOFF = G + SI * W              # byte offset of the status slot in a 334B chunk

# --- sanity on the fixtures themselves -----------------------------------
check("fixture: MAIN is a 334-byte FE 00 68 ... FD chunk",
      len(MAIN) == 334 and MAIN[:3] == b"\xfe\x00\x68" and MAIN[-1:] == b"\xfd")
check("fixture: RPT is a 334-byte FE 00 68 ... FD chunk",
      len(RPT) == 334 and RPT[:3] == b"\xfe\x00\x68" and RPT[-1:] == b"\xfd")
check("fixture: MAIN row is full (no blank slot)",
      all(any(b != 0x20 for b in MAIN[G + W * i:G + W * i + W]) for i in range(6)))
check("fixture: RPT row has slots 3-6 blank",
      all(b == 0x20 for b in RPT[G + 15:G + 30]))

# --- surgery_display_chunk (rev 6: single label, ONE slot only) --------------
# By default the label occupies the LAST slot (SI = HEAD_STATUS_SLOT_IDX).
# MAIN row:  `F-1  V/M  CALL MW   SCAN MONI `  (slot5 = "MONI ")
# RPT  row:  `RPT  MONI                     `  (slot5 = "     ", blank)

# T6: label ON phase — "COM" replaces the status slot ONLY; all others kept
out = rb.surgery_display_chunk(MAIN, "COM", show_status=True)
row = out[G:G + 30].decode("ascii")
check("T6 status slot (last) shows the label", row[SI * W:] == "COM  ")
check("T6 slots 1-5 untouched (real labels kept)",
      row[:SI * W] == "F-1  V/M  CALL MW   SCAN ")
# every byte outside the status slot identical
same = all(out[i] == MAIN[i] for i in range(len(MAIN)) if not (SOFF <= i < SOFF + W))
check("T6 bytes outside status slot unchanged", same)

# T7: RPT-mode row — status slot was "     ", now "COM  "; the rest intact
out = rb.surgery_display_chunk(RPT, "COM", show_status=True)
row = out[G:G + 30].decode("ascii")
check("T7 RPT status slot rewritten to COM", row[SI * W:] == "COM  ")
check("T7 RPT slots 1-5 untouched", row[:SI * W] == "RPT  MONI " + " " * 15)

# T8: blink OFF phase — byte-identical pass-through (radio's own label restored)
out = rb.surgery_display_chunk(MAIN, "COM", show_status=False)
check("T8 off-phase -> byte-identical original", out == MAIN)

# T9: empty label — untouched
check("T9 empty label -> byte-identical", rb.surgery_display_chunk(RPT, "") == RPT)

# T10: non-display frames pass through byte-identical
poll = b"\xfe\x04\x40\x12\xfd"
check("T10 non-0068 frame untouched", rb.surgery_display_chunk(poll, "COM") == poll)
blink = b"\xfe\x01\x94RPT\xfd"
check("T10 01 94 blink frame untouched", rb.surgery_display_chunk(blink, "COM") == blink)

# T11: truncated / malformed chunks pass through (pure & total)
check("T11 short chunk untouched", rb.surgery_display_chunk(b"\xfe\x00\x68ab", "COM") == b"\xfe\x00\x68ab")
bad = bytearray(RPT); bad[-1] = 0x00          # broken footer
check("T11 broken footer untouched", rb.surgery_display_chunk(bytes(bad), "COM") == bytes(bad))

# T12: a label longer than the slot is truncated to the slot width and never
#      bleeds past it (into the trailing byte / frame footer). The status slot
#      is the LAST one, so "no bleed" = slots 1-5 intact AND the FD footer kept.
out = rb.surgery_display_chunk(RPT, "COMMS", show_status=True)
row = out[G:G + 30].decode("ascii")
check("T12 long label truncated to slot width", row[SI * W:] == "COMMS")
check("T12 no bleed: slots 1-5 intact", row[:SI * W] == "RPT  MONI " + " " * 15)
check("T12 no bleed: frame footer (FD) preserved", out[-1:] == b"\xfd" and out[SOFF + W:SOFF + W + 1] == RPT[SOFF + W:SOFF + W + 1])

# --- head_status_phase (the 5 s blink) --------------------------------------
rb.HEAD_STATUS_BLINK_S = 5.0
check("T13 phase=1 at t=0 (label first)", rb.head_status_phase(0.0) == 1)
check("T13 phase=1 just before 2.5", rb.head_status_phase(2.49) == 1)
check("T13 phase=0 at 2.5 (original restored)", rb.head_status_phase(2.5) == 0)
check("T13 phase=0 just before 5", rb.head_status_phase(4.99) == 0)
check("T13 phase=1 again at 5.0 (cycle repeats)", rb.head_status_phase(5.0) == 1)
check("T13 phase stable across a long window",
      all(rb.head_status_phase(t) in (0, 1) for t in [x * 0.25 for x in range(40)]))

# --- apply_head_status (the pump hook) --------------------------------------
rb.HEAD_STATUS_LABEL = "COM"

# T14: feature off -> byte-identical, even with a chunk inside
rb.HEAD_STATUS_ENABLED = False
check("T14 feature off -> no-op", rb.apply_head_status(MAIN + poll) == MAIN + poll)

# Reset the head-input pause state so now=0.0 is not "within 30s of input".
rb.HEAD_STATUS_LAST_INPUT_T = 0.0

# T15: on + label phase -> status slot rewritten, slots 1-5 + trailing frame intact
rb.HEAD_STATUS_ENABLED = True
rb.HEAD_STATUS_ACTIVE = True
data = RPT + poll
out = rb.apply_head_status(data, now=0.0)
check("T15 label phase: length preserved, trailing frame intact",
      len(out) == len(data) and out.endswith(poll))
row = out[G:G + 30].decode("ascii")
check("T15 label phase: status slot shows COM", row[SI * W:] == "COM  ")
check("T15 label phase: slots 1-5 untouched", row[:SI * W] == "RPT  MONI " + " " * 15)

# T16: on + original phase -> zero diff (returns the same bytes)
out = rb.apply_head_status(data, now=2.5)
check("T16 original phase -> byte-identical", out == data)

# T17: label is independent of link state (it's a presence indicator, not
#      a status code) — down links change nothing about the row content
rb.STATS.up["base"] = False
rb.STATS.up["head"] = False
out = rb.apply_head_status(RPT, now=0.0)
row = out[G:G + 30].decode("ascii")
check("T17 link state does not alter the label", row[SI * W:] == "COM  ")
rb.STATS.up["base"] = True
rb.STATS.up["head"] = True

# T18: incomplete trailing chunk (no FD yet) passes through untouched
partial = RPT[:100]
check("T18 incomplete chunk untouched", rb.apply_head_status(partial, now=0.0) == partial)

# --- note_base_chunk + Half B state -----------------------------------------
rb.HEAD_STATUS["last_chunk"] = None
rb.HEAD_STATUS["last_chunk_t"] = 0.0
rb.HEAD_STATUS["acc"] = bytearray()
rb.note_base_chunk(RPT + poll)
check("T19 note_base_chunk stores the original (pre-surgery) chunk",
      rb.HEAD_STATUS["last_chunk"] == RPT)
rb.note_base_chunk(poll)          # no chunk inside -> previous kept
check("T20 note_base_chunk ignores chunkless data", rb.HEAD_STATUS["last_chunk"] == RPT)

# T21: chunk split across two reads is reassembled (334 B spans read
#      boundaries; a single sender's stream is never interleaved, so the next
#      bytes after a partial chunk are always the rest of that chunk). The
#      fixture's chunk sits at byte 0, so prepend a poll frame to model a
#      mid-stream read boundary.
stream = poll + RPT                            # what one read could contain
rb.HEAD_STATUS["acc"] = bytearray()
rb.HEAD_STATUS["last_chunk"] = None            # clear T19/T20 residue
rb.HEAD_STATUS["last_chunk_t"] = 0.0
rb.note_base_chunk(stream[:150])               # cuts INSIDE the chunk (poll=5)
check("T21a partial chunk not yet stored", rb.HEAD_STATUS["last_chunk"] is None)
rb.note_base_chunk(stream[150:])               # rest arrives in a later read
check("T21b reassembled across reads", rb.HEAD_STATUS["last_chunk"] == RPT)
check("T21c timestamp set on store", rb.HEAD_STATUS["last_chunk_t"] > 0)

# T22: Half B decision — staleness-gated (NOT byte-rate gated), phase-driven
out = rb.half_b_outbound(RPT, 4.0, now=0.0)
check("T22 fresh chunk (age<5s) -> no resend", out is None)
out = rb.half_b_outbound(RPT, None, now=0.0)
check("T22 never saw a chunk -> no resend (boot edge case)", out is None)
# a parked base never sends another chunk, so once seen the buffer replays
# INDEFINITELY — even hours later the blink must still be alive
out = rb.half_b_outbound(RPT, 3600.0, now=0.0)
check("T22 very old chunk (age 1h) -> still resends (indefinite replay)", out is not None)
out = rb.half_b_outbound(RPT, 6.0, now=0.0)    # stale + label phase (t=0)
row = out[SOFF:SOFF + W].decode("ascii")
check("T22 stale + label phase -> status slot rewritten", row == "COM  ")
out = rb.half_b_outbound(RPT, 6.0, now=2.5)    # stale + original phase
check("T22 stale + original phase -> untouched buffer (blink off half)", out == RPT)

# T23: Half B resend content — label phase resends the status-slot rewrite,
#      original phase resends the untouched buffer (that IS the "original
#      label" half).
phase_on = rb.surgery_display_chunk(RPT, "COM", show_status=(rb.head_status_phase(0.0) == 1))
phase_off = rb.surgery_display_chunk(RPT, "COM", show_status=(rb.head_status_phase(2.5) == 1))
check("T23 half-B: on-phase resend rewritten", phase_on != RPT)
check("T23 half-B: off-phase resend = original buffer", phase_off == RPT)

# --- head-input pause (stand down while the operator is using the radio) ----
rb.HEAD_STATUS_ENABLED = True
rb.HEAD_STATUS_ACTIVE = True
rb.HEAD_STATUS_LAST_INPUT_T = 0.0

# T24: no input recorded -> not paused (indicator runs)
check("T24 no head input -> not paused", rb.head_status_paused(100.0) is False)

# T25: an input at t=100 arms a 30 s pause
rb.HEAD_STATUS_LAST_INPUT_T = 100.0
check("T25 within 30s of head input -> paused", rb.head_status_paused(110.0) is True)
check("T25 at the 30s boundary (==) -> not paused", rb.head_status_paused(130.0) is False)
check("T25 just past 30s -> not paused", rb.head_status_paused(130.5) is False)

# T26: while paused, apply_head_status is a byte-identical no-op even in the
#      label phase (the forced repaint / in-transit surgery must stand down so
#      the dial can track cleanly).
rb.HEAD_STATUS_LAST_INPUT_T = 100.0
out = rb.apply_head_status(RPT, now=110.0)   # t=110 is within the pause window
check("T26 paused -> apply_head_status no-op (label phase ignored)", out == RPT)

# T27: after the pause expires, the blink resumes on its own
rb.HEAD_STATUS_LAST_INPUT_T = 100.0
out = rb.apply_head_status(RPT, now=131.0)   # past the 30s window
row = out[SOFF:SOFF + W].decode("ascii")
check("T27 after pause expires -> blink resumes (status slot rewritten)", row == "COM  ")

# T28: runtime toggle OFF -> head_status_active() False -> no-op even when
#      enabled and idle (the web "COM Status" switch).
rb.HEAD_STATUS_LAST_INPUT_T = 0.0
ok, err = rb.set_head_status_active(False, actor="test")
check("T28 toggle off accepted", ok is True)
check("T28 active() False after toggle off", rb.head_status_active() is False)
out = rb.apply_head_status(RPT, now=0.0)
check("T28 toggled-off -> apply_head_status no-op", out == RPT)

# T29: toggle back ON restores the blink
ok, err = rb.set_head_status_active(True, actor="test")
check("T29 toggle on accepted", ok is True)
check("T29 active() True after toggle on", rb.head_status_active() is True)
out = rb.apply_head_status(RPT, now=0.0)
row = out[SOFF:SOFF + W].decode("ascii")
check("T29 toggled-on -> blink active again", row == "COM  ")

# T30: env-disabled (HEAD_STATUS_ENABLED False) -> toggle is refused, no-op
rb.HEAD_STATUS_ENABLED = False
ok, err = rb.set_head_status_active(True, actor="test")
check("T30 env-disabled -> toggle refused", ok is False)
check("T30 env-disabled -> active() stays False", rb.head_status_active() is False)

# --- inverted (light-on-dark) blink: FE 00 67 <code> FD ----------------------
# The head inverts a softkey from this frame alone (verified: a real MONI
# press makes the base send fe006717fd, release fe006700fd — no display
# chunk). Code is FUNCTION-coded: 0x17 = MONI. So we may only emit it when
# MONI occupies our status slot (the MAIN fixture); on the RPT fixture MONI
# sits in slot 2, and emitting 0x17 there would light the WRONG softkey.

# T31: inversion_frame — exact bytes per phase. The code rides phase 0 (see
# inversion_frame docstring for why this is a phase-offset correction: it puts
# the dark bg on COM, not MONI).
check("T31 original half -> FE 00 67 17 FD (invert -> lands on COM after offset)",
      rb.inversion_frame(0) == b"\xfe\x00\x67\x17\xfd")
check("T31 label half -> FE 00 67 00 FD (clear)",
      rb.inversion_frame(1) == b"\xfe\x00\x67\x00\xfd")

# T32: gate — MAIN fixture (MONI in status slot) -> frame emitted per phase
check("T32 MAIN + original half -> invert frame",
      rb.half_b_inversion(MAIN, 0) == b"\xfe\x00\x67\x17\xfd")
check("T32 MAIN + label half -> clear frame",
      rb.half_b_inversion(MAIN, 1) == b"\xfe\x00\x67\x00\xfd")

# T33: gate — RPT fixture (MONI in slot 2, status slot blank) -> NO inversion
#      (function-coded: 0x17 would light slot 2 while our text is in slot 6).
check("T33 RPT + label half -> no inversion (MONI not in status slot)",
      rb.half_b_inversion(RPT, 1) == b"")
check("T33 RPT + original half -> no inversion",
      rb.half_b_inversion(RPT, 0) == b"")

# T34: gate — unknown screens never get an inversion frame
check("T34 None chunk -> no inversion", rb.half_b_inversion(None, 1) == b"")
short = bytes.fromhex(MAIN_HEX[:200])          # truncated chunk
check("T34 non-334-byte chunk -> no inversion", rb.half_b_inversion(short, 1) == b"")
# a 334-byte chunk whose status slot holds some OTHER function
other = bytearray(MAIN); other[SOFF:SOFF + W] = b"SCAN "
check("T34 different function in status slot -> no inversion",
      rb.half_b_inversion(bytes(other), 1) == b"")

# T35: gate — feature disabled (RADIO_BRIDGE_HEAD_STATUS_INVERT=off) -> off
rb.HEAD_STATUS_INVERT = False
check("T35 invert disabled -> no frame even on MAIN",
      rb.half_b_inversion(MAIN, 1) == b"")
rb.HEAD_STATUS_INVERT = True

# T36: half_b_outbound stays screen-only (the refresh loop appends the
#      counter + inversion frame). Label half -> status slot rewritten;
#      the returned bytes are exactly the original-length chunk.
out = rb.half_b_outbound(MAIN, 6.0, now=0.0)   # stale + label phase
row = out[SOFF:SOFF + W].decode("ascii")
check("T36 label-half resend rewrites the status slot", row == "COM  ")
check("T36 label-half resend is screen-only (surgery, no appended frames)",
      len(out) == len(MAIN))

rb.HEAD_STATUS_ENABLED = False
print()
if fails:
    print("%d checks failed" % len(fails))
    sys.exit(1)
print("all checks passed")
