"""The Finder tab: names and decodes weather balloons, distress beacons, pagers, tyre sensors and meters. Also the aircraft
messages (ACARS and VDL2) of the ADS-B tab.

One SDR sees about 1 MHz at a time, so it takes turns between windows, or stays on one kind of signal.
Formats: Vaisala RS41 from github.com/bazjo/RS41_Decoding, 406 MHz beacons from Cospas-Sarsat C/S T.001 issue 4,
POCSAG from ITU-R M.584. This file only receives. It never shows what a pager message says."""
import json
import re
import shutil
import struct
import subprocess
import threading
import time
from collections import OrderedDict, deque

import numpy as np
from scipy import signal

from . import names
from .dsp import Fir
from .signals import Packets, Piped, now

FS = 1200000
REACH = 5e5                 # how far from the middle of a window a signal can be used


class Window:
    """One place to park the SDR: what to look for there, and for how many seconds at a time."""

    def __init__(self, kind, lo, dwell, name, freqs=()):
        self.kind, self.lo, self.dwell, self.name, self.freqs = kind, lo, dwell, name, freqs


ACARS_AT = (131.45e6, 131.55e6, 131.725e6, 131.85e6)
VDL_AT = (136.9e6, 136.925e6, 136.95e6, 136.975e6)
TYRES = [Window("tyres", 433.92e6, 15, "tyre sensors and home power monitors on 433.92 MHz"), Window("tyres", 315e6, 15, "tyre sensors on 315 MHz")]
METERS = [Window("meters", 916.5e6, 12, "water, gas and power meters around 916.5 MHz")]
TEXTS = [Window("acars", 131.66e6, 15, "aircraft messages (ACARS) on 131.45, 131.55, 131.725 and 131.85 MHz", ACARS_AT)]
VDL = [Window("vdl", 137.1e6, 12, "aircraft messages (VDL2) on 136.9 to 136.975 MHz", VDL_AT)]
BALLOONS = [Window("balloon", f, 4, f"weather balloons, {max(400.15e6, f - REACH) / 1e6:.2f} to {min(406e6, f + REACH) / 1e6:.2f} MHz")
            for f in (401.63e6, 402.63e6, 400.63e6, 403.63e6, 404.63e6, 405.53e6)]
BEACON = [Window("beacon", 406.25e6, 53, "distress beacons on 406.0 to 406.1 MHz (they send about every 50 s)")]
HOMING = [Window("homing", 121.7e6, 4, "homing tones on 121.5 MHz", (121.5e6,)), Window("homing", 243.2e6, 4, "homing tones on 243 MHz", (243e6,))]
PAGERS = [Window("pager", 148.53e6, 8, "pagers on 148.03 to 149.03 MHz"), Window("pager", 149.53e6, 6, "pagers on 149.03 to 150.03 MHz"),
          Window("pager", 450.53e6, 5, "pagers on 450.325 and 450.375 MHz"), Window("pager", 29.63e6, 5, "on-site pagers around 29.7 to 30 MHz")]
CHOICES = [("Everything, in turn", TYRES + METERS + BALLOONS + HOMING + PAGERS + BEACON),
           ("Tyre sensors and home power monitors, 433.92 MHz", TYRES[:1]), ("Tyre sensors, 315 MHz", TYRES[1:]), ("Tyre sensors, both in turn", TYRES),
           ("Water, gas and power meters, 916.5 MHz", METERS), ("Weather balloons", BALLOONS),
           ("Distress beacons, 406 MHz", BEACON), ("Homing tones, 121.5 and 243 MHz", HOMING), ("Pagers", PAGERS)]
AIR = [("ACARS, around 131.6 MHz", TEXTS), ("VDL2, around 137 MHz", VDL), ("ACARS and VDL2 in turn", TEXTS + VDL)]      # for the ADS-B tab


def choice_for(f):
    """The entry of CHOICES that covers a frequency."""
    kind = "beacon" if 406e6 <= f <= 406.1e6 else None              # a balloon window reaches these too
    return next((k for k, (_, ws) in enumerate(CHOICES) if k and any(abs(w.lo - f) <= REACH and kind in (None, w.kind) for w in ws)), 0)


# ---------------------------------------------------------------- shared pieces
class Shift:
    """Moves a signal by a whole number of Hz. One block's worth of the wave is kept and turned to fit the next block."""

    def __init__(self, offset):
        self.w, self.n, self.wave = -2j * np.pi * offset / FS, 0, None

    def __call__(self, iq):
        if self.wave is None or len(self.wave) != len(iq):
            self.wave = np.exp(self.w * np.arange(len(iq))).astype(np.complex64)
        turn = np.complex64(np.exp(self.w * self.n))
        self.n = (self.n + len(iq)) % FS                # whole Hz, so the phase repeats every second
        return iq * self.wave * turn


class Mixer:
    """Moves one channel to 0 Hz and lowers the rate, without gaps between blocks."""

    def __init__(self, offset, decim, width, taps=None):
        self.shift = Shift(offset)
        self.fir = Fir(signal.firwin(taps or 12 * decim + 1, width, fs=FS), decim)

    def __call__(self, iq):
        return self.fir(self.shift(iq))


def discriminate(x, prev, rate):
    d = np.concatenate([[prev], x])
    return np.angle(d[1:] * np.conj(d[:-1])) * rate / 2 / np.pi, x[-1]


def match(x, pattern):
    """How alike x is to the pattern at every start, -1 to 1, whatever the level and offset of x."""
    p = pattern - pattern.mean()
    n = len(p)
    if len(x) < n:
        return np.zeros(0)
    top = signal.fftconvolve(x, p[::-1], "valid")
    c1, c2 = np.cumsum(np.insert(x, 0, 0)), np.cumsum(np.insert(x * x, 0, 0))
    var = (c2[n:] - c2[:-n]) - (c1[n:] - c1[:-n]) ** 2 / n
    return top / np.sqrt(np.maximum(var, 1e-6) * (p @ p))


# ---------------------------------------------------------------- weather balloons, Vaisala RS41
MASK = np.frombuffer(bytes.fromhex(
    "96833e51b14908983205590ef944c6262160c2ea795d6da15469470cdce85cf1f776827f0799a22c937c3063f5102e61d0bcb4b606aaf423786e3baebf7b4cc1"),
    np.uint8)
HEAD = bytes.fromhex("8635f44093df1a60")
EXP, LOG = [0] * 512, [0] * 256
_x = 1
for _i in range(255):
    EXP[_i] = EXP[_i + 255] = _x
    LOG[_x] = _i
    _x = _x << 1 ^ (0x11D if _x & 0x80 else 0)


def gmul(a, b):
    return EXP[LOG[a] + LOG[b]] if a and b else 0


def poly_at(p, x):
    y = 0
    for c in reversed(p):
        y = gmul(y, x) ^ c
    return y


