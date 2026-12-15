"""End to end over real sockets: simulator (fake Open Ephys ZMQ + fake VisRig UDP) -> Core: an RFM run, then a
short stimulus search on the best RF channels; the search must finish with responses for every target."""
import copy, os, subprocess, sys, time
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import numpy as np
from liverf import settings as sm
from liverf.core import Core
from liverf.sim import sim_frames_path

FAST = {"dims": ["contrast", "direction", "spatial"], "reps": 3, "max_reps": 6, "step_s": 0.6, "iti_s": 0.6,
        "contrasts": [0.5, 1.0], "n_dirs": 4, "speed0": 40.0, "blob_sigmas": [0.5, 3.0], "blob_s": 1.0}


def main():
    frames = sim_frames_path()
    s = copy.deepcopy(sm.DEFAULTS)
    s.update(ttl_mode="digital", delay_ms=0.0)
    s.update(oe_host="127.0.0.1", visrig_host="127.0.0.1", frames_path=frames, analysis_s=3.0,
             oe_http_port=37498, rec_pre_s=2.0, rec_post_s=2.0)
    s["sources"][0]["probe"] = "np1"
    sim = subprocess.Popen([sys.executable, "live_rf.py", "--sim", "--runs", "1", "--no-eye"], stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, text=True)
    core = Core(s)
    core.start()
    core.send("load_frames", frames)
    t0 = time.time()
    while time.time() - t0 < 150:                              # wait for the RFM run
        time.sleep(2)
        rid, res, st, log = core.snapshot()
        r = st.get("run")
        if r and r.get("armed") is False and r.get("n_total") and r.get("frames_done") == r.get("n_total"):
            break
    core.send("analyze")
    time.sleep(3)
    rid, res, st, log = core.snapshot()
    rf = np.nonzero(res["polarity"] > 0)[0]
    best = rf[np.argsort(-res["q"][rf])][:12].tolist()
    print("RF channels:", len(rf), "selected", best, flush=True)
    core.send("search_start", best, dict(FAST, max_targets=3))
    t1 = time.time()
    ss = None
    while time.time() - t1 < 200:
        time.sleep(2)
        rid, res, st, log = core.snapshot()
        ss = st.get("search") or {}
        print("%5.0fs %s | %s" % (time.time() - t1, ss.get("state"), ss.get("message")), flush=True)
        if ss.get("state") in ("done", "stopped"):
            break
    bat = None
    if ss and ss.get("state") == "done":                     # recorded battery: Open Ephys recording via LiveRF
        core.send("search_battery", {"battery_reps": 2})
        t2 = time.time()
        time.sleep(3)
        while time.time() - t2 < 200:
            time.sleep(2)
            bat = core.snapshot()[2].get("search") or {}
            if bat.get("state") in ("done", "stopped"):
                break
        time.sleep(4)                                        # post padding
    rec = core.snapshot()[2].get("oe_record")
    log = core.snapshot()[3]
    core.stop()
    sim.terminate()
    out = sim.communicate(timeout=5)[0]
    print("---- sim ----"); print(out[-600:])
    print("---- core log ----"); print("\n".join(log[-14:]))
    assert ss and ss["state"] == "done", ss and ss.get("message")
    for tg in ss["targets"]:
        print(tg["id"], tg["channels"], {k: v.get("text") for k, v in tg["results"].items()})
        assert all(k in tg["results"] for k in ("contrast", "direction", "spatial"))
    assert any(tg["results"]["contrast"].get("resolved") for tg in ss["targets"])
    assert bat and bat["state"] == "done", bat and bat.get("message")
    assert any("Open Ephys recording started: 2026_12_05_SIM_SC_C_PREF" in l for l in log), "\n".join(log[-20:])
    assert any("Open Ephys recording stopped" in l for l in log)
    assert rec["state"] == "idle", rec
    print("E2E SEARCH + RECORDED BATTERY OK")


if __name__ == "__main__":
    main()
