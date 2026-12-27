"""The AIO v2's GPS receiver: reads its standard NMEA text from the serial port, or from gpsd when that is using it."""
import glob
import grp
import json
import math
import os
import re
import select
import socket
import subprocess
import termios
import time
from collections import deque

from . import devices, mac, maps
from .sdr import rail_is_on, set_rail
from .signals import Source

MODEL = "/proc/device-tree/model"
THIS_MAC = "mac"                                        # the "port" that means macOS Location Services
SYSTEM = {"GP": "GPS", "GL": "GLONASS", "GA": "Galileo", "GB": "BeiDou", "BD": "BeiDou", "GQ": "QZSS", "QZ": "QZSS", "GI": "NavIC"}
SYSTEM_ID = {"1": "GPS", "2": "GLONASS", "3": "Galileo", "4": "BeiDou", "5": "QZSS", "6": "NavIC"}

HOME = {"GPS": "US", "GLONASS": "RU", "Galileo": "EU", "BeiDou": "CN", "QZSS": "JP", "NavIC": "IN"}
# GPS receivers list the satellites that send corrections as GPS 33 to 64. They belong to others. 122: Australia with New Zealand
HELPERS = {**dict.fromkeys((120, 121, 123, 124, 126, 136), "EU"), **dict.fromkeys((131, 133, 135, 138), "US"), **dict.fromkeys((129, 137), "JP"),
           **dict.fromkeys((127, 128, 132), "IN"), **dict.fromkeys((125, 140, 141), "RU"), **dict.fromkeys((130, 143, 144), "CN"), 134: "KR", 122: "shared"}


def home(system, n):
    """The country code of who runs a navigation satellite. Blank when unknown."""
    if system == "GPS" and n > 32:
        return HELPERS.get(n + 87 if n < 65 else n, "")
    return HOME.get(system, "")


def default_port(model=MODEL):
    """The serial port on GPIO 14 and 15. A CM5 always calls it ttyAMA0 (its serial0 is the debug connector).
    On a CM4 ttyAMA0 is often the Bluetooth chip, and serial0 points at the right one."""
    try:
        with open(model) as f:
            five = any(x in f.read() for x in ("Compute Module 5", "Raspberry Pi 5"))
    except OSError:
        five = False
    return "/dev/ttyAMA0" if five else "/dev/serial0" if os.path.exists("/dev/serial0") else "/dev/ttyS0"


TTY = "/sys/class/tty"
BY_ID = "/dev/serial/by-id"
GPS_WORDS = re.compile(r"\b(gps|gnss|glonass|u-?blox|navilock|bu-?353|globalsat)", re.I)


def owner(path):
    """The group that may use a port: dialout on Debian, uucp on Arch."""
    try:
        return grp.getgrgid(os.stat(path).st_gid).gr_name
    except (OSError, KeyError):
        return "dialout"


def usb_ports():
    """[(path, name, does it say it is a GPS)] of the USB serial ports. The path stays the same after unplugging, where the system gives one."""
    if mac.ON:
        return [(path, f"{product or maker or 'Serial port'} ({os.path.basename(path)})", vendor == 0x1546 or bool(GPS_WORDS.search(f"{maker} {product}")))
                for path, maker, product, vendor in mac.serial_ports()]
    out = []
    names = {os.path.realpath(p): p for p in glob.glob(f"{BY_ID}/*")}
    for tty in sorted(glob.glob(f"{TTY}/ttyACM*") + glob.glob(f"{TTY}/ttyUSB*")):
        d, about = os.path.realpath(f"{tty}/device"), {}
        for _ in range(5):                      # up from the port to the USB device it belongs to
            if os.path.exists(f"{d}/idVendor"):
                for x in ("idVendor", "manufacturer", "product"):
                    try:
                        with open(f"{d}/{x}", errors="replace") as f:
                            about[x] = f.read().strip()
                    except OSError:
                        pass
                break
            d = os.path.dirname(d)
        dev = f"/dev/{os.path.basename(tty)}"
        words = f"{about.get('manufacturer', '')} {about.get('product', '')}".strip()
        out.append((names.get(dev, dev), f"{about.get('product') or words or 'Serial port'} ({os.path.basename(tty)})",
                    about.get("idVendor") == "1546" or bool(GPS_WORDS.search(words))))
    return out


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


