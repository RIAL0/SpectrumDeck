"""The Signals page: what is on the air around you, beyond voice."""
import time
from collections import deque

import numpy as np
from PyQt6.QtCore import QPointF, QRectF, Qt
from PyQt6.QtGui import QColor, QImage, QPainter, QPainterPath, QPen
from PyQt6.QtWidgets import QComboBox, QHBoxLayout, QLabel, QPushButton, QStackedWidget, QVBoxLayout, QWidget

from . import channels as ch
from . import devices, record, signals
from .dialogs import fill, table

COLOURS = ["#ffb03a", "#6cc7dc", "#7bd88f", "#ff8a70", "#c3a6ff", "#f2e27a", "#7fb2ff", "#f59ad0"]
ISM = [("433.92 MHz sensors and remotes", 433.92e6), ("915 MHz sensors and meters", 916.0e6),
       ("868.3 MHz (Europe)", 868.3e6), ("315 MHz (imported remotes)", 315.0e6)]


class WifiChart(QWidget):
    """Each access point as a hump: position and width are its channel, height its signal."""

    def __init__(self):
        super().__init__()
        self.nets = []

    def paintEvent(self, _):
        from .ui import DIM, PANEL, font
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.fillRect(self.rect(), QColor(PANEL))
        w, h = self.width(), self.height()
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
                col = QColor(COLOURS[sum(n["ssid"].encode()) % len(COLOURS)])
                mid, half = x(n["freq"]), max(8, n["width"] / 2 / (b - a) * (x1 - x0))
                top = base - n["signal"] / 100 * (base - 34)
                path = QPainterPath(QPointF(mid - half, base))
                path.cubicTo(QPointF(mid - half * 0.75, top), QPointF(mid - half * 0.5, top), QPointF(mid, top))
                path.cubicTo(QPointF(mid + half * 0.5, top), QPointF(mid + half * 0.75, top), QPointF(mid + half, base))
                p.setPen(QPen(col, 1.6))
                p.drawPath(path)
                col.setAlpha(34)
                p.fillPath(path, col)
                text = p.fontMetrics().elidedText(n["ssid"], Qt.TextElideMode.ElideRight, 110)
                tw = p.fontMetrics().horizontalAdvance(text)
                box = QRectF(min(max(mid - tw / 2, x0 + 2), x1 - tw - 2), top - 17, tw, 15)
                if not any(box.intersects(t) for t in taken):
                    p.setPen(QColor("#eceae4"))
                    p.drawText(box, Qt.AlignmentFlag.AlignCenter, text)
                    taken.append(box)


