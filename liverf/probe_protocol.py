"""Stimulus search ("probe") protocol shared by LiveRF and VisRig.

The same file goes into VisRig as visrig/liverf_probe.py (it needs only numpy), so both programs agree on
what every stimulus is, how long it lasts, and - for the noise stimulus - which frame shows what.

LiveRF picks one or more cells (targets) with non-overlapping receptive fields and asks VisRig to play a
block of trials. In every trial each target gets its own small stimulus centred on its RF, all at the
same time; the screen elsewhere stays at the grey background.

Message (LiveRF -> VisRig, reliable)

    probe_block {
        block_id:  str                      unique; VisRig echoes it in run_start / run_end
        name:      str                      e.g. "contrast" - for VisRig's run name and log
        targets:   [{id, azi, ele, diam}]   RF centre and size, VisRig screen degrees
        trials:    [{dur_s, cells: {target id: stim}}]
        iti_s:     float                    grey between trials (also before the first trial)
        bg:        float                    background grey level 0..1 (red, green and blue guns all at bg)
        record:    bool (optional)          true for the recorded battery: save it as a normal recorded run
    }
    A trial may carry "labels": {target id: "pref_step" | "opp_step" | "pref_flicker" | "blue_step" |
    "green_step" | "pref_move" | "null_move"} (recorded battery) - save them with the trial list.

stim (one of; see trial_stim_duration):
    {"kind": "steady", "contrast": c, "tf": f, "color": "gray"|"blue"|"green", "diam": d}
        a spot at the RF. tf == 0: a step from grey to bg*(1+c) held for the trial (c > 0 brighter,
        c < 0 darker). tf > 0: sinusoidal flicker bg*(1 + c*sin(2*pi*f*t)), t from trial onset.
    {"kind": "move", "contrast": c, "color": ..., "diam": d, "dir": deg, "speed": deg_per_s, "travel": deg}
        a spot of level bg*(1+c) moving in a straight line through the RF centre, direction `dir`
        (0 = towards higher azimuth, 90 = up), from centre - travel/2 to centre + travel/2.
    {"kind": "noise", "contrast": c, "size": w, "n": n, "size_y": h_deg, "n_y": m, "seed": s, "hold": h}
        dense binary noise (as in MEARig): a rectangular patch `size` x `size_y` degrees (size_y defaults to
        size), centred on the target, made of n columns x n_y rows of checkers (n_y defaults to n). A block
        may contain one large noise field as its own target (id "FIELD") covering all the other targets. Every h frames (update k = frame // h from trial onset) checker (row i, column
        j) is grey bg*(1 + c*noise_frames(seed, K, n, n_y)[k, i, j]) on all three guns, i.e. black or white
        for c = 1. Row 0 is the top (highest elevation), column 0 the left (lowest azimuth). Lasts the
        trial.
    {"kind": "blobs", "contrast": c, "size": w, "size_y": h_deg, "px_deg": p, "sigma_deg": s, "seed": n,
     "hold": f}
        smoothed binary noise for spatial tuning: a `size` x `size_y` degree patch centred on the target.
        Every f frames a new image k: blob_image(seed, k, nx, ny, sigma_deg / px_deg) with nx = round(size /
        px_deg), ny = round(size_y / px_deg) - random black / white pixels (px_deg degrees each), Gaussian
        blurred (sigma `sigma_deg` degrees), mean set to grey - drawn on all three guns as bg*(1 + c*img).
        Bigger sigma = bigger blobs. Lasts the trial.
    {"kind": "blank"}                        nothing for this target in this trial

Colours: "gray" changes all three guns together (a brighter / darker grey spot), "blue" only the blue gun,
"green" only the green gun; the guns that are not changed stay at bg.

VisRig -> LiveRF
    run_start {stimulus: "probe", block_id, run_name, fps, n_trials, ...}   before the first trial
    run_end   {block_id, run_name, summary: {ttl_edges, aborted, dropped_frames}}
    probe_refused {block_id, reason}                                           instead of playing it
LiveRF -> VisRig
    probe_stop {block_id}             stop the block now (VisRig ends it with run_end, aborted: true)

TTL: the stimulus TTL line toggles at the first frame of every trial (trial 1 rising, trial 2 falling,
...); after the last trial it returns low, so a block of n trials gives n edges (n + 1 if n is odd).
Frame timing inside a trial (moving spot, flicker, noise) is taken from the fps in run_start, so VisRig
must not skip frames during a trial (report dropped_frames in run_end if it did).

VisRig advertises support with "caps": ["probe5"] in its hello message. (probe5 adds the "blobs" stimulus.) (probe1 had a blue/green
background with red off; probe2 a grey background with chromatic noise; probe3 dense checker noise per
target; probe4 adds rectangular noise fields (one "FIELD" covering all targets), the record flag and
trial labels.)
"""
from __future__ import annotations

