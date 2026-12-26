"""The small building blocks of the Setup pages: choices side by side, switches, rows, cards and graphs. They are painted, so they are light."""
import time

from PyQt6.QtCore import QEvent, QPointF, QRectF, QSize, Qt, pyqtSignal
from PyQt6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPainterPath, QPen, QPolygonF
from PyQt6.QtWidgets import QHBoxLayout, QLabel, QSizePolicy, QVBoxLayout, QWidget

from . import theme
from .theme import AMBER, BG, DIM, GREEN, LINE, PANEL, RAISED, RED, TEXT

ON = "#1a1206"          # words on an amber button
VERDICT = {2: ("Good", GREEN), 1: ("Fair", "#ffb03a"), 0: ("Poor", RED)}


def px(size, bold=False):
    f = QFont("Lato")
    f.setPixelSize(size)
    f.setBold(bold)
    return f


class Veil(QWidget):
    """The Night theme: takes the blue and most of the green out of everything below it. Clicks go through."""

    def __init__(self, over):
        super().__init__(over)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground)
        self.setStyleSheet("background:transparent")
        self.setGeometry(over.rect())
        over.installEventFilter(self)
        self.show()
        self.raise_()

    def eventFilter(self, over, ev):
        if ev.type() in (QEvent.Type.Resize, QEvent.Type.Show):
            self.setGeometry(over.rect())
            self.raise_()
        return False

    def paintEvent(self, ev):
        p = QPainter(self)
        p.setCompositionMode(QPainter.CompositionMode.CompositionMode_Multiply)
        p.fillRect(ev.rect(), QColor(*theme.NIGHT))


def veil(window, on):
    """Put the veil over a window, or take it away."""
    v = window.findChild(Veil, options=Qt.FindChildOption.FindDirectChildrenOnly)
    if on and v is None:
        Veil(window)
    elif on:
        v.raise_()
    elif v:
        window.removeEventFilter(v)
        v.hide()
        v.setParent(None)
        v.deleteLater()


class Seg(QWidget):
    """A few choices side by side, with the one now lit. Left and Right change it too."""
    changed = pyqtSignal(object)

    def __init__(self, items, value, slot=None, size=15, high=32):
        """items: {words: value} or words alone."""
        super().__init__()
        self.items = list(items.items()) if isinstance(items, dict) else [(x, x) for x in items]
        self.at = next((i for i, (_, v) in enumerate(self.items) if v == value), 0)
        self.f, self.high = px(size), high
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        if slot:
            self.changed.connect(slot)

    def widths(self):
        m = QFontMetrics(self.f)
        return [m.horizontalAdvance(w) + 24 for w, _ in self.items]

    def sizeHint(self):
        return QSize(sum(self.widths()) + 1, self.high)

    minimumSizeHint = sizeHint

    def value(self):
        return self.items[self.at][1]

    def put(self, value):
        """Show another value, without telling."""
        self.at = next((i for i, (_, v) in enumerate(self.items) if v == value), self.at)
        self.update()

    def pick(self, i):
        if 0 <= i < len(self.items) and i != self.at:
            self.at = i
            self.update()
            self.changed.emit(self.value())

    def mousePressEvent(self, ev):
        x = ev.position().x()
        for i, w in enumerate(self.widths()):
            if x < w:
                return self.pick(i)
            x -= w

    def keyPressEvent(self, ev):
        if ev.key() in (Qt.Key.Key_Left, Qt.Key.Key_Right):
            self.pick(self.at + (1 if ev.key() == Qt.Key.Key_Right else -1))
        else:
            super().keyPressEvent(ev)

    def paintEvent(self, _):
        p, x, h = QPainter(self), 0, self.height() - 1
        p.setFont(self.f)
        off = not self.isEnabled()
        for i, (w, (words, _)) in enumerate(zip(self.widths(), self.items)):
            lit = i == self.at and not off
            p.setPen(QColor(LINE))
            p.setBrush(QColor(AMBER if lit else LINE if i == self.at else RAISED))
            p.drawRect(QRectF(x, 0, w, h))
            p.setPen(QColor(ON if lit else DIM if off else TEXT))
            p.drawText(QRectF(x, 0, w, h), Qt.AlignmentFlag.AlignCenter, words)
            x += w
        if self.hasFocus():
            p.setPen(QPen(QColor(TEXT), 1))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawRect(QRectF(0, 0, x, h))


