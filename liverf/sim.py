"""Simulator: a fake Open Ephys (ZMQ Interface) and a fake VisRig, with synthetic SC neurons that
have real receptive fields and respond to the actual sparse-noise frames. It lets the whole LiveRF
path - ZMQ parsing, TTL counting, the VisRig link, the maps and the 'Centre stimuli here' button -
be tested at a desk with no rig.

    python live_rf.py --sim          # simulator in this terminal; start LiveRF normally and connect
    python -m liverf.sim --frames my_frames.npy --probes 2

The fake Open Ephys sends exactly what the zmq-interface plugin sends (EVENT envelope, JSON header,
spike waveform / TTL payload), on Data Port 5556 (+2 per extra probe), and answers heartbeats on the
listening port. The TTL goes out on the first probe's stream, line `ttl_line`.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import threading
import time

import numpy as np

from .link import LIVERF_PORT, VISRIG_PORT, Link, frame_crc
from .probe import default_layout
from .probe_protocol import PROBE_CAP
from .stimulus import ScreenGeometry


# ---------------------------------------------------------------------- frames
def make_sparse_stack(path, n_frames=600, h=90, w=160, seed=1, n_obj=(2, 6), size_px=(4, 12)):
    """Sparse objects: grey frames with a few black and white squares (values -1..1), like
    VisRig's sparse_object_frames.npy but small (it is stretched to the screen anyway)."""
    rng = np.random.default_rng(seed)
    a = np.zeros((n_frames, h, w), np.float32)
    for k in range(n_frames):
        for _ in range(rng.integers(n_obj[0], n_obj[1] + 1)):
            s = int(rng.integers(size_px[0], size_px[1] + 1))
            y = int(rng.integers(0, h - s + 1))
            x = int(rng.integers(0, w - s + 1))
            a[k, y:y + s, x:x + s] = 1.0 if rng.random() < 0.5 else -1.0
    np.save(path, a)
    return path


# ---------------------------------------------------------------------- neurons
class Population:
    """Synthetic units on one or more probes. Each unit has a Gaussian RF (deg), an ON / OFF / ON-OFF
    type, a latency, and shows up on its main channel and (sometimes) a neighbour."""

    def __init__(self, layouts, geom, seed=2, sc_top_um=1150.0, sc_bottom_um=250.0, rf_mode="scatter",
                 rf_table=None):
        rng = np.random.default_rng(seed)
        self.geom = geom
        self.units = []
        if rf_table:
            self._from_table(layouts, rf_table, rng)
        elif rf_mode == "band":
            self._band(layouts, rng)
        for p, lay in enumerate(layouts if rf_mode == "scatter" and not rf_table else []):
            az0 = 25.0 + 30.0 * p                      # second probe sees another part of the field
            for c in range(0, lay.n, 3):
                y = lay.y[c]
                if not (sc_bottom_um <= y <= sc_top_um):
                    continue
                kind = rng.choice(["ON", "OFF", "ONOFF"], p=[0.35, 0.4, 0.25])
                u = {"probe": p, "ch": c,
                     "az": az0 + 9.0 * lay.shank[c] + rng.normal(0, 2.5),
                     "el": 8.0 - 0.012 * (y - 700.0) + rng.normal(0, 2.5),
                     "sig": rng.uniform(3.0, 6.0), "kind": kind,
                     "gain": rng.uniform(60.0, 140.0), "base": rng.uniform(2.0, 8.0),
                     "lat": rng.uniform(0.045, 0.08)}
                nb = c + (2 if c + 2 < lay.n else -2)
                u["nb"] = nb if lay.shank[nb] == lay.shank[c] else c
                self.units.append(u)
        self.n_ch = [lay.n for lay in layouts]
        self.rng = np.random.default_rng(seed + 1)
        add_tuning(self.units, seed + 100)

    @staticmethod
    def _unit(rng, p, c, lay, az, el, sig, kind=None):
        kind = kind or rng.choice(["ON", "OFF", "ONOFF"], p=[0.35, 0.4, 0.25])
        u = {"probe": p, "ch": int(c), "az": float(az), "el": float(el), "sig": float(sig), "kind": str(kind),
             "gain": rng.uniform(60.0, 140.0), "base": rng.uniform(2.0, 8.0), "lat": rng.uniform(0.045, 0.08)}
        nb = c + (2 if c + 2 < lay.n else -2)
        u["nb"] = int(nb) if lay.shank[nb] == lay.shank[c] else int(c)
        return u

    def _band(self, layouts, rng, top_um=2800.0, bottom_um=300.0, az_deep=-55.0, az_top=48.0, diam=10.6):
        """SC-like band (as in a long single-shank recording through the SC): every 2nd site between bottom_um and
        top_um carries a unit, azimuth runs with depth from az_deep to az_top, elevation follows a shallow arc,
        RFs ~diam deg FWHM, elevation -15 to -38 deg as in a typical recording. Further shanks / probes are shifted in
        azimuth."""
        for p, lay in enumerate(layouts):
            idx = [c for c in range(0, lay.n, 2) if bottom_um <= lay.y[c] <= top_um]
            for c in idx:
                f = (lay.y[c] - bottom_um) / (top_um - bottom_um)
                az = az_deep + f * (az_top - az_deep) + 9.0 * lay.shank[c] + 30.0 * p + rng.normal(0, 2.0)
                a0 = az - 9.0 * lay.shank[c] - 30.0 * p          # the band curve of a typical recording
                el = -22.0 + 8.0 * math.sin(a0 / 30.0) - 0.1 * max(a0 - 10.0, 0.0) + rng.normal(0, 2.5)
                d = float(np.clip(diam * np.exp(rng.normal(0, 0.15)), 7.0, 17.0))
                self.units.append(self._unit(rng, p, c, lay, az, el, d / 2.355))

    def _from_table(self, layouts, table, rng):
        """Units from an RF table: rows with azi, ele, diam (FWHM deg) and optionally depth (um from the tip, the
        site nearest it is used), channel, probe, kind (ON / OFF / ONOFF). Without depth / channel the rows are
        spread over the probe in order."""
        used = set()
        for i, r in enumerate(table):
            p = int(float(r.get("probe", 0) or 0)) % len(layouts)
            lay = layouts[p]
            if r.get("channel") not in (None, ""):
                c = int(float(r["channel"])) % lay.n
            elif r.get("depth") not in (None, ""):
                d = np.abs(lay.y - float(r["depth"]))
                order = np.argsort(d, kind="stable")
                c = int(next((k for k in order if (p, int(k)) not in used), order[0]))
            else:
                c = int(round(i * (lay.n - 1) / max(len(table) - 1, 1)))
            used.add((p, c))
            kind = str(r.get("kind") or r.get("polarity") or "").upper().replace("-", "").replace("_", "") or None
            if kind not in (None, "ON", "OFF", "ONOFF"):
                kind = None
            self.units.append(self._unit(rng, p, c, lay, float(r["azi"]), float(r["ele"]),
                                         max(float(r.get("diam") or 10.0), 1.0) / 2.355, kind))

    def drives(self, frames, image_w, image_h, gaze=None):
        """ON / OFF drive (n_units, n_frames) of every unit for a (n, h, w) stack shown on an image of
        image_w x image_h px centred on the screen. With gaze (n, 2) deg the eye looked that far from the
        reference position during each frame: RFs are fixed on the retina, so they move on the screen."""
        n, fh, fw = frames.shape
        if gaze is not None:
            on = np.zeros((len(self.units), n))
            off = np.zeros((len(self.units), n))
            for g in np.unique(np.round(gaze, 1), axis=0):
                m = np.all(np.isclose(np.round(gaze, 1), g), axis=1)
                d1, d2 = self._drives(frames[m], image_w, image_h, g)
                on[:, m], off[:, m] = d1, d2
            return on, off
        return self._drives(frames, image_w, image_h, (0.0, 0.0))

    def _drives(self, frames, image_w, image_h, gaze):
        n, fh, fw = frames.shape
        xs = ((np.arange(fw) + 0.5) / fw - 0.5) * image_w
        ys = (0.5 - (np.arange(fh) + 0.5) / fh) * image_h
        X, Y = np.meshgrid(xs, ys)
        ax, ay = self.geom.px_to_deg(X, Y)
        on = np.maximum(frames, 0).reshape(n, -1)
        off = np.maximum(-frames, 0).reshape(n, -1)
        gx, gy = float(gaze[0]), float(gaze[1])
        rf = np.stack([np.exp(-((ax - u["az"] - gx) ** 2 + (ay - u["el"] - gy) ** 2) / (2 * u["sig"] ** 2)).ravel()
                       for u in self.units])                     # units x pixels
        rf /= rf.sum(axis=1, keepdims=True)
        d_on = rf @ on.T
        d_off = rf @ off.T
        # normalise so a stimulus covering the RF centre gives ~1
        return d_on / 0.6, d_off / 0.6


