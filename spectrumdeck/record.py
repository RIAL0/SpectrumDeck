"""Recording: audio as WAV, raw signals as SigMF, tables as CSV. Everything lands in ~/Documents/SpectrumDeck."""
import csv
import json
import os
import re
import shutil
import struct
import threading
import time
import wave

HOME = os.path.expanduser("~/Documents/SpectrumDeck")
MIN_FREE = 2 * 1024 ** 3
WAV_MAX = 1800 * 1024 ** 2         # start a new file well before the 4 GB limit of WAV


def folder(kind):
    d = os.path.join(HOME, kind)
    os.makedirs(d, exist_ok=True)
    return d


def stamp(t=None):
    return time.strftime("%Y-%m-%d %H.%M.%S", time.localtime(t))


def safe(name):
    return re.sub(r"[^\w .+-]+", "-", name).strip(" .-")[:60] or "unnamed"


def unique(path):
    root, ext = os.path.splitext(path)
    n, out = 2, path
    while os.path.exists(out):
        out, n = f"{root} ({n}){ext}", n + 1
    return out


def put_comment(path, text):
    """Add a comment to a finished WAV, in the place players and editors look for it."""
    body = text.encode() + b"\0"
    body += b"\0" * (len(body) % 2)
    chunk = b"INFOICMT" + struct.pack("<I", len(body)) + body
    with open(path, "r+b") as f:
        f.seek(0, 2)
        f.write(b"LIST" + struct.pack("<I", len(chunk)) + chunk)
        size = f.tell()
        f.seek(4)
        f.write(struct.pack("<I", size - 8))


def set_comment(path, text):
    """Replace the comment in a finished recording. Only sound and raw signals can hold one."""
    text = text.strip()
    if path.endswith(".sigmf-data"):
        with open(path[:-4] + "meta") as f:
            meta = json.load(f)
        meta["global"].pop("spectrumdeck:comment", None)
        if text:
            meta["global"]["spectrumdeck:comment"] = text
        with open(path[:-4] + "meta.part", "w") as f:
            json.dump(meta, f, indent=1)
        os.replace(path[:-4] + "meta.part", path[:-4] + "meta")
    elif path.endswith(".wav"):
        with open(path, "r+b") as f:
            end = 44 + struct.unpack("<I", f.read(44)[40:44])[0]
            f.seek(end)
            if f.read(4) not in (b"LIST", b""):         # something another program added: leave it alone
                raise OSError(22, "This file can't take a comment")
            f.truncate(end)
            f.seek(4)
            f.write(struct.pack("<I", end - 8))
        if text:
            put_comment(path, text)
    else:
        raise OSError(22, "Only sound and raw signals can hold a comment")


def comment_in(path):
    """The comment saved in a recording, or an empty text."""
    try:
        if path.endswith(".sigmf-data"):
            with open(path[:-4] + "meta") as f:
                return json.load(f)["global"].get("spectrumdeck:comment", "")
        if path.endswith(".wav"):
            with open(path, "rb") as f:
                head = f.read(44)
                f.seek(44 + struct.unpack("<I", head[40:44])[0])
                m = re.match(rb"LIST....INFOICMT....(.*?)\0", f.read(65536), re.S)
                return m[1].decode(errors="replace") if m else ""
    except (OSError, ValueError, KeyError, struct.error):
        pass
    return ""


class AudioRecorder:
    """Writes what you hear. Silence behind a closed squelch is left out; each channel gets its own file."""

    def __init__(self, rate=48000):
        self.rate, self.on, self.seconds, self.files = rate, False, 0.0, []
        self.w, self.key, self.lock = None, None, threading.Lock()
        self.error, self.size = "", 0
        self.about = lambda freq: ""         # your comment on a frequency, set by the window

    def start(self):
        with self.lock:
            self.on, self.seconds, self.files, self.error = True, 0.0, [], ""

    def feed(self, pcm, opened, name, freq, mode):
        if not self.on:
            return
        with self.lock:
            if self.key != (freq, mode) or self.size > WAV_MAX:
                self._close()
                self.key = (freq, mode)
            if not opened or not self.on:
                return
            try:
                if self.w is None:
                    if shutil.disk_usage(folder("Audio")).free < MIN_FREE:
                        self.on, self.error = False, "Recording stopped: less than 2 GB of disk is free"
                        return
                    self.size = 0
                    p = unique(os.path.join(folder("Audio"), f"{stamp()} {safe(name)}{f' {freq / 1e6:.4f} {mode}' if freq else ''}.wav"))
                    self.w = wave.open(p, "wb")
                    self.w.setnchannels(1)
                    self.w.setsampwidth(2)
                    self.w.setframerate(self.rate)
                    self.files.append(p)
                self.w.writeframes(pcm)
                self.size += len(pcm)
                self.seconds += len(pcm) / 2 / self.rate
            except OSError as e:
                self.on, self.error = False, f"Recording stopped: {e.strerror}"
                self._close()

    def _close(self):
        if self.w:
            try:
                self.w.close()
                text = self.about(self.key[0])
                if text:
                    put_comment(self.files[-1], text)
            except OSError:
                pass
        self.w = None

    def stop(self):
        with self.lock:
            self.on = False
            self._close()
            self.key = None
            return list(self.files)


