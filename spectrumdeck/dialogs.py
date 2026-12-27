"""The smaller windows: channel lists, channel editor, recordings and SDR picker."""
import html
import os
import re
import shutil
import subprocess
import threading
import time
from types import SimpleNamespace

import numpy as np
from PyQt6.QtCore import QEvent, Qt, QTimer
from PyQt6.QtGui import QBrush, QColor, QFont, QFontMetrics, QImage, QImageReader, QKeySequence, QPainter, QPixmap, QShortcut, QTextCursor
from PyQt6.QtWidgets import (QAbstractItemView, QComboBox, QDialog, QFileDialog, QFormLayout, QHBoxLayout,
                             QHeaderView, QInputDialog, QLabel, QLineEdit, QMessageBox, QPlainTextEdit, QPushButton, QScrollBar, QScroller,
                             QSlider, QStyle, QStyleOptionButton, QStyleOptionSlider, QStylePainter, QTableWidget, QTableWidgetItem, QTextBrowser, QVBoxLayout, QWidget)

from . import channels as ch
from . import about, hints, history, mac, record, sats, sorting, theme
from .parts import Bars, Seg, framed, veil
from .theme import AMBER, CYAN, DIM, PANEL, TEXT

YES = QMessageBox.StandardButton.Yes
MINE = "My channels"


class PageBar(QScrollBar):
    """A scroll bar that moves a page towards a click beside its handle, and on while held. Some desktop themes do something else, or nothing."""
    WAIT, AGAIN = 400, 90                   # ms before a held click repeats, and between repeats

    def __init__(self, way):
        super().__init__(way)
        self.goal, self.toward = None, 0
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.page)

    def at(self, p):
        return p.x() if self.orientation() == Qt.Orientation.Horizontal else p.y()

    def handle(self):
        """(start, end) of the handle, in pixels along the bar."""
        o = QStyleOptionSlider()
        self.initStyleOption(o)
        r = self.style().subControlRect(QStyle.ComplexControl.CC_ScrollBar, o, QStyle.SubControl.SC_ScrollBarSlider, self)
        return (r.left(), r.right()) if self.orientation() == Qt.Orientation.Horizontal else (r.top(), r.bottom())

    def side(self):
        """Where the click is from the handle: -1 before it, 1 after it, 0 on it."""
        lo, hi = self.handle()
        return -1 if self.goal < lo else 1 if self.goal > hi else 0

    def mousePressEvent(self, ev):
        self.goal = self.at(ev.position())
        self.toward = self.side() if ev.button() == Qt.MouseButton.LeftButton else 0
        if not self.toward:
            self.goal = None
            return super().mousePressEvent(ev)
        self.page()
        self.timer.start(self.WAIT)

    def page(self):
        if self.goal is None or self.side() != self.toward:         # let go, or the handle has reached the pointer
            return self.timer.stop()
        self.setValue(self.value() + self.toward * max(1, self.pageStep()))
        self.timer.setInterval(self.AGAIN)

    def mouseMoveEvent(self, ev):
        if self.goal is None:
            return super().mouseMoveEvent(ev)
        self.goal = self.at(ev.position())

    def mouseReleaseEvent(self, ev):
        if self.goal is None:
            return super().mouseReleaseEvent(ev)
        self.goal = None
        self.timer.stop()


def paged(w):
    """Give a list or text its own scroll bars."""
    w.setVerticalScrollBar(PageBar(Qt.Orientation.Vertical))
    w.setHorizontalScrollBar(PageBar(Qt.Orientation.Horizontal))
    return w


class JumpSlider(QSlider):
    """A slider that jumps to where you click, and can be dragged on from there."""
    grip = None                             # how far from the middle of the handle you hold it

    def parts(self):
        o = QStyleOptionSlider()
        self.initStyleOption(o)
        return [self.style().subControlRect(QStyle.ComplexControl.CC_Slider, o, c, self)
                for c in (QStyle.SubControl.SC_SliderGroove, QStyle.SubControl.SC_SliderHandle)]

    def mousePressEvent(self, ev):
        if ev.button() != Qt.MouseButton.LeftButton:
            return ev.ignore()
        x, h = ev.position().x(), self.parts()[1]
        self.grip = x - h.center().x() if h.left() <= x <= h.right() else 0
        self.setSliderDown(True)
        self.follow(x)

    def follow(self, x):
        groove, h = self.parts()
        self.setValue(QStyle.sliderValueFromPosition(self.minimum(), self.maximum(), round(x - self.grip - groove.left() - h.width() / 2), groove.width() - h.width()))

    def mouseMoveEvent(self, ev):
        if self.grip is not None:
            self.follow(ev.position().x())

    def mouseReleaseEvent(self, ev):
        self.grip = None
        self.setSliderDown(False)


class Table(QTableWidget):
    """Rows are picked whole, so bringing one into sight never moves the list sideways."""
    gap = 0                                 # px between columns, more than usual
    by = None                               # (column, high to low) once you sort it

    def scrollTo(self, index, hint=QAbstractItemView.ScrollHint.EnsureVisible):
        bar = self.horizontalScrollBar()
        x = bar.value()
        super().scrollTo(index, hint)
        bar.setValue(x)

    def scrollToItem(self, item, hint=QAbstractItemView.ScrollHint.EnsureVisible):
        self.scrollTo(self.indexFromItem(item), hint)          # Qt's own goes past the one above


def table(headers, stretch=0):
    """stretch: the column that takes the spare width. None: every column fits its text."""
    t = paged(Table(0, len(headers)))
    t.setHorizontalHeaderLabels(headers)
    t.verticalHeader().hide()
    t.verticalHeader().setDefaultSectionSize(28)
    t.setShowGrid(False)
    t.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    t.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
    t.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    h = t.horizontalHeader()
    h.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
    h.setHighlightSections(False)
    for i in range(len(headers)):
        h.setSectionResizeMode(i, QHeaderView.ResizeMode.Stretch if i == stretch else QHeaderView.ResizeMode.Interactive)
    h.setResizeContentsPrecision(40)
    if stretch is None:
        h.setMaximumSectionSize(330)
        h.setStretchLastSection(True)
    fit(t)
    return t


def fit(t):
    """Widen columns to their text. Qt can do this by itself, but then it measures every column again for every cell that changes."""
    h = t.horizontalHeader()
    for c in range(t.columnCount()):
        if h.sectionResizeMode(c) == QHeaderView.ResizeMode.Interactive and not (h.stretchLastSection() and c == t.columnCount() - 1):
            wide = min(h.maximumSectionSize(), max(h.sectionSizeHint(c), t.sizeHintForColumn(c)) + t.gap)
            if wide > h.sectionSize(c) or not t.rowCount():
                h.resizeSection(c, wide)


def fill(t, rows):
    keep, scroll = t.currentRow(), t.verticalScrollBar().value()
    t.setUpdatesEnabled(False)
    t.setRowCount(len(rows))
    for r, row in enumerate(rows):
        for c, v in enumerate(row):
            it = t.item(r, c)
            if it is None:
                t.setItem(r, c, QTableWidgetItem(str(v)))
            elif it.text() != str(v):
                it.setText(str(v))
    if 0 <= keep < len(rows):
        t.setCurrentCell(keep, 0)
    fit(t)
    t.verticalScrollBar().setValue(scroll)
    t.setUpdatesEnabled(True)


