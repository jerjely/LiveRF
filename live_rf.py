"""LiveRF - live receptive fields from Open Ephys + VisRig.

    python live_rf.py              the app
    python live_rf.py --sim        simulator (fake Open Ephys + fake VisRig) in this window
    python live_rf.py --selftest   offline checks (no rig, no network needed)
"""
import multiprocessing as mp
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def run():
    if "--version" in sys.argv:
        from liverf import __version__
        print(__version__)
        return 0
    if "--sim" in sys.argv:
        from liverf.sim import main as sim_main
        args = [a for a in sys.argv[1:] if a != "--sim"]
        return sim_main(args)
    if "--selftest" in sys.argv:
        from liverf.selftest import main as st_main
        i = sys.argv.index("--selftest")
        out = sys.argv[i + 1] if len(sys.argv) > i + 1 and not sys.argv[i + 1].startswith("-") else None
        return st_main(out)
    from liverf.gui.main import main
    return main()


if __name__ == "__main__":
    mp.freeze_support()
    sys.exit(run() or 0)