def make_gaze(n, seed=7, every=(1.5, 5.0), sd=(7.0, 3.0), frame_dur=0.1):
    """Eye position per frame (deg): fixations broken by saccades every 1.5-5 s (horizontal larger)."""
    rng = np.random.default_rng(seed)
    g = np.zeros((n, 2))
    cur = np.zeros(2)
    k = 0
    while k < n:
        m = int(rng.uniform(*every) / frame_dur)
        g[k:k + m] = cur
        k += m
        cur = np.clip(rng.normal(0, sd), -15, 15) * np.array([1, 1])
    return g


class World:
    """Time-stepped source of spikes and TTL edges in Open Ephys sample numbers."""

    def __init__(self, pop, fs=30000.0, noise_hz=3.0):
        self.pop = pop
        self.fs = fs
        self.noise_hz = noise_hz
        self.lock = threading.Lock()
        self.sched = None          # dict(onsets s, frame idx, d_on, d_off, dur)
        self.ttl_queue = []        # (t, level)
        self.extra = []            # stimulus-search trials: dict(t0, dt, rates (n_units, n_bins))

    def schedule_rfm(self, t0, frames, image_w, image_h, hold, fps, n_repeats, gaze=None, now_fn=None):
        """now_fn: the clock; the run then never starts in the past (working out the drives takes a
        moment, and an analog TTL trace that has already been sent cannot get an edge afterwards)."""
        n = frames.shape[0]
        dur = hold / fps
        k = np.arange(n * n_repeats)
        if gaze is None:
            d_on, d_off = self.pop.drives(frames, image_w, image_h)
            idx = k % n
        else:                                   # one drive per presented frame (the eye moves)
            d_on, d_off = self.pop.drives(frames[k % n], image_w, image_h, gaze)
            idx = k
        if now_fn is not None:
            t0 = max(t0, now_fn() + 0.3)
        onsets = t0 + k * dur
        with self.lock:
            self.sched = {"onsets": onsets, "frame": idx, "d_on": d_on, "d_off": d_off, "dur": dur,
                          "end": onsets[-1] + dur}
            # TTL high on even frames (as VisRig), an edge only where the level changes, low at the end
            prev = 0
            for j, t in enumerate(onsets):
                lv = 1 if (k[j] % n) % 2 == 0 else 0
                if lv != prev:
                    self.ttl_queue.append((t, lv))
                prev = lv
            if prev:
                self.ttl_queue.append((onsets[-1] + dur, 0))
        return onsets[-1] + dur

    def step(self, t0, t1, dt=0.001):
        """Spikes (probe, sample, channel) and TTLs (sample, level) in [t0, t1)."""
        tb = np.arange(t0, t1, dt)
        nb = len(tb)
        out = []
        units = self.pop.units
        rng = self.pop.rng
        with self.lock:
            sch = self.sched
            ttl = [(t, lv) for t, lv in self.ttl_queue if t < t1]
            self.ttl_queue = [(t, lv) for t, lv in self.ttl_queue if t >= t1]
            ext = [e for e in self.extra if e["t0"] < t1 and e["t1"] > t0]
            self.extra = [e for e in self.extra if e["t1"] > t0]
        for ui, u in enumerate(units):
            rate = np.full(nb, u["base"])
            if sch is not None:
                ts = tb - u["lat"]
                idx = np.searchsorted(sch["onsets"], ts, "right") - 1
                ok = (idx >= 0) & (ts < sch["end"])
                if np.any(ok):
                    fr = sch["frame"][idx[ok]]
                    don = sch["d_on"][ui, fr]
                    doff = sch["d_off"][ui, fr]
                    if u["kind"] == "ON":
                        drv = don - 0.3 * doff
                    elif u["kind"] == "OFF":
                        drv = doff - 0.3 * don
                    else:
                        drv = 0.8 * (don + doff)
                    # transient: strongest just after each frame change
                    phase = ts[ok] - sch["onsets"][idx[ok]]
                    trans = 0.4 + 1.2 * np.exp(-phase / 0.04)
                    rate[ok] += u["gain"] * np.maximum(drv, 0) * trans
            for e in ext:
                k = np.floor((tb - e["t0"]) / e["dt"]).astype(np.int64)
                ok = (k >= 0) & (k < e["rates"].shape[1])
                if np.any(ok):
                    rate[ok] += e["rates"][ui, k[ok]]
            nspk = rng.poisson(np.maximum(rate, 0.0) * dt)
            hit = np.nonzero(nspk)[0]
            for i in hit:
                s = int((tb[i] + rng.uniform(0, dt)) * self.fs)
                out.append((u["probe"], s, u["ch"]))
                if rng.random() < 0.5:
                    out.append((u["probe"], s + int(rng.integers(0, 4)), u["nb"]))
        # background noise on every channel
        for p, n in enumerate(self.pop.n_ch):
            m = rng.poisson(self.noise_hz * n * (t1 - t0))
            for s, c in zip(rng.uniform(t0, t1, m), rng.integers(0, n, m)):
                out.append((p, int(s * self.fs), int(c)))
        out.sort(key=lambda r: r[1])
        return out, [(int(t * self.fs), lv) for t, lv in ttl]


