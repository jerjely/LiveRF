"""Stimulus TTL and photodiode from an analog (ADC) stream, and the ADC -> probe clock link.

Used when the stimulus TTL is wired to a OneBox ADC input instead of a digital line: a second ZMQ
Interface sends the OneBox-ADC stream's continuous data, LiveRF thresholds the TTL channel itself
(a Schmitt trigger: threshold with hysteresis), and reads a photodiode channel to measure the
TTL -> light delay.

Clocks. The ADC stream counts its own samples (about 30.3 kHz), the probe counts its own (30 kHz),
and without a shared sync line nothing in the data says which ADC sample belongs to which probe
sample. What links them is Open Ephys itself: in every processing cycle it hands each stream the
block of samples that has arrived since the last cycle, so the END of the ADC block and the END of
the probe block of one cycle are (nearly) the same moment. One cycle gives one pair
(ADC sample number, probe sample number); a straight line through a few hundred pairs gives

    probe_sample = ratio * adc_sample + offset

The single pairs scatter by a millisecond or so (the two streams' packets do not arrive in step),
the line through them is good to well under 0.1 ms. What the line cannot show is a CONSTANT
difference between the two streams' paths into Open Ephys: that would shift every edge by the same
amount. See README ("Analog TTL") for how to measure it once.
"""
from __future__ import annotations

from collections import deque

import numpy as np


class Schmitt:
    """Threshold with hysteresis on blocks of samples; reports (sample number, level) edges."""

    def __init__(self, thr=2.3, hyst=0.3):
        self.hi = float(thr) + abs(float(hyst)) / 2.0
        self.lo = float(thr) - abs(float(hyst)) / 2.0
        self.level = None                # unknown until the first block
        self.vmin = np.inf
        self.vmax = -np.inf

    def feed(self, x, first_sample):
        x = np.asarray(x, np.float32)
        if x.size == 0:
            return []
        self.vmin = min(self.vmin, float(x.min()))
        self.vmax = max(self.vmax, float(x.max()))
        if self.level is None:                                   # no edge for the level we start on
            self.level = 1 if x[0] > (self.hi + self.lo) / 2.0 else 0
        up = x > self.hi
        dn = x < self.lo
        if (self.level == 0 and not up.any()) or (self.level == 1 and not dn.any()):
            return []
        out = []
        i = 0
        n = x.size
        while i < n:
            m = up[i:] if self.level == 0 else dn[i:]
            k = int(np.argmax(m))
            if not m[k]:
                break
            i += k
            self.level = 1 - self.level
            out.append((int(first_sample) + i, self.level))
            i += 1
        return out

    def take_range(self):
        r = (self.vmin, self.vmax)
        self.vmin, self.vmax = np.inf, -np.inf
        return r


class Photodiode:
    """Light onsets from a photodiode trace.

    An LCD backlight flickers (PWM), so a lit patch is a comb of fast pulses rather than a step. The
    trace is turned into its running maximum over `win_ms` (longer than one flicker period), which
    rises at the very first pulse of a lit period; the threshold sits halfway between the dark and
    the lit level, both taken from the last seconds of signal. Only onsets (dark -> light) are
    reported: the running maximum falls late by its own length, so offsets are not usable."""

    def __init__(self, fs, win_ms=12.0, min_swing=0.02):
        self.fs = float(fs)
        self.w = max(2, int(round(win_ms * 1e-3 * self.fs)))
        self.tail = np.zeros(0, np.float32)
        self.hist = deque(maxlen=400)            # (min, max) of the envelope per block: ~10 s
        self.min_swing = float(min_swing)
        self.level = None
        self.lo = self.hi = None
        self.vmin = np.inf
        self.vmax = -np.inf

    def feed(self, x, first_sample):
        x = np.asarray(x, np.float32)
        if x.size == 0:
            return []
        self.vmin = min(self.vmin, float(x.min()))
        self.vmax = max(self.vmax, float(x.max()))
        y = np.concatenate([self.tail, x])
        self.tail = y[-(self.w - 1):].copy()
        if y.size < self.w:
            return []
        env = np.lib.stride_tricks.sliding_window_view(y, self.w).max(axis=1)
        env = env[-x.size:] if env.size >= x.size else env        # one value per new sample
        first = int(first_sample) + (x.size - env.size)
        self.hist.append((float(env.min()), float(env.max())))
        if len(self.hist) < 5:
            return []
        h = np.asarray(self.hist)
        lo, hi = float(np.percentile(h[:, 0], 10)), float(np.percentile(h[:, 1], 90))
        self.lo, self.hi = lo, hi
        if hi - lo < self.min_swing:
            return []
        t_up = lo + 0.5 * (hi - lo)
        t_dn = lo + 0.3 * (hi - lo)
        if self.level is None:
            self.level = 1 if env[0] > t_up else 0
        out = []
        i, n = 0, env.size
        while i < n:
            m = (env[i:] > t_up) if self.level == 0 else (env[i:] < t_dn)
            k = int(np.argmax(m))
            if not m[k]:
                break
            i += k
            self.level = 1 - self.level
            if self.level == 1:
                out.append(first + i)
            i += 1
        return out

    def take_range(self):
        r = (self.vmin, self.vmax)
        self.vmin, self.vmax = np.inf, -np.inf
        return r


