import argparse
import ctypes
import faulthandler
import json
import os
import signal
import sys
import time
import traceback

from . import __version__, mac

CONF = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "spectrumdeck")


LOG = os.path.join(os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"), "spectrumdeck", "crash.log")


def keep_errors():
    """Write crashes to a file, and carry on after an error in one button or tab instead of closing the app."""
    try:
        os.makedirs(os.path.dirname(LOG), exist_ok=True)
        log = open(LOG, "a" if os.path.exists(LOG) and os.path.getsize(LOG) < 500000 else "w", buffering=1)
    except OSError:
        faulthandler.enable()
        return
    print(time.strftime("--- started %Y-%m-%d %H:%M:%S"), file=log)
    faulthandler.enable(log)

    def caught(*error):
        print(time.strftime("%H:%M:%S"), file=log)
        for out in (log, sys.stderr):
            traceback.print_exception(*error, file=out)
    sys.excepthook = caught


DOOR = f"spectrumdeck-{os.getuid()}"


def knock():
    """Is SpectrumDeck open already? Then that window comes forward: two of them can't share one radio. One that hangs doesn't answer."""
    from PyQt6.QtNetwork import QLocalSocket
    s = QLocalSocket()
    s.connectToServer(DOOR)
    return s.waitForConnected(500) and s.waitForReadyRead(3000)


def answer(win):
    """Come forward when it is started again."""
    from PyQt6.QtCore import Qt
    from PyQt6.QtNetwork import QLocalServer
    QLocalServer.removeServer(DOOR)             # left by a crash
    door = QLocalServer(win)

    def came():
        s = door.nextPendingConnection()
        s.disconnected.connect(s.deleteLater)
        s.write(b"here")
        s.flush()
        win.setWindowState(win.windowState() & ~Qt.WindowState.WindowMinimized)
        win.raise_()
        win.activateWindow()
    door.newConnection.connect(came)
    door.listen(DOOR)
    return door


def close_when_told(win, timer):
    """A signal can arrive while the window is being drawn, and closing it then crashes on Wayland. So it is only noted, and the timer closes."""
    told = []
    for s in (signal.SIGINT, signal.SIGTERM):
        signal.signal(s, lambda *_: told.append(1))

    def look():                                 # it also lets Python see signals while Qt runs
        if told:
            told.clear()
            win.close()
    timer.timeout.connect(look)
    timer.start(200)
    return timer


def main():
    ap = argparse.ArgumentParser(prog="spectrumdeck", description="Preset-channel receiver for the uConsole, the Raspberry Pi and other Linux computers")
    ap.add_argument("--channels", default=os.path.join(CONF, "channels"), help="folder of channel lists")
    ap.add_argument("--find-fm", action="store_true", help="sweep the FM band, write the stations found, and exit")
    ap.add_argument("--version", action="version", version=__version__)
    args = ap.parse_args()
    keep_errors()
    if mac.ON:
        mac.prepare()
    os.makedirs(args.channels, exist_ok=True)
    path = os.path.join(CONF, "settings.json")
    try:
        with open(path) as f:
            settings = json.load(f)
    except (OSError, ValueError):
        settings = {}
    settings.setdefault("ppm", 0)
    settings.setdefault("deemphasis_us", 50)              # 75 for the Americas and South Korea
    if sys.platform == "linux":
        ctypes.CDLL(None).prctl(15, b"spectrumdeck", 0, 0, 0)       # process name, so other tools can see who has the SDR

    from . import devices
    from .sdr import Engine
    devices.RtlSdr.plain_name = str(settings.get("usb_sdr_name") or devices.RtlSdr.plain_name)
    devices.NAMES.update(settings.get("sdr_names") or {})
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

    from . import theme
    theme.use(settings.get("theme", "Amber"))     # before the windows copy the colours
    from .ui import MainWindow
    app = QApplication(sys.argv[:1])
    app.setApplicationName("SpectrumDeck")
    app.setDesktopFileName("spectrumdeck")
    if knock():
        print("SpectrumDeck is open already.")
        return

    def save():
        with open(path + ".tmp", "w") as f:
            json.dump(settings, f, indent=1)
        os.replace(path + ".tmp", path)
    win = MainWindow(engine, args.channels, settings)
    win.save_settings = save                    # a flat battery doesn't close the app first
    keep, door = close_when_told(win, QTimer()), answer(win)
    engine.start()
    win.showMaximized()
    code = app.exec()
    door.close()
    keep.stop()
    save()
    engine.stop()
    engine.join(20)
    sys.exit(code)


if __name__ == "__main__":
    main()
