"""SpectrumDeck window: channel list, spectrum, waterfall and instruments. Laid out for 1280x720."""
import html
import math
import os
import threading
import time
from collections import deque
from dataclasses import replace

import numpy as np
from PyQt6.QtCore import QPoint, QPointF, QRect, QRectF, QSize, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QBrush, QColor, QCursor, QFont, QFontMetrics, QIcon, QImage, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap, QPolygonF
from PyQt6.QtWidgets import (QAbstractItemView, QComboBox, QFrame, QGridLayout, QHBoxLayout, QLabel, QLineEdit, QListWidget,
                             QListWidgetItem, QMainWindow, QMenu, QPushButton, QSizePolicy, QStackedWidget,
                             QStyledItemDelegate, QVBoxLayout, QWidget)

from . import channels as ch
from . import alerts, backup, devices, dialogs, hints, history, power, record, sats, sdr, space, system, theme, wxsat
from .devices import RtlSdr
from .dsp import AUDIO_RATE, FFT_N, flatten
from .fmfind import find_fm
from .parts import veil
from .theme import AMBER, BG, CMAP, CYAN, DIM, GREEN, LINE, NOISE, PANEL, RAISED, RED, TEXT

SANS, MONO = "Lato", "DejaVu Sans Mono"
SPANS = [None, 500e3, 200e3, 50e3]
GAINS = 14                              # most steps in the gain menu, so it fits the screen
ALL = "All lists"
KEYS = {            # what the Keys page of Setup shows
    "Main": [("Up, Down", "previous, next channel this SDR can receive"), ("Left, Right", "tune one step down, up"), ("Tab", "next channel list"), ("0 to 9 and .", "type a frequency in MHz, then Enter"),
             ("T", "a box to type a frequency in"), ("/", "search channels. Up and Down go through the results"), ("H", "hide or show the channels this SDR can't receive"),
             ("K", "the big frequency in MHz, or down to the hertz"), ("Space", "start or stop scanning this list"), ("N, X", "scanning: move on now, or skip this channel until the scan restarts"),
             ("[ and ]", "squelch down, up. 0 is always open"), (";", "pick a squelch level"), ("M, D", "pick a mode, pick a band"), (",", "pick the bandwidth. Or drag an edge of the lit part of the spectrum"),
             ("Z, W", "how much the spectrum shows, 1.2 or 2.4 MHz"), ("G, A", "pick the gain, automatic gain"), ("I", "how fast the peak trace falls. Or right-click the spectrum"),
             ("S, E", "save this frequency to a list, edit this channel"), ("J, *", "show your favourites or go back, make this a favourite"), ("P", "radio on, off"),
             ("R, Q", "record what you hear, or the raw signal (about 140 MB a minute)"), ("B", "the decoder for this channel, or the last tab you used. B again comes back"), ("Enter", "show the picture coming in large")],
    "Everywhere": [("Esc", "back to Main"), ("F1 to F12", "the tabs along the top, from Wi-Fi"), ("`", "Int.Rdo, internet radio"), ("Y, U", "the tab to the left, to the right"), ("- and =", "volume down, up"),
                   ("V", "mute. Recording carries on"), ("F", "full screen")],
    "Setup": [("Shift+S", "Setup, where you last were"), ("O", "SDR"), ("Shift+N", "Alerts"), ("L", "Lists"), ("E", "Lists, edit a channel"), ("C", "Files"), ("Shift+L", "Logbook"), ("Shift+P", "Propagation"),
              ("Shift+A", "Antennas"), ("Shift+R", "Radio guide"), ("Shift+G", "General"), ("Shift+Y", "System"), ("Shift+B", "Backup"), ("?", "Keys"), ("Shift+K", "Links and About"),
              ("1 to 4", "in Setup: the tabs along the top"), ("Up, Down", "in Setup: the pages on the left, or the list you are in"), ("Right, Left", "in Setup: into the list, and back to the pages"), ("Del", "in Setup: remove what is picked")],
    "Other tabs": [("Up, Down", "pick a row and show its details"), ("Left, Right", "LoRa and Sub-GHz: move along the band"), ("T", "your comment on the picked row"), ("C", "the pick list at the bottom left"),
                   ("O", "stop, start"), ("L", "save the table"), ("Space", "Band sweep, Finder, ACARS, Satellites, Int.Rdo: listen to the picked row"), ("Enter", "Band sweep: details. Int.Rdo: listen or disconnect"),
                   ("N, X", "ATC: move on, skip. Finder: N goes to the next kind of signal"), ("A", "ADS-B: aircraft, or their messages (ACARS)"), ("D, M", "ADS-B: photo and everything known, its route"),
                   ("S", "Satellites: everything it sends. Int.Rdo: receivers or stations"), ("N, I", "Satellites: coming passes with pictures, messages about the ISS on or off"),
                   ("Page Up, Page Down", "zoom the map"), ("J, W", "map: fit everything in, make it wide")],
}
KEYS_MORE = """<p>Click the top half of a digit in the big frequency to raise it, the bottom half to lower it, or scroll on it.
Click the spectrum or waterfall to tune there. Drag it left or right to move along the band.</p>
<p>Every button in the tabs and boxes shows its own key. Double-click a satellite to tune to it. On a map, drag to move and scroll to zoom, and press Maps
to download maps that work without internet. Click a column's name to sort by it.</p>"""


def font(size, mono=False, bold=False):
    f = QFont(MONO if mono else SANS)
    f.setPixelSize(size)
    f.setBold(bold)
    return f


FULL_DB = 36.0              # signal above the noise floor that reaches the top of the colour scale


def tint(alpha):
    """The theme's own colour, seen through."""
    c = QColor(AMBER)
    c.setAlpha(alpha)
    return c


def morse_line(got):
    """Morse as text, in the same strip as a station's own name. The newest letters stay in sight."""
    return got and {"name": "Morse", "text": got["text"], "type": f"{got['speed']} words a minute" if got["speed"] else "", "traffic": False, "newest": True}


def heat(db_above):
    """Colour index 0-255 of a level above the noise floor. The curve lifts weak signals."""
    return np.clip((db_above - 1.0) / FULL_DB, 0, 1) ** 0.8 * 255


def heat_brush(y, floor, alpha=255):
    """Vertical gradient that gives a trace the waterfall's colours. y maps dB to pixels."""
    g = QLinearGradient(0, y(floor + 1 + FULL_DB), 0, y(floor + 1))
    for k in range(13):
        v = int(CMAP[int((1 - k / 12) ** 0.8 * 255)])
        c = QColor(v >> 16 & 255, v >> 8 & 255, v & 255, alpha)
        if k >= 10:                         # keep the noise itself readable on the dark panel
            c = QColor(*NOISE, alpha)
        g.setColorAt(k / 12, c)
    return QBrush(g)


def to_pixels(row, a, b, width):
    """Max-pool bins a..b of a spectrum row (or of many rows at once) onto `width` pixels. Bins outside the row read as 0."""
    idx = np.floor(np.linspace(a, b, width + 1)).astype(int)
    n = row.shape[-1]
    out = np.zeros((*row.shape[:-1], width), row.dtype)
    ok = (idx[:-1] >= 0) & (idx[:-1] < n)
    if not ok.any():
        return out
    if b - a <= width:
        out[..., ok] = row[..., idx[:-1][ok]]
    else:
        s = idx[:-1][ok]
        end = min(idx[np.nonzero(ok)[0][-1] + 1], n)
        out[..., ok] = np.maximum.reduceat(row[..., :end], s, axis=-1)
    return out


def trace(p, pts, brush):
    """Draw a spectrum line, a little thicker than one pixel. A pen of 1.4 pixels takes Qt 60 times as long, and the radio waits for it."""
    p.setPen(QPen(brush, 1))
    p.drawPolyline(pts)
    p.translate(0, 0.5)
    p.drawPolyline(pts)
    p.translate(0, -0.5)


def polyline(ys):
    """QPolygonF with x = 0, 1, 2..., filled through its buffer: far faster than a list of points."""
    n = len(ys)
    poly = QPolygonF([QPointF()] * n)
    ptr = poly.data()
    ptr.setsize(n * 16)
    xy = np.frombuffer(ptr, np.float64).reshape(n, 2)
    xy[:, 0] = np.arange(n)
    xy[:, 1] = ys
    return poly


def star(x, y, r):
    """A five-pointed star round (x, y)."""
    turn = np.arange(10) * np.pi / 5 - np.pi / 2
    return QPolygonF([QPointF(x + math.cos(a) * r * (0.45 if k % 2 else 1), y + math.sin(a) * r * (0.45 if k % 2 else 1)) for k, a in enumerate(turn)])


