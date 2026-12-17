"""LiveRF main window."""
from __future__ import annotations

import math
import os
import subprocess
import sys
import time

import numpy as np
import pyqtgraph as pg
from PySide6 import QtCore, QtGui, QtWidgets

from .. import __version__
from .. import settings as settings_mod
from ..core import Core
from ..engine import POL_NAMES, POL_OFF, POL_ON, POL_ONOFF
from ..probe import PROBE_TYPES
from .search_window import SearchWindow
from . import theme
from .theme import ACCENT, BAD, LINE, MUTED, NAVY_3, OK, TEXT, WARN, button

pg.setConfigOptions(imageAxisOrder="row-major", antialias=True, background="w", foreground=TEXT)

LONG_NAME = "Live receptive fields from Open Ephys + VisRig"
POL_COL = {POL_ON: (232, 131, 58), POL_OFF: (47, 127, 216), POL_ONOFF: (142, 91, 214)}
GREY = (221, 227, 234)
SHANK_COL = [(31, 159, 214), (232, 131, 58), (46, 158, 106), (142, 91, 214), (200, 70, 63), (90, 90, 90)]


def chip(text, state="off"):
    lab = QtWidgets.QLabel(text)
    set_chip(lab, text, state)
    return lab


def set_chip(lab, text, state):
    col = {"ok": OK, "warn": WARN, "bad": BAD, "off": "#6c7a90", "busy": ACCENT}[state]
    lab.setText(text)
    lab.setStyleSheet("QLabel{background:%s; color:white; border-radius:10px; padding:3px 10px; font-weight:600}" % col)


# ---------------------------------------------------------------------- probe view
def _display_x(lay):
    """x for drawing: within each shank the sites of a row go left / right (two columns, 32 um apart), so a
    Neuropixels 1.0, whose rows are staggered, looks like the two-column shank it is. Shanks keep their
    real spacing. Positions used for analysis are unchanged."""
    xd = np.zeros(lay.n)
    for s in np.unique(lay.shank):
        m = np.nonzero(lay.shank == s)[0]
        x0 = float(lay.x[m].min())
        for y in np.unique(np.round(lay.y[m], 1)):
            r = m[np.round(lay.y[m], 1) == y]
            r = r[np.argsort(lay.x[r])]
            xd[r] = x0 + 32.0 * np.arange(len(r))
    return xd


class ProbeView(QtWidgets.QWidget):
    """All channels at their probe positions, coloured by RF score and polarity. Click = select,
    Shift/Ctrl+click = add, drag = select a box."""
    selection = QtCore.Signal(list)
    hovered = QtCore.Signal(int)

    def __init__(self):
        super().__init__()
        self.setMouseTracking(True)
        self.setMinimumWidth(260)
        self.layouts = []
        self.offsets = []
        self.names = []
        self.res = None
        self.sel = []
        self.rects = []          # (QRectF, global channel)
        self.drag0 = None
        self.drag1 = None
        self.thr = 1.5

    def set_probes(self, layouts, names):
        self.layouts = layouts
        self.names = names
        self.offsets = list(np.cumsum([0] + [l.n for l in layouts])[:-1])
        self.update()

    def set_result(self, res, thr):
        self.res = res
        self.thr = thr
        self.update()

    def set_selection(self, sel, emit=True):
        self.sel = sorted(set(int(c) for c in sel))
        self.update()
        if emit:
            self.selection.emit(self.sel)

    def colour(self, g):
        if self.res is None:
            return QtGui.QColor(*GREY)
        q = float(self.res["q"][g])
        pol = int(self.res["polarity"][g])
        if pol == 0:
            if q >= 1.15:                                  # something, below threshold
                return QtGui.QColor(236, 218, 160)
            return QtGui.QColor(*GREY)
        a = max(0.0, min(1.0, (q - self.thr) / 1.0))
        base = np.array(POL_COL[pol], float)
        pale = np.array([246, 238, 226]) if pol == POL_ON else np.array([228, 238, 250])
        c = pale + (base - pale) * (0.35 + 0.65 * a)
        return QtGui.QColor(*[int(v) for v in c])

    def paintEvent(self, ev):
        p = QtGui.QPainter(self)
        p.setRenderHint(QtGui.QPainter.Antialiasing)
        p.fillRect(self.rect(), QtGui.QColor("white"))
        self.rects = []
        if not self.layouts:
            p.end()
            return
        W, H = self.width(), self.height()
        top, bot = 26, 22
        ymin = min(float(l.y.min()) for l in self.layouts)
        ymax = max(float(l.y.max()) for l in self.layouts)
        yr = max(ymax - ymin, 1.0)
        n_pr = len(self.layouts)
        gap = 18
        pw = (W - 40 - gap * (n_pr - 1)) / n_pr
        x0 = 40
        f = p.font()
        f.setPointSize(8)
        p.setFont(f)
        # depth ruler (um from the lowest site)
        p.setPen(QtGui.QColor(MUTED))
        step = 200 if yr > 1200 else 100
        for d in np.arange(0, yr + 1, step):
            yy = H - bot - (d / yr) * (H - top - bot)
            p.drawText(QtCore.QRectF(0, yy - 7, 34, 14), QtCore.Qt.AlignRight | QtCore.Qt.AlignVCenter, "%d" % d)
            p.setPen(QtGui.QColor("#eef1f5"))
            p.drawLine(QtCore.QPointF(38, yy), QtCore.QPointF(W, yy))
            p.setPen(QtGui.QColor(MUTED))
        p.save()
        p.translate(9, H / 2)
        p.rotate(-90)
        p.drawText(QtCore.QRectF(-80, -10, 160, 14), QtCore.Qt.AlignCenter, "")
        p.restore()
        for i, lay in enumerate(self.layouts):
            px0 = x0 + i * (pw + gap)
            xs, ys = _display_x(lay), lay.y
            n_sh = len(np.unique(lay.shank))
            # horizontal scale in um, at least 160 um wide, so a single shank (NP1.0: 4 staggered columns over
            # 48 um) is drawn as one narrow shank instead of being stretched over the whole panel
            xspan = float(xs.max() - xs.min())
            xr = max(xspan, 110.0)
            xpad = (xr - xspan) / 2.0
            # site size from the pitch
            uy = np.unique(np.round(ys, 1))
            dy = float(np.median(np.diff(uy))) if len(uy) > 1 else 15.0
            sh = max(2.0, min(10.0, dy / yr * (H - top - bot) * 0.95))
            dx = 32.0                                                   # display column pitch (um)
            sw = max(3.0, min(24.0, dx / xr * (pw - 12) * 0.8))
            p.setPen(QtGui.QColor(TEXT))
            f.setBold(True)
            p.setFont(f)
            p.drawText(QtCore.QRectF(px0, 4, pw, 16), QtCore.Qt.AlignCenter, self.names[i] if i < len(self.names) else "")
            f.setBold(False)
            p.setFont(f)
            # shank bodies (with a pointed tip) behind the sites, so 1 vs 4 shanks reads at a glance
            p.setPen(QtCore.Qt.NoPen)
            p.setPen(QtGui.QPen(QtGui.QColor("#d5dce6"), 1))
            p.setBrush(QtGui.QColor("#f6f8fb"))
            for s in np.unique(lay.shank):
                m = lay.shank == s
                xa = px0 + 6 + (float(xs[m].min()) - xs.min() + xpad) / xr * (pw - 12 - sw) - 4
                xb = px0 + 6 + (float(xs[m].max()) - xs.min() + xpad) / xr * (pw - 12 - sw) + sw + 4
                yt = H - bot - (float(ys[m].max()) - ymin) / yr * (H - top - bot) - sh
                yb = H - bot - (float(ys[m].min()) - ymin) / yr * (H - top - bot) + sh / 2 + 2
                poly = QtGui.QPolygonF([QtCore.QPointF(xa, yt), QtCore.QPointF(xb, yt), QtCore.QPointF(xb, yb),
                                        QtCore.QPointF((xa + xb) / 2, min(yb + 10, H - bot + 2)),
                                        QtCore.QPointF(xa, yb)])
                p.drawPolygon(poly)
            p.setPen(QtCore.Qt.NoPen)
            for c in range(lay.n):
                g = self.offsets[i] + c
                cx = px0 + 6 + (xs[c] - xs.min() + xpad) / xr * (pw - 12 - sw)
                cy = H - bot - (ys[c] - ymin) / yr * (H - top - bot)
                r = QtCore.QRectF(cx, cy - sh / 2, sw, sh)
                self.rects.append((r, g))
                p.setPen(QtCore.Qt.NoPen)
                p.setBrush(self.colour(g))
                p.drawRect(r)
            # shank labels
            p.setPen(QtGui.QColor(MUTED))
            for s in np.unique(lay.shank):
                m = lay.shank == s
                cx = px0 + 6 + (float(xs[m].mean()) - xs.min() + xpad) / xr * (pw - 12 - sw)
                p.drawText(QtCore.QRectF(cx - 20, H - bot + 4, 40 + sw, 14), QtCore.Qt.AlignCenter, "S%d" % (s + 1))
        # selection outlines
        sel = set(self.sel)
        p.setBrush(QtCore.Qt.NoBrush)
        p.setPen(QtGui.QPen(QtGui.QColor("#101d3d"), 1.6))
        for r, g in self.rects:
            if g in sel:
                p.drawRect(r.adjusted(-1.5, -1.5, 1.5, 1.5))
        if self.drag0 is not None and self.drag1 is not None:
            p.setPen(QtGui.QPen(QtGui.QColor(ACCENT), 1, QtCore.Qt.DashLine))
            p.setBrush(QtGui.QColor(31, 159, 214, 30))
            p.drawRect(QtCore.QRectF(self.drag0, self.drag1).normalized())
        p.end()

    def _at(self, pos):
        best, bd = None, 1e9
        for r, g in self.rects:
            if r.adjusted(-2, -2, 2, 2).contains(pos):
                d = (r.center() - pos).manhattanLength()
                if d < bd:
                    best, bd = g, d
        return best

    def mousePressEvent(self, e):
        self.drag0 = e.position()
        self.drag1 = None

    def mouseMoveEvent(self, e):
        if self.drag0 is not None and (e.buttons() & QtCore.Qt.LeftButton):
            self.drag1 = e.position()
            self.update()
        g = self._at(e.position())
        if g is not None:
            self.hovered.emit(g)

    def mouseReleaseEvent(self, e):
        add = bool(e.modifiers() & (QtCore.Qt.ShiftModifier | QtCore.Qt.ControlModifier))
        if self.drag1 is not None and (self.drag1 - self.drag0).manhattanLength() > 6:
            box = QtCore.QRectF(self.drag0, self.drag1).normalized()
            hit = [g for r, g in self.rects if box.intersects(r)]
            self.set_selection((self.sel + hit) if add else hit)
        else:
            g = self._at(e.position())
            if g is not None:
                if add:
                    s = set(self.sel)
                    s.symmetric_difference_update({g})
                    self.set_selection(list(s))
                else:
                    self.set_selection([g])
        self.drag0 = self.drag1 = None
        self.update()


