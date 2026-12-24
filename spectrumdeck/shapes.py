"""Small drawings of what an aircraft or a ship is, the same on the map and in the list. Aircraft are seen from above and point the way they
fly. Ships are seen from the side. Each is made for a square from -11 to 11."""
import csv
import functools
import os

from .names import registration

# ---------------------------------------------------------------- which one it is
AIRCRAFT = {"plane-big": "Big plane", "plane": "Medium plane", "plane-small": "Small plane", "helicopter": "Helicopter", "glider": "Glider",
            "balloon": "Balloon or airship", "drone": "Drone"}
REGISTER = {"b": "plane-big", "m": "plane", "s": "plane-small", "h": "helicopter", "g": "glider", "o": "balloon", "d": "drone"}
SENT = {"Light": "plane-small", "Small": "plane", "Large": "plane", "High vortex": "plane", "High performance": "plane", "Heavy": "plane-big",
        "Helicopter": "helicopter", "Glider": "glider", "Balloon": "balloon", "Ultralight": "plane-small", "Drone": "drone"}
SHIPS = {"Cargo": "cargo", "Tanker": "tanker", "Passenger": "ferry", "Sailing": "sailing", "Fishing": "fishing", "Tug": "tug", "Towing": "tug",
         "Towing, large": "tug", "Pilot": "tug", "Port tender": "tug", "Dredging": "tug", "Diving": "tug", "Anti-pollution": "tug",
         "Pleasure craft": "motorboat", "High speed craft": "motorboat", "Search and rescue": "rescue", "Law enforcement": "rescue",
         "Medical": "rescue", "Military": "warship"}


@functools.lru_cache(1)
def _register():
    """{last three letters of an Australian registration: (class, type designator)}, from CASA's register (CC BY 4.0)."""
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "aircraft.csv"), encoding="utf-8", newline="") as f:
            return {r[0]: (r[1], r[2]) for r in csv.reader(f) if len(r) == 3}
    except OSError:
        return {}


def aircraft(key, sent=""):
    """(drawing, type designator such as B738) of an aircraft. The register knows Australian ones. Others say their class themselves,
    though not all do. Blank when unknown."""
    kind, model = _register().get(registration(key)[3:], ("", ""))
    return REGISTER.get(kind) or SENT.get(sent, ""), model


def ship(v):
    """The drawing for a ship, from the type it sends. Blank when it sends none."""
    kind = v.get("cls", "")
    return {"Navigation aid": "buoy", "Base station": "mast"}.get(kind) or SHIPS.get(v.get("type", ""), "")


# ---------------------------------------------------------------- the drawings
def both(*half):
    """A whole outline from its right half."""
    return [*half, *((-x, y) for x, y in half[::-1] if x)]


def box(x, y, w, h):
    return [(x, y), (x + w, y), (x + w, y + h), (x, y + h)]


