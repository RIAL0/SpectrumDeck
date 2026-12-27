"""The pages of Setup that explain: how radio travels now, antennas, and a guide for people who are new to it."""
import functools
import math
import time

import numpy as np
from PyQt6.QtCore import QPointF, QRectF, Qt, QTimer
from PyQt6.QtGui import QColor, QImage, QPainter, QPainterPath, QPen, QPixmap, QPolygonF
from PyQt6.QtWidgets import QComboBox, QGridLayout, QHBoxLayout, QLabel, QVBoxLayout

from . import borders, channels as ch, sats, space
from .dialogs import Box, fill, table
from .parts import VERDICT, Bars, Card, Painted, Seg, ago, say, wrapped
from .theme import AMBER, CMAP, CYAN, DIM, GREEN, LINE, RAISED, RED, TEXT

ORANGE, VIOLET, YELLOW = "#ffb03a", "#b58cf0", "#ffd36b"      # in drawings, where a colour stands for something whatever the theme
MINE = "Where I am"


class Page(Box):
    """A page with a clock that only runs while it is on the screen."""
    beat = 0                                # ms between looks

    def __init__(self, win, title=""):
        super().__init__(win, title, 1024, 580)
        self.clock = QTimer(self)
        self.clock.timeout.connect(self.look)

    def entering(self):
        self.look()
        if self.beat:
            self.clock.start(self.beat)

    def leaving(self):
        self.clock.stop()

    def look(self):
        """Show how things are now."""

    def keep(self, key):
        """A slot that remembers a choice in the settings."""
        return lambda v: self.win.settings.__setitem__(key, v)


# ---------------------------------------------------------------- propagation
class SkyPage(Page):
    """One of the Propagation pages. They share the place that is looked at, which is only remembered until the app closes."""
    beat, PLACED = 1000, True

    def __init__(self, win, *buttons):
        super().__init__(win, "Propagation")
        self.watch, self.shown = win.watch_sky, None
        if self.PLACED:
            top = QHBoxLayout()
            self.region, self.city = QComboBox(), QComboBox()
            self.region.addItems([MINE, *space.CITIES])
            self.region.setMinimumWidth(210)
            self.city.setMinimumWidth(170)
            self.region.activated.connect(self.pick_region)
            self.city.activated.connect(self.pick_city)
            for w in (QLabel("Look at"), self.region, self.city):
                top.addWidget(w)
            self.top = top
            top.addStretch()
            self.v.addLayout(top)
        self.body = QVBoxLayout()
        self.body.setSpacing(10)
        self.v.addLayout(self.body, 1)
        self.buttons(("Update (E)", self.update_now), *([("My location (H)", self.home)] if self.PLACED else []), None, *buttons, ("Close (Esc)", self.accept))

    def place(self):
        """(name, lat, lon) of the city looked at, or of the one nearest to you. None when you have no position."""
        if self.win.elsewhere:
            return self.win.elsewhere
        p = self.win.sig.place()
        return space.nearest(p) if p else None

    def called(self):
        """The name on the screen. Which city you are near stays hidden when your position is."""
        p = self.place()
        return "where you are" if p and not self.win.elsewhere and self.win.settings.get("hide_place") else p[0] if p else ""

    def show_place(self):
        there = self.win.elsewhere
        group = next((g for g, some in space.CITIES.items() if there in some), MINE) if there else MINE
        self.region.setCurrentText(group)
        want = [c[0] for c in space.CITIES.get(group, ())] or [self.called() or "Not known"]
        if [self.city.itemText(i) for i in range(self.city.count())] != want:
            self.city.clear()
            self.city.addItems(want)
        if there:
            self.city.setCurrentText(there[0])
        self.city.setEnabled(bool(there))

    def pick_region(self):
        g = self.region.currentText()
        self.go_place(space.CITIES[g][0] if g in space.CITIES else None)

    def pick_city(self):
        self.go_place(space.city(self.city.currentText()))

    def home(self):
        self.go_place(None)

    def go_place(self, c):
        self.win.elsewhere = c
        self.shown = None
        self.look()

    def update_now(self):
        self.watch.want(self.wanted(), True)
        self.look()

    def wanted(self):
        """The place whose weather is needed, or None for only the sun."""

    def look(self):
        self.watch.want(self.wanted())
        if self.PLACED and not self.region.view().isVisible() and not self.city.view().isVisible():
            self.show_place()
        now = self.state()
        if now != self.shown:
            self.shown = now
            self.show_now()
        w, at = self.watch, self.when()
        self.under = "Asking for the newest numbers" if w.busy else f"Updated {ago(at)}" + (f". No newer ones: {w.wrong}" if w.wrong else "") if at else f"Nothing yet: {w.wrong}" if w.wrong else ""
        if self.host:
            self.host.sub(self.under)

    def when(self):
        return self.watch.sun.get("at")

    def state(self):
        """When this changes, the page is drawn again."""
        return self.watch.sun.get("at"), self.place(), int(time.time() // 600)

    def show_now(self):
        """Fill in the page."""

    def odds(self, band, to, t):
        s = self.watch.sun
        return space.open_band(band[1], self.place()[1:], to, t, s.get("flux") or 100, s.get("kp_now") or 2, space.flare(s.get("flare", "")) if abs(t - time.time()) < 3600 else 0)


def kp_words(k):
    return ("Quiet", GREEN) if k < 4 else ("Unsettled", ORANGE) if k < 5 else ("Magnetic storm", RED)


def flux_words(f):
    return "Good for the high bands" if f >= 120 else "Fair for the high bands" if f >= 90 else "Low: the lower bands do better"


def flare_words(c):
    e = space.flare(c)
    return ("Shortwave is quiet on the day side", RED) if e >= 1e-5 else ("A little weaker on the day side", ORANGE) if e >= 5e-6 else ("No blackout now", None)


@functools.lru_cache(2)
def world(w, h, land):
    """The land of the world as a small picture."""
    im = QPixmap(w, h)
    im.fill(QColor("#173049"))
    p = QPainter(im)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor(land))
    for _, *_, size, x, y in borders.edges():
        if size > 1:
            p.drawPolygon(QPolygonF([QPointF((a + 180) / 360 * w, (90 - b) / 180 * h) for a, b in zip(x[::4], y[::4])]))
    p.end()
    return im