# ---------------------------------------------------------------------- RF map panel
class MapPanel(QtWidgets.QWidget):
    """ON and OFF maps of the selected channel, in units of its null peak."""

    def __init__(self):
        super().__init__()
        v = QtWidgets.QVBoxLayout(self)
        v.setContentsMargins(0, 0, 0, 0)
        top = QtWidgets.QHBoxLayout()
        self.title = QtWidgets.QLabel("Select a channel")
        self.title.setProperty("h2", True)
        top.addWidget(self.title, 1)
        top.addWidget(QtWidgets.QLabel("Latency"))
        self.c_lag = QtWidgets.QComboBox()
        top.addWidget(self.c_lag)
        v.addLayout(top)
        self.info = QtWidgets.QLabel("")
        self.info.setProperty("muted", True)
        v.addWidget(self.info)
        self.glw = pg.GraphicsLayoutWidget()
        v.addWidget(self.glw, 1)
        self.plots, self.imgs, self.ells, self.spots = [], [], [], []
        cmap = pg.colormap.get("inferno")
        for k, name in enumerate(("ON (white)", "OFF (black)")):
            pl = self.glw.addPlot(row=0, col=k, title=name)
            pl.setAspectLocked(True)
            pl.setLabel("bottom", "azimuth (°)")
            if k == 0:
                pl.setLabel("left", "elevation (°)")
            im = pg.ImageItem()
            im.setColorMap(cmap)
            pl.addItem(im)
            ell = QtWidgets.QGraphicsEllipseItem()
            ell.setPen(pg.mkPen((90, 230, 255), width=2))
            ell.setVisible(False)
            pl.addItem(ell)
            sp = pg.ScatterPlotItem(symbol="+", size=16, pen=pg.mkPen((90, 230, 255), width=2))
            pl.addItem(sp)
            self.plots.append(pl)
            self.imgs.append(im)
            self.ells.append(ell)
            self.spots.append(sp)
        self.plots[1].setXLink(self.plots[0])
        self.plots[1].setYLink(self.plots[0])
        self.bar = pg.ColorBarItem(values=(0, 2), colorMap=cmap, label="× null peak", interactive=False, width=12)
        self.bar.setImageItem(self.imgs)
        self.glw.addItem(self.bar, row=0, col=2)

    def set_lags(self, lags):
        cur = self.c_lag.currentIndex()
        self.c_lag.blockSignals(True)
        self.c_lag.clear()
        self.c_lag.addItem("best")
        for a, b in lags:
            self.c_lag.addItem("%d–%d ms" % (a, b))
        self.c_lag.setCurrentIndex(max(0, cur))
        self.c_lag.blockSignals(False)

    def show_maps(self, maps, stack, res, c, label):
        if maps is None or stack is None or res is None:
            for im in self.imgs:
                im.clear()
            for e in self.ells:
                e.setVisible(False)
            self.title.setText(label or "Select a channel")
            self.info.setText("")
            return
        x0, x1, y0, y1 = stack.extent()
        dx = (x1 - x0) / max(stack.nx - 1, 1)
        dy = (y1 - y0) / max(stack.ny - 1, 1)
        rect = QtCore.QRectF(x0 - dx / 2, y0 - dy / 2, (x1 - x0) + dx, (y1 - y0) + dy)
        li = self.c_lag.currentIndex()
        vmax = 1.0
        for k in range(2):
            lag = int(res["lag_on" if k == 0 else "lag_off"][c]) if li <= 0 else li - 1
            m = maps[k, lag][::-1]                         # row 0 = top of the screen -> top of the plot
            vmax = max(vmax, float(np.nanmax(m)))
            self.imgs[k].setImage(m, autoLevels=False)
            self.imgs[k].setRect(rect)
            fit = (res["fit_on"] if k == 0 else res["fit_off"]).get(c)
            if fit:
                w, h = 2.355 * fit["sx"], 2.355 * fit["sy"]
                e = self.ells[k]
                e.setRect(-w / 2, -h / 2, w, h)
                e.setTransformOriginPoint(0, 0)
                e.setRotation(fit["ang"])
                e.setPos(fit["x"], fit["y"])
                e.setVisible(True)
                self.spots[k].setData([fit["x"]], [fit["y"]])
            else:
                self.ells[k].setVisible(False)
                self.spots[k].setData([], [])
        self.bar.setLevels((0, max(1.6, vmax)))
        if getattr(self, "_rect", None) != (rect.x(), rect.y(), rect.width(), rect.height()):
            self._rect = (rect.x(), rect.y(), rect.width(), rect.height())
            self.plots[0].setRange(rect, padding=0.02)
        pol = int(res["polarity"][c])
        self.title.setText(label)
        txt = "score ON %.2f · OFF %.2f · %s" % (res["q_on"][c], res["q_off"][c], POL_NAMES[pol])
        if pol:
            txt += " · centre azi %.1f°, ele %.1f° · diameter %.0f°" % (res["centre"][c, 0], res["centre"][c, 1],
                                                                       res["diam"][c])
        txt += " · %d spikes" % res["n_spikes"][c]
        self.info.setText(txt)


# ---------------------------------------------------------------------- settings dialog
DEFAULT_ADC = dict(settings_mod.DEFAULTS["adc"])


