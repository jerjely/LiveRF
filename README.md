# LiveRF

Live receptive fields from Open Ephys and VisRig. Press **Find receptive fields** and VisRig plays sparse noise (RFM) while LiveRF maps the receptive field of every Neuropixels channel. You see the SC on the probe within minutes, check each channel's ON and OFF maps, and with **Centre stimuli here** move VisRig's RF spot finder (and, if you want, the SC battery locations) onto the recorded cells.

![Main window after Find receptive fields on the simulator: the probe coloured by RF type, ON and OFF maps of one channel, its RF on the screen, RF centre against depth](docs/screenshots/main.png)

It also runs an **adaptive stimulus search** (see *Stimulus search* below): VisRig plays small stimuli in the receptive fields, at several places of the RF band at once, and LiveRF works out, one dimension at a time, which contrast, temporal frequency, colour, direction, speed and blob size the cells there prefer. A short **recorded battery** of the preferred stimuli and their opposites then goes into the Open Ephys recording for the analysis after Kilosort, and LiveRF starts and stops that recording itself.

![Stimulus search: the RF band tiled into targets, tuning curves for one target after all six steps](docs/screenshots/search.png)

![All units: every channel of every target scored on its own, exportable as CSV](docs/screenshots/units.png)

![All receptive fields of the recording on the screen, with the search targets](docs/screenshots/targets.png)


## Run files from VisRig (1.2)

After a run that VisRig asked LiveRF to record, VisRig sends that run's own files - the eye video, the pupil log, the frame / event / TTL logs and the run settings - and LiveRF puts them in a `VisRig` folder inside the run's Open Ephys recording:

```
D:\NPX\<session>\<run name>\
    Record Node 101\        Open Ephys data
    VisRig\                 <run>.avi, <run>_pupil.csv, <run>_frames.csv, <run>_events.jsonl, <run>_run.json, ...
```

- From 1.2.1 the recording folder is called just `<run name>`. Up to 1.2.0 it was `NONE<run name>NONE`, because LiveRF sent the word NONE to Open Ephys for "nothing before / after the name" and Open Ephys used it literally; such folders are still found.
- Only runs recorded through LiveRF are taken (LiveRF knows their folder); a recording started by hand, search rounds and unrecorded runs are not.
- LiveRF finds the folder from the directory Open Ephys reports over HTTP, or from the Record Node directory in Open Ephys's own saved config, and remembers the directories, so files sent later (also after LiveRF was restarted) still find their recording.
- Every file is written as `.part`, checked (size and SHA-256) and only then renamed. An existing file is never replaced; a second send of the same file changes nothing.
- Connections are accepted only from the VisRig PC of the link.
- Setup → Connections: on / off and the folder name. TCP port 47612 must be open in Windows Firewall on this PC:
  `New-NetFirewallRule -DisplayName "LiveRF run files from VisRig" -Direction Inbound -Protocol TCP -LocalPort 47612 -RemoteAddress <VisRig PC> -Action Allow`
- Needs VisRig 3.1 or later.

## Stopping cleanly (1.2.2)

- **LiveRF waits for Open Ephys to stop.** After asking Open Ephys to stop a recording, LiveRF waits until Open Ephys reports that it has left RECORD, and 1.5 s more for the files to close, before the next recording may start. Before, a run that followed closely could find Open Ephys still in RECORD, take that for a recording started by hand, and go into the previous run's folder with nobody to stop it.
- If Open Ephys is still recording 20 s after the stop, the log says so (`STILL RECORDING`) and the next recording is refused rather than written into the old one. Stop it in Open Ephys and run again.
- A recording you start by hand is still never renamed or stopped.
- **Stop in Find receptive fields also stops a run that is on its way.** If Stop is pressed after LiveRF asked VisRig for the next sparse-noise run but before VisRig had it, VisRig used to play that run anyway. LiveRF now stops it when VisRig announces it (recording request or run start) and starts no recording for it. Other stimuli, and RFM runs you start in VisRig yourself, are not affected.

## How it works

```
 Open Ephys PC                                             VisRig PC
 ┌──────────────────────────────┐                         ┌─────────────────────┐
 │ OneBox → … → Spike Detector  │   UDP 47610 / 47611     │ VisRig              │
 │        → ZMQ Interface (5556)│ ◄─────────────────────► │  run_start / run_end│
 │              │ spikes + TTLs │   direct Ethernet cable │  RF spot ← set_spot │
 │              ▼               │                         └─────────────────────┘
 │ LiveRF                       │
 └──────────────────────────────┘
```