def sortable(t, again, find=True):
    """A click on a column's name sorts by it, like in the tabs: low to high, high to low, then the usual order. again fills the table, by way of arranged(). find: pick the same row again; without it, again does that."""
    h = t.horizontalHeader()
    heads = [t.horizontalHeaderItem(c).text() for c in range(t.columnCount())]
    words = lambda r: [t.item(r, c).text() for c in range(t.columnCount())]

    def click(col):
        t.by = (col, False) if not t.by or t.by[0] != col else None if t.by[1] else (col, True)
        for c, name in enumerate(heads):
            t.horizontalHeaderItem(c).setText(name + (" \u25be" if t.by[1] else " \u25b4") if t.by and t.by[0] == c else name)
        picked = words(t.currentRow()) if t.currentRow() >= 0 else None
        again()
        r = next((r for r in range(t.rowCount()) if find and words(r) == picked), None)
        if r is not None:                                       # what was picked stays picked
            t.setCurrentCell(r, 0)
        t.verticalScrollBar().setValue(0)
    h.setSectionsClickable(True)
    h.setCursor(Qt.CursorShape.PointingHandCursor)
    h.sectionClicked.connect(click)
    t.heads = heads


def arranged(t, rows, *beside, raw=None):
    """rows, and the lists that go with them, as the table is sorted. raw: {column: what to sort it by, when its text won't do}."""
    if t.by:
        col, down = t.by
        cells = (raw or {}).get(col)
        o = sorting.order("" if cells else t.heads[col], cells or [r[col] for r in rows], down)
        rows, *beside = ([x[i] for i in o] if x else x for x in (rows, *beside))
    return (rows, *beside) if beside else rows


NEON = ((0.0, (255, 23, 68)), (0.3, (255, 109, 0)), (0.55, (255, 234, 0)), (0.8, (118, 255, 3)), (1.0, (0, 230, 64)))


def neon(v):
    """Strength 0 to 1 as a vivid colour: red for weak, then orange and yellow, green for strong."""
    v = max(0.0, min(1.0, v))
    (a, p), (b, q) = next((x, y) for x, y in zip(NEON, NEON[1:]) if v <= y[0])
    return QColor(*(round(i + (j - i) * (v - a) / (b - a)) for i, j in zip(p, q)))


def shade(t, col, strengths):
    """Colour a column by strength, 0 to 1. Dark bold text stays readable on all of these colours."""
    wider = False
    for r, v in enumerate(strengths):
        it = t.item(r, col)
        if it is None:
            continue
        c = None if v is None else neon(v)
        if it.data(Qt.ItemDataRole.UserRole) == (c and c.name()):
            continue
        it.setData(Qt.ItemDataRole.UserRole, c and c.name())
        it.setData(Qt.ItemDataRole.BackgroundRole, c and QBrush(c))
        it.setData(Qt.ItemDataRole.ForegroundRole, c and QBrush(QColor("#000000")))
        f = it.font()
        wider |= c is not None and not f.bold()
        f.setBold(c is not None)
        it.setFont(f)
    if wider:                               # bold text takes more room
        fit(t)


def start(*cmd):
    """Run a desktop program on its own. Returns False if it is missing."""
    if mac.ON:
        cmd = {"xdg-open": "open", "pw-play": "afplay"}.get(cmd[0], cmd[0]), *cmd[1:]
    if not shutil.which(cmd[0]):
        return False
    subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)
    return True


def open_folder(path):
    os.makedirs(path, exist_ok=True)
    return start("pcmanfm", path) or start("xdg-open", path)


def open_table(path):
    return any(start(p, path) for p in ("localc", "gnumeric", "mousepad", "xdg-open"))


class KeyButton(QPushButton):
    """A button that shows its shortcut key, as in "Lists (L)": the name in the middle, the key small in the bottom right corner."""
    KEY = re.compile(r"(.+) (\((?:⇧?[A-Z?,;`/1-9]|Del|F\d+|Esc|Enter|Spc|Ctrl\+(?:Enter|[A-Z]))\))")
    KEY_SIZE, GAP, EDGE = 10, 2, 3          # pixels: the key's letters, and the least room between the two and to the edges
    LIT, CHECKED = AMBER, "#1a1206"     # the key, and everything on a lit button

    def key(self):
        """The shortcut it shows, such as "L", or "" without one."""
        m = KeyButton.KEY.fullmatch(self.text()) if self.icon().isNull() else None
        return m[2][1:-1] if m else ""

    def parts(self, text=None):
        """[(words, font)]: the name and the key, or everything in one."""
        text, name = self.text() if text is None else text, self.font()
        m = KeyButton.KEY.fullmatch(text) if self.icon().isNull() else None
        if not m:
            return [(text, name)]
        key = QFont(name)
        key.setPixelSize(self.KEY_SIZE + 6 * (m[2] in ("(`)", "(,)", "(;)")))       # those are hardly more than a dot
        return [(m[1], name), (m[2][1:-1], key)]

    def need(self, text=None):
        """The width the words take, side by side."""
        p = self.parts(text)
        return sum(QFontMetrics(f).horizontalAdvance(t) for t, f in p) + self.GAP * (len(p) - 1)

    def sizeHint(self):
        s = super().sizeHint()
        s.setWidth(s.width() - self.fontMetrics().horizontalAdvance(self.text()) + self.need())
        return s

    def minimumSizeHint(self):
        return self.sizeHint()

    def paintEvent(self, ev):
        parts = self.parts()
        if len(parts) == 1:
            super().paintEvent(ev)
            return
        tiny = QFont(parts[0][1])
        tiny.setPixelSize(11)
        if QFontMetrics(tiny).horizontalAdvance(parts[0][0]) + QFontMetrics(parts[1][1]).horizontalAdvance(parts[1][0]) + self.GAP + 2 * self.EDGE > self.width():
            parts[1] = "", parts[1][1]          # a small screen: the name matters more than its key
        opt, p = QStyleOptionButton(), QStylePainter(self)
        self.initStyleOption(opt)
        opt.text = ""
        p.drawControl(QStyle.ControlElement.CE_PushButton, opt)
        off = None if self.isEnabled() else "#6d727c"
        (name, f), (key, small) = parts
        low = QFontMetrics(small).horizontalAdvance(key)
        at = self.width() - self.EDGE - low
        f = QFont(f)
        f.setPixelSize(self.fontInfo().pixelSize())
        while f.pixelSize() > 11 and QFontMetrics(f).horizontalAdvance(name) > at - self.GAP - self.EDGE:      # never into its key, whatever the font
            f.setPixelSize(f.pixelSize() - 1)
        wide = QFontMetrics(f).horizontalAdvance(name)
        x = max(self.EDGE, min((self.width() - wide) / 2, at - self.GAP - wide))        # in the middle, unless the key is in the way
        m = QFontMetrics(f)
        p.setFont(f)
        p.setPen(QColor(off or (self.CHECKED if self.isChecked() else TEXT)))
        p.drawText(round(x), round((self.height() + m.ascent() - m.descent()) / 2) - 1, name)
        p.setFont(small)
        p.setPen(QColor(off or (self.CHECKED if self.isChecked() else self.LIT)))
        p.drawText(at, self.height() - (0 if key == "`" else 5), key)


