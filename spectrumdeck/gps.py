"""The AIO v2's GPS receiver: reads its standard NMEA text from the serial port, or from gpsd when that is using it."""
import glob
import json
import os
import select
import socket
import subprocess
import termios
import time

from . import maps
from .sdr import rail_is_on, set_rail
from .signals import Source

PORT = "/dev/ttyAMA0"
SYSTEM = {"GP": "GPS", "GL": "GLONASS", "GA": "Galileo", "GB": "BeiDou", "BD": "BeiDou", "GQ": "QZSS", "QZ": "QZSS", "GI": "NavIC"}
SYSTEM_ID = {"1": "GPS", "2": "GLONASS", "3": "Galileo", "4": "BeiDou", "5": "QZSS", "6": "NavIC"}


def checked(line):
    """The fields of a sentence whose checksum is right, or None."""
    line = line.strip()
    if not line.startswith("$") or line[-3:-2] != "*":
        return None
    total = 0
    for c in line[1:-3]:
        total ^= ord(c)
    try:
        return line[1:-3].split(",") if total == int(line[-2:], 16) else None
    except ValueError:
        return None


def degrees(v, side):
    """ddmm.mmmm as degrees."""
    k = v.index(".") - 2
    d = int(v[:k] or 0) + float(v[k:]) / 60
    return -d if side in "SW" else d


