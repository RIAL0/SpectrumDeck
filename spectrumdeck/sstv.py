"""Pictures sent as sound (SSTV): from the space station, small satellites and radio amateurs.

A tone between 1500 Hz (black) and 2300 Hz (white) draws the picture line by line, and a short 1200 Hz tone marks each line. A code before the
picture says which format it is. Without the code, because the pass began in the middle, the format is found from how often the marks come."""
import threading
import time
from dataclasses import dataclass

import numpy as np
from scipy import signal

from .dsp import Fir

RATE, DOWN = 48000, 4
FS = RATE // DOWN
MID = 1900.0                        # Hz, moved to zero
SMEAR = 0.7e-3                      # seconds a change of tone takes to come through


@dataclass(frozen=True)
class Mode:
    name: str
    vis: int
    width: int
    height: int
    line: float                     # seconds from one line mark to the next
    sync: float                     # length of the mark
    scans: tuple                    # (what, start, length), in seconds from the start of the mark
    rows: int = 1                   # picture lines in one
    lead: float = 0.0               # from the end of the code to the first mark


def _martin(name, vis, w, scan):
    a, gap = 4.862e-3, 0.572e-3
    return Mode(name, vis, w, 256, a + gap + 3 * (scan + gap), a, tuple((c, a + gap + k * (scan + gap), scan) for k, c in enumerate("GBR")))


def _scottie(name, vis, w, scan):       # its mark is in the middle, before red. The green and blue after it are of the next line
    a, gap = 9e-3, 1.5e-3
    line = a + 3 * (gap + scan)
    return Mode(name, vis, w, 256, line, a, (("R", a + gap, scan), ("G", gap - 2 * (gap + scan), scan), ("B", gap - (gap + scan), scan)), 1, a + 2 * (gap + scan))


def _pd(name, vis, w, h, pixel):
    a, scan = 22.08e-3, w * pixel
    return Mode(name, vis, w, h, a + 4 * scan, 20e-3, tuple((c, a + k * scan, scan) for k, c in enumerate(("Y", "V", "U", "Y2"))), 2)


MODES = (
    Mode("Robot 36", 8, 320, 240, 0.150, 9e-3, (("Y", 12e-3, 88e-3), ("C", 106e-3, 44e-3))),
    Mode("Robot 72", 12, 320, 240, 0.300, 9e-3, (("Y", 12e-3, 138e-3), ("V", 156e-3, 69e-3), ("U", 231e-3, 69e-3))),
    _martin("Martin 1", 44, 320, 146.432e-3), _martin("Martin 2", 40, 320, 73.216e-3),
    _scottie("Scottie 1", 60, 320, 138.24e-3 - 1.5e-3), _scottie("Scottie 2", 56, 320, 88.064e-3 - 1.5e-3), _scottie("Scottie DX", 76, 320, 345.6e-3 - 1.5e-3),
    _pd("PD 50", 93, 320, 256, 0.286e-3), _pd("PD 90", 99, 320, 256, 0.532e-3), _pd("PD 120", 95, 640, 496, 0.190e-3), _pd("PD 160", 98, 512, 400, 0.382e-3),
    _pd("PD 180", 96, 640, 496, 0.286e-3), _pd("PD 240", 97, 640, 496, 0.382e-3), _pd("PD 290", 94, 800, 616, 0.286e-3),
)
BY_VIS = {m.vis: m for m in MODES}