class Box(QDialog):
    """A window over the app. It can also be a page of Setup, which then is its host: closing it closes Setup."""
    host = head = None
    under = ""
    ENTER = False                           # whether Enter presses the button that shows it. A box with a text line does that itself

    def __init__(self, win, title, w=860, h=520):
        super().__init__(win)
        self.win = win
        self.setWindowTitle(title)
        self.resize(w, h)
        self.v = QVBoxLayout(self)
        self.v.setSpacing(8)
        self.row = []

    def showEvent(self, ev):
        super().showEvent(ev)
        self.even()
        QTimer.singleShot(0, self.refit)
        if not self.host:
            veil(self, theme.NAME == "Night")

    def refit(self):
        self.even()                             # both were measured before the window had its letters
        for t in self.findChildren(Table):
            fit(t)

    def even(self):
        for b in self.row:                  # one size, as everywhere in the app
            b.ensurePolished()
        for b in self.row:
            b.setFixedWidth(max(x.sizeHint().width() for x in self.row))

    def buttons(self, *items):
        """items: (text, slot) or None for a gap"""
        row, out = QHBoxLayout(), []
        for it in items:
            if it is None:
                row.addStretch()
                continue
            b = KeyButton(it[0])
            b.setAutoDefault(False)
            b.clicked.connect(lambda _, f=it[1]: f())
            key = b.key()                   # the key on the button is the key that presses it. Esc closes every box by itself
            for k in ("Return", "Enter") if key == "Enter" and self.ENTER else () if key in ("", "Esc", "Enter") else (key.replace("Enter", "Return").replace("⇧", "Shift+"),):
                QShortcut(QKeySequence(k), self, b.click)
            row.addWidget(b)
            out.append(b)
        self.row += out
        self.v.addLayout(row)
        return out

    def inside(self, host, title=True):
        """Become a page, with its title at the top."""
        self.host = host
        self.setWindowFlags(Qt.WindowType.Widget)
        self.v.setContentsMargins(0, 0, 0, 0)
        if title:
            self.head = QLabel()
            self.v.insertWidget(0, self.head)
            self.sub(self.under)
        return self

    def sub(self, words):
        """The small words beside the title."""
        self.under = words
        if self.head:
            self.head.setText(f"<span style='font-size:21px; font-weight:600'>{self.windowTitle()}</span>&nbsp; <span style='font-size:13px; color:{DIM}'>{html.escape(words)}</span>")

    def accept(self):
        self.host.accept() if self.host else super().accept()

    def reject(self):
        self.host.reject() if self.host else super().reject()

    def entering(self):
        """The page is shown."""

    def leaving(self):
        """The page is no longer shown."""

    def ask(self, title, text):
        return QMessageBox.question(self, title, text) == YES

    def warn(self, title, text):
        QMessageBox.warning(self, title, text)


class KeysBox(Box):
    """The key list, in parts. Scrolls with the arrows, Page Up/Down, the trackball or a finger."""

    def __init__(self, win, keys, words=""):
        """keys: {part: [(key, what it does)]}. words: what else to know, as HTML."""
        super().__init__(win, "Keys", 860, 560)
        self.keys, self.words = keys, words
        top = QHBoxLayout()
        self.part, self.find = Seg(["All", *keys], "All", lambda _: self.show_keys()), QLineEdit()
        self.find.setPlaceholderText("Search  ( / )")
        self.find.textChanged.connect(lambda _: self.show_keys())
        QShortcut(QKeySequence("/"), self, self.find.setFocus)
        top.addWidget(self.part)
        top.addWidget(self.find, 1)
        self.v.addLayout(top)
        t = self.text = paged(QTextBrowser())
        t.setStyleSheet("QTextBrowser { border:0; font-size:15px }")
        QScroller.grabGesture(t.viewport(), QScroller.ScrollerGestureType.LeftMouseButtonGesture)
        self.v.addWidget(t, 1)
        self.buttons(None, ("Close (Esc)", self.accept))
        self.show_keys()
        t.setFocus()

    def show_keys(self):
        want, part, out = self.find.text().lower().split(), self.part.value(), []
        for name, rows in self.keys.items():
            if part not in ("All", name):
                continue
            hit = [r for r in rows if all(w in f"{r[0]} {r[1]}".lower() for w in want)]
            half = (len(hit) + 1) // 2
            cell = lambda r: f"<td width='14%' style='color:{AMBER}; font-weight:600'>{html.escape(r[0])}</td><td width='36%'>{html.escape(r[1])}</td>"
            if hit:
                out.append(f"<h3 style='color:{DIM}'>{name}</h3><table width='100%' cellspacing=0 cellpadding=4>" +
                           "".join(f"<tr>{cell(hit[i])}{cell(hit[half + i]) if half + i < len(hit) else '<td></td><td></td>'}</tr>" for i in range(half)) + "</table>")
        self.text.setHtml("".join(out) + (self.words if part == "All" and not want else "") or f"<p style='color:{DIM}'>No key does that.</p>")


class ListsBox(Box):
    ENTER = True

    def __init__(self, win):
        super().__init__(win, "Lists")
        self.t = table(["List", "Channels", "On your SDR", "In All lists", "File", "Changed"])
        self.t.cellDoubleClicked.connect(lambda *_: self.show_it())
        sortable(self.t, self.refresh)
        self.v.addWidget(self.t, 1)
        self.note = QLabel(f"Lists are CSV files in {win.folder}\nTo edit in bulk: Export, change the file in a "
                           "spreadsheet, then Import it over the same list. The old version is kept. Find FM listens from 87.5 to 108 MHz and makes a list of the stations you receive.")
        self.note.setWordWrap(True)
        self.v.addWidget(self.note)
        self.buttons(("Import (I)", self.import_), ("Export (X)", self.export), ("Edit file (W)", self.edit), None,
                     ("Old ones (B)", self.backups), ("Folder (D)", lambda: open_folder(win.folder)), ("Remove (Del)", self.remove))
        self.buttons(("Find FM (F)", self.fm), ("All lists (A)", self.in_all), None, ("Open (Enter)", self.show_it), ("Close (Esc)", self.accept))
        self.refresh()
        self.t.setFocus()

    def refresh(self, select=None):
        files, w = ch.files(self.win.folder), self.win
        self.names = [*files, hints.LIST]
        rows = []
        for n in self.names:
            p, chans = files.get(n), w.lists.get(n, []) if n in files else w.menu.get(n, [])
            rows.append((n, len(chans) or "unreadable", sum(c.receivable for c in chans), "" if n not in files else "No, copies" if n == ch.FAVS else "No" if n in w.out() else "Yes",
                         os.path.basename(p) if p else "Built in", time.strftime("%d %b %Y %H:%M", time.localtime(os.path.getmtime(p))) if p else ""))
        rows = arranged(self.t, rows)
        self.shown = [r[0] for r in rows]
        fill(self.t, rows)
        k = self.shown.index(select) if select in self.shown else max(0, self.t.currentRow())
        self.t.setCurrentCell(min(k, len(self.names) - 1), 0)

    def in_all(self):
        """Leave the picked list out of All lists, or put it back."""
        name, src = self.chosen()
        if src and name != ch.FAVS:
            self.win.switch_all(name)
            self.refresh(name)
            self.note.setText(f"{name} is {'no longer' if name in self.win.out() else 'now'} part of All lists, and of its scan.")

    def chosen(self):
        r = self.t.currentRow()
        if not 0 <= r < len(self.shown):
            return None, None
        return self.shown[r], ch.files(self.win.folder).get(self.shown[r])

    def import_(self, where=None):
        path, _ = QFileDialog.getOpenFileName(self, "Import a channel list (CSV)",
                                              where or os.path.expanduser("~/Documents"), "Channel files (*.csv *.CSV)")
        if not path:
            return
        try:
            n = len(ch.load_csv(path)[0])
        except (OSError, ValueError) as e:
            self.warn("Not imported", f"{os.path.basename(path)}: {e}")
            return
        name, new = ch.title(path), f'As a new list, "{ch.title(path)}"'
        opts = [f'Replace "{x}"' for x in self.names if x != hints.LIST]
        if name not in self.names[:-1]:
            opts.insert(0, new)
        pick, ok = QInputDialog.getItem(self, "Import", f"{os.path.basename(path)} has {n} channels. Import it:", opts,
                                        self.names.index(name) if name in self.names[:-1] else 0, False)
        if not ok:
            return
        target = name if pick == new else pick[len('Replace "'):-1]
        try:
            name, chans, bad, kept = ch.import_file(path, self.win.folder, target)
        except (OSError, ValueError) as e:
            self.warn("Not imported", str(e))
            return
        self.win.reload(name)
        self.refresh(name)
        self.note.setText(f"Imported {len(chans)} channels into {name}."
                          + (f" {len(bad)} lines were skipped: {'; '.join(bad[:3])}." if bad else "")
                          + (f" The old version is in {kept}" if kept else ""))

    def export(self):
        name, src = self.chosen()
        if not src:
            return
        path, _ = QFileDialog.getSaveFileName(self, f"Export {name}", os.path.expanduser(f"~/Documents/{name}.csv"),
                                              "Channel files (*.csv)")
        if not path:
            return
        path += "" if path.lower().endswith(".csv") else ".csv"
        try:
            if os.path.realpath(path) != os.path.realpath(src):
                shutil.copyfile(src, path)
        except OSError as e:
            self.warn("Not exported", e.strerror)
            return
        self.note.setText(f"Exported to {path}\nIt keeps the format it came in, so the radio's software can read it too.")

    def edit(self):
        name, src = self.chosen()
        if src:
            self.note.setText(f"Opened {src}\nSpectrumDeck reloads it when you save." if open_table(src)
                              else f"No program found to open it. The file is {src}")

    def remove(self):
        name, src = self.chosen()
        if src and self.ask("Remove list?", f'Remove "{name}" from SpectrumDeck? A copy stays under Old ones.'):
            kept = ch.backup(src)
            os.remove(src)
            self.win.reload()
            self.refresh()
            self.note.setText(f"Removed {name}. The copy is {kept}")

    def backups(self):
        d = os.path.join(os.path.dirname(self.win.folder.rstrip("/")), "backups")
        os.makedirs(d, exist_ok=True)
        self.import_(d)

    def show_it(self):
        name, _ = self.chosen()
        if name:
            self.win.show_list(name)
            self.accept()

    def fm(self):
        self.accept()
        self.win.start_fm()


