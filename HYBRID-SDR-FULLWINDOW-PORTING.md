# Full-window porting: SPLT-with-SubOFF and the TX-window (crosshair) behaviour

Status: analysis only, no code changed. Rewritten 2026-12-12 after the normal-view
TX/SPLT/cross-band series became stable (commits `d2aa1f0`, `e2edd45`, `42d68a4`,
`97e8318`, `adf128e`, `b33db86`).

## 0. How to read this

- **Normal view**: the two-pane layout with RX1/RX2, the four VFO rows and the four TX
  ticks. SPLT lives here.
- **Full window**: the 2x4 grid of eight receivers, DDC1..DDC8 (RX1..RX8). Rows 0/1
  are the console's RX1/RX2; rows 2..7 are RX3..RX8.
- **Cell sub VFO**: the sub receiver frequency of a cell, SubVFO3..SubVFO8 for RX3..
  RX8 (the analogue of SubVFOA/SubVFOB for RX1/RX2).
- **SPLT-with-SubOFF**: transmitting on a sub VFO while that sub *receiver* is off.
  In the normal view this is what the SPLT mode does (TX tag on SubVFOA/SubVFOB with
  SubRX1/SubRX2 off). The yellow window at the sub frequency, with the receiver's
  current-mode filter, is the "crosshair" for it.
- **Crosshair (TX window)**: the yellow-edged passband window that marks the
  transmit frequency when the TX tag is not on a main VFO (normal view: the split TX
  window; full window: equivalent to be added for cells).

The main point of this revision: **the full window does not have the SPLT-with-SubOFF
transmit model at all for RX3..RX8**, and therefore it cannot have the TX window /
crosshair behaviour that goes with it. My earlier list treated SPLT as "not
applicable to cells", which was wrong; this document describes exactly what has to
be introduced.

## 1. What exists in the full window today

For completeness, RX3..RX8 already have (verified in console.cs/display.cs):

- independent slice receiver per cell (frequency, mode, filter, AGC/AF, noise, CTUN),
  sub receiver with its own frequency/mode/filter/enabled state;
- window rendering for the slice and for the sub when the sub runs, with RX/TX tag
  language, dB scales/gutters, zoom/pan, auto zoom, cell strips (band/mode/AGC/AF/
  NR/ANF/NB/BIN/CTUN/SUB/ZOOM), per-cell persistence, TCI badges;
- interaction when the sub runs: cell body drag tunes the slice, sub window body drag
  tunes the sub, filter-edge drags for main and sub, wheel over the cell tunes the
  main or the sub, all through the headless clamps (sub whole-passband inside the
  drawn cell span, filter/mode aware; main VFO DDC edge clamp);
- TX selection for a cell main or sub: Shift+middle-click on the window (spare rows
  call `H1ToggleVoiceTxSlice`, rows 0/1 call `H1SetTxWindow`), gold TX edge/tag on the
  selected window, PTT steered through CI-V by `H1VoiceTxMoxChanged`, TX mode taken
  from the selected slice/sub (`dspTx.CurrentDSPMode = m`).

What it does **not** have is any way to transmit on a cell's sub VFO while that sub
receiver is off. The TX tag can only select a sub window that is drawn, i.e. only a
running sub. Consequently there is no TX window (crosshair), no TX-window drag/wheel,
no TX-window clamp and no TX-window persistence for the SPLT-with-SubOFF case.

## 2. Port A - the SPLT-with-SubOFF transmit model for RX3..RX8

This is the core missing feature; everything else in this document is smaller.

### A1. A per-cell "TX on sub VFO, sub receiver off" state

Normal view: a sub TX tick (SubVFOA/SubVFOB) can be armed while SubRX1/2 are off;
`VFOASubInUse`/`VFOBSubInUse` become true for SPLT, `TXFreq` returns the sub
frequency, the TX window is drawn from it.