def locator(lat, lon):
    """Maidenhead grid square, as amateur radio uses."""
    a, b = lon + 180, lat + 90
    return (chr(65 + int(a // 20)) + chr(65 + int(b // 10)) + str(int(a % 20 // 2)) + str(int(b % 10))
            + chr(97 + int(a % 2 * 12)) + chr(97 + int(b % 1 * 24)))


def dms(v, pos, neg):
    s = round(abs(v) * 36000) / 10
    return f"{int(s // 3600)}° {int(s % 3600 // 60)}' {s % 60:.1f}\" {pos if v >= 0 else neg}"


class Gps(Source):
    columns = ("System", "Satellite", "Signal", "Height above horizon", "Direction", "Used for position")

    def __init__(self):
        super().__init__()
        self.port, self.wake, self.woke = PORT, False, False    # wake: may switch the GPS power on
        self.sats, self.used, self.d, self.lines, self.fixed_at, self.since = {}, {}, {}, 0, 0.0, 0.0
        self.last = None                                        # last known (lat, lon, time)

    # ---- receiving ----
    def run(self):
        self.sats, self.used, self.d, self.lines, self.since = {}, {}, {}, 0, time.time()
        self.note = "Starting the GPS"
        if not rail_is_on("GPS"):
            if not self.wake:
                self.note = "The GPS is switched off"
                self.halt.set()
                return
            self.note = "Switching the GPS on"
            if not set_rail("GPS", True):
                raise RuntimeError("the GPS could not be switched on")
            self.woke = True
            self.halt.wait(1)
        if self.from_gpsd():
            return
        for port in dict.fromkeys([self.port, *sorted(glob.glob("/dev/ttyACM*"))]):
            for speed in (termios.B9600, termios.B115200, termios.B38400):
                if self.halt.is_set() or self.from_port(port, speed):
                    return
        raise RuntimeError("the GPS is on but sends nothing")

    def from_port(self, port, speed):
        """Read one port until stopped. False if nothing sensible arrives at this speed."""
        try:
            fd = os.open(port, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        except OSError:
            return False
        try:
            a = termios.tcgetattr(fd)
            a[0], a[1], a[3] = 0, 0, 0
            a[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
            a[4] = a[5] = speed
            termios.tcsetattr(fd, termios.TCSANOW, a)
            termios.tcflush(fd, termios.TCIFLUSH)
            return self.listen(lambda: os.read(fd, 4096), fd)
        except (OSError, termios.error):
            return False
        finally:
            os.close(fd)

    def from_gpsd(self):
        """gpsd owns the port when it runs with a device; two readers would steal each other's text."""
        if subprocess.run(["pgrep", "-x", "gpsd"], capture_output=True).returncode:
            return False
        try:
            with socket.create_connection(("127.0.0.1", 2947), 3) as s:
                s.sendall(b'?DEVICES;\n?WATCH={"enable":true,"nmea":true};\n')
                time.sleep(0.5)
                hello = s.recv(16384)
                if not any(json.loads(x).get("devices") for x in hello.splitlines() if x.startswith(b'{"class":"DEVICES"')):
                    return False
                return self.listen(lambda: s.recv(4096), s)
        except (OSError, ValueError):
            return False

    def listen(self, get, fd):
        text, start, good = b"", time.time(), False
        while not self.halt.is_set():
            if select.select([fd], [], [], 0.3)[0]:
                data = get()
                if not data:
                    return good
                *whole, text = (text + data).split(b"\n")
                for x in whole:
                    f = checked(x.decode("ascii", "replace"))
                    if f:
                        good, start = True, time.time()
                        self.sentence(f)
            if time.time() - start > (3 if not good else 10):
                if good:
                    raise RuntimeError("the GPS stopped sending")
                return False
        return True

    def sentence(self, f):
        with self.lock:
            try:
                self.take(f)
            except (ValueError, IndexError):
                return
        self.lines += 1

    def take(self, f):
        talker, kind, t, d = f[0][:2], f[0][2:], time.time(), self.d
        if kind == "GGA":
            d["quality"], d["count"] = int(f[6] or 0), int(f[7] or 0)
            if d["quality"] and f[2] and f[4]:
                d["lat"], d["lon"] = degrees(f[2], f[3]), degrees(f[4], f[5])
                d["alt"] = float(f[9]) if f[9] else None
                if not self.fixed_at or not self.fixed():
                    d.setdefault("first", t - self.since)
                self.fixed_at, self.last = t, (d["lat"], d["lon"], t)
        elif kind == "RMC":
            d["speed"] = float(f[7]) * 1.852 if f[7] else None
            d["course"] = float(f[8]) if f[8] else None
            if f[1] and f[9]:
                d["utc"] = f"20{f[9][4:6]}-{f[9][2:4]}-{f[9][:2]} {f[1][:2]}:{f[1][2:4]}:{f[1][4:6]}"
                d["valid"], d["utc_at"] = f[2] == "A", t
        elif kind == "GSA":
            sys_ = SYSTEM_ID.get(f[18]) if len(f) > 18 else SYSTEM.get(talker)
            self.used[sys_] = {int(x) for x in f[3:15] if x}
            d["mode"], d["pdop"], d["hdop"], d["vdop"] = int(f[2] or 1), float(f[15] or 99), float(f[16] or 99), float(f[17] or 99)
        elif kind == "GSV":
            sys_ = SYSTEM.get(talker, talker)
            band = f[-1] if (len(f) - 4) % 4 == 1 else ""       # one group for each frequency the receiver hears
            if f[2] == "1":
                self.sats[sys_, band] = {}
            group = self.sats.setdefault((sys_, band), {})
            for i in range(4, len(f) - 3, 4):
                if f[i]:
                    group[int(f[i])] = tuple(int(x) if x else None for x in f[i + 1:i + 4])
            if f[1] == f[2]:
                self.changed += 1
                self.tell()
        elif kind == "TXT" and "ANTENNA" in f[-1].upper():
            d["antenna"] = f[-1].upper().split("ANTENNA")[-1].strip().capitalize()

    def tell(self):
        seen, heard = self.satellites(), 0
        heard = sum(s["db"] is not None and s["db"] > 0 for s in seen)
        if self.fixed():
            self.note = f"Position found with {self.d.get('count', 0)} satellites, {len(seen)} in view"
        else:
            self.note = (f"Searching for {time.time() - self.since:.0f} s: hears {heard} satellite{'s' * (heard != 1)}, needs at least 4. "
                         "It needs a clear view of the sky")

    # ---- results ----
    def fixed(self):
        return bool(self.d.get("quality")) and time.time() - self.fixed_at < 5

    def satellites(self):
        best = {}
        for (sys_, _), group in self.sats.items():
            for n, (el, az, db) in group.items():
                old = best.get((sys_, n))
                if old is None or (db or 0) > (old["db"] or 0):
                    best[sys_, n] = dict(system=sys_, n=n, el=el, az=az, db=db, used=n in self.used.get(sys_, ()))
        return sorted(best.values(), key=lambda s: (not s["used"], -(s["db"] or 0)))

    def keys(self):
        with self.lock:
            return [(s["system"], s["n"]) for s in self.satellites()]

    def rows(self):
        with self.lock:
            return [(s["system"], s["n"], f"{s['db']} dB" if s["db"] else "not heard", f"{s['el']}°" if s["el"] is not None else "",
                     f"{s['az']}° {maps.compass(s['az'])}" if s["az"] is not None else "", "yes" if s["used"] else "") for s in self.satellites()]

    def details(self, key):
        r = dict(zip(self.keys(), self.rows())).get(key)
        return list(zip(self.columns, r)) if r else []

    def facts(self):
        """[(label, value)] for the panel."""
        with self.lock:
            d, on = dict(self.d), self.fixed()
        pos = on and "lat" in d
        out = [("Position", f"{d['lat']:.6f}, {d['lon']:.6f}" if pos else "searching"),
               ("", f"{dms(d['lat'], 'N', 'S')}   {dms(d['lon'], 'E', 'W')}" if pos else ""),
               ("Fix", {2: "2D", 3: "3D"}.get(d.get("mode"), "yes") + (" with corrections" if d["quality"] == 2 else "") if on else "none yet"),
               ("Altitude", f"{d['alt']:.0f} m ({d['alt'] * 3.28084:,.0f} ft)" if pos and d.get("alt") is not None else "-"),
               ("Speed", f"{d['speed']:.1f} km/h" if on and d.get("speed") is not None else "-"),
               ("Heading", f"{d['course']:.0f}° {maps.compass(d['course'])}" if on and d.get("course") is not None and (d.get("speed") or 0) > 1.5 else "-"),
               ("Accuracy", f"HDOP {d['hdop']:.1f}, {'good' if d['hdop'] < 2 else 'fair' if d['hdop'] < 5 else 'poor'}" if on and "hdop" in d else "-"),
               ("Grid square", locator(d["lat"], d["lon"]) if pos else "-"),
               ("Time (UTC)", d.get("utc", "-")),
               ("First fix after", f"{d['first']:.0f} s" if "first" in d else "-"),
               ("Antenna", d.get("antenna", "-"))]
        return out

    def place(self):
        """(lat, lon, is it current) or None."""
        return (*self.last[:2], time.time() - self.last[2] < 10) if self.last else None

    def close(self):
        """Leave the power as it was found."""
        self.stop()
        if self.woke:
            self.woke = False
            set_rail("GPS", False)
