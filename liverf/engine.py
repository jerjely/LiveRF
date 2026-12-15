"""Online receptive-field engine: TTL edges -> sparse-noise frame onsets -> spike counts per frame ->
spike-triggered (response-weighted) average per channel, for ON and OFF and several latency windows.

For a channel c, latency window l = [a, b) ms and polarity (ON / OFF) the map is

    M[l, c, p] = sum_k n[k, l, c] * S[k, p] / sum_k n[k, l, c]

with n[k, l, c] the spikes of c between onset_k + a and onset_k + b, and S[k, p] the ON (or OFF)
contrast of bin p in frame k. Its expected value without a receptive field is the mean stimulus
mu[p]; the z-score is (M - mu) / sqrt(var[p] / N[l, c]). That z assumes independent spikes, which
bursty SC cells and sparse frames both break, so the RF score compares each map with null maps built
from the SAME spike counts paired with frames shifted by a fixed part of the stack (they keep the
rate and burstiness but lose the receptive field): score = peak z / mean null peak z. Noise channels
score ~1; a clear receptive field scores 1.5 and up.

Time base: every Open Ephys stream's sample numbers are divided by that stream's sample rate. Digital
TTL events must come from a stream on the probe's own clock. A TTL read from an ADC stream (the
OneBox-ADC stream has its own sample counter and rate) reaches the engine already converted to the
TTL source's sample numbers: see adc_ttl.ClockLink and the README, "Analog TTL".
"""
from __future__ import annotations

import math
import time

import numpy as np

DEFAULT_LAGS = ((0, 50), (50, 100), (100, 150), (150, 250))     # ms after frame onset

POL_NONE, POL_ON, POL_OFF, POL_ONOFF = 0, 1, 2, 3
POL_NAMES = {POL_NONE: "-", POL_ON: "ON", POL_OFF: "OFF", POL_ONOFF: "ON-OFF"}


class Source:
    """One Open Ephys stream sent by one ZMQ Interface (one probe)."""

    def __init__(self, name, n_channels, fs=30000.0, layout=None):
        self.name = name
        self.n = int(n_channels)
        self.fs = float(fs)
        self.layout = layout
        self.offset = 0                 # first global channel index
        self.t_latest = -1.0            # newest sample time seen (s)