Full window: there is no such state. `_h1VoiceTxSub` is only meaningful when the sub
runs (`H1VoiceTxMoxChanged` falls back to the slice main when `!h1sub.Enabled`), and
the sub frequency lives only in `HeadlessSubRX.State.FreqHz`.

Needed:
- a per-cell transmit-sub-VFO frequency that survives with the sub receiver off
  (new field on the slice state, e.g. `SubTxFreqHz`, or an explicit "TX on sub" flag
  in `HeadlessSliceManager`); it must be the last used value (normal-view behaviour:
  arming SPLT restores the last used sub frequency, `saved_vfoa_sub_freq` analogue);
- `_h1VoiceTxSub` allowed to be set while the sub receiver is off, and a way to clear
  it (back to the cell main);
- CI-V keying (`H1VoiceTxMoxChanged`) must key the **sub frequency** in that state,
  not the main slice (today it falls back to main when the sub is off); the mode used
  for keying is the cell's mode (normal-view rule: a split-only transmit uses the
  owning receiver's mode while the sub is not running);
- TX tag visibility and fallback rules: sub on + tag on sub -> sub window tag; sub
  switched off while it holds the tag -> the tag stays on the sub VFO (it is a valid
  transmit frequency) but the marker becomes the crosshair window (normal-view
  behaviour), and the TX source name becomes `SubVFO3..8` instead of `SubRX3..8`;
- switch off the whole cell / switch view -> defined fallback (keep or drop, see D2).

Feasibility: **medium-high**, size M-L, low DSP risk (all state/GUI/CI-V), but it is
the item with the most design decisions and the most test surface.

### A2. A way for the operator to select it (gesture/UI)

Normal view: click the SubVFOA/SubVFOB tick (or press SPLT); direct move of the TX
tag from VFO A to SubVFOA and from VFO B to SubVFOB, no sub receiver needed.

Full window: spares only have Shift+middle-click on a *drawn* window; a sub window
that is off cannot be clicked, so the state of A1 cannot be entered at all.

Needed (operator-approved design): an explicit affordance per cell, e.g.
- the SUB pill in the cell strip gains a second function (e.g. Shift-click =
  "TX on this cell's sub VFO, sub off", normal click = sub on/off/ctrl as now), or
- a small "SPL"/"TX SUB" pill in the cell strip, or
- the TX tag cycles main -> sub VFO -> main on click,
with a visible indication (tag naming, tooltip) that the transmitter sits on the sub
VFO while the sub is silent.
Feasibility: **high**, size S-M, low risk; needs D1 decision (wording/gesture).

### A3. The TX window (crosshair) for the SPLT-with-SubOFF case

Normal view: when the TX tag is on a sub VFO with the sub receiver off, the display
draws the split TX window at the sub frequency, with the receiver's current-mode
filter, gold edges and a "TX" tag, on the panadapter only; its drawn bounds are
published for hit testing; exactly one marker per transmit frequency (the legacy
yellow TX-filter pair only remains for the no-tick state).

Full window: no equivalent. Cells draw only the slice window and (if running) the sub
window. With the sub off there is no window at all for the TX sub frequency, so there
is no crosshair.

Needed, per cell: one TX window drawn at the sub VFO frequency, using the cell's
current-mode filter (CW/SSB/AM/DIGI widths and sidebands), gold edges + "TX" tag,
spectrum pane only, positioned through the cell's zoom/pan, clipped to the cell,
with drawn bounds published (`H1RowTxSubWinLeft/Right` or similar); no duplicate
marker anywhere.
Feasibility: **high**, size M, low risk (normal-view drawing code is the template).

### A4. TX-window interaction (drag, wheel, click priority, capture)

Normal view: the split TX window is draggable (body drag tunes the split transmit
frequency), wheel over it tunes it, the click is claimed before the CTUN/click-tune
path, and the drag captures the mouse so releasing outside the pane cannot leave a
stale drag or move the main VFO.

