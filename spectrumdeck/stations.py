"""Ordinary radio stations that also send on the internet. The directory is radio-browser.info, which is free for any app to use.
FFmpeg turns each stream into sound."""
import json
import re
import shutil
import subprocess
import threading
import time
import urllib.parse
import urllib.request

import numpy as np

from . import __version__, system
from .signals import Source
from .world import BLOCK, RATE, words

SERVERS = ("all.api.radio-browser.info", "de1.api.radio-browser.info", "fi1.api.radio-browser.info")
AGENT = f"SpectrumDeck/{__version__}"
LIMIT = 300
PLACES = {"Popular everywhere": "", "Australia": "AU", "New Zealand": "NZ", "Argentina": "AR", "Austria": "AT", "Belgium": "BE", "Brazil": "BR", "Canada": "CA",
          "Chile": "CL", "China": "CN", "Colombia": "CO", "Croatia": "HR", "Czechia": "CZ", "Denmark": "DK", "Finland": "FI", "France": "FR", "Germany": "DE",
          "Greece": "GR", "Hungary": "HU", "India": "IN", "Indonesia": "ID", "Ireland": "IE", "Italy": "IT", "Japan": "JP", "Mexico": "MX", "Netherlands": "NL",
          "Norway": "NO", "Philippines": "PH", "Poland": "PL", "Portugal": "PT", "Romania": "RO", "South Africa": "ZA", "Spain": "ES", "Sweden": "SE",
          "Switzerland": "CH", "Turkey": "TR", "Ukraine": "UA", "United Kingdom": "GB", "United States": "US"}
NAMES = {code: name for name, code in PLACES.items() if code}


def ask(path, **what):
    """An answer from the directory. Its servers are run by volunteers, so the next one is tried if one is down."""
    last = OSError("no answer")
    for host in SERVERS:
        req = urllib.request.Request(f"https://{host}/json/{path}" + ("?" + urllib.parse.urlencode(what) if what else ""), headers={"User-Agent": AGENT})
        try:
            with urllib.request.urlopen(req, timeout=12) as r:
                return json.loads(r.read(20_000_000))
        except (OSError, ValueError) as e:
            last = e
    raise OSError(getattr(last, "reason", None) or last)


def read(found):
    """The directory's answer as [{"id", "name", "url", "country", "genre", "sound", "plays", "home", "lat", "lon"}]."""
    out, seen = [], set()
    for v in found if isinstance(found, list) else ():
        url = str(v.get("url_resolved") or v.get("url") or "")
        if not re.match(r"https?://[^\s]+$", url) or not v.get("stationuuid") or url in seen:
            continue
        name = words(v.get("name"), 70)
        if not name:
            continue
        seen.add(url)
        s = {"id": str(v["stationuuid"]), "name": name, "url": url, "code": str(v.get("countrycode") or "").upper(), "country": NAMES.get(v.get("countrycode")) or words(v.get("country"), 24),
             "state": words(v.get("state"), 40), "genre": ", ".join(words(t, 20) for t in str(v.get("tags") or "").split(",")[:2] if t.strip()),
             "sound": " ".join(x for x in (words(v.get("codec"), 10).replace("UNKNOWN", ""), f"{v['bitrate']} kbit/s" if v.get("bitrate") else "") if x),
             "language": words(v.get("language"), 40), "plays": int(v.get("clickcount") or 0), "home": words(v.get("homepage"), 120)}
        a, o = v.get("geo_lat"), v.get("geo_long")
        if isinstance(a, (int, float)) and isinstance(o, (int, float)) and abs(a) <= 90 and abs(o) <= 180:
            s["lat"], s["lon"] = a, o
        out.append(s)
    return out