class SettingsDialog(QtWidgets.QDialog):
    def __init__(self, s, parent=None):
        super().__init__(parent)
        self.setWindowTitle("LiveRF - connections")
        self.s = s
        v = QtWidgets.QVBoxLayout(self)
        g1 = QtWidgets.QGroupBox("Open Ephys (ZMQ Interface plugin, one per probe stream)")
        f1 = QtWidgets.QFormLayout(g1)
        self.e_host = QtWidgets.QLineEdit(s["oe_host"])
        self.e_host.setToolTip("127.0.0.1 when Open Ephys runs on this PC")
        f1.addRow("Open Ephys PC", self.e_host)
        self.t = QtWidgets.QTableWidget(0, 5)
        self.t.setHorizontalHeaderLabels(["Stream (probe)", "Data port", "Channels", "Probe",
                                          "settings.xml (positions, optional)"])
        self.t.setColumnWidth(3, 190)
        self.t.horizontalHeader().setStretchLastSection(True)
        self.t.setMinimumHeight(110)
        for src in s["sources"]:
            self._add_row(src)
        f1.addRow(self.t)
        hb = QtWidgets.QHBoxLayout()
        hb.addWidget(button("+ Probe", slot=lambda: self._add_row({"name": "ProbeB", "port": 5560, "channels": 384,
                                                                   "probe": "auto"})))
        hb.addWidget(button("− Remove", slot=lambda: self.t.removeRow(self.t.currentRow())))
        hb.addWidget(button("settings.xml…", slot=self._pick_xml,
                            tip="Open Ephys settings.xml (from any recording of this probe configuration) - gives "
                                "the real site positions. Usually not needed: 'Auto' reads the probe Open Ephys is "
                                "using on this PC"))
        hb.addStretch(1)
        f1.addRow(hb)
        self.sp_off = QtWidgets.QSpinBox()
        self.sp_off.setRange(0, 1)
        self.sp_off.setValue(int(s.get("electrode_offset", 1)))
        self.sp_off.setToolTip("Spike Detector electrode 'Electrode 1' = channel 0 (offset 1)")
        f1.addRow("Electrode name offset", self.sp_off)
        g2 = QtWidgets.QGroupBox("Stimulus TTL")
        f2 = QtWidgets.QFormLayout(g2)
        ad = dict(DEFAULT_ADC, **(s.get("adc") or {}))
        self.c_mode = QtWidgets.QComboBox()
        self.c_mode.addItem("Analog: an ADC channel, thresholded by LiveRF", "analog")
        self.c_mode.addItem("Digital: TTL events of a probe stream", "digital")
        self.c_mode.setCurrentIndex(0 if s.get("ttl_mode", "analog") == "analog" else 1)
        self.c_mode.setToolTip("Analog: the TTL is wired to a OneBox ADC input (IO 0-11). Add a second ZMQ Interface "
                               "in Open Ephys with stream OneBox-ADC.\nDigital: the TTL is on the OneBox SYNC input "
                               "or another digital line and Open Ephys shows it as TTL events.")
        f2.addRow("TTL comes from", self.c_mode)
        self.sp_aport = QtWidgets.QSpinBox()
        self.sp_aport.setRange(1000, 65535)
        self.sp_aport.setValue(int(ad["port"]))
        self.sp_aport.setToolTip("Data port of the ZMQ Interface whose stream is OneBox-ADC. Not the probe's port + 1: every ZMQ "
                                 "Interface also uses its data port + 1 (probe on 5556 -> ADC on 5558)")
        f2.addRow("ADC stream data port", self.sp_aport)
        self.sp_ach = QtWidgets.QSpinBox()
        self.sp_ach.setRange(0, 63)
        self.sp_ach.setValue(int(ad["ttl_channel"]))
        self.sp_ach.setToolTip("ADC input the stimulus TTL is wired to (IO 0 = channel 0). It must be among the "
                               "channels selected in that ZMQ Interface")
        f2.addRow("TTL on ADC channel", self.sp_ach)
        self.sp_athr = QtWidgets.QDoubleSpinBox()
        self.sp_athr.setRange(-10, 10)
        self.sp_athr.setDecimals(2)
        self.sp_athr.setSingleStep(0.1)
        self.sp_athr.setSuffix(" V")
        self.sp_athr.setValue(float(ad["thr_v"]))
        self.sp_athr.setToolTip("Halfway between the low and the high level of the TTL (0.1 V and 4.6 V -> 2.3 V)")
        f2.addRow("Threshold", self.sp_athr)
        self.sp_ahys = QtWidgets.QDoubleSpinBox()
        self.sp_ahys.setRange(0, 5)
        self.sp_ahys.setDecimals(2)
        self.sp_ahys.setSingleStep(0.05)
        self.sp_ahys.setSuffix(" V")
        self.sp_ahys.setValue(float(ad["hyst_v"]))
        self.sp_ahys.setToolTip("An edge counts when the signal passes threshold + half of this going up, or "
                                "threshold - half of this going down, so noise at the threshold cannot make extra edges")
        f2.addRow("Hysteresis", self.sp_ahys)
        self.sp_apd = QtWidgets.QSpinBox()
        self.sp_apd.setRange(-1, 63)
        self.sp_apd.setSpecialValueText("none")
        self.sp_apd.setValue(int(ad["pd_channel"]))
        self.sp_apd.setToolTip("ADC input of the photodiode on the screen's sync patch (IO 7 = channel 7); "
                               "'none' if there is no photodiode. Select this channel in the ZMQ Interface too")
        f2.addRow("Photodiode on ADC channel", self.sp_apd)
        self.sp_aoff = QtWidgets.QDoubleSpinBox()
        self.sp_aoff.setRange(-50, 50)
        self.sp_aoff.setDecimals(2)
        self.sp_aoff.setSuffix(" ms")
        self.sp_aoff.setValue(float(ad.get("offset_ms", 0.0)))
        self.sp_aoff.setToolTip("Leave 0 unless you have measured it: the value LiveRF logs as 'Clock check against "
                                "the digital TTL line' when the TTL is also wired to SYNC. It is subtracted from "
                                "every converted edge time")
        f2.addRow("Clock correction", self.sp_aoff)
        self.cb_dauto = QtWidgets.QCheckBox("Use the delay the photodiode measures (TTL edge to light onset)")
        self.cb_dauto.setChecked(bool(s.get("delay_auto", True)))
        self.cb_dauto.setToolTip("LiveRF takes the median over the last light onsets and uses it between runs. "
                                 "Until it has ten onsets, and without a photodiode, the screen delay below is used")
        f2.addRow(self.cb_dauto)
        self.c_src = QtWidgets.QComboBox()
        self.c_src.addItems([src["name"] for src in s["sources"]])
        self.c_src.setCurrentIndex(min(int(s["ttl_source"]), len(s["sources"]) - 1))
        self.c_src.setToolTip("Digital: the stream whose TTL events are used. Analog: the probe whose clock the "
                              "ADC edge times are converted to")
        f2.addRow("TTL stream / clock", self.c_src)
        self.sp_line = QtWidgets.QSpinBox()
        self.sp_line.setRange(0, 63)
        self.sp_line.setValue(int(s["ttl_line"]))
        self.sp_line.setToolTip("Digital: the TTL line used. Analog: if this line of the stream ever shows the same "
                                "edges (TTL also wired to SYNC), LiveRF reports how well the two agree")
        f2.addRow("TTL line (0-based)", self.sp_line)

        def _mode():
            an = self.c_mode.currentData() == "analog"
            for w in (self.sp_aport, self.sp_ach, self.sp_athr, self.sp_ahys, self.sp_apd, self.sp_aoff, self.cb_dauto):
                w.setEnabled(an)
        self.c_mode.currentIndexChanged.connect(_mode)
        _mode()
        self.sp_delay = QtWidgets.QDoubleSpinBox()
        self.sp_delay.setRange(-200, 500)
        self.sp_delay.setDecimals(1)
        self.sp_delay.setSuffix(" ms")
        self.sp_delay.setValue(float(s["delay_ms"]))
        self.sp_delay.setToolTip("TTL-to-light delay added to every frame onset. About 33 ms on this rig (two frames "
                                 "at 60 Hz); replaced by the photodiode's own measurement when that is switched on")
        f2.addRow("Screen delay", self.sp_delay)
        g3 = QtWidgets.QGroupBox("VisRig")
        f3 = QtWidgets.QFormLayout(g3)
        self.e_vr = QtWidgets.QLineEdit(s["visrig_host"])
        self.e_vr.setToolTip("IP address of the VisRig PC (direct cable: e.g. 192.168.10.2)")
        f3.addRow("VisRig PC", self.e_vr)
        self.cb_rec = QtWidgets.QCheckBox("VisRig may start / stop the Open Ephys recording (runs ticked for recording "
                                          "in VisRig, and the recorded battery)")
        self.cb_rec.setChecked(bool(s.get("oe_record", True)))
        self.cb_rec.setToolTip("LiveRF uses the Open Ephys HTTP server (File → HTTP server in Open Ephys) to start the "
                               "recording, name it after VisRig's run and stop it again")
        f3.addRow(self.cb_rec)
        self.sp_pre = QtWidgets.QDoubleSpinBox()
        self.sp_pre.setRange(0, 120)
        self.sp_pre.setSuffix(" s")
        self.sp_pre.setValue(float(s.get("rec_pre_s", 10)))
        f3.addRow("Recording starts before the stimulus", self.sp_pre)
        self.sp_post = QtWidgets.QDoubleSpinBox()
        self.sp_post.setRange(0, 120)
        self.sp_post.setSuffix(" s")
        self.sp_post.setValue(float(s.get("rec_post_s", 10)))
        f3.addRow("…and stops after it", self.sp_post)
        rf = s.get("run_files") or {}
        self.cb_files = QtWidgets.QCheckBox("Take each recorded run's files from VisRig (eye video, pupil and stimulus "
                                            "logs) into its recording folder")
        self.cb_files.setChecked(bool(rf.get("enabled", True)))
        self.cb_files.setToolTip("After a run recorded through LiveRF, VisRig sends the run's files over TCP port %d and "
                                 "LiveRF puts them in the folder named below, inside that run's Open Ephys recording.\n"
                                 "Files are checked (size and SHA-256) and never replace an existing one. Allow the port "
                                 "in Windows Firewall on this PC." % int(rf.get("port", 47612)))
        f3.addRow(self.cb_files)
        self.e_files = QtWidgets.QLineEdit(str(rf.get("folder", "VisRig")))
        self.e_files.setToolTip("name of the folder made inside each recording, e.g. ...RFM1NONE\\VisRig")
        f3.addRow("Folder for VisRig's files", self.e_files)
        self.sp_http = QtWidgets.QSpinBox()
        self.sp_http.setRange(1, 65535)
        self.sp_http.setValue(int(s.get("oe_http_port", 37497)))
        f3.addRow("Open Ephys HTTP port", self.sp_http)
        g4 = QtWidgets.QGroupBox("Maps")
        f4 = QtWidgets.QFormLayout(g4)
        self.sp_bin = QtWidgets.QDoubleSpinBox()
        self.sp_bin.setRange(0.5, 10)
        self.sp_bin.setSingleStep(0.5)
        self.sp_bin.setSuffix(" °")
        self.sp_bin.setValue(float(s["bin_deg"]))
        f4.addRow("Map pixel size", self.sp_bin)
        self.sp_thr = QtWidgets.QDoubleSpinBox()
        self.sp_thr.setRange(1.05, 5)
        self.sp_thr.setSingleStep(0.05)
        self.sp_thr.setValue(float(s["score_thr"]))
        self.sp_thr.setToolTip("RF score = map peak / null-map peak; noise sits near 1.0")
        f4.addRow("RF score threshold", self.sp_thr)
        self.e_lags = QtWidgets.QLineEdit("; ".join("%g-%g" % tuple(x) for x in s["lags_ms"]))
        self.e_lags.setToolTip("latency windows after each frame onset, ms")
        f4.addRow("Latency windows (ms)", self.e_lags)
        g5 = QtWidgets.QGroupBox("Eye position (pupil tracking from VisRig)")
        f5 = QtWidgets.QFormLayout(g5)
        e = s.get("eye", {})
        self.cb_eye = QtWidgets.QCheckBox("Shift every frame by the eye rotation (maps in eye coordinates)")
        self.cb_eye.setChecked(bool(e.get("enabled", True)))
        f5.addRow(self.cb_eye)
        self.sp_R = QtWidgets.QDoubleSpinBox()
        self.sp_R.setRange(0.5, 3.0)
        self.sp_R.setDecimals(2)
        self.sp_R.setSingleStep(0.05)
        self.sp_R.setSuffix(" mm")
        self.sp_R.setValue(float(e.get("radius_mm", 1.25)))
        self.sp_R.setToolTip("distance from the eye's centre of rotation to the pupil: rotation = asin(pupil shift / "
                             "this). ~1.25 mm is often used for the mouse eye")
        f5.addRow("Pupil rotation radius", self.sp_R)
        self.c_sx = QtWidgets.QComboBox()
        self.c_sx.addItems(["+1 (pupil right in the image = gaze to higher azimuth)", "−1 (opposite)"])
        self.c_sx.setCurrentIndex(0 if float(e.get("sign_x", 1)) > 0 else 1)
        f5.addRow("Horizontal sign", self.c_sx)
        self.c_sy = QtWidgets.QComboBox()
        self.c_sy.addItems(["−1 (pupil up in the image = gaze up)", "+1 (opposite)"])
        self.c_sy.setCurrentIndex(0 if float(e.get("sign_y", -1)) < 0 else 1)
        f5.addRow("Vertical sign", self.c_sy)
        self.sp_maxe = QtWidgets.QDoubleSpinBox()
        self.sp_maxe.setRange(2, 60)
        self.sp_maxe.setSuffix(" °")
        self.sp_maxe.setValue(float(e.get("max_deg", 20.0)))
        self.sp_maxe.setToolTip("frames with the eye further than this from its reference position are left out")
        f5.addRow("Leave out frames beyond", self.sp_maxe)
        self.cb_blink = QtWidgets.QCheckBox("Leave out frames without a pupil (blinks)")
        self.cb_blink.setChecked(bool(e.get("drop_invalid", True)))
        f5.addRow(self.cb_blink)
        t = QtWidgets.QLabel("The signs depend on where the eye camera sits. If unsure, compare: Setup → Rebuild "
                             "maps with the other sign - the right one gives sharper maps and higher scores.")
        t.setWordWrap(True)
        t.setProperty("muted", True)
        f5.addRow(t)
        for g in (g1, g2, g3, g4, g5):
            v.addWidget(g)
        bb = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.Ok | QtWidgets.QDialogButtonBox.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        v.addWidget(bb)
        self.resize(660, 820)

    def _add_row(self, src):
        r = self.t.rowCount()
        self.t.insertRow(r)
        for k, val in enumerate((src.get("name", ""), src.get("port", 5556), src.get("channels", 384))):
            self.t.setItem(r, k, QtWidgets.QTableWidgetItem(str(val)))
        cb = QtWidgets.QComboBox()
        for key, label in PROBE_TYPES:
            cb.addItem(label, key)
        i = cb.findData(src.get("probe", "auto"))
        cb.setCurrentIndex(i if i >= 0 else 0)
        cb.setToolTip("Auto: the layout Open Ephys uses on this PC (follows probe swaps by itself). Pick a type if "
                      "Open Ephys runs on another PC. A settings.xml, if given, overrides both.")
        self.t.setCellWidget(r, 3, cb)
        self.t.setItem(r, 4, QtWidgets.QTableWidgetItem(str(src.get("settings_xml", ""))))

    def _pick_xml(self):
        r = self.t.currentRow()
        if r < 0:
            r = 0
        p, _ = QtWidgets.QFileDialog.getOpenFileName(self, "Open Ephys settings.xml", "", "settings*.xml")
        if p:
            self.t.setItem(r, 4, QtWidgets.QTableWidgetItem(p))

    def values(self):
        s = dict(self.s)
        srcs = []
        for r in range(self.t.rowCount()):
            def cell(k, d=""):
                it = self.t.item(r, k)
                return it.text().strip() if it else d
            try:
                cb = self.t.cellWidget(r, 3)
                srcs.append({"name": cell(0) or "Probe%d" % r, "port": int(cell(1, "5556")),
                             "channels": int(cell(2, "384")), "fs": 30000.0,
                             "probe": cb.currentData() if cb is not None else "auto", "settings_xml": cell(4)})
            except ValueError:
                continue
        if srcs:
            s["sources"] = srcs
        s["oe_host"] = self.e_host.text().strip() or "127.0.0.1"
        s["electrode_offset"] = self.sp_off.value()
        s["ttl_source"] = min(self.c_src.currentIndex(), len(s["sources"]) - 1)
        s["ttl_line"] = self.sp_line.value()
        s["delay_ms"] = self.sp_delay.value()
        s["ttl_mode"] = self.c_mode.currentData()
        s["adc"] = dict(DEFAULT_ADC, **(s.get("adc") or {}))
        s["adc"].update(port=self.sp_aport.value(), ttl_channel=self.sp_ach.value(), thr_v=self.sp_athr.value(),
                        hyst_v=self.sp_ahys.value(), pd_channel=self.sp_apd.value(), offset_ms=self.sp_aoff.value())
        s["delay_auto"] = self.cb_dauto.isChecked()
        s["visrig_host"] = self.e_vr.text().strip()
        s["oe_record"] = self.cb_rec.isChecked()
        s["rec_pre_s"] = self.sp_pre.value()
        s["rec_post_s"] = self.sp_post.value()
        s["run_files"] = dict(s.get("run_files") or {}, enabled=self.cb_files.isChecked(),
                              folder=self.e_files.text().strip() or "VisRig")
        s["run_files"].setdefault("port", 47612)
        s["oe_http_port"] = self.sp_http.value()
        s["bin_deg"] = self.sp_bin.value()
        s["score_thr"] = self.sp_thr.value()
        lags = []
        for part in self.e_lags.text().replace(",", ";").split(";"):
            if "-" in part:
                a, b = part.split("-", 1)
                try:
                    lags.append([float(a), float(b)])
                except ValueError:
                    pass
        if lags:
            s["lags_ms"] = lags
        s["eye"] = {"enabled": self.cb_eye.isChecked(), "radius_mm": self.sp_R.value(),
                    "sign_x": 1 if self.c_sx.currentIndex() == 0 else -1,
                    "sign_y": -1 if self.c_sy.currentIndex() == 0 else 1,
                    "max_deg": self.sp_maxe.value(), "drop_invalid": self.cb_blink.isChecked()}
        return s