Full window: no such window; the sub window drag exists only while the sub runs. The
cell mouse handler has no drag kind for a TX-only window, no click-priority claim
before cell click-tune/tag gestures, and no mouse capture (same stale-drag issue the
normal view fixed).

Needed: a new drag kind in `H1SpareCellMouseDown/Move/Up` for the TX window, claimed
before every other cell gesture; drag and wheel update the A1 frequency through the
A5 clamp; mouse capture + release + stale-flag clearing.
Feasibility: **high**, size S-M, low risk (mirror of the normal-view work).

### A5. TX-frequency clamps for the split TX window

Normal view: the split TX frequency is held by the sub clamps - whole passband inside
the receiver's usable line, mode/filter aware (USB above the carrier, LSB below,
AM/FM symmetric), oscillator space, 1 Hz park, display-span bring-along; verified
with USB 7.170286 vs LSB 7.173286 at the same line.

Full window with the sub running: the headless sub clamp already does this
(`HeadlessSubRX.SetFreqInternal`), so a TX tag on a running sub is clamped. With the
sub off there is no clamp path in use at all.

Needed: while the SPLT-with-SubOFF frequency is tuned (drag/wheel/row entry), clamp
it with the same rule against the cell's drawn span and the cell's current-mode
filter (normal-view equivalent); re-clamp when the cell is zoomed/panned, when the
view is entered, and after a mode/filter change. Note `ClampToCell`/`ReclampToCell`
currently skip a disabled sub (`if (!s.Enabled ...) return`), so the TX-only path
needs its own clamp call.
Feasibility: **high**, size S-M, low risk.

### A6. TX DSP mode/filter following the split source

Normal view: `H1ApplyTxSourceMode`/`H1TxSourceFilterWidth` keep the TX DSP mode and
TX filters on the transmitting receiver (with parent fallback when its sub is off),
so the local TX chain matches the shown window; TXMODE is sent to the rig.

Full window: `H1VoiceTxMoxChanged` sets the TX DSP mode from the slice/sub but never
calls `SetTXFilters` (a 500 Hz CW cell still transmits with the previous filter
width); in the SPLT-with-SubOFF state the mode must come from the cell main (sub not
running).

Needed: the same mode+filter application for the spare path, including the
SPLT-with-SubOFF fallback; called on tag move, cell/sub mode or filter change while
it holds TX, and after the sub-off fallback.
Feasibility: **high-medium**, size M, medium risk (TX DSP state, needs CI-V/TXMODE
verification and operator on-air confirmation).

### A7. Naming and cross-band for the split source

Normal view: caption says `TRANSMIT SubVFOA/SubVFOB` when the sub receiver is off and
`TRANSMIT SubRX1/SubRX2` while it runs; the cross-band cue compares the TX band with
the bands of the windows wearing an RX tag.

Full window: `H1TxSourceName` has only `RXn`/`SubRXn`; the TX cluster caption is
hidden; there is no cross-band computation for cells (see Part C).

Needed: the same naming rule for cells (`SubVFO3..8` when the sub is off) shown in
the status strip, and the cross-band comparison must resolve the A1 TX frequency.
Feasibility: **high**, size S, depends on A1.

### A8. Persistence and fallback

Normal view: the last used split frequency is kept (saved_vfoa_sub_freq etc.), the
band memory holds it, restart restores it.

Full window: cell slices/subs persist through `H1SaveSliceSettings`/`H1Tags` records,
but there is no split TX frequency field (A1) to persist.

Needed: save/restore the SPLT-with-SubOFF frequency and the TX-on-sub-VFO selection
alongside the existing cell record; define the clean-up when the cell is switched off
or the sub is switched on again (normal view: release returns the tag to the main VFO
of the side).
Feasibility: **high**, size S.

## 3. Port B - the TX-window (crosshair) fixes, item by item

These are the normal-view fixes from the last series; each row says what it must
become in the full window once Port A exists. Items marked "parity" need nothing.