# ---------------------------------------------------------------------- stimulus-search responses
def add_tuning(units, seed):
    """Ground-truth tuning of every synthetic unit for the stimulus search: contrast response
    (Naka-Rushton), preferred temporal frequency, blue / green weights (some colour-opponent), direction
    and speed preference, and a biphasic temporal kernel for the noise."""
    rng = np.random.default_rng(seed)
    for u in units:
        u["c50"] = float(rng.uniform(0.15, 0.45))
        u["tf_pref"] = float(2 ** rng.uniform(0.0, 3.5))             # 1-11 Hz
        g = float(rng.uniform(0.15, 0.9))
        u["w_green"] = g
        u["w_blue"] = -(1 - g) if rng.random() < 0.15 else (1 - g)   # 15 % blue-green opponent
        u["ds"] = bool(rng.random() < 0.45)
        u["dir_pref"] = float(rng.uniform(0, 360))
        u["dsi_true"] = 0.7 if u["ds"] else 0.08
        u["speed_pref"] = float(2 ** rng.uniform(math.log2(10), math.log2(120)))
        u["tau"] = float(rng.uniform(0.04, 0.09))                     # kernel peak latency
        u["surr_w"] = float(rng.uniform(0.3, 1.0))                    # surround strength (blob size tuning)
        u["surr_k"] = float(rng.uniform(1.6, 3.0))                     # surround / centre size
        u["c_frac"] = float(np.exp(rng.uniform(np.log(0.1), np.log(1.0))))                    # centre sigma = this x RF sigma


_BLOB_CACHE = {}


def _blob_cached(seed, k, nx, ny, sigma_px):
    from .probe_protocol import blob_image
    key = (int(seed), int(k), int(nx), int(ny), round(float(sigma_px), 4))
    im = _BLOB_CACHE.get(key)
    if im is None:
        if len(_BLOB_CACHE) > 4000:
            _BLOB_CACHE.clear()
        im = _BLOB_CACHE[key] = blob_image(seed, k, nx, ny, sigma_px)
    return im


def blob_filter(u, stim, centre):
    """Difference-of-Gaussians weights of unit u on the pixels of a blobs patch, (ny, nx); the response to an
    image is (w * image).sum(). Centre sigma c_frac x RF sigma, surround surr_k x larger with weight surr_w:
    small blobs average out in the centre, large ones fill the surround too, so each unit prefers a size."""
    from .probe_protocol import blob_grid
    nx, ny = blob_grid(stim)
    px = float(stim.get("px_deg", 0.5))
    xs = centre[0] + (np.arange(nx) - (nx - 1) / 2) * px
    ys = centre[1] - (np.arange(ny) - (ny - 1) / 2) * px
    X, Y = np.meshgrid(xs, ys)
    d2 = (X - u["az"]) ** 2 + (Y - u["el"]) ** 2
    sc = max(u["sig"] * u.get("c_frac", 0.4), 0.3)
    ss = sc * u.get("surr_k", 2.2)
    cen = np.exp(-d2 / (2 * sc ** 2)) / (2 * np.pi * sc ** 2)
    sur = np.exp(-d2 / (2 * ss ** 2)) / (2 * np.pi * ss ** 2)
    return (cen - u.get("surr_w", 0.6) * sur) * px * px


def _color_w(u, color):
    """Weight of a spot colour for unit u: grey drives both cone inputs (opponent inputs cancel)."""
    if color == "green":
        return u["w_green"]
    if color == "blue":
        return u["w_blue"]
    return u["w_green"] + u["w_blue"]


def _nr(x, c50, n=2.0):
    x = np.maximum(x, 0.0)
    return x ** n / (x ** n + c50 ** n)


def _pol_drive(u, x):
    """Polarity-specific drive from a signed (blue/green-weighted) contrast signal x."""
    if u["kind"] == "ON":
        return np.maximum(x, 0) - 0.15 * np.maximum(-x, 0)
    if u["kind"] == "OFF":
        return np.maximum(-x, 0) - 0.15 * np.maximum(x, 0)
    return 0.8 * np.abs(x)