def ask_name(win, freq, mode):
    """A name for a frequency that is in no list, or None when cancelled."""
    text = f"{freq / 1e6:.4f}"
    name, ok = QInputDialog.getText(win, "New favourite", f"Name for {text} MHz, {mode}:", text=text)
    return (" ".join(name.split()) or text) if ok else None


class TuneBox(Box):
    """Type a frequency to tune to."""

    def __init__(self, win):
        super().__init__(win, "Tune to a frequency", 420, 170)
        form = QFormLayout()
        self.freq = QLineEdit(f"{win.engine.freq / 1e6:.6f}".rstrip("0").rstrip("."))
        self.freq.setStyleSheet("font-size:26px")
        self.freq.selectAll()
        self.freq.returnPressed.connect(self.go)
        form.addRow("Frequency, MHz", self.freq)
        self.v.addLayout(form)
        self.note = QLabel(f"This SDR covers {win.reach()}.")
        self.note.setWordWrap(True)
        self.v.addWidget(self.note)
        self.buttons(None, ("Tune (Enter)", self.go), ("Cancel (Esc)", self.reject))
        self.freq.setFocus()

    def go(self):
        if self.win.tune_typed(self.freq.text()):
            self.accept()
        else:
            self.note.setText(f"Type a frequency in MHz, such as 156.8. This SDR covers {self.win.reach()}.")
            self.freq.selectAll()


class ChannelBox(Box):
    """Save a new channel, or edit or delete one in its own file."""

    def __init__(self, win, channel, editing):
        super().__init__(win, "Edit channel" if editing else "Save channel", 460, 260)
        self.c, self.editing = channel, editing
        form = QFormLayout()
        self.name, self.freq = QLineEdit(channel.name), QLineEdit(f"{channel.freq / 1e6:.6f}".rstrip("0").rstrip("."))
        self.mode, self.where = QComboBox(), QComboBox()
        self.mode.addItems(ch.MODES)
        self.mode.setCurrentText(channel.mode)
        form.addRow("Name", self.name)
        form.addRow("Frequency, MHz", self.freq)
        form.addRow("Mode", self.mode)
        if editing:
            form.addRow("List", QLabel(ch.title(channel.path)))
        else:
            names = list(ch.files(win.folder))
            self.where.addItems(names + ([] if MINE in names else [MINE]))
            self.where.setCurrentText(MINE)
            form.addRow("Save in", self.where)
        self.v.addLayout(form)
        self.v.addStretch()
        self.buttons(*([("Delete (Ctrl+D)", self.delete)] if editing else []), None, ("Cancel (Esc)", self.reject),
                     ("Save (Enter)", self.save))
        for x in (self.name, self.freq):
            x.returnPressed.connect(self.save)
        self.name.selectAll()

    def save(self):
        try:
            f = round(float(self.freq.text().replace(",", ".")) * 1e6)
            if not 0 < f < 7e9:
                raise ValueError
        except ValueError:
            self.warn("Not saved", "Type the frequency in MHz, such as 156.8")
            return
        c = ch.Channel(self.name.text().strip() or f"{f / 1e6:.4f}", f, self.mode.currentText(), step=self.c.step,
                       comment=self.c.comment)
        try:
            if self.editing:
                ch.edit_csv(self.c, c)
                name = ch.title(self.c.path)
            else:
                name = self.where.currentText()
                ch.append_csv(ch.files(self.win.folder).get(name) or os.path.join(self.win.folder, f"10 {name}.csv"), c)
        except (OSError, ValueError) as e:
            self.warn("Not saved", str(e))
            return
        self.done_with(name, f"Saved {c.name} in {name}.", f)

    def delete(self):
        name = ch.title(self.c.path)
        if not self.ask("Delete channel?", f'Delete "{self.c.name}" from {name}? The current list is backed up first.'):
            return
        try:
            ch.backup(self.c.path)
            ch.edit_csv(self.c, None)
        except (OSError, ValueError) as e:
            self.warn("Not deleted", str(e))
            return
        self.done_with(name, f"Deleted {self.c.name} from {name}.")

    def done_with(self, name, text, freq=None):
        now = self.win.pick.currentText()
        self.win.reload(now if self.editing or now == hints.LIST else name)        # adding several known ones goes on in their list
        if freq:
            self.win.engine.tune(freq, self.mode.currentText())
            self.win.match()
            self.win.reveal()
        self.win.say(text)
        self.accept()


