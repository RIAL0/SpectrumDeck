"""The Setup window: everything that isn't the radio itself, in one place. A page is made when you first open it, and only works while you look at it."""
import json
import os
import threading
import time
from dataclasses import replace

from PyQt6.QtCore import QRectF, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QKeySequence, QPainter, QShortcut
from PyQt6.QtWidgets import (QAbstractScrollArea, QComboBox, QDialog, QFileDialog, QGridLayout, QHBoxLayout, QInputDialog, QLabel, QLineEdit, QStackedWidget, QTextBrowser,
                             QVBoxLayout, QWidget)

from . import __version__, alerts, backup, channels as ch, devices, learn, mac, power, record, sats, system, theme
from .dialogs import Box, HistoryBox, KeyButton, KeysBox, ListsBox, RecordingsBox, Table, arranged, fill, open_folder, paged, sortable, start, table
from .learn import Page
from .parts import Card, Rows, Seg, Switch, framed, say, veil
from .theme import AMBER, BG, CYAN, DIM, GREEN, LINE, PANEL, RAISED, RED, TEXT


class Side(QWidget):
    """The tabs down the left, with their keys."""
    picked = pyqtSignal(str)
    WIDE, ROW, HEAD = 168, 29, 26

    def __init__(self):
        super().__init__()
        self.now, self.over, self.spots = "", "", []
        self.setFixedWidth(self.WIDE)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        y = 8
        for group, pages in GROUPS:
            self.spots.append((y, self.HEAD, group, None))
            y += self.HEAD
            for name in pages:
                self.spots.append((y, self.ROW, name, PAGES[name][0]))
                y += self.ROW

    def at(self, y):
        return next((n for top, high, n, key in self.spots if key and top <= y < top + high), "")

    def mousePressEvent(self, ev):
        if self.at(ev.position().y()):
            self.picked.emit(self.at(ev.position().y()))

    def mouseMoveEvent(self, ev):
        over = self.at(ev.position().y())
        if over != self.over:
            self.over = over
            self.setCursor(Qt.CursorShape.PointingHandCursor if over else Qt.CursorShape.ArrowCursor)
            self.update()

    def leaveEvent(self, _):
        self.over = ""
        self.update()

    def focusInEvent(self, _):
        self.update()

    def focusOutEvent(self, _):
        self.update()

    def paintEvent(self, _):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(BG))
        here = self.window().focusWidget() is self
        for i, words in enumerate(("Up, Down: page", "Right: into its list") if here else ("Left: back to here",)):
            say(p, 14, self.height() - 34 + i * 18, words, DIM, 12)
        for y, high, name, key in self.spots:
            if key is None:
                say(p, 14, y + 18, name, DIM, 12)
                continue
            now = name == self.now
            if now or name == self.over:
                p.fillRect(QRectF(0, y, self.WIDE - 1, high), QColor(RAISED if now else PANEL))
            if now:
                p.fillRect(QRectF(0, y, 4, high), QColor(AMBER))
                if here:                                        # the arrows go through these now
                    p.setPen(QColor(AMBER))
                    p.drawRect(QRectF(0.5, y + 0.5, self.WIDE - 2, high - 1))
            say(p, 14, y + 19, name, AMBER if now else TEXT, 15)
            say(p, self.WIDE - 9, y + 19, key, AMBER, 12, right=True)
        p.fillRect(QRectF(self.WIDE - 1, 0, 1, self.height()), QColor(LINE))


class SetupBox(QDialog):
    """The window with the tabs. win.setup points at it while it is open."""

    def __init__(self, win, page="SDR", part=None, go_in=True):
        super().__init__(win)
        self.win, self.pages, self.now = win, {}, None
        self.setWindowTitle("Setup")
        self.setObjectName("setup")
        self.setStyleSheet(f"#setup {{ border:2px solid {LINE} }}")
        self.resize(min(1224, win.width() - 24), min(622, win.height() - 24))
        h = QHBoxLayout(self)
        h.setContentsMargins(2, 2, 2, 2)
        h.setSpacing(0)
        self.side, self.stack = Side(), QStackedWidget()
        self.side.picked.connect(lambda name: self.show_page(name, go_in=False))
        h.addWidget(self.side)
        inner = QVBoxLayout()
        inner.setContentsMargins(16, 12, 16, 12)
        inner.addWidget(self.stack)
        h.addLayout(inner, 1)
        for name, (key, _) in PAGES.items():
            QShortcut(QKeySequence(key.replace("⇧", "Shift+")), self, lambda n=name: self.show_page(n))
        self.show_page(page, part, go_in)

    def show_page(self, name, part=None, go_in=True):
        """part: which of the page's own tabs. go_in: the arrows go through the page's list, or else through the pages."""
        if name not in PAGES:
            return
        if self.now and name != self.side.now:
            self.now.leaving()
        if name not in self.pages:
            self.pages[name] = PAGES[name][1](self.win).inside(self)
            self.stack.addWidget(self.pages[name])
        page = self.now = self.pages[name]
        self.side.now = name
        self.side.update()
        self.stack.setCurrentWidget(page)
        if part:
            page.show_part(part)
        page.entering()
        page.refit()
        QTimer.singleShot(0, page.refit)
        self.setWindowTitle(f"Setup: {name}")
        self.aim(go_in)

    def inner(self):
        """What the arrows go through on this page, or None."""
        page = self.now.now if isinstance(self.now, Tabs) else self.now
        if isinstance(page, learn.SignalsPage):
            return page
        return next((w for w in page.findChildren(QAbstractScrollArea) if isinstance(w, (Table, QTextBrowser)) and w.isVisibleTo(page)), None)

    def aim(self, go_in):
        """Give the arrows to the page's list, or to the pages on the left."""
        for w in self.now.findChildren(QAbstractScrollArea):
            w.installEventFilter(self)
        to = self.inner() if go_in else None
        if isinstance(to, learn.SignalsPage):
            to.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        (to or self.side).setFocus()
        self.side.update()

    def eventFilter(self, w, ev):
        if ev.type() == ev.Type.KeyPress and ev.key() == Qt.Key.Key_Left and w.window() is self:       # a list would keep it to itself
            self.aim(False)
            return True
        return super().eventFilter(w, ev)

    def keyPressEvent(self, ev):
        """The arrows that nothing on the page took."""
        k, names = ev.key(), list(PAGES)
        if k in (Qt.Key.Key_Up, Qt.Key.Key_Down):
            i = names.index(self.side.now) + (1 if k == Qt.Key.Key_Down else -1)
            if 0 <= i < len(names):
                self.show_page(names[i], go_in=False)
        elif k in (Qt.Key.Key_Left, Qt.Key.Key_Right):
            self.aim(k == Qt.Key.Key_Right)
        else:
            super().keyPressEvent(ev)

    def showEvent(self, ev):
        super().showEvent(ev)
        veil(self, theme.NAME == "Night")

    def done(self, r):
        if self.now:
            self.now.leaving()
        self.win.save_settings()
        super().done(r)