def stim_rates(u, stim, centre, dur, fps=60.0, dt=0.005):
    """Extra firing rate (Hz) of unit u over a trial (bins of dt) for one target's stimulus."""
    from .probe_protocol import noise_sequence, noise_updates
    nb = int(math.ceil(dur / dt))
    tt = np.arange(nb) * dt
    kind = stim.get("kind")
    if kind in (None, "blank"):
        return np.zeros(nb)
    r_spot = float(stim.get("diam", 5.0)) / 2.0
    sig = u["sig"]
    lat = u["lat"]
    amp = u["gain"] * 0.6
    if kind == "steady":
        dist = math.hypot(u["az"] - centre[0], u["el"] - centre[1])
        cov = math.exp(-dist ** 2 / (2 * (sig ** 2 + r_spot ** 2))) * (1 - math.exp(-r_spot ** 2 / (2 * sig ** 2)))
        if cov < 0.02:
            return np.zeros(nb)
    if kind == "steady":
        w = _color_w(u, stim["color"])
        c = float(stim["contrast"])
        f = float(stim.get("tf", 0.0))
        ts = tt - lat
        on = ts >= 0
        if f > 0:
            x = c * w * np.sin(2 * np.pi * f * ts)
            tf_gain = math.exp(-(math.log2(f / u["tf_pref"])) ** 2 / 2.0)
            drv = _nr(np.abs(_pol_drive(u, x)), u["c50"]) * np.sign(_pol_drive(u, x)) * tf_gain * 1.6
        else:
            pd = _pol_drive(u, np.full(nb, c * w))
            drv = _nr(np.abs(pd), u["c50"]) * np.sign(pd) * (0.4 + 1.2 * np.exp(-np.maximum(ts, 0) / 0.08))
        return np.where(on, amp * cov * drv, 0.0).clip(-u["base"], None)
    if kind == "move":
        a = math.radians(float(stim["dir"]))
        ts = tt - lat
        pos = -float(stim["travel"]) / 2 + float(stim["speed"]) * ts
        x = centre[0] + pos * math.cos(a)
        y = centre[1] + pos * math.sin(a)
        d2 = (x - u["az"]) ** 2 + (y - u["el"]) ** 2
        space = np.exp(-d2 / (2 * (sig ** 2 + r_spot ** 2)))
        w = _color_w(u, stim["color"])
        c = float(stim["contrast"]) * w
        pd = float(_pol_drive(u, np.array([c]))[0])
        dirt = (1 - u["dsi_true"]) + u["dsi_true"] * math.exp(2.0 * (math.cos(a - math.radians(u["dir_pref"])) - 1))
        spd = math.exp(-(math.log2(float(stim["speed"]) / u["speed_pref"])) ** 2 / (2 * 1.1 ** 2))
        r = amp * 1.8 * _nr(abs(pd), u["c50"]) * np.sign(pd) * dirt * spd * space
        return np.where(ts >= 0, r, 0.0).clip(-u["base"], None)
    if kind == "blobs":
        w = blob_filter(u, stim, centre)
        if np.abs(w).sum() < 0.05:
            return np.zeros(nb)
        hold = max(int(stim.get("hold", 8)), 1)
        ud = hold / fps
        n_up = int(math.ceil(dur / ud)) + 1
        from .probe_protocol import blob_grid
        nx, ny = blob_grid(stim)
        sp = float(stim["sigma_deg"]) / max(float(stim.get("px_deg", 0.5)), 0.05)
        x = np.array([(w * _blob_cached(int(stim["seed"]), k, nx, ny, sp)).sum() for k in range(n_up)])
        x *= float(stim["contrast"]) * (u["w_green"] + u["w_blue"]) * 2.5
        ts = tt - lat
        k = np.clip((np.maximum(ts, 0) / ud).astype(int), 0, n_up - 1)
        since = np.maximum(ts, 0) - k * ud
        pd = _pol_drive(u, x[k])
        drv = _nr(np.abs(pd), u["c50"]) * np.sign(pd) * (0.5 + 1.0 * np.exp(-since / 0.06))
        return np.where(ts >= 0, amp * 1.4 * drv, 0.0).clip(-u["base"], None)
    if kind == "noise":
        from .probe_protocol import noise_frames
        hold = max(int(stim.get("hold", 4)), 1)
        ud = hold / fps
        n_up = noise_updates(stim, dur, fps)
        n = int(stim["n"])
        ny = int(stim.get("n_y", n))
        cwx = float(stim["size"]) / n
        cwy = float(stim.get("size_y", stim["size"])) / ny
        cx = centre[0] + (np.arange(n) - (n - 1) / 2) * cwx               # column azimuths
        cy = centre[1] - (np.arange(ny) - (ny - 1) / 2) * cwy             # row elevations (row 0 = top)
        X, Y = np.meshgrid(cx, cy)
        w = np.exp(-((X - u["az"]) ** 2 + (Y - u["el"]) ** 2) / (2 * sig ** 2))
        if w.max() < 0.05:
            return np.zeros(nb)
        w = w / max(w.sum(), 1e-9) * min(1.0, w.sum() / 4.0)               # partial cover = weaker drive
        fr = noise_frames(int(stim["seed"]), n_up, n, ny).astype(float) * float(stim["contrast"])
        x = (fr * w[None]).sum(axis=(1, 2)) * (u["w_green"] + u["w_blue"])
        kl = np.arange(int(0.4 / ud) + 1) * ud
        tau = u["tau"]
        ker = (kl / tau) * np.exp(1 - kl / tau) - 0.35 * (kl / (2 * tau)) * np.exp(1 - kl / (2 * tau))
        filt = np.convolve(x, ker)[:n_up] / max(np.abs(ker).sum(), 1e-9) * 4.0
        k = np.minimum((tt / ud).astype(int), n_up - 1)
        drv = _pol_drive(u, filt[k])
        return (amp * 1.5 * np.maximum(drv, 0)).clip(0, None)
    return np.zeros(nb)


def schedule_probe_block(world, block, t_start, fps=60.0, dt=0.005):
    """Put a probe_block into the World: rates for every trial and the TTL toggles. Returns the end time."""
    tg = {str(t["id"]): t for t in block["targets"]}
    iti = float(block.get("iti_s", 1.0))
    t = t_start + iti
    level = 0
    with world.lock:
        for tr in block["trials"]:
            dur = float(tr["dur_s"])
            rates = np.zeros((len(world.pop.units), int(math.ceil(dur / dt))))
            for tid, st in tr["cells"].items():
                c = (float(tg[str(tid)]["azi"]), float(tg[str(tid)]["ele"]))
                for ui, u in enumerate(world.pop.units):
                    rates[ui] += stim_rates(u, st, c, dur, fps, dt)
            world.extra.append({"t0": t, "t1": t + dur + 0.2, "dt": dt, "rates": rates})
            level = 1 - level
            world.ttl_queue.append((t, level))
            t += dur + iti
        if level:
            world.ttl_queue.append((t - iti + 0.05, 0))
    return t


def ground_truth(world, block_target, rf_d=None):
    """Units whose RF centre lies inside a target circle (for tests / the simulator log)."""
    out = []
    for u in world.pop.units:
        if math.hypot(u["az"] - block_target["azi"], u["el"] - block_target["ele"]) <= block_target["diam"] / 2:
            out.append(u)
    return out


