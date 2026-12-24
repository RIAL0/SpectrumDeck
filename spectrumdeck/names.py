"""Turns addresses and codes into names: network makers, Bluetooth companies, services and what a device probably is."""
import csv
import functools
import os
import re
import uuid

OUI_FILE = "/usr/lib/udev/hwdb.d/20-OUI.hwdb"           # part of systemd


@functools.lru_cache(1)
def _ouis():
    try:
        with open(OUI_FILE, encoding="utf-8", errors="replace") as f:
            return dict(re.findall(r"^OUI:([0-9A-F]+)\*\n ID_OUI_FROM_DATABASE=(.*)$", f.read(), re.M))
    except OSError:
        return {}


@functools.lru_cache(4096)
def maker(addr):
    """Who made the network chip at a MAC address, or why that can't be known."""
    h = addr.replace(":", "").upper()
    if int(h[1], 16) & 2:
        return "Private address"                        # made up by the device: it says nothing about the maker
    t = _ouis()
    name = t.get(h[:9]) or t.get(h[:7]) or t.get(h[:6]) or ""
    name = re.sub(r"[,.]? *\b(co|ltd|inc|corp|corporation|limited|llc|gmbh|technologies|technology|company|pty|pte)\b\.?", "", name,
                  flags=re.I).strip(" ,.")
    return name.title() if name.isupper() and len(name) > 4 else name


COMPANY = {0x0002: "Intel", 0x0006: "Microsoft", 0x000A: "Qualcomm", 0x000D: "Texas Instruments", 0x000F: "Broadcom", 0x001D: "Qualcomm",
           0x0046: "MediaTek", 0x004C: "Apple", 0x0057: "Harman", 0x0059: "Nordic", 0x0065: "HP", 0x0075: "Samsung", 0x0087: "Garmin",
           0x009E: "Bose", 0x00C4: "LG", 0x00D7: "Qualcomm", 0x00E0: "Google", 0x0103: "Bang & Olufsen", 0x012D: "Sony", 0x0131: "Cypress",
           0x0157: "Huami", 0x0171: "Amazon", 0x01DA: "Logitech", 0x027D: "Huawei", 0x02E5: "Espressif", 0x02FF: "Silicon Labs",
           0x038F: "Xiaomi", 0x0494: "Sennheiser", 0x0499: "Ruuvi", 0x0553: "Nintendo", 0x05A7: "Sonos", 0x067C: "Tile", 0x07D0: "Tuya",
           0x0822: "Adafruit", 0x0969: "SwitchBot"}
SERVICE = {"1800": "Generic access", "1801": "Generic attribute", "1802": "Immediate alert", "1803": "Link loss", "1804": "Transmit power",
           "1805": "Clock", "180a": "Device information", "180d": "Heart rate", "180f": "Battery", "1810": "Blood pressure",
           "1812": "Keyboard, mouse or remote", "1814": "Running speed", "1816": "Cycling speed", "1818": "Cycling power",
           "181a": "Environment sensor", "181b": "Body composition", "181d": "Weight scale", "1826": "Fitness machine",
           "1101": "Serial port", "1105": "File transfer", "1108": "Headset", "110a": "Audio source", "110b": "Audio player",
           "110c": "Remote control target", "110e": "Remote control", "1112": "Headset gateway", "1115": "Network sharing",
           "1116": "Network access", "111e": "Hands-free", "111f": "Hands-free gateway", "1124": "Keyboard or mouse",
           "112f": "Phone book", "1132": "Messages", "1200": "Device ID", "1844": "Volume control", "184e": "LE audio",
           "fd5a": "Samsung SmartTag", "fd6f": "Exposure notification", "fdcd": "Qingping sensor", "fe07": "Sonos", "fe2c": "Google Fast Pair",
           "fe59": "Nordic firmware update", "fe95": "Xiaomi", "fe9f": "Google", "feaa": "Eddystone beacon", "feaf": "Nest",
           "febe": "Bose", "feed": "Tile tracker", "fef3": "Google Nearby", "fff6": "Matter"}
APPLE = {0x02: "iBeacon", 0x05: "AirDrop", 0x06: "HomeKit accessory", 0x07: "AirPods or Beats", 0x08: "Siri", 0x09: "AirPlay target",
         0x0A: "AirPlay source", 0x0B: "Apple Watch", 0x0C: "Handoff", 0x0D: "Hotspot search", 0x0E: "Hotspot", 0x0F: "Nearby action",
         0x10: "iPhone, iPad, Mac or Watch", 0x12: "Find My"}
PODS = {0x0220: "AirPods", 0x0F20: "AirPods 2", 0x1320: "AirPods 3", 0x0E20: "AirPods Pro", 0x1420: "AirPods Pro 2", 0x2420: "AirPods Pro 2",
        0x0A20: "AirPods Max"}
WINDOWS = {1: "Xbox One", 6: "iPhone", 7: "iPad", 8: "Android device", 9: "Windows PC", 11: "Windows phone", 12: "Linux device",
           13: "Windows IoT", 14: "Surface Hub", 15: "Windows laptop", 16: "Windows tablet"}


def service(u):
    u = u.lower()
    if u.endswith("-0000-1000-8000-00805f9b34fb"):
        short = u[4:8] if u.startswith("0000") else u[:8]
        return SERVICE.get(short, f"0x{short.upper()}")
    return "Custom service"