| Normal-view fix | Full-window state today | Port work |
|---|---|---|
| B1. Exactly one yellow marker per transmit frequency; the legacy yellow TX-filter pair no longer duplicates it (kept only for the no-tick fallback) | one gold TX edge/tag on the selected window; no legacy pair in cells; with SPLT-with-SubOFF there is no marker at all | A3; also choose one marker when the sub window and the TX window would coincide (sub running) |
| B2. TX window uses the receiver's **current-mode filter** (CW/SSB/AM/DIGI), not the SSB TX-filter width; CW gets its window (drawn outside the CW gate) | cell windows use the slice/sub filter (correct while the sub runs); no TX-only window | A3 (cell mode filter, all modes) |
| B3. TX window is **panadapter-only** (spectrum pane, not over the waterfall) | cell windows span spectrum+waterfall like receiver windows; no TX-only window | A3 (decide: TX-only window spectrum-only, matching normal view) |
| B4. TX window bounds published; it is a **drag/wheel target**; click claimed before CTUN/click-tune; body drag tunes the TX frequency; wheel tunes it | no TX-only window; sub window drag/wheel only while sub runs | A4 |
| B5. Drag captures the mouse; release outside the pane leaves no stale state and cannot move the main VFO | no capture for cell drags; stale `_h1SpareDragCell` possible | A4 + D-robustness (Part D) |
| B6. TX frequency clamped by the sub clamps (whole passband, mode/filter aware, 1 Hz park, display-span bring-along) | clamp exists only through a running sub (`SetFreqInternal`); no clamp for a TX-only sub VFO | A5 |
| B7. TX window follows zoom/pan and is clipped to the pane; window edge stops on the usable line in every mode | works for the RX windows; no TX-only window | A3/A5 |
| B8. TX tag/source naming (`SubVFOA` vs `SubRX1`) and tag visibility across state changes | spare naming has no split-VFO form; a tag on a sub that is switched off disappears (tag says sub, window gone, PTT falls back to main) | A7 + D-fallback |
| B9. TX passband drawn while keyed (MOX/TUN), with the TX filter | rows 0/1 windows are hidden while keyed; spare cells keep their RX windows and draw no TX passband | D-keyed-passband |

## 4. Part C - cross-band indicator in the full window

Normal view: TX band vs the bands of the windows wearing an **RX tag** (audio path);
red band caption with `≠`, red `RX≠` window tag, transmit caption `TX 40M ⇄ 10M ·
X-BAND`, red status strip `TX 40M · RX 40M/10M · X-BAND`.

Full window:
- C1 **TX band resolution is broken for full-window TX sources**: the TX source can
  be a console tick (RX1/RX2), a spare voice-TX slice (`_h1VoiceTxRx`, keyed via CI-V)
  or a digital TX slice (`TxArbiter.ActiveDigitalRx`, any DDC). With a spare selected
  the ticks are cleared, so `TXFreq` returns 0 and the status strip/cross-band use a
  nonsense band, in both views. A second inconsistency was found while testing: with
  RX1 switched OFF the saved VFO A transmit tick stays armed but `TXFreq` deliberately
  keys RX2 - the tag/caption still claimed RX1 (e.g. "TRANSMIT RX1 · 10M" while the PTT
  path would key VFO B). C1 now also makes the transmit tag and the caption follow the
  effective keying path.
- C2 **No cell awareness**: the guide iterates only the four normal windows, so an
  audible RX3..RX8 cell on another band never triggers the cue; and normal-view
  windows can light it while the full window is up.
- C3 **No cell visuals**: cell RX tags never turn red, the TX cluster caption is
  hidden, and the status strip lists normal-view bands only.
- C4 **No split-source naming** (A7: `SubVFO3..8`).

Needed: one TX resolver covering the three source models; a receive-band set built
from the same masks the tags use (`_h1SpareListenMask` main/sub + rows 0/1 masks);
a red `RX≠` tag mask for cells; a status strip that lists the receive bands and names
the TX source; the rule stays "RX tags only" (a tuned but silent receiver must not
trigger it - that false positive was just fixed in the normal view).
Feasibility: **high**, size M; no DSP risk.

