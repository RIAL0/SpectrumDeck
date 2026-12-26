"""More about one aircraft, ship or satellite: a picture and facts, for the Details window.

Australian aircraft are looked up in a list that comes with the app. The rest is asked on the internet, and only while that window
is open, because the site then sees what you are looking at. Nothing is written to disk. Every picture is shown with its maker's name.
  aircraft    CASA's register (offline), adsbdb.com, photo from Airport-Data.com
  ships       Wikidata, picture from Wikimedia Commons
  satellites  SatNOGS DB, then Wikidata and Wikimedia Commons"""
import csv
import gzip
import html
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from . import photo
from .names import registration

HOSTS = {"api.adsbdb.com", "db.satnogs.org", "www.wikidata.org", "commons.wikimedia.org", "upload.wikimedia.org", "thumb.wikimedia.org"}
MOST = 4e6
REGISTER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "airframes.csv.gz")

# What well-known satellites are for, by the start of their name. The first match counts.
PURPOSE = (
    ("ISS", "A laboratory where people have lived since November 2000"), ("CSS", "China's space station, with a crew on board"),
    ("TIANGONG", "China's space station, with a crew on board"), ("SOYUZ", "Carries crews to and from the ISS"), ("PROGRESS", "Carries supplies to the ISS"),
    ("CREW DRAGON", "Carries crews to and from the ISS"), ("DRAGON", "Carries supplies or crews to and from the ISS"), ("CYGNUS", "Carries supplies to the ISS"),
    ("SHENZHOU", "Carries crews to and from China's space station"), ("TIANZHOU", "Carries supplies to China's space station"),
    ("NOAA", "Weather pictures and measurements"), ("METEOR", "Weather pictures and measurements"), ("METOP", "Weather pictures and measurements"),
    ("FENGYUN", "Weather pictures and measurements"), ("HIMAWARI", "Weather pictures of Asia and Australia, every 10 minutes"), ("GOES", "Weather pictures of the Americas"),
    ("SUOMI", "Weather and climate measurements"), ("ELEKTRO", "Weather pictures"), ("ARKTIKA", "Weather pictures of the Arctic"),
    ("GPS", "Navigation: position and time"), ("NAVSTAR", "Navigation: position and time"), ("COSMOS 2", "A Russian government satellite. Many are for navigation"),
    ("GSAT", "Navigation: position and time (Galileo)"), ("BEIDOU", "Navigation: position and time"), ("QZS", "Navigation: helps GPS in Asia and Australia"),
    ("STARLINK", "Internet from low orbit"), ("ONEWEB", "Internet from low orbit"), ("IRIDIUM", "Phone calls and messages from anywhere"),
    ("GLOBALSTAR", "Phone calls and messages"), ("ORBCOMM", "Short messages from machines, ships and trackers"),
    ("HST", "The Hubble space telescope"), ("LANDSAT", "Pictures of the land, for maps and farming"), ("SENTINEL", "Watches the land, sea and air for Europe's Copernicus programme"),
    ("TERRA", "Measures the land, sea and air"), ("AQUA", "Measures water on and above the Earth"),
)


def purpose(name):
    n = str(name).upper()
    return next((text for start, text in PURPOSE if re.match(re.escape(start) + r"(?![A-Z])", n)), "")


def safe(url):
    u = urllib.parse.urlsplit(str(url))
    return u.scheme == "https" and u.hostname in HOSTS and u.port in (None, 443)


def get(url):
    if not safe(url):
        raise OSError("the site answered with an address elsewhere")
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "SpectrumDeck", "Accept": "application/json, image/*"}), timeout=15) as r:
        if not safe(r.geturl()):
            raise OSError("the site sent the app elsewhere")
        data = r.read(int(MOST) + 1)
    if len(data) > MOST:
        raise OSError("the answer is too large")
    return data


def ask(url, **words):
    try:
        return json.loads(get(url + ("?" + urllib.parse.urlencode(words) if words else "")))
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise
    except ValueError:
        raise OSError("the site's answer can't be read") from None


