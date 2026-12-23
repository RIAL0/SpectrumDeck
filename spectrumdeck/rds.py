"""RDS: the station name and text that FM stations send, beside the sound, on 57 kHz. After EN 50067 / IEC 62106."""
import numpy as np
from scipy import signal

RATE = 24000                # samples a second after the first filter
BAUD = 1187.5
STEP = RATE / BAUD          # samples a bit
POLY = 0x5B9
OFFSETS = (0x0FC, 0x198, 0x168, 0x1B4)          # added to the check bits of blocks A, B, C and D
C2 = 0x350                                      # block C of a type B group
TYPES = ("", "News", "Current affairs", "Information", "Sport", "Education", "Drama", "Culture", "Science", "Varied", "Pop music", "Rock music",
         "Easy listening", "Light classical", "Classical", "Other music", "Weather", "Finance", "Children", "Social affairs", "Religion", "Phone in",
         "Travel", "Leisure", "Jazz", "Country music", "National music", "Oldies", "Folk music", "Documentary", "Alarm test", "Alarm")
HIGH = ("áàéèíìóòúùÑÇŞß¡Ĳâäêëîïôöûüñçşǧıĳªα©‰Ǧěňőπ€£$←↑→↓º¹²³±İńűµ¿÷°¼½¾§"
        "ÁÀÉÈÍÌÓÒÚÙŘČŠŽÐĿÂÄÊËÎÏÔÖÛÜřčšžđŀÃÅÆŒŷÝÕØÞŊŔĆŚŹŦðãåæœŵýõøþŋŕćśźŧ ")


def check(word, bits=26):
    """The remainder of a block: 0 plus the offset of the block it is, when nothing is wrong."""
    for i in range(bits - 1, 9, -1):
        if word >> i & 1:
            word ^= POLY << (i - 10)
    return word


_LOW = [check(v << 10) for v in range(256)]
_TOP = [check(v << 18) for v in range(256)]


def remainder(word):
    return (word & 0x3FF) ^ _LOW[word >> 10 & 0xFF] ^ _TOP[word >> 18]


FIXES = {remainder(e << k): e << k for e in (1, 3) for k in range(26 if e == 1 else 25)}       # one wrong bit, or two side by side


def letter(b):
    return HIGH[b - 128] if b > 127 else chr(b) if 32 <= b < 127 else " "


def matched():
    """The shape of one bit: a pulse, and half a bit later the same pulse upside down, each shaped as the standard says."""
    n = np.arange(-60, 61) / RATE
    f = np.linspace(0, 2 * BAUD, 400)
    h = np.cos(np.pi * f / 4 / BAUD)

    def pulse(t):
        return (h * np.cos(2 * np.pi * f * t[:, None])).sum(axis=1)
    y = pulse(n + 0.25 / BAUD) - pulse(n - 0.25 / BAUD)
    return y / np.sqrt((y ** 2).sum())