def sun_times(lat, lon, t=None):
    """(sunrise, sunset) as Unix times for the local day at t, good to a minute or two. None where the sun stays up or down all day."""
    a = time.localtime(t)
    noon = time.mktime((a.tm_year, a.tm_mon, a.tm_mday, 12, 0, 0, 0, 0, -1)) / 86400 + 2440587.5 - 2451545
    j = round(noon + lon / 360) - lon / 360
    m = math.radians(357.5291 + 0.98560028 * j)
    far = math.radians(math.degrees(m) + 1.9148 * math.sin(m) + 0.02 * math.sin(2 * m) + 282.9372)
    top = j + 0.0053 * math.sin(m) - 0.0069 * math.sin(2 * far)
    tilt, la = math.asin(math.sin(far) * math.sin(math.radians(23.4397))), math.radians(lat)
    half = (math.sin(math.radians(-0.833)) - math.sin(la) * math.sin(tilt)) / (math.cos(la) * math.cos(tilt))
    if abs(half) > 1:
        return None
    half = math.degrees(math.acos(half)) / 360
    return tuple((top + k + 2451545 - 2440587.5) * 86400 for k in (-half, half))


def gpx(log):
    """A track file that map programs open."""
    out = ['<?xml version="1.0" encoding="UTF-8"?>', '<gpx version="1.1" creator="SpectrumDeck" xmlns="http://www.topografix.com/GPX/1/1"><trk><trkseg>']
    for t, lat, lon, alt, _ in log:
        out.append(f'<trkpt lat="{lat:.6f}" lon="{lon:.6f}">' + (f"<ele>{alt:.1f}</ele>" if alt is not None else "")
                   + time.strftime("<time>%Y-%m-%dT%H:%M:%SZ</time></trkpt>", time.gmtime(t)))
    return "\n".join(out + ["</trkseg></trk></gpx>", ""])


def about(metres):
    """How far off a position can be, in words."""
    return f"within about {metres / 1000:.1f} km" if metres >= 1000 else f"within about {max(10, round(metres, -1)):.0f} m"


def trimmed(log, km=0.5):
    """The log without anything near where it starts and ends, which is usually home."""
    ends = [log[0][1:3], log[-1][1:3]] if log else []
    return [p for p in log if all(maps.distance(e, p[1:3])[0] > km for e in ends)]