class Engine:
    def __init__(self, sources, ttl_source=0, ttl_line=0, delay_ms=0.0, lags=DEFAULT_LAGS, log=print,
                 null_shifts=(0.2, 0.4, 0.6, 0.8)):
        self.log = log
        self.null_shifts = tuple(float(f) for f in null_shifts)
        self.flush_frames = 50
        self.late_s = 2.0               # how late a TTL edge may arrive and still find its spikes
        # eye position (from VisRig's pupil tracking): frames are shifted by the eye rotation so the
        # maps are in eye-centred coordinates; see set_eye_config()
        self.eye_cfg = {"enabled": True, "radius_mm": 1.25, "sign_x": 1, "sign_y": -1, "max_deg": 20.0,
                        "drop_invalid": True, "wait_s": 3.0}
        self.px_per_mm = 0.0
        self.eye = {}                   # (run, frame number in run) -> (cx px, cy px, valid)
        self.eye_ref = None             # (cx, cy) px: the eye position the maps refer to
        self._eye_ref_pool = []
        self.eye_stats = {"frames": 0, "shifted": 0, "dropped": 0, "no_data": 0, "max_shift_deg": 0.0}
        self.sources = list(sources)
        off = 0
        for s in self.sources:
            s.offset = off
            off += s.n
        self.C = off
        self.ttl_source = int(ttl_source)
        self.ttl_line = int(ttl_line)
        self.delay = float(delay_ms) / 1000.0
        self.lags = tuple((float(a), float(b)) for a, b in lags)
        self.L = len(self.lags)
        self.stack = None
        self.spk_t = []                 # chunks of spike times (s), global channel ids
        self.spk_c = []
        self.n_spikes = np.zeros(self.C, np.int64)
        self.run = None                 # dict of the run being received
        self.pending = []               # [(stack frame, onset s)]
        self.runs_used = []
        self.messages = []              # for the GUI log
        self.ttl_seen = 0               # TTL edges on the chosen line (any time)
        self.ttl_lines_seen = {}        # line -> edges seen, to help pick the right line
        self.edge_hook = None           # stimulus search: gets (t + delay, level) of edges during its blocks
        self.keep_from_hook = None      # stimulus search: earliest spike time it still needs (or None)
        self._alloc()

    # ------------------------------------------------------------------ setup
    def _alloc(self):
        P = self.stack.n_bins if self.stack is not None else 1
        self.N = np.zeros((self.L, self.C), np.float64)
        self.A_on = np.zeros((self.L, self.C, P), np.float32)
        self.A_off = np.zeros((self.L, self.C, P), np.float32)
        # null maps: the same spike counts paired with frames shifted by a fixed fraction of the stack,
        # so they carry every property of the real counts (rate, bursts) but no receptive field
        nS = len(self.null_shifts)
        self.An_on = np.zeros((nS, self.L, self.C, P), np.float32)
        self.An_off = np.zeros((nS, self.L, self.C, P), np.float32)
        self.n_frames = 0
        self.n_dropped = 0
        self.cov = np.zeros(P, np.float64)     # frames in which each map pixel was really on the screen
        # stimulus sums of each null's frames (with eye shifts the null frames are no longer the same set)
        self.sn_on = np.zeros((nS, P))
        self.ssn_on = np.zeros((nS, P))
        self.sn_off = np.zeros((nS, P))
        self.ssn_off = np.zeros((nS, P))
        self._last_real = None
        self._last_null = None
        self._buf_frames, self._buf_cnt, self._buf_n, self._buf_keys = [], [], 0, []
        self.hist_frames = []
        self.hist_keys = []             # per processed frame: (run name, frame number in the run)
        self.hist_cnt = []              # per processed batch: spike counts (B, L, C) uint16
        self.s_on = np.zeros(P, np.float64)
        self.ss_on = np.zeros(P, np.float64)
        self.s_off = np.zeros(P, np.float64)
        self.ss_off = np.zeros(P, np.float64)

    def set_stack(self, stack):
        self.stack = stack
        self._alloc()
        self.pending = []
        self.runs_used = []
        self.say("frames loaded: %d frames, %d x %d bins (~%.1f deg)" % (
            stack.n_frames, stack.ny, stack.nx, stack.info["bin_deg_approx"][1]))

    def reset(self):
        self._alloc()
        self.pending = []
        self.runs_used = []
        self.n_spikes[:] = 0
        self.eye = {}
        self.eye_ref = None
        self._eye_ref_pool = []
        self.eye_stats = {"frames": 0, "shifted": 0, "dropped": 0, "no_data": 0, "max_shift_deg": 0.0}
        self.say("maps cleared")

    def say(self, text):
        self.messages.append(time.strftime("%H:%M:%S ") + text)
        if self.log:
            self.log(text)

    # ------------------------------------------------------------------ input
    def feed_spikes(self, src, samples, channels):
        s = self.sources[src]
        t = samples.astype(np.float64) / s.fs
        c = channels.astype(np.int32)
        ok = (c >= 0) & (c < s.n)
        if not np.all(ok):
            t, c = t[ok], c[ok]
        if len(t) == 0:
            return
        self.spk_t.append(t)
        self.spk_c.append(c + s.offset)
        np.add.at(self.n_spikes, c + s.offset, 1)
        if t[-1] > s.t_latest:
            s.t_latest = float(t.max())

    def note_latest(self, src, last_sample):
        s = self.sources[src]
        if last_sample is not None and last_sample >= 0:
            s.t_latest = max(s.t_latest, last_sample / s.fs)

    def feed_ttl(self, src, samples, lines, states):
        s = self.sources[src]
        if len(samples):
            s.t_latest = max(s.t_latest, float(samples.max()) / s.fs)
        for ln in np.unique(lines):
            self.ttl_lines_seen[int(ln)] = self.ttl_lines_seen.get(int(ln), 0) + int(np.sum(lines == ln))
        if src != self.ttl_source:
            return
        sel = lines == self.ttl_line
        if not np.any(sel):
            return
        ts = samples[sel].astype(np.float64) / s.fs
        st = states[sel]
        order = np.argsort(ts, kind="stable")
        for t, lv in zip(ts[order], st[order]):
            self.ttl_seen += 1
            self._edge(float(t), int(lv))

    def _edge(self, t, level):
        r = self.run
        if r is not None and r.get("stimulus") == "probe":
            if self.edge_hook:
                self.edge_hook(t + self.delay, level)
            return
        if r is None or not r.get("armed"):
            return
        j = r["edges"]
        ek = r["edge_frames"]
        r["got"] = r.get("got", 0) + 1
        if j == 0:
            r["t0"] = t
            if level != 1:
                self.say("⚠ the first RFM edge was a falling edge - wrong TTL line or a stray edge? "
                         "Frames may be shifted by one")
        elif "t_last" in r and j < len(ek):
            # frames are frame-locked: the time since the last edge says which edge this is, so a lost edge
            # (USB / ZMQ drop) does not shift every later frame, and a stray extra edge is ignored
            fd = r["frame_dur"]
            el = (t - r["t_last"]) / fd
            if el < 0.5:
                r["stray"] = r.get("stray", 0) + 1
                return
            want = ek[r["j_last"]] + int(round(el))
            j2 = j
            while j2 + 1 < len(ek) and ek[j2 + 1] <= want:
                j2 += 1
            if j2 > j:
                for k in range(ek[j], ek[j2]):                    # the frames of the lost edge(s)
                    self.pending.append((k % r["n_fr"], r["t_last"] + self.delay + (k - ek[r["j_last"]]) * fd,
                                         (r["name"], k)))
                r["lost"] = r.get("lost", 0) + (j2 - j)
                j = j2
        r["edges"] = j + 1
        r["t_last"], r["j_last"] = t, j
        if j >= len(ek) - 1:                 # the last entry is the closing edge after the final frame
            return
        # this edge starts frame ek[j]; frames up to the next edge had no edge of their own (with an odd
        # number of frames the TTL stays high from the last frame of one repeat into the next)
        for m, k in enumerate(range(ek[j], ek[j + 1])):
            self.pending.append((k % r["n_fr"], t + self.delay + m * r["frame_dur"], (r["name"], k)))
        r["frames_in"] = ek[j + 1]

    # ------------------------------------------------------------------ runs
    def run_start(self, msg):
        name = msg.get("run_name", "?")
        stim = msg.get("stimulus")
        if stim == "probe":                             # a stimulus-search block (handled by search.py)
            self.run = {"name": name, "stimulus": stim, "armed": False}
            return False
        if stim != "rfm":
            self.run = {"name": name, "stimulus": stim, "armed": False}
            self.say("VisRig run %s (%s): not sparse noise - not used for RF maps" % (name, stim))
            return False
        rfm = msg.get("rfm") or {}
        if self.stack is None:
            self.run = {"name": name, "stimulus": stim, "armed": False}
            self.say("⚠ RFM run %s started but no frames file is loaded in LiveRF - load %s" % (
                name, rfm.get("frames_file", "the same .npy")))
            return False
        ok, why = self.stack.matches(rfm)
        if not ok:
            self.run = {"name": name, "stimulus": stim, "armed": False}
            self.say("⚠ RFM run %s ignored: %s" % (name, why))
            return False
        n_rep = int(rfm.get("n_repeats", 1))
        n_fr = self.stack.n_frames
        hold = int(rfm.get("hold_frames", 6))
        fps = float(msg.get("fps") or 60.0)
        self.run = {"name": name, "stimulus": stim, "armed": True, "edges": 0, "n_fr": n_fr,
                    "eye": bool(msg.get("eye_tracking")),
                    "n_total": n_fr * n_rep, "frames_in": 0, "frames_done": 0, "hold": hold,
                    "frame_dur": hold / fps, "edge_frames": rfm_edge_frames(n_fr, n_rep),
                    "t_start": time.time()}
        self.runs_used.append(name)
        self.say("RFM run %s: %d frames x %d repeats - mapping" % (name, self.stack.n_frames, n_rep))
        return True

    def run_end(self, msg):
        r = self.run
        if r is None:
            return
        summ = msg.get("summary") or {}
        if r.get("armed"):
            sent = summ.get("ttl_edges")
            got = r.get("got", r["edges"])
            fixed = r.get("lost", 0)
            if fixed or r.get("stray"):
                self.say("run %s: %d lost TTL edge(s) filled in from the frame timing, %d stray edge(s) ignored"
                         % (r["name"], fixed, r.get("stray", 0)))
            if sent is not None and int(sent) != r["edges"]:
                self.say("⚠ run %s: VisRig sent %s TTL edges, LiveRF received %d on line %d (frames placed up to "
                         "edge %d) - check the TTL line / stream" % (r["name"], sent, got, self.ttl_line, r["edges"]))
            else:
                self.say("run %s finished: %d TTL edges%s" % (
                    r["name"], int(sent) if sent is not None else got,
                    ", all matched" if got == r["edges"] else " (%d received, the rest filled in)" % got))
            if summ.get("aborted"):
                self.say("run %s was stopped early - the frames shown so far are used" % r["name"])
        r["armed"] = False

    # ------------------------------------------------------------------ processing
    def t_now(self):
        """Newest time every source has reached (s); frames before this are complete."""
        ts = [s.t_latest for s in self.sources if s.n > 0]
        return min(ts) if ts else -1.0

    def process(self, force_until=None):
        """Count spikes for every frame whose latency windows are complete; returns frames used."""
        if self.stack is None or not self.pending:
            self._trim()
            return 0
        lag_end = max(b for _, b in self.lags) / 1000.0
        now = self.t_now() if force_until is None else force_until
        n_ready = 0                                  # pending is in onset order: take the complete prefix
        while n_ready < len(self.pending) and self.pending[n_ready][1] + lag_end + 0.02 <= now:
            fr, on, key = self.pending[n_ready]
            if self._eye_wait(key, on, now):         # its eye position has not arrived yet
                break
            n_ready += 1
        if not n_ready:
            self._trim()
            return 0
        ready, self.pending = self.pending[:n_ready], self.pending[n_ready:]
        t, c = self._spikes()
        B = len(ready)
        cnt = np.zeros((B, self.L, self.C), np.float32)
        for k, (fr, on, _) in enumerate(ready):
            for l, (a, b) in enumerate(self.lags):
                i0 = np.searchsorted(t, on + a / 1000.0, "left")
                i1 = np.searchsorted(t, on + b / 1000.0, "left")
                if i1 > i0:
                    cnt[k, l] = np.bincount(c[i0:i1], minlength=self.C)
        frames = np.fromiter((fr for fr, _, _ in ready), dtype=np.int64, count=B)
        self._buf_frames.append(frames)
        self._buf_keys.extend(key for _, _, key in ready)
        self._buf_cnt.append(cnt)
        self._buf_n += B
        if self.run is not None and "frames_done" in self.run:
            self.run["frames_done"] += B
        if self._buf_n >= self.flush_frames:
            self.flush()
        self._trim()
        return B

    def flush(self):
        """Add the buffered frames to the maps. Done in blocks (every ~50 frames, and before each
        analysis) because every update touches all the map arrays - one frame at a time would be
        memory-bound."""
        if not self._buf_n:
            return
        frames = np.concatenate(self._buf_frames)
        cnt = np.concatenate(self._buf_cnt)
        keys = list(self._buf_keys)
        self._buf_frames, self._buf_cnt, self._buf_n, self._buf_keys = [], [], 0, []
        self.hist_frames.append(frames)
        self.hist_keys.extend(keys)
        self.hist_cnt.append(np.minimum(cnt, 65535).astype(np.uint16))
        self._accumulate(frames, cnt, keys)

    def _accumulate(self, frames, cnt, keys):
        rows, cols, keep = self._eye_shifts(keys)
        if not np.all(keep):
            self.n_dropped += int(np.sum(~keep))
            frames, cnt, rows, cols = frames[keep], cnt[keep], rows[keep], cols[keep]
        B = len(frames)
        if B == 0:
            return
        st = self.stack
        S_on = _shift_frames(st.on[frames], rows, cols, st.ny, st.nx)
        S_off = _shift_frames(st.off[frames], rows, cols, st.ny, st.nx)
        n_fr = st.n_frames
        shifted = [(frames + int(round(f * n_fr))) % n_fr for f in self.null_shifts]
        Sn_on = [_shift_frames(st.on[fs], rows, cols, st.ny, st.nx) for fs in shifted]
        Sn_off = [_shift_frames(st.off[fs], rows, cols, st.ny, st.nx) for fs in shifted]
        for l in range(self.L):
            m = cnt[:, l, :]                         # B x C
            mt = np.ascontiguousarray(m.T)
            self.N[l] += m.sum(axis=0)
            self.A_on[l] += mt @ S_on
            self.A_off[l] += mt @ S_off
            for i in range(len(shifted)):
                self.An_on[i, l] += mt @ Sn_on[i]
                self.An_off[i, l] += mt @ Sn_off[i]
        for i in range(len(shifted)):
            self.sn_on[i] += Sn_on[i].sum(0)
            self.ssn_on[i] += (Sn_on[i].astype(np.float64) ** 2).sum(0)
            self.sn_off[i] += Sn_off[i].sum(0)
            self.ssn_off[i] += (Sn_off[i].astype(np.float64) ** 2).sum(0)
        self.n_frames += B
        self.cov += _shift_frames(np.ones((B, st.n_bins), np.float32), rows, cols, st.ny, st.nx).sum(0)
        self.s_on += S_on.sum(0)
        self.ss_on += (S_on.astype(np.float64) ** 2).sum(0)
        self.s_off += S_off.sum(0)
        self.ss_off += (S_off.astype(np.float64) ** 2).sum(0)

    def rebuild(self):
        """Recompute every map from the stored spike counts with the current eye settings (to compare
        eye-corrected and uncorrected maps, or after changing the eye calibration)."""
        if self.stack is None:
            return
        self.flush()
        P = self.stack.n_bins
        self.N[:] = 0
        for a in (self.A_on, self.A_off, self.An_on, self.An_off):
            a[:] = 0
        self.n_frames = 0
        self.n_dropped = 0
        self.cov = np.zeros(P)
        for a in (self.sn_on, self.ssn_on, self.sn_off, self.ssn_off):
            a[:] = 0
        self.s_on, self.ss_on = np.zeros(P), np.zeros(P)
        self.s_off, self.ss_off = np.zeros(P), np.zeros(P)
        self.eye_stats = {"frames": 0, "shifted": 0, "dropped": 0, "no_data": 0, "max_shift_deg": 0.0}
        i = 0
        for fr, cn in zip(self.hist_frames, self.hist_cnt):
            ks = self.hist_keys[i:i + len(fr)]
            i += len(fr)
            self._accumulate(fr, cn.astype(np.float32), ks)
        self._last_real = None
        self.say("maps rebuilt from %d frames (eye correction %s)" % (
            i, "on" if self.eye_cfg["enabled"] else "off"))

    # ------------------------------------------------------------------ eye position
    def set_eye_config(self, **kw):
        self.eye_cfg.update({k: v for k, v in kw.items() if v is not None})

    def feed_eye(self, run_name, frames, cx, cy, valid, px_per_mm=None):
        """Median pupil position (camera px) during each RFM frame (frame number within the run)."""
        if px_per_mm:
            self.px_per_mm = float(px_per_mm)
        for k, x, y, v in zip(frames, cx, cy, valid):
            ok = bool(v) and x is not None and y is not None and np.isfinite(x) and np.isfinite(y)
            self.eye[(run_name, int(k))] = (float(x) if ok else np.nan, float(y) if ok else np.nan, ok)
            if ok and self.eye_ref is None:
                self._eye_ref_pool.append((float(x), float(y)))
                if len(self._eye_ref_pool) >= 30:
                    a = np.asarray(self._eye_ref_pool)
                    self.eye_ref = (float(np.median(a[:, 0])), float(np.median(a[:, 1])))
                    self.say("eye reference position set (median of the first 30 frames with a pupil): "
                             "x %.1f, y %.1f px - maps are in eye coordinates relative to it" % self.eye_ref)
        if self.run is not None and self.run.get("name") == run_name:
            self.run["eye"] = True

    def _eye_wait(self, key, onset, now):
        """True while a frame should wait for its eye position (only if this run sends eye data)."""
        if not self.eye_cfg["enabled"] or self.run is None or not self.run.get("eye"):
            return False
        if key[0] != self.run.get("name"):
            return False
        if key in self.eye and self.eye_ref is not None:
            return False
        return now - onset < float(self.eye_cfg["wait_s"])

    def eye_offset_deg(self, key):
        """('ok', dx, dy) eye rotation in degrees from the reference, ('none', 0, 0) without data,
        ('drop', ...) for blinks / lost pupil / implausible offsets."""
        e = self.eye.get(key)
        if e is None or self.eye_ref is None or self.px_per_mm <= 0:
            return "none", 0.0, 0.0
        x, y, ok = e
        if not ok:
            return ("drop" if self.eye_cfg["drop_invalid"] else "none"), 0.0, 0.0
        R = float(self.eye_cfg["radius_mm"])
        dx = (x - self.eye_ref[0]) / self.px_per_mm
        dy = (y - self.eye_ref[1]) / self.px_per_mm
        ax = math.degrees(math.asin(max(-1.0, min(1.0, dx / R)))) * float(self.eye_cfg["sign_x"])
        ay = math.degrees(math.asin(max(-1.0, min(1.0, dy / R)))) * float(self.eye_cfg["sign_y"])
        if math.hypot(ax, ay) > float(self.eye_cfg["max_deg"]):
            return "drop", ax, ay
        return "ok", ax, ay

    def _eye_shifts(self, keys):
        """Per frame: rows / columns to shift the binned frame by, and whether to keep it."""
        n = len(keys)
        rows = np.zeros(n, np.int32)
        cols = np.zeros(n, np.int32)
        keep = np.ones(n, bool)
        if not self.eye_cfg["enabled"] or self.stack is None:
            return rows, cols, keep
        by, bx = self.stack.info.get("bin_deg_approx", (2.5, 2.5))
        es = self.eye_stats
        for i, key in enumerate(keys):
            stt, ax, ay = self.eye_offset_deg(key)
            es["frames"] += 1
            if stt == "drop":
                keep[i] = False
                es["dropped"] += 1
                continue
            if stt == "none":
                es["no_data"] += 1
                continue
            # the frame landed on the retina shifted by the eye rotation: content at screen position
            # p + gaze offset is what the reference-gaze position p saw
            cols[i] = int(round(ax / bx))
            rows[i] = -int(round(ay / by))              # elevation up = towards row 0
            es["max_shift_deg"] = max(es["max_shift_deg"], math.hypot(ax, ay))
            if rows[i] or cols[i]:
                es["shifted"] += 1
        return rows, cols, keep

    def _spikes(self):
        if not self.spk_t:
            return np.zeros(0), np.zeros(0, np.int32)
        if len(self.spk_t) > 1:
            t = np.concatenate(self.spk_t)
            c = np.concatenate(self.spk_c)
            o = np.argsort(t, kind="stable")
            t, c = t[o], c[o]
            self.spk_t, self.spk_c = [t], [c]
        return self.spk_t[0], self.spk_c[0]

    def _trim(self):
        """Forget spikes no pending (or future) frame can use."""
        if not self.spk_t:
            return
        if self.pending:
            keep_from = self.pending[0][1] - 0.5
        else:
            keep_from = self.t_now() - self.late_s   # a frame onset can still arrive a little late
        if self.keep_from_hook is not None:
            k = self.keep_from_hook()
            if k is not None:
                keep_from = min(keep_from, k)
        tot = sum(len(x) for x in self.spk_t)
        if tot < 50000 and len(self.spk_t) < 200:
            return
        t, c = self._spikes()
        i = np.searchsorted(t, keep_from)
        if i > 0:
            self.spk_t, self.spk_c = [t[i:]], [c[i:]]

    # ------------------------------------------------------------------ analysis
    def _stats(self, pol, null=None):
        n = max(self.n_frames, 1)
        if null is None:
            s, ss = (self.s_on, self.ss_on) if pol == "on" else (self.s_off, self.ss_off)
        else:
            s, ss = (self.sn_on[null], self.ssn_on[null]) if pol == "on" else (self.sn_off[null], self.ssn_off[null])
        mu = s / n
        var = np.maximum(ss / n - mu * mu, 0.0)
        # pixels the eye-shifted frames covered only part of the time have a tiny, unreliable variance
        covered = self.cov >= 0.8 * n if self.n_frames else np.ones_like(var, bool)
        return mu, var, (var > 1e-9) & covered

    def _zmaps(self, A, pol, N, null=None):
        """z maps for accumulated sums A (..., C, P) with spike totals N (..., C)."""
        mu, var, valid = self._stats(pol, null)
        Nn = np.maximum(N, 1.0)[..., None]
        z = (A / Nn - mu) / np.sqrt(np.where(valid, var, 1.0) / Nn)
        z[..., ~valid] = 0.0
        z[np.broadcast_to((N <= 0)[..., None], z.shape)] = 0.0
        return z.astype(np.float32)

    def _smooth(self, z, smooth):
        from scipy.ndimage import gaussian_filter
        st = self.stack
        shp = z.shape[:-1] + (st.ny, st.nx)
        z = z.reshape(shp)
        if smooth > 0:
            z = gaussian_filter(z, sigma=(0,) * (len(shp) - 2) + (smooth, smooth), mode="nearest")
        return z

    def analyze(self, score_thr=1.5, min_z=3.0, smooth=0.8):
        """Per-channel summary for the GUI (None until frames are loaded).

        RF score = peak of the channel's smoothed z map / mean peak of its null maps (same spikes,
        shifted frames). Noise channels sit near 1.0; >= score_thr (1.5) with a peak z >= min_z
        counts as a receptive field."""
        if self.stack is None:
            return None
        self.flush()
        st = self.stack
        L, C = self.L, self.C
        real = np.zeros((2, L, C, st.ny, st.nx), np.float32)
        null_pk = np.zeros((2, L, C), np.float32)          # mean null peak per latency window
        null_best = np.zeros((2, C), np.float32)           # mean over shifts of the best window's null peak
        for k, pol in enumerate(("on", "off")):
            A = self.A_on if pol == "on" else self.A_off
            An = self.An_on if pol == "on" else self.An_off
            real[k] = self._smooth(self._zmaps(A, pol, self.N), smooth)
            pk = np.stack([_inner(self._smooth(self._zmaps(An[i], pol, self.N, null=i), smooth))
                           .reshape(L, C, -1).max(axis=2) for i in range(An.shape[0])])   # S, L, C
            null_pk[k] = pk.mean(axis=0)
            null_best[k] = pk.max(axis=1).mean(axis=0)
        # the outermost ring of map pixels is left out of the search: edge bins are partly off-screen
        # and the smoothing pads them, so they produce false peaks
        peak = _inner(real).reshape(2, L, C, -1).max(axis=3)                     # 2, L, C
        best_lag = peak.argmax(axis=1)                                           # 2, C
        pbest = peak.max(axis=1)                                                 # 2, C
        # the same search (best window, best pixel) on real and null maps, so both pick their maximum
        best = np.where(null_best > 0, pbest / np.maximum(null_best, 1e-6), 0.0)
        best[pbest < min_z] = np.minimum(best[pbest < min_z], 1.0)               # weak peaks never count
        self._last_real = real
        self._last_null = null_pk
        res = {"q_on": best[0], "q_off": best[1], "lag_on": best_lag[0], "lag_off": best_lag[1],
               "n_frames": self.n_frames, "n_spikes": self.n_spikes.copy(), "N": self.N.copy(),
               "polarity": np.zeros(C, np.int8), "centre": np.full((C, 2), np.nan),
               "sigma": np.full((C, 2), np.nan), "angle": np.full(C, np.nan),
               "diam": np.full(C, np.nan), "q": np.maximum(best[0], best[1]),
               "fit_on": {}, "fit_off": {}, "q_thr": score_thr}
        for c in range(C):
            fits = {}
            for k, key in ((0, "fit_on"), (1, "fit_off")):
                if best[k, c] >= score_thr:
                    f = fit_blob(_edge_off(real[k, best_lag[k, c], c]), st.x_deg, st.y_deg)
                    if f is not None:
                        f["score"] = float(best[k, c])
                        f["lag"] = int(best_lag[k, c])
                        res[key][c] = f
                        fits[k] = f
            if not fits:
                continue
            if 0 in fits and 1 in fits:
                d = math.hypot(fits[0]["x"] - fits[1]["x"], fits[0]["y"] - fits[1]["y"])
                if d < 0.5 * (fits[0]["d"] + fits[1]["d"]):
                    res["polarity"][c] = POL_ONOFF
                else:
                    res["polarity"][c] = POL_ON if best[0, c] >= best[1, c] else POL_OFF
            else:
                res["polarity"][c] = POL_ON if 0 in fits else POL_OFF
            use = fits[0] if (0 in fits and (1 not in fits or best[0, c] >= best[1, c])) else fits[1]
            res["centre"][c] = (use["x"], use["y"])
            res["sigma"][c] = (use["sx"], use["sy"])
            res["angle"][c] = use["ang"]
            res["diam"][c] = use["d"]
        return res

    def channel_maps(self, c):
        """Maps (2, L, ny, nx) of one channel from the last analyze(), in units of its null peak
        (1.0 = as high as the shuffled maps get); None before the first analysis."""
        real = getattr(self, "_last_real", None)
        if real is None or c >= real.shape[2]:
            return None
        nul = np.maximum(self._last_null[:, :, c], 1e-6)
        return real[:, :, c] / nul[:, :, None, None]

    def state(self):
        """Arrays to save (enough to rebuild every map later)."""
        self.flush()
        d = {"N": self.N, "A_on": self.A_on, "A_off": self.A_off, "n_frames": self.n_frames, "s_on": self.s_on,
             "ss_on": self.ss_on, "s_off": self.s_off, "ss_off": self.ss_off, "lags_ms": np.asarray(self.lags),
             "n_spikes": self.n_spikes}
        if self.stack is not None:
            d.update(x_deg=self.stack.x_deg, y_deg=self.stack.y_deg, grid=np.asarray([self.stack.ny, self.stack.nx]))
        if self.hist_keys:
            st_, ex, ey = [], [], []
            for k in self.hist_keys:
                a, x, y = self.eye_offset_deg(k)
                st_.append({"ok": 0, "none": 1, "drop": 2}[a])
                ex.append(x)
                ey.append(y)
            d.update(frame_stack=np.concatenate(self.hist_frames), frame_counts=np.concatenate(self.hist_cnt),
                     frame_run=np.asarray([k[0] for k in self.hist_keys]),
                     frame_in_run=np.asarray([k[1] for k in self.hist_keys]),
                     eye_status=np.asarray(st_, np.int8), eye_dx_deg=np.asarray(ex), eye_dy_deg=np.asarray(ey),
                     eye_ref_px=np.asarray(self.eye_ref if self.eye_ref else (np.nan, np.nan)),
                     px_per_mm=self.px_per_mm)
        return d