HULL = [(-11, 2.5), (11, 2.5), (8.5, 8), (-9, 8)]
# {name: (filled outlines, circles (x, y, r), lines (x1, y1, x2, y2))}
DRAWN = {
    # swept wings with four engines, swept wings, and a straight wing with a propeller
    "plane-big": ([both((0, -11), (1.8, -8.5), (1.8, -3.6), (11, 3.4), (11, 5.4), (1.8, 2.6), (1.3, 7.2), (4.6, 9.6), (4.6, 11), (0, 10)),
                   *(box(s * x - 0.9, y, 1.8, 3.4) for s in (-1, 1) for x, y in ((4.6, -2.9), (7.9, -0.3)))], [], []),
    "plane": ([both((0, -9), (1.3, -7), (1.3, -2.4), (8.6, 2.8), (8.6, 4.5), (1.3, 2.5), (0.9, 6.2), (3.4, 8), (3.4, 9.3), (0, 8.4))], [], []),
    "plane-small": ([both((0, -5.6), (1.1, -5), (1.1, -3), (8, -2.6), (8, -0.2), (1.1, 0.2), (0.6, 5), (2.9, 5.2), (2.9, 6.8), (0, 6.9))], [], [(-2.6, -6.6, 2.6, -6.6)]),
    "helicopter": ([both((0, -7), (2.4, -5.6), (3.2, -2), (2.6, 1.6), (1, 3.4), (1, 9), (0, 9)), box(-3.4, 8, 6.8, 2.2)], [], [(-8.4, -9.6, 8.4, 6.8), (8.4, -9.6, -8.4, 6.8)]),
    "glider": ([both((0, -6), (0.9, -4.6), (0.9, -2), (11, -1.2), (11, 0), (0.9, 0.5), (0.4, 5.6), (2.6, 6), (2.6, 7.2), (0, 7.2))], [], []),
    "balloon": ([box(-1.9, 6.8, 3.8, 3.2)], [(0, -3, 7)], [(-4.2, 2.6, -1.7, 6.8), (4.2, 2.6, 1.7, 6.8)]),
    "drone": ([box(-2.4, -2.4, 4.8, 4.8)], [(s * 6.5, t * 6.5, 2.9) for s in (-1, 1) for t in (-1, 1)], [(-6.5, -6.5, 6.5, 6.5), (6.5, -6.5, -6.5, 6.5)]),
    # ships
    "cargo": ([HULL, box(-9.5, -7, 3.6, 8.6), box(-4.6, -1.8, 3.8, 3.4), box(-0.2, -1.8, 3.8, 3.4), box(4.2, -1.8, 3.8, 3.4), box(-4.6, -5.8, 3.8, 3.4), box(-0.2, -5.8, 3.8, 3.4)], [], []),
    "tanker": ([HULL, box(-9.5, -7, 3.6, 8.6)], [(-2, 0, 2.2), (3, 0, 2.2), (7.4, 0.6, 1.6)], []),
    "ferry": ([HULL, box(-9, -1.4, 17, 3), box(-7.5, -4.8, 13.5, 2.6), box(-3.5, -9, 3.4, 3.4)], [], []),
    "sailing": ([[(-8, 5.5), (8.5, 5.5), (5.5, 9), (-6, 9)], [(0.8, -10.5), (0.8, 4), (8, 4)], [(-0.8, -7), (-0.8, 4), (-6.5, 4)]], [], []),
    "fishing": ([[(-10, 1.5), (-3, 3.2), (4, 3), (11, 0), (8, 8), (-8.5, 8)], box(1.8, -3.6, 4.6, 5.6)], [], [(-3.5, 2.5, -3.5, -9.5), (-3.5, -8.5, -10, -2), (-10, -2, -10, 1)]),
    "tug": ([[(-9, 2.5), (9.5, 1), (7.5, 8), (-8, 8)], box(-1, -2.6, 7, 4.2), box(0.6, -7, 4.2, 3.4), box(-5.6, -4.8, 2.8, 6.2)], [], []),
    "motorboat": ([[(-10, 1.5), (11, 0.5), (6, 7), (-9, 7)], [(-5, 0.4), (-2.5, -4.4), (2.2, -4.4), (5.4, 0)]], [], []),
    "warship": ([[(-11, 3), (11, 1.6), (8.5, 8), (-10, 8)], [(-5, 1.6), (-3.6, -3.6), (1.8, -3.6), (3, 1.6)], box(4.6, -0.8, 2.8, 2)], [], [(-0.8, -3.6, -0.8, -10), (-3, -7.6, 1.4, -7.6), (7, 0, 10.5, -1.2)]),
    "rescue": ([box(-1.7, -7, 3.4, 14), box(-7, -1.7, 14, 3.4)], [], []),
    "buoy": ([both((0, -7), (2.4, -7), (4.6, 3)), [(-8, 4.4), (8, 4.4), (5.5, 8.5), (-5.5, 8.5)]], [(0, -9.2, 1.5)], []),
    "mast": ([both((0, -5), (0.9, -5), (4.6, 9), (2.9, 9), (0, -1))], [(0, -7.4, 1.8)], [(-5.4, -10.6, -5.4, -4.2), (5.4, -10.6, 5.4, -4.2), (-2.6, 5, 2.6, 5)])}
FIXED = {"balloon", "drone"}            # look the same from every side, so they need no heading


def draw(p, q, name, colour, size=1.0, turn=0.0):
    """Paint one of the drawings at q."""
    from PyQt6.QtCore import QPointF, Qt
    from PyQt6.QtGui import QColor, QPen, QPolygonF
    outlines, circles, lines = DRAWN[name]
    p.save()
    p.translate(q)
    p.rotate(turn)
    p.scale(size, size)
    for x1, y1, x2, y2 in lines:
        for pen in (QPen(QColor(0, 0, 0, colour.alpha() * 3 // 4), 2.6), QPen(colour, 1.5)):
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            p.setPen(pen)
            p.drawLine(QPointF(x1, y1), QPointF(x2, y2))
    p.setPen(QPen(QColor(0, 0, 0, colour.alpha() * 3 // 4), 0.8))
    p.setBrush(colour)
    for o in outlines:
        p.drawPolygon(QPolygonF([QPointF(x, y) for x, y in o]))
    for x, y, r in circles:
        p.drawEllipse(QPointF(x, y), r, r)
    p.restore()


@functools.lru_cache(100)
def icon(name):
    """The drawing for a table cell, as a QIcon, or None."""
    from PyQt6.QtCore import QPointF
    from PyQt6.QtGui import QColor, QImage, QPainter
    from . import logos
    if name not in DRAWN:
        return None
    im = QImage(44, 44, QImage.Format.Format_ARGB32_Premultiplied)
    im.fill(QColor(0, 0, 0, 0))
    p = QPainter(im)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    draw(p, QPointF(22, 22), name, QColor("#cfd4dd"), 1.85)
    p.end()
    return logos.icon(im)