# ---------------------------------------------------------------------- fake Open Ephys
class FakeOpenEphys(threading.Thread):
    def __init__(self, world, n_probes, base_port=5556, ttl_line=0, host="127.0.0.1", names="Electrode {n}",
                 adc_port=0, adc_fs=30300.5, adc_ppm=40.0, adc_start_s=0.0, adc_lag_s=0.0, adc_jitter_s=0.0015,
                 screen_delay_s=0.033, digital_ttl=True, probe_data=False, ttl_channel=0, pd_channel=7,
                 probe_data_channels=1):
        """adc_port: also send a OneBox-ADC-like stream (the TTL as a 0.1 / 4.6 V square wave on
        `ttl_channel`, a flickering photodiode on `pd_channel`) with its OWN clock: `adc_fs` Hz off by
        `adc_ppm`, sample 0 `adc_start_s` before the probe's, blocks ending `adc_lag_s` (plus up to
        `adc_jitter_s`) before the probe's block. The light, and with it every spike, then comes
        `screen_delay_s` after the TTL. probe_data: send one probe channel as exact blocks."""
        super().__init__(daemon=True, name="fake-open-ephys")
        import zmq
        self.zmq = zmq
        self.world = world
        self.ttl_line = ttl_line
        self.names = names
        self.ctx = zmq.Context.instance()
        self.pubs, self.reps = [], []
        for p in range(n_probes):
            pub = self.ctx.socket(zmq.PUB)
            pub.setsockopt(zmq.SNDHWM, 200000)
            pub.bind("tcp://%s:%d" % (host, base_port + 2 * p))
            rep = self.ctx.socket(zmq.REP)
            rep.bind("tcp://%s:%d" % (host, base_port + 2 * p + 1))
            self.pubs.append(pub)
            self.reps.append(rep)
        self.adc = None
        if adc_port:
            apub = self.ctx.socket(zmq.PUB)
            apub.bind("tcp://%s:%d" % (host, adc_port))
            arep = self.ctx.socket(zmq.REP)
            arep.bind("tcp://%s:%d" % (host, adc_port + 1))
            self.reps.append(arep)
            self.adc = {"pub": apub, "fs": float(adc_fs), "fs_true": float(adc_fs) * (1.0 + adc_ppm * 1e-6),
                        "start": float(adc_start_s), "lag": float(adc_lag_s), "jit": float(adc_jitter_s),
                        "delay": float(screen_delay_s), "next": None, "et": [], "el": [], "ttl_ch": int(ttl_channel),
                        "pd_ch": int(pd_channel), "rng": np.random.default_rng(11), "held": [], "p_next": None}
        self.digital_ttl = bool(digital_ttl)
        self.probe_data = bool(probe_data)
        self.probe_data_channels = int(probe_data_channels)
        self.stream_names = ["ProbeA", "ProbeB", "ProbeC", "ProbeD"][:n_probes]
        self.t0 = None
        self.stop_flag = False
        self.msg_num = 0
        self.clients = set()

    def now(self):
        return time.perf_counter() - self.t0 if self.t0 is not None else 0.0

    def _send(self, p, envelope, header, payload=None):
        self.msg_num += 1
        header["message_num"] = self.msg_num
        h = json.dumps(header).encode()
        parts = [envelope + b"\0", h] + ([payload] if payload is not None else [])
        (self.adc["pub"] if p == "adc" else self.pubs[p]).send_multipart(parts)

    def adc_to_probe(self, adc_sample):
        """Ground truth: the probe sample number at the moment of an ADC sample."""
        a = self.adc
        return (np.asarray(adc_sample, np.float64) / a["fs_true"] - a["start"]) * self.world.fs

    def _adc_block(self, now, ms):
        a = self.adc
        end = int((now - a["lag"] - a["rng"].uniform(0, a["jit"]) + a["start"]) * a["fs_true"])
        if a["next"] is None:
            a["next"] = max(0, end - 600)
        if end <= a["next"]:
            return
        idx = np.arange(a["next"], end)
        t = idx / a["fs_true"] - a["start"]                     # the moment of every sample (probe time, s)
        et, el = np.asarray(a["et"]), np.asarray([a.get("lvl0", 0)] + a["el"])
        lv = el[np.searchsorted(et, t, "right")]
        lit = el[np.searchsorted(et + a["delay"], t, "right")]
        ttl = (0.1 + 4.5 * lv + a["rng"].normal(0, 0.01, len(t))).astype(np.float32)
        comb = ((t * 240.0) % 1.0) < 0.5                         # backlight flicker
        pd = (0.05 + 0.6 * lit * comb + a["rng"].normal(0, 0.004, len(t))).astype(np.float32)
        for ch, x in ((a["ttl_ch"], ttl), (a["pd_ch"], pd)):
            self._send("adc", b"DATA", {"type": "data", "timestamp": ms, "data_size": 4 * len(x), "content": {
                "stream": "OneBox-ADC", "channel_num": ch, "channel_name": "ADC%d" % ch, "num_samples": len(x),
                "sample_num": int(a["next"]), "sample_rate": a["fs"]}}, x.tobytes())
        a["next"] = end
        if len(a["et"]) > 4000:                                  # old edges: keep only the level they left
            a["lvl0"] = a["el"][1999]
            del a["et"][:2000], a["el"][:2000]

    def run(self):
        zmq = self.zmq
        self.t0 = time.perf_counter()
        last = 0.0
        wave = np.zeros(40, np.float32).tobytes()
        t_data = 0.0
        while not self.stop_flag:
            time.sleep(0.02)
            for p, rep in enumerate(self.reps):
                try:
                    m = rep.recv(zmq.NOBLOCK)
                    try:
                        self.clients.add(json.loads(m).get("application"))
                    except ValueError:
                        pass
                    rep.send(b"heartbeat received")
                except zmq.Again:
                    pass
            now = self.now()
            spikes, ttls = self.world.step(last, now)
            last = now
            ms = int(time.time() * 1000)
            if self.adc is not None:                 # the light (and every spike) comes screen_delay after the TTL
                dn = int(round(self.adc["delay"] * self.world.fs))
                self.adc["held"].extend((p, s + dn, c) for p, s, c in spikes)
                lim = int(now * self.world.fs)
                spikes = [x for x in self.adc["held"] if x[1] < lim]
                self.adc["held"] = [x for x in self.adc["held"] if x[1] >= lim]
                for s, lv in ttls:
                    self.adc["et"].append(s / self.world.fs)
                    self.adc["el"].append(int(lv))
                self._adc_block(now, ms)
                if not self.digital_ttl:
                    ttls = []
            if self.probe_data:
                pe = int(now * self.world.fs)
                if self.adc is not None and self.adc["p_next"] is None:
                    self.adc["p_next"] = pe - 600
                p0 = self.adc["p_next"] if self.adc is not None else pe - 600
                if pe > p0:
                    for ch in range(self.probe_data_channels):
                        self._send(0, b"DATA", {"type": "data", "timestamp": ms, "content": {
                            "stream": self.stream_names[0], "channel_num": ch, "num_samples": pe - p0,
                            "sample_num": p0, "sample_rate": self.world.fs}}, np.zeros(pe - p0, np.float32).tobytes())
                if self.adc is not None:
                    self.adc["p_next"] = pe
            for p, s, c in spikes:
                self._send(p, b"EVENT", {"type": "spike", "timestamp": int(time.time() * 1000),
                                         "spike": {"stream": self.stream_names[p], "source_node": 102,
                                                   "electrode": self.names.format(n=c + 1), "sample_num": s,
                                                   "num_channels": 1, "num_samples": 40, "sorted_id": 0,
                                                   "threshold": [-50.0]}}, wave)
            for s, lv in ttls:
                payload = bytes([self.ttl_line, lv]) + (int(lv) << self.ttl_line).to_bytes(8, "little")
                self._send(0, b"EVENT", {"type": "event", "timestamp": int(time.time() * 1000), "data_size": 10,
                                         "content": {"stream": self.stream_names[0], "source_node": 100,
                                                     "type": 3, "sample_num": s}}, payload)
            # a little continuous data too, so the client's DATA filter is exercised
            if now - t_data > 0.1 and not self.probe_data:
                t_data = now
                for p in range(len(self.pubs)):
                    self._send(p, b"DATA", {"type": "data", "content": {
                        "stream": self.stream_names[p], "channel_num": 0, "num_samples": 1024,
                        "sample_num": int(now * self.world.fs), "sample_rate": self.world.fs}},
                        np.zeros(1024, np.float32).tobytes())

    def stop(self):
        self.stop_flag = True


