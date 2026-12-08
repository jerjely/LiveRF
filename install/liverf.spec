# PyInstaller spec for LiveRF (Windows folder build / macOS .app / Linux test build).
# Build from the repository root:   pyinstaller install/liverf.spec --noconfirm
import os
import re
import sys

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

ROOT = os.path.abspath(os.path.join(SPECPATH, ".."))
sys.path.insert(0, ROOT)
with open(os.path.join(ROOT, "liverf", "version.py")) as f:
    VERSION = re.search(r'__version__\s*=\s*"([^"]+)"', f.read()).group(1)
PLIST_VERSION = ".".join((re.findall(r"\d+", VERSION) + ["0", "0", "0"])[:3])

datas = [
    (os.path.join(ROOT, "assets", "icon", "liverf_256.png"), os.path.join("assets", "icon")),
    (os.path.join(ROOT, "assets", "icon", "liverf_512.png"), os.path.join("assets", "icon")),
    (os.path.join(ROOT, "assets", "icon", "liverf.ico"), os.path.join("assets", "icon")),
    (os.path.join(ROOT, "examples", "rf_table_example.csv"), "examples"),
    (os.path.join(ROOT, "docs", "VISRIG_STIMULUS_SEARCH.md"), "docs"),
    (os.path.join(ROOT, "tests", "test_eye.py"), "tests"),          # used by the self-test
    (os.path.join(ROOT, "README.md"), "."),
    (os.path.join(ROOT, "LICENSE"), "."),
] + collect_data_files("probeinterface")

hidden = collect_submodules("liverf") + collect_submodules("zmq") + [
    "scipy.ndimage", "scipy.stats", "scipy.special", "probeinterface", "orjson",
] + collect_submodules("pyqtgraph", filter=lambda n: "Template" in n or n.endswith("exporters"))

if sys.platform == "win32":
    icon = os.path.join(ROOT, "assets", "icon", "liverf.ico")
elif sys.platform == "darwin":
    icon = os.path.join(ROOT, "assets", "icon", "liverf.icns")
else:
    icon = None

a = Analysis(
    [os.path.join(ROOT, "live_rf.py")],
    pathex=[ROOT],
    binaries=[],
    datas=datas,
    hiddenimports=hidden,
    excludes=["pkg_resources", "setuptools", "tkinter", "PyQt5", "PyQt6", "IPython", "jupyter", "notebook", "matplotlib", "pandas",
              "tensorflow", "torch", "PySide6.QtWebEngineCore", "PySide6.QtWebEngineWidgets",
              "PySide6.Qt3DCore", "PySide6.QtQuick3D", "PySide6.QtMultimedia"],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="LiveRF", console=False, icon=icon, upx=False)
coll = COLLECT(exe, a.binaries, a.datas, name="LiveRF", upx=False)

if sys.platform == "darwin":
    app = BUNDLE(
        coll,
        name="LiveRF.app",
        icon=icon,
        bundle_identifier="io.github.jerjely.liverf",
        info_plist={
            "CFBundleName": "LiveRF",
            "CFBundleDisplayName": "LiveRF",
            "CFBundleShortVersionString": PLIST_VERSION,
            "CFBundleVersion": PLIST_VERSION,
            "NSHighResolutionCapable": True,
            "LSMinimumSystemVersion": "11.0",
            "NSLocalNetworkUsageDescription": "LiveRF talks to Open Ephys and VisRig over the lab network.",
            "NSHumanReadableCopyright": "MIT licence, Gergely Szarka",
        },
    )
