"""Run files from VisRig: sender against receiver on this machine - a run's files arrive checked in the
recording's folder, a second send changes nothing, a different file is never replaced, files of other runs
and unknown runs are refused, a sender from another PC is refused, a broken connection leaves no part file,
sending waits while a stimulus plays, and the recorder finds a run's folder (also after a restart)."""
import json
import os
import socket
import sys
import tempfile
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from liverf import run_files as rf            # noqa: E402
from liverf.oe_record import Recorder          # noqa: E402
from liverf.sim import FakeOEHttp               # noqa: E402

RUN = "2026_12_16_Thy1GCaMP3_WT_SC_C_RFM1"


def _wait(cond, t=20.0):
    t0 = time.time()
    while time.time() - t0 < t:
        if cond():
            return True
        time.sleep(0.02)
    return False


def _make_run(folder, run=RUN, big=3_500_000):
    base = os.path.join(folder, run)
    with open(base + ".avi", "wb") as f:
        f.write(os.urandom(big))
    for suf, txt in (("_pupil.csv", "t,cx\n0,1\n"), ("_run.json", json.dumps({"meta": {"open_ephys": {"recorded": True}}})),
                     ("_frames.csv", "frame\n0\n"), ("_events.jsonl", "{}\n")):
        with open(base + suf, "w") as f:
            f.write(txt)
    with open(base + "0_pupil.csv", "w") as f:          # RFM10: must not travel with RFM1
        f.write("x")
    with open(base + "_notes.exe", "w") as f:           # not a type we send
        f.write("x")
    return base


def _events(snd, t=30.0):
    out = []
    _wait(lambda: out.extend(snd.events()) or any(e[0] == "run" for e in out), t)
    return out


def test_send_receive_cycle():
    src, dst = tempfile.mkdtemp(prefix="vr_"), tempfile.mkdtemp(prefix="oe_")
    rec = os.path.join(dst, "NONE%sNONE" % RUN)
    os.makedirs(os.path.join(rec, "Record Node 101"))
    logs = []
    rx = rf.Receiver(lambda run: rec if run == RUN else None, logs.append, port=47693)
    snd = rf.Sender("127.0.0.1", 47693, retries=0)
    try:
        base = _make_run(src)
        assert [os.path.basename(p) for p in rf.run_files(base)] == [
            RUN + ".avi", RUN + "_events.jsonl", RUN + "_frames.csv", RUN + "_pupil.csv", RUN + "_run.json"]
        snd.add(RUN, base)
        ev = [e for e in _events(snd) if e[0] == "run"]
        assert ev and ev[0][2], ev
        got = sorted(os.listdir(os.path.join(rec, "VisRig")))
        assert got == sorted(os.path.basename(p) for p in rf.run_files(base)), got
        for p in rf.run_files(base):
            assert rf.sha256_file(p) == rf.sha256_file(os.path.join(rec, "VisRig", os.path.basename(p)))
        mark = json.load(open(base + rf.SENT_SUFFIX))
        assert len(mark["files"]) == 5 and mark["folder"] == os.path.join(rec, "VisRig")
        assert rf.unsent_recorded_runs(src) == []
        assert sorted(os.listdir(src)).count(RUN + ".avi") == 1               # VisRig keeps its own copy
        # again: nothing is sent, nothing changes
        os.remove(base + rf.SENT_SUFFIX)
        assert rf.unsent_recorded_runs(src) == [(RUN, base)]
        n0 = rx.stats["files"]
        snd.add(RUN, base)
        ev = [e for e in _events(snd) if e[0] == "run"]
        assert ev[0][2] and all(f["already_there"] for f in ev[0][3]["files"]) and rx.stats["files"] == n0
        # a different file with the same name is never replaced
        with open(base + "_pupil.csv", "w") as f:
            f.write("changed")
        os.remove(base + rf.SENT_SUFFIX)
        snd.add(RUN, base)
        ev = [e for e in _events(snd) if e[0] == "run"]
        assert not ev[0][2] and "not replaced" in ev[0][3]["reason"] and not ev[0][3]["retry"], ev
        assert open(os.path.join(rec, "VisRig", RUN + "_pupil.csv")).read() == "t,cx\n0,1\n"
        assert not os.path.exists(base + rf.SENT_SUFFIX)
        # a run LiveRF did not record
        other = _make_run(src, RUN.replace("RFM1", "B2"), 2000)
        snd.add(os.path.basename(other), other)
        ev = [e for e in _events(snd) if e[0] == "run"]
        assert not ev[0][2] and "no Open Ephys recording folder" in ev[0][3]["reason"] and not ev[0][3]["retry"]
        assert not [p for p in os.listdir(dst) if "B2" in p]
        rx.flush_log(0.0)
        assert any("5 files" in x and RUN in x for x in logs), logs
    finally:
        snd.close()
        rx.close()


