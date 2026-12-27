import ctypes as C
import glob
import gzip
import importlib.util
import io
import itertools
import json
import os
import re
import shutil
import socket
import sqlite3
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
import urllib.error
import wave
import zipfile
from types import SimpleNamespace
from unittest import mock

import numpy as np
from scipy import signal

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from spectrumdeck import channels as ch
from spectrumdeck import airsea, devices, dsp, gps, history, mac, maps, monitor, names, power, rds, record, sats, signals, stations, world

RNG = np.random.default_rng(1)

history.FOLDER = tempfile.mkdtemp()             # never the real history
world.FOLDER = tempfile.mkdtemp()
power.LOG = os.path.join(tempfile.mkdtemp(), "power.log")       # never the real one: these windows read made-up batteries
devices._board[0] = True                        # as on a uConsole. WithoutBoard tests the rest


def blocks(fs, seconds, make, noise=0.003):
    n = {1200000: 51200, 2400000: 102400}[fs]
    k = int(seconds * fs / n)
    t = np.arange(k * n) / fs
    x = make(t) + noise * (RNG.standard_normal(len(t)) + 1j * RNG.standard_normal(len(t)))
    return x.astype(np.complex64).reshape(k, n)


def fm(t, offset, msg_hz):
    dt = t[1] - t[0]
    return 0.2 * np.exp(2j * np.pi * (offset * t + np.cumsum(msg_hz) * dt))


def peak_tone(a):
    s = np.abs(np.fft.rfft(a * np.hanning(len(a))))
    return np.argmax(s) * dsp.AUDIO_RATE / len(a)


class Demods(unittest.TestCase):
    def run_demod(self, fs, offset, mode, make, seconds=2.2):
        d = dsp.Demod(fs, offset, mode)
        out = [d(b) for b in blocks(fs, seconds, make)]
        return np.concatenate([o[0] for o in out[8:]]), out[-1][1]

    def test_nfm_tone_ctcss_deviation_and_offset(self):
        for fs in (1200000, 2400000):
            a, info = self.run_demod(fs, 212500, "NFM", lambda t: fm(
                t, 212500 + 400, 1500 * np.sin(2 * np.pi * 1000 * t) + 400 * np.sin(2 * np.pi * 123.0 * t)))
            self.assertAlmostEqual(peak_tone(a), 1000, delta=2)
            self.assertEqual(info["tone"], 123.0)
            self.assertAlmostEqual(info["dev"], 1750, delta=350)
            self.assertAlmostEqual(info["ferr"], 400, delta=250)

    def test_no_false_ctcss_on_noise_or_speech_only(self):
        _, info = self.run_demod(1200000, 100000, "NFM", lambda t: fm(t, 100000, 1500 * np.sin(6283 * t)))
        self.assertIsNone(info["tone"])
        _, info = self.run_demod(1200000, 100000, "NFM", lambda t: 0 * t)
        self.assertIsNone(info["tone"])

    def every_tone(self, part):
        for tone in dsp.CTCSS[part::4]:
            _, info = self.run_demod(1200000, 50000, "NFM", lambda t: fm(t, 50000, 500 * np.sin(2 * np.pi * tone * t)))
            self.assertEqual(info["tone"], tone)

    def test_ctcss_tones_0(self):
        self.every_tone(0)

    def test_ctcss_tones_1(self):
        self.every_tone(1)

    def test_ctcss_tones_2(self):
        self.every_tone(2)

    def test_ctcss_tones_3(self):
        self.every_tone(3)

    def test_am(self):
        a, info = self.run_demod(1200000, -150000, "AM", lambda t: 0.1 * (1 + 0.6 * np.sin(2 * np.pi * 700 * t))
                                 * np.exp(-2j * np.pi * 150000 * t))
        self.assertAlmostEqual(peak_tone(a), 700, delta=2)
        self.assertAlmostEqual(info["dev"], 0.6, delta=0.08)

    def test_wfm(self):
        a, info = self.run_demod(1200000, 150000, "WFM", lambda t: fm(t, 150000, 60000 * np.sin(2 * np.pi * 2000 * t)))
        self.assertAlmostEqual(peak_tone(a), 2000, delta=2)
        self.assertAlmostEqual(info["dev"], 60000, delta=5000)

    def test_ssb_picks_the_right_side(self):
        tone = lambda t: 0.05 * np.exp(2j * np.pi * (80000 + 1200) * t)
        up, _ = self.run_demod(1200000, 80000, "USB", tone)
        self.assertAlmostEqual(peak_tone(up), 1200, delta=2)
        d = dsp.Demod(1200000, 80000, "LSB")
        lev = [np.abs(d.chan(d.stage2(d.stage1(b)))).mean() for b in blocks(1200000, 0.5, lambda t: 0 * t)]
        self.assertLess(lev[-1], 0.01)

    def test_cw_is_a_clear_tone_and_shuts_out_its_neighbour(self):
        def two(t):
            return 0.02 * np.exp(2j * np.pi * 80030 * t) + 0.05 * np.exp(2j * np.pi * 80700 * t)
        a, info = self.run_demod(1200000, 80000, "CW", two)
        self.assertAlmostEqual(peak_tone(a), 730, delta=2)
        self.assertAlmostEqual(info["ferr"], 30, delta=2)
        s = np.abs(np.fft.rfft(a[-24000:] * np.hanning(24000)))          # 2 Hz a step
        self.assertGreater(s[360:370].max(), 100 * s[695:705].max())
        self.assertLess(np.abs(np.diff(a[-24000:])).max(), 1.3 * 2 * np.pi * 730 / 48000 * np.abs(a[-24000:]).max())

    def test_dsb_stays_steady_when_the_tuning_is_off(self):
        """Two sidebands without a carrier, as sent, and an AM station. Tuned 0 to 170 Hz off."""
        for carrier in (0, 1):
            for off in (0, 7, -43, 170):
                a, info = self.run_demod(1200000, 80000, "DSB", lambda t: 0.05 * (carrier + 0.8 * np.sin(2 * np.pi * 900 * t))
                                         * np.exp(2j * np.pi * (80000 + off) * t + 1j))
                self.assertAlmostEqual(peak_tone(a), 900, delta=2)
                self.assertAlmostEqual(info["ferr"], off, delta=2)
                end = a[-19200:].reshape(20, -1)
                loud = np.sqrt((end ** 2).mean(axis=1))
                self.assertGreater(loud.min(), 0.8 * loud.max(), (carrier, off))

    def test_dsb_through_noise(self):
        rng = np.random.default_rng(3)
        a, info = self.run_demod(1200000, 80000, "DSB", lambda t: 0.05 * np.sin(2 * np.pi * 900 * t) * np.exp(2j * np.pi * 80060 * t)
                                 + 0.1 * (rng.standard_normal(len(t)) + 1j * rng.standard_normal(len(t))))
        self.assertAlmostEqual(peak_tone(a), 900, delta=2)
        self.assertAlmostEqual(info["ferr"], 60, delta=4)

    def test_audio_is_continuous_between_blocks(self):
        a, _ = self.run_demod(1200000, 212500, "NFM", lambda t: fm(t, 212500, 1500 * np.sin(6283.185 * t)))
        self.assertLess(np.abs(np.diff(a)).max(), 1.3 * 2 * np.pi * 1000 / 48000 * np.abs(a).max())


def rds_letter(c):
    return 128 + rds.HIGH.index(c) if c in rds.HIGH[:-1] else ord(c)


class Widths(unittest.TestCase):
    def level(self, mode, bw, off):
        """How strong the sound of a carrier `off` Hz from the middle is, in dB beside full."""
        t = np.arange(2048 * 25 * 40) / 1200000
        d = dsp.Demod(1200000, 100000, mode, bw)
        iq = (0.1 * np.exp(2j * np.pi * (100000 + off) * t)).astype(np.complex64)
        return max(np.abs(d.chan(d.stage2(d.stage1(iq[:51200 * 20] * np.exp(-2j * np.pi * 100000 * t[:51200 * 20]))))[8000:])) / 0.1

    def test_each_width_lets_through_what_it_says(self):
        for mode, all_of in ch.WIDTHS.items():
            self.assertIn(ch.MODE_BW[mode], all_of)
            self.assertEqual(list(all_of), sorted(all_of, reverse=True))
            if mode == "WFM":
                continue
            for bw in all_of:
                side = {"USB": 1, "LSB": -1}.get(mode, 0)
                mid, half = side * bw / 2, bw / 2
                self.assertGreater(self.level(mode, bw, mid + half * 0.3), 0.8, (mode, bw))
                self.assertLess(self.level(mode, bw, mid + half + max(700, bw * 0.15) if side >= 0 else mid - half - 700), 0.1, (mode, bw))

    def settle(self, mode, base, seconds=8, start=None, noise=1e-3):
        """The width Auto ends with for a signal given as a 48 kHz (WFM: 240 kHz) complex baseband."""
        rate = 240000 if mode == "WFM" else 48000
        n = rate * seconds
        rng = np.random.default_rng(2)
        x = base(np.arange(n) / rate, rng) * 0.1 + (rng.normal(size=n) + 1j * rng.normal(size=n)) * noise * (rate / 48000) ** 0.5
        d = dsp.Demod(1200000, 0, mode)
        d.follow()
        if start:
            d.bw = start
        size = rate * 2048 // 48000
        for k in range(n // size):
            d.fitted(x[k * size:(k + 1) * size])
        return d.bw

    def test_auto_fits_the_signal(self):
        def voice(rng, n, lo, hi):
            return signal.fftconvolve(rng.normal(size=n), signal.firwin(1501, (lo, hi), pass_zero=False, fs=48000), "same") * 3
        fm = lambda dev, f: lambda t, r: np.exp(1j * dev / f * np.sin(2 * np.pi * f * t))
        ssb = lambda hi, s: lambda t, r: signal.hilbert(voice(r, len(t), 300, hi))[::1] if s > 0 else np.conj(signal.hilbert(voice(r, len(t), 300, hi)))
        am = lambda hi: lambda t, r: (1 + 0.4 * voice(r, len(t), 100, hi)) + 0j
        for mode, base, low, high in (
                ("NFM", fm(1500, 1000), 8000, 10000), ("FM", fm(4500, 1200), 13000, 20000), ("AM", am(5000), 9000, 13500), ("AM", am(2500), 5000, 7500),
                ("USB", ssb(3400, 1), 3300, 4000), ("LSB", ssb(1700, -1), 2000, 2500), ("CW", lambda t, r: np.exp(2j * np.pi * 20 * t), 100, 400),
                ("WFM", fm(60000, 9000), 120000, 200000)):
            with self.subTest(mode=mode, low=low):
                got = self.settle(mode, base)
                self.assertTrue(low <= got <= high, (mode, got))

    def test_auto_stays_put_without_a_clear_signal(self):
        for mode in ("NFM", "AM", "USB", "CW"):
            self.assertEqual(self.settle(mode, lambda t, r: 0 * t), ch.MODE_BW[mode], mode)
        # a strong neighbour 12.5 kHz away isn't part of it
        got = self.settle("NFM", lambda t, r: np.exp(1j * 1.5 * np.sin(2 * np.pi * 1000 * t)) + 3 * np.exp(1j * (2 * np.pi * 12500 * t + 1.5 * np.sin(2 * np.pi * 900 * t))))
        self.assertLessEqual(got, 11000)

    def test_nearest_width(self):
        self.assertEqual([ch.width_for("CW", 40), ch.width_for("CW", 333), ch.width_for("WFM", 9e5), ch.width_words(500), ch.width_words(12500)],
                         [100, 350, 200000, "500 Hz", "12.5 kHz"])


class RdsText(unittest.TestCase):
    """A made-up FM station, built here from the published format."""

    @staticmethod
    def groups(name, text, traffic=False, flag=0, kind=10):
        head = kind << 5
        out = [(0x1234, head | (0x0410 if traffic else 0) | k, 0xE0E0, ord(name[2 * k]) << 8 | ord(name[2 * k + 1])) for k in range(4)]
        text = (text + "\r").ljust(-(-len(text + "\r") // 4) * 4)
        for k in range(len(text) // 4):
            a, b, c, d = (rds_letter(x) for x in text[4 * k:4 * k + 4])
            out.append((0x1234, 0x2000 | head | flag << 4 | k, a << 8 | b, c << 8 | d))
        return out

    @staticmethod
    def bits(groups):
        for g in groups:
            for k, v in enumerate(g):
                word = v << 10
                word |= rds.check(word) ^ rds.OFFSETS[k]
                yield from ((word >> i) & 1 for i in range(25, -1, -1))

    def station(self, groups, off=0.0, clock=1.0, dev=2500.0):
        """The FM demodulator's output in Hz at 240 kHz, with music, the pilot and the RDS signal."""
        d, line = 0, []
        for b in self.bits(groups):
            d ^= b
            line.append(2 * d - 1)
        fs, half = 240000, 240000 / 1187.5 / 2 * clock
        x = np.zeros(int((len(line) + 4) * 2 * half))
        for i, v in enumerate(line):
            for k, s in ((0, 1), (1, -1)):
                x[int(round((2 * i + 1 + k) * half))] += v * s
        t = np.arange(-600, 601) / fs
        f = np.linspace(0, 2375, 300)
        shape = (np.cos(np.pi * f / 4750) * np.cos(2 * np.pi * f * t[:, None])).sum(axis=1)
        x = signal.fftconvolve(x, shape, "same")
        t = np.arange(len(x)) / fs
        return (dev * x / np.abs(x).max() * np.cos(2 * np.pi * (57000 + off) * t + 0.7) + 6750 * np.sin(2 * np.pi * 19000 * t)
                + 30000 * np.sin(2 * np.pi * 1000 * t) + 12000 * np.sin(2 * np.pi * 5000 * t) * np.sin(2 * np.pi * 38000 * t))

    def hear(self, hz, block=10240):
        r, out = rds.Rds(), None
        for k in range(len(hz) // block):
            out = r(hz[k * block:(k + 1) * block])
        return out, r

    def test_name_text_and_type(self):
        text = "Now playing: Café del Mar by The Examples"
        g = self.groups("DEMO FM ", text) * 3
        for off, clock in ((0, 1.0), (3, 1.0001), (-3, 0.9999)):        # an SDR's clock is a little off
            out, r = self.hear(self.station(g, off, clock))
            self.assertEqual(out, {"name": "DEMO FM", "text": text, "type": "Pop music", "traffic": False, "pi": 0x1234})
            self.assertLess(sum(r.groups.wrong), 2)

    def test_weak_station(self):
        hz = self.station(self.groups("DEMO FM ", "Weak but there") * 8)
        rng = np.random.default_rng(4)
        out, r = self.hear(hz + rng.normal(0, 2200, len(hz)))
        self.assertEqual((out["name"], out["text"]), ("DEMO FM", "Weak but there"))

    def test_nothing_is_made_up_from_noise(self):
        rng = np.random.default_rng(5)
        self.assertIsNone(self.hear(rng.normal(0, 40000, 240000 * 20))[0])
        t = np.arange(240000 * 5) / 240000                              # a station without RDS
        self.assertIsNone(self.hear(50000 * np.sin(2 * np.pi * 900 * t) + 6750 * np.sin(2 * np.pi * 19000 * t) + rng.normal(0, 500, len(t)))[0])

    def test_changes_and_repairs(self):
        g = rds.Groups()

        def send(groups, spoil=()):
            for i, b in enumerate(self.bits(groups)):
                g.bit(b ^ (i in spoil))
        send(self.groups("DEMO FM ", "First text") * 2)
        self.assertEqual((g.name, g.text), ("DEMO FM", "First text"))
        send(self.groups("NEWS NOW", "Second, longer text here", True, 1), spoil=(150, 151, 400))       # up to two wrong bits in a row are put right
        self.assertEqual((g.name, g.text, g.traffic), ("NEWS NOW", "Second, longer text here", True))
        part = self.groups("NEWS NOW", "Third text, not whole yet", False, 0)
        send(part[:7])
        self.assertEqual(g.text, "Second, longer text here")            # the old text stays until the new one is complete
        for b in np.random.default_rng(6).integers(0, 2, 26 * 60).tolist():
            g.bit(b)
        self.assertIsNone(g.at)                                         # it lets go of a station that is gone
        self.assertEqual(len(rds.HIGH), 128)

    def test_through_the_receiver(self):
        hz = self.station(self.groups("DEMO FM ", "Hello") * 4)
        up = signal.resample_poly(hz, 5, 1)
        iq = (0.2 * np.exp(2j * np.pi * np.cumsum(up + 150000) / 1200000)).astype(np.complex64)
        d = dsp.Demod(1200000, 150000, "WFM")
        for k in range(len(iq) // 51200):
            audio, info = d(iq[k * 51200:(k + 1) * 51200])
        self.assertEqual((info["rds"]["name"], info["rds"]["text"]), ("DEMO FM", "Hello"))


class Measures(unittest.TestCase):
    def test_level_and_snr(self):
        s = dsp.Spectrum(1200000)
        b = blocks(1200000, 0.1, lambda t: 0.1 * np.exp(2j * np.pi * 200000 * t))[0]
        p = s(b)
        power, bins = s.channel(p, 200000, 11000)
        self.assertAlmostEqual(dsp.db(power), -20, delta=0.3)
        q, bins = s.channel(p, -300000, 11000)
        self.assertAlmostEqual(dsp.db(q / (s.floor(p) * bins)), 0, delta=1.2)

    def test_squelch_hysteresis(self):
        q = dsp.Squelch(6, hang_blocks=3)
        self.assertEqual([q(v) for v in (0, 7, 4, 0, 0, 0, 5)], [False, True, True, True, True, False, False])
        q.threshold = 0
        self.assertTrue(q(-5))

    def test_autogain(self):
        g = dsp.AutoGain([0, 100, 200, 300, 400], 30)
        self.assertEqual(g(0.01, -5), 200)
        self.assertIsNone(g(0, -20))

    def test_autogain_does_not_hunt(self):
        """Bursts of interference that overload one step of gain: it was up and down twice a second, for ever."""
        g, moves = dsp.AutoGain([0, 100, 200, 300, 400], 20), 0
        for n in range(8000):                       # about six minutes
            moves += g(0.01 if g.gains[g.i] >= 300 and n % 5 == 0 else 0, -40) is not None
        self.assertLessEqual(moves, 12)
        self.assertGreaterEqual(g.gains[g.i], 200)
        g.fresh()                                   # tuned to another band: quick again
        n = 0
        while g.gains[g.i] < 400:
            g(0, -40)
            n += 1
        self.assertLess(n, 40)

    def test_the_sound_as_bars(self):
        from spectrumdeck.ui import SoundBars
        t = np.arange(2400) / 48000
        for hz, wide, bar in ((100, True, 2), (1000, True, 12), (10000, True, 22), (400, False, 7), (3000, False, 21)):
            b = SoundBars()
            for _ in range(4):
                b.feed(0.3 * np.sin(2 * np.pi * hz * t), wide)
            self.assertAlmostEqual(int(np.argmax(b.level)), bar, delta=1)
            self.assertLessEqual(b.level.max(), 1)
        top = b.cap.max()
        b.feed(np.zeros(2400), False)
        self.assertGreater(b.level.max(), 0.5)              # it falls, it doesn't vanish
        self.assertEqual(b.cap.max(), top)
        for _ in range(80):
            b.feed(np.zeros(0), False)
        self.assertEqual((b.level.max(), b.cap.max()), (0, 0))

    def test_the_waterfall_stays_even_when_the_gain_changes(self):
        from spectrumdeck import ui
        w = mock.Mock(spec=ui.Waterfall, rows=[(1, 2, None)], floor=-60.0, quick=0, img=None, key=None, KEEP=5, view=mock.Mock())
        w.width.return_value = w.height.return_value = 0
        w.rows = ui.deque(w.rows, 5)
        for quick, want in ((0, -59.0), (3, -50.0)):
            w.floor, w.quick = -60.0, quick
            ui.Waterfall.feed(w, np.zeros(4), 1, 2, -50.0)
            self.assertAlmostEqual(w.floor, want)


class Scanner(unittest.TestCase):
    """Drives the scan logic with made-up signal levels; no hardware is opened."""

    def engine(self, cs):
        from spectrumdeck.sdr import Engine
        e = Engine()
        e.start_scan(ch.plan_windows(cs, e.fs), cs)
        return e

    def test_visits_every_window_and_stops_on_a_signal(self):
        cs = [ch.Channel("a", 146.5e6), ch.Channel("b", 156.8e6), ch.Channel("c", 439e6)]
        e, seen = self.engine(cs), set()
        for _ in range(12):
            seen.add(e.lo)
            e._scan_step({i: 0.0 for i in e.scan["plan"][e.scan["w"]][1]})
        self.assertEqual(len(seen), 3)
        for _ in range(12):
            if e.scan["i"] is None:
                e._scan_step({i: 20.0 if i == 1 else 0.0 for i in e.scan["plan"][e.scan["w"]][1]})
        self.assertEqual((e.scan["i"], e.freq), (1, 156.8e6))
        for _ in range(300):
            e._scan_step({1: 20.0})
        self.assertEqual(e.scan["i"], 1)                    # stays while the signal is up
        for _ in range(e.HOLD_BLOCKS + 3):
            e._scan_step({1: 0.0})
        self.assertIsNone(e.scan["i"])

    def test_one_block_click_does_not_stop_the_scan(self):
        e = self.engine([ch.Channel("a", 146.5e6), ch.Channel("b", 439e6)])
        e._scan_step({0: 30.0})
        e._scan_step({0: 0.0})
        self.assertIsNone(e.scan["i"])

    def test_broadcast_stations_rotate_and_skip_works(self):
        cs = [ch.Channel(str(f), f * 1e6, "WFM") for f in (99.1, 99.5, 101.1, 102.7)]
        e, heard = self.engine(cs), []
        for _ in range(1500):
            s = e.scan
            e._scan_step({i: 15.0 for i in s["plan"][s["w"]][1]})
            if s["i"] is not None and (not heard or heard[-1] != s["i"]):
                heard.append(s["i"])
                if s["i"] == 2:
                    e.scan_skip()
        self.assertEqual(set(heard), {0, 1, 2, 3})
        self.assertEqual(heard.count(2), 1)


class ScanNext(Scanner):
    def test_next_moves_on_but_does_not_skip(self):
        cs = [ch.Channel("a", 146.5e6), ch.Channel("b", 146.6e6), ch.Channel("c", 439e6)]
        e = self.engine(cs)
        for _ in range(4):
            e._scan_step({0: 20.0, 1: 15.0})
        self.assertEqual(e.scan["i"], 0)
        e.scan_next()
        for _ in range(4):
            e._scan_step({0: 20.0, 1: 15.0})
        self.assertEqual(e.scan["i"], 1)
        e.scan_next()
        for _ in range(20):
            if e.scan["i"] is None:
                e._scan_step({i: 20.0 if i == 0 else 0.0 for i in e.scan["plan"][e.scan["w"]][1]})
        self.assertEqual((e.scan["i"], e.scan["skip"]), (0, set()))     # back on the next pass


    def steady(self, loud, level=lambda k: 15.0, n=400):
        """Which channel the scan holds, block by block, while channel 0 has a signal whose loudness is loud(k)."""
        e, held = self.engine([ch.Channel("a", 120e6, "AM"), ch.Channel("b", 120.3e6, "AM")]), []
        for k in range(n):
            e._scan_step({0: level(k), 1: 0.0}, loud(k))
            held.append(e.scan["i"])
        return e, held

    def test_a_bare_carrier_is_passed_over(self):
        e, held = self.steady(lambda k: 0.25 + 0.01 * np.sin(k))
        self.assertIn(0, held)
        self.assertLess(held.count(0), 110)                     # about 4 s, once
        self.assertIsNone(held[-1])
        self.assertIn(120e6, e.steady)
        self.assertEqual(e.scan["skip"], set())                 # not skipped for good
        for _ in range(4):
            e._scan_step({0: 21.0, 1: 0.0}, 0.2)
        self.assertEqual(e.scan["i"], 0)                        # somebody stronger talks on the same channel

    def test_a_bare_carrier_is_heard_again_later(self):
        e, _ = self.steady(lambda k: 0.25)
        e.steady = {f: (v, t - 301) for f, (v, t) in e.steady.items()}
        for _ in range(4):
            e._scan_step({0: 15.0, 1: 0.0}, 0.2)
        self.assertEqual(e.scan["i"], 0)

    def test_a_weak_carrier_that_comes_and_goes(self):
        e, held = self.steady(lambda k: 0.25, lambda k: 9.0 if k % 90 < 40 else 0.0, 700)
        self.assertIn(120e6, e.steady)
        self.assertIsNone(held[-1])

    def test_speech_is_never_passed_over(self):
        e, held = self.steady(lambda k: 0.2 * (1 + 0.25 * np.sin(k / 7)))
        self.assertEqual((held[-1], e.steady), (0, {}))
        e, held = self.steady(lambda k: 0.3 if k % 60 < 40 else 0.05)       # words with pauses
        self.assertEqual((held[-1], e.steady), (0, {}))

    def test_am_broadcast_does_not_park_the_scan(self):
        e = self.engine([ch.Channel("a", 774e3, "AM"), ch.Channel("b", 855e3, "AM")])
        heard = set()
        for _ in range(2 * e.FM_BLOCKS + 10):
            e._scan_step({0: 25.0, 1: 20.0})
            heard.add(e.scan["i"])
        self.assertLessEqual({0, 1}, heard)


class Recording(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        self.home, record.HOME = record.HOME, self.d.name
        self.free, record.MIN_FREE = record.MIN_FREE, 0

    def tearDown(self):
        record.HOME, record.MIN_FREE = self.home, self.free
        self.d.cleanup()

    def test_audio_skips_silence_and_splits_by_channel(self):
        r, block = record.AudioRecorder(), bytes(4096)
        r.feed(block, True, "x", 1e8, "FM")             # not started: ignored
        r.start()
        for opened, name, f in ((1, "A/B", 1e8), (0, "A/B", 1e8), (1, "A/B", 1e8), (1, "C", 2e8)):
            r.feed(block, bool(opened), name, f, "FM")
        files = r.stop()
        self.assertEqual(len(files), 2)
        with wave.open(files[0]) as w:
            self.assertEqual((w.getnframes(), w.getframerate(), w.getnchannels()), (4096, 48000, 1))
        self.assertEqual([k for k, *_ in record.listing()], ["Audio", "Audio"])

    def test_raw_signal_is_sigmf(self):
        r = record.SignalRecorder()
        r.start("X", 145e6, "RTL")
        for lo in (145.1e6, 145.1e6, 146e6):
            r.feed(bytes(1000), lo, 1200000)
        p = r.stop()
        with open(p[:-4] + "meta") as f:
            m = json.load(f)
        self.assertEqual((os.path.getsize(p), m["global"]["core:sample_rate"], m["global"]["core:datatype"]),
                         (3000, 1200000, "cu8"))
        self.assertEqual([c["core:sample_start"] for c in m["captures"]], [0, 1000])
        self.assertEqual(len(record.parts(p)), 2)


def ax25(frm, to, info):
    """AFSK1200 audio in Hz of deviation, 48 kHz, of one AX.25 UI frame."""
    def addr(c, last):
        call, _, ssid = c.partition("-")
        return bytes(ord(x) << 1 for x in call.ljust(6)) + bytes([0x60 | int(ssid or 0) << 1 | last])
    body = addr(to, 0) + addr(frm, 1) + b"\x03\xf0" + info.encode()
    crc = 0xFFFF
    for b in body:
        for k in range(8):
            crc = crc >> 1 ^ (0x8408 if (crc ^ b >> k) & 1 else 0)
    body += (crc ^ 0xFFFF).to_bytes(2, "little")
    flag, bits, ones = [0, 1, 1, 1, 1, 1, 1, 0], [], 0
    for b in body:
        for k in range(8):
            v = b >> k & 1
            bits.append(v)
            ones = ones + 1 if v else 0
            if ones == 5:
                bits.append(0)
                ones = 0
    level, tones = 0, []
    for v in flag * 40 + bits + flag * 8:
        level ^= not v
        tones.append(2200 if level else 1200)
    return 3000 * np.sin(2 * np.pi * np.cumsum(np.repeat(tones, 40)) / 48000)


def spectrum(f=None, up=40):
    """A made-up line of the spectrum around 145 MHz, 2.4 MHz wide, with a signal at f."""
    p = RNG.normal(-90, 1, 4096)
    if f:
        k = int(((f - 145e6) / 2.4e6 + 0.5) * 4096)
        p[k - 5:k + 6] += up
    return p


def acars_audio():
    """One ACARS message as 48 kHz audio."""
    def odd(c):
        return c | 0x80 if bin(c).count("1") % 2 == 0 else c
    body = [odd(ord(c)) for c in "2.VH-ABC\x15H11\x02M01AQF0001HELLO MELBOURNE\x03"]
    crc = 0
    for c in body:
        crc ^= c
        for _ in range(8):
            crc = crc >> 1 ^ (0x8408 if crc & 1 else 0)
    data = [0xFF] * 16 + [odd(ord("+")), odd(ord("*")), odd(0x16), odd(0x16), odd(1)] + body + [crc & 255, crc >> 8, odd(127)]
    bits = [b >> i & 1 for b in data for i in range(8)]
    phase, wave_, last = 0.0, [], 1
    for b in bits:                                  # 2400 baud: 2400 Hz when a bit repeats, 1200 Hz when it changes
        step = 2 * np.pi * (2400 if b == last else 1200) / 48000
        wave_.append(phase + step * np.arange(1, 21))
        phase, last = wave_[-1][-1], b
    return np.concatenate([np.zeros(24000), 0.5 * np.sin(np.concatenate(wave_)), np.zeros(48000)]) + RNG.normal(0, 0.005, 72000 + 20 * len(bits))


class Decoders(unittest.TestCase):
    def test_signals_without_a_message(self):
        def told(f, up=40, frames=20, count=0, shift=0):
            u = signals.Unread(145.175e6)
            said = [u.feed(spectrum(), 145e6, 2.4e6, 0) for _ in range(30)]
            said += [u.feed(spectrum(f, up) + shift, 145e6, 2.4e6, 0) for _ in range(frames)]
            said += [u.feed(spectrum() + shift, 145e6, 2.4e6, count) for _ in range(60)]
            return [x for x in said if x]
        self.assertIn("no APRS message", told(145.175e6)[0])
        self.assertIn("144.800 MHz", told(144.8e6)[0])
        self.assertIn("145.825 MHz", told(145.825e6)[0])         # the satellite channel, which radios also come set to
        self.assertEqual(len(told(144.8e6)), 1)
        self.assertEqual([told(145.175e6, count=1), told(145.175e6, up=8), told(145.175e6, frames=2), told(None, shift=15)], [[], [], [], []])

    def until(self, src, ready, seconds=8):
        t = time.time()
        while not ready() and time.time() - t < seconds:
            time.sleep(0.05)
        self.assertTrue(ready(), src.note)

    @unittest.skipUnless(shutil.which("multimon-ng"), "multimon-ng missing")
    def test_aprs_packet_through_multimon(self):
        a = signals.Aprs()
        a.start()
        self.until(a, lambda: hasattr(a, "q"))
        x = np.concatenate([np.zeros(9600), ax25("VK3ABC-9", "APRS", "!3748.50S/14457.80E>testing"), np.zeros(48000)])
        x += RNG.normal(0, 150, len(x))
        for k in range(0, len(x), 2048):
            a.feed(x[k:k + 2048])
        self.until(a, a.rows)
        a.stop()
        self.assertEqual(a.rows()[0][2:7] + a.rows()[0][8:], ("VK3ABC-9", "testing. Car", "Position", "-37.8083, 144.9633", "APRS", "!3748.50S/14457.80E>testing"))

    @unittest.skipUnless(shutil.which("rtl_433"), "rtl_433 missing")
    def test_sub_ghz_sensor_through_rtl_433(self):
        # Nexus temperature sensor: 36 bits, 500 us pulses, 1000/2000 us gaps, 4000 us between repeats
        bits = f"{0x5A:08b}" + "1" + "0" + "00" + f"{215:012b}" + "1111" + f"{48:08b}"
        fs, on = 1200000, []
        for _ in range(12):
            for b in bits:
                on += [(1, 500), (0, 2000 if b == "1" else 1000)]
            on += [(1, 500), (0, 4000)]
        env = np.concatenate([np.zeros(fs // 10)] + [np.full(int(us * fs / 1e6), v) for v, us in on] + [np.zeros(fs)])
        t = np.arange(len(env)) / fs
        sig = 0.5 * env * np.exp(-2j * np.pi * 150000 * t) + 0.01 * (RNG.standard_normal(len(t))
                                                                   + 1j * RNG.standard_normal(len(t)))
        raw = np.empty(2 * len(t), np.uint8)
        raw[0::2], raw[1::2] = (np.clip(p * 127 + 127.5, 0, 255) for p in (sig.real, sig.imag))
        s = signals.SubGhz()
        s.start()
        self.until(s, lambda: hasattr(s, "q"))
        for k in range(0, len(raw), 102400):
            while len(s.q) > 30:
                time.sleep(0.01)
            s.feed(raw[k:k + 102400].tobytes(), 434070000, fs)
        self.until(s, s.rows)
        s.stop()
        self.assertIn("Nexus", s.rows()[0][1])
        self.assertIn("21.5", s.rows()[0][5])

    @unittest.skipUnless(importlib.util.find_spec("cryptography"), "cryptography missing")
    def test_meshtastic_packet(self):
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        frm, pid = 0x1234ABCD, 0x55667788
        nonce = pid.to_bytes(8, "little") + frm.to_bytes(4, "little") + bytes(4)
        enc = Cipher(algorithms.AES(signals.PUBLIC_KEY), modes.CTR(nonce)).encryptor()
        head = b"\xff" * 4 + frm.to_bytes(4, "little") + pid.to_bytes(4, "little") + bytes([0x62, 8, 0, 0])
        raw = head + enc.update(b"\x08\x01\x12\x05hello")
        self.assertEqual(signals.mesh_packet(raw), ("!1234abcd", "everyone", "1 of 3", "Text", "hello"))
        self.assertEqual(signals.mesh_packet(head + b"\x99" * 20)[3], "Private channel")
        self.assertEqual(signals.mesh_packet(b"abc")[3], "Unknown LoRa")

    def test_meshtastic_frequencies(self):
        # The published US LongFast default is slot 20, 906.875 MHz
        self.assertAlmostEqual(signals.meshtastic_slot("LongFast", 902e6, 928e6, 250e3), 906.875e6)
        self.assertAlmostEqual(signals.PRESETS["Meshtastic LongFast (ANZ)"][0], 919.875e6)

    def test_shipped_lists_load_and_jump_to_a_tab(self):
        lists, bad = ch.load_dir(os.path.join(os.path.dirname(__file__), "..", "channels"))
        self.assertEqual(bad, [])
        lora = {c.freq for c in lists["Signals"] if c.comment.startswith("LoRa mesh:")}
        self.assertEqual(lora, {round(p[0]) for p in signals.PRESETS.values()})
        self.assertTrue(all(c.skip for c in lists["Signals"]))          # nothing to hear: scans pass over them
        self.assertTrue(all(c.receivable for n in ("More HF channels", "SpectrumDeck list", "Additional channels", ch.FAR) for c in lists[n]))
        here = [round(c.freq) for n, v in lists.items() if n != ch.FAR for c in v]
        self.assertEqual(len(here), len(set(here)))                     # no frequency is in two lists, or twice in one
        far = lists[ch.FAR]
        self.assertEqual(len({(c.freq, c.name) for c in far}), len(far))
        self.assertTrue(all(c.mode == ("AM" if c.freq < 137e6 else "FM") for c in far))
        self.assertIn("Queensland air: ", " ".join(ch.scan_lists("", far)))
        rail = next(c for c in lists["SpectrumDeck list"] if c.name == "Dynon Fuel")
        self.assertEqual((rail.freq, rail.group, rail.comment), (418775000, "12", "Dynon fuel point | VicTrack rail"))        # a CPS list with comments

    def test_aprs_places_in_all_three_forms(self):
        p = signals.aprs_position
        self.assertEqual(p("!3352.13S/15112.55E-Sydney"), "-33.8688, 151.2092")
        self.assertEqual(p("=/5L!!<*e7>7P["), "49.5000, -72.7500")              # the example of the APRS specification
        self.assertEqual(p("/092345z/5L!!<*e7>{?!"), "49.5000, -72.7500")
        self.assertEqual(p("`(_fn\"Oj/", "S32UVT"), "33.4273, -112.1290")        # the same, for a Mic-E radio
        for info, to in ((">just a status", "APRS"), ("`(_", "S32UVT"), ("`(_fn", "APRS"), ("!!", ""), ("", ""), ("T#005,199", "")):
            self.assertEqual(p(info, to), "", info)
        a = signals.Aprs()
        for line in ("VK2AAA-9>APRS:!3352.13S/15112.55E-one", "VK2BBB>APRS:>no place", "VK2AAA-9>APRS:!3353.13S/15112.55E-two", "VK2CCC>APRS:;FAIR     *092345z3354.13S/15112.55E-"):
            a.line(line)
        got = a.points()
        self.assertEqual({q[0]: q[1] for q in got}, {"VK2AAA-9": -33.8855, "FAIR": -33.9022})
        self.assertTrue({q[5] for q in got} <= set(a.keys()))

    def test_aprs_messages_in_words(self):
        from spectrumdeck.aprs import words
        for info, to, say in (
                (":VK3ABC-7 :See you at the hall{12", "", "To VK3ABC-7: See you at the hall"),
                (":VK3ABC-7 :ack12", "", "To VK3ABC-7: received message 12"),
                (":BLN1     :Net tonight at 8", "", "Bulletin: Net tonight at 8"),
                (">092345zNet at 7 pm", "", "Net at 7 pm"),
                ("!3352.13S/15112.56E>Demo car", "", "Demo car. Car"),
                ("/092345z3352.13S/15112.56E>088/036/A=001234on the way", "", "on the way. Car, 67 km/h E, 376 m up"),
                ("=3345.00S/14950.00E-PHG2360/Home", "", "Home. House"),
                ("!3352.13S/15112.56E_180/010g015t077r000p000P000h50b10132", "", "25 °C, wind 16 km/h from S, gusts 24 km/h, humidity 50 %, 1013 hPa"),
                (";FAIR     *092345z3354.13S/15112.55E-Open today", "", "FAIR: Open today. House"),
                (")GATE!3354.13S/15112.55E-shut", "", "GATE: shut. House"),
                ("/092345z/5L!!<*e7>{?!hello", "", "hello. Car"),
                ("}VK2AAA>APRS,TCPIP,VK2BBB*::VK3ABC-7 :hi", "", "From VK2AAA: To VK3ABC-7: hi"),
                ("`(_fn\"Oj/`\"4T}Hello there_%", "S32UVT", "Hello there. Four-wheel drive, 37 km/h W, 61 m up"),
                ("T#005,199,000", "", "Readings 005, 199, 000"), ("", "", ""), ("!", "", ""), (":", "", "To "), ("\x00\x01x", "", "x")):
            self.assertEqual(words(info, to), say, info)
        for _ in range(20000):                                      # anything can come in over the air
            n = RNG.integers(0, 40)
            words("!=/@;)`'}_T?:>"[RNG.integers(14)] + "".join(map(chr, RNG.integers(1, 256, n))), "S32UVT")

    def test_wifi_table(self):
        w = signals.Wifi()
        w.parse("Home\\:net:AA\\:BB\\:CC\\:DD\\:EE\\:FF:6:2437 MHz:40 MHz:77:WPA2\n"
                ":11\\:22\\:33\\:44\\:55\\:66:36:5180 MHz:80 MHz:40:\n")
        self.assertEqual([r[:6] for r in w.rows()], [("Home:net", 6, 2437, "40 MHz", "77 %", "WPA2"),
                                                     ("(hidden)", 36, 5180, "80 MHz", "40 %", "open")])
        self.assertEqual(w.rows()[0][6:8], ("AA:BB:CC:DD:EE:FF", "Built-in"))
        w.radios = [("wlan0", "Built-in"), ("wlan1", "AC1200")]
        w.parse("Home\\:net:AA\\:BB\\:CC\\:DD\\:EE\\:FF:6:2437 MHz:40 MHz:90:WPA2\n", "AC1200")
        self.assertEqual([r[7] for r in w.rows()], ["AC1200", "Built-in", "Built-in"])
        self.assertEqual(w.note, "2 access points: 1 on 2.4 GHz, 1 on 5 or 6 GHz. Built-in hears 2, AC1200 hears 1")

    def test_monitor_picks_an_adapter(self):
        m, home, card, stick = signals.Monitor(), ("wlan0", "Built-in"), ("wlan2", "AC1200"), ("wlan1", "USB adapter")
        for found, wanted, get in (([home], None, []), ([home, stick], None, [stick]), ([home, stick, card], None, [card, stick]),
                                   ([home, stick, card], stick, [stick]), ([home, stick, card], home, [card, stick])):
            m.choose(found, wanted)
            self.assertEqual(m.radios, get)
        with mock.patch.object(m, "connected", return_value=True), self.assertRaisesRegex(RuntimeError, "carrying your network"):
            m.run()
        m.choose([home])
        with self.assertRaisesRegex(RuntimeError, "needs a USB Wi-Fi adapter"):
            m.run()

    @mock.patch.object(mac, "ON", False)
    def test_wifi_adapters_built_in_first(self):
        with tempfile.TemporaryDirectory() as d:
            for n, bus, ids in (("wlan0", "usb", ("0e8d", "7961")), ("wlan1", "pci", None), ("eth0", "pci", None)):
                dev = os.path.join(d, "devs", n, "if")
                os.makedirs(dev)
                os.makedirs(os.path.join(d, "bus", bus), exist_ok=True)
                os.symlink(os.path.join(d, "bus", bus), os.path.join(dev, "subsystem"))
                for name, v in zip(("idVendor", "idProduct"), ids or ()):
                    self.put(os.path.join(d, "devs", n, name), v + "\n")
                os.makedirs(os.path.join(d, "net", n))
                os.symlink(dev, os.path.join(d, "net", n, "device"))
                if n != "eth0":
                    os.mkdir(os.path.join(d, "net", n, "phy80211"))
            self.assertEqual(signals.wifi_adapters(os.path.join(d, "net")), [("wlan1", "Built-in"), ("wlan0", "AC1200")])

    @staticmethod
    def put(path, text):
        with open(path, "w") as f:
            f.write(text)

    def test_a_finder_can_restart_and_reports_failure(self):
        class Slow(signals.Source):
            runs = live = most = 0

            def run(self):
                self.runs += 1
                self.live += 1
                self.most = max(self.most, self.live)
                self.halt.wait(5)
                time.sleep(0.1)
                self.live -= 1
        s = Slow()
        for _ in range(3):
            s.start()
            time.sleep(0.05)
            s.stop()
        s.start()
        self.until(s, lambda: s.live == 1 and s.running)
        self.assertEqual(s.most, 1)                     # never two at once: they'd fight over the radio
        s.stop()

        class Bad(signals.Source):
            def run(self):
                raise RuntimeError("no radio")
        b = Bad()
        b.start()
        self.until(b, lambda: not b.running)
        self.assertEqual(b.note, "Stopped: no radio")

    def test_sweep_peaks(self):
        row = RNG.normal(-90, 0.5, 1000)
        row[300], row[301], row[700] = -50, -55, -70
        got = signals.peaks(row, 430e6, 440e6)
        self.assertEqual([round(f / 1e6, 2) for f, *_ in got], [433.0, 437.0])


def to_raw(x, noise=0.01):
    """Complex samples as the unsigned bytes an RTL-SDR sends."""
    x = x + noise * (RNG.standard_normal(len(x)) + 1j * RNG.standard_normal(len(x)))
    raw = np.empty(2 * len(x), np.uint8)
    raw[0::2], raw[1::2] = (np.clip(p * 127 + 127.4, 0, 255) for p in (x.real, x.imag))
    return raw


def sixbit(s):
    return "".join(f"{(ord(c) - 48) - (8 if ord(c) - 48 > 40 else 0):06b}" for c in s)


class SignalColours(unittest.TestCase):
    def test_red_through_yellow_to_green(self):
        from spectrumdeck.dialogs import neon
        weak, middle, strong = (neon(v).getRgb()[:3] for v in (0, 0.55, 1))
        self.assertTrue(weak[0] > 200 > 100 > weak[1])
        self.assertTrue(min(middle[:2]) > 200 > middle[2])
        self.assertTrue(strong[1] > 200 > 50 > strong[0])
        self.assertEqual((neon(-1), neon(2)), (neon(0), neon(1)))


class Finds(unittest.TestCase):
    """The Finder's decoders, on signals made here from the published formats."""
    FS = 1200000

    def raw(self, parts, seconds, noise=0.02):
        """Bytes as an RTL-SDR gives them. parts: [(start in s, offset in Hz, baseband at 1.2 MHz)]."""
        n = int(seconds * self.FS)
        x = noise * (RNG.standard_normal(n) + 1j * RNG.standard_normal(n))
        for at, off, y in parts:
            a = int(at * self.FS)
            y = y[:n - a]
            x[a:a + len(y)] += y * np.exp(2j * np.pi * off * np.arange(len(y)) / self.FS)
        raw = np.empty(2 * n, np.uint8)
        raw[0::2], raw[1::2] = (np.clip(p * 127 + 127.5, 0, 255) for p in (x.real, x.imag))
        return raw

    def blocks(self, raw):
        for k in range(0, len(raw) // 102400 * 102400, 102400):
            b = raw[k:k + 102400].astype(np.float32).reshape(-1, 2) / 127.5 - 1
            yield (b[:, 0] + 1j * b[:, 1]).astype(np.complex64)

    def fsk(self, bits, baud, dev, level=0.2):
        t = np.arange(int(len(bits) * self.FS / baud))
        f = (np.asarray(bits, float) * 2 - 1)[np.minimum((t * baud / self.FS).astype(int), len(bits) - 1)] * dev
        return level * np.exp(2j * np.pi * np.cumsum(f) / self.FS)

    # ---- balloons ----
    def rs41(self, n, lat=-33.87, lon=151.21, alt=12345.0):
        from spectrumdeck import finder as fi
        a, o = np.radians((lat, lon))
        N = 6378137 / np.sqrt(1 - 6.69437999014e-3 * np.sin(a) ** 2)
        xyz = (N + alt) * np.cos(a) * np.cos(o), (N + alt) * np.cos(a) * np.sin(o), (N * (1 - 6.69437999014e-3) + alt) * np.sin(a)
        up = 5 * np.array((np.cos(a) * np.cos(o), np.cos(a) * np.sin(o), np.sin(a)))
        cal = bytearray(51 * 16)
        cal[2:4] = bytes((0x40, 37))                        # 400 + 37 x 0.04 + 0.01 = 401.49 MHz
        struct.pack_into("<2f", cal, 61, 750.0, 1100.0)
        struct.pack_into("<6f", cal, 77, -243.9, 0.187, 8.2e-6, 1.0, 0.0, 0.0)
        k = n % 51
        st = struct.pack("<H", n) + b"X1234567" + bytes((30,)) + bytes(12) + bytes((k,)) + bytes(cal[16 * k:16 * k + 16])
        ptu = b"".join(int(v).to_bytes(3, "little") for v in (150000, 130000, 190000, 0, 0, 0, 0, 0, 0, 0, 0, 0)) + bytes(6)
        pos = struct.pack("<iiihhh", *(round(v * 100) for v in xyz), *(round(v * 100) for v in up)) + bytes((9, 0, 0))
        body = b""
        for kind, data in ((0x79, st), (0x7A, ptu), (0x7C, bytes(30)), (0x7D, bytes(89)), (0x7B, pos)):
            body += bytes((kind, len(data))) + data + fi.crc16(data).to_bytes(2, "little")
        body += bytes((0x76, 320 - 57 - len(body) - 4)) + bytes(320 - 57 - len(body) - 4) + fi.crc16(bytes(320 - 57 - len(body) - 4)).to_bytes(2, "little")
        return fi.HEAD + bytes(48) + b"\x0f" + body

    def test_balloon_from_radio_samples(self):
        from spectrumdeck import finder as fi
        parts = []
        for n in range(4):
            air = np.frombuffer(self.rs41(n), np.uint8) ^ np.resize(fi.MASK, 320)
            bits = np.concatenate([np.tile([0, 1], 160), np.unpackbits(air, bitorder="little")])
            parts.append((0.2 + n, -140000 + 900, self.fsk(bits, 4800, 2400)))
        f = fi.Finder()
        w = next(w for w in fi.BALLOONS if w.lo == 401.63e6)
        f.lo, f.tool, f.channels, f.ignore = w.lo, None, [], {}
        for iq in self.blocks(self.raw(parts, 4.3)):
            f.follow(iq, w)
        v = f.seen[("balloon", "X1234567")]
        self.assertGreaterEqual(v["count"], 3)
        self.assertAlmostEqual(v["spot"][0], -33.87, 4)
        self.assertAlmostEqual(v["spot"][1], 151.21, 4)
        self.assertIn("12.3 km up, rising 5 m/s", v["text"])

    def test_balloon_temperature_needs_its_calibration(self):
        from spectrumdeck import finder as fi
        s = fi.Rs41()
        self.assertNotIn("temp", s.frame(self.rs41(0)))
        for n in range(1, 9):
            d = s.frame(self.rs41(n))
        self.assertEqual(round(d["set to"] / 1e6, 2), 401.49)
        g, (r1, r2) = (190000 - 130000) / 350, (750.0, 1100.0)
        r = 150000 / g - (130000 * r2 - 190000 * r1) / 60000
        self.assertAlmostEqual(d["temp"], -243.9 + 0.187 * r + 8.2e-6 * r * r, 2)

    def test_reed_solomon_repairs(self):
        from spectrumdeck import finder as fi
        gen = [1]
        for i in range(24):                                 # a valid word is a multiple of the generator
            gen = [(fi.gmul(gen[j], fi.EXP[i]) if j < len(gen) else 0) ^ (gen[j - 1] if j else 0) for j in range(len(gen) + 1)]
        word = [0] * 255
        for i, m in enumerate(RNG.integers(0, 256, 231)):
            for j, c in enumerate(gen):
                word[i + j] ^= fi.gmul(int(m), c)
        bad = list(word)
        for i in RNG.choice(255, 12, replace=False):
            bad[i] ^= int(RNG.integers(1, 256))
        self.assertEqual(fi.rs_fix(bad), 12)
        self.assertEqual(bad, word)
        for i in range(0, 40):
            bad[i * 5] ^= 77
        self.assertIsNone(fi.rs_fix(bad))

    # ---- beacons ----
    def beacon(self, first, second="", test=False):
        """All bits of a message from its two protected fields."""
        from spectrumdeck import finder as fi
        self.assertEqual(len(first), 61)
        s = "1" * 15 + ("011010000" if test else "000101111") + first + f"{fi.bch(int(first, 2), 61, fi.BCH1):021b}"
        return s + (second + f"{fi.bch(int(second, 2), 26, fi.BCH2):012b}" if second else "0" * 6)

    def test_beacon_check_bits_match_the_specification(self):
        from spectrumdeck import finder as fi               # the worked example of C/S T.001, Annex B
        first = "0101011011100110100000000100000000000010001000000010000000001"
        self.assertEqual(f"{fi.bch(int(first, 2), 61, fi.BCH1):021b}", "001011001010101001001")

    def plb(self, test=True):
        """Standard location protocol, PLB, Australia, in the middle of Sydney."""
        first = "10" + f"{503:010b}" + "0111" + f"{77:010b}" + f"{1234:014b}" + "1" + f"{135:09b}" + "0" + f"{605:010b}"
        second = "110111" + "1" + f"{7:05b}" + f"{3:04b}" + "0" + f"{2:05b}" + f"{9:04b}"      # 33.75 + 7'12", 151.25 - 2'36"
        return self.beacon(first, second, test)

    def test_beacon_fields(self):
        from spectrumdeck import finder as fi
        s = self.plb()
        d = fi.beacon_message([int(c) for c in s])
        self.assertEqual((d["what"], d["who"], d["country"], d["test"], d["fixed"]), ("PLB (personal)", "Certificate 77, serial 1234", 503, True, 0))
        self.assertAlmostEqual(d["lat"], -(33.75 + 7.2 / 60), 5)
        self.assertAlmostEqual(d["lon"], 151.25 - 2.6 / 60, 5)
        bad = [int(c) for c in s]
        for i in (30, 70, 120):
            bad[i] ^= 1
        e = fi.beacon_message(bad)
        self.assertEqual((e["fixed"], e["lat"], e["id"]), (3, d["lat"], d["id"]))
        for i in (31, 45, 60, 80, 99):
            bad[i] ^= 1
        self.assertTrue(fi.beacon_message(bad) is None)

    def test_beacon_user_protocol(self):
        from spectrumdeck import finder as fi
        code = {v: k for k, v in fi.BAUDOT.items()}
        first = "01" + f"{503:010b}" + "001" + "".join(f"{code[c]:06b}" for c in " VH-ABC") + "00" + "01"
        d = fi.beacon_message([int(c) for c in self.beacon(first)])
        self.assertEqual((d["what"], d["who"], d["test"], d["long"]), ("ELT (aircraft)", "Registration VH-ABC", False, False))

    def test_beacon_from_radio_samples(self):
        from spectrumdeck import finder as fi
        bits = [int(c) for c in self.plb()]
        t = np.arange(int(self.FS * 0.52))
        sent = np.zeros(len(t))
        on = t / self.FS - 0.16
        k = np.clip((on * 400).astype(int), 0, 143)
        sent[on >= 0] = (np.where((on * 400) % 1 < 0.5, 1.1, -1.1) * (np.array(bits)[k] * 2 - 1))[on >= 0]
        w = fi.BEACON[0]
        r, got = fi.BeaconRadio(w.lo), []
        for iq in self.blocks(self.raw([(0.4, 406.031e6 - w.lo + 37, 0.1 * np.exp(1j * (sent + 0.7)))], 1.4)):
            got += r.feed(iq)
        self.assertEqual(len(got), 1)
        self.assertIsNotNone(got[0][0])
        self.assertEqual(got[0][0]["who"], "Certificate 77, serial 1234")
        self.assertLess(abs(got[0][1] - 406.031037e6), 60)

    def test_homing_tone(self):
        from spectrumdeck import finder as fi
        r = fi.HomingRadio(-200000)
        t = np.arange(24000) / 12000
        sweep = np.cumsum(1500 - 1100 * (t * 3 % 1)) / 12000
        self.assertAlmostEqual(r.sweeps(0.8 * np.sign(np.sin(2 * np.pi * sweep)) + RNG.normal(0, 0.1, 24000)), 3, delta=0.6)
        self.assertEqual(r.sweeps(RNG.normal(0, 0.3, 24000)), 0)
        self.assertEqual(r.sweeps(np.sin(2 * np.pi * 1000 * t)), 0)
        voice = sum(np.sin(2 * np.pi * h * 140 * t + 3 * np.sin(2 * np.pi * 3 * t)) / h for h in range(1, 12)) * (np.sin(2 * np.pi * 2 * t) > -0.3)
        self.assertEqual(r.sweeps(voice), 0)

    # ---- pagers ----
    def test_pager_speeds(self):
        from spectrumdeck import finder as fi
        f, w = fi.Finder(), fi.PAGERS[0]
        f.lo, f.tool, f.channels, f.ignore = w.lo, None, [], {}
        word = [int(b) for b in f"{0x7CD215D8:032b}"]
        parts = []
        for freq, speed in ((148.0875e6, 512), (148.5625e6, 1200)):
            bits = [1, 0] * 288
            for _ in range(int(3 * speed / 544)):
                bits += word + list(RNG.integers(0, 2, 512))
            parts.append((0.1, freq - w.lo + 250, self.fsk([1 - b for b in bits], speed, 4500, 0.15)))
        for iq in self.blocks(self.raw(parts, 4)):
            f.follow(iq, w)
        self.assertEqual({k for k in f.seen}, {("pager", 148.0875e6, 512), ("pager", 148.5625e6, 1200)})
        self.assertGreaterEqual(f.seen[("pager", 148.5625e6, 1200)]["count"], 4)

    def test_noise_finds_nothing(self):
        from spectrumdeck import finder as fi
        raw = self.raw([], 3)
        for w in (fi.BALLOONS[0], fi.PAGERS[0]):
            f = fi.Finder()
            f.lo, f.tool, f.channels, f.ignore = w.lo, None, [], {}
            for iq in self.blocks(raw):
                f.follow(iq, w)
            self.assertFalse(f.seen)
        r = fi.BeaconRadio(406.25e6)
        self.assertEqual([g for iq in self.blocks(raw) for g in r.feed(iq)], [])

    # ---- aircraft ----
    @unittest.skipUnless(shutil.which("acarsdec"), "acarsdec missing")
    def test_acars_on_four_channels(self):
        from spectrumdeck import finder as fi
        audio, w = acars_audio(), fi.TEXTS[0]
        up = signal.resample_poly(audio, 25, 1)
        parts = [(0.2, 131.55e6 - w.lo, 0.2 * (1 + up)), (0.2, 131.85e6 - w.lo, 0.1 * np.ones(len(up)))]
        f = fi.Finder()
        f.use([w])
        f.start()
        raw = self.raw(parts, 2.6, 0.005)
        t = time.time()
        k = 0
        while not f.seen and time.time() - t < 20:
            f.feed(raw[k:k + 102400].tobytes(), w.lo, self.FS)
            k = (k + 102400) % (len(raw) // 102400 * 102400)
            time.sleep(0.03)
        f.stop()
        v = next(iter(f.seen.values()))
        self.assertEqual((v["who"].split()[-1], round(v["f"] / 1e6, 3)), ("VH-ABC", 131.55))
        self.assertIn("HELLO MELBOURNE", v["text"])

    # ---- tyres ----
    @unittest.skipUnless(shutil.which("rtl_433"), "rtl_433 missing")
    def test_rtl_433_knows_tyre_sensors(self):
        from spectrumdeck import finder as fi
        self.assertGreater(len(fi.SensorTool.protocols(fi.TPMS)), 10)
        self.assertGreaterEqual(len(fi.SensorTool.protocols(fi.HOME)), 5)
        self.assertGreaterEqual(len(fi.SensorTool.protocols(fi.UTILITY)), 7)

    @unittest.skipUnless(shutil.which("rtl_433"), "rtl_433 missing")
    def test_tyre_sensor_through_rtl_433(self):
        # Toyota (Pacific PMV-C210): 52 us FSK, sync 01010101001111, then 72 bits of differential Manchester
        from spectrumdeck import finder as fi
        body = f"{0x0ABCDE12:032b}" + "0" + f"{(33 + 7) * 4:08b}" + f"{25 + 40:08b}" + "0" * 7 + f"{(33 + 7) * 4 ^ 255:08b}"
        crc = 0x80
        for v in int(body, 2).to_bytes(8, "big"):
            crc ^= v
            for _ in range(8):
                crc = (crc << 1 ^ (7 if crc & 128 else 0)) & 255
        chips = [int(c) for c in "01010101001111"]
        for c in body + f"{crc:08b}" + "111":
            chips.append(1 - chips[-1])
            chips.append(chips[-1] if c == "1" else 1 - chips[-1])
        raw = self.raw([(0.2, 60000, self.fsk(chips, 1e6 / 52, 35000, 0.1))], 0.7, 0.02)
        f, w = fi.Finder(), fi.TYRES[0]
        f.use([w])
        f.start()
        t, k = time.time(), 0
        while not f.seen and time.time() - t < 20:
            f.feed(raw[k:k + 102400].tobytes(), w.lo, self.FS)
            k = (k + 102400) % (len(raw) // 102400 * 102400)
            time.sleep(0.03)
        f.stop()
        self.assertEqual(f.rows()[0][1], "Tyre sensor (Toyota)")
        self.assertEqual(f.rows()[0][4], "228 kPa (33 psi), 25 °C")

    @unittest.skipUnless(shutil.which("rtl_433"), "rtl_433 missing")
    def test_meter_through_rtl_433(self):
        # ERT standard consumption message: 96 bits of on-off Manchester, 32768 chips a second
        from spectrumdeck import finder as fi
        number, kind, used = 12345678, 13, 654321
        body = bytes((number >> 24 << 1 & 6, kind << 2)) + used.to_bytes(3, "big") + (number & 0xFFFFFF).to_bytes(3, "big")
        crc = 0
        for v in body:
            crc ^= v << 8
            for _ in range(8):
                crc = (crc << 1 ^ (0x6F63 if crc & 0x8000 else 0)) & 0xFFFF
        bits = "".join(f"{v:08b}" for v in b"\xf9\x53" + body + crc.to_bytes(2, "big"))
        chips = np.array([c for b in bits for c in ((1, 0) if b == "1" else (0, 1))])
        t = (np.arange(int(len(chips) * self.FS / 32768)) * 32768 / self.FS).astype(int)
        raw = self.raw([(0.2, 90000, 0.4 * chips[np.minimum(t, len(chips) - 1)])], 0.7, 0.01)
        f, w = fi.Finder(), fi.METERS[0]
        f.use([w])
        f.start()
        t, k = time.time(), 0
        while not f.seen and time.time() - t < 20:
            f.feed(raw[k:k + 102400].tobytes(), w.lo, self.FS)
            k = (k + 102400) % (len(raw) // 102400 * 102400)
            time.sleep(0.03)
        f.stop()
        row = f.rows()[0]
        self.assertTrue(row[1].startswith("Water meter"), row)
        self.assertEqual(row[3], "12345678")
        self.assertIn("654321", row[4])

    def test_home_power_monitor(self):
        from spectrumdeck import finder as fi
        f = fi.Finder()
        f.got_sensor({"model": "CurrentCost-TX", "id": 77, "power0_W": 1234, "power1_W": 0, "freq": 433.9, "snr": 12.0})
        f.got_sensor({"model": "Ford", "type": "TPMS", "id": "zz", "pressure_PSI": 32.0})
        self.assertEqual(f.rows()[1][1:5], ("Power meter (CurrentCost-TX)", "433.9", "77", "power0 1234 W, power1 0 W"))
        self.assertEqual(f.rows()[0][1:5:2], ("Tyre sensor (Ford)", "zz"))

    def test_pager_numbers_without_messages(self):
        from spectrumdeck import finder as fi

        def word(v):
            v = v << 10 | fi.bch(v, 21, fi.PagerRadio.GEN)
            return v << 1 | bin(v).count("1") % 2
        idle = fi.PagerRadio.IDLE
        self.assertEqual(word(idle >> 11), idle)
        number = 1234560 + 3                                    # sent in frame 3
        words = [idle] * 6 + [word(number >> 3 << 2 | 3)] + [word(1 << 20 | 0x5A5A5)] * 12 + [idle] * 13
        bits = [1, 0] * 288
        for k in (0, 16):
            bits += [int(b) for v in [0x7CD215D8] + words[k:k + 16] for b in f"{v:032b}"]
        f, w = fi.Finder(), fi.PAGERS[0]
        f.lo, f.tool, f.channels, f.ignore = w.lo, None, [], {}
        for speed in (512, 1200):
            for turn in (0, 1):                                 # either way up
                f.seen.clear()
                f.channels = []
                sent = self.fsk([b ^ turn for b in bits], speed, 4500, 0.15)
                for iq in self.blocks(self.raw([(0.1, 148.5625e6 - w.lo + 250, sent)], len(sent) / self.FS + 1.5)):
                    f.follow(iq, w)
                v = f.seen[("pager", 148.5625e6, speed)]
                self.assertEqual([(n, t) for _, n, t in v["pages"]], [(number, "text, about 34 characters")], (speed, turn))

    def test_taking_turns(self):
        from spectrumdeck import finder as fi
        f = fi.Finder()
        f.use(fi.CHOICES[0][1])
        self.assertFalse(f.due())
        f.until = 0
        self.assertTrue(f.due())
        f.advance(lambda w: w.kind != "tyres")
        self.assertEqual(f.window.kind, "meters")
        f.until, f.hold = 0, True
        self.assertFalse(f.due())
        f.since = time.time() - 80
        f.linger(60)
        self.assertLess(f.until - time.time(), 11)
        for mhz, k in ((406.025, "Distress beacons"), (121.5, "Homing tones"), (433.92, "Tyre sensors and home"), (315, "Tyre sensors, 315"),
                       (401.5, "Weather balloons"), (148.0875, "Pagers"), (916.45, "Water, gas"), (100, "Everything")):
            self.assertTrue(fi.CHOICES[fi.choice_for(mhz * 1e6)][0].startswith(k), mhz)


class Flights(unittest.TestCase):
    def test_routes(self):
        from spectrumdeck import routes
        files = {"x-main/routes/schema-01/Q/QFA-all.csv": "\ufeffCallsign,Code,Number,AirlineCode,AirportCodes\nQFA1,QFA,1,QFA,YSSY-WSSS-EGLL\n",
                 "x-main/airports/schema-01/Y/YS.csv": "\ufeffCode,Name,ICAO,IATA,Location,CountryISO2,Latitude,Longitude,AltitudeFeet\nYSSY,Kingsford Smith,YSSY,SYD,Sydney,AU,-33.946,151.177,21\n",
                 "x-main/airports/schema-01/E/EG.csv": "Code,Name,ICAO,IATA,Location,CountryISO2,Latitude,Longitude,AltitudeFeet\nEGLL,Heathrow,EGLL,LHR,London,GB,51.47,-0.45,83\n"}
        b = io.BytesIO()
        with tarfile.open(fileobj=b, mode="w:gz") as tar:
            for n, text in files.items():
                m = tarfile.TarInfo(n)
                m.size = len(text.encode())
                tar.addfile(m, io.BytesIO(text.encode()))
        with tempfile.TemporaryDirectory() as d:
            old, routes.FOLDER = routes.FOLDER, os.path.join(d, "r")
            routes.route.cache_clear()
            try:
                self.assertEqual(routes.ends("QFA1"), ("", ""))
                u = routes.Updater()
                u.run(lambda: b.getvalue())
                self.assertEqual(routes.route("QFA0001"), [("Sydney", "SYD"), ("WSSS", "WSSS"), ("London", "LHR")])
                self.assertEqual((routes.ends("QFA1"), routes.ends("JST51K"), routes.ends(None)), (("Sydney", "London"), ("", ""), ("", "")))
                self.assertEqual(routes.spots("QFA1"), [("Sydney", "SYD", -33.946, 151.177), ("London", "LHR", 51.47, -0.45)])   # an unknown stop is left out
                self.assertEqual((routes.spots("QFA2"), routes.spots(None)), ([], []))
                u.run(lambda: b"not an archive")               # a bad download leaves the good list alone
                self.assertIn("No new route list", u.note)
                self.assertEqual(routes.ends("QFA1"), ("Sydney", "London"))
            finally:
                routes.FOLDER = old
                routes.route.cache_clear()

    def test_the_way_of_a_flight(self):
        from spectrumdeck import routes
        syd, mel, lax, sin = (-33.946, 151.177), (-37.673, 144.843), (33.94, -118.41), (1.35, 103.99)
        t = routes.trip([syd, mel])
        self.assertEqual((t["behind"], t["left"], round(t["km"], -1), t["stops"]), (None, None, 710, [0, len(t["line"]) - 1]))
        for got, want in ((t["line"][0], syd), (t["line"][-1], mel)):
            self.assertAlmostEqual(got[0], want[0], places=6)
            self.assertAlmostEqual(got[1], want[1], places=6)
        t = routes.trip([sin, syd, mel], (-36, 148))                    # on the second leg
        self.assertEqual(t["leg"], 1)
        self.assertAlmostEqual(t["line"][t["behind"]][0], -36, places=6)
        self.assertAlmostEqual(t["line"][t["stops"][1]][1], syd[1], places=6)
        self.assertTrue(300 < t["left"] < 400)
        self.assertIsNone(routes.trip([syd, mel], (-12, 130))["behind"])        # over Darwin: not on this flight
        for now, climb, want in (((-37.2, 145.4), None, ("arriving", 1)), ((-34.5, 150.3), None, ("left", 0)), ((-36, 148), None, ("passing", 1))):
            got = routes.phase([syd, mel], routes.trip([syd, mel], now), now, climb)
            self.assertEqual(got[:2], want)
        near = (-37.9, 145.6), (-38.3, 146.4)                           # a short hop: near both ends the climb decides
        for climb, want in ((1500, "left"), (-900, "arriving")):
            self.assertEqual(routes.phase([mel, near[1]], routes.trip([mel, near[1]], near[0]), near[0], climb)[0], want)
        self.assertIsNone(routes.phase([syd, mel], routes.trip([syd, mel]), None))
        line = routes.trip([syd, lax])["line"]                          # over the Pacific in one piece
        self.assertTrue(all(abs(a[1] - b[1]) < 20 for a, b in zip(line, line[1:])))
        self.assertAlmostEqual(line[-1][1], 360 + lax[1], places=6)

    def test_acars_flights_have_an_airline(self):
        for flight, want in (("QF0009", "QFA9"), ("JQ0505", "JST505"), ("SQ0221", "SIA221"), ("5J0039", "CEB39"), ("TR0024", "TGW24"), ("CA0177", "CCA177"),
                             ("AK0220", "AXM220"), ("", ""), (None, ""), ("00", ""), ("H1", ""), ("..0001", "")):
            self.assertEqual(names.callsign(flight), want, flight)
        self.assertFalse(set(names._flights().values()) - set(names._airlines()))
        from spectrumdeck import finder
        f = finder.Finder()
        f.got_acars({"freq": 131.55, "tail": ".VH-ABC", "flight": "QF0009", "label": "H1", "text": "EXAMPLE", "block_id": "2"})
        self.assertEqual(dict(f.details(f.keys()[0]))["Airline"], "Qantas Airways")

    def test_device_pictures(self):
        from spectrumdeck import kinds, logos
        for what, name, want in (("iPhone, iPad, Mac or Watch", "", "monitor-smartphone"), ("AirPods or Beats", "", "headphones"), ("Apple Watch", "", "watch"),
                                 ("Find My tag or device", "", "tag"), ("Audio card", "", "speaker"), ("Input mouse", "", "mouse"), ("Windows laptop", "", "laptop"),
                                 ("Keyboard, mouse or remote", "", "keyboard"), ("Android device", "", "smartphone"), ("Heart rate", "", "heart-pulse"),
                                 ("", "[TV] Living room", "tv"), ("", "Galaxy Buds2", "headphones"), ("", "", ""), ("Google Fast Pair", "", ""), ("", "Q7-1182", "")):
            self.assertEqual(kinds.bluetooth(what, name), want, (what, name))
        for ssid, who, want in (("Harbour Cafe", "", "router"), ("(hidden)", "", "router"), ("DIRECT-4A-HP OfficeJet", "", "printer"), ("Sam's iPhone", "", "smartphone"),
                                ("AndroidAP_1234", "", "smartphone"), ("Cafe", "Sonos", "speaker"), ("BRAVIA 55", "", "tv"), ("Blueprint", "", "router")):
            self.assertEqual(kinds.network(ssid, who), want, ssid)
        for name, reads, want in (("Acurite-606TX", "battery ok 1, temperature C 21.4", "thermometer"), ("Fineoffset-WH1080", "temperature C 9, wind avg km h 12, rain mm 3", "cloud-sun-rain"),
                                  ("Remote, fixed code", "24 bits A1B2C3, sent 6 times", "remote"), ("Remote, rolling code", "", "remote"), ("Generic-Remote", "cmd 3", "remote"),
                                  ("Unknown remote or sensor", "", ""), ("Unknown signal", "", ""), ("Toyota", "type TPMS, pressure PSI 33.2", "car"), ("Honeywell-ActivLink", "", "bell"),
                                  ("DSC-Security", "closed 1", "siren"), ("Secplus-v2", "button 1", "remote"), ("Efergy-e2CT", "current A 2.1 ", "zap"), ("Fineoffset-WH51", "moisture 40", "sprout"),
                                  ("Orion-Endpoint", "reading 1200", "droplet"), ("SCM", "consumption data 4000", "circle-gauge"), ("Ford-CarKey", "", "key-round"), ("Mystery", "a 1", "")):
            self.assertEqual(kinds.radio(name, reads), want, name)
        for name, mhz, want in (("ML ATIS", "118.000", "cloud"), ("EN AWIS", "133.200", "cloud"), ("MB TWR 1", "118.100", "tower-control"), ("ML GND", "121.700", "tower-control"),
                                ("ML DEP N", "118.900", "radar"), ("MC 120.0", "120.000", "radar"), ("YMES CTAF", "118.300", "plane"), ("GUARD", "121.500", "triangle-alert"),
                                ("My list", "121.500", "triangle-alert"), ("EN FUEL", "129.900", ""), ("GLIDE122.5", "122.500", "")):
            self.assertEqual(kinds.channel(name, mhz), want, name)
        self.assertEqual((kinds.client("Private address"), kinds.client("Espressif"), kinds.words("router", True)), ("", "cpu", "Router or access point"))
        self.assertEqual((kinds.words("tv", True), kinds.words("tv"), kinds.words("")), ("TV, a guess from its name or maker", "TV", ""))
        with zipfile.ZipFile(os.path.join(os.path.dirname(kinds.__file__), "icons.zip")) as z:
            made = {i for t in (kinds.BLUETOOTH, kinds.MAKERS, kinds.NETWORKS, kinds.CHANNELS, kinds.RADIOS) for _, i in t}
            self.assertEqual({i for i in made if not kinds.words(i, True) or i + ".png" not in z.namelist()}, set())
        with zipfile.ZipFile(os.path.join(os.path.dirname(logos.__file__), "icons.zip")) as z:
            there = set(z.namelist())
            self.assertIn(b"ISC", z.read("LICENSE.txt"))
        self.assertFalse({i for t in (kinds.BLUETOOTH, kinds.MAKERS, kinds.NETWORKS, kinds.CHANNELS, kinds.RADIOS) for _, i in t if i + ".png" not in there})

    def test_navigation_satellites_have_a_country(self):
        from spectrumdeck import gps
        for k, want in ((("GPS", 7), "US"), (("GLONASS", 70), "RU"), (("Galileo", 3), "EU"), (("BeiDou", 9), "CN"), (("QZSS", 1), "JP"), (("NavIC", 2), "IN"),
                        (("GPS", 50), "JP"), (("GPS", 35), "shared"), (("XX", 1), "")):       # 50 and 35: they send corrections, for Japan and for Australia with New Zealand
            self.assertEqual(gps.home(*k), want, k)

    def test_home_countries_and_flags(self):
        from spectrumdeck import gps, logos
        for call, want in (("QFA401", "AU"), ("QLK14D", "AU"), ("SIA221", "SG"), ("UAE405", "AE"), ("CPA105", "HK"), ("KLC12", "NL"), ("FD421", "AU"), ("POL30", "AU"),
                           ("VHABC", ""), ("", ""), (None, "")):
            self.assertEqual(names.home(call), want, call)
        with zipfile.ZipFile(os.path.join(os.path.dirname(logos.__file__), "flags.zip")) as z:
            there = set(z.namelist())
            self.assertIn(b"MIT", z.read("LICENSE.txt"))
        self.assertFalse({c for *_, c in names._airlines().values() if c and c + ".png" not in there})
        self.assertGreater(sum(bool(c) for *_, c in names._airlines().values()), 2900)
        codes = {c for c, _ in names._ships().values()} | set(sats.HOMES.values()) | set(gps.HOME.values()) | set(gps.HELPERS.values())
        self.assertFalse({c for c in codes if c not in ("", "shared") and c + ".png" not in there})
        self.assertIsNotNone(logos.stored("icons.zip", "globe"))
        self.assertFalse({c for c in sats.HOMES.values() if c not in ("EU", "shared") and not names.country(c)})

    def test_names(self):
        self.assertEqual(names.airline("QFA009"), ("Qantas Airways", "QF9"))
        self.assertEqual(names.airline("POL30"), ("Police", ""))
        self.assertEqual(names.airline("JST51K"), ("Jetstar Airways", ""))      # letters: not the number on the ticket
        self.assertEqual(names.airline("FD421")[0], "Royal Flying Doctor Service")
        for odd in ("", None, "OQA", "ZZZ", "N123AB", "1234"):
            self.assertEqual(names.airline(odd), ("", ""))
        self.assertEqual((names.registration("7C4920"), names.registration("7C0000"), names.registration("4840D6"), names.registration("7FFFFF")),
                         ("VH-OQA", "VH-AAA", "", ""))


class AirSea(unittest.TestCase):
    """Published example messages, turned into radio signals and decoded again."""

    def adsb(self, frames):
        a = airsea.Adsb()
        a.reset()
        x = np.zeros(400)
        for h in frames:
            bits = f"{int(h, 16):0{len(h) * 4}b}"
            m = np.zeros(16)
            m[[0, 2, 7, 9]] = 1
            x = np.concatenate([x, m, np.array([[1, 0] if b == "1" else [0, 1] for b in bits]).ravel(), np.zeros(300)])
        raw = to_raw(0.4 * x * np.exp(1j), 0.02).tobytes()
        for k in range(0, len(raw), 1000):              # short blocks: messages straddle the joins
            a.block(raw[k:k + 1000], a.FS)
        return a

    def test_one_bad_bit_is_repaired_for_a_known_aircraft(self):
        good, hurt = "8D4840D6202CC371C32CE0576098", f"{int('8D4840D6202CC371C32CE0576098', 16) ^ 1 << 40:028X}"
        self.assertEqual(self.adsb([hurt]).seen, {})
        a = self.adsb([good, hurt])
        self.assertEqual((a.seen["4840D6"]["n"], a.seen["4840D6"]["name"]), (2, "KLM1023"))

    def test_a_silent_aircraft_leaves_the_map_and_stays_in_the_list(self):
        a, s = airsea.Adsb(), airsea.Ais()
        now = time.time()
        for x in (a, s):
            for key, ago in (("7C0001", 5), ("7C0002", 110), ("7C0003", 130)):
                x.seen[key] = {"id": key, "first": now - 600, "t": now - ago, "n": 3, "lat": -33.9, "lon": 151.2}
        self.assertEqual(sorted(p[5] for p in a.points()), ["7C0001", "7C0002"])
        self.assertEqual(len(a.keys()), 3)
        self.assertEqual(len(s.points()), 3)            # a ship at anchor only reports every few minutes

    def test_flight_name_from_a_radar_reply(self):
        a = self.adsb(["8D4840D6202CC371C32CE0576098"])
        a.seen["4840D6"].pop("name")
        bits = f"{int('A0001838201584F23468207CDFA5', 16):0112b}"          # a published example: EXS2MF
        a.message((np.array([b == "1" for b in bits]), 20, 0x4840D6), -20)
        self.assertEqual(a.seen["4840D6"]["name"], "EXS2MF")

    def test_adsb(self):
        a = self.adsb(["8D4840D6202CC371C32CE0576098", "8D40621D58C386435CC412692AD6", "8D40621D58C382D690C8AC2863A7",
                       "8D485020994409940838175B284F"])
        self.assertEqual(a.seen["4840D6"]["name"], "KLM1023")
        p = a.seen["40621D"]
        self.assertEqual(p["alt"], 38000)
        self.assertEqual(airsea.Adsb.texts(p)["alt"], "11,582 m")
        self.assertAlmostEqual(p["lat"], 52.2572, places=3)
        self.assertAlmostEqual(p["lon"], 3.9194, places=3)
        v = a.seen["485020"]
        self.assertEqual((round(v["speed"]), round(v["track"]), v["climb"]), (159, 183, -832))
        self.assertEqual(len(a.rows()[0]), len(a.columns))
        self.assertEqual((a.country("7C1234"), a.country("4840D6")), ("Australia", "Netherlands"))
        row = dict(zip(a.columns, a.rows()[a.keys().index("4840D6")]))
        self.assertIn("KLM", row["Airline"])
        self.assertEqual(dict(a.details("4840D6"))["Ticket number"], "probably KL1023")
        self.assertTrue(a.details("40621D"))

    def test_adsb_ignores_damage_and_noise(self):
        a = self.adsb(["8D4840D6202CC371C32CE0576099"])
        a.block(to_raw(np.zeros(400000), 0.2).tobytes(), a.FS)
        self.assertEqual(a.seen, {})

    def ais(self, payloads, fs=1200000):
        a = airsea.Ais()
        a.reset()
        x = [np.zeros(20000, complex)]
        for n, text in enumerate(payloads):
            b = sixbit(text)
            b = b[:len(b) // 8 * 8]
            sent = "".join(b[i:i + 8][::-1] for i in range(0, len(b), 8))
            crc = airsea.fcs(sent) ^ 0xFFFF
            sent += "".join(str(crc >> i & 1) for i in range(16))
            sent = "01" * 12 + "01111110" + sent.replace("11111", "111110") + "01111110"
            level, wave_ = 1, []
            for c in sent:
                level = -level if c == "0" else level
                wave_.append(level)
            f = np.repeat(np.array(wave_, float), fs // 9600)
            f = np.convolve(f, np.ones(60) / 60, "same") * 2400
            t = np.arange(len(f)) / fs
            x += [0.3 * np.exp(2j * np.pi * ((-25e3 if n % 2 else 25e3) * t + np.cumsum(f) / fs)), np.zeros(9000, complex)]
        raw = to_raw(np.concatenate(x + [np.zeros(60000, complex)])).tobytes()
        for k in range(0, len(raw) // 102400 * 102400, 102400):
            a.block(raw[k:k + 102400], fs)
        return a

    def test_ais(self):
        a = self.ais(["15M67FC000G?ufbE`FepT@3n00Sa",
                      "55?MbV02;H;s<HtKR20EHE:0@T4@Dn2222222216L961O5Gf0NSQEp6ClRp888888888880"])
        v = a.seen["366053209"]
        self.assertAlmostEqual(v["lat"], 37.80212, places=4)
        self.assertAlmostEqual(v["lon"], -122.34162, places=4)
        d = a.seen["351759000"]
        self.assertEqual((d["name"], d["dest"], d["type"]), ("EVER DIADEM", "NEW YORK", "Cargo"))
        self.assertEqual((a.flag("351759000"), a.flag("503123456")), ("Panama", "Australia"))
        for mmsi, want in (("503123456", "AU"), ("240123000", "GR"), ("005030001", "AU"), ("995036001", "AU"), ("111503001", "AU"), ("982470001", "IT"),
                           ("970123456", ""), ("999", ""), ("", "")):       # 970: a man overboard beacon, which has no country
            self.assertEqual(names.ship(mmsi)[0], want, mmsi)
        self.assertEqual(len(a.rows()[0]), len(a.columns))


class Unknown(unittest.TestCase):
    """Remotes that no decoder knows still get a row."""

    def heard(self, x, fs=1200000):
        b, raw, out = signals.Bursts(), to_raw(np.concatenate([np.zeros(204800), x, np.zeros(204800)])), []
        for k in range(0, len(raw) // 102400 * 102400, 102400):
            out += b.feed(raw[k:k + 102400].tobytes(), 433.92e6, fs)
        return out

    @staticmethod
    def carrier(env, offset, fs=1200000):
        return 0.4 * env * np.exp(2j * np.pi * offset * np.arange(len(env)) / fs)

    def test_fixed_code_remote(self):
        bits, on = f"{0xA5C3F1:024b}", []
        for _ in range(6):
            for b in bits:
                on += [(1, 1050), (0, 350)] if b == "1" else [(1, 350), (0, 1050)]
            on += [(1, 350), (0, 10850)]
        env = np.concatenate([np.full(int(us * 1.2), float(v)) for v, us in on])
        got = self.heard(self.carrier(env, 80e3))
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["what"], "Remote, fixed code")
        self.assertAlmostEqual(got[0]["freq"], 434.0e6, delta=2000)
        self.assertRegex(got[0]["text"], r"sent 6 times.* 3[4-6]0/10[4-6]0 us pulses")

    @staticmethod
    def rolling(te=400):
        """The way many car and garage remotes send: a preamble, a pause and 66 bits, once."""
        on = [(1, te), (0, te)] * 12
        on[-1] = (0, 10 * te)
        for b in RNG.integers(0, 2, 66):
            on += [(1, te), (0, 2 * te)] if b else [(1, 2 * te), (0, te)]
        return np.concatenate([np.full(int(us * 1.2), float(v)) for v, us in on])

    def test_rolling_code_remote(self):
        for te in (100, 200, 400):
            got = self.heard(self.carrier(self.rolling(te), 80e3))
            self.assertEqual([g["what"] for g in got], ["Remote, rolling code"], te)

    @staticmethod
    def car(te=300):
        """The shape of a car key's signal, with made-up bits: 215 even pulses to wake the car, then the message in Manchester. Twice."""
        half = "10" * 215 + "".join("10" if b else "01" for b in np.random.default_rng(3).integers(0, 2, 90))
        word = np.repeat(np.array([float(c) for c in half]), int(te * 1.2))
        return np.concatenate([word, np.zeros(12000), word])

    def test_car_remote(self):
        env = self.car()
        noise = RNG.normal(size=(len(env), 2)) @ (1, 1j)
        for level, hiss in ((0.4, 0.001), (0.4, 0.05), (0.1, 0.015)):
            x = self.carrier(env, 80e3) * level / 0.4 + hiss * noise
            got = self.heard(x)
            self.assertEqual([g["what"] for g in got], ["Remote, probably for a car"], (level, hiss, got))
            self.assertIn("sent 2 times", got[0]["text"])
            self.assertFalse(got[0]["odd"])
        one = env[:len(env) // 2 - 6000]
        same = 0.05 * np.exp(2j * np.pi * 80e3 * np.arange(409600 + len(one)) / 1200000)       # a steady carrier on the very same frequency
        same[204800:204800 + len(one)] += self.carrier(one, 80e3)
        b, raw, got = signals.Bursts(), to_raw(same), []
        for k in range(0, len(raw) // 102400 * 102400, 102400):
            got += b.feed(raw[k:k + 102400].tobytes(), 433.92e6, 1200000)
        self.assertEqual([g["what"] for g in got], ["Remote, probably for a car"])

    def test_car_remote_that_shifts_its_frequency(self):
        def keyed(runs, fs=2400000, unit=52):
            f = np.concatenate([np.full(int(round(n * unit * fs / 1e6)), 40e3 if i % 2 else -40e3) for i, n in enumerate(runs)])
            return 0.4 * np.exp(2j * np.pi * np.cumsum(f - 300e3) / fs)
        bits = np.random.default_rng(5).integers(0, 2, 110)
        half = "10" * 15 + "".join("10" if b else "01" for b in bits)
        frame = keyed([len(list(g)) for _, g in itertools.groupby(half)])
        gap, quiet = np.zeros(4300), np.zeros(140000)
        message = np.concatenate([frame, gap, frame, gap, frame])
        wake = keyed([1] * 845)
        def names(*parts):
            s, out = signals.SubGhz(), []
            s.fs, s.freq, clock_ = 2400000, 433.92e6, [1000.0]
            x = np.concatenate([np.zeros(409600), *parts, np.zeros(5000000)])
            x = x + 0.01 * (RNG.normal(size=(len(x), 2)) @ (1, 1j))
            raw = to_raw(x)
            with mock.patch.object(s, "push"), mock.patch.object(signals.time, "time", lambda: clock_[0]):
                for k in range(0, len(raw) // 102400 * 102400, 102400):
                    clock_[0] += 51200 / 2400000
                    s.feed(raw[k:k + 102400].tobytes(), 434.22e6, 2400000)
            return [r[1] for r in s.rows()]
        self.assertEqual(names(wake, quiet, message, quiet, wake, quiet, message), ["Remote, probably for a car"] * 4)
        for part in (wake[90000:], wake):                       # joined into one line, or with its start missing
            got = names(part, np.zeros(60000), message[:22000])
            self.assertEqual(set(got), {"Remote, probably for a car"} if part is wake else {"Unknown signal"})
        self.assertEqual(names(message, quiet, message), ["Unknown signal"] * 2)            # a tyre or weather sensor
        self.assertEqual(names(wake), ["Unknown signal"])
        noise = 0.4 * np.exp(2j * np.pi * np.cumsum(np.repeat(RNG.choice([-40e3, 40e3], 900), 120)) / 2400000)
        self.assertNotIn("Remote, probably for a car", names(noise, quiet, noise))

    def test_damaged_car_remote(self):
        env = self.car()
        for k, n in ((0, 360), (0, 290), (40000, 8000), (90000, 60), (100000, 100)):        # its start clipped, a hole, or a pulse cut in two
            x = env.copy()
            x[k:k + n] = 0
            got = self.heard(self.carrier(x, 80e3))
            self.assertEqual({g["what"] for g in got}, {"Remote, probably for a car"}, (k, n))
        self.assertEqual(signals.split_two([60] + [300] * 260 + [590] * 27)[:2], (300, 590))
        self.assertEqual(signals.split_two([350] * 24 + [1050])[:2], (350, 1050))
        self.assertIsNone(signals.split_two([300] * 200 + [900]))

    def test_splinters_are_mended(self):
        bits, on = f"{0xA5C3F1:024b}", []
        for _ in range(6):
            for b in bits:
                on += [(1, 1050), (0, 350)] if b == "1" else [(1, 350), (0, 1050)]
            on += [(1, 350), (0, 10850)]
        env = np.concatenate([np.full(int(us * 1.2), float(v)) for v, us in on])
        for k in range(2000, len(env), 9000):
            env[k:k + 14] = 1 - env[k:k + 14]                           # specks of noise in the pulses and between them
        got = self.heard(self.carrier(env, 80e3))
        self.assertEqual([g["what"] for g in got], ["Remote, fixed code"])
        self.assertRegex(got[0]["text"], r"3[3-6]0/10[3-6]0 us pulses")
        from spectrumdeck import kinds
        self.assertEqual(kinds.radio("Remote, probably for a car", ""), "key-round")

    def test_chopped_noise_is_no_remote(self):
        env = np.repeat(RNG.random(8000) < 0.3, 12).astype(float)       # 10 us pieces at random
        for n in (61, 28, 66, 200):                                     # 60 to 80 bits used to be enough for a remote
            on = np.flatnonzero(np.diff(env) > 0)[n]
            for g in self.heard(self.carrier(env[:on], 80e3)):
                self.assertFalse(g["what"].startswith("Remote"), g)
                self.assertTrue(g.get("odd", True), g)
        k = signals.Bursts.keying
        self.assertEqual(k(np.array([350.0] * 27 + [1050] + [350.0] * 27 + [1050]), np.array([350.0] * 27 + [9000] + [350.0] * 27), 90)["what"][:7], "Unknown")
        word = [70.0] * 13 + [580.0]                                    # nearly empty and very fast, though repeated
        got = k(np.array(word * 5), np.array((([60.0] * 13 + [4000.0]) * 5)[:-1]), 2000)
        self.assertEqual((got["what"], got["odd"], got["times"]), ("Unknown remote or sensor", True, 5))

    def test_remote_in_the_middle_of_noise(self):
        x = np.repeat(RNG.random(60000) < 0.3, 12) * 0.12 * np.exp(2j * np.pi * -150e3 * np.arange(720000) / 1200000)
        r = self.carrier(self.rolling(), 80e3)
        x[200000:200000 + len(r)] += r
        self.assertIn("Remote, rolling code", [g["what"] for g in self.heard(x)])

    def test_interference_is_one_line(self):
        s = signals.SubGhz()
        s.freq = 868300000
        def odd(f=867.828e6, bits=8, **k):
            return dict(dict(what="Unknown remote or sensor", freq=f, snr=9.0, text=f"{bits} bits", mod="OOK", bits=bits, times=1, odd=True), **k)
        for i in range(2):
            s.sort_out(1000 + i, f"10:00:0{i}", odd())
        self.assertEqual([r[1] for r in s.rows()], ["Unknown remote or sensor"] * 2)            # a single one stays what it is
        for i in range(2, 40):
            s.sort_out(1000 + i, f"10:00:{i:02}", odd(867.7e6 + i * 1e4, 8 + i))
        self.assertEqual(len(s.rows()), 1)
        self.assertEqual(s.rows()[0][1:3], ("Probably interference", "867.828"))
        self.assertIn("40 pieces since 10:00:00, 867.720 to 868.090 MHz", s.rows()[0][5])
        self.assertEqual([r[1] for _, r in s.fresh], ["Probably interference"])                 # once in the history
        key = s.keys()[0]
        real = [odd(what="Remote, rolling code", bits=66, odd=False), odd(what="Remote, fixed code", bits=24, times=4, odd=False), odd(868.4e6, 40, odd=False),
                odd(867.83e6, 40, times=3, odd=False), odd(snr=25.0), dict(what="Unknown signal", freq=867.828e6, snr=9.0, text="3 parts", mod="FSK")]
        for i, b in enumerate(real):                            # what may be real keeps its own line, also now
            s.sort_out(1041 + i, "10:01:00", b)
            self.assertEqual(len(s.rows()), 2 + i, b)
        s.sort_out(1050, "10:01:10", odd())
        self.assertEqual((s.keys()[0], len(s.rows()), len(set(s.keys()))), (key, 7, 7))
        self.assertTrue(all(len(r) == len(s.columns) for r in s.rows()))
        s.sort_out(1300, "10:05:00", odd())                     # it had stopped
        self.assertEqual(len(s.rows()), 8)

    def test_one_sender_is_not_interference(self):
        s = signals.SubGhz()
        for i in range(12):                                     # the same button, pressed again and again
            s.sort_out(1000 + 2 * i, "10:00:00", dict(what="Unknown remote or sensor", freq=433.92e6, snr=20.0, text="40 bits", mod="OOK", bits=40, times=2, odd=False))
        self.assertEqual(len(s.rows()), 12)

    def test_frequency_keyed(self):
        f = np.repeat(RNG.choice([-30e3, 30e3], 300), 240)
        got = self.heard(0.4 * np.exp(2j * np.pi * np.cumsum(f + 100e3) / 1200000))
        self.assertEqual([g["mod"] for g in got], ["FSK"])

    def test_silence_and_clicks(self):
        click = np.zeros(40000)
        click[100:160] = 1
        self.assertEqual(self.heard(self.carrier(click, 50e3)), [])


class MonitorMode(unittest.TestCase):
    AP, DEV = bytes.fromhex("001122334455"), bytes.fromhex("665544332211")

    @staticmethod
    def tap(frame, mhz=2437, sig=-50):
        return struct.pack("<BBHIHHb", 0, 0, 13, 1 << 3 | 1 << 5, mhz, 0, sig) + frame

    def test_what_is_on_the_air(self):
        a, all_ = monitor.Air(), b"\xff" * 6
        el = lambda t, v: bytes([t, len(v)]) + v
        rsn = b"\x01\x00\x00\x0f\xac\x04\x01\x00\x00\x0f\xac\x04\x01\x00\x00\x0f\xac\x08\xc0\x00"
        body = struct.pack("<QHH", 90061 * 10 ** 6, 100, 0x11) + el(0, b"Net") + el(3, b"\x06") + el(48, rsn) + el(191, bytes(12))
        a.packet(self.tap(b"\x80\0\0\0" + all_ + self.AP * 2 + b"\0\0" + body), 1, 2437)
        a.packet(self.tap(b"\x40\0\0\0" + all_ + self.DEV + all_ + b"\0\0" + el(0, b"Cafe"), sig=-61), 2, 2437)
        a.packet(self.tap(b"\x08\x01\0\0" + self.AP + self.DEV + self.AP + b"\0\0" + bytes(100)), 3, 2437)
        ap, s = a.ap["00:11:22:33:44:55"], a.sta["66:55:44:33:22:11"]
        self.assertEqual((ap["ssid"], ap["security"], ap["pmf"], ap["phy"], ap["freq"], ap["data"]),
                         ("Net", "WPA3", "required", "Wi-Fi 5 (ac)", 2437, 1))
        self.assertEqual((s["ap"], s["asks"], s["data"]), ("00:11:22:33:44:55", ["Cafe"], 1))
        m = signals.Monitor()
        m.take({"ap": a.ap, "sta": a.sta, "frames": a.frames, "mhz": 2437, "channels": 3})
        self.assertEqual([len(r) for r in m.rows()], [len(m.columns)] * 2)
        self.assertEqual(m.rows()[0][8], "Net")                 # devices come first
        self.assertTrue(all(m.details(k) for k in m.keys()))


    def test_capture_file(self):
        with tempfile.TemporaryDirectory() as d:
            p, frame, c = os.path.join(d, "a b.pcap"), self.tap(bytes(range(40))), monitor.Capture()
            c.packet(frame, 1.5)                                # nothing happens before it is asked for
            c.start(p)
            c.packet(frame, 1700000000.25)
            got = c.check()
            self.assertEqual((got["on"], got["frames"], got["error"]), (True, 1, ""))
            b = open(p, "rb").read()
            self.assertEqual((b[:4], struct.unpack("<I", b[20:24])[0], b[24:40]), (b"\xd4\xc3\xb2\xa1", 127, struct.pack("<IIII", 1700000000, 250000, len(frame), len(frame))))
            self.assertEqual((b[40:], got["bytes"], os.stat(p).st_mode & 0o777), (frame, len(b), 0o600))
            c.stop()
            self.assertFalse(c.check()["on"])
            c.start(p)                                          # never over an existing file
            self.assertEqual((c.check()["on"], os.path.getsize(p)), (False, len(b)))
            self.assertTrue(c.check()["error"])
            os.symlink(os.path.join(d, "elsewhere"), os.path.join(d, "link"))
            c.start(os.path.join(d, "link"))
            self.assertFalse(c.check()["on"] or os.path.exists(os.path.join(d, "elsewhere")))
            with mock.patch.object(c, "MIN_FREE", 1 << 62):
                c.start(os.path.join(d, "full"))
                self.assertIn("2 GB", c.check()["error"])

    def test_hidden_name_heard_when_a_device_joins(self):
        el = lambda t, v: bytes([t, len(v)]) + v
        quiet = b"\x80\0\0\0" + b"\xff" * 6 + self.AP * 2 + b"\0\0" + struct.pack("<QHH", 1, 100, 0x11) + el(0, b"") + el(3, b"\x06")
        join = b"\0\0\0\0" + self.AP + self.DEV + self.AP + b"\0\0" + bytes(4) + el(0, b"Attic")
        again = b"\x20\0\0\0" + self.AP + self.DEV + self.AP + b"\0\0" + bytes(10) + el(0, b"Attic")
        for f in (join, again):
            a = monitor.Air()
            a.packet(self.tap(quiet), 1, 2437)
            self.assertFalse(a.ap["00:11:22:33:44:55"].get("ssid"))
            a.packet(self.tap(f), 2, 2437)
            a.packet(self.tap(quiet), 3, 2437)                  # the next beacon must not wipe it
            self.assertEqual(a.ap["00:11:22:33:44:55"]["ssid"], "Attic")
        m, w = signals.Monitor(), signals.Wifi()
        m.take({"ap": a.ap, "sta": a.sta, "frames": a.frames, "mhz": 2437, "channels": 3})
        self.assertEqual(m.heard, {"00:11:22:33:44:55": "Attic"})
        w.heard = m.heard
        w.parse(":00\\:11\\:22\\:33\\:44\\:55:6:2437 MHz:20 MHz:70:WPA2\n:02\\:11\\:22\\:33\\:44\\:56:6:2437 MHz:20 MHz:60:WPA2\n"
                ":0A\\:00\\:00\\:00\\:00\\:01:6:2437 MHz:20 MHz:50:WPA2")
        self.assertEqual([r[0] for r in w.rows()], ["Attic", "(hidden, same box as Attic)", "(hidden)"])
        self.assertTrue(all(w.details(k) for k in w.keys()))


class Names(unittest.TestCase):
    def test_bluetooth(self):
        beacon = bytes.fromhex("0215") + bytes(range(16)) + b"\0\1\0\2\xc5"
        what, who, more = names.bluetooth({0x4C: beacon}, [], "")
        self.assertEqual((what, who, dict(more)["Beacon numbers"]), ("iBeacon", "Apple", "1 / 2"))
        self.assertEqual(names.bluetooth({}, ["0000fd5a-0000-1000-8000-00805f9b34fb"], "")[0], "Samsung SmartTag")
        self.assertEqual(names.bluetooth({}, [], "audio-headset")[0], "Audio headset")
        self.assertEqual(names.maker("DA:11:22:33:44:55"), "Private address")

    def test_bluetooth_table(self):
        b = signals.Bluetooth()
        b.update([{"Address": "C1:22:33:44:55:66", "AddressType": "random", "RSSI": -60, "ManufacturerData": {0x4C: [0x10, 1, 0]}},
                  {"Address": "C1:22:33:44:55:66", "AddressType": "random", "RSSI": -50}, {"Address": "00:00:00:00:00:01"}])
        self.assertEqual([(r[3], r[6]) for r in b.rows()], [("-50 dBm", "Fixed random")])
        self.assertEqual(len(b.rows()[0]), len(b.columns))
        self.assertTrue(b.details("C1:22:33:44:55:66"))

    def test_bluetooth_by_adapter(self):
        b = signals.Bluetooth()
        b.use([("hci0", "Built-in"), ("hci1", "AC1200")])
        b.update([{"Address": "C1:22:33:44:55:66", "RSSI": r, "Adapter": f"/org/bluez/hci{k}"} for k, r in ((0, -70), (1, -52))])
        self.assertEqual(b.rows()[0][3:5], ("-52 dBm", "AC1200 + Built-in"))
        self.assertIn(("Heard by Built-in", "-70 dBm"), b.details("C1:22:33:44:55:66"))


def vint(*vs):
    out = b""
    for v in vs:
        while v > 127:
            out += bytes([v & 127 | 128])
            v >>= 7
        out += bytes([v])
    return out


class Maps(unittest.TestCase):
    def test_tile_ids(self):
        self.assertEqual([maps.tile_id(*t) for t in ((0, 0, 0), (1, 0, 0), (1, 0, 1), (1, 1, 1), (1, 1, 0), (12, 3423, 1763))],
                         [0, 1, 2, 3, 4, 19078479])

    def test_places_and_distance(self):
        x, y = maps.world(-37.8, 145.0)
        self.assertAlmostEqual(maps.latlon(x, y)[0], -37.8, places=6)
        km, way = maps.distance((-37.8136, 144.9631), (-33.8688, 151.2093))
        self.assertAlmostEqual(km, 713, delta=3)
        self.assertEqual(maps.compass(way), "NE")

    def world_file(self):
        """A tiny world: zoom 0 and 1, with a leaf directory, and two neighbours that share one tile."""
        tile = {k: gzip.compress(f"tile {k}".encode()) for k in range(4)}
        body = b"".join(tile[k] for k in range(4))
        n = [len(tile[k]) for k in range(4)]
        leaf = gzip.compress(vint(3, 1, 1, 1, 1, 1, 2, n[1], n[2], n[3], n[0] + 1, 0, 0))       # tiles 1, 2, and 3 with 4
        root = gzip.compress(vint(2, 0, 1, 1, 0, n[0], len(leaf), 1, 1))
        at = 127
        parts = [(at, len(root)), (at + len(root), 0), (at + len(root), len(leaf)), (at + len(root) + len(leaf), len(body))]
        head = b"PMTiles\x03" + b"".join(struct.pack("<QQ", *p) for p in parts) + bytes(24) + bytes([1, 2, 2, 1, 0, 1])
        return head.ljust(127, b"\0") + root + leaf + body

    def test_download_and_use_offline(self):
        data = self.world_file()
        reads = []

        def read(url, start, size, tries=3):
            reads.append((start, size))
            return data[start:start + size]
        with tempfile.TemporaryDirectory() as d, mock.patch.object(maps, "read", read):
            p = maps.plan((-180, -85, 180, 85), 1)
            self.assertEqual(sum(len(q[2]) for q in p.parts), 5)
            before = len(reads)
            maps.fetch(p, "Test: map", "World", folder=d)
            self.assertEqual(len(reads) - before, 1)            # neighbours are read together
            m = maps.saved(d)
            self.assertEqual([(x["name"], x["maxzoom"]) for x in m], [("Test: map", 1)])
            st = maps.Store(d)
            self.assertEqual(gzip.decompress(st.find(1, 1, 0)[3]), b"tile 3")
            self.assertEqual(st.find(5, 31, 31)[:3], (1, 1, 1))     # deeper than the map goes: a part of a larger tile
            st.close()
            with self.assertRaises(maps.Cancelled):
                maps.fetch(p, "Other", "World", halted=lambda: True, folder=d)
            self.assertEqual(os.listdir(d), ["Test- map.map"])      # nothing half finished is left

    def test_vector_tile(self):
        def f(k, b):
            return vint(k << 3 | 2, len(b)) + b
        geo = vint(9, 4, 4, 18, 0, 16, 16, 0, 15)               # the example polygon shape from the specification
        feat = f(2, vint(0, 0)) + vint(3 << 3, 3) + f(4, geo)
        layer = f(1, b"water") + f(2, feat) + f(3, b"kind") + f(4, f(1, b"ocean")) + vint(5 << 3, 4096)
        got = maps.layers(gzip.compress(f(3, layer) + f(3, f(1, b"other"))), {"water"})
        extent, ((a, shape, g),) = got["water"]
        self.assertEqual((extent, a, shape), (4096, {"kind": "ocean"}, 3))
        self.assertEqual([x.tolist() for x in maps.shapes(g)], [[[2, 2], [2, 10], [10, 10]]])


class GpsText(unittest.TestCase):
    @staticmethod
    def line(body):
        c = 0
        for x in body:
            c ^= ord(x)
        return f"${body}*{c:02X}"

    def test_port(self):
        with tempfile.NamedTemporaryFile("w+") as f:
            for name, port in (("Raspberry Pi Compute Module 5 Lite Rev 1.0", ["/dev/ttyAMA0"]),
                               ("Raspberry Pi Compute Module 4 Rev 1.1", ["/dev/serial0", "/dev/ttyS0"])):
                f.seek(0)
                f.truncate()
                f.write(name + "\0")
                f.flush()
                self.assertIn(gps.default_port(f.name), port)

    def test_fix(self):
        g = gps.Gps()
        g.since = time.time()
        for s in ("GNGGA,071555.000,3748.8160,S,14457.7860,E,1,07,1.2,31.0,M,-3.0,M,,", "GNRMC,071555.000,A,3748.8160,S,14457.7860,E,10.0,90.0,221226,,,A,V",
                  "GNGSA,A,3,05,12,,,,,,,,,,,2.0,1.2,1.6,1", "GPGSV,1,1,02,05,45,120,33,12,10,300,,0", "GPTXT,01,01,01,ANTENNA OK"):
            g.sentence(gps.checked(self.line(s)))
        self.assertTrue(g.fixed())
        f = dict(g.facts())
        self.assertEqual((f["Position"], f["Fix"], f["Grid square"], f["Antenna"]), ("-37.813600, 144.963100", "3D", "QF22le", "Ok"))
        self.assertTrue(f["Speed"].startswith("18.5"))
        self.assertEqual(f["Time (UTC)"], "2026-12-22 07:15:55")
        self.assertEqual(g.rows()[0], ("GPS", 5, "33 dB", "45°", "120° SE", "yes"))
        self.assertEqual(g.rows()[1][2], "not heard")
        self.assertTrue(g.details(("GPS", 5)))

    def test_trip(self):
        g = gps.Gps()
        t = 1000.0
        for k in range(121):                                        # standing still, wandering by a few metres
            g.travel(t + k, {"lat": -33.86 + 2e-5 * (k % 2), "lon": 151.2, "alt": 20.0, "speed": 0.4, "hdop": 1.0})
        self.assertEqual(g.km, 0)
        for k in range(1, 361):                                     # then 2 km north at 20 km/h
            g.travel(t + 120 + k, {"lat": -33.86 + k / 360 * 2 / 111.2, "lon": 151.2, "alt": 20.0, "speed": 20.0, "hdop": 1.0})
        self.assertAlmostEqual(g.km, 2, delta=0.05)
        self.assertEqual((g.top, len(g.log)), (20.0, 481))
        cut = gps.trimmed(list(g.log))
        self.assertTrue(cut and all(maps.distance(q[1:3], e[1:3])[0] > 0.5 for q in cut for e in (g.log[0], g.log[-1])))
        text = gps.gpx(cut)
        self.assertEqual(text.count("<trkpt"), len(cut))
        import xml.etree.ElementTree as ET
        ET.fromstring(text.encode())
        self.assertEqual(gps.trimmed(list(g.log)[:100]), [])
        g.reset_trip()
        self.assertEqual((g.km, len(g.log)), (0, 0))

    def test_sun(self):
        """Against published times, compared as UTC so the computer's time zone doesn't matter."""
        noon = 1782007200                                           # 21 June 2026, 02:00 UTC: midday in Sydney
        for (lat, lon), t, rise, set_ in (((-33.8688, 151.2093), noon, "21:00", "06:54"),):
            got = [time.strftime("%H:%M", time.gmtime(v)) for v in gps.sun_times(lat, lon, t)]
            for a, b in zip(got, (rise, set_)):
                self.assertLessEqual(abs(int(a[:2]) * 60 + int(a[3:]) - int(b[:2]) * 60 - int(b[3:])), 3, got)
        self.assertIsNone(gps.sun_times(80, 0, noon))

    def test_hidden_position(self):
        g = gps.Gps()
        g.hidden = True
        for s in ("GNGGA,071555.000,3748.8160,S,14457.7860,E,1,07,1.2,31.0,M,-3.0,M,,",):
            g.sentence(gps.checked(self.line(s)))
        shown = re.sub(r"\d{9,} s", "", " ".join(v for _, v in g.facts()))      # a clock value may hold the same digits
        self.assertIn("hidden", shown)
        for secret in ("37", "144", "QF22"):
            self.assertNotIn(secret, shown)

    def test_nothing_yet_and_damage(self):
        g = gps.Gps()
        self.assertIsNone(gps.checked("$GNGGA,1*00"))
        for s in ("GNGGA,071555.000,,,,,0,00,25.5,,,,,,", "GNRMC,071555.000,V,,,,,,,221226,,,N,V", "GLGSV,1,1,01,78,,,27,0"):
            g.sentence(gps.checked(self.line(s)))
        self.assertFalse(g.fixed())
        self.assertIsNone(g.place())
        self.assertEqual(g.rows(), [("GLONASS", 78, "27 dB", "", "", "")])


class MorseCode(unittest.TestCase):
    def key(self, text, speed, noise=0.0, pitch=0.0, sloppy=0.0, seed=1):
        """A complex signal at 48 kHz that sends the text, and quiet around it."""
        from spectrumdeck import morse
        r, back = np.random.default_rng(seed), {v: k for k, v in morse.CODE.items()}
        dot, x = 1.2 / speed, [np.zeros(48000)]
        for word in text.split():
            for c in word:
                for m in back[c]:
                    n = [int(48000 * dot * k * (1 + sloppy * r.uniform(-1, 1))) for k in (1 if m == "." else 3, 1)]
                    x += [np.ones(n[0]), np.zeros(n[1])]
                x.append(np.zeros(int(48000 * dot * 2)))
            x.append(np.zeros(int(48000 * dot * 4)))
        x = np.concatenate([*x, np.zeros(96000)])
        x = x * np.exp(2j * np.pi * pitch / 48000 * np.arange(len(x)))
        x = x + noise * (r.normal(size=len(x)) + 1j * r.normal(size=len(x)))
        return dsp.Fir(dsp.signal.firwin(1201, 250, fs=48000))(x.astype(np.complex64))

    def read(self, x):
        from spectrumdeck.morse import Morse
        m, got = Morse(), None
        for k in range(0, len(x), 2048):
            got = m.feed(x[k:k + 2048])
        return got

    def test_reads_every_speed(self):
        text = "CQ CQ DE VK2AAA VK2AAA PSE K"
        for speed in (8, 13, 20, 28):
            got = self.read(self.key(text, speed))
            self.assertEqual(got["text"], text, speed)

    def test_reads_through_noise_off_pitch_and_by_hand(self):
        text = "CQ TEST DE VK2AAA 599 QTH SYDNEY 73"
        for speed, noise, pitch, sloppy in ((18, 1.0, 0, 0), (18, 0.3, 80, 0), (15, 0.3, -60, 0.2)):
            got = self.read(self.key(text, speed, noise, pitch, sloppy))["text"]
            self.assertEqual(got.partition(" ")[2], text.partition(" ")[2], (speed, noise, pitch, sloppy))        # the first letters may suffer

    def test_noise_and_a_steady_carrier_say_nothing(self):
        r = np.random.default_rng(4)
        n = 48000 * 20
        noise = (r.normal(size=n) + 1j * r.normal(size=n)).astype(np.complex64)
        self.assertIsNone(self.read(dsp.Fir(dsp.signal.firwin(1201, 250, fs=48000))(noise)))
        self.assertIsNone(self.read(np.ones(n, np.complex64) + 0.05 * noise))

    def test_goes_away_when_nobody_sends(self):
        x = self.key("CQ CQ DE VK2AAA K", 20)
        self.assertIsNotNone(self.read(x))
        self.assertIsNone(self.read(np.concatenate([x, np.zeros(48000 * 10, np.complex64)])))
        again = self.read(np.concatenate([x, np.zeros(48000 * 10, np.complex64), self.key("QRZ DE VK2AAA K", 20)]))
        self.assertTrue(again["text"].endswith("DE VK2AAA K") and "CQ" not in again["text"], again)

    def test_the_line_above_the_spectrum(self):
        from spectrumdeck.ui import morse_line
        self.assertIsNone(morse_line(None))
        self.assertEqual(morse_line({"text": "VK2AAA", "speed": 18})["type"], "18 words a minute")


class Orbits(unittest.TestCase):
    HEAD = ("OBJECT_NAME,OBJECT_ID,EPOCH,MEAN_MOTION,ECCENTRICITY,INCLINATION,RA_OF_ASC_NODE,ARG_OF_PERICENTER,MEAN_ANOMALY,EPHEMERIS_TYPE,"
            "CLASSIFICATION_TYPE,NORAD_CAT_ID,ELEMENT_SET_NO,REV_AT_EPOCH,BSTAR,MEAN_MOTION_DOT,MEAN_MOTION_DDOT\n")

    def test_ground_and_back(self):
        la, lo, h = sats.below(sats.ground(np.array([-37.8, 0.0, 89.0]), np.array([145.0, -120.0, 10.0]), 400.0))
        np.testing.assert_allclose(la, [-37.8, 0, 89], atol=1e-5)
        np.testing.assert_allclose(lo, [145, -120, 10], atol=1e-9)
        np.testing.assert_allclose(h, 400, atol=1e-3)

    def test_greenwich_angle(self):
        self.assertAlmostEqual(np.degrees(sats.turn(946728000.0)).item(), 280.4606, places=3)      # noon, 1 January 2000

    def test_passes(self):
        t = np.arange(0, 100.0, 10)
        got = sats.passes(np.array([5.0, 1, -3, -9, -2, 6, 8, 2, -2, -4]), t)
        self.assertEqual(len(got), 2)
        self.assertIsNone(got[0][0])
        self.assertAlmostEqual(got[0][1], 12.5)
        self.assertEqual((round(got[1][0], 1), round(got[1][1], 1), got[1][2], got[1][3]), (42.5, 75.0, 8.0, 60.0))
        self.assertEqual(sats.passes(np.array([-1.0, -2]), t[:2]), [])

    def test_iss_message_before_and_during_a_pass(self):
        class Fake:
            made = 0

            def __init__(self):
                Fake.made += 1

            def load(self, texts):
                assert "25544" in texts[0] and "11111" not in texts[0]
                return [25544], ["ISS (ZARYA)"], [""], [5570.0], [51.6]

            def passes(self, which, times, place):
                a = times[0] + 1200
                return [[(None, a - 600, 50.0, a - 900), (a + 1800, a + 2400, 54.0, a + 2100), (a + 9000, a + 9300, 4.0, a + 9100)]]

            def at(self, which, times, place):
                return {"az": np.array([[225.0, 315.0, 45.0]])}
        t = time.time()
        text = (self.HEAD + "OTHER,x,,,,,,,,,,11111,,,,,\nISS (ZARYA),x,,,,,,,,,,25544,,,,,\n").encode()
        x = sats.IssWatch(Fake, lambda *_: (text, t, ""))
        here = -33.87, 151.21, False
        self.assertIsNone(x.look(None, t))
        self.assertIsNone(x.look(here, t))
        end = time.time() + 5
        while x.busy and time.time() < end:
            time.sleep(0.01)
        self.assertEqual((len(x.passes), x.look(here, t + 1000)), (2, None))
        self.assertIn("ISS in 5 min: from the SW, up to 54° in the NW", x.look(here, t + 1500)[1])
        self.assertIn("ISS overhead now: highest, 54°", x.look(here, t + 1900)[1])
        self.assertIn("sets in the NE", x.look(here, t + 2200)[1])
        self.assertIsNone(x.look(here, t + 2401))
        self.assertIsNone(x.look(here, t + 9050))                       # too low to bother
        self.assertEqual(Fake.made, 1)
        Fake.at = lambda s, which, times, place: {"az": np.array([[200.0, 90.0, 10.0, 0.0]]), "rate": np.array([[-7.0, 0.0, 7.0, 1.5]]), "dark": np.array([True, False, True, True])}
        got = sats.coming([25544], here[:2], Fake, lambda *_: (text, t, ""), t)
        self.assertEqual({k: got[k] for k in ("name", "up", "north", "rate", "high")}, {"name": "ISS (ZARYA)", "up": False, "north": True, "rate": 1.5, "high": 54.0})
        self.assertAlmostEqual(got["rise"], t + 1800, delta=1)
        self.assertEqual((got["id"], got["ways"], got["day"]), (25544, ["S", "E", "N"], True))
        self.assertEqual(sats.upcoming([25544], here[:2], Fake, lambda *_: (text, t, ""), t, low=60), [])
        self.assertIsNone(sats.coming([99], here[:2], Fake, lambda *_: (text, t, ""), t))
        self.assertIsNone(sats.coming([25544], here[:2], Fake, lambda *_: (text, t - 30 * 86400, ""), t))
        Fake.made = 1
        old = sats.IssWatch(Fake, lambda *_: (text, t - 30 * 86400, ""))
        old.work(here[:2], t)
        self.assertEqual((old.passes, old.busy, Fake.made), ([], False, 1))     # an old orbit isn't trusted

    def test_asks_the_server_politely(self):
        asked = []

        def get(url):
            asked.append(url)
            return b"x"

        def refuse(url):
            asked.append(url)
            raise urllib.error.HTTPError(url, 403, "no", {}, None)
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(sats.cached("a", "u", 100, d, refuse)[0])
            self.assertIn("refused", sats.cached("a", "u", 100000, d, get)[2])
            self.assertEqual(len(asked), 1)                     # refused: it does not ask again for two hours
            self.assertEqual(sats.cached("b", "u", 100, d, get)[0], b"x")
            self.assertEqual(sats.cached("b", "u", 100, d, get)[0], b"x")
            self.assertEqual(len(asked), 2)                     # the saved copy is new enough
            os.utime(os.path.join(d, "b"), (1, 1))
            data, _, wrong = sats.cached("b", "u", 100, d, refuse)
            self.assertEqual((data, "refused" in wrong), (b"x", True))

    @unittest.skipUnless(importlib.util.find_spec("sgp4"), "sgp4 missing")
    def test_a_satellite_that_stays_put(self):
        """A satellite that turns with the Earth, seen from 30 degrees west of it on the equator."""
        t = 1766361600.0
        angle = np.degrees(sats.turn(t)).item()
        row = f"STILL,2000-001A,2025-12-22T00:00:00.000000,1.00273791,0.00001,0.001,0,0,{(angle + 150) % 360:.4f},0,U,99999,1,1,0,0,0\n"
        data = sats.orbits(self.HEAD + row)
        s = sats.Sky([data[99999][2]]).at([t, t + 3600], (0.0, 120.0))
        np.testing.assert_allclose(s["az"][0], 90, atol=0.5)
        np.testing.assert_allclose(s["el"][0], 55, atol=0.5)
        np.testing.assert_allclose(s["rate"][0], 0, atol=0.02)
        x = sats.Satellites(lambda: (0.0, 120.0, True))
        x.stamp, x.wrong, x.pick, x.radio = time.time(), "", 99999, {99999: [(137.1e6, "APT", "weather"), (2e9, "FM", "")]}
        x.sums = sats.Sums()
        x.ids, x.names, x.launch, x.loop, x.tilt = x.sums.load([self.HEAD + row])
        x.step(t, (0.0, 120.0, True), {})
        self.assertEqual(len(x.rows()[0]), len(x.columns))
        self.assertEqual(x.tuning(99999)[1], "FM")
        self.assertAlmostEqual(x.tuning(99999)[0], 137.1e6, delta=20)
        self.assertTrue(x.details(99999) and x.points() and x.track)
        self.assertEqual((x.home(99999), dict(x.details(99999))["Belongs to"]), ("", ""))
        x.owner = sats.owners("OBJECT_NAME,NORAD_CAT_ID,OWNER\nSTILL,99999,JPN\nSTATION,25544,ISS\nBROKEN,,US\nEURO,7,ESA\n")
        self.assertEqual((x.home(99999), dict(x.details(99999))["Belongs to"]), ("JP", "Japan"))
        self.assertEqual((x.home(25544), x.home(7), x.belongs(7)), ("shared", "EU", "European Space Agency"))
        x.group = len(sats.GROUPS) - 1
        self.assertEqual(x.home(1), "US")                       # Starlink
        at, (_, lat, lon, *_, key, ahead) = x.track[sats.BEHIND], x.points()[0]
        np.testing.assert_allclose(at, (lat, lon), atol=0.01)       # the bright part of the track starts at the satellite
        np.testing.assert_allclose(ahead[0], (lat, lon), atol=0.01)
        self.assertEqual(key, 99999)
        far = sats.Helper()                             # the same sums in the process of its own
        try:
            self.assertEqual(far.load([self.HEAD + row])[0], [99999])
            np.testing.assert_array_equal(far.at(None, [t], (0.0, 120.0))["el"], x.sums.at(None, [t], (0.0, 120.0))["el"])
            self.assertRaisesRegex(RuntimeError, "IndexError", far.at, [5], [t])
            self.assertEqual(len(far.passes([0], [t, t + 60], (0.0, 120.0))), 1)
        finally:
            far.close()
        self.assertRaisesRegex(RuntimeError, "stopped", far.at, None, [t])



class Pixels(unittest.TestCase):
    def test_many_rows_at_once_match_one_by_one(self):
        from spectrumdeck.ui import to_pixels
        rows = np.random.default_rng(1).integers(1, 255, (7, 4096)).astype(np.uint8)
        for a, b, w in ((0, 4096, 630), (-900, 2000, 630), (3000, 5000, 300), (100, 300, 640), (9000, 9900, 50)):
            np.testing.assert_array_equal(to_pixels(rows, a, b, w), [to_pixels(r, a, b, w) for r in rows])

class RecordingComments(unittest.TestCase):
    def test_the_last_comment_is_in_the_file(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(record, "HOME", d), mock.patch.object(record, "MIN_FREE", 0):
            r, text = record.AudioRecorder(), ["first"]
            r.about = lambda f: text[0]
            r.start()
            r.feed(b"\1\2" * 4801, True, "Tower", 120.5e6, "AM")
            text[0] = "Näh, tower"
            p = r.stop()[0]
            self.assertEqual(record.comment_in(p), "Näh, tower")
            with wave.open(p) as f:
                self.assertEqual(f.getnframes(), 4801)          # the sound is untouched
            with open(p, "rb") as f:
                self.assertEqual(struct.unpack("<I", f.read(8)[4:])[0], os.path.getsize(p) - 8)
            q = record.SignalRecorder()
            q.start("Tower", 120.5e6, "SDR", lambda: text[0])
            q.feed(bytes(4096), 120e6, 1200000)
            self.assertEqual(record.comment_in(q.stop()), "Näh, tower")
            q.start("Tower", 120.5e6, "SDR")
            self.assertEqual(record.comment_in(q.stop()), "")


class Sorting(unittest.TestCase):
    def check(self, head, *cells):
        """cells: already in order, low to high, without empty ones."""
        from spectrumdeck.sorting import order
        mixed = [*reversed(cells), ""]
        self.assertEqual([mixed[i] for i in order(head, mixed)], [*cells, ""])
        self.assertEqual([mixed[i] for i in order(head, mixed, True)], [*reversed(cells), ""])

    def test_amounts(self):
        self.check("Signal", "-101 dBm", "-90 dBm", "-9 dBm")
        self.check("Signal", "9 %", "80 %", "100 %")
        self.check("Width", "under 10 kHz", "10 kHz", "200 kHz", "1.5 MHz")
        self.check("Altitude", "On ground", "900 m", "10,668 m")
        self.check("Now", "below horizon", "5° up", "45° up")
        self.check("Direction", "9° N", "123° SE")
        self.check("Radio to try", "137.100 LRPT", "435.000 FM")
        self.check("Speed", "54 Mbit/s", "1200 Mbit/s")

    def test_words(self):
        self.check("Name", "apple", "Banana", "CB 2", "CB 10", "cherry")
        self.check("ICAO", "750123", "7C0001", "800123")

    def test_times(self):
        now = time.mktime((2026, 1, 1, 0, 10, 0, 0, 0, -1))
        with mock.patch("spectrumdeck.sorting.time.time", return_value=now):
            self.check("Time", "23:58:00", "00:01:00", "00:09:59")      # across midnight
            self.check("Next", "sets 00:20", "rises 05:00", "rises Fri 01:00")
            self.check("First heard", "24 Dec 2024", "23 Dec 01:59", "31 Dec 22:00", "00:09:00")
        self.check("Last heard", "2 h ago", "3 min ago", "5 s ago", "now")

    def test_odd_text_never_fails(self):
        from spectrumdeck.sorting import order
        odd = ["\u00b2", "1e999", "99:99:99", "31 Feb 10:00", "00 Xxx 0000", "+", "5G", "\u0663", "a\nb", "12:3", "-", "=1", 7, "1,2,3"]
        for head in ("Name", "Time", "Next", "ICAO"):
            self.assertEqual(sorted(order(head, odd)), list(range(len(odd))))


class HistoryTest(unittest.TestCase):
    """What was heard is still known in the next session."""
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.h = history.History(self.d)

    def tearDown(self):
        self.h.close()
        shutil.rmtree(self.d)

    def signal(self, t, name="Tower", best="20 dB", h=None):
        h = h or self.h
        h.save([("ATC", "120.5", name, "120.500", t, t, best, {"Note": "voice"})], [])
        h.q.join()

    def test_counts_returns_and_days_across_sessions(self):
        t = time.mktime((2026, 12, 1, 12, 0, 0, 0, 0, -1))
        self.signal(t)
        self.signal(t + 60)                             # still the same visit
        self.assertEqual(self.h.known("ATC", "120.5"), (t, t + 60, 1, 1))
        self.h.close()
        self.h = history.History(self.d)
        self.signal(t + 3600, best="9 dB")
        self.signal(t + 86400, name="")
        self.assertEqual(self.h.known("ATC", "120.5"), (t, t + 86400, 3, 2))
        row = self.h.signals()[0]
        self.assertEqual((row[1], row[4], row[9]), ("Tower", "Airband", "20 dB"))          # the name and the best signal are kept
        self.assertIn(("Detected", "3 times, on 2 days"), self.h.pairs("ATC", "120.5"))

    def test_previous_visit(self):
        before = lambda h: dict(h.pairs("ATC", "120.5")).get("Previous visit")
        now = time.time()
        self.signal(now - 90000)
        self.assertEqual(before(self.h), history.date(now - 90000))     # an app just started has not saved it yet
        self.h.sent["ATC", "120.5"] = now
        self.assertIsNone(before(self.h))                               # the first visit ever
        self.signal(now - 7200)
        self.signal(now - 7100)
        self.assertEqual(before(self.h), history.date(now - 90000))     # stays the same during a visit
        self.signal(now)
        self.assertEqual(before(self.h), history.date(now - 7100))
        self.assertEqual([k for k, _ in self.h.pairs("ATC", "120.5")], ["First heard ever", "Previous visit", "Detected"])

    def test_previous_visit_in_an_older_history(self):
        self.h.close()
        path, t = os.path.join(self.d, "old", "history.db"), time.time() - 90000
        os.makedirs(os.path.dirname(path))
        db = sqlite3.connect(path)
        db.execute("create table signals (tab text, key text, name text, mhz text, first real, last real, visits int, days int, best real, unit text, details text, primary key (tab, key)) without rowid")
        db.execute("insert into signals values ('ATC','120.5','Tower','120.500',?,?,4,2,20,'dB','{}')", (t - 5, t))
        db.commit()
        db.close()
        self.h = history.History(os.path.dirname(path))
        self.assertEqual(self.h.known("ATC", "120.5"), (t - 5, t, 4, 2))
        self.assertTrue(self.h.pairs("ATC", "120.5"))
        self.signal(time.time())
        self.assertFalse(self.h.note)
        self.h.sent["ATC", "120.5"] = time.time()
        self.assertIn(("Previous visit", history.date(t)), self.h.pairs("ATC", "120.5"))
        self.assertEqual(self.h.known("ATC", "120.5")[2], 5)
        self.assertEqual(self.h.signals()[0][1], "Tower")

    def test_packets_become_messages_and_senders(self):
        s = signals.Aprs()
        s.add(("10:00:00", "VK3AAA-9", "APRS", "WIDE1-1", "Position", "", "one"))
        s.add(("10:00:05", "VK3AAA-9", "APRS", "WIDE1-1", "Status", "", "100% two"))
        self.h.take({"APRS": s})
        self.h.q.join()
        self.assertEqual(self.h.count(), (1, 2))
        self.assertEqual(len(self.h.messages("APRS", "100%")), 1)       # % is only a character here
        self.assertEqual(self.h.messages("LoRa"), [])
        self.h.take({"APRS": s})
        self.h.q.join()
        self.assertEqual(self.h.count(), (1, 2))                        # nothing is written twice
        self.assertEqual(self.h.known("APRS", history.key_of("APRS", s, s.keys()[0]))[2], 1)

    def test_networks_and_devices(self):
        w, t = signals.Wifi(), time.time()
        w.seen = {("Built-in", "02:00:00:00:00:01"): dict(ssid="Harbour", chan=6, freq=2437, width=20, signal=70, best=70, security="WPA2", bssid="02:00:00:00:00:01",
                                                          adapter="Built-in", t=t, first=t - 5, rate="100", wpa="", rsn="", mode="", active=False)}
        self.h.take({"Wi-Fi": w})
        self.h.q.join()
        self.assertEqual([r[:5] + r[9:10] for r in self.h.signals()], [("Wi-Fi", "Harbour", "Wi-Fi network", "2437", "2.4 GHz", "70 %")])
        self.assertTrue(self.h.known("Wi-Fi", history.key_of("Wi-Fi", w, w.keys()[0])))

    def test_one_aircraft_is_one_signal_and_pagers_have_no_text(self):
        from spectrumdeck import finder
        f = finder.Finder()
        f.aircraft("ACARS", 131.55e6, "VH-ZZZ", "ZZ1", "H1", "FIRST", 12)
        f.aircraft("ACARS", 131.55e6, "VH-ZZZ", "ZZ1", "H1", "SECOND", 12)
        for _ in range(3):                                              # more data, but no new message
            f.note_signal(("pager", 148e6, 1200), "Pager transmitter (POCSAG 1200)", 148e6, "", "To pager 123: text, about 40 characters", 15,
                          [("Speed", "1200"), ("10:00:00", "To 123: text, about 40 characters")])
        self.h.take({"Finder": f})
        self.h.q.join()
        self.assertEqual(self.h.count(), (2, 3))
        self.assertNotIn("10:00:00", str(self.h.signals("Finder", "pager")))

    def test_clear_and_switch_off(self):
        s = signals.Aprs()
        s.add(("10:00:00", "VK3AAA", "APRS", "", "Status", "", "one"))
        self.h.take({"APRS": s})
        self.h.clear()
        self.assertEqual(self.h.count(), (0, 0))
        self.h.on = False
        s.add(("10:00:00", "VK3AAA", "APRS", "", "Status", "", "two"))
        self.h.take({"APRS": s})
        self.h.on = True
        self.h.take({"APRS": s})
        self.h.q.join()
        self.assertEqual(self.h.count(), (0, 0))                        # what came in while it was off stays out

    def test_a_folder_that_cannot_be_written_stops_nothing(self):
        with open(os.path.join(self.d, "file"), "w"):
            pass
        h = history.History(os.path.join(self.d, "file"))
        self.signal(time.time(), h=h)
        self.assertIn("can't be saved", h.note)
        self.assertEqual(h.signals(), [])
        h.close()

    def test_export_cannot_carry_a_formula(self):
        self.assertEqual([record.plain(v) for v in ("=1+1", "@SUM(1)", "+cmd|x", "-62 dBm", "-37.8", "Cafe", 5)],
                         ["'=1+1", "'@SUM(1)", "'+cmd|x", "-62 dBm", "-37.8", "Cafe", "5"])


class PretendKiwi:
    """A KiwiSDR on this computer: speaks just enough of its language, and plays a 1 kHz tone."""

    def __init__(self, says=(), status="users=1\nusers_max=8\nantenna=A long wire\next_api=4\n", drop=0):
        self.says, self.status, self.drop, self.heard, self.paths, self.open = says, status, drop, [], [], 0
        self.s = socket.create_server(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{self.s.getsockname()[1]}/"
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        while True:
            try:
                c, _ = self.s.accept()
            except OSError:
                return
            threading.Thread(target=self.guard, args=(c,), daemon=True).start()

    def guard(self, c):
        try:
            self.talk(c)
        except OSError:
            pass
        finally:
            try:
                c.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            c.close()

    @staticmethod
    def frame(data, kind=2):
        n = len(data)
        return bytes([0x80 | kind]) + (bytes([n]) if n < 126 else b"\x7e" + struct.pack("!H", n)) + data

    def listen(self, c):
        """Read the app's commands."""
        try:
            f = c.makefile("rb")
            while True:
                a, b = f.read(2)
                n = b & 127
                n = struct.unpack("!H", f.read(2))[0] if n == 126 else n
                assert b & 128, "what an app sends must be masked"
                mask = f.read(4)
                self.heard.append(bytes(x ^ mask[i % 4] for i, x in enumerate(f.read(n))).decode("latin-1"))
        except (OSError, ValueError):
            pass

    def talk(self, c):
        head = b""
        while b"\r\n\r\n" not in head:
            head += c.recv(4096)
        path = head.split(b" ")[1].decode()
        self.paths.append(path)
        if path == "/status":
            c.sendall(b"HTTP/1.0 200 OK\r\n\r\n" + self.status.encode())
            return
        if self.says is None:
            return                                  # how a receiver without room for apps hangs up
        c.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\r\n")
        threading.Thread(target=self.listen, args=(c,), daemon=True).start()
        say = lambda text: c.sendall(self.frame(b"MSG " + text.encode()))
        for text in self.says:
            say(text)
        if self.says:
            return time.sleep(0.3)
        self.open += 1
        try:
            say("version_maj=1 version_min=902")
            if path.endswith("W/F"):
                say("wf_cal=-13 wf_setup")
                for n in range(10 ** 6):
                    row = np.full(1024, 140, np.uint8)
                    row[512] = 220
                    c.sendall(self.frame(b"W/F " + struct.pack("<III", 1024 * 64 * 30, 8, n) + row.tobytes()))
                    time.sleep(0.05)
            say("bandwidth=30000000 freq_offset=0")
            say("audio_rate=12000 sample_rate=12000.0")
            for n in range(10 ** 6):
                if self.drop and n > self.drop:
                    return
                x = (8000 * np.sin(2 * np.pi * 1000 * (np.arange(1024) + 1024 * n) / 12000)).astype(">i2")
                c.sendall(self.frame(b"SND" + struct.pack("<BI", 0, n) + struct.pack(">H", 470) + x.tobytes()))
                time.sleep(1024 / 12000 * 0.9)
        finally:
            self.open -= 1

    def close(self):
        self.s.close()


class PretendOpenWeb(PretendKiwi):
    """An OpenWebRX receiver: 2.4 MHz around 146 MHz, and a second choice at 101 MHz."""
    CONFIG = {"center_freq": 146000000, "samp_rate": 2400000, "start_freq": 145500000, "start_mod": "nfm", "audio_compression": "none", "fft_compression": "none",
              "sdr_id": "a", "profile_id": "2m"}

    def __init__(self, says=(), **config):
        self.config = {**self.CONFIG, **config}
        super().__init__(says)

    def talk(self, c):
        head = b""
        while b"\r\n\r\n" not in head:
            head += c.recv(4096)
        self.paths.append(head.split(b" ")[1].decode())
        c.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\r\n")
        threading.Thread(target=self.listen, args=(c,), daemon=True).start()
        say = lambda kind, v: c.sendall(self.frame(json.dumps({"type": kind, "value": v, "reason": v}).encode(), 1))
        if self.says:
            for kind, v in self.says:
                say(kind, v)
            return time.sleep(0.3)
        self.open += 1
        try:
            c.sendall(self.frame(b"CLIENT DE SERVER server=openwebrx version=1.2", 1))
            say("config", self.config)
            say("profiles", [{"id": "a|2m", "name": "2 m"}, {"id": "a|fm", "name": "FM radio"}])
            say("modes", [{"modulation": m} for m in ("nfm", "wfm", "am", "usb", "dmr")])
            moved = False
            for n in range(10 ** 6):
                if not moved and any("a|fm" in h for h in self.heard):
                    moved = True
                    say("config", {"center_freq": 101000000, "start_freq": 100300000, "start_mod": "wfm", "profile_id": "fm"})
                row = np.full(1024, -90, "<f4")
                row[300] = -40
                c.sendall(self.frame(b"\x01" + row.tobytes()))
                say("smeter", 1e-6)
                if any('"start"' in h for h in self.heard):
                    x = (8000 * np.sin(2 * np.pi * 1000 * (np.arange(1024) + 1024 * n) / 12000)).astype("<i2")
                    c.sendall(self.frame(b"\x02" + x.tobytes()))
                time.sleep(1024 / 12000 * 0.9)
        finally:
            self.open -= 1


class Abroad(unittest.TestCase):
    """The Int.Rdo tab's receivers and stations. Nothing here uses the internet."""
    PAGE = """<script>var receivers = [{"label": "Hobart, Tasmania", "location": {"coordinates": [147.3, -42.9], "type": "Point"}, "receivers": [
        {"label": "0-30 MHz <br> \\"Loop\\" \ud83d\udce1 &amp; more", "version": "1.902", "url": "http://one.example:8073/", "type": "KiwiSDR"},
        {"label": "UHF", "url": "http://two.example/", "type": "OpenWebRX"}, {"label": "bad", "url": "javascript:alert(1)", "type": "KiwiSDR"}]},
        {"label": "Nowhere", "receivers": [{"url": "http://x.example", "type": "KiwiSDR"}]}]; more();</script>"""

    def wait(self, ok, seconds=8):
        until = time.time() + seconds
        while not ok() and time.time() < until:
            time.sleep(0.02)
        self.assertTrue(ok())

    def world(self, kiwi, kind="KiwiSDR"):
        w = world.World()
        w.book.loaded, w.book.all = True, [{"url": kiwi.url, "kind": kind, "name": "Pretend", "place": "Here", "lat": 1.0, "lon": 2.0, "version": "1.902"}]
        w.RETRY = 0.1
        self.addCleanup(kiwi.close)
        self.addCleanup(w.stop)
        w.start()
        return w

    def test_the_list(self):
        got = world.read_list(self.PAGE)
        self.assertEqual([(r["url"], r["kind"]) for r in got], [("http://one.example:8073/", "KiwiSDR"), ("http://two.example/", "OpenWebRX")])
        self.assertEqual(got[:1], [{"url": "http://one.example:8073/", "kind": "KiwiSDR", "name": '0-30 MHz "Loop" & more', "place": "Hobart, Tasmania", "lat": -42.9, "lon": 147.3,
                                "version": "1.902"}])
        for page in ("<html>", "var receivers = [];"):
            self.assertRaises(ValueError, world.read_list, page)
        b = world.Book()
        self.assertEqual(b.update(lambda: self.PAGE), 2)
        b.note("http://one.example:8073/", "Full")
        again = world.Book()
        again.load()
        self.assertEqual((again.all, again.tried["http://one.example:8073/"][0]), (got, "Full"))
        self.assertRaises(ValueError, b.update, lambda: "gone")
        self.assertEqual(b.all, got)                            # a bad download leaves the old list alone

    def test_regions(self):
        for name, lat, lon in (("Oceania", -37, 144), ("Oceania", -41, 173), ("Oceania", 21, -157), ("Asia", 35.7, 139.7), ("Asia", 1.3, 103.8), ("Europe", 38.7, -9.1),
                               ("Europe", 55.7, 37.6), ("Africa", -33.9, 18.4), ("North America", 40, -75), ("South America", -23, -46), ("Asia", 28.6, 77.2)):
            self.assertEqual(world.region(lat, lon), name, (lat, lon))

    def test_addresses(self):
        self.assertEqual(world.address("http://a.example:8073/"), ("http", "a.example", 8073))
        self.assertEqual(world.address("https://a.example"), ("https", "a.example", 443))
        for bad in ("javascript:alert(1)", "ftp://a", "http://a b/", "http://a:99999", "", "http://a\r\nX: y/"):
            self.assertIsNone(world.address(bad), bad)

    def test_adpcm(self):
        """Encode a tone the way a receiver does, and get it back."""
        x, enc, codes = (9000 * np.sin(2 * np.pi * 700 * np.arange(4000) / 12000)).astype(int), world.Adpcm(), []
        for v in x:
            best = None
            for c in range(16):
                t = world.Adpcm()
                t.at, t.last = enc.at, enc.last
                y = t(bytes([c]))[0]
                if best is None or abs(int(y) - v) < best[0]:
                    s = world.STEPS[enc.at]
                    best = abs(int(y) - v), c, int(y), min(88, max(0, enc.at + world.MOVES[c & 7]))
            codes.append(best[1])
            enc.last, enc.at = best[2], best[3]
        data = bytes(a | b << 4 for a, b in zip(codes[::2], codes[1::2]))
        d = world.Adpcm()
        y = np.r_[d(data[:777]), d(data[777:])]                 # blocks follow on from each other
        self.assertLess(np.sqrt(np.mean((y[200:] - x[200:]) ** 2)), 400)

    def test_stretch(self):
        for rate in (12000, 11998.7, 20250):
            s, x = world.Stretch(rate), np.sin(2 * np.pi * 1000 * np.arange(int(rate) * 2) / rate)
            y = np.concatenate([s(b) for b in np.array_split(x, 47)])
            self.assertAlmostEqual(len(y) / 96000, 1, delta=0.001)
            self.assertAlmostEqual(peak_tone(y[5000:-1000]), 1000, delta=2)
            self.assertAlmostEqual(np.abs(y[5000:-1000]).max(), 1, delta=0.03)
            self.assertLess(np.abs(np.diff(y[5000:-1000])).max(), 0.14)      # no clicks where the blocks meet

    def test_listening(self):
        k = PretendKiwi()
        w, got = self.world(k), []
        w.play = lambda x: got.append(x) or time.sleep(world.BLOCK / world.RATE * 0.9)
        w.tune(9.6e6, "AM")
        self.assertEqual(k.paths, [])                           # nothing is contacted before you ask
        w.listen(k.url)
        self.wait(lambda: len(got) > 20 and len(w.lines) > 3)
        self.assertEqual((w.state, w.book.tried[k.url][0], w.info["antenna"]), ("on", "Worked", "A long wire"))
        self.assertAlmostEqual(peak_tone(np.concatenate(got[4:20])), 1000, delta=5)
        self.assertAlmostEqual(w.kiwi.level, -80)
        a, span, row = w.lines[-1]
        self.assertAlmostEqual(span, 30e6 / 256)
        self.assertAlmostEqual(a, 30e6 / 2 ** 24 * 1024 * 64 * 30)
        self.assertEqual((row[512], row[0]), (220 - 268, 140 - 268))
        self.assertIn("SET mod=am low_cut=-4900 high_cut=4900 freq=9600.000", k.heard)
        self.assertTrue(all(re.fullmatch(r"/\d+/(SND|W/F)|/status", p) for p in k.paths), k.paths)      # the address that says this is an app
        self.assertTrue(any(h == "SET ident_user=SpectrumDeck" for h in k.heard))
        w.tune(7.03e6, "CW")
        self.wait(lambda: "SET mod=cw low_cut=300 high_cut=700 freq=7029.500" in k.heard)
        self.wait(lambda: any(h.startswith("SET zoom=8 cf=7030") for h in k.heard))
        w.leave()
        self.wait(lambda: k.open == 0 and w.state == "")        # both connections are let go
        self.assertFalse(w.failed)

    def test_a_no_is_a_no(self):
        for says, how in ((["too_busy=4"], "Full"), (["badp=1"], "Refused"), (["down"], "No"), (None, "No")):
            k = PretendKiwi(says)
            w = self.world(k)
            w.listen(k.url)
            self.wait(lambda: w.failed)
            self.assertEqual((w.book.tried[k.url][0], w.want, w.state), (how, None, ""), w.note)
            n = len(k.paths)
            time.sleep(0.3)
            self.assertEqual(len(k.paths), n)                   # it doesn't knock again
            w.stop()
        k = PretendKiwi(status="users=0\nusers_max=4\next_api=0\n")
        w = self.world(k)
        w.listen(k.url)
        self.wait(lambda: w.failed)
        self.assertEqual((w.book.tried[k.url][0], k.paths), ("No apps", ["/status"]))      # its owner keeps apps out, so it is left alone

    def test_a_dropped_connection(self):
        k = PretendKiwi(drop=3)
        w = self.world(k)
        w.listen(k.url)
        self.wait(lambda: w.failed)
        self.assertEqual(sum(p.endswith("SND") for p in k.paths), 3)
        self.assertEqual(w.book.tried[k.url][0], "Worked")

    def test_openwebrx(self):
        k = PretendOpenWeb()
        w, got = self.world(k, "OpenWebRX"), []
        w.play = lambda x: got.append(x) or time.sleep(world.BLOCK / world.RATE * 0.9)
        w.tune(9.6e6, "AM")
        w.listen(k.url)
        self.wait(lambda: len(got) > 20 and len(w.lines) > 1)
        self.assertEqual((w.state, w.freq, w.mode, w.low, w.width, k.paths), ("on", 145.5e6, "NFM", 144.8e6, 2.4e6, ["/ws/"]))
        self.assertAlmostEqual(peak_tone(np.concatenate(got[4:20])), 1000, delta=5)
        self.assertEqual(k.heard[0], f"SERVER DE CLIENT client={world.AGENT} type=receiver")        # it says what it is
        told = lambda: [json.loads(h)["params"] for h in k.heard if '"offset_freq"' in h]
        self.assertEqual({x: told()[-1][x] for x in ("mod", "offset_freq", "low_cut", "high_cut")}, {"mod": "nfm", "offset_freq": -500000, "low_cut": -4000, "high_cut": 4000})
        self.assertAlmostEqual(w.kiwi.level, -60)
        self.assertEqual(list(w.modes), ["WFM", "NFM", "AM", "USB"])
        a, span, row = w.lines[-1]
        self.assertEqual((a, span, int(np.argmax(row))), (144.8e6, 2.4e6, 300))
        w.kiwi.choose("a|fm")
        self.wait(lambda: w.freq == 100.3e6 and told()[-1]["mod"] == "wfm")
        self.assertEqual((w.mode, w.kiwi.profile, told()[-1]["offset_freq"]), ("WFM", ["a", "fm"], -700000))
        w.leave()
        self.wait(lambda: k.open == 0 and w.state == "")
        w.home()
        self.assertEqual((w.freq, w.mode, w.width), (9.6e6, "AM", 30e6))        # shortwave is where you left it
        for says, how in (([("backoff", "Too many clients")], "Full"), ([("sdr_error", "No SDR Devices available")], "No")):
            k = PretendOpenWeb(says)
            w = self.world(k, "OpenWebRX")
            w.listen(k.url)
            self.wait(lambda: w.failed)
            self.assertEqual((w.book.tried[k.url][0], len(k.paths)), (how, 1))
        k = PretendOpenWeb([("smeter", 0)] * 3)
        w = self.world(k, "OpenWebRX")
        with mock.patch.object(world.OpenWeb, "PATIENCE", -1):         # its radio never starts
            w.listen(k.url)
            self.wait(lambda: w.failed)
        self.assertIn("isn't sending", w.note)

    def test_synced_sound(self):
        plain, rng = world.Adpcm(), np.random.default_rng(1)
        data = bytes(rng.integers(0, 256, 2002, np.uint8))
        a = plain(data[:1001])
        stream = b"xSYSYNC" + struct.pack("<hh", 0, 0) + data[:1001] + b"SYNC" + struct.pack("<hh", plain.at, plain.last)
        b = plain(data[1001:])
        d, stream = world.Synced(), stream + data[1001:]
        got = np.concatenate([d(stream[i:i + 97]) for i in range(0, len(stream), 97)])
        self.assertTrue(np.array_equal(got, np.r_[a, b]))

    FOUND = [{"stationuuid": "u1", "name": " Radio <One>", "url": "http://x.example/a.pls", "url_resolved": "http://x.example/a", "country": "Australia", "codec": "MP3",
              "bitrate": 128, "clickcount": 7, "tags": "jazz,,blues", "countrycode": "AU", "geo_lat": -33.9, "geo_long": 151.2},
             {"stationuuid": "u2", "name": "Bad", "url": "file:///etc/passwd"}, {"stationuuid": "u3", "name": "Two", "url": "https://y.example/b", "codec": "UNKNOWN", "bitrate": 0}]

    def test_stations(self):
        got = stations.read(self.FOUND)
        self.assertEqual([(s["id"], s["url"], s["sound"], s["genre"]) for s in got], [("u1", "http://x.example/a", "MP3 128 kbit/s", "jazz"), ("u3", "https://y.example/b", "", "")])
        asked = []
        with mock.patch.object(stations, "ask", lambda path, **what: asked.append((path, what)) or self.FOUND):
            s = stations.Stations()
            s.search("Australia")
            self.wait(lambda: s.all)
            s.search("Australia", "one")
            self.wait(lambda: len(asked) == 2)
        self.assertEqual((asked[0][1]["countrycode"], asked[1][1]["name"], "countrycode" in asked[1][1]), ("AU", "one", False))
        self.assertNotIn("file", stations.Stations.command("http://x.example/a")[stations.Stations.command("x").index("-protocol_whitelist") + 1].split(","))
        tone = [sys.executable, "-c", "import sys,time,numpy as np\nprint('    StreamTitle     : A song',file=sys.stderr,flush=True)\n"
                "x=(9000*np.sin(2*np.pi*500*np.arange(192000)/48000)).astype('<i2').tobytes()\nsys.stdout.buffer.write(x);sys.stdout.flush();time.sleep(%d)"]
        heard = []
        with mock.patch.object(stations, "ask", lambda path, **what: asked.append((path, what))), mock.patch.object(stations.shutil, "which", lambda n: n), \
                mock.patch.object(stations.Stations, "command", staticmethod(lambda url: [*tone[:2], tone[2] % (60 if url.endswith("a") else 0)])):
            s.play = lambda x: heard.append(x) or time.sleep(0.002)
            self.addCleanup(s.stop)
            s.start()
            s.listen("u1")
            self.wait(lambda: len(heard) > 40 and s.title)
            self.assertEqual((s.state, s.title, s.now), ("on", "A song", "u1"))
            self.assertAlmostEqual(peak_tone(np.concatenate(heard[2:40])), 500, delta=3)
            self.assertIn("url/u1", [p for p, _ in asked])
            p = s.proc
            s.listen("u3")                                      # another one ends the first
            self.wait(lambda: p.poll() is not None and s.failed)
            self.assertEqual((s.state, s.now), ("", None))
            self.assertIn("stopped sending", s.note)

    def test_moved(self):
        k = PretendKiwi()
        away = PretendKiwi(["redirect=" + k.url.replace(":", "%3a").replace("/", "%2f")])
        self.addCleanup(k.close)
        w = self.world(away)
        w.listen(away.url)
        self.wait(lambda: w.state == "on")
        self.assertEqual(w.book.tried[away.url][0], "Worked")


# ---- pictures sent as sound: a sender written from the published formats, not from the decoder
def sstv_scene(w,h):
    y,x=np.mgrid[0:h,0:w]/np.array([h,w]).reshape(2,1,1)
    im=np.stack([255*x,255*y,255*(1-x)],-1)
    c=(x-.5)**2+(y-.5)**2<.06; im[c]=[250,210,40]
    im[(np.abs(x-.2)<.02)]=[255,255,255]; im[(np.abs(y-.8)<.02)]=[10,10,10]
    return im
def sstv_tones(mode,im,vis=True):
    """[(Hz, seconds)], written from the published formats and not from the decoder."""
    out=[]
    if vis:
        b=[mode.vis>>i&1 for i in range(7)]; b.append(sum(b)%2)
        out+=[(1900,.3),(1200,.01),(1900,.3),(1200,.03)]+[(1100 if v else 1300,.03) for v in b]+[(1200,.03)]
    f=lambda row:(1500+np.clip(row,0,255)/255*800)
    R,G,B=im[...,0],im[...,1],im[...,2]; Y=.299*R+.587*G+.114*B; Cb=128-.168736*R-.331264*G+.5*B; Cr=128+.5*R-.418688*G-.081312*B
    def scan(row,d): out.extend((v,d/len(row)) for v in f(row))
    n=mode.name; H=mode.height
    if n.startswith('Scottie'): out.append((1200,.009))
    for l in range(0,H,mode.rows):
        if n.startswith('Martin'):
            d={'Martin 1':.146432,'Martin 2':.073216}[n]; out+=[(1200,.004862),(1500,.000572)]
            for c in (G,B,R): scan(c[l],d); out.append((1500,.000572))
        elif n.startswith('Scottie'):
            d={'Scottie 1':.13824,'Scottie 2':.088064,'Scottie DX':.3456}[n]-.0015
            out.append((1500,.0015)); scan(G[l],d); out.append((1500,.0015)); scan(B[l],d); out+=[(1200,.009),(1500,.0015)]; scan(R[l],d)
        elif n=='Robot 36':
            out+=[(1200,.009),(1500,.003)]; scan(Y[l],.088); out+=[(2300 if l%2 else 1500,.0045),(1900,.0015)]; scan((Cb if l%2 else Cr)[l],.044)
        elif n=='Robot 72':
            out+=[(1200,.009),(1500,.003)]; scan(Y[l],.138); out+=[(1500,.0045),(1900,.0015)]; scan(Cr[l],.069); out+=[(2300,.0045),(1900,.0015)]; scan(Cb[l],.069)
        else:
            p={'PD 50':.286,'PD 90':.532,'PD 120':.19,'PD 160':.382,'PD 180':.286,'PD 240':.382,'PD 290':.286}[n]*1e-3*mode.width
            out+=[(1200,.02),(1500,.00208)]; scan(Y[l],p); scan((Cr[l]+Cr[l+1])/2,p); scan((Cb[l]+Cb[l+1])/2,p); scan(Y[l+1],p)
    return out
def sstv_sound(t,rate=48000,ppm=0,off=0):
    f=np.array([a for a,_ in t])+off; e=np.cumsum([b for _,b in t])*(1+ppm*1e-6)
    n=int(e[-1]*rate); k=np.searchsorted(e,np.arange(n)/rate,side='right').clip(0,len(f)-1)
    return np.sin(2*np.pi*np.cumsum(f[k])/rate)

class WeatherPass(unittest.TestCase):
    def setUp(self):
        from spectrumdeck import record, wxsat
        self.dir = tempfile.mkdtemp()
        for m in (mock.patch.object(wxsat, "CACHE", self.dir + "/pass"), mock.patch.object(record, "HOME", self.dir + "/saved"), mock.patch.object(wxsat, "LEAST", 0.5)):
            m.start()
            self.addCleanup(m.stop)
        self.addCleanup(shutil.rmtree, self.dir, True)

    def test_satellite_names(self):
        from spectrumdeck import wxsat
        self.assertEqual([wxsat.number(n) for n in ("METEOR-M2 3", "METEOR-M2 4", "METEOR-M 2-3", "METEOR-M 2", "NOAA 19")], ["M2-3", "M2-4", "M2-3", None, None])

    def satdump(self, made=("msu_mr_rgb_MSA_corrected.png", "msu_mr_rgb_AVHRR_221_False_Color_corrected.png", "msu_mr_rgb_MSA_corrected_map.png", "MSU-MR-1.png")):
        from PyQt6.QtGui import QColor, QImage
        def run(cmd, **k):
            self.cmd, self.data = cmd, np.fromfile(cmd[6], np.int8)
            os.makedirs(cmd[7] + "/MSU-MR")
            for n in made:
                im = QImage(20, 10, QImage.Format.Format_RGB888)
                im.fill(0)
                im.setPixelColor(0, 0, QColor("red"))
                im.save(cmd[7] + "/MSU-MR/" + n)
        return mock.patch("spectrumdeck.wxsat.subprocess.run", run)

    def feed(self, p, seconds=1.0, off=300e3, fs=2400000, lo=137.6e6):
        n = 48000
        for k in range(int(seconds * fs / n)):
            t = (np.arange(n) + k * n) / fs
            p.feed((0.1 * np.exp(2j * np.pi * (off + 20e3) * t)).astype(np.complex64), 137.9e6, lo, fs)

    def test_records_the_channel_and_saves_the_pictures(self):
        from PyQt6.QtGui import QImage
        from spectrumdeck import record, wxsat
        p = wxsat.Pass()
        p.start("METEOR-M2 4", 137.9e6, None, time.time() + 600, True)
        with self.satdump():
            self.feed(p)
            self.assertIn("Recording METEOR-M2 4, 0:01", p.note)
            p.stop()
            p.work.join(10)
        z = self.data[::2] + 1j * self.data[1::2]
        self.assertAlmostEqual(len(z) / wxsat.RATE, 1, delta=0.01)
        f = np.fft.fftfreq(len(z), 1 / wxsat.RATE)[np.argmax(np.abs(np.fft.fft(z)))]
        self.assertAlmostEqual(f, 20e3, delta=5)
        self.assertIn("M2-4", self.cmd)
        self.assertEqual([t for _, t in p.made], ["METEOR-M2 4"] * 2)
        self.assertEqual([os.path.basename(a)[20:] for a, _ in p.made], ["METEOR-M2 4 daylight.png", "METEOR-M2 4 clouds over a map.png"])       # the best one last
        self.assertEqual(QImage(p.made[-1][0]).pixelColor(19, 9).red(), 255)                                       # going north: turned around
        self.assertEqual({r[0] for r in record.listing()}, {"Pictures"})
        self.assertEqual((p.message, p.note), ("", ""))

    def test_waits_for_the_satellite_and_stops_by_itself(self):
        from spectrumdeck import wxsat
        p = wxsat.Pass()
        p.start("METEOR-M2 3", 137.9e6, time.time() + 60, time.time() + 600)
        self.feed(p, 0.1)
        self.assertEqual(p.count, 0)
        self.assertIn("rises at", p.note)
        with self.satdump(made=()):
            p.rise = time.time()
            self.feed(p)
            p.set = time.time() - 6
            self.feed(p, 0.1)
            self.assertFalse(p.on)
            p.work.join(10)
        self.assertIn("too weak", p.message)
        p.start("METEOR-M2 3", 137.9e6)
        self.feed(p, 0.1)
        p.feed(np.zeros(48000, np.complex64), 145e6, 145.3e6, 2400000)          # another frequency: the end of it
        self.assertFalse(p.on)
        self.assertIn("only 0 s", p.message)


class SoundPictures(unittest.TestCase):
    def setUp(self):
        self.rng = np.random.default_rng(3)

    def run_it(self, x, block=2048):
        from spectrumdeck import sstv
        got = []
        r = sstv.Receiver(got.append)
        x = np.concatenate([x, np.zeros(48000)])
        for i in range(0, len(x) - block + 1, block):
            r.feed(x[i:i + block])
        r.reset()
        return got

    def test_every_format(self):
        from spectrumdeck import sstv
        for m in sstv.MODES:
            if m.line * m.height / m.rows > 130:
                continue
            im = sstv_scene(m.width, m.height)
            x = sstv_sound(sstv_tones(m, im), ppm=300) * 0.5                    # a sender's clock is never quite right
            got = self.run_it(np.concatenate([self.rng.normal(0, 0.02, 30000), x + self.rng.normal(0, 0.05, len(x))]))
            self.assertEqual([(p.mode.name, p.rows, p.whole) for p in got], [(m.name, m.height, True)])
            self.assertLess(np.abs(got[0].image().astype(float) - im).mean(), 11, m.name)

    def test_begins_in_the_middle(self):
        from spectrumdeck import sstv
        for m, cut in ((sstv.MODES[0], 1212345), (sstv.BY_VIS[95], 48000 * 50 + 77)):
            im = sstv_scene(m.width, m.height)
            x = sstv_sound(sstv_tones(m, im))[cut:]
            p, = self.run_it(x + self.rng.normal(0, 0.2, len(x)))
            self.assertEqual((p.mode.name, p.whole), (m.name, False))
            a = p.image().astype(float)[4:-4]
            miss = min(np.abs(a - im[k:k + len(a)]).mean() for k in range(m.height - len(a)))      # also the colours are the right way round
            self.assertLess(miss, 32, m.name)

    def test_mistuned_sideband(self):
        from spectrumdeck import sstv
        m = sstv.BY_VIS[44]
        im = sstv_scene(m.width, m.height)
        p, = self.run_it(sstv_sound(sstv_tones(m, im), off=80))
        self.assertAlmostEqual(p.off, 80, delta=8)
        self.assertLess(np.abs(p.image().astype(float) - im).mean(), 11)

    def test_nothing_in_noise_tones_and_morse(self):
        n = np.arange(48000 * 60)
        for x in (self.rng.normal(size=len(n)), np.sin(2 * np.pi * 1200 * n / 48000), np.sin(2 * np.pi * 1200 * n / 48000) * (n // 5760 % 2),
                  np.sin(2 * np.pi * 1900 * n / 48000)):
            self.assertEqual(self.run_it(x), [])

    def test_follows_a_satellite(self):
        """The whole way from the SDR: the station rises 10 kHz too high and sets 10 kHz too low, and its picture still comes in."""
        from spectrumdeck import sstv
        from spectrumdeck.dsp import Demod
        from spectrumdeck.sdr import Engine
        m = sstv.MODES[0]
        im = sstv_scene(m.width, m.height)
        x = sstv_sound(sstv_tones(m, im), rate=240000)
        fs, n = 1200000, 16384 * 6
        e, got = Engine(), []
        e.pictures.done = got.append
        e.tune(437.55e6, "FM")
        e.lo = 437.4e6
        e.track(0)
        demod = Demod(fs, e.freq - e.lo, "FM", 16e3, 50)
        x = np.repeat(x, 5)
        hz = 3000 * x + np.linspace(10e3, -10e3, len(x)) + 150e3
        turns, seen = 0.0, []
        for k in range(0, len(x) - n, n):
            ph = turns + np.cumsum(hz[k:k + n]) / fs
            turns = ph[-1] % 1
            iq = (0.1 * np.exp(2j * np.pi * ph) + self.rng.normal(0, 0.05, n) + 1j * self.rng.normal(0, 0.05, n)).astype(np.complex64)
            mid = 150e3 + np.mean(hz[k:k + n]) - 150e3 - 0

            def look(d, mid=mid):                       # how strong it is in a channel d away
                return 15.0 if abs(mid - 150e3 - d) < 6e3 else 0.0
            e._drift(demod, e.freq, look(e.shift), look)
            audio, info = demod(iq)
            if look(e.shift) > 8:
                e._shift(demod, e.freq, e.shift + 0.1 * info["ferr"])
            e._picture(info["flat"] / 5000, e.freq, "FM", None)
            seen.append(e.shift)
        e.pictures.reset()
        self.assertGreater(max(seen), 8e3)
        self.assertLess(min(seen), -8e3)
        p, = got
        self.assertGreater(p.quality, 0.9)
        k = m.height - p.rows if not p.whole else 0
        self.assertLess(np.abs(p.image().astype(float)[8:200] - im[k + 8:k + 200]).mean(), 30)


class Sky(unittest.TestCase):
    """The sun, the weather and the estimate for shortwave."""
    SYDNEY = -33.87, 151.21

    def test_reads_what_the_servers_send_and_leaves_out_what_is_odd(self):
        from spectrumdeck import space
        days = b":Product: x\n# comment\n2026 12 24   151    98  700  1  -999  C1.0  5  2  0  1 0 0 0\n2026 12 25   148   112  700  1  -999  C1.0  4  1  1  1 0 0 0\nrubbish\n"
        kp = json.dumps([{"time_tag": "2026-12-25T00:00:00", "kp": 2.33, "observed": "observed"}, {"time_tag": "2099-01-01T00:00:00", "kp": 5, "observed": "predicted"}, {"time_tag": None}])
        got = space.read_sun({"days": days, "kp": kp.encode(), "wind": b'[{"proton_speed": 412}]', "xray": b'[{"current_class": "M2.5"}]'})
        self.assertEqual((got["flux"], got["spots"], got["kp_now"], got["wind"], got["flare"]), (148, 112, 2.33, 412.0, "M2.5"))
        self.assertEqual(got["days"][-1], ("2026-12-25", 148, 112, 4, 1, 1))
        self.assertEqual([k[2] for k in got["kp"]], [False, True])
        self.assertEqual(space.read_sun({"days": b"", "kp": b"<html>", "wind": None, "xray": b"[]"}).get("flux"), None)
        self.assertAlmostEqual(space.flare("M2.5"), 2.5e-5)
        self.assertEqual(space.flare("?"), 0.0)

    def weather(self, **more):
        w = dict(at=0, temp=20, damp=50, press=1012, rain=0, code=1, cloud=20, wind=10, gust=15, way="N", day=True, words="Clear", lid=-1.0, trend=0, storm=False, storm_soon=False)
        return {**w, **more}

    def test_weather_says_what_it_is_good_for(self):
        from spectrumdeck import space
        names = lambda w, sun=None: [[a for a, _ in side] for side in space.verdict(w, sun)]
        good, bad = names(self.weather(lid=2.0))
        self.assertIn("LoRa and planes at a distance", good)
        good, bad = names(self.weather(storm=True, code=95, rain=6))
        self.assertIn("Any antenna outside", bad)
        self.assertNotIn("Shortwave and AM radio", good)
        self.assertIn("The uConsole outside", bad)
        self.assertIn("The uConsole in the sun", names(self.weather(temp=38))[1])
        self.assertIn("Shortwave over long distances", names(self.weather(), {"kp_now": 6})[1])
        for w in (self.weather(), self.weather(storm=True), self.weather(rain=5, gust=60)):
            for side in space.verdict(w):
                self.assertTrue(all(a and b for a, b in side))
                self.assertEqual(len({a for a, _ in side}), len(side))              # nothing twice

    def test_weather_for_one_channel(self):
        from spectrumdeck import space
        how = lambda mhz, sat=False, sun=None, **k: space.for_channel(self.weather(**k), mhz, sat, sun)[1]
        self.assertEqual((how(104.3), how(104.3, lid=2.0), how(120.5, press=1025), how(477, lid=0.5, press=1010)), (0, 1, 1, 0))
        self.assertEqual((how(7.1), how(7.1, storm_soon=True), how(7.1, sun={"kp_now": 6}), how(104.3, sun={"kp_now": 6})), (1, -1, -1, 0))
        self.assertEqual((how(137.9, True), how(137.9, True, rain=3), how(137.9, True, gust=60), how(137.9, True, storm=True)), (1, 0, 0, -1))
        self.assertEqual((how(2400, rain=5), how(477, rain=5)), (-1, 0))

    def test_the_nearest_city_is_all_that_is_asked_for(self):
        from spectrumdeck import space
        self.assertEqual(space.nearest((-33.9, 151.0))[0], "Sydney")
        asked = []

        def load(name, url, *a, **k):
            asked.append(url)
            raise OSError("no internet")
        w = space.Watch(load)
        self.assertTrue(w.want(space.nearest((-33.9123, 151.0456))))
        for _ in range(200):
            if not w.busy:
                break
            time.sleep(0.01)
        self.assertFalse(w.want(space.city("Sydney")))                              # not again straight away
        self.assertTrue(asked and w.wrong)
        self.assertFalse([u for u in asked if "33.91" in u or "151.04" in u])

    def test_shortwave_follows_the_sun(self):
        import calendar

        from spectrumdeck import space
        noon, night = (calendar.timegm((2026, 12, 27, h, 0, 0)) for h in (2, 14))
        self.assertGreater(space.sun_height(*self.SYDNEY, noon), 70)
        self.assertLess(space.sun_height(*self.SYDNEY, night), -20)
        near = (-28.0, 151.0)
        self.assertEqual(space.open_band(3.6, self.SYDNEY, near, noon, 148), 0)       # soaked up by day
        self.assertEqual(space.open_band(3.6, self.SYDNEY, near, night, 148), 2)
        self.assertGreater(space.open_band(21.2, self.SYDNEY, space.TOWARDS["Asia"], noon, 148), 0)
        self.assertEqual(space.open_band(21.2, self.SYDNEY, space.TOWARDS["Asia"], night, 148), 0)
        self.assertLessEqual(space.highest(*self.SYDNEY, noon, 70, 3000), space.highest(*self.SYDNEY, noon, 200, 3000))
        self.assertGreater(space.lowest(*self.SYDNEY, noon, 1e-4), space.lowest(*self.SYDNEY, noon))      # a strong flare


class AlertTest(unittest.TestCase):
    def setUp(self):
        from spectrumdeck import alerts, space
        self.dir = tempfile.mkdtemp()
        src = lambda *rows: mock.Mock(running=True, items=lambda: list(rows))
        self.win = mock.Mock(settings={}, sig=mock.Mock(adsb=src({"id": "7C0000", "call": "DEMO12 "}), ais=src()))
        self.win.sig.place = lambda: (-33.87, 151.21)
        self.watch = mock.Mock(sun={}, air=None, place=None)
        self.a = alerts.Alerts(self.win, self.watch, alerts.Log(self.dir), lambda *a, **k: [])
        self.alerts, self.space = alerts, space

    def tearDown(self):
        shutil.rmtree(self.dir)

    def test_the_log_survives_a_restart(self):
        log = self.a.log
        for i in range(3):
            log.add("sun", f"Alert {i}", 1000 + i)
        with open(log.path, "a") as f:
            f.write("half a li")
        self.assertEqual([r[2] for r in self.alerts.Log(self.dir).rows], ["Alert 0", "Alert 1", "Alert 2"])
        with mock.patch.object(self.alerts, "KEEP", 5):
            for i in range(30):
                log.add("sun", str(i))
        self.assertLess(sum(1 for _ in open(log.path)), 550)
        log.clear()
        self.assertEqual(len(self.alerts.Log(self.dir).rows), 0)

    def test_a_pass_is_told_once_and_in_time(self):
        a, t = self.a, 1e9
        a.until = t + 1e6
        a.passes = [{"id": next(iter(a.SENDERS)), "name": "DEMO SAT", "rise": t + 900, "high": 50.0}, {"id": next(iter(a.SENDERS)), "name": "LOW", "rise": t + 300, "high": 12.0}]
        self.assertEqual(a.passing(t), [])
        got = a.passing(t + 400)
        self.assertEqual(len(got), 1)
        self.assertIn("DEMO SAT", got[0][1])
        self.assertEqual(a.passing(t + 415), [])
        a.put("passes", 0)
        a.told.clear()
        self.assertEqual(a.passing(t + 400), [])

    def test_planes_you_chose(self):
        a = self.a
        self.win.settings["look_out"] = "demo12, OTHER"
        self.assertEqual(a.craft(1e9), [])                                          # off until you want it
        a.put("craft", 1)
        self.assertEqual([x[2] for x in a.craft(1e9)], ["ADS-B"])
        self.assertEqual(a.craft(1e9 + 60), [])

    def test_a_favourite_has_to_stay_and_then_go_quiet(self):
        a, loud, quiet = self.a, {(120.5e6, "Tower"): 20.0}, {(120.5e6, "Tower"): 0.0}
        n = lambda lev, t, tuned=0: len(a.favourites(lev, 6, tuned, t))
        self.assertEqual([n(loud, 1000 + i) for i in range(6)], [0, 0, 1, 0, 0, 0])
        n(quiet, 1010)
        self.assertEqual([n(loud, 1011 + i) for i in range(5)], [0] * 5)            # not again within five minutes
        n(quiet, 1500)
        self.assertEqual([n(loud, 1501 + i, 120.5e6) for i in range(5)], [0] * 5)   # you are listening to it

    def test_sun_and_storm(self):
        a, w = self.a, self.watch
        w.sun = {"kp_now": 6.0, "flare": "X1.0"}
        w.place, w.air = self.space.city("Sydney"), Sky.weather(None, storm_soon=True)
        got = a.sky(1e9)
        self.assertEqual([k for k, *_ in got], ["sun", "sun", "storm"])
        self.assertEqual(a.sky(1e9 + 60), [])
        self.assertEqual(w.want.call_args[0][0][0], "Sydney")
        w.place = self.space.city("London")                                         # you are looking at London: its storms are not yours
        a.told.clear()
        self.assertNotIn("storm", [k for k, *_ in a.sky(1e9)])


class BackupTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.lists, self.to = os.path.join(self.d, "channels"), os.path.join(self.d, "out")
        os.makedirs(self.lists)
        for p in (mock.patch.object(record, "HOME", os.path.join(self.d, "files")), mock.patch("shutil.disk_usage", lambda p: mock.Mock(free=1e12))):
            p.start()
            self.addCleanup(p.stop)
        with open(os.path.join(self.lists, "10 Test.csv"), "w") as f:
            f.write("one")
        self.h = history.History(self.d)

    def tearDown(self):
        self.h.close()
        shutil.rmtree(self.d)

    def test_there_and_back(self):
        from spectrumdeck import backup
        self.h.set_comment("Main", "100.0000", "A station", "My comment")
        self.h.q.join()
        os.makedirs(record.folder("Pictures"), exist_ok=True)
        pic = os.path.join(record.folder("Pictures"), "a.png")
        open(pic, "wb").write(b"x")
        path = backup.make(self.lists, {"volume": 0.3}, self.h.path, self.to, ("history", "pictures"))
        (p, _, size, what, auto), = backup.listing(self.to)
        self.assertEqual((p, auto), (path, False))
        self.assertIn("pictures", what)
        os.remove(pic)
        open(os.path.join(self.lists, "10 Test.csv"), "w").write("two")
        self.h.set_comment("Main", "100.0000", "A station", "")
        self.h.q.join()
        self.assertEqual(backup.restore(path, self.lists, self.h), {"volume": 0.3})
        self.h.q.join()
        self.assertEqual(open(os.path.join(self.lists, "10 Test.csv")).read(), "one")
        self.assertTrue(os.path.exists(pic))
        self.assertIn("My comment", str(self.h.commented()))
        self.assertEqual([n for n in os.listdir(self.to) if n.startswith(".")], [])       # nothing half made is left

    def test_only_its_own_backups_go(self):
        from spectrumdeck import backup
        mine = backup.make(self.lists, {}, self.h.path, self.to)
        auto = [backup.make(self.lists, {}, self.h.path, self.to, (), True) for _ in range(4)]
        for i, p in enumerate(auto):
            os.utime(p, (1e9 + i, 1e9 + i))
        self.assertEqual(backup.tidy(self.to, 0), [])
        self.assertEqual(set(backup.tidy(self.to, 2)), set(auto[:2]))
        self.assertTrue(os.path.exists(mine))
        other = os.path.join(self.to, "other.zip")
        zipfile.ZipFile(other, "w").close()
        with self.assertRaises(ValueError):
            backup.restore(other, self.lists, self.h)

    def test_when_it_is_due(self):
        from spectrumdeck import backup
        self.assertFalse(backup.due({}, 1e9))
        self.assertTrue(backup.due({"backup_every": 86400}, 1e9))
        self.assertFalse(backup.due({"backup_every": 86400, "backup_last": 1e9 - 3600}, 1e9))


class SystemTest(unittest.TestCase):
    POWER = dict(cpu=50.0, board=33.0, volts=3.9, amps=-1.5, percent=70)

    def test_the_log_goes_on_in_the_same_file(self):
        from spectrumdeck import system
        d = tempfile.mkdtemp()
        now = lambda t: dict(t=1.7e9 + t, busy=50 + t, all=100 + 2 * t, own=10 + t / 2, total=8000.0, free=6000.0, mine=200.0, read=t * 0.5, write=None)
        try:
            with mock.patch.object(record, "HOME", d):
                for start in (0, 1000):                                             # the second one is after a restart
                    m = system.Meter()
                    m.logging = True
                    for t in range(start, start + 100, 5):
                        v = m.take(self.POWER, "internal", now(t))
                p, = os.listdir(record.folder("Logs"))
                rows = open(os.path.join(record.folder("Logs"), p)).read().splitlines()
        finally:
            shutil.rmtree(d)
        self.assertEqual((round(v["cpu"]), round(v["own"]), v["read"], v["write"], v["used"]), (50, 25, 0.5, None, 2000.0))
        self.assertEqual(rows[0], ",".join(system.COLUMNS))
        self.assertEqual(len(rows), 1 + 2 * 4)
        self.assertEqual(len({r.count(",") for r in rows}), 1)


class Themes(unittest.TestCase):
    def tearDown(self):
        from spectrumdeck import theme
        theme.use("Amber")
        theme.paint("")

    def test_every_theme_can_be_read(self):
        from spectrumdeck import theme

        def light(c):
            v = [int(c[i:i + 2], 16) / 255 for i in (1, 3, 5)]
            v = [x / 12.92 if x <= 0.03928 else ((x + 0.055) / 1.055) ** 2.4 for x in v]
            return 0.2126 * v[0] + 0.7152 * v[1] + 0.0722 * v[2] + 0.05
        for name in theme.THEMES:
            theme.use(name)
            for back in (theme.BG, theme.PANEL):
                for front, least in ((theme.TEXT, 7), (theme.DIM, 4.5), (theme.AMBER, 3)):
                    a, b = light(front), light(back)
                    self.assertGreater(max(a, b) / min(a, b), least, (name, front, back))
        theme.use("nonsense")
        self.assertIn(theme.NAME, theme.THEMES)

    def test_waterfall_colours_change_in_place(self):
        from spectrumdeck import theme, ui
        seen = set()
        for name in theme.MAPS:
            theme.paint(name)
            self.assertIs(ui.CMAP, theme.CMAP)
            seen.add(int(ui.CMAP[180]))
        self.assertEqual(len(seen), len(theme.MAPS))

    def test_the_signal_pictures_stay_as_drawn(self):
        """They once pointed at memory that was already given back, and turned into noise."""
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PyQt6.QtWidgets import QApplication
        from spectrumdeck import learn
        self.app = QApplication.instance() or QApplication(["x"])
        make, w, h = learn.sample.__wrapped__, 119, 173
        drawn = [make(k, w, h, 0) for k in ("WFM", "AM", "SSB", "CW", "Data", "LoRa")]
        junk = [bytes([k]) * (w * h * 4) for k in range(40)]         # takes any memory that is free
        first = [d.toImage().copy() for d in drawn]
        self.assertTrue(all(a != b for i, a in enumerate(first) for b in first[:i]))
        self.assertTrue(all(make(k, w, h, 0).toImage().copy() == a for k, a in zip(("WFM", "AM", "SSB", "CW", "Data", "LoRa"), first)))
        self.assertEqual(len(junk), 40)


class Window(unittest.TestCase):
    """The channel list with an SDR that can't reach all of it. No SDR is needed."""
    def setUp(self):
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PyQt6.QtWidgets import QApplication
        from spectrumdeck.sdr import Engine
        from spectrumdeck.ui import MainWindow
        self.app, self.dir, self.was = QApplication.instance() or QApplication(["x"]), tempfile.mkdtemp(), list(ch.RANGE)
        with open(os.path.join(self.dir, "10 Test.csv"), "w") as f:
            f.write("Frequency (MHz),Name,Demod\n0.531,Gippsland,AM\n0.621,National,AM\n0.203,Beacon A,AM\n0.218,Beacon B,AM\n0.774,Melbourne,AM\n")
        ch.RANGE[:] = [500e3, 1766e6]
        self.w = MainWindow(Engine(), self.dir, {"gps_port": "/dev/none", "alerts": {"iss": 0, "passes": 0, "sun": 0, "storm": 0}, "dim": False})
        self.w.reload()
        self.w.go(0)

    def tearDown(self):
        from PyQt6.QtCore import QTimer
        self.w.sig.close_page()
        for t in self.w.findChildren(QTimer):                   # an old window must not go on during the next test
            t.stop()
        self.w.sig.map.stop()                                   # as closing the window does: its thread must not outlive the map
        ch.RANGE[:] = self.was
        shutil.rmtree(self.dir)

    def open_box(self, page, part=None):
        from spectrumdeck.setup import SetupBox
        b = self.w.setup = SetupBox(self.w, page, part)
        b.show()
        self.app.processEvents()
        self.addCleanup(lambda: (b.close(), setattr(self.w, "setup", None)))
        return b

    def test_every_page_of_setup(self):
        """Each page opens, its buttons have their own keys, are one size, and no word touches its key. The letters that switch pages are free."""
        from spectrumdeck import setup
        w = self.w
        w.resize(1280, 658)
        w.show()
        with mock.patch.object(w.watch_sky, "want", lambda *a, **k: False), mock.patch.object(devices, "choices", lambda: []):
            b = self.open_box("General")
            pages = [(n, None) for n in setup.PAGES]
            pages += [("Propagation", p) for p in setup.learn.PROPAGATION] + [("Radio guide", p) for p in setup.learn.GUIDE] + [("Lists", "Edit")]
            for name, part in pages:
                b.show_page(name, part)
                self.app.processEvents()
                page = b.now.now if isinstance(b.now, setup.Tabs) else b.now
                keys = [x.key() for x in page.row]
                self.assertTrue(all(keys), (name, part, [x.text() for x in page.row]))
                self.assertEqual(len(keys), len(set(keys)), (name, part, keys))
                self.assertFalse(set(keys) & set("OLC?1234"), (name, part, keys))
                self.assertIn("Esc", keys)
                self.assertEqual(len({(x.width(), x.maximumWidth()) for x in page.row}), 1, (name, part, [x.width() for x in page.row]))
                for x in page.row:
                    self.assertLessEqual(x.need(x.text()), x.width(), (name, part, x.text()))
                b.grab()
            self.assertLessEqual(b.minimumSizeHint().height(), 658)
            self.assertLessEqual(b.minimumSizeHint().width(), 1280)
        w.hide()

    def test_the_thank_you_link(self):
        """K opens the Ko-fi page, the same one as the README and GitHub's Sponsor button."""
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest
        from spectrumdeck import setup
        self.w.show()
        b = self.open_box("Links and About")
        b.activateWindow()
        QTest.qWaitForWindowActive(b)
        with mock.patch.object(setup, "start", return_value=True) as start:
            QTest.keyClick(b.now.t, Qt.Key.Key_K)
        start.assert_called_once_with("xdg-open", setup.COFFEE)
        top = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
        with open(os.path.join(top, "README.md"), encoding="utf-8") as f:
            self.assertIn(f"]({setup.COFFEE})", f.read())
        with open(os.path.join(top, ".github", "FUNDING.yml"), encoding="utf-8") as f:
            self.assertEqual(f.read().split(), ["ko_fi:", setup.COFFEE.rsplit("/", 1)[1]])
        self.w.hide()

    def test_shift_letters_open_setup(self):
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest
        from spectrumdeck import setup
        w, K, shift = self.w, Qt.Key, Qt.KeyboardModifier.ShiftModifier
        self.assertEqual(len(set(setup.SHIFTED.values())), len(setup.SHIFTED))
        w.show()
        w.activateWindow()
        w.setFocus()
        with mock.patch.object(w, "open_setup") as box:
            for at in (0, 1):
                w.pages.setCurrentIndex(at)
                for letter, page in setup.SHIFTED.items():
                    QTest.keyClick(w, K(ord(letter)), shift)
                    self.assertEqual(box.call_args[0][0], page)
                QTest.keyClick(w, K.Key_S, shift)
                self.assertIsNone(box.call_args[0][0])
            w.pages.setCurrentIndex(0)
            n = box.call_count
            w.search.setFocus()
            QTest.keyClick(w.search, K.Key_P, shift)
            self.assertEqual((box.call_count, w.search.text()), (n, "p"))
            w.search.clear()
            w.setFocus()
            for key, want in ((K.Key_L, ("Lists", "Channels")), (K.Key_C, ("Files",)), (K.Key_O, ("SDR",)), (K.Key_Question, ("Keys",))):
                QTest.keyClick(w, key)
                self.assertEqual(box.call_args[0], want)
        w.hide()

    def test_keys_inside_setup(self):
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest
        K, shift = Qt.Key, Qt.KeyboardModifier.ShiftModifier
        with mock.patch.object(self.w.watch_sky, "want", lambda *a, **k: False), mock.patch.object(devices, "choices", lambda: []):
            b = self.open_box("General")
            QTest.keyClick(b.now, K.Key_P, shift)
            self.assertEqual(b.side.now, "Propagation")
            QTest.keyClick(b.now.now, K.Key_3)
            self.assertIs(b.now.now, b.now.made["Bands"] if hasattr(b.now, "made") else b.now.now)
            QTest.keyClick(b.now.now, K.Key_C)
            self.assertEqual(b.side.now, "Files")
            QTest.keyClick(b.now, K.Key_Escape)
            self.assertFalse(b.isVisible())

    def test_arrows_go_through_the_pages_of_setup(self):
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest
        from spectrumdeck import setup
        K, w = Qt.Key, self.w
        w.show()
        press = lambda k: (QTest.keyClick(b.focusWidget(), k), self.app.processEvents())
        with mock.patch.object(w.watch_sky, "want", lambda *a, **k: False), mock.patch.object(devices, "choices", lambda: []):
            b = self.w.setup = setup.SetupBox(w, "SDR", None, False)            # as the Setup button opens it
            self.addCleanup(lambda: (b.close(), setattr(w, "setup", None)))
            b.show()
            b.activateWindow()
            QTest.qWaitForWindowActive(b)
            seen = []
            for _ in range(len(setup.PAGES) + 1):
                seen.append(b.side.now)
                self.assertIs(b.focusWidget(), b.side, b.side.now)
                press(K.Key_Down)
            self.assertEqual(seen, [*setup.PAGES, "Links and About"])           # every one, also those with a list, and it stops at the end
            press(K.Key_Up)
            self.assertEqual(b.side.now, "Keys")
            b.show_page("Lists", go_in=False)
            t = b.now.now.t
            press(K.Key_Right)                                                  # into the list
            self.assertIs(b.focusWidget(), t)
            r = t.currentRow()
            press(K.Key_Down)
            self.assertEqual((b.side.now, t.currentRow()), ("Lists", r + 1))
            press(K.Key_2)
            self.assertIs(b.focusWidget(), b.now.now.t)                         # still in the list, now that of Edit
            press(K.Key_Left)
            self.assertIs(b.focusWidget(), b.side)
            press(K.Key_Down)
            self.assertEqual(b.side.now, "Files")
            b.show_page("Logbook")                                              # by its key: straight into the list
            self.assertIs(b.focusWidget(), b.now.tables[0])
            b.show_page("Radio guide", "Signal types")
            press(K.Key_Down)
            self.assertEqual((b.side.now, b.now.now.at), ("Radio guide", 1))
            press(K.Key_Left)
            press(K.Key_Up)
            self.assertEqual(b.side.now, "Antennas")
            b.show_page("Keys")
            press(K.Key_Down)
            self.assertEqual(b.side.now, "Keys")                                # it scrolls
            press(K.Key_Left)
            self.assertIs(b.focusWidget(), b.side)
            b.show_page("General")                                              # nothing to go through
            press(K.Key_Right)
            press(K.Key_Down)
            self.assertEqual(b.side.now, "System")
            b.show_page("Files")
            b.now.find.setFocus()
            b.now.find.setText("ab")
            press(K.Key_Left)
            self.assertIs(b.focusWidget(), b.now.find)                          # a line of text keeps its own arrows
        w.hide()

    def test_best_antenna_beside_the_channel(self):
        """The line on Main agrees with the Antennas page."""
        from spectrumdeck import learn
        for mhz, space, want in ((104.3, False, "Whip 68 cm, upright"), (1090, False, "Whip 6.5 cm, upright"), (437.55, True, "Whip 16 cm, sideways"),
                                 (137.9, True, "Flat V, 2 x 52 cm"), (9.6, False, "Long wire, 10 m +"), (0.774, False, "Long wire, 10 m +")):
            self.assertEqual(learn.best_antenna(mhz, space), want)
        for name, mhz, _, kind, *_ in learn.ANTENNAS:
            words = learn.best_antenna(mhz)
            self.assertTrue(words.startswith({"whip": "Whip", "vee": "Flat V", "wire": "Long wire"}[kind]), name)
            self.assertTrue(kind == "wire" or learn.quarter(mhz) in words, name)
        w = self.w
        w.tune_free(437.55e6, "FM")
        self.assertEqual(dict(w.channel_facts()[1])["Best antenna"][0], "Whip 16 cm, sideways")
        w.tune_free(9.6e6, "AM")
        self.assertEqual(dict(w.channel_facts()[1])["Best antenna"][0], "Long wire, 10 m +")

    def test_the_automatic_line_stays_still(self):
        """The screen is refreshed more often than the radio has news. The words must not come and go with that."""
        w = self.w
        w.resize(1280, 658)
        w.show()
        w.engine.radio_on = True
        w.tune_free(104.3e6, "WFM")
        fr = {"floor": -65.0, "open": False}
        w.show_autos(fr, "")
        first = w.info_l.text()
        self.assertIn("Noise", first)
        for x in (None, fr, None, None, fr):
            w.show_autos(x, "")
            self.assertEqual(w.info_l.text(), first)
        w.autos = 0, *w.autos[1:]                                   # a second later, without news
        w.show_autos(None, "")
        self.assertEqual(w.info_l.text(), first)
        w.hide()

    def test_the_tuned_channel_keeps_its_name(self):
        """Its neighbours on the spectrum give way, also those to the left of it."""
        from spectrumdeck.hints import Hint
        w = self.w
        w.resize(1280, 658)
        w.show()
        near = [Hint(123.2e6, "NEIGHBOUR ONE", "AM", first=True), Hint(123.3e6, "YOUR NEIGHBOUR", "AM", first=True), Hint(123.45e6, "AIR-AIR", "AM"), Hint(123.5e6, "NEIGHBOUR TWO", "AM", first=True)]
        for on in near:
            w.tune_free(on.freq, "AM")
            w.yours, w.view.lo, w.view.fs, w.view.freq = near, 123.43e6, 2400000, on.freq
            w.plot.grab()
            shown = [h.name for _, h in w.plot.spots if h in near]
            self.assertIn(on.name, shown)
            boxes = [r for r, h in w.plot.spots if h in near]
            self.assertFalse(any(a.intersects(b) for i, a in enumerate(boxes) for b in boxes[:i]), shown)
        w.tune_free(123.45e6, "AM")
        with mock.patch.object(w, "chan", lambda: ch.Channel("PICKED", 123.45e6, "AM")):      # the frequency has another name in another list
            for w.yours in (near, []):                                            # or is in none that the names come from
                w.view.lo, w.view.fs, w.view.freq = 123.43e6, 2400000, 123.45e6
                w.plot.grab()
                shown = [h.name for _, h in w.plot.spots]
                self.assertIn("PICKED", shown)
                self.assertNotIn("AIR-AIR", shown)
        w.hide()

    def test_weather_beside_the_channel(self):
        from spectrumdeck import space, theme
        w = self.w
        words = lambda: dict(w.channel_facts()[1])["Weather now"]
        air = dict(at=time.time(), temp=20, damp=50, press=1012, rain=0, code=1, cloud=20, wind=10, gust=15, way="N", day=True, words="Clear", lid=2.0, trend=0, storm=False, storm_soon=False)
        w.tune_free(104.3e6, "WFM")
        w.sig.place = lambda *a: None
        self.assertEqual(words()[0], "Needs your position")
        w.sig.place = lambda *a: (-33.9, 151.0)
        self.assertEqual(words()[0], "Not known")
        w.watch_sky.place, w.watch_sky.air = space.city("Sydney"), air
        self.assertEqual(words(), ("Good, reaches further", theme.GREEN))
        self.assertEqual([k for k, _ in w.channel_facts()[1]][:2], ["Weather now", "Best antenna"])
        w.watch_sky.place = space.city("Lisbon")                    # a page looks at another city: that isn't the weather here
        self.assertEqual(words()[0], "Not known")
        w.watch_sky.place = space.city("Sydney")
        air["at"] -= 4 * 3600
        self.assertEqual(words()[0], "Not known")
        w.settings["alerts"] = dict.fromkeys(("sun", "far", "storm"), 0)
        with mock.patch.object(w.watch_sky, "want") as want:        # Main asks for the nearest city's, also with the alerts off
            w.go_tab(None)
            w.alerts.sky(time.time())
            want.assert_called_once_with(space.city("Sydney"))

    def test_another_place_and_back(self):
        from spectrumdeck import space
        w = self.w
        w.sig.place = lambda *a: (-33.87, 151.21)
        w.watch_sky.sun = dict(days=[], flux=140, kp=[], kp_now=2, at=time.time())
        with mock.patch.object(w.watch_sky, "want", return_value=False) as want:
            p = self.open_box("Propagation", "Weather").now.now
            self.assertEqual(want.call_args[0][0][0], "Sydney")
            p.region.setCurrentText("Europe")
            p.pick_region()
            self.assertEqual((want.call_args[0][0][0], p.city.currentText()), ("London", "London"))
            p.city.setCurrentText("Lisbon")
            p.pick_city()
            self.assertEqual(want.call_args[0][0][0], "Lisbon")
            self.assertEqual(w.elsewhere, space.city("Lisbon"))
            p.home()
            self.assertEqual((want.call_args[0][0][0], w.elsewhere, p.region.currentIndex()), ("Sydney", None, 0))
            w.settings["hide_place"] = True
            p.look()
            p.shown = None
            p.look()
            self.assertNotIn("Sydney", p.city.currentText())

    def test_a_channel_with_its_own_squelch_and_width(self):
        w = self.w
        w.set_sql(9)
        a, b = w.chans[w.order[0]], w.chans[w.order[1]]
        w.set_own(a.freq, sql=20, bw=5000)
        w.go(w.order[1])
        self.assertEqual(w.sql, 9)
        w.go(w.order[0])
        self.assertEqual((w.sql, w.lent), (20, 9))
        w.go(w.order[1])
        self.assertEqual((w.sql, w.lent), (9, None))                                # Main's own again
        w.go(w.order[0])
        w.set_sql(12)                                                               # you turned it yourself: it stays
        w.go(w.order[1])
        self.assertEqual(w.sql, 12)
        w.set_own(a.freq)
        self.assertEqual(w.own(a.freq), {})
        w.set_own(b.freq, skip=True)
        w.reload()
        self.assertTrue(next(c for c in w.chans if c.freq == b.freq).skip)

    def test_an_alert_shows_and_goes(self):
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest
        w = self.w
        w.show()
        with mock.patch.object(w.alerts.log, "add") as add, mock.patch.object(w, "beep") as beep:
            w.settings["alert_stay"] = 10
            w.alert("sun", "A magnetic storm", "Propagation")
            self.assertTrue(w.note_bar.isVisible())
            add.assert_called_once_with("sun", "A magnetic storm")
            beep.assert_not_called()
            w.note_until = time.time() - 1
            w.tick()
            self.assertFalse(w.note_bar.isVisible())
            w.settings.update(alert_stay=0, alert_beep=True)
            w.engine.volume, w.engine.muted = 0.5, False
            w.alert("sun", "Again", "Propagation")
            w.tick()
            self.assertTrue(w.note_bar.isVisible())                                 # until you click
            with mock.patch.object(w, "open_setup") as box:
                QTest.mouseClick(w.note_text, Qt.MouseButton.LeftButton)
                box.assert_called_once_with("Propagation", "Now")
            self.assertFalse(w.note_bar.isVisible())
        w.hide()

    def test_favourites_are_measured_only_when_wanted(self):
        w = self.w
        w.lists[ch.FAVS] = [ch.Channel("Fav", 0.774e6, "AM")]
        w.watch_levels()
        self.assertEqual(len(w.engine.watch), len(w.chans))
        w.alerts.put("fav", 1)
        w.watch_levels()
        self.assertEqual(len(w.engine.watch), len(w.chans) + 1)
        n = len(w.chans)
        with mock.patch.object(w, "alert") as told, mock.patch.object(w.view, "range", lambda: (0.7e6, 0.8e6)):
            for _ in range(4):
                w.watch_favs({"near": {n: 30.0, 0: 30.0}, "freq": 0.531e6})
            told.assert_called_once()
        w.alerts.live.clear()
        with mock.patch.object(w, "alert") as told, mock.patch.object(w.view, "range", lambda: (0.9e6, 1.0e6)):
            for _ in range(4):
                w.watch_favs({"near": {n: 30.0}, "freq": 0.531e6})
            told.assert_not_called()                                                # outside the screen

    def test_dims_and_comes_back(self):
        from spectrumdeck import system
        w, light = self.w, {"a": 6}
        w.settings["dim"] = True
        with mock.patch.object(system, "screens", lambda: [(d, v, 9) for d, v in light.items()]), mock.patch.object(system, "light", light.__setitem__):
            w.rest()
            w.rest()
            self.assertEqual(light["a"], 6)
            w.touched = time.time() - 400
            w.rest()
            self.assertEqual(light["a"], 1)
            w.touched = time.time()
            w.rest()
            self.assertEqual((light["a"], w.dimmed), (6, []))
            w.touched = time.time() - 400
            w.rest()
            light["a"] = 4                                                          # you changed it with the keys: it stays
            w.touched = time.time()
            w.rest()
            self.assertEqual(light["a"], 4)

    def test_the_radio_rests_when_idle(self):
        w = self.w
        w.rest()
        w.settings["idle_off"] = 10
        w.engine.radio_on, w.active, w.inst.fr = True, 0.0, None
        with mock.patch.object(w, "toggle_power") as off:
            w.touched = time.time() - 300
            w.rest()
            off.assert_not_called()
            w.touched = time.time() - 700
            w.active = time.time() - 60                                             # there was a signal a minute ago
            w.rest()
            off.assert_not_called()
            w.active = 0.0
            w.engine.scan = object()
            w.rest()
            off.assert_not_called()
            w.engine.scan, w.active = None, 0.0
            w.rest()
            off.assert_called_once_with()

    def test_waterfall_speed(self):
        f = self.w.fall
        psd = np.zeros(64, np.float32)
        for how, want in (("slow", 2), ("normal", 6), ("fast", 12)):
            f.speed, f.sums = how, None
            f.rows.clear()
            for _ in range(6):
                f.take(psd, 1e6, 2.4e6, -90.0, (psd, psd))
            self.assertEqual(len(f.rows), want, how)

    def test_every_button_has_its_own_key_and_the_key_presses_it(self):
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest
        w, s, K = self.w, self.w.sig, Qt.Key
        taken = set("BFINQTUVXY")                                       # keys every tab uses itself (N, Q and X have buttons too)
        with mock.patch.object(s, "begin"), mock.patch.object(s, "halt"):
            w.pages.setCurrentIndex(1)
            for i in range(13):
                for flag in (False, True):
                    s.texting = s.stationing = flag
                    s.select(i)
                    for b in (s.b_next, s.b_skip, s.b_rec, s.b_hold):
                        b.setVisible(i == 7 or b is s.b_rec and i == 12)          # as begin() does
                    row = [b for b in s.foot if not b.isHidden()] + ([] if s.map.isHidden() else [b for b in s.map.bar[2:] if not b.isHidden()])
                    self.assertTrue(all(b.key() for b in row), (i, [b.text() for b in row]))
                    keys = [b.key() for b in row] + (["M", "D"] if i == 12 else [])
                    self.assertEqual(len(keys), len(set(keys)), (i, keys))
                    self.assertFalse((set(keys) - {"N", "Q", "X"} | {"C"}) & taken, (i, keys))
            s.texting = s.stationing = False
            s.select(10)
            for key, b in ((K.Key_E, s.b_orbits), (K.Key_H, s.b_hide), (K.Key_L, s.b_save), (K.Key_P, s.b_place), (K.Key_O, s.b_run), (K.Key_G, s.map.bar[4])):
                b.blockSignals(True)
                with mock.patch.object(b, "click") as hit:
                    QTest.keyClick(w, key)
                b.blockSignals(False)
                hit.assert_called_once_with()
            wide = s.map.scale
            QTest.keyClick(w, K.Key_PageUp)
            self.assertGreater(s.map.scale, wide)
        w.pages.setCurrentIndex(0)
        s.tab = 0

    def test_every_button_in_a_box_has_a_key(self):
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest
        from spectrumdeck import dialogs, mapview
        c = ch.Channel("Demo", 156.8e6)
        for make in (lambda: dialogs.ListsBox(self.w), lambda: dialogs.RecordingsBox(self.w), lambda: dialogs.HistoryBox(self.w), lambda: dialogs.TuneBox(self.w),
                     lambda: dialogs.ChannelBox(self.w, c, False), lambda: dialogs.CommentBox(self.w, "APRS", "VK3AAA", "VK3AAA"), lambda: mapview.MapsBox(self.w, self.w.sig.map)):
            b = make()
            keys = [x.key() for x in b.row]
            self.assertTrue(all(keys), [x.text() for x in b.row])
            self.assertEqual(len(keys), len(set(keys)), keys)
            b.close()
        b = dialogs.HistoryBox(self.w)
        with mock.patch.object(b, "save") as saved:
            b.show()
            b.activateWindow()
            QTest.qWaitForWindowActive(b)
            QTest.keyClick(b.tables[0], Qt.Key.Key_X)
            self.assertEqual(saved.call_count, 1)
            QTest.keyClick(b, Qt.Key.Key_Slash)
            QTest.keyClicks(b.find, "ea")
            self.assertEqual((b.find.text(), saved.call_count), ("ea", 1))       # typing is not a shortcut
        b.close()

    def test_digits_of_the_frequency(self):
        from PyQt6.QtCore import QPoint, Qt
        from PyQt6.QtTest import QTest
        w = self.w
        w.resize(1280, 658)
        w.show()

        def click(i, top):
            w.labels(None)
            self.app.processEvents()
            x = w.freq_l
            QTest.mouseClick(x, Qt.MouseButton.LeftButton, pos=QPoint(int((i + 0.5) * x.wide()), 5 if top else x.height() - 5))
            return w.engine.freq
        w.tune_free(104.3e6, "WFM")
        self.assertEqual([click(0, True), click(1, True), click(2, False), click(4, True), click(7, True)],
                         [204.3e6, 214.3e6, 213.3e6, 213.4e6, 213.4001e6])
        self.assertEqual(click(3, True), 213.4001e6)            # the point is not a digit
        self.assertEqual(w.engine.mode, "WFM")
        w.tune_free(99.9e6)
        self.assertEqual(click(3, True), 100e6)                 # it carries, like counting
        w.tune_free(1700e6)
        self.assertEqual(click(1, True), 1700e6)                # beyond the SDR's range nothing changes
        w.tune_free(104.3e6)
        w.entry = "15"
        self.assertEqual(click(0, True), 104.3e6)               # not while a frequency is being typed
        w.entry = ""
        w.tune_free(93.2e6)
        QTest.keyClick(w, Qt.Key.Key_K)                         # from gigahertz to hertz
        x = w.freq_l
        self.assertEqual((x.text(), w.settings["hertz"]), ("0.093.200.000", True))

        def at(i, top):
            self.app.processEvents()
            a, wide = x.cell(i)
            QTest.mouseClick(x, Qt.MouseButton.LeftButton, pos=QPoint(int(a + wide / 2), 5 if top else x.height() - 5))
            w.labels(None)
            return w.engine.freq
        self.assertEqual([at(12, True), at(8, False), at(4, True), at(2, True), at(1, True)],
                         [93200001, 93199001, 94199001, 194199001, 194199001])
        self.assertEqual(x.text(), "0.194.199.001")
        x.put(5.8e9)
        self.assertEqual((x.text(), x.worth(0)), ("5.800.000.000", 10 ** 9))
        self.assertGreaterEqual(x.width(), sum(x.cells()[-1]))
        self.assertGreater(w.name_l.width(), 200)               # still room for the name
        self.assertEqual(w.width(), 1280)
        w.entry = "15"
        w.labels(None)
        self.assertEqual((x.text(), at(1, True)), ("15_", 194199001))
        w.entry = ""
        QTest.mouseClick(x, Qt.MouseButton.RightButton)
        self.assertEqual((x.text(), w.settings["hertz"]), ("194.1990", False))
        w.hide()

    def test_favourites(self):
        from PyQt6.QtCore import QPoint, Qt
        from PyQt6.QtTest import QTest
        w = self.w
        w.resize(1280, 658)
        w.show()
        self.app.processEvents()

        def click(name, x):
            i = next(i for i, c in enumerate(w.chans) if c.name == name)
            r = w.list.visualItemRect(w.items[i])
            QTest.mouseClick(w.list.viewport(), Qt.MouseButton.LeftButton, pos=QPoint(r.left() + x, r.center().y()))
        w.open_favs()                                           # none yet: it stays where it is
        self.assertEqual((w.pick.currentText(), w.b_fav.isChecked()), ("Test", False))
        w.go(0)
        click("National", 18)
        click("Melbourne", 18)
        self.assertEqual(w.favs, {621000, 774000})
        self.assertEqual((w.chan().name, w.pick.currentText()), ("Gippsland", "Test"))        # a star doesn't tune
        click("National", 60)
        self.assertEqual(w.chan().name, "National")
        w.open_favs()
        self.assertEqual(([c.name for c in w.chans], w.b_fav.isChecked(), w.chan().name), (["National", "Melbourne"], True, "National"))
        w.open_favs()
        self.assertEqual((w.pick.currentText(), w.b_fav.isChecked()), ("Test", False))
        w.show_list("All lists")
        self.assertEqual(len(w.chans), 5)                       # no doubles
        w.tune_free(102.7e6, "WFM")
        with mock.patch("spectrumdeck.dialogs.QInputDialog.getText", return_value=("", False)):
            w.b_star.click()                                    # in no list, so it asks for a name. Cancelled
            self.assertNotIn(102700000, w.favs)
        with mock.patch("spectrumdeck.dialogs.QInputDialog.getText", return_value=("  My  station ", True)):
            w.b_star.click()
        c = w.lists[ch.FAVS][-1]
        self.assertEqual((c.name, c.mode, c.step, c.freq), ("My station", "WFM", 100e3, 102.7e6))
        w.labels(None)
        self.assertTrue(w.b_star.isChecked())
        w.b_star.click()                                        # taking it out needs no name
        self.assertNotIn(102700000, w.favs)
        with mock.patch("spectrumdeck.dialogs.QInputDialog.getText", return_value=("", True)):
            w.star()
        self.assertEqual(w.lists[ch.FAVS][-1].name, "102.7000")
        w.show_list(ch.FAVS)
        for name in ("National", "102.7000", "Melbourne"):
            click(name, 18)
        self.assertEqual((w.favs, w.pick.currentText()), (set(), "Test"))         # the last one gone, the list closes
        w.hide()

    def test_menus_for_mode_span_and_gain(self):
        w, e = self.w, self.w.engine

        def pick(m, start):
            a = next(a for a in m.actions() if a.text().startswith(start))
            a.trigger()

        def now(m):
            return [a.text().split("\t")[0] for a in m.actions() if a.isChecked()]
        w.tune_free(120.5e6, "AM")
        self.assertEqual(now(w.mode_menu()), ["AM"])
        khz = [float(a.text().split("\t")[1].split()[0]) * (1000 if " kHz" in a.text() else 1) for a in w.mode_menu().actions()]
        self.assertEqual(khz, sorted(khz, reverse=True))                # from the widest to the narrowest
        pick(w.mode_menu(), "USB")
        self.assertEqual((e.mode, e.freq), ("USB", 120.5e6))
        pick(w.span_menu(), "200 kHz")
        self.assertEqual((w.view.span, now(w.span_menu())), (200e3, ["200 kHz"]))
        was = e.fs
        self.assertEqual([a.text() for a in w.span_menu().actions()], ["2.4 MHz", "1.2 MHz", "500 kHz", "200 kHz", "50 kHz"])
        for text, fs in (("2.4 MHz", 2400000), ("1.2 MHz", 1200000), (f"{was / 1e6:g} MHz", was)):
            pick(w.span_menu(), text)
            self.assertEqual((w.view.span, e.fs, now(w.span_menu())), (None, fs, [text]))
        with mock.patch.object(e.dev, "rates", (2400000,)):             # a HackRF has one
            self.assertEqual(len(w.span_menu().actions()), 4)
        with mock.patch.object(e.dev, "gains", list(range(0, 500, 10))), mock.patch.object(e.dev, "hf", False):
            e.set_gain("auto")
            m = w.gain_menu()
            self.assertEqual(now(m), ["Auto"])
            self.assertLess(m.sizeHint().height(), 600)
            pick(m, "49 dB")
            self.assertEqual((e.gain_mode, e.gain, now(w.gain_menu())), ("manual", 490, ["49 dB"]))
            e.set_gain("manual", 20)                                    # a step the menu leaves out shows when it is the one in use
            self.assertEqual(now(w.gain_menu()), ["2 dB"])
            for name in ("mode", "span", "gain", "band"):
                if os.environ.get("HINT_PICTURE"):
                    m = getattr(w, name + "_menu")()
                    m.resize(m.sizeHint())
                    m.grab().save(os.environ["HINT_PICTURE"].replace("hint", "menu-" + name))
            pick(w.gain_menu(), "Auto")
            self.assertEqual(e.gain_mode, "auto")

    def test_every_mode_shows_on_the_meters(self):
        w, e = self.w, self.w.engine
        fr = dict(freq=14e6, psd=np.full(dsp.FFT_N, -90, np.float32), lo=14e6, fs=1200000, floor=-90.0, level=-60.0, snr=20.0, open=True, clip=0.0, adc=-30.0,
                  near={}, tone=None)
        for m in ch.MODES:
            d = dsp.Demod(1200000, 80000, m)
            audio, info = d(blocks(1200000, 0.1, lambda t: 0.05 * np.exp(2j * np.pi * 80020 * t))[0])
            info.pop("flat")
            w.tune_free(14.08e6, m)
            w.inst.feed({**fr, "audio": audio, **info})
            self.assertFalse(w.inst.grab().isNull(), m)

    def test_clicking_near_a_morse_signal_finds_it(self):
        p = self.w.plot
        v, was = p.view, (p.avg, p.floor)
        p.avg, p.floor = np.full(dsp.FFT_N, -90, np.float32), -90.0
        k = dsp.FFT_N // 2 + 700
        p.avg[k - 1:k + 2] = -60, -50, -60
        f = v.lo + 700 * v.fs / dsp.FFT_N
        self.assertAlmostEqual(p.strongest(f + 3000, 5000), f, delta=1)
        self.assertEqual(p.strongest(f + 90000, 5000), f + 90000)       # only noise there
        p.avg, p.floor = was

    def test_bandwidth(self):
        from PyQt6.QtCore import QPoint, Qt, QTimer
        from PyQt6.QtTest import QTest
        w, e, p = self.w, self.w.engine, self.w.plot
        w.go_tab(None)
        self.addCleanup(e.set_width, None)
        e.tune(145e6, "NFM", fresh=True)
        words = [a.text() for a in w.width_menu().actions()]
        self.assertEqual(words, ["By mode\t11 kHz for NFM", "Auto\tfits the signal", "16 kHz", "12.5 kHz", "8 kHz", "6 kHz"])

        def button():
            w.labels(None)
            return w.b_width.text()
        w.width_menu().actions()[2].trigger()
        self.assertEqual((e.bw, e.filter, button()), (16000, 16000, "BW 16k (,)"))
        w.tune_free(145.1e6)
        self.assertEqual(e.bw, 16000)                   # tuning by hand keeps it
        w.set_mode("AM")
        self.assertEqual((e.width, e.bw), (None, 8000))
        w.width_menu().actions()[1].trigger()
        self.assertEqual((e.width, e.fitting, button()), ("auto", True, "BW Auto (,)"))
        w.set_mode("NFM")
        self.assertEqual((e.width, e.fitting), ("auto", True))
        w.sig.point(145.175e6, "FM")
        self.assertEqual((e.filter, e.fitting), (ch.MODE_BW["FM"], False))      # a decoder has its own
        w.go(next(i for i in w.order if w.chans[i].receivable))
        self.assertEqual((e.width, e.fitting, e.bw), (None, False, ch.MODE_BW[e.mode]))         # another channel: by mode
        e.tune(e.lo + 1e5, "USB")
        w.view.span, p.bw = 50000, e.bw                 # close enough to take hold of an edge
        w.show()
        x0, x1 = p.edges()
        self.assertGreater(x1 - x0, 16)
        self.assertTrue(p.on_edge(x1) and not p.on_edge(x0))        # USB starts at the carrier
        to = p.x_of(w.view.freq + 2000)
        was = e.freq
        QTest.mousePress(p, Qt.MouseButton.LeftButton, pos=QPoint(round(x1), 60))
        QTest.mouseMove(p, QPoint(round(to), 60))
        self.assertAlmostEqual(p.pull, 2000, delta=100)
        p.grab()
        QTest.mouseRelease(p, Qt.MouseButton.LeftButton, pos=QPoint(round(to), 60))
        self.assertAlmostEqual(e.bw, 2000, delta=100)
        self.assertEqual((e.freq, p.pull), (was, None))             # it didn't tune
        seen = []

        def look():
            m = self.app.activePopupWidget()
            seen.append(m is not None and m.actions()[0].text())
            m and m.close()
        QTimer.singleShot(150, look)
        QTest.keyClick(w, Qt.Key.Key_Comma)
        self.assertEqual(seen, ["By mode\t2.8 kHz for USB"])
        self.assertIn(ch.width_words(e.bw), [a.text() for a in w.width_menu().actions() if a.isChecked()])
        w.set_width(2800)
        self.assertIsNone(e.width)
        w.view.span = None
        w.hide()

    def test_squelch_menu(self):
        w = self.w
        self.addCleanup(w.set_sql, w.sql)
        w.set_sql(9)
        self.assertEqual([a.text() for a in w.squelch_menu().actions() if a.isChecked()], ["9 dB"])
        next(a for a in w.squelch_menu().actions() if a.text().startswith("12")).trigger()
        self.assertEqual((w.engine.squelch.threshold, w.b_sql.text()), (12.0, "Squelch 12 (;)"))
        w.set_sql(-1)
        self.assertEqual((w.engine.squelch.threshold, w.b_sql.text()), (0.0, "Squelch off (;)"))
        w.set_sql(99)
        self.assertEqual(w.sql, 30)

    def test_banner_shows_what_the_station_says(self):
        w, e = self.w, self.w.engine
        w.go_tab(None)
        fr = dict(freq=104.3e6, psd=np.full(dsp.FFT_N, -90, np.float32), lo=e.lo, fs=e.fs, floor=-90.0, level=-60.0, snr=20.0, open=True, clip=0.0,
                  adc=-30.0, near={}, tone=None, dev=6e4, ferr=0.0, audio=np.zeros(2048))
        for said in ({"name": "DEMO FM", "text": "Now playing: " + "W" * 51, "type": "Pop music", "traffic": False, "pi": 1},
                     {"name": "", "text": "Only a text", "type": "", "traffic": True, "pi": None}, None):
            e.frames.clear()
            e.frames.append({**fr, "rds": said})
            w.tick()
            self.assertEqual(w.plot.rds, said)
            w.plot.rds = said
            self.assertEqual(w.plot.grab().toImage().pixelColor(1, 10).name() == "#ffb03a", said is not None)
        w.plot.rds = {"name": "X"}
        w.plot.reset()                                  # tuned away
        self.assertIsNone(w.plot.rds)

    def test_the_peak_trace_falls_as_fast_as_you_choose(self):
        from PyQt6.QtCore import QPoint, Qt, QTimer
        from PyQt6.QtTest import QTest
        w, p = self.w, self.w.plot
        self.addCleanup(w.settings.pop, "peaks", None)
        quiet = np.full(dsp.FFT_N, -90, np.float32)
        left = {}
        for key, start in (("normal", "Normal"), ("slow", "Slow"), ("hold", "Hold")):
            next(a for a in w.peak_menu().actions() if a.text().startswith(start)).trigger()
            self.assertEqual([a.text().split("\t")[0] for a in w.peak_menu().actions() if a.isChecked()], [start])
            p.reset()
            p.feed(quiet + 40, -90.0)
            for _ in range(234):                            # ten seconds of silence
                p.feed(quiet, -90.0)
            left[key] = float(p.peak[100])
        self.assertAlmostEqual(left["normal"], -78.1, delta=0.2)
        self.assertAlmostEqual(left["slow"], -57.0, delta=0.2)
        self.assertEqual(left["hold"], -50)
        w.settings["peaks"] = "nonsense"
        self.assertEqual(p.falls(), "normal")
        w.show()
        seen, was = [], (w.engine.freq, w.engine.mode)

        def look():
            m = self.app.activePopupWidget()
            seen.append(m is not None and m.actions()[0].text())
            m and m.close()
        QTimer.singleShot(150, look)
        QTest.keyClick(w, Qt.Key.Key_I)
        QTimer.singleShot(150, look)
        QTest.mouseClick(p, Qt.MouseButton.RightButton, pos=QPoint(200, 60))
        self.assertEqual((seen, (w.engine.freq, w.engine.mode)), (["Peak trace"] * 2, was))         # a right click doesn't tune
        w.hide()

    def test_buttons_open_their_menus(self):
        from PyQt6.QtCore import Qt, QTimer
        from PyQt6.QtTest import QTest
        w, e = self.w, self.w.engine
        w.show()
        w.tune_free(120.5e6, "AM")

        def enter(row):
            m = self.app.activePopupWidget()
            m.setActiveAction(m.actions()[row])
            QTest.keyClick(m, Qt.Key.Key_Return)
        for b, row, get, want in ((w.b_mode, 2, lambda: e.mode, "NFM"), (w.b_zoom, 2, lambda: w.view.span, 500e3), (w.b_zoom, 0, lambda: w.view.span, None)):
            b.setEnabled(True)
            QTimer.singleShot(100, lambda: enter(row))
            b.click()
            self.assertEqual(get(), want)
        w.hide()

    def test_world_tab(self):
        from PyQt6.QtCore import QPoint, Qt
        from PyQt6.QtTest import QTest
        w, K, e = self.w, Qt.Key, self.w.engine
        k = PretendKiwi()
        self.addCleanup(k.close)
        src, s = w.sig.world, w.sig
        far = {"url": "http://127.0.0.1:9/", "kind": "KiwiSDR", "name": "Far", "place": "Lisbon", "lat": 38.7, "lon": -9.1, "version": "1.8"}
        src.book.loaded, src.book.tried = True, {}
        src.book.all = [far, {"url": k.url, "kind": "KiwiSDR", "name": "Near", "place": "Auckland", "lat": -36.8, "lon": 174.7, "version": "1.9"}]
        w.settings["place"] = [-33.9, 151.2]

        def run(ok, seconds=8):
            until = time.time() + seconds
            while not ok() and time.time() < until:
                self.app.processEvents()
                w.sig.tick()
                time.sleep(0.01)
            self.assertTrue(ok(), src.note)
        w.resize(1280, 658)
        w.show()
        w.go_tab(12)
        run(lambda: s.tables[src].rowCount() == 2)
        t, p = s.tables[src], s.abroad
        self.assertEqual([t.item(r, 0).text() for r in (0, 1)], ["Near", "Far"])        # nearest first
        self.assertTrue(t.item(0, 3).text().startswith("2,1"))
        self.assertTrue(e.away)
        self.assertEqual((w.width(), k.paths), (1280, []))
        QTest.keyClick(w, K.Key_Down)
        self.assertEqual(s.row_key, k.url)
        QTest.keyClick(w, K.Key_Return)
        run(lambda: src.state == "on" and len(p.plot.rows) > 2 and e.audio.q)
        self.assertEqual((s.b_listen.text(), e.label), ("Disconnect (Enter)", "Near"))
        self.assertFalse(p.plot.grab().toImage().isNull())
        for c in "7.1":
            QTest.keyClick(w, c)
        self.assertEqual(p.freq.text(), "7.1_")
        QTest.keyClick(w, K.Key_Return)                         # tunes, and doesn't disconnect
        self.assertEqual((src.freq, src.state, w.settings["world"]["freq"]), (7.1e6, "on", 7.1e6))
        QTest.keyClick(w, K.Key_Right)
        self.assertEqual(src.freq, 7.105e6)
        p.go(next(b for b in world.PICKS if b[1] == "40 m"))
        self.assertEqual((src.freq, src.mode), (7.1e6, "LSB"))
        a, b = p.plot.range()
        self.assertTrue(a <= 7.0e6 and b >= 7.2e6)
        QTest.mouseClick(p.plot, Qt.MouseButton.LeftButton, pos=QPoint(int(p.plot.x_of(7.15e6)), 20))
        self.assertAlmostEqual(src.freq, 7.15e6, delta=600)
        w.go_tab(None)
        self.assertFalse(e.away or e.data_only)
        until = time.time() + 5
        while (k.open or src.kiwi) and time.time() < until:
            time.sleep(0.02)
        self.assertEqual((k.open, src.kiwi), (0, None))          # leaving the tab leaves the receiver
        w.hide()

    def test_stations_tab(self):
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest
        from spectrumdeck.dialogs import Box
        w, s, K = self.w, self.w.sig, Qt.Key
        s.world.book.loaded, s.world.book.all = True, [{"url": "http://127.0.0.1:9/", "kind": "WebSDR", "name": "Twente", "place": "Enschede", "lat": 52.2, "lon": 6.8, "version": ""}]
        w.resize(1280, 658)
        w.show()
        opened, asked = [], []
        with mock.patch.object(stations, "ask", lambda path, **what: asked.append(what) or Abroad.FOUND), mock.patch.object(s, "browse", opened.append):
            w.go_tab(12)
            s.visit("http://127.0.0.1:9/")
            self.assertEqual((opened, s.world.want), (["http://127.0.0.1:9/"], None))      # WebSDRs open in the browser
            self.assertGreaterEqual(len([a for a in s.more_menu().actions() if a.text()]), 7)
            QTest.keyClick(w, K.Key_S)
            until = time.time() + 5
            while s.tables[s.stations].rowCount() < 2 and time.time() < until:
                self.app.processEvents()
                s.tick()
                time.sleep(0.01)
            self.assertEqual((s.src, s.charts.currentWidget(), s.b_kind.text(), w.width()), (s.stations, s.onair, "Receivers (S)", 1280))
            self.assertEqual(s.tables[s.stations].item(0, 0).text(), "Radio")
            s.opts.setCurrentText("Australia")
            s.option()
            self.assertEqual((s.stations.shown_for, w.settings["stations_of"]), (("Australia", ""), "Australia"))
            self.assertFalse(s.onair.grab().toImage().isNull())
            eq, t = s.onair, np.arange(world.BLOCK) / world.RATE
            s.stations.want, s.stations.last = Abroad.FOUND[0], 0.5 * np.sin(2 * np.pi * 1000 * t)
            eq.tick()
            loud = int(eq.bars.argmax())
            self.assertTrue(eq.edges[loud] <= 1050 and eq.edges[loud + 1] >= 950 and eq.bars[loud] > 0.8)
            high = eq.peaks[loud]
            s.stations.last = s.stations.last[:0]
            for _ in range(5):
                eq.tick()
            self.assertTrue(eq.bars[loud] < high == eq.peaks[loud])         # the sound drops, and its peak waits before it falls
            self.assertFalse(eq.grab().toImage().isNull())
            for _ in range(80):
                eq.tick()
            self.assertEqual((eq.bars.max(), eq.peaks.max()), (0, 0))
            s.stations.want = None
            self.assertTrue(s.vol.isVisible() and s.b_mute.isVisible())     # one volume, here and on Main
            self.assertGreater(s.vol_box.y(), s.facts.y())
            self.assertEqual(len({b.width() for b in (s.b_kind, s.b_listen, s.b_find, s.b_more, s.b_rec, s.b_save)}), 1)
            s.vol.setValue(35)
            self.assertEqual((w.vol.value(), w.engine.volume, s.vol_l.text()), (35, 0.35, "Volume 35"))
            QTest.keyClick(w, K.Key_Equal)
            self.assertEqual((w.vol.value(), s.vol.value(), s.vol_l.text()), (40, 40, "Volume 40"))
            for hidden in (True, False):
                next(a for a in s.more_menu().actions() if a.text().startswith("Hide")).trigger()
                self.assertEqual((s.map.hidden, s.b_hide.isChecked()), (hidden, hidden))
            s.b_mute.click()
            self.assertTrue(w.engine.quiet and w.b_mute.isChecked())
            s.vol.setValue(45)
            self.assertFalse(w.engine.quiet or s.b_mute.isChecked())
            QTest.keyClick(w, K.Key_S)
            self.assertIs(s.src, s.world)
            for tab, count in ((3, 3), (7, 5), (12, 6)):                    # the tabs with sound: buttons of one size, and the volume
                w.go_tab(tab)
                self.app.processEvents()
                row = [b for b in (s.b_kind, s.b_listen, s.b_find, s.b_more, s.b_next, s.b_skip, s.b_rec, s.b_raw, s.b_save, s.b_run) if b.isVisible()]
                self.assertEqual((len(row), len({b.width() for b in row}), s.vol_box.isVisible(), w.width()), (count, 1, tab != 3, 1280))
            w.go_tab(8)
            self.app.processEvents()
            self.assertFalse(s.vol_box.isVisible())
            for k in (0, 1, 2, 4, 5, 6, 8, 9, 10, 11):                      # the rule for every tab: one size, and the window doesn't grow
                w.go_tab(k)
                row = [b for b in s.foot if b.isVisible()]
                self.assertEqual((k, len({b.width() for b in row}), w.width()), (k, 1, 1280))
                self.assertTrue(all(b.need() <= b.width() for b in row))
            w.go_tab(None)
            box = Box(w, "Test")
            pair = box.buttons(("A", box.accept), None, ("A much longer name", box.accept)) + box.buttons(("Close", box.accept))
            box.show()
            self.assertEqual(len({b.width() for b in pair}), 1)
            box.close()
        w.hide()

    def test_a_key_for_every_tab(self):
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest
        from spectrumdeck.ui import TABS
        w, K = self.w, Qt.Key
        w.resize(1280, 658)
        w.show()
        self.app.processEvents()
        for b in w.tabs.values():
            b.ensurePolished()
            self.assertLessEqual(b.need() + 2 * b.EDGE, b.width() + 8, b.text())        # fonts differ a little, and a name shrinks to fit
        self.assertEqual([b.text() for b in w.tabs.values()][:3] + [w.tabs[2].text()], ["Main (Esc)", "Int.Rdo (`)", "Wi-Fi (F1)", "LoRa (F12)"])
        self.assertEqual(w.tabs[12].text(), "Int.Rdo (`)")
        w.hide()
        went = []

        def go(tab):
            went.append(tab)
            w.sig.tab = tab
            w.pages.setCurrentIndex(0 if tab is None else 1)
        with mock.patch.object(w, "go_tab", go):
            for n in range(12):
                QTest.keyClick(w, K(K.Key_F1.value + n))
            QTest.keyClick(w, K.Key_QuoteLeft)
            self.assertEqual(went, [k for _, k in TABS[2:]] + [12])
            QTest.keyClick(w, K.Key_Y)
            QTest.keyClick(w, K.Key_Y)                              # before Main is the last one
            QTest.keyClick(w, K.Key_U)
            self.assertEqual(went[13:], [None, 2, None])
        w.pages.setCurrentIndex(0)
        w.sig.tab = 0

    def test_coloured_cells_are_not_cut_off(self):
        from PyQt6.QtGui import QFontMetrics
        from spectrumdeck import dialogs
        t = dialogs.table(["Name", "Signal", "End"])
        dialogs.fill(t, [("a", "-88 dBm", "")])
        dialogs.shade(t, 1, [0.2])
        self.assertTrue(t.item(0, 1).font().bold())
        self.assertGreater(t.columnWidth(1), QFontMetrics(t.item(0, 1).font()).horizontalAdvance("-88 dBm"))

    def test_hints_are_small_and_grey(self):
        from PyQt6.QtWidgets import QToolTip, QWidget
        from spectrumdeck.ui import DIM
        w = self.w
        w.resize(1280, 658)
        w.show()
        having = [x for x in w.findChildren(QWidget) if x.toolTip()]
        self.assertIn(w.freq_l, having)
        for x in having:
            QToolTip.showText(w.mapToGlobal(w.rect().center()), x.toolTip(), x)
            tip = next(t for t in self.app.topLevelWidgets() if t.inherits("QTipLabel") and t.isVisible())
            tip.ensurePolished()
            self.assertEqual((tip.fontInfo().pixelSize(), tip.palette().windowText().color().name()), (14, DIM), x.toolTip())
            if x is w.freq_l and os.environ.get("HINT_PICTURE"):
                tip.grab().save(os.environ["HINT_PICTURE"])
                w.grab().save(os.environ["HINT_PICTURE"].replace(".png", "-main.png"))
            QToolTip.hideText()
            tip.hide()
        self.assertEqual(w.freq_l.fontInfo().pixelSize(), 44)
        w.hide()

    def test_keys_are_smaller_than_names(self):
        from PyQt6.QtGui import QFontMetrics
        from spectrumdeck.dialogs import KeyButton
        b = KeyButton("Lists (L)")
        for text, n in (("Lists (L)", 2), ("Main (Esc)", 2), ("Band sweep (F9)", 2), ("Save (Ctrl+Enter)", 2), ("Export this list", 1), ("Fridge (old)", 1), ("", 1)):
            self.assertEqual(len(b.parts(text)), n, text)
        (_, name), (key, small) = b.parts()
        self.assertLess(small.pixelSize(), b.fontInfo().pixelSize())
        self.assertEqual(key, "L")
        b.setText("Band sweep (F9)")                                # too narrow for both: the name gets smaller, and stays clear of the key
        b.resize(b.need() + 2 * b.EDGE - 6, 28)
        drawn = []
        with mock.patch("spectrumdeck.dialogs.QStylePainter.drawText", lambda p, x, y, t: drawn.append((x, QFontMetrics(p.font()).horizontalAdvance(t)))):
            b.grab()
        (x, wide), (at, _) = drawn
        self.assertLessEqual(x + wide, at - 1)
        self.assertGreaterEqual(x, 0)
        for b in self.w.findChildren(KeyButton):
            b.grab()                                                # draws every kind without failing

    def test_buttons_are_even(self):
        w = self.w
        w.resize(1280, 658)
        w.show()
        self.app.processEvents()
        three = (w.b_fav, w.b_power, w.b_rec)
        self.assertLessEqual(max(b.width() for b in three) - min(b.width() for b in three), 1)
        for text in ("Radio on (P)", "Turn on (P)", "Record (R)", "188:88 (R)"):
            self.assertLessEqual(w.b_rec.need(text) + 2, w.b_rec.width(), text)
        w.labels(None)
        row = (w.b_setup, w.b_zoom, w.b_scan, w.b_mode, w.b_band, w.b_width, w.b_gain, w.b_type, w.b_sql)
        self.assertEqual([b.x() for b in row], sorted(b.x() for b in row))
        self.assertEqual({b.width() for b in row}, {103})
        for text in ("Next (N)", "Skip (X)", "Scan (Spc)", "HF input", "Squelch off", "Squelch 30", "BW Auto (,)", "BW 12.5k (,)", "BW 200k (,)", "BW 500 (,)", "Gain 102 (G)", *(p[1] + " (D)" for p in ch.PICKS), *(m + " (M)" for m in ch.MODES)):
            self.assertLessEqual(w.b_gain.need(text) + 4, 103, text)
        self.assertLessEqual(max(w.b_zoom.need("Span 2.4M (Z)"), w.b_setup.need("Setup (⇧S)")) + 4, 103)
        self.assertEqual(w.b_setup.mapTo(w, w.b_setup.rect().topLeft()).x(), 8)         # from the left edge, under the list too
        w.hide()

    def test_band_button(self):
        w = self.w
        picks = {p[1]: p for p in ch.PICKS}
        for p in ch.PICKS:
            self.assertTrue(p[3] <= p[5] <= p[4] and p[6] in ch.MODES, p)
            self.assertIs(ch.pick_of(p[5] * 1e6), p)                    # bands don't overlap
        w.go_band(picks["FM radio"])
        self.assertEqual((w.engine.freq, w.engine.mode), (100e6, "WFM"))
        w.tune_free(102.7e6)
        w.go_band(picks["27 CB"])
        self.assertEqual((w.engine.freq, w.engine.mode), (27.355e6, "LSB"))
        w.go_band(picks["FM radio"])
        self.assertEqual((w.engine.freq, w.engine.mode), (102.7e6, "WFM"))      # back where it was left
        w.go_band(picks["Airband"])
        w.nudge(1)
        self.assertEqual(w.engine.freq, 120.525e6)
        w.labels(None)
        self.assertEqual(w.b_band.text(), "Airband (D)")
        w.tune_free(200e6, "NFM")
        w.labels(None)
        self.assertEqual(w.b_band.text(), "Band (D)")
        ch.RANGE[:] = [24e6, 1766e6]
        off = [a.text().split("\t")[0] for a in w.band_menu().actions() if a.isCheckable() and not a.isEnabled()]
        self.assertEqual(off[0], "AM radio")
        self.assertEqual(len(off), 8)

    def test_typed_frequency(self):
        from spectrumdeck.dialogs import TuneBox
        b = TuneBox(self.w)
        for text, ok in (("", False), ("nan", False), ("inf", False), ("5000", False), ("156,8", True)):
            b.freq.setText(text)
            b.go()
            self.assertEqual(b.result() == 1, ok, text)
        self.assertEqual(self.w.engine.freq, 156.8e6)

    @mock.patch.object(mac, "ON", False)
    def test_capture_button(self):
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest
        w, s, sent = self.w, self.w.sig, []
        m = s.monitor
        w.resize(1280, 658)
        w.show()
        with mock.patch.object(m, "run", lambda: m.halt.wait()), mock.patch.object(s.wifi, "run", lambda: s.wifi.halt.wait()), mock.patch.object(
                signals, "wifi_adapters", lambda: []), mock.patch.object(m, "send", sent.append), mock.patch.object(record, "HOME", self.dir):
            w.go_tab(0)
            s.tick()
            row = [b for b in (s.b_mon, s.b_cap, s.b_save, s.b_run)]
            self.assertEqual(([b.isHidden() for b in row], len({b.width() for b in row}), w.width()), ([False] * 4, 1, 1280))
            self.assertFalse(s.b_cap.isEnabled())                       # grey while monitor mode is off
            QTest.keyClick(w, Qt.Key.Key_R)
            self.assertEqual(sent, [])
            s.b_mon.click()
            s.tick()
            self.assertTrue(s.b_cap.isEnabled())
            QTest.keyClick(w, Qt.Key.Key_R)
            path = m.capture["path"]
            self.assertEqual((sent, path.startswith(self.dir), path.endswith(" Wi-Fi.pcap")), (["r " + path], True, True))
            m.take({"ap": {}, "sta": {}, "frames": {}, "capture": {"on": True, "path": path, "frames": 9, "bytes": 2500000, "error": ""}})
            s.tick()
            self.assertEqual((s.b_cap.text(), s.b_cap.isChecked(), len({b.width() for b in row})), ("Capture 2.5 MB", True, 1))
            s.b_cap.click()
            self.assertEqual((sent[-1], m.capture, s.b_cap.isChecked()), ("r", {}, False))
            self.assertIn("Keep it private", s.message)
            s.b_cap.click()
            m.take({"ap": {}, "sta": {}, "frames": {}, "capture": {"on": False, "path": m.capture["path"], "frames": 0, "bytes": 0, "error": "Permission denied"}})
            s.tick()
            self.assertEqual((s.b_cap.isChecked(), s.message), (False, "The capture stopped: Permission denied"))
            s.b_cap.click()
            s.b_mon.click()                                             # turning monitor mode off ends the file
            s.tick()
            self.assertEqual((sent[-1], m.capture, s.b_cap.isEnabled()), ("r", {}, False))

    def test_route_window(self):
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest
        from spectrumdeck import mapview, routes
        w, s, seen = self.w, self.w.sig, []
        w.resize(1280, 658)
        w.show()
        w.go_tab(6)
        s.halt()
        s.src = s.adsb                                                  # only the table is needed
        t, stops = time.time(), [("Sydney", "SYD", -33.946, 151.177), ("Melbourne", "MEL", -37.673, 144.843)]
        s.adsb.seen["7C004D"] = {"id": "7C004D", "first": t, "t": t + 30, "n": 5, "cpr": {}, "name": "QFA401", "level": -20.0, "track": 225.0}
        s.adsb.changed += 1
        s.tick()
        s.row_clicked(0, 0)
        with mock.patch.object(mapview.RouteBox, "exec", lambda b: (seen.append(b.windowTitle()), b.reject())):
            QTest.keyClick(w, Qt.Key.Key_M)
        self.assertEqual(seen, ["Flight route"])
        with mock.patch.object(routes, "FOLDER", self.dir), mock.patch.object(routes, "spots", lambda call: stops):
            b = mapview.RouteBox(w, "7C004D", "QFA401")
            b.show()
            self.assertIn("Sydney (SYD) → Melbourne (MEL)", b.head.text())
            self.assertIn("hasn't sent its position", b.info.text())
            self.assertEqual(len(b.map.points), 2)
            s.adsb.seen["7C004D"].update(lat=-35.6, lon=148.5)          # it moves on the map while the window is open
            b.look()
            self.assertRegex(b.state.text(), r"Passing over on its way to Melbourne, \d+ km to go")
            s.adsb.seen["7C004D"].update(lat=-37.2, lon=145.4)
            b.look()
            b.map.follow()
            b.grab()
            self.assertIn("Arriving in Melbourne", b.state.text())
            near = b.map.scale
            self.assertTrue(all(b.map.rect().contains(b.map.spot(*q[1:3]).toPoint()) for q in b.map.points[1:]))      # the plane and its airport
            self.assertFalse(b.map.rect().contains(b.map.spot(*b.map.points[0][1:3]).toPoint()))                    # not Sydney
            b.activateWindow()                                          # keys only reach the window in front
            self.assertTrue(QTest.qWaitForWindowActive(b, 3000))
            QTest.keyClick(b, Qt.Key.Key_W)
            b.grab()
            self.assertTrue(b.map.scale < near and b.map.rect().contains(b.map.spot(*b.map.points[0][1:3]).toPoint()))
            self.assertEqual(b.b_whole.text(), "Near plane (W)")
            self.assertLessEqual(b.b_whole.need(), b.b_whole.width() - 12)
            s.adsb.seen["7C004D"].update(lat=-35.6, lon=148.5)
            b.look()
            self.assertEqual((len(b.map.points), b.map.points[2][3]), (3, 225.0))
            self.assertIsNone(b.map.me)                                 # never your own place
            self.assertFalse(b.grab().toImage().isNull())
            s.adsb.seen["7C004D"].update(lat=-12.0, lon=130.0)
            b.look()
            self.assertEqual((b.state.text(), b.b_whole.isEnabled()), ("", False))
            self.assertIn("far from this line", b.info.text())
            del s.adsb.seen["7C004D"]                                   # it flew out of range
            b.look()
            b.close()
            for got in (None, []):
                with mock.patch.object(routes, "spots", lambda call: got):
                    b = mapview.RouteBox(w, "7C004D", "QFA401")
                    self.assertTrue(b.info.text() and not b.map.points)
                    b.done(0)

    @staticmethod
    def logo_pack(marks, airlines):
        b = io.BytesIO()
        with tarfile.open(fileobj=b, mode="w:gz") as tar:
            for n, text in [("package/dist/airlines.json", json.dumps(airlines)), *((f"package/dist/airlines/{n}.svg", x) for n, x in marks.items())]:
                m = tarfile.TarInfo(n)
                m.size = len(text.encode())
                tar.addfile(m, io.BytesIO(text.encode()))
        return b.getvalue()

    def test_airline_logos(self):
        import base64
        import hashlib
        from spectrumdeck import logos, routes
        svg = lambda c: f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10"><path fill="{c}" d="M0 0h10v10H0z"/></svg>'
        names_ = [{"slug": f"a{k}", "icao": "Z" + chr(65 + k) + "Z"} for k in range(20)]
        marks = {f"a{k}/icon": svg("#0000ff") for k in range(20)}
        names_ += [{"slug": "q-cargo", "icao": "QFA", "cargo": True}, {"slug": "q", "icao": "QFA"}, {"slug": "bad", "icao": "BAD"}, {"slug": "credit", "icao": "CRE", "attribution": {"x": 1}}, {"slug": "none", "icao": "NON"}]
        marks.update({"q-cargo/icon": svg("#00ff00"), "q/icon": svg("#ff0000"), "credit/icon": svg("#ff0000"),
                      "a0/icon": svg("#001a4d"), "a0/icon-dark": svg("#ffffff"), "q/icon-dark": svg("#ffffff"), "a1/icon-dark": "<svg><image/></svg>",
                      "bad/icon": '<svg xmlns="http://www.w3.org/2000/svg"><image href="file:///etc/passwd"/></svg>'})
        pack = self.logo_pack(marks, names_)
        for ok, x in ((True, svg("#fff")), (True, '<svg><use href="#a"/><path fill="url(#b)"/></svg>'), (False, '<svg><use href="http://x/"/></svg>'),
                      (False, "<!DOCTYPE svg><svg></svg>"), (False, '<svg><path fill="url(http://x)"/></svg>'), (False, "no drawing")):
            self.assertEqual(logos.harmless(x.encode()), ok, x)
        good = "sha512-" + base64.b64encode(hashlib.sha512(pack).digest()).decode()
        answer = lambda sum_, at=logos.SITE + "-/x.tgz": lambda url: json.dumps({"dist": {"tarball": at, "integrity": sum_}}).encode() if url.endswith("latest") else pack
        self.assertEqual(logos.download(answer(good)), pack)
        for bad in (answer("sha512-AAAA"), answer(good, "https://example.com/x.tgz")):
            with self.assertRaises(OSError):
                logos.download(bad)
        w, s, t = self.w, self.w.sig, time.time()
        with tempfile.TemporaryDirectory() as d, mock.patch.object(logos, "FOLDER", os.path.join(d, "l")), mock.patch.object(routes, "FOLDER", os.path.join(d, "r")):
            logos.picture.cache_clear()
            w.go_tab(6)
            s.halt()
            s.src = s.adsb
            for k, n in (("7C004D", "QFA401"), ("7C0562", "ZAZ12"), ("7C0A77", "VHABC"), ("7C0F8C", "NON5")):
                s.adsb.seen[k] = {"id": k, "first": t, "t": t + 30, "n": 5, "cpr": {}, "name": n, "level": -20.0}
            s.adsb.changed += 1
            s.tick()
            table_ = s.tables[s.adsb]
            self.assertTrue(table_.isColumnHidden(s.logo))                  # nothing downloaded yet
            u = s.routes
            u.run(lambda: b"not an archive", lambda: pack)                   # one can fail without the other
            self.assertIn("No new route list", u.note)
            self.assertIn("21 airline logos saved", u.note)
            with zipfile.ZipFile(logos.path()) as z:
                self.assertIn(b"#ff0000", z.read("QFA.svg"))                # the airline, not its cargo side
                self.assertFalse({"BAD.svg", "CRE.svg", "NON.svg"} & set(z.namelist()))
            s.tick()
            s.tick()
            self.assertFalse(table_.isColumnHidden(s.logo))
            row = {table_.item(r, 0).text(): r for r in range(table_.rowCount())}
            has = {n: not table_.item(r, s.logo).icon().isNull() for n, r in row.items()}
            self.assertEqual(has, {"QFA401": True, "ZAZ12": True, "VHABC": False, "NON5": False})
            c = table_.item(row["QFA401"], s.logo).icon().pixmap(logos.WIDE, logos.HIGH).toImage()
            self.assertEqual(c.pixelColor(c.width() // 2, c.height() // 2).name(), "#ff0000")
            for code, colour in (("ZAZ", "#ffffff"), ("ZBZ", "#0000ff")):   # dark blue would be lost on the table, so the light version
                c = logos.picture(code).pixmap(logos.WIDE, logos.HIGH).toImage()
                self.assertEqual((c.pixelColor(c.width() // 2, c.height() // 2).name(), c.pixelColor(0, 0).alpha()), (colour, 0), code)
            h, flag = table_.horizontalHeader(), next(iter(s.pictures[s.adsb]))
            self.assertEqual([h.logicalIndex(h.visualIndex(s.adsb.columns.index("Airline")) - k) for k in (1, 2)], [s.logo, flag])
            self.assertEqual(h.sectionSize(flag), h.sectionSize(s.logo))
            self.assertEqual({n: not table_.item(r, flag).icon().isNull() for n, r in row.items()}, dict.fromkeys(row, True))      # without an airline: where it is registered
            from spectrumdeck.airsea import COUNTRY
            self.assertEqual([n for *_, n in COUNTRY if logos.flag(names.code(n)) is None], [])
            pick = s.pictures[s.adsb][flag][0]
            self.assertEqual([pick((n,), k) for n, k in (("VHABC", "7C0A77"), ("", "C80001"), ("QFA401", "C80001"), ("", "000001"))], ["AU", "NZ", "AU", ""])
            self.assertTrue(all(len(r) == len(s.adsb.columns) for r in s.rows()))        # saved files stay text only
            s.sort_by(s.logo)                                               # sorts by airline, and the logos move along
            self.assertEqual(s.sorted[s.adsb], (s.adsb.columns.index("Airline"), False))
            row = {table_.item(r, 0).text(): r for r in range(table_.rowCount())}
            self.assertEqual({n: not table_.item(r, s.logo).icon().isNull() for n, r in row.items()}, has)
            s.sorted.clear()
            was = open(logos.path(), "rb").read()
            with self.assertRaises((OSError, tarfile.TarError)):
                logos.build(b"broken", logos.path())
            with self.assertRaises(OSError):
                logos.build(self.logo_pack({}, []), logos.path())
            self.assertEqual(open(logos.path(), "rb").read(), was)
            logos.picture.cache_clear()
            self.assertIsNotNone(logos.of("QLK14D"))                        # QantasLink flies under the Qantas brand
            self.assertIsNone(logos.of("VHABC"))
        logos.picture.cache_clear()

    def test_satellite_signals_by_kind_and_where_they_open(self):
        from spectrumdeck import dialogs, sats
        for f, mode, text, want in ((145.8e6, "FM", "Mode V/V Crew Voice", "Voice"), (145.825e6, "AFSK", "Mode V APRS", "APRS"), (145.8e6, "SSTV", "Mode V Imaging", "Pictures (SSTV)"),
                                    (137.9e6, "LRPT", "LRPT 72 kbps", "Weather pictures"), (435.86e6, "CW", "", "Morse beacon"), (437.4e6, "AFSK", "Telemetry", "Telemetry"),
                                    (1575.42e6, "BPSK", "L1 C/A", "Navigation"), (1700e6, "HRPT", "AHRPT", "Weather data"), (1692.14e6, "BPSK", "LRIT", "Data"), (137.73e6, "FM", "Transmitter 3", "Not known")):
            got = sats.kind(f, mode, text)
            self.assertEqual(got, want, text)
            self.assertIn(got, sats.KINDS)
        w, s = self.w, self.w.sig
        x = s.sats
        listed = [{"id": 25544, "name": "ISS (ZARYA)", "el": -5.0, "rate": 0.0}]
        went = []
        with mock.patch.object(x, "listed", lambda: listed), mock.patch.object(x, "radio", {25544: [(145825000, "AFSK", "Mode V APRS"), (145800000, "FM", "Crew Voice"), (8e9, "", "Radar")]}), \
                mock.patch.object(w, "go_tab", went.append), mock.patch.object(s, "close_page", lambda: went.append(s.picked)):
            got = x.signals(25544)
            self.assertEqual([(k, near) for k, *_, near in got], [("Voice", True), ("APRS", True), ("Not known", False)])
            box = dialogs.SignalsBox(w, "ISS", got)
            box.t.setCurrentCell(1, 0)
            box.go()
            s.open_signal(25544, box.choice)
            s.open_signal(25544, got[0])
            s.open_signal(25544, got[2])
            s.open_signal(25544, ("Navigation", 1575420000, "BPSK", "", True))
            self.assertEqual(went, [3, (145800000, "FM", 0), 9])
            from spectrumdeck import wxsat
            with mock.patch.object(wxsat, "there", lambda: True), mock.patch.object(w.engine.wx, "start", lambda *a: went.append(a)):
                s.open_signal(25544, ("Weather pictures", 137900000, "LRPT", "", True))
            self.assertEqual(went[3], (137900000, "FM", None))
            self.assertEqual(went[4][0], "ISS (ZARYA)")
            self.assertEqual(s.aprs.freq, s.aprs.ISS)
        s.aprs.freq = s.aprs.NORMAL
        s.message = ""

    def test_search_box_lets_go(self):
        from PyQt6.QtCore import QPoint, Qt
        from PyQt6.QtTest import QTest
        w = self.w
        w.resize(1280, 658)
        w.show()
        w.go_tab(None)
        w.activateWindow()
        self.app.processEvents()
        self.assertFalse(w.search.hasFocus())
        w.search.setFocus(Qt.FocusReason.ActiveWindowFocusReason)       # the system hands it over
        self.app.processEvents()
        self.assertFalse(w.search.hasFocus())
        for away in (w.plot, w.freq_l, w.b_mute):
            QTest.mouseClick(w.search, Qt.MouseButton.LeftButton)
            self.app.processEvents()
            self.assertTrue(w.search.hasFocus())
            at = away.mapTo(w, QPoint(5, 5)) if away is w.b_mute else away.mapTo(w, QPoint(60, 60 if away is w.plot else 5))
            QTest.mouseClick(w.windowHandle(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, at)
            self.app.processEvents()
            self.assertFalse(w.search.hasFocus(), away)
        QTest.keyClicks(w, "/")
        self.assertTrue(w.search.hasFocus())
        w.current = None
        w.search.setText("a")
        ok = [i for i in w.order if w.chans[i].receivable]
        self.assertGreaterEqual(len(ok), 3)
        for key, want in ((Qt.Key.Key_Down, 0), (Qt.Key.Key_Down, 1), (Qt.Key.Key_Down, 2), (Qt.Key.Key_Up, 1)):
            QTest.keyClick(w.search, key)                               # through the results, while typing goes on
            self.assertEqual(w.current, ok[want])
            self.assertEqual(w.engine.freq, w.chans[ok[want]].freq)
            self.assertTrue(w.search.hasFocus())
        QTest.keyClick(w.search, Qt.Key.Key_Return)                     # stays on the one that was chosen
        self.assertEqual((w.current, w.search.hasFocus()), (ok[1], False))
        w.search.setFocus(Qt.FocusReason.ShortcutFocusReason)
        w.search.setText("a ")
        QTest.keyClick(w.search, Qt.Key.Key_Return)                     # without the arrows: the first one
        self.assertEqual(w.current, ok[0])
        w.search.setFocus(Qt.FocusReason.ShortcutFocusReason)
        QTest.keyClick(w.search, Qt.Key.Key_Escape)
        self.app.processEvents()
        self.assertFalse(w.search.hasFocus())

    def test_squelch_has_a_key(self):
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest
        w = self.w
        w.show()
        w.go_tab(None)
        self.assertTrue(w.b_sql.text().endswith("(;)"))
        with mock.patch.object(w, "open_squelch") as opened:
            QTest.keyClicks(w, ";")
        opened.assert_called_once()

    def test_hints_on_the_spectrum(self):
        from spectrumdeck import hints
        w = self.w
        w.show()
        w.go_tab(None)
        for row in (w.hints, w.yours):
            self.assertEqual([h.freq for h in row], sorted(h.freq for h in row))
        mine = [c.freq for n, v in w.lists.items() if n not in (ch.FAVS, ch.FAR) for c in v]
        self.assertFalse([h for h in w.hints if any(abs(h.freq - f) <= hints.NEAR for f in mine)])
        self.assertFalse([f for f in mine if not hints.at(w.yours, f)])                 # every list, whichever is open
        h = hints.at(hints.KNOWN, 437.55e6)
        self.assertEqual((h.tab, h.sat), (hints.SATS, hints.ISS))
        self.assertIsNone(hints.at(hints.KNOWN, 437.55e6 + 5000))
        self.assertIn("Stay here", w.hint_words(h))
        self.assertIn("Satellites", w.hint_words(hints.at(hints.KNOWN, 437.8e6)))
        with mock.patch.object(w.sig, "show_sat") as sat, mock.patch.object(w.sig, "open") as opened:
            w.open_hint(h)
            sat.assert_called_once_with(hints.ISS)
            opened.assert_called_once_with(hints.SATS)
            self.assertEqual(w.engine.freq, 437.55e6)
            opened.reset_mock()
            w.open_hint(hints.at(hints.KNOWN, 432.1e6))                 # nothing to open: it only tunes
            opened.assert_not_called()
            self.assertEqual((w.engine.freq, w.engine.mode), (432.1e6, "USB"))

    def test_a_hint_for_pictures_stays_on_main(self):
        from spectrumdeck import hints, sats, wxsat
        w, e, t = self.w, self.w.engine, time.time()
        w.show()
        w.go_tab(None)
        self.assertEqual({h.name for h in hints.KNOWN if hints.pictures(h)}, {"Meteor weather satellite", "ISS voice and pictures", "ISS pictures (SSTV)", "UmKA-1 pictures"})
        sat = dict(name="ISS (ZARYA)", rise=t - 60, set=t + 500, high=50.0, up=True, rate=-6.0, north=False)

        def click(f, got):
            asked = []
            with mock.patch.object(sats, "coming", lambda which, place, low: asked.append(which) or got), mock.patch.object(w.sig, "place", lambda: (-33.87, 151.21, True)), \
                    mock.patch.object(wxsat, "there", lambda: True):
                w.click_hint(hints.at(hints.KNOWN, f))
                until = time.time() + 5
                while not w.passing and time.time() < until:
                    time.sleep(0.01)
                self.assertEqual(w.pages.currentIndex(), 0)
                w.show_passing()
            return asked
        self.assertEqual(click(437.55e6, sat), [[hints.ISS]])
        self.assertTrue(e.follow)
        self.assertAlmostEqual(e.shift, 437.55e6 * 6 / sats.LIGHT, delta=1)
        self.assertIn("Following ISS", w.notice)
        click(437.55e6, {**sat, "up": False, "rise": t + 900})
        self.assertIn("rises at", w.notice)
        self.assertEqual((e.follow, e.shift), (True, 0))
        click(437.55e6, None)
        self.assertIn("isn't known", w.notice)
        with mock.patch.object(e.wx, "start") as start:
            self.assertEqual(click(137.9e6, {**sat, "name": "METEOR-M2 4", "north": True}), [[hints.METEOR3, hints.METEOR4]])
            start.assert_called_once_with("METEOR-M2 4", 137.9e6, None, t + 500, True)
        with mock.patch.object(w.sig, "open") as opened, mock.patch.object(w.sig, "show_sat"):
            w.click_hint(hints.at(hints.KNOWN, 437.8e6))                # the repeater sends no pictures
            opened.assert_called_once_with(hints.SATS)

    def test_picture_passes(self):
        from spectrumdeck import dialogs, hints, sats
        w, s, t = self.w, self.w.sig, time.time()
        one = dict(id=hints.METEOR3, name="METEOR-M2 3", rise=t + 900, set=t + 1700, high=61.0, best=t + 1300, up=False, rate=-6.0, day=True, ways=["NE", "E", "S"], north=False)
        two = {**one, "id": hints.ISS, "name": "ISS (ZARYA)", "rise": t + 3000, "high": 22.0, "day": False}

        def pick(row, got=(one, two)):
            def run(box):
                until = time.time() + 5
                while not box.got and time.time() < until:
                    time.sleep(0.01)
                box.show_rows()
                self.seen = [[box.t.item(r, c).text() for c in range(8)] for r in range(box.t.rowCount())], box.note.text()
                box.t.setCurrentCell(row, 0)
                box.go()
                return bool(box.choice)
            w.go_tab(10)
            with mock.patch.object(dialogs.PassesBox, "exec", run), mock.patch.object(sats, "upcoming", lambda *a, **k: list(got)), mock.patch.object(s, "place", lambda: (-33.87, 151.21, True)), \
                    mock.patch.object(wxsat, "there", lambda: True), mock.patch.object(w.engine.wx, "start") as start:
                s.press("N")
                w.show_passing()
            return start
        from spectrumdeck import wxsat
        w.show()
        pick(0).assert_called_once_with("METEOR-M2 3", 137.9e6, one["rise"], one["set"], False)
        self.assertEqual((w.pages.currentIndex(), w.engine.freq), (0, 137.9e6))
        self.assertEqual((self.seen[0][0][3], self.seen[0][0][5:7], self.seen[0][1][6:]), ("61°", ["NE → E → S", "Day"], ["Night", "Only during events"]))
        pick(1).assert_not_called()
        self.assertEqual((w.engine.freq, w.engine.follow), (437.55e6, True))
        self.assertIn("ISS (ZARYA) rises at", w.notice)
        pick(0, ()).assert_not_called()
        self.assertIn("No passes are known", self.seen[1])
        w.go_tab(None)

    def test_known_frequencies_are_a_list(self):
        from spectrumdeck import dialogs, hints
        w = self.w
        w.show()
        w.go_tab(None)
        w.show_list(hints.LIST)
        self.assertEqual([c.freq for c in w.chans], [h.freq for h in w.hints])
        self.assertNotIn(hints.LIST, ch.files(w.folder))
        h = next(h for h in w.hints if h.tab == hints.SATS and h.sat and ch.RANGE[0] <= h.freq <= ch.RANGE[1])
        w.tune_free(h.freq, h.mode)
        c = w.chan()
        self.assertEqual((c.name, c.source), (h.name, hints.LIST))
        n = len(w.hints)
        w.star(c)                                                       # a favourite, and still in this list and the second row
        self.assertIn(round(h.freq), w.favs)
        self.assertEqual((w.pick.currentText(), len(w.hints)), (hints.LIST, n))
        self.assertIsNone(hints.at(w.yours, h.freq))

        def save(box):
            self.assertFalse(box.editing)
            self.assertEqual(box.name.text(), h.name)
            box.save()
        with mock.patch.object(dialogs.ChannelBox, "exec", save):
            w.tune_free(h.freq, h.mode)
            w.edit_channel()                                            # it has no file to edit, so this adds it to a list
        self.assertEqual((w.pick.currentText(), len(w.hints)), (hints.LIST, n - 1))
        self.assertFalse([c for c in w.chans if c.freq == h.freq])
        self.assertTrue(hints.at(w.yours, h.freq))
        self.assertIn(round(h.freq), w.favs)
        self.assertIn(h.freq, [c.freq for c in w.lists[dialogs.MINE]])
        w.show_list(dialogs.MINE)
        w.tune_free(h.freq, h.mode)
        with mock.patch.object(w.sig, "show_sat") as sat, mock.patch.object(w.sig, "open"):
            w.open_signals()                                            # B still knows the satellite
        sat.assert_called_once_with(h.sat)

    def test_picture_on_the_waterfall(self):
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest
        from spectrumdeck import dialogs, record, sstv
        w, e, m = self.w, self.w.engine, sstv.MODES[0]
        w.resize(1280, 658)
        w.show()
        w.go_tab(None)
        w.tune_free(437.55e6, "FM")
        x = sstv_sound(sstv_tones(m, sstv_scene(m.width, m.height)))
        with mock.patch.object(record, "HOME", self.dir + "/saved"):
            blocks = [x[i:i + 2048] for i in range(0, len(x) + 48000, 2048)]
            for b in blocks[:len(blocks) // 2]:
                e._picture(np.pad(b, (0, 2048 - len(b))), e.freq, "FM", None)
            w.show_picture()
            self.assertTrue(w.picture.isVisible())
            self.assertIn("of 240 lines", w.picture.text.text())
            for b in blocks[len(blocks) // 2:]:
                e._picture(np.pad(b, (0, 2048 - len(b))), e.freq, "FM", None)
            w.show_picture()
            self.assertIn("saved", w.picture.text.text())
            (kind, name, path, size, _), = record.listing()
            self.assertEqual(kind, "Pictures")
            self.assertIn("437.5500 Robot 36", name)
            with mock.patch.object(dialogs.SoundPictureBox, "exec", lambda b: opened.append((b.text.text(), b.view.pixmap().height()))):
                opened = []
                QTest.keyClick(w, Qt.Key.Key_Return)
                box = dialogs.RecordingsBox(w)
                box.play()
            self.assertEqual(opened, [(name, 480), (name, 480)])
            w.tune_free(145.5e6, "FM")                              # gone with the next frequency
            w.show_picture()
            self.assertTrue(w.picture.isHidden())

    def test_click_on_a_name(self):
        from PyQt6.QtCore import QPoint, Qt
        from PyQt6.QtTest import QTest
        w = self.w
        w.resize(1280, 658)
        w.show()
        w.go_tab(None)
        for f, mode, blue in ((0.7e6, "AM", None), (432.2e6, "USB", None), (437.45e6, "FM", 10)):        # your own list, a grey name, a blue one
            def ready():
                w.tune_free(f, mode)
                w.plot.view.lo = w.plot.view.freq = f                       # there is no SDR to do it
                w.plot.grab()
                return [(r, h) for r, h in w.plot.spots if h.tab == blue and h.freq >= ch.RANGE[0]]
            with mock.patch.object(w.sig, "open") as opened, mock.patch.object(w.sig, "show_sat"):
                for end in (0, 1):                                          # anywhere on the word
                    for r, h in ready():
                        ready()
                        QTest.mouseClick(w.plot, Qt.MouseButton.LeftButton, pos=QPoint(int(r.right() - 6 if end else r.left() + 6), int(r.center().y())))
                        self.assertEqual(w.engine.freq, h.freq, h.name)
                self.assertEqual(opened.called, blue is not None)
                r, h = ready()[-1]
                opened.reset_mock()
                at = QPoint(int(r.left() + 6), int(r.bottom() + 40))        # below it: the spot itself
                there = w.plot.view.range()[0] + at.x() / w.plot.width() * (w.plot.view.range()[1] - w.plot.view.range()[0])
                QTest.mouseClick(w.plot, Qt.MouseButton.LeftButton, pos=at)
                self.assertLess(abs(w.engine.freq - there), 60e3)
                self.assertNotEqual(w.engine.freq, h.freq)
                opened.assert_not_called()

    def test_navigation_satellites(self):
        from spectrumdeck import about
        from spectrumdeck.gps import Gps
        g = Gps.__new__(Gps)
        g.lock = threading.RLock()
        g.satellites = lambda: [{"system": "GPS", "n": 2, "el": 75, "az": 40, "db": 44, "used": True}]
        self.assertEqual(g.details(("GPS", 2))[2:], [("Signal", "44 dB, strong"), ("Height above horizon", "75°, nearly overhead"), ("Direction", "40° NE"), ("Used for position", "yes")])
        self.assertEqual(g.details(("GPS", 3)), [])
        rows = [{"OBJECT_NAME": n} for n in ("GPS BIIR-13 (PRN 02)", "INMARSAT 4-F2 (SOUTHPAN/PRN 122)", "GSAT0210 (GALILEO 13)", "BEIDOU-3 M1 (C19)", "QZS-2 (QZSS/PRN 194)")]
        for key, n in ((("GPS", 2), 0), (("GPS", 35), 1), (("Galileo", 1), 2), (("BeiDou", 19), 3), (("QZSS", 2), 4)):
            self.assertIs(about.which(*key, rows), rows[n])
        self.assertIsNone(about.which("GLONASS", 70, rows))

    def test_details_window(self):
        from PyQt6.QtCore import QBuffer, Qt
        from PyQt6.QtGui import QImage
        from PyQt6.QtTest import QTest
        from spectrumdeck import about, photo
        from spectrumdeck.dialogs import DetailsBox, PictureBox
        from spectrumdeck.mapview import RouteBox
        buf, im = QBuffer(), QImage(200, 133, QImage.Format.Format_RGB32)
        im.fill(0x3366aa)
        im.save(buf, "PNG")
        pic, asked, opened = bytes(buf.data()), [], []
        one = {"image": photo.SITE + "/images/1.jpg", "link": photo.SITE + "/aircraft/photo/1", "photographer": " Example\nPerson "}
        answer = {"status": 200, "data": [one]}

        def get(url):
            asked.append(url)
            return json.dumps(answer).encode() if "/api/" in url else pic
        w, s = self.w, self.w.sig
        w.resize(1280, 658)
        w.show()
        w.go_tab(6)
        s.halt()
        self.assertFalse(s.b_details.isHidden())
        s.src = s.adsb                                          # only the table is needed
        t = time.time()
        s.adsb.seen["7C004D"] = {"id": "7C004D", "first": t, "t": t + 30, "n": 5, "cpr": {}, "name": "QFA401", "level": -20.0}
        s.adsb.changed += 1
        s.tick()

        def box(lookup=(about.aircraft, "7C004D")):
            about.Asker.KEPT.clear()
            b = DetailsBox(w, "QFA401", s.picked_facts, lookup)
            end = time.time() + 5
            while not b.pictured and time.time() < end:
                self.app.processEvents()
                time.sleep(0.01)
            return b
        with mock.patch.object(photo, "get", get), mock.patch.object(about, "airframe", lambda k: [("Made by", "Example"), ("Built", "2011 (15 years)")]), \
                mock.patch.object(DetailsBox, "exec", lambda b: opened.append(b.windowTitle())), \
                mock.patch.object(PictureBox, "exec", lambda b: opened.append(b.windowTitle())):
            s.row_clicked(0, 0)
            self.assertEqual((asked, opened), ([], []))                 # nothing is asked before the button is pressed
            QTest.keyClick(w, Qt.Key.Key_D)
            QTest.keyClick(w, Qt.Key.Key_P)
            QTest.mouseClick(s.facts.viewport(), Qt.MouseButton.LeftButton)
            self.app.processEvents()
            self.assertEqual(opened, ["Details", "Picture", "Details"])
            self.assertFalse(s.b_picture.isHidden())
            opened.clear()
            b = box()
            self.assertIn(photo.SITE + "/api/ac_thumb.json?m=7C004D&n=1", asked)
            self.assertEqual((b.view.pixmap().width(), b.by.text()), (338, "Photo: Example Person, Airport-Data.com"))
            text = b.text.toPlainText()
            self.assertIn("2011 (15 years)", text)
            self.assertLess(text.index("Made by"), text.index("QFA401"))
            QTest.mouseClick(b.view, Qt.MouseButton.LeftButton)          # the picture is a button
            self.app.processEvents()
            self.assertEqual(b.then, "picture")
            PictureBox(w, "QFA401", b.asker, opened.append).open_site()
            self.assertEqual(opened, [one["link"]])
            b = DetailsBox(w, "QFA401", s.picked_facts, (about.aircraft, "7C004D"), lambda: RouteBox(w, "7C004D", "QFA401"), (lambda: "Seen it at the airport", None))
            self.assertEqual([x.text() for x in b.row], ["Comment (T)", "Picture (P)", "Route (M)", "Close (Esc)"])
            self.assertIn("Seen it at the airport", b.text.toPlainText())
            QTest.mouseClick(b.map, Qt.MouseButton.LeftButton)
            self.app.processEvents()
            self.assertEqual((b.then, b.map.alive), ("map", False))
            n = len(asked)
            b = DetailsBox(w, "QFA401", s.picked_facts, (about.aircraft, "7C004D"))
            self.assertEqual((len(asked), b.pictured), (n, True))        # known since the app started: not asked again
            one["link"] = "https://elsewhere.example/"
            self.assertFalse(PictureBox(w, "QFA401", box().asker, opened.append).row[0].isEnabled())
            pic = b"not a photo"
            self.assertEqual(box().view.text(), "The picture can't be read.")
            answer["data"] = []
            self.assertIn("No picture", box().view.text())
            plain = box(None)
            self.assertEqual(([x.text() for x in plain.row], "QFA401" in plain.text.toPlainText()), (["Close (Esc)"], True))
        self.assertIsNone(photo.find("nonsense"))
        for bad in ("http://airport-data.com/x", "https://airport-data.com.evil.example/x", "https://127.0.0.1/x", "file:///etc/passwd", ""):
            self.assertRaises(OSError, photo.get, bad)
            self.assertRaises(OSError, about.get, bad)

    def test_facts_from_the_open_databases(self):
        from spectrumdeck import about
        now = time.mktime((2026, 12, 26, 12, 0, 0, 0, 0, -1))
        self.assertEqual([about.years(x, now) for x in ("1998-11-20", "2025-12-27", "1977", "2026-06-01", "1998-01-01", "", "0", "x")],
                         ["20 November 1998 (28 years)", "27 December 2025 (less than a year)", "1977 (49 years)", "1 June 2026 (less than a year)", "1998 (28 years)", "", "", ""])
        self.assertEqual([about.purpose(n)[:7] for n in ("ISS (ZARYA)", "NOAA 19", "METEOR-M2 3", "ISSUE 1", "")], ["A labor", "Weather", "Weather", "", ""])
        facts = dict(about.airframe("7C6B2D"))                      # one known airliner in the register
        self.assertEqual((facts["Model"], facts["Engines"].split(",")[0]), ("A320-232", "2 turbofans"))
        self.assertEqual(about.airframe("4840D6"), [])
        item = {"claims": {"P31": [{"mainsnak": {"datavalue": {"value": {"id": "Q1"}}}}], "P18": [{"mainsnak": {"datavalue": {"value": "Demo ship.jpg"}}}],
                           "P729": [{"mainsnak": {"datavalue": {"value": {"time": "+2003-00-00T00:00:00Z"}}}}], "P2043": [{"mainsnak": {"datavalue": {"value": {"amount": "+93.4"}}}}]}}

        def get(url):
            if "list=search" in url:
                return json.dumps({"query": {"search": [{"title": "Q9"}] if "P458" in url else []}}).encode()
            if "claims" in url:
                return json.dumps({"entities": {"Q9": item}}).encode()
            if "labels" in url:
                return json.dumps({"entities": {"Q1": {"labels": {"en": {"value": "cruise ship"}}}}}).encode()
            if "imageinfo" in url:
                return json.dumps({"query": {"pages": {"1": {"imageinfo": [{"thumburl": "https://thumb.wikimedia.org/a.jpg", "descriptionurl": "https://commons.wikimedia.org/wiki/x",
                                                                          "extmetadata": {"Artist": {"value": "<a href='x'>Example &amp; Co</a>"}, "LicenseShortName": {"value": "CC BY-SA 4.0"}}}]}}}}).encode()
            return b"picture"
        with mock.patch.object(about, "get", get):
            got = about.ship("503000001", "9999999")
            self.assertEqual((got["image"], got["by"]), (b"picture", "Picture: Example & Co, CC BY-SA 4.0, Wikimedia Commons"))
            self.assertEqual([v.split(" (")[0] for _, v in got["facts"] if v], ["cruise ship", "2003", "93 m"])
            self.assertIn("nothing on this vessel", about.ship("503000001")["trouble"])

    def test_comments(self):
        from spectrumdeck.dialogs import CommentBox
        w, s = self.w, self.w.sig
        w.go_tab(3)
        s.halt()                                                # only the table is needed
        s.src = s.aprs
        for call in ("VK3AAA", "VK3BBB", "VK3AAA"):
            s.aprs.add(("10:00:00", call, "APRS", "", "Status", "", "hello"))
        s.tick()

        def write(text):
            b = CommentBox(w, *s.whose())
            b.text.setPlainText(text)
            b.save()
        s.row_clicked(0, 0)
        self.assertEqual(s.whose(), ("APRS", "VK3AAA", "VK3AAA"))
        s.show_comment()
        self.assertEqual(s.b_comment.text(), "Add a comment (T)")
        self.assertEqual(s.b_comment.fontInfo().pixelSize(), 14)            # as the details under it
        write("old")
        write("  =neighbour & co\nsecond line ")
        s.show_comment()
        self.assertEqual(s.b_comment.text(), "=neighbour && co second line")
        with mock.patch.object(record, "HOME", self.dir):
            s.save()
            d = record.folder("Logs")
            with open(os.path.join(d, os.listdir(d)[0]), newline="") as f:
                rows = list(__import__("csv").reader(f))
        self.assertEqual([r[-1] for r in rows], ["Comment", "'=neighbour & co\nsecond line", "", "'=neighbour & co\nsecond line"])
        again = history.History()                               # the next session
        self.assertEqual(again.comment("APRS", "VK3AAA"), "=neighbour & co\nsecond line")
        again.close()
        w.remember(True)
        w.history.clear()                                       # comments are yours, so they stay
        self.assertEqual([r[1:3] for r in w.history.commented()], [("VK3AAA", "=neighbour & co\nsecond line")])
        write("")
        self.assertEqual((w.history.commented(), s.whose()[1]), ([], "VK3AAA"))
        s.close_page()

    def test_sort_by_a_column(self):
        w, s = self.w, self.w.sig
        w.go_tab(3)
        s.halt()
        s.src = s.aprs
        with s.aprs.lock:
            s.aprs.log.clear()
            s.aprs.ids.clear()
        for call in ("VK3B-10", "VK3A", "VK3B-2"):
            s.aprs.add(("10:00:00", call, "APRS", "", "Status", "", "hello " + call))
        s.tick()
        t = s.current_table()

        def names():
            return [r[2] for r in s.rows()]
        self.assertEqual(names(), ["VK3B-2", "VK3A", "VK3B-10"])        # newest first
        s.row_clicked(1, 0)
        s.sort_by(2)
        self.assertEqual((names(), t.horizontalHeaderItem(2).text()), (["VK3A", "VK3B-2", "VK3B-10"], "From \u25b4"))
        self.assertEqual((s.whose()[1], t.currentRow()), ("VK3A", 0))   # the picked one is still picked
        s.row_clicked(2, 0)
        self.assertEqual(s.whose()[1], "VK3B-10")
        self.assertIn(("From", "VK3B-10"), s.aprs.details(s.row_key))
        s.aprs.add(("10:00:01", "VK3AB", "APRS", "", "Status", "", "x"))
        s.tick()
        self.assertEqual(names(), ["VK3A", "VK3AB", "VK3B-2", "VK3B-10"])       # a new one goes where it belongs
        self.assertEqual((s.whose()[1], t.currentRow()), ("VK3B-10", 3))
        s.sort_by(2)
        self.assertEqual((names()[0], t.horizontalHeaderItem(2).text()), ("VK3B-10", "From \u25be"))
        with mock.patch.object(record, "HOME", self.dir):
            s.save()
            d = record.folder("Logs")
            with open(os.path.join(d, sorted(os.listdir(d))[-1]), newline="") as f:
                rows = list(__import__("csv").reader(f))
        self.assertEqual((rows[0][2], rows[1][2]), ("From", "VK3B-10"))
        s.sort_by(2)
        self.assertEqual((names()[0], t.horizontalHeaderItem(2).text()), ("VK3AB", "From"))
        s.close_page()

    def test_lists_stay_where_you_scrolled_them(self):
        from spectrumdeck import signals_ui
        w, s = self.w, self.w.sig
        w.go_tab(3)
        s.halt()
        s.src = s.aprs
        with s.aprs.lock:
            s.aprs.log.clear()
            s.aprs.ids.clear()

        def add(n):
            s.aprs.add(("10:00:00", f"VK3AAA-{n}", "APRS", "WIDE1-1,WIDE2-1", "Status", "", f"a long message {n} " * 12))
            s.tick()
            self.app.processEvents()
        for n in range(60):
            add(n)
        w.resize(1280, 658)
        w.show()
        self.app.processEvents()
        t = s.current_table()
        for c in range(6):                          # wider than the window
            t.setColumnWidth(c, 300)
        self.app.processEvents()
        across, down = t.horizontalScrollBar(), t.verticalScrollBar()
        self.assertGreater(across.maximum(), 0)
        s.row_clicked(2, 0)
        t.setCurrentCell(2, 0)
        across.setValue(across.maximum())
        x = across.value()
        add(60)
        self.assertEqual((across.value(), down.value()), (x, 0))            # sideways it stays, and at the top the newest shows
        s.step(1)
        self.assertEqual(across.value(), x)
        down.setValue(20)
        top = s.rows()[20][2]
        add(61)
        self.assertEqual((s.rows()[down.value()][2], across.value()), (top, x))      # the rows you read don't move
        self.assertEqual(signals_ui.kept(2, list("abcd"), list("xabcd")), 3)
        self.assertEqual(signals_ui.kept(2, list("abcd"), list("dcbax")), 2)         # put in another order
        self.assertEqual(signals_ui.kept(2, list("abcd"), list("ab")), 2)
        s.close_page()

    def test_click_beside_a_scroll_handle(self):
        from PyQt6.QtCore import QPoint, Qt
        from PyQt6.QtTest import QTest
        from spectrumdeck import dialogs
        t = dialogs.table([f"Column {i}" for i in range(20)], None)
        dialogs.fill(t, [[f"{r} {c}" for c in range(20)] for r in range(200)])
        t.resize(500, 300)
        t.show()
        self.app.processEvents()
        left = Qt.MouseButton.LeftButton
        for b in (t.verticalScrollBar(), t.horizontalScrollBar()):
            end = QPoint(b.width() // 2, b.height() - 3) if b is t.verticalScrollBar() else QPoint(b.width() - 3, b.height() // 2)
            QTest.mouseClick(b, left, pos=end)
            self.assertEqual(b.value(), b.pageStep())
            QTest.mousePress(b, left, pos=end)
            for _ in range(200):
                b.page()                                                    # held down
            QTest.mouseRelease(b, left, pos=end)
            self.assertGreaterEqual(b.value(), b.maximum() - b.pageStep())
            self.assertFalse(b.timer.isActive())
            was = b.value()
            QTest.mouseClick(b, left, pos=QPoint(3, 3))
            self.assertEqual(b.value(), was - b.pageStep())
        t.close()

    def test_click_on_a_volume_bar(self):
        from PyQt6.QtCore import QPoint, Qt
        from PyQt6.QtTest import QTest
        w, left = self.w, Qt.MouseButton.LeftButton
        v, was = w.vol, w.vol.value()
        v.resize(216, 24)
        QTest.mouseClick(v, left, pos=QPoint(158, 12))
        self.assertAlmostEqual(v.value(), 75, delta=1)
        QTest.mouseClick(v, left, pos=QPoint(58, 2))                    # above the thin line counts too
        self.assertAlmostEqual(v.value(), 25, delta=1)
        QTest.mousePress(v, left, pos=QPoint(58, 12))
        QTest.mouseMove(v, QPoint(108, 12))
        QTest.mouseRelease(v, left, pos=QPoint(108, 12))
        self.assertAlmostEqual(v.value(), 50, delta=1)
        QTest.mouseClick(v, left, pos=QPoint(0, 12))
        self.assertEqual(v.value(), 0)
        QTest.mouseClick(v, left, pos=QPoint(215, 12))
        self.assertEqual(v.value(), 100)
        v.setValue(was)

    def test_acars_key(self):
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest
        w, s = self.w, self.w.sig
        w.go_tab(6)
        self.assertEqual(s.b_texts.text(), "Show ACARS (A)")
        QTest.keyClick(w, Qt.Key.Key_A)
        self.assertEqual((s.texting, s.b_texts.text()), (True, "Show ADS-B (A)"))
        QTest.keyClick(w, Qt.Key.Key_A)
        self.assertFalse(s.texting)
        s.close_page()

    def test_type_in_the_details(self):
        w, s = self.w, self.w.sig
        w.go_tab(7)
        s.halt()
        s.src = v = s.voice
        c = ch.Channel("ML TWR 118.7", 118.7e6, "AM")
        with mock.patch.object(v, "keys", lambda: ["k"]), mock.patch.object(v, "rows", lambda: [("10:00:00", c.name, "118.700", "3 s", "20 dB", "Melbourne", "Tower", "1", "", "")]), \
                mock.patch.object(v, "details", lambda k: [("Time", "10:00:00"), ("Channel", c.name)]):
            v.changed += 1
            s.tick()
            s.row_key = "k"
            s.show_facts()
            self.assertIn("Airport tower or ground", s.facts.toPlainText())
        v.changed += 1
        s.close_page()

    def test_a_click_on_the_iss_message(self):
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest
        w, s, t = self.w, self.w.sig, time.time()
        w.alerts.put("iss", 10)
        try:
            with mock.patch.object(w.iss, "look", lambda *a: (t, "ISS in 6 min")):
                w.show()
                w.go_tab(None)
                w.show_iss()
                self.assertEqual((w.iss_text.text(), w.iss_bar.isHidden()), ("ISS in 6 min", False))
                QTest.mouseClick(w.iss_text, Qt.MouseButton.LeftButton)
                self.assertEqual((s.tab, w.pages.currentIndex(), s.wanted), (10, 1, 25544))
                s.halt()
                s.src = s.sats
                rows = [{"id": n} for n in (7, 25544)]
                with mock.patch.object(s.sats, "listed", lambda: rows), mock.patch.object(s.sats, "rows", lambda: [("",) * len(s.sats.columns)] * 2), \
                        mock.patch.object(s.sats, "details", lambda k: [("Satellite", str(k))]), \
                        mock.patch.object(s.sats, "points", lambda: []):
                    s.sats.changed += 1
                    s.tick()
                    s.tick()
                    self.assertEqual((s.row_key, s.wanted, s.current_table().currentRow()), (25544, None, 1))
                self.assertFalse(w.iss_bar.isHidden())
                QTest.mouseClick(w.iss_x, Qt.MouseButton.LeftButton)
                w.show_iss()
                self.assertTrue(w.iss_bar.isHidden())               # for the rest of this pass
        finally:
            w.iss_off = w.alerts.put("iss", 0) or 0
            w.go_tab(None)
            w.hide()

    def test_iss_key(self):
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest
        w, s = self.w, self.w.sig
        w.go_tab(3)
        self.assertEqual((s.b_iss.text(), s.b_texts.isHidden(), w.engine.freq), ("Show ISS (A)", True, 145.175e6))
        QTest.keyClick(w, Qt.Key.Key_A)
        self.assertEqual((s.b_iss.text(), w.engine.freq, s.unread.channel), ("Show ground (A)", 145.825e6, 145.825e6))
        self.assertIn("145.825", s.aprs.listening)
        QTest.keyClick(w, Qt.Key.Key_A)
        self.assertEqual((s.b_iss.text(), w.engine.freq), ("Show ISS (A)", 145.175e6))
        s.select(3, 145.825e6)                                  # from the ISS channel in the list
        self.assertEqual(w.engine.freq, 145.825e6)
        s.select(3, 100e6)                                      # any other channel changes nothing
        self.assertEqual(w.engine.freq, 145.825e6)
        s.toggle_iss()
        w.go_tab(6)
        self.assertTrue(s.b_iss.isHidden())
        s.close_page()

    def test_colours_follow_the_sorted_rows(self):
        from spectrumdeck.dialogs import neon
        w, s = self.w, self.w.sig
        nets = [{"adapter": "a", "bssid": f"02:00:00:00:00:0{i}", "signal": x} for i, x in enumerate((90, 20, 60))]
        rows = [(f"net {i}", "1", 2412, "20 MHz", f"{n['signal']} %", "", n["bssid"], "a", "10:00:00", "", "") for i, n in enumerate(nets)]
        w.go_tab(0)
        s.halt()
        s.holder.setCurrentWidget(s.tables[s.wifi])
        with mock.patch.object(s.wifi, "networks", lambda: nets), mock.patch.object(s.wifi, "rows", lambda: rows), \
                mock.patch.object(s.wifi, "details", lambda k: [("Network", "x")]):
            s.sort_by(4)
            s.pick(s.listed[2])                                 # a picked row further down
            s.show_rows(s.wifi)
            t = s.tables[s.wifi]
            for r, x in enumerate((20, 60, 90)):
                self.assertEqual((t.item(r, 4).text(), t.item(r, 4).background().color()), (f"{x} %", neon(x / 100)))
            s.sorted.clear()
        s.close_page()

    def test_sort_a_sweep(self):
        w, s = self.w, self.w.sig
        s.tab = 5
        s.holder.setCurrentWidget(s.tables[None])
        s.swept = signals.SweepLog(430e6, 440e6)
        row = np.random.default_rng(1).normal(-90, 1, 2048).astype(np.float32)
        row[300:304], row[800:804], row[1500:1504] = -60, -40, -70
        for _ in range(5):
            s.swept.feed(row)
        s.fill_sweep()
        s.sort_by(2)
        s.sort_by(2)
        best = [float(r[2].split()[0]) for r in s.rows()]
        self.assertGreaterEqual(len(best), 3)
        self.assertEqual(best, sorted(best, reverse=True))
        s.row_clicked(0, 0)
        self.assertEqual(s.whose()[1], history.sweep_key(s.swept_rows[0]["f"]))
        self.assertAlmostEqual(float(s.rows()[0][0]), s.swept_rows[0]["f"] / 1e6, 3)
        s.sorted.clear()
        s.close_facts()

    def test_arrow_keys_in_a_sweep(self):
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest
        w, s = self.w, self.w.sig
        w.go_tab(5)
        s.halt()
        s.swept = signals.SweepLog(430e6, 440e6)
        row = np.random.default_rng(1).normal(-90, 1, 2048).astype(np.float32)
        for k in range(100, 1900, 300):
            row[k:k + 4] = -50
        for _ in range(5):
            s.swept.feed(row)
        s.fill_sweep()
        t = s.tables[None]
        n = t.rowCount()
        self.assertGreaterEqual(n, 5)
        for want in (0, 1, 2):
            QTest.keyClick(w, Qt.Key.Key_Down)
            s.fill_sweep()                              # a refresh in between changes nothing
            self.assertEqual((t.currentRow(), s.row_key), (want, history.sweep_key(s.swept_rows[want]["f"])))
        QTest.keyClick(w, Qt.Key.Key_Up)
        self.assertEqual(t.currentRow(), 1)
        s.swept_rows[2]["f"] = s.swept_rows[1]["f"] + 1000      # so close that they share a key
        for want in (2, 3):
            QTest.keyClick(w, Qt.Key.Key_Down)
            self.assertEqual(t.currentRow(), want)
        for _ in range(n + 3):
            QTest.keyClick(w, Qt.Key.Key_Down)
        self.assertEqual(t.currentRow(), n - 1)         # stops at the end
        s.close_facts()

    def test_country_of_a_place(self):
        from spectrumdeck import borders
        for want, lat, lon in (("AU", -37.81, 144.96), ("NZ", -36.85, 174.76), ("LS", -29.6, 28.2), ("ZA", -26.2, 28.0), ("DE", 52.52, 13.4), ("GB", 52.4, 1.2), ("IE", 52.1, -9.9),
                               ("US", 21.3, -157.86), ("FR", 48.85, 2.35), ("NO", 59.9, 10.75), ("PT", 38.7, -9.4), ("JP", 35.68, 139.69), ("SG", 1.3, 103.8), ("", -45.0, -120.0)):
            self.assertEqual(borders.country(lat, lon), want, (lat, lon))
        w, s = self.w, self.w.sig
        s.world.book.all = [dict(url="http://a.example:8073/", name="A", place="A", lat=52.52, lon=13.4, kind="KiwiSDR", version="1"),
                            dict(url="http://b.example:8073/", name="B", place="B", lat=-45.0, lon=-120.0, kind="KiwiSDR", version="1")]
        [time.sleep(0.05) for _ in range(100) if not s.world.codes()]
        self.assertEqual(s.world.codes(), {"http://a.example:8073/": "DE", "http://b.example:8073/": ""})
        self.assertIn(("Country", "Germany"), [(k, v.split(" (")[0]) for k, v in s.world.details("http://a.example:8073/")])
        got = stations.read([{"url": "http://x.example/s", "stationuuid": "1", "name": "X", "countrycode": "AU", "country": "Australia"}])
        s.stations.all = got
        self.assertEqual((s.stations.codes(), got[0]["country"]), ({"1": "AU"}, "Australia"))

    def test_kinds_of_aircraft_and_ships(self):
        from PyQt6.QtWidgets import QWidget
        from spectrumdeck import airsea, shapes
        reg = lambda m: f"{0x7C0000 + sum('ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789'.index(c) * 36 ** (2 - i) for i, c in enumerate(m)):06X}"
        with mock.patch.object(shapes, "_register", lambda: {"AAA": ("h", "R44"), "AAB": ("b", "B789"), "AAC": ("o", "")}):
            self.assertEqual(shapes.aircraft(reg("AAA"), "Large"), ("helicopter", "R44"))       # the register wins
            self.assertEqual(shapes.aircraft(reg("AAB")), ("plane-big", "B789"))
            self.assertEqual(shapes.aircraft("76CD01", "Heavy"), ("plane-big", ""))             # not Australian: what it sends
            self.assertEqual(shapes.aircraft("76CD01"), ("", ""))
            self.assertEqual(airsea.Adsb.what({"id": reg("AAA")}), "Helicopter (R44)")
            self.assertEqual(airsea.Adsb.what({"id": "76CD01", "category": "Service vehicle"}), "Service vehicle")
        kinds = {k for k, _ in shapes._register().values()}
        self.assertEqual(kinds, set(shapes.REGISTER))
        self.assertGreater(len(shapes._register()), 16000)
        used = set(shapes.REGISTER.values()) | set(shapes.SENT.values()) | set(shapes.SHIPS.values()) | {"buoy", "mast"}
        self.assertEqual(used, set(shapes.DRAWN))
        self.assertEqual(set(shapes.SHIPS) - set(airsea.SHIP.values()) - set(airsea.SPECIAL.values()), set())
        for name in shapes.DRAWN:
            self.assertFalse(shapes.icon(name).isNull(), name)
        self.assertIsNone(shapes.icon(""))
        w, s = self.w, self.w.sig
        t = time.time()
        for tab, src, more in ((6, s.adsb, dict(category="Helicopter", cpr={}, level=-20)), (8, s.ais, dict(type="Tanker"))):
            w.go_tab(tab)
            s.halt()
            s.src = src
            src.seen.clear()
            for k in ("76CD01", "76CD02"):
                src.seen[k] = {"id": k, "name": "X", "first": t, "t": t, "n": 1, "lat": -33.9, "lon": 151.2, "track": 90, **(more if k == "76CD01" else dict(cpr={}, level=-9))}
            src.changed += 1
            s.tick()
            self.assertEqual(list(s.map.shapes), ["76CD01"])                    # an unknown one has no drawing
            t0 = s.current_table()
            col = next(c for c in range(t0.columnCount()) if t0.horizontalHeaderItem(c).text() == ("Type" if tab == 6 else "Ship"))
            self.assertEqual([t0.item(r, col).icon().isNull() for r in range(2)], [s.listed[r] != "76CD01" for r in range(2)])
            QWidget.grab(s.map)
            src.seen.clear()
            s.close_page()

    def test_silence_closes_the_sound_output(self):
        from spectrumdeck import sdr
        log = []
        lib = mock.Mock()
        lib.pa_simple_write = mock.Mock(side_effect=lambda h, b, n, e: log.append("write") or 0)
        lib.pa_simple_free = mock.Mock(side_effect=lambda h: log.append("free"))
        with mock.patch.object(sdr.Audio, "library", staticmethod(lambda: lib)), mock.patch.object(sdr.Audio, "_open", lambda a, _: log.append("open") or 1), mock.patch.object(sdr.Audio, "IDLE", 0.3):
            a = sdr.Audio()
            a.start()
            t = time.time()
            for _ in range(4):
                a.push(bytes(4096))
            while a.q:
                time.sleep(0.005)
            self.assertGreater(time.time() - t, 0.1)            # silence is not swallowed faster than it lasts
            self.assertEqual(log, [])                           # and opens nothing
            a.push(b"\1\0" * 2048)
            time.sleep(0.15)
            a.push(bytes(4096))
            time.sleep(0.1)
            self.assertEqual(log, ["open", "write", "write"])   # a short pause leaves it open
            time.sleep(0.9)
            self.assertEqual(log[3:], ["free"])
            a.push(b"\1\0" * 2048)
            time.sleep(0.15)
            self.assertEqual(log[4:], ["open", "write"])
            time.sleep(0.4)
            log.clear()
            a.push(b"\1\0" * 2048)
            time.sleep(0.05)
            with mock.patch.object(sdr.Audio, "IDLE", 60):
                a.muted = True                                  # muted, it doesn't wait for that
                for _ in range(8):
                    a.push(bytes(4096))
                    time.sleep(0.05)
            self.assertEqual((log[0], log[-1], log.count("open"), log.count("free")), ("open", "free", 1, 1))
            a.alive = False
            a.ev.set()
            a.join(2)

    def test_arrow_keys_in_gps(self):
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest
        w, s = self.w, self.w.sig
        w.go_tab(9)
        s.halt()
        s.src = s.gps
        sats = [dict(system="GPS", n=n, db=50 - n, el=40, az=90, used=True) for n in range(1, 6)]
        with mock.patch.object(s.gps, "satellites", lambda: sorted(sats, key=lambda v: -v["db"])):
            s.gps.changed += 1
            s.tick()
            t = s.current_table()
            for want in (0, 1, 2):
                QTest.keyClick(w, Qt.Key.Key_Down)
                self.assertEqual((t.currentRow(), s.row_key), (want, ("GPS", want + 1)))
            sats[2]["db"] = 60                          # now the strongest: the mark goes with it
            s.gps.changed += 1
            s.tick()
            self.assertEqual((t.currentRow(), t.item(0, 1).text()), (0, "3"))
            QTest.keyClick(w, Qt.Key.Key_Down)
            self.assertEqual(s.row_key, ("GPS", 1))
            self.assertTrue(s.panel.isHidden())
        s.close_page()

    def test_band_sweep_details_open_with_enter(self):
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest
        w, s = self.w, self.w.sig
        w.go_tab(5)
        s.halt()
        s.close_facts()
        t0 = time.time()
        def found(f):
            return {"f": f, "bw": 12e3, "db": 20.0, "best": 20.0, "level": -50.0, "count": 5, "first": t0, "last": t0, "up": 20.0, "on": True}
        real = s.swept.rows
        try:
            s.swept.seen = [found(430e6 + 1e5 * i) for i in range(30)]
            with mock.patch.object(s.swept, "rows", lambda listed, before=None: [[f"{v['f'] / 1e6:.3f}"] + ["x"] * (len(s.swept.columns) - 1) for v in s.swept.seen]):
                s.fill_sweep()
                t = s.current_table()
                QTest.keyClick(w, Qt.Key.Key_Return)
                self.assertTrue(s.panel.isHidden())                 # nothing picked yet
                QTest.keyClick(w, Qt.Key.Key_Down)
                self.assertEqual(s.row_key, history.sweep_key(430e6))
                self.assertTrue(s.panel.isHidden())
                s.row_clicked(2, 0)
                self.assertTrue(s.panel.isHidden())
                self.assertEqual(s.whose()[:2], ("Band sweep", history.sweep_key(430.2e6)))     # T still opens the comment
                QTest.keyClick(w, Qt.Key.Key_Return)
                self.assertFalse(s.panel.isHidden())
                s.fill_sweep()
                self.assertFalse(s.panel.isHidden())
                QTest.keyClick(w, Qt.Key.Key_Return)
                self.assertTrue(s.panel.isHidden())
                self.assertEqual(s.row_key, history.sweep_key(430.2e6))                         # still picked
                s.fill_sweep()
                self.assertTrue(s.panel.isHidden())
                s.swept.seen = [found(420e6 + 1e5 * i) for i in range(20)] + s.swept.seen       # new ones above it
                s.fill_sweep()
                at, bar = t.currentRow(), t.verticalScrollBar()
                self.assertEqual(at, 22)
                self.assertTrue(bar.value() <= at < bar.value() + bar.pageStep(), (at, bar.value(), bar.pageStep()))
        finally:
            s.swept.seen = []
            s.swept.rows = real
            s.close_page()

    def test_lists_remember_the_last_pick(self):
        from spectrumdeck import signals_ui
        w, s = self.w, self.w.sig
        saved = []
        w.go_tab(None)
        self.addCleanup(w.settings.pop, "picks", None)
        with mock.patch.object(w, "save_settings", lambda: saved.append(json.loads(json.dumps(w.settings["picks"])))), \
                mock.patch.object(s, "tab_for", lambda c: None), mock.patch.object(signals_ui.devices, "usb_has", lambda *a: False):
            for tab, k in ((5, 1), (4, 3), (10, 2), (11, 1), (2, 1)):
                w.go_tab(tab)
                want = s.opts.itemText(k)
                s.opts.setCurrentIndex(k)
                s.option()
                self.assertEqual(saved[-1][s.TABS[tab]], want)
                w.go_tab(None)
                s.opts.clear()
                w.go_tab(tab)                                   # each tab has its own
                self.assertEqual(s.opts.currentText(), want)
                w.go_tab(None)
            w.settings["picks"]["Sub-GHz"] = "a band of an older version"
            w.settings["picks"]["Band sweep"] = next(n for n, _, b in signals.SWEEPS if b > 1766e6)     # for a HackRF, which is unplugged
            for tab in (4, 5):
                w.go_tab(tab)
                self.assertEqual(s.opts.currentIndex(), 0)
                w.go_tab(None)
            self.assertIn("Band sweep", w.settings["picks"])    # and is back when the HackRF is
            w.settings["picks"]["Sub-GHz"] = signals_ui.ISM[1][0]
        with mock.patch.object(s, "tab_for", lambda c: 4), mock.patch.object(w.engine, "freq", signals_ui.ISM[3][1]):
            s.open(4)                                           # a channel on the main screen goes first
            self.assertEqual(s.opts.currentIndex(), 3)
            w.go_tab(None)

    def test_sweep_above_the_sdr_needs_a_hackrf(self):
        from spectrumdeck import signals_ui
        s = self.w.sig
        with mock.patch.object(signals_ui.devices, "usb_has", lambda *a: False):
            s.sweep(2.4e9, 2.5e9)
        self.assertIn("HackRF", s.message)
        s.message = ""

    def test_waterfall_ring(self):
        """The newest row is on top, the older ones below it in order, also after the ring has gone round."""
        from PyQt6.QtGui import QImage
        from spectrumdeck.dsp import FFT_N
        from spectrumdeck.ui import View, Waterfall
        view = View()
        fall = Waterfall(view)
        fall.resize(64, 10)
        for k in range(23):
            fall.feed(np.full(FFT_N, -90.0 + 1.5 * k, np.float32), view.lo, view.fs, -90.0)
        im = QImage(64, 10, QImage.Format.Format_RGB32)
        fall.render(im)
        seen = [im.pixel(40, y) for y in range(10)]
        self.assertNotEqual(fall.top, 0)
        self.assertEqual(seen, [int(x) for x in np.roll(fall.img, -fall.top, axis=0)[:, 40]])
        fresh = Waterfall(view)
        fresh.resize(64, 10)
        fresh.rows.extend(list(fall.rows)[1:])
        fresh.feed(np.full(FFT_N, -90.0 + 1.5 * 22, np.float32), view.lo, view.fs, -90.0)       # drawn afresh, it looks the same
        im2 = QImage(64, 10, QImage.Format.Format_RGB32)
        fresh.render(im2)
        self.assertEqual(seen, [im2.pixel(40, y) for y in range(10)])
        self.assertEqual(len(set(seen)), 10)

    def test_the_radio_comes_before_drawing(self):
        w, e = self.w, self.w.engine
        frame = {"freq": e.freq, "psd": np.full(2048, -90.0, np.float32), "lo": e.lo, "fs": e.fs, "floor": -90.0, "level": -90.0, "snr": 0.0, "open": False,
                 "clip": 0.0, "adc": -40.0, "near": {}, "audio": np.zeros(2048), "dev": None, "ferr": None, "tone": None}
        from spectrumdeck.dsp import FFT_N
        frame["psd"] = np.full(FFT_N, -90.0, np.float32)
        with mock.patch.object(w.plot, "update") as drawn:
            for waiting, ago, times in ((0, 0, 1), (4, 0, 1), (4, 1, 2), (2, 0, 3)):
                e.blocks.extend([None] * waiting)
                w.drawn = time.time() - ago
                e.frames.append(dict(frame))
                w.tick()
                e.blocks.clear()
                self.assertEqual(drawn.call_count, times)
        self.assertEqual(len(w.fall.rows), 4)                   # nothing is missing from the history

    def test_space_listens(self):
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest
        w, s = self.w, self.w.sig
        heard = []
        with mock.patch.object(s, "tune", heard.append), mock.patch.object(w, "toggle_scan", lambda: heard.append("scan")), mock.patch.object(s, "visit", heard.append):
            w.go_tab(5)
            s.halt()
            s.swept_rows = [{"f": 433.92e6}, {"f": 434.42e6}]
            s.row_key = None
            QTest.keyClick(w, Qt.Key.Key_Space)
            self.assertEqual(heard, [])
            self.assertIn("Pick a row", s.message)
            s.row_key = history.sweep_key(434.42e6)
            QTest.keyClick(w, Qt.Key.Key_Space)
            self.assertEqual(heard, [434.42e6])
            w.go_tab(11)
            s.halt()
            s.src = s.finder
            s.listed, s.row_key = ["a", "b"], "b"
            with mock.patch.dict(s.finder.seen, {"b": {"f": 148.5e6}}):
                QTest.keyClick(w, Qt.Key.Key_Space)
            self.assertEqual(heard[1:], [148.5e6])
            w.go_tab(12)
            s.halt()
            s.listed, s.row_key = ["http://a.example/"], "http://a.example/"
            with mock.patch.object(s, "pick"):
                QTest.keyClick(w, Qt.Key.Key_Space)
                self.assertEqual(heard[2:], ["http://a.example/"])
                with mock.patch.object(type(s.far), "now", "http://a.example/"):
                    QTest.keyClick(w, Qt.Key.Key_Space)
            w.go_tab(6)
            QTest.keyClick(w, Qt.Key.Key_Space)             # nothing to listen to in ADS-B
            self.assertEqual(len(heard), 3)
            w.go_tab(None)
            QTest.keyClick(w, Qt.Key.Key_Space)
            self.assertEqual(heard[3:], ["scan"])

    def test_arrow_keys_in_ais(self):
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest
        w, s = self.w, self.w.sig
        w.go_tab(8)
        s.halt()
        s.src = s.ais
        t = time.time()
        ship = lambda n: {"id": f"50300000{n}", "name": f"SHIP {n}", "first": t, "t": t, "n": 3, "lat": -38.0, "lon": 144.9 + n / 100}
        s.ais.seen.clear()
        for n in (1, 2, 3):
            s.ais.seen[f"50300000{n}"] = ship(n)
        s.ais.changed += 1
        s.tick()
        QTest.keyClick(w, Qt.Key.Key_Up)
        self.assertEqual(s.current_table().currentRow(), 0)             # the first one is picked by itself
        for want in (1, 2, 2):
            QTest.keyClick(w, Qt.Key.Key_Down)
            self.assertEqual((s.current_table().currentRow(), s.row_key), (want, s.listed[want]))
        picked = s.row_key
        s.ais.seen["503000004"] = ship(4)
        s.ais.changed += 1
        s.tick()
        self.assertEqual((s.row_key, s.listed[s.current_table().currentRow()]), (picked, picked))
        s.ais.seen.clear()
        s.close_page()

    def test_messages_come_back_after_a_restart(self):
        w, s = self.w, self.w.sig
        w.history.clear()
        t = time.time()
        w.history.save([], [(t - 86400 * k, "APRS", f"VK3AA{k}", {"From": f"VK3AA{k}", "To": "APRS", "Kind": "Status", "Content": f"day {k}"}) for k in (400, 2, 1)])
        w.history.q.join()
        new = signals.Aprs()
        new.add(("10:00:00", "VK3NEW", "APRS", "", "Status", "", "today"))
        new.restore(w.history.last_ones("APRS", signals.HEARD))
        rows = new.rows()
        self.assertEqual([r[2] for r in rows], ["VK3NEW", "VK3AA1", "VK3AA2", "VK3AA400"])      # the newest on top
        self.assertEqual([r[1] for r in rows[:2]], [time.strftime("%d %b", time.localtime(t - 86400 * k)) if time.localtime(t - 86400 * k).tm_year == time.localtime(t).tm_year
                                                    else time.strftime("%d %b %Y", time.localtime(t - 86400 * k)) for k in (0, 1)])
        self.assertRegex(rows[3][1], r"^\d\d \w{3} \d{4}$")
        self.assertEqual((len(rows[1]), rows[1][3], rows[1][8]), (len(new.columns), "day 1", "day 1"))
        self.assertEqual(len(new.fresh), 1)                             # the old ones are not saved a second time
        self.assertEqual(dict(new.details(-1))["From"], "VK3AA1")
        self.assertEqual(history.packet("APRS", rows[1])[0], "VK3AA1")
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest
        for tab, x in ((3, s.aprs), (2, s.lora)):               # the arrow keys go from the new ones on into the old ones
            x.forget()
            x.log.clear()
            x.ids.clear()
            x.add(("10:00:00", "NEW", "All", "", "Status", "", "today", "")[:7 if tab == 3 else 8])
            x.restore([(t - 86400 * k, {"From": f"OLD{k}"}) for k in (1, 2, 3)])
            w.go_tab(tab)
            s.halt()
            s.src = x
            s.tick()
            for want in ("NEW", "OLD1", "OLD2", "OLD3", "OLD3"):
                QTest.keyClick(w, Qt.Key.Key_Down)
                self.assertEqual((dict(x.details(s.row_key))["From"], s.rows()[s.current_table().currentRow()][2]), (want, want))
            QTest.keyClick(w, Qt.Key.Key_Up)
            self.assertEqual(dict(x.details(s.row_key))["From"], "OLD2")
            s.close_page()
        with mock.patch.object(s, "aprs", new):
            s.sorted[new] = (0, False)
            self.assertEqual(s.places(new, rows, new.keys()), [3, 2, 1, 0])     # the oldest first, whatever the time of day
            s.sorted.pop(new)
        new.forget()
        self.assertEqual([r[2] for r in new.rows()], ["VK3NEW"])
        lora = signals.Lora()
        lora.add(("10:00:00", "Node", "Everyone", "", "Message", "hi", "-90 dBm", "5 dB"))
        self.assertEqual(history.packet("LoRa", lora.rows()[0]), ("Node", "Node", "", "-90 dBm"))
        w.history.clear()

    def test_comment_on_a_swept_signal(self):
        w, s = self.w, self.w.sig
        w.sig.tab = 5
        s.holder.setCurrentWidget(s.tables[None])
        s.swept = signals.SweepLog(430e6, 440e6)
        row = np.random.default_rng(1).normal(-90, 1, 2048).astype(np.float32)
        row[800:804] = -50
        for _ in range(5):
            s.swept.feed(row)
        s.fill_sweep()
        s.row_clicked(0, 0)
        tab, key, _ = s.whose()
        self.assertEqual(tab, "Band sweep")
        self.assertTrue(s.panel.isHidden())
        s.toggle_facts()
        self.assertFalse(s.panel.isHidden())
        self.assertTrue(w.history.set_comment(tab, key, "x", "gate remote"))
        self.assertEqual(w.about(float(key) * 1e6), "gate remote")
        self.assertEqual(s.with_comments(["a"], [["1"]]), (["a", "Comment"], [["1", "gate remote"]]))
        w.history.set_comment(tab, key, "x", "")
        s.close_facts()

    def test_history_window(self):
        from spectrumdeck.dialogs import HistoryBox
        w = self.w
        w.history.clear()
        w.sig.aprs.add(("10:00:00", "VK3AAA-9", "APRS", "", "Status", "", "hello"))
        self.assertTrue(set(w.sig.sources().values()) >= {s for s in w.sig.tables if s not in (None, w.sig.sats, w.sig.world, w.sig.stations)})        # no tab is forgotten
        with mock.patch.object(record, "HOME", self.dir):
            b = HistoryBox(w)
            self.assertEqual(b.tables[0].item(0, 1).text(), "VK3AAA-9")
            b.what.setCurrentIndex(1)
            self.assertIn("hello", b.tables[1].item(0, 3).text())
            b.export_all()
            w.sig.aprs.add(("10:00:01", "VK3BBB", "APRS", "", "Status", "", "bye"))
            b.export()
            self.assertEqual(len(os.listdir(record.folder("Logs"))), 3)     # every export is a new file
        w.history.clear()

    def test_what_the_app_does_by_itself_is_shown(self):
        import re
        from dataclasses import replace
        w = self.w
        e = w.engine
        words = lambda: re.sub("<[^>]+>", "", w.info_l.text()).replace("&nbsp;", " ")
        w.resize(1280, 658)
        w.show()
        self.app.processEvents()
        e.set_gain("auto", 328)
        w.tune_free(104.3e6, "WFM")
        w.labels(None)
        self.assertIn("Auto gain 32.8 dB", words())
        self.assertIn("Squelch not used", words())
        e.set_gain("hand", 87)
        w.labels(None)
        self.assertRegex(words(), r"(^|  )Gain 8\.7 dB")
        w.go(0)
        c = w.chans[0]
        w.chans[0] = replace(c, comment="<b>A long note</b> " * 30)
        w.labels(None)
        self.assertIn("&lt;b&gt;A long", w.info_l.text())       # a note is only text, and it leaves room for the gain
        self.assertIn("Gain 8.7 dB", words())
        w.chans[0] = replace(c, name="Short")
        w.labels(None)
        self.assertEqual(w.list_l.text(), ch.title(c.path))     # its list, beside the name
        w.chans[0] = replace(c, name="A very long name of a channel that needs all the room there is " * 3)
        w.labels(None)
        self.assertEqual((w.list_l.text(), w.list_l.width()), ("", 0))
        w.chans[0] = c
        with mock.patch.object(e, "radio_on", False):
            w.labels(None)
            self.assertNotIn("ain", words())
        e.set_gain("auto", 328)

    def test_sorting_in_setup(self):
        """A click on a column's name, and the picked row still stands for the same thing."""
        from spectrumdeck import dialogs, setup
        w = self.w
        column = lambda t, c: [t.item(r, c).text() for r in range(t.rowCount())]
        click = lambda t, c: t.horizontalHeader().sectionClicked.emit(c)
        home = self.dir + "/sorting"
        with mock.patch.object(record, "HOME", home):
            for i, (name, size) in enumerate((("b", 2_500_000), ("c", 900), ("a", 90_000))):
                path = os.path.join(record.folder("Logs"), f"{name}.csv")
                with open(path, "wb") as f:
                    f.write(b"x" * size)
                os.utime(path, (1e9 + i, 1e9 + i))
            b = dialogs.RecordingsBox(w)
            self.assertEqual(column(b.t, 0), ["a.csv", "c.csv", "b.csv"])       # newest first
            b.t.setCurrentCell(1, 0)
            click(b.t, 2)
            self.assertEqual(column(b.t, 0), ["c.csv", "a.csv", "b.csv"])       # kB before MB
            self.assertEqual(b.chosen()[1], "c.csv")
            click(b.t, 2)
            self.assertEqual((column(b.t, 0), b.chosen()[1], b.t.currentRow()), (["b.csv", "a.csv", "c.csv"], "c.csv", 2))
            self.assertTrue(b.t.horizontalHeaderItem(2).text().endswith("\u25be"))
            click(b.t, 2)
            self.assertEqual((column(b.t, 0), b.t.horizontalHeaderItem(2).text()), (["a.csv", "c.csv", "b.csv"], "Size"))
        w.history.clear()
        with mock.patch.object(dialogs.HistoryBox, "SHOWN", 2):
            for n in ("VK3CCC", "VK3AAA", "VK3BBB"):
                w.sig.aprs.add(("10:00:00", n, "APRS", "", "Status", "", "hello"))
            b = dialogs.HistoryBox(w)
            click(b.tables[0], 1)
            self.assertEqual(column(b.tables[0], 1), ["VK3AAA", "VK3BBB"])      # out of all of them, not only the newest
            self.assertEqual([k[2] for k in b.keys], ["VK3AAA", "VK3BBB"])
            b.what.setCurrentIndex(1)
            click(b.tables[1], 2)
            self.assertEqual(column(b.tables[1], 2), ["VK3AAA", "VK3BBB"])
        w.history.clear()
        b = dialogs.ListsBox(w)
        click(b.t, 0)
        click(b.t, 0)
        self.assertEqual(column(b.t, 0), b.shown)
        self.assertEqual(b.shown, sorted(b.names, key=str.casefold, reverse=True))
        b.t.setCurrentCell(0, 0)
        self.assertEqual(b.chosen()[0], b.shown[0])
        self.assertEqual(b.names[-1], dialogs.hints.LIST)       # Import counts on it
        b = setup.EditBox(w)
        c = b.c
        b.name.setText("half typed")
        click(b.t, 0)
        self.assertEqual((b.name.text(), b.c, b.chans[b.t.currentRow()]), ("half typed", c, c))
        self.assertEqual(column(b.t, 0), [x.name for x in b.chans])
        b.new()
        click(b.t, 0)
        self.assertIsNone(b.c)
        b.t.setCurrentCell(0, 0)
        self.assertEqual(b.c, b.chans[0])
        b = dialogs.SignalsBox(w, "Demo", [("Voice", 145.8e6, "FM", "x", True), ("Voice", 14.2e6, "USB", "y", True)])
        click(b.t, 1)
        b.t.setCurrentCell(0, 0)
        b.go()
        self.assertEqual(b.choice[1], 14.2e6)

    def test_arrows_skip_what_the_sdr_cannot_receive(self):
        w, seen = self.w, []
        for d in (1, 1, 1, -1, -1, -1):
            w.move(d)
            c = w.chan()
            self.assertEqual(c.freq, w.engine.freq)             # name and frequency always belong together
            seen.append(c.name)
        self.assertEqual(seen, ["National", "Melbourne", "Gippsland", "Melbourne", "National", "Gippsland"])

    def test_clicking_one_it_cannot_receive_changes_nothing(self):
        self.w.go(2)
        self.assertEqual((self.w.chan().name, self.w.engine.freq), ("Gippsland", 531e3))
        self.assertIn("outside", self.w.notice)

    def test_hiding_them(self):
        self.w.toggle_hidden()
        self.assertEqual([self.w.chans[i].name for i in self.w.order], ["Gippsland", "National", "Melbourne"])
        self.w.toggle_hidden()
        self.assertEqual(len(self.w.order), 5)

    def test_flat_noise(self):
        from spectrumdeck import dsp
        for fs in (1200000, 2400000):
            add = dsp.flatten(fs)
            self.assertEqual((len(add), add[len(add) // 2]), (dsp.FFT_N, 0))
            self.assertTrue(2 < add[0] < 6 and add[0] == add[-1])
        self.assertFalse(dsp.flatten(0).any())

V4 = (0, "RTLSDRBlog", "Blog V4", "00000001")
NANO = (0, "Realtek", "RTL2838UHIDIR", "00000001")


class WithoutBoard(unittest.TestCase):
    """A Raspberry Pi or another computer without the AIO v2 board."""
    def setUp(self):
        self.usb = []
        for p in (mock.patch.object(devices, "_board", [False]), mock.patch.object(shutil, "which", lambda *a, **k: None),
                  mock.patch.object(devices.RtlSdr, "found", classmethod(lambda c: list(self.usb))), mock.patch.object(devices, "usb_has", lambda *a: False),
                  mock.patch.object(devices, "NAMES", {}), mock.patch.object(gps, "usb_ports", lambda: list(self.serial))):
            p.start()
            self.addCleanup(p.stop)
        self.serial = []

    open_box = Window.open_box

    def make(self, **settings):
        Window.setUp(self)
        self.w.settings.update(settings)
        self.w.settings.pop("gps_port")
        self.w.sig.gps.port = None
        return self.w

    def tearDown(self):
        if hasattr(self, "w"):
            Window.tearDown(self)

    def engine(self, source="internal"):
        from spectrumdeck.sdr import Engine
        return Engine(source=source)

    def test_it_takes_the_radio_that_is_there(self):
        from spectrumdeck.devices import SdrError
        e = self.engine()
        with self.assertRaisesRegex(SdrError, "Plug one into a USB socket"):
            e._session()
        self.usb = [NANO]
        e._find_radio()
        self.assertEqual(e.source, "rtl:00000001|RTL2838UHIDIR")
        self.assertTrue(e.dev.present())

    def test_v4_and_nesdr_share_a_serial_but_are_not_mixed_up(self):
        self.usb = [NANO, (1, *V4[1:])]
        self.assertEqual(devices.make("rtl:00000001|Blog V4")._pick()[0], 1)
        self.assertEqual(devices.make("rtl:00000001|RTL2838UHIDIR")._pick()[0], 0)
        e = self.engine("rtl:00000001|Blog V4")
        self.usb = [NANO]                               # swapped while it was receiving: a loose plug gets a moment, another radio is taken after that
        e.had = True
        for want in ("rtl:00000001|Blog V4", "rtl:00000001|Blog V4", "rtl:00000001|RTL2838UHIDIR"):
            e._find_radio()
            self.assertEqual(e.source, want)

    def test_settings_from_before(self):
        self.usb = [V4]
        e = self.engine("rtl:00000001")
        e._find_radio()
        self.assertEqual((e.source, e.dev.product), ("rtl:00000001|Blog V4", "Blog V4"))

    def test_a_uconsole_keeps_the_radio_you_chose(self):
        devices._board[0] = True
        self.usb = [NANO]
        e = self.engine("rtl:00000001|Blog V4")
        for _ in range(5):
            e._find_radio()
        self.assertEqual(e.source, "rtl:00000001|Blog V4")
        self.assertEqual(devices.choices()[0][0], "internal")

    def test_naming_a_radio(self):
        self.usb = [NANO]
        w = self.make()
        w.engine._find_radio()
        page = self.open_box("SDR").now
        page.found = devices.choices()
        page.show_rows()
        self.assertEqual(page.keys, ["rtl:00000001|RTL2838UHIDIR", "rtlhf:00000001|RTL2838UHIDIR"])       # no AIO v2 in the list
        page.t.setCurrentCell(0, 0)
        with mock.patch("spectrumdeck.setup.QInputDialog.getText", return_value=("  NESDR,  Nano 3 ", True)):
            page.name()
        page.found = devices.choices()
        w.settings["sdrs"].pop("rtlhf:00000001|RTL2838UHIDIR")
        page.show_rows()
        self.assertEqual((page.keys, page.t.item(0, 1).text(), page.t.item(0, 2).text()), (["rtl:00000001|RTL2838UHIDIR"], "NESDR, Nano 3", "24 to 1766 MHz"))
        self.assertEqual((w.engine.dev.name, w.settings["sdr_names"]), ("NESDR, Nano 3", {"00000001|RTL2838UHIDIR": "NESDR, Nano 3"}))
        self.usb = [V4]
        self.assertIn("RTL-SDR Blog V4", devices.choices()[0][1])
        self.usb = [NANO]
        page.call("00000001|RTL2838UHIDIR", "")
        self.assertIn("USB RTL-SDR", devices.choices()[0][1])

    def test_the_window_follows_the_radio(self):
        self.usb = [V4]
        w = self.make()
        w.engine._find_radio()
        w.engine.running = True
        w.engine.dev.name = "RTL-SDR Blog V4"
        w.tick()
        self.assertEqual((w.settings["source"], w.notice), ("rtl:00000001|Blog V4", "Receiving with RTL-SDR Blog V4."))

    def test_no_lora_tab(self):
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest
        w = self.make()
        self.assertNotIn(2, w.tabs)
        self.assertEqual(len(w.tabs), 13)
        QTest.keyClick(w, Qt.Key.Key_F12)
        self.assertEqual(w.pages.currentIndex(), 0)
        self.assertIn("AIO v2", w.notice)
        with mock.patch.object(w, "go_tab") as go:
            w.step_tab(-1)
        go.assert_called_with(3)
        c = ch.Channel("Mesh", 916.575e6, "NFM", comment="LoRa mesh: here")
        with mock.patch.object(w, "chan", lambda: c), mock.patch.object(w, "tuned_known", lambda: None):
            w.open_signals()
        self.assertEqual(w.pages.currentIndex(), 0)

    def test_place_and_map_offer(self):
        w = self.make()
        s = w.sig
        with mock.patch.object(s, "begin"), mock.patch.object(s, "halt"):
            s.message, s.sweeping, s.back = "", False, (100e6, "FM", None)
            w.pages.setCurrentIndex(1)
            for i, place in ((6, True), (3, True), (8, True), (10, False), (9, False)):
                s.select(i)
                self.assertEqual((not s.map.bar[5].isHidden(), not s.map.offer.isHidden()), (place, place and not maps.saved()), i)
            s.select(6)
        with mock.patch("spectrumdeck.signals_ui.QInputDialog.getItem", return_value=("Perth", True)):
            s.map.bar[5].click()
        self.assertEqual(w.settings["place"], [-31.9523, 115.8613])
        self.assertEqual(s.map.me[:2], (-31.9523, 115.8613))
        with mock.patch("spectrumdeck.mapview.MapsBox") as box:
            s.map.b_get.click()
        self.assertTrue(box.call_args[0][2])
        s.map.no_map()
        self.assertTrue(s.map.offer.isHidden())

    def test_map_buttons_never_leave_the_map(self):
        w = self.make()
        m = w.sig.map
        m.placing(True)
        for wide in (900, 640, 420, 330, 260):
            m.resize(wide, 300)
            m.lay()
            row = [b.geometry() for b in m.bar if not b.isHidden()]
            self.assertGreaterEqual(row[0].left(), 0, wide)
            self.assertTrue(all(a.right() < b.left() for a, b in zip(row, row[1:])), wide)
            if wide >= 640:
                self.assertEqual(len({r.width() for r in row[2:]}), 1)

    def test_bottom_row_on_small_screens(self):
        w = self.make()
        w.show()
        for wide in (1280, 1024, 900):
            w.resize(wide, 600)
            self.app.processEvents()
            w.labels(None)
            self.app.processEvents()
            row = sorted((b for b in w.low if b.isVisible()), key=lambda b: b.x())
            self.assertEqual(len(row), 9)
            self.assertEqual(len({b.width() for b in row}), 1)
            self.assertTrue(all(a.geometry().right() < b.x() for a, b in zip(row, row[1:])), wide)
            self.assertGreater(w.vol_l.x(), row[-1].geometry().right())
            self.assertGreaterEqual(w.vol.width(), 50)
            self.assertLessEqual(w.b_mute.geometry().right(), wide)
        w.hide()

    def test_buttons_under_the_tables_on_small_screens(self):
        w = self.make()
        s = w.sig
        w.show()
        with mock.patch.object(s, "begin"), mock.patch.object(s, "halt"):
            s.message, s.sweeping, s.back = "", False, (100e6, "FM", None)
            w.pages.setCurrentIndex(1)
            for wide in (1024, 900, 1280):
                w.resize(wide, 600)
                for i in (6, 9, 10, 12):
                    s.select(i)
                    for b in (s.b_next, s.b_skip, s.b_rec, s.b_hold):
                        b.setVisible(b is s.b_rec and i == 12)
                    self.app.processEvents()
                    s.even_buttons()            # as tick() does
                    self.app.processEvents()
                    row = sorted((b for b in s.foot if b.isVisible()), key=lambda b: b.x())
                    self.assertEqual(len({b.width() for b in row}), 1)
                    self.assertTrue(all(a.geometry().right() < b.x() for a, b in zip(row, row[1:])), (wide, i))
                    self.assertLess(row[-1].geometry().right(), wide, (wide, i))
        w.hide()

    def test_gps_on_usb(self):
        """A real NMEA stream through a pseudo terminal. A port that doesn't say it is a GPS is never opened by itself."""
        import pty
        a, b = pty.openpty()
        path = os.ttyname(b)
        self.serial = [("/dev/zigbee", "Zigbee stick (ttyUSB0)", False)]
        g = gps.Gps()
        g.port, opened = None, []
        real = g.from_port
        g.from_port = lambda p, speed: opened.append(p) or real(p, speed)
        g.start()
        time.sleep(0.4)
        self.assertEqual((g.note, opened), ("No GPS found. Plug a USB GPS in, or pick its port in the list (C).", []))
        self.serial.append((path, "u-blox 7 (ttyACM0)", True))
        body = "GPGGA,010203.00,3748.816,S,14457.786,E,1,08,0.9,30.0,M,0.0,M,,"
        total = 0
        for c in body:
            total ^= ord(c)
        end = time.time() + 6
        while time.time() < end and not g.fixed():
            os.write(a, f"${body}*{total:02X}\r\n".encode())
            time.sleep(0.1)
        self.assertTrue(g.fixed())
        self.assertAlmostEqual(g.place()[0], -37.8136, places=3)
        self.assertEqual(set(opened), {path})
        g.stop()
        g.thread.join(3)
        os.close(a)
        os.close(b)

    def test_gps_list(self):
        w = self.make()
        s = w.sig
        self.serial = [("/dev/serial/by-id/x", "CP2102 (ttyUSB0)", False)]
        with mock.patch.object(s, "begin"), mock.patch.object(s, "halt"), mock.patch("os.path.exists", lambda p: False):
            s.message, s.sweeping, s.back = "", False, (100e6, "FM", None)
            w.pages.setCurrentIndex(1)
            s.select(9)
            self.assertEqual([s.opts.itemText(i) for i in range(s.opts.count())], ["Find the GPS by itself", "CP2102 (ttyUSB0)"])
            s.opts.setCurrentIndex(1)
            s.option()
            self.assertEqual((s.gps.port, w.settings["gps_port"]), ("/dev/serial/by-id/x",) * 2)
            self.serial = []
            s.look_for_ports()
            self.assertTrue(s.opts.isHidden())

    def test_an_adapter_plugged_in_later(self):
        """The Wi-Fi and Bluetooth tabs notice it by themselves, keep your choice, and leave monitor mode alone."""
        s, inside, usb = self.make().sig, ("wlan0", "Built-in"), ("wlan1", "AC1200")
        self.w.pages.setCurrentIndex(1)
        s.back = 100e6, "FM", None
        for tab, name, src in ((0, "wifi_adapters", s.wifi), (1, "bluetooth_adapters", s.bt)):
            here, runs = [[inside]], []

            def run(src=src, runs=runs):
                runs.append(list(src.radios))
                src.halt.wait()

            def look(times=2):
                for _ in range(times):
                    s.ported = 0
                    s.tick()
            listed = lambda: [s.opts.itemText(i) for i in range(s.opts.count())]
            with mock.patch.object(signals, name, lambda: list(here[0])), mock.patch.object(src, "run", run):
                s.select(tab)
                look()
                self.assertTrue(s.opts.isHidden())
                here[0] = [inside, ("wlan9", "USB adapter")]        # its name for a moment, before the system renames it
                look(1)
                here[0] = [inside, usb]
                look(1)
                self.assertEqual(src.radios, [inside])
                look(1)
                self.assertEqual((listed(), s.opts.currentIndex(), src.radios, s.message), (["Both adapters together", "Built-in only", "AC1200 only"], 0, [inside, usb], "Plugged in: AC1200"))
                self.assertFalse(s.opts.isHidden())
                s.opts.setCurrentIndex(2)
                s.option()
                self.assertEqual(src.radios, [usb])
                here[0] = [inside]
                look()
                self.assertEqual((src.radios, s.message, s.opts.isHidden()), ([inside], "Unplugged: AC1200", True))
                here[0] = [inside, usb]
                look()
                self.assertEqual((s.opts.currentText(), src.radios), ("AC1200 only", [usb]))      # as it was picked before
                s.halt()
                here[0] = [inside]
                look()
                self.assertEqual((s.src, src.running, s.opts.isHidden()), (None, False, True))    # stopped by hand: it stays off
                s.begin()
                self.assertEqual(src.radios, [inside])
                if tab == 0:
                    with mock.patch.object(s.monitor, "run", lambda: s.monitor.halt.wait()):
                        here[0] = [inside, usb]
                        s.b_mon.click()
                        self.assertEqual(s.monitor.radios, [usb])
                        s.monitor.using = usb
                        s.monitor.take({"ap": {}, "sta": {}, "frames": {}})
                        self.assertIn("using the AC1200", s.monitor.note)
                        here[0] = [inside]                          # the system hides it while it listens
                        look()
                        self.assertIs(s.src, s.monitor)
                        here[0] = [inside, usb]
                        s.b_mon.click()
                        look()
                        self.assertEqual(len(listed()), 3)
                here[0] = []
                s.select(tab)
                src.stop()
                src.failed = True                                   # none at the start
                here[0] = [usb]
                look()
                self.assertEqual((src.radios, src.running), ([usb], True))
                s.halt()

    def test_monitor_mode_shows_its_adapter(self):
        """The grey list says which one listens, and goes back to your choice afterwards."""
        s, inside, usb = self.make().sig, ("wlan0", "Built-in"), ("wlan1", "AC1200")
        self.w.pages.setCurrentIndex(1)
        s.back = 100e6, "FM", None
        with mock.patch.object(signals, "wifi_adapters", lambda: [inside, usb]), mock.patch.object(s.wifi, "run", lambda: s.wifi.halt.wait()), \
                mock.patch.object(s.monitor, "run", lambda: s.monitor.halt.wait()):
            s.select(0)
            for k, back in ((0, "Both adapters together"), (1, "Built-in only"), (2, "AC1200 only")):
                s.opts.setCurrentIndex(k)
                s.monitor.using = None, ""
                s.b_mon.click()
                s.monitor.using = usb
                s.tick()
                self.assertEqual((s.opts.currentText(), s.opts.isEnabled()), ("AC1200 only", False))
                s.b_mon.click()
                s.tick()
                self.assertEqual((s.opts.currentText(), s.opts.isEnabled(), len(s.wifi.radios)), (back, True, 1 if k else 2))

    def test_what_the_other_adapter_heard_stays(self):
        w = signals.Wifi()
        w.use([("wlan0", "Built-in")])
        w.parse("Home:AA\\:BB\\:CC\\:DD\\:EE\\:FF:6:2437 MHz:20 MHz:70:WPA2")
        w.use([("wlan0", "Built-in"), ("wlan1", "AC1200")])
        self.assertEqual(len(w.keys()), 1)
        w.use([("wlan1", "AC1200")])
        self.assertEqual(w.keys(), [])

    @mock.patch.object(mac, "ON", False)
    def test_usb_ports_from_the_system(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        for tty, vendor, maker, product in (("ttyACM0", "1546", "u-blox AG", "u-blox 7 - GPS/GNSS Receiver"), ("ttyUSB0", "10c4", "Silicon Labs", "Sonoff Zigbee 3.0")):
            dev = os.path.join(d, "usb", tty)
            os.makedirs(f"{dev}/1-1:1.0/{tty}")
            for n, v in (("idVendor", vendor), ("manufacturer", maker), ("product", product)):
                with open(f"{dev}/{n}", "w") as f:
                    f.write(v + "\n")
            os.makedirs(f"{d}/tty/{tty}")
            os.symlink(f"{dev}/1-1:1.0/{tty}", f"{d}/tty/{tty}/device")
        mock.patch.stopall()
        with mock.patch.object(gps, "TTY", f"{d}/tty"), mock.patch.object(gps, "BY_ID", f"{d}/none"):
            self.assertEqual(gps.usb_ports(), [("/dev/ttyACM0", "u-blox 7 - GPS/GNSS Receiver (ttyACM0)", True), ("/dev/ttyUSB0", "Sonoff Zigbee 3.0 (ttyUSB0)", False)])


class Sound(unittest.TestCase):
    def test_restart_uses_what_is_there(self):
        from spectrumdeck import sdr
        for there, want in (({"pipewire", "wireplumber", "pipewire-pulse"}, ["wireplumber", "pipewire", "pipewire-pulse"]), ({"pulseaudio"}, ["pulseaudio"]), (set(), None)):
            ran = []

            def run(cmd, **_):
                ran.append(cmd)
                return mock.Mock(returncode=0 if cmd[2] == "restart" or cmd[3][:-8] in there else 1)
            with mock.patch.object(sdr.subprocess, "run", run):
                got = sdr.restart_sound()
            self.assertEqual(list(ran[-1][3:]) if want else None, want)
            self.assertEqual(got == "", bool(want))
            self.assertTrue(all(c[:2] == ("systemctl", "--user") for c in ran))        # never the whole computer's services

    def test_a_hang_is_seen_and_mended_once(self):
        from spectrumdeck import sdr
        a = sdr.Audio()
        self.assertEqual(a.problem(), "")
        a.calling = time.monotonic() - 6
        self.assertTrue(a.hangs())
        with mock.patch.object(sdr, "restart_sound", side_effect=lambda: "") as fix, mock.patch.object(sdr.time, "sleep", side_effect=[None, None, None, SystemExit]):
            self.assertRaises(SystemExit, a.watch)
        self.assertEqual(fix.call_count, 1)
        self.assertIn("restarted", a.said)
        a.calling, a.error = 0, "No audio output (PulseAudio error 5)"
        self.assertFalse(a.hangs())                 # no output there: a restart by itself wouldn't help
        a.error = "No audio output (PulseAudio error 8)"
        self.assertTrue(a.hangs())

    def test_it_lets_go_when_the_adapter_disappears(self):
        from spectrumdeck import sdr
        a, lib, here = sdr.Audio(), mock.Mock(), [{"0", "1"}]
        lib.pa_simple_new.return_value, lib.pa_simple_write.return_value = 77, 0
        with mock.patch.object(sdr.Audio, "library", staticmethod(lambda: lib)), mock.patch.object(sdr.Audio, "cards", classmethod(lambda c: here[0])):
            a.start()
            end = time.time() + 1
            while time.time() < end and not lib.pa_simple_write.called:
                a.push(b"\x01\x02" * 480)
                time.sleep(0.02)
            self.assertFalse(lib.pa_simple_free.called)
            here[0] = {"0"}
            for _ in range(30):
                a.push(b"\x01\x02" * 480)
                time.sleep(0.02)
            self.assertEqual(lib.pa_simple_free.call_args[0], (77,))
            a.alive = False
            a.join(4)

    def test_the_buttons(self):
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest
        Window.setUp(self)
        self.addCleanup(Window.tearDown, self)
        w = self.w
        w.tick()
        self.assertTrue(w.b_sound.isHidden() and w.sig.b_sound.isHidden())
        w.engine.audio.error = "No audio output (PulseAudio error 8)"
        w.tick()
        self.assertFalse(w.b_sound.isHidden())
        with mock.patch.object(w, "beside") as go:
            QTest.keyClick(w, Qt.Key.Key_Return)
            QTest.keyClick(w, Qt.Key.Key_Return)
        self.assertEqual(go.call_count, 1)
        w.sound_back("")
        w.tick()
        self.assertTrue(w.b_sound.isHidden())
        w.engine.status = ""
        w.engine.audio.error, w.sound_check = "No audio output (PulseAudio error 5)", 1
        w.tick()
        self.assertIn("Still no sound", w.msg.text())
        w.sig.tab = 7
        w.tick()
        self.assertFalse(w.sig.b_sound.isHidden())
        w.sig.tab = 1
        w.tick()
        self.assertTrue(w.sig.b_sound.isHidden())


class Closing(unittest.TestCase):
    def test_a_signal_never_closes_the_window_while_it_is_drawn(self):
        import signal as sig

        from spectrumdeck.__main__ import close_when_told
        for s in (sig.SIGINT, sig.SIGTERM):
            self.addCleanup(sig.signal, s, sig.getsignal(s))
        win, timer = mock.Mock(), mock.Mock()
        close_when_told(win, timer)
        look, = timer.timeout.connect.call_args[0]
        look()
        os.kill(os.getpid(), sig.SIGTERM)
        time.sleep(0.05)
        self.assertFalse(win.close.called)
        look()
        look()
        self.assertEqual(win.close.call_count, 1)


    def test_a_second_start_brings_up_the_open_window(self):
        from spectrumdeck import __main__ as start
        from PyQt6.QtWidgets import QApplication, QWidget
        app = QApplication.instance() or QApplication(["x"])
        with mock.patch.object(start, "DOOR", f"spectrumdeck-test-{os.getpid()}"):
            self.assertFalse(start.knock())
            win = QWidget()
            with mock.patch.object(QWidget, "activateWindow") as up:
                door = start.answer(win)
                p = subprocess.Popen([sys.executable, "-c", f"from spectrumdeck import __main__ as m; m.DOOR = {start.DOOR!r}; print(m.knock())"],
                                     cwd=os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."), stdout=subprocess.PIPE, text=True)
                end = time.time() + 20
                while p.poll() is None and time.time() < end:
                    app.processEvents()
                    time.sleep(0.02)
                got = p.communicate(timeout=5)[0].strip()
                self.assertEqual((got, up.call_count), ("True", 1))
            door.close()
            self.assertFalse(start.knock())


class Installer(unittest.TestCase):
    def test_it_never_adds_packages_without_asking(self):
        """With no terminal to ask on, it says what to run, and stops when the app couldn't start."""
        out = self.install()
        self.assertIn("sudo pacman -S --needed python-numpy" if shutil.which("pacman") else "sudo apt-get install --no-remove python3-numpy", out)

    @mock.patch.object(mac, "ON", False)
    def test_how_to_add_a_program(self):
        from spectrumdeck import system
        for have, want in (("apt-get", "sudo apt install rtl-433"), ("pacman", "sudo pacman -S rtl_433")):
            with mock.patch.object(system.shutil, "which", lambda x: x == have):
                self.assertEqual(system.get("rtl-433"), want)

    def test_on_arch(self):
        """pacman's names. What it doesn't have is named, not fetched."""
        out = self.install('case "$2" in python-sgp4) exit 1;; esac')
        self.assertIn("sudo pacman -S --needed python-numpy python-scipy python-pyqt6", out)
        self.assertIn("in the AUR: python-sgp4\n", out)

    def install(self, pacman=""):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        with open(f"{d}/sudo", "w") as f:
            f.write(f"#!/bin/sh\ntouch {d}/used\n")
        os.chmod(f"{d}/sudo", 0o755)
        if pacman:
            with open(f"{d}/pacman", "w") as f:
                f.write(f"#!/bin/sh\n{pacman}\n")
            os.chmod(f"{d}/pacman", 0o755)
        here = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "install.sh")
        with open(here) as f:
            text = f.read().replace("/usr/bin/python3 -c", "/bin/false").replace('[ "$(id -u)" != 0 ]', "true")
        with open(f"{d}/install.sh", "w") as f:
            f.write(text)
        p = subprocess.run(["bash", f"{d}/install.sh"], env={"HOME": d, "PATH": f"{d}:{os.environ['PATH']}", "USER": "x"}, stdin=subprocess.DEVNULL, capture_output=True, text=True)
        self.assertEqual(p.returncode, 1, p.stderr)
        self.assertFalse(os.path.exists(f"{d}/used") or os.path.exists(f"{d}/.local"))
        return p.stdout


@mock.patch.object(mac, "ON", False)
class Power(unittest.TestCase):
    OK = {"cpu": 50, "board": 37, "volts": 3.9, "amps": 0.5, "percent": 80, "charging": True, "chip": True}

    def level(self, external="", **k):
        return power.judge(dict(self.OK, **k), external)[0]

    def sensors(self, **files):
        """A made-up /sys: {folder: {file: words}}."""
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        for where, what in files.items():
            p = f"{d}/{'thermal' if where.startswith('thermal') else 'hwmon'}/{where}"
            os.makedirs(p)
            for name, words in what.items():
                with open(f"{p}/{name}", "w") as f:
                    f.write(f"{words}\n")
        real = glob.glob
        for x in (mock.patch.object(power, "_heat", None), mock.patch.object(power.glob, "glob", lambda p: real(p.replace("/sys/class", d)))):
            x.start()
            self.addCleanup(x.stop)

    def test_the_right_sensor_on_a_laptop(self):
        """An old MacBook: zone 0 is the battery, and 84 degrees is an ordinary day for its processor."""
        self.sensors(thermal_zone0={"type": "BAT0", "temp": 38000}, thermal_zone1={"type": "x86_pkg_temp", "temp": 84000},
                     hwmon0={"name": "BAT0", "temp1_input": 38000}, hwmon3={"name": "coretemp", "temp1_input": 84000, "temp1_crit": 100000})
        self.assertEqual((power.read()["cpu"], power.heat()[1:]), (84, (100, None)))
        self.assertEqual([self.level(cpu=c) for c in (84, 99, 100, 104)], [0, 0, 1, 1])

    def test_the_right_sensor_on_a_pi(self):
        self.sensors(thermal_zone0={"type": "cpu-thermal", "temp": 61000}, hwmon0={"name": "cpu_thermal", "temp1_input": 61000})
        self.assertEqual((power.read()["cpu"], power.heat()[1:]), (61, (75, 82)))

    def test_when_to_warn_and_when_to_stop(self):
        p = mock.patch.object(power, "_heat", ("", power.CPU_WARN, power.CPU_STOP))
        p.start()
        self.addCleanup(p.stop)
        self.assertEqual([self.level(), self.level(cpu=76), self.level(cpu=83), self.level(board=61), self.level(board=71), self.level(chip=False)], [0, 1, 2, 1, 2, 2])
        low = {"charging": False, "volts": 3.44, "amps": -2.0}
        self.assertEqual([self.level(**low), self.level("usb", **low), self.level(charging=False, volts=3.2), self.level(volts=3.2)], [0, 1, 2, 0])
        # half full, but working hard: the voltage dips, and that is no reason to warn. At rest the same voltage is nearly empty
        self.assertEqual([self.level(charging=False, volts=3.46, amps=a) for a in (-2.2, -0.2)], [0, 1])
        self.assertEqual([self.level(charging=False, volts=v, amps=-3.3) for v in (3.33, 3.29, 3.2)], [0, 1, 2])
        self.assertEqual([self.level("usb"), self.level("usb", charging=False)], [0, 0])
        self.assertEqual(self.level(**dict.fromkeys(self.OK)), 0)                       # a computer without any of these sensors

    def test_one_odd_reading_does_not_stop_the_radio(self):
        g, bad = power.Guard(lambda: ("internal", True)), dict(self.OK, chip=False)
        g.take(bad, "internal", True)
        self.assertEqual(g.level, 0)                        # it never answered at all
        for r, want in ((self.OK, 0), (bad, 1), (self.OK, 0), (bad, 1), (bad, 2)):
            g.take(r, "internal", True)
            self.assertEqual(g.level, want)


class Logs(unittest.TestCase):
    def test_a_row_keeps_its_name_when_others_arrive(self):
        v, c = signals.Voice(), ch.Channel("Tower", 120.5e6, "AM")
        v.heard(c, 12, True)
        first, = v.keys()
        self.assertEqual(dict(v.details(first))["Channel"], "Tower")
        v.live["t"] -= 5                                        # it lasted five seconds, then stopped
        v.heard(None, 0, False)
        self.assertEqual(v.keys(), [first])
        v.heard(ch.Channel("Ground", 121.7e6, "AM"), 10, True)
        self.assertEqual((len(v.keys()), v.keys()[1], len(v.rows())), (2, first, 2))
        self.assertEqual(dict(v.details(first))["Channel"], "Tower")
        self.assertEqual(v.details(999), [])

    def test_airband_rows(self):
        from spectrumdeck import kinds
        v, twr, gnd = signals.Voice(), ch.Channel("ML TWR", 120.5e6, "AM"), ch.Channel("ML GND", 121.7e6, "AM")
        cell = lambda r, c: v.rows()[r][v.columns.index(c)]
        v.heard(twr, 12, True)
        k, = v.keys()
        self.assertTrue(v.hearing(k))
        self.assertEqual((cell(0, "Place"), cell(0, "Used for"), cell(0, "Heard"), cell(0, "Pause before")), ("Melbourne", "Tower", "1 time", ""))
        v.live["last"] -= 1                                     # they stopped talking a second ago
        was = v.changed
        v.heard(twr, 0, False)
        self.assertFalse(v.hearing(k))
        self.assertGreater(v.changed, was)                      # so the table is drawn again without the mark
        v.live["t"] -= 5
        v.heard(gnd, 9, True)
        self.assertEqual([v.hearing(x) for x in v.keys()], [True, False])
        v.live["t"] -= 5
        v.heard(None, 0, False)
        self.assertEqual([v.hearing(x) for x in v.keys()], [False, False])
        v.past[twr.freq] = 1, time.time() - 180
        v.heard(twr, 12, True)
        self.assertEqual((cell(0, "Heard"), cell(0, "Pause before")), ("2 times", "3 min"))
        for row in v.rows():
            self.assertEqual(len(row), len(v.columns))
        for name, want in (("MC 126.8", ("Melbourne", "En route")), ("YMES CTAF", ("East Sale", "Pilots at the airfield")), ("GUARD", ("", "Emergency")),
                           ("MB TWR 1", ("Moorabbin", "Tower")), ("EN FUEL", ("Essendon", "Refuelling")), ("ML DEP N", ("Melbourne", "Departures")), ("Something", ("", ""))):
            self.assertEqual(kinds.station(name), want, name)

    def test_stopping_keeps_the_transmission(self):
        v = signals.Voice()
        v.start()
        time.sleep(0.1)
        v.heard(ch.Channel("ML TWR", 120.5e6, "AM"), 12, True)
        v.live["t"] -= 5
        v.stop()
        time.sleep(0.2)
        self.assertIsNone(v.live)
        self.assertEqual(len(v.log), 1)


class Restarting(unittest.TestCase):
    def test_quick_restarts_run_once(self):
        """Changing tabs quickly must never leave two readers on one radio."""
        class Slow(signals.Source):
            now = most = 0

            def run(self):
                self.now += 1
                self.most = max(self.most, self.now)
                self.halt.wait()
                time.sleep(0.1)
                self.now -= 1
        s = Slow()
        for _ in range(6):
            s.start()
            time.sleep(0.02)
            s.stop()
        s.start()
        time.sleep(0.5)
        self.assertEqual((s.now, s.most, s.running), (1, 1, True))
        s.stop()

    def test_failure_is_marked(self):
        class Bad(signals.Source):
            def run(self):
                raise RuntimeError("no radio")
        s = Bad()
        s.start()
        s.thread.join(2)
        self.assertEqual((s.failed, s.running, s.note), (True, False, "Stopped: no radio"))


class MeshCore(unittest.TestCase):
    @unittest.skipUnless(importlib.util.find_spec("cryptography"), "cryptography missing")
    def test_public_channel(self):
        import hmac
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        key = signals.CORE_PUBLIC
        text = (bytes(5) + b"Ana: testing").ljust(32, b"\0")
        data = Cipher(algorithms.AES(key), modes.ECB()).encryptor().update(text)
        body = b"\x11" + hmac.new(key + bytes(16), data, "sha256").digest()[:2] + data
        self.assertEqual(signals.core_packet(b"\x15\x42" + bytes(4) + body), ("Ana", "Public", "2", "Channel message", "testing"))   # two hops of two bytes
        self.assertEqual(signals.core_packet(b"\x14" + bytes(4) + b"\x00" + body)[4], "testing")                             # with region codes
        self.assertEqual(signals.core_packet(b"\x15\x00\x22" + body[1:-1] + b"x")[4], "private channel")

    def test_advert(self):
        spot = b"".join(int(v * 1e6).to_bytes(4, "little", signed=True) for v in (-37.5, 145.25))
        raw = b"\x11\x00" + b"\xab" * 32 + bytes(4) + bytes(64) + b"\x92" + spot + "Hill ☕".encode()
        self.assertEqual(signals.core_packet(raw), ("Hill ☕", "everyone", "0", "Advert", "Repeater abababab at -37.5000, 145.2500"))
        for bad in (b"", b"\x15", b"\x15\x05\x01", b"\xff" * 9):
            self.assertEqual(signals.core_packet(bad)[3], "Unknown LoRa")


class Devices(unittest.TestCase):
    def test_no_commands_while_stopping(self):
        """librtlsdr crashes the program if it is tuned while its stream is being cancelled."""
        d = devices.RtlSdr.__new__(devices.RtlSdr)
        d.lib, d.dev, d.lock, d.closing, d.hf, d.direct, d.gain = mock.Mock(), 1, threading.Lock(), False, False, True, None
        d.set_freq(100e6)
        self.assertEqual(d.lib.rtlsdr_set_center_freq.call_count, 1)
        d.cancel()
        d.set_freq(6e6)
        d.set_gain(300)
        self.assertEqual(d.read(None, 1024), 0)
        self.assertEqual(d.lib.rtlsdr_set_center_freq.call_count, 1)
        for f in ("set_direct_sampling", "set_tuner_gain", "read_async"):
            self.assertFalse(getattr(d.lib, f"rtlsdr_{f}").called)

    def test_sweep_log_follows_signals(self):
        log = signals.SweepLog(430e6, 440e6)
        for k in range(20):
            row = np.full(2000, -90.0) + RNG.normal(0, 0.5, 2000)
            row[598:603] = -50
            if k % 4 == 0:
                row[1400] = -70
            log.feed(row, 1000.0 + k)
        rows = log.rows(lambda f: "listed" if abs(f - 433e6) < 20e3 else "", 1020.0)
        self.assertEqual([round(float(r[0])) for r in rows], [433, 437])
        a, b = (dict(zip(log.columns, r)) for r in rows)
        self.assertEqual((a["Width"], a["On air"], a["Pattern"], a["Last heard"], a["In your lists"]), ("25 kHz", "100 %", "steady", "now", "listed"))
        self.assertEqual((b["Width"], b["Above noise"], b["Pattern"], b["Last heard"]), ("under 5 kHz", "", "comes and goes", "4 s ago"))
        self.assertEqual(signals.usual(433.0e6), "70 cm amateur")

    def test_one_fm_station_is_one_row(self):
        log, x = signals.SweepLog(87.5e6, 108e6), np.arange(2048)
        for _ in range(6):
            log.feed(np.maximum(RNG.normal(-90, 0.5, 2048), -45 - ((x - 1000) / 2.0) ** 2 + RNG.normal(0, 4, 2048)))
        self.assertEqual(len(log.seen), 1)

    def test_even_spacing_is_called_interference(self):
        log = signals.SweepLog(430e6, 440e6)
        for _ in range(8):
            row = RNG.normal(-90, 0.5, 2048)
            for f in (430.076, 431.994, 433.914, 435.834, 437.754, 439.674, 438.325, 434.42):
                row[int((f - 430) / 10 * 2048)] = -50
            log.feed(row)
        notes = {r[0][:5]: r[9] for r in log.rows()}
        self.assertEqual(sum("every 1.92 MHz" in v for v in notes.values()), 6)
        self.assertEqual((notes["438.3"], notes["434.4"]), ("70 cm amateur", "sensors, remotes, amateur"))

    def test_usual_wifi_channels(self):
        self.assertIn("channel 6,", signals.usual(2437e6))
        self.assertTrue(signals.usual(5180e6).endswith("channel 36"))
        self.assertTrue(signals.usual(5745e6).endswith("channel 149"))

    def test_engine_sweep_covers_the_band_once(self):
        from spectrumdeck.sdr import Engine
        e = Engine()
        e.start_sweep(430e6, 440e6)
        n = len(e.sweep["los"])
        for k in range(n):
            f = e.lo + (np.arange(dsp.FFT_N) - dsp.FFT_N // 2) * e.fs / dsp.FFT_N
            e._sweep_step(np.where(np.abs(f - 433.92e6) < 5e3, 1.0, 1e-9), e.lo)
        fr = e.frames.pop()
        at = 430e6 + (np.argmax(fr["sweep"]) + 0.5) * 10e6 / len(fr["sweep"])
        self.assertAlmostEqual(at, 433.92e6, delta=12e3)
        self.assertEqual(int((fr["sweep"] > -40).sum()) <= 5, True)

    def test_pan_keeps_the_channel_until_it_leaves_the_view(self):
        from spectrumdeck.sdr import Engine
        e = Engine()
        e.tune(433.92e6, "AM")
        lo = e.lo
        e.pan(-2e5)
        self.assertEqual((e.lo, e.freq), (lo - 200000, 433.92e6))
        e.pan(5e6)
        self.assertEqual(e.lo, lo + 4800000)
        self.assertLessEqual(abs(e.freq - e.lo) + e.bw / 2, e.fs * 0.43 + 1)
        e.pan(-9e9)
        self.assertGreaterEqual(e.lo, e.dev.lo_hz)

    def test_unknown_dongle_offers_hf_and_nesdr_does_not(self):
        found = [(0, "Acme", "RTL2838UHIDIR", "7"), (1, "NooElec", "NESDR Nano 3", "8"), (2, "RTLSDRBlog", "Blog V4", "9")]
        with mock.patch.object(devices.RtlSdr, "found", classmethod(lambda c: found)), \
                mock.patch.object(devices, "usb_has", lambda *a: False):
            self.assertEqual([k for k, _ in devices.choices()], ["internal", "rtl:7|RTL2838UHIDIR", "rtlhf:7|RTL2838UHIDIR", "rtl:8|NESDR Nano 3", "rtl:9|Blog V4"])
        plain = [(0, "Realtek", "RTL2838UHIDIR", "1")]
        with mock.patch.object(devices.RtlSdr, "found", classmethod(lambda c: plain)), \
                mock.patch.object(devices, "usb_has", lambda *a: False):
            self.assertEqual([t for _, t in devices.choices()][1], "USB RTL-SDR, 24 to 1766 MHz (serial 1)")
            with mock.patch.object(devices.RtlSdr, "plain_name", "NESDR Nano 3"):
                self.assertEqual([t for _, t in devices.choices()][1:], ["NESDR Nano 3, 24 to 1766 MHz (serial 1)"])

    def test_hackrf_gain_split(self):
        for t in range(0, 1021, 40):
            lna, vga = devices.HackRf.split(t)
            self.assertTrue(lna % 8 == 0 and vga % 2 == 0 and lna <= 40 and vga <= 62)
            self.assertLessEqual(abs(lna + vga - t / 10), 2)
            self.assertTrue(lna == 40 or vga < 8)             # the first stage is used up first

    HDR = "/usr/local/include/libhackrf/hackrf.h"

    @unittest.skipUnless(shutil.which("gcc") and os.path.exists(HDR), "no gcc or hackrf.h")
    def test_hackrf_against_the_real_header(self):
        """A stand-in library compiled from the real hackrf.h, so a wrong struct or signature fails here."""
        code = """#include <libhackrf/hackrf.h>
        #include <stdlib.h>
        #include <pthread.h>
        #include <unistd.h>
        #include <stdio.h>
        static int on; static pthread_t th; static hackrf_sample_block_cb_fn cb; static FILE* lg;
        int hackrf_init(void){lg=fopen(getenv("HRF_LOG"),"w");return 0;}
        int hackrf_open(hackrf_device** d){*d=(hackrf_device*)&on;return 0;}
        int hackrf_close(hackrf_device* d){fprintf(lg,"close\\n");fflush(lg);return 0;}
        int hackrf_set_sample_rate(hackrf_device* d,const double r){fprintf(lg,"rate %.0f\\n",r);return 0;}
        int hackrf_set_freq(hackrf_device* d,const uint64_t f){fprintf(lg,"freq %llu\\n",(unsigned long long)f);return 0;}
        int hackrf_set_lna_gain(hackrf_device* d,uint32_t v){fprintf(lg,"lna %u\\n",v);return 0;}
        int hackrf_set_vga_gain(hackrf_device* d,uint32_t v){fprintf(lg,"vga %u\\n",v);return 0;}
        int hackrf_set_amp_enable(hackrf_device* d,const uint8_t v){fprintf(lg,"amp %u\\n",v);return 0;}
        int hackrf_set_antenna_enable(hackrf_device* d,const uint8_t v){fprintf(lg,"ant %u\\n",v);return 0;}
        int hackrf_is_streaming(hackrf_device* d){return on?HACKRF_TRUE:HACKRF_ERROR_STREAMING_STOPPED;}
        static void* run(void* x){static uint8_t b[262144];for(int i=0;i<262144;i++)b[i]=(uint8_t)(i%2?-128:127);
          hackrf_transfer t={(hackrf_device*)&on,b,262144,262144,x,0};while(on){if(cb(&t))break;usleep(5000);}return 0;}
        int hackrf_start_rx(hackrf_device* d,hackrf_sample_block_cb_fn c,void* x){cb=c;on=1;return pthread_create(&th,0,run,x);}
        int hackrf_stop_rx(hackrf_device* d){on=0;pthread_join(th,0);return 0;}
        """
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "h.c"), "w") as f:
                f.write(code)
            so = os.path.join(d, "libhackrf.so.0")
            subprocess.run(["gcc", "-shared", "-fPIC", "-I/usr/local/include", "-o", so, os.path.join(d, "h.c"),
                            "-lpthread"], check=True)
            os.environ["HRF_LOG"] = os.path.join(d, "log")
            real = C.CDLL
            with mock.patch.object(devices.C, "CDLL", lambda n: real(so if "hackrf" in str(n) else n)):
                h, got = devices.HackRf(), []
                h.open(2400000, 2441000000)
                h.set_gain(400)

                def cb(raw):
                    got.append(raw)
                    if len(got) == 5:
                        h.cancel()
                h.read(cb, 204800)
                h.close()
            with open(os.path.join(d, "log")) as f:
                log = f.read().split("\n")
        self.assertEqual({len(x) for x in got}, {204800})
        self.assertEqual(got[0][:4], bytes([255, 0, 255, 0]))           # +127, -128 as unsigned
        for want in ("rate 2400000", "freq 2441000000", "amp 0", "ant 0", "lna 40", "vga 0", "close"):
            self.assertIn(want, log)


class Lists(unittest.TestCase):
    CSV = ("Location,Name,Frequency,Duplex,Offset,Tone,rToneFreq,cToneFreq,DtcsCode,DtcsPolarity,Mode,TStep,Skip,Comment\n"
           "1,ONE,476.425000,+,0.750000,TSQL,88.5,123.0,023,NN,NFM,12.50,,first\n"
           "2,,121.5,,,,,,,,AM,25,S,\n3,EMPTY,,,,,,,,,,,,\n4,BAD,abc,,,,,,,,FM,5,,\n5,FMR,99.3,,,,,,,,FM,5,,\n")

    @staticmethod
    def put(path, text):
        with open(path, "w") as f:
            f.write(text)

    def test_mode_rules(self):
        self.assertEqual([ch.map_mode(m, f) for m, f in (("FM", 121.5e6), ("FM", 99e6), ("NFM", 145e6), ("DMR", 440e6),
                                                         ("CW", 144e6), ("WFM", 600e6))],
                         ["AM", "WFM", "NFM", "NFM", "CW", "WFM"])

    def test_chirp_csv(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "20 My radio.csv")
            self.put(p, self.CSV)
            lists, bad = ch.load_dir(d)
            c = lists["My radio"]
            self.assertEqual([x.name for x in c], ["ONE", "CH 2", "FMR"])
            self.assertEqual((c[0].freq, c[0].mode, c[0].tone), (476425000, "NFM", "123.0"))
            self.assertEqual((c[1].mode, c[1].skip, c[2].mode), ("AM", True, "WFM"))
            self.assertEqual(len(bad), 1)
            ch.append_csv(p, ch.Channel("NEW", 145500000, "FM"))
            self.assertEqual(ch.load_csv(p)[0][-1].name, "NEW")

    def test_radio_cps_export(self):
        head = "No.,Name,RX Freq[MHZ],TX Freq[MHZ],QT Encode Type,QT Encode,QT Decode Type,QT Decode,Band,Power,Busy Lock,ScanList,Demode"
        rows = ["1,CB 01R,476.425,477.175,Null,Null,Null,Null,12.5K,LowPower,OFF,1,FM",
                "2,ML TWR,120.5,120.5,Null,Null,Null,Null,25K,LowPower,OFF,2,AM",
                "3,VK3RMH,438.325,433.325,Ctcss,91.5,Ctcss,91.5,25K,LowPower,OFF,2,FM",
                "4,PAGER,148.5625,148.5625,Null,Null,Null,Null,12.5K,LowPower,OFF,Scan all CH,FM", "5" + "," * 12]
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "radio.csv")
            self.put(p, "\n".join([head] + rows) + "\n")
            c, bad = ch.load_csv(p)
            self.assertEqual(([x.mode for x in c], bad), (["NFM", "AM", "FM", "NFM"], []))
            self.assertEqual((c[0].freq, c[0].comment, c[0].step), (476425000, "", 12500))
            self.assertEqual((c[2].tone, c[2].access, c[2].tx, c[0].tx), ("91.5", "91.5", 433325000, 477175000))
            self.assertEqual({k: len(v) for k, v in ch.scan_lists("radio", c).items()},
                             {"Scan 1: CB 01R...": 1, "Scan 2: ML TWR...": 2, "Scan all CH: PAGER...": 1})

    def test_edit_delete_and_add_keep_the_radio_columns(self):
        head = ("No.,Name,RX Freq[MHZ],TX Freq[MHZ],QT Encode Type,QT Encode,QT Decode Type,QT Decode,Band,Power,"
                "Busy Lock,ScanList,Demode,Extra")
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "00 radio.csv")
            self.put(p, head + "\n1,A,476.425,477.175,Null,Null,Null,Null,12.5K,LowPower,OFF,1,FM,x1\n"
                     "2,B,120.5,120.5,Null,Null,Null,Null,25K,LowPower,OFF,2,AM,x2\n3" + "," * 13 + "\n")
            c = ch.load_csv(p)[0]
            ch.edit_csv(c[0], ch.Channel("A2", c[0].freq, "FM"))
            with open(p) as f:
                self.assertEqual(f.read().splitlines()[1],
                                 "1,A2,476.425,477.175,Null,Null,Null,Null,25K,LowPower,OFF,1,FM,x1")
            ch.append_csv(p, ch.Channel("N", 156800000, "NFM"))
            c = ch.load_csv(p)[0]
            self.assertEqual([(x.name, x.freq, x.mode, x.row) for x in c][2], ("N", 156800000, "NFM", 2))
            ch.edit_csv(c[1], None)
            self.assertEqual([x.name for x in ch.load_csv(p)[0]], ["A2", "N"])
            with self.assertRaises(ValueError):
                ch.edit_csv(c[2], None)                 # the row has moved: refuse, don't guess

    def test_plain_reference_table(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "05 ref.csv")
            self.put(p, "List,Frequency (MHz),Demod,BFO,Name,Area / type\nLW,0.20300,AM,0,HML NDB,VIC\n"
                        "SW,2.05600,USB,0,VMW,marine wx\n")
            c, bad = ch.load_csv(p)
            self.assertEqual([(x.name, x.freq, x.mode, x.comment, x.group, x.step) for x in c],
                             [("HML NDB", 203000, "AM", "VIC", "LW", 9000), ("VMW", 2056000, "USB", "marine wx", "SW", 5000)])
            self.assertEqual(list(ch.scan_lists("ref", c)), ["Long wave", "Short wave"])
            ch.edit_csv(c[0], ch.Channel("HML", 203000, "AM", comment="VIC"))
            ch.append_csv(p, ch.Channel("NEW", 7100000, "LSB"))
            self.assertEqual([(x.name, x.freq, x.mode) for x in ch.load_csv(p)[0]],
                             [("HML", 203000, "AM"), ("VMW", 2056000, "USB"), ("NEW", 7100000, "LSB")])
            with open(p) as f:
                self.assertEqual(f.readline().strip(), "List,Frequency (MHz),Demod,BFO,Name,Area / type")

    def test_no_channel_twice_across_the_shipped_lists(self):
        lists, _ = ch.load_dir(os.path.join(os.path.dirname(__file__), "..", "channels"))
        f = [c.freq for n, v in lists.items() if n != ch.FAR for c in v]
        self.assertEqual(sorted({x for x in f if f.count(x) > 1}), [])

    def test_import_replaces_and_keeps_a_backup(self):
        with tempfile.TemporaryDirectory() as d:
            lists = os.path.join(d, "channels")
            os.mkdir(lists)
            self.put(os.path.join(lists, "00 Mine.csv"), self.CSV)
            src = os.path.join(d, "edited.csv")
            self.put(src, self.CSV.replace("ONE", "UNO"))
            name, chans, _, kept = ch.import_file(src, lists, "Mine")
            self.assertEqual((name, os.listdir(lists), ch.title(kept)), ("Mine", ["00 Mine.csv"], "Mine"))
            self.assertEqual((ch.load_dir(lists)[0]["Mine"][0].name, ch.load_csv(kept)[0][0].name), ("UNO", "ONE"))
            with open(src, "rb") as a, open(os.path.join(lists, "00 Mine.csv"), "rb") as b:
                self.assertEqual(a.read(), b.read())    # byte for byte, so the radio's software can read it
            self.assertEqual(ch.import_file(src, lists)[0], "edited")

    def test_not_a_chirp_file(self):
        with tempfile.TemporaryDirectory() as d:
            self.put(os.path.join(d, "x.csv"), "a,b\n1,2\n")
            lists, bad = ch.load_dir(d)
            self.assertEqual((lists, len(bad)), ({}, 1))

    def test_plan_covers_every_channel_inside_the_span(self):
        cs = [ch.Channel(str(i), 476425000 + 12500 * i) for i in range(80)]
        cs += [ch.Channel("a", 121.5e6, "AM"), ch.Channel("m", 156.8e6, "FM"), ch.Channel("above", 2.4e9)]
        plan = ch.plan_windows(cs, 1200000)
        self.assertEqual(sorted(i for _, g in plan for i in g), list(range(82)))
        self.assertEqual(len(plan), 3)
        for lo, g in plan:
            for i in g:
                self.assertLessEqual(abs(cs[i].freq - lo) + ch.MODE_BW[cs[i].mode] / 2, 1200000 * 0.43 + 1)



class WifiScanRefused(unittest.TestCase):
    def test_it_says_the_list_is_old(self):
        line = "org.freedesktop.NetworkManager.wifi.scan:"
        answers = {line + "yes\n": True, "x:no\n" + line + "no\n": False, line + "auth\n": False, "": True, "x:no\n": True}
        for out, may in answers.items():
            with mock.patch.object(signals.subprocess, "run", lambda *a, **k: SimpleNamespace(stdout=out)):
                self.assertEqual(signals.may_scan(), may, out)
        with mock.patch.object(signals.subprocess, "run", side_effect=OSError):
            self.assertTrue(signals.may_scan())
        w = signals.Wifi()
        row = r"Made up:02\:AA\:BB\:0C\:0D\:0E:6:2437 MHz:20 MHz:80:WPA2"
        w.parse(row)
        self.assertIn("1 access points", w.note)
        w.old = True
        w.parse(row)
        self.assertIn("This list is old", w.note)


class OnAMac(unittest.TestCase):
    """The parts of mac.py that only turn one form into another, with made-up networks and devices. They run on any computer."""

    def test_wifi(self):
        channel = lambda band, n, wide: SimpleNamespace(channelBand=lambda: band, channelNumber=lambda: n, channelWidth=lambda: wide)
        net = lambda name, addr, c, rssi, safe: SimpleNamespace(ssid=lambda: name, bssid=lambda: addr, wlanChannel=lambda: c, rssiValue=lambda: rssi, ibss=lambda: False,
                                                                supportsSecurity_=lambda k: k == safe)
        rows = mac.wifi_rows([net("Made up", "2:aa:bb:c:d:e", channel(1, 6, 1), -50, 4), net(None, "02:aa:bb:0c:0d:0f", channel(2, 36, 3), -90, 11),
                              net("No address", None, channel(1, 1, 1), -40, 4)], "02:AA:BB:0C:0D:0E")
        w = signals.Wifi()
        w.parse(rows)
        a, b = w.networks()
        self.assertEqual((a["ssid"], a["bssid"], a["chan"], a["freq"], a["width"], a["signal"], a["security"], a["active"]), ("Made up", "02:AA:BB:0C:0D:0E", 6, 2437, 20, 100, "WPA2", True))
        self.assertEqual((b["freq"], b["width"], b["signal"], b["security"], b["active"]), (5180, 80, 20, "WPA3", False))
        self.assertTrue(b["ssid"].startswith("(hidden"))
        self.assertEqual([mac.mhz(1, 14), mac.mhz(3, 5)], [2484, 5975])

    def test_bluetooth(self):
        number = "12345678-1234-1234-1234-123456789ABC"
        uuid = lambda x: SimpleNamespace(UUIDString=lambda: x)
        d = mac.device(number, None, -60, {"kCBAdvDataLocalName": "Made up", "kCBAdvDataManufacturerData": b"\x59\x00\x01\x02", "kCBAdvDataServiceUUIDs": [uuid("180D")], "kCBAdvDataTxPowerLevel": 4})
        b = signals.Bluetooth()
        b.radios = [("mac", "Built-in")]
        b.update([d])
        v = b.seen[number]
        self.assertEqual((v["name"], v["maker"], v["rssi"], v["tx"], v["services"], v["addr_type"], v["by"]), ("Made up", "Nordic", -60, 4, ["Heart rate"], "Hidden by macOS", {"Built-in": -60}))
        self.assertEqual(v["raw"], {0x59: b"\x01\x02"})
        b.update([mac.device(number, None, -60, {})])
        self.assertEqual((b.seen[number]["name"], b.seen[number]["maker"]), ("Made up", ""))

    def test_its_own_position(self):
        """Made-up places. Nothing here asks macOS anything."""
        made = SimpleNamespace(got=None, failed=False, AGAIN=300, again=lambda: None, stop=lambda: made.ended.append(1), ended=[])
        say = ["asked"]
        g = gps.Gps()
        g.port = gps.THIS_MAC
        with mock.patch.object(mac, "ON", True), mock.patch.object(mac, "as_app", lambda: True), mock.patch.object(mac, "may_locate", lambda: say[0]), \
                mock.patch.object(mac, "Place", lambda: made), mock.patch.object(devices, "board", lambda: False), mock.patch.object(gps, "usb_ports", lambda: []):
            self.assertEqual([p for p in g.ports() if p[0] != "/dev/ttyAMA0"], [("mac", "This Mac (approximate)")])       # a Pi has that one itself
            g.halt.wait = lambda t: self.steps.pop(0)()
            seen = []

            def allow():
                seen.append((g.note, g.place()))
                say[0] = "yes"

            def found():
                seen.append((g.note, g.fixed()))
                made.got = -33.86, 151.21, 40.0, time.time()

            def look():
                seen.append((g.note, g.fixed(), g.place(), dict(g.facts()), g.rows(), len(g.log), dict(g.trip())["Distance"]))
                g.hidden = True
                seen.append(dict(g.facts()))
                g.halt.set()
            self.steps = [allow, found, look]
            g.run()
        self.assertIn("Press Allow", seen[0][0])
        self.assertIsNone(seen[0][1])
        self.assertEqual(seen[1], ("Asking macOS where this Mac is", False))
        note, fixed, place, facts, rows, log, km = seen[2]
        self.assertIn("within about 40 m", note)
        self.assertEqual((fixed, place, rows, log, km), (True, (-33.86, 151.21, True), [], 0, "-"))
        self.assertEqual((facts["Position"], facts["Accuracy"], facts["Found"]), ("-33.8600, 151.2100", "within about 40 m", "just now"))
        self.assertFalse({"Altitude", "Speed", "Heading"} & set(facts))         # nothing it doesn't know
        self.assertEqual((seen[3]["Position"], seen[3]["Grid square"]), ("hidden", "hidden"))
        self.assertEqual(made.ended, [1])                                       # leaving the tab lets go of it
        self.assertEqual([gps.about(x) for x in (3, 64, 1500)], ["within about 10 m", "within about 60 m", "within about 1.5 km"])

    def test_the_position_is_off_until_picked(self):
        g = gps.Gps()
        g.port = None
        used = []
        with mock.patch.object(mac, "Place", lambda: used.append(1)), mock.patch.object(mac, "may_locate", lambda: used.append(1)), mock.patch.object(devices, "board", lambda: False), \
                mock.patch.object(gps, "usb_ports", lambda: []), mock.patch.object(g, "from_gpsd", lambda: False):
            g.halt.wait = lambda t: g.halt.set()
            g.run()
        self.assertEqual((used, g.place()), ([], None))

    @unittest.skipUnless(mac.ON, "only on a Mac")
    def test_what_core_location_says(self):
        """With places made here, not asked for."""
        import CoreLocation
        from Foundation import NSDate
        box = SimpleNamespace(got=None, failed=False)
        d = mac._follower().alloc().init()
        d.box = box
        at = lambda near: CoreLocation.CLLocation.alloc().initWithCoordinate_altitude_horizontalAccuracy_verticalAccuracy_timestamp_((-33.86, 151.21), 0, near, -1, NSDate.dateWithTimeIntervalSince1970_(1000))
        d.locationManager_didUpdateLocations_(None, [at(-1)])
        self.assertIsNone(box.got)
        d.locationManager_didUpdateLocations_(None, [at(65)])
        self.assertEqual(box.got, (-33.86, 151.21, 65.0, 1000.0))

    def test_a_terminal_never_touches_them(self):
        """Without the app's own explanation macOS would end the program."""
        with mock.patch.object(mac, "as_app", lambda: False):
            self.assertRaises(RuntimeError, mac.need_app)


if __name__ == "__main__":
    unittest.main()
