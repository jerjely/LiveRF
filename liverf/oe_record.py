"""Open Ephys recording control for VisRig runs.

VisRig asks before a run it wants recorded ("record_request" with its run name). LiveRF, on the Open Ephys PC,
starts the recording through the Open Ephys GUI's HTTP server (port 37497, /api/recording and /api/status),
names the recording folder after the run, waits `pre_s`, then answers "record_ready" so VisRig starts the
stimulus. `post_s` after VisRig's run_end it stops the recording again (back to acquiring, so the live maps keep
running). A recording the user started by hand is never touched.

All HTTP calls run in a worker thread; the core loop only queues requests and reads the results.
"""
from __future__ import annotations

import json
import queue
import re
import threading
import time
import urllib.error
import urllib.request

OE_HTTP_PORT = 37497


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

    def __init__(self, log, reply, host="127.0.0.1", port=OE_HTTP_PORT, pre_s=10.0, post_s=10.0, enabled=True,
                 client=None):
        self.log = log
        self.reply = reply
        self.oe = client or OEHttp(host, port)
        self.pre_s = float(pre_s)
        self.post_s = float(post_s)
        self.enabled = bool(enabled)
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
        self.oe.set_recording(prepend_text="NONE", base_text=safe_name(run_name), append_text="NONE",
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
        self.reply("record_ready", ok=True, run_name=run_name, padded_s=self.pre_s)

    def _restore_names(self):
        if self._prev_names:
            try:
                self.oe.set_recording(**self._prev_names)
            except Exception:
                pass

    def _stop(self, why):
        with self.lock:
            run = self.run
        try:
            if self.oe.mode() == "RECORD":
                self.oe.set_mode("ACQUIRE")           # keep acquiring: the live maps need the data stream
        finally:
            self._restore_names()
            with self.lock:
                dur = time.time() - self.started_at if self.started_at else 0.0
                self.state = "idle"
                self.run = None
                self.stop_at = None
                self.started_at = None
        self.log("■ Open Ephys recording stopped: %s (%.0f s, %s)" % (safe_name(run) if run else "-", dur, why))