class Groups:
    """Bits in, station out."""

    def __init__(self):
        self.reg, self.n = 0, 0
        self.last = None                # (bit number, which block) of the last good block while looking for the rhythm
        self.at = None                  # which block comes next, once the rhythm is found
        self.wait, self.wrong = 0, []
        self.block, self.good = [0] * 4, [False] * 4
        self.pi = self.kind = None
        self.traffic = False
        self.name, self.text = "", ""
        self.parts, self.run, self.flag, self.lines = {}, [], None, {}
        self.groups = 0

    def bit(self, b):
        self.reg = (self.reg << 1 | b) & 0x3FFFFFF
        self.n += 1
        if self.at is None:
            r = remainder(self.reg)
            k = 2 if r == C2 else OFFSETS.index(r) if r in OFFSETS else None
            if k is None or self.n < 26:
                return
            if self.last:
                gap, was = self.n - self.last[0], self.last[1]
                if gap % 26 == 0 and gap <= 26 * 6 and (was + gap // 26) % 4 == k:
                    self.at, self.wait, self.wrong, self.good = (k + 1) % 4, 26, [], [False] * 4
                    return
                if gap <= 26 * 6 and gap % 26:      # one of the two is chance: keep the newer
                    pass
            self.last = self.n, k
            return
        self.wait -= 1
        if self.wait:
            return
        self.wait, k, word = 26, self.at, self.reg
        r = remainder(word)
        off = C2 if k == 2 and (r == C2 or self.good[1] and self.block[1] >> 11 & 1) else OFFSETS[k]
        ok = r == off
        self.wrong = (self.wrong + [not ok])[-50:]
        bad = sum(self.wrong)
        if not ok and bad <= 12 and r ^ off in FIXES:       # repair only on a good signal: on a bad one it invents letters
            word ^= FIXES[r ^ off]
            ok = True
        self.block[k], self.good[k] = word >> 10, ok
        self.at = (k + 1) % 4
        if k == 3:
            self.group()
        if bad > 35:
            self.at = self.last = None

    def group(self):
        (a, b, c, d), (ga, gb, gc, gd) = self.block, self.good
        if ga:
            if self.pi not in (None, a):
                self.parts, self.run, self.lines, self.name, self.text = {}, [], {}, "", ""
            self.pi = a
        self.good = [False] * 4
        if not gb:
            return
        self.groups += 1
        self.kind = b >> 5 & 31
        kind, other = b >> 12, b >> 11 & 1
        if kind == 0:
            self.traffic = bool(b >> 10 & 1 and b >> 4 & 1)     # it does traffic news, and is giving it now
            if gd:
                self.name_part(b & 3, letter(d >> 8) + letter(d & 255))
        elif kind == 2:
            if self.flag != b >> 4 & 1:                         # the station starts a new text
                self.flag, self.lines = b >> 4 & 1, {}
            raw = [d] if other else [c, d]
            if gd and (other or gc):
                self.lines[b & 15] = [x for v in raw for x in (v >> 8, v & 255)]
                self.text_done(len(raw) * 2)

    def name_part(self, k, two):
        """A name counts when its four parts come one after the other, or each came twice. Some stations send changing words here."""
        self.run = self.run + [two] if k == len(self.run) else [two] if k == 0 else []
        old, n = self.parts.get(k, ("", 0))
        self.parts[k] = two, n + 1 if old == two else 1
        if len(self.run) == 4:
            self.name, self.run = "".join(self.run).strip(), []
        elif len(self.parts) == 4 and all(n > 1 for _, n in self.parts.values()):
            self.name = "".join(self.parts[i][0] for i in range(4)).strip()

    def text_done(self, size):
        out = []
        for k in range(16):
            if k not in self.lines:
                return                      # a part is still missing
            row = self.lines[k]
            if 13 in row:
                out += row[:row.index(13)]
                break
            out += row
        self.text = " ".join("".join(map(letter, out)).split())


class Rds:
    """What the FM demodulator hears (Hz, at 240 kHz) in, station out."""

    def __init__(self, fs=240000):
        self.d = fs // RATE
        self.fs, self.n = fs, 0
        self.low = signal.firwin(241, 3000, fs=fs)
        self.shape = matched()
        self.old, self.old2 = np.zeros(240 + self.d, np.complex128), np.zeros(len(self.shape) - 1, np.complex128)
        self.beat = 0j                      # how the strength swings at the rate of the bits: its phase says where they are
        self.m, self.next, self.tail = 0, 0.0, 0j
        self.past, self.angle, self.sign = np.zeros(400, np.complex128), 0.0, False
        self.groups = Groups()

    def __call__(self, hz):
        """Whole blocks, a multiple of 10 samples long."""
        t = (self.n + np.arange(len(hz))) % (self.fs // 1000)          # 57 kHz fits a whole number of times in 1 ms
        self.n += len(hz)
        x = np.concatenate([self.old, hz * np.exp(-2j * np.pi * 57 * t / (self.fs // 1000))])
        self.old = x[-len(self.old):]
        k = len(hz) // self.d
        z = signal.upfirdn(self.low, x, 1, self.d)[len(self.old) // self.d:][:k]
        buf = np.concatenate([self.old2, z])
        self.old2 = buf[-len(self.old2):]
        y = np.convolve(buf, self.shape, "valid")
        i = self.m + np.arange(k)
        now = np.sum(np.abs(y) ** 2 * np.exp(-2j * np.pi * BAUD / RATE * i))
        self.beat = self.beat * 0.9 + now / (abs(now) + 1e-9 + np.sum(np.abs(y) ** 2) * 0.02)
        peak = -np.angle(self.beat) / 2 / np.pi * STEP                  # a middle of a bit, in samples
        self.next += (peak - self.next + STEP / 2) % STEP - STEP / 2
        while self.next < self.m - 1:
            self.next += STEP
        at = np.arange(self.next, self.m + k - 1, STEP)
        if len(at):
            line = np.concatenate([[self.tail], y])                     # from sample m - 1 on
            p = at - (self.m - 1)
            j = p.astype(int)
            s = line[j] * (1 - (p - j)) + line[np.minimum(j + 1, k)] * (p - j)
            for v in self.signs(s).tolist():
                self.groups.bit(int(v != self.sign))        # a bit is sent as a change of sign, so which sign is which doesn't matter
                self.sign = v
            self.next = at[-1] + STEP
        self.tail, self.m = y[-1], self.m + k
        return self.station()

    def signs(self, s):
        """Turn the bits upright and read their signs. Squared, they all point the same way, and turn at twice the clock error."""
        self.past = np.concatenate([self.past, (s / (np.abs(s) + 1e-9)) ** 2 * np.abs(s)])[-400:]
        spin = np.fft.fft(self.past, 4096)
        near = np.r_[0:60, 4096 - 60:4096]                  # up to 8 Hz of clock error
        k = int(near[np.argmax(np.abs(spin[near]))])
        turn = 2 * np.pi * (k - 4096 if k > 2048 else k) / 4096
        angle = (np.angle(spin[k]) + turn * np.arange(400 - len(s), 400)) / 2
        if np.cos(angle[0] - self.angle - turn / 2) < 0:    # half a turn is as good: stay with the one before
            angle += np.pi
        self.angle = angle[-1]
        return (s * np.exp(-1j * angle)).real > 0

    def station(self):
        g = self.groups
        if g.at is None and not g.name or not (g.name or g.text):
            return None
        return {"name": g.name, "text": g.text, "type": TYPES[g.kind or 0], "traffic": g.traffic, "pi": g.pi}
