"""Adequate-stimulus search for the selected cells.

The selected channels are grouped into targets: channels whose receptive fields overlap become one
target (they share one stimulus), and targets must not overlap each other, so every target can get its
own stimulus at the same time and each is scored on its own spikes only.

The search goes through one stimulus dimension at a time; every dimension starts from the best values
found so far:

    contrast    steady spot steps, brighter and darker, at several contrasts  -> polarity + contrast
    tf          steady spot flickering at several temporal frequencies        -> preferred TF
    color       steady spot in grey (all guns) vs blue only vs green only     -> colour preference
    direction   moving spot in 8 directions                                    -> direction tuning, DSI
    speed       moving spot at several speeds, best direction                  -> preferred speed
    spatial     smoothed black / white noise ("blobs") over the RF at several
                blob sizes (Gaussian sigma), mean grey                          -> preferred spatial scale

Each dimension is one block of trials (VisRig plays it; probe_protocol.py describes the messages). After
a block every condition is scored per target as the change of spike rate during the stimulus against
the grey just before it, with a paired t-test over repeats. If no condition of some target is clearly
responsive yet, the block is repeated (up to max_reps repeats in total); then the search moves on.
"""
from __future__ import annotations

import math
import time

import numpy as np

from .probe_protocol import (COLORS, noise_frames, noise_updates, trial_stim_duration, ttl_edge_count,
                             validate_block)

DIMS = ("contrast", "tf", "color", "direction", "speed", "spatial")
DIM_LABEL = {"contrast": "Contrast", "tf": "Temporal frequency", "color": "Colour", "direction": "Direction",
             "speed": "Speed", "spatial": "Spatial (blob size)", "noise": "Dense noise",
             "battery": "Recorded battery"}

DEFAULT_CFG = {
    "dims": list(DIMS),
    "reps": 4,                    # repeats of every condition per block
    "max_reps": 8,                # stop extending a dimension after this many repeats
    "alpha": 0.05,                # per dimension, Bonferroni over its conditions
    "iti_s": 1.0,                 # grey between trials
    "base_s": 0.5,                # baseline: the last part of the grey before each trial
    "lat_s": 0.03,                # response window starts this long after stimulus onset
    "bg": 0.5,                    # background level of the blue and green guns
    "spot_scale": 1.0,            # steady spot diameter = this x RF diameter
    "contrasts": [0.1, 0.25, 0.5, 1.0],
    "step_s": 1.0,
    "tfs": [0.5, 1, 2, 4, 8, 16],
    "flicker_s": 2.0,
    "colors": ["gray", "blue", "green"],
    "n_dirs": 8,
    "speed0": 30.0,               # deg/s, for the direction block
    "speeds": [10, 20, 40, 80, 160],
    "move_scale": 0.5,            # moving spot diameter = this x RF diameter (at least 2 deg)
    "travel_margin": 1.0,         # the moving spot starts (and ends) this many deg outside the RF
    "blob_sigmas": [0.5, 1.5, 3.0, 6.0],   # deg: Gaussian blur of the blob noise (bigger = bigger blobs)
    "blob_s": 2.0,                # one blob trial
    "blob_hold": 12,              # frames per blob image (12 at 60 Hz = 5 new images/s)
    "blob_contrast": 1.0,
    "blob_scale": 1.5,            # blob patch side = this x RF diameter (at least 6 deg)
    "blob_px_deg": 0.5,           # blob pixel size before the blur, deg
    "noise_s": 120.0,
    "noise_hold": 4,              # frames per noise update (4 at 60 Hz = 15 updates/s, as MEARig)
    "noise_contrast": 1.0,
    "noise_scale": 2.0,           # per-target noise patch side = this x RF diameter
    "noise_n": 8,                 # checkers per side of a per-target patch
    "noise_field": True,          # one shared checker field over all targets (MEARig-style) instead of patches
    "noise_checker_frac": 0.25,   # shared field: checker size = this x median RF diameter
    "noise_margin_frac": 0.5,     # shared field: extends this x median RF diameter beyond the targets
    "noise_lags_s": 0.4,
    "max_targets": 6,
    "min_channels": 2,            # tiling: a target needs at least this many channels (isolated RFs are skipped)
    "battery_reps": 10,           # repeats of every condition in the recorded battery
    "battery_opposite": True,     # add the opposite of each preferred stimulus (other polarity, null direction ...)
}


# ---------------------------------------------------------------------- targets
def _fit_for(res, g):
    pol = int(res["polarity"][g])
    fon = res.get("fit_on", {}).get(g)
    foff = res.get("fit_off", {}).get(g)
    if pol == 1 and fon:
        return fon, "ON"
    if pol == 2 and foff:
        return foff, "OFF"
    cands = [(f, n) for f, n in ((fon, "ON"), (foff, "OFF")) if f]
    if not cands:
        return None, None
    f, n = max(cands, key=lambda x: x[0]["score"])
    return f, ("ON-OFF" if pol == 3 else n)


def guard_gap(cfg, d):
    """Extra spacing between targets so a moving spot of one target (it starts outside its RF) never enters
    a neighbour's RF: moving-spot diameter + the start margin."""
    c = dict(DEFAULT_CFG)
    c.update(cfg or {})
    return max(2.0, c["move_scale"] * d) + float(c["travel_margin"])


def _rf_items(channels, res, exclude=()):
    items, notes = [], []
    for g in sorted(set(int(c) for c in channels)):
        if res is None or g >= len(res["polarity"]) or g in exclude:
            continue
        f, pol = _fit_for(res, g)
        if f is None or not np.isfinite(f.get("d", np.nan)):
            continue
        items.append({"ch": g, "x": float(f["x"]), "y": float(f["y"]), "d": max(float(f["d"]), 2.0),
                      "score": float(f["score"]), "pol": pol})
    return items, notes


def _target_dict(k, gr, x, y, d):
    pols = {it["pol"] for it in gr}
    pol = pols.pop() if len(pols) == 1 else "mixed"
    lead = max(gr, key=lambda it: it["score"])
    return {"id": "T%d" % (k + 1), "channels": [it["ch"] for it in gr], "lead": lead["ch"],
            "azi": float(x), "ele": float(y), "diam": float(d), "rf_pol": pol,
            "best": {"contrast": -1.0 if lead["pol"] == "OFF" else 1.0, "tf": 0.0, "color": "gray",
                     "dir": 0.0, "speed": None},
            "data": {}, "results": {}, "units": {}}


