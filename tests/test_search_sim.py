"""Stimulus search, offline: synthetic units with known tuning, the simulator plays every block the search
plans, and the search must recover each target unit's polarity, TF, colour, direction and speed."""
import math
import os
import sys

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from liverf.probe import default_layout                            # noqa: E402
from liverf.search import Search, make_targets                     # noqa: E402
from liverf.sim import Population, World, schedule_probe_block     # noqa: E402
from liverf.stimulus import ScreenGeometry                         # noqa: E402


def fake_result(pop, units, n_ch=384):
    """What engine.analyze() would report for channels carrying these units (exact RF positions)."""
    pol = np.zeros(n_ch, int)
    fit_on, fit_off = {}, {}
    for u in units:
        f = {"x": u["az"], "y": u["el"], "d": 2.355 * u["sig"], "score": 3.0, "lag": 1}
        if u["kind"] == "ON":
            pol[u["ch"]] = 1
            fit_on[u["ch"]] = f
        elif u["kind"] == "OFF":
            pol[u["ch"]] = 2
            fit_off[u["ch"]] = f
        else:
            pol[u["ch"]] = 3
            fit_on[u["ch"]] = f
            fit_off[u["ch"]] = dict(f, score=2.5)
    return {"polarity": pol, "fit_on": fit_on, "fit_off": fit_off, "q": np.ones(n_ch)}


def pick_units(pop, n=2, kinds=None):
    """n units whose RFs are far apart (and far from every other unit), so each target holds one unit."""
    chosen = []
    for u in sorted(pop.units, key=lambda u: -u["gain"]):
        if kinds and u["kind"] not in kinds:
            continue
        d_u = 2.355 * u["sig"]
        crowd = [v for v in pop.units if v is not u and math.hypot(v["az"] - u["az"], v["el"] - u["el"]) < d_u]
        if crowd:
            continue
        if all(math.hypot(u["az"] - c["az"], u["el"] - c["el"]) > 2.355 * (u["sig"] + c["sig"]) for c in chosen):
            chosen.append(u)
        if len(chosen) == n:
            break
    return chosen


def play_until_done(srch, world, sent, t_now=0.0):
    """Play every block the search sends in the simulated world until it is done; returns the end time."""
    while srch.state not in ("done", "stopped"):
        srch.tick(t_now, lambda: (np.zeros(0), np.zeros(0, np.int32)), lambda: (True, ""))
        assert srch.state == "sent" and sent, srch.state
        blk = sent.pop()
        srch.run_start({"stimulus": "probe", "block_id": blk["block_id"], "run_name": "x", "fps": 60.0})
        t_end = schedule_probe_block(world, blk, t_now + 0.2)
        spk_t, spk_c = [], []
        t = t_now
        while t < t_end + 0.5:
            sp, ttl = world.step(t, t + 0.5)
            for _, s_, c in sp:
                spk_t.append(s_ / world.fs)
                spk_c.append(c)
            for s_, lv in ttl:
                srch.edge(s_ / world.fs, lv)
            t += 0.5
        srch.run_end({"block_id": blk["block_id"], "summary": {}})
        ts, cs = np.asarray(spk_t), np.asarray(spk_c, np.int32)
        o = np.argsort(ts)
        srch.tick(t, lambda: (ts[o], cs[o]), lambda: (True, ""))
        t_now = t
    return t_now


def run_search(dims, seed=3, n_units=2, cfg_extra=None, kinds=None, keep_world=False):
    geom = ScreenGeometry()
    pop = Population([default_layout("ProbeA")], geom, seed=seed)
    # spread the units out so isolated ones exist
    rng = np.random.default_rng(seed)
    for u in pop.units:
        u["az"] = float(rng.uniform(-60, 60))
        u["el"] = float(rng.uniform(-30, 35))
        u["nb"] = u["ch"]
    world = World(pop, noise_hz=0.0)
    units = pick_units(pop, n_units, kinds)
    assert len(units) == n_units, "could not find isolated units"
    res = fake_result(pop, units)
    targets, notes = make_targets([u["ch"] for u in units], res)
    assert len(targets) == n_units, notes
    sent = []
    srch = Search(log=lambda *a: None, send=sent.append)
    cfg = {"dims": dims, "reps": 4, "max_reps": 8, "noise_s": 40.0}
    cfg.update(cfg_extra or {})
    srch.start(targets, cfg, fps=60.0)
    srch._world, srch._sent = world, sent
    srch._t = play_until_done(srch, world, sent)
    return srch, units, targets


