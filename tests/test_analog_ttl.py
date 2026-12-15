"""Analog TTL: fake Open Ephys with an ADC stream on its own clock -> receiver -> edge times on the
probe's clock, compared with the simulator's ground truth; and the photodiode's delay measurement.

    python tests/test_analog_ttl.py            # all cases
"""
import multiprocessing as mp
import os
import queue
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import numpy as np

from liverf.adc_ttl import ClockLink, Photodiode, Schmitt
from liverf.oe_source import receiver_main
from liverf.probe import default_layout
from liverf.sim import FakeOpenEphys, Population, World
from liverf.stimulus import ScreenGeometry


def case(name, port, seconds=45.0, noise_hz=20.0, **oe_kw):
    world = World(Population([default_layout("ProbeA")], ScreenGeometry()), noise_hz=noise_hz)
    oe = FakeOpenEphys(world, 1, port, ttl_line=0, adc_port=port + 10, **oe_kw)
    oe.start()
    q, ev = mp.Queue(), mp.Event()
    analog = {"host": "127.0.0.1", "port": port + 10, "ttl_channel": 0, "thr_v": 2.3, "hyst_v": 0.3,
              "pd_channel": 7, "ttl_source": 0, "ttl_line": 0, "fs_probe": 30000.0, "spike_post": 0}
    pr = mp.Process(target=receiver_main, args=([{"host": "127.0.0.1", "port": port, "name": "ProbeA"}], q, ev, 1,
                                                analog), daemon=True)
    pr.start()
    time.sleep(1.0)
    frames = np.zeros((int(seconds * 10), 9, 16), np.float32)          # a TTL edge every 100 ms
    t_first = oe.now() + 1.0
    world.schedule_rfm(t_first, frames, 1600, 900, 6, 60.0, 1)
    truth = (t_first + 0.1 * np.arange(len(frames))) * world.fs          # edge k (probe samples)
    got, adc, logs = [], None, []
    t0 = time.time()
    while time.time() - t0 < seconds + 6:
        try:
            m = q.get(timeout=0.2)
        except queue.Empty:
            continue
        if m[0] == "ttl":
            got.extend(zip(m[2].tolist(), m[4].tolist()))
        elif m[0] == "adc":
            adc = m[1]
        elif m[0] == "log":
            logs.append(m[1])
    ev.set()
    pr.join(2)
    oe.stop()
    g = np.asarray([x[0] for x in got], np.float64)
    err = np.asarray([x - truth[np.argmin(np.abs(truth - x))] for x in g]) / world.fs * 1000.0
    late = err[len(err) // 3:]                                   # after the link has settled
    ck, dl = adc.get("clock") or {}, adc.get("delay") or {}
    print("%-34s edges %3d/%d  error mean %+.3f ms  sd %.3f  max |%.3f|   link %s %+.1f ppm, start %+.2f ms, "
          "scatter %.2f ms   delay %.2f ms (n %d)%s" % (
              name, len(g), len(truth), late.mean(), late.std(), np.abs(late).max(), ck.get("mode"),
              ck.get("ppm", 0), ck.get("start_offset_ms", 0), ck.get("scatter_ms", 0), dl.get("median_ms", -1),
              dl.get("n", 0), ("   sync check %+.3f ms" % adc["sync_check"]["mean_ms"]) if adc.get("sync_check") else ""))
    return {"n": len(g), "n_true": len(truth), "mean": float(late.mean()), "sd": float(late.std()),
            "max": float(np.abs(late).max()), "adc": adc, "logs": logs}


def units():
    s = Schmitt(2.3, 0.3)
    x = np.r_[np.full(100, 0.1), np.full(100, 4.6), np.full(50, 0.1)].astype("f4")
    x += np.random.default_rng(0).normal(0, 0.02, x.size).astype("f4")
    e = s.feed(x[:130], 1000) + s.feed(x[130:], 1130)
    assert e == [(1100, 1), (1200, 0)], e
    s = Schmitt(2.3, 0.3)                       # noise sitting exactly on the threshold makes no edges
    y = (2.3 + np.random.default_rng(1).normal(0, 0.04, 5000)).astype("f4")
    assert len(s.feed(y, 0)) <= 1
    fs = 30300.5
    t = np.arange(int(fs * 12)) / fs
    pd = (0.05 + 0.6 * ((t % 0.4) > 0.2) * ((t * 240) % 1 < 0.5)).astype("f4")
    p, on = Photodiode(fs), []
    for i in range(0, pd.size, 760):
        on += p.feed(pd[i:i + 760], i)
    on = np.asarray(on) / fs
    true = np.arange(0.2, 12, 0.4)[-len(on):]
    assert len(on) >= 25 and np.abs(on - true).max() < 3e-4, np.abs(on - true).max()
    rng = np.random.default_rng(2)              # 60 s of block ends, 1.5 ms jitter, 40 ppm, 3.7 ms start offset
    a = np.cumsum(rng.integers(500, 800, 2600)).astype(float)
    truth = lambda v: (v / (fs * (1 + 40e-6)) - 0.0037) * 30000.0
    lk = ClockLink(fs, 30000.0, "blocks")
    for v in a:
        lk.add(v - rng.uniform(0, 1.5e-3) * fs, truth(v))
    assert lk.fit(force=True)
    e = (lk.convert(a) - truth(a)) / 30.0       # ms
    print("unit checks passed; clock line from jittered block ends: error %+.3f .. %+.3f ms (the jitter's mean "
          "0.75 ms is a constant the line cannot see)" % (e.min(), e.max()))
    assert np.ptp(e) < 0.15


def main():
    units()
    r = case("exact blocks (probe sends 1 ch)", 16556, probe_data=True, digital_ttl=False, adc_start_s=0.0037,
             adc_jitter_s=0.0)
    assert r["n"] == r["n_true"] and abs(r["mean"]) < 0.1 and r["max"] < 0.3, r
    assert 32.9 < r["adc"]["delay"]["median_ms"] < 35.3     # 33 ms + up to one flicker gap (2.1 ms) of the backlight
    r = case("exact blocks, 1.5 ms jitter", 16576, probe_data=True, digital_ttl=False, adc_start_s=0.0037)
    assert r["n"] == r["n_true"] and r["sd"] < 0.15, r
    r = case("spikes only (no probe data)", 16596, probe_data=False, digital_ttl=False, adc_start_s=0.0037,
             adc_jitter_s=0.0)
    assert r["n"] == r["n_true"] and abs(r["mean"]) < 1.5, r
    r = case("ADC path 2 ms slower + sync line", 16616, probe_data=True, digital_ttl=True, adc_start_s=0.0037,
             adc_lag_s=0.002, adc_jitter_s=0.0)
    assert abs(r["mean"] - 2.0) < 0.3 and abs(r["adc"]["sync_check"]["mean_ms"] - 2.0) < 0.3, r
    r = case("probe sends 8 channels of data", 16636, seconds=25.0, probe_data=True, probe_data_channels=8,
             digital_ttl=False, adc_start_s=0.0037, adc_jitter_s=0.0)
    assert r["adc"]["clock"]["mode"] == "spikes" and r["logs"] and abs(r["mean"]) < 1.5, r
    print("all analog TTL cases passed")


if __name__ == "__main__":
    main()