class Track:
    """The sound as tones: how fast it turns, in a form that can be averaged over any stretch of time at once."""

    def __init__(self):
        self.lp = Fir(signal.firwin(129, 1100, fs=RATE), DOWN)
        self.turn, self.last = 0, 0j
        self.first = 0                                          # samples dropped so far
        self.n, self.room = 1, (np.zeros(FS * 30, np.complex128), np.zeros(FS * 30))         # with space to grow into

    @property
    def sum(self):
        return self.room[0][:self.n]

    @property
    def size(self):
        return self.room[1][:self.n]

    @property
    def end(self):
        return self.first + self.n - 1

    def feed(self, x):
        n = np.arange(self.turn, self.turn + len(x))
        self.turn = (self.turn + len(x)) % (RATE // 100)        # 1900 Hz turns 19 times in this many samples
        z = self.lp((x * np.exp(-2j * np.pi * MID / RATE * n)).astype(np.complex64))
        p = z * np.conj(np.concatenate([[self.last], z[:-1]]))
        self.last = z[-1]
        n = self.n + len(p)
        if n > len(self.room[0]):
            self.room = tuple(np.concatenate([a[:self.n], np.zeros(n, a.dtype)]) for a in self.room)
        for a, v in zip(self.room, (p.astype(np.complex128), np.abs(p).astype(float))):
            a[self.n:n] = a[self.n - 1] + np.cumsum(v)
        self.n = n

    def drop(self, before):
        k = int(before) - self.first
        if k > 10 * FS:                                         # now and then, not with every block
            for a in self.room:
                a[:self.n - k] = a[k:self.n].copy()
            self.n, self.first = self.n - k, self.first + k

    def _at(self, a, t):
        t = np.clip(np.asarray(t, float) - self.first, 0, len(a) - 1.001)
        k = t.astype(np.int64)
        return a[k] + (a[k + 1] - a[k]) * (t - k)

    def tone(self, a, b):
        """(Hz, how pure from 0 to 1) from a to b, in samples. Both can be arrays."""
        s, n = self._at(self.sum, b) - self._at(self.sum, a), self._at(self.size, b) - self._at(self.size, a)
        return MID + np.angle(s) * FS / (2 * np.pi), np.abs(s) / np.maximum(n, 1e-30)

    def mark(self, t, length, off=0.0):
        """How much the stretch from t looks like the 1200 Hz of a line mark, 0 to 1."""
        f, pure = self.tone(t, np.asarray(t) + length)
        return np.clip(1 - np.abs(f - 1200 - off) / 160, 0, 1) * pure


def find_code(tr, a, b):
    """(mode, first sample after the code, how far off the tones are), looking for the start between samples a and b. Or None."""
    ms = FS / 1000
    t = np.arange(a, b, 4 * ms)
    if not len(t):
        return None
    lead, _ = tr.tone(t[:, None] - np.arange(280, 30, -25) * ms, t[:, None] - np.arange(280, 30, -25) * ms + 22 * ms)
    off = np.median(lead, axis=1) - 1900
    good = (np.abs(off) < 130) & ((np.abs(lead - 1900 - off[:, None]) < 60).mean(1) >= 0.8)
    if not good.any():
        return None
    t, off = t[good], off[good]
    bits, _ = tr.tone(t[:, None] + (np.arange(10) * 30 + 5) * ms, t[:, None] + (np.arange(10) * 30 + 25) * ms)
    bits -= off[:, None] + 1200
    ends, data = bits[:, [0, 9]], bits[:, 1:9]
    good = (np.abs(ends) < 50).all(1) & (np.abs(np.abs(data) - 100) < 60).all(1) & ((data < 0).sum(1) % 2 == 0)
    if not good.any():
        return None
    k = min(np.flatnonzero(good), key=lambda k: np.abs(ends[k]).sum() + np.abs(np.abs(data[k]) - 100).sum())
    mode = BY_VIS.get(sum(int(d < 0) << i for i, d in enumerate(data[k][:7])))
    if mode is None:
        return None
    fine = t[k] + np.arange(-10, 10, 0.25) * ms                 # the edge between the first tone and the start of the code
    before, after = tr.tone(fine - 15 * ms, fine)[0], tr.tone(fine, fine + 15 * ms)[0]
    return mode, float(fine[int(np.argmax(before - after))]) + 300 * ms, float(off[k])


def find_marks(tr, a, b):
    """(mode, a sample where a line starts), from marks that come in time with a format, between samples a and b. Or None."""
    step = FS / 1000
    m = tr.mark(np.arange(a, b - 5 * step, step), 4.5 * step)
    if np.median(m) > 0.2:                                      # a steady tone
        return None
    best = []
    for mode in MODES:
        n = int((b - a) / FS / mode.line)
        if n < 6:
            continue
        phases = int(mode.line * 1000)
        k = np.rint(np.arange(n)[:, None] * mode.line * 1000 + np.arange(phases)).astype(int)
        ok = k < len(m)
        fold = np.where(ok, m[np.minimum(k, len(m) - 1)], 0).sum(0) / np.maximum(ok.sum(0), 1)
        p = int(np.argmax(fold))
        near = np.abs((np.arange(phases) - p + phases / 2) % phases - phases / 2) < 25
        best.append((float(fold[p]), float(fold[~near].max()), mode, p))
    best = [x for x in best if x[0] > 0.45 and x[0] > 2 * x[1]]  # a format twice as long sees the marks twice
    if not best:
        return None
    top = max(x[0] for x in best)
    _, _, mode, p = min((x for x in best if x[0] > 0.85 * top), key=lambda x: x[2].line)
    return mode, a + p * step


class Picture:
    """One picture on its way in."""
    REACH, PULL = 4e-3, 4e-4                # how far from its place a mark is looked for, seconds; how far off a sender's clock usually is

    def __init__(self, tr, mode, start, off=0.0, whole=True):
        """start: the sample of the first line mark. whole: whether the picture's beginning was heard."""
        self.tr, self.mode, self.off, self.whole = tr, mode, off, whole
        self.begun = time.time()
        self.start, self.line = float(start), mode.line * FS
        self.k, self.at, self.sure = [], [], []                 # of each line: number, where its mark was, how clear it was
        self.n, self.drawn, self.odd = 0, 0, 0
        self.lines = mode.height // mode.rows
        self.parts = {c: np.zeros((self.lines, mode.width), np.float32) for c, *_ in mode.scans}
        self.seps = np.zeros(self.lines, np.float32)

    def place(self, k):
        return self.start + self.line * np.asarray(k, float)

    def step(self, last=False):
        """Take in the lines that have arrived. True when it is complete, or has been gone for a while."""
        m, tr, news = self.mode, self.tr, False
        span = max(s + d for _, s, d in m.scans) * FS + self.REACH * FS
        while self.n < self.lines and self.place(self.n) + max(span, m.sync * FS) < tr.end:
            t = self.place(self.n) + np.arange(-self.REACH, self.REACH, 1 / FS) * FS
            v = tr.mark(t, m.sync * FS, self.off)
            top = float(v.max())
            w = np.maximum(v - 0.7 * top, 0)
            self.k.append(self.n)
            self.at.append(float((t * w).sum() / w.sum()) if top > 0 and w.sum() > 0 else float(self.place(self.n)))
            self.sure.append(top)
            self.n, news = self.n + 1, True
            if self.n % 4 == 0 or self.n < 12:
                self.fit()
        if news:
            self.draw(self.drawn, self.n)
            self.drawn = self.n
        recent = self.sure[-int(12 / m.line):]
        lost = not self.whole and len(recent) * m.line > 11 and np.mean(np.array(recent) > 0.5) < 0.2
        done = self.n >= self.lines or lost or last
        if done and self.n:
            self.fit()
            self.draw(0, self.n)                                # again, now that the exact timing is known
        return done

    def fit(self):
        """The timing that suits the marks found so far. A sender's clock is never quite right, which would make the picture lean."""
        k, at, w = np.array(self.k, float), np.array(self.at), np.array(self.sure)
        w = np.where(w > 0.5, w, 0)
        if (w > 0).sum() < 4:
            return
        line = self.mode.line * FS
        for _ in range(4):
            miss = np.abs(at - self.place(k))
            u = w * np.where(miss > 1.2e-3 * FS, 0.03, 1)
            # one unknown for where it starts, one for how long a line is, which is pulled a little towards the right length
            a = np.array([[u.sum(), (u * k).sum()], [(u * k).sum(), (u * k * k).sum() + (3 / (self.PULL * line)) ** 2]])
            e = at - line * k
            b = np.array([(u * e).sum(), (u * k * e).sum()])
            s, d = np.linalg.solve(a, b)
            self.start, self.line = float(s), line + float(np.clip(d, -3e-3 * line, 3e-3 * line))

    def draw(self, a, b):
        m, stretch = self.mode, self.line / self.mode.line      # samples a second, by the sender's clock
        at = self.place(np.arange(a, b))
        for c, s, d in m.scans:
            edge = at[:, None] + (s + d * np.linspace(0, 1, m.width + 1)) * stretch
            total = self.tr._at(self.tr.sum, edge)
            f = MID + np.angle(np.diff(total, axis=1)) * FS / (2 * np.pi) - self.off
            f[(edge[:, 1:] < self.tr.first) | (edge[:, 1:] > self.tr.end)] = 1500
            if min(abs(s + d), abs(s + d - m.line)) < 1e-4:     # a line mark follows at once and colours the last bit: repeat what is before it
                good = max(1, int(m.width * (1 - SMEAR / d)))
                f[:, good:] = f[:, good - 1:good]
            self.parts[c][a:b] = np.clip((f - 1500) / 800 * 255, 0, 255)
        if m.name == "Robot 36":                                # which of the two colours a line has is said by a short tone: 1500 or 2300 Hz
            self.seps[a:b] = self.tr.tone(at + 100.5e-3 * stretch, at + 104e-3 * stretch)[0] - self.off
            high = self.seps[:self.n] > 1900
            even = np.arange(self.n) % 2 == 0
            self.odd = 0 if self.whole else int((high == even).mean() > 0.5)

    @property
    def quality(self):
        return float(np.mean(np.array(self.sure) > 0.5)) if self.sure else 0.0

    @property
    def rows(self):
        return self.n * self.mode.rows

    def image(self):
        """The part that has arrived, as rows x width x 3 bytes."""
        m, p, n = self.mode, {c: v[:self.n] for c, v in self.parts.items()}, self.n
        if "G" in p:
            rgb = np.stack([p["R"], p["G"], p["B"]], -1)
        else:
            if m.name == "Robot 36":
                red = (np.arange(n) + self.odd) % 2 == 0
                y, k = p["Y"], np.arange(n)
                v = p["C"][np.clip(np.where(red, k, np.where(k > 0, k - 1, k + 1)), 0, n - 1)]
                u = p["C"][np.clip(np.where(red, np.where(k + 1 < n, k + 1, k - 1), k), 0, n - 1)]
            elif m.rows == 2:
                y = np.stack([p["Y"], p["Y2"]], 1).reshape(2 * n, -1)
                v, u = np.repeat(p["V"], 2, 0), np.repeat(p["U"], 2, 0)
            else:
                y, v, u = p["Y"], p["V"], p["U"]
            v, u = v - 128, u - 128
            rgb = np.stack([y + 1.402 * v, y - 0.344136 * u - 0.714136 * v, y + 1.772 * u], -1)
        return np.clip(np.rint(rgb), 0, 255).astype(np.uint8)


class Receiver:
    """Feed it the sound. "now" is the picture coming in, if any. Finished ones go to done(picture)."""
    LISTEN, KEEP = 9.0, 14.0                # seconds of marks needed to know a format without its code; seconds kept while nothing comes in
    ENOUGH = 0.25                           # share of clear line marks a picture needs to be worth keeping

    def __init__(self, done=lambda picture: None):
        self.done, self.lock = done, threading.Lock()
        self.reset()

    def reset(self):
        """Another frequency: what was coming in is over."""
        with self.lock:
            self.finish()
            self.tr, self.now = Track(), None
            self.coded = self.looked = 0.0                      # how far each search has come

    def finish(self):
        p = getattr(self, "now", None)
        self.now = None
        if p:
            p.step(last=True)
            if p.quality >= self.ENOUGH and p.n * p.mode.line >= 5:
                self.done(p)

    def feed(self, x):
        with self.lock:
            tr = self.tr
            tr.feed(x)
            until = tr.end - 0.31 * FS
            if until - self.coded > 0.1 * FS:
                a = max(self.coded, tr.first + 0.3 * FS)
                self.coded = until
                got = find_code(tr, a, until) if a < until else None
                if got and not (self.now and self.now.whole and got[1] - self.now.start < 3 * FS):
                    self.finish()
                    mode, t, off = got
                    self.now = Picture(tr, mode, t + mode.lead * FS, off)
                    self.coded = t + 0.3 * FS
            if self.now is None and tr.end - max(self.looked, tr.first) > self.LISTEN * FS:
                got = find_marks(tr, tr.end - self.LISTEN * FS, tr.end)
                self.looked = tr.end - (self.LISTEN - 2) * FS   # and again in 2 seconds
                if got:
                    mode, t = got
                    back = int((t - tr.first) / (mode.line * FS))
                    self.now = Picture(tr, mode, t - back * mode.line * FS, whole=False)
            if self.now:
                if self.now.step():
                    self.finish()
                    self.looked = tr.end
                elif self.now.n * self.now.mode.line > 6 and self.now.quality < 0.1 and self.now.n * self.now.mode.line > 20:
                    self.now = None                             # it was no picture after all
            else:
                tr.drop(tr.end - self.KEEP * FS)
