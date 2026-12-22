import argparse
import ctypes
import faulthandler
import json
import os
import signal
import sys
import time

from . import __version__

CONF = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "spectrumdeck")


def main():
    faulthandler.enable()
    ap = argparse.ArgumentParser(prog="spectrumdeck", description="Preset-channel receiver for the uConsole")
    ap.add_argument("--channels", default=os.path.join(CONF, "channels"), help="folder of channel lists")
    ap.add_argument("--find-fm", action="store_true", help="sweep the FM band, write the stations found, and exit")
    ap.add_argument("--version", action="version", version=__version__)
    args = ap.parse_args()
    os.makedirs(args.channels, exist_ok=True)
    path = os.path.join(CONF, "settings.json")
    try:
        with open(path) as f:
            settings = json.load(f)
    except (OSError, ValueError):
        settings = {}
    settings.setdefault("ppm", 0)
    settings.setdefault("deemphasis_us", 50)              # 75 for the Americas and South Korea
    ctypes.CDLL(None).prctl(15, b"spectrumdeck", 0, 0, 0)       # process name, so other tools can see who has the SDR

    from .sdr import Engine
    engine = Engine(settings.get("rate", 1200000), settings["ppm"], settings["deemphasis_us"],
                    settings.get("source", "internal"))
    engine.gain_mode, engine.gain = settings.get("gain_mode", "auto"), settings.get("gain", 328)

    if args.find_fm:
        from .channels import write_csv
        from .fmfind import find_fm
        engine.volume = 0
        engine.start()
        t = time.time()
        while not engine.frames and time.time() - t < 15:
            time.sleep(0.2)
        if not engine.frames:
            sys.exit(engine.status or "The SDR did not start.")
        time.sleep(1)
        found = find_fm(engine)
        engine.stop()
        engine.join(5)
        for c in found:
            print(f"{c.freq / 1e6:.1f} MHz  {c.comment}")
        if found:
            write_csv(os.path.join(args.channels, "20 FM stations here.csv"), found)
        return

    from PyQt6.QtCore import QTimer
    from PyQt6.QtWidgets import QApplication

    from .ui import MainWindow
    app = QApplication(sys.argv[:1])
    app.setApplicationName("SpectrumDeck")
    app.setDesktopFileName("spectrumdeck")
    win = MainWindow(engine, args.channels, settings)
    signal.signal(signal.SIGINT, lambda *_: win.close())
    signal.signal(signal.SIGTERM, lambda *_: win.close())
    keep = QTimer()
    keep.timeout.connect(lambda: None)          # lets Python handle signals while Qt runs
    keep.start(300)
    engine.start()
    win.showMaximized()
    code = app.exec()
    keep.stop()
    with open(path + ".tmp", "w") as f:
        json.dump(settings, f, indent=1)
    os.replace(path + ".tmp", path)
    engine.stop()
    engine.join(20)
    sys.exit(code)


if __name__ == "__main__":
    main()