class RecordingsBox(Box):
    """Everything the app has saved."""
    ENTER = True
    KINDS = {"All": None, "Audio": "Audio", "Pictures": "Pictures", "Raw signals": "Signals", "Wi-Fi": "Captures", "Tables and logs": "Logs"}
    WORDS = {"Audio": "Audio", "Pictures": "Picture", "Signals": "Raw signal", "Captures": "Wi-Fi capture", "Logs": "Table or log"}

    def __init__(self, win):
        super().__init__(win, "Files", 1040, 580)
        self.player, self.items, self.shown = None, [], None
        top = QHBoxLayout()
        self.kind, self.find = Seg(self.KINDS, None, lambda _: self.refresh()), QLineEdit()
        self.find.setPlaceholderText("Search  ( / )")
        self.find.textChanged.connect(lambda _: self.refresh())
        QShortcut(QKeySequence("/"), self, self.find.setFocus)
        top.addWidget(self.kind)
        top.addWidget(self.find, 1)
        self.v.addLayout(top)
        both, side = QHBoxLayout(), framed(QWidget())
        self.t = table(["Name", "Kind", "Size", "Recorded", "Comment"])
        self.t.cellDoubleClicked.connect(lambda *_: self.play())
        self.t.currentCellChanged.connect(lambda *_: self.look())
        sortable(self.t, self.refresh)
        both.addWidget(self.t, 1)
        side.setFixedWidth(300)
        inner = QVBoxLayout(side)
        self.view, self.facts = QLabel(), QLabel()
        self.view.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.view.setStyleSheet(f"background:{PANEL}")
        self.facts.setStyleSheet(f"background:{PANEL}; font-size:14px")
        self.facts.setWordWrap(True)
        self.facts.setAlignment(Qt.AlignmentFlag.AlignTop)
        inner.addWidget(self.view)
        inner.addWidget(self.facts, 1)
        both.addWidget(side)
        self.v.addLayout(both, 1)
        self.note = QLabel()
        self.note.setWordWrap(True)
        low = QHBoxLayout()
        low.addWidget(self.note, 1)
        low.addWidget(QLabel("Delete old raw signals"))
        low.addWidget(Seg({"Never": 0, "After 7 days": 7, "After 30 days": 30}, win.settings.get("raw_days", 0), self.age, 13, 28))
        self.v.addLayout(low)
        self.buttons(("Comment (T)", self.comment), ("Export (X)", self.export), ("Folder (D)", lambda: open_folder(record.HOME)), ("Delete (Del)", self.delete), None,
                     ("Open (Enter)", self.play), ("Close (Esc)", self.accept))
        self.refresh()
        self.t.setFocus()

    def age(self, days):
        old = record.old_raw(days)
        if old and not self.ask("Delete old raw signals?", f"{len(old)} raw signal{'s are' if len(old) > 1 else ' is'} older than {days} days and will be deleted now. Later ones go when they get that old. This can't be undone."):
            self.sender().put(self.win.settings.get("raw_days", 0))
            return
        self.win.settings["raw_days"] = days
        self.win.tidy_raw()
        self.refresh()

    def refresh(self):
        every, kind, words = record.listing(), self.kind.value(), self.find.text().lower().split()
        comments = {x[2]: " ".join(record.comment_in(x[2]).split()) for x in every}
        self.items = [x for x in every if kind in (None, x[0]) and all(w in f"{x[1]} {comments[x[2]]}".lower() for w in words)]
        rows = [(n, self.WORDS[k], self.size_of(s), time.strftime("%d %b %H:%M", time.localtime(t)), comments[p][:60]) for k, n, p, s, t in self.items]
        rows, self.items = arranged(self.t, rows, self.items, raw={2: [x[3] for x in self.items], 3: [x[4] for x in self.items]})
        fill(self.t, rows)
        try:
            free = f", {shutil.disk_usage(record.HOME).free / 1e9:.0f} GB free"
        except OSError:
            free = ""
        self.note.setText(f"{len(every)} files, {self.size_of(sum(x[3] for x in every))}{free}, in {record.HOME}")
        if self.items:
            self.t.setCurrentCell(max(0, min(self.t.currentRow(), len(self.items) - 1)), 0)
        self.look()

    @staticmethod
    def size_of(s):
        return f"{s / 1e9:.1f} GB" if s > 1e9 else f"{s / 1e6:.1f} MB" if s > 1e5 else f"{s / 1e3:.0f} kB"

    def look(self):
        """What the picked file is, with a picture when it is one."""
        it = self.chosen()
        self.view.setPixmap(QPixmap())
        self.view.setVisible(bool(it) and it[0] == "Pictures")
        if not it:
            self.facts.setText("Nothing here yet." if not self.items else "")
            return
        if it[0] == "Pictures":
            r = QImageReader(it[2])
            size = r.size()
            if size.isValid():                                  # read it small: some are 30 megapixels
                r.setScaledSize(size.scaled(274, 230, Qt.AspectRatioMode.KeepAspectRatio))
                self.view.setPixmap(QPixmap.fromImage(r.read()))
        more = {"Audio": "Sound you can play here, or in any other player.", "Signals": "For SDR++, GNU Radio or inspectrum, which can play it as if it were received now.", "Captures": "For Wireshark.",
                "Logs": "Opens in a spreadsheet.", "Pictures": "Press Enter to see it large."}[it[0]]
        said = record.comment_in(it[2])
        self.facts.setText(f"<p style='color:{AMBER}; font-weight:600'>{html.escape(it[1])}</p><p>{self.size_of(it[3])}, {time.strftime('%A %d %B %Y, %H:%M', time.localtime(it[4]))}</p>"
                           + (f"<p>{html.escape(said)}</p>" if said else "") + f"<p style='color:{DIM}'>{more}</p>")

    def comment(self):
        it = self.chosen()
        if not it:
            return
        if it[0] not in ("Audio", "Signals"):
            self.note.setText("Only sound and raw signals can hold a comment.")
        elif self.player and self.player.poll() is None:
            self.note.setText("Stop it first: press Open again.")
        elif FileCommentBox(self.win, it).exec():
            self.refresh()

    def chosen(self):
        r = self.t.currentRow()
        return self.items[r] if 0 <= r < len(self.items) else None

    def halt(self):
        if self.player and self.player.poll() is None:
            self.player.terminate()
        self.player = None

    def play(self):
        it, busy = self.chosen(), self.player and self.player.poll() is None
        self.halt()
        if not it or busy:                  # a second press stops
            return
        if it[0] == "Audio":
            self.player = subprocess.Popen(["afplay" if mac.ON else shutil.which("pw-play") or "paplay", it[2]], stderr=subprocess.DEVNULL)
            self.note.setText(f"Playing {it[1]}. Press Open again to stop. Turn SpectrumDeck's volume down to hear it alone.")
        elif it[0] == "Logs":
            self.note.setText(f"Opened {it[1]}" if open_table(it[2]) else "No program was found to open it.")
        elif it[0] == "Pictures":
            SoundPictureBox(self.win, lambda: (None, it[2])).exec()
        elif it[0] == "Captures":
            self.note.setText("Opening it in Wireshark" if start("wireshark", it[2]) else "Wireshark isn't installed here. Install it, or copy the file to a computer that has it.")
        else:
            self.note.setText("Raw signals can't be played here. Open the file in SDR++ or GNU Radio.")

    def export(self):
        it = self.chosen()
        if not it:
            return
        d = QFileDialog.getExistingDirectory(self, "Copy to folder", os.path.expanduser("~"))
        if not d:
            return
        try:
            for p in record.parts(it[2]):
                shutil.copyfile(p, record.unique(os.path.join(d, os.path.basename(p))))
        except OSError as e:
            self.warn("Not exported", e.strerror)
            return
        self.note.setText(f"Copied {it[1]} to {d}")

    def delete(self):
        it = self.chosen()
        if it and self.ask("Delete this file?", f"Delete {it[1]}? This can't be undone."):
            self.halt()
            for p in record.parts(it[2]):
                os.remove(p)
            self.refresh()

    def leaving(self):
        self.halt()

    def done(self, r):
        self.halt()
        super().done(r)


def as_image(a, height=None):
    """An array of rows x width x red, green, blue as a picture. height: what is still missing at the bottom is dark."""
    h, w, _ = a.shape
    im = QImage(a.tobytes(), w, h, 3 * w, QImage.Format.Format_RGB888).copy()
    if height and height > h:
        out = QImage(w, height, QImage.Format.Format_RGB888)
        out.fill(QColor("#101318"))
        p = QPainter(out)
        p.drawImage(0, 0, im)
        p.end()
        return out
    return im


