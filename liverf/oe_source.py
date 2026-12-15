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

Analog TTL (receiver_main(..., analog={...})): a further ZMQ Interface sends the OneBox-ADC stream.
From it only the "DATA" envelope is read: the TTL channel is thresholded here (adc_ttl.Schmitt), the
photodiode channel gives the TTL -> light delay, and the edges are converted to the TTL source's
sample numbers (adc_ttl.ClockLink) before they go out as ordinary ("ttl", ...) messages. Digital TTL
events of the probe streams then go out as ("ttl_raw", ...) and are only counted, and
    ("adc", dict)                            once a second: signal ranges, edges, delay, clock link
"""
from __future__ import annotations

import json
import re
import time
import uuid

import numpy as np

from .adc_ttl import ClockLink, DelayMeter, Photodiode, Schmitt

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


def receiver_main(sources, out_q, stop_ev, name_offset=1, analog=None):
    """Process entry point.

    sources: list of dicts {host, port, name}; port = the plugin's Data Port.
    analog:  None (digital TTL events), or {host, port, ttl_channel, thr_v, hyst_v, pd_channel (or None),
             ttl_source, ttl_line, fs_probe, spike_post, offset_ms}: read the stimulus TTL from an ADC stream."""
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
    A = None
    if analog:
        sources = list(sources) + [{"host": analog["host"], "port": int(analog["port"]), "name": "ADC"}]
        asub = ctx.socket(zmq.SUB)
        asub.setsockopt(zmq.RCVHWM, 20000)
        asub.setsockopt(zmq.SUBSCRIBE, b"DATA")
        asub.connect("tcp://%s:%d" % (analog["host"], int(analog["port"])))
        poller.register(asub, zmq.POLLIN)
        subs.append(asub)
        hb.append(None)
        state.append({"last_rx": 0.0, "hb_ok": False, "hb_sent": 0.0, "msgs": 0})
        tsrc = int(analog.get("ttl_source", 0))
        subs[tsrc].setsockopt(zmq.SUBSCRIBE, b"DATA")       # one channel of the probe: exact block ends
        A = {"i": len(sources) - 1, "tsrc": tsrc, "line": int(analog.get("ttl_line", 0)),
             "ttl_ch": int(analog.get("ttl_channel", 0)),
             "pd_ch": None if analog.get("pd_channel") is None else int(analog["pd_channel"]),
             "fs_p": float(analog.get("fs_probe", 30000.0)), "fs": None,
             "schmitt": Schmitt(analog.get("thr_v", 2.3), analog.get("hyst_v", 0.3)),
             "pd": None, "meter": None, "blocks": None, "spikes": None,
             "edges": [], "n_edges": 0, "chans": set(), "t_first": None, "assumed": False,
             "pa": [], "pp": [], "ps": [],                 # unpaired block ends (ms, sample): ADC, probe, spikes
             "grp": None, "probe_chans": set(), "probe_data": None, "probe_ch": None,
             "ana": [], "dig": [], "level": None, "said": set()}
    n_src = len(sources) - (1 if A else 0)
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


    # ------------------------------------------------------------------ analog TTL (ADC stream)
    def _match(la, lp, link):
        """Pair block ends of the same Open Ephys cycle (same header time, within 6 ms)."""
        while la and lp:
            d = la[0][0] - lp[0][0]
            if abs(d) <= 6:
                link.add(la.pop(0)[1], lp.pop(0)[1])
            elif d < 0:
                la.pop(0)
            else:
                lp.pop(0)
        del la[:-200], lp[:-200]

    def _adc_init(fs):
        A["fs"] = fs
        A["t_first"] = time.time()
        A["meter"] = DelayMeter(fs)
        A["pd"] = Photodiode(fs) if A["pd_ch"] is not None else None
        A["blocks"] = ClockLink(fs, A["fs_p"], "blocks")
        A["spikes"] = ClockLink(fs, A["fs_p"], "spikes", post=float(analog.get("spike_post", 32)))
        A["pa_s"] = []
        A["onsets"] = []
        A["a_end"] = -1

    def _data(i, parts):
        if i == A["tsrc"] and A["probe_data"] is False:      # still queued after the unsubscribe: skip unread
            return
        try:
            h = _loads(parts[1])
        except ValueError:
            return
        c = h.get("content") or {}
        ch = int(c.get("channel_num", -1))
        n = int(c.get("num_samples", 0))
        s0 = int(c.get("sample_num", 0))
        ts = h.get("timestamp")
        if i == A["tsrc"]:                                   # the probe's own continuous data
            if A["probe_data"] is False:
                return
            A["probe_chans"].add(ch)
            if len(A["probe_chans"]) > 2:                    # all channels selected: far too much to read
                A["probe_data"] = False
                subs[i].setsockopt(zmq.UNSUBSCRIBE, b"DATA")
                out_q.put(("log", "the ZMQ Interface of %s sends many channels of continuous data - LiveRF "
                           "ignores them and links the clocks through the spike times instead. For the exact "
                           "link select ONE channel in that ZMQ Interface (spikes are sent regardless)"
                           % sources[i]["name"]))
                return
            if A["probe_ch"] is None:
                A["probe_ch"] = ch
            if ch == A["probe_ch"] and ts is not None and A["fs"]:
                A["probe_data"] = True
                A["pp"].append((int(ts), s0 + n))
                _match(A["pa"], A["pp"], A["blocks"])
            return
        if i != A["i"] or len(parts) < 3:
            return
        if len(A["chans"]) < 64:
            A["chans"].add(ch)
        if ch != A["ttl_ch"] and ch != A["pd_ch"]:
            return
        x = np.frombuffer(parts[2], dtype=np.float32)[:n]
        if A["fs"] is None:
            _adc_init(float(c.get("sample_rate") or analog.get("fs", 30300.5)))
        if ch == A["ttl_ch"]:
            for sm, lv in A["schmitt"].feed(x, s0):
                A["edges"].append((sm, lv))
                A["meter"].ttl_edge(sm)
                A["n_edges"] += 1
            A["a_end"] = s0 + n
            if ts is not None:
                A["pa"].append((int(ts), s0 + n))
                A["pa_s"].append((int(ts), s0 + n))
                _match(A["pa"], A["pp"], A["blocks"])
                _match(A["pa_s"], A["ps"], A["spikes"])
        elif A["pd"] is not None:
            A["onsets"].extend(A["pd"].feed(x, s0))
        while A["onsets"] and A["onsets"][0] <= A["a_end"]:  # only once the TTL edges up to there are in
            A["meter"].light_onset(A["onsets"].pop(0))

    def _spike_anchor(ts, sn):
        """Newest spike of one Open Ephys cycle ~ the end of the probe's block (see adc_ttl.ClockLink)."""
        g = A["grp"]
        if g is None or ts - g[0] > 3:
            if g is not None and A["fs"]:
                A["ps"].append((g[0], g[1]))
                _match(A["pa_s"], A["ps"], A["spikes"])
            A["grp"] = [ts, sn]
        elif sn > g[1]:
            g[1] = sn

    def _link(now):
        if A["fs"] is None:
            return None
        if A["blocks"].fit():
            return A["blocks"]
        if A["spikes"].fit():
            return A["spikes"]
        if now - A["t_first"] > 20.0:                        # nothing to link with: assume a common start
            A["assumed"] = True
            return "assumed"
        return None

    def _flush_edges(now):
        if not A["edges"]:
            return
        lk = _link(now)
        if lk is None:
            return
        a = np.asarray(A["edges"], dtype=np.int64)
        A["edges"] = []
        if lk == "assumed":
            ps = a[:, 0] * (A["fs_p"] / A["fs"])
        else:
            A["assumed"] = False
            ps = lk.convert(a[:, 0])
        ps = np.rint(ps - float(analog.get("offset_ms", 0.0)) * A["fs_p"] / 1000.0).astype(np.int64)
        out_q.put(("ttl", A["tsrc"], ps, np.full(len(ps), A["line"], np.int16), a[:, 1].astype(np.int8)))
        A["ana"].extend(zip(ps.tolist(), a[:, 1].tolist()))
        del A["ana"][:-400]

    def _adc_status(now):
        st = state[A["i"]]
        d = {"age": (now - st["last_rx"]) if st["last_rx"] else None, "heartbeat": st["hb_ok"], "msgs": st["msgs"],
             "port": sources[A["i"]]["port"], "fs": A["fs"], "channels": sorted(A["chans"])[:16],
             "ttl_channel": A["ttl_ch"], "pd_channel": A["pd_ch"], "edges": A["n_edges"],
             "waiting": len(A["edges"]), "level": A["schmitt"].level, "thr": (A["schmitt"].lo, A["schmitt"].hi),
             "ttl_range": A["schmitt"].take_range(), "assumed": A["assumed"], "probe_data": A["probe_data"]}
        if A["fs"]:
            lk = A["blocks"] if A["blocks"].ready() else A["spikes"]
            d["clock"] = lk.info()
            d["delay"] = A["meter"].stats()
            if A["pd"] is not None:
                d["pd_range"] = A["pd"].take_range()
                d["pd_levels"] = (A["pd"].lo, A["pd"].hi)
            if A["dig"] and A["ana"]:                        # the same edges on a digital line: a direct check
                an = np.asarray(A["ana"], dtype=np.float64)
                df = []
                for sn, lv in A["dig"]:
                    m = an[an[:, 1] == lv, 0]
                    if len(m):
                        k = float(m[np.argmin(np.abs(m - sn))] - sn)
                        if abs(k) < 0.05 * A["fs_p"]:
                            df.append(k / A["fs_p"] * 1000.0)
                if len(df) >= 5:
                    d["sync_check"] = {"n": len(df), "mean_ms": float(np.mean(df)), "sd_ms": float(np.std(df))}
        out_q.put(("adc", d))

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
                    if A is not None and parts[0][:4] == b"DATA":
                        _data(i, parts)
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
                        if A is not None and i == A["tsrc"] and h.get("timestamp") is not None:
                            _spike_anchor(int(h["timestamp"]), sn)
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
                        if A is not None and i == A["tsrc"] and line == A["line"]:
                            A["dig"].append((sn, 1 if lvl else 0))
                            del A["dig"][:-200]
                        st["ttls"] += 1
                        if sn > st["last_sample"]:
                            st["last_sample"] = sn
            now = time.time()
            if now - last_flush > 0.05:
                last_flush = now
                if A is not None:
                    _flush_edges(now)
                for i in range(n_src):
                    if buf_s[i]:
                        a = np.asarray(buf_s[i], dtype=np.int64)
                        out_q.put(("spikes", i, a[:, 0].copy(), a[:, 1].astype(np.int32)))
                        buf_s[i] = []
                    if buf_t[i]:
                        a = np.asarray(buf_t[i], dtype=np.int64)
                        out_q.put(("ttl_raw" if A is not None else "ttl", i, a[:, 0].copy(), a[:, 1].astype(np.int16),
                                   a[:, 2].astype(np.int8)))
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
                    if i >= n_src:
                        _adc_status(now)
                        continue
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
