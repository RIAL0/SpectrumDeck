"""Sorting a table by a column the way a person would: numbers by size, times by time, words by letter."""
import re
import time

UNITS = {"khz": 1e3, "mhz": 1e6, "ghz": 1e9, "kbit/s": 1e3, "mbit/s": 1e6, "gbit/s": 1e9, "km": 1e3, "min": 60, "h": 3600,
         **dict.fromkeys(("", "hz", "bit/s", "m", "s", "db", "dbm", "dbfs", "%", "km/h", "km/s", "m/s", "kt", "ft"), 1)}
NUMBER = re.compile(r"(under )?([+-]?\d[\d,]*(?:\.\d+)?) ?([a-z%/]*)( ago| so far)?", re.I)
ANGLE = re.compile(r"([+-]?\d+(?:\.\d+)?)°.*")
TUNED = re.compile(r"(\d+\.\d{3}) \S+")                         # "145.825 FM"
CLOCK = re.compile(r"(?:(\w{3}) )?(\d\d):(\d\d)(?::(\d\d))?")
WORDS = {"now": 0, "below horizon": -1e3, "on ground": 0, "level": 0}
CODES = ("ICAO", "Address", "Access point", "MMSI", "Squawk")   # digits, but not amounts
EMPTY = ("", "-", "not heard", "not sent yet", "not today", "stays up")
DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def letters(text):
    """Words by letter, with the numbers in them by size: CB 2 comes before CB 10."""
    return [(0, int(x), "") if x.isdecimal() else (1, 0, x) for x in re.split(r"(\d+)", text.casefold()) if x]


def moment(text, now, ahead):
    """Seconds from now for a time of day, or None. ahead: the times are still to come, otherwise they have been."""
    m = CLOCK.fullmatch(text)
    if m and (m[1] is None or m[1] in DAYS):
        t = time.localtime(now)
        s = int(m[2]) * 3600 + int(m[3]) * 60 + int(m[4] or 0) - (t.tm_hour * 3600 + t.tm_min * 60 + t.tm_sec)
        if m[1]:
            return s + (DAYS.index(m[1]) - t.tm_wday) % 7 * 86400
        return s if ahead else s - 86400 if s > 5 else s        # later than now: it was yesterday
    for form in ("%d %b %Y %H:%M", "%d %b %Y"):
        try:
            t = time.mktime(time.strptime(text if form[-1] == "Y" else re.sub(r" (?=\d\d:)", f" {time.localtime(now).tm_year} ", text), form))
        except (ValueError, OverflowError):
            continue
        return time.mktime(time.strptime(f"{text[:6]} {time.localtime(now).tm_year - 1}", "%d %b %Y")) - now if t > now + 60 else t - now
    return None


def value(head, text, now):
    """What a cell is sorted by: amounts first, then words. None for a cell with nothing in it."""
    text = str(text).strip()
    if text in EMPTY:
        return None
    if head in CODES:
        return 1, 0, letters(text) if head == "MMSI" else [(1, 0, text.casefold())]
    if text.casefold() in WORDS:
        return 0, WORDS[text.casefold()], []
    m = NUMBER.fullmatch(text)
    if m and m[3].casefold() in UNITS:
        n = float(m[2].replace(",", "")) * UNITS[m[3].casefold()]
        return 0, -n if m[4] == " ago" else n - 0.5 if m[1] else n, []
    m = ANGLE.fullmatch(text) or TUNED.fullmatch(text)
    if m:
        return 0, float(m[1]), []
    t = moment(re.sub(r"^(sets|rises) ", "", text), now, head == "Next") if ":" in text or re.match(r"\d\d \w{3} \d", text) else None
    return (0, t, []) if t is not None else (1, 0, letters(text))


def order(head, cells, down=False):
    """The row numbers in sorted order. Empty cells are last either way, and equal ones keep their places."""
    now = time.time()
    keys = [value(head, c, now) for c in cells]
    return sorted((i for i, k in enumerate(keys) if k is not None), key=lambda i: keys[i], reverse=down) + [i for i, k in enumerate(keys) if k is None]
