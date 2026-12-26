"""Channel lists: CHIRP exports, radio CPS exports and plain frequency tables, loaded unchanged."""
import csv
import os
import re
import shutil
import time
from dataclasses import dataclass

# Band edges of the Quansheng UV-K1 / UV-K5 firmware (App/frequencies.c, Apache-2.0), in MHz.
BANDS = [
    ("HF  0.1-30 MHz", 0, 30),
    ("30-50 MHz", 30, 50),
    ("F1  50-76 MHz", 50, 76),
    ("FM broadcast  76-108 MHz", 76, 108),
    ("F2  108-137 MHz", 108, 137),
    ("F3  137-174 MHz", 137, 174),
    ("F4  174-350 MHz", 174, 350),
    ("F5  350-400 MHz", 350, 400),
    ("F6  400-470 MHz", 400, 470),
    ("F7  470-600 MHz", 470, 600),
    ("600-2000 MHz", 600, 2000),
    ("2.4 GHz  Wi-Fi and Bluetooth", 2000, 3000),
    ("5 GHz  Wi-Fi", 3000, 1e9),
]
# What the Band button offers: (group, short name, name, from, to and start in MHz, usual mode, step in Hz).
PICKS = [
    ("Broadcast", "AM radio", "AM radio", 0.5265, 1.7065, 0.774, "AM", 9e3),
    ("Broadcast", "SW 49 m", "Shortwave 49 m, evening and night", 5.9, 6.2, 6.0, "AM", 5e3),
    ("Broadcast", "SW 31 m", "Shortwave 31 m, evening and night", 9.4, 9.9, 9.6, "AM", 5e3),
    ("Broadcast", "SW 25 m", "Shortwave 25 m, most of the day", 11.6, 12.1, 11.8, "AM", 5e3),
    ("Broadcast", "SW 19 m", "Shortwave 19 m, daytime", 15.1, 15.8, 15.4, "AM", 5e3),
    ("Broadcast", "FM radio", "FM radio", 87.5, 108.0, 100.0, "WFM", 100e3),
    ("CB, aircraft and boats", "27 CB", "27 MHz CB", 26.965, 27.405, 27.355, "LSB", 10e3),
    ("CB, aircraft and boats", "UHF CB", "UHF CB", 476.425, 477.4126, 477.4, "NFM", 12.5e3),
    ("CB, aircraft and boats", "Airband", "Airband", 118.0, 137.0, 120.5, "AM", 25e3),
    ("CB, aircraft and boats", "Marine", "Marine VHF", 156.0, 162.05, 156.8, "NFM", 25e3),
    ("Amateur", "80 m", "80 m", 3.5, 3.8, 3.6, "LSB", 1e3),
    ("Amateur", "40 m", "40 m", 7.0, 7.3, 7.1, "LSB", 1e3),
    ("Amateur", "20 m", "20 m", 14.0, 14.35, 14.2, "USB", 1e3),
    ("Amateur", "10 m", "10 m", 28.0, 29.7, 28.5, "USB", 1e3),
    ("Amateur", "6 m", "6 m", 50.0, 54.0, 50.15, "USB", 1e3),
    ("Amateur", "2 m", "2 m", 144.0, 148.0, 146.5, "NFM", 12.5e3),
    ("Amateur", "70 cm", "70 cm", 430.0, 450.0, 439.0, "NFM", 12.5e3),
]
MODES = ["WFM", "FM", "NFM", "AM", "DSB", "USB", "LSB", "CW"]     # from the widest to the narrowest, as the menus show them
MODE_BW = {"NFM": 11000, "FM": 16000, "WFM": 180000, "AM": 8000, "DSB": 6000, "USB": 2800, "LSB": 2800, "CW": 500}
WIDTHS = {"WFM": (200000, 180000, 150000, 120000, 90000), "FM": (25000, 20000, 16000, 12500), "NFM": (16000, 12500, 11000, 8000, 6000),
          "AM": (15000, 12000, 10000, 8000, 6000, 5000, 4000), "DSB": (10000, 8000, 6000, 5000, 4000), "USB": (4000, 3200, 2800, 2400, 2000, 1500),
          "LSB": (4000, 3200, 2800, 2400, 2000, 1500), "CW": (1000, 800, 500, 300, 200, 100)}      # to pick from; the first and last are the limits
