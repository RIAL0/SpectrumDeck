"""The map: draws saved vector maps under aircraft, ships and your own position. Also the box that downloads maps."""
import math
import os
import sqlite3
import threading
import time
from collections import OrderedDict

from PyQt6.QtCore import QPointF, QRectF, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QImage, QKeySequence, QPainter, QPainterPath, QPen, QPolygonF, QShortcut
from PyQt6.QtWidgets import QComboBox, QFormLayout, QFrame, QHBoxLayout, QLabel, QSizePolicy, QWidget

from . import maps, routes, shapes
from .dialogs import Box, KeyButton, fill, table
from .theme import AMBER, DIM, PANEL, RAISED
from .theme import LINE as EDGE

TILE = 512
SEA, LAND, GREEN, TOWN, LINE = "#152433", "#23272e", "#25302a", "#2a2e36", "#5a5268"
ROADS = {"highway": ("#77694a", 2.4, 3), "major_road": ("#4c515c", 1.5, 7), "minor_road": ("#3a3f49", 1.0, 11), "aeroway": ("#58708a", 3.0, 9),
         "ferry": ("#31506b", 1.0, 8), "rail": ("#3d3a44", 1.0, 10)}      # colour, width, first zoom
GREENS = {"park", "forest", "wood", "national_park", "nature_reserve"}
TOWNS = {"residential", "industrial", "commercial"}
CITIES = [("Melbourne", -37.8136, 144.9631), ("Sydney", -33.8688, 151.2093), ("Brisbane", -27.4698, 153.0251), ("Adelaide", -34.9285, 138.6007),
          ("Perth", -31.9523, 115.8613), ("Hobart", -42.8821, 147.3272), ("Darwin", -12.4634, 130.8456), ("Canberra", -35.2809, 149.13),
          ("Auckland", -36.8509, 174.7645)]


def draw_tile(got, z, x, y):
    """(image, place names) for one square of the map, from the tile itself or from a part of a larger one."""
    tz, tx, ty, raw = got
    up = z - tz
    found = maps.layers(raw, {"earth", "landuse", "water", "boundaries", "roads", "places", "pois"})
    img = QImage(TILE, TILE, QImage.Format.Format_RGB32)
    img.fill(QColor(SEA))
    p = QPainter(img)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    names = []

    def trace(rows, extent, closed):
        """Paths of a few features each. The window can only draw between two calls into Qt, so none of them may take long."""
        for i in range(0, len(rows), 12):
            yield outline(rows[i:i + 12], extent, closed)

    def outline(rows, extent, closed):
        k = TILE * (1 << up) / extent
        ox, oy = (x - (tx << up)) * TILE, (y - (ty << up)) * TILE
        path = QPainterPath()
        for geo in rows:
            for s in maps.shapes(geo):
                q = s * k - (ox, oy)
                if len(q) < 2 or q[:, 0].max() < -8 or q[:, 1].max() < -8 or q[:, 0].min() > TILE + 8 or q[:, 1].min() > TILE + 8:
                    continue
                if len(q) > 8:                          # leave out points closer than a pixel
                    r = q.round()
                    keep = (r[1:] != r[:-1]).any(axis=1)
                    q = q[[True, *keep[:-1].tolist(), True]]
                path.addPolygon(QPolygonF([QPointF(a, b) for a, b in q.tolist()]))
                if closed:
                    path.closeSubpath()
        return path

    def area(layer, colour, ok=lambda a: True):
        if layer in found:
            extent, rows = found[layer]
            for path in trace([g for a, t, g in rows if t == 3 and ok(a)], extent, True):
                p.fillPath(path, QColor(colour))

    def lines(layer, colour, width, ok, dash=False):
        if layer in found:
            extent, rows = found[layer]
            pen = QPen(QColor(colour), width)
            if dash:
                pen.setStyle(Qt.PenStyle.DashLine)
            for path in trace([g for a, t, g in rows if t == 2 and ok(a)], extent, False):
                p.strokePath(path, pen)
    area("earth", LAND)
    area("landuse", GREEN, lambda a: a.get("kind") in GREENS)
    area("landuse", TOWN, lambda a: a.get("kind") in TOWNS)
    area("landuse", "#2c3440", lambda a: a.get("kind") == "aerodrome")
    area("water", SEA)
    if z >= 7:
        lines("water", SEA, 1.3, lambda a: a.get("kind_detail") in ("river", "canal"))
    for kind in ("ferry", "rail", "minor_road", "aeroway", "major_road", "highway"):
        colour, width, first = ROADS[kind]
        if z >= first:
            lines("roads", colour, width * (1 + max(0, z - 10) * 0.15), lambda a: a.get("kind") == kind)
    lines("boundaries", LINE, 1.2, lambda a: a.get("kind") in ("country", "region"), True)
    p.end()
    for layer in ("places", "pois"):
        extent, rows = found.get(layer, (1, []))
        for a, t, g in rows:
            name = a.get("name:en") or a.get("name")
            airport = layer == "pois" and a.get("kind") == "aerodrome" and z >= 8 and (a.get("iata") or z >= 11)
            if t != 1 or not name or not (airport or layer == "places" and a.get("kind") in ("country", "region", "locality")):
                continue
            if not airport and float(a.get("min_zoom", 0) or 0) > z + 1:
                continue
            for s in maps.shapes(g):
                wx, wy = (tx + s[0][0] / extent) / (1 << tz), (ty + s[0][1] / extent) / (1 << tz)
                if int(wx * (1 << z)) == x and int(wy * (1 << z)) == y:
                    size = {"country": 30, "region": 20}.get(a.get("kind"), int(a.get("population_rank") or 0))
                    names.append((f"{name} ({a['iata']})" if airport and a.get("iata") else name, float(wx), float(wy),
                                  6 if airport else size, "airport" if airport else a.get("kind")))
    return img, names