class Switch(QWidget):
    """On or off."""
    toggled = pyqtSignal(bool)

    def __init__(self, on, slot=None):
        super().__init__()
        self.on = bool(on)
        self.setFixedSize(46, 24)
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        if slot:
            self.toggled.connect(slot)

    def put(self, on):
        self.on = bool(on)
        self.update()

    def click(self):
        self.put(not self.on)
        self.toggled.emit(self.on)

    def mousePressEvent(self, ev):
        self.click()

    def keyPressEvent(self, ev):
        if ev.key() == Qt.Key.Key_Space:
            self.click()
        else:
            super().keyPressEvent(ev)

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(QPen(QColor(TEXT), 1) if self.hasFocus() else Qt.PenStyle.NoPen)
        p.setBrush(QColor(AMBER if self.on else LINE))
        p.drawRoundedRect(QRectF(1, 1, 44, 22), 11, 11)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(BG if self.on and AMBER == "#ffffff" else "#ffffff"))      # a white switch needs a dark knob
        p.drawEllipse(QPointF(34 if self.on else 12, 12), 8.5, 8.5)


class Rows(QWidget):
    """Settings under each other: what it is and does at the left, how it is set at the right."""

    def __init__(self, high=49):
        super().__init__()
        self.high, self.v = high, QVBoxLayout(self)
        self.v.setContentsMargins(0, 0, 0, 0)
        self.v.setSpacing(0)

    def add(self, title, sub="", *widgets):
        """Returns the label with the smaller words, which may change later."""
        line, h, words = QWidget(), QHBoxLayout(), QVBoxLayout()
        line.setObjectName("line")
        line.setStyleSheet(f"#line {{ border-bottom:1px solid {RAISED} }}")
        line.setFixedHeight(self.high)
        line.setLayout(h)
        h.setContentsMargins(8, 0, 8, 1)
        h.setSpacing(8)
        words.setSpacing(0)
        a, b = QLabel(title), QLabel(sub)
        a.setStyleSheet("font-size:15px")
        b.setStyleSheet(f"font-size:12px; color:{DIM}")
        words.addStretch()
        words.addWidget(a)
        words.addWidget(b)
        b.setVisible(bool(sub))
        words.addStretch()
        h.addLayout(words, 1)
        for w in widgets:
            h.addWidget(w)
        self.v.addWidget(line)
        return b


def framed(widget):
    """The look of a card, for a plain QWidget."""
    widget.setObjectName("card")
    widget.setStyleSheet(f"#card {{ background:{PANEL}; border:1px solid {RAISED}; border-radius:5px }}")
    return widget


class Painted(QWidget):
    """A card with a small heading, painted by draw(p, box)."""

    def __init__(self, title="", high=None, draw=None, frame=True):
        super().__init__()
        self.title, self.frame, self.draw = title, frame, draw or self.draw
        if high:
            self.setFixedHeight(high)
        else:
            self.setMinimumHeight(40)

    def draw(self, p, box):
        """For the ones that come from this."""

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        if self.frame:
            p.setPen(QColor(RAISED))
            p.setBrush(QColor(PANEL))
            p.drawRoundedRect(r, 5, 5)
            r = r.adjusted(12, 8, -12, -8)
        if self.title:
            say(p, r.left(), r.top() + 11, self.title, DIM, 13)
            r = r.adjusted(0, 21, 0, 0)
        p.setFont(px(14))
        self.draw(p, r)


def say(p, x, y, words, colour=TEXT, size=14, bold=False, wide=None, right=False):
    """Text with its base line at y. wide: cut it short beyond this. right: x is its right end."""
    f = px(size, bold)
    p.setFont(f)
    p.setPen(QColor(colour))
    m = QFontMetrics(f)
    if wide:
        words = m.elidedText(words, Qt.TextElideMode.ElideRight, int(wide))
    p.drawText(QPointF(x - (m.horizontalAdvance(words) if right else 0), y), words)
    return m.horizontalAdvance(words)


