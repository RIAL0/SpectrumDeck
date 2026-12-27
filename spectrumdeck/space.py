"""The sun, the weather and what they do to radio. No windows here.

Solar numbers come from NOAA's Space Weather Prediction Center and are the same for the whole world. Weather comes from Open-Meteo, which is
only ever asked about a city from the list below, never about where you are. Both are asked at most every half hour, and only while a page
or an alert needs them."""
import json
import math
import threading
import time

import numpy as np

from . import devices, maps, sats

NOAA = "https://services.swpc.noaa.gov/"
SUN = {"days": "text/daily-solar-indices.txt", "kp": "products/noaa-planetary-k-index-forecast.json", "wind": "products/summary/solar-wind-speed.json",
       "xray": "json/goes/primary/xray-flares-latest.json"}
WEATHER = ("https://api.open-meteo.com/v1/forecast?latitude={}&longitude={}&current=temperature_2m,relative_humidity_2m,pressure_msl,precipitation,"
           "weather_code,cloud_cover,wind_speed_10m,wind_gusts_10m,wind_direction_10m,is_day&hourly=temperature_1000hPa,temperature_975hPa,"
           "temperature_950hPa,temperature_925hPa,temperature_900hPa,pressure_msl,weather_code&past_hours=3&forecast_hours=4&timezone=GMT")
FRESH, OLD = 1800, 12 * 3600            # seconds between questions; age at which an answer is no longer used


def device():
    """What to call this computer in advice about the weather."""
    return "The uConsole" if devices.board() else "The computer"


CITIES = {
    "Australia": (("Sydney", -33.87, 151.21), ("Melbourne", -37.81, 144.96), ("Brisbane", -27.47, 153.03), ("Perth", -31.95, 115.86), ("Adelaide", -34.93, 138.60),
                  ("Hobart", -42.88, 147.33), ("Darwin", -12.46, 130.85), ("Canberra", -35.28, 149.13), ("Cairns", -16.92, 145.77), ("Townsville", -19.26, 146.82),
                  ("Rockhampton", -23.38, 150.51), ("Newcastle", -32.93, 151.78), ("Dubbo", -32.24, 148.60), ("Broken Hill", -31.95, 141.45), ("Mildura", -34.19, 142.16),
                  ("Bendigo", -36.76, 144.28), ("Albury", -36.07, 146.91), ("Mount Gambier", -37.83, 140.78), ("Launceston", -41.43, 147.14), ("Alice Springs", -23.70, 133.88),
                  ("Mount Isa", -20.73, 139.49), ("Kalgoorlie", -30.75, 121.47), ("Broome", -17.96, 122.24), ("Geraldton", -28.77, 114.61), ("Port Augusta", -32.49, 137.77)),
    "New Zealand and Pacific": (("Auckland", -36.85, 174.76), ("Wellington", -41.29, 174.78), ("Christchurch", -43.53, 172.64), ("Suva", -18.14, 178.44),
                                ("Port Moresby", -9.44, 147.18), ("Honolulu", 21.31, -157.86)),
    "Asia": (("Tokyo", 35.68, 139.69), ("Seoul", 37.57, 126.98), ("Beijing", 39.90, 116.40), ("Hong Kong", 22.32, 114.17), ("Manila", 14.60, 120.98),
             ("Singapore", 1.35, 103.82), ("Jakarta", -6.21, 106.85), ("Bangkok", 13.76, 100.50), ("Delhi", 28.61, 77.21), ("Mumbai", 19.08, 72.88), ("Dubai", 25.20, 55.27)),
    "Europe": (("London", 51.51, -0.13), ("Lisbon", 38.72, -9.14), ("Madrid", 40.42, -3.70), ("Paris", 48.86, 2.35), ("Berlin", 52.52, 13.41), ("Rome", 41.90, 12.50),
               ("Athens", 37.98, 23.73), ("Warsaw", 52.23, 21.01), ("Stockholm", 59.33, 18.07), ("Moscow", 55.76, 37.62), ("Istanbul", 41.01, 28.98)),
    "Americas": (("New York", 40.71, -74.01), ("Chicago", 41.88, -87.63), ("Denver", 39.74, -104.99), ("Los Angeles", 34.05, -118.24), ("Vancouver", 49.28, -123.12),
                 ("Toronto", 43.65, -79.38), ("Mexico City", 19.43, -99.13), ("Bogota", 4.71, -74.07), ("Lima", -12.05, -77.04), ("Sao Paulo", -23.55, -46.63),
                 ("Buenos Aires", -34.60, -58.38), ("Santiago", -33.45, -70.67)),
    "Africa": (("Cairo", 30.04, 31.24), ("Casablanca", 33.57, -7.59), ("Lagos", 6.52, 3.38), ("Nairobi", -1.29, 36.82), ("Johannesburg", -26.20, 28.05), ("Cape Town", -33.92, 18.42)),
}
TOWARDS = {"Australia": (-25.0, 134.0), "Asia": (30.0, 115.0), "Europe": (50.0, 10.0), "Americas": (35.0, -95.0), "Africa": (5.0, 20.0)}
BANDS = (("80 m", 3.6, "LSB", "Nearby, after dark"), ("40 m", 7.1, "LSB", "The country, the world at night"), ("30 m", 10.12, "CW", "Morse and data"),
         ("20 m", 14.2, "USB", "The world, by day"), ("17 m", 18.12, "USB", "Far away, by day"), ("15 m", 21.2, "USB", "Far away, by day"),
         ("12 m", 24.95, "USB", "Around midday"), ("10 m", 28.5, "USB", "With an active sun"))