# ---------------------------------------------------------------------- main window
class MainWindow(QtWidgets.QMainWindow):
    def __init__(self):
        super().__init__()
        self.s = settings_mod.load()
        if self.s.get("_before_sim"):          # LiveRF ended while the simulator ran: real settings back
            self.s.update(self.s.pop("_before_sim"))
        self.setWindowTitle("LiveRF %s" % __version__)
        self.core = Core(self.s)
        self.sim_proc = None
        self.res = None
        self.res_id = -1
        self.sel = []
        self.n_log = 0
        self._last_log = ""
        self._layout_seen = -1
        self.search_win = None
        self._search_seen = -1
        self._build()
        self._restore()
        self.core.start()
        self.probe.set_probes(self.core.layouts, [x["name"] for x in self.s["sources"]])
        self.maps.set_lags(self.s["lags_ms"])
        if self.s.get("frames_path") and os.path.exists(self.s["frames_path"]):
            self.core.send("load_frames", self.s["frames_path"])
        self.timer = QtCore.QTimer(self)
        self.timer.timeout.connect(self._tick)
        self.timer.start(300)

    # ------------------------------------------------------------------ layout
    def _build(self):
        mb = self.menuBar()
        m = mb.addMenu("&File")
        m.addAction("Load sparse-noise frames (.npy)…", self._load_frames)
        m.addAction("Save maps and RF table…", self._save)
        m.addSeparator()
        m.addAction("Quit", self.close)
        m = mb.addMenu("&Setup")
        m.addAction("Connections and maps…", self._settings)
        m.addAction("Clear maps", lambda: self.core.send("reset"))
        m.addAction("Rebuild maps (apply eye settings to all frames so far)", lambda: self.core.send("rebuild_maps"))
        self.a_eye = m.addAction("Eye-position correction")
        self.a_eye.setCheckable(True)
        self.a_eye.setChecked(bool(self.s.get("eye", {}).get("enabled", True)))
        self.a_eye.toggled.connect(self._eye_toggle)
        m = mb.addMenu("&Tools")
        m.addAction("Stimulus search for the selected cells…", self._open_search)
        m.addSeparator()
        self.a_sim = m.addAction("Start simulator (fake Open Ephys + VisRig)", self._toggle_sim)
        self.a_sim_csv = m.addAction("Start simulator with an RF table (CSV)…", self._start_sim_csv)
        self.a_sim_keep = m.addAction("Stop simulator, keep its maps (test the real VisRig)", self._stop_sim_keep)
        self.a_sim_keep.setEnabled(False)
        m = mb.addMenu("&Help")
        m.addAction("How it works", self._help)
        m.addAction("About LiveRF", lambda: QtWidgets.QMessageBox.about(
            self, "LiveRF", "LiveRF %s\n%s\n\nGergely Szarka, Szentágothai Research Centre, University of Pécs"
            % (__version__, LONG_NAME)))

        central = QtWidgets.QWidget()
        v = QtWidgets.QVBoxLayout(central)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(0)
        hdr, self.subtitle = theme.header("LiveRF", LONG_NAME)
        hl = hdr.layout()
        self.chip_oe = chip("Open Ephys", "off")
        self.chip_ttl = chip("TTL", "off")
        self.chip_vr = chip("VisRig", "off")
        self.chip_fr = chip("Frames", "off")
        self.chip_eye = chip("Eye", "off")
        self.chip_rec = chip("Rec", "off")
        self.chip_rec.setToolTip("Open Ephys recording started by VisRig through LiveRF (Setup → Connections)")
        for c in (self.chip_oe, self.chip_ttl, self.chip_vr, self.chip_rec, self.chip_eye, self.chip_fr):
            hl.addWidget(c)
        v.addWidget(hdr)

        body = QtWidgets.QWidget()
        bl = QtWidgets.QVBoxLayout(body)
        bl.setContentsMargins(10, 8, 10, 8)
        runbar = QtWidgets.QHBoxLayout()
        self.lbl_run = QtWidgets.QLabel("Waiting for an RFM run from VisRig")
        runbar.addWidget(self.lbl_run, 1)
        self.prog = QtWidgets.QProgressBar()
        self.prog.setMaximumWidth(320)
        self.prog.setRange(0, 1000)
        runbar.addWidget(self.prog)
        bl.addLayout(runbar)

        split = QtWidgets.QSplitter(QtCore.Qt.Horizontal)
        # left: probe
        left = QtWidgets.QWidget()
        ll = QtWidgets.QVBoxLayout(left)
        ll.setContentsMargins(0, 0, 0, 0)
        t = QtWidgets.QLabel("<span style='color:#e8833a'>■</span> ON &nbsp; <span style='color:#2f7fd8'>■</span> OFF &nbsp; <span style='color:#8e5bd6'>■</span> ON-OFF &nbsp; <span style='color:#d9c48a'>■</span> below threshold")
        t.setProperty("muted", True)
        t.setWordWrap(True)
        ll.addWidget(t)
        self.probe = ProbeView()
        self.probe.selection.connect(self._selected)
        self.probe.hovered.connect(self._hover)
        ll.addWidget(self.probe, 1)
        hb = QtWidgets.QHBoxLayout()
        hb.addWidget(button("All RFs", slot=self._select_rfs, tip="select every channel with a receptive field"))
        hb.addWidget(button("Best 10", slot=lambda: self._select_rfs(10), tip="the 10 highest RF scores"))
        hb.addWidget(button("None", slot=lambda: self.probe.set_selection([])))
        ll.addLayout(hb)
        self.lbl_hover = QtWidgets.QLabel(" ")
        self.lbl_hover.setProperty("muted", True)
        ll.addWidget(self.lbl_hover)
        split.addWidget(left)

        # middle: maps + screen
        mid = QtWidgets.QWidget()
        ml = QtWidgets.QVBoxLayout(mid)
        ml.setContentsMargins(0, 0, 0, 0)
        self.maps = MapPanel()
        self.maps.c_lag.currentIndexChanged.connect(lambda *_: self._show_selected())
        ml.addWidget(self.maps, 5)
        g = QtWidgets.QGroupBox("Screen - receptive fields of the selected channels and VisRig's RF spot")
        gl = QtWidgets.QVBoxLayout(g)
        self.screen = pg.PlotWidget()
        self.screen.setAspectLocked(True)
        self.screen.setLabel("bottom", "azimuth (°)")
        self.screen.setLabel("left", "elevation (°)")
        self.screen.showGrid(x=True, y=True, alpha=0.15)
        gl.addWidget(self.screen)
        ml.addWidget(g, 4)
        split.addWidget(mid)

        # right: target + depth + log
        right = QtWidgets.QWidget()
        rl = QtWidgets.QVBoxLayout(right)
        rl.setContentsMargins(0, 0, 0, 0)
        gf = QtWidgets.QGroupBox("Receptive fields")
        fl = QtWidgets.QVBoxLayout(gf)
        hb = QtWidgets.QHBoxLayout()
        self.b_rffind = button("Find receptive fields", "primary", lambda: self.core.send("rf_find", True, 4),
                               tip="VisRig plays sparse noise; LiveRF maps the RFs and plays another run only while the "
                                   "number of RF channels still grows clearly (at most 4 runs)")
        self.b_rffind.setMinimumHeight(34)
        self.b_rfmore = button("Map more", None, lambda: self.core.send("rf_find", False, 1),
                               tip="one more sparse-noise run, added to the maps (for weak or missing RFs)")
        self.b_rfstop = button("Stop", None, lambda: self.core.send("rf_find_stop"))
        self.b_rfstop.setEnabled(False)
        hb.addWidget(self.b_rffind, 2)
        hb.addWidget(self.b_rfmore, 1)
        hb.addWidget(self.b_rfstop, 1)
        fl.addLayout(hb)
        self.lbl_rffind = QtWidgets.QLabel("Maps only grow while sparse noise plays - start it here or in VisRig.")
        self.lbl_rffind.setWordWrap(True)
        self.lbl_rffind.setProperty("muted", True)
        fl.addWidget(self.lbl_rffind)
        rl.addWidget(gf)
        gt = QtWidgets.QGroupBox("Stimulus centre")
        tl = QtWidgets.QVBoxLayout(gt)
        self.lbl_target = QtWidgets.QLabel("Select channels with receptive fields")
        self.lbl_target.setWordWrap(True)
        self.lbl_target.setProperty("h2", True)
        tl.addWidget(self.lbl_target)
        self.lbl_target2 = QtWidgets.QLabel("")
        self.lbl_target2.setWordWrap(True)
        self.lbl_target2.setProperty("muted", True)
        tl.addWidget(self.lbl_target2)
        fr = QtWidgets.QFormLayout()
        self.c_rows = QtWidgets.QComboBox()
        self.c_rows.addItems(["RF spot only", "spot + selected location row", "spot + all location rows"])
        self.c_rows.setCurrentIndex({"": 0, "selected": 1, "all": 2}.get(self.s.get("to_rows", ""), 0))
        self.c_rows.setToolTip("also copy azi / ele into VisRig's SC battery location table")
        fr.addRow("In VisRig", self.c_rows)
        self.cb_diam = QtWidgets.QCheckBox("set the spot diameter to the RF diameter")
        fr.addRow("", self.cb_diam)
        tl.addLayout(fr)
        self.b_centre = button("Centre stimuli here", "primary", self._send_centre,
                               tip="moves VisRig's RF spot finder to the median RF centre of the selected channels")
        self.b_centre.setMinimumHeight(38)
        self.b_centre.setEnabled(False)
        tl.addWidget(self.b_centre)
        self.b_search = button("Find the adequate stimulus…", None, self._open_search,
                               tip="adaptive stimulus search (contrast, temporal frequency, colour, direction, speed, "
                                   "noise) in the RFs of the selected cells")
        tl.addWidget(self.b_search)
        rl.addWidget(gt)
        gd = QtWidgets.QGroupBox("RF centre vs depth")
        dl = QtWidgets.QVBoxLayout(gd)
        self.depth = pg.GraphicsLayoutWidget()
        self.p_az = self.depth.addPlot(row=0, col=0)
        self.p_el = self.depth.addPlot(row=0, col=1)
        self.p_az.setLabel("bottom", "azimuth (°)")
        self.p_el.setLabel("bottom", "elevation (°)")
        self.p_az.setLabel("left", "depth from tip (µm)")
        self.p_el.addLegend(offset=(-5, 5))
        self.p_el.setYLink(self.p_az)
        for p in (self.p_az, self.p_el):
            p.showGrid(x=True, y=True, alpha=0.15)
        dl.addWidget(self.depth)
        rl.addWidget(gd, 1)
        gl2 = QtWidgets.QGroupBox("Log")
        l2 = QtWidgets.QVBoxLayout(gl2)
        self.log = QtWidgets.QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(2000)
        l2.addWidget(self.log)
        rl.addWidget(gl2, 1)
        split.addWidget(right)
        split.setSizes([300, 760, 420])
        bl.addWidget(split, 1)
        v.addWidget(body, 1)
        self.setCentralWidget(central)
        self.status = self.statusBar()

    def _restore(self):
        w = self.s.get("window", {})
        if w.get("geometry"):
            self.restoreGeometry(QtCore.QByteArray.fromHex(w["geometry"].encode()))
        else:
            self.resize(1500, 920)

    def closeEvent(self, ev):
        self.s["window"] = {"geometry": bytes(self.saveGeometry().toHex()).decode()}
        self.s["to_rows"] = ["", "selected", "all"][self.c_rows.currentIndex()]
        self._stop_sim(restore=True)
        try:
            settings_mod.save(self.s)
        except Exception as e:
            print("settings not saved:", e)
        self.core.stop()
        ev.accept()

    # ------------------------------------------------------------------ actions
    def _load_frames(self):
        start = os.path.dirname(self.s.get("frames_path") or "") or os.path.expanduser("~")
        p, _ = QtWidgets.QFileDialog.getOpenFileName(self, "Sparse-noise frames (the same file VisRig uses)", start,
                                                     "NumPy stack (*.npy)")
        if p:
            self.core.send("load_frames", p)

    def _save(self):
        run = (self.core.engine.runs_used[-1] if self.core.engine and self.core.engine.runs_used else "LiveRF")
        p, _ = QtWidgets.QFileDialog.getSaveFileName(self, "Save maps", os.path.join(
            os.path.dirname(self.s.get("frames_path") or os.path.expanduser("~")), run + "_LiveRF.npz"), "*.npz")
        if p:
            self.core.send("save", p, {"selection": self.sel})

    def _eye_toggle(self, on):
        e = dict(self.s.get("eye", {}))
        e["enabled"] = bool(on)
        self.s["eye"] = e
        self.core.send("eye_config", e)
        self.core.send("rebuild_maps")

    def _settings(self):
        d = SettingsDialog(self.s, self)
        if d.exec() != QtWidgets.QDialog.Accepted:
            return
        new = d.values()
        eye_changed = new.get("eye") != self.s.get("eye")
        if eye_changed and all(new[k] == self.s.get(k) for k in new if k != "eye"):
            # only the eye settings changed: keep the maps, recompute them from the stored counts
            self.s["eye"] = new["eye"]
            settings_mod.save(self.s)
            self.a_eye.blockSignals(True)
            self.a_eye.setChecked(bool(new["eye"]["enabled"]))
            self.a_eye.blockSignals(False)
            self.core.send("eye_config", new["eye"])
            self.core.send("rebuild_maps")
            return
        self.s.clear()
        self.s.update(new)
        settings_mod.save(self.s)
        self._rebuild()

    def _rebuild(self):
        self.core.send("rebuild")
        QtCore.QTimer.singleShot(400, lambda: (self.probe.set_probes(self.core.layouts,
                                                                      [x["name"] for x in self.s["sources"]]),
                                               self.maps.set_lags(self.s["lags_ms"])))

    def _help(self):
        QtWidgets.QMessageBox.information(self, "LiveRF", HELP)

    # ------------------------------------------------------------------ simulator
    def _start_sim_csv(self):
        if self.sim_proc is not None:
            self._stop_sim(restore=True)
        start = os.path.dirname(self.s.get("sim_rf_csv") or "") or os.path.expanduser("~")
        p, _ = QtWidgets.QFileDialog.getOpenFileName(
            self, "RF table for the simulator (columns azi, ele, diam; optional depth, channel, kind)", start,
            "CSV (*.csv *.txt *.tsv)")
        if not p:
            return
        try:
            from ..sim import load_rf_table
            n = len(load_rf_table(p))
        except Exception as e:
            QtWidgets.QMessageBox.warning(self, "LiveRF", "Could not read the RF table:\n%s" % e)
            return
        self.s["sim_rf_csv"] = p
        self._toggle_sim(rf_csv=p)
        self.core.log("Simulator RF table: %s (%d units)" % (os.path.basename(p), n))

    def _toggle_sim(self, rf_csv=None):
        if self.sim_proc is not None:
            self._stop_sim(restore=True)
            return
        from ..sim import sim_frames_path
        frames = sim_frames_path()
        self.s["_before_sim"] = {k: self.s[k] for k in ("oe_host", "visrig_host", "sources", "ttl_source",
                                                       "ttl_line", "frames_path", "geometry", "oe_http_port",
                                                       "ttl_mode", "delay_ms")}
        self.s["ttl_mode"] = "digital"                            # the simulator sends TTL events, no ADC stream
        self.s["delay_ms"] = 0.0
        self.s["oe_http_port"] = 37498                            # the simulator's fake Open Ephys HTTP server
        self.s["oe_host"] = "127.0.0.1"
        self.s["visrig_host"] = "127.0.0.1"
        self.s["sources"] = [{"name": "ProbeA", "port": 5556, "channels": 384, "fs": 30000.0, "probe": "np1",
                              "settings_xml": ""}]                # the simulator's synthetic probe (one long shank)
        self.s["ttl_source"] = 0
        self.s["ttl_line"] = 0
        self.s["geometry"] = {}
        self.s["frames_path"] = frames
        self.core.geom = type(self.core.geom)({})
        self._rebuild()
        self.core.send("load_frames", frames)
        if getattr(sys, "frozen", False):
            cmd = [sys.executable, "--sim", "--runs", "0"]
        else:
            cmd = [sys.executable, os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
                os.path.abspath(__file__)))), "live_rf.py"), "--sim", "--runs", "0"]
        cmd += ["--probe", "np1"] + (["--rf-csv", rf_csv] if rf_csv else ["--rf-mode", "band"])
        flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        self.sim_proc = subprocess.Popen(cmd, creationflags=flags)
        self.a_sim.setText("Stop simulator")
        self.a_sim_csv.setEnabled(False)
        self.a_sim_keep.setEnabled(True)
        self.core.log("Simulator started: synthetic SC units on one long shank%s. Press 'Find receptive fields' - "
                      "the fake VisRig plays sparse noise (60 s per run) and the maps fill in." %
                      ("" if rf_csv else ", an SC band with azimuth following depth"))

    def _stop_sim_keep(self):
        """Stop the simulator but keep its RF maps, so the stimulus search (tiling, battery) can be run against the
        real VisRig on simulated RFs."""
        if self.sim_proc is None:
            return
        self.core.send("keep_maps")
        self._stop_sim(restore=True)
        self.core.log("Connected to the real VisRig (%s) with the simulator's maps - open 'Find the adequate "
                      "stimulus…' to test the search; the responses come from Open Ephys, not from cells" %
                      self.s.get("visrig_host"))

    def _stop_sim(self, restore=False):
        if self.sim_proc is None:
            return
        self.sim_proc.terminate()
        try:
            self.sim_proc.wait(3)
        except subprocess.TimeoutExpired:
            self.sim_proc.kill()
        self.sim_proc = None
        self.a_sim.setText("Start simulator (fake Open Ephys + VisRig)")
        self.a_sim_csv.setEnabled(True)
        self.a_sim_keep.setEnabled(False)
        b = self.s.pop("_before_sim", None)
        if restore and b:
            self.s.update(b)
            self.core.geom = type(self.core.geom)(self.s.get("geometry") or {})
            if not self.isHidden():
                self._rebuild()
            self.core.log("Simulator stopped - real connection settings restored")
            # put the real sparse-noise stack back (the simulator loaded its own)
            fp = self.s.get("frames_path") or ""
            if fp and os.path.exists(fp):
                self.core.send("load_frames", fp)
            else:
                self.core.log("⚠ load your sparse-noise frames again (File → Load sparse-noise frames) - the "
                              "simulator's stack is still loaded")

    # ------------------------------------------------------------------ selection
    def _selected(self, sel):
        self.sel = sel
        self._show_selected()
        self._update_screen()
        self._update_target()
        if self.search_win is not None and self.search_win.isVisible():
            self.search_win.refresh_targets()

    # ------------------------------------------------------------------ stimulus search
    def _open_search(self):
        if self.search_win is None:
            self.search_win = SearchWindow(self)
        self.search_win.refresh_targets()
        self.search_win.show()
        self.search_win.raise_()
        self.search_win.activateWindow()

    def save_settings(self):
        settings_mod.save(self.s)

    def _hover(self, g):
        src, c = self._local(g)
        txt = "%s ch %d" % (src, c)
        if self.res is not None and g < len(self.res["q"]):
            r = self.res
            txt += " · score %.2f · %s" % (r["q"][g], POL_NAMES[int(r["polarity"][g])])
            if r["polarity"][g]:
                txt += " · azi %.1f ele %.1f" % (r["centre"][g, 0], r["centre"][g, 1])
        lay, cc = self._lay(g)
        if lay is not None:
            txt += " · %.0f µm" % lay.y[cc]
        self.lbl_hover.setText(txt)

    def _local(self, g):
        off = 0
        for src in self.s["sources"]:
            if g < off + int(src["channels"]):
                return src["name"], g - off
            off += int(src["channels"])
        return "?", g

    def _lay(self, g):
        off = 0
        for lay in self.core.layouts:
            if g < off + lay.n:
                return lay, g - off
            off += lay.n
        return None, 0

    def _select_rfs(self, n=None):
        if self.res is None:
            return
        idx = np.nonzero(self.res["polarity"] > 0)[0]
        if n:
            idx = idx[np.argsort(-self.res["q"][idx])][:n]
        self.probe.set_selection(idx.tolist())

    def _show_selected(self):
        stack = self.core.engine.stack if self.core.engine else None
        if not self.sel or self.res is None:
            self.maps.show_maps(None, None, None, 0, "Select a channel" if not self.sel else "Waiting for data")
            return
        # show the best-scoring selected channel
        c = max(self.sel, key=lambda g: self.res["q"][g] if g < len(self.res["q"]) else 0)
        maps = self.core.channel_maps(c)
        name, cc = self._local(c)
        lay, li = self._lay(c)
        lab = "%s ch %d%s%s" % (name, cc, (" · %.0f µm" % lay.y[li]) if lay is not None else "",
                                ("   (best of %d selected)" % len(self.sel)) if len(self.sel) > 1 else "")
        self.maps.show_maps(maps, stack, self.res, c, lab)
        self.maps_ch = c

    def _target(self):
        """Median RF centre (and diameter) of the selected channels that have a receptive field."""
        if self.res is None or not self.sel:
            return None
        r = self.res
        idx = [g for g in self.sel if g < len(r["polarity"]) and r["polarity"][g] > 0]
        if not idx:
            return None
        cen = r["centre"][idx]
        return {"azi": float(np.median(cen[:, 0])), "ele": float(np.median(cen[:, 1])),
                "diam": float(np.median(r["diam"][idx])), "n": len(idx),
                "spread": float(np.median(np.hypot(cen[:, 0] - np.median(cen[:, 0]), cen[:, 1] - np.median(cen[:, 1]))))}

    def _update_target(self):
        t = self._target()
        if t is None:
            self.lbl_target.setText("Select channels with receptive fields")
            self.lbl_target2.setText("Click a channel, drag a box over several, or use 'All RFs'.")
            self.b_centre.setEnabled(False)
            return
        self.lbl_target.setText("azi %.1f°   ele %.1f°" % (t["azi"], t["ele"]))
        self.lbl_target2.setText("median of %d channel%s with an RF · RF diameter ~%.0f° · centres within ±%.1f°" % (
            t["n"], "" if t["n"] == 1 else "s", t["diam"], t["spread"]))
        self.b_centre.setEnabled(True)

    def _send_centre(self):
        t = self._target()
        if t is None:
            return
        rows = ["", "selected", "all"][self.c_rows.currentIndex()]
        self.s["to_rows"] = rows
        names = ", ".join("%s:%d" % self._local(g) for g in self.sel[:6]) + (" …" if len(self.sel) > 6 else "")
        self.core.send("send_spot", t["azi"], t["ele"], t["diam"] if self.cb_diam.isChecked() else None, rows,
                       "LiveRF median of %d RF channels (%s)" % (t["n"], names))
        self.status.showMessage("Sent to VisRig: azi %.1f, ele %.1f" % (t["azi"], t["ele"]), 6000)

    # ------------------------------------------------------------------ periodic update
    def _tick(self):
        rid, res, st, log = self.core.snapshot()
        if len(log) != self.n_log or (log and self.n_log and log[-1] != self._last_log):
            self.log.setPlainText("\n".join(log))
            self.log.verticalScrollBar().setValue(self.log.verticalScrollBar().maximum())
            self.n_log = len(log)
            self._last_log = log[-1] if log else ""
        self._status_chips(st)
        ss = st.get("search") or {}
        if ss.get("version", -1) != self._search_seen:
            self._search_seen = ss.get("version", -1)
            if self.search_win is not None:
                self.search_win.update_from(ss)
            self._update_screen()
        if self.core.layout_version != self._layout_seen:
            self._layout_seen = self.core.layout_version
            self.probe.set_probes(self.core.layouts, [x["name"] for x in self.s["sources"]])
            self._update_depth()
        if rid != self.res_id:
            self.res_id = rid
            self.res = res
            self.probe.set_result(res, float(self.s["score_thr"]))
            self._show_selected()
            self._update_screen()
            self._update_depth()
            self._update_target()

    def _status_chips(self, st):
        now = time.time()
        srcs = st.get("sources") or []
        parts, state = [], "off"
        for s in srcs:
            age = s.get("age")
            if age is not None and age < 3:
                parts.append("%s %s" % (s["name"], fmt_k(s.get("spikes", 0))))
                state = "ok" if state in ("off", "ok") else state
            elif s.get("heartbeat"):
                parts.append("%s idle" % s["name"])
                state = "warn" if state != "ok" else "ok"
            else:
                parts.append("%s –" % s["name"])
        set_chip(self.chip_oe, "Open Ephys: " + (" · ".join(parts) if parts else "–"), state)
        un = [n for s in srcs for n in (s.get("unknown_names") or [])]
        lines = st.get("ttl_lines") or {}
        ttl_line = int(self.s["ttl_line"])
        adc = st.get("adc")
        if self.s.get("ttl_mode", "analog") == "analog":
            tip = "Stimulus TTL from the ADC stream (Connections > Stimulus TTL)"
            if not adc or adc.get("age") is None or adc["age"] > 3:
                set_chip(self.chip_ttl, "TTL: no ADC data (port %s)" % (self.s.get("adc") or {}).get("port", 5558),
                         "warn")
            elif adc.get("fs") is None:
                set_chip(self.chip_ttl, "TTL: ADC %s not sent" % adc.get("ttl_channel"), "warn")
            else:
                ck = adc.get("clock") or {}
                dl = adc.get("delay") or {}
                txt = "TTL ADC %s: %s edges" % (adc.get("ttl_channel"), fmt_k(adc.get("edges", 0)))
                txt += " · delay %.1f ms%s" % (adc.get("delay_used_ms", 0.0), "" if dl.get("n", 0) >= 10 else " (fixed)")
                state = "ok"
                if adc.get("assumed") or not ck.get("ready"):
                    txt += " · clock not linked"
                    state = "warn"
                elif ck.get("mode") == "spikes":
                    txt += " · clock ~1 ms"
                set_chip(self.chip_ttl, txt, state)
                lo, hi = adc.get("ttl_range") or (0, 0)
                tip = ("ADC %s now %s (%.2f - %.2f V)\nclock link: %s\nphotodiode: %s" % (
                    adc.get("ttl_channel"), "high" if adc.get("level") else "low", lo, hi,
                    ("%s, %+.1f ppm, start offset %+.1f ms, block scatter %.2f ms" % (
                        ck.get("mode"), ck.get("ppm", 0), ck.get("start_offset_ms", 0), ck.get("scatter_ms", 0)))
                    if ck.get("ready") else "waiting",
                    ("median %.1f ms, spread %.1f ms, %d onsets" % (dl["median_ms"], dl["spread_ms"], dl["n"]))
                    if dl.get("n") else "no light onsets yet"))
            self.chip_ttl.setToolTip(tip)
        elif st.get("ttl_seen"):
            set_chip(self.chip_ttl, "TTL line %d: %s edges" % (ttl_line, fmt_k(st["ttl_seen"])), "ok")
        elif lines:
            set_chip(self.chip_ttl, "TTL: edges on line(s) %s, none on %d" % (
                ",".join(str(k) for k in sorted(lines)), ttl_line), "warn")
        else:
            set_chip(self.chip_ttl, "TTL: none yet", "off")
        v = st.get("visrig") or {}
        if v.get("connected"):
            set_chip(self.chip_vr, "VisRig: %s" % ("running" if v.get("running") else "connected"),
                     "busy" if v.get("running") else "ok")
        else:
            set_chip(self.chip_vr, "VisRig: not connected", "off")
        ff = st.get("rf_find") or {}
        busy = ff.get("state") in ("request", "sent", "playing", "evaluating")
        self.b_rffind.setEnabled(not busy)
        self.b_rfmore.setEnabled(not busy)
        self.b_rfstop.setEnabled(busy)
        if ff.get("msg"):
            cnt = ff.get("counts") or []
            self.lbl_rffind.setText(ff["msg"] + (("  ·  RF channels per run: " + " → ".join(map(str, cnt))) if
                                                 len(cnt) > 1 else ""))
        rc = st.get("oe_record") or {}
        if not rc.get("enabled"):
            set_chip(self.chip_rec, "Rec control: off", "off")
        elif rc.get("state") == "starting":
            set_chip(self.chip_rec, "Rec: starting…", "warn")
        elif rc.get("state") == "recording":
            set_chip(self.chip_rec, "● REC %s · %.0f s" % (rc.get("run") or "", time.time() - (rc.get("since") or time.time())),
                     "bad")
        elif rc.get("state") == "stopping":
            set_chip(self.chip_rec, "● REC %s · stops in %.0f s" % (rc.get("run") or "", max(0.0, (rc.get("stop_at") or 0)
                                                                                         - time.time())), "bad")
        elif rc.get("error"):
            set_chip(self.chip_rec, "Rec: ⚠ see log", "warn")
        else:
            set_chip(self.chip_rec, "Rec: ready", "ok")
        ld = st.get("load")
        fr = st.get("frames")
        if ld:
            set_chip(self.chip_fr, "Frames: loading %d%%" % int(100 * ld.get("fraction", 0)), "busy")
        elif fr:
            set_chip(self.chip_fr, "Frames: %s · %d used" % (os.path.basename(fr["path"]), fr["used"]), "ok")
        else:
            set_chip(self.chip_fr, "Frames: none loaded", "warn")
        e = st.get("eye") or {}
        if not e.get("enabled"):
            set_chip(self.chip_eye, "Eye: correction off", "off")
        elif e.get("frames", 0) == 0:
            set_chip(self.chip_eye, "Eye: no data yet", "off")
        elif e.get("ref") is None or not e.get("px_per_mm"):
            set_chip(self.chip_eye, "Eye: %s" % ("not calibrated (px/mm)" if not e.get("px_per_mm") else
                                                "finding reference"), "warn")
        else:
            nd = e.get("no_data", 0)
            set_chip(self.chip_eye, "Eye: %d%% shifted · %d left out · max %.0f°%s" % (
                100 * e.get("shifted", 0) / max(1, e["frames"]), e.get("dropped", 0), e.get("max_shift_deg", 0),
                (" · %d without data" % nd) if nd else ""), "ok" if nd < 0.1 * e["frames"] else "warn")
        r = st.get("run")
        if r and r.get("stimulus") == "rfm" and r.get("n_total"):
            frac = r.get("frames_done", 0) / max(1, r["n_total"])
            self.prog.setValue(int(1000 * frac))
            self.lbl_run.setText("%s · %s · frames %d / %d mapped%s" % (
                r["name"], "receiving" if r.get("armed") else "finished", r.get("frames_done", 0), r["n_total"],
                (" · %d RFs" % int(np.sum(self.res["polarity"] > 0))) if self.res is not None else ""))
        elif r:
            self.lbl_run.setText("%s (%s) - not sparse noise, maps unchanged" % (r.get("name"), r.get("stimulus")))
        if un:
            self.status.showMessage("Unknown Spike Detector electrode names (no channel number): %s" % ", ".join(un[:5]),
                                    5000)

    def _update_screen(self):
        pl = self.screen
        pl.clear()
        stack = self.core.engine.stack if self.core.engine else None
        if stack is not None:
            x0, x1, y0, y1 = stack.extent()
            pl.addItem(pg.PlotCurveItem([x0, x1, x1, x0, x0], [y0, y0, y1, y1, y0], pen=pg.mkPen(LINE, width=2)))
        r = self.res
        if r is not None:
            sel = set(self.sel)
            idx = np.nonzero(r["polarity"] > 0)[0]
            for g in idx:
                fit = r["fit_on"].get(int(g)) if r["polarity"][g] in (POL_ON, POL_ONOFF) else None
                if fit is None:
                    fit = r["fit_off"].get(int(g)) or r["fit_on"].get(int(g))
                if fit is None:
                    continue
                col = POL_COL[int(r["polarity"][g])]
                on = g in sel
                e = QtWidgets.QGraphicsEllipseItem(-2.355 * fit["sx"] / 2, -2.355 * fit["sy"] / 2,
                                                   2.355 * fit["sx"], 2.355 * fit["sy"])
                e.setPen(pg.mkPen(col + ((255,) if on else (70,)), width=2.2 if on else 1))
                e.setRotation(fit["ang"])
                e.setPos(fit["x"], fit["y"])
                e.setZValue(2 if on else 1)
                pl.addItem(e)
        t = self._target()
        if t is not None:
            pl.addItem(pg.ScatterPlotItem([t["azi"]], [t["ele"]], symbol="+", size=26,
                                          pen=pg.mkPen("#101d3d", width=3)))
        st = self.core.snapshot()[2]
        ss = st.get("search") or {}
        if ss.get("state") not in (None, "idle"):
            for tg in ss.get("targets", []):
                e = QtWidgets.QGraphicsEllipseItem(-tg["diam"] / 2, -tg["diam"] / 2, tg["diam"], tg["diam"])
                e.setPen(pg.mkPen(ACCENT, width=2, style=QtCore.Qt.DashDotLine))
                e.setPos(tg["azi"], tg["ele"])
                e.setZValue(3)
                pl.addItem(e)
                lab = pg.TextItem(tg["id"], color=ACCENT, anchor=(0.5, 1))
                lab.setPos(tg["azi"], tg["ele"] + tg["diam"] / 2)
                pl.addItem(lab)
        spot = (st.get("visrig") or {}).get("spot")
        if spot and len(spot) >= 2 and spot[0] is not None:
            d = float(spot[2]) if len(spot) > 2 and spot[2] else 10.0
            e = QtWidgets.QGraphicsEllipseItem(-d / 2, -d / 2, d, d)
            e.setPen(pg.mkPen(OK, width=2, style=QtCore.Qt.DashLine))
            e.setPos(float(spot[0]), float(spot[1]))
            pl.addItem(e)
            lab = pg.TextItem("VisRig spot", color=OK, anchor=(0, 1))
            lab.setPos(float(spot[0]) + d / 2, float(spot[1]) + d / 2)
            pl.addItem(lab)

    def _update_depth(self):
        for p in (self.p_az, self.p_el):
            p.clear()
        r = self.res
        if r is None:
            return
        off = 0
        for lay in self.core.layouts:
            sl = slice(off, off + lay.n)
            pol = r["polarity"][sl]
            cen = r["centre"][sl]
            for s in np.unique(lay.shank):
                m = (lay.shank == s) & (pol > 0)
                if not np.any(m):
                    continue
                col = SHANK_COL[int(s) % len(SHANK_COL)]
                kw = dict(pen=None, symbol="o", symbolSize=7, symbolPen=None, symbolBrush=pg.mkBrush(*col, 210))
                self.p_az.plot(cen[m, 0], lay.y[m], **kw)
                self.p_el.plot(cen[m, 1], lay.y[m], name="S%d" % (s + 1), **kw)
            off += lay.n


