"""Signal processing: channel filter, demodulators, spectrum and measurements. NumPy/SciPy only."""
from collections import deque

import numpy as np
from scipy import fft as sfft
from scipy import signal

from .channels import MODE_BW
from .rds import Rds

AUDIO_RATE = 48000
CW_PITCH = 700              # Hz: what a Morse signal in the middle of its channel sounds like
IF_RATE = 240000
FFT_N = 8192
CTCSS = np.array([67.0, 69.3, 71.9, 74.4, 77.0, 79.7, 82.5, 85.4, 88.5, 91.5, 94.8, 97.4, 100.0, 103.5, 107.2,
                  110.9, 114.8, 118.8, 123.0, 127.3, 131.8, 136.5, 141.3, 146.2, 151.4, 156.7, 159.8, 162.2,
                  165.5, 167.9, 171.3, 173.8, 177.3, 179.9, 183.5, 186.2, 189.9, 192.8, 196.6, 199.5, 203.5,
                  206.5, 210.7, 218.1, 225.7, 229.1, 233.6, 241.8, 250.3, 254.1])


class Fir:
    """Streaming FIR with optional decimation (block length must be a multiple of `decim`)."""

    def __init__(self, taps, decim=1, dtype=np.complex64):
        extra = (len(taps) - 1) % decim
        if extra:
            taps = np.concatenate([taps, np.zeros(decim - extra)])
        self.taps = taps.astype(np.complex64 if np.iscomplexobj(taps) else np.float32)
        self.d = decim
        self.hist = np.zeros(len(self.taps) - 1, dtype)

    def __call__(self, x):
        buf = np.concatenate([self.hist, x])
        self.hist = buf[len(buf) - len(self.hist):]
        y = signal.upfirdn(self.taps, buf, 1, self.d)
        k = len(self.hist) // self.d
        return y[k:k + len(x) // self.d]


class Iir:
    def __init__(self, b, a):
        self.b, self.a = np.atleast_1d(b).astype(float), np.atleast_1d(a).astype(float)
        self.z = np.zeros(max(len(self.a), len(self.b)) - 1)

    def __call__(self, x):
        y, self.z = signal.lfilter(self.b, self.a, x, zi=self.z)
        return y


def one_pole(fc, fs):
    a = np.exp(-2 * np.pi * fc / fs)
    return Iir([1 - a], [1, -a])


class Demod:
    """One tuned channel: raw IQ block in, 48 kHz audio and measurements out."""

    def __init__(self, fs, offset, mode, bw=None, deemph_us=50):
        assert fs % IF_RATE == 0
        self.fs, self.offset, self.mode = fs, offset, mode
        self.bw = bw or MODE_BW[mode]
        self.wide = mode == "WFM"
        d1 = fs // IF_RATE
        self.stage1 = Fir(signal.firwin(16 * d1 + 1, 105e3 if self.wide else 60e3, fs=fs), d1)
        self.phase, self._nco = 1.0 + 0j, None
        self.prev = 1.0 + 0j
        if self.wide:
            self.chan = Fir(signal.firwin(65, min(self.bw / 2, 110e3), fs=IF_RATE))
            self.audio_fir = Fir(signal.firwin(121, 15e3, fs=IF_RATE), 5, np.float64)
            self.deemph = one_pole(1e6 / (2 * np.pi * deemph_us), AUDIO_RATE)
            self.hp = Iir(*signal.butter(1, 30, "high", fs=AUDIO_RATE))
            self.rds = Rds(IF_RATE)
        else:
            self.stage2 = Fir(signal.firwin(101, 20e3, fs=IF_RATE), 5)
            if mode in ("USB", "LSB"):
                half = (self.bw - 200) / 2
                n = np.arange(301) - 150
                sgn = 1 if mode == "USB" else -1
                taps = signal.firwin(301, half, fs=AUDIO_RATE) * np.exp(
                    2j * np.pi * sgn * (200 + half) * n / AUDIO_RATE)
            else:
                taps = signal.firwin(201, self.bw / 2, fs=AUDIO_RATE)
            if mode == "CW":        # a narrow filter needs to be longer
                taps = signal.firwin(1201, self.bw / 2, fs=AUDIO_RATE)
            self.chan = Fir(taps)
            self.lp = Fir(signal.firwin(101, 3200 if mode != "AM" else 3800, fs=AUDIO_RATE), 1, np.float64)
            self.hp = Iir(*signal.butter(4, 280 if mode in ("NFM", "FM") else 120, "high", fs=AUDIO_RATE))
            self.deemph = one_pole(300, AUDIO_RATE)
            self.sub = Fir(signal.firwin(257, 300, fs=AUDIO_RATE), 32, np.float64)
            self.tone_buf = np.zeros(2048)
            self.beat = 0.0         # CW: phase of the tone, in turns
            self.lock = Carrier()   # DSB
        self.agc = 0.05
        self.carrier = 0.0

    def __call__(self, iq):
        n = len(iq)
        if self._nco is None or len(self._nco) != n:
            self._nco = np.exp(-2j * np.pi * self.offset / self.fs * np.arange(n)).astype(np.complex64)
            self._step = np.exp(-2j * np.pi * self.offset / self.fs * n)
        x = iq * (self._nco * np.complex64(self.phase))
        self.phase *= self._step
        self.phase /= abs(self.phase)
        x = self.stage1(x)
        info = {"dev": None, "ferr": None, "tone": None, "flat": None}
        if self.wide:
            hz = self._disc(self.chan(x), IF_RATE)
            info["ferr"] = float(hz.mean())
            info["rds"] = self.rds(hz)
            info["dev"] = float(np.percentile(np.abs(hz - hz.mean()), 99))
            audio = self.deemph(self.hp(self.audio_fir(hz))) / 75e3 * 0.8
            return audio, info
        x = self.chan(self.stage2(x))
        if self.mode in ("NFM", "FM"):
            hz = self._disc(x, AUDIO_RATE)
            info["ferr"] = float(np.median(hz))
            voice = info["flat"] = self.lp(hz)
            info["dev"] = float(np.percentile(np.abs(voice - np.median(voice)), 99))
            info["tone"] = self._ctcss(self.sub(hz))
            full = 2500 if self.mode == "NFM" else 5000
            return self.deemph(self.hp(voice)) / full * 1.8, info
        if self.mode == "AM":
            env = np.abs(x)
            m = float(env.mean()) + 1e-9
            c0, self.carrier = self.carrier or m, m
            level = np.linspace(c0, m, len(env))
            info["dev"] = float(np.percentile(np.abs(env / level - 1), 99))      # modulation depth, 0-1
            info["ferr"] = float(np.angle(np.sum(x[1:] * np.conj(x[:-1]))) * AUDIO_RATE / 2 / np.pi)
            return self.hp(self.lp(env / level - 1)) * 0.6, info
        if self.mode == "CW":
            hz = float(np.angle(np.sum(x[1:] * np.conj(x[:-1])))) * AUDIO_RATE / 2 / np.pi
            info["ferr"] = hz
            turns = self.beat + CW_PITCH / AUDIO_RATE * np.arange(len(x))
            self.beat = (self.beat + CW_PITCH / AUDIO_RATE * len(x)) % 1
            x = x * np.exp(2j * np.pi * turns)
        elif self.mode == "DSB":
            x = self.lock(x)
            info["ferr"] = self.lock.hz
        a = self.hp(self.lp(x.real.astype(float)))
        rms = float(np.sqrt(np.mean(a ** 2))) + 1e-7
        want = min(0.15 / rms, 3e3)
        g1 = want if want < self.agc else self.agc + (want - self.agc) * 0.06
        g = np.linspace(self.agc, g1, len(a))
        self.agc = g1
        return a * g, info

    def _disc(self, x, rate):
        y = np.empty(len(x), np.complex128)
        y[0] = x[0] * np.conj(self.prev)
        y[1:] = x[1:] * np.conj(x[:-1])
        self.prev = x[-1]
        return np.angle(y) * rate / (2 * np.pi)

    def _ctcss(self, sub):
        """Nearest standard CTCSS tone in the last 1.4 s, or None."""
        self.tone_buf = np.concatenate([self.tone_buf[len(sub):], sub])
        b = self.tone_buf - self.tone_buf.mean()
        if not np.all(self.tone_buf[:64]):
            return None         # still filling
        s = np.abs(np.fft.rfft(b * np.hanning(len(b)), 8192))
        df = 1500 / 8192
        lo, hi = int(62 / df), int(262 / df)
        k = lo + int(np.argmax(s[lo:hi]))
        amp = s[k] / (len(b) / 4)                       # tone deviation in Hz
        if amp < 150 or s[k] < 12 * np.median(s[lo:hi]):
            return None
        f = k * df
        t = CTCSS[np.argmin(np.abs(CTCSS - f))]
        return float(t) if abs(t - f) < 0.9 else None


class Carrier:
    """Finds the missing carrier of a double sideband signal and turns the signal to line up with it. Without this the two
    sidebands cancel each other in and out, as often as the tuning is off in Hz. Squaring the signal brings the carrier back, at twice its offset."""
    REACH = 300.0               # Hz the tuning can be off
    PART = 256                  # samples between corrections

    def __init__(self):
        self.hz, self.phase = 0.0, 0.0
        self.past = np.zeros(8192, np.complex128)

    def __call__(self, x):
        sq = x.astype(np.complex128) ** 2
        self.past = np.concatenate([self.past, sq])[-8192:]
        n = 16384
        s = np.abs(np.fft.fft(self.past * np.hanning(8192), n))
        f = np.fft.fftfreq(n, 1 / AUDIO_RATE)
        near = np.abs(f) <= 2 * self.REACH
        k = int(np.argmax(np.where(near, s, 0)))
        if s[k] > 6 * np.median(s[near]) and abs(f[k] / 2 - self.hz) > 6:
            self.hz = float(f[k]) / 2
        y = np.empty(len(x), np.complex128)
        for a in range(0, len(x), self.PART):
            part = x[a:a + self.PART]
            turn = self.phase + 2 * np.pi * self.hz / AUDIO_RATE * np.arange(len(part) + 1)
            z = part * np.exp(-1j * turn[:-1])
            e = float(np.angle(np.sum(z ** 2))) / 2
            y[a:a + self.PART] = z * np.exp(-1j * np.linspace(0, 0.3 * e, len(part)))
            self.phase = float(turn[-1] + 0.3 * e) % (2 * np.pi)
            self.hz = float(np.clip(self.hz + 0.03 * e * AUDIO_RATE / self.PART / 2 / np.pi, -self.REACH, self.REACH))
        return y


class Spectrum:
    """Averaged power spectrum. Values are dBFS per bin; bins run low to high frequency."""

    def __init__(self, fs):
        self.fs = fs
        w = signal.windows.blackmanharris(FFT_N, sym=False)
        self.win = (w / np.sqrt(np.sum(w ** 2) * FFT_N)).astype(np.float32)

    def __call__(self, iq):
        m = len(iq) // FFT_N
        seg = iq[:m * FFT_N].reshape(m, FFT_N) * self.win
        s = sfft.fft(seg, axis=1)
        p = (s.real ** 2 + s.imag ** 2).mean(axis=0)
        return np.fft.fftshift(p) + 1e-14

    def floor(self, p):
        """Noise power per bin: low percentile of the clean middle of the span, bias-corrected."""
        edge = int(FFT_N * 0.08)
        return float(np.percentile(p[edge:-edge], 25)) * 1.33

    def channel(self, p, offset, bw, side=0):
        """Power inside a channel. side: +1 upper sideband, -1 lower, 0 centred."""
        df = self.fs / FFT_N
        lo = offset - bw / 2 if side == 0 else (offset if side > 0 else offset - bw)
        a = int(np.clip(round(lo / df) + FFT_N // 2, 0, FFT_N - 1))
        b = int(np.clip(round((lo + bw) / df) + FFT_N // 2, a + 1, FFT_N))
        return float(p[a:b].sum()), b - a


# How far an RTL-SDR's own filters pull the display down, in dB, from the middle of the span to its edge in equal steps. Measured at quiet
# frequencies on the internal SDR. Only the picture is corrected: levels, squelch and scanning use the spectrum as received.
DROOP = {1200000: (0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0.2, 0.7, 1.6, 2.6, 3.2), 2400000: (0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0.3, 0.8, 1.7, 2.8, 4.4, 5.2)}


def flatten(fs):
    """What to add to a spectrum of an RTL-SDR, in dB per bin, so that plain noise draws a level line."""
    d = DROOP.get(fs)
    return np.interp(np.abs(np.linspace(-1, 1, FFT_N)), np.linspace(0, 1, len(d)), d).astype(np.float32) if d else np.zeros(FFT_N, np.float32)


def db(x):
    return 10 * np.log10(np.maximum(x, 1e-20))


class Squelch:
    """Opens on signal-to-noise, closes 3 dB lower after a short hang."""

    def __init__(self, threshold=6.0, hang_blocks=5):
        self.threshold, self.hang, self.n, self.open = threshold, hang_blocks, 0, False

    def __call__(self, snr):
        if self.threshold <= 0:
            self.open = True
        elif snr >= self.threshold:
            self.open, self.n = True, self.hang
        elif self.open and snr < self.threshold - 3:
            self.n -= 1
            if self.n <= 0:
                self.open = False
        return self.open


class AutoGain:
    """Steps the tuner gain so strong signals don't overload the 8-bit converter."""

    def __init__(self, gains, start_db=32.8, cap=402):
        self.gains, self.cap = gains, cap
        self.i = int(np.argmin(np.abs(np.array(gains) - start_db * 10)))
        self.peaks = deque(maxlen=12)

    def __call__(self, clip, rms_db):
        """Returns a new gain in tenths of a dB, or None to stay put."""
        if clip > 2e-3 and self.i > 0:
            self.i -= 1
            self.peaks.clear()
            return self.gains[self.i]
        self.peaks.append((clip, rms_db))
        if len(self.peaks) == self.peaks.maxlen and max(r for _, r in self.peaks) < -32 \
                and not any(c for c, _ in self.peaks) and self.gains[self.i] < self.cap and self.i + 1 < len(self.gains):
            self.i += 1
            self.peaks.clear()
            return self.gains[self.i]
        return None