class Stations(Source):
    columns = ("Station", "Country", "Genre", "Sound", "Plays today")

    def __init__(self):
        super().__init__()
        self.all, self.want, self.state, self.title = [], None, "", ""
        self.shown_for, self.looking, self.proc = None, False, None
        self.wake, self.play, self.last = threading.Event(), lambda x: None, np.zeros(BLOCK)

    def keys(self):
        return [s["id"] for s in self.all]

    def rows(self):
        return [(s["name"], s["country"], s["genre"], s["sound"], str(s["plays"])) for s in self.all]

    def codes(self):
        """{station: country code}, for the flags."""
        return {s["id"]: s.get("code", "") for s in self.all}

    def points(self):
        return [("", s["lat"], s["lon"], None, 0, s["id"], None) for s in self.all if "lat" in s]

    def one(self, key):
        return next((s for s in self.all if s["id"] == key), None)

    def details(self, key):
        s = self.one(key)
        return [] if not s else [("Station", s["name"]), ("Playing", self.title if self.want and self.want["id"] == key else ""), ("Country", s["country"]), ("State", s["state"]),
                                 ("Language", s["language"]), ("Genre", s["genre"]), ("Sound", s["sound"]), ("Plays today", str(s["plays"])), ("Website", s["home"])]

    def search(self, place="", name=""):
        """Fill the table, on another thread: the stations of a country, or the ones with a name."""
        self.shown_for = ask_for = (place, name)
        self.note = f"Looking for {name}" if name else "Getting the stations"

        def run():
            what = {"limit": LIMIT, "hidebroken": "true", "order": "clickcount", "reverse": "true"}
            what.update({"name": name} if name else {"countrycode": PLACES[place]} if PLACES.get(place) else {})
            try:
                got, note = read(ask("stations/search", **what)), ""
            except OSError as e:
                got, note = [], f"The directory of stations doesn't answer: {e}"
            if self.shown_for == ask_for:                       # you may have asked for others since
                self.all = got
                self.note = note or (f"{len(got)} stations. Double-click one to listen" if got else f"No station found for {name or place}")
                self.changed += 1
        threading.Thread(target=run, daemon=True, name="stations").start()

    def listen(self, key):
        self.want = self.one(key) if key else None
        self.hang_up()
        self.wake.set()

    @property
    def now(self):
        s = self.want
        return s["id"] if s else None

    def leave(self):
        self.listen(None)

    def stop(self):
        super().stop()
        self.want = None
        self.hang_up()
        self.wake.set()

    def hang_up(self):
        p = self.proc
        if p and p.poll() is None:
            p.kill()

    # ---- the thread ----
    def run(self):
        halt = self.halt
        if not shutil.which("ffmpeg"):
            raise OSError("this needs FFmpeg. Install it with: " + system.get("ffmpeg"))
        while not halt.is_set():
            self.wake.wait(0.5)
            self.wake.clear()
            s = self.want
            if s and not halt.is_set():
                self.air(s, halt)
        self.state = ""

    @staticmethod
    def command(url):
        """Only network streams: a playlist from the internet must not open files on this computer."""
        return ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "verbose", "-user_agent", AGENT, "-protocol_whitelist", "http,https,tcp,tls,crypto,hls",
                "-rw_timeout", "15000000", "-i", url, "-vn", "-f", "s16le", "-ac", "1", "-ar", str(RATE), "-"]

    def titles(self, p, s):
        """What is playing, which FFmpeg writes among its messages. It keeps the last line that says what went wrong."""
        why = ""
        for line in p.stderr:
            line = line.decode("utf-8", "replace").strip()
            m = re.search(r"StreamTitle\s*:\s*(.*)", line)
            if m and self.want is s:
                self.title = words(m[1], 120)
                self.changed += 1
            e = re.search(r"Server returned (.+)|(Connection \w+.*|.*timed out|Failed to resolve.*|Invalid data found.*)$", line)
            if e:
                why = (e[1] or e[2]).rstrip(".")
        p.why = why

    def air(self, s, halt):
        self.state, self.title, self.failed, self.note = "connecting", "", False, f"Connecting to {s['name']}"
        threading.Thread(target=self.count, args=(s["id"],), daemon=True).start()
        p = self.proc = subprocess.Popen(self.command(s["url"]), stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL)
        p.why = ""
        reader = threading.Thread(target=self.titles, args=(p, s), daemon=True)
        reader.start()
        heard = False
        try:
            data = p.stdout.read(RATE * 2)              # a second in hand against a jerky connection
            while data and self.want is s and not halt.is_set():
                if not heard:
                    heard, self.state, self.note = True, "on", f"Listening to {s['name']}"
                x = np.frombuffer(data[:len(data) // 2 * 2], "<i2") / 32768.0
                for i in range(0, len(x), BLOCK):
                    if self.want is not s or halt.is_set():
                        break
                    self.last = x[i:i + BLOCK]
                    self.play(self.last)
                data = p.stdout.read(BLOCK * 2)
        finally:
            if p.poll() is None:
                p.kill()
            p.wait()
            reader.join(2)
            p.stdout.close()
            p.stderr.close()
        self.last = np.zeros(BLOCK)
        if self.want is s and not halt.is_set():        # it ended by itself
            self.want, self.failed = None, True
            self.note = f"{s['name']} stopped sending. Try it again, or another one" if heard else f"{s['name']} can't be played now{': ' + p.why if p.why else ''}. Try another one"
        elif self.want is None:
            self.note = "Double-click a station to listen"
        if self.want is None:
            self.state, self.title = "", ""
        self.changed += 1

    @staticmethod
    def count(key):
        """The directory asks apps to say when a station is played. Its Plays today column comes from that."""
        try:
            ask("url/" + urllib.parse.quote(key, safe=""))
        except OSError:
            pass
