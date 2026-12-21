"""Open Ephys recording control for VisRig runs.

VisRig asks before a run it wants recorded ("record_request" with its run name). LiveRF, on the Open Ephys PC,
starts the recording through the Open Ephys GUI's HTTP server (port 37497, /api/recording and /api/status),
names the recording folder after the run, waits `pre_s`, then answers "record_ready" so VisRig starts the
stimulus. `post_s` after VisRig's run_end it stops the recording again (back to acquiring, so the live maps keep
running). A recording the user started by hand is never touched.

Stopping is only done when Open Ephys says so (1.2.2): after asking it to stop, LiveRF waits until Open Ephys has
left RECORD and then a moment longer for the files to close, before it starts the next recording. Until then
the next run waits, so it cannot find Open Ephys still in RECORD from the previous run and take that for a
recording started by hand (which sent the next run into the previous run's folder, with nobody to stop it). If
Open Ephys does not stop at all, LiveRF says so and refuses the next recording instead of recording into it.

All HTTP calls run in a worker thread; the core loop only queues requests and reads the results.
"""
from __future__ import annotations

import json
import os
import queue
import re
import threading
import time
import urllib.error
import urllib.request

OE_HTTP_PORT = 37497


_REC_DIR = re.compile(r'<PROCESSOR name="Record Node".*?<PROCESSOR_PARAMETERS[^>]*?\bdirectory="([^"]*)"', re.S)


def config_record_dirs(paths=None):
    """Recording directories of the Record Nodes in Open Ephys's own saved configs on this PC (newest config
    first) - a second way to find where recordings go if the HTTP server does not say."""
    if paths is None:
        from .probe import openephys_live_configs
        paths = openephys_live_configs()
    out = []
    for p in paths:
        try:
            with open(p, encoding="utf-8", errors="replace") as f:
                txt = f.read()
        except OSError:
            continue
        for d in _REC_DIR.findall(txt):
            d = d.replace("&amp;", "&")
            if d and d not in out:
                out.append(d)
    return out


def safe_name(name):
    """Folder-safe run name (letters, digits, - and _)."""
    s = re.sub(r"[^A-Za-z0-9_\-]+", "_", str(name or "")).strip("_")
    return s[:120] or "VisRig_run"