# ---------------------------------------------------------------------- fake VisRig
class FakeVisRig(threading.Thread):
    """Announces RFM runs to LiveRF exactly like VisRig, schedules them in the World, and prints the
    set_spot commands LiveRF sends back."""

    def __init__(self, world, oe, frames_path, liverf_host="127.0.0.1", geom=None, hold=6, fps=60.0,
                 n_repeats=1, auto_runs=1, gap_s=3.0, on_spot=None, eye=True, px_per_mm=40.0, radius_mm=1.25):
        super().__init__(daemon=True, name="fake-visrig")
        self.world = world
        self.oe = oe
        self.frames_path = frames_path
        self.frames = np.load(frames_path).astype(np.float32)
        self.geom = geom or ScreenGeometry()
        self.hold = hold
        self.fps = fps
        self.n_repeats = n_repeats
        self.auto_runs = auto_runs
        self.gap_s = gap_s
        self.link = Link("VisRig", VISRIG_PORT, (liverf_host, LIVERF_PORT))
        self.stop_flag = False
        self.spot = None
        self.on_spot = on_spot
        self.run_count = 0
        self.busy = False
        self.eye = eye
        self.px_per_mm = px_per_mm
        self.radius_mm = radius_mm
        self.eye_ref = (320.0, 240.0)
        self.probe_queue = []
        self.probe_stop = False
        self.liverf_caps = []
        self.rec_ready = None
        self.rfm_requests = 0
        self.rfm_stop = False

    def run_rfm(self):
        self.run_count += 1
        name = "2026_12_05_SIM_SC_C_RFM%d" % self.run_count
        n, h, w = self.frames.shape
        rfm = {"frames_file": os.path.basename(self.frames_path), "n_frames": n, "frame_h": h, "frame_w": w,
               "hold_frames": self.hold, "n_repeats": self.n_repeats, "size_w": 0, "size_h": 0,
               "crc0": frame_crc(self.frames[0])}
        self.link.send("run_start", reliable=True, stimulus="rfm", run_name=name,
                       params={"hold_frames": self.hold, "n_repeats": self.n_repeats}, fps=self.fps,
                       geometry=self.geom.to_dict(), screen=[self.geom.width_px, self.geom.height_px], rfm=rfm,
                       eye_tracking=self.eye)
        self.busy = True
        n_tot = n * self.n_repeats
        gaze = make_gaze(n_tot, seed=10 + self.run_count, frame_dur=self.hold / self.fps) if self.eye else None
        t_start = self.oe.now() + 0.5
        t_end = self.world.schedule_rfm(t_start, self.frames, self.geom.width_px, self.geom.height_px, self.hold,
                                        self.fps, self.n_repeats, gaze=gaze, now_fn=self.oe.now)
        dur = self.hold / self.fps
        t_start = t_end - n_tot * dur
        sent = 0
        rng = np.random.default_rng(self.run_count)
        self.rfm_stop = False
        while self.oe.now() < t_end + 0.3 and not self.stop_flag and not self.rfm_stop:
            self._poll()
            if self.eye:                                 # pupil per frame, as VisRig sends it (~2 per second)
                upto = min(n_tot, int((self.oe.now() - t_start) / dur))
                if upto - sent >= 5 or (upto == n_tot and sent < n_tot):
                    ks = list(range(sent, upto))
                    gz = gaze[sent:upto]
                    k = self.px_per_mm * self.radius_mm
                    cx = (self.eye_ref[0] + k * np.sin(np.radians(gz[:, 0]))).tolist()
                    cy = (self.eye_ref[1] - k * np.sin(np.radians(gz[:, 1]))).tolist()
                    valid = (rng.random(len(ks)) > 0.02).tolist()          # a few blinks
                    self.link.send("eye", reliable=True, run_name=name, frames=ks, cx=cx, cy=cy, valid=valid,
                                   px_per_mm=self.px_per_mm)
                    sent = upto
            time.sleep(0.05)
        from .engine import rfm_edge_count
        edges = rfm_edge_count(n, self.n_repeats)
        aborted = self.rfm_stop
        if aborted:
            with self.world.lock:
                self.world.sched = None
                self.world.ttl_queue = []
            print("VisRig (sim): RFM run stopped", flush=True)
        self.link.send("run_end", reliable=True, run_name=name,
                       summary={"ok": not aborted, "aborted": aborted, "ttl_edges": edges})
        self.busy = False
        return name

    def play_probe(self, m):
        """Play a stimulus-search block like VisRig: run_start, one TTL toggle per trial, run_end."""
        from .probe_protocol import ttl_edge_count, validate_block
        try:
            validate_block(m)
        except (ValueError, KeyError, TypeError) as e:
            self.link.send("probe_refused", reliable=True, block_id=m.get("block_id"), reason=str(e))
            return
        self.run_count += 1
        name = ("2026_12_05_SIM_SC_C_PREF%d" % self.run_count if m.get("record")
                else "2026_12_05_SIM_SC_C_P%d_%s" % (self.run_count, m.get("name", "probe")))
        n = len(m["trials"])
        if m.get("record") and "oe_record" in self.liverf_caps:    # recorded run: Open Ephys first, via LiveRF
            self.rec_ready = None
            self.link.send("record_request", reliable=True, run_name=name)
            print("VisRig (sim): asked LiveRF to start the Open Ephys recording for %s" % name, flush=True)
            t0 = time.time()
            while self.rec_ready is None and time.time() - t0 < 90 and not self.stop_flag and not self.probe_stop:
                self._poll()
                time.sleep(0.05)
            r = self.rec_ready or {}
            print("VisRig (sim): record_ready %s" % ("ok" if r.get("ok") else "NOT ok: %s" % r.get("reason")),
                  flush=True)
        self.link.send("run_start", reliable=True, stimulus="probe", block_id=m["block_id"], run_name=name,
                       fps=self.fps, n_trials=n, geometry=self.geom.to_dict())
        self.busy = True
        self.probe_stop = False
        print("VisRig (sim): stimulus-search block '%s', %d trials" % (m.get("name"), n), flush=True)
        t_end = schedule_probe_block(self.world, m, self.oe.now() + 0.5, self.fps)
        while self.oe.now() < t_end + 0.3 and not self.stop_flag and not self.probe_stop:
            self._poll()
            time.sleep(0.05)
        aborted = self.probe_stop
        if aborted:
            with self.world.lock:
                self.world.extra = []
                self.world.ttl_queue = []
        self.link.send("run_end", reliable=True, block_id=m["block_id"], run_name=name,
                       summary={"ok": not aborted, "aborted": aborted, "ttl_edges": ttl_edge_count(n),
                                "dropped_frames": 0})
        self.busy = False

    def _poll(self):
        for m in self.link.recv():
            if m.get("type") == "hello":
                self.liverf_caps = list(m.get("caps") or [])
                continue
            if m.get("type") == "record_ready":
                self.rec_ready = m
                continue
            if m.get("type") == "probe_block":
                self.probe_queue.append(m)
                continue
            if m.get("type") == "play_stimulus" and m.get("stimulus") == "rfm":
                self.rfm_requests += 1
                continue
            if m.get("type") == "stop_stimulus":
                self.rfm_stop = True
                self.probe_stop = True
                continue
            if m.get("type") == "probe_stop":
                self.probe_stop = True
                continue
            if m.get("type") == "set_spot":
                self.spot = (m.get("azi"), m.get("ele"))
                txt = "VisRig (sim): RF spot -> azi %.1f, ele %.1f%s" % (
                    m.get("azi"), m.get("ele"), (" (%s)" % m["to_rows"]) if m.get("to_rows") else "")
                print(txt, flush=True)
                if self.on_spot:
                    self.on_spot(m)

    def run(self):
        last_hello = 0.0
        done = 0
        t_next = time.time() + 2.0
        while not self.stop_flag:
            now = time.time()
            if now - last_hello > 5.0:
                self.link.send("hello", version="sim", caps=[PROBE_CAP, "remote_rfm"], running=self.busy)
                last_hello = now
            self._poll()
            if self.probe_queue and not self.busy:
                self.play_probe(self.probe_queue.pop(0))
            if self.rfm_requests and not self.busy:
                self.rfm_requests -= 1
                print("VisRig (sim): RFM run requested by LiveRF", flush=True)
                self.run_rfm()
            if done < self.auto_runs and now >= t_next:
                print("VisRig (sim): RFM run %d starting" % (done + 1), flush=True)
                self.run_rfm()
                done += 1
                t_next = time.time() + self.gap_s
            time.sleep(0.05)

    def stop(self):
        self.stop_flag = True
        self.link.close()