def fmt_k(n):
    n = int(n)
    return "%d" % n if n < 10000 else ("%.0fk" % (n / 1000) if n < 1e6 else "%.1fM" % (n / 1e6))


HELP = """LiveRF builds receptive-field maps while you record.

1. Open Ephys streams spikes (Spike Detector) and the stimulus TTL to LiveRF through the ZMQ Interface plugin.
2. VisRig tells LiveRF when an RFM (sparse noise) run starts; every TTL edge then marks a frame.
3. For every channel LiveRF averages the frames that came before its spikes (ON = white, OFF = black) in a few latency windows.
4. The RF score compares that map with null maps made from the same spikes and shifted frames: noise ~1.0, a receptive field 1.5 and up.

Select channels on the probe (click, Shift+click, drag a box, or 'All RFs'), check the maps, then 'Centre stimuli here' moves VisRig's RF spot finder (and optionally the SC battery locations) to their median RF centre.

Eye position: while the eye camera runs, VisRig sends the pupil position for every frame. LiveRF turns it into eye rotation (pupil rotation radius, ~1.25 mm) and shifts each frame by it, so the maps are in eye coordinates relative to where the eye looked at the start; frames with blinks or very large offsets are left out. Setup → Eye-position correction toggles it and rebuilds the maps from the stored counts, so you can compare.

Load the same sparse-noise .npy that VisRig uses (File menu). Tools → Start simulator plays synthetic SC units so you can try everything without the rig."""


def resource(*parts):
    """A file shipped with LiveRF (works from source and in the built app)."""
    base = getattr(sys, "_MEIPASS", None) or os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    return os.path.join(base, *parts)


def main():
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication(sys.argv)
    theme.apply_theme(app)
    ico = resource("assets", "icon", "liverf_256.png")
    if os.path.exists(ico):
        app.setWindowIcon(QtGui.QIcon(ico))
    w = MainWindow()
    w.show()
    return app.exec()
