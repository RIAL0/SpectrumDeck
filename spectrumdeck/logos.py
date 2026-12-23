"""Airline logos for the ADS-B table, by the three letters a callsign starts with.

They come from Soaring Symbols (github.com/soaring-symbols/soaring-symbols), through the npm registry. The collection is downloaded
whole when you ask for the flight routes, so nobody learns which aircraft you hear. The logos belong to the airlines: they are here only
to tell flights apart, are not part of SpectrumDeck and are not covered by its licence.

The flags of the airlines' countries are in flags.zip, drawn by flag-icons (github.com/lipis/flag-icons, MIT licence)."""
import base64
import functools
import hashlib
import io
import json
import os
import re
import tarfile
import urllib.request
import zipfile

SITE, NAME = "https://registry.npmjs.org/soaring-symbols/", "Soaring Symbols"
FOLDER = os.path.join(os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share"), "spectrumdeck-logos")
MOST = 30e6                 # the download is about 3 MB
SAME = {"QLK": "QFA", "QJE": "QFA", "NWK": "QFA", "XAX": "AXM"}      # flights under another airline's brand: QantasLink, AirAsia X
WIDE, HIGH = 32, 22         # a logo in the table
FLAG = 20                   # how wide a flag is


def path():
    return os.path.join(FOLDER, "logos.zip")


def get(url, most=MOST):
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "SpectrumDeck"}), timeout=40) as r:
        if not r.geturl().startswith(SITE):
            raise OSError("the site sent the app elsewhere")
        data = r.read(int(most) + 1)
    if len(data) > most:
        raise OSError("the download is far larger than expected")
    return data


def download(get=get):
    """The newest collection, checked against the checksum the registry gives for it."""
    d = json.loads(get(SITE + "latest"))["dist"]
    if not d["tarball"].startswith(SITE):
        raise OSError("the site answered with an address elsewhere")
    data = get(d["tarball"])
    if d["integrity"] != "sha512-" + base64.b64encode(hashlib.sha512(data).digest()).decode():
        raise OSError("the download arrived damaged")
    return data


def harmless(svg):
    """A drawing that asks for nothing outside itself."""
    return len(svg) < 300_000 and b"<svg" in svg and not re.search(rb"<!|<image|<script|href\s*=\s*[\"'](?!#)|url\((?![\"']?#)", svg, re.I)


def build(data, to):
    """Keep one drawing for each airline in a zip file. Returns how many there are."""
    marks, airlines = {}, []
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        for m in tar:
            kind = re.fullmatch(r"package/dist/airlines/([a-z0-9-]+)/((?:icon|tail|logo)(?:-dark)?)\.svg", m.name)
            if m.isfile() and kind and m.size < 300_000:
                marks[kind[1], kind[2]] = tar.extractfile(m).read()
            elif m.isfile() and m.name == "package/dist/airlines.json" and m.size < 5e6:
                airlines = json.load(tar.extractfile(m))
    keep, nights = {}, {}
    for a in sorted(airlines, key=lambda a: bool(a.get("defunct") or a.get("cargo"))):       # some codes are shared with a cargo or former airline
        code = str(a.get("icao") or "")
        kind = next((k for k in ("icon", "tail", "logo") if (a["slug"], k) in marks), "")
        svg, night = marks.get((a["slug"], kind), b""), marks.get((a["slug"], kind + "-dark"), b"")
        if re.fullmatch("[A-Z]{3}", code) and code not in keep and harmless(svg) and not a.get("attribution"):    # those need a credit beside them
            keep[code] = svg
            if harmless(night):
                nights[code + "-dark"] = night          # the same mark, drawn for a dark background
    if len(keep) < 20:
        raise OSError("the logo collection has changed its layout")
    os.makedirs(os.path.dirname(to), exist_ok=True)
    with zipfile.ZipFile(to + ".part", "w", zipfile.ZIP_DEFLATED) as z:
        for code, svg in {**keep, **nights}.items():
            z.writestr(code + ".svg", svg)
    os.replace(to + ".part", to)
    picture.cache_clear()
    return len(keep)