def quietly(do, *what, **words):
    """For an extra that the window can do without."""
    try:
        return do(*what, **words)
    except OSError:
        return None


def plain(v, most=120):
    """One line of text from a site: no HTML, nothing endless."""
    return " ".join(html.unescape(re.sub(r"<[^>]*>", " ", str(v or ""))).split())[:most]


def years(then, now=None):
    """"1998 (28 years)" from a year or a date such as 1998-11-20."""
    m = re.match(r"(\d{4})(?:-(\d\d)-(\d\d))?", str(then or ""))
    if not m or not 1850 < int(m[1]) < 2200:
        return ""
    t = time.localtime(now)
    n = t.tm_year - int(m[1]) - (bool(m[2]) and (t.tm_mon, t.tm_mday) < (int(m[2]), int(m[3])))
    when = f"{int(m[3])} {time.strftime('%B', (2000, int(m[2]), 1, 0, 0, 0, 0, 1, 0))} {m[1]}" if m[2] and not m[0].endswith("-01-01") and 1 <= int(m[2]) <= 12 else m[1]
    return f"{when} ({'less than a year' if n < 1 else 'about 1 year' if n == 1 else f'{n} years'})"


# ---------------------------------------------------------------- aircraft
def airframe(icao):
    """Facts from CASA's register for an Australian aircraft, or []. Read only when asked: it isn't kept in memory."""
    mark = registration(icao)[3:]
    if not mark:
        return []
    try:
        with gzip.open(REGISTER, "rt", encoding="utf-8", newline="") as f:
            r = next((r for r in csv.reader(f) if r[0] == mark), None)
    except (OSError, EOFError):
        return []
    if r is None or len(r) != 9:
        return []
    _, maker, model, year, engines, kind, engine, weight, first = r
    many = {"0": "none", "1": "one"}.get(engines, engines)
    motor = many if engines == "0" else f"{many} {kind.lower()}{'s' * (engines != '1')}" + (f", {engine}" if engine else "")
    return [("Made by", maker), ("Model", model), ("Built", years(year)), ("Engines", motor),
            ("Heaviest take-off", f"{int(weight):,} kg" if weight.isdigit() and int(weight) else ""), ("On Australia's register since", years(first))]


def aircraft(icao):
    facts, out = airframe(icao), {"facts": []}
    if not facts and re.fullmatch(r"[0-9A-F]{6}", icao):
        got = ask(f"https://api.adsbdb.com/v0/aircraft/{icao}")
        a = (got or {}).get("response")
        a = a.get("aircraft") if isinstance(a, dict) else None
        if isinstance(a, dict):
            facts = [("Made by", plain(a.get("manufacturer"))), ("Model", plain(a.get("type"))), ("Registration", plain(a.get("registration"), 12))]
    out["facts"] = facts
    try:
        got = photo.find(icao)
    except Exception as e:                              # the facts are worth showing without it
        out["trouble"] = f"No photo: {getattr(e, 'reason', None) or e}"
        return out
    if got:
        out |= {"image": got["image"], "link": got["link"], "by": f"Photo: {got['by'] or 'photographer not named'}, {photo.NAME}"}
    return out


# ---------------------------------------------------------------- Wikidata and Wikimedia Commons
WIKI = "https://www.wikidata.org/w/api.php"
WANTED = {"P31": "kinds", "P176": "maker", "P137": "operator"}         # what these say is another item, so its name is looked up too


