"""Satellites overhead: orbits from CelesTrak, radio frequencies from SatNOGS, worked out here with the sgp4 library."""
import csv
import gzip
import io
import json
import math
import os
import pickle
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

import numpy as np

from . import channels as ch
from . import maps, names, system
from .signals import Source, clock

FOLDER = os.path.join(os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"), "spectrumdeck", "orbits")
ORBITS = "https://celestrak.org/NORAD/elements/gp.php?GROUP={}&FORMAT=csv"
OWNERS = "https://celestrak.org/satcat/records.php?GROUP={}&FORMAT=csv"
RADIOS = "https://db.satnogs.org/api/transmitters/?format=json&alive=true"
GROUPS = [("Worth listening to", ("stations", "weather", "amateur")), ("Space stations", ("stations",)), ("Brightest to see", ("visual",)),
          ("Weather", ("weather",)), ("Amateur radio", ("amateur",)), ("Navigation (GPS and others)", ("gnss",)), ("Starlink", ("starlink",))]
FRESH, LEAST = 12 * 3600, 2 * 3600 + 300        # refetch after; and never sooner than CelesTrak's own 2 hour update
LIGHT, SPIN, ROWS = 299792.458, 7.2921159e-5, 250

# CelesTrak's code for who a satellite belongs to, as a country code. Europe's agencies get the EU flag. shared: several countries, such as the ISS
HOMES = dict(item.split(":") for item in (
    "ALG:DZ ANG:AO ARGN:AR ARM:AM ASRA:AT AUS:AU AZER:AZ BEL:BE BELA:BY BERM:BM BGD:BD BHR:BH BHUT:BT BOL:BO BRAZ:BR BUL:BG BWA:BW "
    "CA:CA CHLE:CL CIS:RU COL:CO CRI:CR CZCH:CZ DEN:DK DJI:DJ ECU:EC EGYP:EG ESA:EU ESRO:EU EST:EE ETH:ET EUME:EU EUTE:FR FIN:FI "
    "FR:FR GER:DE GHA:GH GLOB:US GREC:GR GUAT:GT HRV:HR HUN:HU IM:GB IND:IN INDO:ID IRAN:IR IRAQ:IQ IRID:US IRL:IE ISRA:IL ISRO:IN "
    "IT:IT JOR:JO JPN:JP KAZ:KZ KEN:KE LAOS:LA LKA:LK LTU:LT LUXE:LU MA:MA MALA:MY MCO:MC MDA:MD MEX:MX MMR:MM MNE:ME MNG:MN "
    "MUS:MU NETH:NL NIG:NG NKOR:KP NOR:NO NPL:NP NZ:NZ O3B:LU ORB:US PAKI:PK PERU:PE POL:PL POR:PT PRC:CN PRY:PY QAT:QA ROC:TW "
    "ROM:RO RP:PH RWA:RW SAFR:ZA SAUD:SA SDN:SD SEN:SN SES:LU SING:SG SKOR:KR SLB:SB SPN:ES SVK:SK SVN:SI SWED:SE SWTZ:CH THAI:TH "
    "TUN:TN TURK:TR UAE:AE UK:GB UKR:UA URY:UY US:US VAT:VA VENZ:VE VTNM:VN ZWE:ZW AC:HK "
    "ISS:shared AB:shared NATO:shared ITSO:shared RASC:shared SEAL:shared PRES:shared CHBZ:shared "
    "CHTU:shared FGER:shared FRIT:shared GRSA:shared SGJP:shared STCT:shared TMMC:shared USBZ:shared").split())


# ---------------------------------------------------------------- data
def fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": "SpectrumDeck", "Accept-Encoding": "gzip"})
    with urllib.request.urlopen(req, timeout=40) as r:
        if r.status != 200:
            raise OSError(f"the server answered {r.status}")
        data = r.read()
        return gzip.decompress(data) if data[:2] == b"\x1f\x8b" else data


def cached(name, url, older, folder=None, get=fetch):
    """(bytes or None, when it was fetched, what went wrong). Asks the server only when the saved copy is older than that,
    and after a refusal waits as long as after a success."""
    folder = folder or FOLDER
    os.makedirs(folder, exist_ok=True)
    path, tried = os.path.join(folder, name), os.path.join(folder, name + ".tried")
    age = {p: time.time() - os.path.getmtime(p) if os.path.exists(p) else 1e12 for p in (path, tried)}
    wrong = ""
    if age[path] > older and age[tried] > min(older, LEAST):
        try:
            data = get(url)
            with open(path + ".part", "wb") as f:
                f.write(data)
            os.replace(path + ".part", path)
        except urllib.error.HTTPError as e:
            wrong = f"the server refused ({e.code})"
            with open(tried, "w"):
                pass
        except (OSError, EOFError) as e:
            wrong = f"no download ({getattr(e, 'reason', None) or e})"
    elif age[tried] < LEAST and age[path] > older:
        wrong = "the server refused earlier. Trying again later"
    if not os.path.exists(path):
        return None, 0, wrong
    with open(path, "rb") as f:
        return f.read(), os.path.getmtime(path), wrong


def orbits(text):
    """{number: (name, launch id, sgp4 satellite)} from CelesTrak's CSV."""
    from sgp4 import omm
    from sgp4.api import Satrec
    out = {}
    for row in csv.DictReader(io.StringIO(text)):
        try:
            s = Satrec()
            omm.initialize(s, row)
            out[int(row["NORAD_CAT_ID"])] = (row["OBJECT_NAME"].strip(), row["OBJECT_ID"], s)
        except (KeyError, ValueError, TypeError):
            continue
    return out


def owners(text):
    """{number: owner code} from CelesTrak's satellite catalogue."""
    return {int(r["NORAD_CAT_ID"]): r["OWNER"] for r in csv.DictReader(io.StringIO(text)) if r.get("OWNER") and r.get("NORAD_CAT_ID", "").isdigit()}


def radios(data):
    """{number: [(Hz, mode, description)]} of working downlinks."""
    out = {}
    for t in json.loads(data):
        if t.get("downlink_low") and t.get("norad_cat_id") and t.get("status") == "active":
            out.setdefault(t["norad_cat_id"], []).append((t["downlink_low"], t.get("mode") or "", t.get("description") or ""))
    return {k: sorted(set(v)) for k, v in out.items()}


APRS = 145825000            # where the ISS and other satellites relay APRS, and the APRS tab can listen
KINDS = {                   # kind of signal: what you can do with it here
    "Voice": "Listen on Main", "APRS": "Read it in the APRS tab", "Morse beacon": "Read it on Main", "Pictures (SSTV)": "See them on Main",
    "Weather pictures": "Record a pass on Main", "Telemetry": "Sound only, not decoded", "Navigation": "Open the GPS tab",
    "Weather data": "Spectrum only, no picture", "Data": "Spectrum only, not decoded", "Not known": "Listen on Main"}       # the most useful first: the list is in this order


def kind(f, mode, text, name=""):
    """What sort of signal a downlink is, from the words of the list it comes from."""
    m, words = mode.upper(), f"{mode} {text}".upper()
    if 1.1e9 < f < 1.62e9 and any(w in f"{words} {name.upper()}" for w in ("GPS", "NAVSTAR", "GALILEO", "GSAT", "GLONASS", "BEIDOU", "QZS", "L1 C", "NAVIGATION", "GNSS")):
        return "Navigation"
    if "SSTV" in words:
        return "Pictures (SSTV)"
    if "LRPT" in words and f < 138e6:
        return "Weather pictures"
    if any(w in words for w in ("LRPT", "HRPT", "WEFAX", "DSB APT")) or m == "APT":
        return "Weather data"
    if "APRS" in words or f == APRS and m in ("AFSK", "FM", ""):
        return "APRS"
    if m.startswith("CW") or "MORSE" in words:
        return "Morse beacon"
    if m in ("FM", "FMN", "NFM", "USB", "LSB", "SSB", "AM", "") and not any(w in words for w in ("TELEMETRY", "TLM", "BEACON", "BPS", "FSK", "DATA")):
        return "Voice" if any(w in words for w in ("VOICE", "REPEATER", "TRANSPONDER", "LINEAR", "V/U", "U/V", "SSB", "CREW", "SUIT", "SOYUZ")) else "Not known"
    return "Data" if f > 1e9 or "DVB" in words else "Telemetry"


# ---------------------------------------------------------------- where things are
def julian(t):
    """Unix times as the (whole, fraction) pair sgp4 wants."""
    d = np.asarray(t, float) / 86400 + 2440587.5
    whole = np.floor(d)
    return whole, d - whole


def turn(t):
    """Angle between the stars and Greenwich, in radians."""
    d = np.asarray(t, float) / 86400 + 2440587.5 - 2451545.0
    c = d / 36525
    return np.radians((280.46061837 + 360.98564736629 * d + 0.000387933 * c * c) % 360)


def ground(lat, lon, km=0.0):
    """Earth-fixed position (km) of a place."""
    a, e2 = 6378.137, 0.00669437999014
    la, lo = np.radians(lat), np.radians(lon)
    n = a / np.sqrt(1 - e2 * np.sin(la) ** 2)
    return np.stack([(n + km) * np.cos(la) * np.cos(lo), (n + km) * np.cos(la) * np.sin(lo), (n * (1 - e2) + km) * np.sin(la)], -1)


def below(r):
    """(lat, lon, height km) under Earth-fixed positions."""
    a, e2 = 6378.137, 0.00669437999014
    x, y, z = r[..., 0], r[..., 1], r[..., 2]
    p = np.hypot(x, y)
    la = np.arctan2(z, p * (1 - e2))
    for _ in range(5):
        n = a / np.sqrt(1 - e2 * np.sin(la) ** 2)
        la = np.arctan2(z + e2 * n * np.sin(la), p)
    n = a / np.sqrt(1 - e2 * np.sin(la) ** 2)
    high = np.where(np.abs(la) < 1.4, p / np.maximum(np.cos(la), 1e-9) - n, np.abs(z) / np.maximum(np.abs(np.sin(la)), 1e-9) - n * (1 - e2))
    return np.degrees(la), np.degrees(np.arctan2(y, x)), high


def sun(t):
    """Direction of the sun in the frame sgp4 uses."""
    d = np.asarray(t, float) / 86400 + 2440587.5 - 2451545.0
    g = np.radians(357.529 + 0.98560028 * d)
    q = np.radians(280.459 + 0.98564736 * d + 1.915 * np.sin(g) + 0.02 * np.sin(2 * g))
    e = np.radians(23.439)
    return np.stack([np.cos(q), np.cos(e) * np.sin(q), np.sin(e) * np.sin(q)], -1)


class Sky:
    """Positions of a set of satellites, seen from one place."""

    def __init__(self, sats):
        from sgp4.api import SatrecArray
        self.many = SatrecArray(sats)

    def at(self, times, place=None):
        """Arrays of shape satellites x times: Earth-fixed position, sunlit, and from a place: height, azimuth, distance, rate."""
        times = np.atleast_1d(np.asarray(times, float))
        err, r, v = self.many.sgp4(*julian(times))
        th = turn(times)
        c, s = np.cos(th), np.sin(th)

        def spin(q):
            return np.stack([c * q[..., 0] + s * q[..., 1], -s * q[..., 0] + c * q[..., 1], q[..., 2]], -1)
        fixed, move = spin(r), spin(v)
        move = move - np.stack([-SPIN * fixed[..., 1], SPIN * fixed[..., 0], 0 * fixed[..., 2]], -1)
        light = sun(times)
        along = np.sum(r * light, -1)
        out = {"ok": err == 0, "r": fixed, "speed": np.linalg.norm(v, axis=-1),
               "lit": (along > 0) | (np.linalg.norm(r - along[..., None] * light, axis=-1) > 6371)}
        if place is not None:
            la, lo = np.radians(place[0]), np.radians(place[1])
            d = fixed - ground(place[0], place[1])
            far = np.linalg.norm(d, axis=-1)
            east = -np.sin(lo) * d[..., 0] + np.cos(lo) * d[..., 1]
            north = -np.sin(la) * np.cos(lo) * d[..., 0] - np.sin(la) * np.sin(lo) * d[..., 1] + np.cos(la) * d[..., 2]
            up = np.cos(la) * np.cos(lo) * d[..., 0] + np.cos(la) * np.sin(lo) * d[..., 1] + np.sin(la) * d[..., 2]
            out.update(el=np.where(err == 0, np.degrees(np.arcsin(up / far)), -90), az=np.degrees(np.arctan2(east, north)) % 360, far=far,
                       rate=np.sum(d * move, -1) / far)
            s_ = sun(times)
            here = ground(place[0], place[1]) / 6371
            fixed_sun = np.stack([c * s_[..., 0] + s * s_[..., 1], -s * s_[..., 0] + c * s_[..., 1], s_[..., 2]], -1)
            out["dark"] = fixed_sun @ here < -0.1           # the sun is at least 6 degrees down
        return out


def passes(el, times):
    """[(rise, set, best height, time of best)] from heights sampled over time. None for an end outside the samples."""
    up = el > 0
    edge = np.flatnonzero(np.diff(up.astype(np.int8)))
    starts = ([0] if up[0] else []) + [k + 1 for k in edge if up[k + 1]]
    out = []

    def cross(k):                       # straight line between two samples
        return float(times[k] + (times[k + 1] - times[k]) * -el[k] / (el[k + 1] - el[k]))
    for a in starts:
        z = next((k for k in edge if k >= a), None)
        b = len(el) if z is None else z + 1
        m = a + int(np.argmax(el[a:b]))
        out.append((cross(a - 1) if a else None, cross(z) if z is not None else None, float(el[m]), float(times[m])))
    return out


def day(t):
    """A time of day, with the weekday when it isn't today."""
    a = time.localtime(t)
    return time.strftime("%H:%M" if a.tm_yday == time.localtime().tm_yday else "%a %H:%M", a)


class Sums:
    """The heavy arithmetic. python3-sgp4 on Debian is pure Python, so inside the app it would hold up the window: see Helper."""

    def load(self, texts):
        data = {}
        for t in texts:
            data.update(orbits(t))
        self.sats = [v[2] for v in data.values()]
        self.sky = Sky(self.sats) if data else None
        return (list(data), [v[0] for v in data.values()], [v[1] for v in data.values()],
                [2 * math.pi / s.no_kozai * 60 for s in self.sats], [math.degrees(s.inclo) for s in self.sats])

    def at(self, which, times, place=None):
        q = (self.sky if which is None else Sky([self.sats[k] for k in which])).at(times, place)
        q["below"] = below(q.pop("r"))
        return q

    def passes(self, which, times, place):
        return [passes(e, times) for e in Sky([self.sats[k] for k in which]).at(times, place)["el"]]


class Helper:
    """Sums in a process of its own. Closing it stops the work at once."""

    def __init__(self):
        home = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        self.p = subprocess.Popen([sys.executable, "-m", __name__], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  env={**os.environ, "PYTHONPATH": home, "OPENBLAS_NUM_THREADS": "1"})

    def __getattr__(self, name):
        def ask(*args):
            try:
                pickle.dump((name, args), self.p.stdin)
                self.p.stdin.flush()
                good, answer = pickle.load(self.p.stdout)
            except (EOFError, OSError, ValueError, pickle.UnpicklingError):
                raise RuntimeError("the satellite calculator stopped") from None
            if not good:
                raise RuntimeError(answer)
            return answer
        return ask

    def close(self):
        self.p.kill()
        self.p.wait()
        for f in (self.p.stdin, self.p.stdout):
            try:
                f.close()
            except OSError:
                pass


def serve():
    """What the helper process runs, until the app closes its end."""
    os.nice(5)
    out, sys.stdout = sys.stdout.buffer, sys.stderr
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    s = Sums()
    while True:
        try:
            name, args = pickle.load(sys.stdin.buffer)
        except EOFError:
            return
        try:
            answer = True, getattr(s, name)(*args)
        except Exception as e:
            answer = False, f"{type(e).__name__}: {e}"
        try:
            pickle.dump(answer, out)
            out.flush()
        except BrokenPipeError:
            return


BEHIND = 40             # points of the picked satellite's track that lie behind it


class Satellites(Source):
    columns = ("Satellite", "Now", "Direction", "Next", "Highest", "Distance", "Altitude", "Speed", "Sunlight", "Radio to try")

    def __init__(self, place):
        super().__init__()
        self.place, self.group, self.pick, self.force = place, 0, None, False
        self.now, self.path, self.track, self.again = [], None, None, threading.Event()
        self.sums, self.worked, self.radio, self.radio_at, self.owner = None, {}, {}, None, {}

    # ---- working ----
    def load(self):
        texts, stamps, wrong = [], [], ""
        older, self.force = LEAST if self.force else FRESH, False
        name, groups = GROUPS[self.group]
        self.note = f"Getting orbits: {name.lower()}"
        for g in groups:
            raw, when, bad = cached(g + ".csv", ORBITS.format(g), older)
            wrong = bad or wrong
            if raw:
                texts.append(raw.decode("utf-8", "replace"))
                stamps.append(when)
            if g == "starlink":                                     # thousands, and all of one owner
                continue
            raw = cached(g + "-owners.csv", OWNERS.format(g), 14 * 86400)[0]
            if raw:
                self.owner.update(owners(raw.decode("utf-8", "replace")))
        raw, when, _ = cached("radios.json", RADIOS, 7 * 86400)
        if when != self.radio_at:
            try:
                self.radio, self.radio_at = radios(raw) if raw else {}, when
            except (ValueError, TypeError, AttributeError):
                self.radio = {}
        self.ids, self.names, self.launch, self.loop, self.tilt = self.sums.load(texts)
        if not self.ids:
            raise RuntimeError(f"no orbits yet: {wrong or 'nothing came back'}. Connect to the internet and press Start")
        self.stamp, self.wrong = min(stamps), wrong

    def stop(self):
        super().stop()
        if self.sums and hasattr(self.sums, "close"):
            self.sums.close()                       # a long sum must not outlive the tab
        self.again.set()

    def run(self):
        try:
            import sgp4  # noqa: F401
        except ImportError:
            raise RuntimeError("sgp4 is missing. Install it with: " + system.get("python3-sgp4")) from None
        self.now, self.path, self.track = [], None, None
        mine = self.sums = Helper()
        try:
            self.follow()
        except RuntimeError:
            if not self.halt.is_set():
                raise
        finally:
            mine.close()

    def follow(self):
        self.load()
        while not self.halt.is_set():
            if self.force:
                self.load()
                self.worked.pop(self.group, None)
            t, place = time.time(), self.place()
            if place is None:
                self.note = "Your position isn't known yet. Wait for the GPS, or press Set place"
                self.halt.wait(1)
                continue
            w = self.worked.get(self.group)                         # kept while you look at other tabs
            if not w or w["stamp"] != self.stamp or t - w["from"] > 3 * 3600 or maps.distance(w["place"], place[:2])[0] > 20:
                w = self.worked[self.group] = {"from": t, "stamp": self.stamp, "place": place[:2], "coming": {}, "next": 0}
            many = len(self.ids) if len(self.ids) <= 700 else 0     # every pass in the next day, a few satellites at a time
            self.step(t, place, w["coming"], f". Working out passes, {w['next']} of {many}" if w["next"] < many else "")
            times = np.arange(w["from"] - 1200, w["from"] + 97200, 60.0)
            while w["next"] < many and time.time() - t < 1 and not self.again.is_set() and not self.halt.is_set():
                some = range(w["next"], min(many, w["next"] + 4))
                w["coming"].update(zip([self.ids[k] for k in some], self.sums.passes(some, times, place)))
                w["next"] = some.stop
            self.again.wait(max(0.02, 1 - (time.time() - t)))
            self.again.clear()

    def step(self, t, place, coming, more=""):
        s = self.sums.at(None, [t], place)
        el = s["el"][:, 0]
        la, lo, high = (v[:, 0] for v in s["below"])
        out = []
        for k in np.flatnonzero(s["ok"][:, 0]):
            n = self.ids[k]
            if el[k] <= 0 and n not in coming and n != self.pick:
                continue
            nxt = next((p for p in coming.get(n, ()) if p[1] is None or p[1] > t), None)
            out.append(dict(id=n, k=int(k), name=self.names[k], el=float(el[k]), az=float(s["az"][k, 0]), far=float(s["far"][k, 0]),
                            rate=float(s["rate"][k, 0]), lat=float(la[k]), lon=float(lo[k]), high=float(high[k]), speed=float(s["speed"][k, 0]),
                            lit=bool(s["lit"][k, 0]), seen=bool(s["lit"][k, 0] and s["dark"][0] and el[k] > 10), next=nxt))
        out.sort(key=lambda v: (v["el"] <= 0, -v["el"] if v["el"] > 0 else v["next"][0] or t if v["next"] else 1e12))
        up = [v for v in out if v["el"] > 0]
        shown = up[:60]
        if shown:                                                   # where each came from and is going
            some = self.sums.at([v["k"] for v in shown], t + np.arange(-180, 301, 30), place)
            for v, e, a in zip(shown, some["el"], some["az"]):
                v["trail"] = list(zip(e.tolist(), a.tolist()))
            for v, a, b in zip(shown, *some["below"][:2]):          # the ground it covers in the next five minutes
                v["ahead"] = list(zip(a[6:].tolist(), b[6:].tolist()))
        path = track = None
        v = next((v for v in out if v["id"] == self.pick), None)
        if v:
            loop = min(86400, self.loop[v["k"]])                    # one trip around, in seconds
            a, b, _ = self.sums.at([v["k"]], t + np.linspace(-0.25 * loop, loop, 5 * BEHIND + 1))["below"]
            track = list(zip(a[0].tolist(), b[0].tolist()))
            if v["next"]:
                a, b = v["next"][0] or t - 1200, v["next"][1] or t + 7200
                q = self.sums.at([v["k"]], np.linspace(a, b, 60), place)
                path = list(zip(q["el"][0].tolist(), q["az"][0].tolist()))
        with self.lock:
            self.now, self.path, self.track, self.coming = out, path, track, coming
        old = time.time() - self.stamp
        age = "under an hour" if old < 3600 else f"{old / 3600:.0f} h" if old < 172800 else f"{old / 86400:.0f} days"
        eye = sum(v["seen"] for v in up)
        self.note = (f"{len(up)} of {len(self.ids)} overhead" + (f", {eye} visible now" if eye else "")
                     + f". Orbits {age} old" + (", too old to trust: update them" if old > 10 * 86400 else "")
                     + (f" ({self.wrong})" if self.wrong else "") + ("" if place[2] else ". Using your last or set place, not live GPS") + more)
        self.changed += 1

    def update(self):
        """Fetch orbits again, if CelesTrak can have new ones."""
        old = time.time() - getattr(self, "stamp", 0)
        if old < LEAST:
            return f"These orbits are {old / 60:.0f} minutes old. New ones come out every two hours."
        self.force = True
        self.again.set()
        return "Updating the orbits"

    def choose(self, key):
        self.pick = key
        self.again.set()

    # ---- results ----
    def home(self, n):
        """The country code of who a satellite belongs to. Blank when unknown."""
        return "US" if GROUPS[self.group][1] == ("starlink",) else HOMES.get(self.owner.get(n), "")

    def belongs(self, n):
        """The same in words, for the details."""
        who = {"ESA": "European Space Agency", "EUME": "EUMETSAT, Europe's weather satellite agency", "ISS": "The International Space Station partners",
               "CIS": "Russia, or the Soviet Union before 1992"}.get(self.owner.get(n))
        return who or ("Several countries" if self.home(n) == "shared" else names.country(self.home(n)))

    def listed(self):
        with self.lock:
            return self.now[:ROWS]

    def keys(self):
        return [v["id"] for v in self.listed()]

    def best(self, n):
        """The easiest downlink to hear with this SDR: (Hz, mode, description) or None."""
        def rank(r):
            words = f"{r[1]} {r[2]}".upper()
            return (3 if "SUIT" in words or "SOYUZ" in words else 0 if "FM" in r[1].upper() and "GMSK" not in words else 1 if any(w in words for w in ("APT", "AFSK", "SSTV", "VOICE")) else
                    2 if any(w in words for w in ("CW", "SSB", "USB")) else 3, r[0])
        return min((r for r in getattr(self, "radio", {}).get(n, ()) if ch.RANGE[0] <= r[0] <= ch.RANGE[1]), key=rank, default=None)

    @staticmethod
    def when(v):
        p = v["next"]
        if v["el"] > 0:
            return f"sets {day(p[1])}" if p and p[1] else "stays up"
        return f"rises {day(p[0])}" if p and p[0] else "not today"

    def rows(self):
        out = []
        for v in self.listed():
            r = self.best(v["id"])
            out.append((v["name"], f"{v['el']:.0f}° up" if v["el"] > 0 else "below horizon", f"{v['az']:.0f}° {maps.compass(v['az'])}",
                        self.when(v), f"{max(v['next'][2], v['el']):.0f}°" if v["next"] else "", f"{v['far']:,.0f} km", f"{v['high']:,.0f} km",
                        f"{v['speed']:.1f} km/s", "visible now" if v["seen"] else "in sunlight" if v["lit"] else "in shadow",
                        f"{r[0] / 1e6:.3f} {r[1]}" if r else ""))
        return out

    def details(self, key):
        with self.lock:
            v = next((v for v in self.now if v["id"] == key), None)
            more = getattr(self, "coming", {}).get(key, ())
        if v is None:
            return []
        t = time.time()
        out = [("Satellite", v["name"]), ("Belongs to", self.belongs(key)), ("Now", f"{v['el']:.1f}° up, {v['az']:.0f}° {maps.compass(v['az'])}" if v["el"] > 0 else "below the horizon"),
               ("Distance", f"{v['far']:,.0f} km, {'coming closer' if v['rate'] < 0 else 'going away'}"),
               ("Over", f"{v['lat']:.1f}, {v['lon']:.1f}"), ("Altitude", f"{v['high']:,.0f} km"),
               ("Speed", f"{v['speed']:.2f} km/s ({v['speed'] * 3600:,.0f} km/h)"),
               ("Sunlight", "in sunlight, and dark here: look up" if v["seen"] else "in sunlight" if v["lit"] else "in the Earth's shadow")]
        for p in [p for p in more if p[1] is None or p[1] > t][:4]:
            out.append(("Pass", f"{day(p[0]) if p[0] else 'now'} to {day(p[1]) if p[1] else 'later'}, up to {p[2]:.0f}° at {day(p[3])}"))
        for f, mode, text in getattr(self, "radio", {}).get(key, ())[:10]:
            shift = -f * v["rate"] / LIGHT
            hear = "" if ch.RANGE[0] <= f <= ch.RANGE[1] else ", out of this SDR's range"
            out.append((kind(f, mode, text, v["name"]), f"{f / 1e6:.4f} MHz {', '.join(x for x in (mode, text) if x)}{hear}" + (f". Tune {(f + shift) / 1e6:.4f} now" if v["el"] > 0 and not hear else "")))
        return out + [("Orbit", f"{self.loop[v['k']] / 60:.0f} min, tilted {self.tilt[v['k']]:.1f}°"), ("Catalogue number", key), ("Launch", self.launch[v["k"]]),
                      ("Orbit data from", clock(self.stamp) + time.strftime(" %d %b", time.localtime(self.stamp)))]

    def signals(self, key):
        """[(kind, Hz, mode, description, whether this SDR can receive it)] of a satellite, the most useful first."""
        kinds, first = list(KINDS), self.best(key)
        name = next((v["name"] for v in self.listed() if v["id"] == key), "")
        out = [(kind(*r, name), *r, ch.RANGE[0] <= r[0] <= ch.RANGE[1]) for r in getattr(self, "radio", {}).get(key, ())]
        out.sort(key=lambda r: (not r[4], kinds.index(r[0]), r[1:4] != tuple(first or ()), "SUIT" in r[3].upper() or "SOYUZ" in r[3].upper(), r[1]))
        one = {r[0]: r for r in reversed(out)}                  # one of each kind on top, so that a long list still shows them all
        return sorted(out, key=lambda r: one[r[0]] is not r)

    def tuning(self, key, r=None):
        """(Hz now, with Doppler shift, mode) to listen to a satellite, or None. r: one of its signals instead of the easiest."""
        r = r or self.best(key)
        v = next((v for v in self.listed() if v["id"] == key), None)
        if not r or not v:
            return None
        words = r[1].upper()
        mode = "USB" if any(w in words for w in ("CW", "USB", "SSB")) else "LSB" if "LSB" in words else "FM"
        below = 1500 if mode == "USB" and "CW" in words and "SSB" not in words else 0      # so a Morse beacon is a tone, and stays one as it drifts
        return round(r[0] * (1 - (v["rate"] / LIGHT if v["el"] > 0 else 0))) - below, mode

    def drifting(self, key, r=None):
        """The same as (Hz as sent, mode, Hz of drift now): FM can be followed as it drifts, so it needs both."""
        to, r = self.tuning(key, r), r or self.best(key)
        return to and ((*to, None) if to[1] != "FM" else (r[0], "FM", to[0] - r[0]))

    def coming_pass(self, key):
        """(name, rise, set, whether it goes north) of the pass that is on now or comes next. None where it isn't known."""
        v = next((v for v in self.listed() if v["id"] == key), None)
        p = v and v.get("next")
        return (v["name"] if v else "Meteor", p[0] if p and v["el"] <= 0 else None, p[1] if p else None,
                bool(key == self.pick and self.path and np.cos(np.radians(self.path[0][1])) < 0))        # it rises in the south

    def points(self):
        """For the map: what is overhead, and the picked one."""
        up = sorted((v for v in self.listed() if v["el"] > 0 or v["id"] == self.pick), key=lambda v: v["id"] != self.pick)
        return [(v["name"] if n < 40 else "", v["lat"], v["lon"], None, 0, v["id"], v.get("ahead")) for n, v in enumerate(up)]


def coming(*args, **more):
    """The first of upcoming, or None when it isn't known."""
    return next(iter(upcoming(*args, **more)), None)


def upcoming(wanted, place, make=Helper, load=cached, now=None, low=5, hours=26):
    """The passes of some satellites that get as high as low, sorted, without the Satellites tab open. The one that is on now counts too."""
    t, lines, sums = now or time.time(), [], None
    for g in GROUPS[0][1]:
        raw, when, _ = load(g + ".csv", ORBITS.format(g), FRESH)
        if not raw or t - when > IssWatch.OLD:
            continue
        head, *rows = raw.decode("utf-8", "replace").splitlines()
        at = next(csv.reader([head])).index("NORAD_CAT_ID")
        mine = [r for r in rows if len(c := next(csv.reader([r]), [])) > at and c[at] in map(str, wanted)]
        if mine:
            lines, wanted = [head, *(lines[1:]), *mine], [n for n in wanted if not any(next(csv.reader([r]))[at] == str(n) for r in mine)]
    if not lines:
        return []
    try:
        sums = make()
        ids, names = sums.load(["\n".join(lines) + "\n"])[:2]
        out = []
        for k, some in enumerate(sums.passes(list(range(len(names))), np.arange(t - 1200, t + hours * 3600 + 3600, 60.0), place)):
            for rise, end, high, best in some:
                if end and end > t and high >= low:
                    rise = rise or t
                    q = sums.at([k], [rise, best, end, t], place)
                    az = q["az"][0]
                    out.append(dict(id=ids[k], name=names[k], rise=rise, set=end, high=high, best=best, up=rise <= t, rate=float(q["rate"][0][3]), day=not q["dark"][1],
                                    ways=[maps.compass(a) for a in az[:3]], north=bool(np.cos(np.radians(az[0])) < 0)))
        return sorted(out, key=lambda v: v["rise"])
    finally:
        if hasattr(sums, "close"):
            sums.close()


class IssWatch:
    """Knows when the space station passes over, without the Satellites tab open. Works out a day of passes in one go, about once a day."""
    ID, SOON, LOW, OLD = 25544, 600, 10, 7 * 86400         # seconds before it rises; degrees it must reach; age at which its orbit isn't trusted

    def __init__(self, make=Helper, load=cached):
        self.make, self.load, self.passes, self.place, self.until, self.busy = make, load, [], None, 0, False

    def look(self, place, now=None):
        """What to say now: (rises at, text), or None. place: (lat, lon, ...) or None. Starts the sums in the background when they are due."""
        t = now or time.time()
        if place is None:
            return None
        if not self.busy and (t > self.until or self.place is None or maps.distance(self.place, place[:2])[0] > 50):
            self.busy, self.until = True, t + 1800          # try again in half an hour if it doesn't work out
            threading.Thread(target=self.work, args=(tuple(place[:2]), t), daemon=True).start()
        for rise, end, high, best, ways in self.passes:
            if high >= self.LOW and rise - self.SOON <= t < end:
                if t < rise:
                    return rise, f"ISS in {math.ceil((rise - t) / 60)} min: from the {ways[0]}, up to {high:.0f}° in the {ways[1]} at {time.strftime('%H:%M', time.localtime(best))}"
                return rise, f"ISS overhead now: " + (f"highest, {high:.0f}° in the {ways[1]}, at {time.strftime('%H:%M', time.localtime(best))}" if t < best else f"sets in the {ways[2]}") + f", gone at {time.strftime('%H:%M', time.localtime(end))}"
        return None

    def work(self, place, t):
        sums = None
        try:
            raw, when, _ = self.load("stations.csv", ORBITS.format("stations"), FRESH)
            if not raw or t - when > self.OLD:
                return
            rows = raw.decode("utf-8", "replace").splitlines()
            head = next(csv.reader(rows[:1]))
            at = head.index("NORAD_CAT_ID")
            mine = [r for r in rows[1:] if (c := next(csv.reader([r]), [])) and len(c) > at and c[at] == str(self.ID)]
            if not mine:
                return
            sums, out = self.make(), []
            sums.load(["\n".join([rows[0], *mine]) + "\n"])
            for rise, end, high, best in sums.passes([0], np.arange(t - 1200, t + 97200, 60.0), place)[0]:
                if rise and end:
                    ways = [maps.compass(a) for a in sums.at([0], [rise, best, end], place)["az"][0]]
                    out.append((rise, end, high, best, ways))
            self.passes, self.place, self.until = out, place, t + 86400
        except (RuntimeError, ValueError, StopIteration, OSError):
            pass                                            # the banner is an extra. The Satellites tab says what is wrong
        finally:
            if hasattr(sums, "close"):
                sums.close()
            self.busy = False


if __name__ == "__main__":
    serve()