def _shift_frames(S, rows, cols, ny, nx):
    """Binned frames (B, ny*nx) shifted so that out[r, c] = in[r + rows, c + cols]; outside = 0 (grey)."""
    if not np.any(rows) and not np.any(cols):
        return S
    out = np.zeros_like(S)
    img = S.reshape(len(S), ny, nx)
    o = out.reshape(len(S), ny, nx)
    for b in range(len(S)):
        dr, dc = int(rows[b]), int(cols[b])
        if dr == 0 and dc == 0:
            o[b] = img[b]
            continue
        r0, r1 = max(0, -dr), min(ny, ny - dr)
        c0, c1 = max(0, -dc), min(nx, nx - dc)
        if r1 > r0 and c1 > c0:
            o[b, r0:r1, c0:c1] = img[b, r0 + dr:r1 + dr, c0 + dc:c1 + dc]
    return out


def _inner(a):
    """Maps without their outermost ring of pixels (when the map is big enough)."""
    if a.shape[-1] > 4 and a.shape[-2] > 4:
        return a[..., 1:-1, 1:-1]
    return a


def _edge_off(m):
    """A copy of a 2-D map with the outer ring set below everything (for the blob fit)."""
    if m.shape[0] <= 4 or m.shape[1] <= 4:
        return m
    out = m.copy()
    lo = float(m.min()) - 1.0
    out[0, :] = out[-1, :] = lo
    out[:, 0] = out[:, -1] = lo
    return out