class BluetoothChart(QWidget):
    """Signal strength bars, strongest first. Roughly, closer devices are stronger."""

    def __init__(self):
        super().__init__()
        self.devs = []

    def paintEvent(self, _):
        from .ui import CMAP, DIM, PANEL, RAISED, TEXT, font
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(PANEL))
        w, h = self.width(), self.height()
        p.setFont(font(13))
        cols, per = 2, max(1, (h - 12) // 24)
        for i, d in enumerate(self.devs[:cols * per]):
            x, y = 12 + (i // per) * (w / cols), 8 + (i % per) * 24
            bw = w / cols - 290
            p.setPen(QColor(TEXT if d["name"] != "(no name)" else DIM))
            p.drawText(QRectF(x, y, 190, 20), Qt.AlignmentFlag.AlignVCenter, p.fontMetrics().elidedText(
                d["name"] if d["name"] != "(no name)" else d["maker"] or d["addr"], Qt.TextElideMode.ElideRight, 186))
            v = max(0.02, min(1, (d["rssi"] + 100) / 65))
            p.fillRect(QRectF(x + 196, y + 6, bw, 9), QColor(RAISED))
            p.fillRect(QRectF(x + 196, y + 6, bw * v, 9), QColor.fromRgba(int(CMAP[int(60 + 170 * v)])))
            p.setPen(QColor(DIM))
            p.drawText(QRectF(x + 200 + bw, y, 66, 20), Qt.AlignmentFlag.AlignVCenter, f"{d['rssi']} dBm")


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
        from .ui import BG, CMAP, DIM, PANEL, font, heat, heat_brush, polyline, to_pixels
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
        p.setPen(QPen(heat_brush(y, floor), 1.4))
        p.drawPolyline(tr)
        img = np.array([heat(to_pixels(r - low, 0, n, w) + low - floor) for r in list(self.hist)[:(h - cut) // 4 + 1]])
        img = CMAP[np.repeat(img.astype(np.uint8), 4, axis=0)[:h - cut]]
        p.drawImage(0, cut, QImage(img.tobytes(), w, len(img), w * 4, QImage.Format.Format_RGB32))


class SignalsPage(QWidget):
    TABS = ["Wi-Fi", "Bluetooth", "LoRa mesh", "APRS", "Sub-GHz", "Band sweep"]

    def __init__(self, win):
        super().__init__()
        from .ui import DIM, SpectrumPlot, Waterfall
        self.win, self.tab, self.src, self.shown = win, None, None, -1
        self.back = None
        self.wifi, self.bt = signals.Wifi(), signals.Bluetooth()
        self.lora, self.aprs, self.sub = signals.Lora(), signals.Aprs(), signals.SubGhz()
        self.hsweep, self.hits, self.paused_radio = None, [], False
        v = QVBoxLayout(self)
        v.setContentsMargins(8, 8, 8, 8)
        v.setSpacing(6)
        top = QHBoxLayout()
        top.setSpacing(5)
        self.tabs = []
        top.addWidget(win.button("Back (B)", self.close_page))
        top.addSpacing(8)
        for i, n in enumerate(self.TABS):
            b = win.button(n, lambda i=i: self.select(i))
            b.setCheckable(True)
            self.tabs.append(b)
            top.addWidget(b)
        top.addStretch()
        self.opts = QComboBox()
        self.opts.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.opts.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        self.opts.setMinimumWidth(270)
        self.opts.activated.connect(self.option)
        top.addWidget(self.opts)
        v.addLayout(top)
        self.wchart, self.bchart, self.schart = WifiChart(), BluetoothChart(), SweepChart(self.tune)
        self.plot, self.fall = SpectrumPlot(win.view, win), Waterfall(win.view)
        self.plot.setMinimumHeight(90)
        for x in (self.plot, self.fall):
            x.panned.connect(self.pan)
        self.plot.labels = False
        radio = QWidget()
        rv = QVBoxLayout(radio)
        rv.setContentsMargins(0, 0, 0, 0)
        rv.setSpacing(4)
        rv.addWidget(self.plot, 5)
        rv.addWidget(self.fall, 5)
        self.charts = QStackedWidget()
        for c in (self.wchart, self.bchart, radio, self.schart):
            self.charts.addWidget(c)
        v.addWidget(self.charts, 5)
        self.holder = QStackedWidget()
        self.tables = []
        for cols, wide in ((self.wifi.columns, 0), (self.bt.columns, 0), (self.lora.columns, 5), (self.aprs.columns, 6),
                           (self.sub.columns, 4), (("Frequency, MHz", "Above noise", "Level", "In your lists"), 3)):
            t = table(cols, wide)
            t.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            t.cellDoubleClicked.connect(self.row_picked)
            self.tables.append(t)
            self.holder.addWidget(t)
        v.addWidget(self.holder, 5)
        foot = QHBoxLayout()
        self.note = QLabel()
        self.note.setStyleSheet(f"color:{DIM}")
        self.note.setWordWrap(True)
        foot.addWidget(self.note, 1)
        self.b_run = win.button("Stop", self.toggle)
        self.b_save = win.button("Save table", self.save)
        self.b_raw = win.button("Record raw (Q)", win.toggle_raw)
        self.b_raw.setCheckable(True)
        for b in (self.b_raw, self.b_save, self.b_run):
            foot.addWidget(b)
        v.addLayout(foot)

    # ---- opening and closing ----
    def tab_for(self, c):
        """The tab that decodes a channel of the Signals list, or None."""
        first = c.comment.split(":")[0] if c else ""
        return next((i for i, n in enumerate(self.TABS) if first == n), None)

    def open(self, tab=None):
        if self.win.pages.currentIndex():
            return
        e = self.win.engine
        self.back = (e.freq, e.mode, self.win.view.span)
        self.win.view.span = None
        self.win.pages.setCurrentIndex(1)
        self.select(self.tab or 0 if tab is None else tab, e.freq)

    def close_page(self):
        if not self.win.pages.currentIndex():
            return
        self.halt()
        self.win.pages.setCurrentIndex(0)
        f, m, self.win.view.span = self.back
        if self.picked:
            self.win.tune_free(*self.picked)
        else:
            self.win.engine.tune(f, m)
        self.win.match()
        self.win.reveal()

    def select(self, i, freq=None):
        self.halt()
        self.tab, self.picked, self.shown = i, None, -1
        for k, b in enumerate(self.tabs):
            b.setChecked(k == i)
        self.charts.setCurrentIndex([0, 1, 2, 2, 2, 3][i])
        self.holder.setCurrentIndex(i)
        self.opts.clear()
        items = {0: self.adapters(), 2: list(signals.PRESETS), 4: [n for n, _ in ISM], 5: [n for n, _, _ in signals.SWEEPS]}.get(i, [])
        self.opts.addItems(items)
        self.opts.setVisible(len(items) > 1)
        near = {2: [p[0] for p in signals.PRESETS.values()], 4: [f for _, f in ISM]}.get(i, [])
        self.opts.setCurrentIndex(next((k for k, f in enumerate(near) if freq and abs(f - freq) < 1e5), 0))
        self.b_raw.setVisible(i in (2, 3, 4))
        self.begin()

    def adapters(self):
        """Wi-Fi choices: every adapter together, then each alone."""
        self.radios = signals.wifi_adapters()
        one = [f"{label} only" for _, label in self.radios]
        return (["Both adapters together" if len(one) == 2 else "All adapters together"] + one) if len(one) > 1 else one

    def option(self):
        self.halt()
        self.hits = []
        self.begin()

    def begin(self):
        """Start the current tab's finder and point the SDR where it helps."""
        e, i = self.win.engine, self.tab
        e.muted = i != 3
        self.src, self.sweeping = [self.wifi, self.bt, self.lora, self.aprs, self.sub, None][i], False
        self.message = ""
        if i == 0:
            k = self.opts.currentIndex()
            self.wifi.use(self.radios if len(self.radios) < 2 or k <= 0 else [self.radios[k - 1]])
        elif i == 2:
            self.lora.preset = self.opts.currentText()
            self.point(signals.PRESETS[self.lora.preset][0], "FM", signals.PRESETS[self.lora.preset][2] * 1e3)
        elif i == 3:
            self.point(145.175e6, "FM")
            e.audio_tap = self.aprs.feed
        elif i == 4:
            f = ISM[self.opts.currentIndex()][1]
            self.point(f, "FM", 200e3)
            self.sub.fs, self.sub.freq = e.fs, e.lo
            e.iq_tap = self.sub.feed
        elif i == 5:
            _, a, b = signals.SWEEPS[self.opts.currentIndex()]
            self.sweep(a, b)
        if self.src:
            self.src.start()

    def pan(self, delta):
        """Move the SDR along the band. The LoRa radio keeps its own channel; sub-GHz decoding moves with the view."""
        if self.tab not in (2, 4) or not self.win.engine.radio_on:
            if self.tab == 3:
                self.message, self.message_until = "APRS stays on 145.175 MHz, where its packets are.", time.time() + 4
            return
        e = self.win.engine
        e.pan(delta)
        self.sub.freq = e.lo
        self.plot.reset()

    def point(self, f, mode, bw=None):
        if not ch.RANGE[0] <= f <= ch.RANGE[1]:
            self.message = f"{f / 1e6:g} MHz is outside this SDR's range."
            return
        self.win.engine.tune(f, mode, bw)
        self.plot.reset()

    def sweep(self, a, b):
        e = self.win.engine
        self.schart.band(a, b)
        self.hits = []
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
        e = self.win.engine
        for s in (self.src, self.hsweep):
            if s:
                s.stop()
        self.src = self.hsweep = None
        self.sweeping = False
        e.audio_tap = e.iq_tap = None
        e.sweep = None
        e.muted = False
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
        return [c for v in self.win.lists.values() for c in v if abs(c.freq - f) < max(12e3, ch.MODE_BW[c.mode] / 3)]

    def row_picked(self, r, _):
        if self.tab == 5 and r < len(self.hits):
            self.tune(self.hits[r][0])

    def sweep_frame(self, fr):
        if self.tab != 5 or not self.sweeping or (fr["start"], fr["stop"]) != (self.schart.a, self.schart.b):
            return
        self.schart.feed(fr["sweep"])
        self.hits = signals.peaks(fr["sweep"], fr["start"], fr["stop"])
        fill(self.tables[5], [(f"{f / 1e6:.3f}", f"{up:.0f} dB", f"{lv:.0f} dBFS", ", ".join(dict.fromkeys(
            c.name for c in self.known(f)))[:80]) for f, lv, up in self.hits])

    def rows(self):
        t = self.tables[self.tab]
        return [[t.item(r, c).text() for c in range(t.columnCount())] for r in range(t.rowCount())]

    def save(self):
        rows = self.rows()
        if not rows:
            self.message = "There is nothing to save yet."
            return
        t = self.tables[self.tab]
        head = [t.horizontalHeaderItem(c).text() for c in range(t.columnCount())]
        path = record.save_table(self.TABS[self.tab], head, rows)
        self.message, self.message_until = f"Saved {len(rows)} rows to {path}", time.time() + 6

    def tick(self):
        if not self.win.pages.currentIndex():
            return
        e = self.win.engine
        if self.hsweep:
            while self.hsweep.frames:
                self.sweep_frame(self.hsweep.frames.popleft())
        s = self.src
        if s and s.changed != self.shown:
            self.shown = s.changed
            fill(self.tables[self.tab], s.rows())
            if self.tab == 0:
                self.wchart.nets = s.networks()
                self.wchart.update()
            elif self.tab == 1:
                self.bchart.devs = s.devices()
                self.bchart.update()
        if getattr(self, "message_until", 0) and time.time() > self.message_until:
            self.message, self.message_until = "", 0
        text = self.message or (s.note if s else self.hsweep.note if self.hsweep else "")
        if self.tab == 5 and not text:
            text = (f"Stepping the SDR from {self.schart.a / 1e6:g} to {self.schart.b / 1e6:g} MHz over and over: "
                    f"{len(self.hits)} signals. Double-click one, or click the chart, to listen."
                    if self.sweeping else "Stopped")
        if self.tab in (2, 3, 4, 5) and not self.hsweep and not self.message:
            if not e.radio_on:
                text = "The radio is off. Go back and press P to turn it on. " + (text if self.tab == 2 else "")
            elif e.status:
                text = e.status
        if self.tab == 4 and s and s.running and e.radio_on and not e.status and not self.message:
            text += f". Covering {(e.lo - e.fs / 2) / 1e6:.2f} to {(e.lo + e.fs / 2) / 1e6:.2f} MHz: drag, or Left / Right, to move"
        if self.tab == 2 and s and s.running and s.rssi:
            text += f", channel level {s.rssi[-1]:.0f} dBm"
        if self.note.text() != text:
            self.note.setText(text)
        self.b_run.setText("Stop" if self.active() else "Start")
        self.b_raw.setChecked(e.iq.on)
        self.b_raw.setText(f"Raw {e.iq.bytes / 1e6:.0f} MB" if e.iq.on else "Record raw (Q)")