1. The Open Ephys **ZMQ Interface** plugin streams spikes (from the Spike Detector) and TTL events. LiveRF subscribes only to those, so the continuous data never crosses the socket.
2. **VisRig** tells LiveRF that an RFM run is starting, before the first TTL edge. It sends the frames file's size and a checksum of its first frame, the repeats, and the screen geometry.
3. Each TTL edge marks the onset of a sparse-noise frame. VisRig's RFM TTL toggles every frame; with an odd number of frames it stays high from one repeat into the next, and LiveRF accounts for that. For every frame and channel, LiveRF counts spikes in a few latency windows (0–50, 50–100, 100–150, 150–250 ms).
4. **Maps:** for each channel it builds a spike-weighted average of the ON (white) and OFF (black) parts of the frames, as a z-score against the mean stimulus.
5. **RF score:** the same spike counts are paired with frames shifted by ⅕, ⅖, ⅗ and ⅘ of the stack. These null maps keep each channel's rate and burstiness but lose any receptive field. Score = the channel's best map peak ÷ its mean null peak. Noise channels sit near 1.0; at **1.5 and up** it counts as an RF. That threshold can be changed in Setup.
6. Each RF gets a fitted centre, size and orientation, plus a polarity: ON, OFF or ON-OFF.
7. **Eye position:** while VisRig's eye camera runs, VisRig sends the median pupil position for every sparse-noise frame. LiveRF converts the pupil shift to eye rotation (rotation = asin(shift / pupil rotation radius), ~1.25 mm for the mouse eye by default). It then shifts each frame by that rotation before averaging, so the maps are in **eye coordinates** relative to where the eye rested at the start (the median of the first 30 frames with a pupil). Frames with a blink or the eye more than 20° away are left out.

With simulated saccades (fixations broken every 1.5–5 s, ±7° horizontally), the eye correction found RFs on 73–79 of 80 units instead of 43–48 without it. The median centre error was 1.5–2.2° corrected and 3.3–3.6° uncorrected. **Setup → Eye-position correction** switches it on or off and rebuilds the maps from the stored spike counts, so you can compare the two on your own data.