WIDTH_STEP = {"WFM": 5000, "FM": 500, "NFM": 500, "AM": 500, "DSB": 200, "USB": 100, "LSB": 100, "CW": 50}      # when dragged


def width_for(mode, hz):
    """The nearest width that this mode can have."""
    step, all_of = WIDTH_STEP[mode], WIDTHS[mode]
    return int(min(max(round(hz / step) * step, all_of[-1]), all_of[0]))


def width_words(hz):
    return f"{hz / 1e3:g} kHz" if hz >= 1000 else f"{hz:g} Hz"


MODE_USE = {"NFM": "two-way radio", "FM": "older, wider radios", "WFM": "FM stations", "AM": "airband, AM stations", "DSB": "both sidebands", "USB": "sideband", "LSB": "sideband",
            "CW": "Morse code"}
RANGE = [100e3, 1766e6]                     # what the chosen SDR can tune; the engine updates it
PLAIN = "Frequency (MHz)"                   # frequency column of a simple reference table
FREQ_COLUMNS = ("RX Freq[MHZ]", PLAIN, "Frequency")
FIELDS = ["Location", "Name", "Frequency", "Duplex", "Offset", "Tone", "rToneFreq", "cToneFreq",
          "DtcsCode", "DtcsPolarity", "Mode", "TStep", "Skip", "Comment"]


@dataclass
class Channel:
    name: str
    freq: float                 # receive frequency, Hz
    mode: str = "NFM"
    tone: str = ""              # expected receive tone, for display
    step: float = 12500.0
    skip: bool = False
    comment: str = ""
    source: str = ""
    group: str = ""             # the radio's own scan list, from a CPS export
    tx: float = 0.0             # the radio's transmit frequency, if it differs; SpectrumDeck never transmits
    access: str = ""            # tone the radio sends to open a repeater
    path: str = ""              # file and data row this came from, for editing
    row: int = -1

    @property
    def receivable(self):
        return RANGE[0] <= self.freq <= RANGE[1]


def band_of(freq):
    m = freq / 1e6
    for i, (_, lo, hi) in enumerate(BANDS):
        if lo <= m < hi:
            return i
    return len(BANDS) - 1


def pick_of(freq):
    """The entry of the Band button's menu that holds this frequency, or None."""
    return next((p for p in PICKS if p[3] * 1e6 <= freq <= p[4] * 1e6), None)


def map_mode(mode, freq):
    m = (mode or "").strip().upper()
    if 87.4e6 <= freq <= 108.1e6 and m in ("", "FM", "NFM", "WFM"):
        return "WFM"
    if 108e6 <= freq < 137e6 and m in ("", "FM", "NFM"):
        return "AM"             # the civil airband is AM; some CHIRP lists label it FM
    if m in MODES:
        return m
    if m == "NAM":
        return "AM"
    if m in ("CWR", "NCW", "NCWR"):
        return "CW"
    return "NFM"                # digital voice modes: heard as raw noise, still visible


WAVES = {"LW": "Long wave", "MW": "Medium wave", "SW": "Short wave"}


def scan_lists(name, channels):
    """The radio's own scan lists as extra lists, named after their first channel."""
    groups = {}
    for c in channels:
        if c.group:
            groups.setdefault(c.group, []).append(c)

    def order(g):
        return (0, int(g)) if g.isdigit() else (1, 0)
    return {WAVES[g] if g in WAVES else f"Scan {g}: {groups[g][0].name}..." if g.isdigit() else f"{g}: {groups[g][0].name}...": groups[g]
            for g in sorted(groups, key=order)}


def _num(text, default=0.0):
    try:
        return float(str(text).strip().replace(",", "."))
    except ValueError:
        return default


def _rx_tone(row):
    t = (row.get("Tone") or "").strip()
    if t == "TSQL":
        return f"{_num(row.get('cToneFreq')):.1f}"
    if t in ("DTCS", "DTCS-R"):
        return f"D{(row.get('RxDtcsCode') or row.get('DtcsCode') or '').strip().zfill(3)}"
    return ""