def nearest(place):
    """(name, lat, lon) of the listed city closest to a place."""
    return min((c for some in CITIES.values() for c in some), key=lambda c: maps.distance(place[:2], c[1:])[0])


def city(name):
    return next((c for some in CITIES.values() for c in some if c[0] == name), None)


# ---------------------------------------------------------------- reading what the servers send
def stamp(text):
    """Seconds since 1970 of a time in UTC, such as 2026-12-26T19:00:00Z."""
    import calendar
    return calendar.timegm(time.strptime(text.rstrip("Z")[:16], "%Y-%m-%dT%H:%M"))


def read_days(raw):
    """[(date, flux, sunspots, C, M and X flares)] of the last 30 days."""
    out = []
    for line in raw.decode("ascii", "replace").splitlines():
        c = line.split()
        if len(c) >= 13 and c[0].isdigit() and len(c[0]) == 4:
            try:
                out.append(("-".join(c[:3]), int(c[3]), int(c[4]), int(c[9]), int(c[10]), int(c[11])))
            except ValueError:
                pass
    return out


def read_kp(raw):
    """[(time, Kp, is it a forecast)], three hours each."""
    out = []
    for v in json.loads(raw):
        try:
            out.append((stamp(v["time_tag"]), float(v["kp"]), v.get("observed") == "predicted"))
        except (KeyError, TypeError, ValueError, AttributeError):
            pass
    return out


def flare(cls):
    """Strength of a flare class as watts per square metre: M2.5 is 2.5e-5."""
    try:
        return {"A": 1e-8, "B": 1e-7, "C": 1e-6, "M": 1e-5, "X": 1e-4}[cls[0]] * float(cls[1:])
    except (KeyError, IndexError, ValueError, TypeError):
        return 0.0