class Gps(Source):
    columns = ("System", "Satellite", "Signal", "Height above horizon", "Direction", "Used for position")

    def __init__(self):
        super().__init__()
        self.port, self.wake, self.woke = default_port(), False, False    # wake: may switch the GPS power on
        self.sats, self.used, self.d, self.lines, self.fixed_at, self.since = {}, {}, {}, 0, 0.0, 0.0
        self.last = None                                        # last known (lat, lon, time)
        self.hidden = False                                     # keep the position off the screen
        self.reset_trip()

    def reset_trip(self):
        self.log = deque(maxlen=43200)                          # (time, lat, lon, height, km/h), one a second for 12 hours
        self.km, self.top, self.mark = 0.0, 0.0, None

    def travel(self, t, d):
        """Add a position to the trip. Standing still, a GPS wanders by a few metres, and that must not count as distance."""
        if self.log and t - self.log[-1][0] < 0.9:
            return
        here, v = (d["lat"], d["lon"]), d.get("speed")
        self.log.append((t, *here, d.get("alt"), v))
        if self.mark is None:
            self.mark = here
        elif v is None or v > 2:
            km = maps.distance(self.mark, here)[0]
            if km > 0.008:
                self.km, self.mark = self.km + km, here
        else:
            self.mark = here
        if v is not None and d.get("hdop", 9) < 4:
            self.top = max(self.top, v)

    def trip(self):
        """[(label, value)] beside the charts."""
        with self.lock:
            log = [self.log[0][0], self.log[-1][0]] if self.log else None
            km, top, last = self.km, self.top, self.last
            rough = "near" in self.d                            # too rough to measure a trip with
        out = [("Distance", f"{km:.2f} km" if km < 100 else f"{km:.0f} km"), ("Top speed", f"{top:.1f} km/h"),
               ("Logged for", f"{(log[1] - log[0]) // 3600:.0f} h {(log[1] - log[0]) % 3600 // 60:.0f} min" if log else "-")]
        if rough and not log:
            out = [(k, "-") for k, _ in out]
        if last:
            now, s = time.time(), sun_times(*last[:2])
            if s:
                left = s[1] - now if s[0] < now < s[1] else 0
                out += [("Sunrise", time.strftime("%H:%M", time.localtime(s[0]))), ("Sunset", time.strftime("%H:%M", time.localtime(s[1]))),
                        ("Daylight left", f"{left // 3600:.0f} h {left % 3600 // 60:.0f} min" if left else "none")]
        return out

    # ---- receiving ----
    @staticmethod
    def ports():
        """[(path, name)] to choose from. Empty on a uConsole, whose own GPS sits on a fixed port."""
        if devices.board():
            return []
        pins = [("/dev/ttyAMA0", "Pins 8 and 10 (ttyAMA0)")] if os.path.exists("/dev/ttyAMA0") else []
        here = [(THIS_MAC, "This Mac (approximate)")] if mac.ON and mac.as_app() else []
        return [(path, name) for path, name, _ in usb_ports()] + pins + here

    def without_board(self):
        """A GPS on USB, plugged in now or later. Only what says it is a GPS is opened by itself: a serial port can belong to something else."""
        if self.port == THIS_MAC:
            self.from_mac()
            return
        if self.from_gpsd():
            return
        while not self.halt.is_set():
            here = {path: name for path, name in self.ports()}
            if self.port:
                want = [self.port] if self.port in here or os.path.exists(self.port) else []
            else:
                want = [path for path, _, is_gps in usb_ports() if is_gps]
            wait = 2
            if not want:
                self.note = ("The GPS you picked isn't plugged in. Plug it in, or pick another in the list (C)." if self.port else
                             "No GPS found. Plug a USB GPS in, or pick its port in the list (C)." if here else "No GPS found. Plug a USB GPS in and it starts by itself.")
            for path in want:
                name = here.get(path, path)
                if not os.access(path, os.R_OK | os.W_OK):
                    self.note, wait = "Your user may not use the GPS yet. Run this in a terminal, then log out and in again: sudo usermod -aG {} $USER".format(owner(path)), 5
                    continue
                self.note = f"Listening to {name}"
                heard = self.lines
                try:
                    for speed in (termios.B9600, termios.B115200, termios.B38400, termios.B4800):
                        if self.halt.is_set() or self.from_port(path, speed) or self.lines > heard:
                            break
                except RuntimeError:                    # it went quiet
                    pass
                if self.halt.is_set():
                    return
                with self.lock:
                    self.sats, self.used, self.d = {}, {}, {}
                self.changed += 1
                self.note, wait = (f"{name} stopped sending. Trying again" if self.lines > heard else f"{name} sends no GPS text. Is it the right one? Pick another in the list (C)."), 4
            self.halt.wait(wait)

    def run(self):
        self.sats, self.used, self.d, self.lines, self.since = {}, {}, {}, 0, time.time()
        self.note = "Starting the GPS"
        if not devices.board():
            self.without_board()
            return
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

    def from_mac(self):
        """macOS's own idea of where the Mac is. Only a position and how far off it can be: a Mac has no GPS, so no satellites, height or speed."""
        if not mac.ON:
            raise RuntimeError("that position only works on a Mac")
        mac.need_app()
        place, asked = None, time.time()
        try:
            while not self.halt.is_set():
                may, t = mac.may_locate(), time.time()
                if may == "yes" and place is None:
                    place, asked = mac.Place(), t
                elif place and t - asked > place.AGAIN:
                    place.again()
                    asked = t
                got = place.got if place and may == "yes" else None
                with self.lock:
                    if got:
                        lat, lon, near, when = got
                        self.d = {"lat": lat, "lon": lon, "near": near, "quality": 1, "when": when}
                        self.fixed_at, self.last = t, (lat, lon, t)
                    else:
                        self.d = {}
                self.note = (f"Position from macOS, {about(near)}. A Mac has no GPS, so there are no satellites, height or speed" if got else
                             "Press Allow when macOS asks about your location" if may == "asked" else
                             "macOS doesn't allow it. Switch SpectrumDeck on in System Settings, Privacy & Security, Location Services" if may == "no" else
                             "macOS can't find this Mac yet. It needs Wi-Fi switched on. Trying again" if place.failed else "Asking macOS where this Mac is")
                self.changed += 1
                self.halt.wait(2)
        finally:
            if place:
                place.stop()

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
                self.travel(t, d)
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
        if not r:
            return []
        out = dict(zip(self.columns, r))
        with self.lock:
            s = next((s for s in self.satellites() if (s["system"], s["n"]) == key), {})
        db, el = s.get("db"), s.get("el")
        if db:
            out["Signal"] = f"{db} dB, {'strong' if db >= 40 else 'good' if db >= 30 else 'weak'}"
        if el is not None:
            out["Height above horizon"] = f"{el}°, " + ("nearly overhead" if el >= 70 else "high" if el >= 40 else "low" if el >= 15 else "near the horizon")
        out["Used for position"] = "yes" if s.get("used") else "no"
        return list(out.items())

    def facts(self):
        """[(label, value)] for the panel."""
        with self.lock:
            d, on = dict(self.d), self.fixed()
        pos = on and "lat" in d
        secret = pos and self.hidden
        if pos and "near" in d:
            age = max(0, time.time() - d["when"])
            return [("Position", "hidden" if secret else f"{d['lat']:.4f}, {d['lon']:.4f}"), ("", "Approximate"), ("From", "macOS Location Services"),
                    ("Accuracy", about(d["near"])), ("Grid square", "hidden" if secret else locator(d["lat"], d["lon"])),
                    ("Found", "just now" if age < 60 else f"{age / 60:.0f} min ago" if age < 5400 else f"{age / 3600:.0f} h ago")]
        out = [("Position", "hidden" if secret else f"{d['lat']:.6f}, {d['lon']:.6f}" if pos else "searching"),
               ("", f"{dms(d['lat'], 'N', 'S')}   {dms(d['lon'], 'E', 'W')}" if pos and not secret else ""),
               ("Fix", {2: "2D", 3: "3D"}.get(d.get("mode"), "yes") + (" with corrections" if d["quality"] == 2 else "") if on else "none yet"),
               ("Altitude", f"{d['alt']:.0f} m ({d['alt'] * 3.28084:,.0f} ft)" if pos and d.get("alt") is not None else "-"),
               ("Speed", f"{d['speed']:.1f} km/h" if on and d.get("speed") is not None else "-"),
               ("Heading", f"{d['course']:.0f}° {maps.compass(d['course'])}" if on and d.get("course") is not None and (d.get("speed") or 0) > 1.5 else "-"),
               ("Accuracy", f"HDOP {d['hdop']:.1f}, {'good' if d['hdop'] < 2 else 'fair' if d['hdop'] < 5 else 'poor'}" if on and "hdop" in d else "-"),
               ("Grid square", "hidden" if secret else locator(d["lat"], d["lon"]) if pos else "-"),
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