class Saved:
    """A finished picture in a file, with the same names as one that comes in as sound."""

    def __init__(self, path, title):
        im = QImage(path).convertToFormat(QImage.Format.Format_RGB888)
        if im.width() > 1600 or im.height() > 1600:
            im = im.scaled(1600, 1600, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
        self.im, self.rows = im, im.height()
        self.mode = SimpleNamespace(name=title, height=im.height())

    def image(self):
        im = self.im
        if im.isNull():
            return np.zeros((1, 1, 3), np.uint8)
        b = im.constBits()
        b.setsize(im.sizeInBytes())
        return np.frombuffer(b, np.uint8).reshape(im.height(), im.bytesPerLine())[:, :im.width() * 3].reshape(im.height(), im.width(), 3)


class SoundPictureBox(Box):
    """A picture that was sent as sound, large. It goes on growing while it comes in."""

    def __init__(self, win, get):
        """get: gives (the picture as it comes in, or None; its file once saved, or None)."""
        super().__init__(win, "Picture", 1000, 600)
        self.get, self.seen, self.path = get, None, None
        self.view, self.text = QLabel(), QLabel()
        for x in (self.view, self.text):
            x.setTextFormat(Qt.TextFormat.PlainText)
            x.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.view.setStyleSheet(f"background:{PANEL}")
        self.v.addWidget(self.view, 1)
        self.v.addWidget(self.text)
        self.buttons(None, ("Open folder (O)", lambda: open_folder(record.folder("Pictures"))), ("Close (Esc)", self.accept))
        self.clock = QTimer(self)
        self.clock.timeout.connect(self.look)
        self.clock.start(500)
        self.look()

    def look(self):
        p, path = self.get()
        now = (id(p), p.rows if p else 0, path)
        if now == self.seen or p is None and path is None:
            return
        self.seen = now
        im = as_image(p.image(), p.mode.height) if p else QImage(path)
        if im.isNull():
            self.view.setText("The picture can't be read.")
            return
        self.view.setPixmap(QPixmap.fromImage(im).scaled(970, 480, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation))
        self.text.setText(os.path.basename(path) if path else f"{p.mode.name}: {p.rows} of {p.mode.height} lines")

    def done(self, r):
        self.clock.stop()
        super().done(r)


class CommentBox(Box):
    """View, add, change or remove your comment on one signal."""

    def __init__(self, win, tab, key, name, old=None):
        super().__init__(win, "Comment", 560, 300)
        self.who = tab, key, name
        old = win.history.comment(tab, key) if old is None else old
        head = QLabel(f"{name}  ({tab})" if tab else name)
        head.setTextFormat(Qt.TextFormat.PlainText)             # names come from strangers
        head.setWordWrap(True)
        self.v.addWidget(head)
        self.text = QPlainTextEdit(old)
        self.text.setStyleSheet("QPlainTextEdit { font-size:16px }")
        self.text.setTabChangesFocus(True)
        self.text.moveCursor(QTextCursor.MoveOperation.End)
        self.v.addWidget(self.text, 1)
        self.buttons(*([("Remove (Ctrl+R)", lambda: self.save(""))] if old else []), None, ("Save (Ctrl+Enter)", self.save), ("Cancel (Esc)", self.reject))
        self.text.setFocus()

    def save(self, text=None):
        if self.win.history.set_comment(*self.who, self.text.toPlainText() if text is None else text):
            self.accept()
        else:
            self.warn("Not saved", self.win.history.note)


class FileCommentBox(CommentBox):
    """The comment inside a recording. The one on its frequency stays as it is."""

    def __init__(self, win, item):
        self.path = item[2]
        super().__init__(win, "", "", item[1], record.comment_in(item[2]))

    def save(self, text=None):
        try:
            record.set_comment(self.path, self.text.toPlainText() if text is None else text)
        except (OSError, ValueError) as e:
            return self.warn("Not saved", getattr(e, "strerror", None) or str(e))
        self.accept()


class PictureBox(Box):
    """The picture of an aircraft, ship or satellite, as large as it goes."""

    def __init__(self, win, name, asker, browse):
        super().__init__(win, "Picture", 1000, 600)
        self.asker, self.browse = asker, browse
        self.v.addWidget(heading(name))
        self.view, self.by = QLabel("Looking for a picture…"), QLabel()
        for x in (self.view, self.by):
            x.setTextFormat(Qt.TextFormat.PlainText)
            x.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.view.setStyleSheet(f"background:{PANEL}; color:{DIM}")
        self.by.setStyleSheet(f"font-size:14px; color:{DIM}")
        self.v.addWidget(self.view, 1)
        self.v.addWidget(self.by)
        self.b_site, _ = self.buttons(None, ("Web page (W)", self.open_site), ("Close (Esc)", self.accept))
        self.b_site.setEnabled(False)
        self.b_site.setToolTip("Open the picture's own page in your browser")
        self.clock = QTimer(self)
        self.clock.timeout.connect(self.look)
        self.clock.start(200)
        self.look()

    def look(self):
        if not self.asker.done:
            return
        self.clock.stop()
        got, pic = self.asker.got, QPixmap()
        if not got.get("image"):
            self.view.setText(got.get("trouble") or "No picture of it was found.")
        elif not pic.loadFromData(got["image"]):
            self.view.setText("The picture can't be read.")
        else:
            self.view.setPixmap(pic.scaled(970, 460, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation))
            self.by.setText(got.get("by", ""))
        self.b_site.setEnabled(bool(got.get("link")))

    def done(self, r):
        self.clock.stop()
        super().done(r)

    def open_site(self):
        self.browse(self.asker.got["link"])
        self.accept()


def heading(name):
    head = QLabel(name)
    head.setTextFormat(Qt.TextFormat.PlainText)                 # names come from strangers
    head.setStyleSheet(f"font-size:20px; font-weight:600; color:{AMBER}")
    return head


class DetailsBox(Box):
    """Everything known about the picked row, larger. For aircraft, ships and satellites also facts and a picture from the internet, with a
    map under it. A click on either, or its key, closes this window and leaves in "then" what to open in its place: "picture", "map" or "signals"."""
    WIDE, HIGH = 400, 225

    def __init__(self, win, name, now, lookup=None, below=None, comment=None, signals=False):
        """now() gives the (name, value) pairs of the info box. lookup: (function of about.py, its arguments), or None.
        below: a function that makes a box with a map to show small, or None. comment: (reads it, edits it), or None.
        signals: whether there is a list of what it sends."""
        super().__init__(win, "Details", 1000 if lookup else 760, 600 if lookup else 560)
        self.now, self.comment, self.shown, self.then = now, comment, None, ""
        self.v.addWidget(heading(name))
        row = QHBoxLayout()
        self.v.addLayout(row, 1)
        self.view, self.by, self.below = QLabel("Looking for a picture…"), QLabel(), below() if below else None
        if lookup:
            side = QVBoxLayout()
            side.setSpacing(4)
            for x in (self.view, self.by):
                x.setTextFormat(Qt.TextFormat.PlainText)
                x.setAlignment(Qt.AlignmentFlag.AlignCenter)
                x.setWordWrap(True)
                x.setFixedWidth(self.WIDE)
                side.addWidget(x)
            self.view.setFixedHeight(self.HIGH)
            self.view.setStyleSheet(f"background:{PANEL}; color:{DIM}")
            self.view.installEventFilter(self)
            self.by.setStyleSheet(f"font-size:13px; color:{DIM}")
            if self.below:
                self.map = self.below.map
                self.map.setFixedWidth(self.WIDE)
                for b in self.map.bar:
                    b.hide()
                self.map.setCursor(Qt.CursorShape.PointingHandCursor)
                self.map.installEventFilter(self)
                side.addWidget(self.map, 1)
            else:
                side.addStretch()
            row.addLayout(side)
        self.text = paged(QTextBrowser())
        self.text.setStyleSheet(f"QTextBrowser {{ background:{PANEL}; border:0; padding:8px; font-size:16px }}")
        row.addWidget(self.text, 1)
        self.asker = about.Asker(*lookup) if lookup else None
        items = [("Comment (T)", self.edit)] if comment else []
        items += [("Picture (P)", lambda: self.go("picture"))] if lookup else []
        items += [(f"{self.below.WHAT} (M)", lambda: self.go("map"))] if self.below else []
        items += [("Signals (S)", lambda: self.go("signals"))] if signals else []
        made = self.buttons(None, *items, ("Close (Esc)", self.accept))
        self.b_pic = made[1 if comment else 0] if lookup else None
        if lookup:
            self.b_pic.setEnabled(False)
        self.pictured = not lookup
        self.clock = QTimer(self)
        self.clock.timeout.connect(self.look)
        self.clock.start(250)
        self.look()

    def go(self, what):
        self.then = what
        self.accept()

    def edit(self):
        self.comment[1]()
        self.look()

    def eventFilter(self, w, ev):
        """The two pictures are buttons. The small map can't be dragged."""
        kind = ev.type()
        if kind in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseMove, QEvent.Type.MouseButtonDblClick, QEvent.Type.Wheel):
            return True
        if kind == QEvent.Type.MouseButtonRelease:
            if w is not self.view:
                QTimer.singleShot(0, lambda: self.go("map"))
            elif self.b_pic.isEnabled():
                QTimer.singleShot(0, lambda: self.go("picture"))
            return True
        return super().eventFilter(w, ev)

    def done(self, r):
        self.clock.stop()
        if self.below:
            self.below.done(r)
            self.map.stop()
        super().done(r)

    @staticmethod
    def part(title, pairs):
        rows = "".join(f"<tr><td style='color:{DIM}; padding-right:14px'>{html.escape(str(k))}</td><td>{html.escape(str(v))}</td></tr>" for k, v in pairs if str(v))
        return f"<p style='color:{AMBER}; font-weight:600; margin:0 0 2px 0'>{title}</p><table cellspacing=0 cellpadding=3>{rows}</table><br>" if rows else ""

    def look(self):
        got = self.asker.got if self.asker and self.asker.done else None
        pairs = self.now()
        if not pairs and self.shown:                        # it left the list while the window is open
            pairs = self.shown[0]
        past = [p for p in pairs if p[0] in ("First heard ever", "Previous visit", "Detected")]
        said_so = [p for p in pairs if p[0] == "Message" and p[1]]                # of an APRS packet: what it is all about
        said = self.comment[0]() if self.comment else ""
        new = pairs, bool(got is not None), said
        if new != self.shown:
            self.shown = new
            facts = (got or {}).get("facts", [])
            wait = [("", "Looking it up…")] if self.asker and got is None else [("", got["trouble"])] if got and got.get("trouble") and not any(v for _, v in facts) else []
            bar = self.text.verticalScrollBar()
            at = bar.value()
            self.text.setHtml((f"<p style='color:{AMBER}; font-weight:600; margin:0 0 2px 0'>Message</p><p style='font-size:19px; margin:0 0 14px 3px'>{html.escape(str(said_so[0][1]))}</p>" if said_so else "") +
                              (self.part("About it", facts or wait) or self.part("About it", wait) if self.asker else "") +
                              self.part("Your own history", [*([("Your comment", said)] if said else []), *past]) + self.part("Now", [p for p in pairs if p not in past and p not in said_so]))
            bar.setValue(at)
        if got is not None and not self.pictured:
            self.pictured, pic = True, QPixmap()
            if not got.get("image"):
                self.view.setText("No picture of it was found.")
            elif not pic.loadFromData(got["image"]):
                self.view.setText("The picture can't be read.")
            else:
                self.view.setPixmap(pic.scaled(self.WIDE, self.HIGH, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation))
                self.view.setCursor(Qt.CursorShape.PointingHandCursor)
                self.by.setText(got.get("by", ""))
                self.b_pic.setEnabled(True)


