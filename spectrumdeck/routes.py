"""Where a flight goes. Aircraft don't send it, so the flight's callsign is looked up in a route list kept on this computer.

The list is Virtual Radar Server's standing data (github.com/vradarserver/standing-data, CC0). It is downloaded whole, so nobody
learns which aircraft you hear. Routes change, and hobbyists collect them, so some are missing or out of date."""
import csv
import functools
import io
import os
import re
import sqlite3
import tarfile
import threading
import time
import urllib.request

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


def build(data, to):
    """Turn the downloaded archive into a small database. Returns how many flights it holds. Nothing is unpacked to disk."""
    os.makedirs(os.path.dirname(to), exist_ok=True)
    part = to + ".part"
    if os.path.exists(part):
        os.remove(part)
    db = sqlite3.connect(part)
    try:
        db.execute("create table routes (call text primary key, airports text) without rowid")
        db.execute("create table airports (code text primary key, place text, short text) without rowid")
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
            for m in tar:
                kind = re.search(r"/(routes|airports)/schema-01/.+\.csv$", m.name)
                if not kind or not m.isfile():
                    continue
                rows = csv.DictReader(io.TextIOWrapper(tar.extractfile(m), "utf-8-sig"))
                if kind[1] == "routes":
                    db.executemany("insert or replace into routes values (?, ?)", ((r["Callsign"], r["AirportCodes"]) for r in rows))
                else:
                    db.executemany("insert or replace into airports values (?, ?, ?)",
                                   ((r["Code"], r["Location"] or r["Name"], r["IATA"] or r["ICAO"]) for r in rows))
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


def ends(call):
    """(from, to) as city names, blank when unknown."""
    r = route(call)
    return (r[0][0], r[-1][0]) if len(r) > 1 else ("", "")


class Updater:
    """Downloads the list on its own thread. `note` says how it is going."""

    def __init__(self):
        self.running, self.note, self.fresh = False, "", False

    def go(self, get=download):
        if self.running:
            return
        self.running, self.note = True, "Downloading the flight route list, about 6 MB"
        threading.Thread(target=self.run, args=(get,), daemon=True).start()

    def run(self, get):
        try:
            n = build(get(), path())
            route.cache_clear()
            self.note = f"{n:,} flight routes saved. They now work without internet"
        except (OSError, tarfile.TarError, sqlite3.Error, KeyError, ValueError, EOFError) as e:
            self.note = f"No new route list: {getattr(e, 'reason', None) or e}"
        self.running, self.fresh = False, True

    @staticmethod
    def age():
        """Days since the list was saved, or None."""
        return (time.time() - os.path.getmtime(path())) / 86400 if os.path.exists(path()) else None
