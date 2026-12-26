"""The top left of the Int.Rdo tab: a receiver somewhere on the internet, or an internet station."""
from collections import deque

import numpy as np
from PyQt6.QtCore import QPointF, QRectF, Qt, pyqtSignal
from PyQt6.QtGui import QColor, QImage, QPainter, QPen
from PyQt6.QtWidgets import QHBoxLayout, QLabel, QVBoxLayout, QWidget

from . import world
from .ui import AMBER, BG, CMAP, DIM, LINE, MONO, PANEL, TEXT, FreqLabel, font, heat, heat_brush, polyline, to_pixels, trace

TOP = 30e6                  # Hz: as far as a KiwiSDR goes


class WorldPlot(QWidget):
    """Spectrum above, waterfall below. Click to tune, drag to move, turn the wheel to look closer."""
    tuned, moved, zoomed = pyqtSignal(float), pyqtSignal(float), pyqtSignal(int)
    KEEP = 300

    def __init__(self, src):
        super().__init__()
        self.src, self.rows, self.avg, self.floor = src, deque(maxlen=self.KEEP), None, -110.0
        self.held, self.turned = None, 0
        self.setCursor(Qt.CursorShape.CrossCursor)
        self.setMinimumHeight(120)

    def range(self):
        span = self.src.width / 2 ** self.src.zoom
        return self.src.centre - span / 2, self.src.centre + span / 2

    def reset(self):
        self.rows.clear()
        self.avg = None
        self.update()

    def take(self):
        """Bring in the lines that arrived since the last time."""
        new = False
        while self.src.lines:
            a, span, row = self.src.lines.popleft()
            if self.rows and (abs(self.rows[0][0] - a) > span / 1024 or self.rows[0][1] != span):
                self.avg = None
            floor = float(np.percentile(row, 35))
            self.floor = floor if self.avg is None else self.floor + (floor - self.floor) * 0.1
            self.avg = row.copy() if self.avg is None else self.avg + (row - self.avg) * 0.35
            self.rows.appendleft((a, span, row))
            new = True
        if new:
            self.update()

    def line(self, a, span, row, w):
        """A row of the spectrum, on the pixels of the part you look at now."""
        lo, hi = self.range()
        px = span / len(row)
        return to_pixels(row + 300, (lo - a) / px, (hi - a) / px, w) - 300      # dB are below zero, and to_pixels leaves zeros where there is nothing

    def x_of(self, f):
        a, b = self.range()
        return (f - a) / (b - a) * self.width()

    def f_at(self, x):
        a, b = self.range()
        return a + (b - a) * x / max(1, self.width())

    def mousePressEvent(self, ev):
        if ev.button() == Qt.MouseButton.LeftButton:
            self.held = ev.position().x()

    def mouseMoveEvent(self, ev):
        if self.held is not None and abs(ev.position().x() - self.held) > 10:
            self.setCursor(Qt.CursorShape.SizeHorCursor)

    def mouseReleaseEvent(self, ev):
        if self.held is None:
            return
        x, was, self.held = ev.position().x(), self.held, None
        self.setCursor(Qt.CursorShape.CrossCursor)
        if abs(x - was) > 10:
            self.moved.emit(self.f_at(was) - self.f_at(x))
        else:
            self.tuned.emit(self.f_at(x))

    def wheelEvent(self, ev):
        self.turned += ev.angleDelta().y()
        n, self.turned = int(self.turned / 120), self.turned - 120 * int(self.turned / 120)
        if n:
            self.zoomed.emit(n)
        ev.accept()

    def paintEvent(self, _):
        p, w, h = QPainter(self), self.width(), self.height()
        p.fillRect(self.rect(), QColor(PANEL))
        cut = h * 2 // 5
        a, b = self.range()
        step = next(s for s in (1e3, 2e3, 5e3, 1e4, 2e4, 5e4, 1e5, 2e5, 5e5, 1e6, 2e6, 5e6, 1e7) if (b - a) / s * 75 < w)
        p.setFont(font(12))
        f = np.ceil(a / step) * step
        while f < b:
            x = self.x_of(f)
            p.setPen(QColor(LINE))
            p.drawLine(QPointF(x, 0), QPointF(x, cut - 16))
            p.setPen(QColor(DIM))
            p.drawText(QRectF(x - 40, cut - 16, 80, 15), Qt.AlignmentFlag.AlignCenter, f"{f / 1e6:.6g}")
            f += step
        if self.src.state == "on" or self.rows:
            _, low, high, _ = self.src.modes.get(self.src.mode) or world.WEB_MODES[self.src.mode]
            at = self.src.freq - (self.src.tone if self.src.mode == "CW" else 0)
            x0, x1 = self.x_of(at + low), self.x_of(at + high)
            p.fillRect(QRectF(x0, 0, max(2.0, x1 - x0), cut - 16), QColor(255, 176, 58, 60))
        if self.rows and self.avg is not None:
            s = self.line(*self.rows[0][:2], self.avg, w)
            y = lambda db: (cut - 18) * (1 - np.clip((db - self.floor + 4) / 60, 0, 1))
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            trace(p, polyline(y(s)), heat_brush(lambda db: float(y(db)), self.floor))
            n = min(len(self.rows), (h - cut + 1) // 2)
            img = np.stack([heat(self.line(*r, w) - self.floor) for r in list(self.rows)[:n]]).astype(np.uint8)
            buf = CMAP[np.repeat(img, 2, axis=0)[:h - cut]]
            p.fillRect(0, cut, w, h - cut, QColor(BG))
            p.drawImage(0, cut, QImage(buf.tobytes(), w, len(buf), w * 4, QImage.Format.Format_RGB32))
        else:
            p.setPen(QColor(DIM))
            p.drawText(QRectF(0, cut, w, h - cut), Qt.AlignmentFlag.AlignCenter,
                       {"connecting": "Connecting", "on": "Waiting for the spectrum. Some receivers give apps the sound only"}.get(self.src.state, "Pick a receiver to see its spectrum"))
        x = self.x_of(self.src.freq)
        p.setPen(QPen(QColor(AMBER), 1))
        p.drawLine(QPointF(x, 0), QPointF(x, cut - 16))


class WorldPanel(QWidget):
    """The frequency, the buttons and the plot. The receiver itself is `src`, a world.World."""

    def __init__(self, win, src):
        super().__init__()
        self.win, self.src, self.entry = win, src, ""
        old = win.settings.get("world", {})
        if isinstance(old, dict) and old.get("mode") in world.MODES and isinstance(old.get("freq"), (int, float)) and 1e4 <= old["freq"] <= TOP:
            src.freq, src.mode = old["freq"], old["mode"]
        src.look(src.freq)
        self.freq = FreqLabel()
        self.freq.setToolTip("Click the top of a digit to raise it, the bottom to lower it. Or type a frequency in MHz and press Enter")
        self.freq.setFont(font(34, mono=True, bold=True))
        self.freq.setStyleSheet(f"FreqLabel {{ font-family:'{MONO}'; font-size:34px; font-weight:bold; color:{AMBER} }}")
        self.freq.stepped.connect(lambda hz: self.tune(self.src.freq + hz))
        self.level = QLabel()
        self.level.setStyleSheet(f"color:{TEXT}; font-size:14px")
        self.b_mode, self.b_band = win.button("", self.open_modes), win.button("Band (D)", self.open_bands)
        self.b_out, self.b_in = win.button("\u2212", lambda: self.zoom(-1)), win.button("+", lambda: self.zoom(1))
        self.b_out.setToolTip("Show more of the spectrum ([)")
        self.b_in.setToolTip("Look closer (])")
        for b in (self.b_out, self.b_in):
            b.setFixedWidth(36)
        self.plot = WorldPlot(src)
        self.plot.tuned.connect(self.clicked)
        self.plot.moved.connect(lambda hz: self.look(self.src.centre + hz))
        self.plot.zoomed.connect(self.zoom)
        top = QHBoxLayout()
        top.setSpacing(6)
        top.addWidget(self.freq)
        top.addWidget(self.level, 1)
        for b in (self.b_mode, self.b_band, self.b_out, self.b_in):
            top.addWidget(b)
        v = QVBoxLayout(self)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(4)
        v.addLayout(top)
        v.addWidget(self.plot, 1)
        self.show_now()

    def tune(self, freq, mode=None):
        s = self.src
        freq = min(max(round(freq), s.low, 10000), s.low + s.width)
        s.tune(freq, mode)
        self.win.settings["world"] = {"freq": s.hf[0], "mode": s.hf[1]}
        self.show_now()

    def clicked(self, f):
        """Stations sit on round numbers, so a click goes to the nearest one."""
        step = {"USB": 100, "LSB": 100, "CW": 10, "WFM": 50000}.get(self.src.mode, 12500 if f > TOP else 1000 if self.src.zoom > 7 else 5000)
        self.tune(round(f / step) * step)

    def step(self, by):
        n = world.STEP[self.src.mode]
        self.tune((self.src.freq // n + by) * n if self.src.freq % n == 0 or by > 0 else self.src.freq // n * n)

    def look(self, centre):
        self.src.look(centre)
        self.plot.update()

    def zoom(self, by):
        self.src.look(self.src.freq, min(12 if self.src.width == TOP else 5, max(0, self.src.zoom + by)))
        self.plot.update()

    def mode_menu(self):
        return self.win.choices([(m, use, m == self.src.mode, lambda m=m: self.tune(self.src.freq, m)) for m, (*_, use) in self.src.modes.items()])

    def open_modes(self):
        self.win.pop(self.b_mode, self.mode_menu())

    def band_menu(self):
        k = self.src.kiwi
        if isinstance(k, world.OpenWeb):                # its owner's choices
            m = self.win.choices()
            m.addAction("Changes it for everyone who listens there").setEnabled(False)
            for key, name in k.profiles[:28]:
                a = m.addAction(name.replace("&", "&&"))
                a.setCheckable(True)
                a.setChecked(key == "|".join(k.profile))
                a.triggered.connect(lambda _, key=key: self.choose(key))
            return m
        m, group = self.win.choices(), ""
        for p in world.PICKS:
            if p[0] != group:
                group = p[0]
                m.addAction(group).setEnabled(False)
            a = m.addAction(f"{p[1]}\t{p[2]:g} to {p[3]:g} MHz")
            a.setCheckable(True)
            a.setChecked(p[2] * 1e6 <= self.src.freq <= p[3] * 1e6)
            a.triggered.connect(lambda _, p=p: self.go(p))
        return m

    def open_bands(self):
        self.win.pop(self.b_band, self.band_menu())

    def choose(self, key):
        try:
            self.src.kiwi.choose(key)
            self.plot.reset()
        except (AttributeError, OSError):
            pass                                        # the connection has just ended

    def go(self, p):
        """Open a band, with all of it in view."""
        self.src.home()
        self.src.zoom = min(12, max(0, int(np.log2(TOP / ((p[3] - p[2]) * 1.1e6)))))
        self.src.look((p[2] + p[3]) / 2 * 1e6)
        self.tune(p[4] * 1e6, p[5])
        self.src.look((p[2] + p[3]) / 2 * 1e6)
        self.plot.update()

    def key(self, k, text):
        """A key pressed in this tab. True when it did something."""
        K = Qt.Key
        if text and text in "0123456789.":
            self.entry = (self.entry + text)[:9]
        elif self.entry and k == K.Key_Backspace:
            self.entry = self.entry[:-1]
        elif self.entry and k == K.Key_Escape:
            self.entry = ""
        elif self.entry and k in (K.Key_Return, K.Key_Enter):
            try:
                f = float(self.entry)
            except ValueError:
                f = 0
            self.entry = ""
            if not self.src.kiwi and 0.01 <= f <= TOP / 1e6:
                self.src.home()
            if self.src.low <= f * 1e6 <= self.src.low + self.src.width and f >= 0.01:
                self.tune(f * 1e6)
            else:
                self.win.sig.tell(f"This receiver shows {self.src.low / 1e6:.6g} to {(self.src.low + self.src.width) / 1e6:.6g} MHz now. The Band button has its other choices.")
        elif k in (K.Key_Left, K.Key_Right):
            self.step(-1 if k == K.Key_Left else 1)
        elif k == K.Key_M:
            self.open_modes()
        elif k == K.Key_D:
            self.open_bands()
        elif text in ("[", "]"):
            self.zoom(-1 if text == "[" else 1)
        else:
            return False
        self.show_now()
        return True

    def show_now(self):
        if self.entry:
            self.freq.setText(f"{self.entry}_")
        else:
            self.freq.put(self.src.freq)
        self.b_mode.setText(f"{self.src.mode} (M)")
        k = self.src.kiwi
        self.level.setText(f"{k.level:.0f} dBm" if self.src.state == "on" and k and k.level is not None else "")

    def tick(self):
        self.plot.take()
        self.show_now()


class StationPanel(QWidget):
    """An internet station: its name, what is playing, and the sound as a graphic equaliser with a stack of lights per band."""
    LOW, HIGH, BARS = 50, 15000, 30             # Hz
    ROWS, HOLD = 20, 15                         # lights in a stack; how many turns a peak stays up before it falls
    PEAK = QColor("#e0481f")
    SCALE = (0, (104, 176, 60)), (0.12, (120, 184, 60)), (0.3, (222, 222, 74)), (0.55, (232, 200, 66)), (0.8, (224, 130, 44)), (1, (214, 84, 34))

    def __init__(self, src):
        super().__init__()
        self.src, self.bars, self.peaks, self.held = src, np.zeros(self.BARS), np.zeros(self.BARS), np.zeros(self.BARS, int)
        at, colors = [a for a, _ in self.SCALE], np.array([c for _, c in self.SCALE])
        self.lit = [QColor(*(int(np.interp(r / (self.ROWS - 1), at, colors[:, k])) for k in range(3))) for r in range(self.ROWS)]
        back = QColor(PANEL)                    # unlit: a hint of the color on the panel's own grey
        self.unlit = [QColor(*(round(0.8 * b + 0.2 * c) for b, c in zip(back.getRgb()[:3], x.getRgb()[:3]))) for x in self.lit]
        self.edges = np.geomspace(self.LOW, self.HIGH, self.BARS + 1)

    def tick(self):
        x, now = self.src.last, 0
        if len(x) == world.BLOCK and self.src.want:
            s = np.abs(np.fft.rfft(x * np.hanning(len(x)))) / len(x) * 4
            k = np.maximum(1, (self.edges / world.RATE * len(x)).astype(int))
            now = np.array([s[a:max(b, a + 1)].max() for a, b in zip(k, k[1:])])
            now = np.clip((20 * np.log10(now + 1e-6) + 70) / 65, 0, 1)
        self.bars = np.maximum(now, self.bars - 0.05)
        self.held = np.where(self.bars >= self.peaks, self.HOLD, self.held - 1)
        self.peaks = np.maximum(self.bars, np.where(self.held > 0, self.peaks, self.peaks - 0.025))
        self.update()

    def paintEvent(self, _):
        p, w, h = QPainter(self), self.width(), self.height()
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.fillRect(self.rect(), QColor(PANEL))
        s = self.src.want
        p.setPen(QColor(AMBER if s else DIM))
        p.setFont(font(24, bold=bool(s)))
        cut = lambda text: p.fontMetrics().elidedText(text, Qt.TextElideMode.ElideRight, w - 28)
        p.drawText(QRectF(14, 10, w - 28, 32), Qt.AlignmentFlag.AlignVCenter, cut(s["name"] if s else "Pick a station"))
        p.setFont(font(15))
        p.setPen(QColor(TEXT))
        p.drawText(QRectF(14, 44, w - 28, 22), Qt.AlignmentFlag.AlignVCenter, cut(self.src.title or ({"connecting": "Connecting"}.get(self.src.state, "") if s else "")))
        if s:
            p.setRenderHint(QPainter.RenderHint.Antialiasing, False)
            wide, tall = (w - 28) // self.BARS, max(3, (h - 96) // self.ROWS)
            left, foot = (w - wide * self.BARS + 3) // 2, h - 14
            for i, (v, top) in enumerate(zip(self.bars, self.peaks)):
                on, peak = max(1, round(v * self.ROWS)), max(1, round(top * self.ROWS))
                for r in range(max(on, peak)):  # lit up to the level, dim up to the peak, and red on it
                    p.fillRect(left + i * wide, foot - (r + 1) * tall, wide - 3, tall - 2, self.PEAK if r == peak - 1 and peak > 1 else self.lit[r] if r < on else self.unlit[r])