class SignalsBox(Box):
    """What one satellite sends, and what can be done with each signal here."""
    ENTER = True

    def __init__(self, win, name, signals):
        super().__init__(win, "Signals", 1040, 440)
        self.signals, self.choice = signals, None
        head = QLabel(name)
        head.setTextFormat(Qt.TextFormat.PlainText)             # names come from strangers
        head.setStyleSheet(f"font-size:20px; font-weight:600; color:{AMBER}")
        self.v.addWidget(head)
        self.t = table(["Kind", "MHz", "Mode", "Description", "Here"], 3)
        self.usual = signals
        sortable(self.t, self.show_rows)
        self.show_rows()
        self.t.cellDoubleClicked.connect(lambda *_: self.go())
        self.v.addWidget(self.t, 1)
        note = QLabel("The list comes from SatNOGS, where volunteers report what they hear. Some satellites are silent for weeks, and most can only be heard while they are above you.")
        note.setWordWrap(True)
        self.v.addWidget(note)
        self.buttons(None, ("Open (Enter)", self.go), ("Close (Esc)", self.reject))
        self.t.setCurrentCell(0, 0)
        self.t.setFocus()
        QTimer.singleShot(0, lambda: fit(self.t))               # the text has its real size only once the window is there

    def show_rows(self):
        rows = [(k, f"{f / 1e6:.4f}", mode, text, sats.KINDS[k] if near or k == "Navigation" else "Out of this SDR's range") for k, f, mode, text, near in self.usual]
        rows, self.signals = arranged(self.t, rows, self.usual)
        fill(self.t, rows)

    def go(self):
        r = self.t.currentRow()
        if 0 <= r < len(self.signals):
            self.choice = self.signals[r]
            self.accept()


class PassesBox(Box):
    """The next passes of the satellites that send pictures. Enter waits for the picked one on Main."""
    ENTER = True
    LOW, HOURS = 15, 48
    SENDS = {hints.METEOR3: "Weather, always on", hints.METEOR4: "Weather, always on", hints.ISS: "Only during events", 57172: "Now and then"}

    def __init__(self, win, place):
        super().__init__(win, "Picture passes", 1080, 520)
        self.choice, self.rows, self.got = None, [], []
        self.t = table(["Satellite", "Rises", "Highest", "Height", "Sets", "Path", "Light", "Sends pictures"], 7)
        sortable(self.t, self.show_rows)
        self.t.cellDoubleClicked.connect(lambda *_: self.go())
        self.v.addWidget(self.t, 1)
        self.note = QLabel("Working out the passes.")
        self.note.setWordWrap(True)
        self.v.addWidget(self.note)
        self.buttons(None, ("Wait for it (Enter)", self.go), ("Close (Esc)", self.reject))
        self.t.setFocus()

        def work():
            try:
                self.got.append(sats.upcoming(list(self.SENDS), place, low=self.LOW, hours=self.HOURS))
            except (RuntimeError, ValueError, OSError):
                self.got.append([])
        threading.Thread(target=work, daemon=True).start()
        self.clock = QTimer(self)
        self.clock.timeout.connect(self.show_rows)
        self.clock.start(50)

    def show_rows(self):
        if not self.got:
            return
        self.clock.stop()
        self.rows = self.got[0]
        if not self.rows:
            self.note.setText("No passes are known. Press Update orbits (E) in the Satellites tab, with internet.")
            return
        clock = lambda t: time.strftime("%H:%M", time.localtime(t))
        rows = [(v["name"], "up now" if v["up"] else sats.day(v["rise"]), clock(v["best"]), f"{v['high']:.0f}°", clock(v["set"]), " → ".join(v["ways"]),
                       "Day" if v["day"] else "Night", self.SENDS.get(v["id"], "")) for v in self.rows]
        rows, self.rows = arranged(self.t, rows, self.rows, raw={c: [v[k] for v in self.rows] for c, k in ((1, "rise"), (2, "best"), (4, "set"))})
        fill(self.t, rows)
        for r, v in enumerate(self.rows):
            for c in range(self.t.columnCount()):               # orange: the ones worth going outside for
                self.t.item(r, c).setForeground(QColor(AMBER if v["high"] >= 30 else TEXT))
        self.note.setText(f"The next {self.HOURS} hours, from {self.LOW}° up. Orange ones climb above 30° and work best. Weather pictures are nicest by day.")
        self.t.setCurrentCell(0, 0)

    def go(self):
        r = self.t.currentRow()
        if 0 <= r < len(self.rows):
            self.choice = self.rows[r]
            self.accept()


