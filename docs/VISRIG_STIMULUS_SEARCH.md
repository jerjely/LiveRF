# VisRig side of the LiveRF stimulus search

**Version probe5 (7 Dec 2026)** - what changed since probe4:
- **New stimulus kind `"blobs"`** (spatial tuning): random black / white pixels at mean grey, smoothed with a
  Gaussian so they become blobs - the same kind of image as the lab's blurred-noise images (`image_1`,
  `image_5`, ...). One block (`name: "spatial"`) plays it at several blob sizes, one size per condition. The
  images are generated, not loaded: `liverf_probe.blob_patch(stim, t, bg, fps)` returns the patch (grey
  levels, all three guns) for any time in the trial, so LiveRF and VisRig show exactly the same images.
  Details in the table below.
- The dense checker noise (`kind: "noise"`, block `"noise"`) is no longer part of the search. Keep the probe4
  code if you already have it; LiveRF just stops sending it.
- The recorded battery can contain `pref_blobs` and `other_blobs` trials (blobs at the preferred size and at the
  size furthest from it).
- Advertise `caps=["probe5"]`. A VisRig that still says `probe4` keeps working: LiveRF skips the blob block.
- **Open Ephys recording through LiveRF** (new, any stimulus): see "Open Ephys recording" below.
- **Sparse noise started from LiveRF** (new): see "Sparse noise on request" below; advertise `"remote_rfm"` in
  `caps` too, i.e. `caps=["probe5", "remote_rfm"]`.