def read_sun(got):
    """got: {name: bytes or None}. A part that is missing or odd is left out, and the rest still shows."""
    out = {}
    for name, how in (("days", read_days), ("kp", read_kp), ("wind", lambda r: float(json.loads(r)[-1]["proton_speed"])), ("xray", lambda r: json.loads(r)[-1])):
        try:
            v = how(got[name]) if got.get(name) else None
        except (ValueError, KeyError, IndexError, TypeError):
            v = None
        if v:
            out[name] = v
    now = time.time()
    if "days" in out:
        out["flux"], out["spots"] = next((d[1] for d in reversed(out["days"]) if d[1] > 0), None), out["days"][-1][2]
    past = [k for k in out.get("kp", ()) if k[0] <= now]
    if past:
        out["kp_now"] = past[-1][1]
        out["kp_next"] = max((k[1] for k in out["kp"] if now < k[0] < now + 86400), default=None)
    if "xray" in out:
        out["flare"] = str(out["xray"].get("current_class") or "")
        try:
            out["peak"], out["peak_at"] = str(out["xray"]["max_class"]), stamp(out["xray"]["max_time"])
        except (KeyError, TypeError, ValueError, AttributeError):
            pass
    return out


CODES = ((0, 0, "Clear"), (1, 2, "Partly cloudy"), (3, 3, "Overcast"), (45, 48, "Fog"), (51, 57, "Drizzle"), (61, 67, "Rain"), (71, 77, "Snow"), (80, 82, "Showers"),
         (85, 86, "Snow showers"), (95, 99, "Thunderstorm"))


def read_weather(raw):
    d = json.loads(raw)
    c, h = d["current"], d["hourly"]
    now = stamp(c["time"])
    hours = [stamp(t) for t in h["time"]]
    k = min(range(len(hours)), key=lambda i: abs(hours[i] - now))
    air = [h[f"temperature_{p}hPa"][k] for p in (1000, 975, 950, 925, 900)]
    ups = [b - a for a, b in zip(air, air[1:]) if a is not None and b is not None]
    before = h["pressure_msl"][max(0, k - 3)]
    codes = [x for x in h["weather_code"][k:k + 4] if x is not None]
    return dict(at=now, temp=c["temperature_2m"], damp=c["relative_humidity_2m"], press=c["pressure_msl"], rain=c["precipitation"], code=c["weather_code"],
                cloud=c["cloud_cover"], wind=c["wind_speed_10m"], gust=c["wind_gusts_10m"], way=maps.compass(c["wind_direction_10m"]), day=bool(c["is_day"]),
                words=next((w for a, b, w in CODES if a <= c["weather_code"] <= b), ""), lid=max(ups, default=-9.0),       # degrees warmer, one layer up
                trend=c["pressure_msl"] - before if before is not None else 0.0, storm=c["weather_code"] >= 95, storm_soon=any(x >= 95 for x in codes))


def ducting(w):
    """Warm air on top of cooler air carries VHF and UHF further."""
    return w["lid"] >= 1.5 or w["lid"] >= 0.4 and w["press"] >= 1016


def stormy(sun):
    return bool(sun) and ((sun.get("kp_now") or 0) >= 5 or flare(sun.get("flare", "")) >= 1e-5)


def for_channel(w, mhz, sat=False, sun=None):
    """(words, 1 good, 0 as usual or -1 poor): the weather w for one frequency, as the Weather page has it. sat: it comes from a satellite."""
    if mhz < 30:
        if w["storm"] or w["storm_soon"]:
            return "Poor, lightning noise", -1
        return ("Poor, the sun is stormy", -1) if stormy(sun) else ("Good, no lightning near", 1)
    if w["storm"]:
        return "Storm, unplug antenna", -1
    if w["storm_soon"]:
        return "Storms on the way", -1
    if sat:
        return ("Fine, but it's raining", 0) if w["rain"] >= 1 else ("Fine, but windy", 0) if w["gust"] >= 45 else ("Good, dry and calm", 1)
    if mhz > 2000 and w["rain"] >= 4:
        return "Weaker, heavy rain", -1
    if ducting(w):
        return "Good, reaches further", 1
    if w["press"] >= 1022 and w["wind"] < 20:
        return "Good, a bit further", 1
    return "Usual distances", 0