import math

import numpy as np

PROBE_CAP = "probe5"
COLORS = ("gray", "blue", "green")
GUN = {"blue": 0, "green": 1}                 # column of noise_sequence


def trial_stim_duration(stim, default=1.0):
    """How long a stimulus runs (s). A moving spot lasts travel / speed; the others last the trial."""
    if stim.get("kind") == "move":
        return float(stim["travel"]) / max(float(stim["speed"]), 1e-6)
    return float(stim.get("dur_s", default))


def ttl_edge_count(n_trials):
    return n_trials + (n_trials % 2)


def _hash32(x):
    """Deterministic 32-bit integer hash (vectorised; same result in every numpy version)."""
    x = np.asarray(x, dtype=np.uint64) & np.uint64(0xFFFFFFFF)
    x ^= x >> np.uint64(16)
    x = (x * np.uint64(0x7FEB352D)) & np.uint64(0xFFFFFFFF)
    x ^= x >> np.uint64(15)
    x = (x * np.uint64(0x846CA68B)) & np.uint64(0xFFFFFFFF)
    x ^= x >> np.uint64(16)
    return x


def noise_sequence(seed, n):
    """(n, 2) array of +1 / -1: the blue (column 0) and green (column 1) gun of the noise spot for update
    k = 0..n-1. Defined by a fixed integer hash, not numpy's random generators, so VisRig and LiveRF get
    the same sequence whatever their numpy versions."""
    k = np.arange(int(n), dtype=np.uint64)
    out = np.empty((int(n), 2), np.int8)
    s = np.uint64(int(seed) & 0xFFFFFFFF)
    for g in range(2):
        h = _hash32((k * np.uint64(2) + np.uint64(g)) ^ (s * np.uint64(0x9E3779B1) & np.uint64(0xFFFFFFFF)))
        h = _hash32(h + s)
        out[:, g] = np.where((h >> np.uint64(7)) & np.uint64(1), 1, -1)
    return out


def noise_frames(seed, n_updates, n, n_y=None):
    """(n_updates, n_y, n) array of +1 / -1: the checkers of a dense-noise patch (n columns, n_y rows; n_y = n
    if not given) for update k = 0..n_updates-1 (row 0 = top, column 0 = left). Same fixed integer hash as
    noise_sequence, so VisRig and LiveRF agree."""
    K = int(n_updates)
    n = int(n)
    ny = n if n_y is None else int(n_y)
    idx = np.arange(K * ny * n, dtype=np.uint64)
    s = np.uint64(int(seed) & 0xFFFFFFFF)
    h = _hash32(idx ^ (s * np.uint64(0x9E3779B1) & np.uint64(0xFFFFFFFF)))
    h = _hash32(h + s + np.uint64(0x5BD1E995))
    return np.where((h >> np.uint64(9)) & np.uint64(1), 1, -1).astype(np.int8).reshape(K, ny, n)


def _gauss_kernel(sigma_px):
    r = max(1, int(math.ceil(3.0 * sigma_px)))
    x = np.arange(-r, r + 1, dtype=np.float64)
    k = np.exp(-x ** 2 / (2.0 * sigma_px ** 2))
    return k / k.sum()


def blob_image(seed, k, nx, ny, sigma_px):
    """(ny, nx) image in -1..1 for update k of a "blobs" stimulus (row 0 = top): random +1/-1 pixels (the same
    hash as noise_frames), Gaussian blur with sigma `sigma_px` pixels (wrap-around, so the edges look like the
    middle), mean subtracted (even grey overall), scaled so the blobs reach full black / white."""
    nx, ny = int(nx), int(ny)
    base = noise_frames(int(seed) * 7919 + int(k), 1, nx, ny)[0].astype(np.float64)
    if sigma_px > 0.3:
        g = _gauss_kernel(float(sigma_px))
        r = len(g) // 2
        pad = np.pad(base, ((0, 0), (r, r)), mode="wrap")
        base = np.apply_along_axis(lambda v: np.convolve(v, g, mode="valid"), 1, pad)
        pad = np.pad(base, ((r, r), (0, 0)), mode="wrap")
        base = np.apply_along_axis(lambda v: np.convolve(v, g, mode="valid"), 0, pad)
    else:
        return base                                 # no blur: plain black / white pixels
    base -= base.mean()
    sd = base.std()
    if sd > 0:
        base = base / (2.0 * sd)                    # +-2 SD -> full black / white
    return np.clip(base, -1.0, 1.0)


