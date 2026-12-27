"""The Signals page: what is on the air around you, beyond voice."""
import html
import os
import time
from collections import Counter, deque

import numpy as np
from PyQt6.QtCore import QEvent, QPointF, QRectF, QSize, Qt, QTimer, QUrl
from PyQt6.QtGui import QColor, QDesktopServices, QIcon, QImage, QPainter, QPainterPath, QPen
from PyQt6.QtWidgets import QComboBox, QHBoxLayout, QHeaderView, QInputDialog, QLabel, QMessageBox, QStackedWidget, QTableWidgetItem, QTextBrowser, QVBoxLayout, QWidget

from . import about, airsea, devices, finder, hints, history, kinds, logos, mac, maps, names, record, routes, sats, shapes, signals, sorting, stations, world, wxsat
from . import channels as ch
from .gps import THIS_MAC, Gps, gpx, trimmed
from .gps import home as gps_home
from .mapview import CITIES, MapView, OrbitChart, RouteBox, SkyChart, TrackBox, TripChart
from .theme import AMBER, DIM, LINE, PANEL
from .dialogs import CommentBox, DetailsBox, PassesBox, PictureBox, SignalsBox, fill, fit, paged, shade, table

COLOURS = ["#ffb03a", "#6cc7dc", "#7bd88f", "#ff8a70", "#c3a6ff", "#f2e27a", "#7fb2ff", "#f59ad0"]
ISM = [("433.92 MHz sensors and remotes", 433.92e6), ("915 MHz sensors and meters", 916.0e6),
       ("868.3 MHz (Europe)", 868.3e6), ("315 MHz (imported remotes)", 315.0e6)]


def moved(values, at):
    """The values in the order the rows are shown."""
    return [values[i] if i < len(values) else None for i in at]


def kept(scroll, old, new):
    """Where to scroll to so the rows you were looking at stay put when others come in above them. At the top it stays at the top, to show the newest."""
    if not 0 < scroll < len(old) or old[scroll] not in new:
        return scroll
    before, after = set(old), set(new)
    same = [k for k in old if k in after] == [k for k in new if k in before]       # not when the list was put in another order
    return new.index(old[scroll]) if same else scroll


def nearest(keys, key, row):
    """The row with this key. Two signals close together in a sweep share one, so then the one nearest to where you were."""
    return min((i for i, k in enumerate(keys) if k == key), key=lambda i: abs(i - row), default=None)


class WifiChart(QWidget):
    """Each access point as a hump: position and width are its channel, height its signal."""

    def __init__(self):
        super().__init__()
        self.nets, self.mon, self.by = [], None, ""          # mon: monitor mode's counts and channel while it is on

    def paintEvent(self, _):
        from .ui import DIM, PANEL, font
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.fillRect(self.rect(), QColor(PANEL))
        w, h = self.width(), self.height()
        if self.mon:                            # it must be plain that this is not the normal scan
            (devs, aps, frames, rate), where = self.mon
            p.fillRect(QRectF(0, 0, w, 30), QColor(AMBER))
            p.setPen(QColor("#15171b"))
            p.setFont(font(15, bold=True))
            p.drawText(QRectF(10, 0, w - 20, 30), Qt.AlignmentFlag.AlignVCenter, f"MONITOR MODE ON{self.by and ', ' + self.by}   {devs} devices   {aps} access points   {frames:,} frames, {rate:.0f} a second")
            p.setFont(font(13))
            p.drawText(QRectF(10, 0, w - 20, 30), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight, where)
            p.translate(0, 30)
            h -= 30
        base, split = h - 24, w * 0.42
        bands, edges = [("2.4 GHz", 2400, 2490), ("5 GHz", 5160, 5900)], [(0, split), (split + 8, w)]
        if any(n["freq"] > 5925 for n in self.nets):            # the AC1200 also hears 6 GHz
            bands.append(("6 GHz", 5925, 7125))
            edges = [(0, w * 0.28), (w * 0.28 + 8, w * 0.64), (w * 0.64 + 8, w)]
        for (name, a, b), (x0, x1) in zip(bands, edges):
            def x(f):
                return x0 + (f - a) / (b - a) * (x1 - x0)
            p.setFont(font(13, bold=True))
            p.setPen(QColor(DIM))
            p.drawText(QPointF(x0 + 8, 18), name)
            p.drawLine(QPointF(x0, base), QPointF(x1, base))
            p.setFont(font(12))
            marks = [(c, 2407 + 5 * c) for c in (1, 6, 11)] if a < 3000 else [
                (c, 5000 + 5 * c) for c in (36, 52, 100, 116, 132, 149, 165)] if a < 5900 else [
                (c, 5950 + 5 * c) for c in (1, 33, 65, 97, 129, 161, 193, 225)]
            for c, f in marks:
                p.drawText(QRectF(x(f) - 20, base + 3, 40, 18), Qt.AlignmentFlag.AlignCenter, str(c))
            taken = []
            seen = set()
            for n in sorted((n for n in self.nets if a <= n["freq"] <= b), key=lambda n: -n["signal"]):
                if n["bssid"] in seen:              # heard by two adapters: draw the stronger
                    continue
                seen.add(n["bssid"])
                col = QColor("#7f8792") if n["ssid"].startswith("(hidden") else QColor(COLOURS[sum(n["ssid"].encode()) % len(COLOURS)])
                mid, half = x(n["freq"]), max(8, n["width"] / 2 / (b - a) * (x1 - x0))
                top = base - n["signal"] / 100 * (base - 41)
                path = QPainterPath(QPointF(mid - half, base))
                path.cubicTo(QPointF(mid - half * 0.75, top), QPointF(mid - half * 0.5, top), QPointF(mid, top))
                path.cubicTo(QPointF(mid + half * 0.5, top), QPointF(mid + half * 0.75, top), QPointF(mid + half, base))
                p.setPen(QPen(col, 1.6))
                p.drawPath(path)
                col.setAlpha(34)
                p.fillPath(path, col)
                text = p.fontMetrics().elidedText("(hidden)" if n["ssid"].startswith("(hidden") else n["ssid"], Qt.TextElideMode.ElideRight, 110)
                tw = p.fontMetrics().horizontalAdvance(text)
                box = QRectF(min(max(mid - tw / 2, x0 + 2), x1 - tw - 2), top - 17, tw, 15)
                if not any(box.intersects(t) for t in taken):
                    p.setPen(QColor("#eceae4"))
                    p.drawText(box, Qt.AlignmentFlag.AlignCenter, text)
                    taken.append(box)