class DelayMeter:
    """TTL edge -> light onset lag, both on the ADC clock (so no clock conversion is involved)."""

    def __init__(self, fs, max_ms=150.0, keep=400):
        self.fs = float(fs)
        self.max_n = int(max_ms * 1e-3 * self.fs)
        self.edges = deque(maxlen=64)            # recent TTL edge sample numbers
        self.lags = deque(maxlen=keep)           # ms
        self.onsets = 0
        self.unmatched = 0

    def ttl_edge(self, sample):
        self.edges.append(int(sample))

    def light_onset(self, sample):
        """Call after the TTL edges up to this sample have been given."""
        self.onsets += 1
        best = None
        for e in reversed(self.edges):
            d = int(sample) - e
            if d < 0:
                continue
            if d <= self.max_n:
                best = d
            break                                 # only the edge just before the onset counts
        if best is None:
            self.unmatched += 1
            return None
        ms = 1000.0 * best / self.fs
        self.lags.append(ms)
        return ms

    def stats(self):
        n = len(self.lags)
        if n == 0:
            return {"n": 0, "onsets": self.onsets, "unmatched": self.unmatched}
        a = np.asarray(self.lags)
        med = float(np.median(a))
        mad = float(np.median(np.abs(a - med)))
        return {"n": n, "median_ms": med, "spread_ms": 1.4826 * mad, "onsets": self.onsets,
                "unmatched": self.unmatched, "late": int(np.sum(a - med > 12.0)),
                "early": int(np.sum(med - a > 12.0))}


class ClockLink:
    """probe_sample = ratio * adc_sample + offset, from pairs of block ends (see the module text).

    mode "blocks": both ends are exact block ends (the probe's ZMQ Interface sends one channel of
                   continuous data), the fit is a robust least-squares line.
    mode "spikes": the probe end is the newest spike of the cycle, which is always a little BEFORE
                   the block end; the line is then moved up to the upper edge of the pairs and by the
                   spike detector's post-peak samples (`post`). Good to about a millisecond.
    """

    def __init__(self, fs_adc, fs_probe, mode="blocks", post=32, window=6000, min_pairs=60, min_span_s=3.0):
        self.fs_a = float(fs_adc)
        self.fs_p = float(fs_probe)
        self.mode = mode
        self.post = float(post)
        self.pairs = deque(maxlen=int(window))
        self.min_pairs = int(min_pairs)
        self.min_span = float(min_span_s) * self.fs_a
        self.ratio = None
        self.offset = None
        self.sd_ms = None
        self.n_fit = 0
        self._since = 0

    def add(self, adc_end, probe_end):
        self.pairs.append((float(adc_end), float(probe_end)))
        self._since += 1

    def ready(self):
        return self.ratio is not None

    def fit(self, force=False):
        n = len(self.pairs)
        if n < self.min_pairs:
            return False
        if not force and self.ratio is not None and self._since < 20:
            return True
        a = np.asarray(self.pairs, np.float64)
        x, y = a[:, 0], a[:, 1]
        if x[-1] - x[0] < self.min_span:
            return False
        x0, y0 = x.mean(), y.mean()
        xc, yc = x - x0, y - y0
        keep = np.ones(n, bool)
        k = b = 0.0
        for _ in range(4):
            k = float(np.dot(xc[keep], yc[keep]) / np.dot(xc[keep], xc[keep]))
            b = float(np.mean(yc[keep] - k * xc[keep]))
            res = yc - k * xc - b
            med = np.median(res[keep])
            mad = 1.4826 * np.median(np.abs(res[keep] - med)) + 1e-9
            if self.mode == "spikes":             # only the low side has outliers (cycles with few spikes)
                new = res > med - 2.0 * mad
            else:
                new = np.abs(res - med) < 3.5 * mad
            if new.sum() < self.min_pairs // 2 or np.array_equal(new, keep):
                break
            keep = new
        res = yc - k * xc - b
        if self.mode == "spikes":
            b += float(np.percentile(res[keep], 97)) + self.post
        self.ratio = k
        self.offset = y0 + b - k * x0
        self.sd_ms = float(np.std(res[keep])) / self.fs_p * 1000.0
        self.n_fit = int(keep.sum())
        self._since = 0
        return True

    def convert(self, adc_samples):
        return self.ratio * np.asarray(adc_samples, np.float64) + self.offset

    def info(self):
        if self.ratio is None:
            return {"ready": False, "mode": self.mode, "pairs": len(self.pairs)}
        nominal = self.fs_p / self.fs_a
        return {"ready": True, "mode": self.mode, "pairs": self.n_fit,
                "ppm": float((self.ratio / nominal - 1.0) * 1e6),
                "start_offset_ms": float(self.offset / self.fs_p * 1000.0),      # probe time of ADC sample 0
                "scatter_ms": self.sd_ms,
                "line_ms": float(self.sd_ms / max(1.0, np.sqrt(self.n_fit)))}