class SignalRecorder:
    """Raw I/Q in SigMF: a .sigmf-data file of unsigned bytes and a .sigmf-meta file that describes it."""

    def __init__(self):
        self.on, self.f, self.lock, self.bytes, self.path, self.error = False, None, threading.Lock(), 0, "", ""

    def start(self, name, freq, hw, about=lambda: ""):
        """about: gives your comment on what is recorded. It is asked at the end, so a comment made meanwhile counts."""
        with self.lock:
            self.about = about
            base = os.path.join(folder("Signals"), f"{stamp()} {safe(name)} {freq / 1e6:.4f}")
            self.path = unique(base + ".sigmf-data")
            self.f, self.bytes, self.error = open(self.path, "wb"), 0, ""
            self.meta = {"global": {"core:datatype": "cu8", "core:version": "1.0.0", "core:hw": hw,
                                    "core:recorder": "SpectrumDeck", "core:description": name},
                         "captures": [], "annotations": [{"core:sample_start": 0, "core:label": name,
                                                          "core:comment": f"tuned to {freq / 1e6:.6f} MHz"}]}
            self.fs, self.lo, self.on = None, None, True

    def feed(self, raw, lo, fs):
        if not self.on:
            return
        with self.lock:
            if not self.on:
                return
            if self.fs is None:
                self.fs = self.meta["global"]["core:sample_rate"] = fs
            if fs != self.fs:
                self._finish("the sample rate changed")
                return
            if lo != self.lo:
                self.lo = lo
                self.meta["captures"].append({"core:sample_start": self.bytes // 2, "core:frequency": lo,
                                              "core:datetime": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
            try:
                if self.bytes % (len(raw) * 128) == 0 and shutil.disk_usage(HOME).free < MIN_FREE:
                    self._finish("less than 2 GB of disk is free")
                    return
                self.f.write(raw)
                self.bytes += len(raw)
            except OSError as e:
                self._finish(e.strerror)

    def _finish(self, why=""):
        self.on = False
        self.error = f"Signal recording stopped: {why}" if why else ""
        if self.f:
            self.f.close()
            self.f = None
            text = self.about()
            if text:
                self.meta["global"]["spectrumdeck:comment"] = text
                self.meta["annotations"][0]["core:comment"] += f". {text}"
            with open(self.path[:-4] + "meta", "w") as m:
                json.dump(self.meta, m, indent=1)

    def stop(self):
        with self.lock:
            if self.on:
                self._finish()
            return self.path


def plain(v):
    """Text that a spreadsheet would run as a formula gets a ' in front: network and device names come from strangers."""
    v = str(v)
    return "'" + v if v[:1] in ("=", "@", "\t", "\r") or v[:1] in ("+", "-") and not re.fullmatch(r"[+-][\d.,]+( ?[\w%°/]+)?", v) else v


def save_table(name, header, rows):
    p = unique(os.path.join(folder("Logs"), f"{stamp()} {safe(name)}.csv"))
    with open(p, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows([plain(v) for v in r] for r in rows)
    return p


def save_text(name, ext, text):
    p = unique(os.path.join(folder("Logs"), f"{stamp()} {safe(name)}.{ext}"))
    with open(p, "w", encoding="utf-8") as f:
        f.write(text)
    return p


def capture_path(t=None):
    """Where the next Wi-Fi capture goes."""
    return unique(os.path.join(folder("Captures"), f"{stamp(t)} Wi-Fi.pcap"))


def picture_file(name, freq, mode):
    return unique(os.path.join(folder("Pictures"), f"{stamp()} {safe(name)} {freq / 1e6:.4f} {mode}.png"))


def listing():
    """[(kind, name, path, size, mtime)], newest first. A SigMF pair is one entry."""
    out = []
    for kind in ("Audio", "Pictures", "Signals", "Captures", "Logs"):
        d = os.path.join(HOME, kind)
        for n in os.listdir(d) if os.path.isdir(d) else []:
            if n.endswith(".sigmf-meta"):
                continue
            p = os.path.join(d, n)
            s = os.stat(p)
            out.append((kind, n, p, s.st_size, s.st_mtime))
    return sorted(out, key=lambda x: -x[4])


def old_raw(days, now=None):
    """The raw signals that are older than this many days."""
    return [p for kind, _, p, _, t in listing() if kind == "Signals" and t < (now or time.time()) - days * 86400] if days else []


def parts(path):
    """Every file that belongs to a recording."""
    meta = path[:-4] + "meta"
    return [path, meta] if path.endswith(".sigmf-data") and os.path.exists(meta) else [path]
