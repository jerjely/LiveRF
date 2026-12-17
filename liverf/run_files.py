"""Run files from VisRig to LiveRF: after a recorded run VisRig sends the run's own files (eye video,
pupil log, frame / event / TTL logs, settings) over TCP, and LiveRF puts them in a folder inside that run's
Open Ephys recording. Standard library only; the same file is used by both apps (liverf/run_files.py and
visrig/run_files.py).

One TCP connection per file, LiveRF listening (port 47612):

    VisRig  {"proto": 1, "app": "VisRig", "run_name": R, "name": file name, "size": bytes, "sha256": hex}\\n
    LiveRF  {"ok": true, "have": false}\\n       go on, send the bytes
            {"ok": true, "have": true, "saved": path}\\n   an identical file is already there - nothing to send
            {"ok": false, "reason": "...", "retry": bool}\\n   refused (no recording folder for this run, ...)
    VisRig  the file's bytes
    LiveRF  {"ok": true, "saved": path}\\n  or  {"ok": false, "reason": "...", "retry": bool}\\n

LiveRF writes to <name>.part and renames it only when size and SHA-256 agree, never replaces an existing
file that differs, and accepts connections only from the VisRig PC. VisRig keeps its own copy and writes
<run>_sent.json next to it when every file of the run has arrived.
"""
from __future__ import annotations

import hashlib
import json
import os
import queue
import re
import shutil
import socket
import threading
import time

PORT = 47612
PROTO = 1
CHUNK = 1 << 20
NAME_OK = re.compile(r"^[A-Za-z0-9_.\-]+$")
EXTENSIONS = (".avi", ".mp4", ".mkv", ".csv", ".json", ".jsonl", ".txt", ".npy", ".npz", ".png")
SENT_SUFFIX = "_sent.json"


def safe_name(name):
    s = re.sub(r"[^A-Za-z0-9_\-]+", "_", str(name or "")).strip("_")
    return s[:120] or "VisRig_run"


def run_files(base):
    """The files of one run: <base>.<ext> and <base>_<anything>, but not the next numbers (RFM1 is not RFM10),
    not the sent marker and nothing still being written by us."""
    folder, stem = os.path.dirname(base), os.path.basename(base)
    out = []
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return out
    for n in names:
        if not (n.startswith(stem + "_") or n.startswith(stem + ".")):
            continue
        if n.endswith(SENT_SUFFIX) or n.endswith(".part") or not n.lower().endswith(EXTENSIONS):
            continue
        p = os.path.join(folder, n)
        if os.path.isfile(p):
            out.append(p)
    return out


def sha256_file(path, wait=None):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            if wait is not None:
                wait()
            b = f.read(CHUNK)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def _read_line(sock, limit=65536):
    buf = bytearray()
    while len(buf) < limit:
        b = sock.recv(1)
        if not b:
            raise ConnectionError("connection closed")
        if b == b"\n":
            return json.loads(buf.decode("utf-8"))
        buf += b
    raise ValueError("header too long")


def _send_line(sock, obj):
    sock.sendall(json.dumps(obj).encode("utf-8") + b"\n")