def _unit_of(target, units):
    return [u for u in units if u["ch"] in target["channels"]][0]


def test_contrast_tf_color():
    srch, units, targets = run_search(["contrast", "tf", "color"])
    for tg in srch.targets:
        u = _unit_of(tg, units)
        r = tg["results"]
        print(tg["id"], u["kind"], "c50 %.2f tf %.1f wG %.2f wB %.2f" % (u["c50"], u["tf_pref"], u["w_green"],
                                                                        u["w_blue"]), "|", srch.summary_text(tg))
        want = {"ON": "ON", "OFF": "OFF", "ONOFF": "ON-OFF"}[u["kind"]]
        if r["contrast"]["resolved"] and want != "ON-OFF":
            assert r["contrast"]["polarity"] == want
        if r["tf"]["resolved"]:
            assert abs(math.log2(max(r["tf"]["best"], 0.25) / u["tf_pref"])) <= 2.0      # within two steps of the grid
        if r["color"]["resolved"] and abs(abs(u["w_green"]) - abs(u["w_blue"])) >= 0.25:
            pref = "green" if abs(u["w_green"]) >= abs(u["w_blue"]) else "blue"
            assert (r["color"]["index"] > 0) == (pref == "green"), r["color"]


    assert any(tg["results"]["contrast"]["resolved"] for tg in srch.targets)


def test_direction_speed():
    srch, units, targets = run_search(["contrast", "direction", "speed"], seed=5)
    for tg in srch.targets:
        u = _unit_of(tg, units)
        r = tg["results"]
        print(tg["id"], u["kind"], "ds %s dir %.0f speed %.0f" % (u["ds"], u["dir_pref"], u["speed_pref"]), "|",
              srch.summary_text(tg))
        if u["ds"] and r["direction"]["resolved"]:
            err = abs((r["direction"]["best"] - u["dir_pref"] + 180) % 360 - 180)
            assert err <= 67.5, err          # within 1.5 steps of the 8-direction grid
            assert r["direction"]["dsi"] > 0.12        # model DSI ~0.29 for DS units, ~0.03 for the others
        if r["speed"]["resolved"]:
            assert abs(math.log2(r["speed"]["best"] / u["speed_pref"])) <= 1.6


    assert any(tg["results"]["direction"]["resolved"] for tg in srch.targets)


def _blob_tuning(u, tg, sigmas, cfg):
    """Ground truth: mean model rate of unit u to each blob size (many seeds), patch as the search plans it."""
    from liverf.sim import stim_rates
    size = round(max(6.0, cfg["blob_scale"] * tg["diam"]), 2)
    out = []
    for sg in sigmas:
        st = {"kind": "blobs", "contrast": cfg["blob_contrast"], "size": size, "size_y": size,
              "px_deg": cfg["blob_px_deg"], "sigma_deg": sg, "hold": cfg["blob_hold"]}
        out.append(np.mean([stim_rates(u, dict(st, seed=s), (tg["azi"], tg["ele"]), cfg["blob_s"]).mean()
                            for s in range(40)]))
    return np.asarray(out)


