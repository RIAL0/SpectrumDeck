"""Aircraft (ADS-B at 1090 MHz) and ship (AIS at 162 MHz) decoders. NumPy only, fed with raw I/Q from the engine."""
import math
import time
from collections import deque

import numpy as np
from scipy import signal

from .dsp import Fir
from . import routes
from .names import airline, registration
from .signals import Source, clock

LUT = (np.arange(256) - 127.4).astype(np.float32) / 128


class Tracks(Source):
    """A table with one row per aircraft or ship, updated as messages arrive."""
    KEEP = 600          # seconds

    def __init__(self):
        super().__init__()
        self.seen = {}

    def run(self):
        self.q = deque(maxlen=24)
        self.reset()
        self.note = self.listening
        while not self.halt.is_set():
            if not self.q:
                self.halt.wait(0.02)
                continue
            raw, fs = self.q.popleft()
            if self.block(raw, fs):
                self.changed += 1
            t = time.time()
            with self.lock:
                for k in [k for k, v in self.seen.items() if t - v["t"] > self.KEEP]:
                    del self.seen[k]

    def feed(self, raw, lo, fs):
        if self.running and hasattr(self, "q"):
            self.q.append((raw, fs))

    def items(self):
        with self.lock:
            return sorted(self.seen.values(), key=lambda v: -v["t"] // 5)

    def keys(self):
        return [v["id"] for v in self.items()]

    def points(self):
        """[(label, lat, lon, heading, age, key, line ahead)] for the map."""
        t = time.time()
        return [(v.get("name") or self.label(v["id"]), v["lat"], v["lon"], v.get("track"), t - v["t"], v["id"], None) for v in self.items() if "lat" in v]

    @staticmethod
    def label(key):
        return key


# ---------------------------------------------------------------- ADS-B
def crc_table(n):
    """Syndrome of each single bit of an n-bit Mode S message (generator 0x1FFF409)."""
    out, r = [0] * n, 1
    for i in range(n - 1, -1, -1):
        out[i] = r
        r <<= 1
        if r & 0x1000000:
            r ^= 0x1FFF409
    return np.array(out, np.int64)


CRC = {56: crc_table(56), 112: crc_table(112)}
FLIP = {int(v): k for k, v in enumerate(CRC[112]) if k >= 5}      # the one wrong bit that leaves each remainder
CALL = "#ABCDEFGHIJKLMNOPQRSTUVWXYZ##### ###############0123456789######"
COUNTRY = ((0x7C0000, 0x7FFFFF, "Australia"), (0xC80000, 0xC87FFF, "New Zealand"), (0xA00000, 0xAFFFFF, "United States"),
           (0x400000, 0x43FFFF, "United Kingdom"), (0x3C0000, 0x3FFFFF, "Germany"), (0x380000, 0x3BFFFF, "France"),
           (0x480000, 0x487FFF, "Netherlands"), (0x780000, 0x7BFFFF, "China"), (0x840000, 0x87FFFF, "Japan"),
           (0x768000, 0x76FFFF, "Singapore"), (0x750000, 0x757FFF, "Malaysia"), (0x8A0000, 0x8A7FFF, "Indonesia"),
           (0x880000, 0x887FFF, "Thailand"), (0x888000, 0x88FFFF, "Vietnam"), (0x758000, 0x75FFFF, "Philippines"),
           (0x800000, 0x83FFFF, "India"), (0x896000, 0x896FFF, "United Arab Emirates"), (0x06A000, 0x06A3FF, "Qatar"),
           (0x718000, 0x71FFFF, "South Korea"), (0xC00000, 0xC3FFFF, "Canada"), (0xC88000, 0xC88FFF, "Fiji"),
           (0x898000, 0x898FFF, "Papua New Guinea"), (0x899000, 0x8993FF, "Taiwan"), (0x740000, 0x747FFF, "Jordan"))


def number(bits):
    return int("".join("1" if b else "0" for b in bits), 2)


def nl(lat):
    """CPR longitude zones at a latitude."""
    if abs(lat) >= 87:
        return 1 if abs(lat) > 87 else 2
    return int(2 * math.pi / math.acos(1 - (1 - math.cos(math.pi / 30)) / math.cos(math.radians(lat)) ** 2))


def cpr(even, odd, odd_last):
    """Position from an even and an odd frame, each (lat, lon) as 17-bit fractions."""
    j = math.floor(59 * even[0] - 60 * odd[0] + 0.5)
    lats = 6.0 * (j % 60 + even[0]), 360 / 59 * (j % 59 + odd[0])
    lats = [v - 360 if v >= 270 else v for v in lats]
    if nl(lats[0]) != nl(lats[1]):
        return None
    lat = lats[odd_last]
    z = nl(lat)
    m = math.floor(even[1] * (z - 1) - odd[1] * z + 0.5)
    n = max(z - odd_last, 1)
    lon = 360 / n * (m % n + (odd if odd_last else even)[1])
    return (lat, lon - 360 if lon >= 180 else lon) if abs(lat) <= 90 else None


def gillham(b):
    """Altitude in feet from a 13-bit field with 25 ft steps (the 100 ft Gillham code is not handled)."""
    return number(np.r_[b[:6], b[7], b[9:]]) * 25 - 1000 if not b[6] and b[8] else None


def squawk(b):
    c1, a1, c2, a2, c4, a4, _, b1, d1, b2, d2, b4, d4 = (int(x) for x in b)
    return f"{a4 * 4 + a2 * 2 + a1}{b4 * 4 + b2 * 2 + b1}{c4 * 4 + c2 * 2 + c1}{d4 * 4 + d2 * 2 + d1}"


class Adsb(Tracks):
    columns = ("Flight", "From", "To", "Airline", "Aircraft", "ICAO", "Registered in", "Altitude", "Speed", "Heading", "Climb", "Position", "Squawk", "Signal",
               "Messages", "Last seen")
    listening = "Listening for aircraft on 1090 MHz"
    FS = 2000000

    def reset(self):
        self.tail = np.zeros(0, np.float32)

    def block(self, raw, fs):
        if fs != self.FS:           # still switching over
            return False
        iq = LUT[np.frombuffer(raw, np.uint8)]
        m = np.concatenate([self.tail, np.hypot(iq[0::2], iq[1::2])])
        self.tail = m[-240:]
        done, hit = set(), False
        for mag in (m, (m[:-1] + m[1:]) / 2):           # the second pass suits pulses that straddle samples
            for i, bits, level in self.search(mag):
                if i not in done:
                    done.update((i - 1, i, i + 1))
                    hit |= self.message(bits, level)
        return hit

    @staticmethod
    def search(m):
        n = len(m) - 240
        if n <= 0:
            return
        s = [m[k:n + k] for k in range(15)]
        ok = ((s[0] > s[1]) & (s[1] < s[2]) & (s[2] > s[3]) & (s[3] < s[0]) & (s[4] < s[0]) & (s[5] < s[0]) & (s[6] < s[0])
              & (s[7] > s[8]) & (s[8] < s[9]) & (s[9] > s[6]))
        high = (s[0] + s[2] + s[7] + s[9]) / 6
        for k in (4, 5, 11, 12, 13, 14):
            ok &= s[k] < high
        at = np.flatnonzero(ok)
        if not len(at):
            return
        w = m[at[:, None] + 16 + np.arange(224)]
        bits = w[:, 0::2] > w[:, 1::2]
        df = bits[:, :5] @ np.array([16, 8, 4, 2, 1])
        long = df >= 16
        syn = np.where(long, np.bitwise_xor.reduce(np.where(bits, CRC[112], 0), axis=1),
                       np.bitwise_xor.reduce(np.where(bits[:, :56], CRC[56], 0), axis=1))
        good = (np.isin(df, (17, 18)) & (syn == 0)) | ((df == 11) & (syn < 80)) | np.isin(df, (4, 5, 20, 21))
        for k in np.flatnonzero(np.isin(df, (17, 18)) & (syn != 0)):
            if int(syn[k]) in FLIP:                         # a weak message with one bad bit can be repaired
                bits[k, FLIP[int(syn[k])]] ^= True
                good[k] = True
        for k in np.flatnonzero(good):
            peak = float(high[at[k]] * 1.5)
            yield int(at[k]), (bits[k], int(df[k]), int(syn[k])), 20 * math.log10(max(peak, 1e-4))

    def message(self, got, level):
        b, df, syn = got
        t = time.time()
        icao = number(b[8:32]) if df in (11, 17, 18) else syn       # the others carry it inside the checksum
        key = f"{icao:06X}"
        with self.lock:
            old = self.seen.get(key)
            if df not in (11, 17, 18) and (old is None or t - old["t"] > 60):
                return False                                        # can't be told from noise
            if df in (11, 17, 18) and old is None and syn:          # damaged: only trusted for aircraft already known
                return False
            a = self.seen.setdefault(key, {"id": key, "first": t, "n": 0, "cpr": {}})
            a.update(t=t, n=a["n"] + 1, level=level)
            if df in (4, 20):
                alt = gillham(b[19:32])
                if alt is not None:
                    a["alt"] = alt
            elif df in (5, 21):
                a["squawk"] = squawk(b[19:32])
            if df in (20, 21) and number(b[32:40]) == 0x20:         # radar asked for the flight name
                name = "".join(CALL[number(b[40 + 6 * k:46 + 6 * k])] for k in range(8))
                if "#" not in name and name.strip():
                    a["name"] = name.strip()
            if df in (17, 18):
                self.extended(a, b[32:88], t)
            place = sum("lat" in v for v in self.seen.values())
            self.note = f"{len(self.seen)} aircraft, {place} with a position"
        return True

    @staticmethod
    def extended(a, m, t):
        tc = number(m[:5])
        if 1 <= tc <= 4:
            a["name"] = "".join(CALL[number(m[8 + 6 * k:14 + 6 * k])] for k in range(8)).replace("#", "").strip()
            a["category"] = {(4, 1): "Light", (4, 2): "Small", (4, 3): "Large", (4, 4): "High vortex", (4, 5): "Heavy",
                             (4, 6): "High performance", (4, 7): "Helicopter", (3, 1): "Glider", (3, 2): "Balloon",
                             (3, 4): "Ultralight", (3, 6): "Drone", (2, 1): "Emergency vehicle",
                             (2, 3): "Service vehicle"}.get((tc, number(m[5:8])), "")
        elif 9 <= tc <= 18 or 20 <= tc <= 22:
            if tc <= 18:
                f = m[8:20]
                if f[7]:
                    a["alt"] = number(np.r_[f[:7], f[8:]]) * 25 - 1000
            odd = int(m[21])
            a["cpr"][odd] = (t, (number(m[22:39]) / 131072, number(m[39:56]) / 131072))
            c = a["cpr"]
            if len(c) == 2 and abs(c[0][0] - c[1][0]) < 10:
                pos = cpr(c[0][1], c[1][1], odd)
                if pos:
                    a["lat"], a["lon"] = pos
            a["ground"] = False
        elif 5 <= tc <= 8:
            a["ground"], a["alt"] = True, 0
        elif tc == 19 and number(m[5:8]) in (1, 2):
            k = 4 if number(m[5:8]) == 2 else 1
            vx, vy = number(m[14:24]), number(m[25:35])
            if vx and vy:
                vx, vy = (vx - 1) * k * (-1 if m[13] else 1), (vy - 1) * k * (-1 if m[24] else 1)
                a["speed"], a["track"] = math.hypot(vx, vy), math.degrees(math.atan2(vx, vy)) % 360
            r = number(m[37:46])
            if r:
                a["climb"] = (r - 1) * 64 * (-1 if m[36] else 1)
        elif tc == 28 and number(m[5:8]) == 1:
            a["squawk"] = squawk(m[11:24])
            e = number(m[8:11])
            if e:
                a["emergency"] = {1: "General", 2: "Medical", 3: "Low fuel", 4: "No radio", 5: "Unlawful interference",
                                  6: "Downed"}.get(e, "Yes")

    @staticmethod
    def country(key):
        v = int(key, 16)
        return next((n for lo, hi, n in COUNTRY if lo <= v <= hi), "")

    @staticmethod
    def label(key):
        return registration(key) or key

    @staticmethod
    def texts(a):
        return dict(
            alt="On ground" if a.get("ground") else f"{a['alt'] * 0.3048:,.0f} m" if "alt" in a else "",
            speed=f"{a['speed'] * 1.852:.0f} km/h" if "speed" in a else "", track=f"{a['track']:.0f}°" if "track" in a else "",
            climb=f"{a['climb'] * 0.00508:+.1f} m/s" if a.get("climb") else "",
            pos=f"{a['lat']:.4f}, {a['lon']:.4f}" if "lat" in a else "")

    def rows(self):
        out = []
        for a in self.items():
            x = self.texts(a)
            out.append((a.get("name", "not sent yet"), *routes.ends(a.get("name")), airline(a.get("name"))[0], registration(a["id"]), a["id"], self.country(a["id"]), x["alt"], x["speed"], x["track"], x["climb"], x["pos"],
                        a.get("squawk", ""), f"{a['level']:.0f} dBFS", a["n"], clock(a["t"])))
        return out

    def details(self, key):
        a = self.seen.get(key)
        if not a:
            return []
        x = self.texts(a)
        who, usual = airline(a.get("name"))
        way = [f"{city} ({code})" for city, code in routes.route(a.get("name"))]
        there = [("From", way[0]), ("Via", ", ".join(way[1:-1])), ("To", way[-1]), ("Route", "looked up, not sent by the aircraft")] if len(way) > 1 else []
        return [("Flight", a.get("name", "not sent yet")), ("Airline", who), *there, ("Ticket number", f"probably {usual}" if usual else ""),
                ("Aircraft", registration(a["id"])), ("ICAO address", a["id"]), ("Registered in", self.country(a["id"])),
                ("Type of aircraft", a.get("category", "")), ("Emergency", a.get("emergency", "")), ("Altitude", x["alt"]),
                ("Ground speed", x["speed"] + (f" ({a['speed']:.0f} knots)" if x["speed"] else "")), ("Heading", x["track"]),
                ("Climb", x["climb"]), ("Position", x["pos"]), ("Squawk", a.get("squawk", "")), ("Signal", f"{a['level']:.0f} dBFS"),
                ("Messages", a["n"]), ("First seen", clock(a["first"])), ("Last seen", clock(a["t"]))]


# ---------------------------------------------------------------- AIS
STATUS = {0: "Under way", 1: "At anchor", 2: "Not under command", 3: "Restricted", 4: "Constrained by draught", 5: "Moored",
          6: "Aground", 7: "Fishing", 8: "Sailing", 14: "AIS distress beacon"}
SHIP = {3: "Special craft", 4: "High speed craft", 6: "Passenger", 7: "Cargo", 8: "Tanker", 9: "Other"}
SPECIAL = {30: "Fishing", 31: "Towing", 32: "Towing, large", 33: "Dredging", 34: "Diving", 35: "Military", 36: "Sailing",
           37: "Pleasure craft", 50: "Pilot", 51: "Search and rescue", 52: "Tug", 53: "Port tender", 54: "Anti-pollution",
           55: "Law enforcement", 58: "Medical"}
FLAGS = {503: "Australia", 512: "New Zealand", 563: "Singapore", 564: "Singapore", 565: "Singapore", 566: "Singapore",
         477: "Hong Kong", 412: "China", 413: "China", 414: "China", 431: "Japan", 432: "Japan", 440: "South Korea", 441: "South Korea",
         351: "Panama", 352: "Panama", 353: "Panama", 354: "Panama", 355: "Panama", 356: "Panama", 357: "Panama", 370: "Panama",
         371: "Panama", 372: "Panama", 373: "Panama", 374: "Panama", 636: "Liberia", 637: "Liberia", 538: "Marshall Islands",
         308: "Bahamas", 309: "Bahamas", 311: "Bahamas", 215: "Malta", 229: "Malta", 248: "Malta", 249: "Malta", 256: "Malta",
         232: "United Kingdom", 233: "United Kingdom", 234: "United Kingdom", 235: "United Kingdom", 219: "Denmark", 220: "Denmark",
         257: "Norway", 258: "Norway", 259: "Norway", 338: "United States", 366: "United States", 367: "United States",
         368: "United States", 369: "United States", 525: "Indonesia", 533: "Malaysia", 548: "Philippines", 520: "Fiji"}


def fcs(bits):
    """CRC-16/X.25 over bits in the order they were sent. A whole frame with its checksum leaves 0xF0B8."""
    r = 0xFFFF
    for b in bits:
        r = r >> 1 ^ (0x8408 if (r ^ (b == "1")) & 1 else 0)
    return r


def hdlc(bits):
    """Checked payloads, as bit strings with each byte's high bit first, from raw 0/1 text."""
    for part in bits.split("01111110"):
        if 96 <= len(part) <= 1300 and "111111" not in part:
            f = part.replace("111110", "11111")
            if len(f) % 8 == 0 and fcs(f) == 0xF0B8:
                yield "".join(f[i:i + 8][::-1] for i in range(0, len(f) - 16, 8))


def ais_text(b):
    s = "".join("@ABCDEFGHIJKLMNOPQRSTUVWXYZ[\\]^_ !\"#$%&'()*+,-./0123456789:;<=>?"[int(b[i:i + 6], 2)] for i in range(0, len(b) - 5, 6))
    return s.split("@")[0].strip()


def ais_message(b):
    """Fields of one AIS message, or {} when it is a type that says nothing useful here."""
    def u(a, n):
        return int(b[a:a + n], 2)

    def s(a, n):
        v = u(a, n)
        return v - (1 << n) if v >> n - 1 else v

    def place(a):
        lon, lat = s(a, 28) / 600000, s(a + 28, 27) / 600000
        return {"lat": lat, "lon": lon} if abs(lat) <= 90 and abs(lon) <= 180 else {}

    def moving(a, pos, c):
        out = place(pos)
        if u(a, 10) < 1023:
            out["speed"] = u(a, 10) / 10
        if u(c, 12) < 3600:
            out["track"] = u(c, 12) / 10
        return out

    def size(a):
        w = [u(a, 9), u(a + 9, 9), u(a + 18, 6), u(a + 24, 6)]
        return {"size": f"{w[0] + w[1]} x {w[2] + w[3]} m"} if sum(w) else {}

    def kind(v):
        return {"type": SPECIAL.get(v) or SHIP.get(v // 10, "")} if v else {}

    def draught(v):
        return {"draught": f"{v / 10:.1f} m"} if v else {}
    t, out = u(0, 6), {"id": f"{u(8, 30):09d}"}
    n = len(b)
    if t in (1, 2, 3) and n >= 168:
        out.update(moving(50, 61, 116), status=STATUS.get(u(38, 4), ""), cls="Ship, class A")
    elif t == 4 and n >= 168:
        out.update(place(79), cls="Base station")
    elif t == 5 and n >= 420:
        out.update(name=ais_text(b[112:232]), call=ais_text(b[70:112]), dest=ais_text(b[302:422]), cls="Ship, class A", **size(240),
                   **kind(u(232, 8)), **draught(u(294, 8)))
        if u(40, 30):
            out["imo"] = str(u(40, 30))
    elif t in (18, 19) and n >= 168:
        out.update(moving(46, 57, 112), cls="Boat, class B")
        if t == 19 and n >= 301:
            out.update(name=ais_text(b[143:263]), **kind(u(263, 8)), **size(271))
    elif t == 9 and n >= 168:
        out.update(place(61), speed=float(u(50, 10)), alt=u(38, 12), cls="Rescue aircraft")
    elif t == 21 and n >= 272:
        out.update(place(164), name=ais_text(b[43:163]), cls="Navigation aid")
    elif t == 24 and n >= 160:
        if u(38, 2) == 0:
            out["name"] = ais_text(b[40:160])
        else:
            out.update(call=ais_text(b[90:132]), **kind(u(40, 8)), **size(132))
        out["cls"] = "Boat, class B"
    elif t in (12, 14):
        out["text"] = ais_text(b[72 if t == 12 else 40:])
    out["kind"] = t
    return out


class Ais(Tracks):
    columns = ("Name", "MMSI", "Flag", "Kind", "Type", "Speed", "Course", "Status", "Position", "Destination", "Messages",
               "Last seen")
    listening = "Listening for ships on 161.975 and 162.025 MHz"
    CENTRE = 162.0e6
    KEEP = 1800

    def reset(self):
        self.fs = None

    def _setup(self, fs):
        self.fs, d = fs, fs // 48000
        taps = signal.firwin(8 * d + 1, 9000, fs=fs)
        self.chan = [dict(f=f, fir=Fir(taps, d), phase=0.0, prev=1 + 0j, tail=np.zeros(0), bits=[""] * 5, last=[False] * 5)
                     for f in (-25e3, 25e3)]

    def block(self, raw, fs):
        if fs != self.fs:
            self._setup(fs)
        x = LUT[np.frombuffer(raw, np.uint8)].view(np.complex64)
        hit, n = False, np.arange(len(x))
        for c in self.chan:
            w = 2 * np.pi * c["f"] / fs
            y = c["fir"](x * np.exp(-1j * (w * n + c["phase"])).astype(np.complex64))
            c["phase"] = (c["phase"] + w * len(x)) % (2 * np.pi)
            d = np.angle(y * np.conj(np.r_[c["prev"], y[:-1]]))
            c["prev"] = y[-1]
            z = np.r_[c["tail"], d]                             # 5 samples a bit: smooth, then slice at each phase
            k = (len(z) - 2) // 5 * 5
            c["tail"] = z[k:]
            z = z[:k + 2]
            sm = (z[:-2] + z[1:-1] + z[2:]) / 3
            found = set()
            for p in range(5):
                level = sm[p::5] > 0
                nrzi = level == np.r_[c["last"][p], level[:-1]]     # no change is a 1
                c["last"][p] = bool(level[-1])
                text = c["bits"][p] + (nrzi.view(np.uint8) + 48).tobytes().decode()
                found.update(hdlc(text))
                cut = max(text.rfind("01111110"), len(text) - 1400)     # keep an unfinished message for the next block
                c["bits"][p] = text[max(cut, 0):]
            for b in found:
                hit |= self.message(b)
        return hit

    def message(self, b):
        try:
            m = ais_message(b)
        except (ValueError, IndexError):
            return False
        t = time.time()
        with self.lock:
            v = self.seen.setdefault(m["id"], {"first": t, "n": 0})
            v.update({k: x for k, x in m.items() if x != ""}, t=t, n=v["n"] + 1)
            self.note = f"{len(self.seen)} ships and stations, {sum('lat' in x for x in self.seen.values())} with a position"
        return True

    @staticmethod
    def flag(mmsi):
        return FLAGS.get(int(mmsi.lstrip("0")[:3] or 0) if mmsi.startswith("00") else int(mmsi[2:5] if mmsi.startswith("99") else mmsi[:3]), "")

    def rows(self):
        return [(v.get("name", ""), v["id"], self.flag(v["id"]), v.get("cls", ""), v.get("type", ""),
                 f"{v['speed']:.1f} kt" if "speed" in v else "", f"{v['track']:.0f}°" if "track" in v else "", v.get("status", ""),
                 f"{v['lat']:.4f}, {v['lon']:.4f}" if "lat" in v else "", v.get("dest", ""), v["n"], clock(v["t"])) for v in self.items()]

    def details(self, key):
        v = self.seen.get(key)
        if not v:
            return []
        return [("Name", v.get("name", "")), ("MMSI", v["id"]), ("Flag", self.flag(v["id"])), ("Call sign", v.get("call", "")),
                ("IMO number", v.get("imo", "")), ("Kind", v.get("cls", "")), ("Type", v.get("type", "")), ("Size", v.get("size", "")),
                ("Draught", v.get("draught", "")), ("Status", v.get("status", "")),
                ("Speed", f"{v['speed']:.1f} kt" if "speed" in v else ""), ("Course", f"{v['track']:.0f}°" if "track" in v else ""),
                ("Position", f"{v['lat']:.5f}, {v['lon']:.5f}" if "lat" in v else ""), ("Destination", v.get("dest", "")),
                ("Safety message", v.get("text", "")), ("Messages", v["n"]), ("First seen", clock(v["first"])),
                ("Last seen", clock(v["t"]))]