def wikidata(prop, number):
    """Facts of the first item with this number, as text, or {}. Through the site's search: its query service is often overloaded."""
    if not re.fullmatch(r"\d{1,9}", str(number)):
        return {}
    got = ask(WIKI, action="query", list="search", srsearch=f"haswbstatement:{prop}={number}", srlimit=1, format="json")
    try:
        q = got["query"]["search"][0]["title"]
        item = ask(WIKI, action="wbgetentities", ids=q, props="claims|descriptions", languages="en", format="json")["entities"][q]
    except (TypeError, KeyError, IndexError):
        return {}

    def said(p):
        out = [c.get("mainsnak", {}).get("datavalue", {}).get("value") for c in item.get("claims", {}).get(p, ()) if c.get("rank") != "deprecated"]
        return [v for v in out if v]

    def one(p, key):
        return next((str(v[key]) for v in said(p) if isinstance(v, dict) and v.get(key)), "")
    out = {"text": plain(item.get("descriptions", {}).get("en", {}).get("value")), "image": next((v for v in said("P18") if isinstance(v, str)), ""),
           "launch": one("P619", "time").lstrip("+") or one("P729", "time").lstrip("+") or one("P571", "time").lstrip("+"), "length": one("P2043", "amount").lstrip("+")}
    ids = {p: [v["id"] for v in said(p)[:3] if isinstance(v, dict) and re.fullmatch(r"Q\d+", str(v.get("id")))] for p in WANTED}
    names = {}
    if any(ids.values()):
        got = quietly(ask, WIKI, action="wbgetentities", ids="|".join(dict.fromkeys(x for v in ids.values() for x in v)), props="labels", languages="en", format="json")
        names = {k: plain(v.get("labels", {}).get("en", {}).get("value"), 60) for k, v in ((got or {}).get("entities") or {}).items()}
    return out | {word: ", ".join(names[x] for x in ids[p] if names.get(x)) for p, word in WANTED.items()}


def commons(name):
    """{"image", "by", "link"} of a picture that Wikidata names, with its maker and licence. {} when it can't be shown."""
    got = ask("https://commons.wikimedia.org/w/api.php", action="query", format="json", titles="File:" + name, prop="imageinfo", iiprop="url|extmetadata",
              iiextmetadatafilter="Artist|LicenseShortName", iiurlwidth=500)
    try:
        info = next(iter(got["query"]["pages"].values()))["imageinfo"][0]
        said = info.get("extmetadata") or {}
        image = get(info["thumburl"])
    except (TypeError, KeyError, IndexError, StopIteration, AttributeError):
        return {}
    who, licence = (plain((said.get(k) or {}).get("value"), 80) for k in ("Artist", "LicenseShortName"))
    link = str(info.get("descriptionurl") or "")
    return {"image": image, "by": f"Picture: {who or 'maker not named'}, {licence or 'licence on its page'}, Wikimedia Commons", "link": link if safe(link) else ""}


def ship(mmsi, imo=""):
    w = {}
    for prop, number in (("P458", imo), ("P587", mmsi)):       # the IMO number stays with the hull for life. An MMSI moves on
        if number and not w:
            w = wikidata(prop, number)
    if not w:
        return {"facts": [], "trouble": "The open databases have nothing on this vessel. They cover mostly larger ships."}
    length = re.fullmatch(r"\d+(\.\d+)?", w["length"])
    out = {"facts": [("Kind of ship", w["kinds"]), ("In service since", years(w["launch"])), ("Made by", w["maker"]), ("Run by", w["operator"]), ("Length", f"{float(length[0]):.0f} m" if length else "")]}
    return out | ((quietly(commons, w["image"]) or {}) if w["image"] else {})


def satellite(number, name=""):
    got = ask("https://db.satnogs.org/api/satellites/", norad_cat_id=number, format="json") if re.fullmatch(r"\d{1,9}", str(number)) else None
    s = got[0] if isinstance(got, list) and got and isinstance(got[0], dict) else {}
    also = plain(s.get("names"))
    out, w = {"facts": []}, {}
    if s.get("image"):
        try:
            out |= {"image": get("https://db.satnogs.org/media/" + urllib.parse.quote(str(s["image"]))), "by": "Picture: SatNOGS DB, CC BY-SA 4.0",
                    "link": f"https://db.satnogs.org/satellite/{plain(s.get('sat_id'), 40)}"}
        except OSError:
            pass
    what = purpose(name)
    if "image" not in out or not what:
        w = quietly(wikidata, "P377", number) or {}     # SatNOGS already answered, so this is an extra
        if "image" not in out and w.get("image"):
            out |= quietly(commons, w["image"]) or {}
    said = w.get("text", "")
    out["facts"] = [("Purpose", what or said[:1].upper() + said[1:]), ("Also called", also), ("In orbit since", years(s.get("launched") or w.get("launch"))),
                    ("State", plain(s.get("status"), 30)), ("Made by", w.get("maker", "")), ("Run by", w.get("operator", "") or ("" if s.get("operator") in (None, "None") else plain(s["operator"])))]
    return out