def satellite(p, q, colour, size=1.0):
    """A small satellite at q: a body between two solar panels."""
    p.save()
    p.translate(q)
    p.rotate(-35)
    p.scale(size, size)
    p.setPen(QPen(colour, 1.4))
    p.drawLine(QPointF(-4, 0), QPointF(4, 0))
    p.setPen(QPen(QColor(0, 0, 0, colour.alpha() * 3 // 4), 0.8))
    p.setBrush(colour)
    for box in (QRectF(-2.4, -3.2, 4.8, 6.4), QRectF(-10, -2.6, 6, 5.2), QRectF(4, -2.6, 6, 5.2)):
        p.drawRect(box)
    for x in (-7, 7):
        p.drawLine(QPointF(x, -2.6), QPointF(x, 2.6))
    p.restore()


class MapView(QWidget):
    """Drag to move, scroll or + and - to zoom. Follows what it shows until you move it. Click a dot to pick it."""
    drawn, picked = pyqtSignal(), pyqtSignal(object)

    def __init__(self, win):
        super().__init__()
        self.win, self.points, self.me = win, [], None
        self.shapes = {}                        # {key: a drawing of shapes.py}
        self.mark = ""                          # "plane" or "satellite". Anything else is drawn as a dot
        self.cx, self.cy, self.scale, self.auto = *maps.world(-37.81, 144.96), 512 * 2 ** 7.0, True
        self.tiles, self.want, self.grab, self.empty = OrderedDict(), [], None, "Positions appear here"
        self.lock, self.have, self.alive, self.fresh = threading.Lock(), threading.Event(), True, True
        self.any = bool(maps.saved())
        self.worker = None
        self.drawn.connect(self.update)
        self.setMouseTracking(False)
        self.bar = []
        for text, slot, tip in (("+", lambda: self.zoom(2), "Zoom in (Page Up)"), ("−", lambda: self.zoom(0.5), "Zoom out (Page Down)"),
                                ("Fit (J)", self.follow, "Show everything again"), ("Wide (W)", self.widen, "Hide or show the panel beside the map"),
                                ("Maps (G)", self.choose, "Download maps for use without internet"),
                                ("Set place (S)", lambda: self.place(), "Say where you are, for when no GPS does")):
            b = KeyButton(text)
            b.setParent(self)
            b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            b.setToolTip(tip)
            b.setStyleSheet("QPushButton { padding:4px 9px; font-size:14px }")
            b.clicked.connect(lambda _, f=slot: f())
            b.adjustSize()
            self.bar.append(b)
        self.bar[3].setCheckable(True)
        self.bar[5].hide()
        self.place = lambda: None               # set by the page
        self.offer = QFrame(self)               # along the bottom while no map is saved
        self.offer.setObjectName("offer")
        self.offer.setStyleSheet(f"#offer {{ background:{RAISED}; border:1px solid {EDGE}; border-radius:4px }} QLabel {{ background:transparent; font-size:14px }} QPushButton {{ padding:4px 9px; font-size:14px }}")
        row = QHBoxLayout(self.offer)
        row.setContentsMargins(10, 5, 5, 5)
        row.setSpacing(6)
        words = QLabel("There is no background map yet.")
        words.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        row.addWidget(words, 1)
        self.b_get, no = KeyButton("Get map"), KeyButton("Not now")
        for b, slot in ((self.b_get, self.get_map), (no, self.no_map)):
            b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            b.clicked.connect(lambda _, f=slot: f())
            row.addWidget(b)
        self.offer.ensurePolished()
        for b in (self.b_get, no):
            b.ensurePolished()
        for b in (self.b_get, no):
            b.setFixedWidth(max(self.b_get.sizeHint().width(), no.sizeHint().width()))
        self.offer.hide()
        self.wide = lambda on: None             # set by the page
        self.pick, self.behind, self.hidden = None, 0, False    # the picked dot; how much of the track is past; keep your place off the screen
        self.look = None                        # (lat, lon, km across) to open on
        self.track, self.far = None, 400        # a line of (lat, lon) to draw; how near (km) things must be to keep you in view

    # ---- tiles, drawn on a thread of their own ----
    def work(self):
        store = None
        while self.alive:
            if self.fresh:
                self.fresh = False
                if store:
                    store.close()
                store = maps.Store()
            with self.lock:
                key = self.want.pop() if self.want else None
            if key is None:
                self.have.wait(1)
                self.have.clear()
                continue
            try:
                got = store.find(*key)
                out = draw_tile(got, *key) if got else (None, [])
            except (sqlite3.Error, ValueError, IndexError, KeyError, OSError, EOFError):
                out = (None, [])                # a damaged tile stays blank
            with self.lock:
                self.tiles[key] = out
                while len(self.tiles) > 90:     # 1 MB each
                    self.tiles.popitem(last=False)
            if self.alive:
                self.drawn.emit()
        if store:
            store.close()

    def stop(self):
        self.alive = False
        self.have.set()
        if self.worker:
            self.worker.join(5)

    def reload(self):
        """The saved maps changed."""
        with self.lock:
            self.tiles.clear()
            self.want.clear()
        self.any, self.fresh = bool(maps.saved()), True
        self.lay()
        self.have.set()
        self.update()

    # ---- moving ----
    def spot(self, lat, lon):
        x, y = maps.world(lat, lon)
        return QPointF(self.width() / 2 + (x - self.cx) * self.scale, self.height() / 2 + (y - self.cy) * self.scale)

    def centre(self):
        return maps.latlon(self.cx, self.cy)

    room = 1.0                      # smaller shows more around what is on the map

    def fit(self):
        """Move only when something is outside the view or everything has shrunk into a corner, so the map keeps still."""
        spots = [(q[1], q[2]) for q in self.points]
        if self.me and (not spots or min(maps.distance(self.me, s)[0] for s in spots) < self.far):
            spots.append(self.me[:2])
        if not spots:
            return
        w, h = max(self.width(), 100), max(self.height(), 100)
        q = [maps.world(*s) for s in spots]
        x0, x1, y0, y1 = min(a for a, _ in q), max(a for a, _ in q), min(b for _, b in q), max(b for _, b in q)
        least = (40 if len(spots) > 1 or self.points else 12) / 40030 / max(0.1, math.cos(math.radians(spots[0][0])))
        dx, dy = max(x1 - x0, least), max(y1 - y0, least * h / w)
        scale = max(240.0, min((w - 120) / dx, (h - 70) / dy) * self.room)
        inside = all(30 < self.spot(*s).x() < w - 30 and 24 < self.spot(*s).y() < h - 16 for s in spots)
        if not inside or not 0.5 < scale / self.scale < 2.5:
            self.cx, self.cy, self.scale = (x0 + x1) / 2, (y0 + y1) / 2, min(scale * 0.85, TILE * 2 ** 15)

    def follow(self):
        self.look = None
        self.auto, self.scale = True, 1.0
        if not self.points and not self.me:
            self.home()
        self.update()

    def home(self):
        """Nothing to show yet: the middle of the most detailed saved map."""
        m = maps.saved()
        self.scale = TILE * 2 ** 7.0
        if m:
            b = m[0]["bounds"]
            self.cx, self.cy = maps.world((b[1] + b[3]) / 2, (b[0] + b[2]) / 2)
            self.scale = min(TILE * 2 ** 14, 0.9 * self.width() / max(1e-6, (b[2] - b[0]) / 360))

    def zoom(self, k, at=None):
        self.auto = False
        new = min(TILE * 2 ** 16, max(200.0, self.scale * k))
        if at is not None:                      # keep the place under the pointer where it is
            dx, dy = at.x() - self.width() / 2, at.y() - self.height() / 2
            self.cx += dx / self.scale - dx / new
            self.cy += dy / self.scale - dy / new
        self.scale = new
        self.update()

    def widen(self):
        self.wide(self.bar[3].isChecked())

    def choose(self):
        MapsBox(self.win, self).exec()

    def wheelEvent(self, ev):
        self.zoom(2 ** (ev.angleDelta().y() / 240), ev.position())

    def mousePressEvent(self, ev):
        self.grab = ev.position(), self.cx, self.cy

    def mouseMoveEvent(self, ev):
        if self.grab:
            d = ev.position() - self.grab[0]
            if self.auto and d.manhattanLength() < 6:
                return
            self.auto = False
            self.cx, self.cy = self.grab[1] - d.x() / self.scale, min(1, max(0, self.grab[2] - d.y() / self.scale))
            self.update()

    def mouseReleaseEvent(self, ev):
        still, self.grab = self.grab and (ev.position() - self.grab[0]).manhattanLength() < 6, None
        if still:
            near = min(((self.spot(q[1], q[2]) - ev.position()).manhattanLength(), k) for k, q in enumerate(self.points)) if self.points else (99, 0)
            if near[0] < 28:
                self.picked.emit(self.points[near[1]][5])

    def line(self, p, places, pen, every=0):
        """A line over the ground, broken where it leaves one edge of the world map, with arrowheads along it."""
        path, spots = QPainterPath(), [self.spot(*q) for q in places]
        for k, q in enumerate(spots):
            if k and abs(places[k][1] - places[k - 1][1]) < 180:
                path.lineTo(q)
            else:
                path.moveTo(q)
        p.strokePath(path, pen)
        for k in range(every, len(spots), every) if every else ():
            d = spots[k] - spots[k - 1]
            long = math.hypot(d.x(), d.y())
            if abs(places[k][1] - places[k - 1][1]) < 180 and long > 0.3:
                x, y, q = d.x() / long, d.y() / long, spots[k]
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(pen.color())
                p.drawPolygon(QPolygonF([q + QPointF(5 * x, 5 * y), q + QPointF(-4 * x - 4 * y, -4 * y + 4 * x), q + QPointF(-4 * x + 4 * y, -4 * y - 4 * x)]))

    def placing(self, on):
        """A tab where you can say where you are, and that offers a map when there is none."""
        if len(self.bar) > 5:
            self.bar[5].setVisible(on)
        self.offering = on
        self.lay()

    offering = False

    def get_map(self):
        """Around your place, so that comes first."""
        if not self.me and not self.hidden:
            self.place()
        MapsBox(self.win, self, bool(self.me)).exec()

    def no_map(self):
        """Maps (G) stays there for later."""
        self.win.settings["no_map_offer"] = True
        self.lay()

    def lay(self):
        """The buttons at the top right, one size where there is room, and the offer at the bottom."""
        self.offer.setVisible(self.offering and not self.any and not self.win.settings.get("no_map_offer"))
        self.offer.setGeometry(6, self.height() - self.offer.sizeHint().height() - 6, self.width() - 12, self.offer.sizeHint().height())
        row = [b for b in self.bar if not b.isHidden()]
        for b in row:
            b.ensurePolished()
        need = [b.sizeHint().width() for b in row]
        even = need[:2] + [max(need[2:], default=0)] * len(need[2:])
        room = self.width() - 12 - 4 * (len(row) - 1)
        wide = even if sum(even) <= room else need if sum(need) <= room else [max(20, int(n * room / sum(need))) for n in need]
        x = self.width() - 6
        for b, w in zip(reversed(row), reversed(wide)):
            b.setFixedWidth(w)
            x -= w
            b.move(x, 6)
            x -= 4

    def resizeEvent(self, _):
        self.lay()

    # ---- drawing ----
    def background(self, p):
        """Draw the squares that are ready, ask for the rest, and return the place names."""
        if self.worker is None:
            self.worker = threading.Thread(target=self.work, daemon=True, name="map")
            self.worker.start()
        z = max(0, min(16, round(math.log2(self.scale / TILE))))
        n, w, h = 1 << z, self.width(), self.height()
        side = self.scale / n
        x0, y0 = self.cx - w / 2 / self.scale, self.cy - h / 2 / self.scale
        need, names = [], []
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        with self.lock:
            for tx in range(math.floor(x0 * n), math.floor((x0 + w / self.scale) * n) + 1):
                for ty in range(max(0, math.floor(y0 * n)), min(n - 1, math.floor((y0 + h / self.scale) * n)) + 1):
                    key = z, tx % n, ty
                    left, top = round((tx / n - x0) * self.scale), round((ty / n - y0) * self.scale)
                    to = QRectF(left, top, round((tx / n - x0) * self.scale + side) - left, round((ty / n - y0) * self.scale + side) - top)
                    got = self.tiles.get(key)
                    if got is None:
                        need.append(key)
                        for up in range(1, z + 1):      # meanwhile, a blurred part of a square that is ready
                            big = self.tiles.get((z - up, key[1] >> up, ty >> up))
                            if big and big[0]:
                                s = TILE / (1 << up)
                                p.drawImage(to, big[0], QRectF((key[1] % (1 << up)) * s, (ty % (1 << up)) * s, s, s))
                                break
                        continue
                    self.tiles.move_to_end(key)
                    if got[0]:
                        p.drawImage(to, got[0])
                        names += got[1]
            self.want = need
        if need:
            self.have.set()
        return names

    def grid(self, p):
        from .ui import DIM
        w, h = self.width(), self.height()
        north, west = maps.latlon(self.cx - w / 2 / self.scale, max(0, self.cy - h / 2 / self.scale))
        south, east = maps.latlon(self.cx + w / 2 / self.scale, min(1, self.cy + h / 2 / self.scale))
        step = next((s for s in (0.01, 0.02, 0.05, 0.1, 0.2, 0.5, 1, 2, 5, 10, 20) if s / 360 * self.scale > 70), 45)
        for k in range(math.floor(south / step), math.ceil(north / step) + 1):
            y = self.spot(k * step, west).y()
            p.setPen(QColor("#2a2e36"))
            p.drawLine(QPointF(0, y), QPointF(w, y))
            p.setPen(QColor(DIM))
            p.drawText(QPointF(4, y - 3), f"{k * step:g}")
        for k in range(math.floor(west / step), math.ceil(east / step) + 1):
            x = self.spot(self.centre()[0], k * step).x()
            p.setPen(QColor("#2a2e36"))
            p.drawLine(QPointF(x, 0), QPointF(x, h))
            p.setPen(QColor(DIM))
            p.drawText(QPointF(x + 3, h - 4), f"{k * step:g}")

    def paintEvent(self, _):
        from .ui import AMBER, DIM, GREEN, PANEL, TEXT, font
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.fillRect(self.rect(), QColor(PANEL))
        w, h = self.width(), self.height()
        if self.hidden and not self.points:
            p.setPen(QColor(DIM))
            p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "Your place is hidden")
            return
        if self.look:                           # done here, once the map has its real size
            lat, lon, km = self.look
            self.look, self.auto = None, False
            self.cx, self.cy = maps.world(lat, lon)
            self.scale = max(200.0, w * 40075 * math.cos(math.radians(lat)) / km)
        if self.auto:
            self.fit()
        p.setFont(font(12))
        fm, taken = p.fontMetrics(), [QRectF(b.geometry()) for b in self.bar if not b.isHidden()]
        if self.any:
            names = self.background(p)
        else:
            names = []
            if self.points or self.me:
                self.grid(p)
        shown = [(self.spot(a, o), name, track, age, key, ahead) for name, a, o, track, age, key, ahead in self.points]
        tags = []
        for q, name, *_ in shown:                             # these labels win over place names
            wide = fm.horizontalAdvance(name)
            off = 12 if self.mark or self.shapes else 8
            for box in (QRectF(q.x() + off, q.y() - 19, wide, 16), QRectF(q.x() + off, q.y() + 3, wide, 16), QRectF(q.x() - off - wide, q.y() - 19, wide, 16),
                        QRectF(q.x() - off - wide, q.y() + 3, wide, 16)):
                if name and 0 < box.left() and box.right() < w and not any(box.intersects(t) for t in taken):
                    taken.append(box)
                    tags.append(box)
                    break
            else:
                tags.append(None)                               # no room: zoom in to see it
        taken += [QRectF(q.x() - 5, q.y() - 5, 10, 10) for q, *_ in shown]
        for name, x, y, size, kind in sorted(names, key=lambda v: -v[3]):
            q = QPointF(w / 2 + (x - self.cx) * self.scale, h / 2 + (y - self.cy) * self.scale)
            box = QRectF(q.x() - fm.horizontalAdvance(name) / 2 - 3, q.y() - 8, fm.horizontalAdvance(name) + 6, 16)
            if box.right() < 0 or box.left() > w or any(box.intersects(t) for t in taken):
                continue
            taken.append(box)
            p.setPen(QColor(0, 0, 0, 170))
            p.drawText(box.translated(1, 1), Qt.AlignmentFlag.AlignCenter, name)
            p.setPen(QColor("#8fb7d6" if kind == "airport" else "#c3c7cf" if size >= 9 else "#8d939e"))
            p.drawText(box, Qt.AlignmentFlag.AlignCenter, name)
        if self.track:
            if self.behind:
                self.line(p, self.track[:self.behind + 1], QPen(QColor("#4c7a59"), 1.2, Qt.PenStyle.DashLine))
            self.line(p, self.track[self.behind:], QPen(QColor(GREEN), 1.4), 16)
        if self.me:
            q = self.spot(*self.me[:2])
            c = QColor("#5ab4ff" if self.me[2] else "#7f8792")
            p.setPen(QPen(QColor("white"), 2))
            p.setBrush(c)
            p.drawEllipse(q, 6, 6)
        for *_, key, ahead in shown:
            if ahead and key != self.pick:
                self.line(p, ahead, QPen(QColor("#6cc7dc"), 1), len(ahead) - 1)
        for (q, name, track, age, key, _), box in zip(shown, tags):
            c = QColor(GREEN if key == self.pick else AMBER)
            c.setAlpha(255 if age < 30 else 110)
            shape = self.shapes.get(key, "")
            if self.mark == "plane" and (track is not None or shape in shapes.FIXED):       # one without a heading yet stays a dot
                shapes.draw(p, q, shape or "plane", c, 1.35 if key == self.pick else 1.05, 0 if shape in shapes.FIXED else track)
            elif shape and self.mark != "plane":                # a ship, with a line the way it goes
                big = 1.15 if key == self.pick else 0.85
                if track is not None:
                    r = math.radians(track)
                    p.setPen(QPen(c, 2))
                    p.drawLine(q, QPointF(q.x() + 24 * big * math.sin(r), q.y() - 24 * big * math.cos(r)))
                shapes.draw(p, q, shape, c, big)
            elif self.mark == "satellite":
                satellite(p, q, c, 1.1 if key == self.pick else 0.8 if len(shown) <= 60 else 0.5)
            else:
                p.setPen(QPen(c, 2))
                p.setBrush(c)
                size = 5.5 if key == self.pick else 3.5
                p.drawEllipse(q, size, size)
                if track is not None:
                    r = math.radians(track)
                    p.drawLine(q, QPointF(q.x() + 16 * math.sin(r), q.y() - 16 * math.cos(r)))
            if box:
                p.setPen(QColor(0, 0, 0, 190))
                p.drawText(box.translated(1, 1), Qt.AlignmentFlag.AlignCenter, name)
                p.setPen(QColor(TEXT if age < 30 else DIM))
                p.drawText(box, Qt.AlignmentFlag.AlignCenter, name)
        px = self.scale / 40075 / max(0.05, math.cos(math.radians(self.centre()[0])))       # pixels per km
        km = next((k for k in (0.1, 0.2, 0.5, 1, 2, 5, 10, 20, 50, 100, 200, 500, 1000, 2000) if k * px > 50), 5000)
        if self.any or shown or self.me:
            p.setPen(QPen(QColor(TEXT), 2))
            p.drawLine(QPointF(w - 12 - km * px, h - 10), QPointF(w - 12, h - 10))
            p.drawText(QRectF(w - 92, h - 30, 80, 16), Qt.AlignmentFlag.AlignRight, f"{km:g} km")
        else:
            p.setPen(QColor(DIM))
            p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, self.empty if not self.offer.isHidden() else f"{self.empty}\nPress Maps to download a background map")
        if self.any:
            p.setFont(font(10))
            p.setPen(QColor(DIM))
            p.drawText(QPointF(6, h - 6), maps.CREDIT)


class MapsBox(Box):
    """Saved maps, and downloading more."""

    def __init__(self, win, view, at_once=False):
        """at_once: look up the size of a map around you right away."""
        super().__init__(win, "Offline maps", 760, 480)
        self.view, self.job, self.plan, self.halt = view, None, None, threading.Event()
        self.t = table(["Map", "Area", "Size", "Downloaded"])
        self.v.addWidget(self.t, 1)
        form = QFormLayout()
        self.where, self.area = QComboBox(), QComboBox()
        self.where.setEditable(True)
        self.spots = {}
        if view.me:
            self.spots["My position"] = view.me[:2]
        if not view.auto or view.points:
            self.spots["Middle of the map on screen"] = view.centre()
        self.spots.update({n: (a, o) for n, a, o in CITIES})
        self.where.addItems(self.spots)
        self.area.addItems([a[0] for a in maps.AREAS])
        self.area.setCurrentIndex(1)
        self.where.editTextChanged.connect(self.forget)
        self.area.currentIndexChanged.connect(self.forget)
        form.addRow("Around", self.where)
        form.addRow("Area", self.area)
        self.v.addLayout(form)
        row = QFormLayout()
        self.opens = QComboBox()
        self.opens.addItems(["Nearest city", "World", *(n for n, _, _ in CITIES)])
        self.opens.setCurrentText(win.settings.get("sat_map", "Nearest city"))
        self.opens.textActivated.connect(lambda n: win.settings.update(sat_map=n))
        row.addRow("Satellite map opens on", self.opens)
        self.v.addLayout(row)
        self.note = QLabel()
        self.note.setWordWrap(True)
        self.v.addWidget(self.note)
        self.b_get, self.b_remove, _ = self.buttons(("Check size (G)", self.go), None, ("Remove (R)", self.remove), ("Close (Esc)", self.accept))
        self.hint()
        self.refresh()
        self.clock = QTimer(self)
        self.clock.timeout.connect(self.poll)
        self.clock.start(200)
        if at_once:
            self.go()

    def hint(self):
        self.note.setText("Pick a place, or type a latitude and longitude such as -37.81, 144.96. Downloading needs internet once. "
                          "After that the map works offline.")

    def refresh(self):
        self.maps = maps.saved()
        fill(self.t, [(m["name"], m["area"], f"{m['size'] / 1e6:.0f} MB", m["made"]) for m in self.maps])

    def forget(self, *_):
        if not self.job and self.plan:
            self.plan = None
            self.b_get.setText("Check size (G)")
            self.hint()

    def target(self):
        """(name, lat, lon) or None"""
        text = self.where.currentText().strip()
        if text in self.spots:
            return (text, *self.spots[text])
        try:
            la, lo = (float(v) for v in text.replace(",", " ").split())
        except ValueError:
            return None
        return (f"{la:.2f}, {lo:.2f}", la, lo) if abs(la) <= 85 and abs(lo) <= 180 else None

    def go(self):
        if self.job:                            # the button reads Cancel
            self.halt.set()
            return
        to = self.target()
        if to is None:
            self.note.setText("That place isn't in the list. Type a latitude and longitude, such as -37.81, 144.96.")
            return
        name, la, lo = to
        area, km, z = maps.AREAS[self.area.currentIndex()]
        kind = area.split(":")[0].split(",")[0]
        self.halt.clear()
        self.state = {"text": "Starting", "done": None, "error": None}
        s, p = self.state, self.plan
        if name in ("My position", "Middle of the map on screen"):
            name = f"{la:.2f}, {lo:.2f}"

        def run():
            try:
                if p is None:
                    box = maps.bounds(la, lo, km) if km else (-180, -85, 180, 85)
                    s["done"] = "plan", maps.plan(box, z, lambda t: s.update(text=t), self.halt.is_set)
                else:
                    maps.fetch(p, "World" if not km else f"{name} {kind.lower()}", area, lambda n: s.update(
                        text=f"Downloading: {n / 1e6:.0f} of {p.bytes / 1e6:.0f} MB"), self.halt.is_set)
                    s["done"] = "map", None
            except maps.Cancelled:
                s["error"] = "Cancelled. Nothing was saved."
            except (OSError, ValueError, sqlite3.Error) as e:
                s["error"] = f"That didn't work: {getattr(e, 'reason', None) or e}. Check the internet connection and try again."
        self.job = threading.Thread(target=run, daemon=True)
        self.job.start()
        self.b_get.setText("Cancel (G)")
        for w in (self.where, self.area, self.b_remove):
            w.setEnabled(False)

    def poll(self):
        if not self.job:
            return
        s = self.state
        if self.job.is_alive():
            self.note.setText(s["text"])
            return
        self.job, self.plan = None, None
        for w in (self.where, self.area, self.b_remove):
            w.setEnabled(True)
        if s["error"]:
            self.note.setText(s["error"])
        elif s["done"][0] == "plan":
            self.plan = s["done"][1]
            st = os.statvfs(os.path.expanduser("~"))
            free = st.f_bavail * st.f_frsize
            if self.plan.bytes * 1.3 > free - 1e9:
                self.note.setText(f"This map is {self.plan.bytes / 1e6:.0f} MB, and the disk is nearly full.")
                self.plan = None
            else:
                self.note.setText(f"This map is about {max(1, self.plan.bytes / 1e6):.0f} MB. Press Download to save it.")
        else:
            self.note.setText("Saved. This map now works without internet.")
            self.refresh()
            self.view.reload()
            if not self.view.points and not self.view.me:
                self.view.home()
        self.b_get.setText("Download (G)" if self.plan else "Check size (G)")

    def remove(self):
        r = self.t.currentRow()
        if 0 <= r < len(self.maps) and self.ask("Remove map", f"Delete the map \"{self.maps[r]['name']}\" from this computer?"):
            os.remove(self.maps[r]["path"])
            self.refresh()
            self.view.reload()

    def done(self, r):
        self.halt.set()                         # closing the box cancels a download
        self.clock.stop()
        super().done(r)


class RouteMap(MapView):
    """One flight's way over the ground. Your own place is never on it."""

    def __init__(self, win):
        super().__init__(win)
        self.mark, self.track, self.empty = "plane", [], "No route"
        self.close = []                         # places to keep in view. Empty: the whole route
        for b in self.bar[3:]:
            b.hide()
        self.bar = self.bar[:3]

    def fit(self):
        """Around the aircraft and the airport it is near, or the whole line: over a long distance that bends past its ends."""
        dots = self.points
        if self.close:
            r = 0.4 if len(self.close) > 1 else 1.3        # degrees around each. With no airport near, enough to see some towns
            self.points = [("", lat + a, lon + b) for lat, lon in self.close for a, b in ((r, 0), (-r, 0), (0, 2 * r), (0, -2 * r))]
        else:
            self.points = [("", *q) for q in self.track] or dots
        super().fit()
        self.points = dots


class RouteBox(Box):
    """Where a flight comes from and goes to, on a map that follows the aircraft while it is open. An aircraft you receive is near you,
    so the map opens around it, and W shows the whole route."""

    WHAT = "Route"                                              # on the button that opens it

    def __init__(self, win, key, name):
        super().__init__(win, "Flight route", 940, 560)
        self.key, self.sig, self.stops, self.shown = key, win.sig, [], 0
        self.head, self.state, self.info = QLabel(), QLabel(), QLabel()
        self.whole = False
        for x in (self.head, self.state, self.info):
            x.setTextFormat(Qt.TextFormat.PlainText)            # names come from strangers
            x.setAlignment(Qt.AlignmentFlag.AlignCenter)
            x.setWordWrap(True)
        self.head.setStyleSheet(f"font-size:18px; font-weight:600; color:{AMBER}")
        self.info.setStyleSheet(f"font-size:14px; color:{DIM}")
        self.name, self.map = name, RouteMap(win)
        self.state.setStyleSheet("font-size:16px")
        self.v.addWidget(self.head)
        self.v.addWidget(self.state)
        self.v.addWidget(self.map, 1)
        self.v.addWidget(self.info)
        self.b_whole, self.b_list, _ = self.buttons(None, ("Near plane (W)", self.widen), ("Update routes (E)", self.sig.routes.go), ("Close (Esc)", self.accept))
        for key, do in (("J", self.map.follow), ("PgUp", lambda: self.map.zoom(2)), ("PgDown", lambda: self.map.zoom(0.5))):
            QShortcut(QKeySequence(key), self, do)
        self.load()
        self.clock = QTimer(self)
        self.clock.timeout.connect(self.look)
        self.clock.start(1000)

    def load(self):
        call = self.sig.adsb.seen.get(self.key, {}).get("name")
        self.stops, self.shown = routes.spots(call), os.path.getmtime(routes.path()) if os.path.exists(routes.path()) else 0
        if not self.stops:
            self.head.setText(self.name)
            self.info.setText("Press Get routes to download the list of flights, about 9 MB with the airline logos. It then works without internet." if not self.shown else
                              "Your saved list has no airport positions yet. Press Update routes once, about 9 MB with the airline logos." if self.stops is None else
                              "This flight isn't in the list. Private and charter flights usually aren't." if call else "This aircraft hasn't sent its flight name yet.")
        else:
            self.head.setText(f"{self.name}:  " + " → ".join(f"{city} ({code})" for city, code, *_ in self.stops))
        self.b_list.setText("Update routes (E)" if self.shown else "Get routes (E)")
        self.look()

    def widen(self):
        self.whole = not self.whole
        self.look()
        self.map.follow()

    def look(self):
        """Once a second: where the aircraft is now, and whether a new list has come."""
        u = self.sig.routes
        self.b_list.setEnabled(not u.running)
        self.b_whole.setEnabled(False)
        self.state.setText("")
        if u.running:
            self.info.setText(u.note)
            return
        if os.path.exists(routes.path()) and os.path.getmtime(routes.path()) != self.shown:
            self.load()
            return
        if not self.stops:
            if u.note.startswith("No new"):
                self.info.setText(u.note)
            return
        a = self.sig.adsb.seen.get(self.key, {})
        now = (a["lat"], a["lon"]) if "lat" in a and "lon" in a else None
        places = [s[2:] for s in self.stops]
        t = routes.trip(places, now)
        how = routes.phase(places, t, now, a.get("climb"))
        self.map.track, self.map.behind = t["line"], t["behind"] or 0
        dots = [(f"{code} {city}", *t["line"][k], None, 0, code, None) for (city, code, *_), k in zip(self.stops, t["stops"])]
        if t["behind"] is not None:
            dots.append((a.get("name", ""), *t["line"][t["behind"]], a.get("track"), time.time() - a["t"], self.key, None))
        self.map.shapes = {self.key: self.sig.adsb.shape(self.key)}
        self.map.points, self.map.pick, self.map.close = dots, self.key, []
        if how:
            kind, k, km = how
            city = self.stops[k][0]
            self.state.setText({"arriving": f"Arriving in {city}, {km:,.0f} km to go", "left": f"Just left {city}, {km:,.0f} km from the airport",
                                "passing": f"Passing over on its way to {city}, {km:,.0f} km to go"}[kind])
            if not self.whole:
                self.map.close = [t["line"][t["behind"]]] + ([t["line"][t["stops"][k]]] if kind != "passing" else [])
        self.b_whole.setEnabled(bool(how))
        self.b_whole.setText("Near plane (W)" if self.whole else "Whole route (W)")
        self.map.update()
        km = f"The whole route is {t['km']:,.0f} km."
        self.info.setText(km + ("" if how else " The aircraft is far from this line, so the route may be wrong or out of date." if now else
                                " The aircraft hasn't sent its position yet.") + " The line is the shortest way, not the exact path. Routes are looked up, not sent by the aircraft.")

    def done(self, r):
        self.clock.stop()
        self.map.stop()
        super().done(r)


class TrackBox(Box):
    """Where one satellite or ship is, with its way over the ground, taken from the map of its tab while that goes on."""
    WHAT = "Map"

    def __init__(self, win, key, name):
        super().__init__(win, "Map", 940, 560)
        self.key, self.sig = key, win.sig
        head = QLabel(name)
        head.setTextFormat(Qt.TextFormat.PlainText)             # names come from strangers
        head.setAlignment(Qt.AlignmentFlag.AlignCenter)
        head.setStyleSheet(f"font-size:18px; font-weight:600; color:{AMBER}")
        self.map = RouteMap(win)
        self.map.mark, self.map.empty = win.sig.map.mark, "It hasn't sent its position yet"
        self.v.addWidget(head)
        self.v.addWidget(self.map, 1)
        self.buttons(None, ("Close (Esc)", self.accept))
        for key, do in (("J", self.map.follow), ("PgUp", lambda: self.map.zoom(2)), ("PgDown", lambda: self.map.zoom(0.5))):
            QShortcut(QKeySequence(key), self, do)
        self.clock = QTimer(self)
        self.clock.timeout.connect(self.look)
        self.clock.start(1000)
        self.look()

    def look(self):
        of, m = self.sig.map, self.map
        mine = [q for q in of.points if q[5] == self.key]
        if mine:                                                # it stays where it was last seen
            m.points, m.pick, m.shapes = mine, self.key, of.shapes
            m.track, m.behind = (of.track or [], of.behind) if of.pick == self.key else ([], 0)
            m.close = [] if m.track else [mine[0][1:3]]
        m.update()

    def done(self, r):
        self.clock.stop()
        self.map.stop()
        super().done(r)


class SkyChart(QWidget):
    """GPS satellites as seen from here, with the position facts beside them."""

    def __init__(self, gps):
        super().__init__()
        self.gps = gps

    def dome(self, p, r, c):
        """The empty sky: the horizon outside, straight up in the middle."""
        from .ui import DIM, LINE as EDGE, font
        p.setFont(font(12))
        p.setPen(QColor(EDGE))
        for k in (1, 2 / 3, 1 / 3):                             # horizon, 30 and 60 degrees up
            p.drawEllipse(c, r * k, r * k)
        p.drawLine(QPointF(c.x() - r, c.y()), QPointF(c.x() + r, c.y()))
        p.drawLine(QPointF(c.x(), c.y() - r), QPointF(c.x(), c.y() + r))
        p.setPen(QColor(DIM))
        for t, dx, dy in (("N", 0, -1), ("E", 1, 0), ("S", 0, 1), ("W", -1, 0)):
            p.drawText(QRectF(c.x() + dx * (r + 11) - 10, c.y() + dy * (r + 11) - 9, 20, 18), Qt.AlignmentFlag.AlignCenter, t)
        p.setFont(font(10))
        for t, k in (("overhead", 0), ("60°", 1 / 3), ("30°", 2 / 3), ("horizon", 1)):       # down to the south-east, clear of the letters
            q = QPointF(c.x() + r * k * 0.707, c.y() + r * k * 0.707)
            p.drawText(QRectF(q.x() + 4, q.y() + 1, 60, 14), Qt.AlignmentFlag.AlignLeft, t)
        p.drawEllipse(c, 1.5, 1.5)

    def paintEvent(self, _):
        from .ui import AMBER, CMAP, DIM, GREEN, PANEL, TEXT, font
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.fillRect(self.rect(), QColor(PANEL))
        h = self.height()
        r = min(h / 2 - 22, self.width() * 0.2)
        c = QPointF(r + 24, h / 2)
        self.dome(p, r, c)
        with self.gps.lock:
            sats = self.gps.satellites()
        for s in reversed(sats):
            if s["el"] is None or s["az"] is None:
                continue
            a, d = math.radians(s["az"]), r * (90 - max(0, s["el"])) / 90
            q = QPointF(c.x() + d * math.sin(a), c.y() - d * math.cos(a))
            col = QColor.fromRgba(int(CMAP[int(70 + 170 * min(1, (s["db"] or 0) / 45))])) if s["db"] else QColor("#454a55")
            p.setPen(QPen(QColor("white") if s["used"] else QColor(PANEL), 1.5))
            p.setBrush(col)
            p.drawEllipse(q, 9, 9)
            p.setFont(font(9))
            p.setPen(QColor("#101216") if s["db"] else QColor(TEXT))
            p.drawText(QRectF(q.x() - 9, q.y() - 9, 18, 18), Qt.AlignmentFlag.AlignCenter, str(s["n"]))
        x, y = c.x() + r + 36, 12
        step = min(24, (h - 16) / 11)
        for k, (label, v) in enumerate(self.gps.facts()):
            p.setFont(font(13))
            p.setPen(QColor(DIM))
            p.drawText(QRectF(x, y, 110, step), Qt.AlignmentFlag.AlignVCenter, label)
            p.setFont(font(15 if not k else 13, bold=not k))
            p.setPen(QColor((GREEN if self.gps.fixed() else AMBER) if not k else TEXT))
            p.drawText(QRectF(x + 112, y, self.width() - x - 114, step), Qt.AlignmentFlag.AlignVCenter, v)
            y += step


class OrbitChart(SkyChart):
    """Satellites passing overhead, with where each came from and is going. Click one for its details."""
    picked = pyqtSignal(object)

    def __init__(self, sats):
        super().__init__(None)
        self.sats, self.spots = sats, []

    def paintEvent(self, _):
        from .ui import AMBER, DIM, GREEN, PANEL, TEXT, font
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.fillRect(self.rect(), QColor(PANEL))
        r = min(self.height() / 2 - 20, self.width() / 2 - 30)
        c = QPointF(self.width() / 2, self.height() / 2)
        self.dome(p, r, c)

        def at(el, az):
            a, d = math.radians(az), r * (90 - el) / 90
            return QPointF(c.x() + d * math.sin(a), c.y() - d * math.cos(a))

        def line(spots, pen):
            path, on = QPainterPath(), False
            for el, az in spots:
                if el < 0:
                    on = False
                    continue
                path.lineTo(at(el, az)) if on else path.moveTo(at(el, az))
                on = True
            p.strokePath(path, pen)
        with self.sats.lock:
            up, path, pick = [v for v in self.sats.now if v["el"] > 0], self.sats.path, self.sats.pick
        if path:
            pen = QPen(QColor(GREEN), 1.6, Qt.PenStyle.DashLine)
            line(path, pen)
        self.spots = [(at(v["el"], v["az"]), v["id"]) for v in up]
        many, taken = len(up) > 60, []
        for v in up:
            half = len(v.get("trail", ())) and 7                # the first seven points are the last three minutes
            if half and not many:
                line(v["trail"][:half], QPen(QColor("#3c5566"), 2))
                line(v["trail"][half - 1:], QPen(QColor("#6cc7dc"), 1))
        p.setFont(font(12))
        fm = p.fontMetrics()
        for v in sorted(up, key=lambda v: (v["id"] != pick, -v["el"])):
            q = at(v["el"], v["az"])
            mine = v["id"] == pick
            satellite(p, q, QColor(GREEN if mine else AMBER if v["lit"] else "#7f8792"), 1.1 if mine else 0.45 if many else 0.8)
            wide = fm.horizontalAdvance(v["name"])
            box = QRectF(q.x() + 11 if q.x() + 15 + wide < self.width() else q.x() - 11 - wide, q.y() - 9, wide, 18)
            if mine or not many and not any(box.intersects(t) for t in taken):
                taken.append(box)
                p.setPen(QColor(TEXT if mine or v["el"] > 10 else DIM))
                p.drawText(box, Qt.AlignmentFlag.AlignVCenter, v["name"])
        if not up:
            p.setPen(QColor(DIM))
            p.drawText(QRectF(0, c.y() - 30, self.width(), 20), Qt.AlignmentFlag.AlignCenter, "Nothing overhead yet")

    def mousePressEvent(self, ev):
        near = min(self.spots, key=lambda s: (s[0] - ev.position()).manhattanLength(), default=None)
        if near and (near[0] - ev.position()).manhattanLength() < 28:
            self.picked.emit(near[1])


class TripChart(QWidget):
    """The GPS tab's corner: how strong each satellite is, height and speed over time, and the trip so far."""

    def __init__(self, gps):
        super().__init__()
        self.gps = gps

    def paintEvent(self, _):
        from .ui import CMAP, DIM, LINE as EDGE, PANEL, TEXT, font
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        w, h = self.width(), self.height()
        p.fillRect(self.rect(), QColor(PANEL))
        with self.gps.lock:
            sats = [s for s in self.gps.satellites() if s["db"]][:24]
            log = list(self.gps.log)[-3600:]
        side = 190                                              # the column of figures
        wide, cut = w - side - 20, h * 0.46
        p.setFont(font(11))
        p.setPen(QColor(DIM))
        p.drawText(QPointF(10, 15), "Satellite signal, dB")
        if sats:
            step = min(26.0, wide / len(sats))
            for k, s in enumerate(sats):
                x, v = 10 + k * step, min(1, s["db"] / 50)
                box = QRectF(x, 22 + (cut - 40) * (1 - v), step - 4, (cut - 40) * v)
                c = QColor.fromRgba(int(CMAP[int(70 + 170 * min(1, s["db"] / 45))]))
                c.setAlpha(255 if s["used"] else 90)            # faint: heard, but not used for the position
                p.fillRect(box, c)
                p.setPen(QColor(TEXT if s["used"] else DIM))
                p.setFont(font(10))
                p.drawText(QRectF(x - 4, cut - 17, step + 4, 14), Qt.AlignmentFlag.AlignCenter, str(s["n"]))
        else:
            p.drawText(QRectF(10, 20, wide, cut - 30), Qt.AlignmentFlag.AlignCenter, "None heard yet")
        high = (h - cut) / 2
        for n, (title, col, unit, least) in enumerate((("Height", 3, "m", 20), ("Speed", 4, "km/h", 5))):
            top = cut + n * high
            p.setPen(QColor(EDGE))
            p.drawLine(QPointF(10, top + high - 5), QPointF(10 + wide, top + high - 5))
            got = [(q[0], q[col]) for q in log if q[col] is not None]
            p.setFont(font(11))
            p.setPen(QColor(DIM))
            p.drawText(QPointF(10, top + 12), f"{title}, {unit}" + (f", last {max(1, (got[-1][0] - got[0][0]) / 60):.0f} min" if len(got) > 1 else ""))
            if len(got) < 2:
                continue
            got = got[::max(1, len(got) // 400)] + got[-1:]
            lo, hi = min(v for _, v in got), max(v for _, v in got)
            p.drawText(QRectF(10, top + 1, wide, 14), Qt.AlignmentFlag.AlignRight, f"{lo:.0f} to {hi:.0f}")
            if col == 4:
                lo = 0
            mid, half = (lo + hi) / 2, max(hi - lo, least) / 2
            if col == 4:
                mid = half
            t0, t1 = got[0][0], max(got[-1][0], got[0][0] + 60)
            p.setPen(QPen(QColor("#6cc7dc"), 1.4))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawPolyline(QPolygonF([QPointF(10 + (t - t0) / (t1 - t0) * wide, top + high - 7 - (v - mid + half) / (2 * half) * (high - 25)) for t, v in got]))
        y = 6
        for label, v in self.gps.trip():
            p.setFont(font(12))
            p.setPen(QColor(DIM))
            p.drawText(QRectF(w - side, y, 95, 20), Qt.AlignmentFlag.AlignVCenter, label)
            p.setPen(QColor(TEXT))
            p.drawText(QRectF(w - side + 97, y, side - 100, 20), Qt.AlignmentFlag.AlignVCenter, v)
            y += min(26, (h - 10) / 6)
