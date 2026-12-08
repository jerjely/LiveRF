"""Probe layouts: presets for single- and four-shank probes, and 'auto' from Open Ephys's live config."""
import os
import shutil
import tempfile

import numpy as np

from liverf.probe import PROBE_TYPES, preset_layout, same_layout

HERE = os.path.dirname(os.path.abspath(__file__))
OE_CFG = os.path.join(HERE, "data", "oe_recovery_np1.xml")      # Open Ephys recoveryConfig with a NP1.0 probe


def test_presets_shanks_and_depth():
    np1 = preset_layout("ProbeA", "np1")
    assert np1.n == 384 and set(np1.shank) == {0}
    assert np1.y.max() == 3820.0 and sorted(set(np1.x)) == [0.0, 16.0, 32.0, 48.0]
    n21 = preset_layout("ProbeA", "np2_1")
    assert set(n21.shank) == {0} and n21.y.max() == 191 * 15.0 and sorted(set(n21.x)) == [0.0, 32.0]
    n24 = preset_layout("ProbeA", "np2_4")
    assert set(n24.shank) == {0, 1, 2, 3}
    assert {k for k, _ in PROBE_TYPES} == {"auto", "np1", "np2_1", "np2_4"}


def _core(sources, localappdata):
    from liverf.core import Core
    from liverf import settings as st
    s = st.load()
    s["sources"] = sources
    s["oe_host"] = "127.0.0.1"
    os.environ["LOCALAPPDATA"] = localappdata
    c = Core(s)
    c.log = lambda *a: None
    return c


def _fake_localappdata(cfg):
    d = tempfile.mkdtemp()
    os.makedirs(os.path.join(d, "Open Ephys", "configs-api10"))
    shutil.copy(cfg, os.path.join(d, "Open Ephys", "configs-api10", "recoveryConfig.xml"))
    return d


def test_auto_reads_open_ephys_config():
    d = _fake_localappdata(OE_CFG)
    c = _core([{"name": "ProbeA", "port": 5556, "channels": 384, "probe": "auto", "settings_xml": ""}], d)
    lay = c._layout_for(c.s["sources"][0])
    assert set(lay.shank) == {0}, "NP1.0 in the Open Ephys config must give a single shank"
    assert lay.source.startswith("Open Ephys config")
    assert same_layout(lay, preset_layout("ProbeA", "np1")) or lay.y.max() == 3820.0


def test_auto_without_config_falls_back_to_4_shank():
    d = tempfile.mkdtemp()
    c = _core([{"name": "ProbeA", "port": 5556, "channels": 384, "probe": "auto", "settings_xml": ""}], d)
    lay = c._layout_for(c.s["sources"][0])
    assert len(set(lay.shank)) == 4 and lay.source.startswith("stand-in")


def test_explicit_type_wins_over_auto():
    d = _fake_localappdata(OE_CFG)
    c = _core([{"name": "ProbeA", "port": 5556, "channels": 384, "probe": "np2_4", "settings_xml": ""}], d)
    assert len(set(c._layout_for(c.s["sources"][0]).shank)) == 4


def test_live_refresh_follows_probe_swap():
    """Open Ephys starts with no probe config (4-shank stand-in), then a NP1.0 appears: LiveRF switches to
    1 shank by itself and bumps layout_version so the GUI redraws."""
    d = tempfile.mkdtemp()
    c = _core([{"name": "ProbeA", "port": 5556, "channels": 384, "probe": "auto", "settings_xml": ""}], d)
    c.layouts = c._layouts()
    assert len(set(c.layouts[0].shank)) == 4

    class _Src:
        layout = None

    class _Eng:
        sources = [_Src()]
    c.engine = _Eng()
    v0 = c.layout_version
    os.makedirs(os.path.join(d, "Open Ephys", "configs-api10"))
    shutil.copy(OE_CFG, os.path.join(d, "Open Ephys", "configs-api10", "recoveryConfig.xml"))
    c._refresh_auto_layouts()
    assert set(c.layouts[0].shank) == {0}
    assert c.engine.sources[0].layout is c.layouts[0]
    assert c.layout_version == v0 + 1
    c._refresh_auto_layouts()                      # no change -> no new version
    assert c.layout_version == v0 + 1