def _raw(port, header, body=b"", bind=None):
    s = socket.socket()
    if bind:
        s.bind((bind, 0))
    s.settimeout(5)
    s.connect(("127.0.0.1" if not bind else bind, port))
    s.sendall(json.dumps(header).encode() + b"\n")
    r = rf._read_line(s)
    if r.get("ok") and not r.get("have") and body is not None:
        s.sendall(body)
        if len(body) == header["size"]:
            r = rf._read_line(s)
        else:
            s.close()
            return None
    s.close()
    return r


def test_refusals_and_damage():
    dst = tempfile.mkdtemp(prefix="oe_")
    rec = os.path.join(dst, "NONE%sNONE" % RUN)
    os.makedirs(rec)
    logs = []
    rx = rf.Receiver(lambda run: rec, logs.append, port=47694)
    try:
        import hashlib
        data = os.urandom(50_000)
        h = {"proto": 1, "app": "VisRig", "run_name": RUN, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
        for bad in ("../" + RUN + "_x.csv", "..\\" + RUN + "_y.csv", RUN + "0_pupil.csv", "other_run.avi", RUN + "_x.exe", RUN + "_a b.csv"):
            r = _raw(47694, dict(h, name=bad), data if bad.startswith("../") else None)
            if bad.startswith("../"):                       # only the file name is used; it then belongs to the run
                assert r["ok"] and r["saved"] == os.path.join(rec, "VisRig", RUN + "_x.csv"), r
            else:
                assert r and not r["ok"] and not r["retry"], (bad, r)
        assert os.listdir(dst) == ["NONE%sNONE" % RUN]      # nothing escaped the recording folder
        # wrong checksum: refused, asked to retry, no file and no part file left
        r = _raw(47694, dict(h, name=RUN + "_bad.csv", sha256="0" * 64), data)
        assert not r["ok"] and r["retry"] and "checksum" in r["reason"]
        # connection lost half way: no part file left
        assert _raw(47694, dict(h, name=RUN + "_half.csv"), data[:1000]) is None
        assert _wait(lambda: not [f for f in os.listdir(os.path.join(rec, "VisRig")) if "bad" in f or "half" in f
                                  or f.endswith(".part")], 5), os.listdir(os.path.join(rec, "VisRig"))
        # switched off in LiveRF
        rx.enabled = False
        r = _raw(47694, dict(h, name=RUN + "_off.csv"))
        assert not r["ok"] and "switched off" in r["reason"]
        rx.enabled = True
        # another PC: this machine's own non-loopback address is not the VisRig PC
        try:
            ip = socket.gethostbyname(socket.gethostname())
        except OSError:
            ip = "127.0.0.1"
        if not ip.startswith("127."):
            r = _raw(47694, dict(h, name=RUN + "_far.csv"), bind=ip)
            assert not r["ok"] and "only from the VisRig PC" in r["reason"], r
            rx.allowed = lambda: {ip}
            assert _raw(47694, dict(h, name=RUN + "_far.csv"), data, bind=ip)["ok"]
    finally:
        rx.close()


def test_waits_while_stimulus_plays():
    src, dst = tempfile.mkdtemp(prefix="vr_"), tempfile.mkdtemp(prefix="oe_")
    rx = rf.Receiver(lambda run: dst, lambda t: None, port=47695)
    busy = [True]
    snd = rf.Sender("127.0.0.1", 47695, busy=lambda: busy[0], retries=0)
    try:
        base = _make_run(src, big=1_500_000)
        snd.add(RUN, base)
        time.sleep(1.5)
        assert not os.path.isdir(os.path.join(dst, "VisRig")) and not snd.events()      # nothing moved while busy
        busy[0] = False
        ev = [e for e in _events(snd) if e[0] == "run"]
        assert ev[0][2] and len(os.listdir(os.path.join(dst, "VisRig"))) == 5
    finally:
        snd.close()
        rx.close()


def test_recorder_finds_the_folder():
    parent = tempfile.mkdtemp(prefix="npx_")
    oe = FakeOEHttp(37612)
    oe.rec["parent_directory"] = parent
    oe.rec["record_nodes"] = [{"node_id": 101, "parent_directory": parent}]
    oe.start()
    replies, logs = [], []
    r = Recorder(logs.append, lambda t, **k: replies.append((t, k)), port=37612, pre_s=2.0, post_s=0.1)
    try:
        r.request(RUN)
        assert _wait(lambda: oe.mode == "RECORD", 5)
        os.makedirs(os.path.join(parent, "NONE%sNONE" % RUN, "Record Node 101"))      # Open Ephys makes it at start
        assert _wait(lambda: replies, 5) and replies[0][1]["ok"]
        assert r.folder_for(RUN) == os.path.join(parent, "NONE%sNONE" % RUN)
        assert r.folder_for(RUN + "0") is None and r.parents == [parent]
        assert not [x for x in logs if "was not found" in x]
        r.run_ended(RUN)
        assert _wait(lambda: r.snapshot()["state"] == "idle", 5)
        # a run whose folder never appears is reported once, and has no folder
        replies.clear()
        r.request("2026_12_16_X_SC_C_G1")
        assert _wait(lambda: replies, 5)
        assert r.folder_for("2026_12_16_X_SC_C_G1") is None and [x for x in logs if "was not found" in x]
        r.stop_now()
        # from 1.2.1 the folder is the plain run name (no NONE before and after)
        assert oe.rec["prepend_text"] == "" and oe.rec["append_text"] == "" and oe.rec["base_text"] == "2026_12_16_X_SC_C_G1"
        os.makedirs(os.path.join(parent, "2026_12_16_X_SC_C_G1"))
        assert r.folder_for("2026_12_16_X_SC_C_G1") == os.path.join(parent, "2026_12_16_X_SC_C_G1")
        # after a restart of LiveRF the remembered recording directory is enough
        r2 = Recorder(lambda t: None, lambda t, **k: None, port=37612, enabled=False)
        assert r2.folder_for(RUN) is None
        r2.parents = [parent]
        assert r2.folder_for(RUN) == os.path.join(parent, "NONE%sNONE" % RUN)
        r2.quit()
    finally:
        r.quit()
        oe.stop() if hasattr(oe, "stop") else None


def test_record_dir_from_open_ephys_config():
    from liverf.oe_record import config_record_dirs
    d = tempfile.mkdtemp(prefix="cfg_")
    p = os.path.join(d, "recoveryConfig.xml")
    with open(p, "w") as f:
        f.write("""<SETTINGS><SIGNALCHAIN>
    <PROCESSOR name="OneBox" nodeId="100"><PROCESSOR_PARAMETERS x="1"/></PROCESSOR>
    <PROCESSOR name="Record Node" insertionPoint="1" pluginName="Record Node"
               type="0" index="3" nodeId="101">
      <PROCESSOR_PARAMETERS directory="D:\\NPX\\2026.12.16_Thy1GCaMP3_WT_SC" engine="0" events="1"
                            spikes="1" main_sync="0"/>
    </PROCESSOR></SIGNALCHAIN></SETTINGS>""")
    assert config_record_dirs([p, os.path.join(d, "missing.xml")]) == ["D:\\NPX\\2026.12.16_Thy1GCaMP3_WT_SC"]