class FakeOEHttp(threading.Thread):
    """Stand-in for the Open Ephys GUI's HTTP server (/api/status, /api/recording) - enough for LiveRF's
    recording control. Keeps a list of recordings: (folder name, start time, stop time)."""

    def __init__(self, port=37498, host="127.0.0.1"):
        super().__init__(daemon=True, name="fake-oe-http")
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        me = self
        self.mode = "ACQUIRE"
        self.rec = {"parent_directory": "C:/OpenEphys", "base_text": "AUTO", "prepend_text": "NONE",
                    "append_text": "AUTO", "default_record_engine": "BINARY", "record_nodes": []}
        self.recordings = []

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, obj, code=200):
                b = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def do_GET(self):
                if self.path == "/api/status":
                    self._send({"mode": me.mode})
                elif self.path == "/api/recording":
                    self._send(me.rec)
                else:
                    self._send({"error": "not found"}, 404)

            def do_PUT(self):
                n = int(self.headers.get("Content-Length") or 0)
                try:
                    body = json.loads(self.rfile.read(n) or b"{}")
                except ValueError:
                    self._send({"error": "bad json"}, 400)
                    return
                if self.path == "/api/status":
                    new = str(body.get("mode", "")).upper()
                    if new == "RECORD" and me.mode != "RECORD":
                        nm = me.rec["base_text"] if me.rec["base_text"] != "AUTO" else time.strftime("%Y-%m-%d_%H-%M-%S")
                        me.recordings.append([nm, time.time(), None])
                    if new != "RECORD" and me.mode == "RECORD" and me.recordings:
                        me.recordings[-1][2] = time.time()
                    if new in ("IDLE", "ACQUIRE", "RECORD"):
                        me.mode = new
                    self._send({"mode": me.mode})
                elif self.path == "/api/recording":
                    for k in ("parent_directory", "base_text", "prepend_text", "append_text",
                              "default_record_engine"):
                        if k in body:
                            me.rec[k] = body[k]
                    self._send(me.rec)
                else:
                    self._send({"error": "not found"}, 404)

        self.srv = ThreadingHTTPServer((host, port), H)

    def run(self):
        self.srv.serve_forever(poll_interval=0.2)

    def stop(self):
        self.srv.shutdown()


