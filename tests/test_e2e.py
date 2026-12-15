"""End to end over real sockets: simulator process (fake Open Ephys ZMQ + fake VisRig UDP) -> Core."""
import os, sys, time, subprocess, copy
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import numpy as np
from liverf import settings as sm
from liverf.core import Core
from liverf.sim import sim_frames_path

def main():
    frames = sim_frames_path()
    s = copy.deepcopy(sm.DEFAULTS)
    s.update(oe_host="127.0.0.1", visrig_host="127.0.0.1", frames_path=frames, analysis_s=3.0)
    extra = list(sys.argv[1:])
    if "--analog" in extra:                 # TTL as an analog trace on a fake ADC stream with its own clock
        extra.remove("--analog")
        extra += ["--adc-port", "5558", "--no-digital-ttl", "--probe-data"]
    else:
        s.update(ttl_mode="digital", delay_ms=0.0)
    sim = subprocess.Popen([sys.executable, "live_rf.py", "--sim", "--runs", "1"] + extra, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, text=True)
    core = Core(s)
    core.start()
    core.send("load_frames", frames)
    t0 = time.time()
    done = False
    while time.time() - t0 < 120:
        time.sleep(2)
        rid, res, st, log = core.snapshot()
        r = st.get("run")
        print("%5.1fs  src=%s  run=%s  rfs=%s" % (time.time() - t0, [(x.get("spikes"), x.get("heartbeat")) for x in st["sources"]],
              r and (r.get("frames_done"), r.get("n_total"), r.get("armed")),
              None if res is None else int(np.sum(res["polarity"] > 0))), flush=True)
        if r and r.get("armed") is False and r.get("frames_done") == r.get("n_total") and r.get("n_total"):
            done = True
            break
    core.send("analyze")
    time.sleep(3)
    rid, res, st, log = core.snapshot()
    idx = np.nonzero(res["polarity"] > 0)[0]
    print("RF channels:", len(idx), "eye", st.get("eye"))
    print("adc:", {k: st["adc"].get(k) for k in ("edges", "clock", "delay", "delay_used_ms")} if st.get("adc") else None)
    from liverf.sim import Population
    from liverf.probe import default_layout
    from liverf.stimulus import ScreenGeometry
    uc = [u["ch"] for u in Population([default_layout("ProbeA")], ScreenGeometry()).units]
    print("unit q", np.percentile(res["q"][uc], [10, 50, 90]).round(2), "thr", res["q_thr"], "n_frames", res["n_frames"],
          "direct analyze RFs", int(np.sum(core.engine.analyze()["polarity"] > 0)))
    e = core.engine
    ks = e.hist_keys[:5]; print("keys", ks, [e.eye.get(k) for k in ks], [e.eye_offset_deg(k) for k in ks])
    core.send("eye_config", dict(s["eye"], enabled=False)); core.send("rebuild_maps"); time.sleep(4)
    rid, res2, st, log = core.snapshot(); print("RF channels with eye correction OFF:", int(np.sum(res2["polarity"] > 0)))
    med = np.median(res["centre"][idx], axis=0)
    core.send("send_spot", med[0], med[1], None, "selected", "test")
    time.sleep(1.5)
    core.send("save", "/tmp/liverf_test.npz", {})
    time.sleep(2)
    core.stop()
    sim.terminate()
    out = sim.communicate(timeout=5)[0]
    print("---- sim output ----"); print(out[-800:])
    print("---- core log ----"); print("\n".join(log[-12:]))
    print("done:", done, "files:", os.path.exists("/tmp/liverf_test.npz"), os.path.exists("/tmp/liverf_test_rfs.csv"))

if __name__ == "__main__":
    main()