def _from_cps(row):
    """One radio CPS row, as the CHIRP fields load_csv understands."""
    rx, tx = (row.get("RX Freq[MHZ]") or "").strip(), (row.get("TX Freq[MHZ]") or "").strip()
    narrow = (row.get("Band") or "").strip().upper() == "12.5K"
    mode = (row.get("Demode") or "").strip().upper()

    def tone(kind):
        t, v = (row.get(f"QT {kind} Type") or "").strip().upper(), (row.get(f"QT {kind}") or "").strip()
        return "" if t in ("", "NULL") or v.upper() in ("", "NULL") else (f"{_num(v):.1f}" if t == "CTCSS" else v)
    return {"Location": row.get("No."), "Name": row.get("Name"), "Frequency": rx,
            "Mode": "NFM" if mode == "FM" and narrow else mode, "TStep": "12.5" if narrow else "25",
            "Comment": row.get("Comment"), "_tx": _num(tx) * 1e6 if tx and _num(tx) != _num(rx) else 0.0,
            "_access": tone("Encode"), "_tone": tone("Decode"), "_group": (row.get("ScanList") or "").strip()}


def _from_plain(row):
    """A simple reference table: List, Frequency (MHz), Demod, Name, Area / type."""
    return {"Name": row.get("Name"), "Frequency": row.get(PLAIN), "Mode": row.get("Demod"), "Skip": row.get("Skip"),
            "Comment": row.get("Area / type"), "_tx": 0.0, "_access": "", "_group": (row.get("List") or "").strip()}


def _default_step(freq):
    return 9000.0 if freq < 1.8e6 else 5000.0 if freq < 30e6 else 12500.0


def _transmit(row, freq):
    """(transmit Hz or 0, access tone) of a CPS or CHIRP row."""
    if "_tx" in row:
        return row["_tx"], row["_access"]
    off, d = _num(row.get("Offset")) * 1e6, (row.get("Duplex") or "").strip()
    tx = {"+": freq + off, "-": freq - off, "split": off}.get(d, 0.0)
    t = (row.get("Tone") or "").strip()
    return tx, f"{_num(row.get('rToneFreq')):.1f}" if t == "Tone" else (_rx_tone(row) if t else "")


def load_csv(path):
    """Read a CHIRP or radio CPS file. Returns (channels, problems)."""
    out, problems = [], []
    src = os.path.splitext(os.path.basename(path))[0]
    with open(path, newline="", encoding="utf-8-sig", errors="replace") as f:
        sample = f.read(4096)
        f.seek(0)
        delim = ";" if sample.split("\n")[0].count(";") > sample.split("\n")[0].count(",") else ","
        reader = csv.DictReader(f, delimiter=delim)
        names = [n.strip() for n in (reader.fieldnames or [])]
        reader.fieldnames = names
        cps = "RX Freq[MHZ]" in names
        if not any(k in names for k in FREQ_COLUMNS):
            raise ValueError("no frequency column found; it needs one named Frequency, Frequency (MHz) or RX Freq[MHZ]")
        for n, row in enumerate(reader, start=2):
            if cps:
                row = _from_cps(row)
            elif PLAIN in names:
                row = _from_plain(row)
            raw = (row.get("Frequency") or "").strip()
            if not raw:
                continue        # empty memory slot
            mhz = _num(raw, -1)
            if not 0 < mhz < 10000:
                problems.append(f"line {n}: frequency '{raw}' not understood")
                continue
            freq = round(mhz * 1e6)
            name = (row.get("Name") or "").strip()
            if not name:
                name = f"CH {(row.get('Location') or str(n - 1)).strip()}"
            step = _num(row.get("TStep"), 0) * 1e3 or _default_step(freq)
            out.append(Channel(name, freq, map_mode(row.get("Mode"), freq), row.get("_tone") or _rx_tone(row), step,
                               (row.get("Skip") or "").strip().upper() == "S",
                               (row.get("Comment") or "").strip(), src, row.get("_group") or "",
                               *_transmit(row, freq), path, n - 2))
    return out, problems


def load_dir(folder):
    """Returns ({list name: [Channel]}, [problems]), in file-name order."""
    lists, problems = {}, []
    if os.path.isdir(folder):
        for fn in sorted(os.listdir(folder), key=str.lower):
            if not fn.lower().endswith(".csv") or fn.startswith("."):
                continue
            try:
                chans, bad = load_csv(os.path.join(folder, fn))
            except (OSError, ValueError, csv.Error) as e:
                problems.append(f"{fn}: {e}")
                continue
            problems += [f"{fn}: {b}" for b in bad]
            if chans:
                lists[title(fn)] = chans
    return lists, problems


