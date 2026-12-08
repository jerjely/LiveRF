"""Saccades in the simulation: maps with and without the eye correction."""
import os, sys, tempfile, time
import numpy as np
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from liverf.sim import make_sparse_stack, Population, World, make_gaze
from liverf.probe import default_layout
from liverf.stimulus import ScreenGeometry, load_rfm
from liverf.engine import Engine, Source, rfm_edge_count
from liverf.link import frame_crc

def summary(eng, pop, label):
    res = eng.analyze()
    found = [u for u in pop.units if res["polarity"][u["ch"]] > 0]
    err = [np.hypot(res["centre"][u["ch"], 0] - u["az"], res["centre"][u["ch"], 1] - u["el"]) for u in found]
    sc = np.median([res["q"][u["ch"]] for u in pop.units])
    non = set(range(384)) - {u["ch"] for u in pop.units} - {u["nb"] for u in pop.units}
    fp = sum(1 for c in non if res["polarity"][c] > 0)
    label += " FP %d/%d" % (fp, len(non))
    print("%-32s RFs on %2d/%d units, median error %.2f deg, median score %.2f, dropped %d" % (
        label, len(found), len(pop.units), np.median(err), sc, eng.n_dropped))
    return res

def main(n=400, rep=3):
    d = tempfile.mkdtemp()
    p = make_sparse_stack(os.path.join(d, "f.npy"), n_frames=n, seed=3)
    geom = ScreenGeometry(); lay = default_layout("ProbeA")
    pop = Population([lay], geom, seed=5); world = World(pop)
    st = load_rfm(p, geom, bin_deg=2.5, use_cache=False)
    eng = Engine([Source("ProbeA", 384, 30000.0, lay)], log=None); eng.set_stack(st)
    frames = np.load(p)
    rfm = {"n_frames": n, "frame_h": frames.shape[1], "frame_w": frames.shape[2], "hold_frames": 6,
           "n_repeats": rep, "crc0": frame_crc(frames[0])}
    eng.run_start({"stimulus": "rfm", "run_name": "T", "fps": 60.0, "rfm": rfm, "eye_tracking": True})
    gaze = make_gaze(n * rep, seed=11)
    print("gaze sd: x %.1f, y %.1f deg" % tuple(gaze.std(0)))
    t_end = world.schedule_rfm(0.5, frames, 1600, 900, 6, 60.0, rep, gaze=gaze)
    ppm, R, ref = 40.0, 1.25, (320.0, 240.0)
    cx = ref[0] + ppm * R * np.sin(np.radians(gaze[:, 0]))
    cy = ref[1] - ppm * R * np.sin(np.radians(gaze[:, 1]))
    valid = np.random.default_rng(1).random(n * rep) > 0.02
    t = 0.0; sent = 0
    while t < t_end + 0.5:
        sp, tt = world.step(t, t + 0.05); t += 0.05
        if sp:
            a = np.asarray(sp); eng.feed_spikes(0, a[:, 1].astype(np.int64), a[:, 2].astype(np.int32))
        if tt:
            b = np.asarray(tt); eng.feed_ttl(0, b[:, 0].astype(np.int64), np.zeros(len(b), np.int16), b[:, 1].astype(np.int8))
        upto = min(n * rep, max(0, int((t - 0.5 - 0.3) / 0.1)))      # eye data arrives ~0.3 s late
        if upto > sent:
            ks = np.arange(sent, upto)
            eng.feed_eye("T", ks, cx[ks], cy[ks], valid[ks], ppm); sent = upto
        eng.note_latest(0, int(t * 30000)); eng.process()
    eng.run_end({"summary": {"ttl_edges": rfm_edge_count(n, rep)}})
    print("eye stats", eng.eye_stats)
    summary(eng, pop, "eye correction ON")
    eng.set_eye_config(enabled=False); eng.rebuild()
    summary(eng, pop, "eye correction OFF")

if __name__ == "__main__":
    main()
