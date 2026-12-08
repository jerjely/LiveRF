"""Offline self-test: python live_rf.py --selftest

1. TTL edge bookkeeping matches VisRig's RFM TTL (also with an odd number of frames and repeats).
2. Synthetic SC units -> engine: receptive fields found at the right place, few false ones.
3. Simulated saccades: eye-corrected maps beat uncorrected ones.
4. Fake Open Ephys over real ZMQ -> receiver process: spikes and TTLs arrive, continuous data filtered.
5. VisRig link over UDP loopback: reliable delivery and duplicate filtering.
"""
from __future__ import annotations

import multiprocessing as mp
import os
import queue
import sys
import tempfile
import time

import numpy as np


class Log:
    def __init__(self):
        self.ok = True

    def check(self, cond, text):
        print(("PASS  " if cond else "FAIL  ") + text, flush=True)
        self.ok = self.ok and bool(cond)


def t_edges(log):
    from .engine import rfm_edge_count, rfm_edge_frames
    ek = rfm_edge_frames(4, 2)            # levels H L H L | H L H L -> edge every frame
    log.check(ek == [0, 1, 2, 3, 4, 5, 6, 7, 8] and rfm_edge_count(4, 2) == 8,
              "even frame count: one TTL edge per frame, last frame low -> no closing edge")
    ek = rfm_edge_frames(3, 2)            # H L H | H L H -> no edge at frame 3
    log.check(ek == [0, 1, 2, 4, 5, 6] and rfm_edge_count(3, 2) == 6,
              "odd frame count: TTL stays high into the next repeat (no edge), closing edge after the last frame")


def t_engine(log):
    from .engine import Engine, Source, rfm_edge_count
    from .link import frame_crc
    from .probe import default_layout
    from .sim import Population, World, make_sparse_stack
    from .stimulus import ScreenGeometry, load_rfm
    d = tempfile.mkdtemp()
    p = make_sparse_stack(os.path.join(d, "f.npy"), n_frames=400, seed=3)
    geom = ScreenGeometry()
    lay = default_layout("ProbeA")
    pop = Population([lay], geom, seed=5)
    world = World(pop)
    st = load_rfm(p, geom, bin_deg=2.5, use_cache=False)
    eng = Engine([Source("ProbeA", 384, 30000.0, lay)], log=None)
    eng.set_stack(st)
    frames = np.load(p)
    n_rep = 3
    rfm = {"n_frames": 400, "frame_h": frames.shape[1], "frame_w": frames.shape[2], "hold_frames": 6,
           "n_repeats": n_rep, "crc0": frame_crc(frames[0])}
    eng.run_start({"stimulus": "rfm", "run_name": "T", "fps": 60.0, "rfm": rfm})
    t_end = world.schedule_rfm(0.5, frames, 1600, 900, 6, 60.0, n_rep)
    t = 0.0
    t0 = time.time()
    while t < t_end + 0.5:
        sp, tt = world.step(t, t + 0.05)
        t += 0.05
        if sp:
            a = np.asarray(sp)
            eng.feed_spikes(0, a[:, 1].astype(np.int64), a[:, 2].astype(np.int32))
        if tt:
            b = np.asarray(tt)
            eng.feed_ttl(0, b[:, 0].astype(np.int64), np.zeros(len(b), np.int16), b[:, 1].astype(np.int8))
        eng.note_latest(0, int(t * 30000))
        eng.process()
    eng.run_end({"summary": {"ttl_edges": rfm_edge_count(400, n_rep)}})
    log.check(eng.run["edges"] == rfm_edge_count(400, n_rep) and eng.n_frames + eng._buf_n == 400 * n_rep,
              "all %d frames of a 3-repeat run mapped from the TTL edges (%.1f s for %.0f s of data)" % (
                  400 * n_rep, time.time() - t0, t_end))
    res = eng.analyze()
    units = [u for u in pop.units]
    found = [u for u in units if res["polarity"][u["ch"]] > 0]
    err = np.array([np.hypot(res["centre"][u["ch"], 0] - u["az"], res["centre"][u["ch"], 1] - u["el"]) for u in found])
    nonunit = set(range(384)) - {u["ch"] for u in units} - {u["nb"] for u in units}
    false = sum(1 for c in nonunit if res["polarity"][c] > 0)
    log.check(len(found) >= 0.85 * len(units), "receptive fields found on %d / %d unit channels" % (len(found), len(units)))
    log.check(len(err) and np.median(err) < 4.0, "median RF centre error %.1f deg (bins 2.5 deg)" % (
        np.median(err) if len(err) else -1))
    log.check(false <= 0.05 * len(nonunit), "false RFs on noise-only channels: %d / %d" % (false, len(nonunit)))


def t_eye(log):
    """Saccades: the eye-corrected maps must place RFs better than uncorrected ones."""
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tests"))
    import io
    import contextlib
    from test_eye import main as eye_main
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        eye_main(n=300, rep=3)
    out = buf.getvalue()
    errs = {}
    for line in out.splitlines():
        if "median error" in line:
            errs["ON" if "ON " in line else "OFF"] = float(line.split("median error")[1].split("deg")[0])
    log.check(errs.get("ON", 99) < errs.get("OFF", 0),
              "eye correction with saccades: median RF centre error %.1f deg corrected vs %.1f deg uncorrected" % (
                  errs.get("ON", -1), errs.get("OFF", -1)))


