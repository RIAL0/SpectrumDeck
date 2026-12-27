"""The receive engine thread, audio output, and the AIO v2 power rail."""
import ctypes as C
import shutil
import subprocess
import threading
import time
from collections import deque

import numpy as np

from . import channels, devices, mac, sstv, wxsat
from .channels import MODE_BW
from .devices import SdrError
from .record import AudioRecorder, SignalRecorder
from .dsp import AUDIO_RATE, IF_RATE, AutoGain, Demod, Spectrum, Squelch, db

BLOCK_AT = {1200000: 51200, 2400000: 102400, 2000000: 81920}    # samples per block, about 42 ms


class Audio(threading.Thread):
    """Plays mono 48 kHz blocks through PulseAudio/PipeWire. The output is only open while there is something to hear."""
    IDLE = 2            # seconds of silence before it closes
    AGAIN = 600         # seconds before it restarts the sound system by itself once more
    CARDS = "/proc/asound/cards"
    STUCK = 5           # seconds after which a call that hasn't come back means the sound system hangs

    class Spec(C.Structure):
        _fields_ = [("format", C.c_int), ("rate", C.c_uint32), ("channels", C.c_uint8)]

    class Attr(C.Structure):
        _fields_ = [(n, C.c_uint32) for n in ("maxlength", "tlength", "prebuf", "minreq", "fragsize")]

    def __init__(self):
        super().__init__(daemon=True, name="audio")
        self.q, self.ev, self.alive, self.error = deque(), threading.Event(), True, ""
        self.muted = False                  # the mute button: let the output go at once
        self.calling = 0                    # since when it waits for the sound system, or 0
        self.mend = True                    # restart the sound system by itself when it hangs. settings.json: sound_mend
        self.mended = -self.AGAIN           # when it last did
        self.said = ""                      # news for the window, which clears it

    def problem(self):
        """What is wrong with the sound, or "". A sound adapter unplugged while it plays can leave the sound system hanging, and then nothing comes back at all."""
        since = self.calling
        return "The sound system doesn't answer" if since and time.monotonic() - since > self.STUCK else self.error

    @classmethod
    def cards(cls):
        """The numbers of the sound cards there are, a USB adapter included."""
        try:
            with open(cls.CARDS) as f:
                return {ln.split()[0] for ln in f if ln[:3].strip().isdigit()}
        except OSError:
            return set()

    def hangs(self):
        """No answer at all, or PulseAudio's own time-out (8). Other errors, such as no output there, aren't cured by a restart."""
        return self.problem().endswith(("doesn't answer", "error 8)"))

    def watch(self):
        """Beside the player, which can't help itself while it hangs. The window can hang along with the sound system, so this doesn't wait for a click."""
        while self.alive:
            time.sleep(1)
            if self.mend and self.hangs() and time.monotonic() - self.mended > self.AGAIN:
                self.mended = time.monotonic()
                wrong = restart_sound()
                self.said = f"{wrong}." if wrong else "The sound system had stopped answering, so it was restarted."
                if not wrong:
                    self.error = ""

    @staticmethod
    def library():
        if mac.ON:
            return mac.Player()
        lib = C.CDLL("libpulse-simple.so.0")
        lib.pa_simple_new.restype = C.c_void_p
        lib.pa_simple_write.argtypes = [C.c_void_p, C.c_char_p, C.c_size_t, C.c_void_p]
        lib.pa_simple_free.argtypes = [C.c_void_p]
        return lib

    def push(self, block):
        if len(self.q) < 6:                 # full queue: drop, so latency can't grow
            self.q.append(block)
        self.ev.set()

    def _open(self, lib):
        spec = self.Spec(3, AUDIO_RATE, 1)                      # PA_SAMPLE_S16LE
        none = 0xFFFFFFFF
        attr = self.Attr(none, int(AUDIO_RATE * 2 * 0.16), none, none, none)
        err = C.c_int()
        self.calling = time.monotonic()
        h = lib.pa_simple_new(None, b"SpectrumDeck", 1, None, b"Receiver", C.byref(spec), None, C.byref(attr),
                              C.byref(err))
        self.calling = 0
        self.error = "" if h else f"No audio output ({'Core Audio' if mac.ON else 'PulseAudio'} error {err.value})"
        return h

    def run(self):
        lib = self.library()
        h, heard, due = None, 0, 0
        there, looked = self.cards(), 0
        threading.Thread(target=self.watch, daemon=True, name="audio watch").start()
        while self.alive:
            if time.monotonic() - looked > 0.25:
                looked, was, there = time.monotonic(), there, self.cards()
                if was - there and h:               # a sound adapter was unplugged: let go at once, and give the system a moment to choose another
                    lib.pa_simple_free(h)
                    h = None
                    time.sleep(1.5)
                    self.q.clear()
            if h and time.monotonic() - heard > (0.1 if self.muted else self.IDLE):
                lib.pa_simple_free(h)               # with nothing to play the output is let go, or the uConsole's speaker hisses all the time
                h = None
            if not self.q:
                self.ev.wait(0.5)
                self.ev.clear()
                continue
            b = self.q.popleft()
            now = time.monotonic()
            if b.count(0) != len(b):
                heard = now
            elif h is None:                         # silence takes as long as it would have played, for what plays from the internet
                due = max(due, now) + len(b) / 2 / AUDIO_RATE
                time.sleep(max(0, due - now))
                continue
            if h is None:
                h, due = self._open(lib), 0
                if h is None:
                    time.sleep(2)
                    self.q.clear()
                    continue
            self.calling = time.monotonic()
            bad = lib.pa_simple_write(h, b, len(b), None) < 0
            self.calling = 0
            if bad:
                lib.pa_simple_free(h)
                h = None
        if h:
            lib.pa_simple_free(h)