def rfm_edge_frames(n_fr, n_rep):
    """Frame numbers (0 .. n_fr * n_rep) at which VisRig's RFM TTL changes level. The level is high on
    even frames (frame index within the repeat); the last entry is the closing edge after the final
    frame (always present, the end of the run is n_fr * n_rep)."""
    k = np.arange(n_fr * n_rep)
    lev = ((k % n_fr) % 2 == 0).astype(np.int8)
    prev = np.concatenate([[0], lev[:-1]])
    ek = k[lev != prev].tolist()
    ek.append(n_fr * n_rep)
    return ek


def rfm_edge_count(n_fr, n_rep):
    """TTL edges VisRig sends for an RFM run (including the final falling edge if the TTL ends high)."""
    k = np.arange(n_fr * n_rep)
    lev = ((k % n_fr) % 2 == 0).astype(np.int8)
    prev = np.concatenate([[0], lev[:-1]])
    return int(np.sum(lev != prev)) + (1 if lev[-1] else 0)


def fit_blob(qmap, x_deg, y_deg, frac=0.5):
    """Centre, size and orientation of the peak in a score map: the connected region above
    frac x peak around the maximum, weighted by its scores (a moment fit - robust and fast).
    Returns dict(x, y, sx, sy, ang, d, peak) in degrees, or None."""
    from scipy.ndimage import label
    pk = float(qmap.max())
    if not np.isfinite(pk) or pk <= 0:
        return None
    iy, ix = np.unravel_index(int(qmap.argmax()), qmap.shape)
    lab, _ = label(qmap >= frac * pk)
    reg = lab == lab[iy, ix]
    w = np.where(reg, qmap - frac * pk, 0.0)
    if w.sum() <= 0:
        return None
    w = w / w.sum()
    X, Y = x_deg, y_deg
    mx, my = float((w * X).sum()), float((w * Y).sum())
    cxx = float((w * (X - mx) ** 2).sum())
    cyy = float((w * (Y - my) ** 2).sum())
    cxy = float((w * (X - mx) * (Y - my)).sum())
    # a single bin has zero spread: give it the bin size
    dx = abs(float(np.median(np.diff(X[0])))) if X.shape[1] > 1 else 1.0
    dy = abs(float(np.median(np.diff(Y[:, 0])))) if Y.shape[0] > 1 else 1.0
    cov = np.array([[cxx + dx * dx / 12, cxy], [cxy, cyy + dy * dy / 12]])
    ev, evec = np.linalg.eigh(cov)
    ev = np.maximum(ev, 1e-6)
    # the region above half max of a Gaussian has sigma_region^2 ~ 0.28 sigma^2 for frac = 0.5
    k = 1.0 / math.sqrt(0.28) if frac == 0.5 else 1.0
    s_minor, s_major = math.sqrt(ev[0]) * k, math.sqrt(ev[1]) * k
    ang = math.degrees(math.atan2(evec[1, 1], evec[0, 1]))
    d = 2.355 * math.sqrt(s_major * s_minor)        # FWHM diameter of the equivalent circle
    return {"x": mx, "y": my, "sx": s_major, "sy": s_minor, "ang": ang, "d": d, "peak": pk}