def t_zmq(log):
    from .oe_source import receiver_main
    from .probe import default_layout
    from .sim import FakeOpenEphys, Population, World
    from .stimulus import ScreenGeometry
    world = World(Population([default_layout("ProbeA")], ScreenGeometry()), noise_hz=20.0)
    port = 15556
    oe = FakeOpenEphys(world, 1, port, ttl_line=2)
    oe.start()
    frames = np.zeros((10, 9, 16), np.float32)
    q = mp.Queue()
    ev = mp.Event()
    pr = mp.Process(target=receiver_main, args=([{"host": "127.0.0.1", "port": port, "name": "ProbeA"}], q, ev),
                    daemon=True)
    pr.start()
    t0 = time.time()
    n_sp = n_tt = 0
    lines = set()
    hb = False
    t_sched = None
    while time.time() - (t_sched or t0) < (6 if t_sched else 20):
        try:
            m = q.get(timeout=0.2)
        except queue.Empty:
            continue
        if m[0] == "spikes" and t_sched is None:     # the receiver is listening: now play the TTLs
            world.schedule_rfm(oe.now() + 0.3, frames, 1600, 900, 6, 60.0, 1)
            t_sched = time.time()
        if m[0] == "spikes":
            n_sp += len(m[2])
            if np.any((m[3] < 0) | (m[3] >= 384)):
                n_sp = -10 ** 9
        elif m[0] == "ttl":
            n_tt += len(m[2])
            lines |= set(int(x) for x in m[3])
        elif m[0] == "status":
            hb = hb or m[2].get("heartbeat")
    ev.set()
    pr.join(2)
    oe.stop()
    log.check(n_sp > 1000, "spikes received through ZMQ: %d (electrode names -> channels 0..383)" % n_sp)
    log.check(n_tt == 10 and lines == {2}, "TTL events received: %d on line(s) %s (10 expected on line 2)" % (
        n_tt, sorted(lines)))
    log.check(hb and "LiveRF" in oe.clients, "heartbeat answered by the (fake) ZMQ Interface")


def t_link(log):
    from .link import Link
    a = Link("VisRig", 47711, ("127.0.0.1", 47710))
    b = Link("LiveRF", 47710, ("127.0.0.1", 47711))
    a.send("run_start", reliable=True, stimulus="rfm", run_name="X")
    b.send("set_spot", reliable=True, azi=12.5, ele=-3.0)
    time.sleep(0.6)
    got_b = [m for m in b.recv() if m.get("type") == "run_start"]
    got_a = [m for m in a.recv() if m.get("type") == "set_spot"]
    log.check(len(got_b) == 1 and len(got_a) == 1 and got_a[0]["azi"] == 12.5 and not a.pending and not b.pending,
              "VisRig link: messages delivered once each and acknowledged")
    a.close()
    b.close()


def t_search(log):
    from .probe_protocol import blob_image, validate_block, PROBE_CAP
    im = blob_image(3, 0, 40, 40, 4.0)
    log.check(abs(float(im.mean())) < 0.02 and im.min() >= -1 and im.max() <= 1,
              "blob noise (%s): mean grey, within black..white" % PROBE_CAP)
    from .sim import Population
    from .probe import np1_layout
    from .stimulus import ScreenGeometry
    from .search import Search, tile_targets
    pop = Population([np1_layout("ProbeA")], ScreenGeometry(), rf_mode="band", seed=4)
    res = {"polarity": np.zeros(384, int), "fit_on": {}, "fit_off": {}, "q": np.ones(384)}
    for u in pop.units:                        # what the maps would report for these units
        res["polarity"][u["ch"]] = 1
        res["fit_on"][u["ch"]] = {"x": u["az"], "y": u["el"], "d": 2.355 * u["sig"], "score": 3.0, "lag": 1}
    tg, notes, left = tile_targets([u["ch"] for u in pop.units], res, {"min_channels": 2}, set(), 12)
    log.check(len(tg) >= 4, "stimulus search: %d non-overlapping targets on a simulated SC band" % len(tg))
    sent = []
    srch = Search(log=lambda *a: None, send=sent.append)
    srch.start(tg[:2], {"dims": ["contrast"], "reps": 2, "max_reps": 2, "seed": 1}, fps=60.0)
    srch.tick(0.0, lambda: (np.zeros(0), np.zeros(0, int)), lambda: (True, ""))
    if sent:
        validate_block(sent[-1])
    log.check(bool(sent), "stimulus search: first block planned and valid")


def t_gui(log):
    """The main window opens (offscreen if there is no display) and closes."""
    if not os.environ.get("DISPLAY") and sys.platform.startswith("linux"):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6 import QtWidgets
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    from .gui import theme
    from .gui.main import MainWindow
    theme.apply_theme(app)
    w = MainWindow()
    w.show()
    t0 = time.time()
    while time.time() - t0 < 2.0:
        app.processEvents()
        time.sleep(0.02)
    w._open_search()
    app.processEvents()
    ok = w.search_win is not None
    if ok:
        w.search_win.close()
    w.core.stop()
    w.close()
    app.processEvents()
    log.check(ok, "main window and stimulus-search window open")


def main(out=None):
    import faulthandler
    if out:                                    # the built (windowed) app has no console: write a report file
        f = open(out, "w", encoding="utf-8", buffering=1)
        sys.stdout = sys.stderr = f
        faulthandler.enable(open(out + ".crash.txt", "w"))
    from . import __version__
    log = Log()
    print("LiveRF self-test, version %s\n" % __version__, flush=True)
    for f in (t_edges, t_engine, t_eye, t_zmq, t_link, t_search, t_gui):
        try:
            f(log)
        except Exception as e:
            import traceback
            traceback.print_exc()
            log.check(False, "%s crashed: %s" % (f.__name__, e))
    print("\nSELF-TEST " + ("ALL PASSED" if log.ok else "SOME CHECKS FAILED"), flush=True)
    return 0 if log.ok else 1


if __name__ == "__main__":
    sys.exit(main())