def test_spatial_blob_size():
    """Blob noise at several blur sizes: the preferred size found must match the model unit's (centre-surround)
    size tuning - the best size or one whose true response is within 15 % of it."""
    srch, units, targets = run_search(["spatial"], seed=8, n_units=3, cfg_extra={"reps": 6, "max_reps": 10})
    sig = list(srch.cfg["blob_sigmas"])
    n_ok = 0
    for tg in srch.targets:
        u = _unit_of(tg, units)
        r = tg["results"]["spatial"]
        truth = _blob_tuning(u, tg, sig, srch.cfg)
        print(tg["id"], u["kind"], "c_frac %.2f surr %.2f" % (u["c_frac"], u["surr_w"]), np.round(truth, 1), "|",
              r["text"])
        if r["resolved"]:
            n_ok += 1
            assert truth[sig.index(r["best"])] >= 0.8 * truth.max(), (r["best"], truth)
    assert n_ok >= 2
    # the preferred blob size goes into the recorded battery
    for tg in srch.targets:
        if tg["results"]["spatial"]["resolved"]:
            keys = [k for k, _ in srch.battery_conditions(tg)]
            assert "pref_blobs" in keys and "other_blobs" in keys


if __name__ == "__main__":
    test_contrast_tf_color()
    test_direction_speed()
    test_spatial_blob_size()
    print("ok")


def test_stop_from_visrig_ends_search():
    """VisRig's Stop ends the block with aborted: the search must stop, not move on to the next block."""
    from liverf.search import manual_targets
    tg, _ = manual_targets([(0, 0, 10)], [0, 1])
    sent = []
    s = Search(log=lambda *a: None, send=sent.append)
    s.start(tg, {"dims": ["contrast", "tf"], "reps": 2}, fps=60.0)
    s.tick(0.0, lambda: (np.zeros(0), np.zeros(0, np.int32)), lambda: (True, ""))
    blk = sent.pop()
    s.run_start({"stimulus": "probe", "block_id": blk["block_id"], "fps": 60.0})
    s.edge(1.0, 1)
    s.run_end({"block_id": blk["block_id"], "summary": {"aborted": True}})
    assert s.state == "stopped"
    s.tick(10.0, lambda: (np.zeros(0), np.zeros(0, np.int32)), lambda: (True, ""))
    assert not sent, "no new block after a stop"


def test_stop_in_liverf_survives_run_end():
    """LiveRF's Stop, then VisRig reports the end of the block it was playing: still stopped."""
    from liverf.search import manual_targets
    tg, _ = manual_targets([(0, 0, 10)], [0, 1])
    sent = []
    s = Search(log=lambda *a: None, send=sent.append)
    s.start(tg, {"dims": ["contrast", "tf"], "reps": 2}, fps=60.0)
    s.tick(0.0, lambda: (np.zeros(0), np.zeros(0, np.int32)), lambda: (True, ""))
    blk = sent.pop()
    s.run_start({"stimulus": "probe", "block_id": blk["block_id"], "fps": 60.0})
    s.stop()
    s.run_end({"block_id": blk["block_id"], "summary": {"aborted": True}})
    s.tick(10.0, lambda: (np.zeros(0), np.zeros(0, np.int32)), lambda: (True, ""))
    assert s.state == "stopped" and not sent


def _band_result(n=126, seed=0):
    """126 RFs along an SC-like band (azimuth -55..48 deg, elevation -15..-38), diameters ~8-17 deg."""
    rng = np.random.default_rng(seed)
    az = np.sort(rng.uniform(-55, 48, n))
    el = -22 + 8 * np.sin(az / 30.0) - 0.1 * np.maximum(az - 10, 0) + rng.normal(0, 2.5, n)
    dd = np.clip(rng.normal(10.8, 1.8, n), 8, 17)
    pol = np.zeros(384, int)
    fit_on = {}
    for i in range(n):
        pol[i] = 1
        fit_on[i] = {"x": az[i], "y": el[i], "d": dd[i], "score": 2.0 + rng.random(), "lag": 1}
    return {"polarity": pol, "fit_on": fit_on, "fit_off": {}, "q": np.ones(384)}, n