class HistoryBox(Box):
    """Everything heard in every tab, also in earlier sessions."""
    ENTER = True
    ALL, SHOWN = "All tabs", 1000
    HEADS = history.SIGNALS, history.MESSAGES, history.COMMENTS
    WHEN = {"Any time": 0, "Last 24 hours": 1, "Last 7 days": 7, "Last 30 days": 30}
    LEAST = {"Any strength": None, "10 dB or more": 10, "20 dB or more": 20}

    def __init__(self, win):
        super().__init__(win, "Logbook", 1180, 600)
        self.h, self.hour, self.first = win.history, None, 0
        win.remember(True)
        self.h.q.join()
        top = QHBoxLayout()
        self.what, self.tab, self.find, self.when, self.strong, self.noted = QComboBox(), QComboBox(), QLineEdit(), QComboBox(), QComboBox(), QComboBox()
        self.what.addItems(["Signals", "Messages", "Comments"])
        self.tab.addItems([self.ALL, "Main", *win.sig.sources(), "Satellites", "Int.Rdo"])
        self.when.addItems(self.WHEN)
        self.strong.addItems(self.LEAST)
        self.noted.addItems(["Comment or not", "With a comment"])
        self.find.setPlaceholderText("Search  ( / )")
        for w in (self.what, self.when, self.tab, self.strong, self.noted):
            top.addWidget(w)
            w.currentIndexChanged.connect(self.all_hours)
        top.addWidget(self.find, 1)
        self.v.addLayout(top)
        self.bars = Bars("Heard each hour, the last 3 days. Click a bar to see only that hour", 96, True)
        self.bars.picked.connect(self.pick_hour)
        self.v.addWidget(self.bars)
        self.wait = QTimer(self)
        self.wait.setSingleShot(True)
        self.wait.timeout.connect(self.refresh)
        self.find.textChanged.connect(lambda: self.wait.start(250))
        self.tables = [table(c, None) for c in self.HEADS]
        for t in self.tables:
            self.v.addWidget(t, 1)
            t.cellDoubleClicked.connect(self.edit)
            sortable(t, self.refresh)
        self.note = QLabel()
        self.note.setWordWrap(True)
        self.v.addWidget(self.note)
        self.buttons(("Comment (T)", lambda: self.edit(self.tables[self.what.currentIndex()].currentRow(), 0)), ("Export (X)", self.export), ("Export all (A)", self.export_all), ("Clear (Del)", self.clear), None,
                     ("Tune to it (Enter)", self.tune), ("Close (Esc)", self.accept))
        QShortcut(QKeySequence("/"), self, self.find.setFocus)
        self.tables[0].setFocus()                   # so that a letter is a shortcut until you go to the search line
        self.refresh()

    def picked(self):
        return "" if self.tab.currentText() == self.ALL else self.tab.currentText(), self.find.text()

    def limits(self):
        """What is asked of the history besides the tab and the words."""
        if self.hour is not None:
            since, until = self.hour * 3600, (self.hour + 1) * 3600
        else:
            days = self.WHEN[self.when.currentText()]
            since, until = time.time() - days * 86400 if days else 0, 0
        return dict(since=since, until=until, least=self.LEAST[self.strong.currentText()], noted=self.noted.currentIndex() == 1)

    def all_hours(self, *_):
        self.hour = None
        self.refresh()

    def pick_hour(self, i):
        self.hour = None if self.hour == self.first + i else self.first + i
        self.refresh()

    def refresh(self, *_):
        i = self.what.currentIndex()
        for k, t in enumerate(self.tables):
            t.setVisible(k == i)
        self.strong.setEnabled(i == 0)
        self.noted.setEnabled(i == 0)
        self.first = int(time.time() // 3600) - 71
        n = self.h.hours(self.picked()[0], self.first * 3600)
        clock = lambda h: time.localtime(h * 3600)
        self.bars.put([(n.get(self.first + k, 0) ** 0.5, CYAN) for k in range(72)], marks=[(k, time.strftime("%a %H:00", clock(self.first + k))) for k in range(72) if clock(self.first + k).tm_hour % 12 == 0],
                      lit=None if self.hour is None else self.hour - self.first)
        t = self.tables[i]
        rows, self.keys = self.reader(i)(*self.picked(), -1 if t.by else self.SHOWN, True, **self.limits())     # sorted: out of everything, not only the newest
        rows, self.keys = (x[:self.SHOWN] for x in arranged(t, rows, self.keys))
        fill(t, rows)
        if rows and self.tables[i].currentRow() < 0:
            self.tables[i].setCurrentCell(0, 0)
        n, m = self.h.count()
        self.note.setText((f"The {'first' if t.by else 'newest'} {self.SHOWN} are shown. Export saves them all. " if len(rows) == self.SHOWN else "") +
                          f"{n:,} signals and {m:,} messages, {self.h.size() / 1e6:.1f} MB, on this computer only, in {self.h.path}. " + self.h.note)

    def reader(self, i):
        return (self.h.signals, self.h.messages, self.h.commented)[i]

    def edit(self, r, _):
        """The comment on a signal."""
        if not 0 <= r < len(self.keys):
            return
        if self.keys[r][0] in ("Main", "GPS"):
            self.note.setText("Comments go on what the tabs hear. A channel on Main has its own, in Lists, Edit." if self.keys[r][0] == "Main" else "GPS satellites have no comments.")
        elif CommentBox(self.win, *self.keys[r]).exec():
            self.refresh()

    def tune(self):
        """Go to the picked signal's frequency on Main."""
        i = self.what.currentIndex()
        r = self.tables[i].currentRow()
        if i or not 0 <= r < len(self.keys):
            self.note.setText("Pick one under Signals to tune to it.")
            return
        f = history.number(self.tables[0].item(r, history.SIGNALS.index("MHz")).text())[0]
        if not f or not ch.RANGE[0] <= f * 1e6 <= ch.RANGE[1]:
            self.note.setText(f"This SDR covers {self.win.reach()}." if f else "Its frequency isn't known.")
            return
        self.win.go_tab(None)
        self.win.tune_free(round(f * 1e6), ch.map_mode("", f * 1e6))
        self.accept()

    def save(self, *what):
        paths = []
        try:
            for name, header, rows in what:
                paths.append(os.path.basename(record.save_table(name, header, rows)))
        except OSError as e:
            self.warn("Not exported", e.strerror)
            return
        self.note.setText(f"Saved {' and '.join(paths)} in {record.folder('Logs')}. They are also under Files.")

    def export(self):
        i, (tab, text) = self.what.currentIndex(), self.picked()
        name = f"History {self.what.currentText().lower()} {tab}".strip()
        self.save((name, self.HEADS[i], self.reader(i)(tab, text, **self.limits())))

    def export_all(self):
        self.save(("History signals", history.SIGNALS, self.h.signals()), ("History messages", history.MESSAGES, self.h.messages()),
                  *([("History comments", history.COMMENTS, self.h.commented())] if self.h.comments else []))

    def clear(self):
        if self.ask("Clear the logbook?", "Delete everything that was heard, in every tab? This can't be undone. Your comments and the files you exported stay."):
            self.h.clear()
            self.win.sig.aprs.forget()
            self.win.sig.lora.forget()
            self.win.heard.clear()
            self.refresh()