def draw(svg):
    """The drawing as an image that fits the table at twice the size, for sharp screens. None if it can't be read."""
    from PyQt6.QtCore import QBuffer, QByteArray, QIODevice, QSize, Qt
    from PyQt6.QtGui import QImage, QImageReader
    b = QBuffer()
    b.setData(QByteArray(svg))
    b.open(QIODevice.OpenModeFlag.ReadOnly)
    r = QImageReader(b, b"svg")
    size = r.size()
    if size.isEmpty():                      # damaged, or Qt has no SVG support here (qt6-svg-plugins)
        return None
    r.setScaledSize(size.scaled(QSize(2 * WIDE, 2 * (HIGH - 2)), Qt.AspectRatioMode.KeepAspectRatio))
    im = r.read()
    return None if im.isNull() else im.convertToFormat(QImage.Format.Format_ARGB32)


def light(c):
    """How bright a colour looks, 0 to 1 (WCAG relative luminance)."""
    r, g, b = (v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4 for v in (c.redF(), c.greenF(), c.blueF()))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def readable(im, back="#1c1f26"):
    """How much of a logo stands out from the dark table, 0 to 1."""
    from PyQt6.QtGui import QColor
    base = light(QColor(back)) + 0.05
    spots = [c for y in range(0, im.height(), 2) for x in range(0, im.width(), 2) if (c := im.pixelColor(x, y)).alpha() > 128]
    return sum((light(c) + 0.05) / base >= 2.2 for c in spots) / len(spots) if spots else 0


@functools.lru_cache(512)
def picture(code):
    """A QIcon with the airline's logo, or None. In its own colours when those can be seen on the dark table, or else as the
    collection draws it for dark backgrounds."""
    code = SAME.get(code, code)
    try:
        with zipfile.ZipFile(path()) as z:
            im, there = draw(z.read(code + ".svg")), z.namelist()
            if im and readable(im) < 0.6 and code + "-dark.svg" in there:
                night = draw(z.read(code + "-dark.svg"))
                im = night if night and readable(night) > readable(im) else im
    except (OSError, KeyError, zipfile.BadZipFile):
        return None
    if not im:
        return None
    return icon(im)


def icon(im):
    """An image in the middle of a table cell, as a QIcon."""
    from PyQt6.QtCore import QPointF
    from PyQt6.QtGui import QColor, QIcon, QPainter, QPixmap
    px = QPixmap(2 * WIDE, 2 * HIGH)
    px.fill(QColor(0, 0, 0, 0))
    p = QPainter(px)
    p.drawImage(QPointF((px.width() - im.width()) / 2, (px.height() - im.height()) / 2), im)
    p.end()
    px.setDevicePixelRatio(2)
    out = QIcon()
    for mode in (QIcon.Mode.Normal, QIcon.Mode.Selected):       # Qt would tint it in the picked row
        out.addPixmap(px, mode)
    return out


def stored(pack, name):
    """A picture that comes with the app, or None."""
    from PyQt6.QtGui import QImage
    try:
        with zipfile.ZipFile(os.path.join(os.path.dirname(os.path.abspath(__file__)), pack)) as z:
            im = QImage.fromData(z.read(name + ".png"))
    except (OSError, KeyError, zipfile.BadZipFile):
        return None
    return None if im.isNull() else im


@functools.lru_cache(300)
def flag(country):
    """A QIcon with the flag of a country code such as AU, or None. A globe for what several countries share."""
    from PyQt6.QtCore import Qt
    if country == "shared":
        return device("globe")
    im = stored("flags.zip", country)
    return im and icon(im.scaledToWidth(2 * FLAG, Qt.TransformationMode.SmoothTransformation))


@functools.lru_cache(100)
def device(kind):
    """A QIcon for a kind of device, by its name in icons.zip, or None."""
    im = stored("icons.zip", kind)
    return im and icon(im)


def of(call):
    """The logo for a callsign such as QFA401, or None."""
    m = re.fullmatch(r"([A-Z]{3})\d[0-9A-Z]{0,4}", call or "")
    return picture(m[1]) if m else None