class SweepChart(QWidget):
    """Trace on top, history below. Click to tune there."""

    def __init__(self, pick):
        super().__init__()
        self.pick, self.a, self.b, self.row, self.hist = pick, 0, 1, None, deque(maxlen=200)
        self.setCursor(Qt.CursorShape.CrossCursor)

    def band(self, a, b):
        self.a, self.b, self.row = a, b, None
        self.hist.clear()

    def feed(self, row):
        self.row = row
        self.hist.appendleft(row)
        self.update()

    def mousePressEvent(self, e):
        self.pick(self.a + (self.b - self.a) * e.position().x() / self.width())

    def paintEvent(self, _):
        from .ui import BG, CMAP, DIM, PANEL, font, heat, heat_brush, polyline, to_pixels, trace
        p = QPainter(self)
        w, h = self.width(), self.height()
        cut = int(h * 0.56)
        axis = cut - 20
        p.fillRect(self.rect(), QColor(PANEL))
        p.fillRect(0, cut, w, h - cut, QColor(BG))
        p.setFont(font(12))
        span = (self.b - self.a) / 1e6
        step = next(s for s in (0.5, 1, 2, 5, 10, 20, 50, 100) if span / s <= 14)
        f = np.ceil(self.a / 1e6 / step) * step
        while f * 1e6 <= self.b:
            x = (f * 1e6 - self.a) / (self.b - self.a) * w
            p.setPen(QColor("#2a2e36"))
            p.drawLine(QPointF(x, 0), QPointF(x, axis))
            p.setPen(QColor(DIM))
            if 20 < x < w - 20:
                p.drawText(QRectF(x - 40, axis + 2, 80, 16), Qt.AlignmentFlag.AlignCenter, f"{f:g}")
            f += step
        if self.row is None:
            p.drawText(QRectF(0, 0, w, axis), Qt.AlignmentFlag.AlignCenter, "First sweep running")
            return
        floor = float(np.median(self.row))
        top = max(floor + 45, float(self.row.max()) + 4)

        def y(v):
            return 4 + (top - v) / (top - floor + 6) * (axis - 4)
        n = len(self.row)
        low = floor - 100
        tr = polyline(y(np.maximum(to_pixels(self.row - low, 0, n, w) + low, floor - 6)))
        path = QPainterPath()
        path.addPolygon(tr)
        path.lineTo(w, axis)
        path.lineTo(0, axis)
        p.fillPath(path, heat_brush(y, floor, 105))
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        trace(p, tr, heat_brush(y, floor))
        img = np.array([heat(to_pixels(r - low, 0, n, w) + low - floor) for r in list(self.hist)[:(h - cut) // 4 + 1]])
        img = CMAP[np.repeat(img.astype(np.uint8), 4, axis=0)[:h - cut]]
        p.drawImage(0, cut, QImage(img.tobytes(), w, len(img), w * 4, QImage.Format.Format_RGB32))


MAPPED = (3, 6, 8, 9, 10, 12)             # tabs with a map
DETAILED = (6, 7, 8, 10, 11)         # tabs that always show the details of one row
TELLING = (0, 3, 6, 8, 9, 10, 11, 12)     # tabs whose saved tables give away roughly where you are

# places to listen that don't let other apps play their sound, or have no way for an app to connect
SITES = (("LiveATC: airports around the world", "https://www.liveatc.net/"), ("Moorabbin Airport, from Tristar Aviation", "https://www.tristaraviation.com.au/radio.html"),
         ("Broadcastify: scanners", "https://www.broadcastify.com/listen/"), ("WebSDR receivers", "http://www.websdr.org/"),
         ("DXZone: more online receivers", "https://www.dxzone.com/catalog/Internet_and_Radio/Online_Receivers/"))


class SignalsPage(QWidget):
    TABS = ["Wi-Fi", "Bluetooth", "LoRa mesh", "APRS", "Sub-GHz", "Band sweep", "ADS-B", "ATC", "AIS", "GPS", "Satellites", "Finder", "Int.Rdo"]

    def __init__(self, win):
        super().__init__()
        from .ui import DIM, SpectrumPlot, Waterfall, pencil_icon
        from .world_ui import StationPanel, WorldPanel
        self.win, self.tab, self.src, self.shown = win, None, None, -1
        self.back = None
        self.wifi, self.bt = signals.Wifi(), signals.Bluetooth()
        self.lora, self.aprs, self.sub = signals.Lora(), signals.Aprs(), signals.SubGhz()
        self.monitor, self.voice = signals.Monitor(), signals.Voice()
        self.texts, self.texting, self.routes = finder.Finder(), False, routes.Updater()      # texting: the ADS-B tab shows ACARS
        self.adsb, self.ais = airsea.Adsb(), airsea.Ais()
        self.gps, self.sats, self.finder = Gps(), sats.Satellites(self.place), finder.Finder()
        self.world = world.World(self.shown_place)
        self.world.play = lambda x: win.engine.play(x, self.world.freq, self.world.mode)
        self.stations, self.stationing = stations.Stations(), bool(win.settings.get("stations"))     # stationing: Int.Rdo shows stations, not receivers
        self.stations.play = lambda x: win.engine.play(x, 0, "")
        self.voice.steady, self.wifi.heard = win.engine.steady, self.monitor.heard
        self.gps.port = win.settings.get("gps_port") or (self.gps.port if devices.board() else None)
        self.hsweep, self.swept, self.paused_radio, self.alarm = None, signals.SweepLog(), False, False
        self.kept, self.row_key, self.listed = None, None, []       # radio settings to put back; the picked row; keys of the rows
        v = QVBoxLayout(self)
        v.setContentsMargins(8, 8, 8, 8)
        v.setSpacing(6)
        self.opts = QComboBox()
        self.opts.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.opts.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        self.opts.setMinimumWidth(170)
        self.opts.setMaximumWidth(300)
        self.opts.activated.connect(self.option)
        self.opts.setToolTip("Pick what this tab shows (C)")
        self.wchart, self.schart = WifiChart(), SweepChart(self.tune)
        self.plot, self.fall = SpectrumPlot(win.view, win), Waterfall(win.view)
        self.plot.setMinimumHeight(90)
        for x in (self.plot, self.fall):
            x.panned.connect(self.pan)
        self.plot.labels = False
        radio, self.map, self.sky = QWidget(), MapView(win), SkyChart(self.gps)
        self.dome = OrbitChart(self.sats)
        self.dome.picked.connect(self.show_key)
        self.map.picked.connect(self.show_key)
        self.map.place = self.set_place
        self.trip = TripChart(self.gps)
        rv = QVBoxLayout(radio)
        rv.setContentsMargins(0, 0, 0, 0)
        rv.setSpacing(4)
        rv.addWidget(self.plot, 5)
        rv.addWidget(self.fall, 5)
        self.charts = QStackedWidget()
        self.abroad = WorldPanel(win, self.world)
        self.onair = StationPanel(self.stations)
        for c in (self.wchart, radio, self.schart, self.sky, self.dome, self.abroad, self.onair):
            self.charts.addWidget(c)
        self.upper = high = QHBoxLayout()
        high.addWidget(self.charts, 1)
        high.addWidget(self.map, 1)
        v.addLayout(high, 5)
        self.column = v
        self.map.wide = lambda on: self.charts.setVisible(not (on and self.tab in MAPPED))
        self.holder = QStackedWidget()
        self.tables = {}
        self.logos_at = 0                           # goes up when new logos were downloaded
        self.codes = {}                             # the countries of what Int.Rdo lists
        self.listing = {}                           # source: the keys of its rows, as last shown
        self.sorted = {}                            # source: (column, is it from high to low), when you clicked a header
        self.opened = False                         # Band sweep: whether Enter opened the details
        self.swept_rows = []                        # the signals in the Band sweep table, in the order shown
        self.pictures = {}                          # source: {column: (what decides the picture, from the row and its key; the picture; the column it sorts by)}
        pictures = {
            self.adsb: (("Flag", "Airline", lambda r, k: names.home(r[0]) or names.code(self.adsb.country(k)), logos.flag, None), ("Logo", "Airline", lambda r, k: r[0], logos.of, "Airline"), ("Type", "From", lambda r, k: self.adsb.shape(k), shapes.icon, None)),
            self.texts: (("Flag", "From", lambda r, k: names.home(names.callsign(k[2])), logos.flag, None), ("Logo", "From", lambda r, k: names.callsign(k[2]), logos.of, None)),
            self.sub: (("Type", "Device", lambda r, k: kinds.radio(r[1], r[5]), logos.device, None),),
            self.voice: (("Now", "Time", lambda r, k: "volume-2" if self.voice.hearing(k) else "", logos.device, None), ("Type", "Channel", lambda r, k: kinds.channel(r[1], r[2]), logos.device, None),),
            self.sats: (("Flag", "Satellite", lambda r, k: self.sats.home(k), logos.flag, None),),
            self.ais: (("Ship", "MMSI", lambda r, k: self.ais.shape(k), shapes.icon, None), ("Flag", "Country", lambda r, k: names.ship(r[1])[0], logos.flag, "Country")),
            self.world: (("Flag", "Region", lambda r, k: self.codes.get(k, ""), logos.flag, None),),
            self.stations: (("Flag", "Country", lambda r, k: self.codes.get(k, ""), logos.flag, "Country"),),
            self.gps: (("Flag", "System", lambda r, k: gps_home(*k), logos.flag, None),),
            self.wifi: (("Type", "Network", lambda r, k: kinds.network(r[0], r[9]), logos.device, None),),
            self.monitor: (("Type", "Kind", lambda r, k: kinds.network(r[1], r[7]) if r[0] == "Access point" else kinds.client(r[7]), logos.device, None),),
            self.bt: (("Type", "Name", lambda r, k: kinds.bluetooth(r[1], r[0]), logos.device, None),)}
        self.typed = {src: p[2] for src, ps in pictures.items() for p in ps if p[0] == "Type"}
        self.logo = len(self.adsb.columns) + 1
        for src in (self.wifi, self.bt, self.lora, self.aprs, self.sub, None, self.adsb, self.voice, self.ais, self.monitor, self.texts, self.gps, self.sats, self.finder, self.world, self.stations):
            t = table(src.columns if src else signals.SweepLog.columns, None)
            t.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            t.cellDoubleClicked.connect(self.row_picked)
            t.cellClicked.connect(self.row_clicked)
            h = t.horizontalHeader()
            h.setSectionsClickable(True)
            h.setCursor(Qt.CursorShape.PointingHandCursor)
            h.sectionClicked.connect(self.sort_by)
            for name, before, *how in pictures.get(src, ()):        # columns of the table only, so saved files and the history stay text
                c = t.columnCount()
                self.pictures.setdefault(src, {})[c] = how
                t.insertColumn(c)
                t.setHorizontalHeaderItem(c, QTableWidgetItem(name))
                h.setSectionResizeMode(c, QHeaderView.ResizeMode.Fixed)
                h.resizeSection(c, logos.WIDE + 14)
                h.moveSection(c, h.visualIndex(src.columns.index(before)))
                t.setIconSize(QSize(logos.WIDE, logos.HIGH))
            if src is self.aprs:                # the message gets all the room, and the packet it came from is in the details
                h.setStretchLastSection(False)
                h.setSectionResizeMode(src.columns.index("Message"), QHeaderView.ResizeMode.Stretch)
                t.setColumnHidden(src.columns.index("Packet"), True)
            self.tables[src] = t
            self.holder.addWidget(t)
        low = QHBoxLayout()
        low.addWidget(self.holder, 1)
        self.facts = paged(QTextBrowser())
        self.facts.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.facts.setStyleSheet(f"QTextBrowser {{ background:{PANEL}; border:0; padding:6px; font-size:14px }}")
        self.panel, side = QWidget(), QVBoxLayout()             # your comment, then the details
        self.panel.setLayout(side)
        self.panel.setFixedWidth(400)
        side.setContentsMargins(0, 0, 0, 0)
        side.setSpacing(4)
        self.b_comment = win.button("", self.edit_comment)
        self.b_comment.setIcon(pencil_icon())
        self.b_comment.setIconSize(QSize(14, 14))
        self.b_comment.setToolTip("View, add or change your comment (T)")
        self.b_comment.setStyleSheet("QPushButton { font-size:14px }")        # as the details under it
        side.addWidget(self.b_comment)
        side.addWidget(self.facts, 1)
        self.vol_box = QWidget()                # the same volume as on Main, in the tabs that play sound
        self.vol_box.setObjectName("volume")
        self.vol_box.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self.vol_box.setStyleSheet(f"#volume {{ background:{PANEL}; border:1px solid {LINE}; border-radius:4px }}")
        row = QHBoxLayout(self.vol_box)
        row.setContentsMargins(6, 4, 4, 4)
        self.vol_l, self.vol = win.slider(row, 0, 100, win.vol.setValue)
        self.vol_l.setStyleSheet("background:transparent")
        self.vol.setStyleSheet("background:transparent")
        self.vol_l.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.vol.setValue(win.vol.value())
        self.vol_l.setText(win.vol_l.text())
        self.vol_box.setToolTip("Volume (- and =)")
        self.b_mute = win.mute_button()
        row.addWidget(self.b_mute)
        side.addWidget(self.vol_box)
        self.panel.hide()
        low.addWidget(self.panel)
        self.trip.setFixedWidth(610)
        low.addWidget(self.trip)
        v.addLayout(low, 5)
        foot = QHBoxLayout()
        self.note = QLabel()
        self.note.setStyleSheet(f"color:{DIM}")
        self.note.setWordWrap(True)
        foot.addWidget(self.opts)
        foot.addWidget(self.note, 1)
        self.b_run = win.button("Stop (O)", self.toggle)
        self.b_save = win.button("Save table (L)", self.save)
        self.b_raw = win.button("Record raw (Q)", win.toggle_raw)
        self.b_raw.setCheckable(True)
        self.b_place, self.b_orbits = win.button("Set place (P)", self.set_place), win.button("Update orbits (E)", self.update_orbits)
        self.b_track, self.b_reset = win.button("Save track (K)", self.save_track), win.button("Reset trip (Z)", self.reset_trip)
        self.b_routes = win.button("Get routes (E)", self.get_routes)
        self.b_routes.setToolTip("Download the list that says where flights come from and go to, and the airline logos, about 9 MB. They then work without internet")
        self.b_more = win.button("More (O)", self.open_more)
        self.b_more.setToolTip("Other places to listen, in your browser")
        self.b_find, self.b_kind = win.button("Find (/)", self.find_name), win.button("Stations (S)", self.toggle_stations)
        self.b_listen = win.button("Listen (Enter)", self.listen)
        self.b_texts = win.button("Show ACARS (A)", self.toggle_texts)
        self.b_iss = win.button("Show ISS (A)", self.toggle_iss)
        self.b_iss.setToolTip("Listen for the space station on 145.825 MHz, or for stations on the ground on 145.175 MHz")
        for b in (self.b_kind, self.b_listen, self.b_texts, self.b_iss):    # the ones that change what a tab is for stand out
            b.setStyleSheet("QPushButton { background:#4d5463; border-color:#626a7b } QPushButton:hover { border-color:#8b929e } QPushButton:pressed { background:#5d6577 }")
        self.b_details = win.button("Details (D)", self.show_details)
        self.b_details.setToolTip("Everything about the picked row in a larger window, also by clicking the details. For aircraft, ships and satellites it looks\n"
                                  "up a picture and more facts on the internet, so those sites see which one you ask for")
        self.facts.viewport().installEventFilter(self)
        self.b_picture = win.button("Picture (P)", self.show_picture)
        self.b_picture.setToolTip("A photo of the picked aircraft, from the internet, so that site sees which one you ask for")
        self.b_signals = win.button("Signals (S)", self.show_signals)
        self.b_signals.setToolTip("Everything the picked satellite sends, by kind. Pick one to listen to it, or to open the tab that reads it")
        self.b_passes = win.button("Pic Passes (N)", self.show_passes)
        self.b_passes.setToolTip("When the satellites that send pictures pass over in the next two days. Pick one to wait for it on Main")
        self.b_route = win.button("Route (M)", self.show_route)
        self.b_route.setToolTip("A map of where the picked flight comes from and goes to")
        self.b_hide = win.button("Hide place (H)", self.hide_place)
        self.b_hide.setCheckable(True)
        self.b_hide.setToolTip("Keep your position off the screen, for photos and sharing")
        self.b_hide.setChecked(bool(win.settings.get("hide_place")))
        self.gps.hidden = self.map.hidden = self.b_hide.isChecked()
        self.b_mon = win.button("Monitor mode (M)", self.toggle_monitor)
        self.b_mon.setCheckable(True)
        self.b_cap = win.button("Record capture (R)", self.toggle_capture)
        self.b_cap.setCheckable(True)
        self.b_cap.setToolTip("Save every frame monitor mode hears, for Wireshark. Only while monitor mode is on")
        self.b_next, self.b_skip = win.button("Next (N)", self.next_one), win.button("Skip (X)", win.scan_skip)
        self.b_hold = win.button("Stay here (H)", self.stay_here)
        self.b_hold.setCheckable(True)
        self.b_rec = win.button("Record (R)", win.toggle_record)
        self.b_rec.setCheckable(True)
        self.b_sound = win.button("Restart sound (K)", win.restart_sound)
        self.b_sound.hide()
        self.wanted = None                      # a satellite to pick as soon as it is in the list
        self.foot, self.evened = (self.b_kind, self.b_listen, self.b_find, self.b_more, self.b_details, self.b_picture, self.b_signals, self.b_passes, self.b_route, self.b_texts, self.b_iss, self.b_routes, self.b_hide, self.b_place, self.b_track, self.b_reset, self.b_orbits, self.b_mon, self.b_cap, self.b_hold, self.b_next, self.b_skip, self.b_rec, self.b_raw, self.b_save, self.b_run, self.b_sound), []
        for b in self.foot:
            b.setStyleSheet("QPushButton { padding:3px 9px; font-size:14px }")
            foot.addWidget(b)
        v.addLayout(foot)

    # ---- opening and closing ----
    def tab_for(self, c):
        """The tab that decodes a channel of the Signals list, or None."""
        first = c.comment.split(":")[0] if c else ""
        if first in ("ATC", "Finder") and c.name.startswith(("ACARS", "VDL")):
            return 6                            # lists made before these moved to the ADS-B tab
        return next((i for i, n in enumerate(self.TABS) if first == n), None)

    def open(self, tab=None, channel=True):
        """channel: opened to decode the channel on the main screen, so its frequency goes before your last pick in the tab's list."""
        if self.win.pages.currentIndex():
            return
        e = self.win.engine
        self.back = (e.freq, e.mode, self.win.view.span)
        self.win.view.span = None
        self.win.pages.setCurrentIndex(1)
        self.select(self.tab or 0 if tab is None else tab, e.freq, channel)

    def close_page(self):
        if not self.win.pages.currentIndex():
            return
        self.halt()
        self.win.pages.setCurrentIndex(0)
        f, m, self.win.view.span = self.back
        if self.picked:
            self.win.tune_free(*self.picked[:2])
            if len(self.picked) > 2 and self.picked[2] is not None:
                self.win.engine.track(self.picked[2])
        else:
            self.win.engine.tune(f, m)
        self.win.match()
        self.win.reveal()
        self.win.mark_tab()

    def select(self, i, freq=None, channel=True):
        self.halt()
        self.tab, self.picked, self.shown = i, None, -1
        self.win.mark_tab()
        if i == 6 and freq and self.tab_for(self.win.chan()) == 6:
            self.texting = 130e6 < freq < 138e6
        if i == 3 and freq:                     # from a channel on the main screen
            self.aprs.freq = next((f for f in (self.aprs.ISS, self.aprs.NORMAL) if abs(f - freq) < 5e3), self.aprs.freq)
        self.b_iss.setVisible(i == 3)
        self.b_iss.setText("Show ground (A)" if self.aprs.freq == self.aprs.ISS else "Show ISS (A)")
        texts = i == 6 and self.texting
        self.charts.setCurrentIndex([0, 0, 1, 1, 1, 2, 1, 1, 1, 3, 4, 1, 6 if self.stationing else 5][i])
        self.map.setVisible(i in MAPPED and not texts)
        self.map.room = 0.25 if i == 6 else 1.0             # aircraft come from all sides, so leave them space
        self.map.widen()
        self.upper.setStretch(0, 2 if i == 3 else 1)          # APRS: the map takes a third
        self.map.mark = {6: "plane", 10: "satellite"}.get(i, "")
        self.charts.setVisible(i != 1)          # Bluetooth is all in its table
        self.column.setStretch(0, {0: 3, 1: 0}.get(i, 17))      # the lower half, with the table, is a little taller
        self.column.setStretch(1, {0: 7, 1: 5}.get(i, 23))
        self.b_texts.setVisible(i == 6)
        self.b_texts.setText("Show ADS-B (A)" if texts else "Show ACARS (A)")
        self.b_details.setVisible(i != 12)
        self.b_picture.setVisible(i == 6 and not texts)
        self.b_signals.setVisible(i == 10)
        self.b_passes.setVisible(i == 10)
        self.b_route.setVisible(i == 6 and not texts)
        self.b_routes.setVisible(i == 6 and not texts)
        self.b_routes.setText("Get routes (E)" if self.routes.age() is None else "Update routes (E)")
        self.map.shapes = {}
        self.map.points, self.map.auto, self.map.track, self.map.far = [], True, None, 1e9 if i in (10, 12) else 400
        self.b_place.setVisible(i in (9, 10))
        self.map.placing(i in (3, 6, 8) and not texts)
        self.b_orbits.setVisible(i == 10)
        for b in (self.b_kind, self.b_listen, self.b_find, self.b_more):
            b.setVisible(i == 12)
        self.b_kind.setText("Receivers (S)" if self.stationing else "Stations (S)")
        self.b_run.setVisible(i != 12)
        self.b_hide.setVisible(i in MAPPED and i != 12 and not texts)     # Int.Rdo has it in its More menu
        for b in (self.trip, self.b_track, self.b_reset):
            b.setVisible(i == 9)
        self.map.pick, self.map.behind = None, sats.BEHIND
        city = self.sat_city() if i == 10 else None
        self.map.look = (*city, 5000) if city else None         # as far as satellites near the horizon can be
        self.map.empty = "Your position appears here" if i == 9 else "Positions appear here"
        self.b_mon.setChecked(False)
        self.wchart.mon = None
        self.opts.clear()
        self.ports = self.gps.ports() if i == 9 else []
        items = {9: self.port_names(), 0: self.adapters(signals.wifi_adapters()) if i == 0 else [], 1: self.adapters(signals.bluetooth_adapters()) if i == 1 else [], 2: list(signals.PRESETS), 4: [n for n, _ in ISM], 5: [n for n, _, _ in signals.SWEEPS],
                 6: [n for n, _ in finder.AIR] if texts else [], 7: self.airbands(), 10: [n for n, _ in sats.GROUPS], 11: [n for n, _ in finder.CHOICES], 12: list(stations.PLACES if self.stationing else world.REGIONS)}.get(i, [])
        self.opts.addItems(items)
        self.opts.setVisible(len(items) > 1)
        near = {2: [p[0] for p in signals.PRESETS.values()], 4: [f for _, f in ISM]}.get(i, [])
        old = items.index(self.win.settings["lora"]) if i == 2 and self.win.settings.get("lora") in items else 0
        if i == 11:
            here = freq and self.tab_for(self.win.chan()) == 11
            want = self.win.settings.get("finder")
            old = finder.choice_for(freq) if here else items.index(want) if want in items else 0
        if texts and freq and freq > 135e6:
            old = 1
        if i == 12 and self.stationing and self.win.settings.get("stations_of") in items:
            old = items.index(self.win.settings["stations_of"])
        old = next((k for k, f in enumerate(near) if freq and abs(f - freq) < 1e5), old)
        last = self.win.settings.get("picks", {}).get(self.list_name())
        if last in items and not (channel and freq and self.tab_for(self.win.chan()) == i) and self.usable(i, items.index(last)):
            old = items.index(last)
        if i == 9:
            old = self.port_now()
        self.opts.setCurrentIndex(old)
        self.b_raw.setVisible(i in (2, 3, 4, 6, 8))
        self.b_mon.setVisible(i == 0 and not mac.ON)            # macOS has no way to do this
        self.b_cap.setVisible(i == 0 and not mac.ON)
        self.begin()

    def airbands(self):
        """ATC choices: every airband voice channel, then each list that has some."""
        def voice(cs):
            return list({c.freq: c for c in cs if c.mode == "AM" and 118e6 <= c.freq < 137e6 and not c.skip and c.receivable}.values())
        every = voice(c for n, v in self.win.lists.items() if n != ch.FAR for c in v)
        self.bands = [("All airband voice", every)] if every else []
        self.bands += [(n, voice(v)) for n, v in self.win.menu.items() if voice(v) and len(voice(v)) != len(every)]
        return [n for n, _ in self.bands]

    @property
    def finds(self):
        """The Finder or the ADS-B tab's message reader, while one of them is in use."""
        return self.src if self.src in (self.finder, self.texts) else None

    def toggle_texts(self):
        """One SDR can't hear 131 and 1090 MHz at once, so the ADS-B tab shows one or the other."""
        self.texting = not self.texting
        self.select(6)

    def toggle_iss(self):
        """APRS on the ground and from the space station are 650 kHz apart, and the tab reads one of them."""
        self.aprs.freq = self.aprs.NORMAL if self.aprs.freq == self.aprs.ISS else self.aprs.ISS
        self.select(3)

    def get_routes(self):
        self.routes.go()

    def toggle_monitor(self):
        """Monitor mode takes a USB adapter off normal Wi-Fi while it is on. The built-in adapter keeps its connection."""
        on = self.b_mon.isChecked()
        self.halt()
        if on:
            k = self.opts.currentIndex()
            self.before_mon = self.radios[k - 1] if len(self.radios) > 1 and k > 0 else None
            self.monitor.choose(signals.wifi_adapters(), self.radios[k - 1] if len(self.radios) > 1 and 0 < k <= len(self.radios) else None)
        elif self.opts.count() > 1:                 # back to what was picked
            self.opts.setCurrentIndex(self.radios.index(self.before_mon) + 1 if self.before_mon in self.radios else 0)
        self.begin()

    def toggle_capture(self):
        """Save what monitor mode hears to a file, frame by frame."""
        m = self.monitor
        if m.capture:
            name = os.path.basename(m.save())
            self.tell(f"Saved {name} in Documents/SpectrumDeck/Captures. Keep it private: it holds other people's devices.", 12)
            self.win.say(f"Saved {name}. Press C to see it.", 200)
        elif self.src is m and m.running:
            m.save(record.capture_path())
        self.show_capture()

    def show_capture(self):
        """The button is grey while monitor mode is off, and counts while it saves."""
        m = self.monitor
        if m.capture.get("error"):
            self.tell(f"The capture stopped: {m.capture['error']}", 15)
            m.capture = {}
        on = bool(m.capture)
        self.b_cap.setEnabled(self.src is m and m.running)
        self.b_cap.setChecked(on)
        self.b_cap.setText(f"Capture {m.capture['bytes'] / 1e6:.1f} MB" if on else "Record capture (R)")

    def adapters(self, found):
        """Wi-Fi or Bluetooth choices: every adapter together, then each alone."""
        self.radios = found
        one = [f"{label} only" for _, label in self.radios]
        return (["Both adapters together" if len(one) == 2 else "All adapters together"] + one) if len(one) > 1 else one

    def list_name(self):
        """What the tab's pick list is called in the settings. Int.Rdo and ADS-B each have two."""
        return "Stations" if self.tab == 12 and self.stationing else "ACARS" if self.tab == 6 else self.TABS[self.tab]

    def usable(self, i, k):
        """Whether the band a list remembers can be received now: the SDR may be another one, or the HackRF unplugged."""
        if i != 5:
            return True
        _, a, b = signals.SWEEPS[k]
        return devices.usb_has(0x1d50, 0x6089) if b > 1766e6 else ch.RANGE[0] <= a and b <= ch.RANGE[1]

    def option(self):
        """A pick from the list. The tab opens with it from now on."""
        if self.tab == 9:
            self.pick_port()
            return
        self.win.settings.setdefault("picks", {})[self.list_name()] = self.opts.currentText()
        try:
            self.win.save_settings()
        except OSError:
            pass                                    # a full disk: it is tried again when the app closes
        self.halt()
        self.swept = signals.SweepLog()
        self.begin()

    def port_names(self):
        """The GPS list, on a computer without the AIO v2 board: find it by itself, or a port you pick."""
        return ["Find the GPS by itself", *(label for _, label in self.ports)] if self.ports else []

    def port_now(self):
        return next((k for k, (path, _) in enumerate(self.ports, 1) if path == self.gps.port), 0)

    def pick_port(self):
        k = self.opts.currentIndex()
        self.gps.port = self.win.settings["gps_port"] = self.ports[k - 1][0] if 0 < k <= len(self.ports) else None
        self.halt()
        self.begin()

    def look_for_ports(self):
        """A GPS plugged in while the tab is open joins the list."""
        now = self.gps.ports()
        if now != self.ports and not self.opts.view().isVisible():
            self.ports = now
            self.opts.clear()
            self.opts.addItems(self.port_names())
            self.opts.setCurrentIndex(self.port_now())
            self.opts.setVisible(bool(now))
            self.even_buttons()

    def look_for_adapters(self):
        """A Wi-Fi or Bluetooth adapter that is plugged in or out while its tab is open. It counts once it was there twice: a new one is often renamed first."""
        now = signals.bluetooth_adapters() if self.tab == 1 else signals.wifi_adapters()
        steady, self.last_look = now == self.last_look, now
        if now == self.radios or not steady or self.src is self.monitor or self.opts.view().isVisible():
            return
        was, k = self.radios, self.opts.currentIndex()
        kept = was[k - 1] if len(was) > 1 and k > 0 else None
        items = self.adapters(now)
        saved = self.win.settings.get("picks", {}).get(self.list_name()) if len(was) < 2 else None
        self.opts.clear()
        self.opts.addItems(items)
        self.opts.setCurrentIndex(now.index(kept) + 1 if kept in now and len(now) > 1 else items.index(saved) if saved in items else 0)
        self.opts.setVisible(len(items) > 1)
        self.even_buttons()
        s = self.src
        use = self.picked_radios()
        if s and use != s.radios:
            again = s.running or s.failed       # not when it was stopped by hand
            if again and not (s is self.wifi and s.running and use):
                s.stop()
                s.use(use)
                s.start()
            else:                               # a Wi-Fi scan takes the new list along on its next round
                s.use(use)
        a, b = Counter(n for _, n in was), Counter(n for _, n in now)
        self.tell(". ".join(f"{word}: {', '.join(x.elements())}" for word, x in (("Plugged in", b - a), ("Unplugged", a - b)) if x))

    def picked_radios(self):
        k = self.opts.currentIndex()
        return self.radios if len(self.radios) < 2 or k <= 0 else [self.radios[k - 1]]

    def sat_city(self):
        """(lat, lon) the satellite map opens on: a city, never your own position. None for the whole world."""
        want, here = self.win.settings.get("sat_map", "Nearest city"), self.place()
        if want == "Nearest city" and here:
            want = min(CITIES, key=lambda c: maps.distance(here[:2], c[1:])[0])[0]
        return next(((a, o) for n, a, o in CITIES if n == want), None)

    def begin(self):
        """Start the current tab's finder and point the SDR where it helps."""
        e, i = self.win.engine, self.tab
        e.muted = i != 3
        self.src, self.sweeping = [self.wifi, self.bt, self.lora, self.aprs, self.sub, None, self.adsb, self.voice, self.ais, self.gps, self.sats, self.finder, self.world][i], False
        self.message, self.shown = "", -1
        self.listed = []
        self.close_facts()
        if i == 0 and self.b_mon.isChecked():
            self.src = self.monitor
        elif i == 6 and self.texting:
            self.src = self.texts
        elif i == 12 and self.stationing:
            self.src = self.stations
        self.holder.setCurrentWidget(self.tables[self.src])
        speaking = self.src is self.voice
        for b in (self.b_next, self.b_skip, self.b_rec):
            b.setVisible(speaking)
        self.b_rec.setVisible(speaking or i == 12)
        self.b_hold.setVisible(False)
        self.wchart.by = ""
        self.wchart.mon = (self.monitor.counts(), "Starting") if self.src is self.monitor else None
        self.wchart.update()
        self.b_mon.setText("Monitor on (M)" if self.src is self.monitor else "Monitor mode (M)")
        self.vol_box.setVisible(speaking or i == 12)      # the tabs to listen in
        self.opts.setEnabled(self.src is not self.monitor)
        if self.src is self.monitor:
            pass
        elif i in (0, 1):
            self.src.use(self.picked_radios())
        elif i == 2:
            self.lora.preset = self.win.settings["lora"] = self.opts.currentText()
            self.point(signals.PRESETS[self.lora.preset][0], "FM", signals.PRESETS[self.lora.preset][2] * 1e3)
        elif i == 3:
            self.point(self.aprs.freq, "FM")
            self.unread = signals.Unread(self.aprs.freq)
            e.audio_tap = self.aprs.feed
        elif i == 4:
            f = ISM[self.opts.currentIndex()][1]
            self.point(f, "FM", 200e3)
            self.sub.fs, self.sub.freq = e.fs, e.lo
            e.iq_tap = self.sub.feed
        elif i == 5:
            _, a, b = signals.SWEEPS[self.opts.currentIndex()]
            self.sweep(a, b)
        elif self.src is self.adsb and self.reachable(1090e6):
            self.kept = e.fs, e.gain_mode, e.gain
            e.data_only = True
            e.tune(1090e6, "AM", lo=1090e6)
            e.set_gain("manual", max(e.dev.gains or [e.gain]))      # aircraft are far away and brief: automatic gain can't follow them
            if e.fs != airsea.Adsb.FS:
                e.set_rate(airsea.Adsb.FS)
            self.plot.reset()
            e.iq_tap = self.adsb.feed
        elif speaking and not self.bands:
            self.message = "None of your lists has an airband voice channel."
        elif speaking:
            chans = self.bands[self.opts.currentIndex()][1]
            e.muted = False
            e.start_scan(ch.plan_windows(chans, e.fs), chans)
            self.plot.reset()
        elif i == 8 and self.reachable(airsea.Ais.CENTRE):
            e.data_only = True
            e.tune(airsea.Ais.CENTRE, "FM", 60e3, lo=airsea.Ais.CENTRE)
            self.plot.reset()
            e.iq_tap = self.ais.feed
        elif i == 12:                           # the SDR stays quiet: the sound comes from somewhere else
            e.data_only = e.away = True
            self.map.auto, self.map.look = True, None if self.stationing else world.VIEWS.get(self.opts.currentText())
            if self.stationing:
                place = self.win.settings["stations_of"] = self.opts.currentText()
                if self.stations.shown_for is None or not self.stations.all or self.stations.shown_for[0] != place:
                    self.stations.search(place)
            else:
                self.world.region = world.REGIONS[max(0, self.opts.currentIndex())]
                self.abroad.plot.reset()
        elif self.finds:
            s, k = self.src, max(0, self.opts.currentIndex())
            s.use((finder.CHOICES if i == 11 else finder.AIR)[k][1])
            if i == 11:
                self.win.settings["finder"] = finder.CHOICES[k][0]
            for b in (self.b_next, self.b_hold):
                b.setVisible(len(s.windows) > 1)
            self.b_hold.setChecked(s.hold)
            self.kept = e.fs, e.gain_mode, e.gain
            e.data_only = True
            if e.fs != finder.FS:
                e.set_rate(finder.FS)
            if not ch.RANGE[0] <= s.window.lo <= ch.RANGE[1]:
                s.advance(lambda w: ch.RANGE[0] <= w.lo <= ch.RANGE[1])
            if self.reachable(s.window.lo):
                self.aim()
                e.iq_tap = s.feed
        if i in MAPPED and self.src is not self.texts:
            self.gps.wake = i == 9              # the other maps use the GPS only if it is already on
            self.map.me = self.shown_place()
            self.sats.group = max(0, self.opts.currentIndex()) if i == 10 else 0
            self.map.update()
            if self.src is not self.gps:
                self.gps.start()
        self.even_buttons()
        if self.src:
            self.src.start()

    def aim(self):
        """Put the SDR on the Finder's window."""
        lo = self.finds.window.lo
        self.win.engine.tune(lo, "FM", lo=lo)
        self.plot.reset()

    def next_one(self):
        s = self.finds
        if self.tab == 7:
            self.win.scan_next()
        elif s and len(s.windows) > 1:
            s.advance(lambda w: ch.RANGE[0] <= w.lo <= ch.RANGE[1])
            self.aim()

    def stay_here(self):
        if self.finds:
            self.finds.hold = self.b_hold.isChecked()

    def listen(self):
        """Connect to the picked receiver or station, or leave the one that is on."""
        w = self.far
        if w.now and self.row_key in (None, w.now):
            w.leave()
        elif self.row_key in self.listed:
            self.visit(self.row_key)
        else:
            self.message, self.message_until = f"Pick a {'station' if self.stationing else 'receiver'} in the list or on the map first.", time.time() + 5

    @property
    def far(self):
        """What the Int.Rdo tab shows now: receivers or stations."""
        return self.stations if self.stationing else self.world

    def tell(self, text, seconds=8):
        self.message, self.message_until = text, time.time() + seconds

    def toggle_stations(self):
        self.stationing = self.win.settings["stations"] = not self.stationing
        self.select(12)

    def find_name(self):
        if self.stationing:
            text, ok = QInputDialog.getText(self, "Find a station", "Name of the station, anywhere in the world. Leave it empty for the whole list:", text=(self.stations.shown_for or ("", ""))[1])
            if ok:
                self.stations.search(self.opts.currentText(), " ".join(text.split())[:60])
        else:
            text, ok = QInputDialog.getText(self, "Find a receiver", "A name or a place. Leave it empty for the whole list:", text=self.world.find)
            if ok:
                self.world.find = " ".join(text.split())[:60]
                self.world.changed += 1
                if self.world.find:
                    self.tell(f"{len(self.world.shown())} receivers with {self.world.find}")

    def more_menu(self):
        m = self.win.choices()
        if not self.stationing:
            m.addAction("Update the list of receivers").triggered.connect(lambda: self.world.update())
        a = m.addAction("Hide your place on the map")
        a.setCheckable(True)
        a.setChecked(self.b_hide.isChecked())
        a.triggered.connect(lambda _: self.b_hide.click())
        m.addSeparator()
        m.addAction("Open in your browser").setEnabled(False)
        for name, url in SITES:
            m.addAction(name).triggered.connect(lambda _, u=url: self.browse(u))
        return m

    def open_more(self):
        self.win.pop(self.b_more, self.more_menu())

    def browse(self, url):
        """A page in the browser. The receiver or station here stops, so that you don't hear both."""
        if self.far.want:
            self.far.leave()
        self.tell("Opening it in your browser" if QDesktopServices.openUrl(QUrl(url)) else f"No browser opened. The address is {url}", 15)

    def no_recording(self):
        """Some owners of OpenWebRX receivers turn recording off."""
        no = self.src is self.world and not getattr(self.world.kiwi, "recording", True)
        if no:
            self.b_rec.setChecked(False)
            self.tell("The owner of this receiver doesn't allow recording.")
        return no

    def visit(self, url):
        r = self.far.one(url)
        if r.get("kind") == "WebSDR":
            self.browse(url)
            return
        if self.win.engine.wav.on:
            self.win.toggle_record()                # a recording belongs to one receiver
        self.win.engine.label = r["name"]
        self.abroad.plot.reset()
        self.far.listen(url)

    def pan(self, delta):
        """Move the SDR along the band. The LoRa radio keeps its own channel; sub-GHz decoding moves with the view."""
        if self.finds:
            self.message, self.message_until = "This tab chooses where to listen. Pick a signal type in the menu, or press N for the next one.", time.time() + 5
            return
        if self.tab not in (2, 4) or not self.win.engine.radio_on:
            fixed = {3: f"APRS stays on {self.aprs.freq / 1e6:.3f} MHz", 6: "ADS-B stays on 1090 MHz", 8: "AIS stays on 162 MHz"}.get(self.tab)
            if fixed:
                self.message, self.message_until = f"{fixed}, where its packets are.", time.time() + 4
            return
        e = self.win.engine
        e.pan(delta)
        self.sub.freq = e.lo
        self.plot.reset()

    def reachable(self, f):
        ok = ch.RANGE[0] <= f <= ch.RANGE[1]
        if not ok:
            self.message = f"{f / 1e6:g} MHz is outside this SDR's range."
        return ok

    def point(self, f, mode, bw=None):
        if not self.reachable(f):
            return
        self.win.engine.tune(f, mode, bw or ch.MODE_BW[mode])        # decoders need the usual width
        self.plot.reset()

    def sweep(self, a, b):
        e = self.win.engine
        self.schart.band(a, b)
        self.swept = signals.SweepLog(a, b)
        fill(self.tables[None], [])
        self.swept_rows = []
        if b > 1766e6:
            if not devices.usb_has(0x1d50, 0x6089):
                self.message = "This band needs a HackRF plugged into USB. The Wi-Fi and Bluetooth tabs work without one."
                return
            if e.source == "hackrf" and e.radio_on:
                self.paused_radio = True        # hackrf_sweep needs the HackRF to itself
                e.power(False)
            self.hsweep = signals.HackRfSweep(a, b)
            self.hsweep.start()
        elif not (ch.RANGE[0] <= a and b <= ch.RANGE[1]):
            self.message = "This band is outside the chosen SDR's range."
            return
        else:
            e.start_sweep(a, b)
        self.sweeping = True

    def halt(self):
        e, was = self.win.engine, self.src
        if was is self.monitor and was.capture:
            self.toggle_capture()
        for s in (self.src, self.hsweep, self.gps):
            if s:
                s.stop()
        self.src = self.hsweep = None
        self.sweeping = False
        e.audio_tap = e.iq_tap = None
        e.sweep = None
        e.stop_scan()
        e.muted = e.data_only = e.away = False
        e.label = "" if was in (self.world, self.stations) else e.label
        if self.kept:
            fs, mode, gain = self.kept
            self.kept = None
            e.set_gain(mode, gain)
            if fs != e.fs:
                e.set_rate(fs)
        if e.wav.on and was in (self.voice, self.world, self.stations):
            self.win.toggle_record()
        if e.iq.on:
            self.win.toggle_raw()
        if self.paused_radio:
            self.paused_radio = False
            e.power(True)

    def active(self):
        return bool(self.sweeping or (self.src and self.src.running))

    def toggle(self):
        if self.active():
            self.halt()
        else:
            self.begin()

    # ---- results ----
    def tune(self, f):
        """Leave the page and listen at f."""
        if not ch.RANGE[0] <= f <= ch.RANGE[1]:
            self.message = f"{f / 1e6:.1f} MHz can't be tuned with this SDR."
            return
        near = self.known(f)
        if near:
            c = min(near, key=lambda c: abs(c.freq - f))
            self.picked = c.freq, c.mode
        else:
            f = round(f / 2500) * 2500
            self.picked = f, ch.map_mode("", f)
        self.close_page()

    def known(self, f):
        return [c for n, v in self.win.lists.items() if n != ch.FAR for c in v if abs(c.freq - f) < max(12e3, ch.MODE_BW[c.mode] / 3)]

    def row_picked(self, r, _):
        if self.tab in (3, 9):
            self.pick(self.listed[r]) if self.listed and r < len(self.listed) else self.row_clicked(r, 0)
            if self.row_key is None:                # the first click of the two picked it, and this one let it go
                self.row_clicked(r, 0)
            self.show_details()
            return
        if self.tab == 12 and r < len(self.listed):
            self.pick(self.listed[r])               # the first click of the two may have closed the details
            self.visit(self.listed[r])
            return
        if self.tab == 5 and r < len(self.swept_rows):
            self.tune(self.swept_rows[r]["f"])
        elif self.finds and r < len(self.listed):
            f = self.finds.seen.get(self.listed[r], {}).get("f")
            if f:
                self.tune(f)
        elif self.tab == 10 and r < len(self.listed):
            to = self.sats.drifting(self.listed[r])
            if to:
                self.picked = to
                self.close_page()
            else:
                self.message, self.message_until = "No radio signal is listed for this one that the SDR can receive.", time.time() + 5

    def hear(self):
        """Space: listen to the picked row, in the tabs where a double-click does."""
        if not (self.tab in (5, 10, 12) or self.finds):
            return
        listed = [history.sweep_key(s["f"]) for s in self.swept_rows] if self.tab == 5 else self.listed
        if self.row_key not in listed:
            self.tell("Pick a row first, with Up and Down or a click.")
        elif self.tab != 12 or self.far.now != self.row_key:        # what is already playing just plays on
            self.row_picked(listed.index(self.row_key), 0)

    def current_table(self):
        return self.holder.currentWidget()

    def row_clicked(self, r, _):
        """Show everything known about a row; the same row again closes it."""
        t = self.current_table()
        if self.tab == 9:                       # no details here, but the mark stays on this satellite when the list changes
            self.row_key = self.listed[r] if r < len(self.listed) else None
            return
        if self.tab == 5:
            if r >= len(self.swept_rows):
                return
            key = history.sweep_key(self.swept_rows[r]["f"])
        else:
            key = self.listed[r] if self.listed and r < len(self.listed) else tuple(t.item(r, c).text() for c in range(t.columnCount()))
        if key == self.row_key:
            if self.tab not in DETAILED and self.tab != 5:
                self.close_facts()
            return
        self.pick(key)

    def pick(self, key):
        self.row_key = self.map.pick = key
        if self.tab == 9:
            return
        self.map.update()
        self.sats.choose(key if self.tab == 10 else None)
        if self.src is self.monitor:
            self.monitor.stay(next((v["freq"] for v in self.monitor.entries() if v["addr"] == key), 0))
        self.show_facts()

    def press(self, key):
        """The button below the list, or on the map, that shows this key. True when there is one."""
        row = [*self.foot, *(self.map.bar if not self.map.isHidden() else ())]
        b = next((b for b in row if b.key() == key and not b.isHidden()), None)
        if b and b.isEnabled():
            b.click()
        return bool(b)

    def choose(self):
        """C: open the list on the left."""
        if not self.opts.isHidden() and self.opts.isEnabled():
            self.opts.showPopup()

    def step(self, by):
        """Up and Down: the next row, with its details."""
        t = self.current_table()
        listed = [history.sweep_key(s["f"]) for s in self.swept_rows] if self.tab == 5 else self.listed
        if not listed or not t.rowCount():
            return
        at = nearest(listed, self.row_key, t.currentRow())
        if at is None:
            at = -1 if by > 0 else len(listed)
        to = min(max(0, at + by), min(len(listed), t.rowCount()) - 1)
        self.pick(listed[to])
        across = t.horizontalScrollBar().value()
        t.setCurrentCell(to, 0)
        t.scrollToItem(t.item(to, 0))
        t.horizontalScrollBar().setValue(across)

    def show_key(self, key):
        """A dot clicked on the map or in the sky."""
        if key in self.listed:
            self.pick(key)
            self.current_table().setCurrentCell(self.listed.index(key), 0)
            self.current_table().scrollToItem(self.current_table().item(self.listed.index(key), 0))

    # ---- where you are ----
    def place(self):
        """(lat, lon, is it live): the GPS, or the place it last found or you set. It stays in this computer's settings."""
        p = self.gps.place()
        if p:
            self.win.settings["place"] = [round(p[0], 4), round(p[1], 4)]
            return p
        old = self.win.settings.get("place")
        return (*old, False) if old else None

    def shown_place(self):
        return None if self.map.hidden else self.place()

    def hide_place(self):
        """For photos and screen sharing. The app still uses the position."""
        on = self.b_hide.isChecked()
        self.win.settings["hide_place"] = self.gps.hidden = self.map.hidden = on
        self.map.me = self.shown_place()
        self.map.follow()
        self.sky.update()
        if self.row_key is not None:
            self.show_facts()
        self.message = "Your position is off the screen. A map or table can still show the area you are in." if on else "Your position is on the screen again."
        self.message_until = time.time() + 6

    def reset_trip(self):
        with self.gps.lock:
            self.gps.reset_trip()
        self.trip.update()

    def save_track(self):
        with self.gps.lock:
            log = list(self.gps.log)
        if len(log) < 2:
            self.message, self.message_until = "There is no track: this Mac's position is too rough for one. A USB GPS can make one." if self.gps.port == THIS_MAC else "There is no track yet. It starts when the GPS finds your position.", time.time() + 6
            return
        box = QMessageBox(QMessageBox.Icon.Warning, "Save track", "This file will show exactly where you went, including where you started and stopped. "
                          "Leaving out the first and last 500 m keeps your home out of it.", parent=self)
        cut = box.addButton("Leave out both ends", QMessageBox.ButtonRole.AcceptRole)
        full = box.addButton("Save everything", QMessageBox.ButtonRole.DestructiveRole)
        box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(cut)
        box.exec()
        if box.clickedButton() not in (cut, full):
            return
        log = trimmed(log) if box.clickedButton() is cut else log
        if len(log) < 2:
            self.message, self.message_until = "Nothing was saved: the whole track is within 500 m of where it started or stopped.", time.time() + 8
            return
        self.message, self.message_until = f"Saved {len(log)} points to {record.save_text('Track', 'gpx', gpx(log))}", time.time() + 8

    def set_place(self):
        now = self.place()
        text, ok = QInputDialog.getItem(self, "Set place", "Used until the GPS finds you. Pick a city, or type a latitude and longitude:",
                                        ([f"{now[0]}, {now[1]}"] if now and not self.map.hidden else []) + [n for n, _, _ in CITIES], 0, True)
        if not ok:
            return
        spot = next(((a, o) for n, a, o in CITIES if n == text.strip()), None)
        try:
            spot = spot or tuple(float(v) for v in text.replace(",", " ").split())
            if len(spot) != 2 or abs(spot[0]) > 85 or abs(spot[1]) > 180:
                raise ValueError
        except ValueError:
            self.message, self.message_until = "That isn't a place. Type it like -37.81, 144.96", time.time() + 6
            return
        self.win.settings["place"] = list(spot)
        self.gps.last = None
        self.map.me = self.shown_place()
        self.map.follow()
        self.tell("Your place is set." if not self.map.hidden else "Your place is set, and hidden.", 5)

    def update_orbits(self):
        self.message, self.message_until = self.sats.update(), time.time() + 5
        if not self.sats.running:
            self.begin()

    NOTE = 230
    before_mon = None                           # the adapter that was picked when monitor mode went on, None for all together
    last_look = None                            # the adapters it saw two seconds ago
    ported, ports = 0, ()                       # when it last looked for serial ports, and [(path, name)] of them

    def even_buttons(self):
        """The rule for the whole app: the buttons in a row are all one size, whatever they say."""
        self.evened = row = [b for b in self.foot if not b.isHidden()]
        longest = {self.b_listen: "Disconnect (Enter)", self.b_mon: "Monitor mode (M)", self.b_cap: "Record capture (R)", self.b_routes: "Update routes (E)", self.b_texts: "Show ACARS (A)", self.b_iss: "Show ground (A)"}
        for b in row:
            b.ensurePolished()
        wide = max((b.sizeHint().width() - b.need() + max(b.need(), b.need(longest.get(b, ""))) for b in row), default=0)
        room = (self.width() - self.NOTE - (0 if self.opts.isHidden() else self.opts.sizeHint().width() + 6)) // max(len(row), 1) - 6       # a long row gets narrower buttons, so the note on its left stays readable
        wide = min(wide, max(room, max((max(b.need(), b.need(longest.get(b, ""))) for b in row), default=0) + 10))
        left = 0 if self.opts.isHidden() else self.opts.sizeHint().width() + 6
        if row and self.win.width() < 1240:         # a small screen: narrower still, and the note takes more lines
            wide = max(56, min(wide, (self.win.width() - 16 - 110 - left) // len(row) - 6))
        for b in row:
            b.setFixedWidth(wide)

    def resizeEvent(self, ev):
        super().resizeEvent(ev)
        self.evened = None                          # tick() makes the buttons fit the new width

    def toggle_facts(self):
        """Enter in Band sweep: open the details of the picked row, or close them. They cover the last columns, so they don't open by themselves."""
        if self.row_key is None:
            self.tell("Pick a row first, with Up and Down or a click.")
            return
        self.opened = not self.opened
        self.panel.setVisible(self.opened)
        self.show_facts()

    def close_facts(self):
        self.opened = False
        self.row_key = self.map.pick = self.map.track = None
        self.map.update()
        self.sats.choose(None)
        if self.src is self.monitor and self.monitor.held:
            self.monitor.stay(0)
        self.panel.setVisible(self.tab in DETAILED or self.tab == 12)     # Int.Rdo has the volume in it
        self.b_comment.hide()
        if not self.panel.isHidden():
            self.facts.setHtml(f"<p style='color:{DIM}'>{'Pick a row to see its details.' if self.tab == 12 else 'Details appear here as soon as something is heard.'}</p>")
        for t in self.tables.values():
            t.setCurrentCell(-1, -1)

    def type_words(self, s):
        """What the Type picture of the picked row stands for."""
        row = dict(zip(s.keys(), s.rows())).get(self.row_key)
        icon = self.typed[s](row, self.row_key) if row else ""
        return kinds.words(icon, s in (self.wifi, self.monitor))

    def eventFilter(self, w, ev):
        """A click on the details opens them larger. Dragging still selects text."""
        if w is self.facts.viewport() and ev.type() == QEvent.Type.MouseButtonRelease and ev.button() == Qt.MouseButton.LeftButton:
            if self.b_details.isVisible() and self.row_key is not None and not self.facts.textCursor().hasSelection():
                QTimer.singleShot(0, self.show_details)
        return super().eventFilter(w, ev)

    def show_facts(self):
        if self.tab == 5 and not self.opened or self.tab in (3, 9):     # these show them in a window: APRS has long lines, and GPS its trip there
            return
        pairs = self.picked_facts()
        if pairs:
            bars = self.facts.verticalScrollBar(), self.facts.horizontalScrollBar()
            at = [b.value() for b in bars]
            self.facts.setHtml("<table cellspacing=0 cellpadding=3>" + "".join(
                f"<tr><td style='color:{DIM}'>{html.escape(str(k))}</td><td>{html.escape(str(v))}</td></tr>"
                for k, v in pairs if str(v)) + "</table>")
            self.panel.show()
            self.show_comment()
            for b, v in zip(bars, at):
                b.setValue(v)

    def picked_facts(self):
        """[(name, value)] of everything known about the picked row, or []."""
        if self.row_key is None:
            return []
        s = self.table_source()
        if s is None:
            row = next((r for v, r in zip(self.swept_rows, self.rows()) if history.sweep_key(v["f"]) == self.row_key), None)
            pairs = [*zip(self.swept.columns, row), *self.win.history.pairs("Band sweep", self.row_key)] if row else []
        else:
            pairs = s.details(self.row_key) if self.listed else list(zip(s.columns, self.row_key))
        what = self.type_words(s) if pairs and s in (self.voice, self.sub, self.wifi, self.monitor, self.bt) else ""
        if what:
            pairs.insert(next((k + 1 for k, (n, _) in enumerate(pairs) if n in ("Channel", "Device", "Network", "Name")), 0), ("Type", what))
        there = s.seen.get(self.row_key, {}) if s in (self.adsb, self.ais) else {}
        if pairs and self.listed and s is not None:
            tab = self.tab_name(s)
            pairs = [*pairs, *self.win.history.pairs(tab, history.key_of(tab, s, self.row_key))]
        me = self.map.me
        if s is self.finder and self.finder.seen.get(self.row_key, {}).get("spot"):
            (lat, lon), me = self.finder.seen[self.row_key]["spot"], self.shown_place()
            there = {"lat": lat, "lon": lon}
        if me and "lat" in there:
            km, way = maps.distance(me, (there["lat"], there["lon"]))
            pairs.insert(next((k for k, (n, _) in enumerate(pairs) if n == "Altitude"), 2), ("From you", f"{km:.1f} km {maps.compass(way)} ({way:.0f}°)"))
        return pairs

    def tab_name(self, s):
        """What a tab is called in the history."""
        return "Band sweep" if s is None else "Satellites" if s is self.sats else "Int.Rdo" if s in (self.world, self.stations) else next((k for k, v in self.sources().items() if v is s), "")

    def whose(self):
        """(tab, key, name) of the picked row, for the comment on it. None when nothing with a name of its own is picked."""
        s, k = self.table_source(), self.row_key
        tab = self.tab_name(s)
        if k is None:
            return None
        if s is None:
            return tab, k, f"{k} MHz"
        if not self.listed or k not in self.listed:
            return None
        row = dict(zip(s.keys() or [], s.rows())).get(k)
        if s in (self.sats, self.world, self.stations):
            return tab, str(k), row[0] if row else str(k)
        key = history.key_of(tab, s, k)
        if not key:
            return None
        who = history.packet(tab, row) if row and tab in ("ATC", "Sub-GHz", "LoRa", "APRS") else None
        at = history.LISTS[tab][1] if tab in history.LISTS else 3 if tab in ("Finder", "ACARS") else 0
        return tab, key, who[1] if who else str(row[at] or key) if row else key

    def show_comment(self):
        who = self.whose()
        self.b_comment.setVisible(bool(who))
        if who:
            text = self.win.history.comment(*who[:2])
            self.b_comment.ensurePolished()
            line = self.b_comment.fontMetrics().elidedText(" ".join(text.split()), Qt.TextElideMode.ElideRight, 350)
            line = line.replace("&", "&&") if text else "Add a comment (T)"
            if self.b_comment.text() != line:
                self.b_comment.setText(line)
                self.b_comment.setStyleSheet(f"QPushButton {{ text-align:left; font-size:14px; color:{AMBER if text else DIM} }}")

    def edit_comment(self):
        who = self.whose() if self.tab in (3, 5) or not self.panel.isHidden() else None
        if who and CommentBox(self.win, *who).exec():
            self.show_comment()

    def show_details(self):
        """The picked row in a window of its own. The internet is only asked here, never by itself."""
        pairs = self.picked_facts()
        if not pairs:
            self.tell("Pick a row first, with Up and Down or a click, then press Details", 6)
            return
        s, k = self.table_source(), self.row_key
        who = self.whose()
        name, lookup = who[2] if who else next((str(v) for _, v in pairs if str(v)), ""), None
        if s is self.adsb and k in s.seen:
            name, lookup = self.called(s.seen[k]), (about.aircraft, k)
        elif s is self.ais and k in s.seen and s.seen[k].get("cls") not in ("Navigation aid", "Base station"):
            lookup = about.ship, k, str(s.seen[k].get("imo", ""))
        elif s is self.sats:
            lookup = about.satellite, str(k), name
        elif s is self.gps:
            name, lookup = f"{k[0]} {k[1]}", (about.navigator, *k)

        def now():
            return self.picked_facts() if self.row_key == k else []
        below = (lambda: (RouteBox if s is self.adsb else TrackBox)(self.win, k, name)) if lookup and s is not self.gps else None
        h = self.win.history
        said = ((lambda: h.comment(*who[:2])), (lambda: CommentBox(self.win, *who).exec() and self.show_comment())) if who else None
        box = DetailsBox(self.win, name, now, lookup, below, said, s is self.sats and bool(s.signals(k)))
        box.exec()
        if box.then == "map":                               # it takes the place of the window it came from
            below().exec()
        elif box.then == "picture":
            PictureBox(self.win, name, box.asker, self.browse).exec()
        elif box.then == "signals":
            self.show_signals()

    def show_picture(self):
        a = self.adsb.seen.get(self.row_key)
        if a:
            PictureBox(self.win, self.called(a), about.Asker(about.aircraft, a["id"]), self.browse).exec()
        else:
            self.tell("Pick an aircraft first, then press Picture", 6)

    def show_iss(self):
        """From the message about it: the Satellites tab, with the space station picked."""
        self.show_sat(sats.IssWatch.ID)

    def show_sat(self, n):
        """The Satellites tab, with this one picked."""
        if self.tab != 10 or not self.win.pages.currentIndex():
            self.win.go_tab(10)
        if self.opts.currentIndex() not in ((0, 1) if n == sats.IssWatch.ID else (0,)):      # the groups it is in
            self.opts.setCurrentIndex(0)
        self.wanted = n
        self.find_wanted()

    def find_wanted(self):
        """The list takes a moment to fill after the tab opens."""
        if self.wanted is None or self.src is not self.sats:
            self.wanted = None
        elif self.wanted in self.listed:
            self.pick(self.wanted)
            t = self.current_table()
            t.setCurrentCell(self.listed.index(self.wanted), 0)
            t.scrollToItem(t.item(self.listed.index(self.wanted), 0))
            self.wanted = None

    def show_passes(self):
        place = self.place()
        if place is None:
            self.tell("Your position isn't known yet. Wait for the GPS, or press Set place", 6)
            return
        box = PassesBox(self.win, tuple(place[:2]))
        if box.exec() and box.choice:
            h = next(h for h in hints.KNOWN if hints.pictures(h) and h.sat == (hints.METEOR4 if box.choice["id"] == hints.METEOR3 else box.choice["id"]) and h.freq not in (137.1e6, 145.8e6))
            self.close_page()
            self.win.follow_sat(h, box.choice)

    def show_signals(self):
        key = self.row_key
        got = self.sats.signals(key) if key in (self.sats.keys() if self.listed else ()) else None
        if not got:
            self.tell("No radio signals are listed for this satellite." if got == [] else "Pick a satellite first, with Up and Down or a click", 6)
            return
        box = SignalsBox(self.win, dict(zip(self.sats.keys(), (v["name"] for v in self.sats.listed()))).get(key, ""), got)
        if box.exec() and box.choice:
            self.open_signal(key, box.choice)

    def open_signal(self, key, sig):
        """Go to where one signal of a satellite is best used."""
        kind, f, mode, text, near = sig
        if kind == "Navigation":
            self.win.go_tab(9)
        elif not near:
            self.tell(f"{f / 1e6:.1f} MHz can't be received with this SDR.", 6)
        elif kind == "APRS" and f == sats.APRS:
            self.aprs.freq = self.aprs.ISS
            self.win.go_tab(3)
        elif kind == "Weather pictures" and wxsat.there():
            name, rise, sets, north = self.sats.coming_pass(key)
            self.picked = f, "FM", None
            self.close_page()
            self.win.engine.wx.start(name, self.win.engine.freq, rise, sets, north)
        elif kind == "Weather pictures":
            self.tell("Weather pictures need SatDump, which isn't installed.", 8)
        else:
            to = self.sats.drifting(key, (f, mode, text))
            if to:
                self.picked = to
                self.close_page()

    @staticmethod
    def called(a):
        return "  ".join(x for x in (a.get("name"), names.registration(a["id"])) if x) or a["id"]

    def show_route(self):
        a = self.adsb.seen.get(self.row_key)
        if a:
            RouteBox(self.win, a["id"], self.called(a)).exec()
        else:
            self.tell("Click an aircraft first, then press Route", 6)

    def with_comments(self, head, rows):
        """The table with your comments as a last column, for saving."""
        s = self.table_source()
        tab, h = self.tab_name(s), self.win.history
        if tab == "GPS":
            return head, rows
        if s is None:
            keys = [history.sweep_key(v["f"]) for v in self.swept_rows]
        elif s in (self.sats, self.world, self.stations):
            keys = [str(k) for k in self.listed]
        elif tab in ("ATC", "Sub-GHz", "LoRa", "APRS"):
            keys = [(history.packet(tab, r) or [None])[0] for r in rows]
        else:
            keys = [history.key_of(tab, s, k) for k in self.listed]
        return [*head, "Comment"], [[*r, h.comment(tab, k)] for r, k in zip(rows, [*keys, *[None] * len(rows)])]

    def sources(self):
        """Every tab that hears something, by its name in the history. Satellites and Int.Rdo are left out: they hear nothing around you."""
        return {"Wi-Fi": self.wifi, "Wi-Fi monitor": self.monitor, "BT": self.bt, "ADS-B": self.adsb, "ACARS": self.texts, "AIS": self.ais, "ATC": self.voice,
                "GPS": self.gps, "Sub-GHz": self.sub, "Band sweep": self.swept, "Finder": self.finder, "APRS": self.aprs, "LoRa": self.lora}

    def table_source(self):
        return next(s for s, t in self.tables.items() if t is self.current_table())

    def voice_frame(self, fr):
        if self.src is self.aprs and self.aprs.running:
            text = self.unread.feed(fr["psd"], fr["lo"], fr["fs"], self.aprs.count)
            if text:
                self.tell(text, 30)
        if self.src is self.voice and self.voice.running:
            scan = self.win.engine.scan
            i = scan["i"] if scan else None
            self.voice.heard(scan["ch"][i] if i is not None else None, fr["snr"], fr["open"])
            if i is not None:
                self.win.engine.label = scan["ch"][i].name          # names the recording
            long, c = self.voice.held()
            if long > 30 and scan and len(scan["ch"]) > 1:      # nobody talks this long: a recorded broadcast or interference
                broadcast = "ATIS" in c.name.upper() + c.comment.upper()
                self.voice.heard(None, 0, False)
                self.win.scan_next() if broadcast else self.win.scan_skip()
                self.message, self.message_until = f"{c.name} never stopped, so the scan moved on.", time.time() + 6

    def sweep_frame(self, fr):
        if self.tab != 5 or not self.sweeping or (fr["start"], fr["stop"]) != (self.schart.a, self.schart.b):
            return
        self.schart.feed(fr["sweep"])
        self.swept.feed(fr["sweep"])
        self.fill_sweep()

    def fill_sweep(self):
        t = self.tables[None]
        names = self.swept.names                    # looking through every list for every row takes a while, so once each

        def listed(f):
            k = round(f / 5e3)
            if k not in names:
                names[k] = ", ".join(dict.fromkeys(c.name for c in self.known(f)))[:80]
            return names[k]
        past = self.swept.past

        def before(f):
            k = history.sweep_key(f)
            if k not in past:
                past[k] = self.win.history.known("Band sweep", k)
            return past[k] and past[k][0]
        rows, seen = self.swept.rows(listed, before=before), list(self.swept.seen)
        at = self.places(None, rows)
        old, self.swept_rows = self.swept_rows, [seen[i] for i in at]
        scroll = kept(t.verticalScrollBar().value(), [id(s) for s in old], [id(s) for s in self.swept_rows])
        was, page = t.currentRow() - t.verticalScrollBar().value(), t.verticalScrollBar().pageStep()      # where the picked row is on the screen
        fill(t, [rows[i] for i in at])
        t.verticalScrollBar().setValue(scroll)
        shade(t, 1, [s["up"] / 40 if s["on"] else None for s in self.swept_rows])
        if self.row_key is not None:
            at = nearest([history.sweep_key(s["f"]) for s in self.swept_rows], self.row_key, t.currentRow())
            if at is not None:
                across = t.horizontalScrollBar().value()
                t.setCurrentCell(at, 0)
                if 0 <= was < page and not scroll <= at < scroll + page:         # new signals pushed it off the screen
                    scroll = max(0, at - was)
                t.verticalScrollBar().setValue(scroll)
                t.horizontalScrollBar().setValue(across)
                self.show_facts()

    # ---- sorting ----
    def sort_by(self, col):
        """A click on a header: low to high, then high to low, then back to the tab's own order."""
        s = self.table_source()
        if (how := self.pictures.get(s, {}).get(col)) and how[2]:
            col = s.columns.index(how[2])
        was = self.sorted.pop(s, None)
        if was is None or was[0] != col:
            self.sorted[s] = (col, False)
        elif not was[1]:
            self.sorted[s] = (col, True)
        t, now = self.tables[s], self.sorted.get(s)
        for c, name in enumerate((s or self.swept).columns):
            t.horizontalHeaderItem(c).setText(name + (" \u25be" if now[1] else " \u25b4") if now and now[0] == c else name)
        fit(t)
        if s is None:
            self.fill_sweep()
        else:
            self.show_rows(s)
        t.verticalScrollBar().setValue(0)

    def places(self, s, rows, keys=()):
        """Which of a source's rows goes where, as you sorted the table."""
        if s not in self.sorted:
            return list(range(len(rows)))
        col, down = self.sorted[s]
        if how := self.pictures.get(s, {}).get(col):                # what the pictures stand for
            return sorting.order("Flag", [how[0](r, k) for r, k in zip(rows, keys)], down)
        if s in (self.aprs, self.lora) and col < 2 and len(keys) == len(rows):      # by time and date together
            return sorted(range(len(rows)), key=lambda i: keys[i], reverse=down)
        return sorting.order((s or self.swept).columns[col], [r[col] for r in rows], down)

    def gather(self, s):
        """(places, rows) of a source, and its keys in the order shown. Rows and keys are read apart, so they are read again if one came in between."""
        for _ in range(4):
            keys, rows = s.keys(), list(s.rows())
            if keys is None or len(keys) == len(rows) and keys == s.keys():
                break
        at = self.places(s, rows, keys or ())
        self.listed = [keys[i] for i in at if i < len(keys)] if keys else []
        return at, rows

    def rows(self):
        t = self.current_table()
        n = len((self.table_source() or self.swept).columns)          # not the pictures
        return [[t.item(r, c).text() for c in range(n)] for r in range(t.rowCount())]

    def save(self):
        rows = self.rows()
        if not rows:
            self.message = "There is nothing to save yet."
            return
        t = self.current_table()
        head = list((self.table_source() or self.swept).columns)
        name = "Wi-Fi monitor" if self.table_source() is self.monitor else "Aircraft messages" if self.table_source() is self.texts else self.TABS[self.tab]
        path = record.save_table(name, *self.with_comments(head, rows))
        self.message, self.message_until = f"Saved {len(rows)} rows to {path}", time.time() + 6
        if self.tab in TELLING and self.src is not self.stations:
            self.message, self.message_until = "Saved: see Files (C) on Main. Private: it can show where you are.", time.time() + 10

    def show_rows(self, s):
        """Put a source's rows in its table, sorted, coloured, and with the picked one still picked."""
        t = self.tables[s]
        if s in (self.world, self.stations):
            self.codes = s.codes()
        at, rows = self.gather(s)
        bar = t.verticalScrollBar()
        scroll, was = bar.value(), t.currentRow()
        seen = was >= 0 and t.item(was, 0) is not None and t.viewport().rect().intersects(t.visualItemRect(t.item(was, 0)))
        fill(t, [rows[i] for i in at])
        scroll = kept(scroll, self.listing.get(s, ()), self.listed)
        bar.setValue(scroll)
        self.listing[s] = self.listed
        if self.tab in DETAILED and self.listed and self.row_key not in self.listed:
            self.pick(self.listed[min(max(was, 0), len(self.listed) - 1)])      # the first row, or the one that took its place
        if self.row_key is not None:
            if self.tab != 9:
                self.show_facts()
            if self.row_key in self.listed:
                it = self.listed.index(self.row_key)
                t.setCurrentCell(it, 0)
                bar.setValue(scroll)            # it may move in the list, but the list only scrolls to keep it in sight
                if seen and it != was and t.item(it, 0):
                    t.scrollToItem(t.item(it, 0))
        for c, (key, picture, _) in self.pictures.get(s, {}).items():
            if picture is logos.of:
                t.setColumnHidden(c, not os.path.exists(logos.path()))
            for r, i in enumerate(at[:len(self.listed)]):
                it = t.item(r, c)
                if it is None:
                    it = QTableWidgetItem()
                    t.setItem(r, c, it)
                code = key(rows[i], self.listed[r])
                if it.data(Qt.ItemDataRole.UserRole) != (code, self.logos_at):
                    it.setData(Qt.ItemDataRole.UserRole, (code, self.logos_at))
                    it.setIcon(picture(code) or QIcon())
        if s is self.wifi:
            shade(t, 4, moved([v["signal"] / 100 for v in s.networks()], at))
        elif s is self.monitor:
            shade(t, 2, moved([None if v["sig"] is None else (v["sig"] + 100) / 65 for v in s.entries()], at))
            self.wchart.mon, self.wchart.by = (s.counts(), s.where()), s.using[1]
        elif s is self.bt:
            shade(t, 3, moved([(v["rssi"] + 100) / 65 for v in s.devices()], at))

    def tick(self):
        from .ui import DIM
        if not self.win.pages.currentIndex():
            return
        if self.evened != [b for b in self.foot if not b.isHidden()]:
            self.even_buttons()
        if self.wanted is not None:
            self.find_wanted()
        if self.tab == 9 and time.time() - self.ported > 2:
            self.ported = time.time()
            self.look_for_ports()
        if self.tab in (0, 1) and time.time() - self.ported > 2:
            self.ported = time.time()
            self.look_for_adapters()
        if self.src is self.monitor and self.monitor.using in self.radios and self.opts.count() > 1:
            self.opts.setCurrentIndex(self.radios.index(self.monitor.using) + 1)        # grey, but it says which one listens
        e = self.win.engine
        if self.hsweep:
            while self.hsweep.frames:
                self.sweep_frame(self.hsweep.frames.popleft())
        s = self.src
        if s and s.changed != self.shown:
            self.shown = s.changed
            self.show_rows(s)
            if s in (self.adsb, self.ais):
                self.map.points, self.map.shapes = s.points(), s.shapes()
                self.map.update()
            elif s is self.aprs:
                self.map.points = s.points()
                self.map.update()
            elif self.tab == 9:
                self.sky.update()
                self.trip.update()
            elif self.tab == 10:
                self.map.points, self.map.track = s.points(), s.track
                self.map.update()
                self.dome.update()
            elif self.tab == 12:
                self.map.points = s.points()
                self.map.update()
            if self.tab == 0:
                self.wchart.nets = s.networks()
                self.wchart.update()
        if self.tab == 12:
            (self.onair if self.stationing else self.abroad).tick()
            on = bool(self.far.now) and self.row_key in (None, self.far.now)
            self.b_listen.setText("Disconnect (Enter)" if on else "Listen (Enter)")
        if self.routes.running or self.routes.fresh:
            self.message, self.message_until = self.routes.note, time.time() + 6
            if self.routes.fresh:
                self.routes.fresh, self.shown = False, -1       # fill the From and To columns
                self.logos_at += 1
                self.b_routes.setText("Get routes (E)" if self.routes.age() is None else "Update routes (E)")
        if s and s is self.finds and s.running:
            if e.radio_on and s.due():
                self.next_one()
            s.note = s.status()
        if self.tab in MAPPED:
            me = self.shown_place()
            if me != self.map.me:
                self.map.me = me
                self.map.update()
        if getattr(self, "message_until", 0) and time.time() > self.message_until:
            self.message, self.message_until = "", 0
        text = self.message or (self.tab in (7, 12) and e.audio.problem()) or (s.note if s else self.hsweep.note if self.hsweep else "")
        if self.tab == 5 and not text:
            text = (f"Stepping the SDR from {self.schart.a / 1e6:g} to {self.schart.b / 1e6:g} MHz over and over: "
                    f"{sum(s['on'] for s in self.swept.seen)} signals now, {len(self.swept.seen)} in the list. Double-click one, or click the chart, to listen. Enter: details."
                    if self.sweeping else "Stopped")
        if self.tab in (2, 3, 4, 5, 6, 7, 8, 11) and not self.hsweep and not self.message:
            if not e.radio_on:
                text = "The radio is off. Open Main and press P to turn it on. " + (text if self.tab == 2 else "")
            elif e.status:
                text = e.status
        if self.tab == 4 and s and s.running and e.radio_on and not e.status and not self.message:
            text += f". Covering {(e.lo - e.fs / 2) / 1e6:.2f} to {(e.lo + e.fs / 2) / 1e6:.2f} MHz: drag, or Left / Right, to move"
        if self.tab == 2 and s and s.running and s.rssi:
            text += f", channel level {s.rssi[-1]:.0f} dBm"
        if self.note.text() != text:
            self.note.setText(text)
            self.note.setToolTip(text)              # in case the buttons leave too little room
        bad = bool(s and s.failed)
        if bad != self.alarm:                   # a tab that stopped by itself must not look like one that hears nothing
            self.alarm = bad
            self.note.setStyleSheet(f"background:{AMBER}; color:#15171b; border-radius:4px; padding:5px 8px; font-weight:600" if bad else f"color:{DIM}")
        self.b_run.setText("Stop (O)" if self.active() else "Start (O)")
        self.b_rec.setChecked(e.wav.on)
        self.show_capture()
        if self.src is self.voice and s.running and e.scan is None and e.radio_on:
            self.halt()                     # something else stopped the scan
        self.b_raw.setChecked(e.iq.on)
        self.b_raw.setText(f"Raw {e.iq.bytes / 1e6:.0f} MB" if e.iq.on else "Record raw (Q)")