def tile_targets(channels, res, cfg=None, exclude=(), max_targets=12):
    """Cover the RF band with non-overlapping targets (a 'round'). Target centres go where RF centres are
    densest; every channel whose RF centre lies within half the target diameter shares that target; target
    centres are at least RF diameter + guard gap apart. Channels in `exclude` (covered in earlier rounds) are
    skipped, so the next round fills the gaps. Returns (targets, notes, left) - left = channels not covered."""
    items, notes = _rf_items(channels, res, exclude)
    if not items:
        return [], ["no channels with fitted RFs left"], []
    c = dict(DEFAULT_CFG)
    c.update(cfg or {})
    min_ch = max(1, int(c.get("min_channels", 2)))
    d = float(np.median([it["d"] for it in items]))
    spacing = d + guard_gap(cfg, d)
    xy = np.array([[it["x"], it["y"]] for it in items])
    free = np.ones(len(items), bool)
    centres, groups = [], []
    while len(groups) < max_targets and free.any():
        dist = np.hypot(xy[:, None, 0] - xy[None, :, 0], xy[:, None, 1] - xy[None, :, 1])
        cnt = ((dist <= d / 2) & free[None, :]).sum(axis=1).astype(float)
        for (cx, cy) in centres:                         # candidates too close to a chosen target are out
            cnt[np.hypot(xy[:, 0] - cx, xy[:, 1] - cy) < spacing] = -1
        cnt[~free] = -1
        k = int(np.argmax(cnt))
        if cnt[k] < min_ch:
            break
        members = np.nonzero((dist[k] <= d / 2) & free)[0]
        centres.append((xy[k, 0], xy[k, 1]))
        groups.append(members)
        free[members] = False
    targets = []
    for k, (members, (cx, cy)) in enumerate(zip(groups, centres)):
        targets.append(_target_dict(k, [items[i] for i in members], cx, cy, d))
    left = [items[i]["ch"] for i in np.nonzero(free)[0]]
    if min_ch > 1 and left and len(targets) < max_targets:
        notes.append("channels whose RF has fewer than %d RF channels around it are not targeted alone (often "
                     "noise) - set 'Min channels per target' to 1 to include them" % min_ch)
    notes.append("%d targets, %.0f° each, %.0f° apart (RF %.0f° + guard %.0f°): %d of %d channels covered, %d left "
                 "for the next round" % (len(targets), d, spacing, d, spacing - d,
                                         len(items) - len(left), len(items), len(left)))
    return targets, notes, left


def make_targets(channels, res, max_targets=6, cfg=None):
    """Group selected channels into non-overlapping targets. Returns (targets, notes).

    Channels are taken best RF score first. A channel whose RF centre lies inside an existing target's RF
    joins that target (same stimulus; the target keeps its lead channel's RF). A channel whose RF would
    overlap an existing target without being inside it is left out - search it in another round - so
    targets never overlap and never grow by chaining neighbours together."""
    notes = []
    items = []
    for g in sorted(set(int(c) for c in channels)):
        if res is None or g >= len(res["polarity"]):
            continue
        f, pol = _fit_for(res, g)
        if f is None or not np.isfinite(f.get("d", np.nan)):
            notes.append("channel %d has no fitted RF - left out" % g)
            continue
        items.append({"ch": g, "x": float(f["x"]), "y": float(f["y"]), "d": max(float(f["d"]), 2.0),
                      "score": float(f["score"]), "pol": pol})
    items.sort(key=lambda it: -it["score"])
    groups, skipped = [], []
    for it in items:
        home = None
        clash = False
        for gr in groups:
            lead = gr[0]
            dist = math.hypot(it["x"] - lead["x"], it["y"] - lead["y"])
            if dist <= lead["d"] / 2:
                home = gr
                break
            if dist < (it["d"] + lead["d"]) / 2 + guard_gap(cfg, max(it["d"], lead["d"])):
                clash = True
        if home is not None:
            home.append(it)
        elif clash or len(groups) >= max_targets:
            skipped.append(it["ch"])
        else:
            groups.append([it])
    if skipped:
        notes.append("channels %s left out (their RFs overlap a target without sharing its centre, or more than "
                     "%d targets) - search them in another round" % (", ".join(map(str, skipped)), max_targets))
    targets = []
    for k, gr in enumerate(groups):
        lead = gr[0]
        pols = {it["pol"] for it in gr}
        if len(gr) > 1:
            notes.append("T%d: channels %s share one stimulus (RF centres inside channel %d's RF)" % (
                k + 1, ", ".join(str(it["ch"]) for it in gr), lead["ch"]))
        targets.append({"id": "T%d" % (k + 1), "channels": [it["ch"] for it in gr], "lead": lead["ch"],
                        "azi": lead["x"], "ele": lead["y"], "diam": lead["d"],
                        "rf_pol": lead["pol"] if len(pols) == 1 else "mixed",
                        "best": {"contrast": -1.0 if lead["pol"] == "OFF" else 1.0, "tf": 0.0, "color": "gray",
                                 "dir": 0.0, "speed": None},
                        "data": {}, "results": {}, "units": {}})
    return targets, notes


def manual_targets(circles, channels):
    """Targets typed in by hand: circles = [(azi, ele, diam), ...]. Overlapping ones are dropped (the later
    one). All targets are scored on `channels` (the selected channels, or every channel)."""
    notes, targets = [], []
    for k, (x, y, d) in enumerate(circles):
        d = max(float(d), 1.0)
        if any(math.hypot(x - t["azi"], y - t["ele"]) < (d + t["diam"]) / 2 for t in targets):
            notes.append("manual target %d (azi %.1f ele %.1f) overlaps another one - left out" % (k + 1, x, y))
            continue
        targets.append({"id": "T%d" % (len(targets) + 1), "channels": list(channels), "lead": None,
                        "azi": float(x), "ele": float(y), "diam": d, "rf_pol": "manual",
                        "best": {"contrast": 1.0, "tf": 0.0, "color": "gray", "dir": 0.0, "speed": None},
                        "data": {}, "results": {}, "units": {}})
    return targets, notes


