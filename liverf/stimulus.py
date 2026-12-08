"""The sparse-noise (RFM) frames as LiveRF uses them.

VisRig's RFM stimulus stretches every frame of a .npy stack (N x H x W, values -1..1, row 0 at the
top) over an image of size_w x size_h pixels (0 = full screen) centred on the screen, holds each frame
for `hold_frames` refreshes and toggles the TTL at the start of every frame. LiveRF loads the same
file, splits it into ON (white, v > 0) and OFF (black, v < 0) parts at full resolution, and averages
both into square bins of about `bin_deg` degrees. The binned stack is cached on disk, because a full
screen-resolution stack can be several GB.

Screen degrees follow VisRig's geometry (geometry.py): in "linear" mode they are PsychoPy deg
(pixels / ppd from the screen centre, x right, y up); in "spherical" mode they are azimuth /
elevation seen from the eye. Either way they are the same numbers VisRig's RF spot finder and the SC
battery's azi / ele use, so a centre found here can be sent straight back.
"""
from __future__ import annotations

import hashlib
import math
import os

import numpy as np

from .link import frame_crc


class ScreenGeometry:
    """The parts of VisRig's Geometry that LiveRF needs (built from the dict VisRig sends)."""

    def __init__(self, d=None):
        d = dict(d or {})
        self.width_px = int(d.get("width_px", 1600))
        self.height_px = int(d.get("height_px", 900))
        self.width_cm = float(d.get("width_cm", 44.5))
        self.distance_cm = float(d.get("distance_cm", 15.0))
        self.eye_x_cm = float(d.get("eye_x_cm", 0.0))
        self.eye_y_cm = float(d.get("eye_y_cm", 0.0))
        self.mode = str(d.get("mode", "linear"))

    def to_dict(self):
        return dict(width_px=self.width_px, height_px=self.height_px, width_cm=self.width_cm,
                    distance_cm=self.distance_cm, eye_x_cm=self.eye_x_cm, eye_y_cm=self.eye_y_cm, mode=self.mode)

    @property
    def px_per_cm(self):
        return self.width_px / max(self.width_cm, 1e-6)

    @property
    def ppd(self):
        return self.distance_cm * math.pi / 180.0 * self.px_per_cm

    def px_to_deg(self, x_px, y_px):
        """Screen pixels from the screen centre (x right, y up) -> stimulus degrees."""
        x_px = np.asarray(x_px, dtype=np.float64)
        y_px = np.asarray(y_px, dtype=np.float64)
        if self.mode != "spherical":
            return x_px / self.ppd, y_px / self.ppd
        k = self.px_per_cm
        vx = x_px - self.eye_x_cm * k
        vy = y_px - self.eye_y_cm * k
        vz = self.distance_cm * k
        az = np.degrees(np.arctan2(vx, vz))
        el = np.degrees(np.arcsin(vy / np.sqrt(vx * vx + vy * vy + vz * vz)))
        return az, el


class RFMStack:
    """Binned ON / OFF frames plus the bin centres in screen degrees.

    on, off : float32 (n_frames, n_bins)  mean ON / OFF contrast in each bin (0..1)
    ny, nx  : bin grid shape (row 0 = top of the screen)
    x_deg, y_deg : (ny, nx) bin centres in stimulus degrees
    """

    def __init__(self, path, n_frames, frame_h, frame_w, on, off, ny, nx, x_deg, y_deg, crc0, info):
        self.path = path
        self.n_frames = n_frames
        self.frame_h = frame_h
        self.frame_w = frame_w
        self.on = on
        self.off = off
        self.ny = ny
        self.nx = nx
        self.x_deg = x_deg
        self.y_deg = y_deg
        self.crc0 = crc0
        self.info = info

    @property
    def n_bins(self):
        return self.ny * self.nx

    def extent(self):
        """(x_min, x_max, y_min, y_max) of the bin centres in degrees."""
        return (float(self.x_deg.min()), float(self.x_deg.max()), float(self.y_deg.min()), float(self.y_deg.max()))

    def matches(self, rfm_info):
        """Does VisRig's announcement describe this same frames file?"""
        if not rfm_info:
            return False, "VisRig sent no frames information"
        if int(rfm_info.get("n_frames", -1)) != self.n_frames:
            return False, "VisRig's file has %s frames, the loaded one %d" % (rfm_info.get("n_frames"), self.n_frames)
        if (int(rfm_info.get("frame_h", -1)), int(rfm_info.get("frame_w", -1))) != (self.frame_h, self.frame_w):
            return False, "frame size differs (VisRig %sx%s, loaded %dx%d)" % (
                rfm_info.get("frame_h"), rfm_info.get("frame_w"), self.frame_h, self.frame_w)
        c = rfm_info.get("crc0")
        if c is not None and int(c) != self.crc0:
            return False, "first frame differs - not the same frames file"
        return True, ""


