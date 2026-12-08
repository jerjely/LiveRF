"""Headless check: synthetic units -> engine -> are the RF centres recovered?"""
import os, sys, time, tempfile
import numpy as np
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from liverf.sim import make_sparse_stack, Population, World
from liverf.probe import default_layout
from liverf.stimulus import ScreenGeometry, load_rfm
from liverf.engine import Engine, Source, rfm_edge_count
from liverf.link import frame_crc

def run(n_frames=600, n_rep=1, bin_deg=2.5, seed=1, drop=(), stray=()):
    d = tempfile.mkdtemp()
    p = make_sparse_stack(os.path.join(d, "f.npy"), n_frames=n_frames, seed=seed)
    geom = ScreenGeometry()
    lay = default_layout("ProbeA")
    pop = Population([lay], geom)
    world = World(pop)
    st = load_rfm(p, geom, bin_deg=bin_deg, use_cache=False)
    eng = Engine([Source("ProbeA", 384, 30000.0, lay)], log=None)
    eng.set_stack(st)
    frames = np.load(p)
    rfm = {"n_frames": n_frames, "frame_h": frames.shape[1], "frame_w": frames.shape[2], "hold_frames": 6,
           "n_repeats": n_rep, "crc0": frame_crc(frames[0])}
    assert eng.run_start({"stimulus": "rfm", "run_name": "T", "fps": 60.0, "rfm": rfm})
    t_end = world.schedule_rfm(0.5, frames, 1600, 900, 6, 60.0, n_rep)
    t = 0.0
    t0 = time.time()
    nttl = 0
    while t < t_end + 0.5:
        sp, tt = world.step(t, t + 0.05)
        t += 0.05
        if sp:
            a = np.asarray(sp)
            eng.feed_spikes(0, a[:, 1].astype(np.int64), a[:, 2].astype(np.int32))
        if tt:
            b = np.asarray(tt)
            keep = []
            for row in b:                         # edges lost on the way (drop: edge numbers) / stray extra edges
                if nttl not in drop:
                    keep.append(row)
                if nttl in stray:
                    keep.append([row[0] + 30, row[1]])
                nttl += 1
            b = np.asarray(keep).reshape(-1, 2) if keep else None
        if tt and b is not None and len(b):
            eng.feed_ttl(0, b[:, 0].astype(np.int64), np.zeros(len(b), np.int16), b[:, 1].astype(np.int8))
        eng.note_latest(0, int(t * 30000))
        eng.process()
    eng.run_end({"summary": {"ttl_edges": rfm_edge_count(n_frames, n_rep)}})
    print("sim+engine %.1fs, ttl edges %d (expected %d), frames used %d / %d" % (
        time.time() - t0, nttl, rfm_edge_count(n_frames, n_rep), eng.n_frames, n_frames * n_rep))
    t1 = time.time()
    res = eng.analyze()
    print("analyze %.2fs" % (time.time() - t1))
    errs, found, sizes = [], 0, []
    for u in pop.units:
        c = u["ch"]
        if res["polarity"][c] > 0:
            found += 1
            errs.append(np.hypot(res["centre"][c, 0] - u["az"], res["centre"][c, 1] - u["el"]))
            sizes.append((res["diam"][c], 2.355 * u["sig"]))
    nonunit = set(range(384)) - {u["ch"] for u in pop.units} - {u["nb"] for u in pop.units}
    false = sum(1 for c in nonunit if res["polarity"][c] > 0)
    errs = np.array(errs)
    sz = np.array(sizes)
    print("units %d, RF found on main channel %d, median centre error %.2f deg, 90%% %.2f deg" % (
        len(pop.units), found, np.median(errs), np.percentile(errs, 90)))
    print("size ratio found/true median %.2f" % np.median(sz[:, 0] / sz[:, 1]))
    print("false RFs on channels without units: %d / %d" % (false, len(nonunit)))
    pols = {"ON":1, "OFF":2, "ONOFF":3}
    agree = np.mean([res["polarity"][u["ch"]] == pols[u["kind"]] for u in pop.units if res["polarity"][u["ch"]] > 0])
    print("polarity agreement %.2f" % agree)
    return eng, res, pop

if __name__ == "__main__":
    run()
    run(n_frames=301, n_rep=2)


def test_band_population_mapped():
    """The simulator's SC band (one long shank, azimuth following depth): LiveRF must map most of the band RFs
    from the synthetic sparse noise, with the right centres, over the whole -55..48 deg azimuth range."""
    import liverf.probe as P
    orig_def, orig_pop = default_layout, Population.__init__
    g = globals()
    g["default_layout"] = lambda name: P.np1_layout(name)
    Population.__init__ = lambda self, layouts, geom, **k: orig_pop(self, layouts, geom, rf_mode="band", seed=4)
    try:
        eng, res, pop = run(n_frames=600, n_rep=2)
    finally:
        g["default_layout"] = orig_def
        Population.__init__ = orig_pop
    assert len(pop.units) >= 120
    hit = [u for u in pop.units if res["polarity"][u["ch"]] > 0]
    err = [np.hypot(res["centre"][u["ch"], 0] - u["az"], res["centre"][u["ch"], 1] - u["el"]) for u in hit]
    print("band: %d / %d mapped, median error %.1f deg" % (len(hit), len(pop.units), np.median(err)))
    assert len(hit) >= 0.6 * len(pop.units)
    assert np.median(err) < 3.0
    az = [res["centre"][u["ch"], 0] for u in hit]
    assert min(az) < -40 and max(az) > 35


def test_lost_ttl_edges_repaired():
    """Edges lost on the way (or a stray extra one) must not shift the frames that follow: the maps must be as good
    as with every edge."""
    eng0, res0, pop = run(n_frames=600, n_rep=1)
    eng1, res1, _ = run(n_frames=600, n_rep=1, drop=(150, 151, 300, 420), stray=(200,))
    n0 = int((res0["polarity"] > 0).sum())
    n1 = int((res1["polarity"] > 0).sum())
    print("RF channels: all edges %d, 4 lost + 1 stray %d; frames %d vs %d" % (n0, n1, eng0.n_frames, eng1.n_frames))
    assert eng1.n_frames == eng0.n_frames
    assert eng1.run["lost"] == 4 and eng1.run["stray"] == 1
    assert n1 >= 0.95 * n0
