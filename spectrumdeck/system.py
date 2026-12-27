"""How busy the computer is: processor, memory, disk, temperatures and battery. Read every 5 seconds beside the battery watch, which costs next to nothing."""
import csv
import os
import shutil
import time
from collections import deque

from . import mac, record

COLUMNS = ("Time", "Processor %", "SpectrumDeck %", "Processor C", "Power chip C", "Memory used MB", "SpectrumDeck MB", "Disk read MB/s", "Disk written MB/s", "Battery V", "Battery A",
           "Battery %", "Lost blocks", "Radio")
KEYS = ("t", "cpu", "own", "hot", "chip", "used", "mine", "read", "write", "volts", "amps", "percent", "lost", "radio")


def get(package):
    """How to add a program, in this computer's own words. package: its name on Debian."""
    if mac.ON:
        name = {"rtl-433": "rtl_433"}.get(package, package)
        return f"brew install {name}" if name in ("rtl_433", "ffmpeg", "hackrf") else "run mac/make-app.sh again"
    if shutil.which("pacman") and not shutil.which("apt-get"):
        if package == "python3-sgp4":
            return "yay -S python-sgp4"             # not in Arch's own packages
        return "sudo pacman -S " + {"rtl-433": "rtl_433"}.get(package, package.replace("python3-", "python-"))
    return f"sudo apt install {package}"


def lines(path):
    try:
        with open(path) as f:
            return f.read().splitlines()
    except OSError:
        return []


def raw():
    """The counters as they are now. A part that this computer doesn't have is None."""
    r = dict(t=time.time(), busy=None, all=None, own=None, total=None, free=None, mine=None, read=None, write=None)
    if mac.ON:
        mac.counters(r)
        return r
    first = (lines("/proc/stat") or [""])[0].split()
    if len(first) > 8:
        v = [int(x) for x in first[1:9]]
        r["all"], r["busy"] = sum(v), sum(v) - v[3] - v[4]
    me = (lines("/proc/self/stat") or [""])[0].rpartition(")")[2].split()
    if len(me) > 21:
        r["own"], r["mine"] = int(me[11]) + int(me[12]), int(me[21]) * os.sysconf("SC_PAGE_SIZE") / 1e6
    mem = {x.split(":")[0]: int(x.split()[1]) / 1e3 for x in lines("/proc/meminfo")[:5]}
    r["total"], r["free"] = mem.get("MemTotal"), mem.get("MemAvailable")
    disks = [x.split() for x in lines("/proc/diskstats")]
    disks = [d for d in disks if len(d) > 9 and (d[2].startswith("nvme") and "p" not in d[2] or d[2].startswith("mmcblk") and "p" not in d[2] and "boot" not in d[2] or d[2].startswith("sd") and not d[2][-1].isdigit())]
    if disks:
        r["read"], r["write"] = sum(int(d[5]) for d in disks) * 512 / 1e6, sum(int(d[9]) for d in disks) * 512 / 1e6
    return r


class Meter:
    """Keeps the last hour, and writes it to a file of the day when asked."""
    KEEP, EVERY = 720, 30

    def __init__(self, dropped=lambda: 0):
        self.rows, self.was, self.dropped, self.logging, self.written, self.error, self.total = deque(maxlen=self.KEEP), None, dropped, False, 0, "", None

    def take(self, power, radio, now=None):
        """power: what power.read() gave."""
        r, w = now or raw(), self.was
        self.was, self.total = r, r["total"]
        gap = r["t"] - w["t"] if w else 0
        rate = lambda k, scale=1: (r[k] - w[k]) * scale / gap if w and gap > 0 and r[k] is not None and w[k] is not None else None
        ticks = r["all"] - w["all"] if w and r["all"] is not None and w["all"] is not None else 0
        v = dict(t=r["t"], cpu=100 * (r["busy"] - w["busy"]) / ticks if ticks else None, own=100 * (r["own"] - w["own"]) / ticks if ticks and r["own"] is not None and w["own"] is not None else None,
                 hot=power["cpu"], chip=power["board"], used=r["total"] - r["free"] if r["total"] and r["free"] else None, mine=r["mine"], read=rate("read"), write=rate("write"),
                 volts=power["volts"], amps=power["amps"], percent=power["percent"], lost=self.dropped(), radio=radio)
        if w:
            self.rows.append(v)
            if self.logging and v["t"] - self.written >= self.EVERY:
                self.written = v["t"]
                self.write(v)
        return v

    @staticmethod
    def row(v):
        return [time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(v["t"]))] + ["" if v[k] is None else f"{v[k]:.2f}" if isinstance(v[k], float) else v[k] for k in KEYS[1:]]

    def write(self, v):
        """One file a day. It goes on in the same file after a restart."""
        try:
            path = os.path.join(record.folder("Logs"), f"System {time.strftime('%Y-%m-%d', time.localtime(v['t']))}.csv")
            new = not os.path.exists(path)
            if shutil.disk_usage(os.path.dirname(path)).free < record.MIN_FREE:
                raise OSError(28, "less than 2 GB of disk is free")
            with open(path, "a", newline="", encoding="utf-8") as f:
                out = csv.writer(f)
                if new:
                    out.writerow(COLUMNS)
                out.writerow(self.row(v))
            self.error = ""
        except OSError as e:
            self.error = f"The log can't be saved: {e.strerror}"


def screens():
    """[(folder, brightness now, highest)] of the screens whose light the app may change."""
    out, top = [], "/sys/class/backlight"
    for n in os.listdir(top) if os.path.isdir(top) else []:
        d = os.path.join(top, n)
        if os.access(d + "/brightness", os.W_OK):
            try:
                out.append((d, int(lines(d + "/brightness")[0]), int(lines(d + "/max_brightness")[0])))
            except (IndexError, ValueError):
                pass
    return out


def light(d, v):
    try:
        with open(d + "/brightness", "w") as f:
            f.write(str(int(v)))
    except OSError:
        pass