class Tabs(Box):
    """A page with tabs of its own along the top. Their keys are the numbers."""

    def __init__(self, win, title, parts):
        """parts: {name: what makes it}"""
        super().__init__(win, title, 1024, 580)
        self.makers, self.made, self.now = parts, {}, None
        top = QHBoxLayout()
        self.tabs = {}
        for i, name in enumerate(parts, 1):
            b = self.tabs[name] = KeyButton(f"{name} ({i})")
            b.setAutoDefault(False)
            b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            b.setCheckable(True)
            b.clicked.connect(lambda _, n=name: self.show_part(n))
            QShortcut(QKeySequence(str(i)), self, b.click)
            top.addWidget(b)
        self.row = list(self.tabs.values())
        top.addStretch()
        self.stack = QStackedWidget()
        self.v.addLayout(top)
        self.v.addWidget(self.stack, 1)

    def show_part(self, name):
        if self.now and name != self.shown:
            self.now.leaving()
        if name not in self.made:
            self.made[name] = self.makers[name](self.win).inside(self, False)
            self.stack.addWidget(self.made[name])
        self.now, self.shown = self.made[name], name
        for n, b in self.tabs.items():
            b.setChecked(n == name)
        self.stack.setCurrentWidget(self.now)
        self.now.entering()
        self.sub(self.now.under)
        self.now.refit()
        QTimer.singleShot(0, self.now.refit)
        if self.host and self.host.now is self:
            self.host.aim(not self.host.side.hasFocus())

    def entering(self):
        if self.now is None:
            self.show_part(next(iter(self.tabs)))
        else:
            self.now.entering()

    def leaving(self):
        if self.now:
            self.now.leaving()