def rs_fix(cw, parity=24):
    """Repair a Reed-Solomon word in place (lowest power first). Returns the number of bytes repaired, or None."""
    syn = [poly_at(cw, EXP[i]) for i in range(parity)]
    if not any(syn):
        return 0
    loc, old, size, gap, last = [1], [1], 0, 1, 1
    for n in range(parity):                             # Berlekamp-Massey
        d = syn[n]
        for i in range(1, size + 1):
            if i < len(loc):
                d ^= gmul(loc[i], syn[n - i])
        if not d:
            gap += 1
            continue
        k = gmul(d, EXP[255 - LOG[last]])
        new = loc + [0] * max(0, len(old) + gap - len(loc))
        for i, c in enumerate(old):
            new[i + gap] ^= gmul(k, c)
        if 2 * size <= n:
            size, old, last, gap = n + 1 - size, loc, d, 1
        else:
            gap += 1
        loc = new
    spots = [i for i in range(255) if poly_at(loc, EXP[(255 - i) % 255]) == 0]
    if size > parity // 2 or len(spots) != size or any(i >= len(cw) for i in spots):
        return None
    over = [0] * parity
    for i, a in enumerate(syn):
        for j, b in enumerate(loc):
            if i + j < parity:
                over[i + j] ^= gmul(a, b)
    slope = [c if i % 2 == 0 else 0 for i, c in enumerate(loc[1:])]
    for i in spots:                                     # Forney, first root 0
        inv = EXP[(255 - i) % 255]
        bottom = poly_at(slope, inv)
        if not bottom:
            return None
        cw[i] ^= gmul(EXP[i], gmul(poly_at(over, inv), EXP[255 - LOG[bottom]]))
    return len(spots)


def rs41_repair(f):
    f, size, fixed = bytearray(f), len(f), 0
    for k in (0, 1):
        at = list(range(8 + 24 * k, 32 + 24 * k)) + list(range(56 + k, size, 2))
        cw = [f[i] for i in at]
        cw += [0] * (255 - len(cw))
        n = rs_fix(cw)
        if n is None:
            return bytes(f), None
        fixed += n
        for i, v in zip(at, cw):
            f[i] = v
    return bytes(f), fixed


def crc16(b):
    c = 0xFFFF
    for v in b:
        c ^= v << 8
        for _ in range(8):
            c = (c << 1 ^ (0x1021 if c & 0x8000 else 0)) & 0xFFFF
    return c


def rs41_blocks(f):
    """{block type: data} for the blocks whose checksum is right, and whether every block was."""
    out, i, good = {}, 0x39, True
    while i + 4 <= len(f):
        kind, n = f[i], f[i + 1]
        data = f[i + 2:i + 2 + n]
        if len(data) < n or len(f) < i + 4 + n:
            return out, False
        if crc16(data) != int.from_bytes(f[i + 2 + n:i + 4 + n], "little"):
            return out, False                           # the length may be wrong too, so stop here
        out.setdefault(kind, data)
        i += n + 4
    return out, good


def geodetic(x, y, z):
    """Earth-centred metres to latitude, longitude and height (WGS84)."""
    a, e2 = 6378137.0, 6.69437999014e-3
    p, lon = np.hypot(x, y), np.arctan2(y, x)
    lat = np.arctan2(z, p * (1 - e2))
    for _ in range(6):
        n = a / np.sqrt(1 - e2 * np.sin(lat) ** 2)
        lat = np.arctan2(z + e2 * n * np.sin(lat), p)
    n = a / np.sqrt(1 - e2 * np.sin(lat) ** 2)
    return float(np.degrees(lat)), float(np.degrees(lon)), float(p * np.cos(lat) + z * np.sin(lat) - n * (1 - e2 * np.sin(lat) ** 2))


