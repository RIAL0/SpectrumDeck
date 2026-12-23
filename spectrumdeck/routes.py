"""Where a flight goes. Aircraft don't send it, so the flight's callsign is looked up in a route list kept on this computer.

The list is Virtual Radar Server's standing data (github.com/vradarserver/standing-data, CC0). It is downloaded whole, so nobody
learns which aircraft you hear. Routes change, and hobbyists collect them, so some are missing or out of date."""
import csv
import functools
import io
import math
import os
import re
import sqlite3
import tarfile
import threading
import time
import urllib.request

from . import logos, maps

URL = "https://codeload.github.com/vradarserver/standing-data/tar.gz/refs/heads/main"
FOLDER = os.path.join(os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share"), "spectrumdeck-routes")
MOST = 60e6                 # the download is about 6 MB. Anything far larger is not the route list


def path():
    return os.path.join(FOLDER, "routes.db")


def download():
    req = urllib.request.Request(URL, headers={"User-Agent": "SpectrumDeck"})
    with urllib.request.urlopen(req, timeout=40) as r:
        data = r.read(int(MOST) + 1)
    if len(data) > MOST:
        raise OSError("the download is far larger than expected")
    return data


def degrees(text):
    try:
        v = float(text)
        return v if abs(v) <= 180 else None
    except (TypeError, ValueError):
        return None


def build(data, to):
    """Turn the downloaded archive into a small database. Returns how many flights it holds. Nothing is unpacked to disk."""
    os.makedirs(os.path.dirname(to), exist_ok=True)
    part = to + ".part"
    if os.path.exists(part):
        os.remove(part)
    db = sqlite3.connect(part)
    try:
        db.execute("create table routes (call text primary key, airports text) without rowid")
        db.execute("create table airports (code text primary key, place text, short text, lat real, lon real) without rowid")
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
            for m in tar:
                kind = re.search(r"/(routes|airports)/schema-01/.+\.csv$", m.name)
                if not kind or not m.isfile():
                    continue
                rows = csv.DictReader(io.TextIOWrapper(tar.extractfile(m), "utf-8-sig"))
                if kind[1] == "routes":
                    db.executemany("insert or replace into routes values (?, ?)", ((r["Callsign"], r["AirportCodes"]) for r in rows))
                else:
                    db.executemany("insert or replace into airports values (?, ?, ?, ?, ?)",
                                   ((r["Code"], r["Location"] or r["Name"], r["IATA"] or r["ICAO"], degrees(r.get("Latitude")), degrees(r.get("Longitude"))) for r in rows))
        n = db.execute("select count(*) from routes").fetchone()[0]
        if not n or not db.execute("select count(*) from airports").fetchone()[0]:
            raise OSError("the route list has changed its layout")
        db.commit()
    except BaseException:
        db.close()
        os.remove(part)
        raise
    db.close()
    os.replace(part, to)
    return n


def plain(call):
    """A callsign as the list writes it: without leading zeros. Blank if it isn't an airline flight."""
    m = re.fullmatch(r"([A-Z]{3})0*(\d{1,4}[A-Z]{0,2})", (call or "").strip())
    return m[1] + m[2] if m else ""


@functools.lru_cache(4096)
def route(call):
    """[(city, airport code)] in the order flown, or [] when unknown."""
    key = plain(call)
    if not key or not os.path.exists(path()):
        return []
    try:
        db = sqlite3.connect(f"file:{path()}?mode=ro", uri=True)
        try:
            got = db.execute("select airports from routes where call = ?", (key,)).fetchone()
            if not got:
                return []
            return [db.execute("select place, short from airports where code = ?", (c,)).fetchone() or (c, c) for c in got[0].split("-") if c]
        finally:
            db.close()
    except sqlite3.Error:
        return []


def spots(call):
    """[(city, airport code, lat, lon)] in the order flown. None when the saved list is from before it held positions."""
    key = plain(call)
    if not key or not os.path.exists(path()):
        return []
    try:
        db = sqlite3.connect(f"file:{path()}?mode=ro", uri=True)
        try:
            if "lat" not in [r[1] for r in db.execute("pragma table_info(airports)")]:
                return None
            got = db.execute("select airports from routes where call = ?", (key,)).fetchone()
            out = [db.execute("select place, short, lat, lon from airports where code = ?", (c,)).fetchone() for c in (got[0].split("-") if got else ()) if c]
        finally:
            db.close()
    except sqlite3.Error:
        return []
    return [a for a in out if a and None not in a[2:]] if len(out) > 1 and out[0] and out[-1] else []


def arc(a, b):
    """The shortest way over the ground from a to b as [(lat, lon)], both ends included."""
    km = maps.distance(a, b)[0]
    n, way = max(2, min(64, round(km / 100))), km / 6371
    if km < 1:
        return [a[:2], b[:2]]
    p = [(math.cos(math.radians(t)) * math.cos(math.radians(g)), math.cos(math.radians(t)) * math.sin(math.radians(g)), math.sin(math.radians(t))) for t, g in (a[:2], b[:2])]
    out = []
    for k in range(n + 1):
        u, v = math.sin((1 - k / n) * way), math.sin(k / n * way)
        x, y, z = (u * p[0][i] + v * p[1][i] for i in range(3))
        out.append((math.degrees(math.atan2(z, math.hypot(x, y))), math.degrees(math.atan2(y, x))))
    return out


def joined(places):
    """The same places with longitudes that run on past 180, so that a line over the Pacific stays in one piece."""
    out = []
    for lat, lon in places:
        while out and lon - out[-1][1] > 180:
            lon -= 360
        while out and lon - out[-1][1] < -180:
            lon += 360
        out.append((lat, lon))
    return out


def trip(stops, now=None):
    """The way through the stops [(lat, lon)] with the aircraft at `now` on it: its points, where the stops are among them, how many are behind the aircraft, the whole
    distance and what is left in km, and the leg it is on. Behind is None when there is no position, or one too far off to belong."""
    legs = [maps.distance(a, b)[0] for a, b in zip(stops, stops[1:])]
    at = None
    if now:
        round_ = [maps.distance(a, now)[0] + maps.distance(now, b)[0] - km for a, b, km in zip(stops, stops[1:], legs)]
        k = min(range(len(legs)), key=lambda i: round_[i])
        if round_[k] < 150 + 0.25 * legs[k]:
            at = k
    line, behind, left, marks = [], None, None, []
    for k, (a, b) in enumerate(zip(stops, stops[1:])):
        marks.append(len(line))
        if k == at:
            line += arc(a, now)
            behind = len(line) - 1
            line += arc(now, b)[1:]
            left = maps.distance(now, b)[0] + sum(legs[k + 1:])
        else:
            line += arc(a, b)
    return {"line": joined(line), "stops": [*marks, len(line) - 1], "behind": behind, "km": sum(legs), "left": left, "leg": at}


NEAR = 250                  # km from an airport that count as arriving or just left


def phase(stops, t, now, climb=None):
    """("arriving" | "left" | "passing", which stop, km to it) for an aircraft on its way, or None. Over a short flight, where it is near
    both ends, climbing or descending decides."""
    if t["leg"] is None:
        return None
    a, b = t["leg"], t["leg"] + 1
    gone, left = (maps.distance(now, stops[k])[0] for k in (a, b))
    if min(gone, left) > NEAR:
        return "passing", b, left
    going_up = climb > 0 if max(gone, left) <= NEAR and climb and abs(climb) >= 400 else gone < left
    return ("left", a, gone) if going_up else ("arriving", b, left)


def ends(call):
    """(from, to) as city names, blank when unknown."""
    r = route(call)
    return (r[0][0], r[-1][0]) if len(r) > 1 else ("", "")


class Updater:
    """Downloads the list, and the airline logos, on its own thread. `note` says how it is going."""

    def __init__(self):
        self.running, self.note, self.fresh = False, "", False

    def go(self, get=download, art=logos.download):
        if self.running:
            return
        self.running, self.note = True, "Downloading the flight route list and airline logos, about 9 MB"
        threading.Thread(target=self.run, args=(get, art), daemon=True).start()

    def run(self, get, art=None):
        try:
            n = build(get(), path())
            route.cache_clear()
            self.note = f"{n:,} flight routes saved for use without internet"
        except (OSError, tarfile.TarError, sqlite3.Error, KeyError, ValueError, EOFError) as e:
            self.note = f"No new route list: {getattr(e, 'reason', None) or e}"
        if art:
            try:
                self.note += f", and {logos.build(art(), logos.path())} airline logos" if not self.note.startswith("No new") else f". {logos.build(art(), logos.path())} airline logos saved"
            except (OSError, tarfile.TarError, KeyError, TypeError, ValueError, EOFError) as e:
                self.note += f". No new airline logos: {getattr(e, 'reason', None) or e}"
        self.running, self.fresh = False, True

    @staticmethod
    def age():
        """Days since the list was saved, or None."""
        return (time.time() - os.path.getmtime(path())) / 86400 if os.path.exists(path()) else None