Still valid from probe4: one block per dimension, `record` / `labels` for the recorded battery, neutral grey
background (all guns at `bg`), `"gray"` / `"blue"` / `"green"` spot colours, moving spots starting just outside the
RF, and Stop (`probe_stop` or VisRig's Stop button) ending the block with `aborted: true`.

LiveRF now runs an adaptive search for the adequate stimulus of the selected cells. LiveRF decides what to
show; VisRig only plays it. This page is everything VisRig needs to implement. The shared definitions are in
`liverf/probe_protocol.py`; copy that file into VisRig as `visrig/liverf_probe.py` (it needs only numpy), the
same way `liverf/link.py` is `visrig/liverf_link.py`.

## What changes in VisRig

1. **Advertise support.** Add `caps=["probe5", "remote_rfm"]` to the `hello` message VisRig sends every 5 s. Also keep
   sending `running` (true while any stimulus plays). LiveRF waits until both are right before it sends
   anything.
2. **Accept `probe_block`** (reliable message from LiveRF, through the existing link):
   - Call `liverf_probe.validate_block(msg)`. If it raises, or VisRig is busy with another stimulus, reply
     `probe_refused {block_id, reason}` and stop there.
   - Otherwise play it as a new stimulus type ("stimulus search") in the stimulus process, with the same
     timing guarantees as the other stimuli (frame-locked drawing, TTL on the same Arduino line).
3. **Accept `probe_stop {block_id}`**: abort the block at the next frame, go back to the grey, set the TTL
   low, and send `run_end` with `summary.aborted = true`.
4. **VisRig's own Stop button** during a block does the same: stop drawing, grey, TTL low, `run_end` with
   `summary.aborted = true`. LiveRF then stops the whole search (it no longer sends the next block).

## Playing a block

```
probe_block {
  block_id, name,                         # name: "contrast", "tf", "color", "direction", "speed", "spatial" (or "battery")
  targets: [{id, azi, ele, diam}],        # RF centre + diameter, VisRig screen degrees (same as the RF spot finder)
  trials:  [{dur_s, cells: {target id: stim}}],
  iti_s,                                  # grey before the first trial and between trials
  bg                                      # background grey level (0..1): red = green = blue = bg
}
```

Sequence:

1. Send `run_start {stimulus: "probe", block_id, run_name, fps, n_trials, geometry}` **before** the first
   frame (like the RFM run_start). `fps` = the real refresh rate of the stimulus screen.
2. Grey (red = green = blue = bg, the same neutral grey as VisRig's other stimuli) for `iti_s`.
3. For every trial: on its first frame **toggle the stimulus TTL** (trial 1 high, trial 2 low, ...); draw every
   target's stimulus for `dur_s`; then grey for `iti_s`.
4. After the last trial set the TTL low (an extra edge if it is high). A block of n trials therefore has
   `ttl_edge_count(n)` edges.
5. Send `run_end {block_id, run_name, summary: {ttl_edges, aborted, dropped_frames}}`.

All targets of a trial are drawn at the same time, each at its own RF. LiveRF guarantees the targets do not
overlap. Everything outside the target spots stays at the background.

## The stimuli

Every spot is a filled disc of diameter `stim.diam` (degrees) in the same screen-degree coordinates the RF
spot finder uses. `liverf_probe.gun_levels(stim, t, bg, fps)` returns the (red, green, blue) gun levels of a spot
`t` seconds after trial onset; it is the reference.

| kind | position | blue / green guns |
|---|---|---|
| `steady`, `tf == 0` | RF centre | the colour's gun(s) = `bg*(1+contrast)` for the whole trial, the others stay at bg |
| `steady`, `tf > 0` | RF centre | the colour's gun(s) = `bg*(1 + contrast*sin(2π·tf·t))` |
| `move` | `move_position(stim, centre, t)`: straight line through the RF centre, direction `dir` (0° = towards higher azimuth, 90° = up), from centre − travel/2 to centre + travel/2 at `speed` °/s; lasts `travel/speed` s, then nothing until the trial ends | the colour's gun(s) = `bg*(1+contrast)` |
| `noise` | a rectangle `size` x `size_y` degrees centred on the target (usually the `"FIELD"` target), split into `n` columns x `n_y` rows of checkers (row 0 = top = highest elevation, column 0 = left = lowest azimuth) | update k = frame // `hold` (frames from trial onset); checker (i, j) = `bg*(1+contrast*F[k,i,j])` on **all three guns** (black / white for contrast 1), with `F = noise_frames(seed, K, n, n_y)`; `noise_patch(stim, t, bg, fps)` gives the whole patch |
| `blobs` | a square `size` x `size_y` degrees centred on the RF; `nx` x `ny` pixels of `px_deg` degrees (`blob_grid(stim)`: nx = round(size / px_deg)), row 0 = top, column 0 = lowest azimuth | image k = frame // `hold` (frames from trial onset): `img = blob_image(seed, k, nx, ny, sigma_deg / px_deg)` (values −1..1, mean 0); pixel = `bg*(1+contrast*img)` on **all three guns**; `blob_patch(stim, t, bg, fps)` gives the whole patch. Draw the pixels as squares (or upscale with nearest-neighbour); the blur is already in the image |
| `blank` | nothing for this target in this trial | |

Notes:

- Colour: `"gray"` = all three guns together (a brighter or darker grey spot - most blocks use this),
  `"blue"` = the blue gun only, `"green"` = the green gun only; guns that are not changed stay at bg.
- The background is a **neutral grey** (all three guns at bg), like VisRig's other stimuli, so the eye stays
  in the same adaptation state as during sparse noise.
- If the monitors are gamma-corrected in VisRig, apply the same correction here, so `bg*(1+c)` is a real
  contrast of c.
- The noise must come from `noise_frames()` in the shared file (a fixed integer hash, not numpy's random
  generators), so LiveRF knows exactly which checker was black or white in each update. Default: 8 x 8 checkers
  over 2x the RF diameter, a new pattern every 4 frames (15 Hz at 60 Hz), 60 s - like MEARig's dense noise.
  Draw the checkers as sharp squares (no smoothing / interpolation).
- Blobs: `blob_image` makes random ±1 pixels with the shared integer hash, blurs them with a Gaussian of
  `sigma_deg` (wrap-around at the edges), subtracts the mean (even grey overall) and scales ±2 SD to black /
  white. `sigma_deg` 0 = plain black / white pixels. Defaults: patch 1.5x the RF (at least 6°), 0.5° pixels,
  sizes σ = 0.5, 1.5, 3, 6°, a new image every 12 frames (5 per s at 60 Hz), 2 s per trial. An image of 32 x 32
  pixels takes ~1 ms to make; make the trial's images before its first frame (or cache them per block) so no
  frame is dropped.
- Moving spot, flicker, noise and blobs are timed in frames from the trial onset using `fps`; **no dropped frames
  during a trial**. Report any in `summary.dropped_frames`.

## Saving

Save every `probe_block` message (JSON) with the recording, together with the run name and the frame number
of every trial onset, just like the other stimuli's logs. LiveRF's live results are threshold crossings per
channel; the offline analysis with sorted units needs the exact trial parameters.

## Open Ephys recording

LiveRF runs on the Open Ephys PC and can start / stop the Open Ephys recording for VisRig (through the Open
Ephys HTTP server). LiveRF's `hello` then carries `caps: ["oe_record"]`.

What VisRig does:

1. **A "Record in Open Ephys" tick box** (per run, next to the run name / Start; remembered). When it is ticked,
   and for every block LiveRF sends with `"record": true` (the recorded battery), VisRig asks first:
   `record_request {run_name}` (reliable), with the full lab run name it is about to use, e.g.
   `2026_12_07_Thy1GCaMP3_WT_SC_C_PREF1` - this becomes the Open Ephys recording folder name.
2. **Wait for `record_ready {run_name, ok, reason?, already?, padded_s}`** before the first frame. LiveRF sends it
   once Open Ephys has been recording for the pre-padding time (10 s by default, set in LiveRF), so VisRig
   simply starts the stimulus (`run_start`, frames, TTL) as soon as it arrives. Show "waiting for the Open Ephys
   recording…" meanwhile, with a Cancel button that sends `record_release {run_name}`.
   - `ok: false`: the recording could not be started (`reason` says why, e.g. Open Ephys not running or its
     HTTP server off). Ask the user: play without recording, or cancel. For the battery block, if the user
     cancels, send `probe_refused {block_id, reason}`.
   - `already: true`: the user was recording by hand; the run goes into that recording and LiveRF will not stop
     it.
   - No answer within 60 s: treat as `ok: false`.
3. **Send `run_end` as usual** at the end (also when aborted). LiveRF stops the recording 10 s (post padding)
   after it. Nothing else is needed - no stop message.
4. If LiveRF is not connected or its `hello` has no `oe_record`, the tick box is greyed out with a tooltip
   ("LiveRF not connected - start the Open Ephys recording by hand").

Messages, all through the existing link:

```
VisRig -> LiveRF   record_request {run_name}              reliable
LiveRF -> VisRig   record_ready   {run_name, ok, reason, already, padded_s}   reliable
VisRig -> LiveRF   record_release {run_name}              reliable, only when cancelled before run_start
```

## Sparse noise on request

LiveRF's **Find receptive fields** / **Map more** buttons ask VisRig to play its normal RFM (sparse noise) run:

```
LiveRF -> VisRig   play_stimulus {stimulus: "rfm", requested_by: "LiveRF"}   reliable
LiveRF -> VisRig   stop_stimulus {stimulus: "rfm"}                          reliable
```

- `play_stimulus`: if VisRig is idle, start the RFM run exactly as if the user pressed Start on it - same frames
  file, repeats and settings as set in VisRig, same `run_start` / TTL / eye / `run_end` messages, next run name
  (`..._RFM<n>`). If the "Record in Open Ephys" box is ticked, do the record_request handshake first, as for any
  run. If VisRig is busy, ignore it (LiveRF waits for `running: false` before asking, and asks again).
- `stop_stimulus`: stop the RFM run like VisRig's Stop button (`run_end` with `summary.aborted = true`).
- Show it in VisRig's log/status ("RFM started by LiveRF").
- LiveRF decides on its own whether another run is needed (it repeats while the number of RF channels still grows,
  up to 4 runs), so each request is just one run.

## Run names

Use the lab scheme with a stimulus code for the search, e.g. `2026_12_07_Thy1GCaMP3_WT_SC_C_SRCH1`
(one run per block; `name` from the block can go into the log).

## Testing without LiveRF's GUI

`python live_rf.py --sim` (LiveRF) contains a fake VisRig that plays search blocks (`liverf/sim.py`,
`FakeVisRig.play_probe`). It shows the expected message order and TTL pattern.