class NowPage(SkyPage):
    def __init__(self, win):
        super().__init__(win)
        top, low, right = QHBoxLayout(), QHBoxLayout(), QVBoxLayout()
        self.cards = [Card(t) for t in ("Solar flux", "Sunspots", "Kp, magnetic storms", "X-ray flares")]
        for c in self.cards:
            top.addWidget(c)
        self.bands = Painted("Shortwave now and later today", None, self.draw_bands)
        self.kp, self.globe = Bars("Kp, the last 3 days", 118), Painted("Day and night now", None, self.draw_world)
        right.addWidget(self.kp)
        right.addWidget(self.globe, 1)
        low.addWidget(self.bands, 11)
        low.addLayout(right, 10)
        self.body.addLayout(top)
        self.body.addLayout(low, 1)

    def show_now(self):
        s = self.watch.sun
        a, b, c, d = self.cards
        f, k, x = s.get("flux"), s.get("kp_now"), s.get("flare")
        a.put(str(f) if f else "?", flux_words(f) if f else "Not known")
        b.put(str(s["spots"]) if s.get("spots") is not None else "?", "More spots, more shortwave" if s else "Not known")
        c.put(f"{k:.0f}" if k is not None else "?", kp_words(k)[0] if k is not None else "Not known", kp_words(k)[1] if k is not None else None)
        d.put(x or "?", flare_words(x)[0] if x else "Not known", flare_words(x)[1] if x else None)
        now = time.time()
        past = [v for v in s.get("kp", ()) if now - 3 * 86400 <= v[0] <= now]
        self.kp.put([(v[1], kp_words(v[1])[1]) for v in past], 9, [(i, time.strftime("%a", time.localtime(v[0]))) for i, v in enumerate(past) if time.localtime(v[0]).tm_hour < 3])
        self.bands.update()
        self.globe.update()

    def draw_bands(self, p, r):
        if not self.place():
            wrapped(p, r, "Your position isn't known. Pick a region above, or set your place in the GPS tab.", DIM)
            return
        t = time.time()
        # the best of a near path and two far ones, now, and at the next midday and midnight there
        _, la, lo = self.place()
        near = max(-80, min(80, la + 6)), lo
        targets = [near] + sorted(space.TOWARDS.values(), key=lambda q: space.maps.distance((la, lo), q)[0])[1:3]
        solar = lambda hour: t + ((hour - lo / 15 - t / 3600) % 24) * 3600
        cols = (("Now", t), ("Midday", solar(12)), ("Midnight", solar(0)))
        step = min(36.0, (r.height() - 22) / (len(space.BANDS) + 0.4))
        for i, (words, _) in enumerate(cols):
            say(p, r.left() + 122 + i * 60, r.top() + 12, words, DIM, 13)
        say(p, r.left() + 302, r.top() + 12, "Reaches", DIM, 13)
        for i, band in enumerate(space.BANDS):
            y = r.top() + 24 + (i + 0.62) * step
            say(p, r.left(), y, f"{band[0]}, {band[1]:.4g} MHz", TEXT, 14)
            for k, (_, at) in enumerate(cols):
                words, colour = VERDICT[max(self.odds(band, q, at) for q in targets)]
                say(p, r.left() + 122 + k * 60, y, words, colour, 14, True)
            say(p, r.left() + 302, y, band[3], DIM, 13, False, r.width() - 302)

    def draw_world(self, p, r):
        h = min(r.height(), r.width() / 2)
        w = min(r.width(), h * 2.4)
        box = QRectF(r.left() + (r.width() - w) / 2, r.top(), w, h)
        p.drawPixmap(box.toRect(), world(int(w), int(h), "#3d5a4a"))
        t = time.time()
        x, y, z = (float(v) for v in sats.sun(t))
        lat, lon = math.degrees(math.asin(z)), (math.degrees(math.atan2(y, x) - float(sats.turn(t))) + 180) % 360 - 180
        at = lambda la, lo: QPointF(box.left() + (lo + 180) / 360 * w, box.top() + (90 - la) / 180 * h)
        edge = [at(math.degrees(math.atan(-math.cos(math.radians(lo - lon)) / math.tan(math.radians(lat if abs(lat) > 0.3 else 0.3)))), lo) for lo in range(-180, 181, 4)]
        dark = -90 if lat > 0 else 90
        path = QPainterPath()
        path.addPolygon(QPolygonF([at(dark, -180), *edge, at(dark, 180)]))
        p.setClipRect(box)
        p.fillPath(path, QColor(0, 0, 0, 150))
        p.setPen(QPen(QColor(ORANGE), 1.4))
        p.drawPolyline(QPolygonF(edge))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(YELLOW))
        p.drawEllipse(at(lat, lon), 6, 6)
        here = self.place()
        if here and (self.win.elsewhere or not self.win.settings.get("hide_place")):
            q = at(*here[1:])
            p.setBrush(QColor("#ffffff"))
            p.drawEllipse(q, 3.5, 3.5)
            left = q.x() > box.right() - 90
            say(p, q.x() + (-8 if left else 8), q.y() + 5, here[0], "#ffffff", 13, right=left)
        p.setClipping(False)