def load_rf_table(path):
    """RF table (CSV) for the simulator: a header row with azi, ele, diam and optionally depth, channel, probe,
    kind. Column names are matched loosely (azimuth / az, elevation / el, diameter / size, depth_um ...)."""
    import csv
    alias = {"azi": ("azi", "azi_deg", "az", "azimuth", "rf_azi"), "ele": ("ele", "ele_deg", "el", "elevation",
                                                                          "rf_ele"),
             "diam": ("diam", "diam_deg", "diameter", "size", "rf_diam", "fwhm"),
             "depth": ("depth", "depth_um", "y_um"),
             "channel": ("channel", "ch"), "probe": ("probe",), "kind": ("kind", "polarity", "type")}
    with open(path, newline="", encoding="utf-8-sig") as f:
        sample = f.read(4096)
        f.seek(0)
        try:
            dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
        except csv.Error:
            dialect = csv.excel
        rd = csv.DictReader(f, dialect=dialect)
        cols = {k.strip().lower(): k for k in (rd.fieldnames or [])}
        pick = {}
        for want, names in alias.items():
            for n in names:
                if n in cols:
                    pick[want] = cols[n]
                    break
        for need in ("azi", "ele"):
            if need not in pick:
                raise ValueError("RF table %s: no %s column (found %s)" % (path, need, ", ".join(cols)))
        rows, probes = [], {}
        for r in rd:
            try:
                row = {k: (r.get(v) or "").strip() for k, v in pick.items()}
                float(row["azi"]), float(row["ele"])
            except (ValueError, TypeError):
                continue                                  # channels without an RF (LiveRF's own _rfs.csv)
            if row.get("probe"):
                try:
                    int(float(row["probe"]))
                except ValueError:                        # probe names (ProbeA ...) -> 0, 1, ...
                    row["probe"] = str(probes.setdefault(row["probe"], len(probes)))
            rows.append(row)
    if not rows:
        raise ValueError("RF table %s has no usable rows" % path)
    return rows


def sim_frames_path():
    from .stimulus import cache_dir
    p = os.path.join(cache_dir(), "sim_sparse_frames.npy")
    if not os.path.exists(p):
        make_sparse_stack(p)
    return p


def main(argv=None):
    ap = argparse.ArgumentParser(description="LiveRF simulator: fake Open Ephys + fake VisRig")
    ap.add_argument("--frames", default="", help="sparse-noise .npy (default: a generated 600-frame stack)")
    ap.add_argument("--probes", type=int, default=1)
    ap.add_argument("--runs", type=int, default=1, help="RFM runs to play (one after another)")
    ap.add_argument("--repeats", type=int, default=1)
    ap.add_argument("--port", type=int, default=5556, help="first ZMQ data port")
    ap.add_argument("--ttl-line", type=int, default=0)
    ap.add_argument("--adc-port", type=int, default=0,
                    help="also send an ADC stream (analog TTL + photodiode, own clock) on this port; 0 = none")
    ap.add_argument("--no-digital-ttl", action="store_true", help="with --adc-port: no TTL events on the probe")
    ap.add_argument("--probe-data", action="store_true", help="send one probe channel of continuous data")
    ap.add_argument("--adc-lag-ms", type=float, default=0.0, help="ADC blocks end this much before the probe's")
    ap.add_argument("--liverf-host", default="127.0.0.1")
    ap.add_argument("--no-eye", action="store_true", help="no eye movements / pupil data")
    ap.add_argument("--probe", default="np1", choices=["np1", "np2_1", "np2_4"],
                    help="synthetic probe layout (default np1: one long shank)")
    ap.add_argument("--rf-mode", default="band", choices=["band", "scatter"],
                    help="band: SC band, azimuth follows depth (default); scatter: older small random cluster")
    ap.add_argument("--rf-csv", default="", help="RF table (CSV with azi, ele, diam[, depth, channel, kind])")
    ap.add_argument("--oe-http-port", type=int, default=37498,
                    help="port of the fake Open Ephys HTTP server (recording control); 0 = none")
    a = ap.parse_args(argv)
    frames = a.frames or sim_frames_path()
    geom = ScreenGeometry()
    from .probe import preset_layout
    layouts = [preset_layout("Probe%s" % "ABCD"[p], a.probe) for p in range(a.probes)]
    table = load_rf_table(a.rf_csv) if a.rf_csv else None
    world = World(Population(layouts, geom, rf_mode=a.rf_mode, rf_table=table))
    oe = FakeOpenEphys(world, a.probes, a.port, a.ttl_line, adc_port=a.adc_port, digital_ttl=not a.no_digital_ttl,
                       probe_data=a.probe_data, adc_start_s=0.0037, adc_lag_s=a.adc_lag_ms / 1000.0)
    oe.start()
    http = None
    if a.oe_http_port:
        try:
            http = FakeOEHttp(a.oe_http_port)
            http.start()
        except OSError as e:
            print("fake Open Ephys HTTP server not started (port %d: %s)" % (a.oe_http_port, e), flush=True)
    vr = FakeVisRig(world, oe, frames, a.liverf_host, geom, n_repeats=a.repeats, auto_runs=a.runs, eye=not a.no_eye)
    print("Simulator running: Open Ephys ZMQ on port(s) %s, TTL line %d; VisRig link to %s:%d" % (
        ", ".join(str(a.port + 2 * p) for p in range(a.probes)), a.ttl_line, a.liverf_host, LIVERF_PORT))
    print("Frames file for LiveRF: %s" % frames)
    print("%d synthetic units. Ctrl+C to stop." % len(world.pop.units), flush=True)
    vr.start()
    try:
        while True:
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    vr.stop()
    oe.stop()
    if http is not None:
        for nm, t0, t1 in http.recordings:
            print("fake Open Ephys recorded %s: %.1f s" % (nm, (t1 or time.time()) - t0), flush=True)
        http.stop()


if __name__ == "__main__":
    main()
