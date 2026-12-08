"""Stimulus search window: start a search for the selected channels, follow it, and see each target's tuning."""
from __future__ import annotations

import json
import math

import numpy as np
import pyqtgraph as pg
from PySide6 import QtCore, QtGui, QtWidgets

from ..search import DEFAULT_CFG, DIM_LABEL, DIMS, estimate_seconds, make_targets, manual_targets, tile_targets
from .theme import ACCENT, MUTED, OK, TEXT, WARN, button

BLUE = (52, 120, 230)
GREEN = (40, 160, 90)


def _floats(text, default):
    try:
        v = [float(x) for x in text.replace(";", ",").split(",") if x.strip()]
        return v or list(default)
    except ValueError:
        return list(default)


def _fmt_list(v):
    return ", ".join("%g" % x for x in v)


class SearchWindow(QtWidgets.QDialog):
    def __init__(self, main):
        super().__init__(main)
        self.main = main
        self.setWindowTitle("LiveRF - stimulus search")
        self.resize(1250, 780)
        self.setModal(False)
        self.snap = None
        self.version = -1
        cfg = dict(DEFAULT_CFG)
        saved = dict(main.s.get("search_cfg") or {})
        if "dims" in saved:                     # steps added since the settings were saved start ticked
            seen = saved.get("dims_seen") or [d for d in DIMS if d != "spatial"]
            saved["dims"] = list(saved["dims"]) + [d for d in DIMS if d not in seen and d not in saved["dims"]]
        cfg.update(saved)
        h = QtWidgets.QHBoxLayout(self)

        # ---------------- left: targets + settings
        left = QtWidgets.QWidget()
        left.setFixedWidth(360)
        ll = QtWidgets.QVBoxLayout(left)
        ll.setContentsMargins(0, 0, 0, 0)
        g0 = QtWidgets.QGroupBox("Targets")
        l0 = QtWidgets.QVBoxLayout(g0)
        self.c_mode = QtWidgets.QComboBox()
        self.c_mode.addItems(["Tile the RF band (rounds)", "Selected channels", "Manual targets"])
        self.c_mode.setToolTip("Tile: targets cover every RF channel (or the selected ones), as many as fit without "
                               "overlap; 'Next round' fills the gaps.\nSelected: the best selected channels.\n"
                               "Manual: type azi, ele, diameter - no RF maps needed.")
        self.c_mode.setCurrentIndex(int(main.s.get("search_mode", 0)))
        self.c_mode.currentIndexChanged.connect(self._mode_changed)
        l0.addWidget(self.c_mode)
        hm = QtWidgets.QHBoxLayout()
        self.e_manual = QtWidgets.QLineEdit("")
        self.e_manual.setPlaceholderText("azi, ele, diam; azi, ele, diam …   e.g. 20, -5, 10")
        self.e_manual.editingFinished.connect(self.refresh_targets)
        hm.addWidget(self.e_manual, 1)
        self.b_spot = button("VisRig spot", None, self._add_spot, tip="add VisRig's current RF spot as a target")
        hm.addWidget(self.b_spot)
        self.manual_row = QtWidgets.QWidget()
        self.manual_row.setLayout(hm)
        hm.setContentsMargins(0, 0, 0, 0)
        l0.addWidget(self.manual_row)
        self.cb_only_sel = QtWidgets.QCheckBox("Only the selected channels")
        self.cb_only_sel.setToolTip("tile only the channels selected on the probe (otherwise every RF channel)")
        self.cb_only_sel.toggled.connect(self.refresh_targets)
        l0.addWidget(self.cb_only_sel)
        self.lbl_targets = QtWidgets.QLabel("")
        self.lbl_targets.setWordWrap(True)
        l0.addWidget(self.lbl_targets)
        ll.addWidget(g0)

        g1 = QtWidgets.QGroupBox("Search, one dimension at a time")
        f1 = QtWidgets.QFormLayout(g1)
        self.cb_dims = {}
        dims_box = QtWidgets.QWidget()
        dg = QtWidgets.QGridLayout(dims_box)
        dg.setContentsMargins(0, 0, 0, 0)
        for i, d in enumerate(DIMS):
            cb = QtWidgets.QCheckBox(DIM_LABEL[d])
            cb.setChecked(d in cfg["dims"])
            cb.toggled.connect(self._estimate)
            self.cb_dims[d] = cb
            dg.addWidget(cb, i // 2, i % 2)
        f1.addRow(dims_box)
        self.sp_reps = QtWidgets.QSpinBox()
        self.sp_reps.setRange(2, 20)
        self.sp_reps.setValue(int(cfg["reps"]))
        f1.addRow("Repeats per block", self.sp_reps)
        self.sp_max = QtWidgets.QSpinBox()
        self.sp_max.setRange(2, 40)
        self.sp_max.setValue(int(cfg["max_reps"]))
        self.sp_max.setToolTip("a dimension is repeated while a target has no clear response, up to this many repeats")
        f1.addRow("Max repeats", self.sp_max)
        self.e_con = QtWidgets.QLineEdit(_fmt_list(cfg["contrasts"]))
        self.e_con.setToolTip("steady-spot contrasts; each is shown brighter and darker than the grey")
        f1.addRow("Contrasts", self.e_con)
        self.e_tf = QtWidgets.QLineEdit(_fmt_list(cfg["tfs"]))
        f1.addRow("Temporal freq. (Hz)", self.e_tf)
        self.sp_dirs = QtWidgets.QSpinBox()
        self.sp_dirs.setRange(4, 24)
        self.sp_dirs.setValue(int(cfg["n_dirs"]))
        f1.addRow("Directions", self.sp_dirs)
        self.sp_v0 = QtWidgets.QDoubleSpinBox()
        self.sp_v0.setRange(1, 500)
        self.sp_v0.setSuffix(" °/s")
        self.sp_v0.setValue(float(cfg["speed0"]))
        f1.addRow("Speed for directions", self.sp_v0)
        self.e_sp = QtWidgets.QLineEdit(_fmt_list(cfg["speeds"]))
        f1.addRow("Speeds (°/s)", self.e_sp)
        self.sp_step = QtWidgets.QDoubleSpinBox()
        self.sp_step.setRange(0.2, 5)
        self.sp_step.setSingleStep(0.1)
        self.sp_step.setSuffix(" s")
        self.sp_step.setValue(float(cfg["step_s"]))
        f1.addRow("Step duration", self.sp_step)
        self.sp_fl = QtWidgets.QDoubleSpinBox()
        self.sp_fl.setRange(0.5, 10)
        self.sp_fl.setSuffix(" s")
        self.sp_fl.setValue(float(cfg["flicker_s"]))
        f1.addRow("Flicker duration", self.sp_fl)
        self.e_blob = QtWidgets.QLineEdit(_fmt_list(cfg["blob_sigmas"]))
        self.e_blob.setToolTip("Gaussian blur (sigma, degrees) of the black / white blob noise; one condition per "
                               "value - bigger sigma = bigger blobs")
        f1.addRow("Blob sizes σ (°)", self.e_blob)
        self.sp_noise = QtWidgets.QDoubleSpinBox()
        self.sp_noise.setRange(0.5, 10)
        self.sp_noise.setSingleStep(0.5)
        self.sp_noise.setSuffix(" s")
        self.sp_noise.setValue(float(cfg["blob_s"]))
        f1.addRow("Blob trial duration", self.sp_noise)
        self.sp_iti = QtWidgets.QDoubleSpinBox()
        self.sp_iti.setRange(0.3, 5)
        self.sp_iti.setSingleStep(0.1)
        self.sp_iti.setSuffix(" s")
        self.sp_iti.setValue(float(cfg["iti_s"]))
        self.sp_iti.setToolTip("grey between trials; its last 0.5 s is the baseline")
        f1.addRow("Grey between trials", self.sp_iti)
        self.sp_spot = QtWidgets.QDoubleSpinBox()
        self.sp_spot.setRange(0.3, 3)
        self.sp_spot.setSingleStep(0.1)
        self.sp_spot.setSuffix(" × RF")
        self.sp_spot.setValue(float(cfg["spot_scale"]))
        f1.addRow("Steady spot", self.sp_spot)
        self.sp_minch = QtWidgets.QSpinBox()
        self.sp_minch.setRange(1, 20)
        self.sp_minch.setValue(int(cfg.get("min_channels", 2)))
        self.sp_minch.setToolTip("tiling: a target needs at least this many RF channels; single isolated RF "
                                 "channels are often noise")
        self.sp_minch.valueChanged.connect(self.refresh_targets)
        f1.addRow("Min channels per target", self.sp_minch)
        self.sp_tmax = QtWidgets.QSpinBox()
        self.sp_tmax.setRange(1, 12)
        self.sp_tmax.setValue(max(int(cfg["max_targets"]), 12))
        f1.addRow("Max targets", self.sp_tmax)
        for w in (self.sp_reps, self.sp_dirs, self.sp_v0, self.sp_step, self.sp_fl, self.sp_noise, self.sp_iti):
            w.valueChanged.connect(self._estimate)
        for w in (self.e_con, self.e_tf, self.e_sp, self.e_blob):
            w.editingFinished.connect(self._estimate)
        self.sp_tmax.valueChanged.connect(self.refresh_targets)
        sc = QtWidgets.QScrollArea()
        sc.setWidgetResizable(True)
        sc.setFrameShape(QtWidgets.QFrame.NoFrame)
        sc.setWidget(g1)
        ll.addWidget(sc, 1)
        self.lbl_est = QtWidgets.QLabel("")
        self.lbl_est.setProperty("muted", True)
        ll.addWidget(self.lbl_est)
        hb = QtWidgets.QHBoxLayout()
        self.b_start = button("Start search", "primary", self._start)
        self.b_start.setMinimumHeight(36)
        self.b_next = button("Next round", None, lambda: self._start(next_round=True),
                             tip="tile the RF channels not covered by the earlier rounds")
        self.b_next.setMinimumHeight(36)
        self.b_next.setEnabled(False)
        self.b_stop = button("Stop", None, self._stop)
        self.b_stop.setMinimumHeight(36)
        hb.addWidget(self.b_start, 2)
        hb.addWidget(self.b_next, 1)
        hb.addWidget(self.b_stop, 1)
        ll.addLayout(hb)
        gb = QtWidgets.QGroupBox("Recorded battery (for sorting / offline analysis)")
        fb = QtWidgets.QFormLayout(gb)
        self.sp_brep = QtWidgets.QSpinBox()
        self.sp_brep.setRange(3, 50)
        self.sp_brep.setValue(int(cfg.get("battery_reps", 10)))
        fb.addRow("Repeats", self.sp_brep)
        self.cb_opp = QtWidgets.QCheckBox("add the opposite of each preferred stimulus")
        self.cb_opp.setChecked(bool(cfg.get("battery_opposite", True)))
        self.cb_opp.setToolTip("opposite polarity, null direction, the other colour(s), the most different blob size")
        fb.addRow(self.cb_opp)
        self.b_bat = button("Play recorded battery", "primary", self._battery,
                            tip="the preferred stimuli of every target found by the search, randomised; VisRig "
                                "records it as a normal run and LiveRF saves the trial list")
        self.b_bat.setEnabled(False)
        fb.addRow(self.b_bat)
        self.lbl_bat = QtWidgets.QLabel("")
        self.lbl_bat.setProperty("muted", True)
        self.lbl_bat.setWordWrap(True)
        fb.addRow(self.lbl_bat)
        ll.addWidget(gb)
        h.addWidget(left)

        # ---------------- right: progress, plots, summary
        right = QtWidgets.QWidget()
        rl = QtWidgets.QVBoxLayout(right)
        rl.setContentsMargins(0, 0, 0, 0)
        top = QtWidgets.QHBoxLayout()
        self.lbl_state = QtWidgets.QLabel("Not running")
        self.lbl_state.setProperty("h2", True)
        top.addWidget(self.lbl_state, 1)
        top.addWidget(QtWidgets.QLabel("Target"))
        self.c_target = QtWidgets.QComboBox()
        self.c_target.setMinimumWidth(200)
        self.c_target.currentIndexChanged.connect(self._target_changed)
        top.addWidget(self.c_target)
        top.addWidget(QtWidgets.QLabel("Show"))
        self.c_unit = QtWidgets.QComboBox()
        self.c_unit.setMinimumWidth(150)
        self.c_unit.setToolTip("the target's pooled response (drives the search) or one channel")
        self.c_unit.currentIndexChanged.connect(self._draw)
        top.addWidget(self.c_unit)
        rl.addLayout(top)
        self.lbl_msg = QtWidgets.QLabel("")
        self.lbl_msg.setProperty("muted", True)
        self.lbl_msg.setWordWrap(True)
        rl.addWidget(self.lbl_msg)
        self.steps = QtWidgets.QLabel("")
        self.steps.setTextFormat(QtCore.Qt.RichText)
        rl.addWidget(self.steps)
        self.prog = QtWidgets.QProgressBar()
        self.prog.setMaximumHeight(14)
        self.prog.setTextVisible(False)
        rl.addWidget(self.prog)
        self.glw = pg.GraphicsLayoutWidget()
        self.glw.setBackground("w")
        self.plots = {}
        self.noise_map = None
        for i, d in enumerate(DIMS):
            if d == "noise":                    # kernel + spatial map side by side
                sub = self.glw.addLayout(row=i // 3, col=i % 3)
                p = sub.addPlot(row=0, col=0, title=DIM_LABEL[d])
                self.noise_map = sub.addPlot(row=0, col=1, title="RF map (z)")
                self.noise_map.setAspectLocked(True)
                self.noise_map.setLabel("bottom", "azimuth (°)")
            else:
                p = self.glw.addPlot(row=i // 3, col=i % 3, title=DIM_LABEL[d])
            p.showGrid(x=True, y=True, alpha=0.15)
            self.plots[d] = p
        self.plots["contrast"].setLabel("bottom", "contrast (− darker, + brighter)")
        self.plots["tf"].setLabel("bottom", "temporal frequency (Hz, log)")
        self.plots["color"].setLabel("bottom", "")
        self.plots["direction"].setAspectLocked(True)
        self.plots["speed"].setLabel("bottom", "speed (°/s, log)")
        self.plots["spatial"].setLabel("bottom", "blob size σ (°, log)")
        for d in ("contrast", "tf", "color", "speed", "spatial"):
            self.plots[d].setLabel("left", "Δ rate (Hz)")
        self.tabs = QtWidgets.QTabWidget()
        self.tabs.addTab(self.glw, "Tuning")
        self.table = QtWidgets.QTableWidget(0, 0)
        self.table.setSortingEnabled(True)
        self.table.setEditTriggers(QtWidgets.QAbstractItemView.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.tabs.addTab(self.table, "All units")
        rl.addWidget(self.tabs, 1)
        self.txt = QtWidgets.QPlainTextEdit()
        self.txt.setReadOnly(True)
        self.txt.setMaximumHeight(120)
        rl.addWidget(self.txt)
        hb2 = QtWidgets.QHBoxLayout()
        hb2.addStretch(1)
        hb2.addWidget(button("Copy summary", None, lambda: QtWidgets.QApplication.clipboard().setText(
            self.txt.toPlainText())))
        hb2.addWidget(button("Export unit table (CSV)…", None, self._export_csv))
        hb2.addWidget(button("Save results…", None, self._save))
        rl.addLayout(hb2)
        h.addWidget(right, 1)
        self.refresh_targets()
        self._estimate()

    # ------------------------------------------------------------------ settings
    def cfg(self):
        c = {"dims": [d for d in DIMS if self.cb_dims[d].isChecked()], "reps": self.sp_reps.value(),
             "max_reps": max(self.sp_max.value(), self.sp_reps.value()),
             "contrasts": [abs(x) for x in _floats(self.e_con.text(), DEFAULT_CFG["contrasts"]) if 0 < abs(x) <= 1],
             "tfs": [x for x in _floats(self.e_tf.text(), DEFAULT_CFG["tfs"]) if x > 0],
             "n_dirs": self.sp_dirs.value(), "speed0": self.sp_v0.value(),
             "speeds": [x for x in _floats(self.e_sp.text(), DEFAULT_CFG["speeds"]) if x > 0],
             "step_s": self.sp_step.value(), "flicker_s": self.sp_fl.value(), "blob_s": self.sp_noise.value(),
             "blob_sigmas": [x for x in _floats(self.e_blob.text(), DEFAULT_CFG["blob_sigmas"]) if x >= 0],
             "iti_s": self.sp_iti.value(), "spot_scale": self.sp_spot.value(), "max_targets": self.sp_tmax.value(),
             "battery_reps": self.sp_brep.value(), "battery_opposite": self.cb_opp.isChecked(),
             "min_channels": self.sp_minch.value()}
        c["base_s"] = min(0.5, c["iti_s"])
        return c

    def _estimate(self):
        c = self.cfg()
        tg = getattr(self, "_preview", [])
        d = float(np.median([t["diam"] for t in tg])) if tg else 10.0
        s = estimate_seconds(c, d)
        self.lbl_est.setText("Estimated: ~%d min (more if dimensions are repeated)" % max(1, round(s / 60.0)))

    def _manual(self):
        out = []
        for part in self.e_manual.text().split(";"):
            v = _floats(part, [])
            if len(v) >= 2:
                out.append((v[0], v[1], v[2] if len(v) > 2 else 10.0))
        return out

    def _tile_sel(self):
        return list(self.main.sel) if self.cb_only_sel.isChecked() else []

    def mode(self):
        return ["tile", "selected", "manual"][self.c_mode.currentIndex()]

    def _mode_changed(self):
        self.manual_row.setVisible(self.mode() == "manual")
        self.cb_only_sel.setVisible(self.mode() == "tile")
        self.main.s["search_mode"] = self.c_mode.currentIndex()
        self.refresh_targets()

    def _add_spot(self):
        st = self.main.core.snapshot()[2]
        spot = (st.get("visrig") or {}).get("spot")
        if not spot or spot[0] is None:
            QtWidgets.QMessageBox.information(self, "LiveRF", "VisRig has not reported an RF spot yet.")
            return
        d = float(spot[2]) if len(spot) > 2 and spot[2] else 10.0
        txt = self.e_manual.text().strip()
        self.e_manual.setText((txt + "; " if txt else "") + "%.1f, %.1f, %.1f" % (float(spot[0]), float(spot[1]), d))
        self.c_mode.setCurrentIndex(2)
        self.refresh_targets()

    def _target_lines(self, tg):
        return ["<b>%s</b> %s · azi %.1f ele %.1f · %.0f°" % (
            t["id"], ("ch " + ",".join(map(str, t["channels"][:5])) + ("…" if len(t["channels"]) > 5 else ""))
            if t["channels"] and len(t["channels"]) <= 40 else "%d ch" % len(t["channels"]),
            t["azi"], t["ele"], t["diam"]) for t in tg]

    def refresh_targets(self):
        mode = self.mode()
        if hasattr(self, "manual_row"):
            self.manual_row.setVisible(mode == "manual")
            self.cb_only_sel.setVisible(mode == "tile")
        res = self.main.res
        if mode == "manual":
            tg, notes = manual_targets(self._manual(), self.main.sel)
            lines = self._target_lines(tg)
            if tg:
                lines.append("scored on %s" % ("the %d selected channels" % len(self.main.sel) if self.main.sel
                                               else "all channels"))
            lines += ["<span style='color:#b7791f'>%s</span>" % n for n in notes]
            if not tg:
                lines = ["Type at least one target (azi, ele, diameter) or press 'VisRig spot'."]
        elif res is None:
            tg, lines = [], ["No RF maps yet - run sparse noise first (or use manual targets)."]
        elif mode == "tile":
            sel = self._tile_sel()
            pool = sel or [int(g) for g in np.nonzero(res["polarity"] > 0)[0]]
            tg, notes, left = tile_targets(pool, res, self.cfg(), max_targets=self.sp_tmax.value())
            lines = ["Round 1 on %s:" % ("the %d selected channels" % len(sel) if sel
                                         else "all %d RF channels" % len(pool))] + self._target_lines(tg)
            lines += ["<span style='color:#5b6b80'>%s</span>" % n for n in notes]
        else:
            if not self.main.sel:
                tg, lines = [], ["Select channels with receptive fields in the main window first."]
            else:
                tg, notes = make_targets(self.main.sel, res, max_targets=self.sp_tmax.value(), cfg=self.cfg())
                lines = self._target_lines(tg) + ["<span style='color:#b7791f'>%s</span>" % n for n in notes
                                                  if "left out" in n][:1]
                if not tg:
                    lines = ["None of the selected channels has a fitted RF."]
        self._preview = tg
        self.lbl_targets.setText("<br>".join(lines))
        running = bool(self.snap and self.snap.get("state") in ("ready", "sent", "playing", "waiting_data"))
        self.b_start.setEnabled(bool(tg) and not running)
        self.b_start.setText("Start round 1" if mode == "tile" else "Start search")
        self._estimate()

    def _start(self, next_round=False):
        c = self.cfg()
        if not c["dims"]:
            return
        self.main.s["search_cfg"] = {k: v for k, v in c.items() if k != "base_s"}
        self.main.s["search_cfg"]["dims_seen"] = list(DIMS)
        self.main.save_settings()
        mode = self.mode()
        if mode == "manual":
            self.main.core.send("search_start", list(self.main.sel), c, self._manual(), "manual")
        elif mode == "tile":
            self.main.core.send("search_start", self._tile_sel(), c, None, "tile_next" if next_round else "tile")
        else:
            self.main.core.send("search_start", list(self.main.sel), c, None, "selected")

    def _battery(self):
        c = self.cfg()
        self.main.core.send("search_battery", {"battery_reps": c["battery_reps"],
                                               "battery_opposite": c["battery_opposite"]})

    def _stop(self):
        self.main.core.send("search_stop")

    # ------------------------------------------------------------------ updates
    def update_from(self, snap):
        if not snap or snap.get("version") == self.version:
            return
        self.version = snap.get("version")
        self.snap = snap
        st = snap.get("state")
        self.lbl_state.setText({"idle": "Not running", "ready": "Running", "sent": "Running",
                                "playing": "Running", "waiting_data": "Running", "done": "Done",
                                "stopped": "Stopped"}.get(st, st))
        self.lbl_msg.setText(snap.get("message", ""))
        dims = snap.get("dims") or []
        di = int(snap.get("dim_i", 0))
        parts = []
        for i, d in enumerate(dims):
            col = OK if i < di else (ACCENT if i == di and st not in ("done", "stopped", "idle") else MUTED)
            parts.append("<span style='color:%s'>%s%s</span>" % (col, "✓ " if i < di else "", DIM_LABEL[d]))
        self.steps.setText("  →  ".join(parts))
        pr = snap.get("progress")
        if pr and pr["trials"]:
            self.prog.setMaximum(pr["trials"])
            self.prog.setValue(pr["done"])
        else:
            self.prog.setMaximum(1)
            self.prog.setValue(1 if st == "done" else 0)
        running = st in ("ready", "sent", "playing", "waiting_data")
        self.b_stop.setEnabled(running)
        self.b_start.setEnabled(not running and bool(getattr(self, "_preview", [])))
        self.b_next.setEnabled(not running and self.mode() == "tile" and int(snap.get("round") or 0) >= 1)
        has_res = any(t.get("results") for t in snap.get("targets", []))
        self.b_bat.setEnabled(not running and has_res)
        if snap.get("round"):
            self.lbl_state.setText(self.lbl_state.text() + " · round %d" % snap["round"])
        if snap.get("battery"):
            self.lbl_state.setText(self.lbl_state.text() + " · recorded battery")
        if has_res and not running:
            o = self.cb_opp.isChecked()
            self.lbl_bat.setText("%d target(s); conditions per target from the search: preferred step%s, flicker, "
                                 "moving spot%s, blobs at the preferred size%s." % (
                                     len(snap["targets"]), " + opposite" if o else "", " + null direction" if o else "",
                                     " + the most different size" if o else ""))
        ids = [t["id"] for t in snap.get("targets", [])]
        cur = self.c_target.currentText().split(" ")[0] if self.c_target.count() else ""
        self.c_target.blockSignals(True)
        self.c_target.clear()
        for t in snap.get("targets", []):
            self.c_target.addItem("%s  (%s, %s)" % (t["id"], ("ch " + ",".join(map(str, t["channels"][:4])) +
                                                       ("…" if len(t["channels"]) > 4 else "")) if len(t["channels"]) <= 8
                                                      else "%d ch" % len(t["channels"]), t["rf_pol"]))
        if cur in ids:
            self.c_target.setCurrentIndex(ids.index(cur))
        self.c_target.blockSignals(False)
        lines = []
        for t in snap.get("targets", []):
            parts = ["%s: %s" % (DIM_LABEL[d].lower(), t["results"][d].get("text", ""))
                     for d in dims if d in t["results"]]
            ch = ",".join(map(str, t["channels"])) if len(t["channels"]) <= 8 else "%d channels" % len(t["channels"])
            lines.append("%s (%s): %s" % (t["id"], ch, "; ".join(parts) or "…"))
        self.txt.setPlainText("\n".join(lines))
        self._fill_units()
        self._fill_table()
        self._draw()

    def _target_changed(self):
        self._fill_units()
        self._draw()

    def _fill_units(self):
        t = self._target()
        cur = self.c_unit.currentData()
        self.c_unit.blockSignals(True)
        self.c_unit.clear()
        self.c_unit.addItem("pooled (target)", None)
        if t:
            for ch in t["channels"] if len(t["channels"]) <= 60 else []:
                self.c_unit.addItem("channel %d" % ch, str(ch))
        i = self.c_unit.findData(cur)
        self.c_unit.setCurrentIndex(i if i >= 0 else 0)
        self.c_unit.blockSignals(False)

    def _results_shown(self, t):
        ch = self.c_unit.currentData()
        if ch is None:
            return t["results"]
        return (t.get("units") or {}).get(ch, {})

    UNIT_COLS = ["channel", "target", "polarity", "best contrast", "TF (Hz)", "green-blue", "best dir (°)", "DSI",
                 "speed (°/s)", "blob σ (°)", "battery"]

    def unit_rows(self):
        rows = []
        for t in (self.snap or {}).get("targets", []):
            for ch in t["channels"]:
                u = (t.get("units") or {}).get(str(ch), {})
                if not u:
                    continue

                def get(dim, key, fmt="%s"):
                    r = u.get(dim) or {}
                    if not r.get("resolved") or r.get(key) is None:
                        return ""
                    v = r[key]
                    return fmt % v if not isinstance(v, str) else v
                bat = u.get("battery") or {}
                rows.append([ch, t["id"], get("contrast", "polarity"), get("contrast", "best", "%+.2f"),
                             get("tf", "best", "%g"), get("color", "index", "%+.2f"), get("direction", "best", "%.0f"),
                             get("direction", "dsi", "%.2f"), get("speed", "best", "%.0f"),
                             get("spatial", "best", "%g"), bat.get("text", "")])
        return rows

    def _fill_table(self):
        rows = self.unit_rows()
        self.table.setSortingEnabled(False)
        self.table.clear()
        self.table.setColumnCount(len(self.UNIT_COLS))
        self.table.setHorizontalHeaderLabels(self.UNIT_COLS)
        self.table.setRowCount(len(rows))
        for i, r in enumerate(rows):
            for j, v in enumerate(r):
                it = QtWidgets.QTableWidgetItem()
                try:
                    it.setData(QtCore.Qt.DisplayRole, float(v) if j not in (1, 2, 10) and v != "" else str(v))
                except ValueError:
                    it.setData(QtCore.Qt.DisplayRole, str(v))
                self.table.setItem(i, j, it)
        self.table.setSortingEnabled(True)
        self.table.resizeColumnsToContents()
        self.tabs.setTabText(1, "All units (%d)" % len(rows))

    def _export_csv(self):
        rows = self.unit_rows()
        if not rows:
            return
        p, _ = QtWidgets.QFileDialog.getSaveFileName(self, "Export unit table", "stimulus_search_units.csv",
                                                     "CSV (*.csv)")
        if not p:
            return
        import csv
        with open(p, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(self.UNIT_COLS)
            w.writerows(rows)

    def _target(self):
        if not self.snap or not self.snap.get("targets"):
            return None
        i = max(self.c_target.currentIndex(), 0)
        tg = self.snap["targets"]
        return tg[i] if i < len(tg) else None

    def _draw(self):
        t = self._target()
        for d, p in self.plots.items():
            p.clear()
            p.setTitle(DIM_LABEL[d])
        if self.noise_map is not None:
            self.noise_map.clear()
        if t is None:
            return
        shown = self._results_shown(t)
        for d, p in self.plots.items():
            r = shown.get(d)
            if not r or "keys" not in r and d != "noise":
                continue
            if d == "noise":
                if "lags" in r:
                    ms = np.asarray(r["lags"]) * 1000
                    p.plot(ms, r["kernel_z"], pen=pg.mkPen(OK if r.get("resolved") else WARN, width=2))
                    for y in (5, -5):
                        p.addLine(y=y, pen=pg.mkPen(MUTED, style=QtCore.Qt.DotLine))
                    p.addLine(y=0, pen=pg.mkPen(MUTED))
                    p.addItem(pg.LinearRegionItem([20, 250], movable=False, brush=pg.mkBrush(0, 0, 0, 12),
                                                  pen=pg.mkPen(None)))
                    p.setLabel("left", "kernel (z)")
                    m = np.asarray(r["map_z"], float)
                    sx = float(r.get("size", m.shape[1]))
                    sy = float(r.get("size_y", sx))
                    cx, cy = (r.get("centre") or [0.0, 0.0])
                    lim = max(5.0, float(np.abs(m).max()))
                    img = pg.ImageItem(m.T[:, ::-1])               # rows top->bottom, x = azimuth
                    img.setLookupTable(pg.colormap.get("CET-D1").getLookupTable(nPts=256))
                    img.setLevels([-lim, lim])
                    img.setRect(QtCore.QRectF(cx - sx / 2, cy - sy / 2, sx, sy))
                    self.noise_map.addItem(img)
                    if r.get("rf_centre"):
                        rx, ry = r["rf_centre"]
                        self.noise_map.addItem(pg.ScatterPlotItem([rx], [ry], symbol="+", size=16,
                                                                  pen=pg.mkPen("k", width=2)))
                    for tt in (self.snap or {}).get("targets", []):          # target circles on the field
                        e = QtWidgets.QGraphicsEllipseItem(tt["azi"] - tt["diam"] / 2, tt["ele"] - tt["diam"] / 2,
                                                           tt["diam"], tt["diam"])
                        e.setPen(pg.mkPen((60, 60, 60, 140), width=1, style=QtCore.Qt.DashLine))
                        self.noise_map.addItem(e)
                    self.noise_map.setTitle("RF map at %.0f ms (z)" % (1000 * r["peak"]["lag"]), size="9pt")
                p.setTitle("%s: %s" % (DIM_LABEL[d], r.get("short", "")), size="9pt")
                continue
            keys = r["keys"]
            m = np.asarray(r["mean"])
            e = np.asarray(r["sem"])
            sig = np.asarray(r["sig"], bool)
            col = OK if r.get("resolved") else WARN
            if d == "color":
                xs = np.arange(len(keys))
                for i, k in enumerate(keys):
                    p.addItem(pg.BarGraphItem(x=[i], height=[m[i]], width=0.6,
                                              brush={"blue": BLUE, "green": GREEN}.get(k, (150, 150, 150))))
                p.addItem(pg.ErrorBarItem(x=xs, y=m, top=e, bottom=e, beam=0.15, pen=pg.mkPen(TEXT)))
                p.getAxis("bottom").setTicks([[(i, k) for i, k in enumerate(keys)]])
            elif d == "direction":
                th = np.radians(np.asarray(keys, float))
                rr = np.maximum(m, 0)
                rmax = max(float(rr.max()), 1e-6)
                circ = np.linspace(0, 2 * np.pi, 100)
                for f in (0.5, 1.0):
                    p.plot(f * rmax * np.cos(circ), f * rmax * np.sin(circ), pen=pg.mkPen("#dde3ea"))
                p.plot(np.append(rr * np.cos(th), rr[0] * np.cos(th[0])), np.append(rr * np.sin(th), rr[0] * np.sin(th[0])),
                       pen=pg.mkPen(col, width=2), symbol="o", symbolSize=6, symbolBrush=col)
                if r.get("dsi") is not None and np.isfinite(r.get("vector_dir", np.nan)):
                    a = math.radians(r["vector_dir"])
                    L = r["dsi"] * rmax
                    p.plot([0, L * math.cos(a)], [0, L * math.sin(a)], pen=pg.mkPen(ACCENT, width=3))
                p.hideAxis("left")
                p.hideAxis("bottom")
            else:
                x = np.asarray(keys, float)
                if d in ("tf", "speed", "spatial"):
                    x = np.log2(np.maximum(x, 0.1))
                    p.getAxis("bottom").setTicks([[(np.log2(max(k, 0.1)), "%g" % k) for k in keys]])
                p.addItem(pg.ErrorBarItem(x=x, y=m, top=e, bottom=e, beam=0.05 * (np.ptp(x) or 1), pen=pg.mkPen(col)))
                p.plot(x, m, pen=pg.mkPen(col, width=2), symbol="o", symbolSize=7,
                       symbolBrush=[pg.mkBrush(col) if s else pg.mkBrush("w") for s in sig], symbolPen=pg.mkPen(col))
                if d == "tf" and r.get("f1"):
                    p.plot(x, r["f1"], pen=pg.mkPen(col, width=1, style=QtCore.Qt.DashLine))
                p.addLine(y=0, pen=pg.mkPen(MUTED))
            p.setTitle("%s: %s" % (DIM_LABEL[d], r.get("short", "")), size="9pt")

    def _save(self):
        if not self.snap:
            return
        p, _ = QtWidgets.QFileDialog.getSaveFileName(self, "Save stimulus search results", "stimulus_search.json",
                                                     "JSON (*.json)")
        if not p:
            return
        with open(p, "w", encoding="utf-8") as f:
            json.dump(self.snap, f, indent=1, default=lambda o: o.tolist() if hasattr(o, "tolist") else str(o))
        with open(p[:-5] + "_summary.txt" if p.endswith(".json") else p + "_summary.txt", "w", encoding="utf-8") as f:
            f.write(self.txt.toPlainText() + "\n")