class SolarPage(SkyPage):
    PLACED = False

    def __init__(self, win):
        super().__init__(win)
        g = QGridLayout()
        g.setSpacing(10)
        self.flux, self.spots = Card("Solar flux, 30 days", 78, ORANGE, 68), Card("Sunspots, 30 days", 78, YELLOW, 68)
        self.flares, self.wind = Bars("Strong flares each day, 30 days: class M orange, X red", 146), Card("Solar wind", 78, CYAN, 68)
        for i, c in enumerate((self.flux, self.spots, self.flares, self.wind)):
            g.addWidget(c, i // 2, i % 2)
        self.body.addLayout(g)
        self.next = Painted("The next 3 days. Solar numbers are the same for the whole world", None, self.draw_days)
        self.body.addWidget(self.next, 1)

    def show_now(self):
        s = self.watch.sun
        days = s.get("days", [])
        f = s.get("flux")
        self.flux.put(str(f) if f else "?", f"{flux_words(f)}. Above 120 opens the high bands" if f else "Not known", None, [d[1] or None for d in days])
        self.spots.put(str(s["spots"]) if s.get("spots") is not None else "?", "Dark spots on the sun. They come and go in about 11 years", None, [d[2] for d in days])
        self.flares.put([(d[4] + 3 * d[5], RED if d[5] else ORANGE if d[4] else LINE) for d in days], max([d[4] + 3 * d[5] for d in days] + [3]),
                        [(i, d[0][8:] + "/" + d[0][5:7]) for i, d in enumerate(days) if i % 7 == 0])
        w = s.get("wind")
        self.wind.put(f"{w:.0f} km/s" if w else "?", "Above 600 can bring magnetic storms" if w else "Not known", RED if w and w >= 600 else None)
        self.next.update()

    def draw_days(self, p, r):
        kp = self.watch.sun.get("kp", ())
        now = time.time()
        days = {}
        for t, k, ahead in kp:
            if t > now - 10800:
                days.setdefault(time.strftime("%A", time.localtime(t)), []).append(k)
        if not days:
            say(p, r.left(), r.top() + 16, "The forecast isn't known yet. It needs internet.", DIM, 14)
            return
        for i, words in enumerate(("Day", "Magnetic storms (Kp)", "What to expect on shortwave")):
            say(p, r.left() + (0, 150, 360)[i], r.top() + 12, words, DIM, 13)
        for i, (day, ks) in enumerate(list(days.items())[:4]):
            top = max(ks)
            y = r.top() + 38 + i * min(27, (r.height() - 30) / 4)
            words, colour = kp_words(top)
            say(p, r.left(), y, day, TEXT, 15)
            say(p, r.left() + 150, y, f"Up to {top:.0f}, {words.lower()}", colour, 15)
            say(p, r.left() + 360, y, "Good on far paths, as far as the sun allows" if top < 4 else "Far paths may fade at times" if top < 5 else
                "Far paths fade, most of all near the poles. Southern lights are possible in Tasmania" if top < 7 else "Little gets through on far paths. Southern lights are possible further north", TEXT, 15)


class BandsPage(SkyPage):
    LEFT, WIDE, HIGH = 58, 36, 34

    def __init__(self, win):
        self.to, self.at, self.grid = "Europe", None, {}
        super().__init__(win, ("Tune there (Enter)", self.tune))
        self.top.insertWidget(3, QLabel("   towards"))
        self.top.insertWidget(4, Seg(list(space.TOWARDS), self.to, self.aim))
        self.chart = Painted("Each band through the day, in your local time. The white box is now. Click a square to pick it", None, self.draw_chart)
        self.chart.mousePressEvent = self.click
        self.chart.mouseDoubleClickEvent = lambda ev: (self.click(ev), self.tune())
        self.body.addWidget(self.chart, 1)
        self.words = QLabel()
        self.words.setWordWrap(True)
        self.words.setStyleSheet("font-size:15px")
        self.body.addWidget(self.words)

    ENTER = True

    def aim(self, to):
        self.to, self.shown = to, None
        self.look()

    def show_now(self):
        self.grid, here = {}, self.place()
        t = time.time()
        now = time.localtime(t)
        self.first = t - now.tm_hour * 3600 - now.tm_min * 60 - now.tm_sec
        if here:
            for i, band in enumerate(space.BANDS):
                for h in range(24):
                    at = self.first + h * 3600 + 1800
                    self.grid[i, h] = self.odds(band, space.TOWARDS[self.to], at if at > t - 3600 else at + 86400)
            best = [i for i in range(len(space.BANDS)) if self.grid[i, now.tm_hour] == 2] or [i for i in range(len(space.BANDS)) if self.grid[i, now.tm_hour] == 1]
            if self.at is None and best:
                self.at = best[0], now.tm_hour
            self.words.setText((f"Best now from {self.called()}: <b>{listed([space.BANDS[i][0] for i in best[:3]])}</b>. " if best else f"Nothing is likely to open towards {self.to} now. ") +
                               f"<span style='color:{DIM}'>An estimate from the sun's height and today's solar numbers, not a measurement. You also need an antenna for shortwave.</span>")
        else:
            self.words.setText("Your position isn't known. Pick a region above, or set your place in the GPS tab.")
        self.chart.update()

    def size_of(self, r):
        return (r.width() - self.LEFT) / 24, min(self.HIGH, (r.height() - 44) / len(space.BANDS))

    def draw_chart(self, p, r):
        self.area = r
        w, h = self.size_of(r)
        for i, band in enumerate(space.BANDS):
            say(p, r.left(), r.top() + (i + 0.68) * h, band[0], TEXT, 14)
            for k in range(24):
                if (i, k) in self.grid:
                    p.fillRect(QRectF(r.left() + self.LEFT + k * w, r.top() + i * h + 1, w - 2, h - 2), QColor(("#7d2f33", "#9a6a22", "#2f7d4f")[self.grid[i, k]]))
        low = r.top() + len(space.BANDS) * h
        for k in range(0, 24, 3):
            say(p, r.left() + self.LEFT + k * w, low + 15, f"{k}:00", DIM, 12)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(QColor("#ffffff"), 2))
        p.drawRect(QRectF(r.left() + self.LEFT + time.localtime().tm_hour * w - 1, r.top(), w, low - r.top()))
        if self.at:
            p.setPen(QPen(QColor(AMBER), 2.5))
            p.drawRect(QRectF(r.left() + self.LEFT + self.at[1] * w, r.top() + self.at[0] * h + 1, w - 2, h - 2))
        x = r.left() + self.LEFT
        for words, c in (("Good", "#2f7d4f"), ("Fair", "#9a6a22"), ("Poor", "#7d2f33")):
            p.fillRect(QRectF(x, low + 23, 13, 13), QColor(c))
            x += 19 + say(p, x + 18, low + 34, words, DIM, 13) + 18

    def click(self, ev):
        w, h = self.size_of(self.area)
        k, i = int((ev.position().x() - self.area.left() - self.LEFT) // w), int((ev.position().y() - self.area.top()) // h)
        if 0 <= k < 24 and 0 <= i < len(space.BANDS):
            self.at = i, k
            self.chart.update()

    def tune(self):
        if self.at:
            band = space.BANDS[self.at[0]]
            tune_to(self, band[1] * 1e6, band[2])


class WeatherPage(SkyPage):
    def __init__(self, win):
        super().__init__(win)
        top, low = QHBoxLayout(), QHBoxLayout()
        self.cards = [Card(t) for t in ("Now", "Air pressure", "Humidity and rain", "Wind", "Air above")]
        for c in self.cards:
            top.addWidget(c)
        self.good, self.bad = (Painted("", None, lambda p, r, k=k: self.draw_list(p, r, k)) for k in (0, 1))
        low.addWidget(self.good)
        low.addWidget(self.bad)
        self.body.addLayout(top)
        self.body.addLayout(low, 1)
        self.lists = [], []

    def wanted(self):
        return self.place()

    def when(self):
        return self.watch.air["at"] if self.watch.air else None

    def state(self):
        return super().state(), self.watch.air and self.watch.air["at"], self.watch.busy

    def show_now(self):
        w = self.watch.air
        if not w:
            for c in self.cards:
                c.put("?", "")
            self.lists = [], []
        else:
            a, b, c, d, e = self.cards
            a.put(f"{w['temp']:.0f} °C", w["words"])
            b.put(f"{w['press']:.0f} hPa", ("High" if w["press"] >= 1020 else "Low" if w["press"] < 1005 else "Normal") + (" and rising" if w["trend"] > 1 else " and falling" if w["trend"] < -1 else " and steady"))
            c.put(f"{w['damp']:.0f}%", f"{w['rain']:.1f} mm of rain in the last hour" if w["rain"] else "No rain")
            d.put(f"{w['wind']:.0f} km/h", f"Gusts to {w['gust']:.0f}, from {w['way']}")
            e.put("Warm layer" if w["lid"] >= 0.4 else "No warm layer", "Can carry VHF and UHF far" if w["lid"] >= 1.5 else "Weak. May help a little" if w["lid"] >= 0.4 else "Usual distances", GREEN if w["lid"] >= 1.5 else None)
            self.lists = space.verdict(w, self.watch.sun)
        self.good.update()
        self.bad.update()

    def draw_list(self, p, r, k):
        colour = (GREEN, RED)[k]
        p.fillRect(QRectF(r.left() - 12, r.top() - 8, r.width() + 24, 3), QColor(colour))
        say(p, r.left(), r.top() + 17, ("Good for now", "Not good for now")[k], colour, 17, True)
        rows = self.lists[k][:6]
        if not rows:
            say(p, r.left(), r.top() + 46, "Nothing special" if self.watch.air else "The weather isn't known yet. It needs internet" if self.place() else "Your position isn't known. Pick a region above", DIM, 14)
        step = min(50, (r.height() - 26) / max(1, len(rows)))
        for i, (what, why) in enumerate(rows):
            y = r.top() + 28 + i * step
            p.fillRect(QRectF(r.left(), y, r.width(), 1), QColor(RAISED))
            say(p, r.left(), y + 19, what, TEXT, 15, False, r.width())
            say(p, r.left(), y + 37, why, DIM, 13, False, r.width())


PROPAGATION = {"Now": NowPage, "Solar": SolarPage, "Bands": BandsPage, "Weather": WeatherPage}


def listed(words):
    return " and ".join([", ".join(words[:-1]), words[-1]] if len(words) > 1 else words)


def tune_to(page, f, mode):
    """Go there on Main and close Setup, or say why not."""
    w = page.win
    if not ch.RANGE[0] <= f <= ch.RANGE[1]:
        page.warn("Out of reach", f"This SDR covers {w.reach()}. Choose another one under SDR.")
        return
    w.go_tab(None)
    w.tune_free(round(f), mode)
    page.accept()


# ---------------------------------------------------------------- antennas
# (to hear, MHz, mode to tune with, kind, where, quick version, why)
ANTENNAS = (
    ("Planes (ADS-B)", 1090, None, "whip", "As high as you can, by a window or outside, with a view of the sky all around", "The shortest stub of a telescopic whip. A long whip works much worse here", "Planes send straight at you, so every hill and wall counts more than the antenna"),
    ("LoRa mesh", 916, "NFM", "whip", "High up and upright, away from metal", "The small antenna that came with a LoRa board", "Everyone holds their antenna upright, and waves are only heard well the same way up"),
    ("UHF CB, handhelds", 477, "NFM", "whip", "Upright, above your head or on a roof", "One telescopic whip, pulled out to this length", "A longer whip than this hears less here, not more"),
    ("Sensors and remotes", 433.92, "NFM", "whip", "Anywhere in the same building", "One telescopic whip, pulled out to this length", "These are weak, but close"),
    ("Space station pictures", 437.55, "FM", "whip", "Outside, held sideways to where it passes and turned slowly for the best sound", "One telescopic whip, pulled out to this length", "Its signal turns as it flies, so turning the antenna helps"),
    ("Ships (AIS, marine)", 162, "NFM", "whip", "Upright, with a view of the water", "One telescopic whip, pulled out to this length", "Ships are low, so height matters most"),
    ("Weather satellites", 137.9, "FM", "vee", "Outside, about 50 cm above the ground, with a clear view of the sky. The open side faces north or south", "One telescopic whip of this length, held sideways to the satellite", "The signal turns as the satellite flies. A flat V hears it from all sides, and hears less from FM stations"),
    ("Airband voice", 125, "AM", "whip", "Upright, outside or by a window", "One telescopic whip, pulled out to this length", "Planes are heard from far away, the tower only from nearby"),
    ("FM radio", 98, "WFM", "whip", "Anywhere", "Any wire of about this length", "FM stations are strong. When they get into other channels, use a shorter antenna"),
    ("Shortwave", 10, "AM", "wire", "Outside, high and in the open, away from chargers, LED lights and the house wiring", "A few metres of wire out of a window, clipped to a whip", "The waves are very long, so length helps. Noise from inside the house is the main problem"),
)


def quarter(mhz):
    """The length of a quarter wave in words. A real rod is a little shorter than the sums say."""
    m = 299.792458 / mhz / 4 * 0.95
    return f"{m * 100:.1f} cm" if m < 0.1 else f"{m * 100:.0f} cm" if m < 2 else f"{m:.1f} m"


def best_antenna(mhz, space=False):
    """The antenna to use for a frequency, in a few words, as the Antennas page has it. space: it comes from a satellite."""
    if mhz < 30:
        return "Long wire, 10 m +"
    if 137 <= mhz < 138:                                        # weather satellites
        return f"Flat V, 2 x {quarter(mhz)}"
    return f"Whip {quarter(mhz)}, {'sideways' if space else 'upright'}"


class AntennasPage(Page):
    ENTER = True

    def __init__(self, win):
        super().__init__(win, "Antennas")
        both, left, right = QHBoxLayout(), QVBoxLayout(), QVBoxLayout()
        self.t = table(["To hear", "MHz", "Length"], 0)
        self.t.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.t.gap = 14
        self.t.verticalHeader().setDefaultSectionSize(33)
        fill(self.t, [(a[0], f"{a[1]:g}" if a[3] != "wire" else "3 to 30", ("2 x " if a[3] == "vee" else "") + (quarter(a[1]) if a[3] != "wire" else "10 m +")) for a in ANTENNAS])
        self.t.currentCellChanged.connect(lambda *_: self.picture.update())
        self.t.cellDoubleClicked.connect(lambda *_: self.tune())
        left.addWidget(self.t, 1)
        self.now = QLabel()
        self.now.setWordWrap(True)
        left.addWidget(self.now)
        self.picture = Painted("", None, self.draw_one)
        right.addWidget(self.picture, 1)
        both.addLayout(left, 9)
        both.addLayout(right, 15)
        self.v.addLayout(both, 1)
        self.buttons(None, ("Tune there (Enter)", self.tune), ("Close (Esc)", self.accept))
        self.t.setCurrentCell(6, 0)
        self.t.setFocus()

    def look(self):
        e = self.win.engine
        self.now.setText(f"For the frequency on Main now, {e.freq / 1e6:.4g} MHz: <b>{best_antenna(e.freq / 1e6, self.win.from_space())}</b>")

    def one(self):
        return ANTENNAS[max(0, min(self.t.currentRow(), len(ANTENNAS) - 1))]

    def tune(self):
        a = self.one()
        if a[2] is None:
            self.win.go_tab(6)
            self.accept()
        elif a[3] == "wire":
            tune_to(self, 9.6e6, "AM")
        else:
            tune_to(self, a[1] * 1e6, a[2])

    def draw_one(self, p, r):
        name, mhz, _, kind, where, quick, why = self.one()
        long = quarter(mhz)
        say(p, r.left(), r.top() + 15, name + (f", {mhz:g} MHz" if kind != "wire" else ", 3 to 30 MHz"), DIM, 14)
        say(p, r.left(), r.top() + 42, {"whip": f"Upright rod, {long}", "vee": f"Two rods of {long} in a flat V", "wire": "Long wire, 10 m or more"}[kind], TEXT, 21, True)
        top, high = r.top() + 56, max(120, r.height() - 56 - 178)
        cx, low = r.center().x(), top + high
        rod = QPen(QColor(ORANGE), 6, cap=Qt.PenCapStyle.RoundCap)
        thin = QPen(QColor(CYAN), 1.5)
        grey = QPen(QColor("#9aa1ad"), 3)
        if kind == "vee":
            y = top + high * 0.62
            a = high * 0.98
            for side in (-1, 1):
                p.setPen(rod)
                p.drawLine(QPointF(cx, y), QPointF(cx + side * a * 0.87, y - a * 0.5))
                say(p, cx + side * a * 0.52 + (14 if side > 0 else -60), y - a * 0.2 + 14, long, TEXT, 14)
            p.setPen(thin)
            p.drawArc(QRectF(cx - 44, y - 44, 88, 88), 30 * 16, 120 * 16)
            say(p, cx - 15, y - 52, "120°", CYAN, 14)
            p.setPen(grey)
            p.drawLine(QPointF(cx, y + 8), QPointF(cx, low))
            p.fillRect(QRectF(cx - 11, y - 6, 22, 16), QColor("#626a7b"))
            say(p, cx + 14, low - 6, "cable to the SDR", DIM, 13)
            say(p, r.left(), top + 14, "Seen from above. It lies flat", DIM, 13)
        elif kind == "whip":
            base, tip = low - 30, top + 8
            p.setPen(rod)
            p.drawLine(QPointF(cx, base), QPointF(cx, tip))
            p.setPen(thin)
            x = cx + 34
            p.drawLine(QPointF(x, base), QPointF(x, tip))
            for y in (base, tip):
                p.drawLine(QPointF(x - 6, y), QPointF(x + 6, y))
            say(p, x + 14, (base + tip) / 2 + 6, long, CYAN, 18, True)
            p.fillRect(QRectF(cx - 60, base, 120, 9), QColor("#626a7b"))
            p.setPen(grey)
            p.drawLine(QPointF(cx, base + 9), QPointF(cx, low))
            say(p, cx + 12, low - 3, "cable, or straight on the SDR", DIM, 13)
            say(p, cx - 70, base - 12, "metal under it helps", DIM, 13, right=True)
        else:
            y = top + 26
            p.setPen(grey)
            for x in (r.left() + 60, r.right() - 60):
                p.drawLine(QPointF(x, y), QPointF(x, low))
            p.setPen(QPen(QColor(ORANGE), 4))
            path = QPainterPath(QPointF(r.left() + 66, y + 4))
            path.quadTo(QPointF(cx, y + 34), QPointF(r.right() - 66, y + 4))
            p.drawPath(path)
            p.drawLine(QPointF(r.left() + 120, y + 11), QPointF(r.left() + 150, low - 22))
            p.fillRect(QRectF(r.left() + 128, low - 24, 44, 20), QColor("#626a7b"))
            say(p, r.left() + 180, low - 9, "the SDR", DIM, 13)
            say(p, cx - 70, y + 48, "10 m or more, up high", CYAN, 16, True)
        y = low + 12
        for words, text in (("Where", where), ("Quick version", quick), ("Why", why)):
            p.fillRect(QRectF(r.left(), y, r.width(), 1), QColor(RAISED))
            say(p, r.left(), y + 21, words, DIM, 14)
            wrapped(p, QRectF(r.left() + 118, y + 6, r.width() - 118, 46), text, TEXT, 15)
            y += 54


# ---------------------------------------------------------------- the radio guide
# (name, from MHz, to MHz, colour, what is there, MHz to tune to)
USES = (("AM", 0.5265, 1.7065, ORANGE, "AM radio stations", 0.774), ("Shortwave", 3, 26.9, VIOLET, "World radio, amateurs, planes over the sea", 9.6), ("CB", 26.965, 27.405, "#7f8cf0", "27 MHz CB", 27.355),
        ("FM", 87.5, 108, GREEN, "FM radio stations", 100), ("Air", 108, 137, CYAN, "Planes and airports", 120.5), ("VHF", 137, 174, ORANGE, "Weather satellites, amateurs, ships, rail", 156.8),
        ("DAB", 174, 230, GREEN, "Digital radio. The app can't play it", 202.928), ("UHF", 400, 520, RED, "Sensors, amateurs, CB, business", 477.4), ("Phones, LoRa", 700, 960, "#8088a0", "Mobile phones. LoRa from 915 to 928", 916),
        ("ADS-B", 1030, 1150, CYAN, "Where planes are", 1090), ("GPS", 1500, 1620, VIOLET, "GPS and other navigation satellites", 1575.42))


@functools.lru_cache(16)
def sample(kind, w, h, colours):
    """What a kind of signal looks like on the waterfall, in the waterfall's own colours. colours: only so that a change draws it again."""
    rng = np.random.default_rng(sum(map(ord, kind)))
    x, v = np.arange(w) - w / 2, rng.gamma(2.0, 9.0, (h, w)) * 0.8
    for y in range(h):
        n, talk = rng.random(), math.sin(y / 7) + math.sin(y / 3.1) > -0.6
        if kind == "WFM":
            v[y] += 215 * np.exp(-(x / (w * (0.10 + 0.17 * n))) ** 4)
        elif kind == "FM" and 7 < y % 54 < 42:
            v[y] += 200 * np.exp(-(x / (w * (0.05 + 0.05 * n))) ** 4)
        elif kind == "AM":
            v[y] += 235 * np.exp(-(x / 1.6) ** 2) + (150 * n * np.exp(-(x / (w * 0.12)) ** 2) if talk else 0)
        elif kind == "SSB" and talk:
            v[y] += np.where((x > 0) & (x < w * 0.14), 210 * rng.random(w), 0)
        elif kind == "CW" and (y // 3 * 7919) % 11 < 6:
            v[y] += 240 * np.exp(-(x / 1.5) ** 2)
        elif kind == "Data" and y % 34 < 20:
            v[y] += np.where(abs(x) < w * 0.16, 160 + 60 * rng.random(w), 0)
        elif kind == "LoRa":
            v[y] += 215 * np.exp(-((x - ((y * 8) % (w * 0.6) - w * 0.3)) / 4) ** 2)
    img = CMAP[np.clip(v, 0, 255).astype(np.uint8)]
    return QPixmap.fromImage(QImage(img.tobytes(), w, h, w * 4, QImage.Format.Format_RGB32).copy())       # a copy: the picture must not outlive its bytes


def ground(p, r):
    """The curved Earth along the bottom of a drawing."""
    path = QPainterPath(QPointF(r.left(), r.bottom() - 4))
    path.quadTo(QPointF(r.center().x(), r.bottom() - 44), QPointF(r.right(), r.bottom() - 4))
    path.lineTo(r.right(), r.bottom())
    path.lineTo(r.left(), r.bottom())
    p.fillPath(path, QColor("#2b5a3f"))


def bent(p, points, colour, wide=3.0, dashed=False):
    """A curve or a line through points: (x, y), or (x, y, x, y) with where it bends to."""
    path = QPainterPath(QPointF(*points[0]))
    for q in points[1:]:
        path.quadTo(QPointF(*q[:2]), QPointF(*q[2:])) if len(q) == 4 else path.lineTo(QPointF(*q))
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.setPen(QPen(QColor(colour), wide, Qt.PenStyle.DashLine if dashed else Qt.PenStyle.SolidLine))
    p.drawPath(path)


def dots(p, *points):
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor("#ffffff"))
    for q in points:
        p.drawEllipse(QPointF(*q), 4.5, 4.5)


class MapPage(Page):
    ENTER = True

    def __init__(self, win):
        super().__init__(win, "Radio guide")
        self.at = 3
        self.map = Painted("Who uses what, from long waves at the left to short ones at the right. Click a part to pick it", 168, self.draw_map)
        self.map.mousePressEvent = self.click
        self.map.mouseDoubleClickEvent = lambda ev: (self.click(ev), self.tune())
        self.v.addWidget(self.map)
        low = QHBoxLayout()
        self.why, self.looks = Painted("Why shortwave crosses oceans and planes do not", None, self.draw_why), Painted("What signals look like on the waterfall", None, self.draw_looks)
        low.addWidget(self.why)
        low.addWidget(self.looks)
        self.v.addLayout(low, 1)
        self.buttons(None, ("Tune there (Enter)", self.tune), ("Close (Esc)", self.accept))

    LO, HI = 0.5, 2000

    def x(self, r, f):
        return r.left() + math.log(f / self.LO) / math.log(self.HI / self.LO) * r.width()

    def draw_map(self, p, r):
        self.area = r
        for i, (name, a, b, c, *_ ) in enumerate(USES):
            x0, x1 = self.x(r, a), max(self.x(r, b), self.x(r, a) + 7)
            box = QRectF(x0, r.top() + 4, x1 - x0 - 1.5, 46)
            p.setPen(QPen(QColor("#ffffff"), 2.5) if i == self.at else Qt.PenStyle.NoPen)
            p.setBrush(QColor(c))
            p.drawRect(box)
            say(p, x0, r.top() + (67 if i % 2 else 82), name, TEXT if i == self.at else DIM, 12)
        for f in (1, 3, 10, 30, 100, 300, 1000):
            x = self.x(r, f)
            p.fillRect(QRectF(x, r.top() + 86, 1, 5), QColor(DIM))
            say(p, x - 8, r.top() + 103, f"{f} MHz", DIM, 11)
        name, a, b, c, what, _ = USES[self.at]
        say(p, r.left(), r.top() + 126, f"{name}, {a:g} to {b:g} MHz: {what}", TEXT, 15, True)

    def click(self, ev):
        x = ev.position().x()
        self.at = min(range(len(USES)), key=lambda i: max(self.x(self.area, USES[i][1]) - x, x - self.x(self.area, USES[i][2]), 0))
        self.map.update()

    def tune(self):
        f = USES[self.at][5] * 1e6
        tune_to(self, f, "WFM" if USES[self.at][0] == "FM" else ch.map_mode("", f) if f > 30e6 else "AM")

    def draw_why(self, p, r):
        ground(p, r)
        l, t, w, h = r.left(), r.top(), r.width(), r.height()
        you, plane, far = (l + w * 0.09, t + h - 20), (l + w * 0.68, t + h * 0.52), (l + w * 0.74, t + h - 22)
        bent(p, [(l, t + h * 0.34), (l + w / 2, t - h * 0.12, l + w, t + h * 0.34)], VIOLET, 2, True)
        bent(p, [you, (l + w * 0.4, t + h * 0.12), far], VIOLET)
        bent(p, [you, plane], CYAN)
        bent(p, [you, (l + w * 0.24, t + h - 40, l + w * 0.38, t + h - 27)], ORANGE)
        dots(p, you, plane, far)
        say(p, l + w * 0.52, t + 14, "a high layer bends it back", VIOLET, 13)
        say(p, plane[0] + 9, plane[1] + 5, "plane, straight", CYAN, 13)
        say(p, l + w * 0.17, t + h - 4, "AM, along the ground", ORANGE, 13)
        say(p, you[0] - 32, you[1] + 1, "you", TEXT, 13)

    def draw_looks(self, p, r):
        kinds = (("WFM", "FM radio"), ("AM", "Voice, AM"), ("SSB", "Voice, SSB"), ("CW", "Morse"), ("Data", "Data"))
        w = (r.width() - 6 * (len(kinds) - 1)) / len(kinds)
        for i, (k, words) in enumerate(kinds):
            x = r.left() + i * (w + 6)
            p.drawPixmap(QPointF(x, r.top()), sample(k, int(w), int(r.height() - 38), int(CMAP[200])))
            say(p, x, r.bottom() - 22, words, TEXT, 13)
        say(p, r.left(), r.bottom() - 2, "The colour only shows how strong it is. You tell them apart by their shape", DIM, 12, False, r.width())


class WavesPage(Page):
    CARDS = (("Along the ground: AM radio, below 3 MHz", "Follows the curve of the Earth for 100 km or more, further over the sea."),
             ("Off the sky: shortwave, 3 to 30 MHz", "A high layer bends it back, again and again. It crosses oceans, and changes with the hour and the sun."),
             ("In a straight line: above 30 MHz", "Height and a clear view matter most. Hills and buildings are in the way."),
             ("Under a warm layer: VHF and UHF, now and then", "On calm days with high pressure a signal can travel hundreds of km. See Propagation, Weather."))

    def __init__(self, win):
        super().__init__(win, "Radio guide")
        g = QGridLayout()
        g.setSpacing(10)
        for i, (title, words) in enumerate(self.CARDS):
            g.addWidget(Painted(title, None, lambda p, r, i=i, words=words: self.draw_card(p, r, i, words)), i // 2, i % 2)
        self.v.addLayout(g, 1)
        self.buttons(None, ("Close (Esc)", self.accept))

    def draw_card(self, p, box, i, words):
        wrapped(p, QRectF(box.left(), box.bottom() - 36, box.width(), 38), words, DIM, 13)
        r = box.adjusted(0, 0, 0, -42)
        ground(p, r)
        l, t, w, h = r.left(), r.top(), r.width(), r.height()
        a, b = (l + w * 0.08, t + h - 19), (l + w * 0.92, t + h - 19)
        if i == 0:
            bent(p, [a, (l + w / 2, t + h - 60, *b)], ORANGE)
            dots(p, a, b)
        elif i == 1:
            bent(p, [(l, t + h * 0.4), (l + w / 2, t - h * 0.2, l + w, t + h * 0.4)], VIOLET, 2, True)
            bent(p, [a, (l + w * 0.29, t + h * 0.17), (l + w * 0.5, t + h - 27), (l + w * 0.71, t + h * 0.17), b], VIOLET)
            dots(p, a, b)
        elif i == 2:
            plane, house = (l + w * 0.78, t + h * 0.22), (l + w * 0.52, t + h - 32)
            bent(p, [a, plane], CYAN)
            bent(p, [a, house], RED)
            p.fillRect(QRectF(house[0], t + h - 64, 32, 40), QColor("#626a7b"))
            dots(p, a, plane)
            say(p, plane[0] + 10, plane[1] + 5, "plane", TEXT, 13)
            say(p, house[0] + 40, t + h - 44, "building", TEXT, 13)
        else:
            c = QColor(ORANGE)
            c.setAlpha(120)
            path = QPainterPath(QPointF(l, t + h * 0.46))
            path.quadTo(QPointF(l + w / 2, t + h * 0.12), QPointF(l + w, t + h * 0.46))
            p.setPen(QPen(c, 7))
            p.drawPath(path)
            bent(p, [a, (l + w * 0.23, t + h * 0.42), (l + w * 0.36, t + h - 30), (l + w * 0.5, t + h * 0.36), (l + w * 0.64, t + h - 30), (l + w * 0.77, t + h * 0.42), b], GREEN)
            dots(p, a, b)
            say(p, l + w / 2 - 28, t + h * 0.16, "warm air", ORANGE, 13)


SIGNALS = (("WFM", "WFM, wide FM", "FM radio stations", "Music, clear and wide", "FM radio"), ("FM", "FM and NFM", "Repeaters, CB, ships, rail", "A clear voice, and hiss between calls", "UHF CB"),
           ("AM", "AM", "Airband, AM radio, shortwave", "A voice over a steady line in the middle", "Airband"), ("SSB", "USB and LSB", "Amateurs, planes over the sea", "Like a duck until you tune exactly", "40 m"),
           ("CW", "CW, Morse", "Amateurs, beacons", "Beeps. The app writes the text", "20 m"), ("LoRa", "LoRa", "Meshtastic, sensors", "Chirps. The LoRa tab reads them", None))


class SignalsPage(Page):
    ENTER = True

    def __init__(self, win):
        super().__init__(win, "Radio guide")
        self.at = 0
        self.all = Painted("The colour only shows how strong a signal is. The shape tells you what it is", None, self.draw_all)
        self.all.mousePressEvent = self.click
        self.all.mouseDoubleClickEvent = lambda ev: (self.click(ev), self.hear())
        self.v.addWidget(self.all, 1)
        self.buttons(None, ("Hear one (Enter)", self.hear), ("Close (Esc)", self.accept))

    def draw_all(self, p, r):
        self.area = r
        for x, words in zip((0, 190, 380, 640), ("On the waterfall", "Name", "Where you hear it", "What it sounds like")):
            say(p, r.left() + x, r.top() + 14, words, DIM, 13)
        self.high = h = (r.height() - 22) / len(SIGNALS)
        for i, (kind, name, where, sound, _) in enumerate(SIGNALS):
            y = r.top() + 22 + i * h
            if i == self.at:
                p.fillRect(QRectF(r.left() - 6, y, r.width() + 12, h - 3), QColor(RAISED))
            p.drawPixmap(QPointF(r.left(), y + 3), sample(kind, 160, int(h - 9), int(CMAP[200])))
            for x, words, c in ((190, name, AMBER if i == self.at else TEXT), (380, where, TEXT), (640, sound, TEXT)):
                say(p, r.left() + x, y + h / 2 + 3, words, c, 15)

    def click(self, ev):
        self.at = max(0, min(len(SIGNALS) - 1, int((ev.position().y() - self.area.top() - 22) // self.high)))
        self.all.update()

    def keyPressEvent(self, ev):
        if ev.key() in (Qt.Key.Key_Up, Qt.Key.Key_Down):
            self.at = (self.at + (1 if ev.key() == Qt.Key.Key_Down else -1)) % len(SIGNALS)
            self.all.update()
        else:
            super().keyPressEvent(ev)

    def hear(self):
        name = SIGNALS[self.at][4]
        if name is None:
            self.win.go_tab(2)
            self.accept()
            return
        band = next(b for b in ch.PICKS if b[1] == name)
        f, mode = (14.05, "CW") if SIGNALS[self.at][0] == "CW" else (band[5], band[6])
        tune_to(self, f * 1e6, mode)


WORDS = (("Frequency (MHz)", "How many million times a second the wave swings. It is the address of a channel."), ("Wavelength", "The length of one swing. 300 divided by the MHz gives metres. Antennas are made to fit it."),
         ("Bandwidth", "How much room a signal takes. Too narrow cuts the voice, too wide lets noise in."), ("dB", "How much stronger one thing is than another. 10 dB is 10 times, 20 dB is 100 times."),
         ("Signal above noise", "What decides if you can hear it. Under 6 dB is hard, 20 dB is clear."), ("Gain", "How much the radio turns the signal up. Too much makes signals that aren't there."),
         ("Squelch", "Keeps the speaker quiet until a signal is strong enough."), ("Doppler", "A satellite sounds higher as it comes and lower as it goes. The app follows it."),
         ("CTCSS tone", "A low hum that some radios send, so that only their own group hears them."), ("Polarisation", "Which way up the wave is. Hold your antenna the same way as theirs."),
         ("Solar flux and Kp", "Flux: how much the sun feeds the high layer that bends shortwave. Kp: how disturbed it is."), ("Bias tee", "Power sent up the antenna cable, for an amplifier at the antenna."))


class WordsPage(Page):
    def __init__(self, win):
        super().__init__(win, "Radio guide")
        g = QGridLayout()
        g.setSpacing(9)
        for i, (word, text) in enumerate(WORDS):
            g.addWidget(Painted("", None, lambda p, r, word=word, text=text: (say(p, r.left(), r.top() + 13, word, AMBER, 16, True), wrapped(p, r.adjusted(0, 21, 0, 8), text, TEXT, 14))), i // 2, i % 2)
        self.v.addLayout(g, 1)
        self.buttons(None, ("Close (Esc)", self.accept))


GUIDE = {"Spectrum map": MapPage, "How waves travel": WavesPage, "Signal types": SignalsPage, "Words explained": WordsPage}