## 5. Part D - correctness/robustness gaps around the TX tag in the full window

- D1 **Tag fallback when the holding sub is switched off** (today the tag disappears,
  PTT falls back to the cell main, RF and marker disagree). With A1 defined this
  becomes: the tag must stay valid on the sub VFO and switch to the crosshair marker,
  or fall back to main if the operator chose that model.
- D2 **TX filters not applied** for spare voice TX (A6).
- D3 **No mouse capture / stale drag flags** for cell drags (see B5): set capture for
  cell drags, release on mouse-up, clear `_h1SpareDragCell`/`_h1SpareDragKind` on a new
  press, add them to `H1ClearDisplayDrags`.
- D4 **No keyed TX passband** in the full window (B9).
- D5 **TX-tag affordance** is only the undocumented Shift+middle-click on a drawn
  window; a tag on a silent sub VFO (A1) makes an explicit affordance more important.
- D6 **Status naming**: spare TX source name + band in the status strip (A7/C1).

## 6. Already at parity (no porting needed)

Slice/sub receivers and their windows, mode-aware filter widths, sub clamp to the
drawn cell span (while the sub runs), main CTUN/DDC edge clamp, sub drag + filter-edge
drag + wheel while the sub runs, per-cell persistence (except the new split field),
exclusive audio tags, cell strips, dB scales/gutters, auto zoom, cell TX tag colour
and single-marker rule, rows 0/1 using the normal TX ticks.

## 7. Feasibility, phases

| Item | Feasibility | Size | Risk | Depends |
|---|---|---|---|---|
| A1 split TX frequency state + CI-V keying + fallback | medium-high | M-L | low | - |
| A2 selection gesture/UI | high | S-M | low | D-decisions |
| A3 TX window (crosshair) rendering | high | M | low | A1 |
| A4 TX window drag/wheel/click priority/capture | high | S-M | low | A1, A3 |
| A5 TX window clamps (mode/filter, span, bring-along) | high | S-M | low | A1 |
| A6 TX DSP mode/filter following | high-medium | M | medium | A1 |
| A7 naming + status | high | S | low | A1, C1 |
| A8 persistence/fallback | high | S | low | A1 |
| C1 TX-source resolver for bands | high | M | low | - |
| C2/C3/C4 cross-band detection/visuals for cells | high | M | low | C1 |
| D3 drag capture/stale flags | high | S | low | - |
| D4 keyed TX passband in cells | medium | M-L | medium | design |
| D2/D5/D6 small polish | high | S | low | A1, C1 |

No DSP/WDSP or native work is involved; all items are console state, display
painting and CI-V steering, using the normal-view implementations as templates.
Suggested order:

1. C1 + D3 (small, fixes the broken TX band/status for spare TX sources and the
   drag-flag hygiene).
2. A1 + A2 (the split TX state and the gesture) - the enabler for everything else.
3. A3 + A4 + A5 (crosshair drawing, interaction, clamps) - this is the "TX window in
   full window" deliverable.
4. A6 + A7 + C2/C3 + D1/D6 (TX filters, naming, cross-band visuals for cells).
5. A8 + D4 + regression checklist.

## 8. Decisions recorded (approved by the operator 2026-12-12)

- **DEC1 = recommended**: Shift+click on the existing SUB pill enters/leaves the
  SPLT-with-SubOFF state for that cell (no new pill). Wording/tooltip approved with it.
- **DEC2 = recommended**: a running sub takes the tag onto its window; a sub switched
  off keeps the tag on the sub VFO (crosshair); a cell switched off releases the tag to
  the cell main.
- **DEC3 = recommended**: the crosshair is drawn on the spectrum pane only.
- **DEC4 = recommended**: the keyed TX passband is drawn in the TX cell only.
- **DEC5 = recommended, with a condition**: red `RX≠` tags + status strip carrying all
  receive bands and the TX source name; **plus** a red marker in the TX cell's caption
  row only after checking that red is not already used there (assess before
  implementing that marker in phase 4).
