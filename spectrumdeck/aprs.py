"""What an APRS packet says, in words. The packet itself packs its text between codes for place, symbol, speed and weather."""
import re

from . import maps

SYMBOLS = {"/>": "Car", "/-": "House", "/[": "Person", "/k": "Truck", "/u": "Truck", "/v": "Van", "/j": "Four-wheel drive", "/<": "Motorcycle", "/b": "Bicycle",
           "/Y": "Yacht", "/s": "Boat", "/'": "Small aircraft", "/^": "Aircraft", "/X": "Helicopter", "/O": "Balloon", "/r": "Repeater"}
ANY = {"#": "Digipeater", "&": "Gateway", "_": "Weather station"}      # the same on every table of symbols
PLACE = re.compile(r"\d{4}\.\d\d[NS](.)\d{5}\.\d\d[EW](.)|[ \d]{4}\.[ \d]{2}[NS](.)[ \d]{5}\.[ \d]{2}[EW](.)")
SMALL = re.compile(r"([/\\A-Za-j])[!-|]{8}([!-~])[ -~]{3}")


def words(info, to=""):
    """The message of one packet: what its sender wrote first, then what the codes around it mean. "" when it says nothing."""
    kind, rest = info[:1], info[1:]
    if kind == ":":
        return letter(rest)
    if kind == ">":
        return clean(re.sub(r"^\d{6}z", "", rest))
    if kind in ("!", "="):
        return placed(rest)
    if kind in ("/", "@"):
        return placed(rest[7:])
    if kind == ";":
        return join(clean(rest[:9]) + ("" if rest[9:10] != "_" else " (gone)"), placed(rest[17:]), ": ")
    if kind == ")":
        m = re.match(r"([^!_]{3,9})([!_])(.*)", rest)
        return join(clean(m[1]) + ("" if m[2] == "!" else " (gone)"), placed(m[3]), ": ") if m else clean(rest)
    if kind in ("`", "'"):
        return mic_e(info)
    if kind == "}":
        m = re.match(r"([A-Z0-9-]+)>([A-Z0-9-]+)[^:]*:(.*)", rest)
        return join(f"From {m[1]}", words(m[3], m[2]), ": ") if m else clean(rest)
    if kind == "_":
        return weather(rest[8:]) or clean(rest)
    if kind == "T":
        return clean("Readings " + rest.lstrip("#").replace(",", ", "))
    if kind == "?":
        return clean("Asks for: " + rest.strip("?"))
    return clean(info)


def clean(s):
    return " ".join("".join(c if c.isprintable() else " " for c in s).split())


def join(a, b, by=". "):
    return a + by + b if a and b else a or b


def letter(s):
    """:ADDRESSEE:text{number"""
    who, text = clean(s[:9]), s[10:]
    if re.match(r"(PARM|UNIT|EQNS|BITS)\.", text):
        return clean("Names and units of its readings: " + text[5:].replace(",", ", "))
    m = re.fullmatch(r"(ack|rej)(\w{1,5})\}?\w*", text.strip())
    if m:
        return f"To {who}: {'received' if m[1] == 'ack' else 'refused'} message {m[2]}"
    text = clean(re.sub(r"\{\w{1,5}(\}\w*)?$", "", text.rstrip()))
    return join("Bulletin" if who.startswith("BLN") else f"To {who}", text, ": ")


def moving(way, knots):
    return f"{knots * 1.852:.0f} km/h {maps.compass(way % 360)}" if knots else ""


def placed(s):
    """What follows the place: symbol, then speed, range or weather, then the comment."""
    m = PLACE.match(s)
    small = None if m else SMALL.match(s)
    if not m and not small:
        return clean(s)
    table, sign = [g for g in m.groups() if g] if m else small.groups()
    s = s[(m or small).end():]
    name = ANY.get(sign) or SYMBOLS.get(table + sign, "")
    if sign == "_":
        got = weather(s)
        if got:
            return got
    go = re.match(r"(\d{3})/(\d{3})", s)
    how = moving(int(go[1]), int(go[2])) if go else ""
    s = s[7:] if go else re.sub(r"^(PHG\d{4}[\dA-Z]?/?|RNG\d{4}|DFS\d{4})", "", s)
    return comment(s, name, how)


def comment(s, name="", how="", up=None):
    m = re.search(r"/A=(-?\d{5,6})", s)
    if m:
        up, s = int(m[1]) * 0.3048, s[:m.start()] + " " + s[m.end():]
    s = re.sub(r"\|[!-{]{4,14}\|", " ", s)                       # readings
    s = re.sub(r"![0-9A-Za-z][ -~]{2}!", " ", s)                 # more digits of the place
    facts = ", ".join(x for x in (name, how, f"{up:.0f} m up" if up is not None else "") if x)
    return join(clean(s).strip("/ "), facts)


def mic_e(info):
    """Most car and hand-held sets. The place is in the other fields; here are speed, symbol and text."""
    if len(info) < 9:
        return ""
    a, b, c = (ord(x) - 28 for x in info[4:7])
    knots, way = a * 10 + b // 10, b % 10 * 100 + c
    knots, way = knots - 800 * (knots >= 800), way - 400 * (way >= 400)
    name = ANY.get(info[7]) or SYMBOLS.get(info[8] + info[7], "")
    s, up = info[9:].rstrip("\r\n"), None
    first = s[:1]
    if first in ("`", "'", ">", "]"):                               # the make of the radio, at both ends
        s = s[1:]
        s = s[:-2] if first in "`'" and len(s) >= 2 else s.rstrip("=^\"") if first in ">]" else s
    m = re.match(r"([!-{]{3})\}", s)
    if m:
        up, s = sum((ord(x) - 33) * 91 ** (2 - k) for k, x in enumerate(m[1])) - 10000, s[4:]
    return comment(s, name, moving(way, knots) if 0 <= knots < 800 and 0 <= way <= 360 else "", up)


def weather(s):
    """Wind, temperature, rain, humidity and pressure, in metric. "" when it holds none."""
    m = re.match(r"(?:(\d{3}|\.{3}| {3})/(\d{3}|\.{3}| {3}))?((?:[cstgrpPhbLl#][-\d. ]{2,5})*)", s)
    if not m or not (m[1] or m[3]):
        return ""
    v = {k: x for k, x in re.findall(r"([cstgrpPhb])(-?\d+)", m[3].replace(" ", ""))}
    way, wind = (m[1], m[2]) if m[1] else (v.get("c"), v.get("s"))
    out = [f"{(int(v['t']) - 32) / 1.8:.0f} °C"] if "t" in v else []
    if wind and wind.isdigit():
        out.append(f"wind {int(wind) * 1.609:.0f} km/h" + (f" from {maps.compass(int(way) % 360)}" if way and way.isdigit() and int(wind) else ""))
    if "g" in v and int(v["g"]):
        out.append(f"gusts {int(v['g']) * 1.609:.0f} km/h")
    if "h" in v:
        out.append(f"humidity {int(v['h']) or 100} %")
    if "b" in v:
        out.append(f"{int(v['b']) / 10:.0f} hPa")
    if int(v.get("r", 0)):
        out.append(f"rain {int(v['r']) * 0.254:.1f} mm in the last hour")
    return ", ".join(out)