def write_csv(path, channels):
    tmp = path + ".tmp"
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, FIELDS)
        w.writeheader()
        for i, c in enumerate(channels, 1):
            w.writerow({"Location": i, "Name": c.name, "Frequency": f"{c.freq / 1e6:.6f}", "Duplex": "",
                        "Offset": "0.000000", "Tone": "", "rToneFreq": "88.5", "cToneFreq": "88.5",
                        "DtcsCode": "023", "DtcsPolarity": "NN", "Mode": c.mode,
                        "TStep": f"{c.step / 1e3:.2f}", "Skip": "S" if c.skip else "", "Comment": c.comment})
    os.replace(tmp, path)


# ---- editing files in place: every column SpectrumDeck doesn't use is left as it was ----
def _read_raw(path):
    with open(path, newline="", encoding="utf-8-sig", errors="replace") as f:
        first = f.readline()
        f.seek(0)
        delim = ";" if first.count(";") > first.count(",") else ","
        reader = csv.DictReader(f, delimiter=delim)
        reader.fieldnames = [n.strip() for n in reader.fieldnames or []]
        return reader.fieldnames, list(reader), delim


def _write_raw(path, fields, rows, delim):
    with open(path + ".tmp", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fields, delimiter=delim, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    os.replace(path + ".tmp", path)


def _freq_column(fields):
    return next(k for k in FREQ_COLUMNS if k in fields)


def _fill(row, c, cps):
    if PLAIN in row:
        row.update({"Name": c.name, PLAIN: f"{c.freq / 1e6:.6f}", "Demod": c.mode, "Area / type": c.comment})
    elif cps:
        f = f"{c.freq / 1e6:.6f}".rstrip("0").rstrip(".")
        if _num(row.get("RX Freq[MHZ]")) * 1e6 != c.freq:
            row["RX Freq[MHZ]"] = row["TX Freq[MHZ]"] = f
        row.update({"Name": c.name, "Band": "12.5K" if c.mode == "NFM" else "25K",
                    "Demode": "FM" if c.mode == "NFM" else c.mode})
        if "Comment" in row:
            row["Comment"] = c.comment
    else:
        row.update({"Name": c.name, "Frequency": f"{c.freq / 1e6:.6f}", "Mode": c.mode})
        if "Skip" in row:
            row["Skip"] = "S" if c.skip else ""
        if "Comment" in row:
            row["Comment"] = c.comment


def append_csv(path, channel):
    """Add a channel to a list, creating it if needed. Works on CHIRP and CPS files."""
    if not os.path.exists(path):
        write_csv(path, [channel])
        return
    fields, rows, delim = _read_raw(path)
    cps = "RX Freq[MHZ]" in fields
    num, key = "No." if cps else "Location", _freq_column(fields)
    used = [r for r in rows if (r.get(key) or "").strip()]
    if cps:
        row = dict(used[0]) if used else {}
        row.update({"QT Encode Type": "Null", "QT Encode": "Null", "QT Decode Type": "Null", "QT Decode": "Null",
                    "ScanList": channel.group or "Scan all CH", "RX Freq[MHZ]": ""})
    else:
        row = {"Offset": "0.000000", "rToneFreq": "88.5", "cToneFreq": "88.5", "DtcsCode": "023",
               "DtcsPolarity": "NN", "TStep": f"{channel.step / 1e3:.2f}"}
    row = {f: row.get(f, "") for f in fields}
    if num in fields:
        row[num] = str(int(max([_num(r.get(num)) for r in used] or [0])) + 1)
    _fill(row, channel, cps)
    empty = next((i for i, r in enumerate(rows) if r not in used and num in fields and r.get(num) == row[num]), None)
    if empty is None:
        rows.append(row)
    else:
        rows[empty] = row
    _write_raw(path, fields, rows, delim)


def edit_csv(channel, new):
    """Replace one channel in its own file, or delete it when `new` is None. Raises if the file has changed."""
    fields, rows, delim = _read_raw(channel.path)
    cps = "RX Freq[MHZ]" in fields
    row = rows[channel.row] if 0 <= channel.row < len(rows) else {}
    if abs(_num(row.get(_freq_column(fields))) * 1e6 - channel.freq) > 1:
        raise ValueError("the file was changed outside SpectrumDeck; reload the lists and try again")
    if new is None:
        del rows[channel.row]
    else:
        _fill(row, new, cps)
    _write_raw(channel.path, fields, rows, delim)


FAVS = "Favourites"
FAR = "Rest of Australia"                   # out of reach from Victoria: only used when you open it, not in All lists, the ATC scan or the names of signals


def toggle_fav(folder, c, favs):
    """Add a channel to the favourites list, or take it out. favs: the channels in it now. Returns True if it was added."""
    old = [x for x in favs if abs(x.freq - c.freq) < 1]
    for x in sorted(old, key=lambda x: -x.row):         # from the bottom up, so the row numbers stay right
        edit_csv(x, None)
    if not old:
        append_csv(files(folder).get(FAVS) or os.path.join(folder, f"02 {FAVS}.csv"), c)
    return not old


def title(path):
    """List name of a file: without the ordering number in front or a backup's time at the end."""
    n = re.sub(r" \d{4}-\d\d-\d\d \d\d\.\d\d\.\d\d$", "", os.path.splitext(os.path.basename(path))[0])
    return re.sub(r"^\d+[ _-]+", "", n) or n


def files(folder):
    """{list name: path}"""
    return {title(f): os.path.join(folder, f) for f in sorted(os.listdir(folder), key=str.lower)
            if f.lower().endswith(".csv") and not f.startswith(".")}


def backup(path):
    """Copy a list to the backups folder beside the channels folder before it is replaced or removed."""
    d = os.path.join(os.path.dirname(os.path.dirname(path)), "backups")
    os.makedirs(d, exist_ok=True)
    out = os.path.join(d, f"{title(path)} {time.strftime('%Y-%m-%d %H.%M.%S')}.csv")
    shutil.copyfile(path, out)
    return out


def import_file(src, folder, name=None):
    """Check and copy a list in, replacing the list called `name`. Returns (name, channels, problems, backup)."""
    chans, bad = load_csv(src)
    if not chans:
        raise ValueError("there are no channels in it")
    name = name or title(src)
    old = files(folder).get(name)
    kept = backup(old) if old and os.path.realpath(old) != os.path.realpath(src) else None
    dest = old or os.path.join(folder, f"05 {name}.csv")
    if os.path.realpath(dest) != os.path.realpath(src):
        shutil.copyfile(src, dest + ".tmp")
        os.replace(dest + ".tmp", dest)
    return name, chans, bad, kept


def plan_windows(channels, fs, usable=0.86):
    """Group channels into tuner settings: [(centre Hz, [channel indexes])].

    One setting covers every channel inside the usable span, so all of them are measured at once.
    """
    order = sorted((i for i, c in enumerate(channels) if c.receivable), key=lambda i: channels[i].freq)
    width, out, k = fs * usable, [], 0
    while k < len(order):
        first = channels[order[k]]
        lo_edge = first.freq - MODE_BW[first.mode] / 2
        group = [order[k]]
        k += 1
        while k < len(order):
            c = channels[order[k]]
            if c.freq + MODE_BW[c.mode] / 2 - lo_edge > width:
                break
            group.append(order[k])
            k += 1
        hi_edge = max(channels[i].freq + MODE_BW[channels[i].mode] / 2 for i in group)
        out.append((_quiet_centre(lo_edge, hi_edge, [channels[i] for i in group], width), group))
    return out


def _quiet_centre(lo_edge, hi_edge, group, width):
    """Centre between the edges, moved so the tuner's centre spike lands off every channel."""
    mid = (lo_edge + hi_edge) / 2
    slack = max(0.0, (width - (hi_edge - lo_edge)) / 2)
    best, best_score = mid, -1e18
    n = int(min(slack, 200e3) // 3125)
    for k in range(-n, n + 1):
        c = mid + k * 3125
        clear = min(abs(c - ch.freq) - MODE_BW[ch.mode] / 2 for ch in group)
        score = min(clear, 15e3) - abs(k) * 5
        if score > best_score:
            best, best_score = c, score
    return round(best)
