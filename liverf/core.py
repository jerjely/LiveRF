"""LiveRF back end: owns the Open Ephys receiver process, the VisRig link and the RF engine, and runs
them in a worker thread. The GUI talks to it with commands (a queue) and reads `snapshot()`.
"""
from __future__ import annotations

import json
import multiprocessing as mp
import os
import queue
import threading
import time
import traceback

import numpy as np

from . import __version__
from .engine import Engine, Source
from .link import LIVERF_PORT, VISRIG_PORT, Link
from .oe_source import receiver_main
from .probe_protocol import PROBE_CAP
from .run_files import safe_name
from .search import Search, make_targets, manual_targets, tile_targets
from .probe import (default_layout, describe, layout_from_settings, openephys_live_configs, preset_layout,
                    same_layout)
from .stimulus import ScreenGeometry, load_rfm


class Core:
    def __init__(self, settings):
        self.s = settings
        self.cmd = queue.Queue()
        self.lock = threading.Lock()
        self.log_lines = []
        self.result = None              # last engine.analyze() output
        self.result_id = 0
        self.status = {"sources": [], "visrig": {}, "run": None, "frames": None, "load": None}
        self.layouts = []
        self.layout_version = 0         # bumped whenever self.layouts changes (GUI redraws the probe)
        self._cfg_mtime = 0.0
        self.engine = None
        self.stack = None
        self.geom = ScreenGeometry(settings.get("geometry") or {})
        self.rfm_size = (0, 0)
        self.proc = None
        self.out_q = None
        self.stop_ev = None
        self.link = None
        self.visrig = {"last": 0.0, "host": None, "version": None, "spot": None, "geometry": None, "rfm": None,
                       "running": False}
        self.quit = False
        self.search = Search(log=self.log, send=self._send_block)
        from .oe_record import Recorder
        self.recorder = Recorder(log=self.log, reply=self._reply, host=self.s.get("oe_host", "127.0.0.1"),
                                 port=int(self.s.get("oe_http_port", 37497)), pre_s=float(self.s.get("rec_pre_s", 10)),
                                 post_s=float(self.s.get("rec_post_s", 10)), enabled=bool(self.s.get("oe_record", True)))
        self.recorder.parents = [str(x) for x in (self.s.get("rec_parents") or [])]
        from .run_files import Receiver
        rf = self.s.get("run_files") or {}
        self.files = Receiver(self.recorder.folder_for, self.log, self._file_peers, port=int(rf.get("port", 47612)),
                              subfolder=rf.get("folder", "VisRig"))
        self.files.enabled = bool(rf.get("enabled", True))
        self._rec_watch = None          # (run name, time the stimulus may start) while waiting for VisRig's run_start
        self._rf_asked = False          # play_stimulus sent and VisRig's run has not started yet
        self._rf_cancel_until = 0.0     # Stop pressed while such a run was pending: stop it when it shows up
        self.rf_find = {"state": "idle", "auto": False, "runs": 0, "counts": [], "max_runs": 4, "msg": "",
                        "t": 0.0, "version": 0}
        self.search_covered = set()          # channels targeted in earlier tiling rounds
        self.search_round = 0
        self.search.on_battery_done = self._save_battery_results
        self.kept_result = None              # maps kept after the simulator stops ("keep the maps")
        self.kept_engine = None
        self.battery_file = None
        self.t = threading.Thread(target=self._loop, name="liverf-core", daemon=True)

    # ------------------------------------------------------------------ public (GUI thread)
    def start(self):
        self._build()
        self.t.start()

    def send(self, *cmd):
        self.cmd.put(cmd)

    def snapshot(self):
        with self.lock:
            return self.result_id, self.result, dict(self.status), list(self.log_lines[-400:])

    def channel_maps(self, c):
        eng = self.engine                     # no lock: reads the arrays of the last finished analysis
        if eng is None:
            return None
        return eng.channel_maps(c)

    def stop(self):
        self.quit = True
        try:
            self.t.join(2.0)
        except RuntimeError:
            pass
        self._stop_receiver()
        self.recorder.quit()
        self.files.close()
        if self.link:
            self.link.close()

    # ------------------------------------------------------------------ internals
    def log(self, text):
        line = time.strftime("%H:%M:%S  ") + str(text)
        with self.lock:
            self.log_lines.append(line)
        print(line, flush=True)

    def _oe_local(self):
        return str(self.s.get("oe_host", "")).strip().lower() in ("", "127.0.0.1", "localhost", "::1")

    def _auto_sources(self):
        return [i for i, src in enumerate(self.s["sources"])
                if not (src.get("settings_xml") or "") and src.get("probe", "auto") == "auto"]

    def _layout_for(self, src, quiet=False):
        """Layout for one stream: its settings.xml if given, else (probe type "auto") the layout in Open
        Ephys's live config on this PC, else the chosen probe type's bank-0 layout."""
        name, n = src["name"], int(src["channels"])
        xml = src.get("settings_xml") or ""
        if xml and os.path.exists(xml):
            try:
                lay = layout_from_settings(xml, name)
                if lay.n != n:
                    self.log("⚠ %s: settings.xml has %d channels, %d expected - using it anyway" % (name, lay.n, n))
                    src["channels"] = lay.n
                return lay
            except Exception as e:
                self.log("⚠ %s: could not read probe layout from %s (%s)" % (name, os.path.basename(xml), e))
        kind = src.get("probe", "auto")
        if kind != "auto":
            return preset_layout(name, kind, n)
        if self._oe_local():
            for cfg in openephys_live_configs():
                try:
                    lay = layout_from_settings(cfg, name)
                except Exception:
                    continue
                if lay.n == n:
                    lay.source = "Open Ephys config (%s)" % os.path.basename(cfg)
                    return lay
        if not quiet:
            self.log("⚠ %s: probe layout unknown (no settings.xml and no %s probe in Open Ephys's config on this "
                     "PC) - showing a 4-shank stand-in. Set the probe type in Setup → Connections." % (name, name))
        return default_layout(name, n)

    def _layouts(self):
        lays = []
        for src in self.s["sources"]:
            lay = self._layout_for(src)
            self.log("%s probe layout: %s - %s" % (src["name"], describe(lay), lay.source))
            lays.append(lay)
        self._cfg_mtime = self._live_cfg_mtime()
        self.layout_version += 1
        return lays

    def _live_cfg_mtime(self):
        cfgs = openephys_live_configs() if self._oe_local() else []
        return os.path.getmtime(cfgs[0]) if cfgs else 0.0

    def _refresh_auto_layouts(self):
        """Pick up a probe change in Open Ephys (e.g. 4-shank -> single shank) without a restart. The engine
        keeps its per-channel sums; only positions, shanks and depths change."""
        idx = self._auto_sources()
        if not idx or self.engine is None:
            return
        mt = self._live_cfg_mtime()
        if mt == self._cfg_mtime:
            return
        self._cfg_mtime = mt
        changed = False
        for i in idx:
            if i >= len(self.layouts):
                continue
            new = self._layout_for(self.s["sources"][i], quiet=True)
            if new.source.startswith("stand-in") or same_layout(new, self.layouts[i]):
                continue
            self.layouts[i] = new
            if i < len(self.engine.sources):
                self.engine.sources[i].layout = new
            self.log("%s: probe layout changed in Open Ephys - now %s" % (new.name, describe(new)))
            changed = True
        if changed:
            self.layout_version += 1

    def _build(self):
        """(Re)create engine, receiver and link from the settings."""
        if getattr(self, "recorder", None) is not None:
            self.recorder.configure(host=self.s.get("oe_host", "127.0.0.1"), port=int(self.s.get("oe_http_port", 37497)),
                                    pre_s=float(self.s.get("rec_pre_s", 10)), post_s=float(self.s.get("rec_post_s", 10)),
                                    enabled=bool(self.s.get("oe_record", True)))
        if getattr(self, "files", None) is not None:
            rf = self.s.get("run_files") or {}
            self.files.enabled = bool(rf.get("enabled", True))
            self.files.subfolder = safe_name(rf.get("folder", "VisRig"))
        self._stop_receiver()
        self.layouts = self._layouts()
        sources = [Source(src["name"], int(src["channels"]), float(src.get("fs", 30000.0)), lay)
                   for src, lay in zip(self.s["sources"], self.layouts)]
        eng = Engine(sources, ttl_source=int(self.s["ttl_source"]), ttl_line=int(self.s["ttl_line"]),
                     delay_ms=float(self.s["delay_ms"]), lags=[tuple(x) for x in self.s["lags_ms"]],
                     log=self.log)
        eng.set_eye_config(**self.s.get("eye", {}))
        if self.s.get("ttl_mode", "analog") == "analog":
            eng.late_s = 8.0                 # edges wait for the clock link in the first seconds
        eng.edge_hook = self.search.edge
        eng.keep_from_hook = self.search.keep_from
        if self.stack is not None:
            eng.set_stack(self.stack)
        with self.lock:
            self.engine = eng
            self.result = self.kept_result
            self.result_id += 1
        self.out_q = mp.Queue()
        self.stop_ev = mp.Event()
        srcs = [{"host": self.s["oe_host"], "port": int(src["port"]), "name": src["name"]}
                for src in self.s["sources"]]
        analog = None
        self.status["adc"] = None
        self._adc_said = {}
        self._adc_t0 = time.time()
        self.delay_measured = None
        if self.s.get("ttl_mode", "analog") == "analog":
            ad = self.s.get("adc") or {}
            tsrc = min(int(self.s["ttl_source"]), len(self.s["sources"]) - 1)
            pd = int(ad.get("pd_channel", -1))
            analog = {"host": self.s["oe_host"], "port": int(ad.get("port", 5558)),
                      "ttl_channel": int(ad.get("ttl_channel", 0)), "thr_v": float(ad.get("thr_v", 2.3)),
                      "hyst_v": float(ad.get("hyst_v", 0.3)), "pd_channel": pd if pd >= 0 else None,
                      "ttl_source": tsrc, "ttl_line": int(self.s["ttl_line"]),
                      "fs_probe": float(self.s["sources"][tsrc].get("fs", 30000.0)),
                      "spike_post": int(ad.get("spike_post", 32)), "offset_ms": float(ad.get("offset_ms", 0.0))}
            for src in self.s["sources"]:
                if abs(analog["port"] - int(src["port"])) <= 1:
                    self.log("⚠ the ADC stream's data port %d collides with %s's ZMQ Interface (data port %d, and "
                             "every ZMQ Interface also uses its data port + 1) - use %d for the ADC stream, in "
                             "Open Ephys and here" % (analog["port"], src["name"], int(src["port"]),
                                                      max(int(x["port"]) for x in self.s["sources"]) + 2))
        self.proc = mp.Process(target=receiver_main, args=(srcs, self.out_q, self.stop_ev,
                                                           int(self.s.get("electrode_offset", 1)), analog),
                               name="liverf-zmq", daemon=True)
        self.proc.start()
        self.status["sources"] = [{"name": src["name"], "port": src["port"]} for src in self.s["sources"]]
        if self.link is None:
            try:
                self.link = Link("LiveRF", LIVERF_PORT, (self.s["visrig_host"], VISRIG_PORT))
            except OSError as e:
                self.log("⚠ VisRig link: UDP port %d is taken (%s) - is LiveRF already running?" % (LIVERF_PORT, e))
        else:
            self.link.set_peer(self.s["visrig_host"], VISRIG_PORT)
        if analog:
            ttl = "ADC %d of the stream on port %d (threshold %.2f V), on %s's clock" % (
                analog["ttl_channel"], analog["port"], analog["thr_v"], self.s["sources"][analog["ttl_source"]]["name"])
        else:
            ttl = "%s line %d" % (self.s["sources"][int(self.s["ttl_source"])]["name"], int(self.s["ttl_line"]))
        self.log("Listening to Open Ephys at %s port(s) %s; TTL = %s; screen delay %.1f ms; VisRig at %s" % (
            self.s["oe_host"], ", ".join(str(x["port"]) for x in srcs), ttl, float(self.s["delay_ms"]),
            self.s["visrig_host"]))

    def _stop_receiver(self):
        if self.proc is not None:
            self.stop_ev.set()
            self.proc.join(2.0)
            if self.proc.is_alive():
                self.proc.terminate()
            self.proc = None

    def _loop(self):
        last_an = 0.0
        last_frames = -1
        last_hello = 0.0
        last_probe_check = 0.0
        while not self.quit:
            try:
                self._commands()
                self._drain()
                self._link()
                eng = self.engine
                if eng is not None:
                    eng.process()                 # the GUI never touches the engine, only results
                    now = time.time()
                    if now - last_hello > 5.0 and self.link:
                        fs = self.files.snapshot()
                        self.link.send("hello", version=__version__,
                                       caps=(["oe_record"] if self.recorder.enabled else [])
                                       + (["run_files"] if fs["enabled"] else []),
                                       run_files_port=fs["port"])
                        last_hello = now
                    if now - last_probe_check > 3.0:
                        last_probe_check = now
                        self._refresh_auto_layouts()
                    self._rf_find_tick()
                    if self.search.state not in ("idle", "done", "stopped"):
                        self.search.tick(eng.t_now(), eng._spikes, self._can_send_block)
                    done = eng.n_frames + eng._buf_n
                    if self.kept_result is not None and eng is not self.kept_engine and done > 0:
                        self.kept_result = None            # new sparse-noise data: real maps replace the kept ones
                        self.log("new RFM data - the kept (simulated) maps are replaced by the live maps")
                    if eng.stack is not None and now - last_an > float(self.s["analysis_s"]) and done != last_frames \
                            and self.kept_result is None:
                        res = eng.analyze(score_thr=float(self.s["score_thr"]))
                        with self.lock:
                            self.result = res
                            self.result_id += 1
                        last_an = time.time()
                        last_frames = done
                    self._status()
                    if self.proc is not None and not self.proc.is_alive() and not self.quit:
                        self.log("⚠ the Open Ephys receiver stopped (exit code %s) - restarting it" % self.proc.exitcode)
                        self._build()
                time.sleep(0.01)
            except Exception:
                self.log("⚠ internal error:\n" + traceback.format_exc())
                time.sleep(0.5)

    def _drain(self):
        eng = self.engine
        q = self.out_q
        if q is None or eng is None:
            return
        for _ in range(500):
            try:
                m = q.get_nowait()
            except queue.Empty:
                break
            except (EOFError, OSError):
                break
            kind = m[0]
            if kind == "spikes":
                eng.feed_spikes(m[1], m[2], m[3])
            elif kind == "ttl":
                eng.feed_ttl(m[1], m[2], m[3], m[4])
            elif kind == "ttl_raw":                          # analog TTL in use: digital events are only counted
                for ln in np.unique(m[3]):
                    eng.ttl_lines_seen[int(ln)] = eng.ttl_lines_seen.get(int(ln), 0) + int(np.sum(m[3] == ln))
            elif kind == "adc":
                self._adc(m[1])
            elif kind == "log":
                self.log("⚠ " + str(m[1]))
            elif kind == "status":
                eng.note_latest(m[1], m[2].get("last_sample"))
                if m[1] < len(self.status["sources"]):
                    self.status["sources"][m[1]].update(m[2])

    def _adc(self, d):
        """Once a second from the receiver: the analog TTL's signal, clock link and measured delay."""
        eng = self.engine
        said = self._adc_said

        def once(key, text, again=None):
            if said.get(key) != again:
                said[key] = again
                self.log(text)

        d["delay_used_ms"] = eng.delay * 1000.0
        self.status["adc"] = d
        ad = self.s.get("adc") or {}
        if d.get("age") is None:
            if d.get("msgs", 0) == 0 and time.time() - self._adc_t0 > 8.0:
                once("nodata", "⚠ no data from the ADC stream on port %s - add a second ZMQ Interface in Open "
                     "Ephys with stream OneBox-ADC and data port %s, and start acquisition" % (d["port"], d["port"]))
            return
        if d.get("fs") is None:
            if d.get("channels"):
                once("chan", "⚠ the ADC ZMQ Interface sends channel(s) %s but not the TTL channel %d - select it "
                     "in that ZMQ Interface's channel list" % (d["channels"], d["ttl_channel"]))
            return
        lo, hi = d.get("ttl_range") or (None, None)
        if d.get("edges", 0) == 0 and lo is not None and np.isfinite(lo):
            t_lo, t_hi = d["thr"]
            if hi < t_hi or lo > t_lo:
                once("range", "ADC %d sits at %.2f - %.2f V and has not crossed the threshold (%.2f / %.2f V) yet"
                     % (d["ttl_channel"], lo, hi, t_lo, t_hi), again=(round(lo, 1), round(hi, 1)))
        ck = d.get("clock") or {}
        if d.get("assumed"):
            once("clock", "⚠ no clock link between the ADC stream and the probe (no spikes, no probe data): the "
                 "TTL times assume both streams started together - they may be off by many ms", again="assumed")
        elif ck.get("ready") and ck.get("pairs", 0) >= 300:
            how = ("block ends, exact" if ck["mode"] == "blocks" else "newest spike per block, ~1 ms")
            once("clock", "ADC -> probe clock linked (%s): rate %+.1f ppm from nominal, ADC sample 0 = probe time "
                 "%+.1f ms, single blocks scatter %.2f ms" % (how, ck["ppm"], ck["start_offset_ms"], ck["scatter_ms"]),
                 again=ck["mode"])
        sc = d.get("sync_check")
        if sc and sc["n"] >= 20:
            once("sync", "Clock check against the digital TTL line: the converted ADC edges are %+.2f ms from "
                 "the digital edges (sd %.2f ms, %d edges)" % (sc["mean_ms"], sc["sd_ms"], sc["n"]),
                 again=round(sc["mean_ms"], 1))
        dl = d.get("delay") or {}
        if dl.get("n", 0) >= 10:
            self.delay_measured = dl["median_ms"]
            armed = eng.run is not None and eng.run.get("armed")
            if self.s.get("delay_auto", True) and not armed and abs(dl["median_ms"] - eng.delay * 1000.0) > 0.5 \
                    and 0.0 <= dl["median_ms"] <= 120.0:
                eng.delay = dl["median_ms"] / 1000.0
                self.log("Screen delay from the photodiode: %.1f ms (spread %.1f ms, %d edges) - used from now on"
                         % (dl["median_ms"], dl["spread_ms"], dl["n"]))
            if dl.get("late", 0) + dl.get("early", 0) > said.get("late_n", 0):
                said["late_n"] = dl.get("late", 0) + dl.get("early", 0)
                self.log("⚠ photodiode: %d of the last %d light onsets came more than 12 ms off the usual delay "
                         "(late or dropped frames)" % (said["late_n"], dl["n"]))
        elif ad.get("pd_channel", -1) >= 0 and d.get("edges", 0) >= 40 and dl.get("onsets", 0) == 0:
            once("pd", "⚠ %d TTL edges but no light onset on the photodiode channel (ADC %s) - the fixed screen "
                 "delay of %.1f ms is used" % (d["edges"], d.get("pd_channel"), eng.delay * 1000.0))

    # ------------------------------------------------------------------ find receptive fields
    def _rf_set(self, state, msg):
        self.rf_find["state"] = state
        self.rf_find["msg"] = msg
        self.rf_find["version"] += 1
        self.log("Find receptive fields: " + msg)

    def _cmd_rf_find(self, auto=True, max_runs=4):
        """Have VisRig play sparse noise. auto: repeat runs while the number of RF channels still grows clearly
        (at most max_runs); otherwise one more run that adds to the maps."""
        if self.rf_find["state"] in ("request", "sent", "playing", "evaluating"):
            self.log("Find receptive fields: already running")
            return
        if self.stack is None:
            self._rf_set("idle", "load the sparse-noise frames first (File → Load sparse-noise frames)")
            return
        if self.kept_result is not None:
            self.kept_result = None
            self.log("the kept (simulated) maps are dropped - mapping real receptive fields")
        self.rf_find.update(auto=bool(auto), max_runs=int(max_runs))
        if auto:
            self.rf_find.update(runs=0, counts=[])
        self._rf_set("request", "asking VisRig for sparse noise" + (" (up to %d runs)" % max_runs if auto else
                                                                    " (one more run)"))

    def _cmd_rf_find_stop(self):
        st = self.rf_find["state"]
        if st in ("sent", "playing") and self.link:
            self.link.send("stop_stimulus", reliable=True, stimulus="rfm")
        if st == "sent" or self._rf_asked:
            # VisRig may not have the run yet (the request is still on its way, or it is between the request and
            # the Open Ephys handshake) and then ignores this stop: stop the run when it announces itself
            self._rf_cancel_until = time.time() + 90.0 + self.recorder.pre_s
        self._rf_asked = False
        if st in ("request", "sent", "playing", "evaluating"):
            self._rf_set("stopped", "stopped - the maps so far are kept")

    def _rf_cancelled(self, run_name, stimulus):
        """A sparse-noise run that LiveRF asked for and the user then stopped before VisRig had started it is
        showing up now (record request or run start): tell VisRig to stop it. True if that was the case."""
        if time.time() >= self._rf_cancel_until or self.rf_find["state"] != "stopped":
            return False
        is_rfm = stimulus == "rfm" if stimulus is not None else "RFM" in str(run_name or "").upper()
        if not is_rfm:
            return False
        self._rf_cancel_until = 0.0
        self.log("Find receptive fields: VisRig started %s after Stop - stopping it" % (run_name or "the run"))
        if self.link:
            self.link.send("stop_stimulus", reliable=True, stimulus="rfm")
        return True

    def _rf_find_tick(self):
        rf = self.rf_find
        now = time.time()
        if rf["state"] == "request":
            caps = self.visrig.get("caps") or []
            if not (self.link and self.link.connected()):
                if rf["msg"] != "waiting for VisRig (not connected)":
                    rf["msg"] = "waiting for VisRig (not connected)"
                    rf["version"] += 1
                return
            if "remote_rfm" not in caps:
                self._rf_set("idle", "this VisRig version cannot start sparse noise for LiveRF yet - start the RFM "
                                     "run in VisRig (update VisRig for the button)")
                return
            if self.visrig.get("running"):
                if rf["msg"] != "waiting for VisRig to finish its current stimulus":
                    rf["msg"] = "waiting for VisRig to finish its current stimulus"
                    rf["version"] += 1
                return
            self.link.send("play_stimulus", reliable=True, stimulus="rfm", requested_by="LiveRF")
            self._rf_asked = True
            self._rf_cancel_until = 0.0
            rf["t"] = now
            self._rf_set("sent", "VisRig asked to play sparse noise (run %d)" % (rf["runs"] + 1))
        elif rf["state"] == "sent" and now - rf["t"] > 45.0 + self.recorder.pre_s:
            self._rf_asked = False
            self._rf_set("stopped", "VisRig did not start the sparse noise - check VisRig")
        elif rf["state"] == "evaluating" and now >= rf["t"]:
            res = self.engine.analyze(score_thr=float(self.s["score_thr"]))
            with self.lock:
                self.result = res
                self.result_id += 1
            n = int(np.count_nonzero(res["polarity"] > 0))
            rf["runs"] += 1
            prev = rf["counts"][-1] if rf["counts"] else 0
            rf["counts"].append(n)
            gain = n - prev
            grow = rf["runs"] < 2 or gain >= max(3, 0.05 * max(prev, 1))
            if rf["auto"] and grow and rf["runs"] < rf["max_runs"]:
                self._rf_set("request", "run %d: %d RF channels (+%d) - still growing, one more run" % (
                    rf["runs"], n, gain))
            elif gain < 0 and rf["runs"] > 1:
                self._rf_set("done", "%d RF channels after run %d - FEWER than before (%d). Check the log for TTL "
                                     "warnings on the last run; Setup → Clear maps and Find receptive fields again if "
                                     "it was faulty." % (n, rf["runs"], prev))
            else:
                why = ("stable" if not grow else "%d runs reached" % rf["max_runs"]) if rf["auto"] else "extra run"
                self._rf_set("done", "%d RF channels after %d run(s) (+%d in the last, %s). Not enough? Map more "
                                     "adds another run." % (n, rf["runs"], gain, why))

    def _file_peers(self):
        """Who may send run files: the VisRig PC from the settings and the one the link last heard from."""
        return {self.s.get("visrig_host"), self.visrig.get("host")}

    def _reply(self, mtype, **fields):
        if self.link:
            self.link.send(mtype, reliable=True, **fields)

    def _rec_watchdog(self):
        """Stop a recording VisRig asked for if its stimulus never starts, or if the VisRig link is lost mid-run."""
        r = self.recorder.snapshot()
        if r["state"] != "recording":
            return
        if self._rec_watch and time.time() > self._rec_watch[1]:
            self.log("⚠ VisRig asked for a recording of %s but its stimulus did not start - stopping the recording"
                     % self._rec_watch[0])
            self._rec_watch = None
            self.recorder.release()
        elif self.visrig.get("last") and time.time() - self.visrig["last"] > 30.0:
            self.log("⚠ no word from VisRig for 30 s during a recording - stopping the Open Ephys recording")
            self.recorder.run_ended()

    def _status(self):
        self._rec_watchdog()
        self.status["oe_record"] = self.recorder.snapshot()
        self.files.flush_log()
        self.status["run_files"] = self.files.snapshot()
        if self.recorder.parents != self.s.get("rec_parents"):
            self.s["rec_parents"] = list(self.recorder.parents)        # saved with the settings by the GUI
        self.status["rf_find"] = {k: (list(v) if isinstance(v, list) else v) for k, v in self.rf_find.items()}
        eng = self.engine
        r = eng.run
        self.status["run"] = None if r is None else {
            "name": r.get("name"), "stimulus": r.get("stimulus"), "armed": r.get("armed"),
            "frames_in": r.get("frames_in", 0), "frames_done": r.get("frames_done", 0), "n_total": r.get("n_total", 0),
            "edges": r.get("edges", 0)}
        self.status["frames"] = None if eng.stack is None else {
            "path": eng.stack.path, "n": eng.stack.n_frames, "grid": (eng.stack.ny, eng.stack.nx),
            "used": eng.n_frames + eng._buf_n, "runs": list(eng.runs_used)}
        self.status["eye"] = dict(eng.eye_stats, ref=eng.eye_ref, px_per_mm=eng.px_per_mm,
                                  enabled=eng.eye_cfg["enabled"], dropped_frames=eng.n_dropped)
        self.status["ttl_lines"] = dict(eng.ttl_lines_seen)
        self.status["ttl_seen"] = eng.ttl_seen
        v = dict(self.visrig)
        v["connected"] = bool(self.link and self.link.connected())
        self.status["visrig"] = v
        if (self.status.get("search") or {}).get("version") != self.search.version:
            self.status["search"] = self.search.snapshot()     # rebuilt only when something changed

    # ------------------------------------------------------------------ VisRig messages
    def _link(self):
        if not self.link:
            return
        for m in self.link.recv():
            t = m.get("type")
            if t == "_undelivered":
                self.log("⚠ VisRig did not confirm a message - is VisRig running with the LiveRF link on, "
                         "and is its IP right (%s)?" % self.s["visrig_host"])
                continue
            self.visrig["last"] = time.time()
            self.visrig["host"] = m.get("_from")
            if t == "hello":
                self.visrig["version"] = m.get("version")
                self.visrig["caps"] = list(m.get("caps") or [])
                self.visrig["spot"] = m.get("spot")
                self.visrig["running"] = bool(m.get("running"))
                if m.get("rfm"):
                    self.visrig["rfm"] = m["rfm"]
                if m.get("geometry"):
                    self._geometry(m["geometry"], m.get("rfm"))
            elif t == "record_request" and self._rf_cancelled(m.get("run_name"), None):
                pass                                   # the run Stop was pressed for: no recording, VisRig told to stop
            elif t == "record_request":
                self._rec_watch = (m.get("run_name"), time.time() + self.recorder.pre_s + 20.0)
                if self.search.block is not None and self.search.state == "sent":
                    self.search.block["sent"] = time.time() + self.recorder.pre_s + 10.0   # VisRig waits for us
                self.recorder.request(m.get("run_name"))
            elif t == "record_release":
                self._rec_watch = None
                self.recorder.release(m.get("run_name"))
            elif t == "run_start":
                self._rf_cancelled(m.get("run_name"), m.get("stimulus"))
                if m.get("stimulus") == "rfm":
                    self._rf_asked = False
                if m.get("stimulus") == "rfm" and self.rf_find["state"] in ("sent", "request"):
                    self._rf_set("playing", "sparse noise run %d playing (%s)" % (self.rf_find["runs"] + 1,
                                                                                 m.get("run_name")))
                self._rec_watch = None
                self.recorder.run_started(m.get("run_name"))
                self.visrig["running"] = True
                if m.get("geometry"):
                    self._geometry(m["geometry"], m.get("rfm"), reload_now=True)
                self.engine.run_start(m)
                if m.get("stimulus") == "probe":
                    if not self.search.run_start(m):
                        self.log("VisRig played a stimulus-search block LiveRF did not ask for - ignored")
                    elif self.search.block and self.search.block["dim"] == "battery":
                        self._save_battery(m)
                elif self.search.active and self.search.state in ("sent", "playing"):
                    self.search.stop("stopped: VisRig started another stimulus (%s)" % m.get("stimulus"))
            elif t == "run_end":
                if self.rf_find["state"] == "playing" and (self.engine.run or {}).get("stimulus") == "rfm":
                    if (m.get("summary") or {}).get("aborted"):
                        self._rf_set("stopped", "sparse noise run aborted - maps so far are kept")
                    else:
                        self.rf_find["t"] = time.time() + 1.5          # let the last spikes arrive, then judge
                        self._rf_set("evaluating", "run %d done - checking the maps" % (self.rf_find["runs"] + 1))
                self.recorder.run_ended(m.get("run_name"))
                self.visrig["running"] = False
                if (self.engine.run or {}).get("stimulus") == "probe":
                    self.search.run_end(m)
                self.engine.run_end(m)
            elif t == "probe_refused":
                self.search.refused(m)
            elif t == "spot":
                self.visrig["spot"] = m.get("spot")
            elif t == "eye":
                self.engine.feed_eye(m.get("run_name"), m.get("frames", []), m.get("cx", []), m.get("cy", []),
                                     m.get("valid", []), m.get("px_per_mm"))
                if not m.get("px_per_mm") and not getattr(self, "_warned_ppm", False):
                    self._warned_ppm = True
                    self.log("⚠ VisRig sends eye positions but the pupil is not calibrated (px/mm) - calibrate it "
                             "in VisRig to turn on the eye correction")
            elif t == "status":
                self.log("VisRig: %s" % m.get("text", ""))

    def _geometry(self, gdict, rfm=None, reload_now=False):
        g = ScreenGeometry(gdict)
        size = (int((rfm or {}).get("size_w", 0) or 0), int((rfm or {}).get("size_h", 0) or 0))
        changed = g.to_dict() != self.geom.to_dict() or (rfm is not None and size != self.rfm_size)
        self.visrig["geometry"] = g.to_dict()
        if not changed:
            return
        self.geom = g
        if rfm is not None:
            self.rfm_size = size
        self.s["geometry"] = g.to_dict()
        if self.stack is not None:
            self.log("VisRig's screen geometry / RFM image size changed - re-binning the frames")
            self._load(self.stack.path)

    # ------------------------------------------------------------------ commands
    def _commands(self):
        while True:
            try:
                c = self.cmd.get_nowait()
            except queue.Empty:
                return
            name, args = c[0], c[1:]
            try:
                getattr(self, "_cmd_" + name)(*args)
            except Exception:
                self.log("⚠ command %s failed:\n%s" % (name, traceback.format_exc()))

    def _load(self, path):
        t0 = time.time()
        self.status["load"] = {"path": path, "fraction": 0.0}

        def prog(f):
            self.status["load"] = {"path": path, "fraction": f}
        self.log("Loading frames %s …" % os.path.basename(path))
        st = load_rfm(path, self.geom, self.rfm_size[0], self.rfm_size[1], float(self.s["bin_deg"]), progress=prog)
        self.stack = st
        self.engine.set_stack(st)
        with self.lock:
            self.result = self.kept_result
            self.result_id += 1
        self.status["load"] = None
        self.log("Frames ready in %.1f s: %d frames, %d x %d bins, screen %s" % (
            time.time() - t0, st.n_frames, st.ny, st.nx, self.geom.mode))

    def _cmd_load_frames(self, path):
        self.s["frames_path"] = path
        self._load(path)

    def _cmd_keep_maps(self):
        """Keep the current maps (e.g. the simulator's) through the next rebuild, until new RFM data arrive."""
        if self.result is None:
            self.log("⚠ no maps to keep")
            return
        self.kept_result = self.result
        self.kept_engine = self.engine         # its frames do not count as new data
        self.log("Maps kept: %d RF channels stay available for the stimulus search until new sparse-noise data "
                 "arrive (Setup → Clear maps drops them)" % int(np.sum(self.result["polarity"] > 0)))

    def _cmd_reset(self):
        self.kept_result = None
        self.engine.reset()
        with self.lock:
            self.result = None
            self.result_id += 1

    def _cmd_rebuild(self):
        self._build()
        if self.s.get("frames_path") and self.stack is None and os.path.exists(self.s["frames_path"]):
            self._load(self.s["frames_path"])

    def _cmd_eye_config(self, cfg):
        self.s["eye"] = dict(cfg)
        self.engine.set_eye_config(**cfg)

    def _cmd_rebuild_maps(self):
        self.engine.rebuild()
        if self.engine.stack is not None:
            res = self.engine.analyze(score_thr=float(self.s["score_thr"]))
            with self.lock:
                self.result = res
                self.result_id += 1

    def _cmd_analyze(self):
        if self.engine.stack is not None:
            res = self.engine.analyze(score_thr=float(self.s["score_thr"]))
            with self.lock:
                self.result = res
                self.result_id += 1

    def _cmd_send_spot(self, azi, ele, diam=None, to_rows="", note=""):
        if not self.link:
            self.log("⚠ no VisRig link")
            return
        f = {"azi": round(float(azi), 1), "ele": round(float(ele), 1), "to_rows": to_rows, "note": note}
        if diam is not None and np.isfinite(diam):
            f["diam"] = round(float(diam), 1)
        self.link.send("set_spot", reliable=True, **f)
        self.log("→ VisRig: RF spot to azi %.1f, ele %.1f%s%s" % (
            f["azi"], f["ele"], (", diameter %.0f" % f["diam"]) if "diam" in f else "",
            {"selected": " and the selected location row", "all": " and all location rows"}.get(to_rows, "")))

    # ------------------------------------------------------------------ stimulus search
    def _send_block(self, block):
        if self.link:
            self.link.send("probe_block", reliable=True, **block)

    def _can_send_block(self):
        v = self.visrig
        if not (self.link and self.link.connected()):
            return False, "waiting for VisRig (link not connected)"
        caps = v.get("caps") or []
        if PROBE_CAP not in caps:
            if "probe4" in caps and self.search.dim() == "spatial":
                self.search.skip_dim("skipped: this VisRig (probe4) cannot show blob noise yet - update VisRig")
                if not self.search.active:
                    return False, "search done"
            elif "probe4" not in caps:
                return False, ("waiting for VisRig: this VisRig version does not offer the stimulus search yet "
                               "(update VisRig)")
        if v.get("running"):
            return False, "waiting for VisRig to finish its current stimulus"
        return True, ""

    def _cmd_search_start(self, channels, cfg=None, manual=None, mode="selected"):
        res = self.result
        if self.search.active:
            self.search.stop("stopped (restarted)")
        if mode in ("tile", "tile_next"):
            if res is None:
                self.log("⚠ stimulus search: no RF maps yet - run sparse noise first")
                return
            if mode == "tile":
                self.search_covered = set()
                self.search_round = 0
            pool = list(channels) or [int(g) for g in np.nonzero(res["polarity"] > 0)[0]]
            targets, notes, left = tile_targets(pool, res, cfg, exclude=self.search_covered,
                                                max_targets=int((cfg or {}).get("max_targets", 12)))
            if not targets:
                self.log("stimulus search: every RF channel is covered already - start again from round 1")
                return
            self.search_round += 1
            self.search_covered |= {ch for t in targets for ch in t["channels"]}
            self.log("stimulus search round %d: %s" % (self.search_round, notes[-1]))
            self.search.round = self.search_round
            self.search.start(targets, cfg, fps=60.0)
            return
        if manual:
            chans = list(channels) or list(range(self.engine.C))
            targets, notes = manual_targets(manual, chans)
            self.log("stimulus search: %d manual target(s), scored on %s" % (
                len(targets), "the %d selected channels" % len(channels) if channels else "all channels"))
        else:
            if res is None:
                self.log("⚠ stimulus search: no RF maps yet - run sparse noise first, or use manual targets")
                return
            targets, notes = make_targets(channels, res, max_targets=int((cfg or {}).get("max_targets", 6)), cfg=cfg)
        for n in notes:
            self.log("stimulus search: " + n)
        if not targets:
            self.log("⚠ stimulus search: none of the selected channels has a fitted RF")
            return
        geom = self.visrig.get("geometry") or {}
        self.search.start(targets, cfg, fps=float(geom.get("fps", 0) or 60.0))

    def _cmd_search_battery(self, cfg=None):
        if not self.search.targets:
            self.log("⚠ recorded battery: run a stimulus search first")
            return
        if self.search.active:
            self.log("⚠ recorded battery: wait for the search to finish (or stop it)")
            return
        self.search.start_battery(cfg)
        n = sum(len(self.search.battery_conditions(t)) for t in self.search.targets)
        self.log("Recorded battery: %d target(s), %d conditions in total, %d repeats each" % (
            len(self.search.targets), n, int(self.search.cfg["battery_reps"])))

    def _session_dir(self):
        d = os.path.join(os.path.expanduser("~"), "Documents", "LiveRF")
        os.makedirs(d, exist_ok=True)
        return d

    def _battery_payload(self):
        sr = self.search
        return {"app": "LiveRF", "version": __version__, "saved": time.strftime("%Y-%m-%d %H:%M:%S"),
                "sources": self.s["sources"], "ttl": [self.s["ttl_source"], self.s["ttl_line"]],
                "delay_ms": round(self.engine.delay * 1000.0, 2), "ttl_mode": self.s.get("ttl_mode"), "geometry": self.geom.to_dict(), "cfg": sr.cfg,
                "targets": [{k: t.get(k) for k in ("id", "channels", "azi", "ele", "diam", "rf_pol", "best",
                                                    "results", "units")} for t in sr.targets]}

    def _save_battery(self, run_start_msg):
        """When the recorded battery starts: write its exact block (every trial, label, stimulus) and the search
        results it was built from, named after VisRig's run."""
        name = run_start_msg.get("run_name") or time.strftime("%Y_%m_%d_%H%M%S")
        safe = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in str(name))
        p = os.path.join(self._session_dir(), safe + "_LiveRF_battery.json")
        data = self._battery_payload()
        data.update(run_name=name, block=self.search.block["msg"], fps=run_start_msg.get("fps"))
        with open(p, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=1, default=_json_safe)
        self.battery_file = p
        self.log("Recorded battery: block and search results saved to %s" % p)

    def _save_battery_results(self):
        if not self.battery_file:
            return
        p = self.battery_file.replace("_LiveRF_battery.json", "_LiveRF_battery_results.json")
        data = self._battery_payload()
        data["battery_file"] = os.path.basename(self.battery_file)
        with open(p, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=1, default=_json_safe)
        self.log("Recorded battery: live results saved to %s" % p)

    def _cmd_search_stop(self):
        blk = self.search.block
        self.search.stop()
        if self.link and blk is not None:
            self.link.send("probe_stop", reliable=True, block_id=blk["msg"]["block_id"])
            self.log("→ VisRig: stop the stimulus-search block")

    def _cmd_save(self, path, extra):
        st = self.engine.state()
        res = self.result
        meta = {"app": "LiveRF", "version": __version__, "saved": time.strftime("%Y-%m-%d %H:%M:%S"),
                "frames": self.stack.path if self.stack else None, "geometry": self.geom.to_dict(),
                "sources": self.s["sources"], "ttl": [self.s["ttl_source"], self.s["ttl_line"]],
                "delay_ms": round(self.engine.delay * 1000.0, 2), "ttl_mode": self.s.get("ttl_mode"),
                "adc": self.status.get("adc"), "runs": list(self.engine.runs_used), "extra": extra}
        arrays = dict(st)
        if res is not None:
            for k in ("q_on", "q_off", "lag_on", "lag_off", "polarity", "centre", "sigma", "angle", "diam", "q"):
                arrays["res_" + k] = np.asarray(res[k])
        for i, lay in enumerate(self.layouts):
            arrays["layout%d_x" % i] = lay.x
            arrays["layout%d_y" % i] = lay.y
            arrays["layout%d_shank" % i] = lay.shank
        np.savez_compressed(path, meta=json.dumps(meta, default=str), **arrays)
        if res is not None:
            csvp = os.path.splitext(path)[0] + "_rfs.csv"
            with open(csvp, "w", encoding="utf-8") as f:
                f.write("probe,channel,global,x_um,y_um,shank,polarity,score,azi_deg,ele_deg,diam_deg,spikes\n")
                pn = {0: "-", 1: "ON", 2: "OFF", 3: "ON-OFF"}
                for i, (src, lay) in enumerate(zip(self.engine.sources, self.layouts)):
                    for c in range(src.n):
                        g = src.offset + c
                        f.write("%s,%d,%d,%.1f,%.1f,%d,%s,%.2f,%s,%s,%s,%d\n" % (
                            src.name, c, g, lay.x[c], lay.y[c], lay.shank[c], pn[int(res["polarity"][g])],
                            res["q"][g], _f(res["centre"][g, 0]), _f(res["centre"][g, 1]), _f(res["diam"][g]),
                            res["n_spikes"][g]))
        self.log("Saved %s" % os.path.basename(path))


def _f(v):
    return "" if not np.isfinite(v) else "%.2f" % v


def _json_safe(o):
    if isinstance(o, np.ndarray):
        return o.tolist()
    if isinstance(o, (np.integer,)):
        return int(o)
    if isinstance(o, (np.floating,)):
        return float(o)
    if isinstance(o, set):
        return sorted(o)
    return str(o)

