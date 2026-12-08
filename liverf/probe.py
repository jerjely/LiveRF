"""Channel positions on the probe(s).

The real layout comes from an Open Ephys settings.xml (read with probeinterface), because which 384
of a 4-shank NP2.0's 5120 sites are recorded depends on the electrode configuration chosen in the
OneBox / Neuropixels plugin. Without one, "Auto" reads the layout from Open Ephys's own live config
on this PC (recoveryConfig.xml), so a probe swap is picked up by itself. Failing that, the stream's
probe type (Neuropixels 1.0, 2.0 single shank, 2.0 four shanks) gives the bank-0 layout.
"""
from __future__ import annotations

import os

import numpy as np


class ProbeLayout:
    def __init__(self, name, x_um, y_um, shank, source="default"):
        self.name = name
        self.x = np.asarray(x_um, dtype=np.float64)
        self.y = np.asarray(y_um, dtype=np.float64)
        self.shank = np.asarray(shank, dtype=np.int32)
        self.source = source

    @property
    def n(self):
        return len(self.x)

    def to_dict(self):
        return {"name": self.name, "x": self.x.tolist(), "y": self.y.tolist(), "shank": self.shank.tolist(),
                "source": self.source}

    @classmethod
    def from_dict(cls, d):
        return cls(d["name"], d["x"], d["y"], d["shank"], d.get("source", "saved"))


def default_layout(name, n=384, n_shanks=4, shank_pitch=250.0, col_pitch=32.0, row_pitch=15.0):
    per = n // n_shanks
    c = np.arange(n)
    sh = np.minimum(c // per, n_shanks - 1)
    k = c - sh * per
    row = k // 2
    col = k % 2
    return ProbeLayout(name, sh * shank_pitch + col * col_pitch, row * row_pitch, sh, source="stand-in 4-shank layout")


# Probe type choices for a stream (Setup -> Connections). "auto" reads the layout Open Ephys is using right
# now (its recovery config on this PC); the others are the bank-0 layouts of each probe, used when no
# settings.xml / Open Ephys config is available.
PROBE_TYPES = [
    ("auto", "Auto (from Open Ephys)"),
    ("np1", "Neuropixels 1.0 (1 shank)"),
    ("np2_1", "Neuropixels 2.0, 1 shank"),
    ("np2_4", "Neuropixels 2.0, 4 shanks"),
]
PROBE_LABEL = dict(PROBE_TYPES)


def np1_layout(name, n=384):
    """Neuropixels 1.0, bank 0: 2 sites per row, 20 um rows, columns staggered (16/48 um, then 0/32 um)."""
    c = np.arange(n)
    row = c // 2
    col = c % 2
    x = np.where(row % 2 == 0, 16.0, 0.0) + 32.0 * col
    return ProbeLayout(name, x, row * 20.0, np.zeros(n, np.int32), source=PROBE_LABEL["np1"])


def np2_single_layout(name, n=384):
    """Neuropixels 2.0 single shank, bank 0: 2 columns 32 um apart, 15 um rows."""
    c = np.arange(n)
    return ProbeLayout(name, 32.0 * (c % 2), (c // 2) * 15.0, np.zeros(n, np.int32), source=PROBE_LABEL["np2_1"])


def preset_layout(name, kind, n=384):
    if kind == "np1":
        return np1_layout(name, n)
    if kind == "np2_1":
        return np2_single_layout(name, n)
    lay = default_layout(name, n)
    if kind == "np2_4":
        lay.source = PROBE_LABEL["np2_4"]
    return lay


def openephys_live_configs():
    """Open Ephys GUI's own saved configs on this PC, newest-first: recoveryConfig.xml is rewritten whenever
    the signal chain or probe settings change, lastConfig.xml when the GUI closes."""
    base = os.environ.get("LOCALAPPDATA")              # Windows; Open Ephys keeps its configs there
    cands = []
    if base:
        for api in ("configs-api10", "configs-api9", "configs-api8"):
            d = os.path.join(base, "Open Ephys", api)
            for f in ("recoveryConfig.xml", "lastConfig.xml"):
                p = os.path.join(d, f)
                if os.path.exists(p):
                    cands.append(p)
    return sorted(cands, key=lambda p: os.path.getmtime(p), reverse=True)


def describe(lay):
    n_sh = len(np.unique(lay.shank))
    span = float(lay.y.max() - lay.y.min()) if lay.n else 0.0
    return "%d channels, %d shank%s, %.0f um" % (lay.n, n_sh, "" if n_sh == 1 else "s", span)


def same_layout(a, b):
    return (a is not None and b is not None and a.n == b.n and np.allclose(a.x, b.x) and np.allclose(a.y, b.y)
            and np.array_equal(a.shank, b.shank))


def layout_from_settings(path, stream_name):
    """Positions from an Open Ephys settings.xml for the probe whose stream name contains
    `stream_name` (e.g. "ProbeA")."""
    import probeinterface as pi
    reader = getattr(pi, "read_openephys_neuropixels", None) or pi.read_openephys
    probe = reader(path, stream_name=stream_name)
    pos = np.asarray(probe.contact_positions, dtype=np.float64)
    ids = probe.shank_ids
    try:
        shank = np.asarray([int(s) if str(s) != "" else 0 for s in ids], dtype=np.int32)
    except (TypeError, ValueError):
        shank = np.zeros(len(pos), np.int32)
    order = np.arange(len(pos))
    dci = getattr(probe, "device_channel_indices", None)
    if dci is not None and len(dci) == len(pos) and np.all(np.asarray(dci) >= 0):
        order = np.argsort(np.asarray(dci))          # row k of the result = recorded channel k
    return ProbeLayout(stream_name, pos[order, 0], pos[order, 1], shank[order], source=path)