def blob_grid(stim):
    """(nx, ny) pixels of a "blobs" patch."""
    p = max(float(stim.get("px_deg", 0.5)), 0.05)
    return (max(2, int(round(float(stim["size"]) / p))),
            max(2, int(round(float(stim.get("size_y", stim["size"])) / p))))


def blob_patch(stim, t, bg, fps=60.0):
    """(ny, nx) grey levels 0..1 of a "blobs" patch t s after trial onset (all three guns take this level)."""
    hold = max(int(stim.get("hold", 8)), 1)
    k = int(t * fps) // hold
    nx, ny = blob_grid(stim)
    img = blob_image(int(stim["seed"]), k, nx, ny, float(stim["sigma_deg"]) / max(float(stim.get("px_deg", 0.5)), 0.05))
    return np.clip(bg * (1.0 + float(stim["contrast"]) * img), 0.0, 1.0)


def noise_updates(stim, dur_s, fps):
    """Number of noise updates a noise stimulus shows in dur_s at fps."""
    return int(math.ceil(float(dur_s) * float(fps) / max(int(stim.get("hold", 2)), 1)))


def move_position(stim, centre, t):
    """(azi, ele) of a moving spot t s after trial onset (VisRig draws it here; LiveRF uses it to know
    when the spot crosses the RF)."""
    a = math.radians(float(stim["dir"]))
    s = -float(stim["travel"]) / 2.0 + float(stim["speed"]) * t
    return centre[0] + s * math.cos(a), centre[1] + s * math.sin(a)


def validate_block(block):
    """Raise ValueError if a probe_block is malformed (both sides call this)."""
    ids = {str(t["id"]) for t in block.get("targets", [])}
    if not ids:
        raise ValueError("no targets")
    for t in block["targets"]:
        for k in ("azi", "ele", "diam"):
            float(t[k])
    if not block.get("trials"):
        raise ValueError("no trials")
    for i, tr in enumerate(block["trials"]):
        if float(tr["dur_s"]) <= 0:
            raise ValueError("trial %d: dur_s must be > 0" % i)
        for tid, st in tr["cells"].items():
            if str(tid) not in ids:
                raise ValueError("trial %d: unknown target %s" % (i, tid))
            kind = st.get("kind")
            if kind == "blank":
                continue
            if kind not in ("steady", "move", "noise", "blobs"):
                raise ValueError("trial %d: unknown stimulus kind %r" % (i, kind))
            if not -1.0 <= float(st.get("contrast", 0)) <= 1.0:
                raise ValueError("trial %d: contrast must be within -1..1" % i)
            if kind in ("steady", "move") and st.get("color") not in COLORS:
                raise ValueError("trial %d: color must be gray, blue or green" % i)
            if kind == "blobs":
                if float(st["sigma_deg"]) < 0 or float(st["px_deg"]) <= 0 or float(st["size"]) <= 0:
                    raise ValueError("trial %d: blobs need size > 0, px_deg > 0, sigma_deg >= 0" % i)
                nx, ny = blob_grid(st)
                if nx * ny > 400 * 400:
                    raise ValueError("trial %d: blob patch too fine (%d x %d px)" % (i, nx, ny))
            if kind == "move" and trial_stim_duration(st) > float(tr["dur_s"]) + 1e-6:
                raise ValueError("trial %d: the moving spot needs %.2f s, the trial is %.2f s" % (
                    i, trial_stim_duration(st), float(tr["dur_s"])))
    return True


def gun_levels(stim, t, bg, fps=60.0):
    """(red, green, blue) gun levels 0..1 of a target's spot t s after trial onset - the reference VisRig's
    renderer follows (the spot's position for a moving spot comes from move_position; a noise patch uses
    noise_patch instead). The background is (bg, bg, bg)."""
    kind = stim.get("kind")
    r = g = b = bg
    if kind in ("steady", "move"):
        c = float(stim["contrast"])
        if kind == "steady" and float(stim.get("tf", 0)) > 0:
            c *= math.sin(2 * math.pi * float(stim["tf"]) * t)
        v = bg * (1.0 + c)
        col = stim["color"]
        if col == "gray":
            r = g = b = v
        elif col == "green":
            g = v
        elif col == "blue":
            b = v
    return tuple(min(1.0, max(0.0, x)) for x in (r, g, b))


def noise_patch(stim, t, bg, fps=60.0):
    """(n, n) grey levels 0..1 of a dense-noise patch t s after trial onset (row 0 = top). All three guns
    take this level."""
    hold = max(int(stim.get("hold", 4)), 1)
    k = int(t * fps) // hold
    f = noise_frames(int(stim["seed"]), k + 1, int(stim["n"]), int(stim.get("n_y", stim["n"])))[k]
    return np.clip(bg * (1.0 + float(stim["contrast"]) * f), 0.0, 1.0)