def pencil_icon():
    pic = QPixmap(64, 64)
    pic.fill(Qt.GlobalColor.transparent)
    p = QPainter(pic)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.translate(8, 56)
    p.rotate(-45)                                   # drawn lying down, with the point at the lower left
    p.setPen(QPen(QColor(DIM), 5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
    p.drawPolygon(QPolygonF([QPointF(x, y) for x, y in ((0, 0), (16, -9), (62, -9), (62, 9), (16, 9))]))
    p.drawLine(QPointF(50, -9), QPointF(50, 9))
    p.end()
    return QIcon(pic)


def star_icon():
    """Hollow, and filled for a favourite."""
    icon = QIcon()
    for state in (QIcon.State.Off, QIcon.State.On):
        pic = QPixmap(72, 72)
        pic.fill(Qt.GlobalColor.transparent)
        p = QPainter(pic)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(QPen(QColor(AMBER if state == QIcon.State.On else DIM), 4))
        p.setBrush(QColor(AMBER) if state == QIcon.State.On else Qt.BrushStyle.NoBrush)
        p.drawPolygon(star(36, 38, 30))
        p.end()
        icon.addPixmap(pic, QIcon.Mode.Normal, state)
    return icon


class ChannelDelegate(QStyledItemDelegate):
    """One line for each channel: star, name, frequency, mode, and a thin bar with the signal under them."""
    HIGH, STAR, NAME, MODE = 28, 18, 30, 44         # the star's middle and the name count from the left edge, the mode's room from the right one

    def editorEvent(self, ev, model, opt, index):
        if ev.type() == ev.Type.MouseButtonPress:
            self.win.on_star = index.data(Qt.ItemDataRole.UserRole) is not None and 0 <= ev.position().x() - opt.rect.left() < self.NAME
        return False

    def __init__(self, win):
        super().__init__(win)
        self.win = win

    def sizeHint(self, opt, index):
        return QSize(100, self.HIGH)

    def paint(self, p, opt, index):
        i, r = index.data(Qt.ItemDataRole.UserRole), opt.rect
        middle, right = Qt.AlignmentFlag.AlignVCenter, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight
        if i is None:
            p.setFont(font(13, bold=True))
            p.setPen(QColor(DIM))
            p.drawText(r.adjusted(12, 4, -8, 0), middle, index.data())
            return
        c, current = self.win.chans[i], i == self.win.current
        if current:
            p.fillRect(r, QColor(RAISED))
            p.fillRect(QRect(r.left(), r.top(), 4, r.height()), QColor(AMBER))
        body = QColor(TEXT if c.receivable else "#6d727c")
        fav = round(c.freq) in self.win.favs
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(QPen(QColor(AMBER if fav else "#5a606b"), 1.2))
        p.setBrush(QColor(AMBER) if fav else Qt.BrushStyle.NoBrush)
        p.drawPolygon(star(r.left() + self.STAR, r.center().y() - 0.5, 5.5))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        p.setFont(font(12))
        p.setPen(QColor(DIM))
        p.drawText(r.adjusted(0, 0, -8, -2), right, "no RX" if not c.receivable else "skip" if c.skip else c.mode)
        p.setFont(font(15, mono=True))
        p.setPen(QColor(AMBER) if current else body)
        where, freq = r.adjusted(0, 0, -self.MODE, -2), f"{c.freq / 1e6:.4f}"
        p.drawText(where, right, freq)
        left = r.left() + self.NAME
        room = where.right() - p.fontMetrics().horizontalAdvance(freq) - 8 - left
        p.setPen(body)
        for size in (15, 14, 13):                   # a long name gets a little smaller before it is cut short
            p.setFont(font(size, bold=current))
            if p.fontMetrics().horizontalAdvance(c.name) <= room:
                break
        p.drawText(QRect(left, r.top(), room, r.height() - 2), middle, p.fontMetrics().elidedText(c.name, Qt.TextElideMode.ElideRight, room))
        snr = self.win.near.get(i)
        bar = QRectF(left, r.bottom() - 3, r.right() - 8 - left, 2)
        p.fillRect(bar, QColor("#262a31"))
        if snr is not None and snr > 1:
            hot = snr >= max(self.win.engine.squelch.threshold, 4)
            p.fillRect(QRectF(bar.left(), bar.top(), bar.width() * min(1, snr / 40), 2), QColor(GREEN if hot else "#4b6470"))


class View:
    """The visible frequency range, shared by the spectrum and the waterfall."""

    def __init__(self):
        self.lo, self.fs, self.freq, self.span = 1e8, 1200000, 1e8, None

    def range(self):
        if self.span is None or self.span >= self.fs:
            return self.lo - self.fs / 2, self.lo + self.fs / 2
        half = self.span / 2
        c = min(max(self.freq, self.lo - self.fs / 2 + half), self.lo + self.fs / 2 - half)
        return c - half, c + half

    def bins(self, lo=None):
        a, b = self.range()
        lo = self.lo if lo is None else lo
        return tuple((f - lo) / self.fs * FFT_N + FFT_N / 2 for f in (a, b))


class Tunable(QWidget):
    tuned = pyqtSignal(float, float)            # frequency, Hz per pixel
    panned = pyqtSignal(float)                  # Hz to move the view by, after a drag

    def __init__(self, view):
        super().__init__()
        self.view = view
        self.setCursor(Qt.CursorShape.CrossCursor)
        self.grab_x = None

    def x_of(self, f):
        a, b = self.view.range()
        return (f - a) / (b - a) * self.width()

    def mousePressEvent(self, e):
        self.grab_x = e.position().x()

    def mouseMoveEvent(self, e):
        if self.grab_x is not None and abs(e.position().x() - self.grab_x) > 10:
            self.setCursor(Qt.CursorShape.SizeHorCursor)

    def mouseReleaseEvent(self, e):
        if self.grab_x is None:
            return
        self.setCursor(Qt.CursorShape.CrossCursor)
        (a, b), moved = self.view.range(), e.position().x() - self.grab_x
        self.grab_x, per_px = None, (b - a) / self.width()
        if abs(moved) > 10:
            self.panned.emit(-moved * per_px)
        else:
            self.tuned.emit(a + per_px * e.position().x(), per_px)


PEAKS = {"normal": (0.12, "Normal", "falls 3 dB a second"), "slow": (0.03, "Slow", "falls 0.7 dB a second"),
         "hold": (0.0, "Hold", "stays until you tune away")}        # dB a frame (23 a second), and the words in the menu


class SpectrumPlot(Tunable):
    labels = True               # draw the channel names
    pull = None                 # the width while an edge of the yellow band is dragged
    widened = pyqtSignal(float)
    rds = None                  # what an FM station says about itself, see rds.py
    hinted = pyqtSignal(object)
    spots = ()                  # [(where its name is drawn, hint)], as painted last

    def hint_at(self, pos):
        """The hint whose name is under the mouse, or None."""
        return next((h for r, h in self.spots if r.contains(pos)), None) if self.labels else None

    def __init__(self, view, win):
        super().__init__(view)
        self.win, self.avg, self.peak, self.floor, self.bw = win, None, None, -90.0, 11000
        self.setMinimumHeight(150)
        self.setMouseTracking(True)

    def edges(self, bw=None):
        """Where the yellow band starts and ends, in pixels."""
        bw, fr, side = bw or self.pull or self.bw, self.view.freq, {"USB": 1, "LSB": -1}.get(self.win.engine.mode, 0)
        left = fr - bw / 2 if side == 0 else (fr if side > 0 else fr - bw)
        return self.x_of(left), self.x_of(left + bw)

    def on_edge(self, x):
        """Is x on an edge that can be dragged? Not when the band is too thin to aim at."""
        (x0, x1), mode, e = self.edges(), self.win.engine.mode, self.win.engine
        if not self.labels or e.scan or not e.radio_on or x1 - x0 < 16:
            return False
        return abs(x - x0) < 5 and mode != "USB" or abs(x - x1) < 5 and mode != "LSB"

    def mouseMoveEvent(self, e):
        x = e.position().x()
        if self.pull is not None:
            a, b = self.view.range()
            half = abs(a + (b - a) * x / self.width() - self.view.freq)
            mode = self.win.engine.mode
            self.pull = ch.width_for(mode, half if mode in ("USB", "LSB") else 2 * half)
            self.update()
        elif self.grab_x is None:
            h = self.hint_at(e.position())
            self.setToolTip(self.win.hint_words(h) if h else "")
            self.setCursor(Qt.CursorShape.PointingHandCursor if h else Qt.CursorShape.SplitHCursor if self.on_edge(x) else Qt.CursorShape.CrossCursor)
        else:
            super().mouseMoveEvent(e)

    def mouseReleaseEvent(self, e):
        if self.pull is None:
            h = self.hint_at(e.position())
            if h and self.grab_x is not None and abs(e.position().x() - self.grab_x) <= 10:
                self.grab_x = None
                self.hinted.emit(h)
                return
            return super().mouseReleaseEvent(e)
        bw, self.pull = self.pull, None
        self.widened.emit(float(bw))

    def reset(self):
        self.avg = self.peak = self.rds = None

    def mousePressEvent(self, e):
        if e.button() == Qt.MouseButton.RightButton:
            self.win.open_peaks(self)
        elif self.on_edge(e.position().x()) and not self.hint_at(e.position()):
            self.pull = self.bw
        else:
            super().mousePressEvent(e)

    def falls(self):
        """How the peak trace falls: a name from PEAKS."""
        name = self.win.settings.get("peaks")
        return name if name in PEAKS else "normal"

    def strongest(self, f, reach):
        """The frequency of the strongest signal within `reach` Hz of f, or f itself when there is only noise."""
        if self.avg is None:
            return f
        hz = self.view.fs / FFT_N
        a, b = (int(np.clip(round((x - self.view.lo) / hz) + FFT_N // 2, 1, FFT_N - 2)) for x in (f - reach, f + reach))
        k = a + int(np.argmax(self.avg[a:b + 1]))
        if self.avg[k] < self.floor + 8:
            return f
        l, m, r = (float(self.avg[k + d]) for d in (-1, 0, 1))
        bend = l - 2 * m + r
        return self.view.lo + (k - FFT_N // 2 + (float(np.clip((l - r) / 2 / bend, -0.5, 0.5)) if bend < 0 else 0)) * hz

    def feed(self, psd, floor):
        if self.avg is None:
            self.avg, self.peak, self.floor = psd.copy(), psd.copy(), floor
        self.avg += (psd - self.avg) * 0.35
        self.peak = np.maximum(self.peak - PEAKS[self.falls()][0], psd)
        self.floor += (floor - self.floor) * 0.1

    BANNER = 28                 # height of the strip with a station's own name and text

    def banner(self, p, w, rds):
        p.fillRect(QRectF(0, 0, w, self.BANNER), QColor(RAISED))
        p.fillRect(QRectF(0, 0, 3, self.BANNER), QColor(AMBER))
        x, line = 12, QRectF(0, 0, w, self.BANNER)

        def put(text, f, colour, room):
            nonlocal x
            p.setFont(f)
            text = p.fontMetrics().elidedText(text, Qt.TextElideMode.ElideLeft if rds.get("newest") else Qt.TextElideMode.ElideRight, int(room))
            p.setPen(QColor(colour))
            line.setLeft(x)
            p.drawText(line, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, text)
            x += p.fontMetrics().horizontalAdvance(text) + 14
        right = "Traffic news" if rds["traffic"] else rds["type"]
        p.setFont(font(12))
        side = p.fontMetrics().horizontalAdvance(right) + 12 if right else 0
        if right:
            p.setPen(QColor(AMBER if rds["traffic"] else DIM))
            p.drawText(QRectF(0, 0, w - 10, self.BANNER), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight, right)
        if rds["name"]:
            put(rds["name"], font(15, bold=True), AMBER, w - side - x)
        if rds["text"] and w - side - x > 60:
            put(rds["text"], font(14), TEXT, w - side - x)

    def named(self, there):
        """(the name of what is tuned, all of them). A channel you picked goes by its own name, also when another list has the frequency under another one, or no list here has it."""
        f, c = self.win.engine.freq, self.win.chan()
        on = hints.at(there, f)
        if not self.labels or not c or abs(c.freq - f) >= hints.NEAR or on and on.name == c.name:
            return on, there
        other = hints.at(self.win.hints, f)
        if other and other.name == c.name:                      # it is in the second row
            return on, there
        on = hints.Hint(c.freq, c.name, c.mode, first=True)
        return on, [on, *(h for h in there if abs(h.freq - c.freq) >= hints.NEAR)]

    def hints(self, p, a, b, w, head):
        """A second row of names, for well-known frequencies that are in none of your lists. Blue ones open a tab, so they get their place first."""
        got, m = [], p.fontMetrics()
        there = hints.between(self.win.hints, a, b)
        for h in there:
            x = self.x_of(h.freq)
            p.setPen(QColor(CYAN if h.tab is not None else "#596070"))
            p.drawLine(QPointF(x, head), QPointF(x, head + 4))
        on = hints.at(there, self.win.engine.freq)
        for h in sorted(there, key=lambda h: (h is not on, h.tab is None, h.freq)):
            tw = m.horizontalAdvance(h.name)
            x = min(max(self.x_of(h.freq) - tw / 2, 36), w - tw - 4)
            box = QRectF(x - 4, head + 22, tw + 8, 17)
            if h is not on and abs(x + tw / 2 - self.x_of(h.freq)) > tw / 2 or any(box.intersects(r) for r, _ in got):       # no room
                continue
            got.append((box, h))
            p.setPen(QColor(CYAN if h.tab is not None else "#838995"))
            p.drawText(QPointF(x, head + 35), h.name)
        return got

    def paintEvent(self, _):
        p = QPainter(self)
        w, h = self.width(), self.height()
        axis = h - 22
        rds = self.rds if self.labels else None
        head = self.BANNER if rds else 0            # everything else moves down to make room for it
        p.fillRect(self.rect(), QColor(PANEL))
        top_db, bot_db = self.floor + 55, self.floor - 8

        def y(v):
            return head + 4 + (top_db - v) / (top_db - bot_db) * (axis - 4 - head)
        p.setFont(font(12))
        for v in range(int(bot_db // 10 * 10) + 10, int(top_db), 10):
            p.setPen(QColor("#2a2e36"))
            p.drawLine(0, int(y(v)), w, int(y(v)))
            p.setPen(QColor(DIM))
            p.drawText(6, int(y(v)) - 2, f"{v}")
        a, b = self.view.range()
        step = next(s for s in (5e3, 10e3, 25e3, 50e3, 100e3, 200e3, 500e3, 1e6) if (b - a) / s <= 9)
        f = math.ceil(a / step) * step
        while f < b:
            x = self.x_of(f)
            p.setPen(QColor("#2a2e36"))
            p.drawLine(int(x), 0, int(x), axis)
            p.setPen(QColor(DIM))
            if 30 < x < w - 30:
                p.drawText(QRectF(x - 45, axis + 3, 90, 18), Qt.AlignmentFlag.AlignCenter, f"{f / 1e6:.3f}")
            f += step
        # tuned channel
        x0, x1 = self.edges()
        p.fillRect(QRectF(x0, 0, max(2, x1 - x0), axis), tint(46))
        if self.avg is not None:
            ba, bb = self.view.bins()
            pk = to_pixels(self.peak + 200, ba, bb, w) - 200
            av = to_pixels(self.avg + 200, ba, bb, w) - 200
            pts = polyline(y(np.clip(av, bot_db, top_db)))
            path = QPainterPath()
            path.addPolygon(pts)
            path.lineTo(w, axis)
            path.lineTo(0, axis)
            p.fillPath(path, heat_brush(y, self.floor, 105))        # its edge is under the line, so it needn't be smooth
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            p.setPen(QPen(QColor("#4d5b66" if self.falls() == "normal" else "#b8993c"), 1))      # yellow when it is there to be read
            p.drawPolyline(polyline(y(np.clip(pk, bot_db, top_db))))
            trace(p, pts, heat_brush(y, self.floor))
            thr = self.win.engine.squelch.threshold
            if thr > 0:
                yy = y(self.floor + thr)
                p.setPen(QPen(QColor(AMBER), 1, Qt.PenStyle.DashLine))
                p.drawLine(QPointF(max(0, x0 - 26), yy), QPointF(min(w, x1 + 26), yy))
        # channel markers, labelled while there is room
        p.setFont(font(12))
        own, there = [], hints.between(self.win.yours, a, b) if self.labels else []
        p.setPen(QColor(DIM))
        on, there = self.named(there)
        for c in sorted(there, key=lambda c: (c is not on, not c.first, c.freq)):       # the tuned one first, then the open list, then what fits of the others
            x = self.x_of(c.freq)
            p.setPen(QColor(AMBER if c is on else DIM))
            p.drawLine(QPointF(x, head), QPointF(x, head + 6))
            tw = p.fontMetrics().horizontalAdvance(c.name)
            left = min(max(x - tw / 2, 36), w - tw - 4) if c is on else x - tw / 2      # near an edge it moves inwards
            box = QRectF(left - 4, head + 5, tw + 8, 17)
            if c is on or left > 34 and left + tw < w and not any(box.intersects(r) for r, _ in own):
                p.drawText(QPointF(left, head + 19), c.name)
                own.append((box, c))
        self.spots = own + self.hints(p, a, b, w, head) if self.labels else ()
        if rds:
            self.banner(p, w, rds)
        if self.pull:                               # say how wide it is while it is dragged
            text = ch.width_words(self.pull)
            p.setFont(font(14, bold=True))
            tw = p.fontMetrics().horizontalAdvance(text) + 16
            box = QRectF(min(max((x0 + x1 - tw) / 2, 0), w - tw), axis - 34, tw, 24)
            p.fillRect(box, QColor(RAISED))
            p.setPen(QColor(AMBER))
            p.drawText(box, Qt.AlignmentFlag.AlignCenter, text)


class Waterfall(Tunable):
    """The history. The picture is a ring: a new row takes the place of the oldest, and `top` says where the newest is."""
    KEEP = 420

    def __init__(self, view):
        super().__init__(view)
        self.rows, self.img, self.key, self.floor, self.top = deque(maxlen=self.KEEP), None, None, -90.0, 0
        self.speed, self.sums = "normal", None
        self.gain, self.quick = None, 0         # for so many rows after another gain, the colours follow the noise at once

    @staticmethod
    def pack(psd):
        return np.clip((psd + 140) * 1.7, 1, 255).astype(np.uint8)

    def shade(self, px):
        v = px / 1.7 - 140 - self.floor
        return np.where(px == 0, 0, heat(v)).astype(np.uint8)

    def line(self, item, w):
        lo, fs, row = item
        if fs != self.view.fs:
            return np.zeros((*row.shape[:-1], w), np.uint8)
        a, b = self.view.bins(lo)
        if b <= 0 or a >= row.shape[-1]:
            return np.zeros((*row.shape[:-1], w), np.uint8)
        return self.shade(to_pixels(row, a, b, w))

    SLOW = 3                                # spectra in one row, when it moves slowly

    def take(self, psd, lo, fs, floor, halves=None):
        """One spectrum, as the speed asks: several in one row, one row, or a row for each half of it."""
        if self.speed == "slow":
            s = self.sums
            if s and s[0] == (lo, fs):
                s[1], s[2] = s[1] + psd, s[2] + 1
            else:
                s = self.sums = [(lo, fs), psd.copy(), 1]
            if s[2] >= self.SLOW:
                self.sums = None
                self.feed(s[1] / s[2], lo, fs, floor)
            return
        for p in halves if self.speed == "fast" and halves else (psd,):
            self.feed(p, lo, fs, floor)

    def feed(self, psd, lo, fs, floor):
        self.quick = max(0, self.quick - 1)
        self.floor += (floor - self.floor) * (1.0 if self.quick or not self.rows or self.rows[0][0] != lo else 0.1)
        self.rows.appendleft((lo, fs, self.pack(psd)))
        w, h = self.width(), self.height()
        key = (w, h, self.view.range())
        if self.img is None or key != self.key:
            self.key, self.img, self.top = key, np.full((h, w), CMAP[0], np.uint32), 0
            # All the rows from one frequency are drawn in one go. One at a time, each would wait its turn behind the thread that draws the map.
            alike = {}
            for k, (at, rate, _) in zip(range(h), self.rows):
                alike.setdefault((at, rate), []).append(k)
            for (at, rate), ks in alike.items():
                self.img[ks] = CMAP[self.line((at, rate, np.stack([self.rows[k][2] for k in ks])), w)]
        elif h:
            self.top = (self.top - 1) % h
            self.img[self.top] = CMAP[self.line(self.rows[0], w)]

    def paintEvent(self, _):
        p = QPainter(self)
        if self.img is None:
            p.fillRect(self.rect(), QColor(BG))
            return
        h, w = self.img.shape
        if h and w:
            ring = QImage(self.img.data, w, h, w * 4, QImage.Format.Format_RGB32)
            p.drawImage(QPoint(0, 0), ring, QRect(0, self.top, w, h - self.top))
            if self.top:
                p.drawImage(QPoint(0, h - self.top), ring, QRect(0, 0, w, self.top))
        x = self.x_of(self.view.freq)
        p.setPen(QPen(tint(150), 1))
        p.drawLine(QPointF(x, 0), QPointF(x, 10))


class SoundBars:
    """The sound as 24 bars, low on the left and high on the right. Quick to rise, slower to fall, and a small cap stays where each was highest."""
    N, WIDE, STEP = 24, 7, 9                # bars, and pixels
    LOW, FULL = -58.0, 46.0                 # dB: the bottom, and from there to the top
    LOUD, RED = 0.6, 0.85                   # where the colour changes

    def __init__(self):
        self.level, self.cap, self.hold = np.zeros(self.N), np.zeros(self.N), np.zeros(self.N, int)
        self.size = self.window = self.cuts = None

    def feed(self, audio, wide):
        """audio: what the speaker gets, 1.0 at most. wide: broadcast FM, which has higher sounds than speech on a radio."""
        n = min(len(audio), 2048)
        want = np.zeros(self.N)
        if n >= 256:
            if self.size != (n, wide):
                self.size, self.window = (n, wide), np.hanning(n) * 4 / n
                edges = np.geomspace(60, 14000, self.N + 1) if wide else np.geomspace(150, 4200, self.N + 1)
                at = np.maximum.accumulate(np.round(edges * n / AUDIO_RATE).astype(int))
                self.cuts = [(a, max(b, a + 1)) for a, b in zip(at, at[1:])]
                self.lift = 3 * np.log2(edges[:-1] / edges[0])      # high sounds are weaker by nature
            s = np.abs(np.fft.rfft(audio[-n:] * self.window))
            want = np.clip((20 * np.log10(np.array([s[a:b].max() for a, b in self.cuts]) + 1e-6) + self.lift - self.LOW) / self.FULL, 0, 1)
        self.level = np.where(want > self.level, self.level + (want - self.level) * 0.75, np.maximum(want, self.level - 0.07))
        up = self.level >= self.cap
        self.hold = np.where(up, 8, self.hold - 1)
        self.cap = np.where(up, self.level, np.where(self.hold > 0, self.cap, np.maximum(self.cap - 0.025, self.level)))

    @staticmethod
    def colours():
        return ("#8a8a8a", "#c6c6c6", "#ffffff") if theme.NAME == "Black & White" else (GREEN, "#ffb03a", RED)

    def paint(self, p, box, live):
        """In whole pixels, so every bar has a clean edge."""
        left, foot, full = int(box.center().x() - (self.N * self.STEP - 2) / 2), int(box.bottom()) - 3, int(box.height()) - 17
        low, mid = round(full * self.LOUD), round(full * self.RED)
        parts = [((0, low), []), ((low, mid), []), ((mid, full), [])]
        caps = []
        for i in range(self.N):
            x, h, c = left + i * self.STEP, round(self.level[i] * full), round(self.cap[i] * full)
            for (a, b), rects in parts:
                if h > a:
                    rects.append(QRect(x, foot - min(h, b), self.WIDE, min(h, b) - a))
            if c > 0:
                caps.append(QRect(x, foot - c - 2, self.WIDE, 1))
        p.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        for (_, rects), colour in zip(parts, self.colours()):
            for r in rects:
                p.fillRect(r, QColor(colour if live else "#4b525c"))
        for r in caps:
            p.fillRect(r, QColor(TEXT if live else DIM))
        p.fillRect(QRect(left, foot, self.N * self.STEP - 2, 1), QColor(LINE))
        p.setRenderHint(QPainter.RenderHint.Antialiasing)


class Instruments(QWidget):
    """Signal needle, frequency error, deviation, CTCSS, converter load, the sound as bars and channel facts."""

    def __init__(self, win):
        super().__init__()
        self.win, self.fr = win, None
        self.needle = self.peak = 0.0
        self.err = self.dev = 0.0
        self.bars = SoundBars()
        self.setFixedWidth(262)

    def feed(self, fr):
        self.fr = fr
        snr = max(0.0, fr["snr"])
        self.needle += (snr - self.needle) * (0.5 if snr > self.needle else 0.2)
        self.peak = max(self.peak - 0.25, snr)
        if fr["open"] and fr["ferr"] is not None:
            self.err += (fr["ferr"] - self.err) * 0.15
            self.dev = max(fr["dev"] or 0.0, self.dev * 0.93)       # CW and DSB have none
            if self.win.engine.mode == "AM":        # a carrier that fades to nothing reads as endless depth
                self.dev = min(self.dev, 1.5)
        self.bars.feed(fr["audio"], self.win.engine.mode == "WFM")

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.fillRect(self.rect(), QColor(PANEL))
        w, h = self.width(), self.height()
        if not self.fr:
            return
        fr, live = self.fr, self.fr["open"]
        self.gauge(p, w, fr)
        y, gap = 118, 42
        mode = self.win.engine.mode
        wide = mode == "WFM"
        full = 50e3 if wide else 250 if mode == "CW" else 300 if mode == "DSB" else 3e3
        if fr["ferr"] is None:                      # single sideband has nothing to measure it by
            live = False
        self.title(p, y, "Off frequency", f"not used in {mode}" if mode in ("USB", "LSB") else "no signal" if not live else
                   f"{self.err:+.0f} Hz" if full < 1e3 else f"{self.err / 1e3:+.2f} kHz", live)
        bar = QRectF(14, y + 22, w - 28, 7)
        p.fillRect(bar, QColor(RAISED))
        mid = bar.center().x()
        if live:
            x = mid + max(-1, min(1, self.err / full)) * bar.width() / 2
            good = abs(self.err) < full / 3
            p.fillRect(QRectF(min(mid, x), bar.top(), max(2, abs(x - mid)), 8), QColor(CYAN if good else RED))
        p.fillRect(QRectF(mid - 1, bar.top() - 3, 2, 14), QColor(DIM))
        y += gap
        if mode in ("DSB", "USB", "LSB", "CW"):
            self.title(p, y, "Deviation", f"not used in {mode}", False)
        elif mode == "AM":
            self.bar(p, y, "AM depth", f"{self.dev * 100:.0f} %", self.dev, [1.0], 1.2, live)
        else:
            top, marks = (100e3, [75e3]) if wide else (6e3, [2.5e3, 5e3])
            self.bar(p, y, "Deviation", f"{self.dev / 1e3:.1f} kHz", self.dev, marks, top, live)
        y += gap
        tone, want = fr["tone"] if live else None, self.win.expected_tone()
        text = f"{tone:.1f} Hz" if tone else "none"
        self.title(p, y, "CTCSS tone", text, bool(tone))
        if want:
            p.setFont(font(13))
            p.setPen(QColor(GREEN if tone and f"{tone:.1f}" == want else DIM))
            p.drawText(QRectF(14, y + 18, w - 28, 18), Qt.AlignmentFlag.AlignRight, f"list says {want}")
        y += gap - 4
        load = fr["adc"]
        self.bar(p, y, "Converter load", "overload" if fr["clip"] > 1e-3 else f"{load:.0f} dBFS", load + 60, [54], 60,
                 True, bad=fr["clip"] > 1e-3)
        y += gap
        box = QRectF(14, y, w - 28, 50)
        p.fillRect(box, QColor(BG))
        p.setPen(QColor(DIM))
        p.setFont(font(12))
        p.drawText(box.adjusted(6, 2, 0, 0), "Audio")
        self.bars.paint(p, box, fr["open"])
        self.facts(p, QRectF(14, y + 58, w - 28, h - y - 66))

    def facts(self, p, box):
        p.fillRect(box, QColor(BG))
        name, rows = self.win.channel_facts()
        p.setFont(font(15, bold=True))
        p.setPen(QColor(AMBER))
        inner = box.adjusted(8, 5, -8, 0)
        p.drawText(inner, Qt.AlignmentFlag.AlignTop, p.fontMetrics().elidedText(
            name, Qt.TextElideMode.ElideRight, int(inner.width())))
        y, step = inner.top() + 23, 18
        for k, v in rows:
            if y + step > box.bottom():
                break
            p.setFont(font(13))
            p.setPen(QColor(DIM))
            p.drawText(QRectF(inner.left(), y, inner.width(), step), k)
            left = p.fontMetrics().horizontalAdvance(k) + 10
            v, colour = v if isinstance(v, tuple) else (v, TEXT)
            p.setPen(QColor(colour))
            p.drawText(QRectF(inner.left(), y, inner.width(), step), Qt.AlignmentFlag.AlignRight,
                       p.fontMetrics().elidedText(v, Qt.TextElideMode.ElideRight, int(inner.width() - left)))
            y += step

    def title(self, p, y, name, value, on):
        w = self.width()
        p.setFont(font(14))
        p.setPen(QColor(DIM))
        p.drawText(QRectF(14, y, w, 20), name)
        p.setFont(font(15, bold=on))
        p.setPen(QColor(TEXT if on else DIM))
        p.drawText(QRectF(14, y, w - 28, 20), Qt.AlignmentFlag.AlignRight, value)

    def bar(self, p, y, name, value, v, marks, top, on, bad=False):
        self.title(p, y, name, value if on else "no signal", on)
        r = QRectF(14, y + 22, self.width() - 28, 7)
        p.fillRect(r, QColor(RAISED))
        if on:
            p.fillRect(QRectF(r.left(), r.top(), r.width() * max(0, min(1, v / top)), 8),
                       QColor(RED if bad or v > marks[-1] * 1.05 else CYAN))
        for m in marks:
            p.fillRect(QRectF(r.left() + r.width() * m / top - 1, r.top() - 3, 2, 14), QColor(DIM))

    def gauge(self, p, w, fr):
        cx, cy, rad, top = w / 2, 90, 80, 50.0

        def ang(v):
            return math.radians(150 - 120 * max(0, min(top, v)) / top)

        def pt(v, r):
            return QPointF(cx + r * math.cos(ang(v)), cy - r * math.sin(ang(v)))
        box = QRectF(cx - rad, cy - rad, 2 * rad, 2 * rad)
        thr = self.win.engine.squelch.threshold
        p.setPen(QPen(QColor(LINE), 4, cap=Qt.PenCapStyle.FlatCap))
        p.drawArc(box, 30 * 16, 120 * 16)
        p.setPen(QPen(QColor(GREEN), 4, cap=Qt.PenCapStyle.FlatCap))
        a0 = 150 - 120 * min(thr, top) / top
        if self.needle >= thr:
            p.drawArc(box, int((150 - 120 * min(self.needle, top) / top) * 16),
                      int((a0 - 150 + 120 * min(self.needle, top) / top) * 16))
        p.setFont(font(11))
        for v in range(0, 51, 10):
            p.setPen(QPen(QColor(DIM), 1.5))
            p.drawLine(pt(v, rad - 4), pt(v, rad - 10))
            q = pt(v, rad - 20)
            p.drawText(QRectF(q.x() - 15, q.y() - 9, 30, 18), Qt.AlignmentFlag.AlignCenter, str(v))
        p.setPen(QPen(QColor(AMBER), 3))
        p.drawLine(pt(thr, rad + 4), pt(thr, rad - 6))
        p.setPen(QPen(QColor("#6b7480"), 2))
        p.drawLine(pt(self.peak, rad + 4), pt(self.peak, rad - 4))
        p.setPen(QPen(QColor(TEXT), 2.4, cap=Qt.PenCapStyle.RoundCap))
        p.drawLine(pt(self.needle, 30), pt(self.needle, rad - 6))
        p.setFont(font(17, bold=True))
        p.setPen(QColor(TEXT))
        p.drawText(QRectF(0, cy - 20, w, 22), Qt.AlignmentFlag.AlignCenter, f"{fr['snr']:.0f} dB")
        p.setFont(font(13))
        p.setPen(QColor(DIM))
        p.drawText(QRectF(0, cy + 1, w, 18), Qt.AlignmentFlag.AlignCenter, f"above noise, {fr['level']:.0f} dBFS")


def speaker_icon():
    """A loudspeaker, and one with a cross for when it is muted."""
    icon = QIcon()
    for state, color in ((QIcon.State.Off, TEXT), (QIcon.State.On, "#210806")):
        pic = QPixmap(66, 66)
        pic.fill(Qt.GlobalColor.transparent)
        p = QPainter(pic)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(color))
        p.drawPolygon(QPolygonF([QPointF(x, y) for x, y in ((6, 24), (18, 24), (34, 10), (34, 56), (18, 42), (6, 42))]))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(QColor(color), 5, cap=Qt.PenCapStyle.RoundCap))
        if state == QIcon.State.On:
            p.drawLine(43, 25, 59, 41)
            p.drawLine(59, 25, 43, 41)
        else:
            p.drawArc(QRectF(30, 22, 20, 22), -60 * 16, 120 * 16)
            p.drawArc(QRectF(26, 12, 36, 42), -60 * 16, 120 * 16)
        p.end()
        icon.addPixmap(pic, QIcon.Mode.Normal, state)
    return icon


class FreqLabel(QLabel):
    """The big frequency. The top half of a digit raises it, the bottom half lowers it, and so does the scroll wheel.
    It shows MHz, or everything from gigahertz to hertz (`full`), with the hertz dimmed and the zeros in front almost gone."""
    stepped = pyqtSignal(int)               # Hz, up or down
    swapped = pyqtSignal()                  # right click: the other way to show it
    FULL_PX, POINT = 44, 0.45               # the long number's letter height, and how wide its points are beside a digit

    def __init__(self):
        super().__init__()
        self.full = False
        self.over, self.turned = None, 0    # (which character, is it the top half) under the pointer
        self.setMouseTracking(True)
        self.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.setToolTip("Click the top of a digit to raise it, the bottom to lower it. Right-click, or press K, to show it in MHz or down to the hertz")

    def wide(self):
        return self.fontMetrics().horizontalAdvance("0")

    def put(self, freq):
        f = round(freq)
        self.setText(f"{f:013,}".replace(",", ".") if self.full else f"{f / 1e6:.4f}")

    def long(self):
        return self.full and self.text().count(".") == 3

    def cells(self):
        """(left, width) of each character of the long number."""
        w, x, out = QFontMetrics(font(self.FULL_PX, mono=True, bold=True)).horizontalAdvance("0"), float(self.contentsRect().left()), []
        for c in "0.000.000.000":
            out.append((x, w * (self.POINT if c == "." else 1)))
            x += out[-1][1]
        return out

    def cell(self, i):
        return self.cells()[i] if self.long() else (self.contentsRect().left() + i * self.wide(), self.wide())

    def sizeHint(self):
        s = super().sizeHint()
        if self.full:                       # the same room while a frequency is being typed
            s.setWidth(int(sum(self.cells()[-1])) + 2)
        return s

    minimumSizeHint = sizeHint

    def digit(self, pos):
        text = self.text()
        if self.long():
            i = next((i for i, (x, w) in enumerate(self.cells()) if x <= pos.x() < x + w), -1)
        else:
            i = int((pos.x() - self.contentsRect().left()) // self.wide())
        return (i, pos.y() < self.height() / 2) if 0 <= i < len(text) and text[i].isdigit() and not text.endswith("_") else None

    def worth(self, i):
        """Hz that one step of character i is worth."""
        if self.long():
            return 10 ** sum(c != "." for c in self.text()[i + 1:])
        point = self.text().index(".")
        return round(1e6 * 10.0 ** (point - i - (i < point)))

    def mousePressEvent(self, ev):
        at = self.digit(ev.position())
        if at and ev.button() == Qt.MouseButton.LeftButton:
            self.stepped.emit(self.worth(at[0]) * (1 if at[1] else -1))
        elif ev.button() == Qt.MouseButton.RightButton:
            self.swapped.emit()

    def mouseDoubleClickEvent(self, ev):
        self.mousePressEvent(ev)            # fast clicks all count

    def wheelEvent(self, ev):
        at = self.digit(ev.position())
        self.turned += ev.angleDelta().y()
        n, self.turned = int(self.turned / 120), self.turned - 120 * int(self.turned / 120)
        if at and n:
            self.stepped.emit(self.worth(at[0]) * n)
        ev.accept()

    def mouseMoveEvent(self, ev):
        at = self.digit(ev.position())
        if at != self.over:
            self.over = at
            self.setCursor(Qt.CursorShape.PointingHandCursor if at else Qt.CursorShape.ArrowCursor)
            self.update()

    def leaveEvent(self, ev):
        self.over = None
        self.update()

    def paintEvent(self, ev):
        if self.over and self.over[0] < len(self.text()):
            (x, w), half = self.cell(self.over[0]), self.height() // 2
            p = QPainter(self)
            p.fillRect(QRectF(x, 0 if self.over[1] else half, w, half), QColor(LINE))
            p.end()
        if not self.long():
            return super().paintEvent(ev)
        p, text = QPainter(self), self.text()
        p.setFont(font(self.FULL_PX, mono=True, bold=True))
        lead = len(text) - len(text.lstrip("0."))
        for i, (x, w) in enumerate(self.cells()):
            p.setPen(QColor("#30353e") if i < lead else QColor(AMBER).darker(178) if i >= len(text) - 4 else QColor(AMBER))
            p.drawText(QRectF(x - 20, 0, w + 40, self.height()), Qt.AlignmentFlag.AlignCenter, text[i])
        p.end()


TABS = (("Main", None), ("Int.Rdo", 12), ("Wi-Fi", 0), ("BT", 1), ("ADS-B", 6), ("ATC", 7), ("AIS", 8), ("Satellites", 10), ("GPS", 9), ("Sub-GHz", 4),
        ("Band sweep", 5), ("Finder", 11), ("APRS", 3), ("LoRa", 2))       # the top row, with SignalsPage's tab numbers
TAB_KEYS = {None: "Esc", 12: "`", **{k: f"F{i}" for i, (_, k) in enumerate(TABS[2:], 1)}}


class PictureCorner(QFrame):
    """The picture that is coming in, or came last, over the waterfall. A click or Enter shows it large."""
    WIDE, HIGH = 256, 192
    high = HIGH

    def __init__(self, win):
        super().__init__(win)
        self.win, self.shown, self.shut, self.path, self.freq, self.rows = win, None, None, None, 0, -1
        self.setStyleSheet(f"QFrame {{ background:{RAISED}; border:1px solid {LINE}; border-radius:4px }} QLabel {{ border:0; font-size:12px }}")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        v, top = QVBoxLayout(self), QHBoxLayout()
        v.setContentsMargins(6, 3, 6, 6)
        v.setSpacing(3)
        self.text, self.view = QLabel(), QLabel()
        off = QPushButton("×")
        off.setFixedSize(24, 22)
        off.setStyleSheet("QPushButton { border:0; background:transparent; font-size:17px; padding:0 }")
        off.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        off.setToolTip("Hide this picture. It is still saved")
        off.clicked.connect(self.close_it)
        top.addWidget(self.text, 1)
        top.addWidget(off)
        v.addLayout(top)
        v.addWidget(self.view)
        self.view.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        self.setToolTip("Show it large (Enter)")
        self.hide()

    def take(self, p, path=None):
        if p is self.shut:
            return
        if p is not self.shown:
            self.shown, self.freq, self.rows, self.path = p, self.win.engine.freq, -1, None
        self.path = path or self.path
        if p.rows != self.rows or path:
            self.rows = p.rows
            self.text.setText(f"{p.mode.name}   {'saved' if self.path else f'{p.rows} of {p.mode.height} lines'}   (Enter)")
            self.view.setPixmap(QPixmap.fromImage(dialogs.as_image(p.image(), p.mode.height)).scaled(self.WIDE, self.high, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation))
            self.adjustSize()

    def place(self):
        on = self.win.fall
        high = min(self.HIGH, max(60, on.height() - 48 - (0 if self.win.iss_bar.isHidden() else self.win.iss_bar.height() + 6)))
        if high != self.high:                                   # smaller while there is a message under it
            self.high, self.rows = high, -1
            self.take(self.shown)
        self.move(on.mapTo(self.win, QPoint(on.width() - self.width() - 6, 6)))
        if self.isHidden():
            self.show()
            self.raise_()

    def close_it(self):
        self.shut, self.shown = self.shown, None
        self.hide()

    def enlarge(self):
        dialogs.SoundPictureBox(self.win, lambda: (self.shown, self.path)).exec()

    def mouseReleaseEvent(self, ev):
        if self.shown:
            self.enlarge()


class SearchLine(QLineEdit):
    """Takes the keys only when you ask for it, with a click or /. The system also hands it over when the window opens or comes back, and then
    the shortcuts of the main screen would stop working."""
    ASKED = Qt.FocusReason.MouseFocusReason, Qt.FocusReason.ShortcutFocusReason, Qt.FocusReason.PopupFocusReason

    def __init__(self, win):
        super().__init__()
        self.win = win

    def focusInEvent(self, ev):
        super().focusInEvent(ev)
        if ev.reason() not in self.ASKED:
            QTimer.singleShot(0, self.win.setFocus)


class MainWindow(QMainWindow):
    fm_done = pyqtSignal(object)
    save_settings = staticmethod(lambda: None)      # the start script knows the file
    fm_step = pyqtSignal(int)

    def __init__(self, engine, folder, settings):
        super().__init__()
        self.engine, self.folder, self.settings = engine, folder, settings
        self.view = View()
        self.level = None, None             # what flattens the spectrum of this SDR
        self.chans, self.chans_sorted, self.current, self.near, self.entry = [], [], None, {}, ""
        self.finding, self.ticks, self.walked = False, 0, False
        self.favs, self.on_star, self.before_favs = set(), False, None
        self.heard, self.was_open, self.sig_files = {}, False, None
        self.setup, self.setup_at, self.elsewhere, self.extra = None, "SDR", None, []
        self.done, self.touched, self.mouse, self.dimmed = deque(), time.time(), None, []        # answers from beside(); when you last did something; the screens dimmed since
        self.painted = theme.NAME if theme.NAME != "Night" else "Amber"         # the colours the windows were built with
        self.watch_sky = space.Watch()
        self.alerts = alerts.Alerts(self, self.watch_sky)
        theme.paint(settings.get("fall_colours", ""))
        self.passing = deque()              # answers for show_passing, from another thread
        self.notice, self.notice_ticks = "", 0
        self.setWindowTitle("SpectrumDeck")
        self.setMinimumSize(900, 480)       # fixed, so a busy row of buttons can never push the window past the screen
        self.build()
        self.fm_done.connect(self.fm_finished)
        self.fm_step.connect(lambda n: self.say(f"Searching for FM stations: {n} %"))
        self.reload(settings.get("list"))
        engine.volume = settings.get("volume", 0.6)
        engine.squelch.threshold = settings.get("squelch", 6)
        self.vol.setValue(int(engine.volume * 100))
        self.set_vol(self.vol.value())              # Qt says nothing when it was 0 already
        self.set_sql(engine.squelch.threshold)
        self.restore(settings.get("freq"), settings.get("mode"))
        self.banner = QPushButton(self)             # over both pages, because it matters on either
        self.banner.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.banner.clicked.connect(self.banner.hide)
        self.banner.hide()
        self.told = 0, ""
        self.iss_told = 0
        if settings.pop("iss", True) is False:              # from before there were alerts
            settings.setdefault("alerts", {}).setdefault("iss", 0)
        self.iss, self.iss_off = sats.IssWatch(), 0          # the station's passes, and the pass you clicked away
        self.iss_bar = QFrame(self)
        self.iss_bar.setObjectName("iss")
        self.iss_bar.setStyleSheet(f"#iss {{ background:{RAISED}; border:1px solid {AMBER}; border-radius:4px }} "
                                   f"QPushButton {{ background:transparent; color:{TEXT}; border:0; padding:3px 10px; font-size:14px }} QPushButton:hover {{ color:{AMBER} }}")
        row = QHBoxLayout(self.iss_bar)
        row.setContentsMargins(1, 1, 1, 1)
        row.setSpacing(0)
        self.iss_text, self.iss_x = QPushButton(), QPushButton("×")
        for b, slot, tip in ((self.iss_text, self.sig.show_iss, "Show it in the Satellites tab"),
                             (self.iss_x, self.hide_iss, "Hide this for the rest of the pass. In the Satellites tab, I switches these messages off and on")):
            b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.setToolTip(tip)
            b.clicked.connect(lambda _, f=slot: f())
            row.addWidget(b)
        self.iss_x.setFixedWidth(34)
        self.iss_x.setStyleSheet("QPushButton { font-size:19px; padding:0 }")
        self.iss_bar.hide()
        self.note_bar, self.note_text, self.note_until, self.note_do = QFrame(self), QPushButton(), 0, None
        self.note_bar.setObjectName("iss")
        self.note_bar.setStyleSheet(self.iss_bar.styleSheet())
        row, x = QHBoxLayout(self.note_bar), QPushButton("×")
        row.setContentsMargins(1, 1, 1, 1)
        row.setSpacing(0)
        for b, slot in ((self.note_text, self.open_alert), (x, self.note_bar.hide)):
            b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.clicked.connect(lambda _, f=slot: f())
            row.addWidget(b)
        x.setFixedWidth(34)
        x.setStyleSheet("QPushButton { font-size:19px; padding:0 }")
        self.note_bar.hide()
        self.picture, self.pictures = PictureCorner(self), deque()         # finished ones wait here to be saved
        self.engine.pictures.done = lambda p: self.pictures.append((self.engine.seen[0] if self.engine.seen else 0, self.engine.label, p))
        self.iss_clock = QTimer(self)
        self.iss_clock.timeout.connect(self.show_iss)
        self.iss_clock.start(5000)
        self.drawn = 0
        self.using = engine.source
        engine.audio.mend = settings.get("sound_mend", True)
        self.history, self.taken = history.History(on=settings.get("history", True)), time.time()
        if self.history.on:
            for tab, s in (("APRS", self.sig.aprs), ("LoRa", self.sig.lora)):
                s.restore(self.history.last_ones(tab, s.log.maxlen))
        self.history.tidy()
        engine.wav.about = self.about
        self.guard = power.Guard(lambda: (engine.source, engine.radio_on))
        self.guard.warn = settings.get("battery_warn", 3.4)
        self.guard.meter.dropped = lambda: engine.dropped
        self.guard.meter.logging = bool(settings.get("system_log"))
        self.set_fall_speed()
        self.watch_levels()
        self.guard.start()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.tick)
        self.timer.start(40)
        self.slow = QTimer(self)                    # what only needs a look now and then
        self.slow.timeout.connect(self.now_and_then)
        self.slow.start(15000)
        self.idle = QTimer(self)
        self.idle.timeout.connect(self.rest)
        self.idle.start(500)
        QTimer.singleShot(1500, self.open_with)
        veil(self, theme.NAME == "Night")

    # ---- layout ----
    def build(self):
        self.setStyleSheet(f"""
            QWidget {{ background:{BG}; color:{TEXT}; font-family:{SANS}; font-size:15px }}
            QListWidget {{ background:{PANEL}; border:0; outline:0 }}
            QComboBox, QLineEdit {{ background:{RAISED}; border:1px solid {LINE}; border-radius:4px; padding:5px 8px }}
            QLineEdit:focus, QComboBox:focus {{ border-color:{AMBER} }}
            QComboBox QAbstractItemView {{ background:{RAISED}; selection-background-color:{LINE} }}
            QPushButton {{ background:{RAISED}; border:1px solid {LINE}; border-radius:4px; padding:6px 11px }}
            QPushButton:hover {{ border-color:{DIM} }} QPushButton:pressed {{ background:{LINE} }}
            QPushButton:checked {{ background:{AMBER}; color:#1a1206; border-color:{AMBER} }}
            QPushButton:disabled {{ color:#6d727c }}
            QSlider::groove:horizontal {{ height:6px; background:{RAISED}; border-radius:3px }}
            QSlider::sub-page:horizontal {{ background:{AMBER}; border-radius:3px }}
            QSlider::handle:horizontal {{ width:16px; margin:-6px 0; border-radius:8px; background:{TEXT} }}
            QTableWidget {{ background:{PANEL}; border:0; gridline-color:{LINE} }}
            QTableWidget::item:selected {{ background:{RAISED}; color:{AMBER} }}
            QHeaderView::section {{ background:{BG}; color:{DIM}; border:0; padding:5px 6px }}
            QHeaderView::section:hover {{ color:{TEXT} }}
            QScrollBar:vertical {{ background:{PANEL}; width:10px }}
            QScrollBar::handle:vertical {{ background:{LINE}; min-height:30px; border-radius:5px }}
            QScrollBar:horizontal {{ background:{PANEL}; height:10px }}
            QScrollBar::handle:horizontal {{ background:{LINE}; min-width:30px; border-radius:5px }}
            QScrollBar::add-line, QScrollBar::sub-line {{ height:0; width:0 }}
            QToolTip {{ background:{RAISED}; color:{DIM}; border:1px solid {LINE}; padding:3px 6px; font-family:{SANS}; font-size:14px }}""")
        root = QWidget()
        self.pages = QStackedWidget()
        frame, strip = QWidget(), QHBoxLayout()
        whole = QVBoxLayout(frame)
        whole.setContentsMargins(0, 0, 0, 0)
        whole.setSpacing(0)
        strip.setContentsMargins(8, 6, 8, 2)
        strip.setSpacing(2)
        self.tabs, self.board = {}, devices.board()
        self.order_of_tabs = [k for _, k in TABS if self.board or k != hints.LORA]          # LoRa needs the AIO v2 board's own radio
        for name, k in TABS:
            if k not in self.order_of_tabs:
                continue
            b = self.button(f"{name} ({TAB_KEYS[k]})", lambda k=k: self.go_tab(k))
            b.setCheckable(True)
            b.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)       # about equally wide
            b.setFixedHeight(28)
            b.setStyleSheet("QPushButton { padding:2px 0; font-size:13px }")
            strip.addWidget(b, 100)
            self.tabs[k] = b
        self.tabs[None].setChecked(True)
        whole.addLayout(strip)
        whole.addWidget(self.pages, 1)
        self.setCentralWidget(frame)
        self.pages.addWidget(root)
        page, outer = QVBoxLayout(root), QHBoxLayout()
        page.setContentsMargins(0, 0, 0, 0)
        page.setSpacing(6)
        outer.setSpacing(0)
        page.addLayout(outer, 1)

        left = QVBoxLayout()
        left.setContentsMargins(8, 8, 0, 0)
        left.setSpacing(6)
        self.pick = QComboBox()
        self.pick.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.pick.activated.connect(lambda: self.show_list(self.pick.currentText()))
        self.search = SearchLine(self)
        self.search.setPlaceholderText("Search  ( / )")
        self.search.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)          # so that a click anywhere else leaves the search box
        self.search.textChanged.connect(self.fill)
        self.search.textChanged.connect(lambda: setattr(self, "walked", False))
        self.search.returnPressed.connect(self.search_done)
        self.list = dialogs.paged(QListWidget())
        self.list.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.list.setItemDelegate(ChannelDelegate(self))
        self.list.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.list.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.list.itemClicked.connect(self.clicked)
        for w in (self.pick, self.search):
            left.addWidget(w)
        left.addWidget(self.list, 1)
        lw = QWidget()
        lw.setLayout(left)
        lw.setFixedWidth(312)
        outer.addWidget(lw)

        mid = QVBoxLayout()
        mid.setContentsMargins(8, 6, 8, 0)
        mid.setSpacing(6)
        head = QHBoxLayout()
        self.freq_l = FreqLabel()
        self.freq_l.stepped.connect(lambda hz: self.tune_free(self.engine.freq + hz))
        self.freq_l.swapped.connect(self.swap_digits)
        self.freq_l.full = bool(self.settings.get("hertz"))
        self.freq_l.setFont(font(44, mono=True, bold=True))
        self.freq_l.setStyleSheet(f"FreqLabel {{ font-family:'{MONO}'; font-size:44px; font-weight:bold; color:{AMBER} }}")     # named, or its hint is as big
        self.name_l, self.what_l, self.info_l = QLabel(), QLabel(), QLabel()
        for x in (self.name_l, self.what_l, self.info_l):       # a long name is cut short; it must never widen the window
            x.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.name_size = 20
        self.name_l.setStyleSheet("font-size:20px; font-weight:bold")
        self.what_l.setStyleSheet("font-size:14px")
        self.what_l.setCursor(Qt.CursorShape.PointingHandCursor)
        self.what_l.setToolTip("Click to change the bandwidth (,)")
        self.what_l.mousePressEvent = lambda _: self.open_widths()
        self.info_l.setStyleSheet(f"font-size:14px; color:{DIM}")
        self.info_l.setTextFormat(Qt.TextFormat.RichText)
        self.name_l.setFixedHeight(25)              # the bar keeps its height whatever the size of the name
        self.what_l.setFixedHeight(18)
        self.info_l.setFixedHeight(18)
        self.state_l = QLabel()                     # only an indicator, so it is smaller than the buttons
        self.state_l.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.state_l.setFixedSize(100, 22)
        self.b_fav = self.button("Fav (J)", self.open_favs)
        self.b_fav.setToolTip("Your favourite channels")
        self.b_power = self.button("Radio on (P)", self.toggle_power)
        self.b_rec = self.button("Record (R)", self.toggle_record)
        for b in (self.b_fav, self.b_power, self.b_rec):
            b.setCheckable(True)
            b.setFixedHeight(29)
            b.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)       # all equally wide, whatever they say
        self.b_power.setChecked(True)
        low = "QPushButton { padding:2px 1px }"
        self.b_power.setStyleSheet(low)
        self.b_fav.setStyleSheet(low)
        self.b_rec.CHECKED = "#210806"
        self.b_rec.setStyleSheet(f"{low} QPushButton:checked {{ background:{RED}; color:#210806; border-color:{RED} }}")
        words = QGridLayout()                       # what the channel is, right of the frequency
        words.setHorizontalSpacing(8)
        words.setVerticalSpacing(0)
        self.list_l = QLabel()                      # which list the channel is in
        self.list_l.setStyleSheet(f"font-size:14px; color:{DIM}")
        self.list_l.setTextFormat(Qt.TextFormat.PlainText)
        self.list_l.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.list_l.setFixedSize(0, 22)
        top = QHBoxLayout()
        top.setSpacing(0)
        top.addWidget(self.name_l, 1)
        top.addWidget(self.list_l)
        words.addLayout(top, 0, 0)
        words.addWidget(self.state_l, 0, 1, 1, 2)
        words.addWidget(self.what_l, 1, 0, 1, 2)    # past the start of the state, up to the star
        words.addWidget(self.info_l, 2, 0, 1, 2)
        self.autos, self.noise = (0, [], None), None
        words.setColumnStretch(0, 1)
        self.b_star = self.button("", self.star)
        self.b_star.setCheckable(True)
        self.b_star.setIcon(star_icon())
        self.b_star.setIconSize(QSize(16, 16))
        self.b_star.setFixedSize(30, 32)
        self.b_star.setStyleSheet(f"QPushButton, QPushButton:checked {{ background:transparent; border:0; padding:0 }} QPushButton:hover {{ background:{RAISED} }}")
        self.b_star.setToolTip("Make this frequency a favourite, or stop it being one (*)")
        words.addWidget(self.b_star, 1, 2, 2, 1, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        head.addWidget(self.freq_l)
        head.addSpacing(8)
        head.addLayout(words, 1)
        mid.addLayout(head)
        self.plot, self.fall = SpectrumPlot(self.view, self), Waterfall(self.view)
        for w in (self.plot, self.fall):
            w.tuned.connect(self.click_tune)
            w.panned.connect(self.pan)
        self.plot.widened.connect(self.set_width)
        self.plot.hinted.connect(self.click_hint)
        mid.addWidget(self.plot, 5)
        mid.addWidget(self.fall, 6)
        self.msg = QLabel()
        self.msg.setWordWrap(True)
        self.msg.setStyleSheet(f"background:{RAISED}; border-radius:4px; padding:7px 10px")
        self.msg.hide()
        self.b_sound = self.button("Restart sound (Enter)", self.restart_sound)
        self.b_sound.setToolTip("Start the computer's sound system again. Other programs that play sound stop for a moment")
        self.b_sound.hide()
        self.fixing, self.sound_check = False, 0
        told = QHBoxLayout()
        told.setSpacing(6)
        told.addWidget(self.msg, 1)
        told.addWidget(self.b_sound)
        mid.addLayout(told)

        ctl = QHBoxLayout()
        ctl.setSpacing(6)
        self.b_setup = self.button("Setup (⇧S)", self.open_setup)
        self.b_setup.setToolTip("SDR, alerts, lists, files, logbook, propagation, guides and settings")
        self.b_zoom = self.button("", self.open_spans)
        self.b_zoom.setToolTip("How much of the band the spectrum shows")
        self.b_scan = self.button("Scan (Spc)", self.toggle_scan)
        self.b_scan.setCheckable(True)
        self.b_next = self.button("Next (N)", self.scan_next)
        self.b_skip = self.button("Skip (X)", self.scan_skip)
        self.b_mode = self.button("", self.open_modes)
        self.b_band = self.button("Band (D)", self.open_bands)
        self.b_band.setToolTip("Go to a band. It opens where you left it")
        self.b_width = self.button("", self.open_widths)
        self.b_width.setToolTip("Bandwidth. By mode: the usual one. Auto: fits the signal")
        self.b_gain = self.button("", self.open_gains)
        self.b_type = self.button("MHz (T)", self.type_freq)
        self.b_type.setToolTip("Type a frequency")
        self.b_sql = self.button("", self.open_squelch)
        self.b_sql.setToolTip("How strong a signal must be, in dB, before you hear it. [ and ] lower and raise it")
        self.low = (self.b_setup, self.b_zoom, self.b_scan, self.b_next, self.b_skip, self.b_mode, self.b_band, self.b_width, self.b_gain, self.b_type, self.b_sql)
        for b in self.low:
            b.setFixedWidth(103)                    # all even, and they stay put when the words change
            b.setStyleSheet("QPushButton { padding:6px 2px }")
            ctl.addWidget(b)
        self.b_gain.setToolTip("Gain in dB. Auto: the app sets it")
        self.vol_l, self.vol = self.slider(ctl, 0, 100, self.set_vol)
        self.b_mute = self.mute_button()
        ctl.addWidget(self.b_mute)
        ctl.setContentsMargins(8, 0, 8, 8)
        upper = QHBoxLayout()
        upper.setSpacing(0)
        upper.addLayout(mid, 1)
        self.inst = Instruments(self)
        side = QWidget()                            # three buttons, then the meters
        side.setObjectName("side")
        side.setStyleSheet(f"#side {{ background:{PANEL} }}")
        right, pair = QVBoxLayout(side), QHBoxLayout()
        right.setContentsMargins(0, 0, 0, 0)
        right.setSpacing(0)
        pair.setContentsMargins(8, 6, 8, 2)
        pair.setSpacing(4)
        pair.addWidget(self.b_fav, 1)
        pair.addWidget(self.b_power, 1)
        pair.addWidget(self.b_rec, 1)
        right.addLayout(pair)
        right.addWidget(self.inst, 1)
        upper.addWidget(side)
        outer.addLayout(upper, 1)
        page.addLayout(ctl)                         # the controls run under everything, from edge to edge
        from .signals_ui import SignalsPage
        self.sig = SignalsPage(self)
        self.pages.addWidget(self.sig)

    def button(self, text, slot):
        b = dialogs.KeyButton(text)
        b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        b.clicked.connect(lambda: slot())
        return b

    def mute_button(self):
        """Only a loudspeaker, to leave room for the slider."""
        b = self.button("", self.toggle_mute)
        b.setFixedWidth(38)
        b.setStyleSheet("QPushButton { padding:6px 2px }")
        b.setIcon(speaker_icon())
        b.setIconSize(QSize(18, 18))            # no taller than its neighbours
        b.setCheckable(True)
        b.setToolTip("Silence the speaker (V). Recording carries on")
        return b

    def slider(self, row, lo, hi, slot):
        lab, s = QLabel(), dialogs.JumpSlider(Qt.Orientation.Horizontal)
        lab.setMinimumWidth(80)
        lab.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        s.setRange(lo, hi)
        s.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        s.valueChanged.connect(slot)
        row.addWidget(lab)
        row.addWidget(s, 1)
        return lab, s

    def resizeEvent(self, ev):
        """On a small screen the bottom row gets narrower buttons, still all one size, so the volume slider keeps its room."""
        super().resizeEvent(ev)
        room = self.width() - 16 - 80 - 60 - self.b_mute.width() - 11 * 6
        for b in self.low:
            b.setFixedWidth(max(60, min(103, room // 9)))       # nine of them show at a time

    # ---- lists ----
    def stamp(self):
        """Changes whenever a list file does, so edits made in another program are picked up."""
        out = []
        for p in ch.files(self.folder).values():
            try:
                st = os.stat(p)
                out.append((p, st.st_mtime_ns, st.st_size))
            except OSError:
                pass
        return out

    def watch_files(self):
        now = self.stamp()
        if now != self.sig_files and now == getattr(self, "sig_last", None) and not self.finding:   # settled
            self.reload(self.pick.currentText())
            self.say("Channel lists reloaded.")
        self.sig_last = now

    def reload(self, want=None):
        self.sig_files = self.stamp()
        self.lists, bad = ch.load_dir(self.folder)
        for f, own in self.settings.get("own", {}).items():        # its file has no column for this
            if own.get("skip") is not None:
                for c in (c for v in self.lists.values() for c in v if round(c.freq) == int(f)):
                    c.skip = own["skip"]
        if bad:
            self.say("Channel files: " + "; ".join(bad[:3]) + (f" and {len(bad) - 3} more" if len(bad) > 3 else ""), 250)
        if not self.lists:
            self.say(f"No channel lists yet. Press L to import a CHIRP or CPS file", 500)
        self.favs = {round(c.freq) for c in self.lists.get(ch.FAVS, ())}
        self.pick.clear()
        self.menu = {}                      # each radio list, followed by the radio's own scan lists
        for n, v in self.lists.items():
            self.menu[n] = v
            for g, members in ch.scan_lists(n, v).items():
                self.menu[g if g not in self.menu else f"{g} ({n})"] = members
        mine = [c for n, v in self.lists.items() if n not in self.out() for c in v]
        self.hints = hints.unlisted(mine)
        self.menu.setdefault(hints.LIST, [self.known(h) for h in self.hints])
        spare = {h.freq for h in self.hints}                            # a favourite that is only well known stays in the second row
        self.mine = mine + [c for c in self.lists.get(ch.FAVS, ()) if round(c.freq) not in spare]
        self.pick.addItems(list(self.menu) + ([ALL] if len(self.lists) > 1 else []))       # favourites are copies, so All lists leaves them out
        names = [self.pick.itemText(i) for i in range(self.pick.count())]
        self.show_list(want if want in names else (names[0] if names else ""))

    def out(self):
        """The lists that All lists leaves out: the favourites, which are copies, and the ones you chose."""
        return {ch.FAVS, *self.settings.get("not_in_all", [ch.FAR])}

    def switch_all(self, name):
        now = self.out() - {ch.FAVS}
        self.settings["not_in_all"] = sorted(now - {name} if name in now else now | {name})
        self.reload(self.pick.currentText())

    def own(self, f):
        """What you set for one frequency only: bw, sql and skip."""
        return self.settings.get("own", {}).get(str(round(f)), {})

    def set_own(self, f, **what):
        every = self.settings.setdefault("own", {})
        what = {k: v for k, v in what.items() if v is not None}
        if what:
            every[str(round(f))] = what
        else:
            every.pop(str(round(f)), None)

    def known(self, h):
        """A well-known frequency as a channel. The comment is what makes B open its tab, also from the list you add it to."""
        band = ch.pick_of(h.freq)
        return ch.Channel(h.name, h.freq, h.mode, step=band[7] if band else 12500.0, comment=self.sig.TABS[h.tab] if h.tab is not None else "", source=hints.LIST)

    def tuned_known(self):
        """The well-known frequency that is tuned, or None."""
        return hints.at(hints.KNOWN, self.engine.freq)

    def show_list(self, name):
        self.stop_scan()
        self.pick.setCurrentText(name)
        self.chans = [c for n, v in self.lists.items() if n not in self.out() for c in v] if name == ALL else list(self.menu.get(name, []))
        self.chans_sorted = sorted(self.chans, key=lambda c: c.freq)
        self.plan = ch.plan_windows(self.chans, self.engine.fs)
        self.yours = hints.yours(self.mine, self.chans if name not in (hints.LIST, ch.FAVS) else ())
        self.near = {}
        self.b_fav.setChecked(name == ch.FAVS)
        self.watch_levels()
        self.match()
        self.fill()

    def watch_levels(self):
        """The channels whose strength the radio measures: this list, then the favourites when they give alerts."""
        some = [c for c in self.lists.get(ch.FAVS, ()) if c.mode != "WFM"] if self.alerts.value("fav") else []
        self.extra = some
        self.engine.watch = [(c.freq, ch.MODE_BW[c.mode], {"USB": 1, "LSB": -1}.get(c.mode, 0)) for c in [*self.chans, *some]]

    def fill(self):
        words = self.search.text().lower().split()
        self.list.clear()
        self.items, self.order = {}, []
        by_band = {}
        for i, c in enumerate(self.chans):
            hay = f"{c.name} {c.freq / 1e6:.4f} {c.comment} {c.mode} {c.source}".lower()
            if all(w in hay for w in words) and (c.receivable or c.freq > 2e9 or not self.settings.get("hide_no_rx")):
                by_band.setdefault(ch.band_of(c.freq), []).append(i)
        for b in sorted(by_band):
            self.list.addItem(QListWidgetItem(ch.BANDS[b][0]))
            for i in by_band[b]:
                it = QListWidgetItem(self.chans[i].name)
                it.setData(Qt.ItemDataRole.UserRole, i)
                self.list.addItem(it)
                self.items[i] = it
                self.order.append(i)
        self.reveal()

    def reveal(self):
        if self.current in self.items:
            self.list.scrollToItem(self.items[self.current])

    def match(self):
        """Point `current` at the list entry for the tuned frequency, if there is one."""
        cur = self.current
        if cur is not None and cur < len(self.chans) and abs(self.chans[cur].freq - self.engine.freq) < 1:
            return
        self.current = next((i for i, c in enumerate(self.chans) if abs(c.freq - self.engine.freq) < 1), None)

    def clicked(self, item):
        i = item.data(Qt.ItemDataRole.UserRole)
        if i is not None and self.on_star:
            self.star(self.chans[i])
        elif i is not None:
            self.go(i)

    def star(self, c=None):
        """Make a channel a favourite, or stop it being one. Without a channel: the frequency tuned now."""
        e = self.engine
        self.on_star = False
        if c is None:
            f, mode = round(e.freq), e.mode
            c = self.chan() or next((x for v in self.lists.values() for x in v if abs(x.freq - f) < 1), None)
            if c is None and self.tuned_known():
                c = replace(self.known(self.tuned_known()), freq=f, mode=mode)
            elif c is None:                             # tuned by hand: it has no name yet
                name = dialogs.ask_name(self, f, mode)
                if name is None:
                    return
                band = ch.pick_of(f)
                c = ch.Channel(name, f, mode, step=band[7] if band else 12500.0)
            elif c.mode != mode:
                c = replace(c, mode=mode)               # the way it is being heard now
        try:
            added = ch.toggle_fav(self.folder, c, self.lists.get(ch.FAVS, []))
        except (OSError, ValueError) as x:
            self.say(f"Favourites not changed: {x}")
            return
        at = self.list.verticalScrollBar().value()
        self.reload(self.pick.currentText())
        self.list.verticalScrollBar().setValue(at)
        self.say(f"{c.name} is {'now' if added else 'no longer'} a favourite.")

    def open_favs(self):
        """Show the favourites. A second press goes back to the list from before."""
        now = self.pick.currentText()
        if now == ch.FAVS:
            back = self.before_favs if self.pick.findText(self.before_favs or "") >= 0 else self.pick.itemText(0)
            self.show_list(back)
        elif ch.FAVS in self.menu:
            self.before_favs = now
            self.show_list(ch.FAVS)
        else:
            self.b_fav.setChecked(False)
            self.say("No favourites yet. Click the star beside a channel, or the one under Receiving.", 200)

    def search_done(self):
        self.setFocus()
        if self.order and not (self.walked and self.current in self.order):     # Up and Down have chosen one already
            self.go(self.first())

    def first(self):
        """The first result that this SDR can receive."""
        return next((i for i in self.order if self.chans[i].receivable), self.order[0])

    # ---- tuning ----
    def go(self, i):
        self.stop_scan()
        c = self.chans[i]                           # the selection only moves to a channel that is really tuned
        if not c.receivable and self.sig.tab_for(c) in (0, 1):
            self.sig.open(self.sig.tab_for(c))      # no SDR here for 2.4/5 GHz: show the finder instead
            self.say(f"Seeing the spectrum at {c.freq / 1e6:.0f} MHz needs a HackRF (press O).", 200)
            return
        if not c.receivable:
            self.say(f"{c.name} is outside this SDR's range ({self.reach()}). Press O to choose another.")
            return
        self.current = i
        lo = next((lo for lo, group in self.plan if i in group), None)
        self.engine.tune(c.freq, c.mode, lo=lo, fresh=True)
        self.use_own(c)
        self.reveal()

    def use_own(self, c=None):
        """A channel's own bandwidth and squelch, or the ones of Main again."""
        own = self.own(c.freq) if c else {}
        if own.get("bw"):
            self.set_width(own["bw"])
        old = self.lent
        if own.get("sql") is not None:
            self.lent = self.sql if old is None else old
            self.set_sql(own["sql"], True)
        elif old is not None:
            self.set_sql(old)

    @staticmethod
    def reach():
        return " to ".join(f"{f / 1e6:g} MHz" if f < 2e9 else f"{f / 1e9:g} GHz" for f in ch.RANGE)

    def restore(self, freq, mode):
        if freq and mode in ch.MODES and ch.RANGE[0] <= freq <= ch.RANGE[1]:
            self.engine.tune(freq, mode)
            self.match()
            if self.current is not None:
                self.go(self.current)
        elif any(c.receivable for c in self.chans):
            self.go(next(i for i in self.order if self.chans[i].receivable))

    def tune_free(self, f, mode=None):
        self.stop_scan()
        if not ch.RANGE[0] <= f <= ch.RANGE[1]:
            self.say(f"This SDR covers {self.reach()}.")
            return
        self.engine.tune(f, mode or self.engine.mode)
        if self.lent is not None:
            self.use_own()
        self.current = None
        self.match()
        self.reveal()

    def swap_digits(self):
        """Show the big frequency in MHz, or from gigahertz down to the hertz."""
        self.freq_l.full = self.settings["hertz"] = not self.freq_l.full
        self.freq_l.over = None
        self.freq_l.updateGeometry()
        self.labels(None)

    def type_freq(self):
        dialogs.TuneBox(self).exec()

    def tune_typed(self, text):
        """Tune to a frequency typed in MHz. False if it isn't one this SDR can receive."""
        try:
            f = round(float(text.strip().replace(",", ".")) * 1e6)
        except (ValueError, OverflowError):
            self.say("Type a frequency in MHz, such as 156.8")
            return False
        self.tune_free(f, ch.map_mode("", f))
        return ch.RANGE[0] <= f <= ch.RANGE[1]

    def click_tune(self, f, per_px):
        near = min(self.chans_sorted, key=lambda c: abs(c.freq - f), default=None)
        if near and abs(near.freq - f) < max(5 * per_px, 3000):
            i = next(i for i, c in enumerate(self.chans) if c is near)
            self.stop_scan()
            self.current = i
            self.engine.tune(near.freq, near.mode, fresh=True)
            self.use_own(near)
            self.reveal()
            return
        grid = 100e3 if self.engine.mode == "WFM" else (100 if self.engine.mode in ("DSB", "USB", "LSB") else
                                                        1000 if f < 30e6 else 2500)
        if self.engine.mode == "CW":                # too narrow to hit by hand: take the strongest signal by the mouse
            f, grid = self.plot.strongest(f, max(4 * per_px, 500)), 10
        self.tune_free(round(f / grid) * grid)

    def hint_words(self, h):
        """What a click on it does."""
        if hints.pictures(h):
            return "Stay here, and follow the satellite for its pictures"
        return f"Open the {self.sig.TABS[h.tab]} tab" if h.tab is not None else f"Tune to {h.freq / 1e6:g} MHz"

    def click_hint(self, h):
        """A name on the spectrum. Satellites that send pictures stay on Main, where the pictures arrive."""
        if hints.pictures(h):
            self.follow_sat(h)
        else:
            self.open_hint(h)

    def follow_sat(self, h, chosen=None):
        """Tune to a satellite that sends pictures and wait for its next pass, or for a chosen one of sats.upcoming."""
        self.tune_free(h.freq, h.mode)
        if self.engine.freq != h.freq:                          # outside this SDR's range
            return
        meteor = h.sat in (hints.METEOR3, hints.METEOR4)
        if meteor and not wxsat.there():
            self.say("Weather pictures need SatDump, which isn't installed.", 200)
            return
        if not meteor:
            self.engine.track(0)                                # finds it by itself, once it is strong enough
        if chosen:
            self.passing.append((h.freq, meteor, chosen))
            return
        place = self.sig.place()
        if place is None:
            self.say("Your position isn't known, so neither is the next pass. Set it in the Satellites tab (B).", 200)
            return
        self.say("Working out when it passes over.", 200)

        def work():
            try:
                got = sats.coming([hints.METEOR3, hints.METEOR4] if meteor else [h.sat], tuple(place[:2]), low=15 if meteor else 5)      # a picture needs a clear signal
            except (RuntimeError, ValueError, OSError):
                got = None
            self.passing.append((h.freq, meteor, got))
        threading.Thread(target=work, daemon=True).start()

    def show_passing(self):
        """The answer to follow_sat, unless something else is tuned by now."""
        while self.passing:
            freq, meteor, v = self.passing.popleft()
            if self.engine.freq != freq:
                continue
            if v is None:
                self.say("Its next pass isn't known. Open the Satellites tab (B) with internet, to update the orbits.", 250)
            elif meteor:
                self.notice_ticks = 0
                self.engine.wx.start(v["name"], freq, None if v["up"] else v["rise"], v["set"], v["north"])
            elif v["up"]:
                self.engine.track(-freq * v["rate"] / sats.LIGHT)
                self.say(f"Following {v['name']}. It sets at {sats.day(v['set'])}.", 250)
            else:
                self.say(f"{v['name']} rises at {sats.day(v['rise'])}, up to {v['high']:.0f}°. Stay on this frequency to follow it.", 400)

    def open_hint(self, h):
        """Tune to a known frequency, and open the tab that suits it."""
        self.tune_free(h.freq, h.mode)
        if h.tab is None or self.lacks(h.tab):
            return
        if h.tab == hints.ADSB:
            self.sig.texting = h.freq < 200e6
        self.sig.open(h.tab)
        if h.sat:
            self.sig.show_sat(h.sat)

    def pan(self, delta):
        """Drag the spectrum sideways. Zoomed in, the view follows the tuned frequency, so that moves instead."""
        self.stop_scan()
        if self.view.span and self.view.span < self.engine.fs:
            self.tune_free(round((self.engine.freq + delta) / 100) * 100)
            return
        self.engine.pan(delta)
        self.current = None
        self.match()

    def expected_tone(self):
        return self.chans[self.current].tone if self.current is not None and self.current < len(self.chans) else ""

    def move(self, d):
        if not self.order:
            return
        ready = [k for k, i in enumerate(self.order) if self.chans[i].receivable]
        if not ready:
            self.say(f"This SDR can't receive anything in this list. It covers {self.reach()}. Press O to choose another.")
            return
        if self.current in self.order:
            at = self.order.index(self.current)
            to = next((k for k in (ready if d > 0 else ready[::-1]) if (k - at) * d > 0), ready[0 if d > 0 else -1])
            missed = (to - at) * d % len(self.order) - 1
            if missed:
                self.say(f"Skipped {missed} channel{'s' if missed > 1 else ''} this SDR can't receive. It covers {self.reach()}. Press H to hide them.")
        else:
            to = min(ready, key=lambda k: abs(self.chans[self.order[k]].freq - self.engine.freq))
        self.go(self.order[to])

    def toggle_hidden(self):
        hide = self.settings["hide_no_rx"] = not self.settings.get("hide_no_rx")
        self.fill()
        self.say("Channels this SDR can't receive are hidden. Press H to show them." if hide else "Showing every channel. Press H to hide the ones this SDR can't receive.")

    def nudge(self, d):
        band = ch.pick_of(self.engine.freq)
        step = 100e3 if self.engine.mode == "WFM" else (
            self.chans[self.current].step if self.current is not None else band[7] if band else (9e3 if self.engine.freq < 1.8e6 else 5e3 if self.engine.freq < 30e6 else 12500))
        if self.engine.mode in ("DSB", "USB", "LSB", "CW"):
            step = 100
        self.tune_free(self.engine.freq + d * step)

    # ---- controls ----
    def choices(self, items=()):
        """A menu to pick from. items: (words, words at the right, is it the one now, what picking it does)."""
        m = QMenu(self)
        m.setStyleSheet(f"QMenu {{ background:{PANEL}; border:1px solid {LINE} }} QMenu::item {{ padding:3px 18px 3px 26px }} "
                        f"QMenu::item:selected {{ background:{LINE} }} QMenu::item:disabled {{ color:{DIM} }}")
        for words, right, now, do in items:
            a = m.addAction(f"{words}\t{right}" if right else words)
            a.setCheckable(True)
            a.setChecked(now)
            a.triggered.connect(lambda _, do=do: do())
        return m

    @staticmethod
    def pop(button, m):
        """Show a menu just above its button."""
        m.exec(button.mapToGlobal(QPoint(0, -m.sizeHint().height() - 4)))
        m.deleteLater()

    def mode_menu(self):
        return self.choices([(m, f"{ch.width_words(ch.MODE_BW[m])}, {ch.MODE_USE[m]}", m == self.engine.mode, lambda m=m: self.set_mode(m)) for m in ch.MODES])

    def open_modes(self):
        self.pop(self.b_mode, self.mode_menu())

    def width_menu(self):
        """The usual width, one that follows the signal, or the ones this mode can have and the one you dragged to."""
        e = self.engine
        now, usual = e.width, ch.MODE_BW[e.mode]
        own = {now} if now not in (None, "auto") else set()
        return self.choices([("By mode", f"{ch.width_words(usual)} for {e.mode}", now is None, lambda: self.set_width(None)),
                             ("Auto", "fits the signal", now == "auto", lambda: self.set_width("auto")),
                             *((ch.width_words(hz), "", hz == now, lambda hz=hz: self.set_width(hz))
                               for hz in sorted({*ch.WIDTHS[e.mode], *own} - {usual}, reverse=True))])

    def open_widths(self):
        if not self.engine.scan:
            self.pop(self.b_width, self.width_menu())

    def set_width(self, to):
        """None: by mode. "auto": as wide as the signal. Or Hz."""
        if to not in (None, "auto"):
            to = ch.width_for(self.engine.mode, to)
            to = None if to == ch.MODE_BW[self.engine.mode] else to
        self.engine.set_width(to)
        self.labels(None)

    def set_mode(self, m):
        self.stop_scan()
        self.engine.tune(self.engine.freq, m, lo=self.engine.lo)

    def note_band(self):
        """Remember where each band was left."""
        e = self.engine
        band = ch.pick_of(e.freq)
        if band and not e.scan and self.pages.currentIndex() == 0:
            self.settings.setdefault("bands", {})[band[1]] = [e.freq, e.mode]

    def band_menu(self):
        m, group, now = self.choices(), "", ch.pick_of(self.engine.freq)
        for p in ch.PICKS:
            if p[0] != group:
                group = p[0]
                m.addAction(group).setEnabled(False)
            a = m.addAction(f"{p[2]}\t{p[3]:g} to {p[4]:g} MHz".replace("477.413", "477.41"))
            a.setCheckable(True)
            a.setChecked(p is now)
            a.setEnabled(ch.RANGE[0] <= p[3] * 1e6 and p[4] * 1e6 <= ch.RANGE[1])
            a.triggered.connect(lambda _, p=p: self.go_band(p))
        return m

    def open_bands(self):
        self.pop(self.b_band, self.band_menu())

    def go_band(self, p):
        self.stop_scan()
        self.note_band()
        f, mode = self.settings.get("bands", {}).get(p[1], (0, ""))
        if not (p[3] * 1e6 <= f <= p[4] * 1e6 and mode in ch.MODES):
            f, mode = round(p[5] * 1e6), p[6]
        self.tune_free(f, mode)

    def span_menu(self):
        """Everything the SDR sees at each of its rates, then closer looks."""
        e, v = self.engine, self.view
        return self.choices([*((f"{r / 1e6:g} MHz", "", v.span is None and e.fs == r, lambda r=r: self.set_span(None, r)) for r in sorted(e.dev.rates, reverse=True)),
                             *((f"{n / 1e3:g} kHz", "", v.span == n, lambda n=n: self.set_span(n)) for n in SPANS if n)])

    def set_span(self, n, rate=None):
        self.view.span = n
        if rate and rate != self.engine.fs:
            self.set_rate(rate)

    def open_spans(self):
        if not self.engine.scan:                    # a scan picks its own
            self.pop(self.b_zoom, self.span_menu())

    def peak_menu(self):
        """How fast the peak trace falls, on every spectrum."""
        m = self.choices()
        m.addAction("Peak trace").setEnabled(False)
        for key, (_, words, right) in PEAKS.items():
            a = m.addAction(f"{words}\t{right}")
            a.setCheckable(True)
            a.setChecked(key == self.plot.falls())
            a.triggered.connect(lambda _, key=key: self.set_peaks(key))
        return m

    def set_peaks(self, key):
        self.settings["peaks"] = key
        for p in (self.plot, self.sig.plot):
            if p.avg is not None:
                p.peak = p.avg.copy()               # start again from what is there now
            p.update()

    def open_peaks(self, plot=None):
        plot = plot if isinstance(plot, QWidget) else self.sig.plot if self.pages.currentIndex() else self.plot
        m = self.peak_menu()
        m.exec(plot.mapToGlobal(QPoint(50, 20)))
        m.deleteLater()

    def next_rate(self):
        self.stop_scan()
        if len(self.engine.dev.rates) < 2:
            self.say("This SDR always shows 2.4 MHz.")
            return
        self.set_rate(2400000 if self.engine.fs == 1200000 else 1200000)

    def set_rate(self, fs):
        self.engine.set_rate(fs)
        self.plan = ch.plan_windows(self.chans, self.engine.fs)
        self.engine.tune(self.engine.freq, self.engine.mode)
        self.plot.reset()

    def gain_menu(self):
        """Auto, then the SDR's own steps. When it has many, evenly spread ones and the one in use."""
        e, g = self.engine, self.engine.dev.gains
        auto = e.gain_mode == "auto"
        some = {g[round(i * (len(g) - 1) / (GAINS - 1))] for i in range(GAINS)} if len(g) > GAINS else set(g)
        if not auto and e.gain in g:
            some.add(e.gain)
        return self.choices([("Auto", "the app sets it", auto, lambda: e.set_gain("auto")),
                          *((f"{x / 10:g} dB", "least" if x == g[0] else "most" if x == g[-1] else "", not auto and x == e.gain,
                             lambda x=x: e.set_gain("manual", x)) for x in sorted(some))])

    def open_gains(self):
        if self.engine.dev.hf:
            self.say("The internal SDR has no gain control below 24 MHz.")
        else:
            self.pop(self.b_gain, self.gain_menu())

    lent = None                             # Main's own squelch, while a channel uses another

    def set_sql(self, v, lent=False):
        if not lent:
            self.lent = None
        self.sql = int(min(max(v, 0), 30))
        self.engine.squelch.threshold = float(self.sql)
        self.b_sql.setText(f"Squelch {self.sql} (;)" if self.sql else "Squelch off (;)")

    def squelch_menu(self):
        return self.choices([(f"{v} dB" if v else "Off", {0: "always open", 6: "usual"}.get(v, ""), v == self.sql, lambda v=v: self.set_sql(v))
                             for v in sorted({0, 3, 4, 5, 6, 7, 8, 10, 12, 15, 20, 25, 30, self.sql})])

    def open_squelch(self):
        self.pop(self.b_sql, self.squelch_menu())

    def set_vol(self, v):
        self.engine.volume = v / 100
        self.vol_l.setText(f"Volume {v}")
        if hasattr(self, "sig"):
            self.sig.vol.setValue(v)
            self.sig.vol_l.setText(f"Volume {v}")
        self.set_mute(False)

    def toggle_mute(self):
        self.set_mute(not self.engine.quiet)

    def set_mute(self, on):
        self.engine.quiet = self.engine.audio.muted = on
        if hasattr(self, "b_mute"):         # the volume is set once before the button exists
            self.b_mute.setChecked(on)
        if hasattr(self, "sig"):
            self.sig.b_mute.setChecked(on)

    def toggle_scan(self):
        if self.engine.scan:
            self.stop_scan()
            return
        usable = [i for i, c in enumerate(self.chans) if c.receivable and not c.skip]
        if len(usable) < 2:
            self.b_scan.setChecked(False)
            self.say("Pick a list with at least two channels to scan.")
            return
        if not self.engine.radio_on:
            self.b_scan.setChecked(False)
            self.say("The radio is off. Press P to turn it on.")
            return
        if self.lent is not None:
            self.use_own()
        self.engine.start_scan(self.plan, self.chans)

    def stop_scan(self):
        self.engine.stop_scan()
        self.b_scan.setChecked(False)

    def scan_next(self):
        self.engine.scan_next()

    def scan_skip(self):
        self.engine.scan_skip()

    def chan(self):
        return self.chans[self.current] if self.current is not None and self.current < len(self.chans) else None

    def save_channel(self):
        e = self.engine
        self.stop_scan()
        c, h = self.chan(), self.tuned_known()
        known = self.known(h) if h and (not c or c.source == hints.LIST) else None
        dialogs.ChannelBox(self, replace(known, freq=e.freq, mode=e.mode) if known else ch.Channel(c.name if c else "", e.freq, e.mode), False).exec()

    def edit_channel(self):
        self.stop_scan()
        c = self.chan()
        if c and c.path:
            self.open_setup("Lists", "Edit")
        elif c:                                     # a well-known one: it can only be added to a list
            self.save_channel()
        else:
            self.say("This frequency is not in the list. Press S to save it.")

    def open_setup(self, page=None, part=None):
        """The Setup window, on a page, or where you last were."""
        from .setup import SetupBox
        if self.setup:
            self.setup.show_page(page or self.setup_at, part)
            return
        if page == "Lists":
            self.stop_scan()
        self.setup = SetupBox(self, page or self.setup_at, part, bool(page))
        try:
            self.setup.exec()
        finally:
            box, self.setup = self.setup, None
            self.setup_at, self.touched = box.side.now, time.time()
            box.deleteLater()

    def open_lists(self):
        self.open_setup("Lists", "Channels")

    def open_recordings(self):
        self.open_setup("Files")

    def open_source(self):
        self.open_setup("SDR")

    def open_signals(self):
        self.stop_scan()
        tab, h = self.sig.tab_for(self.chan()), self.tuned_known()
        if h and h.tab is not None and tab in (None, h.tab):
            self.open_hint(h)
        elif not self.lacks(tab):
            self.sig.open(tab)

    def lacks(self, tab):
        """Say so when a tab needs something this computer doesn't have."""
        if tab in (None, *self.order_of_tabs):
            return False
        text = "The LoRa tab needs the HackerGadgets AIO v2 board, which this computer doesn't have."
        self.sig.tell(text) if self.pages.currentIndex() else self.say(text, 200)
        return True

    def step_tab(self, by):
        """The tab to the left or right of this one, round and round."""
        order = self.order_of_tabs
        self.go_tab(order[(order.index(self.sig.tab if self.pages.currentIndex() else None) + by) % len(order)])

    def go_tab(self, tab):
        """A button of the top row. None is the main screen."""
        if self.lacks(tab):
            return
        if tab is None or self.finding:
            self.sig.close_page()
        elif self.pages.currentIndex():
            if tab != self.sig.tab:
                self.sig.select(tab)
        else:
            self.stop_scan()
            self.sig.open(tab, False)
        self.mark_tab()

    def mark_tab(self):
        now_on = self.sig.tab if self.pages.currentIndex() else None
        for k, b in self.tabs.items():
            b.setChecked(k == now_on)

    def change_source(self, key):
        """Switch SDR. Channels out of the new one's reach go grey."""
        e = self.engine
        self.stop_scan()
        e.set_source(key)
        self.took_source()

    def took_source(self):
        """Another SDR is in use: you chose it, or the engine found it."""
        e = self.engine
        key = self.using = e.source
        ch.RANGE[:] = [e.dev.lo_hz, e.dev.hi_hz] if key != "internal" else [100e3, 1766e6]
        self.plan = ch.plan_windows(self.chans, e.fs)
        self.plot.reset()
        self.settings["source"] = key
        self.fill()
        self.say(f"Receiving with {'the internal SDR' if key == 'internal' else e.dev.name}.")

    def show_iss(self):
        """A small line while the space station is about to pass over, or does."""
        lead = self.alerts.value("iss")
        self.iss.SOON = lead * 60
        say = self.iss.look(self.sig.shown_place()) if lead else None
        if say and say[0] != self.iss_told:
            self.iss_told = say[0]
            self.alerts.log.add("iss", say[1])
        if not say or say[0] == self.iss_off:
            self.iss_bar.hide()
            return
        self.iss_text.setText(say[1])
        self.iss_bar.adjustSize()
        self.iss_bar.move(self.iss_place(self.iss_bar.width()))
        if self.iss_bar.isHidden():
            self.iss_bar.show()
            self.lift(self.iss_bar)
        if self.banner.isVisible():                     # a battery warning goes on top
            self.lift(self.banner)

    def show_picture(self):
        """A picture coming in as sound, small, in the corner of the waterfall. Whole ones are saved."""
        self.show_passing()
        e, view = self.engine, self.picture
        while self.pictures:
            freq, name, p = self.pictures.popleft()
            path = record.picture_file(name if name != "Manual" else "Picture", freq, p.mode.name)
            try:
                ok = dialogs.as_image(p.image()).save(path)
            except OSError:
                ok = False
            self.say("Picture saved. It is in Files (C)." if ok else "The picture couldn't be saved. Is the disk full?")
            view.take(p, path if ok else None)
        while e.wx.made:
            path, title = e.wx.made.pop(0)
            view.take(dialogs.Saved(path, title), path)
            self.say("Weather pictures saved. They are in Files (C).")
        now = e.pictures.now
        if now and now is not view.shut and now.n >= 3 and now.quality > 0.3:
            view.take(now)
        if view.shown and (self.pages.currentIndex() or view.freq != e.freq):
            view.hide()
            if view.freq != e.freq:
                view.shown = None
        elif view.shown:
            view.place()

    def iss_place(self, wide):
        """In the middle, just above the buttons at the bottom: on Main in the waterfall, elsewhere over the end of the table."""
        on = self.sig.holder if self.pages.currentIndex() else self.fall
        at = on.mapTo(self, QPoint(on.width() // 2, on.height() - self.iss_bar.height() - 6))
        return QPoint(max(8, (at.x() if on is self.fall else self.width() // 2) - wide // 2), at.y())

    def hide_iss(self):
        say = self.iss.look(self.iss.place)
        self.iss_off = say[0] if say else 0
        self.iss_bar.hide()

    def switch_iss(self):
        on = not self.alerts.value("iss")
        self.alerts.put("iss", 10 if on else 0)
        self.sig.tell(f"Messages about the ISS passing over are {'on' if on else 'off'}. Press I to change that.", 6)
        self.show_iss()

    def protect(self):
        """Show what the power guard says, and switch the radio off when it has to."""
        level, text = self.guard.level, self.guard.text
        about = level, text.split("(")[0].split(":")[0]     # the same warning with new numbers isn't news
        if level == 2 and self.engine.radio_on:
            self.toggle_power()
            text = "Radio switched off. " + text
        elif level == 2:
            text = self.banner.text().split("   ")[0] if about == self.told else text
        if about == self.told:
            return
        self.told = about
        self.banner.setVisible(level > 0)
        if level:
            self.banner.setText(f"{text}   (click to hide)")
            self.banner.setStyleSheet(f"QPushButton {{ background:{'#c8372d' if level == 2 else AMBER}; color:{'#ffffff' if level == 2 else '#15171b'}; font-weight:bold; border:0 }}")
            self.banner.setGeometry(0, self.pages.y(), self.width(), 40)       # below the tabs, so they still work
            self.lift(self.banner)
            if text != self.warned:
                self.warned = text
                self.alerts.log.add("battery", text)

    warned = ""

    def toggle_power(self):
        on = not self.engine.radio_on
        self.stop_scan()
        if not on:
            self.stop_records()
            self.inst.fr, self.near = None, {}
            self.plot.reset()
            for w in (self.inst, self.plot, self.list.viewport()):
                w.update()
        self.engine.power(on)

    def toggle_record(self):
        w = self.engine.wav
        if w.on:
            files = w.stop()
            self.say(f"Saved {len(files)} recording{'s' * (len(files) != 1)}. Press C to see them."
                     if files else "Nothing was recorded: no signal opened the squelch.", 200)
        elif self.sig.no_recording():
            self.b_rec.setChecked(False)
        elif self.engine.radio_on or self.engine.away:
            w.start()

    def about(self, f):
        """Your comments on a frequency, for a recording: from the ATC tab and the Band sweep tab."""
        return ". ".join(dict.fromkeys(x for x in (self.history.comment("ATC", f"{f / 1e6:.3f}"),
                                                   self.history.comment("Band sweep", history.sweep_key(f))) if x))

    def toggle_raw(self):
        q, e = self.engine.iq, self.engine
        if q.on:
            self.say(f"Saved {os.path.basename(q.stop())}. Press C to see it.", 200)
        elif e.radio_on:
            c = self.chan()
            who, f = self.sig.whose() if self.pages.currentIndex() and self.sig.row_key is not None else None, e.freq
            q.start(c.name if c else "signal", f, e.dev.name, lambda: self.history.comment(*who[:2]) if who else self.about(f))

    def stop_records(self):
        if self.engine.wav.on:
            self.toggle_record()
        if self.engine.iq.on:
            self.toggle_raw()

    def note_heard(self, fr):
        """Keep count of what has been received since the app started."""
        e, c = self.engine, self.chan()
        live = bool(fr["open"]) and c is not None and fr["freq"] == c.freq and not (e.scan and e.scan["i"] is None)
        if live and c.mode == "WFM":
            live = fr["snr"] > 3
        key = c.freq if c else None
        if live:
            h = self.heard.setdefault(key, {"name": c.name, "mode": c.mode, "list": self.pick.currentText(), "first": time.time(), "n": 0, "best": 0.0, "t": 0, "on": 0.0, "sum": 0.0, "frames": 0})
            if self.was_open != key:
                h["n"] += 1
            t = time.time()
            h["on"] += min(1.0, t - h["t"]) if self.was_open == key else 0
            h["t"], h["best"], h["sum"], h["frames"] = t, max(h["best"], fr["snr"]), h["sum"] + fr["snr"], h["frames"] + 1
        self.was_open = key if live else False

    def watch_favs(self, fr):
        """Alerts for favourites: only the ones on the screen, or that a scan comes by."""
        a, b = self.view.range()
        n, scan = len(self.chans), bool(self.engine.scan)
        seen = {}
        for i, snr in fr["near"].items():
            c = self.extra[i - n] if n <= i < n + len(self.extra) else None
            if c and (scan or a <= c.freq <= b):
                seen[c.freq, c.name] = snr
        for kind, text, f in self.alerts.favourites(seen, self.engine.squelch.threshold or 6, fr["freq"], time.time()):
            self.alert(kind, text, f)

    def remember(self, all_of_it=False):
        """Pass what every tab has heard on to the history."""
        self.taken = time.time()
        self.note_band()
        now = [(f, h["name"], h["first"], h["t"], h["best"], {"Mode": h["mode"], "List": h["list"], "Heard for": f"{h['on']:.0f} s this session"})
               for f, h in self.heard.items() if f]
        self.history.take(self.sig.sources(), now, all_of_it)

    def channel_words(self):
        """(mode and band, note) for the lines beside the frequency."""
        e, c = self.engine, self.chan()
        what = [f"{e.mode}, {ch.width_words(e.bw)}" + ("" if self.freq_l.full else " wide"), ch.BANDS[ch.band_of(e.freq)][0]]
        if not c:
            h = self.tuned_known()
            return "   ".join(what), "Not in this list" + (f". Press B for the {self.sig.TABS[h.tab]} tab" if h and h.tab is not None else "") if h else "Not in this list"
        what.append(f"{c.step / 1e3:g} kHz steps")
        return "   ".join(what), c.comment if c.comment != (ch.title(c.path) if c.path else c.source) else ""

    def auto_words(self, fr):
        """[(what, value)] the app has chosen or measured for this channel, the most useful first. The buttons show the rest."""
        e = self.engine
        if not e.radio_on:
            return []
        own, out = self.own(e.freq), []
        out.append(("Input", "HF, no gain") if e.dev.hf else ("Auto gain" if e.gain_mode == "auto" else "Gain", f"{e.gain / 10:.1f} dB"))
        if e.follow:
            out.append(("Drift", f"{e.shift / 1e3:+.1f} kHz"))
        if e.bias:
            out.append(("Antenna power", "on"))
        if own.get("sql") is not None:
            out.append(("Own squelch", f"{own['sql']} dB" if own["sql"] else "off"))
        if e.width == "auto":
            out.append(("Width", "fits the signal"))
        if fr:
            self.noise = fr["floor"] if self.noise is None or abs(fr["floor"] - self.noise) > 6 else self.noise + (fr["floor"] - self.noise) * 0.3
        if self.noise is not None:                      # the last reading stays while there is no newer one, so that the words keep still
            out.append(("Noise", f"{self.noise:.0f} dBFS"))
        if e.mode == "WFM":
            out += [("Squelch", "not used"), ("De-emphasis", f"{e.deemph_us:g} µs")]
        elif e.mode in ("NFM", "FM"):
            out.append(("Voice filter", "0.3 to 3.2 kHz"))
        if e.ppm:
            out.append(("Correction", f"{e.ppm:+g} ppm"))
        return out

    def show_autos(self, fr, more):
        """The third line: the note, then what the app does by itself, as many as fit whole."""
        e = self.engine
        key = e.freq, e.mode, e.gain, e.gain_mode, e.radio_on, e.bias, e.width, self.noise is None and fr is None
        if time.time() - self.autos[0] > 1 or self.autos[2] != key:             # once a second is easy to read
            self.autos = time.time(), self.auto_words(fr), key
        m, room, gap = self.info_l.fontMetrics(), max(40, self.info_l.width()), 14
        first = sum(m.horizontalAdvance(f"{a} {b}") for a, b in self.autos[1][:1])
        more = m.elidedText(more, Qt.TextElideMode.ElideRight, room - (first + gap if first else 0))        # the first one always has its place
        shown, used = [html.escape(more)] if more else [], m.horizontalAdvance(more)
        for what, value in self.autos[1]:
            used += m.horizontalAdvance(f"{what} {value}") + (gap if shown else 0)
            if used > room:
                break
            shown.append(f"{what} <span style='color:{TEXT}'>{value}</span>")
        self.info_l.setText("&nbsp;&nbsp; ".join(shown))

    def from_space(self):
        """The tuned frequency is a satellite's."""
        h = self.tuned_known()
        return h is not None and h.sat is not None

    def weather_words(self, f):
        """(words, colour): what the weather here does to this frequency."""
        air = self.alerts.air_here()
        if not air:
            return "Not known" if self.sig.place() else "Needs your position", DIM
        words, how = space.for_channel(air, f / 1e6, self.from_space() or 137e6 <= f < 138e6, self.watch_sky.sun)
        return words, {1: GREEN, 0: TEXT, -1: RED}[how]

    def channel_facts(self):
        """(title, [(label, value or (value, colour))]) for the info box: what isn't already beside the frequency."""
        from .learn import best_antenna
        e, c = self.engine, self.chan()
        f = e.freq
        rows = [("Weather now", self.weather_words(f)), ("Best antenna", (best_antenna(f / 1e6, self.from_space()), AMBER)),
                *([("Following", f"{e.shift / 1e3:+.1f} kHz of drift")] if e.follow else [])]
        h = self.heard.get(f)
        if h:
            ago = int(time.time() - h["t"])
            on = int(h["on"])
            rows += [("Last heard", "now" if ago < 2 else f"{ago} s ago" if ago < 90 else f"{ago // 60} min ago"),
                     ("Heard", ("once" if h["n"] == 1 else f"{h['n']} times") + f", {on // 3600}:{on // 60 % 60:02d}:{on % 60:02d} in all"),
                     ("Signal", f"{h['sum'] / h['frames']:.0f} dB average, {h['best']:.0f} best")]
        else:
            k = self.history.known("Main", f"{f / 1e6:.4f}")
            rows.append(("Last heard", history.date(k[1]) if k else "never"))
        if c:
            rows += [(k, v) for k, v in (("Radio scan list", c.group), ("Access tone", c.access), ("Receive tone", c.tone),
                                         ("Radio transmits", f"{c.tx / 1e6:.4f} ({(c.tx - c.freq) / 1e6:+.3f})" if c.tx else "")) if v]
        wave = 299.792458e6 / f
        rows += [("Wavelength", f"{wave:.2f} m" if wave < 100 else f"{wave:.0f} m"),
                 ("SDR", e.dev.name if e.source != "internal" else "HackerGadgets AIO v2"),
                 ("SDR sees", f"{(e.lo - e.fs / 2) / 1e6:.2f} to {(e.lo + e.fs / 2) / 1e6:.2f} MHz"), ("Lost blocks", str(e.dropped))]
        return "Reception", rows

    def start_fm(self):
        if self.finding:
            return
        if not self.engine.radio_on:
            self.say("The radio is off. Press P to turn it on.")
            return
        self.stop_scan()
        self.finding = True
        back = (self.engine.freq, self.engine.mode, self.engine.volume)
        self.engine.volume = 0

        def work():
            try:
                found = find_fm(self.engine, self.fm_step.emit)
            except RuntimeError as e:
                found = str(e)
            self.engine.volume = back[2]
            self.engine.tune(back[0], back[1])
            self.fm_done.emit(found)
        threading.Thread(target=work, daemon=True).start()

    def fm_finished(self, found):
        self.finding = False
        if isinstance(found, str):
            self.say(f"FM search failed: {found}.")
        elif not found:
            self.say("No FM stations stood clear of the noise. Check the antenna on the SDR port.")
        else:
            ch.write_csv(os.path.join(self.folder, "15 FM stations here.csv"), found)
            self.reload("FM stations here")
            self.say(f"Found {len(found)} FM stations.")

    def help(self):
        self.open_setup("Keys")

    # ---- alerts, and what the app does by itself ----
    def alert(self, kind, text, do=None):
        """A message over the app, whichever tab is open. do: what a click on it opens."""
        self.alerts.log.add(kind, text)
        stay = self.settings.get("alert_stay", 30)
        self.note_until, self.note_do = time.time() + stay if stay else 0, do
        self.note_text.setText(text)
        self.note_bar.adjustSize()
        self.note_bar.resize(min(self.note_bar.width(), self.width() - 40), self.note_bar.height())
        self.note_bar.move((self.width() - self.note_bar.width()) // 2, self.height() - 104)     # over the waterfall or the end of a table, clear of the ISS line
        self.note_bar.show()
        self.lift(self.note_bar)
        if self.settings.get("alert_beep") and not self.engine.quiet:
            self.beep()

    def lift(self, w):
        """To the front, but for the Night theme, which goes over everything."""
        w.raise_()
        veil(self, theme.NAME == "Night")

    def beep(self):
        path = os.path.join(os.path.dirname(power.LOG), "beep.wav")
        try:
            if not os.path.exists(path):
                import wave
                t = np.arange(int(48000 * 0.34)) / 48000
                sound = np.sin(2 * np.pi * np.where(t < 0.17, 880, 1174) * t) * np.minimum(1, np.minimum(t, 0.34 - t) * 60) * 9000
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with wave.open(path, "wb") as f:
                    f.setnchannels(1)
                    f.setsampwidth(2)
                    f.setframerate(48000)
                    f.writeframes(sound.astype("<i2").tobytes())
        except OSError:
            return
        dialogs.start("pw-play", path) or dialogs.start("paplay", path)

    def open_alert(self):
        do = self.note_do
        self.note_bar.hide()
        if isinstance(do, float):
            c = next((c for c in self.lists.get(ch.FAVS, ()) if c.freq == do), None)
            self.go_tab(None)
            self.tune_free(do, c.mode if c else None)
        elif do == "passes":
            self.go_tab(10)
        elif do in ("ADS-B", "AIS"):
            self.go_tab(6 if do == "ADS-B" else 8)
        elif do in ("Propagation", "Weather"):
            self.open_setup("Propagation", "Now" if do == "Propagation" else do)

    def now_and_then(self):
        """Every 15 seconds: alerts, and backups and old files when they are due."""
        for kind, text, do in self.alerts.look():
            self.alert(kind, text, do)
        if backup.due(self.settings) and not self.engine.wav.on and not self.engine.iq.on and not self.engine.wx.on:
            self.back_up(True)
        day = history.day(time.time())
        if getattr(self, "tidied", "") != day:
            self.tidied = day
            self.tidy_raw()
        if self.settings.get("check_new") and time.time() - self.settings.get("checked_new", 0) > self.settings["check_new"] * 86400:
            from .setup import newest
            self.settings["checked_new"] = time.time()
            self.beside(newest, lambda words: self.say(words, 300) if " is out" in words else None)

    def tidy_raw(self):
        """Delete the raw signals that are older than you want to keep them."""
        for p in record.old_raw(self.settings.get("raw_days", 0)):
            for x in record.parts(p):
                try:
                    os.remove(x)
                except OSError:
                    pass

    def beside(self, work, then):
        """Do something slow on another thread, and hand what it gives to `then` on this one."""
        threading.Thread(target=lambda: self.done.append((then, work())), daemon=True).start()

    making = False

    def back_up(self, auto=False, done=None):
        """Make a backup beside the app. done gets what to tell. False when one is being made already."""
        if self.making:
            return False
        self.making = True
        s = self.settings
        if auto:
            s["backup_last"] = time.time()              # also when it fails, so that it doesn't try all the time
        self.keep_settings()
        frozen, extra, to, keep = dict(s), tuple(s.get("backup_also", ["history"])), backup.folder(s), s.get("backup_keep", 5)

        def work():
            try:
                path = backup.make(self.folder, frozen, self.history.path, to, extra, auto)
                if auto:
                    backup.tidy(to, keep)
                return f"Backed up to {path}"
            except (OSError, ValueError, history.sqlite3.Error) as e:
                return f"The backup wasn't made: {getattr(e, 'strerror', None) or e}"

        def told(words):
            self.making = False
            if done:
                done(words)
            elif "wasn't" in words:
                self.say(words, 300)
        self.beside(work, told)
        return True

    def put_back(self, path, done):
        """Save everything as it is now, then put a backup back."""
        def go(words):
            if "wasn't" in words:
                done(f"Nothing was restored, because what you have now couldn't be saved first. {words}")
                return
            try:
                got = backup.restore(path, self.folder, self.history)
            except (OSError, ValueError, KeyError) as e:
                self.reload(self.pick.currentText())
                done(f"Not restored: {e}")
                return
            self.settings.update({k: v for k, v in got.items() if k not in ("place", "source", "sdrs", "sdr_names", "gps_port", "backup_to", "backup_last")})      # where you are and what is plugged in stay as they are
            self.reload(self.pick.currentText())
            self.save_settings()
            done("Restored. The lists and comments are back now, and the settings when the app starts again. What you had is the newest backup.")
        if not self.back_up(done=go):
            done("A backup is being made. Try again in a moment.")

    def set_fall_speed(self):
        how = self.settings.get("fall_speed", "normal")
        for f in (self.fall, self.sig.fall):
            f.speed, f.sums = how, None
        self.engine.fine = how == "fast"

    def repaint_falls(self, name):
        """Other waterfall colours, also for what is on it already."""
        theme.paint(name)
        for f in (self.fall, self.sig.fall):
            f.key = None
        for w in (self.plot, self.sig.plot, self.fall, self.sig.fall):
            w.update()

    def open_with(self):
        """What you want to start with. The last channel is there already."""
        how = self.settings.get("opens", "last")
        if how == "fav" and self.lists.get(ch.FAVS):
            self.show_list(ch.FAVS)
            if self.order:
                self.go(self.first())
        elif how == "scan" and self.engine.radio_on:
            self.toggle_scan()
            self.b_scan.setChecked(bool(self.engine.scan))

    DIM_AFTER = 300                         # seconds

    def rest(self):
        """Twice a second: dim the screen, or switch the radio off, when nothing has happened for a while."""
        now, at, e = time.time(), QCursor.pos(), self.engine
        if at != self.mouse:
            self.mouse, self.touched = at, now
        quiet = now - self.touched
        if self.dimmed and quiet < 1:
            self.light_up()
        elif not self.dimmed and quiet > self.DIM_AFTER and self.settings.get("dim", True):
            self.dimmed = [(d, v) for d, v, _ in system.screens() if v > 1]
            for d, _ in self.dimmed:
                system.light(d, 1)
            self.dimmed = self.dimmed or [("", 0)]      # nothing to dim: look again after the next key
        busy = self.pages.currentIndex() or e.scan or e.wav.on or e.iq.on or e.wx.on or self.finding or (self.inst.fr and self.inst.fr["open"])
        if busy:
            self.active = now
        limit = self.settings.get("idle_off", 0) * 60
        if limit and e.radio_on and quiet > limit and now - max(self.active, self.touched) > limit:
            self.toggle_power()
            self.active = now
            self.say(f"The radio went off after {limit // 60} minutes without a signal. Press P to turn it on.", 1500)

    active = 0.0

    def light_up(self):
        now = {d: v for d, v, _ in system.screens()}
        for d, v in self.dimmed:
            if now.get(d) == 1:                         # unless you changed it yourself
                system.light(d, v)
        self.dimmed = []

    def keep_settings(self):
        """What is on now, for the settings file and for backups."""
        e = self.engine
        self.settings.update(source=e.source, list=self.pick.currentText(), freq=e.freq, mode=e.mode, volume=self.vol.value() / 100,
                             squelch=self.sql if self.lent is None else self.lent, gain_mode=e.gain_mode, gain=e.gain, rate=e.fs)


    def restart_sound(self):
        """Start the sound system again, beside the window because it takes a few seconds."""
        if not self.fixing:
            self.fixing = True
            self.say("Restarting the sound", 1000)
            self.sig.tell("Restarting the sound", 40)
            self.beside(sdr.restart_sound, self.sound_back)

    def sound_back(self, wrong):
        self.fixing = False
        if not wrong:
            self.engine.audio.error, self.sound_check = "", time.time() + 8
        text = f"{wrong}." if wrong else "The sound was restarted."
        self.say(text)
        self.sig.tell(text, 5)

    def sound_words(self):
        """What is wrong with the sound, or "". It shows the Restart sound buttons, here and in the tabs you listen in."""
        a = self.engine.audio
        bad = a.problem()
        if a.said:
            self.say(a.said, 300)
            self.sig.tell(a.said, 12)
            a.said = ""
        if self.sound_check and time.time() > self.sound_check:
            self.sound_check = 0
            if bad:
                text = "Still no sound. Check that your speaker or headphones are plugged in and switched on, then restart the sound once more."
                self.say(text, 300)
                self.sig.tell(text, 12)
        for b, here in ((self.b_sound, True), (self.sig.b_sound, self.sig.tab in (7, 12))):
            show = bool(bad) and here and not self.fixing
            if b.isHidden() == show:
                b.setVisible(show)
        return bad

    def say(self, text, ticks=120):
        self.notice, self.notice_ticks = text, ticks

    # ---- refresh ----
    def tick(self):
        e = self.engine
        self.protect()
        if e.source != self.using and e.running:
            self.took_source()
        last = None
        page = self.sig if self.pages.currentIndex() else self
        plot, fall = page.plot, page.fall
        while e.frames:
            fr = e.frames.popleft()
            if "sweep" in fr:
                self.sig.sweep_frame(fr)
                continue
            last = fr
            if last["lo"] != self.view.lo or last["fs"] != self.view.fs:
                plot.reset()
            self.view.lo, self.view.fs, self.view.freq = last["lo"], last["fs"], e.freq
            if self.level[0] != (e.dev.name, last["fs"]):
                self.level = (e.dev.name, last["fs"]), flatten(last["fs"] if isinstance(e.dev, RtlSdr) else 0)
            psd = last["psd"] + self.level[1]           # for the picture only
            plot.feed(psd, last["floor"])
            plot.rds = last.get("rds") or morse_line(last.get("morse"))
            halves = last.get("halves")
            if fall.gain != last.get("gain"):
                fall.gain, fall.quick = last.get("gain"), 24
            fall.take(psd, last["lo"], last["fs"], last["floor"], halves and [h + self.level[1] for h in halves])
            self.inst.feed(last)
            self.sig.voice_frame(last)
            self.note_heard(last)
            if self.extra and page is self:
                self.watch_favs(last)
        if page is self and e.scan and e.scan["i"] is not None and e.scan["i"] != self.current:
            self.current = e.scan["i"]
            self.reveal()
        if last:
            old = self.near
            self.near = {i: max(v, old.get(i, 0) * 0.85) for i, v in last["near"].items() if i < len(self.chans)}
            plot.bw = e.bw
            # The radio comes first: while its data piles up, draw only now and then.
            if len(e.blocks) < 3 or time.time() - self.drawn > 0.3:
                self.drawn = time.time()
                for w in (plot, fall, self.inst):
                    w.update()
            self.ticks = (self.ticks + 1) % 5
            if not self.ticks:
                self.list.viewport().update()
        if page is self:
            c = self.chan()
            e.label = c.name if c and abs(c.freq - e.freq) < 1 else "Manual"
        self.labels(last)
        while self.done:
            then, got = self.done.popleft()
            try:
                then(got)
            except RuntimeError:                        # the window that asked is closed
                pass
        if self.note_until and time.time() > self.note_until and self.note_bar.isVisible():
            self.note_bar.hide()
        self.beat = (getattr(self, "beat", 0) + 1) % 50
        if not self.beat:
            self.watch_files()
        self.sig.tick()
        if time.time() - self.taken > history.EVERY:
            self.remember()
        self.show_picture()
        if e.wx.message:
            self.say(e.wx.message)
            e.wx.message = ""
        sound = self.sound_words()                  # always asked, because it shows its button
        status = e.status or (self.notice if self.notice_ticks > 0 else "") or e.wx.note or e.wav.error or e.iq.error or sound
        self.notice_ticks -= 1
        self.msg.setText(status)
        self.msg.setVisible(bool(status))

    @staticmethod
    def cut(label, text):
        label.setText(label.fontMetrics().elidedText(text, Qt.TextElideMode.ElideRight, max(40, label.width())))

    def share(self, name, where):
        """The size of the channel's name. Its list goes beside it: the name shrinks a little for that, and the list's name is cut or left out before it is cut."""
        m, room = self.list_l.fontMetrics(), self.state_l.x() - self.name_l.x() - 10         # not their widths, which change a moment later
        need = {n: QFontMetrics(font(n, bold=True)).horizontalAdvance(name) for n in (20, 18, 16)}
        wide = m.horizontalAdvance(where) + 14 if where else 0
        size = next((n for n in need if need[n] + wide <= room), None)
        if size is None:
            wide = room - need[16]
            size = 16 if wide >= 80 else next((n for n in need if need[n] <= room), 15)
            wide = wide if wide >= 80 else 0
        self.list_l.setText(m.elidedText(where, Qt.TextElideMode.ElideRight, wide - 12) if wide else "")
        self.list_l.setFixedWidth(wide)
        return size

    def labels(self, fr):
        e = self.engine
        c = self.chans[self.current] if self.current is not None and self.current < len(self.chans) else None
        if self.entry:
            self.freq_l.setText(f"{self.entry}_")
            self.name_l.setText("Enter to tune")
            self.list_l.setText("")
        else:
            self.freq_l.put(e.freq)
            h = None if c else hints.at(self.yours, e.freq) or hints.at(self.hints, e.freq)
            name = c.name if c else h.name if h else "Not in this list"
            size = self.share(name, ch.title(c.path) if c and c.path else c.source if c else "")
            if size != self.name_size:              # a long name gets smaller before it is cut short
                self.name_size = size
                self.name_l.setStyleSheet(f"font-size:{size}px; font-weight:bold")
            self.cut(self.name_l, name)
        what, more = self.channel_words()
        self.cut(self.what_l, what)
        self.show_autos(fr, "" if more == "Not in this list" and not self.tuned_known() else more)      # the name says so already
        self.b_mode.setText(f"{e.mode} (M)")
        self.b_width.setText(f"BW {'Auto' if e.width == 'auto' else f'{e.bw / 1e3:g}k' if e.bw >= 1000 else f'{e.bw:g}'} (,)")
        self.b_star.setChecked(round(e.freq) in self.favs)
        band = ch.pick_of(e.freq)
        self.b_band.setText(f"{band[1] if band else 'Band'} (D)")
        wide = self.view.span or e.fs
        self.b_zoom.setText((f"Span {wide / 1e6:g}M" if wide >= 1e6 else f"Span {wide / 1e3:.0f}k") + " (Z)")
        self.b_gain.setText(f"{'Auto' if e.gain_mode == 'auto' else 'Gain'} {e.gain / 10:.0f} (G)" if not e.dev.hf else "HF input")
        scan = bool(e.scan)
        self.b_zoom.setEnabled(not scan)            # a scan picks its own
        self.b_width.setEnabled(not scan)
        for b, show in ((self.b_next, scan), (self.b_skip, scan), (self.b_mode, not scan), (self.b_band, not scan)):
            if b.isHidden() == show:
                b.setVisible(show)
        self.b_power.setChecked(e.radio_on)
        self.b_power.setText("Radio on (P)" if e.radio_on else "Turn on (P)")
        sec = int(e.wav.seconds)
        self.b_rec.setChecked(e.wav.on)
        self.b_rec.setText(f"{sec // 60}:{sec % 60:02d} (R)" if e.wav.on else "Record (R)")
        if not fr and e.radio_on:
            return
        scanning = e.scan and e.scan["i"] is None
        text, fg, bg = ("Radio off", DIM, RAISED) if not e.radio_on else (
            f"Raw {e.iq.bytes / 1e6:.0f} MB", "#210806", RED) if e.iq.on else ("Scanning", TEXT, RAISED) if scanning else (
            ("Receiving", "#0d1f12", GREEN) if fr["open"] else ("Quiet", DIM, RAISED))
        if self.state_l.text() == text:
            return
        self.state_l.setText(text)
        self.state_l.setStyleSheet(f"background:{bg}; color:{fg}; border-radius:4px; font-size:12px; font-weight:bold")

    # ---- keyboard ----
    def event(self, ev):
        if ev.type() == ev.Type.KeyPress and ev.key() == Qt.Key.Key_Tab and not self.pages.currentIndex() and not self.search.hasFocus():
            n = self.pick.count()
            if n:
                self.show_list(self.pick.itemText((self.pick.currentIndex() + 1) % n))
            return True
        return super().event(ev)

    def keyPressEvent(self, ev):
        k, t = ev.key(), ev.text()
        K = Qt.Key
        self.touched = time.time()
        if self.finding:
            return
        if ev.modifiers() & Qt.KeyboardModifier.ShiftModifier and K.Key_A <= k <= K.Key_Z and (self.pages.currentIndex() or not self.search.hasFocus()):
            from .setup import SHIFTED
            page = SHIFTED.get(chr(k))
            if (page or k == K.Key_S) and not ev.isAutoRepeat():
                self.open_setup(page)
                return
        if K.Key_F1 <= k <= K.Key_F12:              # works from every tab, and while you type in the search box
            if not ev.isAutoRepeat():
                self.go_tab(TABS[k - K.Key_F1 + 2][1])
            return
        if k == K.Key_QuoteLeft and (self.pages.currentIndex() or not self.search.hasFocus()):
            if not ev.isAutoRepeat():
                self.go_tab(12)
            return
        if k in (K.Key_Y, K.Key_U) and (self.pages.currentIndex() or not self.search.hasFocus()):
            if not ev.isAutoRepeat():               # every tab starts its own receiver, so holding the key doesn't race through them
                self.step_tab(-1 if k == K.Key_Y else 1)
            return
        if self.pages.currentIndex():
            if self.sig.src is self.sig.world and self.sig.abroad.key(k, t):
                return
            if self.sig.tab == 12 and k in (K.Key_Return, K.Key_Enter):
                self.sig.listen()
            elif self.sig.tab in (3, 9) and k in (K.Key_Return, K.Key_Enter):
                self.sig.show_details()
            elif self.sig.tab == 5 and k in (K.Key_Return, K.Key_Enter):
                if not ev.isAutoRepeat():
                    self.sig.toggle_facts()
            elif k == K.Key_Space:
                if not ev.isAutoRepeat():
                    self.sig.hear()
            elif self.sig.tab == 12 and k == K.Key_S:
                self.sig.toggle_stations()
            elif self.sig.tab == 12 and k == K.Key_Slash:
                self.sig.find_name()
            elif k in (K.Key_Escape, K.Key_B):
                self.sig.close_page()
            elif k in (K.Key_Left, K.Key_Right):
                self.sig.pan(-6e5 if k == K.Key_Left else 6e5)
            elif k in (K.Key_Up, K.Key_Down):
                self.sig.step(-1 if k == K.Key_Up else 1)
            elif k == K.Key_Q:
                self.toggle_raw()
            elif k == K.Key_N and self.sig.finds:
                self.sig.next_one()
            elif k in (K.Key_N, K.Key_X, K.Key_R) and (self.sig.tab == 7 or self.sig.tab == 12 and k == K.Key_R):
                {K.Key_N: self.scan_next, K.Key_X: self.scan_skip, K.Key_R: self.toggle_record}[k]()
            elif k == K.Key_R and self.sig.tab == 0 and self.sig.b_cap.isEnabled() and not self.sig.b_cap.isHidden():
                self.sig.toggle_capture()
            elif k == K.Key_F:
                self.showMaximized() if self.isFullScreen() else self.showFullScreen()
            elif t in ("-", "_", "=", "+"):
                self.vol.setValue(self.vol.value() + (5 if t in "=+" else -5))
            elif k == K.Key_V:
                self.toggle_mute()
            elif k == K.Key_I and self.sig.plot.isVisible():
                self.open_peaks()
            elif k == K.Key_I and self.sig.tab == 10:
                self.switch_iss()
            elif k == K.Key_T:
                self.sig.edit_comment()
            elif k == K.Key_M and not self.sig.b_route.isHidden():
                self.sig.show_route()
            elif k == K.Key_A and not self.sig.b_texts.isHidden() and not ev.isAutoRepeat():
                self.sig.toggle_texts()
            elif k == K.Key_A and not self.sig.b_iss.isHidden() and not ev.isAutoRepeat():
                self.sig.toggle_iss()
            elif k in (K.Key_PageUp, K.Key_PageDown) and not self.sig.map.isHidden():
                self.sig.map.zoom(2 if k == K.Key_PageUp else 0.5)
            elif k == K.Key_C:
                self.sig.choose()
            elif K.Key_A <= k <= K.Key_Z and not ev.isAutoRepeat():     # every other button has its key on it
                self.sig.press(chr(k))
            return
        if self.search.hasFocus():
            if k == K.Key_Escape:
                self.search.clear()
                self.setFocus()
            elif k in (K.Key_Up, K.Key_Down) and self.order:            # through the results, while the box keeps the keys
                if self.current in self.order:
                    self.move(-1 if k == K.Key_Up else 1)
                else:
                    self.go(self.first())
                self.walked = True
            return
        if t and t in "0123456789.":
            self.entry = (self.entry + t)[:9]
        elif k in (K.Key_Return, K.Key_Enter) and not self.entry and not self.b_sound.isHidden():
            self.restart_sound()
        elif k in (K.Key_Return, K.Key_Enter) and not self.entry and self.picture.shown:
            self.picture.enlarge()
        elif self.entry and k in (K.Key_Return, K.Key_Enter):
            self.tune_typed(self.entry)
            self.entry = ""
        elif self.entry and k == K.Key_Backspace:
            self.entry = self.entry[:-1]
        elif k == K.Key_Escape:
            if self.entry:
                self.entry = ""
            elif self.isFullScreen():
                self.showMaximized()
        elif k in (K.Key_Up, K.Key_Down):
            self.move(-1 if k == K.Key_Up else 1)
        elif k in (K.Key_Left, K.Key_Right):
            self.nudge(-1 if k == K.Key_Left else 1)
        elif k == K.Key_Space and not ev.isAutoRepeat():       # held down in a tab to listen, it doesn't also start a scan here
            self.toggle_scan()
            self.b_scan.setChecked(bool(self.engine.scan))
        elif t == "[":
            self.set_sql(self.sql - 1)
        elif t == "]":
            self.set_sql(self.sql + 1)
        elif t in ("-", "_"):
            self.vol.setValue(self.vol.value() - 5)
        elif t in ("=", "+"):
            self.vol.setValue(self.vol.value() + 5)
        elif t == ",":
            self.open_widths()
        elif t == ";":
            self.open_squelch()
        elif t == "/":
            self.search.setFocus(Qt.FocusReason.ShortcutFocusReason)
            self.search.selectAll()
        elif t == "*":
            self.star()
        elif t == "?":
            self.help()
        elif k == K.Key_F:
            self.showMaximized() if self.isFullScreen() else self.showFullScreen()
        elif k == K.Key_A:
            self.engine.set_gain("auto")
        else:
            act = {K.Key_M: self.open_modes, K.Key_Z: self.open_spans, K.Key_W: self.next_rate, K.Key_G: self.open_gains, K.Key_T: self.type_freq, K.Key_D: self.open_bands, K.Key_J: self.open_favs, K.Key_K: self.swap_digits, K.Key_I: self.open_peaks,
                   K.Key_S: self.save_channel, K.Key_E: self.edit_channel, K.Key_L: self.open_lists,
                   K.Key_X: self.scan_skip, K.Key_N: self.scan_next, K.Key_P: self.toggle_power,
                   K.Key_R: self.toggle_record, K.Key_Q: self.toggle_raw, K.Key_C: self.open_recordings,
                   K.Key_B: self.open_signals, K.Key_V: self.toggle_mute, K.Key_H: self.toggle_hidden, K.Key_O: self.open_source}.get(k)
            if act:
                act()
            else:
                super().keyPressEvent(ev)

    def closeEvent(self, ev):
        e = self.engine
        self.guard.halt.set()
        for t in (self.iss_clock, self.slow, self.idle):
            t.stop()
        self.light_up()
        self.remember(True)
        self.history.close()
        self.sig.close_page()
        self.sig.gps.close()
        self.sig.map.stop()
        self.stop_records()
        self.keep_settings()
        super().closeEvent(ev)
