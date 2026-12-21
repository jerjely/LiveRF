"""Stop in 'Find receptive fields' while the next sparse-noise run is on its way to VisRig: when that run
announces itself (record request or run start), LiveRF stops it and starts no recording for it (1.2.2)."""
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from liverf.core import Core                 # noqa: E402


class _Link:
    def __init__(self):
        self.sent, self.inbox = [], []

    def send(self, mtype, reliable=False, **f):
        self.sent.append((mtype, f))

    def recv(self):
        m, self.inbox = self.inbox, []
        return m

    def connected(self):
        return True


class _Rec:
    pre_s = 0.0

    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        return lambda *a, **k: self.calls.append((name, a))


def _core():
    c = Core.__new__(Core)
    c.link, c.recorder, c.logs = _Link(), _Rec(), []
    c.log = c.logs.append
    c.rf_find = {"state": "sent", "auto": True, "runs": 1, "counts": [5], "max_runs": 4, "msg": "", "t": time.time(),
                 "version": 0}
    c._rf_asked, c._rf_cancel_until, c._rec_watch = True, 0.0, None
    return c


def test_stop_then_late_record_request():
    c = _core()
    c._cmd_rf_find_stop()
    assert c.rf_find["state"] == "stopped" and c.link.sent == [("stop_stimulus", {"stimulus": "rfm"})]
    assert c._rf_cancelled("2026_12_18_X_SC_C_RFM2", None)          # VisRig asks for the recording after all
    assert [m for m, _ in c.link.sent] == ["stop_stimulus", "stop_stimulus"]
    assert not c._rf_cancelled("2026_12_18_X_SC_C_RFM2", None)      # once
    assert c.recorder.calls == []


def test_stop_then_late_run_start_and_other_runs_untouched():
    c = _core()
    c._cmd_rf_find_stop()
    assert not c._rf_cancelled("2026_12_18_X_SC_C_B1", "baden")     # another stimulus: left alone
    assert not c._rf_cancelled("2026_12_18_X_SC_C_B1", None)
    assert c._rf_cancelled("2026_12_18_X_SC_C_RFM2", "rfm")
    # a run started by hand long after Stop, or with no run pending at Stop, is never stopped
    c = _core(); c._rf_asked = False; c.rf_find["state"] = "evaluating"
    c._cmd_rf_find_stop()
    assert not c._rf_cancelled("x_RFM3", "rfm") and c.link.sent == []
    c = _core(); c._cmd_rf_find_stop(); c._rf_cancel_until = time.time() - 1
    assert not c._rf_cancelled("x_RFM3", "rfm")
