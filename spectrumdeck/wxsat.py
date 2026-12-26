"""Weather pictures from the Meteor satellites (LRPT, 137.9 MHz). The pass is recorded, and SatDump makes the pictures afterwards."""
import glob
import os
import re
import shutil
import subprocess
import threading
import time

import numpy as np
from PyQt6.QtGui import QImage
from scipy import signal

from . import record
from .dsp import Fir

RATE = 150000               # samples a second that are kept: the signal is about 120 kHz wide
LEAST = 40                  # seconds: a shorter recording has too few lines for a picture
CACHE = os.path.expanduser("~/.cache/spectrumdeck/pass")
BEST = ("MSA", "Natural_Color", "3a21", "221", "124", "Thermal", "Microphysics")    # the nicest first
PLAIN = {"MSA": "clouds over a map", "AVHRR_3a21_False_Color": "daylight and infrared", "AVHRR_221_False_Color": "daylight"}


def there():
    return shutil.which("satdump") is not None


def number(name):
    """SatDump's name for a Meteor satellite, or None."""
    m = re.search(r"METEOR.*?M\s*N?2[ -]+([34])\b", name.upper())
    return m and f"M2-{m[1]}"


def results(folder):
    """The pictures SatDump made, the best first, as (path, what it shows)."""
    out = []
    for p in glob.glob(os.path.join(glob.escape(folder), "MSU-MR", "*_corrected.png")):
        what = re.sub(r"^msu_mr_(rgb_)?|_corrected\.png$", "", os.path.basename(p))
        out.append((next((k for k, w in enumerate(BEST) if w in what), len(BEST)), what, p))
    if not out:                                         # no colours: the plain channels
        out = [(0, "channel " + p[-5], p) for p in sorted(glob.glob(os.path.join(glob.escape(folder), "MSU-MR", "MSU-MR-[1-6].png")))]
    return [(p, PLAIN.get(what, what.replace("_", " "))) for _, what, p in sorted(out)]


class Pass:
    """One pass: waits for the satellite to rise, records it, and has the pictures made. feed() is called by the radio."""

    def __init__(self):
        self.on = False                                 # waiting or recording
        self.lock, self.f, self.work = threading.Lock(), None, None
        self.name, self.freq, self.rise, self.set, self.count = "", 0, None, None, 0
        self.message, self.made = "", []                # something to tell; finished pictures for the window: (path, satellite)

    def start(self, name, freq, rise=None, sets=None, north=False):
        self.stop()
        with self.lock:
            self.name, self.freq, self.rise, self.set, self.north = name, freq, rise, sets, north
            self.count, self.fs, self.scale, self.on = 0, None, None, True

    def feed(self, iq, freq, lo, fs):
        """A block of samples, and what the radio is tuned to."""
        now = time.time()
        if freq != self.freq or self.set and now > self.set + 5:
            self.stop()
            return
        if self.rise and now < self.rise - 5 or fs % RATE:
            return
        with self.lock:
            if not self.on:
                return
            try:
                if self.f is None:
                    os.makedirs(CACHE, exist_ok=True)
                    if shutil.disk_usage(CACHE).free < record.MIN_FREE:
                        self.on, self.message = False, "The pass isn't recorded: less than 2 GB of disk is free"
                        return
                    self.f = open(os.path.join(CACHE, "pass.cs8"), "wb")
                if (fs, lo) != self.fs:
                    self.fs, self.turn = (fs, lo), 0.0
                    self.fir, self.left = Fir(signal.firwin(12 * (fs // RATE) + 1, 66e3, fs=fs), fs // RATE), np.zeros(0, np.complex64)
                step = (freq - lo) / fs
                x = iq * np.exp(-2j * np.pi * (self.turn + step * np.arange(len(iq)))).astype(np.complex64)
                self.turn = (self.turn + step * len(iq)) % 1
                x = np.concatenate([self.left, x])
                k = len(x) // self.fir.d * self.fir.d
                self.left = x[k:]
                y = self.fir(x[:k])
                rms = float(np.sqrt(np.mean(np.abs(y) ** 2))) or 1e-6
                self.scale = rms if self.scale is None else self.scale + 0.05 * (rms - self.scale)      # the strength changes during a pass
                np.clip(np.round(np.stack([y.real, y.imag], 1) * (30 / self.scale)), -127, 127).astype(np.int8).tofile(self.f)
                self.count += len(y)
            except OSError as e:
                self.on, self.message = False, f"Recording the pass stopped: {e.strerror}"
                self._close()

    def _close(self):
        if self.f:
            self.f.close()
        self.f = None

    @property
    def seconds(self):
        return self.count / RATE

    def stop(self):
        """The pass is over, or something else is tuned. Pictures are made from what there is."""
        with self.lock:
            if not self.on:
                return
            self.on, had = False, self.f is not None
            self._close()
            if had and self.seconds < LEAST:
                self.message = f"No weather picture: only {self.seconds:.0f} s were recorded"
            elif had:
                path = os.path.join(CACHE, f"last {self.count % 2}.cs8")
                os.replace(os.path.join(CACHE, "pass.cs8"), path)
                self.work = threading.Thread(target=self.make, args=(path, self.name, time.time() - self.seconds, self.north), daemon=True)
                self.work.start()

    def make(self, path, name, began, north=False):
        out = path[:-4]
        shutil.rmtree(out, ignore_errors=True)
        which = number(name)
        try:
            with open(out + ".log", "wb") as log:
                subprocess.run(["nice", "-n", "15", "satdump", "meteor_m2-x_lrpt", "baseband", path, out, "--samplerate", str(RATE), "--baseband_format", "cs8",
                                *(["--satellite_number", which] if which else [])], stdin=subprocess.DEVNULL, stdout=log, stderr=log, timeout=900, cwd=CACHE)
        except (OSError, subprocess.TimeoutExpired):
            pass                                        # its exit code says little: what counts is whether there are pictures
        got = results(out)
        try:
            for p, what in reversed(got[:4]):           # the best one last, so that is the one that stays on the screen
                to = record.unique(os.path.join(record.folder("Pictures"), f"{record.stamp(began)} {record.safe(name)} {record.safe(what)}.png"))
                if north:                               # it starts in the south, so the picture is upside down
                    if not QImage(p).mirrored(True, True).save(to):
                        raise OSError(0, "the file can't be written")
                else:
                    shutil.copyfile(p, to)
                self.made.append((to, name))
            self.message = "" if got else f"No picture from {name}: the signal was too weak. A better antenna or a higher pass helps"
        except OSError as e:
            self.message = f"The weather picture couldn't be saved: {e.strerror}"
        shutil.rmtree(out, ignore_errors=True)
        if got:
            os.remove(path)

    @property
    def note(self):
        """What it is doing, for the line at the bottom."""
        at = lambda t: time.strftime("%H:%M", time.localtime(t))
        if self.on and self.rise and time.time() < self.rise - 5:
            return f"{self.name} rises at {at(self.rise)}. Stay on this frequency: the recording starts by itself, and the sound is off"
        if self.on:
            s = int(self.seconds)
            return f"Recording {self.name}, {s // 60}:{s % 60:02}" + (f". It sets at {at(self.set)}, then the picture is made" if self.set else "") + ". Sound off"
        if self.work and self.work.is_alive():
            return f"Making the pictures from {self.name}"
        return ""
