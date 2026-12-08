"""Open Ephys ZMQ Interface receiver.

Runs in its own process so parsing tens of thousands of spike messages per second never slows the
GUI. It subscribes only to the plugin's "EVENT" envelope (spikes and TTL events), so the bulky
continuous data ("DATA" envelope) is filtered out by ZeroMQ before it is even sent.

Message format (zmq-interface plugin source, ZmqInterface.cpp):
    frame 0  envelope  b"EVENT\\0" (spikes and TTLs) or b"DATA\\0" (continuous)
    frame 1  JSON header
             spike: {"type": "spike", "spike": {"stream", "source_node", "electrode", "sample_num",
                     "num_channels", "num_samples", "sorted_id", "threshold"}, ...}
             event: {"type": "event", "content": {"stream", "source_node", "type", "sample_num"},
                     "data_size": n, ...}
    frame 2  payload: spike waveform, or for TTL events 1 byte line, 1 byte state, 8-byte TTL word
Clients send {"application", "uuid", "type": "heartbeat"} to the listening port (data port + 1, REP).

Output (to the parent, on a multiprocessing queue, every ~50 ms):
    ("spikes", source_index, sample_nums int64[], channels int32[])
    ("ttl", source_index, sample_nums int64[], lines int16[], states int8[])
    ("status", source_index, dict)          connection / counters, about once a second
    ("names", source_index, {electrode_name: channel})   when new electrode names appear
"""
from __future__ import annotations

import json
import re
import time
import uuid

import numpy as np

_NUM = re.compile(r"(\d+)\s*$")
try:                                    # faster JSON if present; plain json works too
    import orjson as _fastjson

    def _loads(b):
        return _fastjson.loads(b)
except ImportError:                     # pragma: no cover
    def _loads(b):
        return json.loads(b)


def electrode_channel(name, offset=1):
    """'Electrode 17' / 'SE17' / 'CH17' -> 16 (trailing number minus offset), or None."""
    m = _NUM.search(str(name))
    if not m:
        return None
    return int(m.group(1)) - int(offset)


def receiver_main(sources, out_q, stop_ev, name_offset=1):
    """Process entry point.

    sources: list of dicts {host, port, name}; port = the plugin's Data Port."""
    import zmq
    ctx = zmq.Context.instance()
    poller = zmq.Poller()
    subs = []
    hb = []
    app_uuid = str(uuid.uuid4())
    state = []
    for i, s in enumerate(sources):
        sub = ctx.socket(zmq.SUB)
        sub.setsockopt(zmq.RCVHWM, 200000)
        sub.setsockopt(zmq.SUBSCRIBE, b"EVENT")
        sub.connect("tcp://%s:%d" % (s["host"], int(s["port"])))
        poller.register(sub, zmq.POLLIN)
        subs.append(sub)
        hb.append(None)
        state.append({"spikes": 0, "ttls": 0, "unknown_names": set(), "names": {}, "last_rx": 0.0,
                      "hb_ok": False, "last_sample": -1, "hb_sent": 0.0, "msgs": 0})
    buf_s = [[] for _ in sources]           # (sample, channel)
    buf_t = [[] for _ in sources]           # (sample, line, state)
    last_flush = time.time()
    last_status = 0.0

    def heartbeat(i):
        """REQ/REP: one request, then wait for its reply before the next (every 2 s). A GUI that does not
        answer within 4 s gets a fresh socket, so a restarted Open Ephys is picked up again."""
        st = state[i]
        now = time.time()
        if hb[i] is not None and st.get("waiting"):
            try:
                hb[i].recv(zmq.NOBLOCK)
                st["hb_ok"] = True
                st["waiting"] = False
            except zmq.Again:
                if now - st["hb_sent"] < 4.0:
                    return
                st["hb_ok"] = False
                hb[i].close(linger=0)
                hb[i] = None
                st["waiting"] = False
        if st.get("waiting") or now - st["hb_sent"] < 2.0:
            return
        if hb[i] is None:
            r = ctx.socket(zmq.REQ)
            r.setsockopt(zmq.LINGER, 0)
            r.connect("tcp://%s:%d" % (sources[i]["host"], int(sources[i]["port"]) + 1))
            hb[i] = r
        try:
            hb[i].send(json.dumps({"application": "LiveRF", "uuid": app_uuid, "type": "heartbeat"}).encode(),
                       zmq.NOBLOCK)
            st["hb_sent"] = now
            st["waiting"] = True
        except zmq.ZMQError:
            hb[i].close(linger=0)
            hb[i] = None
            st["waiting"] = False

    try:
        while not stop_ev.is_set():
            events = dict(poller.poll(20))
            for i, sub in enumerate(subs):
                if sub not in events:
                    continue
                st = state[i]
                for _ in range(5000):                 # drain what is there, then let the others in
                    try:
                        parts = sub.recv_multipart(zmq.NOBLOCK)
                    except zmq.Again:
                        break
                    st["msgs"] += 1
                    st["last_rx"] = time.time()
                    if len(parts) < 2:
                        continue
                    try:
                        h = _loads(parts[1])
                    except ValueError:
                        continue
                    kind = h.get("type")
                    if kind == "spike":
                        sp = h.get("spike") or {}
                        name = sp.get("electrode", "")
                        ch = st["names"].get(name)
                        if ch is None:
                            ch = electrode_channel(name, name_offset)
                            if ch is None:
                                st["unknown_names"].add(name)
                                continue
                            st["names"][name] = ch
                            out_q.put(("names", i, dict(st["names"])))
                        sn = int(sp.get("sample_num", 0))
                        buf_s[i].append((sn, ch))
                        st["spikes"] += 1
                        if sn > st["last_sample"]:
                            st["last_sample"] = sn
                    elif kind == "event":
                        c = h.get("content") or {}
                        if len(parts) < 3 or len(parts[2]) < 2:
                            continue                  # the plugin only forwards TTL events
                        sn = int(c.get("sample_num", 0))
                        line = parts[2][0]
                        lvl = parts[2][1]
                        buf_t[i].append((sn, line, 1 if lvl else 0))
                        st["ttls"] += 1
                        if sn > st["last_sample"]:
                            st["last_sample"] = sn
            now = time.time()
            if now - last_flush > 0.05:
                last_flush = now
                for i in range(len(sources)):
                    if buf_s[i]:
                        a = np.asarray(buf_s[i], dtype=np.int64)
                        out_q.put(("spikes", i, a[:, 0].copy(), a[:, 1].astype(np.int32)))
                        buf_s[i] = []
                    if buf_t[i]:
                        a = np.asarray(buf_t[i], dtype=np.int64)
                        out_q.put(("ttl", i, a[:, 0].copy(), a[:, 1].astype(np.int16), a[:, 2].astype(np.int8)))
                        buf_t[i] = []
            if now - last_status > 1.0:
                last_status = now
                for i in range(len(sources)):
                    try:
                        heartbeat(i)
                    except zmq.ZMQError:          # never let the heartbeat stop the data
                        if hb[i] is not None:
                            hb[i].close(linger=0)
                        hb[i] = None
                        state[i]["waiting"] = False
                    st = state[i]
                    out_q.put(("status", i, {"spikes": st["spikes"], "ttls": st["ttls"], "msgs": st["msgs"],
                                            "age": (now - st["last_rx"]) if st["last_rx"] else None,
                                            "heartbeat": st["hb_ok"], "last_sample": st["last_sample"],
                                            "unknown_names": sorted(st["unknown_names"])[:10]}))
    finally:
        for s in subs:
            s.close(linger=0)
        for r in hb:
            if r is not None:
                r.close(linger=0)