def apple(b):
    """(what it is, [(label, value)]) from Apple's advertising data."""
    kinds, more, i = [], [], 0
    while i + 2 <= len(b):
        t, n = b[i], b[i + 1]
        v = b[i + 2:i + 2 + n]
        if t in APPLE:
            kinds.append(t)
        if t == 2 and len(v) >= 21:
            more += [("Beacon ID", str(uuid.UUID(bytes=bytes(v[:16])))), ("Beacon numbers", f"{v[16] << 8 | v[17]} / {v[18] << 8 | v[19]}")]
        elif t == 7 and len(v) >= 6 and v[0] == 1:
            more.append(("Model", PODS.get(v[1] << 8 | v[2], f"0x{v[1] << 8 | v[2]:04X}")))
            for label, x in (("Battery, one side", v[4] >> 4), ("Battery, other side", v[4] & 15), ("Battery, case", v[5] & 15)):
                if x <= 10:
                    more.append((label, f"{x * 10} %"))
        elif t == 0x12:
            more.append(("Find My", "Away from its owner" if n == 0x19 else "Near its owner"))
        i += 2 + n
    order = (0x07, 0x02, 0x0B, 0x06, 0x12, 0x09, 0x0E, 0x10, 0x0F, 0x0C, 0x05, 0x0A, 0x0D, 0x08)
    best = next((k for k in order if k in kinds), None)
    what = "Find My tag or device" if best == 0x12 else APPLE.get(best, "")
    if len(kinds) > 1:
        more.append(("Apple signals", ", ".join(APPLE[k] for k in dict.fromkeys(kinds))))
    return what, more


def bluetooth(makers, services, icon):
    """(what it probably is, maker, extra details) from a device's advertising data."""
    what, more, who = "", [], []
    for k, b in makers.items():
        who.append(COMPANY.get(k, f"Company 0x{k:04X}"))
        if k == 0x004C:
            what, extra = apple(b)
            more += extra
        elif k == 0x0006 and len(b) > 1:
            what = WINDOWS.get(b[1] & 31, "Microsoft device") if b[0] == 1 else "Ready to pair" if b[0] == 3 else ""
    short = [service(u) for u in services]
    for s in ("Samsung SmartTag", "Tile tracker", "Google Fast Pair", "Eddystone beacon", "Matter", "Sonos", "Heart rate", "Fitness machine",
              "Keyboard, mouse or remote", "Google Nearby", "Environment sensor"):
        if not what and s in short:
            what = s
    return what or icon.replace("-", " ").capitalize(), ", ".join(dict.fromkeys(who)), more


# ---------------------------------------------------------------- aircraft
@functools.lru_cache(1)
def _airlines():
    """{ICAO designator: (IATA designator, name, country code)}. The table comes from Wikidata, which is free to reuse."""
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "airlines.csv"), encoding="utf-8", newline="") as f:
            return {r[0]: (r[1], r[2], r[3]) for r in csv.reader(f) if len(r) == 4}
    except OSError:
        return {}


@functools.lru_cache(2048)
def airline(call):
    """(airline, usual flight number) from the callsign an aircraft sends, such as QFA9 for Qantas QF9. Blank when unknown."""
    m = re.fullmatch(r"([A-Z]{3})(\d[0-9A-Z]{0,4})", call or "")
    if m and m[1] in _airlines():
        short, name, _ = _airlines()[m[1]]
        return name, f"{short}{int(m[2])}" if short and m[2].isdigit() else ""
    if re.fullmatch(r"FD\d+[A-Z]?", call or ""):
        return "Royal Flying Doctor Service", ""
    return "Police" if re.fullmatch(r"POL\d+", call or "") else "", ""


@functools.lru_cache(1)
def _flights():
    """{two-character airline code: the three letters the same airline's callsigns start with}, from Wikidata: the airline that uses it today."""
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "flights.csv"), encoding="utf-8", newline="") as f:
        return dict(csv.reader(f))


def callsign(flight):
    """The callsign, such as QFA9, for the flight number in an ACARS message, such as QF0009. Blank when the airline is unknown."""
    m = re.fullmatch(r"([A-Z][A-Z0-9]|[0-9][A-Z])0*(\d{1,4}[A-Z]?)", (flight or "").strip())
    return f"{_flights()[m[1]]}{m[2]}" if m and m[1] in _flights() else ""


def home(call):
    """The country code, such as AU, of the airline a callsign belongs to. Blank when unknown."""
    if (call or "")[:3] in _airlines() and airline(call)[0]:
        return _airlines()[call[:3]][2]
    return "AU" if airline(call)[0] else ""         # the Flying Doctors and the police


@functools.lru_cache(1)
def _ships():
    """{the three country digits in a ship's number: (country code, name)}, from Wikidata."""
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "ships.csv"), encoding="utf-8", newline="") as f:
        return {r[0]: (r[1], r[2]) for r in csv.reader(f)}


def ship(mmsi):
    """(country code, name) of the country a ship, coast station or buoy is registered in, from its MMSI number. Blank when unknown."""
    m = re.fullmatch(r"(?:00|0|111|98|99)?([2-7]\d\d)\d+", mmsi or "")
    return _ships().get(m[1], ("", "")) if m else ("", "")


def country(code):
    """The name of a country code such as AU. Blank when unknown."""
    return next((n for c, n in _ships().values() if c == code), "") if code else ""


@functools.lru_cache(300)
def code(name):
    """The code, such as AU, of a country's name. Blank when unknown."""
    return next((c for c, n in _ships().values() if n == name), "") if name else ""


def registration(key):
    """An Australian aircraft's registration, which its ICAO address spells out. Blank for other countries."""
    n = int(key, 16) - 0x7C0000
    if not 0 <= n < 36 ** 3:
        return ""
    s = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    return f"VH-{s[n // 1296]}{s[n // 36 % 36]}{s[n % 36]}"