# ====================================================================== LiveRF side
class Receiver:
    """Listens for run files. folder_for(run_name) -> the recording's folder or None; allowed() -> set of IP
    addresses that may send (loopback is always allowed); log(text)."""

    def __init__(self, folder_for, log, allowed=lambda: set(), port=PORT, subfolder="VisRig", min_free_gb=2.0,
                 idle_timeout=7200.0):
        self.folder_for = folder_for
        self.log = log
        self.allowed = allowed
        self.port = int(port)
        self.subfolder = safe_name(subfolder)
        self.min_free = float(min_free_gb) * 1e9
        self.idle_timeout = float(idle_timeout)
        self.enabled = True
        self.error = ""
        self.stats = {"files": 0, "bytes": 0, "last": "", "last_t": None, "active": ""}
        self._runs = {}                    # run name -> [files, bytes, t0, folder] for one log line per run
        self._quit = False
        self.sock = None
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("0.0.0.0", self.port))
            s.listen(8)
            s.settimeout(0.5)
            self.sock = s
        except OSError as e:
            self.error = "TCP port %d is in use (%s)" % (self.port, e)
            self.log("⚠ run files from VisRig are off: %s" % self.error)
            return
        self.th = threading.Thread(target=self._serve, name="liverf-run-files", daemon=True)
        self.th.start()

    def snapshot(self):
        d = dict(self.stats)
        d.update(enabled=self.enabled and self.sock is not None, error=self.error, port=self.port,
                 subfolder=self.subfolder)
        return d

    def close(self):
        self._quit = True
        try:
            if self.sock is not None:
                self.sock.close()
        except OSError:
            pass

    def flush_log(self, quiet_s=3.0):
        """One log line per run once its files have stopped arriving (call now and then)."""
        now = time.time()
        for run in [r for r, v in self._runs.items() if now - v[2] > quiet_s]:
            n, b, _, folder = self._runs.pop(run)
            self.log("VisRig files for %s: %d file%s, %.0f MB → %s" % (run, n, "" if n == 1 else "s", b / 1e6, folder))

    def _serve(self):
        while not self._quit:
            try:
                c, addr = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            threading.Thread(target=self._client, args=(c, addr), daemon=True).start()

    def _client(self, c, addr):
        part = None
        try:
            c.settimeout(30.0)
            ok_from = {"127.0.0.1", "::1"} | {str(a) for a in self.allowed() if a}
            if addr[0] not in ok_from:
                _send_line(c, {"ok": False, "retry": False, "reason": "LiveRF accepts run files only from the VisRig PC "
                               "it is linked to (%s), not from %s" % (", ".join(sorted(ok_from - {"127.0.0.1", "::1"}))
                                                                      or "none yet", addr[0])})
                return
            h = _read_line(c)
            run, name = str(h.get("run_name", "")), os.path.basename(str(h.get("name", "")))
            size, digest = int(h.get("size", -1)), str(h.get("sha256", "")).lower()
            why = self._refuse(run, name, size, digest)
            folder = None
            if why is None:
                rec = self.folder_for(run)
                if not rec or not os.path.isdir(rec):
                    why = ("LiveRF has no Open Ephys recording folder for %s (not recorded through LiveRF, or the "
                           "folder is gone)" % run, False)
                else:
                    folder = os.path.join(rec, self.subfolder)
            if why is None:
                os.makedirs(folder, exist_ok=True)
                final = os.path.join(folder, name)
                if os.path.exists(final):
                    if os.path.getsize(final) == size and sha256_file(final) == digest:
                        _send_line(c, {"ok": True, "have": True, "saved": final})
                        return
                    why = ("a different file named %s is already in %s - not replaced" % (name, folder), False)
                elif shutil.disk_usage(folder).free < size + self.min_free:
                    why = ("not enough free space on the recording disk for %s (%.0f MB)" % (name, size / 1e6), True)
            if why is not None:
                _send_line(c, {"ok": False, "reason": why[0], "retry": why[1]})
                if not why[1]:
                    self.log("VisRig file %s not taken: %s" % (name or "?", why[0]))
                return
            _send_line(c, {"ok": True, "have": False})
            c.settimeout(self.idle_timeout)        # VisRig pauses sending while a stimulus plays
            part = final + ".part"
            self.stats["active"] = name
            hsh, got = hashlib.sha256(), 0
            with open(part, "wb") as f:
                while got < size:
                    b = c.recv(min(CHUNK, size - got))
                    if not b:
                        raise ConnectionError("connection closed after %d of %d bytes" % (got, size))
                    f.write(b)
                    hsh.update(b)
                    got += len(b)
            if hsh.hexdigest() != digest:
                os.remove(part)
                part = None
                _send_line(c, {"ok": False, "retry": True, "reason": "checksum of %s does not match" % name})
                self.log("⚠ VisRig file %s arrived damaged (checksum) - VisRig will send it again" % name)
                return
            os.replace(part, final)
            part = None
            _send_line(c, {"ok": True, "saved": final})
            self.stats.update(files=self.stats["files"] + 1, bytes=self.stats["bytes"] + size, last=name,
                              last_t=time.time())
            r = self._runs.setdefault(run, [0, 0, 0.0, folder])
            r[0] += 1
            r[1] += size
            r[2] = time.time()
        except (OSError, ValueError, ConnectionError) as e:
            self.log("⚠ VisRig file transfer broke off: %s" % e)
        finally:
            self.stats["active"] = ""
            if part is not None:
                try:
                    os.remove(part)
                except OSError:
                    pass
            try:
                c.close()
            except OSError:
                pass

    def _refuse(self, run, name, size, digest):
        if not self.enabled:
            return "taking run files from VisRig is switched off in LiveRF (Setup → Connections)", False
        if not run or not name or not NAME_OK.match(name) or name.startswith("."):
            return "bad file name", False
        stem = safe_name(run)
        if not (name.startswith(stem + "_") or name.startswith(stem + ".")):
            return "%s does not belong to run %s" % (name, run), False
        if not name.lower().endswith(EXTENSIONS):
            return "files of type %s are not taken" % os.path.splitext(name)[1], False
        if size < 0 or size > 200e9 or len(digest) != 64:
            return "bad size or checksum", False
        return None


