import ctypes as C
import gzip
import importlib.util
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import wave
from unittest import mock

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from spectrumdeck import channels as ch
from spectrumdeck import airsea, devices, dsp, gps, maps, monitor, names, power, record, sats, signals

RNG = np.random.default_rng(1)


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

    def test_audio_is_continuous_between_blocks(self):
        a, _ = self.run_demod(1200000, 212500, "NFM", lambda t: fm(t, 212500, 1500 * np.sin(6283.185 * t)))
        self.assertLess(np.abs(np.diff(a)).max(), 1.3 * 2 * np.pi * 1000 / 48000 * np.abs(a).max())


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


class Decoders(unittest.TestCase):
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
        self.assertEqual(a.rows()[0][1:3] + a.rows()[0][4:], ("VK3ABC-9", "APRS", "Position", "-37.8083, 144.9633",
                                                              "!3748.50S/14457.80E>testing"))

    @unittest.skipUnless(shutil.which("acarsdec"), "acarsdec missing")
    def test_acars_through_acarsdec(self):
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
        x = np.concatenate([np.zeros(24000), 0.5 * np.sin(np.concatenate(wave_)), np.zeros(48000)]) + RNG.normal(0, 0.005, 72000 + 20 * len(bits))
        a = signals.Acars()
        a.start()
        self.until(a, lambda: hasattr(a, "q"))
        for k in range(0, len(x), 2048):
            a.feed(x[k:k + 2048])
        self.until(a, a.rows)
        a.stop()
        self.assertIn("HELLO MELBOURNE", a.rows()[0][5])
        self.assertIn("VH-ABC", a.rows()[0][1])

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
        self.assertTrue(all(c.receivable for n in ("More HF channels", "SpectrumDeck list", "Additional channels") for c in lists[n]))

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


class Flights(unittest.TestCase):
    def test_names(self):
        self.assertEqual(names.airline("QFA009"), ("Qantas Airways", "QF9"))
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
        shown = " ".join(v for _, v in g.facts())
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
        self.w = MainWindow(Engine(), self.dir, {"gps_port": "/dev/none"})
        self.w.reload()
        self.w.go(0)

    def tearDown(self):
        ch.RANGE[:] = self.was
        shutil.rmtree(self.dir)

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

class Power(unittest.TestCase):
    OK = {"cpu": 50, "board": 37, "volts": 3.9, "amps": 0.5, "percent": 80, "charging": True, "chip": True}

    def level(self, external="", **k):
        return power.judge(dict(self.OK, **k), external)[0]

    def test_when_to_warn_and_when_to_stop(self):
        self.assertEqual([self.level(), self.level(cpu=76), self.level(cpu=83), self.level(board=61), self.level(board=71), self.level(chip=False)], [0, 1, 2, 1, 2, 2])
        low = {"charging": False, "volts": 3.6, "percent": 25}
        self.assertEqual([self.level(**low), self.level("usb", **low), self.level(charging=False, volts=3.3), self.level(volts=3.3)], [0, 1, 2, 0])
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
            self.assertEqual([k for k, _ in devices.choices()], ["internal", "rtl:7", "rtlhf:7", "rtl:8", "rtl:9"])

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
                         ["AM", "WFM", "NFM", "NFM", "USB", "WFM"])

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
        f = [c.freq for v in lists.values() for c in v]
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


if __name__ == "__main__":
    unittest.main()
