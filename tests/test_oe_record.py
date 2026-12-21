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


class _SlowOE:
    """Open Ephys that keeps recording for `lag` s after being told to stop (closing its files)."""

    def __init__(self, lag):
        self.lag = lag
        self._mode = "ACQUIRE"
        self._until = 0.0
        self.rec = {"base_text": "AUTO", "prepend_text": "", "append_text": ""}
        self.started = []            # run names recordings were started with
        self.overlap = False         # a recording was started while the previous one was still closing

    def mode(self):
        if self._mode == "CLOSING" and time.time() >= self._until:
            self._mode = "ACQUIRE"
        return "RECORD" if self._mode in ("RECORD", "CLOSING") else self._mode

    def set_mode(self, mode):
        self.mode()
        if mode == "RECORD":
            if self._mode == "CLOSING":
                self.overlap = True
            self._mode = "RECORD"
            self.started.append(self.rec["base_text"])
        elif mode == "ACQUIRE" and self._mode == "RECORD":
            self._mode, self._until = "CLOSING", time.time() + self.lag
        elif self._mode != "CLOSING":
            self._mode = mode
        return {}

    def recording(self):
        return dict(self.rec)

    def set_recording(self, **kw):
        self.rec.update({k: v for k, v in kw.items() if k != "start_new_directory"})
        return {}


def test_waits_for_open_ephys_to_stop():
    """A second run right after the first: its recording starts only when Open Ephys has closed the first, under
    its own name - it is not taken for a recording started by hand (1.2.2)."""
    oe = _SlowOE(1.2)
    replies, logs = [], []
    r = Recorder(logs.append, lambda t, **k: replies.append((t, k)), pre_s=0.2, post_s=0.1, client=oe, settle_s=0.2)
    try:
        r.request("RFM1")
        assert _wait(lambda: len(replies) == 1) and replies[0][1]["ok"]
        r.run_started("RFM1")
        r.release("RFM1")                 # Stop pressed
        time.sleep(0.3)
        assert oe.mode() == "RECORD" and r.snapshot()["state"] == "stopping"   # still closing: not idle yet
        r.request("RFM2")                 # the next run asks while Open Ephys is still closing
        assert _wait(lambda: len(replies) == 2, 10)
        assert replies[1][1]["ok"] and not replies[1][1].get("already"), replies
        assert oe.started == ["RFM1", "RFM2"] and not oe.overlap
        r.release("RFM2")
        assert _wait(lambda: oe.mode() == "ACQUIRE" and r.snapshot()["state"] == "idle", 5)
        assert oe.rec["base_text"] == "AUTO"
        # Open Ephys that does not stop at all: said so, and the next run is refused instead of recorded into it
        oe.lag = 1e9
        Recorder.STOP_WAIT_S = 1.0
        replies.clear()
        r.request("RFM3")
        assert _wait(lambda: replies) and replies[0][1]["ok"]
        r.release("RFM3")
        assert _wait(lambda: any("STILL RECORDING" in x for x in logs), 5)
        replies.clear()
        r.request("RFM4")
        assert _wait(lambda: replies, 5) and replies[0][1]["ok"] is False
        assert oe.started[-1] == "RFM3"
    finally:
        Recorder.STOP_WAIT_S = 20.0
        r.quit()
