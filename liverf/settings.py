"""LiveRF settings (JSON in the user's config folder)."""
from __future__ import annotations

import copy
import json
import os


def config_dir():
    base = os.environ.get("APPDATA") if os.name == "nt" else os.path.expanduser("~/.config")
    d = os.path.join(base or os.path.expanduser("~"), "LiveRF")
    os.makedirs(d, exist_ok=True)
    return d


def settings_path():
    return os.path.join(config_dir(), "settings.json")


DEFAULTS = {
    "oe_host": "127.0.0.1",                 # Open Ephys runs on this PC
    "sources": [                            # one ZMQ Interface per probe stream
        {"name": "ProbeA", "port": 5556, "channels": 384, "fs": 30000.0, "probe": "auto", "settings_xml": ""},
    ],
    "electrode_offset": 1,                  # 'Electrode 1' = channel 0
    "ttl_source": 0,                        # which source's stream carries the stimulus TTL
    "ttl_line": 0,                          # TTL line as Open Ephys numbers it (0-based)
    "ttl_mode": "analog",                   # "analog": threshold an ADC channel; "digital": TTL events of a stream
    "adc": {"port": 5558,                   # data port of the ZMQ Interface that sends the OneBox-ADC stream
                                            # (not 5557: every ZMQ Interface also uses its data port + 1)
            "ttl_channel": 0,               # ADC input the stimulus TTL is wired to
            "thr_v": 2.3, "hyst_v": 0.3,    # edge threshold and its hysteresis (V)
            "pd_channel": 7,                # ADC input of the photodiode; -1 = none
            "offset_ms": 0.0,               # measured constant error of the converted edges (subtracted)
            "spike_post": 32},              # Spike Detector post-peak samples (clock link from spikes)
    "delay_ms": 33.0,                       # TTL -> light delay to add (about two frames at 60 Hz)
    "delay_auto": True,                     # use the delay the photodiode measures, once it has one
    "settings_rev": 2,
    "visrig_host": "192.168.10.2",
    "oe_record": True,                      # VisRig may ask LiveRF to start / stop the Open Ephys recording
    "oe_http_port": 37497,                  # Open Ephys GUI HTTP server
    "rec_pre_s": 10.0,                      # recording starts this long before the stimulus
    "rec_post_s": 10.0,                     # and stops this long after it
    "run_files": {"enabled": True,          # take each recorded run's files from VisRig (eye video, logs) ...
                  "port": 47612,            # ... over TCP on this port ...
                  "folder": "VisRig"},      # ... into this folder inside the run's Open Ephys recording
    "rec_parents": [],                      # Open Ephys recording directories seen (to find a run's folder later)
    "frames_path": "",
    "bin_deg": 2.5,
    "score_thr": 1.5,
    "analysis_s": 2.0,
    "lags_ms": [[0, 50], [50, 100], [100, 150], [150, 250]],
    "to_rows": "",
    "eye": {"enabled": True, "radius_mm": 1.25, "sign_x": 1, "sign_y": -1, "max_deg": 20.0,
            "drop_invalid": True},                  # eye-position correction (pupil from VisRig)                          # '', 'selected' or 'all' when sending a centre to VisRig
    "geometry": {},                         # last geometry VisRig reported
    "window": {},
}


def load():
    s = copy.deepcopy(DEFAULTS)
    try:
        with open(settings_path(), encoding="utf-8") as f:
            saved = json.load(f)
        for k, v in saved.items():
            if isinstance(v, dict) and isinstance(s.get(k), dict):
                s[k].update(v)
            else:
                s[k] = v
        if int(saved.get("settings_rev", 1)) < 2:           # settings from before the analog TTL (1.1)
            if float(s.get("delay_ms") or 0.0) == 0.0:
                s["delay_ms"] = DEFAULTS["delay_ms"]        # the old default 0 was never a measured value
            s["settings_rev"] = 2
    except FileNotFoundError:
        pass
    except Exception:
        pass
    return s


def save(s):
    p = settings_path()
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(s, f, indent=1)
    os.replace(tmp, p)