class Rs41:
    """What the frames of one balloon say. The calibration arrives in 51 pieces, one per frame."""

    def __init__(self):
        self.cal, self.serial = {}, None

    def floats(self, at, n):
        need = range(at // 16, (at + 4 * n - 1) // 16 + 1)
        if any(k not in self.cal for k in need):
            return None
        raw = b"".join(self.cal[k] for k in need)
        return struct.unpack_from(f"<{n}f", raw, at - 16 * need[0])

    def frame(self, f):
        """A descrambled frame to {field: value}, or None."""
        blocks, good = rs41_blocks(f)
        if not good:
            f, fixed = rs41_repair(f)
            blocks, _ = rs41_blocks(f)
        st = blocks.get(0x79)
        if st is None or len(st) < 40:
            return None
        serial = st[2:10].decode("ascii", "replace")
        if not re.fullmatch(r"[A-Z0-9]{8}", serial):
            return None
        if serial != self.serial:
            self.cal, self.serial = {}, serial
        self.cal[st[23]] = bytes(st[24:40])
        d = {"serial": serial, "frame": int.from_bytes(st[:2], "little"), "battery": st[10] / 10}
        if 0 in self.cal:
            c = self.cal[0]
            d["set to"] = 400e6 + 40e3 * c[3] + 10e3 * (c[2] >> 6)
        if 0x80 in blocks:
            d["encrypted"] = True
        pos = blocks.get(0x7B)
        if pos and len(pos) >= 19:
            x, y, z, vx, vy, vz = struct.unpack_from("<iiihhh", pos)
            if x or y or z:
                lat, lon, alt = geodetic(x / 100, y / 100, z / 100)
                a, o = np.radians((lat, lon))
                v = np.array((vx, vy, vz)) / 100
                north = v @ (-np.sin(a) * np.cos(o), -np.sin(a) * np.sin(o), np.cos(a))
                east = v @ (-np.sin(o), np.cos(o), 0)
                up = v @ (np.cos(a) * np.cos(o), np.cos(a) * np.sin(o), np.sin(a))
                if -500 < alt < 60000:
                    d.update(lat=lat, lon=lon, alt=alt, climb=float(up), speed=float(np.hypot(north, east)),
                             heading=float(np.degrees(np.arctan2(east, north)) % 360), sats=pos[18])
        ptu = blocks.get(0x7A)
        if ptu and len(ptu) >= 36:
            m = [int.from_bytes(ptu[3 * i:3 * i + 3], "little") for i in range(12)]
            t = self.temperature(m[0:3])
            if t is not None:
                d["temp"] = t
                h = self.humidity(m[3:6], t)
                if h is not None:
                    d["humidity"] = h
        return d

    def temperature(self, m):
        ref, co, cal = self.floats(61, 2), self.floats(77, 3), self.floats(89, 3)
        if not (ref and co and cal) or m[2] == m[1] or m[0] == 0:
            return None
        g = (m[2] - m[1]) / (ref[1] - ref[0])
        rb = (m[1] * ref[1] - m[2] * ref[0]) / (m[2] - m[1])
        r = (m[0] / g - rb) * cal[0]
        t = (co[0] + co[1] * r + co[2] * r * r + cal[1]) * (1 + cal[2])
        return float(t) if -120 < t < 80 else None

    def humidity(self, m, t):
        cal = self.floats(117, 2)
        if not cal or not cal[0] or m[2] == m[1]:
            return None
        rh = 100 * (350 / cal[0] * (m[0] - m[1]) / (m[2] - m[1]) - 7.5) - t / 5.5
        if t < -20:
            rh *= 1 + (-20 - t) / 100
        if t < -40:
            rh *= 1 + (-40 - t) / 120
        return float(min(100, max(0, rh)))


class BalloonRadio:
    """Finds RS41 frames in 48 kHz frequency-demodulated samples."""
    STEP = 10
    WORD = np.repeat(np.unpackbits(np.frombuffer(HEAD, np.uint8) ^ MASK[:8], bitorder="little") * 2.0 - 1, STEP)
    KEEP = (518 + 1) * 8 * STEP

    def __init__(self):
        self.buf, self.base, self.next = np.zeros(0), 0, 0
        self.sonde = Rs41()

    def feed(self, hz):
        self.buf = np.concatenate([self.buf, hz])
        size, out = 320 * 8 * self.STEP + self.STEP, []
        while True:
            a = max(0, self.next - self.base)
            last = len(self.buf) - size
            if last <= a:
                break
            m = match(self.buf[a:last + len(self.WORD)], self.WORD)
            hit = np.flatnonzero(np.abs(m) > 0.72)
            if not len(hit):
                self.next = self.base + a + len(m)
                break
            k = hit[0] + int(np.argmax(np.abs(m[hit[0]:hit[0] + self.STEP])))
            at = a + k
            soft = self.buf[at:at + 320 * 8 * self.STEP]
            mid = self.buf[at:at + len(self.WORD)]
            soft = (soft - (mid[self.WORD > 0].mean() + mid[self.WORD < 0].mean()) / 2) * np.sign(m[k])
            bits = soft.reshape(-1, self.STEP)[:, 2:8].sum(1) > 0
            raw = np.packbits(bits, bitorder="little") ^ np.resize(MASK, 320)
            got = self.sonde.frame(raw.tobytes())
            self.next = self.base + at + (320 * 8 * self.STEP if got else len(self.WORD))
            if got:
                out.append(got)
        cut = max(0, self.next - self.base)
        self.buf, self.base = self.buf[cut:], self.base + cut
        return out


# ---------------------------------------------------------------- pagers, POCSAG
class PagerRadio:
    """Finds POCSAG data blocks and reads who each message is for and how long it is. What the messages say is not decoded."""
    RATE = 12000
    SYNC = np.array([int(b) for b in f"{0x7CD215D8:032b}"]) * 2.0 - 1
    WORDS = dict(zip((512, 1200, 2400), map(lambda s, w: w[(np.arange(int(32 * 12000 / s)) * s / 12000).astype(int)], (512, 1200, 2400), [SYNC] * 3)))
    IDLE, GEN = 0x7A89C197, 0b11101101001

    def __init__(self):
        self.buf = np.zeros(0)
        self.last = None                                # [pager number, kind, words] of a message that may go on in the next block

    def feed(self, hz):
        """48 kHz samples in, (speed, [(pager number, kind, words, carried over)]) for each data block heard."""
        self.buf = np.concatenate([self.buf, hz[:len(hz) // 4 * 4].reshape(-1, 4).mean(1)])
        need, out = int(544 * 12000 / 512) + 24, []     # one whole block at the slowest speed
        if len(self.buf) < need + 2048:
            return out
        n = len(self.buf) - need                        # starts looked at now; the rest wait for more samples
        for s, w in self.WORDS.items():
            m = match(self.buf[:n + len(w) - 1], w)
            i = 0
            while True:
                hit = np.flatnonzero(np.abs(m[i:]) > 0.82)
                if not len(hit):
                    break
                a = i + hit[0]
                a += int(np.argmax(np.abs(m[a:a + 12000 // s])))        # the best fit within one bit
                out.append((s, self.block(a, s, w, m[a])))
                i = a + len(w)
        self.buf = self.buf[n:]
        return out

    def block(self, a, s, w, way):
        """The 16 words after a sync word."""
        step = 12000 / s
        part = self.buf[a:a + len(w)]
        zero = (part[w > 0].mean() + part[w < 0].mean()) / 2            # the sender is never exactly in the middle
        half = max(1, int(step * 0.3))
        mids = (a + (np.arange(32, 544) + 0.5) * step).astype(int)
        v = np.mean([self.buf[mids + k] for k in range(-half, half + 1)], axis=0)
        bits = (v > zero) == (way > 0)
        out, now_on = [], self.last
        self.last = None
        carried = now_on is not None
        for k in range(16):
            word = int("".join("1" if b else "0" for b in bits[32 * k:32 * k + 32]), 2)
            fixed, _ = bch_fix(word >> 1, 21, self.GEN, 1)
            if fixed is None:
                continue                                # damaged
            if fixed == self.IDLE >> 1 or not fixed >> 30:
                if now_on:
                    out.append((*now_on, carried))
                now_on, carried = None, False
                if fixed != self.IDLE >> 1:
                    now_on = [(fixed >> 12 & 0x3FFFF) << 3 | k // 2, fixed >> 10 & 3, 0]
            elif now_on:
                now_on[2] += 1
        if now_on:
            out.append((*now_on, carried))
            self.last = now_on
        return out


# ---------------------------------------------------------------- distress beacons, 406 MHz
BAUDOT = dict(zip((0b111000, 0b110011, 0b101110, 0b110010, 0b110000, 0b110110, 0b101011, 0b100101, 0b101100, 0b111010, 0b111110, 0b101001,
                   0b100111, 0b100110, 0b100011, 0b101101, 0b111101, 0b101010, 0b110100, 0b100001, 0b111100, 0b101111, 0b111001, 0b110111,
                   0b110101, 0b110001, 0b100100, 0b011000, 0b010111, 0b001101, 0b011101, 0b011001, 0b010000, 0b001010, 0b000001, 0b010101,
                   0b011100, 0b001100, 0b000011), "ABCDEFGHIJKLMNOPQRSTUVWXYZ -/0123456789"))
MID = {503: "Australia", 512: "New Zealand", 525: "Indonesia", 553: "Papua New Guinea", 520: "Fiji", 540: "New Caledonia", 563: "Singapore",
       564: "Singapore", 565: "Singapore", 566: "Singapore", 533: "Malaysia", 548: "Philippines", 550: "Timor-Leste", 338: "United States",
       366: "United States", 367: "United States", 368: "United States", 369: "United States", 232: "United Kingdom", 233: "United Kingdom",
       234: "United Kingdom", 235: "United Kingdom", 431: "Japan", 432: "Japan", 412: "China", 413: "China", 414: "China", 477: "Hong Kong",
       538: "Marshall Islands", 636: "Liberia", 351: "Panama", 352: "Panama", 353: "Panama", 354: "Panama", 370: "Panama", 371: "Panama"}
BCH1, BCH2 = 0b1001101101100111100011, 0b1010100111001


def bch(value, bits, gen):
    """The check bits of a value."""
    n = gen.bit_length() - 1
    v = value << n
    for i in range(bits + n - 1, n - 1, -1):
        if v >> i & 1:
            v ^= gen << (i - n)
    return v


def bch_fix(word, bits, gen, most):
    """Repair up to `most` wrong bits. Returns (word, how many), or (word, None)."""
    n = gen.bit_length() - 1

    def left(w):
        return bch(w >> n, bits, gen) ^ (w & (1 << n) - 1)
    s = left(word)
    if not s:
        return word, 0
    one = [left(1 << i) for i in range(bits + n)]
    for i, a in enumerate(one):
        if a == s:
            return word ^ 1 << i, 1
    if most > 1:
        at = {a: i for i, a in enumerate(one)}
        for i, a in enumerate(one):
            j = at.get(a ^ s)
            if j is not None and j != i:
                return word ^ 1 << i ^ 1 << j, 2
    return word, None


def beacon_message(bits):
    """The 144 (or 112) bits of a message, sync included, to {field: value}. None if the check bits don't fit."""
    s = "".join(str(int(b)) for b in bits)
    if s[15:24] not in ("000101111", "011010000"):
        return None
    test = s[15:24] == "011010000"
    long = s[24] == "1"
    if len(s) < (144 if long else 112):
        return None
    word, fixed = bch_fix(int(s[24:106], 2), 61, BCH1, 2)
    if fixed is None:
        return None
    s = s[:24] + f"{word:082b}" + s[106:]
    second = None
    if long:
        word, second = bch_fix(int(s[106:144], 2), 26, BCH2, 1)
        s = s[:106] + f"{word:038b}"

    def v(a, b):
        return int(s[a - 1:b], 2)                       # bit numbers as in the specification

    def text(a, b):
        return "".join(BAUDOT.get(v(i, i + 5), "?") for i in range(a, b, 6)).strip()
    d = {"test": test, "long": long, "country": v(27, 36), "hex": f"{v(25, 144) if long else v(25, 112) :0{30 if long else 22}X}", "fixed": fixed + (second or 0)}
    d["what"], who = "Distress beacon", ""
    fine = long and second is not None
    lat = lon = None

    def offset(a, minutes):
        """Signed offset in degrees: sign bit, minutes, then 4-second steps. None when it holds its default value."""
        m, sec = v(a + 1, a + minutes), v(a + minutes + 1, a + minutes + 4)
        if sec == 15:
            return None
        return (1 if s[a - 1] == "1" else -1) * (m / 60 + sec * 4 / 3600)

    def add(c, neg, off):
        c += off or 0
        return -c if neg else c
    if s[25] == "1":                                    # user protocols, with or without a position
        p = s[36:39]
        if p == "010":
            t = text(40, 75)
            d["what"], who = "EPIRB (ship)", f"MMSI ending {t}" if t.isdigit() else f"Call sign {t}"
        elif p == "110":
            digits = "".join("0123456789"[k] if k < 10 else "" for k in (v(64, 67), v(68, 71), v(72, 75)))
            d["what"], who = "EPIRB (ship)", f"Call sign {(text(40, 63) + digits).strip()}"
        elif p == "001":
            d["what"], who = "ELT (aircraft)", f"Registration {text(40, 81)}"
        elif p == "011":
            t = s[39:42]
            d["what"] = {"000": "ELT (aircraft)", "001": "ELT (aircraft)", "011": "ELT (aircraft)", "010": "EPIRB (ship, floats free)",
                         "100": "EPIRB (ship)", "110": "PLB (personal)"}.get(t, "Distress beacon")
            if t == "011":
                who = f"Aircraft address {v(44, 67):06X}"
            elif t == "001":
                who = f"Operator {text(44, 61)}, serial {v(62, 73)}"
            else:
                who = f"Serial {v(44, 63)}"
        elif p == "111":
            d["what"] = "Test beacon"
        elif p == "000":
            d["what"] = "Orbitography reference beacon"
        elif p == "100":
            who = "National coding"
        if fine and p not in ("000", "100", "111") and v(109, 115) <= 90 and v(121, 128) <= 180:
            lat = add(v(109, 115) + v(116, 119) * 4 / 60, s[107] == "1", 0)
            lon = add(v(121, 128) + v(129, 132) * 4 / 60, s[119] == "1", 0)
        idbits = s[25:85]
    elif long:
        p = s[36:40]
        standard = {"0010": "EPIRB (ship)", "0011": "ELT (aircraft)", "0100": "ELT (aircraft)", "0101": "ELT (aircraft)", "0110": "EPIRB (ship)",
                    "0111": "PLB (personal)", "1100": "Ship security alert", "1110": "Test beacon"}
        national = {"1000": "ELT (aircraft)", "1010": "EPIRB (ship)", "1011": "PLB (personal)", "1111": "Test beacon"}
        if p in standard:
            d["what"] = standard[p]
            who = (f"MMSI ending {v(41, 60):06d}" if p in ("0010", "1100") else f"Aircraft address {v(41, 64):06X}" if p == "0011"
                   else f"Serial {v(56, 64)}" if p == "0101" else f"Certificate {v(41, 50)}, serial {v(51, 64)}" if p != "1110" else "")
            if v(66, 74) <= 360 and v(76, 85) <= 720:
                lat = add(v(66, 74) / 4, s[64] == "1", offset(113, 5) if fine else 0)
                lon = add(v(76, 85) / 4, s[74] == "1", offset(123, 5) if fine else 0)
            idbits = s[25:64] + "0" + "1" * 9 + "0" + "1" * 10
        elif p in national:
            d["what"], who = national[p], f"National number {v(41, 58)}"
            if v(60, 66) <= 90 and v(73, 80) <= 180 and v(67, 71) < 30 and v(81, 85) < 30:
                on = fine and s[109] == "1"
                lat = add(v(60, 66) + v(67, 71) * 2 / 60, s[58] == "1", offset(113, 2) if on else 0)
                lon = add(v(73, 80) + v(81, 85) * 2 / 60, s[71] == "1", offset(120, 2) if on else 0)
            idbits = s[25:58] + "0" + "1" * 7 + "0" * 5 + "0" + "1" * 8 + "0" * 5
        elif p in ("1101", "1001"):                     # return link service, and aircraft in distress
            if p == "1101":
                d["what"] = {"00": "ELT (aircraft)", "01": "EPIRB (ship)", "10": "PLB (personal)", "11": "Test beacon"}[s[40:42]]
            else:
                d["what"] = "Test beacon" if s[40:42] == "11" else "ELT (aircraft in distress)"
                who = f"Aircraft address {v(43, 66):06X}" if s[40:42] == "00" else ""
                if s[66:85] == "1111110101111111010":
                    d["cancelled"] = True
            if v(68, 75) <= 180 and v(77, 85) <= 360:
                lat = add(v(68, 75) / 2, s[66] == "1", offset(115, 4) if fine else 0)
                lon = add(v(77, 85) / 2, s[75] == "1", offset(124, 4) if fine else 0)
            idbits = s[25:66] + "0" + "1" * 8 + "0" + "1" * 9
        else:
            idbits = s[25:85]
    else:
        idbits = s[25:85]
    if lat is not None and abs(lat) <= 90 and abs(lon) <= 180:
        d["lat"], d["lon"] = lat, lon
    d["who"], d["id"] = who, f"{int(idbits, 2):015X}"
    return d


def beacon_burst(x, rate):
    """Decode one burst of complex samples. Returns (fields, carrier in Hz) or None."""
    n = 1 << 16
    spec = np.abs(np.fft.fft(x * np.hanning(len(x)), n))
    f0 = np.fft.fftfreq(n, 1 / rate)[int(np.argmax(spec))]
    x = x * np.exp(-2j * np.pi * f0 * np.arange(len(x)) / rate)
    y = signal.resample_poly(x, 1, max(1, int(rate // 12000)))
    r = rate / max(1, int(rate // 12000))
    total = np.concatenate([[0], np.cumsum(y)])
    want = [np.array([1] * 15 + [int(c) for c in sync]) * 2.0 - 1 for sync in ("000101111", "011010000")]

    def soft(at, baud, count):
        """Each bit is two halves of opposite phase, so comparing them needs no carrier recovery."""
        half = r / baud / 2
        e = at + np.arange(2 * count + 1) * half
        if e[-1] >= len(total) - 1:
            return None
        cut = np.interp(e, np.arange(len(total)), total)
        z = np.diff(cut)
        turn = z[1::2] * np.conj(z[0::2])
        return turn.imag / (np.abs(turn) + 1e-12)
    best = (0, 0, 1)
    for at in range(0, max(0, len(y) - int(30 * r / 400) * 4), 3):
        m = soft(at, 400, 24)
        if m is None:
            break
        for w in want:
            c = float(m @ w)
            if abs(c) > abs(best[0]):
                best = (c, at, np.sign(c))
    if abs(best[0]) < 14:
        return None
    for count in (144, 112):
        tries = []
        for baud in np.arange(395, 405.1, 0.5):
            for at in range(max(0, best[1] - 6), best[1] + 7, 2):
                m = soft(at, baud, count)
                if m is not None:
                    tries.append((float(np.abs(m).sum()), baud, at))
        for _, baud, at in sorted(tries, reverse=True)[:6]:
            bits = soft(at, baud, count) * best[2] > 0
            d = beacon_message(bits)
            if d and (d["long"] or count == 112):
                return d, f0
    return None


class BeaconRadio:
    """Watches 406.0 to 406.1 MHz for bursts of about half a second."""
    RATE = 120000

    def __init__(self, lo):
        self.mid = 406.05e6
        self.mix = Mixer(self.mid - lo, 10, 55e3)
        self.old, self.on, self.quiet, self.floor = deque(maxlen=4), [], 0, None

    def feed(self, iq):
        """[(fields or None, frequency, level)] for every burst that ended."""
        x = self.mix(iq)
        s = np.abs(np.fft.fft(x[:len(x) // 1024 * 1024].reshape(-1, 1024) * np.hanning(1024), axis=1)) ** 2
        s = s.mean(0)
        s[0] = s[1] = s[-1] = 0
        f = np.fft.fftfreq(1024, 1 / self.RATE)
        s = np.where(np.abs(f) <= 50e3, s, 0)
        noise = float(np.median(s[np.abs(f) <= 50e3])) + 1e-12
        up = 10 * np.log10(float(s.max()) / noise + 1e-12)
        out = []
        if up > 13:
            if not self.on:
                self.on, self.level = list(self.old), 0
            self.on.append(x)
            self.level, self.quiet = max(self.level, up), 0
        elif self.on:
            self.on.append(x)
            self.quiet += 1
        self.old.append(x)
        long = len(self.on) * len(x) / self.RATE
        if self.on and (self.quiet >= 2 or long > 1.2):
            if 0.35 < long:
                got = beacon_burst(np.concatenate(self.on), self.RATE)
                if got:
                    out.append((got[0], self.mid + got[1], self.level))
                elif long <= 1.2:
                    out.append((None, self.mid + f[int(np.argmax(s))], self.level))
            self.on, self.quiet = [], 0
        return out


class HomingRadio:
    """A homing transmitter sweeps an audio tone down through at least 700 Hz, 2 to 4 times a second."""
    RATE = 12000

    def __init__(self, offset):
        self.mix, self.buf = Mixer(offset, 100, 4e3, 1201), np.zeros(0)

    def feed(self, iq):
        self.buf = np.concatenate([self.buf, np.abs(self.mix(iq))])
        if len(self.buf) < 2 * self.RATE:
            return []
        x, self.buf = self.buf, np.zeros(0)
        return [self.sweeps(x / (x.mean() + 1e-12) - 1)]

    def sweeps(self, x):
        """Sweeps a second, or 0."""
        n, hop = 512, 240                               # 20 ms steps
        f = np.fft.rfftfreq(n, 1 / self.RATE)
        use = (f > 250) & (f < 1700)
        rows = np.array([np.abs(np.fft.rfft(x[i:i + n] * np.hanning(n))) for i in range(0, len(x) - n, hop)]) ** 2
        rows = rows[:, use]
        clear = rows.max(1) > 6 * np.median(rows, 1)
        tone = f[use][rows.argmax(1)]
        if clear.mean() < 0.6 or np.percentile(tone, 95) - np.percentile(tone, 5) < 500:
            return 0
        steps = np.diff(tone)
        jumps = int((np.abs(steps) > 350).sum())        # each sweep ends in one jump back to its start
        seconds = len(tone) * hop / self.RATE
        glide = np.median(np.abs(steps))
        smooth = max((steps < 0).mean(), (steps > 0).mean())
        rate = jumps / seconds
        return rate if 1.5 <= rate <= 5 and glide < 200 and smooth > 0.55 else 0


# ---------------------------------------------------------------- helper programs
class Helper(Piped):
    """A decoder program that hands each line of JSON to the finder."""

    def __init__(self, got):
        super().__init__()
        self.got = got

    def line(self, s):
        self.got(json.loads(s))


TPMS = r"TPMS|\btyres?\b|\btires?\b"
HOME = r"Efergy e2|CurrentCost|emonTx|BlueLine|Cent-a-meter|Revolt NC|Mode F,"                      # power monitors sold for homes, on 433.92 MHz
UTILITY = r"\bERT\b|Standard Consumption|Badger ORION|Neptune|Mueller|Master Meter|Gridstream|Flowis"  # on the meters themselves, 902 to 928 MHz


class SensorTool(Helper):
    """rtl_433, given only the kinds of sensor named by `want`. It hears much weaker tyre sensors in 300 kHz than in the full
    1.2 MHz, and they all sit close to the middle. Meters spread out, so they get the full width."""
    tool, package, listening = "rtl_433", "rtl-433", ""
    known = None

    def __init__(self, got, freq, want=TPMS + "|" + HOME, narrow=4):
        super().__init__(got)
        self.freq, self.want, self.narrow = freq, want, narrow
        self.fir = Fir(signal.firwin(65, 140e3, fs=FS), 4) if narrow > 1 else lambda iq: iq / 2

    def feed(self, iq):
        y = self.fir(iq) * 255
        b = np.empty(2 * len(y), np.uint8)
        b[0::2], b[1::2] = np.clip(y.real + 127.5, 0, 255), np.clip(y.imag + 127.5, 0, 255)
        self.push(b.tobytes())

    @classmethod
    def protocols(cls, want):
        """The numbers of the decoders whose names match, including the ones rtl_433 leaves off."""
        if cls.known is None:
            p = subprocess.run(["rtl_433", "-R", "help"], capture_output=True, text=True, timeout=10)
            cls.known = re.findall(r"\[(\d+)\]\*?\s+(.*)", p.stdout + p.stderr)
        return [n for n, name in cls.known if re.search(want, name, re.I)]

    def command(self):
        c = ["rtl_433", "-r", "cu8:-", "-s", str(FS // self.narrow), "-f", str(int(self.freq)), "-F", "json", "-M", "level", "-C", "si",
             "-Y", "classic", "-Y", "minlevel=-30"]
        for n in self.protocols(self.want):
            c += ["-R", n]
        return c


class AcarsTool(Helper):
    tool, package, listening = "acarsdec", "acarsdec", ""

    def __init__(self, got, lo):
        super().__init__(got)
        self.mix = [Mixer(f - lo, 100, 4.5e3, 1201) for f in ACARS_AT]
        self.mean = np.ones(len(ACARS_AT))
        self.lowest = 0

    def command(self):
        return ["acarsdec", "--output", "json:file", "-m", "1", "--sndfile", f"/dev/stdin,subtype=2,channels={len(self.mix)}"]

    def feed(self, iq):
        rows = []
        for k, m in enumerate(self.mix):
            a = np.abs(m(iq))
            level = np.linspace(self.mean[k], a.mean() + 1e-9, len(a))
            self.mean[k] = a.mean() + 1e-9
            rows.append(np.clip((a / level - 1) * 0.5, -1, 1) * 28000)
        self.push(np.stack(rows, 1).astype("<i2").tobytes())


class VdlTool(Helper):
    """dumpvdl2 wants a multiple of 105 kHz: 1.2 MHz times 7, divided by 40, is 210 kHz."""
    tool, package, listening = "dumpvdl2", "dumpvdl2", ""
    MID = 136.9375e6

    def __init__(self, got, lo):
        super().__init__(got)
        self.shift, self.old = Shift(self.MID - lo), np.zeros(400, np.complex64)
        self.taps = (signal.firwin(1281, 80e3, fs=7 * FS) * 7).astype(np.float32)

    def command(self):
        return ["dumpvdl2", "--iq-file", "-", "--sample-format", "S16_LE", "--oversample", "2", "--centerfreq", str(int(self.MID)),
                "--output", "decoded:json:file:path=-", *[str(int(f)) for f in VDL_AT]]

    def feed(self, iq):
        x = np.concatenate([self.old, self.shift(iq)])
        self.old = x[-400:]
        y = signal.upfirdn(self.taps, x, 7, 40)[70:70 + len(iq) * 7 // 40]
        z = np.empty(2 * len(y), "<i2")
        z[0::2], z[1::2] = np.clip(y.real * 32000, -32767, 32767), np.clip(y.imag * 32000, -32767, 32767)
        self.push(z.tobytes())


# ---------------------------------------------------------------- tyres and meters
def tyre(d):
    """The readings of one tyre sensor message, in kPa and Celsius."""
    out = {"model": str(d.get("model", "?")), "id": str(d.get("id", "?"))}
    for name, scale in (("pressure_kPa", 1), ("pressure_PSI", 6.894757), ("pressure_bar", 100), ("pressure_psi", 6.894757)):
        if isinstance(d.get(name), (int, float)):
            out["kpa"] = d[name] * scale
            break
    t = d.get("temperature_C")
    if t is None and isinstance(d.get("temperature_F"), (int, float)):
        t = (d["temperature_F"] - 32) / 1.8
    if isinstance(t, (int, float)):
        out["temp"] = float(t)
    if "battery_ok" in d:
        out["battery"] = "OK" if d["battery_ok"] else "Low"
    skip = {"time", "type", "model", "id", "mod", "freq", "freq1", "freq2", "rssi", "snr", "noise", "mic", "battery_ok"}
    out["more"] = {k.replace("_", " "): v for k, v in d.items() if k not in skip and not k.startswith(("pressure_", "temperature_"))}
    return out


def pressure(kpa):
    return f"{kpa:.0f} kPa ({kpa / 6.894757:.0f} psi)"


# ---------------------------------------------------------------- the tab's source
def meter(d):
    """(kind of meter, its main readings, every other field) from one rtl_433 message."""
    model = str(d.get("model", ""))
    code = d.get("ert_type")
    kind = ("Power meter" if code in (4, 5, 7, 8) or re.search(r"Efergy|Current|emon|BlueLine|CMR113|Revolt|Gridstream|LandisGyr|IDM", model, re.I) else
            "Water meter" if code in (3, 11, 13) or re.search(r"ORION|Neptune|Mueller|HotRod|Master|Arad|Dialog", model, re.I) else
            "Gas meter" if code in (2, 9, 12) else "Meter")
    skip = {"time", "type", "model", "id", "ID", "mod", "freq", "freq1", "freq2", "rssi", "snr", "noise", "mic"}
    units = {"W": "W", "kW": "kW", "kWh": "kWh", "Wh": "Wh", "A": "A", "V": "V", "m3": "m³", "L": "L", "gal": "gal"}
    main, more = [], []
    for k, v in d.items():
        if k in skip or isinstance(v, (list, dict)):
            continue
        name, _, unit = k.rpartition("_")
        if unit not in units:
            name, unit = k, ""
        name = name.replace("_", " ")
        text = f"{v:,.2f}".rstrip("0").rstrip(".") if isinstance(v, float) else str(v)
        text += f" {units[unit]}" if unit else ""
        if isinstance(v, (int, float)) and re.search(r"power|current|energy|consumption|volume|reading|total", name, re.I):
            main.append(f"{name.lower()} {text}")
        more.append((name[:1].upper() + name[1:], text))
    return kind, ", ".join(main[:3]) or "No reading in this message", more


def page(kind, words):
    """What sort of pager message it is, and how long, without what it says. The sort is by custom: 0 for digits, 3 for text."""
    if not words:
        return "a beep, no message"
    return f"digits, up to {words * 5}" if kind == 0 else f"text, about {max(1, words * 20 // 7)} characters" if kind == 3 else f"a message, {words * 20} bits"


class Channel:
    """One signal in the window being followed: its narrow samples, demodulated."""

    def __init__(self, f, lo, radio):
        self.f, self.radio = f, radio
        self.mix, self.prev = Mixer(round(f - lo), 25, 8e3, 401), 1.0 + 0j
        self.born = self.seen = time.time()
        self.named, self.level = False, 0.0

    def feed(self, iq):
        x = self.mix(iq)
        hz, self.prev = discriminate(x, self.prev, 48000)
        return self.radio.feed(np.clip(hz, -9000, 9000))


class Finder(Packets):
    columns = ("Last heard", "Signal", "MHz", "From", "Latest", "Heard", "Level")
    LIMIT = 300

    def __init__(self):
        super().__init__()
        self.windows, self.at, self.hold = CHOICES[0][1], 0, False
        self.seen = OrderedDict()
        self.q, self.ev = deque(maxlen=48), threading.Event()
        self.since = self.until = 0.0
        self.trouble = {}
        self.place = lambda: None

    # ---- which window ----
    def use(self, windows):
        self.windows, self.at, self.hold = windows, 0, False
        self.arrive()

    @property
    def window(self):
        return self.windows[self.at]

    def arrive(self):
        self.since = time.time()
        self.until = self.since + self.window.dwell

    def due(self):
        return len(self.windows) > 1 and not self.hold and time.time() > self.until

    def advance(self, usable=lambda w: True):
        for _ in self.windows:
            self.at = (self.at + 1) % len(self.windows)
            if usable(self.window):
                break
        self.arrive()

    def linger(self, seconds=15):
        """Something is there: stay a little longer, but never over 90 seconds."""
        self.until = max(self.until, min(time.time() + seconds, self.since + 90))

    # ---- samples in, from the radio's thread ----
    def feed(self, raw, lo, fs):
        if self.running and fs == FS:
            self.q.append((raw, lo))
            self.ev.set()

    def run(self):
        self.q.clear()
        self.lo, self.kind, self.tool, self.radios, self.channels, self.ignore = None, None, None, [], [], {}
        try:
            while not self.halt.is_set():
                if not self.q:
                    self.ev.wait(0.3)
                    self.ev.clear()
                    continue
                raw, lo = self.q.popleft()
                w = self.window
                if abs(lo - w.lo) > 1:
                    continue                            # samples from before the last move
                if lo != self.lo or self.kind is not w:
                    self.enter(w, lo)
                self.block(raw, w)
        finally:
            self.leave()

    def leave(self):
        if self.tool:
            self.tool.stop()
        self.tool, self.radios, self.channels = None, [], []

    def enter(self, w, lo):
        self.leave()
        self.lo, self.kind, self.ignore = lo, w, {}
        if w.kind == "tyres":
            self.tool = SensorTool(self.got_sensor, lo)
        elif w.kind == "meters":
            self.tool = SensorTool(self.got_sensor, lo, UTILITY, 1)
        elif w.kind == "acars":
            self.tool = AcarsTool(self.got_acars, lo)
        elif w.kind == "vdl":
            self.tool = VdlTool(self.got_vdl, lo)
        elif w.kind == "beacon":
            self.radios = [BeaconRadio(lo)]
        elif w.kind == "homing":
            self.radios = [HomingRadio(f - lo) for f in w.freqs]
        if self.tool:
            self.tool.start()

    def block(self, raw, w):
        if self.tool:
            if self.tool.failed:
                self.trouble[w.kind] = self.tool.note
            else:
                self.trouble.pop(w.kind, None)
        b = np.frombuffer(raw, np.uint8).astype(np.float32).reshape(-1, 2) / 127.5 - 1
        iq = (b[:, 0] + 1j * b[:, 1]).astype(np.complex64)
        if self.tool:
            self.tool.feed(iq)
        elif w.kind == "beacon":
            for d, f, level in self.radios[0].feed(iq):
                self.got_beacon(d, f, level)
        elif w.kind == "homing":
            for r, f in zip(self.radios, w.freqs):
                for rate in r.feed(iq):
                    if rate:
                        self.note_signal(("homing", f), "Homing tone (ELT or EPIRB)", f, "", f"Tone sweeping {rate:.1f} times a second", None,
                                         [("What it is", "The tone rescuers home in on. It carries no name or position."),
                                          ("Also check", "The 406 MHz window, where the same beacon says who it is")])
        else:
            self.follow(iq, w)

    def follow(self, iq, w):
        """Find the signals in this window and give each its own decoder."""
        n = 4096
        s = (np.abs(np.fft.fft(iq[:len(iq) // n * n].reshape(-1, n) * np.hanning(n).astype(np.float32), axis=1)) ** 2).mean(0)
        s = np.fft.fftshift(s)
        f = (np.arange(n) - n // 2) * FS / n
        floor = float(np.median(s)) + 1e-12
        s[np.abs(f) < 3e3] = floor                      # the receiver's own spike in the middle
        wide = np.convolve(s, np.ones(41) / 41, "same") / floor
        wide[np.abs(f) > REACH] = 0
        t = time.time()
        for _ in range(6):
            k = int(np.argmax(wide))
            up = 10 * np.log10(wide[k] + 1e-12)
            if up < 5:
                break
            a, b = max(0, k - 34), k + 35
            part = s[max(0, k - 20):k + 21] - floor
            wide[a:b] = 0
            if np.convolve(part, np.ones(3), "same").max() > 0.8 * part.sum():
                continue                                # a bare carrier, usually from electronics nearby
            at = self.lo + float((np.maximum(part, 0) * f[max(0, k - 20):k + 21]).sum() / np.maximum(part, 0).sum())
            old = next((c for c in self.channels if abs(c.f - at) < 9e3), None)
            if old:
                old.seen, old.level = t, max(up, old.level * 0.98)
            elif len(self.channels) < 4 and self.ignore.get(round(at / 1e4), 0) < t and self.inside(at, w):
                c = Channel(at, self.lo, BalloonRadio() if w.kind == "balloon" else PagerRadio())
                c.level = up
                self.channels.append(c)
        for c in list(self.channels):
            for got in c.feed(iq):
                c.named = True
                (self.got_balloon if w.kind == "balloon" else self.got_pager)(got, c)
            if t - c.seen > 4 or (not c.named and t - c.born > 12):
                self.channels.remove(c)
                if not c.named and t - c.born > 6:
                    self.ignore[round(c.f / 1e4)] = t + 60      # give the others a turn
                    if c.level > 10:
                        self.note_signal(("other", round(c.f / 12500)), "Not identified", round(c.f / 12500) * 12500, "",
                                         f"Not a {'weather balloon this can read' if w.kind == 'balloon' else 'POCSAG pager'}", c.level,
                                         [("Tip", "Double-click the row to listen to it")], linger=False)

    @staticmethod
    def inside(f, w):
        return 400.1e6 <= f <= 406e6 if w.kind == "balloon" else 450.3e6 < f < 450.4e6 if w.lo > 4e8 else f > 29.7e6

    # ---- results ----
    def note_signal(self, key, kind, f, who, text, level, pairs, linger=True):
        with self.lock:
            old = self.seen.pop(key, None)
            count = (old["count"] if old else 0) + 1
            if key[0] != "other" and (not old or old["text"] != text or key[0] != "pager"):       # pager data without a new message is no news
                self.fresh.append((time.time(), (kind, f, who, text)))
            self.seen[key] = {"time": now(), "at": time.time(), "kind": kind, "f": f, "who": who, "text": text, "level": level, "pairs": pairs,
                              "count": count, "first": old["first"] if old else now()}
            while len(self.seen) > self.LIMIT:
                self.seen.popitem(last=False)
            self.changed += 1
        if linger:
            self.linger(15 if linger is True else linger)

    def keys(self):
        with self.lock:
            return list(reversed(self.seen))

    def rows(self):
        with self.lock:
            return [(v["time"], v["kind"], f"{v['f'] / 1e6:.4f}".rstrip("0") if v["f"] else "", v["who"], v["text"], str(v["count"]),
                     f"{v['level']:.0f} dB" if v["level"] is not None else "") for v in reversed(self.seen.values())]

    def details(self, key):
        with self.lock:
            v = self.seen.get(key)
        if not v:
            return []
        return [("Signal", v["kind"]), ("Frequency", f"{v['f'] / 1e6:.4f} MHz" if v["f"] else ""), ("From", v["who"]), *v["pairs"],
                ("Heard", f"{v['count']} times, first at {v['first']}" if v["count"] > 1 else "once"), ("Level", f"{v['level']:.0f} dB above the noise" if v["level"] is not None else "")]

    def got_tyre(self, d):
        t = tyre(d)
        f, snr = d.get("freq") or d.get("freq1") or self.window.lo / 1e6, d.get("snr")
        key = ("tyre", t["model"], t["id"])
        read = [pressure(t["kpa"])] if "kpa" in t else []
        read += [f"{t['temp']:.0f} °C"] if "temp" in t else []
        self.note_signal(key, f"Tyre sensor ({t['model']})", f * 1e6, t["id"], ", ".join(read) or "No pressure in this message", snr,
                         [("Pressure", pressure(t["kpa"]) if "kpa" in t else ""), ("Temperature", f"{t['temp']:.0f} °C" if "temp" in t else ""),
                          ("Battery", t.get("battery", "")), *t["more"].items()])

    def got_sensor(self, d):
        if d.get("type") == "TPMS" or any(k.startswith("pressure_") for k in d):
            self.got_tyre(d)
            return
        kind, text, more = meter(d)
        f = d.get("freq") or d.get("freq1") or self.window.lo / 1e6
        who = str(next((d[k] for k in ("id", "ID", "EndpointID", "ERTSerialNumber") if k in d), ""))
        self.note_signal(("meter", str(d.get("model")), who), f"{kind} ({d.get('model', '?')})", f * 1e6, who, text, d.get("snr"), more)

    def got_acars(self, d):
        text = " ".join(str(d.get("text", "")).split())
        f = float(d.get("freq") or 0) * 1e6
        k = d.get("channel")
        if not f and isinstance(k, int) and 0 <= k < len(ACARS_AT):
            f = ACARS_AT[k]
        self.aircraft("ACARS", f, d.get("tail", ""), d.get("flight", ""), d.get("label", ""), text, None,
                      "" if not d.get("block_id") else "The ground" if str(d["block_id"]).isalpha() else "The aircraft")

    def got_vdl(self, d):
        v = d["vdl2"]
        a = v.get("avlc", {})
        m = a.get("acars", {})
        level = v["sig_level"] - v["noise_level"] if "sig_level" in v and "noise_level" in v else None
        src = a.get("src", {})
        if not m:
            self.aircraft("VDL2", v.get("freq", 0), src.get("addr", ""), "", a.get("frame_type", ""), "(link housekeeping)", level, src.get("type", ""))
            return
        self.aircraft("VDL2", v.get("freq", 0), m.get("reg", ""), m.get("flight", ""), m.get("label", ""), " ".join(m.get("msg_text", "").split()), level)

    def aircraft(self, how, f, tail, flight, label, text, level, sender=""):
        tail = str(tail).strip(". ")
        who = " ".join(x for x in (str(flight).strip(), tail) if x)
        self.note_signal((how, tail, flight, label, text), f"{how} message", f, who, text or "(no text)", level,
                         [("Aircraft", tail), ("Flight", flight), ("Airline", names.airline(names.callsign(flight))[0]), ("Sent by", sender), ("Label", label), ("Message", text or "(no text)")])

    def got_balloon(self, d, c):
        f = d.get("set to") or round(c.f / 1e4) * 1e4
        text = "Position is encrypted" if d.get("encrypted") else "Waiting for a position"
        pairs = [("Type", "Vaisala RS41"), ("Serial", d["serial"])]
        if "lat" in d:
            text = f"{d['alt'] / 1000:.1f} km up, {'rising' if d['climb'] > 0.5 else 'falling' if d['climb'] < -0.5 else 'level'} {abs(d['climb']):.0f} m/s"
            pairs += [("Height", f"{d['alt']:.0f} m"), ("Climb", f"{d['climb']:+.1f} m/s"), ("Speed", f"{d['speed'] * 3.6:.0f} km/h towards {d['heading']:.0f}°"),
                      ("Position", f"{d['lat']:.5f}, {d['lon']:.5f}"), ("GPS satellites", d["sats"])]
        if "temp" in d:
            text += f", {d['temp']:.0f} °C"
            pairs.append(("Air temperature", f"{d['temp']:.1f} °C"))
        elif not d.get("encrypted"):
            pairs.append(("Air temperature", "After up to 51 s, when its calibration has arrived"))
        if "humidity" in d:
            pairs.append(("Humidity", f"{d['humidity']:.0f} %"))
        pairs += [("Battery", f"{d['battery']:.1f} V"), ("Frame", d["frame"])]
        self.note_signal(("balloon", d["serial"]), "Weather balloon (RS41)", f, d["serial"], text, c.level, pairs)
        with self.lock:
            if "lat" in d:
                self.seen[("balloon", d["serial"])]["spot"] = d["lat"], d["lon"]

    def got_pager(self, got, c):
        speed, pages = got
        f = round(c.f / 12500) * 12500
        key = ("pager", f, speed)
        with self.lock:
            last = list(self.seen.get(key, {}).get("pages", ()))
        for number, kind, words, carried in pages:
            if carried and last and last[-1][1] == number:
                last.pop()                              # the rest of a message that began in the block before
            last.append((now(), number, page(kind, words)))
        last = last[-12:]
        text = f"To pager {last[-1][1]}: {last[-1][2]}" if last else "Paging data"
        self.note_signal(key, f"Pager transmitter (POCSAG {speed})", f, "", text, c.level,
                         [("Speed", f"{speed} bits a second"), ("Counted", "Data blocks, not messages"),
                          ("What they say", "Not shown: they are other people's messages, often medical"),
                          *((at, f"To {number}: {what}") for at, number, what in reversed(last))], linger=False)
        with self.lock:
            self.seen[key]["pages"] = last

    def got_beacon(self, d, f, level):
        if d is None:
            self.note_signal(("burst", round(f / 1e3)), "Burst on 406 MHz", f, "", "Too weak or damaged to read", level, [])
            return
        what = d["what"] + (", self-test" if d["test"] else "")
        text = "Alert cancelled" if d.get("cancelled") else "Self-test, not an alert" if d["test"] else "Test coding" if "Test" in d["what"] else "ACTIVE: sending an alert"
        country = MID.get(d["country"], f"code {d['country']}")
        self.note_signal(("beacon", d["id"], d["test"]), what, f, f"{d['who']}, {country}".strip(", "), text, level,
                         [("Beacon ID", d["id"]), ("Country", country), ("Position", f"{d['lat']:.4f}, {d['lon']:.4f}" if "lat" in d else "Not in the message"),
                          ("Corrected bits", d["fixed"] or ""), ("Message", d["hex"])], linger=60)
        if "lat" in d:
            with self.lock:
                self.seen[("beacon", d["id"], d["test"])]["spot"] = d["lat"], d["lon"]

    def status(self):
        w = self.window
        left = max(0, self.until - time.time())
        turn = "" if len(self.windows) < 2 else ", staying here" if self.hold else f", {left:.0f} s left, then {self.windows[(self.at + 1) % len(self.windows)].name.split(',')[0].split(' (')[0]}"
        return f"Listening for {w.name}{turn}. {len(self.seen)} found" + (f". {self.trouble[w.kind]}" if w.kind in self.trouble else "")