# ---------------------------------------------------------------------- statistics
def _ttest_p(x):
    """Two-sided one-sample t-test of mean(x) == 0."""
    x = np.asarray(x, float)
    n = len(x)
    if n < 2:
        return 1.0
    sd = x.std(ddof=1)
    if sd == 0:
        return 0.0 if x.mean() != 0 else 1.0
    t = x.mean() / (sd / math.sqrt(n))
    try:
        from scipy import stats
        return float(2 * stats.t.sf(abs(t), n - 1))
    except Exception:                                  # normal approximation
        return float(math.erfc(abs(t) / math.sqrt(2)))


# ---------------------------------------------------------------------- the search
class Search:
    """Runs in LiveRF's core thread. `send(block)` hands a probe_block to the VisRig link."""

    def __init__(self, log=print, send=None):
        self.log = log
        self.send = send
        self.state = "idle"
        self.targets = []
        self.cfg = dict(DEFAULT_CFG)
        self.dim_i = 0
        self.block = None              # the block being played / waited for
        self.n_blocks = 0
        self.fps = 60.0
        self.version = 0               # bumped on every change the GUI should show
        self.started = None
        self.message = ""
        self.round = 0                 # tiling round (0 = not tiling)

    # ------------------------------------------------------------------ control
    def start(self, targets, cfg=None, fps=60.0):
        self.cfg = dict(DEFAULT_CFG)
        self.cfg.update(cfg or {})
        self.targets = targets
        self.fps = float(fps or 60.0)
        self.dim_i = 0
        self.block = None
        self.n_blocks = 0
        self.started = time.time()
        self.cfg["dims"] = [d for d in self.cfg["dims"] if d in DIMS]
        if not targets:
            self.state = "idle"
            self.message = "no targets"
            return False
        self.state = "ready"
        self.message = "starting"
        self.log("Stimulus search: %d target(s) - %s" % (len(targets), "; ".join(
            "%s %s at azi %.1f ele %.1f, %.0f°" % (
                t["id"], ("ch " + ",".join(map(str, t["channels"]))) if len(t["channels"]) <= 8
                else "%d channels" % len(t["channels"]), t["azi"], t["ele"], t["diam"]) for t in targets)))
        self.version += 1
        return True

    def stop(self, why="stopped"):
        if self.state not in ("idle", "done", "stopped"):
            self.state = "stopped"
            self.message = why
            self.log("Stimulus search %s" % why)
            self.version += 1

    def skip_dim(self, why):
        """Leave out the current dimension (e.g. VisRig cannot play it) and go on with the next one."""
        dim = self.dim()
        if dim is None:
            return
        self.log("%s: %s" % (DIM_LABEL.get(dim, dim), why))
        for t in self.targets:
            t["results"][dim] = {"resolved": False, "text": why, "short": "skipped"}
        self.dim_i += 1
        self.block = None
        if self.dim() is None:
            self.state = "done"
            self.message = "done"
        self.version += 1

    @property
    def active(self):
        return self.state in ("ready", "sent", "playing", "waiting_data")

    def dim(self):
        d = self.cfg["dims"]
        return d[self.dim_i] if self.dim_i < len(d) else None

    # ------------------------------------------------------------------ planning
    def _conditions(self, dim, t):
        """Condition keys and stimulus dicts of one dimension for target t."""
        c = self.cfg
        b = t["best"]
        d_spot = max(2.0, c["spot_scale"] * t["diam"])
        sign = 1.0 if b["contrast"] >= 0 else -1.0
        amp = abs(b["contrast"]) or 1.0
        conds = []
        if dim == "contrast":
            for s in (1.0, -1.0):
                for k in c["contrasts"]:
                    conds.append((round(s * k, 3), {"kind": "steady", "contrast": s * k, "tf": 0.0,
                                                    "color": b["color"], "diam": d_spot, "dur_s": c["step_s"]}))
        elif dim == "tf":
            for f in c["tfs"]:
                conds.append((float(f), {"kind": "steady", "contrast": amp, "tf": float(f), "color": b["color"],
                                         "diam": d_spot, "dur_s": c["flicker_s"]}))
        elif dim == "color":
            tf = float(b["tf"])
            for col in c["colors"]:
                conds.append((col, {"kind": "steady", "contrast": sign * amp if tf == 0 else amp, "tf": tf,
                                    "color": col, "diam": d_spot,
                                    "dur_s": c["step_s"] if tf == 0 else c["flicker_s"]}))
        elif dim in ("direction", "speed"):
            dm = max(2.0, c["move_scale"] * t["diam"])
            travel = t["diam"] + dm + 2 * float(c["travel_margin"])   # from just outside the RF to just outside
            if dim == "direction":
                keys = [round(360.0 * k / int(c["n_dirs"]), 1) for k in range(int(c["n_dirs"]))]
                vals = [(k, k, float(c["speed0"])) for k in keys]
            else:
                vals = [(float(v), float(b["dir"]), float(v)) for v in c["speeds"]]
            for key, dr, sp in vals:
                conds.append((key, {"kind": "move", "contrast": sign * amp, "color": b["color"], "diam": dm,
                                    "dir": dr, "speed": sp, "travel": travel}))
        elif dim == "spatial":
            size = round(max(6.0, float(c["blob_scale"]) * t["diam"]), 2)
            for sg in c["blob_sigmas"]:
                conds.append((float(sg), {"kind": "blobs", "contrast": float(c["blob_contrast"]), "size": size,
                                          "size_y": size, "px_deg": float(c["blob_px_deg"]),
                                          "sigma_deg": float(sg), "hold": int(c["blob_hold"]),
                                          "dur_s": float(c["blob_s"])}))
        elif dim == "battery":
            conds = self.battery_conditions(t)
        elif dim == "noise":
            conds.append(("noise", {"kind": "noise", "contrast": float(c["noise_contrast"]),
                                    "size": round(max(4.0, c["noise_scale"] * t["diam"]), 2),
                                    "n": int(c["noise_n"]), "hold": int(c["noise_hold"]), "dur_s": c["noise_s"],
                                    "cx": t["azi"], "cy": t["ele"]}))
        return conds

    def noise_field(self):
        """Centre, size and checker grid of the shared noise field covering every target."""
        c = self.cfg
        d_med = float(np.median([t["diam"] for t in self.targets]))
        m = c["noise_margin_frac"] * d_med
        x0 = min(t["azi"] - t["diam"] / 2 for t in self.targets) - m
        x1 = max(t["azi"] + t["diam"] / 2 for t in self.targets) + m
        y0 = min(t["ele"] - t["diam"] / 2 for t in self.targets) - m
        y1 = max(t["ele"] + t["diam"] / 2 for t in self.targets) + m
        cell = max(1.0, c["noise_checker_frac"] * d_med)
        nx = int(min(64, max(2, math.ceil((x1 - x0) / cell))))
        ny = int(min(64, max(2, math.ceil((y1 - y0) / cell))))
        return {"azi": (x0 + x1) / 2, "ele": (y0 + y1) / 2, "w": nx * max(cell, (x1 - x0) / nx),
                "h": ny * max(cell, (y1 - y0) / ny), "nx": nx, "ny": ny}

    def _plan_field_noise(self):
        c = self.cfg
        f = self.noise_field()
        self.n_blocks += 1
        st = {"kind": "noise", "contrast": float(c["noise_contrast"]), "size": round(f["w"], 2), "n": f["nx"],
              "size_y": round(f["h"], 2), "n_y": f["ny"], "hold": int(c["noise_hold"]),
              "seed": 1000 * self.n_blocks + 7, "cx": round(f["azi"], 2), "cy": round(f["ele"], 2)}
        dur = float(c["noise_s"])
        info = {t["id"]: ("noise", dur, st) for t in self.targets}
        block = {"block_id": "B%d_%d" % (int(time.time()) % 100000, self.n_blocks), "name": "noise",
                 "targets": [{"id": t["id"], "azi": round(t["azi"], 2), "ele": round(t["ele"], 2),
                              "diam": round(t["diam"], 2)} for t in self.targets] +
                            [{"id": "FIELD", "azi": round(f["azi"], 2), "ele": round(f["ele"], 2),
                              "diam": round(max(f["w"], f["h"]), 2)}],
                 "trials": [{"dur_s": dur, "cells": {"FIELD": {k: v for k, v in st.items() if k not in ("cx", "cy")}}}],
                 "iti_s": float(c["iti_s"]), "bg": float(c["bg"])}
        validate_block(block)
        self.block = {"msg": block, "book": [info], "dim": "noise", "onsets": [], "edges": 0, "armed": False,
                      "ended": False, "run_name": None, "sent": time.time(), "n_cond": 1}
        return block

    def battery_conditions(self, t):
        """(label, stim) pairs of the recorded battery for target t: its preferred stimuli and, if wanted, their
        opposites. Built from the search results (defaults where a dimension was not searched / not clear)."""
        c = self.cfg
        b = t["best"]
        opp = bool(c.get("battery_opposite", True))
        d_spot = max(2.0, c["spot_scale"] * t["diam"])
        con = float(b["contrast"]) or 1.0
        col = b.get("color") or "gray"
        out = [("pref_step", {"kind": "steady", "contrast": con, "tf": 0.0, "color": col, "diam": d_spot,
                              "dur_s": c["step_s"]})]
        if opp:
            out.append(("opp_step", {"kind": "steady", "contrast": -con, "tf": 0.0, "color": col, "diam": d_spot,
                                     "dur_s": c["step_s"]}))
        if float(b.get("tf") or 0) > 0:
            out.append(("pref_flicker", {"kind": "steady", "contrast": abs(con), "tf": float(b["tf"]), "color": col,
                                         "diam": d_spot, "dur_s": c["flicker_s"]}))
        if "color" in t["results"]:
            others = ["blue", "green"] if col == "gray" else [x for x in ("blue", "green") if x != col]
            for oc in (others if opp else []):
                out.append(("%s_step" % oc, {"kind": "steady", "contrast": con, "tf": 0.0, "color": oc,
                                              "diam": d_spot, "dur_s": c["step_s"]}))
        if "direction" in t["results"] or "speed" in t["results"]:
            dm = max(2.0, c["move_scale"] * t["diam"])
            travel = t["diam"] + dm + 2 * float(c["travel_margin"])
            sp = float(b.get("speed") or c["speed0"])
            mv = {"kind": "move", "contrast": con, "color": col, "diam": dm, "speed": sp, "travel": travel}
            out.append(("pref_move", dict(mv, dir=float(b["dir"]))))
            if opp:
                out.append(("null_move", dict(mv, dir=(float(b["dir"]) + 180.0) % 360)))
        if "spatial" in t["results"] and b.get("blob_sigma") is not None:
            size = round(max(6.0, float(c["blob_scale"]) * t["diam"]), 2)
            bl = {"kind": "blobs", "contrast": float(c["blob_contrast"]), "size": size, "size_y": size,
                  "px_deg": float(c["blob_px_deg"]), "hold": int(c["blob_hold"]), "dur_s": float(c["blob_s"])}
            out.append(("pref_blobs", dict(bl, sigma_deg=float(b["blob_sigma"]))))
            sg = [float(x) for x in c["blob_sigmas"]]
            if opp and len(sg) > 1:
                far = max(sg, key=lambda x: abs(math.log(max(x, 0.1)) - math.log(max(float(b["blob_sigma"]), 0.1))))
                out.append(("other_blobs", dict(bl, sigma_deg=far)))
        return out

    def start_battery(self, cfg=None):
        """After a search: play the preferred-stimulus battery (one block, flagged for recording)."""
        if not self.targets:
            return False
        if cfg:
            self.cfg.update(cfg)
        self.cfg["dims"] = list(self.cfg["dims"])
        self.battery_mode = True
        self.dim_i = 0
        self._saved_dims = list(self.cfg["dims"])
        self.cfg["dims"] = ["battery"]
        self.block = None
        self.started = time.time()
        self.state = "ready"
        self.message = "recorded battery: starting"
        for t in self.targets:
            t["data"].pop("battery", None)
            t["results"].pop("battery", None)
        self.version += 1
        return True

    def _plan(self):
        dim = self.dim()
        c = self.cfg
        if dim == "noise" and c.get("noise_field") and self.targets:
            return self._plan_field_noise()
        seed = c.get("seed")
        rng = np.random.default_rng((int(seed) + self.n_blocks) if seed is not None else int(time.time() * 1000) % (2 ** 32))
        per_t = {t["id"]: self._conditions(dim, t) for t in self.targets}
        n_cond = max(len(v) for v in per_t.values())
        reps = 1 if dim == "noise" else (int(c["battery_reps"]) if dim == "battery" else int(c["reps"]))
        orders = {}
        for t in self.targets:
            seq = []
            for _ in range(reps):
                seq.extend(rng.permutation(len(per_t[t["id"]])).tolist())
            orders[t["id"]] = seq
        n_trials = max(len(s) for s in orders.values())
        trials, book = [], []
        self.n_blocks += 1
        for i in range(n_trials):
            cells, info, durs = {}, {}, []
            for ti, t in enumerate(self.targets):
                seq = orders[t["id"]]
                if i >= len(seq):
                    cells[t["id"]] = {"kind": "blank"}
                    continue
                key, st = per_t[t["id"]][seq[i]]
                st = dict(st)
                if st["kind"] in ("noise", "blobs"):
                    st["seed"] = 1000 * self.n_blocks + 17 * ti + 1 + i
                sd = trial_stim_duration(st, c["step_s"])
                st.pop("dur_s", None) if st["kind"] == "move" else None
                cells[t["id"]] = st
                info[t["id"]] = (key, sd, st)
                durs.append(sd)
            dur = math.ceil(1000.0 * (max(durs) if durs else c["step_s"])) / 1000.0
            for tid, st in cells.items():
                st.pop("dur_s", None)
            tr = {"dur_s": dur, "cells": cells}
            if dim == "battery":
                tr["labels"] = {tid: str(v[0]) for tid, v in info.items()}
            trials.append(tr)
            book.append(info)
        block = {"block_id": "B%d_%d" % (int(time.time()) % 100000, self.n_blocks), "name": dim,
                 "targets": [{"id": t["id"], "azi": round(t["azi"], 2), "ele": round(t["ele"], 2),
                              "diam": round(t["diam"], 2)} for t in self.targets],
                 "trials": trials, "iti_s": float(c["iti_s"]), "bg": float(c["bg"])}
        if dim == "battery":
            block["record"] = True
        validate_block(block)
        self.block = {"msg": block, "book": book, "dim": dim, "onsets": [], "edges": 0, "armed": False,
                      "ended": False, "run_name": None, "sent": time.time(), "n_cond": n_cond}
        return block

    def block_seconds(self):
        if not self.block:
            return 0.0
        m = self.block["msg"]
        return sum(tr["dur_s"] + m["iti_s"] for tr in m["trials"]) + m["iti_s"]

    # ------------------------------------------------------------------ VisRig side
    def run_start(self, msg):
        b = self.block
        if b is None or msg.get("block_id") != b["msg"]["block_id"]:
            return False
        if self.state == "stopped":              # VisRig started it after the user pressed Stop
            return True
        b["armed"] = True
        b["run_name"] = msg.get("run_name")
        if msg.get("fps"):
            self.fps = float(msg["fps"])
        self.state = "playing"
        self.message = "%s: playing %d trials (~%.0f s)" % (DIM_LABEL[b["dim"]], len(b["msg"]["trials"]),
                                                              self.block_seconds())
        self.version += 1
        return True

    def edge(self, t, level):
        b = self.block
        if b is None or not b["armed"] or self.state == "stopped":
            return
        if b["edges"] == 0 and level != 1:
            self.log("⚠ stimulus search: the first TTL edge of the block was falling - wrong TTL line?")
        b["edges"] += 1
        if len(b["onsets"]) < len(b["msg"]["trials"]):
            b["onsets"].append(float(t))
            self.version += 1

    def run_end(self, msg):
        b = self.block
        if b is None or msg.get("block_id") not in (None, b["msg"]["block_id"]):
            return
        summ = msg.get("summary") or {}
        if self.state == "stopped":              # the block VisRig was playing when Stop was pressed
            self.block = None
            self.version += 1
            return
        if summ.get("aborted"):                  # Stop pressed in VisRig: stop the whole search, not just the block
            self.block = None
            self.stop("stopped in VisRig")
            return
        if not b["armed"]:
            return
        b["armed"] = False
        b["ended"] = True
        exp = ttl_edge_count(len(b["msg"]["trials"]))
        if b["edges"] != exp:
            self.log("⚠ stimulus search block %s: %d TTL edges, %d expected - %s" % (
                b["dim"], b["edges"], exp, "trials after the last edge are lost" if b["edges"] < exp else "extra edges"))
        if summ.get("dropped_frames"):
            self.log("⚠ VisRig dropped %s frames during the block - noise / moving-spot timing may be off" %
                     summ["dropped_frames"])
        self.state = "waiting_data"
        self.version += 1

    def refused(self, msg):
        if self.block and msg.get("block_id") == self.block["msg"]["block_id"]:
            self.stop("stopped: VisRig refused the block (%s)" % msg.get("reason", "?"))

    def keep_from(self):
        b = self.block
        if b is None or not self.active:
            return None
        if b["onsets"]:
            return b["onsets"][0] - self.cfg["base_s"] - 1.0
        return -1.0 if b["armed"] else None

    # ------------------------------------------------------------------ main step
    def tick(self, t_now, spikes, can_send):
        """Called from the core loop. spikes() -> (times s, global channels), sorted."""
        if self.state == "ready":
            ok, why = can_send()
            if not ok:
                if self.message != why:
                    self.message = why
                    self.version += 1
                return
            blk = self._plan()
            self.send(blk)
            self.state = "sent"
            self.message = "%s: block sent to VisRig (%d trials, ~%.0f s)" % (
                DIM_LABEL[self.block["dim"]], len(blk["trials"]), self.block_seconds())
            self.log("→ VisRig: stimulus search block '%s', %d trials, ~%.0f s" % (
                blk["name"], len(blk["trials"]), self.block_seconds()))
            self.version += 1
        elif self.state == "sent":
            if time.time() - self.block["sent"] > 15.0:
                self.stop("stopped: VisRig did not start the block (does this VisRig support the stimulus "
                          "search?)")
        elif self.state == "waiting_data":
            b = self.block
            if not b["onsets"]:
                self._finish_block(t_now, spikes, empty=True)
                return
            last = b["onsets"][-1] + b["msg"]["trials"][len(b["onsets"]) - 1]["dur_s"] + 0.3
            if t_now >= last:
                self._finish_block(t_now, spikes)

    def _finish_block(self, t_now, spikes, empty=False):
        b = self.block
        dim = b["dim"]
        if not empty:
            t, c = spikes()
            self._score_block(b, t, c)
        unresolved = []
        for tg in self.targets:
            r = self._summarise(dim, tg)
            tg["results"][dim] = r
            if not r.get("resolved"):
                unresolved.append(tg["id"])
        reps_done = max((len(v) for tg in self.targets for v in tg["data"].get(dim, {}).get("resp", {}).values()),
                        default=0)
        more = dim not in ("noise", "battery") and unresolved and \
            reps_done + int(self.cfg["reps"]) <= int(self.cfg["max_reps"])
        if more:
            self.log("stimulus search: %s not clear yet for %s - repeating the block" % (
                DIM_LABEL[dim].lower(), ", ".join(unresolved)))
        else:
            for tg in self.targets:
                self._adopt(dim, tg)
            self.log("stimulus search: %s done - %s" % (DIM_LABEL[dim].lower(), "; ".join(
                "%s %s" % (tg["id"], tg["results"][dim].get("text", "")) for tg in self.targets)))
            self.dim_i += 1
        self.block = None
        if self.dim() is None and getattr(self, "battery_mode", False):
            self.cfg["dims"] = self._saved_dims
            self.dim_i = len(self.cfg["dims"])
            self.battery_mode = False
            self.state = "done"
            self.message = "recorded battery done"
            if getattr(self, "on_battery_done", None):
                try:
                    self.on_battery_done()
                except Exception as e:          # saving must never break the search
                    self.log("⚠ could not save the battery results: %s" % e)
            self.log("Recorded battery done:\n" + "\n".join(
                "  %s: %s" % (tg["id"], tg["results"].get("battery", {}).get("text", "")) for tg in self.targets))
            self.version += 1
            return
        if self.dim() is None:
            self.state = "done"
            self.message = "done in %.0f min" % ((time.time() - self.started) / 60.0)
            self.log("Stimulus search done:\n" + "\n".join("  %s: %s" % (tg["id"], self.summary_text(tg))
                                                            for tg in self.targets))
        else:
            self.state = "ready"
        self.version += 1

    # ------------------------------------------------------------------ scoring
    def _score_block(self, b, t, c):
        """Spike counts per trial, per target and per channel of the target (pooled = sum of its channels)."""
        cfg = self.cfg
        base = float(cfg["base_s"])
        lat = float(cfg["lat_s"])
        dim = b["dim"]
        C = int(max(c.max() + 1 if len(c) else 0, max((max(tg["channels"]) + 1 for tg in self.targets
                                                       if tg["channels"]), default=0)))
        for i, on in enumerate(b["onsets"]):
            info = b["book"][i]
            for tg in self.targets:
                if tg["id"] not in info:
                    continue
                key, sd, st = info[tg["id"]]
                chans = np.asarray(tg["channels"], int)
                d = tg["data"].setdefault(dim, {"resp": {}, "f1": {}, "rate": {}, "noise": [],
                                                "resp_ch": {}, "f1_ch": {}})
                if st["kind"] == "noise":
                    i0 = np.searchsorted(t, on, "left")
                    i1 = np.searchsorted(t, on + sd + cfg["noise_lags_s"], "left")
                    m = np.isin(c[i0:i1], chans)
                    d["noise"].append({"t": t[i0:i1][m] - on, "c": c[i0:i1][m], "seed": st["seed"],
                                       "hold": st["hold"], "dur": sd, "n": st["n"], "size": st["size"],
                                       "n_y": st.get("n_y", st["n"]), "size_y": st.get("size_y", st["size"]),
                                       "cx": st.get("cx", tg["azi"]), "cy": st.get("cy", tg["ele"])})
                    continue
                a0, a1 = on + lat, on + lat + sd
                cs = c[np.searchsorted(t, a0):np.searchsorted(t, a1)]
                cb = c[np.searchsorted(t, on - base):np.searchsorted(t, on)]
                n_stim = np.bincount(cs, minlength=C)[chans] if len(chans) else np.zeros(0)
                n_base = np.bincount(cb, minlength=C)[chans] if len(chans) else np.zeros(0)
                r_ch = n_stim / sd - n_base / base
                d["resp_ch"].setdefault(key, []).append(r_ch)
                d["resp"].setdefault(key, []).append(float(r_ch.sum()))
                d["rate"].setdefault(key, []).append(float(n_stim.sum() / sd))
                if st["kind"] == "steady" and float(st.get("tf", 0)) > 0:
                    i0, i1 = np.searchsorted(t, a0), np.searchsorted(t, a1)
                    ts, cc = t[i0:i1] - on, c[i0:i1]
                    f = float(st["tf"])
                    ph = np.exp(2j * np.pi * f * ts)
                    f1_ch = np.array([2.0 * abs(ph[cc == ch].sum()) / sd for ch in chans])
                    d["f1_ch"].setdefault(key, []).append(f1_ch)
                    d["f1"].setdefault(key, []).append(float(f1_ch.sum()))

    def _summarise(self, dim, tg):
        """Pooled result of the target (drives the adaptive choices) + one result per channel."""
        d = tg["data"].get(dim)
        if not d:
            return {"resolved": False, "text": "no data"}
        if dim == "noise":
            out = self._noise_result(d, None)
            units = tg.setdefault("units", {})
            for ci, ch in enumerate(tg["channels"]):
                units.setdefault(str(ch), {})[dim] = self._noise_result(d, ch)
            return out
        out = self._summary(dim, d["resp"], d["f1"])
        units = tg.setdefault("units", {})
        for ci, ch in enumerate(tg["channels"]):
            resp = {k: [float(a[ci]) for a in v] for k, v in d["resp_ch"].items()}
            f1 = {k: [float(a[ci]) for a in v] for k, v in d["f1_ch"].items()}
            units.setdefault(str(ch), {})[dim] = self._summary(dim, resp, f1)
        return out

    def _summary(self, dim, resp, f1):
        """Tuning of one dimension from {condition: [responses per repeat]}."""
        keys = list(resp.keys())
        try:
            keys = sorted(keys)
        except TypeError:
            pass
        mean = np.array([np.mean(resp[k]) for k in keys])
        sem = np.array([np.std(resp[k], ddof=1) / math.sqrt(len(resp[k])) if len(resp[k]) > 1
                        else 0.0 for k in keys])
        p = np.array([_ttest_p(resp[k]) for k in keys])
        sig = p < self.cfg["alpha"] / max(len(keys), 1)
        ib = int(np.argmax(mean))
        out = {"keys": keys, "mean": mean.tolist(), "sem": sem.tolist(), "p": p.tolist(), "sig": sig.tolist(),
               "best": keys[ib], "best_resp": float(mean[ib]), "resolved": bool(np.any(sig & (mean > 0))),
               "n": int(min(len(v) for v in resp.values()))}
        if f1:
            out["f1"] = [float(np.mean(f1.get(k, [0.0]))) for k in keys]
        out["short"] = ""
        if dim == "contrast":
            pos = [(k, m) for k, m in zip(keys, mean) if k > 0]
            neg = [(k, m) for k, m in zip(keys, mean) if k < 0]
            mp = max((m for _, m in pos), default=0.0)
            mn = max((m for _, m in neg), default=0.0)
            sp = any(s and k > 0 and m > 0 for k, m, s in zip(keys, mean, sig))
            sn = any(s and k < 0 and m > 0 for k, m, s in zip(keys, mean, sig))
            pol = "ON-OFF" if sp and sn and min(mp, mn) > 0.4 * max(mp, mn) else ("ON" if mp >= mn else "OFF")
            out["polarity"] = pol if (sp or sn) else "-"
            out["text"] = ("%s, best contrast %+.2f (%+.0f Hz)" % (pol, keys[ib], mean[ib]) if out["resolved"]
                           else "no clear response to steady spots")
            out["short"] = "%s, %+.2f" % (pol, keys[ib]) if out["resolved"] else "not clear"
        elif dim == "tf":
            out["text"] = ("best %.3g Hz (%+.0f Hz)" % (keys[ib], mean[ib]) if out["resolved"]
                           else "no clear flicker preference")
            out["short"] = "%.3g Hz" % keys[ib] if out["resolved"] else "not clear"
        elif dim == "color":
            mb = float(mean[keys.index("blue")]) if "blue" in keys else 0.0
            mg = float(mean[keys.index("green")]) if "green" in keys else 0.0
            den = abs(mb) + abs(mg)
            out["index"] = (mg - mb) / den if den > 0 else 0.0
            out["text"] = ("%s (green-blue index %+.2f)" % (keys[ib], out["index"]) if out["resolved"]
                           else "no clear colour response")
            out["short"] = "%s, %+.2f" % (keys[ib], out["index"]) if out["resolved"] else "not clear"
        elif dim == "direction":
            th = np.radians(np.asarray(keys, float))
            r = np.maximum(mean, 0)
            s = r.sum()
            v = np.sum(r * np.exp(1j * th))
            v2 = np.sum(r * np.exp(2j * th))
            out["dsi"] = float(abs(v) / s) if s > 0 else 0.0
            out["osi"] = float(abs(v2) / s) if s > 0 else 0.0
            out["vector_dir"] = float(np.degrees(np.angle(v)) % 360) if s > 0 else float("nan")
            if out["dsi"] >= 0.2:            # direction-selective: the vector average is more robust than the max
                kk = np.asarray(keys, float)
                j = int(np.argmin(np.abs((kk - out["vector_dir"] + 180) % 360 - 180)))
                ib = j
                out["best"] = keys[j]
                out["best_resp"] = float(mean[j])
            out["text"] = ("best %.0f° (DSI %.2f, OSI %.2f)" % (keys[ib], out["dsi"], out["osi"]) if out["resolved"]
                           else "no clear response to moving spots")
            out["short"] = "%.0f°, DSI %.2f" % (keys[ib], out["dsi"]) if out["resolved"] else "not clear"
        elif dim == "speed":
            out["text"] = ("best %.0f °/s (%+.0f Hz)" % (keys[ib], mean[ib]) if out["resolved"]
                           else "no clear speed preference")
            out["short"] = "%.0f °/s" % keys[ib] if out["resolved"] else "not clear"
        elif dim == "spatial":
            out["text"] = ("best blob size σ %.3g° (%+.0f Hz)" % (keys[ib], mean[ib]) if out["resolved"]
                           else "no clear response to the blob noise")
            out["short"] = "σ %.3g°" % keys[ib] if out["resolved"] else "not clear"
        elif dim == "battery":
            out["text"] = ", ".join("%s %+.0f Hz%s" % (k, m, "*" if sg else "") for k, m, sg in zip(keys, mean, sig))
            out["short"] = "%d conditions" % len(keys)
        return out

    def _noise_result(self, d, ch=None):
        """Spike-triggered average of the checker noise, STA[lag, row, col], for one channel (ch) or all the
        target's channels (ch None). Temporal kernel at the strongest checker, spatial map at the strongest
        lag; z-scores from the +-1 noise variance."""
        cfg = self.cfg
        if not d["noise"]:
            return {"resolved": False, "text": "no noise played"}
        tr0 = d["noise"][0]
        hold = int(tr0["hold"])
        nx, ny = int(tr0["n"]), int(tr0["n_y"])
        sx, sy = float(tr0["size"]), float(tr0["size_y"])
        dt = hold / self.fps
        n_lag = int(round(cfg["noise_lags_s"] / dt)) + 1
        shifts = (0.0, 0.17, 0.31, 0.46, 0.58, 0.73, 0.86)       # 0 = real; the rest = null (spikes shifted)
        sums = np.zeros((len(shifts), n_lag, ny, nx))
        mu = np.zeros((ny, nx))
        n_spk = 0
        n_fr = 0
        for tr in d["noise"]:
            n_up = noise_updates({"hold": tr["hold"]}, tr["dur"], self.fps)
            fr = noise_frames(tr["seed"], n_up, nx, ny).astype(np.float32)
            mu += fr.sum(axis=0)
            n_fr += n_up
            ts = np.asarray(tr["t"])
            if ch is not None:
                ts = ts[np.asarray(tr["c"]) == ch]
            ts = ts[(ts >= 0) & (ts < tr["dur"] + cfg["noise_lags_s"])]
            for si, f in enumerate(shifts):
                tsh = ts if f == 0 else (ts + f * tr["dur"]) % tr["dur"]
                for L in range(n_lag):
                    k = np.floor((tsh - L * dt) / dt).astype(int)
                    k = k[(k >= 0) & (k < n_up)]
                    if len(k):
                        sums[si, L] += fr[k].sum(axis=0)
                    if si == 0 and L == 0:
                        n_spk += len(k)
        if n_spk < 20:
            return {"resolved": False, "text": "too few spikes during the noise (%d)" % n_spk, "short": "none"}
        sta_all = sums / n_spk - (mu / max(n_fr, 1))[None, None]   # minus the mean stimulus of each checker
        sta = sta_all[0]
        # null spread per lag from the shifted spikes: keeps the spike train's bursts and the finite noise length
        sd = sta_all[1:].reshape(len(shifts) - 1, n_lag, -1).std(axis=(0, 2))
        sd = np.maximum(sd, 1e-9)
        z = sta / sd[:, None, None]
        lags = ((np.arange(n_lag) + 0.5) * dt)
        win = (lags >= 0.02) & (lags <= 0.25)              # plausible latencies
        if not np.any(win):
            win[:] = True
        zw = np.where(win[:, None, None], np.abs(z), -1.0)
        L, i, j = np.unravel_index(int(np.argmax(zw)), zw.shape)
        zpk = float(z[L, i, j])
        # Bonferroni over checkers x latencies (two-sided, alpha 0.05): ~4.1 for 20 x 9, ~4.8 for 64 x 64
        n_tests = max(nx * ny * int(win.sum()), 1)
        try:
            from scipy.stats import norm
            thr = float(norm.isf(0.025 / n_tests))
        except Exception:
            thr = float(np.sqrt(2 * np.log(n_tests / 0.05)))
        thr = max(thr, 4.0)
        cx0, cy0 = float(tr0.get("cx", 0.0)), float(tr0.get("cy", 0.0))
        out = {"lags": lags.tolist(), "kernel_z": z[:, i, j].tolist(), "map_z": z[L].tolist(),
               "peak": {"lag": float(lags[L]), "z": zpk, "row": int(i), "col": int(j),
                        "sign": "ON" if zpk > 0 else "OFF"},
               "n_spikes": n_spk, "size": sx, "size_y": sy, "n": nx, "n_y": ny, "centre": [cx0, cy0], "thr": thr}
        out["resolved"] = abs(zpk) >= thr
        if out["resolved"]:
            m = np.asarray(z[L]) * np.sign(zpk)
            cwx, cwy = sx / nx, sy / ny
            yy, xx = np.mgrid[0:ny, 0:nx]
            # centroid of the checkers clearly in the RF (same polarity), only around the peak: in a big field,
            # chance checkers elsewhere would pull a global centroid towards the field centre
            rad = max(2.0, 1.0 / max(float(cfg.get("noise_checker_frac", 0.25)), 0.05) * 0.75)
            near = np.hypot(xx - j, yy - i) <= rad
            w = np.where(near, np.clip(m - 2.0, 0, None), 0.0)
            if w.sum() > 0:
                cx = float((w * xx).sum() / w.sum())
                cy = float((w * yy).sum() / w.sum())
            else:
                cx, cy = float(j), float(i)
            off = [(cx - (nx - 1) / 2) * cwx, -(cy - (ny - 1) / 2) * cwy]
            out["offset_deg"] = off
            out["rf_centre"] = [cx0 + off[0], cy0 + off[1]]
            out["area_deg2"] = float(np.count_nonzero((m > 3.0) & near) * cwx * cwy)
            out["text"] = "%s, kernel peak %.0f ms, RF centre azi %.1f ele %.1f" % (
                out["peak"]["sign"], 1000 * out["peak"]["lag"], out["rf_centre"][0], out["rf_centre"][1])
            out["short"] = "%s %.0f ms" % (out["peak"]["sign"], 1000 * out["peak"]["lag"])
        else:
            out["text"] = "no significant spike-triggered average (ON-OFF cells need not show one)"
            out["short"] = "none"
        return out

    def _adopt(self, dim, tg):
        r = tg["results"].get(dim, {})
        b = tg["best"]
        if not r.get("resolved"):
            return
        if dim == "contrast":
            b["contrast"] = float(r["best"])
        elif dim == "tf":
            b["tf"] = float(r["best"])
        elif dim == "color":
            b["color"] = r["best"]
        elif dim == "direction":
            b["dir"] = float(r["best"])
        elif dim == "speed":
            b["speed"] = float(r["best"])
        elif dim == "spatial":
            b["blob_sigma"] = float(r["best"])

    def summary_text(self, tg):
        parts = []
        for dim in self.cfg["dims"]:
            r = tg["results"].get(dim)
            if r:
                parts.append("%s: %s" % (DIM_LABEL[dim].lower(), r.get("text", "")))
        return "; ".join(parts) if parts else "-"

    # ------------------------------------------------------------------ GUI
    def snapshot(self):
        b = self.block
        prog = None
        if b is not None:
            prog = {"dim": b["dim"], "trials": len(b["msg"]["trials"]), "done": len(b["onsets"]),
                    "seconds": self.block_seconds()}
        return {"state": self.state, "message": self.message, "dims": list(self.cfg["dims"]), "dim_i": self.dim_i,
                "round": self.round, "battery": bool(getattr(self, "battery_mode", False)),
                "targets": [{k: tg.get(k) for k in ("id", "channels", "azi", "ele", "diam", "rf_pol", "best",
                                                     "results", "units")}
                            for tg in self.targets],
                "progress": prog, "version": self.version, "cfg": dict(self.cfg)}


def estimate_seconds(cfg, rf_diam=10.0):
    """Rough length of a full search (one block per dimension, no repeated blocks)."""
    c = dict(DEFAULT_CFG)
    c.update(cfg or {})
    iti = float(c["iti_s"])
    reps = int(c["reps"])
    dm = max(2.0, c["move_scale"] * rf_diam)
    travel = rf_diam + dm + 2 * float(c["travel_margin"])
    tot = 0.0
    for d in c["dims"]:
        if d == "contrast":
            tot += 2 * len(c["contrasts"]) * reps * (c["step_s"] + iti)
        elif d == "tf":
            tot += len(c["tfs"]) * reps * (c["flicker_s"] + iti)
        elif d == "color":
            tot += len(c["colors"]) * reps * (max(c["step_s"], c["flicker_s"]) + iti)
        elif d == "direction":
            tot += int(c["n_dirs"]) * reps * (travel / float(c["speed0"]) + iti)
        elif d == "speed":
            tot += sum(reps * (travel / float(v) + iti) for v in c["speeds"])
        elif d == "spatial":
            tot += len(c["blob_sigmas"]) * reps * (c["blob_s"] + iti)
        elif d == "noise":
            tot += c["noise_s"] + 2 * iti
    return tot