# ---------------------------------------------------------------- the radio
class SdrPage(Page):
    ENTER, beat = True, 2000

    def __init__(self, win):
        super().__init__(win, "SDR")
        e = win.engine
        self.t = table(["", "SDR", "Range", "State"], 1)
        self.t.gap = 14
        self.t.setMaximumHeight(172)
        self.t.cellDoubleClicked.connect(lambda *_: self.use())
        self.v.addWidget(self.t)
        r = Rows()
        self.gain = Seg({"Auto": "auto", "By hand": "manual"}, e.gain_mode, self.set_gain)
        self.gains = QComboBox()
        self.gains.setFixedWidth(100)
        self.gains.activated.connect(lambda: e.set_gain("manual", self.gains.currentData()))
        r.add("Gain", "Auto suits most signals. By hand is for when a strong station nearby gets in the way", self.gain, self.gains)
        self.rate = Seg({"1.2 MHz": 1200000, "2.4 MHz": 2400000}, e.fs, win.set_rate)
        r.add("Spectrum seen at once", "Less is easier on the processor", self.rate)
        self.ppm = Seg({"−": -1, "0 ppm": 0, "+": 1}, 0)
        self.ppm.changed.connect(self.step_ppm)
        self.ppm_note = r.add("Frequency correction", "How far off the SDR's clock is, in parts per million", self.ppm)
        self.bias = Switch(e.bias, self.set_bias)
        r.add("Power to the antenna plug (bias tee)", "Only for an amplifier or antenna that asks for it. Off is safe. It goes off again when the radio or the app does", self.bias)
        r.add("Turn the radio off when idle", "After this long on Main with no signal and nothing pressed. Saves about 1.5 W",
              Seg({"Never": 0, "10 min": 10, "30 min": 30}, win.settings.get("idle_off", 0), self.keep("idle_off")))
        self.v.addWidget(r)
        self.note = QLabel()
        self.note.setWordWrap(True)
        self.v.addWidget(self.note)
        self.v.addStretch()
        self.b_name = self.buttons(("Measure (M)", self.measure), ("Name (N)", self.name), None, ("Select (Enter)", self.use), ("Close (Esc)", self.accept))[1]
        self.keys, self.errors, self.until, self.looking = [], [], 0, False
        self.found = [("internal", "HackerGadgets AIO v2 (internal), 0.1 to 1766 MHz")] if devices.board() else []
        self.show_ppm()
        self.t.setFocus()

    def entering(self):
        super().entering()
        self.even()

    def look(self):
        """Which SDRs there are. Asking takes a moment, so it is done beside the window."""
        if not self.looking:
            self.looking = True

            def work():
                try:
                    self.found = devices.choices()
                finally:
                    self.looking = False
            threading.Thread(target=work, daemon=True).start()
        self.show_rows()

    def show_rows(self):
        e, seen = self.win.engine, self.win.settings.setdefault("sdrs", {})
        now = {}
        for key, label in self.found:
            name, _, reach = label.rpartition(", ")
            now[key] = name.replace("(internal)", "(built in)"), reach.split(" (serial")[0]
        for key, about in now.items():
            if key != "internal":
                seen[key] = list(about)
                old = f"{key.partition(':')[0]}:{devices.split(key)[0]}"           # how 4.3 and before kept it
                if old != key and seen.get(old, [None])[0] == about[0]:
                    del seen[old]
        rows, keys = [], []
        for key, about in {**now, **{k: v for k, v in seen.items() if k not in now}}.items():
            used = key == e.source
            state = ("In use" if e.radio_on else "Chosen. The radio is off") if used and not e.status else e.status or "Chosen" if used else "Plugged in" if key in now and key != "internal" else "Built in" if key in now else "Not plugged in"
            rows.append(("●" if used else "○", *about, state))
            keys.append(key)
        first, self.keys = not self.keys, keys
        fill(self.t, rows)
        if first:
            self.t.setCurrentCell(next((i for i, k in enumerate(keys) if k == e.source), 0), 0)
        self.gain.put(e.gain_mode)
        self.gain.setEnabled(not e.dev.hf)
        want = [round(g) for g in e.dev.gains]
        if [self.gains.itemData(i) for i in range(self.gains.count())] != want:
            self.gains.clear()
            for g in want:
                self.gains.addItem(f"{g / 10:g} dB", g)
        self.gains.setEnabled(e.gain_mode != "auto" and not e.dev.hf)
        if not self.gains.view().isVisible() and want:
            self.gains.setCurrentIndex(min(range(len(want)), key=lambda i: abs(want[i] - e.gain)))
        self.rate.put(e.fs)
        self.rate.setEnabled(len(e.dev.rates) > 1)
        self.bias.put(e.bias)

    def use(self):
        r = self.t.currentRow()
        if not 0 <= r < len(self.keys) or self.keys[r] == self.win.engine.source:
            return
        if self.t.item(r, 3).text() == "Not plugged in":
            self.note.setText("Plug it in first. It shows up here by itself.")
            return
        self.win.change_source(self.keys[r])
        self.note.setText(self.win.notice)
        self.show_rows()

    def name(self):
        """Call the picked radio what you like. Many say only what chip is in them."""
        r = self.t.currentRow()
        if not 0 <= r < len(self.keys) or self.keys[r] == "internal":
            self.note.setText("Pick a USB radio in the list first." if len(self.keys) else "Plug a radio in first.")
            return
        me, now = devices.radio(self.keys[r]), self.t.item(r, 1).text().replace(" with HF direct sampling", "")
        text, ok = QInputDialog.getText(self, "Name this radio", "What do you call it? Leave it empty for the name it gives itself.", text=now)
        if ok:
            self.call(me, text)

    def call(self, me, text):
        names, text = self.win.settings.setdefault("sdr_names", {}), " ".join(text.split())[:40]
        if text:
            names[me] = text
        else:
            names.pop(me, None)
        devices.NAMES.clear()
        devices.NAMES.update(names)
        e, seen = self.win.engine, self.win.settings.setdefault("sdrs", {})
        for key in [k for k in seen if devices.radio(k) == me]:
            if text:
                seen[key][0] = text + (" with HF direct sampling" if key.startswith("rtlhf:") else "")
        if devices.radio(e.source) == me:
            e.dev.name = text or e.dev.name
        self.note.setText(f"It is called {text} now." if text else "It has its own name again.")
        self.look()

    def set_gain(self, how):
        self.win.engine.set_gain(how) if how == "auto" else self.win.engine.set_gain(how, self.win.engine.gain)
        self.show_rows()

    def set_bias(self, on):
        """Off at every start, and never on without this warning."""
        e = self.win.engine
        if on and not self.ask("Power on the antenna plug?", "This puts about 4.5 V (3.3 V on a HackRF) on the antenna plug.\n\nTurn it on only when an amplifier or active antenna that asks for it is connected. "
                               "With anything else it can damage the antenna or what is on the cable, and some antennas short it out.\n\nIs the right one connected?"):
            on = False
        if on and not e.set_bias(True):
            self.note.setText("It can't be turned on. The radio has to be on, and some SDRs don't have it.")
        elif not on:
            e.set_bias(False)
        self.bias.put(e.bias)
        if e.bias:
            self.note.setText("There is power on the antenna plug now. Turn it off before you change the antenna.")

    def show_ppm(self):
        self.ppm.items[1] = f"{self.win.engine.ppm:+d} ppm" if self.win.engine.ppm else "0 ppm", 0
        self.ppm.at = 1
        self.ppm.updateGeometry()
        self.ppm.update()

    def step_ppm(self, by):
        self.set_ppm(self.win.engine.ppm + by)

    def set_ppm(self, v):
        self.win.settings["ppm"] = int(min(max(v, -150), 150))
        self.win.engine.set_ppm(self.win.settings["ppm"])
        self.show_ppm()

    def measure(self):
        """Compare what is on Main with where it should be."""
        i, e = self.win.inst, self.win.engine
        if self.until:
            return
        if e.scan or e.mode not in ("WFM", "FM", "NFM") or not i.fr or i.fr["snr"] < 20 or i.fr["ferr"] is None:
            self.note.setText("First tune to a strong station on Main that you trust, such as an FM radio station, and stay on it. Then press Measure here.")
            return
        self.errors, self.until = [], time.time() + 8
        self.note.setText("Measuring for 8 seconds")
        self.reader = QTimer(self)
        self.reader.timeout.connect(self.sample)
        self.reader.start(100)

    def sample(self):
        i, e = self.win.inst, self.win.engine
        if i.fr and i.fr["ferr"] is not None and i.fr["freq"] == e.freq:
            self.errors.append(i.fr["ferr"])
        if time.time() < self.until:
            return
        self.reader.stop()
        self.until = 0
        if len(self.errors) < 20:
            self.note.setText("The signal went away. Try again on a steadier one.")
            return
        off = sorted(self.errors)[len(self.errors) // 2]
        more = -round(off / e.freq * 1e6)
        self.note.setText(f"{e.label} came in {abs(off):.0f} Hz too {'high' if off > 0 else 'low'}: " + (f"corrected by {more:+d} ppm." if more else "that is right as it is."))
        if more:
            self.set_ppm(e.ppm + more)


class AlertsPage(Page):
    beat = 3000

    def __init__(self, win):
        super().__init__(win, "Alerts")
        self.a, both, r = win.alerts, QHBoxLayout(), Rows(45)
        for key, (title, sub, choices, _) in alerts.KINDS.items():
            w = Seg(choices, self.a.value(key), lambda v, k=key: self.put(k, v), 13, 28) if len(choices) > 2 else Switch(self.a.value(key), lambda on, k=key: self.put(k, int(on)))
            if key == "craft":
                self.names = QLineEdit(win.settings.get("look_out", ""))
                self.names.setPlaceholderText("QFA401, DEMO FERRY")
                self.names.setFixedWidth(180)
                self.names.textChanged.connect(self.keep("look_out"))
                r.add(title, sub, self.names, w)
            else:
                r.add(title, sub, w)
        if os.path.isdir(power.BATTERY):
            r.add("Battery low", f"The app always turns the radio off at {power.VOLT_STOP:g} V", Seg(alerts.BATTERY, win.guard.warn, self.battery, 13, 28))
        r.add("How long it stays up", "A click on it goes there", Seg(alerts.STAY, win.settings.get("alert_stay", 30), self.keep("alert_stay"), 13, 28))
        r.add("How to tell you", "No beep while the sound is muted", Seg({"Message": 0, "Message and beep": 1}, win.settings.get("alert_beep", 0), self.keep("alert_beep"), 13, 28))
        both.addWidget(r, 6)
        side = framed(QWidget())
        v = QVBoxLayout(side)
        v.setContentsMargins(10, 8, 10, 10)
        head = QLabel("Past alerts")
        head.setStyleSheet(f"font-size:13px; color:{DIM}; background:{PANEL}")
        self.log = paged(QTextBrowser())
        self.log.setStyleSheet(f"QTextBrowser {{ background:{PANEL}; border:0; font-size:14px }}")
        v.addWidget(head)
        v.addWidget(self.log, 1)
        both.addWidget(side, 4)
        self.v.addLayout(both, 1)
        self.buttons(("Test (T)", self.test), ("Clear (Del)", self.clear), None, ("Close (Esc)", self.accept))
        self.seen = None
        self.log.setFocus()

    def put(self, key, v):
        self.a.put(key, v)
        if key == "iss":
            self.win.show_iss()
        if key == "fav":
            self.win.watch_levels()

    def battery(self, v):
        self.win.settings["battery_warn"] = self.win.guard.warn = v

    def test(self):
        self.win.alert("test", "This is what an alert looks like")
        self.look()

    def look(self):
        from html import escape
        now = len(self.a.log.rows), self.a.log.rows[-1] if self.a.log.rows else None
        if now == self.seen:
            return
        self.seen, day, out = now, "", []
        for t, kind, text in reversed(self.a.log.rows):
            d = time.strftime("%A %d %B", time.localtime(t))
            if d != day:
                day = d
                out.append(f"<p style='color:{DIM}; margin:8px 0 2px 0'>{d}</p>")
            out.append(f"<p style='margin:0 0 7px 0'><span style='color:{AMBER}'>{time.strftime('%H:%M', time.localtime(t))}</span>&nbsp; {escape(text)}</p>")
        self.log.setHtml("".join(out) or f"<p style='color:{DIM}'>None yet. Every alert is kept here with its time.</p>")

    def clear(self):
        if self.a.log.rows and self.ask("Clear past alerts?", "Delete the list of past alerts? This can't be undone."):
            self.a.log.clear()
            self.look()


# ---------------------------------------------------------------- your data
class EditBox(Box):
    """The channels of one list, with everything about the picked one beside them."""

    def __init__(self, win):
        super().__init__(win, "Edit")
        both, left = QHBoxLayout(), QVBoxLayout()
        self.pick = QComboBox()
        self.pick.activated.connect(lambda _: self.fill_list())
        self.t = table(["Channel", "MHz", "Mode"], 0)
        self.t.currentCellChanged.connect(lambda r, *_: self.show_channel(r))
        sortable(self.t, lambda: self.fill_list(self.c, False), False)
        left.addWidget(self.pick)
        left.addWidget(self.t, 1)
        both.addLayout(left, 10)
        side = framed(QWidget())
        v = QVBoxLayout(side)
        v.setContentsMargins(12, 6, 12, 8)
        side.setStyleSheet(side.styleSheet() + f" #card QWidget {{ background:{PANEL} }} #card QLineEdit {{ background:{RAISED} }}")
        r = self.rows = Rows(46)
        self.name, self.freq, self.said = QLineEdit(), QLineEdit(), QLineEdit()
        for x in (self.name, self.freq, self.said):
            x.setFixedWidth(280)
            x.returnPressed.connect(self.save)
        self.mode = Seg(ch.MODES, "NFM", lambda _: None, 13, 28)
        self.width = Seg({"By mode": None, "Auto": "auto", "As now": "now"}, None, None, 13, 28)
        self.squelch = Seg({"As Main": None, "As now": "now"}, None, None, 13, 28)
        self.skip, self.fav = Switch(False), Switch(False)
        r.add("Name", "", self.name)
        r.add("Frequency, MHz", "", self.freq)
        r.add("Mode", "", self.mode)
        r.add("Comment", "", self.said)
        self.width_note = r.add("Bandwidth", " ", self.width)
        self.sql_note = r.add("Squelch", " ", self.squelch)
        r.add("Leave out when scanning", "", self.skip)
        r.add("Favourite", "", self.fav)
        v.addWidget(r)
        v.addStretch()
        both.addWidget(side, 13)
        self.v.addLayout(both, 1)
        self.note = QLabel()
        self.v.addWidget(self.note)
        self.buttons(("New (N)", self.new), ("Move (M)", self.move_it), ("Delete (Del)", self.delete), None, ("Save (S)", self.save), ("Close (Esc)", self.accept))
        self.c, self.chans = None, []
        self.reload()
        self.t.setFocus()

    def reload(self, name=None, c=None):
        name = name or self.pick.currentText() or self.win.pick.currentText()
        names = list(ch.files(self.win.folder))
        self.pick.clear()
        self.pick.addItems(names)
        now = c or self.win.chan()
        if name not in names:                       # All lists, or one of a radio's own
            name = ch.title(now.path) if now and now.path else names[0] if names else ""
        self.pick.setCurrentText(name)
        self.fill_list(now)

    def fill_list(self, want=None, show=True):
        """show: put the picked channel in the boxes. Sorting leaves them, because you may be typing there."""
        self.chans = list(self.win.lists.get(self.pick.currentText(), []))
        rows, self.chans = arranged(self.t, [(c.name, f"{c.freq / 1e6:.4f}", c.mode) for c in self.chans], self.chans)
        self.t.blockSignals(True)
        self.t.setRowCount(0)
        fill(self.t, rows)
        k = next((i for i, c in enumerate(self.chans) if want and abs(c.freq - want.freq) < 1 and (c.name == want.name or not want.name)), next((i for i, c in enumerate(self.chans) if want and abs(c.freq - want.freq) < 1), 0))
        self.t.setCurrentCell(k if self.chans and (show or want) else -1, 0)
        self.t.blockSignals(False)
        if show:
            self.show_channel(self.t.currentRow())

    def entering(self):
        self.reload()

    def show_channel(self, r):
        self.show_one(self.chans[r] if 0 <= r < len(self.chans) else None)

    def show_one(self, c):
        self.c = c
        own = self.win.own(c.freq) if c else {}
        self.name.setText(c.name if c else "")
        self.freq.setText(f"{c.freq / 1e6:.6f}".rstrip("0").rstrip(".") if c else "")
        self.said.setText(c.comment if c else "")
        self.mode.put(c.mode if c else "NFM")
        w, s, e = own.get("bw"), own.get("sql"), self.win.engine
        self.width.items[2] = (ch.width_words(w) if w and w != "auto" else f"Now: {ch.width_words(e.bw)}"), "now"
        self.width.at = {None: 0, "auto": 1}.get(w, 2)
        self.width_note.setText("Used every time you go to this channel")
        self.squelch.items[1] = (f"{s} dB" if s else "Off" if s == 0 else f"Now: {self.win.sql} dB"), "now"
        self.squelch.at = int(s is not None)
        self.sql_note.setText("Its own level, for a noisy channel or a weak one")
        for x in (self.width, self.squelch):
            x.updateGeometry()
            x.update()
        self.skip.put(c.skip if c else False)
        self.fav.put(bool(c) and round(c.freq) in self.win.favs)

    def new(self):
        """A channel of the frequency on Main, not saved yet."""
        e = self.win.engine
        self.show_one(None)
        self.freq.setText(f"{e.freq / 1e6:.6f}".rstrip("0").rstrip("."))
        self.mode.put(e.mode)
        self.note.setText(f"A new channel for {self.pick.currentText()}. Give it a name, then save it.")
        self.name.setFocus()

    def save(self):
        try:
            f = round(float(self.freq.text().replace(",", ".")) * 1e6)
            if not 0 < f < 7e9:
                raise ValueError
        except ValueError:
            return self.warn("Not saved", "Type the frequency in MHz, such as 156.8")
        old, name = self.c, self.pick.currentText()
        band = ch.pick_of(f)
        c = replace(old, name=self.name.text().strip() or f"{f / 1e6:.4f}", freq=f, mode=self.mode.value(), skip=self.skip.on, comment=self.said.text().strip()) if old else \
            ch.Channel(self.name.text().strip() or f"{f / 1e6:.4f}", f, self.mode.value(), step=band[7] if band else 12500.0, skip=self.skip.on, comment=self.said.text().strip())
        try:
            if old:
                ch.edit_csv(old, c)
            else:
                ch.append_csv(ch.files(self.win.folder)[name], c)
            if self.fav.on != (f in self.win.favs) and name != ch.FAVS:
                ch.toggle_fav(self.win.folder, c, self.win.lists.get(ch.FAVS, []))
        except (OSError, ValueError, KeyError) as e:
            return self.warn("Not saved", str(e))
        own = self.win.own(old.freq) if old else {}
        bw = {"now": own.get("bw") if own.get("bw") not in (None, "auto") else ch.width_for(c.mode, self.win.engine.bw)}.get(self.width.value(), self.width.value())
        sql = None if self.squelch.value() is None else own.get("sql", self.win.sql)
        self.win.set_own(f, bw=bw, sql=sql, skip=None)
        self.win.reload(self.win.pick.currentText())
        if next((x.skip for x in self.win.lists.get(name, []) if round(x.freq) == f), c.skip) != c.skip:     # its file has no column for that
            self.win.set_own(f, bw=bw, sql=sql, skip=c.skip)
            self.win.reload(self.win.pick.currentText())
        self.reload(name, c)
        self.note.setText(f"Saved {c.name} in {name}.")
        self.t.setFocus()

    def move_it(self):
        c, here = self.c, self.pick.currentText()
        names = [n for n in ch.files(self.win.folder) if n != here]
        if not c or not names:
            return
        to, ok = QInputDialog.getItem(self, "Move", f"Move {c.name} from {here} to:", names, 0, False)
        if not ok:
            return
        try:
            ch.append_csv(ch.files(self.win.folder)[to], c)
            ch.edit_csv(c, None)
        except (OSError, ValueError) as e:
            return self.warn("Not moved", str(e))
        self.win.reload(self.win.pick.currentText())
        self.reload(here)
        self.note.setText(f"Moved {c.name} to {to}.")

    def delete(self):
        c, here = self.c, self.pick.currentText()
        if not c or not self.ask("Delete channel?", f'Delete "{c.name}" from {here}? The list as it is now is kept under Old ones.'):
            return
        try:
            ch.backup(c.path)
            ch.edit_csv(c, None)
        except (OSError, ValueError) as e:
            return self.warn("Not deleted", str(e))
        self.win.reload(self.win.pick.currentText())
        self.reload(here)
        self.note.setText(f"Deleted {c.name} from {here}.")


# ---------------------------------------------------------------- the app
class GeneralPage(Page):
    def __init__(self, win):
        super().__init__(win, "General")
        s, r = win.settings, Rows(50)
        self.theme = Seg(list(theme.THEMES), s.get("theme", "Amber"), self.set_theme)
        self.about = r.add("Theme", " ", self.theme)
        r.add("Waterfall colours", "For the spectrum and the waterfall, everywhere. They show strength: weak at the left of the scale, strong at the right", Seg(list(theme.MAPS), s.get("fall_colours", "Blue to orange"), self.colours))
        r.add("Waterfall speed", "Only how fast the picture moves. What you hear and what is found stay the same", Seg({"Slow": "slow", "Normal": "normal", "Fast": "fast"}, s.get("fall_speed", "normal"), self.speed))
        r.add("Hide my position on every screen", "For photos and sharing. The app still uses it", Switch(s.get("hide_place"), self.hide_place))
        r.add("Opens with", "", Seg({"Last channel": "last", "A favourite": "fav", "Scanning": "scan"}, s.get("opens", "last"), self.keep("opens")))
        r.add("Restart the sound when it hangs", "Unplugging a sound adapter can freeze the computer's sound system. Other programs that play sound stop for a moment", Switch(s.get("sound_mend", True), self.mend))
        self.kept = r.add("Keep a history", " ", Switch(win.history.on, self.history))
        lit = bool(system.screens())
        w = Switch(s.get("dim", True), self.keep("dim"))
        w.setEnabled(lit)
        r.add("Dim the screen while only listening", "After 5 minutes without a key or the trackball. Saves battery" if lit else "This screen's light can't be changed from here", w)
        self.v.addWidget(r)
        self.v.addStretch()
        self.buttons(None, ("Close (Esc)", self.accept))
        self.set_about(s.get("theme", "Amber"))

    def look(self):
        n, m = self.win.history.count()
        self.kept.setText(f"{n:,} signals and {m:,} messages, {self.win.history.size() / 1e6:.1f} MB. Off: nothing new is added, and what is there stays")

    def mend(self, on):
        self.win.settings["sound_mend"] = self.win.engine.audio.mend = on

    def set_about(self, name):
        now = name == theme.NAME
        self.about.setText(theme.ABOUT[name] + ("" if now else ". It starts the next time you open the app"))

    def set_theme(self, name):
        """Night lies over the others, so it can come and go at once. The rest are built into every window."""
        self.win.settings["theme"] = name
        if "Night" in (name, theme.NAME) and theme.THEMES[name] == theme.THEMES[theme.NAME] or name == "Night" or theme.NAME == "Night" and name == self.win.painted:
            theme.NAME = name
            veil(self.win, name == "Night")
            veil(self.host or self, name == "Night")
        self.set_about(name)

    def colours(self, name):
        self.win.settings["fall_colours"] = name
        self.win.repaint_falls(name)

    def speed(self, how):
        self.win.settings["fall_speed"] = how
        self.win.set_fall_speed()

    def hide_place(self, on):
        self.win.sig.b_hide.setChecked(on)
        self.win.sig.hide_place()

    def history(self, on):
        self.win.history.on = self.win.settings["history"] = on


class SystemPage(Page):
    beat = 2500

    def __init__(self, win):
        super().__init__(win, "System")
        self.under, self.m = "The last hour", win.guard.meter
        self.board = QWidget()
        g = QGridLayout(self.board)
        g.setContentsMargins(0, 0, 0, 0)
        g.setSpacing(10)
        self.cards = [Card(t, 78, c, 78) for t, c in (("Processor", CYAN), ("Processor temperature", "#ffb03a"), ("Memory", GREEN), ("Battery", GREEN), ("Disk activity", "#b58cf0"), ("Radio", CYAN))]
        for i, c in enumerate(self.cards):
            g.addWidget(c, i // 3, i % 3)
        self.v.addWidget(self.board)
        r = Rows(48)
        self.log_note = r.add("Save the values all the time", " ", Switch(win.settings.get("system_log"), self.set_log))
        self.v.addWidget(r)
        self.note = QLabel()
        self.note.setWordWrap(True)
        self.v.addWidget(self.note)
        self.v.addStretch()
        self.buttons(("Save values (X)", self.save), ("Save picture (I)", self.picture), ("Folder (D)", lambda: open_folder(record.folder("Logs"))), None, ("Close (Esc)", self.accept))
        self.said = ""

    def set_log(self, on):
        self.win.settings["system_log"] = self.m.logging = on
        self.look()

    def look(self):
        rows, e = list(self.m.rows), self.win.engine
        self.log_note.setText(self.m.error or "Every 30 seconds, in one CSV file a day under Files. It goes on by itself after the app or the computer starts again")
        if not rows:
            for c in self.cards:
                c.put("", "The first values come in a few seconds")
            return
        v = rows[-1]
        n = lambda x, form="{:.0f}": "?" if x is None else form.format(x)
        col = lambda k: [x[k] for x in rows]
        cores = os.cpu_count() or 1
        a, b, c, d, f, g = self.cards
        a.put(f"{n(v['cpu'])}%", f"{cores} cores. SpectrumDeck uses {n(v['own'])}%", RED if (v["cpu"] or 0) > 90 else None, col("cpu"), (0, 100))
        hot = v["hot"]
        top, off = power.heat()[1:]
        b.put("Not known", "macOS doesn't tell") if mac.ON else b.put(f"{n(hot)} °C", f"Slows down from {80 if off else top:.0f} °C" + (f". Power chip {n(v['chip'])} °C" if v["chip"] is not None else ""), None if hot is None else RED if hot >= top else None, col("hot"), (30, 85 if off else top + 5))
        c.put(f"{n(v['used'] and v['used'] / 1e3, '{:.1f}')} of {n(self.m.total and self.m.total / 1e3)} GB", f"SpectrumDeck uses {n(v['mine'])} MB", None, col("used"), (0, self.m.total or 1))
        w = None if v["volts"] is None or v["amps"] is None else v["volts"] * v["amps"]
        d.put("No battery" if v["volts"] is None and v["percent"] is None else f"{n(v['percent'])}%" if v["volts"] is None else f"{v['volts']:.2f} V, {n(v['percent'])}%", "" if w is None else f"Using {-w:.1f} W" if w < 0 else f"Charging with {w:.1f} W", None, col("volts"), (3.2, 4.2))
        try:
            import shutil
            free = f"{shutil.disk_usage(os.path.expanduser('~')).free / 1e9:.0f} GB free"
        except OSError:
            free = ""
        both = [None if x["read"] is None else x["read"] + x["write"] for x in rows]
        f.put(f"{n(both[-1], '{:.1f}')} MB/s", free, None, both, (0, max([x for x in both if x is not None] + [1])))
        on = e.radio_on
        load = self.win.inst.fr["adc"] if self.win.inst.fr else None
        g.put(f"{e.fs / 1e6:g} MHz" if on else "Off", f"{e.dropped} lost blocks since the start" + (f". Converter load {load:.0f} dBFS" if on and load is not None else ""), None, col("lost"), (0, max(4, e.dropped)))
        self.sub(f"The last {max(1, round((v['t'] - rows[0]['t']) / 60))} minutes" if v["t"] - rows[0]["t"] < 3500 else "The last hour")

    def save(self):
        try:
            path = record.save_table("System values", system.COLUMNS, [self.m.row(v) for v in self.m.rows])
            self.note.setText(f"Saved {len(self.m.rows)} lines to {path}")
        except OSError as e:
            self.warn("Not saved", e.strerror)

    def picture(self):
        path = record.unique(os.path.join(record.folder("Pictures"), f"System {record.stamp()}.png"))
        self.note.setText(f"Saved {path}" if self.board.grab().save(path) else "The picture couldn't be saved.")


class BackupPage(Page):
    ENTER = True

    def __init__(self, win):
        super().__init__(win, "Backup")
        s, r = win.settings, Rows(48)
        r.add("Save a backup by itself", "Lists, favourites, comments and settings", Seg(backup.EVERY, s.get("backup_every", 0), self.every))
        also = set(s.get("backup_also", ["history"]))
        self.also = {}
        boxes = []
        for key, words in (("history", "Logbook history"), ("pictures", "Pictures"), ("system", "System log")):
            self.also[key] = Switch(key in also, self.set_also)
            boxes += [QLabel(words), self.also[key]]
        r.add("Also save", "Larger, and more private", *boxes)
        r.add("Keep", "Of the ones made by themselves, the oldest go first. The ones you make stay", Seg(backup.KEEP, s.get("backup_keep", 5), self.keep("backup_keep")))
        self.to = QComboBox()
        self.to.setMinimumWidth(240)
        self.to.activated.connect(self.set_to)
        self.where = r.add("Save to", " ", self.to)
        self.v.addWidget(r)
        self.t = table(["Backup", "What is in it", "Size", "Made"], 1)
        self.t.gap = 14
        sortable(self.t, self.look)
        self.v.addWidget(self.t, 1)
        self.note = QLabel("Restore asks first, and saves what you have now. A backup can show where you have been, so do not share it.")
        self.note.setWordWrap(True)
        self.v.addWidget(self.note)
        self.b_now, *_ = self.buttons(("Back up now (S)", self.now), ("Copy to USB (U)", self.copy), ("Folder (D)", lambda: open_folder(backup.folder(s))), None, ("Restore (Enter)", self.restore), ("Close (Esc)", self.accept))
        self.items = []
        self.t.setFocus()

    def look(self):
        s, usb = self.win.settings, backup.drives()
        self.places = [("Documents, on this computer", "")] + [(f"USB drive: {n}", os.path.join(p, "SpectrumDeck backups")) for n, p in usb]
        now = s.get("backup_to", "")
        if now not in [p for _, p in self.places]:
            self.places.append((os.path.basename(now) or now, now))
        self.places.append(("Another folder", None))
        self.to.clear()
        self.to.addItems([n for n, _ in self.places])
        self.to.setCurrentIndex([p for _, p in self.places].index(now))
        self.where.setText(backup.folder(s))
        self.items = backup.listing(backup.folder(s))
        size = lambda b: f"{b / 1e6:.1f} MB" if b > 1e5 else f"{b / 1e3:.0f} kB"
        rows = [(time.strftime("%a %d %b %H:%M", time.localtime(t)), what, size(b), "By itself" if auto else "By you") for _, t, b, what, auto in self.items]
        rows, self.items = arranged(self.t, rows, self.items, raw={0: [x[1] for x in self.items], 2: [x[2] for x in self.items]})
        fill(self.t, rows)
        if self.items and self.t.currentRow() < 0:
            self.t.setCurrentCell(0, 0)

    def set_also(self, _):
        self.win.settings["backup_also"] = [k for k, w in self.also.items() if w.on]

    def every(self, v):
        self.win.settings["backup_every"] = v
        if v:
            self.win.settings.setdefault("backup_last", 0)

    def set_to(self, i):
        path = self.places[i][1]
        if path is None:
            path = QFileDialog.getExistingDirectory(self, "Save backups to", os.path.expanduser("~"))
        if path is not None and (path or i == 0):
            self.win.settings["backup_to"] = path
        self.look()

    def now(self):
        if self.win.back_up(done=self.made):
            self.b_now.setEnabled(False)
            self.note.setText("Making a backup")

    def made(self, words):
        self.b_now.setEnabled(True)
        self.note.setText(words)
        self.look()

    def chosen(self):
        r = self.t.currentRow()
        return self.items[r] if 0 <= r < len(self.items) else None

    def copy(self):
        it, usb = self.chosen(), backup.drives()
        if not it:
            return
        if not usb:
            self.note.setText("No USB drive was found. Plug one in and wait until the desktop shows it.")
            return
        name, path = usb[0]
        if len(usb) > 1:
            pick, ok = QInputDialog.getItem(self, "Copy to USB", "Copy the picked backup to:", [n for n, _ in usb], 0, False)
            if not ok:
                return
            name, path = next(u for u in usb if u[0] == pick)
        self.note.setText(f"Copying to {name}")
        to = record.unique(os.path.join(path, os.path.basename(it[0])))

        def work():
            import shutil
            try:
                shutil.copyfile(it[0], to)
                os.sync()
                return f"Copied to {name}. It is safe on the drive now."
            except OSError as e:
                return f"Not copied: {e.strerror}"
        self.win.beside(work, self.note.setText)

    def restore(self):
        it = self.chosen()
        if not it or not self.ask("Restore this backup?", f"Put back the lists, favourites, comments and settings from {time.strftime('%A %d %B, %H:%M', time.localtime(it[1]))}?"
                                  + (" The history goes back too, so what was heard since then leaves the logbook." if "history" in it[3] else "") + "\n\nWhat you have now is backed up first."):
            return
        self.note.setText("Saving what you have now, then restoring")
        self.win.put_back(it[0], self.made)


# ---------------------------------------------------------------- links
LINKS = (("Pictures", (("ARISS: when the space station sends pictures", "https://www.ariss.org/"), ("SatDump: decodes weather satellites", "https://www.satdump.org/"))),
         ("Satellites", (("CelesTrak: orbits", "https://celestrak.org/"), ("SatNOGS: what each satellite sends", "https://db.satnogs.org/"))),
         ("Aircraft", (("Airport-Data: photos", "https://airport-data.com/"), ("adsb.lol: flight routes", "https://www.adsb.lol/"))),
         ("Listening", (("LiveATC: airports", "https://www.liveatc.net/"), ("Broadcastify: scanners", "https://www.broadcastify.com/listen/"), ("WebSDR: receivers in a browser", "http://www.websdr.org/"),
                        ("KiwiSDR and OpenWebRX receivers", "https://www.receiverbook.de/"))),
         ("Sun and weather", (("NOAA: space weather", "https://www.swpc.noaa.gov/"), ("Open-Meteo: weather", "https://open-meteo.com/"), ("Bureau of Meteorology", "http://www.bom.gov.au/"))),
         ("Frequencies", (("ACMA: register of licences", "https://web.acma.gov.au/rrl/"), ("WIA: amateur repeaters", "https://www.wia.org.au/members/repeaters/data/"), ("Signal wiki: what is that sound", "https://www.sigidwiki.com/"))))
HOME = "https://github.com/RIAL0/SpectrumDeck"
COFFEE = "https://ko-fi.com/rial0"


class LinksPage(Page):
    ENTER = True

    def __init__(self, win):
        super().__init__(win, "Links and About")
        self.links = [(group, words, url) for group, some in LINKS for words, url in some]
        self.t = table(["About", "Site", "Address"], 1)
        self.t.gap = 14
        fill(self.t, [(g if k == 0 or self.links[k - 1][0] != g else "", w, u.split("//")[1].strip("/")) for k, (g, w, u) in enumerate(self.links)])
        self.t.cellDoubleClicked.connect(lambda *_: self.go())
        self.t.setCurrentCell(0, 0)
        self.v.addWidget(self.t, 1)
        r = Rows(48)
        r.add(f"SpectrumDeck {__version__}", "Free software, GPL-3.0. Maps: OpenStreetMap contributors and Protomaps. Solar data: NOAA SWPC. Weather: Open-Meteo.com, CC BY 4.0")
        r.add("Check for new versions", "Asks GitHub, and only tells you. Nothing is installed by itself", Seg({"When I ask": 0, "Every week": 7}, win.settings.get("check_new", 0), self.keep("check_new")))
        r.add("Say thank you", f"SpectrumDeck is free for everyone. If you enjoy it, you can buy me a coffee at {COFFEE.split('//')[1]}")
        self.v.addWidget(r)
        self.note = QLabel()
        self.v.addWidget(self.note)
        self.buttons(("User guide (G)", lambda: self.open(HOME + "/blob/main/SpectrumDeck-user-guide.pdf")), ("Wiki (W)", lambda: self.open(HOME + "/wiki")), ("What is new (N)", lambda: self.open(HOME + "/releases")),
                     ("Check now (U)", self.check), ("Ko-fi (K)", lambda: self.open(COFFEE)), None, ("Open link (Enter)", self.go), ("Close (Esc)", self.accept))
        self.t.setFocus()

    def open(self, url):
        self.note.setText(f"Opened {url} in your browser" if start("xdg-open", url) else f"No browser was found. The address is {url}")

    def go(self):
        r = self.t.currentRow()
        if 0 <= r < len(self.links):
            self.open(self.links[r][2])

    def check(self):
        self.note.setText("Asking GitHub")
        self.win.beside(newest, self.note.setText)


def newest(get=sats.fetch):
    """In words: whether there is a newer version."""
    try:
        tag = json.loads(get("https://api.github.com/repos/RIAL0/SpectrumDeck/releases/latest"))["tag_name"].lstrip("v")
        number = lambda v: tuple(int(x) for x in v.split("."))
        return f"Version {tag} is out. Press What is new (N) to read about it." if number(tag) > number(__version__) else f"You have the newest version, {__version__}."
    except (OSError, ValueError, KeyError, TypeError):
        return "GitHub didn't answer. Try again later."


def keys_page(win):
    from .ui import KEYS, KEYS_MORE
    return KeysBox(win, KEYS, KEYS_MORE)


#        name: (key, what makes it)
PAGES = {
    "SDR": ("O", SdrPage), "Alerts": ("⇧N", AlertsPage),
    "Lists": ("L", lambda win: Tabs(win, "Lists", {"Channels": ListsBox, "Edit": EditBox})), "Files": ("C", RecordingsBox), "Logbook": ("⇧L", HistoryBox),
    "Propagation": ("⇧P", lambda win: Tabs(win, "Propagation", learn.PROPAGATION)), "Antennas": ("⇧A", learn.AntennasPage),
    "Radio guide": ("⇧R", lambda win: Tabs(win, "Radio guide", learn.GUIDE)),
    "General": ("⇧G", GeneralPage), "System": ("⇧Y", SystemPage), "Backup": ("⇧B", BackupPage), "Keys": ("?", keys_page), "Links and About": ("⇧K", LinksPage),
}
GROUPS = (("Radio", ("SDR", "Alerts")), ("Your data", ("Lists", "Files", "Logbook")), ("Learn", ("Propagation", "Antennas", "Radio guide")),
          ("App", ("General", "System", "Backup", "Keys", "Links and About")))
SHIFTED = {key[1]: name for name, (key, _) in PAGES.items() if key[0] == "⇧"}         # Shift and a letter opens these from anywhere