In a simulation without eye movements, with a 400-frame stack shown 3 times (VisRig's default number of repeats), LiveRF found the RF on 85–100% of the unit channels. The median centre error was 2–3° with 2.5° map pixels, and about 1% of noise-only channels were falsely flagged. A run with 1 repeat finds fewer RFs, so the maps keep adding up across RFM runs until **Setup → Clear maps**.

**What it does not do:** the live "units" are threshold crossings per channel (multi-unit activity), not Kilosort clusters. That is fine for finding RFs and centring stimuli; single units still come from the offline sorting. Map size also includes the size of the sparse objects, so RFs look somewhat larger than they are.

## Install

Download from the [latest release](https://github.com/jerjely/LiveRF/releases/latest):

| Computer | File | How |
|---|---|---|
| Windows 10/11 (the Open Ephys PC) | `LiveRF-<version>-Windows-setup.exe` | Run it. It installs for your user only, so no admin rights are needed. If SmartScreen warns you, click **More info → Run anyway**. |
| Mac with an M-series chip | `LiveRF-<version>-macOS-AppleSilicon.pkg` | Open it. If macOS blocks it: **System Settings → Privacy & Security → Open Anyway**. For the simulator and saved maps. |
| Mac with an Intel chip | `LiveRF-<version>-macOS-Intel.pkg` | Same as above. |

### From source

On the Open Ephys PC, with Python 3.10–3.13: run `install_windows.bat`, then `run_windows.bat`. This uses `.venv`, or a conda env called `liverf` if you make one. For a conda env instead:

```
conda create -n liverf python=3.12
conda activate liverf
pip install -r requirements.txt
python live_rf.py
```

`python live_rf.py --selftest` runs the offline checks. They need no rig or network and finish in under a minute.

## Try it without the rig

**Tools → Start simulator** starts a fake Open Ephys and a fake VisRig. The fake Open Ephys sends exactly the ZMQ Interface's message format; the fake VisRig sends the same link messages as VisRig. They drive synthetic SC units with real receptive fields, which respond to a generated sparse-noise stack. Press **Find receptive fields**: the fake VisRig plays 60 s sparse-noise runs, the probe lights up, the maps fill in, and **All RFs → Centre stimuli here** sends the centre back to the fake VisRig (shown in the log). The fake VisRig also plays the stimulus search and the recorded battery, and a fake Open Ephys HTTP server shows the recording being started and stopped. Stopping the simulator restores your real connection settings.

The simulated units sit like a typical recording: one long single shank (Neuropixels 1.0 layout), 126 units in an SC band whose azimuth follows depth (−55° to +48°), elevation −15° to −38°, RFs ~10.6° wide. Each unit has known tuning (contrast, TF, colour, direction, speed, and a centre–surround blob-size preference). **Tools → Start simulator with an RF table (CSV)…** uses your own RFs instead: a CSV with `azi`, `ele`, `diam` (FWHM, deg) and optionally `depth` (µm from the tip), `channel`, `kind` (ON / OFF / ON-OFF). The `_rfs.csv` LiveRF writes with **File → Save maps and RF table** works as it is, so a real recording's RFs can be replayed. `examples/rf_table_example.csv` shows the format. On the command line: `python live_rf.py --sim --rf-csv my_rfs.csv`.

`sim_windows.bat` (or `python live_rf.py --sim`) runs the simulator in a console. You can also run it on the VisRig PC with `--liverf-host <Open Ephys PC IP>` to test the network link.

## Open Ephys setup (GUI 1.x)

1. Plugin Installer (Ctrl+P): **Neuropixels PXI** (installs the OneBox plugin too) and **ZMQ Interface**. The OneBox needs FTDI D3XX driver **1.3.0.10**; 1.4.0.0 does not work with it.
2. Signal chain per probe: **OneBox → Record Node → (filter / CAR) → Spike Detector → ZMQ Interface**.
3. **Spike Detector:** Configure → count **384**, type *single electrode* → +. Threshold type **MED** (multiple of each channel's median) works well. LiveRF reads the channel from the trailing number of each electrode's name ("Electrode 17" → channel 16). If you rename electrodes, keep the number at the end. Unknown names are shown in the status bar.
4. **ZMQ Interface:** one per probe stream, set to that stream. Ports 5556 for ProbeA and 5558 for ProbeB (each uses its port and the next one for heartbeats). LiveRF shows up in the plugin's client list, green while it runs.
5. **Stimulus TTL:** two ways, chosen in **Setup → Connections → Stimulus TTL**. *Analog* (the default): the TTL is wired to a OneBox ADC input and LiveRF thresholds the trace itself - see [Analog TTL](#analog-ttl-onebox-adc-input). *Digital*: the TTL reaches Open Ephys as TTL events (for example on the OneBox SYNC input); the ZMQ Interface only forwards TTLs of the stream it is set to, so pick that stream and line. The **TTL chip** in the header shows what arrives.
6. **Probe layout** (Setup → Connections → *Probe*, one per stream):
   - **Auto** (default): LiveRF reads the probe Open Ephys is using on this PC from its live config (`%LOCALAPPDATA%\Open Ephys\configs-api10\recoveryConfig.xml`), with the real site positions. It re-checks every few seconds, so swapping a 4-shank NP2.0 for a single-shank probe (or changing the electrode configuration) is picked up by itself; the log says *"probe layout changed in Open Ephys"*. The maps are kept, only positions, shanks and depths change.
   - **Neuropixels 1.0 (1 shank)**, **Neuropixels 2.0, 1 shank**, **Neuropixels 2.0, 4 shanks**: bank-0 layouts, for when Open Ephys runs on another PC.
   - A **settings.xml** of a recording with the same probe configuration (*settings.xml…*) overrides both.
   The log shows which layout each stream uses at start-up (channels, shanks, depth span).

## Analog TTL (OneBox ADC input)

Use this when the stimulus TTL goes into one of the OneBox's ADC inputs (IO 0-11) rather than the SYNC input. With nothing on SYNC, the probe's TTL line 0 just sits high and never shows an edge.

**Open Ephys**

1. Add a **second ZMQ Interface**, set its stream to **OneBox-ADC** and its data port to **5558**. Not 5557: every ZMQ Interface also opens "data port + 1", so the probe's interface on 5556 already uses 5557.
2. Leave its channel list as it is (all 12), or select at least the TTL and the photodiode channel.
3. Optional, for the exact clock link: in the **probe's** ZMQ Interface select **one** channel instead of all 384. Spikes are sent regardless of that selection.

**LiveRF** (Setup → Connections → Stimulus TTL): *TTL comes from* = Analog, the ADC stream's data port, the TTL's ADC channel, threshold and hysteresis (0.1 V low / 4.6 V high → 2.3 V and 0.3 V), and the photodiode's ADC channel.

**How the edges are found.** LiveRF reads the TTL channel sample by sample. An edge counts when the trace rises above threshold + half the hysteresis, or falls below threshold - half the hysteresis, so noise sitting at the threshold cannot produce extra edges.

**How the edge times get onto the probe's clock.** The ADC stream counts its own samples (30300.5 Hz here) and the probe counts its own (30 kHz). Without a shared sync line nothing in the signals themselves says which ADC sample belongs to which probe sample. What links them is Open Ephys: in every processing cycle it hands each stream the block of samples that arrived since the last cycle, so the end of the ADC block and the end of the probe block of one cycle are (nearly) the same moment. Each cycle gives one pair *(ADC sample number, probe sample number)*; LiveRF fits a straight line through the last few thousand pairs and converts every edge with it. The line gives both the true rate ratio of the two clocks and the offset between their sample counters.

- With one probe channel sent (step 3) both block ends are exact.
- Otherwise LiveRF takes the newest spike of each cycle as the end of the probe's block. A spike is always a little older than the block end, so LiveRF moves the line to the upper edge of the pairs and adds the Spike Detector's post-peak samples. Good to about a millisecond, and it needs spikes.
- With neither, after 20 s LiveRF assumes both streams started together and says so in the log; do not trust the timing then.

**How accurate.** Single pairs scatter by a millisecond or so, because the two streams' packets do not arrive in step; the line through hundreds of them is good to a few hundredths of a millisecond, and the 30 µs ADC sample sets the floor. In the simulator (an ADC stream with its own clock, 40 ppm off, started 3.7 ms apart) the converted edges are within 0.03 ms of the truth with exact block ends, and within 0.1 ms from spikes alone (the simulator's spikes are ideal; expect about 1 ms on the rig).

What the line **cannot** show is a constant difference between the two streams' paths into Open Ephys. If the ADC samples always reach Open Ephys 2 ms later than the probe's, every edge is 2 ms late and nothing in the pairs reveals it. Two ways to pin that down:

- **Direct check, once:** put a T-piece on the TTL and connect it to the OneBox **SYNC** input as well, for one short run. The probe's TTL line 0 then carries the same edges digitally, and LiveRF logs *"Clock check against the digital TTL line: the converted ADC edges are +x.xx ms from the digital edges"*. That number is the constant; if it is not near zero, enter it as *Clock correction* in Setup (it is subtracted from every edge), or keep the T-piece in and switch to Digital.
- **Plausibility, always:** the *"ADC -> probe clock linked"* line reports the start offset. Both streams come from one OneBox, so it should stay the same from one acquisition to the next and be small. For the superior colliculus the maps should be sharpest in the 50-100 ms window.

**Photodiode.** An LCD backlight flickers, so a lit sync patch is a comb of fast pulses rather than a step. LiveRF takes the running maximum of the trace over 12 ms, which rises at the first pulse of a lit period, and reports every dark → light onset. The delay is the time from the TTL edge just before it; both are on the ADC clock, so no clock conversion is involved. LiveRF uses the median of the last onsets, changes it only between runs, and warns when onsets come more than 12 ms off the median (late or dropped frames). The patch is in one corner of the screen: an LCD draws from top to bottom over one frame, so the delay at the stimulus can differ from the patch's by up to a frame.

Test without the rig: `python tests/test_analog_ttl.py`, or the full chain with `python tests/test_e2e.py --analog`.

## VisRig setup

**Find receptive fields** (right panel) asks VisRig to play sparse noise and maps the RFs; it plays another run only while the number of RF channels still grows clearly (at most 4 runs), then stops. **Map more** adds one more run to the maps (weak or missing RFs); **Stop** ends it, keeping the maps. Mapping only runs when you ask - starting RFM in VisRig by hand works as before.

**Open Ephys recording from VisRig:** when a VisRig run is ticked for recording (and always for the recorded battery), VisRig asks LiveRF first. LiveRF starts the Open Ephys recording through Open Ephys's HTTP server (**File → HTTP server** on in Open Ephys), names the folder after VisRig's run name, waits 10 s, then lets VisRig start the stimulus, and stops the recording 10 s after the run ends (back to acquiring, so the live maps keep going). A recording you started by hand is left alone. The **Rec** chip in the header shows it; **Setup → Connections → VisRig** has the on/off switch and the padding times.

VisRig (from the version with the LiveRF link): **Rig setup → LiveRF link**. Tick it and enter the Open Ephys PC's IP. In LiveRF, **Setup → Connections → VisRig PC** = the VisRig PC's IP. Then load the **same sparse-noise .npy** VisRig uses (**File → Load sparse-noise frames**). Copy the file to the Open Ephys PC once; LiveRF checks it is the same file. Binned frames are cached, so loading is quick from the second time on.

**Network:** connect the two PCs with a direct Ethernet cable and give each a fixed IP, e.g. 192.168.10.1 (Open Ephys / LiveRF) and 192.168.10.2 (VisRig). Allow UDP **47610** (LiveRF) and **47611** (VisRig) in Windows Firewall on both PCs.

## Eye position: setup and checks

- In VisRig, **calibrate the pupil** (ruler, px/mm). Without it LiveRF cannot turn pupil pixels into degrees, and the Eye chip says *not calibrated*.
- Keep the eye camera running during RFM runs. The Eye chip shows how many frames were shifted or left out, and the largest eye offset.
- **Signs:** which way the pupil moves in the image when the eye looks to higher azimuth depends on where the camera sits. The defaults are pupil right = gaze to higher azimuth, and pupil up = gaze up. If unsure, record one RFM and switch the sign in **Setup → Connections → Eye position**; the maps are rebuilt from the stored counts. The right sign gives sharper maps and higher scores.
- The camera stamps samples when they reach the PC, 30–100 ms after exposure, so some pupil samples are assigned to the next frame. That matters only for frames right after a saccade.
- **Centre stimuli here** gives the RF in eye coordinates at the resting eye position. VisRig's stimuli are placed for that position too.

## First rig day: checks

- **TTL:** run a short RFM. The log should say *"N TTL edges, all matched"*. A mismatch means a wrong line or stream.
- **Time base:** digital TTL events must be on the probe's own stream. An analog TTL is converted from the ADC stream's clock to the probe's; the log line *"ADC -> probe clock linked"* gives the rate difference and the scatter. See [Analog TTL](#analog-ttl-onebox-adc-input) for what that can and cannot guarantee, and for the one-time check.
- **Screen delay:** with a photodiode on an ADC input LiveRF measures the TTL → light delay itself and uses it (log: *"Screen delay from the photodiode"*). Without one, enter the delay in Setup (*Screen delay*, default 33 ms: two frames at 60 Hz). It is added to every frame onset.
- **Memory:** maps for 2 × 384 channels with 2.5° pixels take about 400 MB of RAM. Larger map pixels use less.

## Stimulus search (adequate stimulus)

Select cells with receptive fields on the probe, then **Find the adequate stimulus…** (or Tools → Stimulus search).

- **Targets - three modes:**
  - **Tile the RF band (rounds)** (default): targets are placed where the RF centres are densest, every channel whose RF centre lies within half a target's diameter shares it, and targets are at least one RF diameter + a guard gap (moving-spot size + margin) apart, so no stimulus reaches a neighbouring target's RF. Uses every RF channel (or only the selected ones). **Next round** places new targets over the channels the earlier rounds did not cover - for a typical SC band (~11° RFs over ~100° azimuth) two rounds cover ~80 % and three ~90 % of the units.
  - **Selected channels** (below).
  - **Manual targets** (below).
- **Every channel is scored on its own**: the search decisions use the target's pooled response, but every channel of a target gets its own tuning curves (Show → channel N) and a row in **All units** (exportable as CSV).
- **Selected channels.** The selected channels are grouped by RF: channels whose RF centre lies inside a better channel's RF share that target and its stimulus; a channel whose RF would overlap a target without sharing its centre is left out (search it in another round). So targets never overlap: every target gets its own stimulus at the same time, and each is scored on its own spikes. The targets are drawn on the screen plot (T1, T2 …).
- **One dimension at a time**, each starting from the best values so far:
  1. **Contrast**: steady spot steps, brighter and darker, at several contrasts → polarity (ON / OFF / ON-OFF) and best contrast.
  2. **Temporal frequency**: the spot flickers sinusoidally → preferred TF (the dashed line is the F1, the response at the flicker frequency).
  3. **Colour**: a grey spot (all guns) vs blue only vs green only, on the grey background → green-blue index.
  4. **Direction**: a moving spot crossing the RF in 8 directions, starting and ending just outside it → best direction, DSI, OSI.
  5. **Speed**: the moving spot at several speeds along the best direction → preferred speed.
  6. **Spatial (blob size)**: random black/white noise at even mean grey, smoothed with a Gaussian into blobs (like the lab's blurred-noise images), cut to a patch 1.5× the RF. Four blob sizes (σ = 0.5, 1.5, 3, 6°, editable), a new image 5 times a second, 2 s per trial → the preferred spatial scale per channel. The images are generated from a seed by the shared protocol file, so LiveRF and VisRig show identical images and sizes are in screen degrees.
- **Recorded battery** (after a search): **Play recorded battery** sends one randomised block with each target's preferred stimuli - preferred step, preferred flicker, preferred moving spot (direction and speed), blobs at the preferred size - and, if ticked, their opposites (opposite polarity, null direction, the other colours, the most different blob size), with N repeats (default 10). VisRig records it as a normal run; LiveRF saves `Documents\LiveRF\<run name>_LiveRF_battery.json` (every trial, stimulus, label, and the search results it came from) and `..._battery_results.json` (the live responses) for the analysis after Kilosort.
- **Scoring.** For every trial: spike rate during the stimulus minus the rate in the last 0.5 s of grey before it, summed over the target's channels. Conditions are tested against zero with a paired t-test (Bonferroni over the conditions of the dimension). If a target has no clear response yet, the block is repeated (up to *Max repeats*), then the search moves on.
- **Results** per target: tuning plots, a summary (Copy / Save results… writes JSON + a text summary). Filled markers are significant conditions.
- **VisRig** must support it: the search waits until VisRig's hello says it can (`caps: probe5`; a probe4 VisRig still works, without the blob block). What VisRig has to do is in `docs/VISRIG_STIMULUS_SEARCH.md`; the shared definitions are in `liverf/probe_protocol.py`.
- **Manual targets**: tick *Manual targets instead* and type `azi, ele, diameter` (several separated by `;`), or press *VisRig spot*. No RF maps needed - for a cell found by hand, or to check VisRig's stimuli on the monitor. They are scored on the selected channels, or on all channels.
- **Test with the real VisRig on simulated RFs**: Tools → Start simulator, wait for its RFM run, then **Tools → Stop simulator, keep its maps**. LiveRF reconnects to Open Ephys and the real VisRig but keeps the simulated RF maps (until new sparse-noise data arrive, or Setup → Clear maps), so tiling, rounds, the blob noise and the recorded battery are drawn by the real VisRig - check them on the monitor. The responses then come from Open Ephys, not from cells.
- **Try it**: Tools → Start simulator, wait for the RFM run, select channels with RFs, Find the adequate stimulus…, Start. The simulated cells have known tuning, so you can check the results.

The live "cells" are threshold crossings per channel, as for the maps; the search is for finding a cell's stimulus during the recording, the sorted units come offline.

## Connections

![Setup → Connections: Open Ephys streams and probe type, TTL line, VisRig address, Open Ephys recording control](docs/screenshots/connections.png)

## Files

**File → Save maps and RF table** writes:

- `<run>_LiveRF.npz`: all accumulated sums (every map can be rebuilt), the results and the probe layout.
- `<run>_LiveRF_rfs.csv`: one row per channel with probe, channel, position, polarity, score, RF centre (azimuth / elevation) and diameter.

LiveRF uses the same screen degrees as VisRig (linear PsychoPy degrees, or azimuth / elevation in spherical mode), so its centres are the numbers VisRig's spot finder and the SC battery's azi / ele use.

## Link protocol

JSON over UDP (`liverf/link.py`, which is the same file as `visrig/liverf_link.py`). Messages that must arrive (`run_start`, `run_end`, `eye`, `set_spot`) are acknowledged and repeated until confirmed.

| From | Message | Content |
|---|---|---|
| VisRig | `hello` (every 5 s) | version, geometry, RF spot, running, current RFM file facts |
| VisRig | `run_start` | stimulus, run name, parameters, fps, geometry, RFM file facts, whether the eye camera runs |
| VisRig | `eye` (~2 per second during RFM) | frame numbers in the run, median pupil x / y (camera px) per frame, valid flags, px/mm |
| VisRig | `run_end` | summary (TTL edges sent, aborted …) |
| VisRig | `spot` | RF spot position when it moves |
| LiveRF | `set_spot` | azi, ele, optional diameter, `to_rows`: "" / "selected" / "all" |
| LiveRF | `probe_block` | stimulus-search block: targets, trials (see `liverf/probe_protocol.py`) |
| LiveRF | `probe_stop` | stop the block |
| VisRig | `probe_refused` | block not played, with the reason |

VisRig ignores `set_spot` while a stimulus is running.