def verdict(w, sun=None):
    """(good for now, not good for now): [(what, why)], from the weather w and, when known, the sun."""
    good, bad = [], []
    ducts = ducting(w)
    if w["storm"] or w["storm_soon"]:
        bad.append(("Any antenna outside", "Thunderstorms now. Unplug it and stay inside" if w["storm"] else "Thunderstorms in the next hours. Unplug it before they come"))
        bad.append(("Shortwave and AM radio", "Lightning crackles through them, even from far away"))
    elif not stormy(sun):
        good.append(("Shortwave and AM radio", "No thunderstorms here, so little crackle" + ("" if not w["day"] else ". The lower bands get better after dark")))
    if stormy(sun):
        bad.append(("Shortwave over long distances", "The sun is stormy. See the Solar page"))
    if ducts:
        good.append(("Far away VHF and UHF: FM, repeaters, ships", "Warmer air lies on top of cooler air. Signals can follow it for hundreds of km"))
        good.append(("LoRa and planes at a distance", "The same warm layer can help above 300 MHz"))
    elif w["press"] >= 1022 and w["wind"] < 20:
        good.append(("VHF and UHF, a bit further than usual", "High pressure and calm air. Best around sunrise and after sunset"))
    else:
        bad.append(("Far away VHF and UHF", "No warm layer above, so expect the usual distances"))
    if w["rain"] >= 4:
        bad.append(("GPS and Wi-Fi over a distance", "Heavy rain weakens signals above 2 GHz a little, and wet leaves more"))
    if w["rain"] > 0 or 51 <= w["code"] <= 86:
        bad.append((f"{device()} outside", "Rain. Keep it and the plugs dry"))
    elif w["temp"] >= 33 or w["temp"] >= 28 and w["day"] and w["cloud"] < 50:
        bad.append((f"{device()} in the sun", f"{w['temp']:.0f} °C{' and little cloud' if w['cloud'] < 50 else ''}: it can get too hot. Use the shade"))
    elif w["temp"] <= 2:
        bad.append(("The battery outside", f"{w['temp']:.0f} °C: it runs down faster in the cold"))
    if w["gust"] >= 45:
        bad.append(("A tall or long antenna outside", f"Gusts up to {w['gust']:.0f} km/h"))
    if not w["storm"] and not w["storm_soon"]:
        if w["rain"] < 1 and w["gust"] < 45:
            good.append(("Going outside for a satellite", "Dry and not too windy. Clouds don't matter below 1 GHz"))
        else:
            good.append(("Satellites on 137 and 437 MHz", "Rain and clouds hardly matter there. Keep dry"))
        if not ducts:
            good.append(("Planes and ships", "A clear view matters much more than the weather"))
    return good, bad


# ---------------------------------------------------------------- shortwave: a simple estimate, not a measurement
def sun_height(lat, lon, t):
    """Degrees above the horizon."""
    x, y, z = (float(v) for v in sats.sun(t))
    a = math.atan2(y, x) - float(sats.turn(t))
    d, la = math.asin(z), math.radians(lat)
    return math.degrees(math.asin(math.sin(la) * math.sin(d) + math.cos(la) * math.cos(d) * math.cos(a - math.radians(lon))))


def along(a, b, part):
    """The point a part of the way along the shortest path."""
    v = [np.array([math.cos(math.radians(p[0])) * math.cos(math.radians(p[1])), math.cos(math.radians(p[0])) * math.sin(math.radians(p[1])), math.sin(math.radians(p[0]))]) for p in (a, b)]
    w = math.acos(max(-1.0, min(1.0, float(v[0] @ v[1]))))
    p = v[0] if w < 1e-6 else (math.sin((1 - part) * w) * v[0] + math.sin(part * w) * v[1]) / math.sin(w)
    return math.degrees(math.asin(max(-1.0, min(1.0, p[2])))), math.degrees(math.atan2(p[1], p[0]))