- **DEC6 = recommended**: the split/spare TX follows the cell/sub mode and filter the
  way `H1ApplyTxSourceMode` does in the normal view.

## 9. Verification approach

- UI automation (existing probe harness): set cell frequencies through the headless
  manager / per-DDC TCI ports, arm/clear the TX source, drag the crosshair, wheel it,
  zoom/pan the cell, check the drawn bounds and the clamps from screenshots and the
  published state.
- CI-V: `SplitTrace`/`TXMODE` lines and the CI-V log to prove the keyed frequency and
  mode for the SPLT-with-SubOFF case; on-air confirmation with the operator.
- Normal view regression: re-run the existing cross-band, TX-window, clamp and naming
  checks after every phase (they are documented in the branch doc).

## 10. Phase status

- **Phase 1 - done and tested (deployed binary `Thetis.exe` `a6cfb7c93f92ed56`):**
  C1 (TX-source resolver for the band cues + the RX1-off tag identity) and D3 (cell
  drag capture/stale flags).
  Tests passed on the deployed build:
  - RX1 switched OFF, saved VFO A tick armed: caption `TRANSMIT RX2 · 40M`, and after
    tuning VFO B to 10M `TRANSMIT RX2 · 10M` (the band follows the VFO the PTT really
    keys; before the fix the caption claimed `RX1` with VFO B's band).
  - Spare voice TX: RX5 cell at 10M, RX2 audio tag on 40M -> transmit caption
    `TRANSMIT RX5 · 10M ⇄ 40M · X-BAND`, VFO B caption `40M Ext/Adv SSB ≠`, status
    strip red `TX RX5 10M · RX 40M · X-BAND` (before: no TX band named for a spare
    source).
  - Tick source (RX1 on), VFO B 10M, RX2 audio tag: caption
    `TRANSMIT RX1 · 40M ⇄ 10M · X-BAND`, status strip red
    `TX 40M · RX 40M/10M · X-BAND`.
  - Silent-receiver guard: the same state with the RX2 audio tag muted shows no cross
    marker.
  - No transmit source (tick cleared): caption `TRANSMIT RX1` with no band and no
    cross marker.
  - Cell drags: an inside drag logs `h1cell: release cell r4 ... moved=True` and moves
    the cell frequency; a drag released far outside the console still delivers its
    mouse-up (capture works); a click without movement logs `moved=False`.
  - Restored console after the run; no crash dumps.
  - Note: the radio was disconnected for part of the run (no FW line in the title, dead
    meters), so these are display/state/trace checks; on-air confirmation stays with
    the operator.
  - Observation, not caused by this change: the H1 display middle-click/full-window
    wiring is lost when the RX1 on/off toggle rebuilds the display controls, so the
    full-window toggle has to be re-armed by restarting the console after switching
    RX1 on/off. Worth a separate fix.
- **Phase 2 (A1+A2) - done, tested, committed `d7e71cf` (deployed `16a621e5f6c3b092`):**
  - a spare cell's sub VFO can be the transmit VFO while its sub receiver is off. The
    state is entered/left with the approved Shift+click on that cell's SUB pill (the
    approved tooltip was added); the stored sub frequency is re-clamped into the cell
    span on entry; CI-V keys the sub frequency with the owning receiver's mode; the
    caption/status name it `SubVFO3..8`; DEC2 transitions are wired (sub on -> the tag
    moves onto the running sub window `SubRX3`, sub off -> back to `SubVFO3`, a
    main/sub-window pick or an RX1/RX2 tick clears the state); leaving it restores the
    transmit ticks armed before.
  - the display marks the TX-only sub window with a gold edge and "TX" tag (interim
    marker; the dedicated spectrum-only crosshair, drag/wheel and the clamps are
    A3-A5).
  - tested on the deployed build: Shift+click on RX3's SUB pill at 10M while RX2 was
    audible on 40M gave the caption `TRANSMIT SubVFO3 · 10M ⇄ 40M · X-BAND` and the red
    status strip `TX SubVFO3 10M · RX 40M · X-BAND`; the marker is visible in the RX3
    cell; DEC2 on/off named `SubRX3`/`SubVFO3`; a second Shift+click restored the saved
    transmit tick; no crash dumps.
  - verified further before committing: with a remembered sub frequency from another
    band the state starts 5 kHz beside the main VFO (28.405 inside a 10M cell) instead of
    clamping to the cell edge; the marker carries the gold edge and TX tag; the status
    strip reads red `TX SubVFO3 10M · RX 40M · X-BAND`; retuning the cell to 40M
    re-clamps the marker and the caption band (and back to 10M); DEC2 names
    `SubRX3`/`SubVFO3`; a second Shift+click restores the saved transmit tick; no crash
    dumps.