# ====================================================================== VisRig side
class Sender:
    """Sends runs in a background thread. add(run_name, base) queues a run; events() returns what happened since
    the last call: ("log", text) and ("run", run_name, ok, info dict). busy() True = wait (a stimulus is playing)."""

    def __init__(self, host, port=PORT, busy=lambda: False, retries=4, retry_s=20.0, connect_timeout=8.0):
        self.host, self.port = str(host), int(port)
        self.busy = busy
        self.retries, self.retry_s = int(retries), float(retry_s)
        self.connect_timeout = float(connect_timeout)
        self.q = queue.Queue()
        self.ev = queue.Queue()
        self.state = {"run": "", "file": "", "done": 0, "size": 0, "queued": 0}
        self._quit = False
        self.th = threading.Thread(target=self._work, name="visrig-run-files", daemon=True)
        self.th.start()

    def set_host(self, host, port=None):
        self.host = str(host)
        if port is not None:
            self.port = int(port)

    def add(self, run_name, base):
        self.state["queued"] += 1
        self.q.put((str(run_name), str(base)))

    def events(self):
        out = []
        while True:
            try:
                out.append(self.ev.get_nowait())
            except queue.Empty:
                return out

    def close(self):
        self._quit = True

    # ------------------------------------------------------------------ worker
    def _wait(self):
        while self.busy() and not self._quit:
            time.sleep(0.25)

    def _work(self):
        while not self._quit:
            try:
                run, base = self.q.get(timeout=0.3)
            except queue.Empty:
                continue
            try:
                self._run(run, base)
            except Exception as e:                                   # never let the worker die
                self.ev.put(("run", run, False, {"reason": str(e), "retry": True}))
            finally:
                self.state.update(run="", file="", done=0, size=0, queued=max(0, self.state["queued"] - 1))

    def _stable(self, paths, quiet=0.6, limit=20.0):
        """Wait until no file of the run is growing any more (the video is closed a moment after the run)."""
        t0 = time.time()
        last = None
        while time.time() - t0 < limit and not self._quit:
            now = [(p, os.path.getsize(p)) for p in paths if os.path.exists(p)]
            if now == last:
                return [p for p, _ in now]
            last = now
            time.sleep(quiet)
        return [p for p, _ in (last or [])]

    def _run(self, run, base):
        self.state["run"] = run
        files = self._stable(run_files(base))
        if not files:
            self.ev.put(("run", run, False, {"reason": "no files found for this run", "retry": False}))
            return
        t0 = time.time()
        sent, total, where = [], 0, ""
        for p in files:
            res = None
            for attempt in range(self.retries + 1):
                if self._quit:
                    return
                self._wait()
                try:
                    res = self._send(run, p)
                except (OSError, ValueError, ConnectionError) as e:
                    res = {"ok": False, "retry": True, "reason": "%s:%d: %s" % (self.host, self.port, e)}
                if res.get("ok") or not res.get("retry", True) or attempt == self.retries:
                    break
                self.ev.put(("log", "run files: %s - trying again in %.0f s" % (res.get("reason"), self.retry_s)))
                t_end = time.time() + self.retry_s
                while time.time() < t_end and not self._quit:
                    time.sleep(0.2)
            if not res.get("ok"):
                self.ev.put(("run", run, False, {"reason": res.get("reason", "?"), "retry": bool(res.get("retry", True)),
                                                 "file": os.path.basename(p), "sent": len(sent), "of": len(files)}))
                return
            sent.append({"name": os.path.basename(p), "size": res["size"], "sha256": res["sha256"],
                         "saved": res.get("saved"), "already_there": bool(res.get("have"))})
            total += 0 if res.get("have") else res["size"]
            where = os.path.dirname(res.get("saved") or "") or where
        info = {"run_name": run, "sent_to": self.host, "folder": where, "time": time.strftime("%Y-%m-%d %H:%M:%S"),
                "seconds": round(time.time() - t0, 1), "bytes": total, "files": sent}
        try:
            with open(base + SENT_SUFFIX, "w", encoding="utf-8") as f:
                json.dump(info, f, indent=1)
        except OSError:
            pass
        self.ev.put(("run", run, True, info))

    def _send(self, run, path):
        size = os.path.getsize(path)
        name = os.path.basename(path)
        self.state.update(file=name, done=0, size=size)
        digest = sha256_file(path, self._wait)
        if os.path.getsize(path) != size:
            return {"ok": False, "retry": True, "reason": "%s is still being written" % name}
        s = socket.create_connection((self.host, self.port), timeout=self.connect_timeout)
        try:
            s.settimeout(60.0)
            _send_line(s, {"proto": PROTO, "app": "VisRig", "run_name": run, "name": name, "size": size,
                           "sha256": digest})
            r = _read_line(s)
            if not r.get("ok"):
                return r
            if not r.get("have"):
                with open(path, "rb") as f:
                    done = 0
                    while done < size:
                        self._wait()
                        b = f.read(CHUNK)
                        if not b:
                            return {"ok": False, "retry": True, "reason": "%s got shorter while sending" % name}
                        s.sendall(b)
                        done += len(b)
                        self.state["done"] = done
                s.settimeout(300.0)
                r = _read_line(s)
                if not r.get("ok"):
                    return r
            r.update(size=size, sha256=digest)
            return r
        finally:
            try:
                s.close()
            except OSError:
                pass


def unsent_recorded_runs(folder):
    """Runs in a VisRig data folder that were recorded in Open Ephys through LiveRF (their _run.json says so) and
    have no sent marker yet: [(run name, base path)]."""
    out = []
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return out
    for n in names:
        if not n.endswith("_run.json"):
            continue
        base = os.path.join(folder, n[:-len("_run.json")])
        if os.path.exists(base + SENT_SUFFIX):
            continue
        try:
            with open(os.path.join(folder, n), encoding="utf-8") as f:
                d = json.load(f)
        except (OSError, ValueError):
            continue
        oe = _find_key(d, "open_ephys")
        if isinstance(oe, dict) and oe.get("recorded") and not oe.get("already"):
            out.append((os.path.basename(base), base))
    return out


def _find_key(d, key, depth=0):
    if isinstance(d, dict) and depth < 4:
        if key in d:
            return d[key]
        for v in d.values():
            r = _find_key(v, key, depth + 1)
            if r is not None:
                return r
    return None