def test_tiling_rounds_cover_band():
    from liverf.search import guard_gap, tile_targets
    res, n = _band_result()
    covered, rounds = set(), []
    for r in range(4):
        tg, notes, left = tile_targets(range(n), res, exclude=covered)
        if not tg:
            break
        # targets never closer than RF + guard
        for i in range(len(tg)):
            for j in range(i + 1, len(tg)):
                dist = math.hypot(tg[i]["azi"] - tg[j]["azi"], tg[i]["ele"] - tg[j]["ele"])
                assert dist >= tg[i]["diam"] + guard_gap(None, tg[i]["diam"]) - 1e-6
        got = {c for t in tg for c in t["channels"]}
        assert not (got & covered)
        covered |= got
        rounds.append((len(tg), len(got)))
        print("round", r + 1, notes[-1])
    print(rounds)
    assert rounds[0][1] >= 0.4 * n                        # the first round already covers a good part
    assert len(covered) >= 0.9 * n and len(rounds) <= 4


def test_recorded_battery():
    """Battery after a search: one block flagged for recording, labelled trials, preferred > opposite."""
    srch, units, targets = run_search(["contrast", "direction", "speed"], seed=5)
    assert srch.start_battery({"battery_reps": 8})
    blocks = []
    real_send = srch.send
    srch.send = lambda b: (blocks.append(b), real_send(b))
    play_until_done(srch, srch._world, srch._sent, srch._t)
    assert srch.state == "done" and len(blocks) == 1
    blk = blocks[0]
    assert blk["record"] is True and blk["name"] == "battery"
    assert all("labels" in tr for tr in blk["trials"])
    labels = {lab for tr in blk["trials"] for lab in tr["labels"].values()}
    assert {"pref_step", "opp_step", "pref_move", "null_move"} <= labels, labels
    assert srch.cfg["dims"] == ["contrast", "direction", "speed"]          # search dims restored
    for tg in srch.targets:
        u = _unit_of(tg, units)
        r = tg["results"]["battery"]
        m = dict(zip(r["keys"], r["mean"]))
        print(tg["id"], u["kind"], "ds", u["ds"], {k: round(v, 1) for k, v in m.items()})
        if tg["results"]["contrast"].get("resolved"):
            assert m["pref_step"] > m["opp_step"]
        if u["ds"] and tg["results"]["direction"].get("resolved"):
            assert m["pref_move"] > m["null_move"]
        assert str(tg["channels"][0]) in tg["units"] and "battery" in tg["units"][str(tg["channels"][0])]


def test_band_sim_tiling_and_search():
    """On the simulator's SC band (one long shank): tiling must give several non-overlapping targets per round,
    and a contrast + blob search over them must run to the end with a response in most targets."""
    from liverf.probe import np1_layout
    from liverf.search import tile_targets
    lay = np1_layout("ProbeA")
    pop = Population([lay], ScreenGeometry(), rf_mode="band", seed=4)
    world = World(pop, noise_hz=0.0)
    res = fake_result(pop, pop.units)
    tg, notes, left = tile_targets([u["ch"] for u in pop.units], res, {"min_channels": 2}, set(), 12)
    print("band round 1: %d targets, %d channels" % (len(tg), sum(len(t["channels"]) for t in tg)))
    assert len(tg) >= 5
    for i, a in enumerate(tg):
        for b in tg[i + 1:]:
            assert math.hypot(a["azi"] - b["azi"], a["ele"] - b["ele"]) >= 0.5 * (a["diam"] + b["diam"])
    sent = []
    srch = Search(log=lambda *a: None, send=sent.append)
    srch.start(tg[:6], {"dims": ["contrast", "spatial"], "reps": 4, "max_reps": 6, "seed": 1}, fps=60.0)
    play_until_done(srch, world, sent)
    ok = sum(bool(t["results"]["spatial"].get("resolved")) for t in srch.targets)
    print("spatial resolved in %d / %d targets" % (ok, len(srch.targets)))
    assert srch.state == "done" and ok >= len(srch.targets) // 2