- **Phase 3 (A3+A4+A5) - done, tested (deployed `aaea1a3da3af2c17`):**
  the TX-only sub VFO window is the full-window SPLIT crosshair: it wears the cell's
  own current-mode filter, is drawn on the spectrum pane only (DEC3), carries the gold
  edge and TX tag, and the hit test gives it the gesture when the pointer is inside it
  (it is drawn over the main window). The body drag and the wheel tune the sub VFO
  (clamped), a click without movement tunes to the pointer, and the clamp uses the
  cell's filter rather than the dormant sub's stored one; the 150 ms cell publish
  re-applies it on retune/zoom/pan/mode change.
  Tested on the deployed build: window published at 490..506 in the 10M cell and gold
  edges found in the spectrum rows only (161 spec vs 10 waterfall pixels); body drag
  = kind 4, window moved 490..506 -> 541..557 and the sub frequency 28.405000 ->
  28.414459; wheel moved it again; dragged to the right edge it clamped at 923..939
  inside the cell and stayed spectrum-only; the caption stayed `TRANSMIT SubVFO3 · 10M`
  and releasing restored the saved tick; no crash dumps.
- **Phase 4 (A6) - done, tested (deployed `6667197b689dbbbc`):**
  the spare voice-TX source now drives the transmitted **mode and passband**. The owner
  is the running sub when it holds the tag, otherwise the cell's slice (SPLT-with-SubOFF
  included); the signed receive filter is converted to the positive-offset passband
  `SetTXFilters` expects. The console applies it when the tag is picked/moved, when the
  sub goes on/off under it (DEC2), from the 150 ms full-window cell publish, from the
  one-second normal-view clock tick, and forced when the PTT keys. Unkey restores the
  station TX filters; dropping the spare restores the normal tick source.
  Verified through the CIV split trace (no on-air keying): cell at 10M, TX on its sub
  VFO -> `TXMODE LSB spare main filters 100/3000`; cell switched to CWU -> followed;
  cell filter 300/800 -> `TXMODE CWU spare main filters 300/800`; LSB filter -800/-300
  converted to the same 300/800; running sub with CWU/300-800 -> `TXMODE CWU spare sub
  filters 300/800`; release -> `TXMODE DIGU (sub-VFO TX released)`. No crash dumps.
  The forced apply on the keyed path is code-reviewed only - it cannot be exercised
  without keying the rig (operator's on-air step).
- **Phase 5 (C2/C3/F4) - verified, committed `cfc04b4`:**
  - C2: the audible full-window cells (their RX tags) now feed the cross-band guide;
    their bands are compared with the transmitter's band like the normal-view windows.
  - C3: a cell RX tag whose band differs from the TX band is drawn with the red brush as
    `RX≠` (same language as the normal view).
  - F4: the display tooltip describes the gestures (`Shift+middle-click` selects a
    window as the transmit VFO, `Shift+click` on a SUB pill transmits on that receiver's
    sub VFO with the sub receiver off). The hint is attached only to the large display
    surfaces and only where the control has no help text of its own, so the console's
    own tooltips are preserved (deployed `5a9d74f91ff11500`; the startup trace reports
    the hint on 3 display surfaces).
  - verified on the deployed build: TX on RX2 at 40M, middle-click on the RX3 cell
    window at 10M logged `window click: RX3 audio on mask=0x10` and the tag row showed
    55 red pixels; retuning the cell to the TX band gave 0 red pixels (green RX tag);
    the cell sub window behaved the same (`RX3 SUB audio on mask=0x30`, 101 red pixels);
    clearing the tags removed the cue and the normal view restored. The tooltip itself
    could not be observed because this session's console shows no tooltips for any
    control; F4 is code-complete and inherits the normal tooltip behaviour.
- **Phase 6 (D4) - implemented, deployed `2e8729ddf589a12d`, awaiting on-air test:**
  while the radio is keyed the TX cell paints the transmit passband (console TX filter
  at the carrier of the selected main/sub window, TX brush + gold edges); DEC4: TX cell
  only. Idle full-window rendering is unchanged (smoke test: view toggles, no crash);
  the keyed visual cannot be exercised without transmitting, so the operator confirms
  it on air before it is committed.
- **Phase 7 (DEC5) - implemented, deployed `5b3dbf336c58ec71`:**
  the TX cell's caption row now draws the normal view's red `≠` glyph after the tuning
  readout while the cross-band cue is active. The caption digits turn red only while
  the cell is keyed, so the marker is a separate glyph rather than a caption tint - no
  confusion with the keyed-red state, and that row has no other red use.
  Verified on the deployed build: TX tag on RX3 at 10M with an audible RX5 cell at 40M
  gave the red `≠` (16 red pixels in the caption row); the same with the tag on RX3's
  sub VFO and with the cross coming from a normal-view RX tag; with the console tick
  transmitting at 40M and an audible 10M cell the marker appeared on the effective TX
  cell (RX2, 16 pixels) and not on the RX1 cell (0); retuning to the same band removed it
  (0 red pixels); view and state restored; no crash dumps. The RX1/RX2 cell TX flags now
  follow the effective transmit mask so the marker sits on the VFO the PTT really keys.
- **Phase 8 (A8) - done, tested (deployed `72464e6151f1cdd7`):**
  the SPLT-with-SubOFF transmit selection is persisted. The TX tag record now carries
  the sub-VFO state alongside `voiceRx`/`voiceSub` (the sub frequency itself is already
  in the cell record), and the load reconciles the saved tag with the restored sub
  state: a running sub keeps the tag on its window, a dormant sub VFO tag stays on the
  sub VFO (crosshair), and an unusable record (no slice) falls back to the saved
  RX1/RX2 ticks. A spare TX row whose slice vanishes at runtime is released the same
  way, and the restored tag refreshes the transmit block and re-applies its mode and
  filters.
  Verified by clean close/restart cycles: with RX3's sub VFO as TX the caption returned
  as `TRANSMIT SubVFO3 · 10M`, the log read `h1tags: restored ... voiceRx=2 voiceSub=1
  subOff=1`, the cell restored at 28.4 LSB and the crosshair at 28.405000; after
  switching to the RX1/RX2 tick, the next restart restored `TRANSMIT RX2 · 40M` with
  `voiceRx=-1 subOff=0` (no stale split). Regression pass on the same build: normal-view
  cross cue `TRANSMIT RX3 · 10M ⇄ 40M · X-BAND`, cell red `RX≠` tag (161 red pixels),
  DEC5 caption marker (16), release back to the tick source and the A6 spare-drop trace;
  console restored; no crash dumps.
- **Remaining (operator-only):** on-air confirmation of the A6 keyed TX filter path and
  the D4 keyed passband; F4 tooltip visual check (the tooltip is code-complete and the
  console's tooltip mechanism is unchanged).
