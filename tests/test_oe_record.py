"""Open Ephys recording control against a fake Open Ephys HTTP server: start with the run name, pre padding,
record_ready, stop after the post padding, a manual recording left alone, a failed connection reported."""
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from liverf.oe_record import Recorder        # noqa: E402
from liverf.sim import FakeOEHttp             # noqa: E402


def _wait(cond, t=10.0):
    t0 = time.time()
    while time.time() - t0 < t:
        if cond():
            return True
        time.sleep(0.02)
    return False


def test_record_cycle():
    oe = FakeOEHttp(37611)
    oe.start()
    replies, logs = [], []
    r = Recorder(logs.append, lambda t, **k: replies.append((t, k)), port=37611, pre_s=0.6, post_s=0.5)
    try:
        t0 = time.time()
        r.request("2026_12_07_X_SC_C_PREF1")
        assert _wait(lambda: replies)
        t_ready = time.time() - t0
        assert replies[0][0] == "record_ready" and replies[0][1]["ok"], replies
        assert oe.mode == "RECORD" and oe.recordings[-1][0] == "2026_12_07_X_SC_C_PREF1"
        assert t_ready >= 0.6                                       # stimulus only after the pre padding
        r.run_started("2026_12_07_X_SC_C_PREF1")
        time.sleep(0.3)
        r.run_ended("2026_12_07_X_SC_C_PREF1")
        time.sleep(0.2)
        assert oe.mode == "RECORD"                                  # still in the post padding
        assert _wait(lambda: oe.mode == "ACQUIRE" and r.snapshot()["state"] == "idle", 3)
        nm, a, b = oe.recordings[-1]
        assert b - a >= 0.6 + 0.3 + 0.5 - 0.05
        assert oe.rec["base_text"] == "AUTO"                        # naming restored
        # the user records by hand: LiveRF must neither rename nor stop it
        oe.mode = "RECORD"
        oe.recordings.append(["manual", time.time(), None])
        replies.clear()
        r.request("run2")
        assert _wait(lambda: replies)
        assert replies[0][1]["ok"] and replies[0][1].get("already")
        r.run_ended("run2")
        time.sleep(1.0)
        assert oe.mode == "RECORD" and oe.recordings[-1][0] == "manual"
        # idle Open Ephys: acquisition first, then recording
        oe.mode = "IDLE"
        replies.clear()
        r.request("run3")
        assert _wait(lambda: replies, 15)
        assert replies[0][1]["ok"] and oe.mode == "RECORD" and oe.recordings[-1][0] == "run3"
        r.release("run3")
        assert _wait(lambda: oe.mode == "ACQUIRE", 3)
    finally:
        r.quit()
        oe.stop()


def test_no_open_ephys():
    replies = []
    r = Recorder(lambda *a: None, lambda t, **k: replies.append((t, k)), port=37612, pre_s=0.2, post_s=0.2)
    try:
        r.request("runX")
        assert _wait(lambda: replies)
        assert replies[0][0] == "record_ready" and not replies[0][1]["ok"]
        assert "not reachable" in replies[0][1]["reason"]
    finally:
        r.quit()


if __name__ == "__main__":
    test_record_cycle()
    test_no_open_ephys()
    print("ok")