class OEHttp:
    """Minimal client for the Open Ephys GUI's remote-control HTTP server."""

    def __init__(self, host="127.0.0.1", port=OE_HTTP_PORT, timeout=3.0):
        self.base = "http://%s:%d/api" % (host or "127.0.0.1", int(port))
        self.timeout = timeout

    def _req(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        r = urllib.request.Request(self.base + path, data=data, method=method,
                                   headers={"Content-Type": "application/json"} if data else {})
        with urllib.request.urlopen(r, timeout=self.timeout) as f:
            txt = f.read().decode("utf-8", "replace")
        try:
            return json.loads(txt) if txt.strip() else {}
        except ValueError:
            return {"_raw": txt}

    def mode(self):
        return str(self._req("GET", "/status").get("mode", "")).upper()

    def set_mode(self, mode):
        return self._req("PUT", "/status", {"mode": mode})

    def recording(self):
        return self._req("GET", "/recording")

    def set_recording(self, **kw):
        return self._req("PUT", "/recording", kw)


class Recorder:
    """Starts / stops Open Ephys recordings for VisRig runs. Thread-safe; reply(type, **fields) sends a message to
    VisRig, log(text) writes to LiveRF's log."""

    STOP_WAIT_S = 20.0      # how long Open Ephys gets to leave RECORD after a stop

    def __init__(self, log, reply, host="127.0.0.1", port=OE_HTTP_PORT, pre_s=10.0, post_s=10.0, enabled=True,
                 client=None, settle_s=1.5):
        self.log = log
        self.reply = reply
        self.oe = client or OEHttp(host, port)
        self.pre_s = float(pre_s)
        self.post_s = float(post_s)
        self.enabled = bool(enabled)
        self.settle_s = float(settle_s)   # after Open Ephys left RECORD: time for the files to close
        self._stopped_at = None           # when we last asked Open Ephys to stop a recording of ours
        self._stop_failed = False         # ... and it was still recording when we gave up waiting
        self.q = queue.Queue()
        self.lock = threading.Lock()
        self.state = "idle"          # idle | starting | recording | stopping
        self.run = None              # run name we are recording for
        self.started_at = None
        self.stop_at = None          # time.time() when the post padding ends
        self.ready_sent = False
        self.saw_run_start = False
        self.last_error = ""
        self._prev_names = None      # Open Ephys naming before we changed it
        self._pending_folder = ("", {})
        self.folders = {}            # run name -> its recording folder on this PC (for VisRig's run files)
        self.parents = []            # Open Ephys recording directories seen, newest first
        self._quit = False
        self.th = threading.Thread(target=self._worker, name="liverf-oe-record", daemon=True)
        self.th.start()

    # ------------------------------------------------------------------ called from the core loop
    def configure(self, host=None, port=None, pre_s=None, post_s=None, enabled=None):
        with self.lock:
            if host is not None or port is not None:
                self.oe = OEHttp(host or "127.0.0.1", port or OE_HTTP_PORT)
            if pre_s is not None:
                self.pre_s = float(pre_s)
            if post_s is not None:
                self.post_s = float(post_s)
            if enabled is not None:
                self.enabled = bool(enabled)

    def request(self, run_name):
        self.q.put(("start", str(run_name or "")))

    def run_started(self, run_name):
        with self.lock:
            if self.run is not None and (not run_name or run_name == self.run):
                self.saw_run_start = True

    def run_ended(self, run_name=None):
        self.q.put(("end", str(run_name or "")))

    def release(self, run_name=None):
        """VisRig cancelled before playing: stop without the post padding."""
        self.q.put(("release", str(run_name or "")))

    def stop_now(self):
        self.q.put(("release", ""))

    def snapshot(self):
        with self.lock:
            return {"enabled": self.enabled, "state": self.state, "run": self.run, "error": self.last_error,
                    "since": self.started_at, "stop_at": self.stop_at, "pre_s": self.pre_s, "post_s": self.post_s}

    def quit(self):
        self._quit = True
        self.q.put(("quit", ""))

    # ------------------------------------------------------------------ where a run was recorded
    @staticmethod
    def folder_name(run_name):
        """The folder Open Ephys makes for a run we started: the run name."""
        return safe_name(run_name)

    @staticmethod
    def folder_names(run_name):
        """That name, and the NONE<run>NONE form of recordings made with LiveRF 1.2.0 and earlier."""
        return [safe_name(run_name), "NONE%sNONE" % safe_name(run_name)]

    def _note_folder(self, run_name, info):
        """Remember the recording directories Open Ephys reports and, if it is on this PC, the run's folder."""
        cand = []
        for n in (info or {}).get("record_nodes") or []:
            if isinstance(n, dict) and n.get("parent_directory"):
                cand.append(str(n["parent_directory"]))
        if (info or {}).get("parent_directory"):
            cand.append(str(info["parent_directory"]))
        try:
            cand += [d for d in config_record_dirs() if d not in cand]
        except Exception:
            pass
        cand = [c for c in cand if c and os.path.isabs(c) and os.path.isdir(c)]     # on this PC, and real
        with self.lock:
            for c in reversed(cand):
                if c in self.parents:
                    self.parents.remove(c)
                self.parents.insert(0, c)
            del self.parents[12:]
        f = self.folder_for(run_name)
        if f:
            with self.lock:
                self.folders[str(run_name)] = f
                while len(self.folders) > 300:
                    self.folders.pop(next(iter(self.folders)))
        return f

    def folder_for(self, run_name):
        """The Open Ephys recording folder of a run started through LiveRF, or None. Works after a restart of
        LiveRF too, as long as the folder is still in one of the remembered recording directories."""
        with self.lock:
            f = self.folders.get(str(run_name))
            parents = list(self.parents)
        if f and os.path.isdir(f):
            return f
        for par in parents:
            for name in self.folder_names(run_name):
                f = os.path.join(par, name)
                if os.path.isdir(f):
                    return f
        return None

    # ------------------------------------------------------------------ worker
    def _worker(self):
        while not self._quit:
            try:
                cmd, name = self.q.get(timeout=0.2)
            except queue.Empty:
                cmd, name = None, ""
            try:
                if cmd == "quit":
                    break
                if cmd == "start":
                    self._start(name)
                elif cmd == "end":
                    with self.lock:
                        ours = self.state == "recording" and (not name or name == self.run)
                        if ours:
                            self.stop_at = time.time() + self.post_s
                            self.state = "stopping"
                    if ours:
                        self.log("Open Ephys: run %s ended - recording stops in %.0f s" % (self.run, self.post_s))
                elif cmd == "release":
                    with self.lock:
                        ours = self.state in ("recording", "stopping", "starting") and (not name or name == self.run)
                    if ours:
                        self._stop("released")
                with self.lock:
                    due = self.state == "stopping" and self.stop_at is not None and time.time() >= self.stop_at
                if due:
                    self._stop("padding done")
            except Exception as e:                                     # never let the worker die
                with self.lock:
                    self.last_error = str(e)
                self.log("⚠ Open Ephys recording control: %s" % e)

    def _fail(self, run_name, why):
        with self.lock:
            self.last_error = why
            self.state = "idle"
            self.run = None
        self.log("⚠ Open Ephys recording NOT started for %s: %s" % (run_name, why))
        self.reply("record_ready", ok=False, run_name=run_name, reason=why)

    def _start(self, run_name):
        if not self.enabled:
            self._fail(run_name, "recording control is off in LiveRF (Setup → Connections)")
            return
        with self.lock:
            busy = self.state in ("starting", "recording", "stopping")
        if busy:                                    # a new run during the previous one's post padding
            self._stop("next run")
        try:
            mode = self.oe.mode()
        except (urllib.error.URLError, OSError, ValueError) as e:
            self._fail(run_name, "Open Ephys HTTP server not reachable at %s (%s) - is Open Ephys running, and "
                                 "File → HTTP server on?" % (self.oe.base, e))
            return
        if mode == "RECORD" and self._stop_failed:
            # our own previous recording never left RECORD: finish stopping it, do not record into it. (Once
            # Open Ephys was seen out of RECORD, a recording found later was started by hand.)
            self.log("Open Ephys is still closing the previous recording - waiting before %s starts" % run_name)
            if not self._wait_stopped(again=True):
                self._fail(run_name, "Open Ephys is still recording the previous run and did not stop - stop it "
                                     "in Open Ephys, then run again")
                return
            mode = self.oe.mode()
        if mode == "RECORD":                        # the user is recording already: leave it alone
            self.log("Open Ephys is already recording (started by hand) - %s goes into that recording" % run_name)
            self.reply("record_ready", ok=True, run_name=run_name, already=True, padded_s=0.0)
            return
        with self.lock:
            self.state = "starting"
            self.run = run_name
            self.ready_sent = False
            self.saw_run_start = False
            self.last_error = ""
        if mode != "ACQUIRE":                       # idle: acquisition has to run before recording
            self.oe.set_mode("ACQUIRE")
            t0 = time.time()
            while time.time() - t0 < 10 and self.oe.mode() != "ACQUIRE":
                time.sleep(0.3)
            time.sleep(1.0)
        try:
            cur = self.oe.recording()
            self._prev_names = {k: cur.get(k) for k in ("base_text", "prepend_text", "append_text")
                                if cur.get(k) is not None}
        except Exception:
            self._prev_names = None
        # nothing before or after the run name. (Up to 1.2.0 LiveRF sent the word NONE here, which Open Ephys
        # took literally: folders were called NONE<run>NONE.)
        self.oe.set_recording(prepend_text="", base_text=safe_name(run_name), append_text="",
                              start_new_directory="true")
        self.oe.set_mode("RECORD")
        t0 = time.time()
        while time.time() - t0 < 5 and self.oe.mode() != "RECORD":
            time.sleep(0.2)
        if self.oe.mode() != "RECORD":
            self._restore_names()
            self._fail(run_name, "Open Ephys did not switch to recording (is there a Record Node in the "
                                 "signal chain?)")
            return
        with self.lock:
            self.state = "recording"
            self.started_at = time.time()
            self.stop_at = None
        self.log("● Open Ephys recording started: %s (stimulus starts in %.0f s)" % (safe_name(run_name), self.pre_s))
        try:
            info = self.oe.recording()
        except Exception:
            info = cur if isinstance(locals().get("cur"), dict) else {}
        self._pending_folder = (run_name, info)
        self._note_folder(run_name, info)
        t_end = time.time() + self.pre_s
        while time.time() < t_end:                  # pre padding; a release cancels it
            try:
                cmd, name = self.q.get(timeout=max(0.05, min(0.2, t_end - time.time())))
            except queue.Empty:
                continue
            if cmd in ("release", "quit") and (not name or name == run_name):
                self._stop("cancelled before the stimulus")
                if cmd == "quit":
                    self._quit = True
                return
            self.q.put((cmd, name))                 # anything else: handle after the padding
            time.sleep(0.05)
        with self.lock:
            self.ready_sent = True
        if self._note_folder(run_name, self._pending_folder[1]) is None:
            self.log("note: the recording folder %s was not found (%s) - VisRig's files for this run cannot be filed "
                     "with it" % (self.folder_name(run_name), ("looked in " + ", ".join(self.parents[:3])) if self.parents
                                  else "Open Ephys did not say where it records"))
        self.reply("record_ready", ok=True, run_name=run_name, padded_s=self.pre_s)

    def _restore_names(self):
        if self._prev_names:
            try:
                self.oe.set_recording(**self._prev_names)
            except Exception:
                pass

    def _wait_stopped(self, again=False):
        """Wait until Open Ephys has left RECORD (asking again half-way, or at once with again=True), then
        settle_s more for the files to close. False if it is still recording after STOP_WAIT_S."""
        t0 = time.time()
        asked = not again
        while True:
            try:
                rec = self.oe.mode() == "RECORD"
            except (urllib.error.URLError, OSError, ValueError):
                rec = True                            # no answer: not known to have stopped
            if not rec:
                break
            el = time.time() - t0
            if el >= self.STOP_WAIT_S:
                self._stop_failed = True
                return False
            if not asked or el >= self.STOP_WAIT_S / 2 and asked is True:
                asked = "twice"
                try:
                    self.oe.set_mode("ACQUIRE")
                except (urllib.error.URLError, OSError, ValueError):
                    pass
            time.sleep(0.2)
        self._stop_failed = False
        time.sleep(self.settle_s)
        return True

    def _stop(self, why):
        with self.lock:
            run = self.run
            if self.state != "idle":
                self.state = "stopping"
                self.stop_at = self.stop_at or time.time()
        stopped = True
        try:
            if self.oe.mode() == "RECORD":
                self.oe.set_mode("ACQUIRE")           # keep acquiring: the live maps need the data stream
                self._stopped_at = time.time()
                stopped = self._wait_stopped()
                self._stopped_at = time.time()
        finally:
            self._restore_names()
            with self.lock:
                dur = time.time() - self.started_at if self.started_at else 0.0
                self.state = "idle"
                self.run = None
                self.stop_at = None
                self.started_at = None
        if stopped:
            self.log("■ Open Ephys recording stopped: %s (%.0f s, %s)" % (safe_name(run) if run else "-", dur, why))
        else:
            self.log("⚠ Open Ephys was asked to stop recording %s (%s) but is STILL RECORDING after %.0f s - stop it "
                     "in Open Ephys" % (safe_name(run) if run else "-", why, self.STOP_WAIT_S))