def restart_sound():
    """Start this user's sound system again. Returns "" or what went wrong. It needs no password, and other programs get their sound back too."""
    def run(*cmd):
        return subprocess.run(cmd, timeout=20, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
    try:
        for units in (("wireplumber", "pipewire-media-session", "pipewire", "pipewire-pulse"), ("pulseaudio",)):
            here = [u for u in units if run("systemctl", "--user", "cat", f"{u}.service")]
            if here:
                return "" if run("systemctl", "--user", "restart", *here) else "The sound system could not be restarted"
    except subprocess.TimeoutExpired:
        return "The sound system did not restart in time"
    except OSError:
        pass
    return "This computer's sound system can't be restarted from here"


def set_rail(name, on):
    """Switch an AIO v2 power rail (SDR, LORA...). Returns True if the command ran."""
    tool = shutil.which("aiov2_ctl")
    if not tool:
        return False
    try:
        return subprocess.run([tool, name, "on" if on else "off"], timeout=15, stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def rail_is_on(name):
    tool = shutil.which("aiov2_ctl")
    if not tool:
        return False
    out = subprocess.run([tool, "--status"], capture_output=True, text=True, timeout=15).stdout
    return any(ln.split()[:1] == [name] and ln.split()[-1] == "ON" for ln in out.splitlines())


def sdr_rail(on):
    return set_rail("SDR", on)


class Engine(threading.Thread):
    """Owns the SDR. The GUI calls the setters and drains `frames`."""

    HOLD_BLOCKS = 47            # scanner stays 2 s after a signal drops
    FM_BLOCKS = 141             # and 6 s on a broadcast station, which never drops
    STEADY_BLOCKS = 94          # an airband signal whose sound never varies for 4 s is a bare carrier, not a voice
    STEADY = 0.1                # speech varies by 0.17 or more, carriers and hiss by 0.02 to 0.07 (spread of loudness over its mean)
    STEADY_FOR = 300            # seconds before the scanner listens to such a signal again

    def __init__(self, fs=1200000, ppm=0, deemph_us=50, source="internal"):
        super().__init__(daemon=True, name="engine")
        self.fs, self.ppm, self.deemph_us = fs, ppm, deemph_us
        self.lo, self.freq, self.mode, self.bw = 100000000, 100000000.0, "NFM", MODE_BW["NFM"]
        self.width = None                   # the bandwidth: None is the usual one for the mode, "auto" fits it to the signal, or Hz
        self.fitting = False
        self.filter = self.bw               # what the sound goes through; bw can be wider, for a tab that decodes
        self.volume, self.gain_mode, self.gain = 0.6, "auto", 328
        self.squelch = Squelch()
        self.frames = deque(maxlen=8)
        self.status, self.running, self.alive = "Starting", False, True
        self.rail_was_on = None             # as found at start, restored on exit
        self.blocks, self.have = deque(maxlen=8), threading.Event()
        self.count = self.valid_from = 0
        self.dropped = 0
        self.lock = threading.RLock()
        self.loud = {}                      # {Hz: ([(loudness, level)], when)} being judged
        self.steady = {}                    # {Hz: (level when judged, when)} airband carriers without a voice
        self.watch = []                     # [(freq, bw, side)] channels to measure in every block
        self.scan = None                    # {"plan": [(lo, [i])], ...}
        self.demod = None
        self.audio = Audio()
        self.source, self.dev = source, None
        self._new_device()
        self.had, self.missing = False, 0   # has a radio been open, and how often in a row the chosen one wasn't there
        self.radio_on = True                # the on/off button
        self.used_rail = self.muted = False
        self.away = False                   # the Int.Rdo tab plays another receiver's sound
        self.quiet = False                  # the mute button; "muted" is for tabs that have nothing to hear
        self.wake = threading.Event()
        self.sweep = None                   # {"los": [Hz], "k": n, "got": {...}} while a band sweep runs
        self.follow, self.shift = False, 0.0    # a satellite drifts as it passes: go along with it; how far that is now, in Hz
        self.pictures = sstv.Receiver()
        self.seen = None                    # the frequency and mode it is listening to
        self.iq_tap = self.audio_tap = None     # decoders: called with (raw bytes, lo, fs) / (demodulated audio)
        self.wav, self.iq, self.wx = AudioRecorder(AUDIO_RATE), SignalRecorder(), wxsat.Pass()
        self.label = ""                     # channel name, for recordings
        self.fine = False                   # the waterfall wants two rows from every block
        self.bias = False                   # power on the antenna plug. Off again whenever the SDR is opened
        self.data_only = False              # a decoder has the signal to itself: no channel filter, no audio

    def _new_device(self):
        """Create the chosen receiver. Its tuning range decides which channels are offered."""
        try:
            self.dev = devices.make(self.source)
        except OSError:                     # library missing: fall back to the RTL-SDR
            self.source, self.dev = "internal", devices.make("internal")
        if self.fs not in self.dev.rates:
            self.fs = self.dev.rates[-1]

    def set_source(self, key):
        """Switch receiver. The run loop closes the old one and opens the new one."""
        old = self.dev
        with self.lock:
            self.stop_scan()
            self.source = key
            self._new_device()
            self.lo = -1
            self.demod = None
            self.auto = AutoGain(self.dev.gains or [328], self.gain / 10, self.dev.gain_cap)
        old.cancel()
        self.wake.set()

    def power(self, on):
        self.radio_on = on
        self.wake.set()
        if not on:
            self.stop_scan()
            self.dev.cancel()

    # ---- controls (any thread) ----
    def tune(self, freq, mode, bw=None, lo=None, fresh=False):
        """fresh: another channel, so the bandwidth goes back to the usual one. bw: a decoder's own, whatever the user chose."""
        with self.lock:
            if fresh or self.width != "auto" and mode != self.mode:
                self.width = None
            self.freq, self.mode = float(freq), mode
            self.bw = bw or (self.width if self.width != "auto" else None) or MODE_BW[mode]
            self.filter = min(bw, MODE_BW[mode]) if bw else self.bw
            self.fitting = self.width == "auto" and not bw
            lim = self.fs * 0.43 - self.bw / 2
            if self.sweep is not None:
                self.sweep = None
            if lo is not None and abs(freq - lo) <= lim:
                self._set_lo(lo)
            elif abs(freq - self.lo) > lim:
                self._set_lo(freq + self.fs / 8)
            self.demod = None
            self.follow, self.shift = False, 0.0
            self.squelch.open = False

    def set_width(self, to):
        """None for the usual width of the mode, "auto" to fit it to the signal, or Hz."""
        with self.lock:
            self.width, self.fitting = to, to == "auto"
            self.bw = self.filter = MODE_BW[self.mode] if to in (None, "auto") else to
            self.demod = None

    def _set_lo(self, lo):
        lo = int(round(lo))
        if lo != self.lo:
            old, self.lo = self.lo, lo
            if self.running:
                self.dev.set_freq(lo)
                if abs(lo - old) > 5e6:
                    self.auto.fresh()
            # blocks already in flight still hold the old frequency; crossing into or out of HF takes longer
            slow = self.dev.direct and (lo < devices.HF_EDGE) != (old < devices.HF_EDGE)
            self.valid_from = self.count + (9 if slow else 3)

    def pan(self, delta):
        """Slide the view by delta Hz. The tuned frequency stays put until it would leave the view."""
        with self.lock:
            self.scan = None
            lo = min(max(self.lo + delta, self.dev.lo_hz + 1e5), self.dev.hi_hz - self.fs / 2)
            lim = self.fs * 0.43 - self.bw / 2
            freq = min(max(self.freq, lo - lim), lo + lim)
            if freq != self.freq:
                self.freq = float(min(max(round(freq / 2500) * 2500, lo - lim), lo + lim))
                self.squelch.open = False
            self.demod = None
            self._set_lo(lo)

    def set_gain(self, mode, tenths=None):
        with self.lock:
            self.gain_mode = mode
            if tenths is not None:
                self.gain = tenths
            self.auto = AutoGain(self.dev.gains or [328], self.gain / 10, self.dev.gain_cap)
            if self.running:
                self.dev.set_gain(self.gain)

    def set_bias(self, on):
        """Power on the antenna plug, for an amplifier or an active antenna. True when the SDR has done it."""
        with self.lock:
            ok = bool(self.running and self.dev.set_bias(on))
            self.bias = on and ok
        return ok

    def set_ppm(self, ppm):
        """Correct the SDR's clock, in parts per million. It is set when the SDR opens, so it is opened again."""
        self.ppm = ppm
        if self.radio_on:
            self.set_source(self.source)

    def set_rate(self, fs):
        with self.lock:
            self.fs = fs
            self.demod = None
        self.dev.cancel()                           # the run loop reopens at the new rate

    def start_scan(self, plan, channels):
        with self.lock:
            self.scan = {"plan": plan, "ch": channels, "w": -1, "i": None, "hold": 0, "skip": set(), "done": set()}
            self._scan_next()

    def stop_scan(self):
        with self.lock:
            self.scan = None

    def scan_next(self):
        """Move on now. Unlike scan_skip, the channel is checked again on the next pass."""
        with self.lock:
            s = self.scan
            if s and s["i"] is not None:
                s["done"].add(s["i"])
                s["i"], s["seen"], s["prev"] = None, 0, set()

    def start_sweep(self, start, stop):
        """Hop across a band wider than one tuner span. Finished sweeps go to `frames`."""
        with self.lock:
            self.scan = None
            use = self.fs * 0.8
            n = max(1, int(np.ceil((stop - start) / use)))
            los = [start + (k + 0.5) * (stop - start) / n for k in range(n)]
            self.sweep = {"start": start, "stop": stop, "los": los, "k": 0, "got": []}
            self._set_lo(los[0])

    def _sweep_step(self, p, lo):
        s = self.sweep
        width = (s["stop"] - s["start"]) / len(s["los"])
        n = max(8, int(2048 / len(s["los"])))
        mid, half = len(p) // 2, width / 2 / self.fs * len(p)
        edges = np.linspace(mid - half, mid + half, n + 1).astype(int)
        s["got"].append(np.maximum.reduceat(p, edges[:-1])[:n])
        s["k"] += 1
        if s["k"] == len(s["los"]):
            row = db(np.concatenate(s["got"])).astype(np.float32)
            self.frames.append({"sweep": row, "start": s["start"], "stop": s["stop"]})
            s["k"], s["got"] = 0, []
        self._set_lo(s["los"][s["k"]])

    def scan_skip(self):
        with self.lock:
            s = self.scan
            if s and s["i"] is not None:
                s["skip"].add(s["i"])
                s["i"] = None

    def stop(self):
        self.alive = False
        self.wake.set()
        self.wav.stop()
        self.iq.stop()
        self.wx.stop()
        self.dev.cancel()
        self.audio.alive = False

    # ---- scanner ----
    @staticmethod
    def constant(c):
        """Broadcast stations never stop talking, so the scanner gives each a fixed time."""
        return c.mode == "WFM" or (c.mode == "AM" and c.freq < 26e6)

    def _scan_next(self):
        s = self.scan
        s["w"] = (s["w"] + 1) % len(s["plan"])
        s["i"], s["seen"], s["prev"] = None, 0, set()
        s["done"].clear()
        self._set_lo(s["plan"][s["w"]][0])

    def silent(self, c, level):
        """True while a channel only has the carrier already judged voiceless. A stronger signal there is something new."""
        was = self.steady.get(c.freq)
        return bool(was and time.time() - was[1] < self.STEADY_FOR and level < was[0] + 4)

    def _scan_step(self, levels, loud=None):
        """levels: {channel index: snr dB} for the current window. loud: how loud the held channel sounds in this block."""
        s = self.scan
        thr = max(self.squelch.threshold, 4.0)
        if s["i"] is not None:
            c, level = s["ch"][s["i"]], levels.get(s["i"], -99)
            if loud is not None and c.mode == "AM" and not self.constant(c) and len(s["ch"]) > 1:
                s["fresh"] += 1
                if level >= thr - 3 and s["fresh"] > 8:             # the first few blocks are the filters settling
                    had, last = self.loud.get(c.freq, ([], 0.0))    # a weak carrier comes and goes, so visits in the last minute add up
                    now = time.time()
                    self.loud[c.freq] = ((had if now - last < 60 else []) + [(loud, level)])[-self.STEADY_BLOCKS:], now
                v = np.array(self.loud.get(c.freq, ([], 0))[0])
                if len(v) == self.STEADY_BLOCKS:
                    if v[:, 0].std() < self.STEADY * v[:, 0].mean():
                        self.steady[c.freq] = float(np.median(v[:, 1])), time.time()
                        del self.loud[c.freq]
                        s["done"].add(s["i"])
                        s["i"], s["seen"] = None, 0
                        return
            if not self.constant(s["ch"][s["i"]]) and levels.get(s["i"], -99) >= thr - 3:
                s["hold"] = self.HOLD_BLOCKS
            else:
                s["hold"] -= 1
                if s["hold"] <= 0:          # look for other signals in this window before moving on
                    s["done"].add(s["i"])
                    s["i"], s["seen"] = None, 0
            return
        s["seen"] += 1
        hot = [(v, i) for i, v in levels.items() if v >= (thr if s["ch"][i].mode != "WFM" else 3.0) and i not in s["skip"]
               and i not in s["done"] and not s["ch"][i].skip and not self.silent(s["ch"][i], v)]
        steady = [h for h in hot if h[1] in s["prev"]]      # two blocks running, so a click can't stop the scan
        s["prev"] = {i for _, i in hot}
        if steady:
            i = max(steady)[1]
            c = s["ch"][i]
            self.label = c.name
            s["fresh"] = 0
            s["i"], s["hold"] = i, self.FM_BLOCKS if self.constant(c) else self.HOLD_BLOCKS
            self.tune(c.freq, c.mode, lo=self.lo, fresh=True)
        elif s["seen"] >= 2 and not hot:
            self._scan_next()

    # ---- threads ----
    def run(self):
        self.audio.start()
        worker = threading.Thread(target=self._dsp_loop, daemon=True, name="dsp")
        worker.start()
        while self.alive:
            if not self.radio_on:
                self.status = ""
                if self.used_rail:          # never cut power to an SDR another program is using
                    sdr_rail(False)
                    self.used_rail = False
                self.wake.clear()
                while self.alive and not self.radio_on:
                    self.wake.wait(1)
                continue
            try:
                self._session()
            except SdrError as e:
                self.status = str(e)
            except OSError as e:
                self.status = f"SDR library problem: {e}"
            self.running = False
            self.dev.close()
            for _ in range(20):
                if self.alive and self.status and self.radio_on:
                    time.sleep(0.1)
        if self.rail_was_on is False and self.radio_on:
            sdr_rail(False)                 # leave the rail as it was found

    def _find_radio(self):
        """On a computer without the AIO v2 board: when the chosen radio isn't there, take the one that is."""
        key = devices.full_key(self.source)
        if key != self.source:                  # from before 4.4
            self.source, self.dev.product = key, devices.split(key)[1]
        if devices.board() or self.dev.present():
            self.missing = 0
            return
        self.missing += 1
        if self.had and self.missing < 3:       # a loose plug: give it a moment to come back
            return
        key = devices.first()
        if key and key != self.source:
            self.set_source(key)
            self.missing = 0
        elif not key:
            raise SdrError("No SDR found. Plug one into a USB socket and it starts by itself.")

    def _session(self):
        self._find_radio()
        dev = self.dev
        if self.source != "internal" and not dev.present():
            raise SdrError("The chosen SDR is not plugged in. Connect it, or pick another in Setup.")
        if self.source == "internal" and self.rail_was_on is None:
            self.rail_was_on = dev.present()
        if self.source == "internal" and not dev.present():
            self.status = "Powering the SDR on"
            if not sdr_rail(True):
                raise SdrError("No SDR found, and its power rail could not be switched on with aiov2_ctl.")
            t = time.time() + 8
            while not dev.present() and time.time() < t and self.alive and self.radio_on:
                time.sleep(0.25)
            if not dev.present():
                raise SdrError("The SDR rail is on but no receiver appeared on USB.")
            time.sleep(0.5)
        with self.lock:
            fs = self.fs
            if self.lo < 0:
                self.lo = int(self.freq + fs / 8)
            lo = self.lo
        self.dev_fs = fs
        self.bias = False
        dev.open(fs, lo, self.ppm)
        self.used_rail = self.used_rail or dev.internal
        self.had = True
        channels.RANGE[:] = [dev.lo_hz, dev.hi_hz]
        with self.lock:
            self.blocks.clear()
            self.running = True
            if self.lo != lo:               # tuned while the SDR was opening
                if self.lo < 0:
                    self.lo = int(self.freq + fs / 8)
                dev.set_freq(self.lo)
            self.demod = None
            self.valid_from = self.count + 3
            self.set_gain(self.gain_mode, self.gain)
        self.status = ""
        self.last_block = time.time()
        ended = threading.Event()
        threading.Thread(target=self._watchdog, args=(dev, ended), daemon=True).start()
        try:
            dev.read(self._on_block, BLOCK_AT[fs] * 2)
        finally:
            self.running = False
            ended.set()
        dev.close()
        if self.alive and fs == self.fs and dev is self.dev and self.radio_on:
            self.status = "The SDR stopped. Reconnecting"
        else:
            self.status = ""

    def _watchdog(self, dev, ended):
        while not ended.wait(0.5):
            # stalled, or asked to stop or change while it was still opening
            if time.time() - self.last_block > 3 or self.dev_fs != self.fs or dev.closing or dev is not self.dev or not self.alive:
                dev.cancel()

    def _on_block(self, raw):
        self.last_block = time.time()
        self.count += 1
        if len(self.blocks) == self.blocks.maxlen:
            self.dropped += 1
        self.blocks.append((self.count, self.lo, self.dev_fs, raw))
        self.have.set()

    def hush(self):
        if not self.away:
            self.audio.push(bytes(4096))

    def play(self, x, freq, mode):
        """A block of sound that didn't come from the SDR. Waits until there is room for it."""
        x = np.tanh(x)
        self.wav.feed((x * 26000).astype("<i2").tobytes(), True, self.label, freq, mode)
        until = time.time() + 1
        while len(self.audio.q) >= 4 and time.time() < until and self.alive:
            time.sleep(0.005)
        if self.away:
            self.audio.push((x * (0 if self.quiet else self.volume) * 32000).astype("<i2").tobytes())

    def track(self, shift):
        """Follow the drift of the satellite just tuned to, which is this many Hz off now."""
        with self.lock:
            self.follow, self.shift, self.demod = True, float(shift), None

    def _shift(self, demod, freq, to):
        reach = freq * 3e-5                 # nothing in orbit drifts more than this
        to = min(max(to, -reach), reach)
        demod.shift(to - self.shift)
        self.shift = to

    def _drift(self, demod, freq, snr, look):
        """A satellite that isn't where the tuning is: go to where it is, once it is clear. Returns how strong it is there."""
        if snr > 6:
            self.lost = 0
            return snr
        self.lost = getattr(self, "lost", 0) + 1
        if self.lost < 10:
            return snr
        self.lost = 0
        top, d = max((look(d), d) for d in np.linspace(-3e-5, 3e-5, 15) * freq)
        if top > 6 and top > snr + 2:
            self._shift(demod, freq, d)
            return top
        return snr

    def _picture(self, sound, freq, mode, scan):
        """Look for pictures in the sound of the main tab."""
        on = mode in ("NFM", "FM", "USB", "LSB") and scan is None and self.audio_tap is None and not self.away
        if self.seen != (on and (freq, mode)):
            self.pictures.reset()           # one that was coming in is still told with the old frequency
            self.seen = on and (freq, mode)
        if on:
            self.pictures.feed(sound)

    def _dsp_loop(self):
        lut = ((np.arange(256) - 127.4) / 128).astype(np.float32)
        spec, dc, silent = None, 0j, np.zeros(2048)
        gate = 0.0
        while self.alive:
            if not self.blocks:
                self.have.wait(0.5)
                self.have.clear()
                continue
            n, lo, fs, raw = self.blocks.popleft()
            with self.lock:
                if fs != self.fs or lo != self.lo or n < self.valid_from:
                    self.hush()
                    continue
                if fs % IF_RATE and not self.data_only:     # leaving ADS-B: its rate is about to change back
                    self.hush()
                    continue
                if self.demod is None and not self.data_only:
                    self.demod = Demod(fs, self.freq + self.shift - self.lo, self.mode, self.filter,
                                       self.deemph_us)
                    if self.fitting:
                        self.demod.follow()
                demod, freq, mode, bw, watch, scan = (self.demod, self.freq, self.mode, self.bw, self.watch,
                                                      self.scan)
            self.iq.feed(raw, lo, fs)
            if self.iq_tap:
                self.iq_tap(raw, lo, fs)
            u8 = np.frombuffer(raw, np.uint8)
            clip = float(np.count_nonzero((u8 == 0) | (u8 == 255))) / len(u8)
            iq = lut[u8].view(np.complex64)
            m = complex(iq.mean())
            dc += (m - dc) * 0.2
            iq = iq - np.complex64(dc)
            if self.wx.on:
                self.wx.feed(iq, freq, lo, fs)
            if spec is None or spec.fs != fs:
                spec = Spectrum(fs)
            spec.fine = self.fine
            p = spec(iq)
            if self.sweep is not None:
                with self.lock:
                    if self.sweep is not None and lo == int(round(self.sweep["los"][self.sweep["k"]])):
                        self._sweep_step(p, lo)
                self.hush()
                continue
            floor = spec.floor(p)
            if self.data_only or demod is None:
                rms = float(db(np.mean(iq.real ** 2 + iq.imag ** 2)))
                self.hush()
                self.frames.append({"gain": self.gain, "freq": freq, "psd": db(p).astype(np.float32), "lo": lo, "fs": fs, "floor": float(db(floor)),
                                    "level": rms, "snr": 0.0, "open": False, "clip": clip, "adc": rms, "near": {}, "audio": silent,
                                    "dev": None, "ferr": None, "tone": None})
                continue

            def measure(f, w, side):
                s, bins = spec.channel(p, f - lo, w, side)
                return db(s), db(s / (floor * bins))

            side = {"USB": 1, "LSB": -1}.get(mode, 0)
            level, snr = measure(freq + self.shift, bw, side)
            if self.follow and not side:
                snr = self._drift(demod, freq, snr, lambda d: measure(freq + d, bw, side)[1])
            self.squelch.hang = 28 if mode == "CW" else 5        # stay open between slow Morse words: 1.2 s
            opened = self.squelch(snr) or mode == "WFM"      # broadcast stations never stop: no squelch
            reach = fs * 0.46
            near = {k: measure(f, w, sd)[1] for k, (f, w, sd) in enumerate(watch) if abs(f - lo) < reach}
            audio, info = demod(iq)
            if demod.fit and demod.bw != bw:
                with self.lock:
                    if demod is self.demod:
                        self.bw = self.filter = demod.bw
            flat = info.pop("flat")
            if self.follow and flat is not None and snr > 8:
                self._shift(demod, freq, self.shift + 0.1 * info["ferr"])
            self._picture(audio if flat is None else flat / 5000, freq, mode, scan)
            if self.audio_tap:
                self.audio_tap(flat if flat is not None else audio)
            loud = float(np.sqrt(np.mean(np.square(audio)))) if mode == "AM" and scan is not None and scan["i"] is not None and freq == scan["ch"][scan["i"]].freq else None
            target = 1.0 if opened and (scan is None or scan["i"] is not None) else 0.0
            ramp = np.linspace(gate, target, len(audio))
            gate = target
            audio = np.tanh(audio * ramp) if target or ramp[0] else silent
            if not self.away:
                self.wav.feed((audio * 26000).astype("<i2").tobytes(), bool(target or ramp[0]), self.label, freq, mode)
            if not self.away:
                self.audio.push((audio * (0 if self.muted or self.quiet or self.wx.on else self.volume) * 32000).astype("<i2").tobytes())
            rms = float(db(np.mean(iq.real ** 2 + iq.imag ** 2)))
            if self.gain_mode == "auto" and not self.dev.hf:
                g = self.auto(clip, rms)
                if g is not None:
                    self.gain = g
                    self.dev.set_gain(g)
            with self.lock:
                if self.scan is not None and scan is self.scan and lo == self.lo:
                    group = scan["plan"][scan["w"]][1]
                    self._scan_step({i: measure(scan["ch"][i].freq, MODE_BW[scan["ch"][i].mode],
                                                {"USB": 1, "LSB": -1}.get(scan["ch"][i].mode, 0))[1]
                                     for i in group}, loud)
            self.frames.append({"gain": self.gain, "freq": freq, "psd": db(p).astype(np.float32), "lo": lo, "fs": fs, "floor": float(db(floor)),
                                "level": float(level), "snr": float(snr), "open": opened, "clip": clip, "adc": rms,
                                "near": near, "audio": audio, "halves": spec.halves and [db(x).astype(np.float32) for x in spec.halves], **info})
