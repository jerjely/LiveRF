"""VisRig <-> LiveRF link: small JSON messages over UDP on the lab network (a direct cable between the
two PCs is best). Standard library only, so the same file can be dropped into VisRig
(visrig/liverf_link.py) without new dependencies.

Every message is one UDP datagram holding a JSON object:

    {"app": "VisRig" | "LiveRF", "seq": n, "type": "...", ...}

Messages marked reliable are repeated every 0.1 s until the other side answers {"type": "ack",
"ack": seq} (up to 2 s); the receiver drops duplicates, so a lost datagram never loses a run.

VisRig -> LiveRF
    hello      {version}                           sent on start and every 5 s (keep-alive)
    run_start  {stimulus, run_name, params, fps, geometry, screen: [w, h], rfm: {...} or null, eye_tracking}
               sent BEFORE the run command goes to the stimulus process, so it always arrives
               before the first TTL edge
    run_end    {run_name, summary}
    eye        {run_name, frames, cx, cy, valid, px_per_mm}   median pupil position (camera px) during each
               RFM frame (frame number within the run), sent about twice a second during RFM runs
LiveRF -> VisRig
    hello      {version, caps, run_files_port}     caps "run_files": LiveRF takes a recorded run's files over TCP
               (run_files.py, a separate connection per file - not part of this UDP link)
    set_spot   {azi, ele, diam (optional), show (optional), to_rows: "" | "selected" | "all", note}
               moves VisRig's RF spot finder (and optionally copies azi / ele to the SC battery
               location rows). Ignored by VisRig while a stimulus is running.
"""
from __future__ import annotations

import json
import queue
import socket
import threading
import time

LIVERF_PORT = 47610        # LiveRF listens here
VISRIG_PORT = 47611        # VisRig listens here
PROTOCOL = 1


class Link:
    """One end of the link. `recv()` returns parsed messages (non-blocking) from a background thread.

    app        "VisRig" or "LiveRF" (goes into every message)
    listen     local UDP port to bind
    peer       (host, port) to send to; the host can be changed later with set_peer()
    """

    def __init__(self, app, listen, peer):
        self.app = app
        self.peer = tuple(peer)
        self.port = int(listen)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("0.0.0.0", self.port))
        self.sock.settimeout(0.05)
        self.q = queue.Queue()
        self.seq = 0
        self.lock = threading.Lock()
        self.pending = {}                 # seq -> [msg bytes, first send time, last send time]
        self.seen = {}                    # (addr, seq) -> time, duplicate filter
        self.last_rx = 0.0
        self.last_peer_addr = None
        self.stop_flag = False
        self.t = threading.Thread(target=self._run, name="liverf-link", daemon=True)
        self.t.start()

    # ------------------------------------------------------------------ public
    def set_peer(self, host, port=None):
        self.peer = (str(host), int(port if port is not None else self.peer[1]))

    def send(self, mtype, reliable=False, **fields):
        with self.lock:
            self.seq += 1
            seq = self.seq
        msg = {"app": self.app, "proto": PROTOCOL, "seq": seq, "type": mtype, "t": time.time()}
        msg.update(fields)
        data = json.dumps(msg, default=_json_default).encode("utf-8")
        if len(data) > 60000:
            raise ValueError("link message too large (%d bytes)" % len(data))
        self._raw(data)
        if reliable:
            now = time.time()
            with self.lock:
                self.pending[seq] = [data, now, now]
        return seq

    def recv(self):
        """All messages received since the last call (list of dicts)."""
        out = []
        while True:
            try:
                out.append(self.q.get_nowait())
            except queue.Empty:
                return out

    def connected(self, timeout=12.0):
        """True if anything arrived from the other side recently."""
        return (time.time() - self.last_rx) < timeout

    def close(self):
        self.stop_flag = True
        try:
            self.t.join(0.5)
        except RuntimeError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass

    # ------------------------------------------------------------------ internals
    def _raw(self, data):
        try:
            self.sock.sendto(data, self.peer)
        except OSError:
            pass                           # network down / no route: retried for reliable messages

    def _run(self):
        while not self.stop_flag:
            try:
                data, addr = self.sock.recvfrom(65535)
            except socket.timeout:
                data = None
            except OSError:
                if self.stop_flag:
                    return
                time.sleep(0.05)
                data = None
            if data:
                self._handle(data, addr)
            self._resend()

    def _handle(self, data, addr):
        try:
            msg = json.loads(data.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return
        if not isinstance(msg, dict) or msg.get("app") == self.app:
            return
        self.last_rx = time.time()
        self.last_peer_addr = addr
        if msg.get("type") == "ack":
            with self.lock:
                self.pending.pop(msg.get("ack"), None)
            return
        seq = msg.get("seq")
        if seq is not None:
            ack = json.dumps({"app": self.app, "type": "ack", "ack": seq}).encode("utf-8")
            try:
                self.sock.sendto(ack, addr)
            except OSError:
                pass
            key = (addr[0], msg.get("app"), seq, msg.get("t"))
            if key in self.seen:
                return
            self.seen[key] = time.time()
            if len(self.seen) > 2000:
                cut = time.time() - 30
                self.seen = {k: v for k, v in self.seen.items() if v > cut}
        msg["_from"] = addr[0]
        self.q.put(msg)

    def _resend(self):
        now = time.time()
        with self.lock:
            items = list(self.pending.items())
        for seq, (data, t0, tl) in items:
            if now - t0 > 2.0:
                with self.lock:
                    self.pending.pop(seq, None)
                self.q.put({"type": "_undelivered", "seq": seq})
            elif now - tl > 0.1:
                self._raw(data)
                with self.lock:
                    if seq in self.pending:
                        self.pending[seq][2] = now


def _json_default(o):
    try:
        import numpy as np
        if isinstance(o, np.generic):
            return o.item()
        if isinstance(o, np.ndarray):
            return o.tolist()
    except ImportError:
        pass
    return str(o)


def frame_crc(frame):
    """Checksum of one sparse-noise frame as the screen shows it (uint8 levels), so both apps can
    confirm they use the same frames file without sending it."""
    import zlib
    import numpy as np
    t = np.clip(np.asarray(frame, dtype=np.float32), -1.0, 1.0)
    u = np.rint((t + 1.0) * 127.5).astype(np.uint8)
    return int(zlib.crc32(np.ascontiguousarray(u).tobytes()))