# Galileo's own number of a satellite (E01) and the name it was built with (GSAT0210), from Wikipedia's list. The orbit data has only the second
GALILEO = {1: 210, 2: 211, 3: 212, 4: 213, 5: 214, 6: 227, 7: 207, 8: 208, 9: 209, 10: 224, 11: 101, 12: 102, 13: 220, 14: 202, 15: 221, 16: 232, 18: 201, 19: 103,
           21: 215, 23: 226, 25: 216, 26: 203, 27: 217, 28: 233, 29: 225, 30: 206, 31: 218, 32: 234, 33: 222, 34: 223, 36: 219}


def which(system, n, rows):
    """The row of CelesTrak's navigation list for a satellite as the GPS receiver numbers it, or None. GLONASS and NavIC numbers aren't in there."""
    if system == "GPS":
        mark = f"PRN {n:02d})" if n <= 32 else f"PRN {n + 87 if n < 65 else n})"
    elif system == "QZSS":
        mark = f"PRN {n + 192 if n < 100 else n})"
    elif system == "BeiDou":
        mark = f"(C{n:02d})"
    elif system == "Galileo" and n in GALILEO:
        mark = f"GSAT{GALILEO[n]:04d} "
    else:
        return None
    return next((r for r in rows if mark in r["OBJECT_NAME"] + " "), None)


def navigator(system, n):
    """One of the satellites in the GPS tab."""
    from . import sats
    text, _, wrong = sats.cached("gnss.csv", sats.ORBITS.format("gnss"), 30 * 86400)        # only for the names
    row = which(system, n, list(csv.DictReader(text.decode("utf-8", "replace").splitlines()))) if text else None
    helper = system == "GPS" and n > 32
    does = "Sends corrections that make GPS more exact" if helper else purpose("GPS")
    if row is None:
        return {"facts": [("Purpose", does), ("Which one", "Its number doesn't say which satellite it is" if text else wrong)]}
    out = quietly(satellite, row["NORAD_CAT_ID"], row["OBJECT_NAME"]) or {"facts": []}
    kept = [(k, v) for k, v in out["facts"] if k not in ("Purpose", "Also called", "In orbit since")]
    out["facts"] = [("Purpose", does), ("Satellite", " ".join(row["OBJECT_NAME"].split())), ("Launched", years(row["OBJECT_ID"][:4])), *kept, ("Catalogue number", row["NORAD_CAT_ID"])]
    return out


class Asker:
    """Looks one thing up in the background, so that the window stays quick."""

    KEPT = {}                               # what was looked up since the app started, so that nothing is asked twice

    def __init__(self, do, *what):
        self.key = do.__name__, *what
        self.got = self.KEPT.get(self.key, {})
        self.done = bool(self.got)
        if self.done:
            return
        threading.Thread(target=self.run, args=(do, what), daemon=True).start()

    def run(self, do, what):
        try:
            self.got = do(*what)
            if not self.got.get("trouble"):
                while len(self.KEPT) >= 40:
                    self.KEPT.pop(next(iter(self.KEPT)), None)
                self.KEPT[self.key] = self.got
        except urllib.error.HTTPError as e:
            self.got = {"trouble": "The site is busy. Try again in a minute." if e.code == 429 else f"The site answered with error {e.code}."}
        except Exception as e:                          # no internet, or an answer that makes no sense
            self.got = {"trouble": f"Nothing could be looked up: {getattr(e, 'reason', None) or e}"}
        self.done = True