def cache_dir():
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
    else:
        base = os.path.expanduser("~/.cache")
    d = os.path.join(base or os.path.expanduser("~"), "LiveRF", "cache")
    os.makedirs(d, exist_ok=True)
    return d


def _cache_key(path, image_w, image_h, geom, bin_deg):
    st = os.stat(path)
    key = "%s|%d|%d|%d|%d|%s|%.4f" % (os.path.abspath(path), st.st_size, int(st.st_mtime), image_w, image_h,
                                      sorted(geom.to_dict().items()), bin_deg)
    return hashlib.sha1(key.encode()).hexdigest()[:16]


def load_rfm(path, geom: ScreenGeometry, image_w=0, image_h=0, bin_deg=2.5, progress=None, use_cache=True):
    """Load and bin a VisRig sparse-noise stack.

    image_w, image_h: the RFM 'Image width / height (px)' parameters (0 = full screen).
    progress(fraction) is called while reading (from the calling thread)."""
    image_w = int(image_w or geom.width_px)
    image_h = int(image_h or geom.height_px)
    a = np.load(path, mmap_mode="r")
    if a.ndim != 3:
        raise ValueError("frames file must be N x H x W, this one is %s" % (a.shape,))
    n, fh, fw = (int(v) for v in a.shape)
    crc0 = frame_crc(a[0])
    # bin size in frame pixels (frame pixels are stretched to image pixels)
    sx = image_w / fw                       # screen px per frame px
    sy = image_h / fh
    bx = max(1, int(round(bin_deg * geom.ppd / sx)))
    by = max(1, int(round(bin_deg * geom.ppd / sy)))
    nx = int(math.ceil(fw / bx))
    ny = int(math.ceil(fh / by))
    # bin centres: frame px -> screen px (from the screen centre, y up) -> degrees
    cxf = np.array([(min((j + 1) * bx, fw) + j * bx) / 2.0 for j in range(nx)])
    cyf = np.array([(min((i + 1) * by, fh) + i * by) / 2.0 for i in range(ny)])
    xs = cxf * sx - image_w / 2.0
    ys = image_h / 2.0 - cyf * sy
    X, Y = np.meshgrid(xs, ys)
    x_deg, y_deg = geom.px_to_deg(X, Y)
    info = {"bin_px_frame": (by, bx), "bin_deg_approx": (by * sy / geom.ppd, bx * sx / geom.ppd),
            "image_px": (image_w, image_h), "frame_px": (fh, fw), "n_frames": n}
    cpath = os.path.join(cache_dir(), "rfm_%s.npz" % _cache_key(path, image_w, image_h, geom, bin_deg))
    if use_cache and os.path.exists(cpath):
        try:
            z = np.load(cpath)
            if z["on"].shape == (n, ny * nx):
                if progress:
                    progress(1.0)
                return RFMStack(path, n, fh, fw, z["on"], z["off"], ny, nx, x_deg, y_deg, crc0, info)
        except Exception:
            pass
    on = np.zeros((n, ny * nx), np.float32)
    off = np.zeros((n, ny * nx), np.float32)
    pad_h, pad_w = ny * by - fh, nx * bx - fw
    # count of real pixels per bin (edge bins are smaller)
    ones = np.pad(np.ones((fh, fw), np.float32), ((0, pad_h), (0, pad_w)))
    cnt = ones.reshape(ny, by, nx, bx).sum(axis=(1, 3)).ravel()
    step = max(1, min(64, int(2e8 // max(fh * fw * 4, 1))))
    for k0 in range(0, n, step):
        blk = np.clip(np.asarray(a[k0:k0 + step], dtype=np.float32), -1.0, 1.0)
        if pad_h or pad_w:
            blk = np.pad(blk, ((0, 0), (0, pad_h), (0, pad_w)))
        m = len(blk)
        pos = np.maximum(blk, 0.0).reshape(m, ny, by, nx, bx).sum(axis=(2, 4)).reshape(m, -1)
        neg = np.maximum(-blk, 0.0).reshape(m, ny, by, nx, bx).sum(axis=(2, 4)).reshape(m, -1)
        on[k0:k0 + m] = pos / cnt
        off[k0:k0 + m] = neg / cnt
        if progress:
            progress(min(1.0, (k0 + m) / n))
    if use_cache:
        try:
            np.savez(cpath, on=on, off=off)
        except OSError:
            pass
    return RFMStack(path, n, fh, fw, on, off, ny, nx, x_deg, y_deg, crc0, info)