def highest(lat, lon, t, flux, far):
    """The highest frequency, in MHz, that the high layer bends back there. The layer follows the sun by an hour or two."""
    up = sun_height(lat, lon, t - 5400)
    day = max(0.0, math.sin(math.radians(min(90.0, up + 8))))
    straight = 3.4 + 0.012 * (flux - 65) + (3.2 + 0.028 * (flux - 65)) * day ** 0.6
    straight *= 1 + 0.18 * max(0.0, math.cos(math.radians(min(30.0, abs(lat)) * 3)))        # thicker over the tropics
    return straight * (1 + 2.2 * min(1.0, far / 3000) ** 0.8)       # a longer hop meets the layer at a flatter angle


def lowest(lat, lon, t, flash=0.0):
    """Below this, in MHz, the low layer soaks up most of the signal. By day only, and more during a flare."""
    up = sun_height(lat, lon, t)
    return (1.5 + 6.5 * max(0.0, math.sin(math.radians(max(up, 0.0)))) ** 0.75) * (1 + min(2.0, max(0.0, math.log10(max(flash, 1e-7) / 5e-6))))


def open_band(mhz, a, b, t, flux=100, kp=2, flash=0.0):
    """2 good, 1 fair, 0 poor, for a band between two places."""
    far = max(400.0, maps.distance(a, b)[0])
    hops = max(1, math.ceil(far / 3500))
    spots = [along(a, b, (k + 0.5) / hops) for k in range(hops)]
    top = min(highest(*p, t, flux, far / hops) for p in spots) * (1 - 0.05 * max(0.0, kp - 3))
    low = max(lowest(*p, t, flash) for p in spots) * (1 + 0.12 * (hops - 1))
    if mhz > top * 1.12 or mhz < low * 0.75:
        return 0
    return 2 if mhz <= top * 0.92 and mhz >= low * 1.15 and kp < 6 else 1


# ---------------------------------------------------------------- the newest of both, fetched in the background
class Watch:
    """Holds the newest answers. want() asks for new ones when they are due, and never waits."""

    def __init__(self, load=sats.cached):
        self.load, self.sun, self.air, self.place, self.wrong, self.busy, self.asked = load, {}, None, None, "", False, {}

    def want(self, place=None, force=False):
        """place: (name, lat, lon) of a listed city, or None for only the sun. force is for the Update button, and still not more than every 5 minutes."""
        now, wait = time.time(), 300 if force else FRESH
        if place and (not self.place or place[0] != self.place[0]):
            self.air, self.place = None, place
        due = [k for k in ("sun", *([place[0]] if place else [])) if now - self.asked.get(k, 0) > wait]
        if self.busy or not due:
            return False
        self.busy = True
        for k in due:
            self.asked[k] = now
        threading.Thread(target=self.work, args=("sun" in due, place if place and place[0] in due else None, wait), daemon=True, name="space").start()
        return True

    def work(self, sun, place, wait):
        try:
            wrong = ""
            if sun:
                got = {}
                for name, path in SUN.items():
                    raw, when, w = self.load("sun-" + name, NOAA + path, wait - 60)
                    got[name] = raw if raw and time.time() - when < OLD else None
                    wrong = wrong or w
                new = read_sun(got)
                self.sun = {**new, "at": time.time()} if new else {}
            if place:
                raw, when, w = self.load(f"weather-{place[0]}".replace(" ", "-"), WEATHER.format(*place[1:]), wait - 60)
                wrong = wrong or w
                air = read_weather(raw) if raw and time.time() - when < 3 * 3600 else None
                if self.place and self.place[0] == place[0]:
                    self.air = air
            self.wrong = wrong
        except (OSError, ValueError, KeyError, TypeError, IndexError) as e:
            self.wrong = f"an answer that can't be read ({type(e).__name__})"
        finally:
            self.busy = False