def wrapped(p, box, words, colour=TEXT, size=14):
    p.setFont(px(size))
    p.setPen(QColor(colour))
    p.drawText(box, Qt.AlignmentFlag.AlignTop | Qt.TextFlag.TextWordWrap, words)


def curve(p, box, values, colour, low=None, high=None, width=1.8, fill=True):
    """A line through values. None leaves a gap."""
    real = [v for v in values if v is not None]
    if len(real) < 2:
        return
    low, high = min(real) if low is None else low, max(real) if high is None else high
    high = high if high > low else low + 1
    parts, now = [], []
    for i, v in enumerate(values):
        if v is None:
            parts, now = parts + [now], []
        else:
            now.append(QPointF(box.left() + i * box.width() / (len(values) - 1), box.bottom() - 1 - (min(max(v, low), high) - low) / (high - low) * (box.height() - 3)))
    for pts in parts + [now]:
        if len(pts) < 2:
            continue
        if fill:
            path = QPainterPath()
            path.addPolygon(QPolygonF([QPointF(pts[0].x(), box.bottom()), *pts, QPointF(pts[-1].x(), box.bottom())]))
            c = QColor(colour)
            c.setAlpha(38)
            p.fillPath(path, c)
        p.setPen(QPen(QColor(colour), width))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawPolyline(QPolygonF(pts))


class Card(Painted):
    """A number with a few words, and a graph of it when there is one."""

    def __init__(self, title, high=84, colour=None, graph=0):
        super().__init__(title, high + graph)
        self.value, self.words, self.tint, self.graph, self.colour, self.data, self.span = "", "", TEXT, graph, colour, [], (None, None)

    def put(self, value, words="", tint=None, data=None, span=(None, None)):
        self.value, self.words, self.tint, self.span = value, words, tint or TEXT, span
        if data is not None:
            self.data = data
        self.update()

    def draw(self, p, r):
        say(p, r.left(), r.top() + 21, self.value, self.tint, 22, True, r.width())
        say(p, r.left(), r.top() + 41, self.words, DIM, 13, False, r.width())
        if self.graph:
            curve(p, QRectF(r.left(), r.bottom() - self.graph + 4, r.width(), self.graph - 4), self.data, self.colour or AMBER, *self.span)


class Bars(Painted):
    """Bars that can be clicked. values: [(height, colour)]"""
    picked = pyqtSignal(int)

    def __init__(self, title, high, clicks=False):
        super().__init__(title, high)
        self.values, self.top, self.marks, self.lit, self.clicks = [], 1, [], None, clicks

    def put(self, values, top=None, marks=(), lit=None):
        self.values, self.top, self.marks, self.lit = values, top or max((v for v, _ in values), default=1) or 1, marks, lit
        self.update()

    def area(self):
        return QRectF(self.rect()).adjusted(12, 30 if self.title else 8, -12, -8 - 15 * bool(self.marks))

    def mousePressEvent(self, ev):
        r = self.area()
        if self.clicks and self.values and r.left() <= ev.position().x() < r.right():
            self.picked.emit(int((ev.position().x() - r.left()) / r.width() * len(self.values)))

    def draw(self, p, _):
        r = self.area()
        if not self.values:
            return
        step = r.width() / len(self.values)
        p.setPen(Qt.PenStyle.NoPen)
        for i, (v, c) in enumerate(self.values):
            h = max(1.5, min(1, v / self.top) * r.height()) if v is not None else 0
            p.fillRect(QRectF(r.left() + i * step, r.bottom() - h, max(1, step - max(1, step * 0.16)), h), QColor(AMBER if i == self.lit else c))
        for i, words in self.marks:
            say(p, r.left() + i * step, r.bottom() + 14, words, DIM, 11)


def ago(t):
    s = time.time() - t
    return "just now" if s < 90 else f"{s / 60:.0f} minutes ago" if s < 5400 else f"{s / 3600:.0f} hours ago" if s < 129600 else f"{s / 86400:.0f} days ago"
