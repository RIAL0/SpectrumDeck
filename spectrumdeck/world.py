"""Listening through other people's receivers on the internet.

KiwiSDRs cover about 10 kHz to 30 MHz. Their owners share them and decide how many programs may connect at once, so this connects the
way the KiwiSDR project's own client for programs does (github.com/jks-prv/kiwiclient). OpenWebRX receivers cover whatever their owner
chose, often VHF and UHF, in fixed pieces that everyone listening shares. Either way the app says what it is, uses one receiver at a
time, and takes no for an answer. WebSDRs open in the browser. The list of receivers comes from receiverbook.de."""
import base64
import html
import json
import os
import re
import socket
import ssl
import struct
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from urllib.parse import unquote, urljoin, urlsplit

import numpy as np

from . import borders, mac, maps, names
from .signals import Source

LIST = "https://www.receiverbook.de/map"
FOLDER = os.path.join(os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share"), "spectrumdeck-world")
AGENT = "SpectrumDeck"
MOST = 20e6                 # bytes. The list is under 1 MB: anything far larger is something else
RATE, BLOCK = 48000, 2048   # of the app's own sound
AHEAD, LONGEST = 0.6, 2.0   # seconds of sound kept in hand against a jerky connection, and the most before some is dropped
BINS, ZOOMS = 1024, 14

# name: (the receiver's name for it, low and high edge in Hz, what it is for)
MODES = {"NFM": ("nbfm", -6000, 6000, "CB and 10 m FM"), "AM": ("am", -4900, 4900, "broadcast stations"),
         "SAM": ("sam", -4900, 4900, "broadcast, steadier when it fades"), "USB": ("usb", 300, 2700, "aircraft, ships, amateurs above 10 MHz"),
         "LSB": ("lsb", -2700, -300, "amateurs below 10 MHz"), "CW": ("cw", 300, 700, "Morse")}
STEP = {"WFM": 100000, "NFM": 5000, "AM": 5000, "SAM": 5000, "USB": 500, "LSB": 500, "CW": 100}
TONE = 500                  # Hz: how a Morse signal sounds when it is tuned
HF = 0.0, 30e6              # where a KiwiSDR listens: from, and how wide

# the same for an OpenWebRX receiver
WEB_MODES = {"WFM": ("wfm", -75000, 75000, "FM stations"), "NFM": ("nfm", -4000, 4000, "two-way radio, repeaters"), "AM": ("am", -4000, 4000, "aircraft, shortwave stations"),
             "SAM": ("sam", -4000, 4000, "shortwave, steadier when it fades"), "USB": ("usb", 300, 3000, "amateurs above 10 MHz"),
             "LSB": ("lsb", -3000, -300, "amateurs below 10 MHz"), "CW": ("cw", 700, 900, "Morse")}
WEB_TONE, WEB_LINES = 800, 5    # Hz, and how many lines of its spectrum to draw a second

# (group, name, from MHz, to MHz, where to start, mode)
PICKS = (("Broadcast", "Long wave", 0.15, 0.285, 0.198, "AM"), ("Broadcast", "Medium wave", 0.52, 1.71, 1.0, "AM"),
         ("Broadcast", "60 m", 4.75, 5.06, 4.84, "AM"), ("Broadcast", "49 m", 5.9, 6.2, 6.07, "AM"), ("Broadcast", "41 m", 7.2, 7.45, 7.3, "AM"),
         ("Broadcast", "31 m", 9.4, 9.9, 9.6, "AM"), ("Broadcast", "25 m", 11.6, 12.1, 11.8, "AM"), ("Broadcast", "22 m", 13.57, 13.87, 13.7, "AM"),
         ("Broadcast", "19 m", 15.1, 15.8, 15.4, "AM"), ("Broadcast", "16 m", 17.48, 17.9, 17.7, "AM"),
         ("Amateur", "80 m", 3.5, 3.9, 3.65, "LSB"), ("Amateur", "40 m", 7.0, 7.2, 7.1, "LSB"), ("Amateur", "20 m", 14.0, 14.35, 14.2, "USB"),
         ("Amateur", "15 m", 21.0, 21.45, 21.25, "USB"), ("Amateur", "10 m", 28.0, 29.7, 28.45, "USB"),
         ("Other", "Aircraft weather, 6 MHz", 6.6, 6.7, 6.604, "USB"), ("Other", "Aircraft over the oceans, 8 MHz", 8.8, 9.04, 8.891, "USB"),
         ("Other", "Time signal, 5 MHz", 4.99, 5.01, 5.0, "AM"), ("Other", "Time signal, 10 MHz", 9.99, 10.01, 10.0, "AM"),
         ("Other", "CB radio", 26.96, 27.41, 27.185, "AM"))

# where the map looks for each: latitude, longitude, km across
VIEWS = {"Oceania": (-30, 152, 8500), "Asia": (24, 105, 11000), "Europe": (51, 14, 5500), "Africa": (2, 20, 14000), "North America": (42, -96, 9500),
         "South America": (-22, -58, 11000)}
REGIONS = ("Everywhere", "Worked before", "OpenWebRX receivers", *VIEWS)
KINDS = ("KiwiSDR", "OpenWebRX", "WebSDR")


def region(lat, lon):
    """Roughly which part of the world a place is in, to shorten the list."""
    if lon < -30:
        if lon < -140 and lat < 30:
            return "Oceania"
        return "North America" if lat > 13 else "South America"
    if lon > 155 and lat < 30 or lon > 110 and lat < -10 or lon > 130 and lat < 0:
        return "Oceania"
    if lat >= 34.5 and (lon < 45 or lat > 45 and lon < 60):
        return "Europe"
    if lat < 34.5 and lon < 34 or lat < 12 and lon < 52:
        return "Africa"
    return "Asia"


# ---------------------------------------------------------------- the list of receivers
def words(text, most=90):
    """A name as plain text: without markup, pictures and line breaks."""
    text = html.unescape(re.sub(r"<[^>]*>", " ", html.unescape(str(text or ""))))
    text = "".join(c if c.isprintable() and ord(c) < 0x2190 else " " for c in text.replace("\\", ""))
    text = " ".join(text.split()).strip(" -|,#*=~")
    return text if len(text) <= most else text[:most - 1].rstrip() + "\u2026"


def address(url):
    """(scheme, host, port) of a receiver, or None if it isn't an address."""
    url = str(url).strip()
    try:
        u = urlsplit(url if "://" in url else "http://" + url)
        port = u.port or (443 if u.scheme == "https" else 80 if "://" in url else 8073)
    except ValueError:
        return None
    if u.scheme not in ("http", "https") or not u.hostname or not re.fullmatch(r"[A-Za-z0-9.:_-]+", u.hostname):
        return None
    return u.scheme, u.hostname, port


def read_list(page):
    """The receivers in receiverbook.de's map page: [{"url", "kind", "name", "place", "lat", "lon", "version"}]."""
    at = re.search(r"var receivers\s*=\s*", page)
    if not at:
        raise ValueError("the list of receivers has changed its layout")
    out = {}
    for site in json.JSONDecoder().raw_decode(page, at.end())[0]:
        try:
            lon, lat = (float(x) for x in site["location"]["coordinates"][:2])
        except (KeyError, TypeError, ValueError):
            continue
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            continue
        for r in site.get("receivers") or ():
            if r.get("type") in KINDS and address(r.get("url")):
                out[r["url"]] = {"url": r["url"], "kind": r["type"], "name": words(r.get("label")) or address(r["url"])[1], "place": words(site.get("label"), 50),
                                 "lat": lat, "lon": lon, "version": words(r.get("version"), 12)}
    if not out:
        raise ValueError("the list of receivers is empty")
    return list(out.values())


def fetch(url=LIST, most=MOST, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read(int(most) + 1)
    if len(data) > most:
        raise OSError("the download is far larger than expected")
    return data.decode("utf-8", "replace")


class Book:
    """The receivers, and how each went when you tried it. Kept on this computer."""

    def __init__(self):
        self.all, self.tried, self.loaded = [], {}, False

    @staticmethod
    def path(name):
        return os.path.join(FOLDER, name)

    def load(self):
        for name in ("receivers", "tried"):
            try:
                with open(self.path(name + ".json"), encoding="utf-8") as f:
                    got = json.load(f)
            except (OSError, ValueError):
                continue
            if name == "receivers" and isinstance(got, list) and got and "kind" in got[0]:
                self.all = got
            elif name == "tried" and isinstance(got, dict):
                self.tried = got
        self.loaded = True

    def save(self, name, what):
        os.makedirs(FOLDER, exist_ok=True)
        part = self.path(name + ".part")
        with open(part, "w", encoding="utf-8") as f:
            json.dump(what, f)
        os.replace(part, self.path(name + ".json"))

    def update(self, get=fetch):
        got = read_list(get())
        self.save("receivers", got)
        self.all = got
        return len(got)

    def note(self, url, how):
        self.tried[url] = [how, int(time.time())]
        try:
            self.save("tried", self.tried)
        except OSError:
            pass                            # it is only a convenience


# ---------------------------------------------------------------- the connection
class Refused(Exception):
    """The receiver answered, and said no."""


class WebSocket:
    """A small WebSocket client, enough for a receiver's streams."""

    def __init__(self, scheme, host, port, path, timeout=12):
        self.buf, self.lock = b"", threading.Lock()
        for _ in range(4):
            self.s = socket.create_connection((host, port), timeout=timeout)
            try:
                if scheme == "https":
                    self.s = ssl.create_default_context().wrap_socket(self.s, server_hostname=host)
                name = f"[{host}]" if ":" in host else host
                key = base64.b64encode(os.urandom(16)).decode()
                self.s.sendall((f"GET {path} HTTP/1.1\r\nHost: {name}:{port}\r\nUser-Agent: {AGENT}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                                f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
                while b"\r\n\r\n" not in self.buf:
                    got = self.s.recv(4096)
                    if not got:
                        raise Refused("it doesn't take connections from apps now")
                    self.buf += got
                    if len(self.buf) > 65536:
                        raise OSError("this isn't a receiver")
                head, self.buf = self.buf.split(b"\r\n\r\n", 1)
                head = head.decode("latin-1")
                code = (head.split(" ", 2) + ["", ""])[1]
                if code == "101":
                    return
                to = re.search(r"^location:\s*(\S+)", head, re.I | re.M)
                if code not in ("301", "302", "307", "308") or not to:
                    raise Refused("it doesn't take connections from apps now" if code in ("403", "404", "503") else f"it answered with error {code}")
                # a receiver that has moved: the same stream, at the new address
                u = address(urljoin(f"{scheme}://{name}:{port}/", to[1]))
                if not u:
                    raise OSError("it has moved to an address that doesn't work")
                (scheme, host, port), self.buf = u, b""
            except BaseException:
                self.s.close()
                raise
            self.s.close()
        raise OSError("it keeps sending the app elsewhere")

    def send(self, text, kind=1):
        data = text.encode() if isinstance(text, str) else text
        n, mask = len(data), os.urandom(4)
        head = struct.pack("!BB", 0x80 | kind, 0x80 | n) if n < 126 else struct.pack("!BBH", 0x80 | kind, 0xFE, n)
        with self.lock:
            self.s.sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def exactly(self, n):
        while len(self.buf) < n:
            got = self.s.recv(65536)
            if not got:
                raise ConnectionError("the receiver closed the connection")
            self.buf += got
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def receive(self):
        """The next whole message as bytes."""
        whole = b""
        while True:
            a, b = self.exactly(2)
            n = b & 127
            if n > 125:
                n = int.from_bytes(self.exactly(2 if n == 126 else 8), "big")
            if n + len(whole) > 1 << 22:
                raise OSError("this isn't a receiver")
            mask = self.exactly(4) if b & 128 else None
            data = self.exactly(n)
            if mask:
                data = bytes(x ^ mask[i % 4] for i, x in enumerate(data))
            kind = a & 15
            if kind == 8:
                raise ConnectionError("the receiver closed the connection")
            if kind == 9:
                self.send(data, 10)
            elif kind < 3:
                whole += data
                if a & 128:
                    return whole

    def close(self):
        try:
            self.s.settimeout(1)
            self.send(struct.pack("!H", 1001), 8)
        except OSError:
            pass
        try:
            self.s.shutdown(socket.SHUT_RDWR)       # wakes the thread that is reading
        except OSError:
            pass
        if mac.ON:                                  # there, a socket that is closed too soon leaves the reading thread waiting
            threading.Timer(1, self.s.close).start()
        else:
            self.s.close()


STEPS = [7, 8, 9, 10, 11, 12, 13, 14, 16, 17, 19, 21, 23, 25, 28, 31, 34, 37, 41, 45, 50, 55, 60, 66, 73, 80, 88, 97, 107, 118, 130, 143, 157, 173, 190,
         209, 230, 253, 279, 307, 337, 371, 408, 449, 494, 544, 598, 658, 724, 796, 876, 963, 1060, 1166, 1282, 1411, 1552, 1707, 1878, 2066, 2272,
         2499, 2749, 3024, 3327, 3660, 4026, 4428, 4871, 5358, 5894, 6484, 7132, 7845, 8630, 9493, 10442, 11487, 12635, 13899, 15289, 16818, 18500,
         20350, 22385, 24623, 27086, 29794, 32767]
MOVES = [-1, -1, -1, -1, 2, 4, 6, 8]


class Adpcm:
    """IMA ADPCM: four bits a sample, low half of each byte first."""

    def __init__(self):
        self.at, self.last = 0, 0

    def __call__(self, data):
        at, last, out = self.at, self.last, []
        for b in data:
            for c in (b & 15, b >> 4):
                s = STEPS[at]
                d = (s >> 3) + (s >> 2 if c & 1 else 0) + (s >> 1 if c & 2 else 0) + (s if c & 4 else 0)
                last = max(-32768, last - d) if c & 8 else min(32767, last + d)
                at = min(88, max(0, at + MOVES[c & 7]))
                out.append(last)
        self.at, self.last = at, last
        return np.array(out, np.int16)


class Synced(Adpcm):
    """The same, with the decoder's state sent along now and then: "SYNC", the state, and the next 1001 bytes of sound."""

    def __init__(self):
        super().__init__()
        self.buf, self.left = b"", 0

    def __call__(self, data):
        out, self.buf = [], self.buf + data
        while self.buf:
            if self.left:
                now, self.buf = self.buf[:self.left], self.buf[self.left:]
                self.left -= len(now)
                out.append(super().__call__(now))
                continue
            i = self.buf.find(b"SYNC")
            if i < 0 or len(self.buf) < i + 8:
                self.buf = self.buf[i:] if i >= 0 else self.buf[-3:]
                break
            at, self.last = struct.unpack("<hh", self.buf[i + 4:i + 8])
            self.at, self.left, self.buf = min(88, max(0, at)), 1001, self.buf[i + 8:]
        return np.concatenate(out) if out else np.zeros(0, np.int16)


class Stretch:
    """Turns the receiver's sound rate, usually 12 kHz, into 48 kHz, without a break between blocks."""

    def __init__(self, rate):
        from scipy import signal
        self.up, self.filt = 4, signal.lfilter
        self.taps = signal.firwin(95, 0.92 * rate / 2, fs=4 * rate) * 4
        self.state, self.tail, self.pos = np.zeros(94), np.zeros(1), 0.0
        self.step = 4 * rate / RATE

    def __call__(self, x):
        z = np.zeros(len(x) * 4)
        z[::4] = x
        y, self.state = self.filt(self.taps, 1.0, z, zi=self.state)
        y = np.r_[self.tail, y]
        at = np.arange(self.pos, len(y) - 1, self.step)
        self.tail, self.pos = y[-1:], (at[-1] + self.step if len(at) else self.pos) - (len(y) - 1)
        return np.interp(at, np.arange(len(y)), y)


def pairs(text):
    """The "name=value" words of a receiver's message."""
    for w in text.split(" "):
        k, _, v = w.partition("=")
        if k:
            yield k, v


NO = {"too_busy": "all its places for apps are taken", "down": "it is switched off for now", "camp_disconnect": "it closed the connection",
      "ip_limit": "you have used up the time its owner allows for today", "inactivity_timeout": "it was left alone too long"}
BADP = {"1": "it needs a password, or all its free places are taken", "5": "it allows one connection from each address",
        "6": "it is updating itself, try again in a minute"}


class Kiwi:
    """One KiwiSDR: its sound on one connection, its spectrum on another. `on_sound(samples 48 kHz)`, `on_line(start Hz, span Hz, dBm)`."""

    def __init__(self, url, on_sound, on_line):
        self.scheme, self.host, self.port = address(url)
        self.on_sound, self.on_line = on_sound, on_line
        self.stamp = int(time.time()) & 0xFFFFFFFF
        self.snd = self.wf = None
        self.freq, self.mode, self.zoom, self.centre = 9.6e6, "AM", 8, 9.6e6
        self.offset, self.top, self.version, self.cal = 0.0, 30e6, (1, 900), -13
        self.level, self.closed, self.playing = None, False, False
        self.limit = ""

    # ---- what we ask of it ----
    def tune(self, freq, mode):
        self.freq, self.mode = freq, mode
        if self.snd and self.playing:
            name, low, high, _ = MODES[mode]
            f = freq - self.offset - (TONE if mode == "CW" else 0)
            self.snd.send(f"SET mod={name} low_cut={low} high_cut={high} freq={f / 1e3:.3f}")

    def look(self, centre, zoom):
        """Which part of the spectrum to show. Returns the centre it can have."""
        self.zoom = min(ZOOMS, max(0, zoom))
        half = self.top / 2 ** self.zoom / 2
        self.centre = min(max(centre, self.offset + half), self.offset + self.top - half)
        if self.wf:
            f = (self.centre - self.offset) / 1e3
            if self.version >= (1, 329):
                self.wf.send(f"SET zoom={self.zoom} cf={f:.3f}")
            else:
                self.wf.send(f"SET zoom={self.zoom} start={round((f * 1e3 - half) / self.top * 2 ** ZOOMS * BINS)}")
        return self.centre

    # ---- the two streams ----
    def open(self, stream):
        ws = WebSocket(self.scheme, self.host, self.port, f"/{self.stamp}/{stream}")
        if self.closed:
            ws.close()
            raise ConnectionError("closed")
        ws.send("SET auth t=kiwi p=")
        return ws

    def status(self, k, v):
        """Handles what both streams can say. Raises Refused when it is a no."""
        if k == "badp" and v not in ("", "0"):
            raise Refused(BADP.get(v, "it doesn't let the app in"))
        if k == "redirect":
            to = address(unquote(v))
            if to and to != (self.scheme, self.host, self.port):
                raise Moved(to)
            raise Refused("it sends visitors elsewhere")
        if k in NO:
            raise Refused(NO[k])
        if k == "bandwidth" and v:
            self.top = float(v)
        elif k == "freq_offset" and v:
            self.offset = float(v) * 1e3
        elif k in ("version_maj", "version_min") and v.isdigit():
            self.version = (int(v), self.version[1]) if k == "version_maj" else (self.version[0], int(v))

    def sound(self):
        """Runs until the connection ends."""
        self.snd = ws = self.open("SND")
        undo, stretch, rate, sent = Adpcm(), None, 12000.0, 0.0
        while not self.closed:
            m = ws.receive()
            if m[:3] == b"MSG":
                for k, v in pairs(m[4:].decode("utf-8", "replace")):
                    self.status(k, v)
                    if k == "audio_rate" and v:
                        ws.send(f"SET AR OK in={int(float(v))} out=44100")
                    elif k == "sample_rate" and v:
                        rate = float(v)
                        stretch, self.playing = Stretch(rate), True
                        for s in ("SET squelch=0 max=0", "SET genattn=0", "SET gen=0 mix=-1", f"SET ident_user={AGENT}"):
                            ws.send(s)
                        self.tune(self.freq, self.mode)
                        for s in ("SET agc=1 hang=0 thresh=-100 slope=6 decay=1000 manGain=50", "SET compression=1", "SET keepalive"):
                            ws.send(s)
            elif m[:3] == b"SND" and stretch and len(m) > 10:
                flags = m[3]
                self.level = 0.1 * int.from_bytes(m[8:10], "big") - 127
                x = undo(m[10:]) if flags & 0x10 else np.frombuffer(m[10:len(m) - len(m) % 2], "<i2" if flags & 0x80 else ">i2")
                self.on_sound(stretch(x / 32768.0))
            if time.time() - sent > 2 and self.playing:
                sent = time.time()
                ws.send("SET keepalive")

    def spectrum(self):
        self.wf = None
        ws = self.open("W/F")
        sent = 0.0
        try:
            while not self.closed:
                m = ws.receive()
                if m[:3] == b"MSG":
                    for k, v in pairs(m[4:].decode("utf-8", "replace")):
                        self.status(k, v)
                        if k == "wf_cal" and v:
                            self.cal = int(float(v))
                        elif k == "wf_setup":
                            self.wf = ws
                            self.look(self.centre, self.zoom)
                            for s in ("SET maxdb=-10 mindb=-110", "SET wf_speed=2", "SET wf_comp=0", "SET interp=13", f"SET ident_user={AGENT}", "SET keepalive"):
                                ws.send(s)
                elif m[:3] == b"W/F" and len(m) >= 16 + BINS:
                    start, zoom = struct.unpack("<II", m[4:12])
                    span = self.top / 2 ** (zoom & 0xFFFF)
                    self.on_line(self.offset + start * self.top / BINS / 2 ** ZOOMS, span, np.frombuffer(m[16:16 + BINS], np.uint8) - 255.0 + self.cal)
                if time.time() - sent > 2 and self.wf:
                    sent = time.time()
                    ws.send("SET keepalive")
        finally:
            self.wf = None
            ws.close()

    def close(self):
        self.closed = True
        for ws in (self.snd, self.wf):
            if ws:
                ws.close()


class OpenWeb:
    """One OpenWebRX receiver, over a single connection. `on_view(self)` is called when it shows another part of the spectrum."""
    PATIENCE = 20               # seconds for its radio to start

    def __init__(self, url, on_sound, on_line, on_view):
        self.scheme, self.host, self.port = address(url)
        self.path = (urlsplit(url).path.rstrip("/") or "") + "/ws/"
        self.on_sound, self.on_line, self.on_view = on_sound, on_line, on_view
        self.ws = None
        self.centre, self.width, self.start, self.start_mode = 0.0, 0.0, None, None
        self.profiles, self.profile, self.recording = [], ["", ""], True
        self.packed, self.packed_lines, self.modes = True, True, WEB_MODES
        self.level, self.closed, self.playing = None, False, False
        self.freq, self.mode, self.drawn = 0.0, "NFM", 0.0

    def say(self, kind, **what):
        if self.ws:
            self.ws.send(json.dumps({"type": kind, **what}))

    def tune(self, freq, mode):
        self.freq, self.mode = freq, mode
        if self.width:
            name, low, high, _ = WEB_MODES[mode]
            self.say("dspcontrol", params={"low_cut": low, "high_cut": high, "offset_freq": round(freq - self.centre - (WEB_TONE if mode == "CW" else 0)),
                                           "mod": name, "squelch_level": -150, "secondary_mod": False})
            if not self.playing:
                self.playing = True
                self.say("dspcontrol", action="start")

    def look(self, centre, zoom):
        half = self.width / 2 ** zoom / 2               # it always sends all of its spectrum
        return min(max(centre, self.centre - self.width / 2 + half), self.centre + self.width / 2 - half)

    def choose(self, profile):
        """Another part of the spectrum. It changes for everyone who listens to that SDR."""
        self.say("selectprofile", params={"profile": profile})

    def told(self, m):
        kind, v = m.get("type"), m.get("value")
        if kind == "backoff":
            raise Refused("all its places are taken" if "many" in str(m.get("reason", "")).lower() else "it doesn't let the app in")
        if kind == "sdr_error":
            raise Refused("none of its radios is working now")
        if kind == "smeter" and isinstance(v, (int, float)) and v > 0:
            self.level = 10 * float(np.log10(v))
        elif kind == "profiles" and isinstance(v, list):
            self.profiles = [(str(p["id"]), words(p.get("name"), 60)) for p in v if isinstance(p, dict) and "id" in p]
        elif kind == "modes" and isinstance(v, list):
            has = {p.get("modulation") for p in v if isinstance(p, dict)}
            self.modes = {k: x for k, x in WEB_MODES.items() if x[0] in has} or WEB_MODES
        elif kind == "config" and isinstance(v, dict):
            if "audio_compression" in v:
                self.packed = v["audio_compression"] == "adpcm"
            if "fft_compression" in v:
                self.packed_lines = v["fft_compression"] == "adpcm"
            if "allow_audio_recording" in v:
                self.recording = bool(v["allow_audio_recording"])
            self.profile = [str(v.get("sdr_id") or self.profile[0]), str(v.get("profile_id") or self.profile[1])]
            self.start, self.start_mode = v.get("start_freq") or self.start, v.get("start_mod") or self.start_mode
            c, w = float(v.get("center_freq") or self.centre), float(v.get("samp_rate") or self.width)
            if (c, w) != (self.centre, self.width) and c and w:
                self.centre, self.width = c, w
                self.on_view(self)

    def sound(self):
        """Runs until the connection ends."""
        self.ws = ws = WebSocket(self.scheme, self.host, self.port, self.path)
        if self.closed:
            ws.close()
            raise ConnectionError("closed")
        ws.send(f"SERVER DE CLIENT client={AGENT} type=receiver")
        self.say("connectionproperties", params={"output_rate": 12000, "hd_output_rate": RATE})
        undo, stretch, since = {2: Synced(), 4: Synced()}, Stretch(12000), time.time()
        while not self.closed:
            m = ws.receive()
            if m[:1] in (b"\x01", b"\x02", b"\x04"):
                since = 0
            elif since and time.time() - since > self.PATIENCE:
                raise Refused("its radio isn't sending anything")
            if m[:1] == b"{":
                try:
                    got = json.loads(m)
                except ValueError:
                    continue
                if isinstance(got, dict):
                    self.told(got)
            elif m[:1] == b"\x01" and time.time() - self.drawn > 1 / WEB_LINES and self.width:
                self.drawn = time.time()
                row = Adpcm()(m[1:])[10:] / 100.0 if self.packed_lines else np.frombuffer(m[1:len(m) - (len(m) - 1) % 4], "<f4").astype(float)
                if len(row) > 100:
                    self.on_line(self.centre - self.width / 2, self.width, row)
            elif m[:1] in (b"\x02", b"\x04") and self.playing:
                x = undo[m[0]](m[1:]) if self.packed else np.frombuffer(m[1:len(m) - (len(m) - 1) % 2], "<i2")
                if len(x):
                    self.on_sound(x / 32768.0 if m[0] == 4 else stretch(x / 32768.0))

    def close(self):
        self.closed = True
        if self.ws:
            self.ws.close()


class Moved(Exception):
    """The receiver's owner sends visitors to another of their receivers."""


def about(url, timeout=8):
    """What a receiver says about itself on its status page: {"users", "users_max", "antenna", ...}. Empty when it doesn't say."""
    scheme, host, port = address(url)
    name = f"[{host}]" if ":" in host else host
    try:
        text = fetch(f"{scheme}://{name}:{port}/status", 65536, timeout)
    except (OSError, ValueError):
        return {}
    return {k.strip(): words(v, 160) for k, eq, v in (line.partition("=") for line in text.splitlines()) if eq}


class Jitter:
    """Holds a little sound back, so a jerky connection still plays smoothly."""

    def __init__(self):
        self.q, self.n, self.playing, self.lock = deque(), 0, False, threading.Lock()

    def put(self, x):
        with self.lock:
            self.q.append(x)
            self.n += len(x)
            while self.n > LONGEST * RATE and len(self.q) > 1:      # the receiver's clock is a little fast, or the sound came in one heap
                self.n -= len(self.q.popleft())

    def get(self):
        """A block of sound, or None while there isn't enough."""
        with self.lock:
            if not self.playing:
                self.playing = self.n >= AHEAD * RATE
            if not self.playing or self.n < BLOCK:
                self.playing = False
                return None
            out = np.concatenate(self.q)
            self.q.clear()
            self.q.append(out[BLOCK:])
            self.n -= BLOCK
            return out[:BLOCK]


# ---------------------------------------------------------------- the tab
class World(Source):
    columns = ("Receiver", "Type", "Region", "Distance", "Last try")
    RETRY = 4               # seconds before connecting again after the connection drops

    def __init__(self, place=lambda: None):
        super().__init__()
        self.placed = None, {}                      # (the list of receivers, the country of each)
        self.book, self.place, self.region, self.find = Book(), place, "Everywhere", ""
        self.want = self.kiwi = None                    # the receiver you asked for, and the connection to it
        self.state = ""                                 # "", "connecting", "on"
        self.freq, self.mode, self.zoom, self.centre = 9.6e6, "AM", 8, 9.6e6
        self.low, self.width, self.hf = *HF, (9.6e6, "AM")     # what the receiver covers, and where you were on shortwave
        self.lines, self.jitter = deque(maxlen=40), Jitter()
        self.play = lambda x: None                      # plays a block; returns when there is room for the next
        self.updating, self.wake, self.info = False, threading.Event(), {}

    # ---- the list ----
    def shown(self):
        """The receivers of the chosen region, nearest first when a place is known."""
        me, out = self.place(), []
        for r in self.book.all:
            if self.region == "Worked before":
                if self.book.tried.get(r["url"], [""])[0] != "Worked":
                    continue
            elif self.region == "OpenWebRX receivers":
                if r["kind"] != "OpenWebRX":
                    continue
            elif self.region != "Everywhere" and region(r["lat"], r["lon"]) != self.region:
                continue
            if self.find and not all(w in f"{r['name']} {r['place']}".casefold() for w in self.find.casefold().split()):
                continue
            out.append((maps.distance(me[:2], (r["lat"], r["lon"]))[0] if me else None, r))
        return sorted(out, key=lambda v: (v[0] or 0, v[1]["name"].casefold()))

    def keys(self):
        return [r["url"] for _, r in self.shown()]

    def rows(self):
        return [(r["name"], r["kind"], region(r["lat"], r["lon"]), "" if km is None else f"{km:,.0f} km", self.book.tried.get(r["url"], [""])[0]) for km, r in self.shown()]

    def codes(self):
        """{receiver: country code}, for the flags. The list doesn't name the country, so it is worked out from the position. That takes
        half a second for all of them, so it is done on another thread and the flags come a moment later."""
        every = self.book.all
        if every is not self.placed[0]:
            self.placed = every, {}

            def run():
                got = {r["url"]: borders.country(r["lat"], r["lon"]) for r in every}
                if self.placed[0] is every:
                    self.placed = every, got
                    self.changed += 1
            threading.Thread(target=run, daemon=True, name="countries").start()
        return self.placed[1]

    def points(self):
        return [("", r["lat"], r["lon"], None, 0, r["url"], None) for _, r in self.shown()]

    def one(self, url):
        return next((r for r in self.book.all if r["url"] == url), None)

    def details(self, url):
        r = self.one(url)
        if not r:
            return []
        how, t = self.book.tried.get(url, ("", 0))
        i = self.info if self.info.get("url") == url else {}
        return [("Receiver", r["name"]), ("Place", r["place"] if r["place"][:20] != r["name"][:20] else ""), ("Country", names.country(borders.country(r["lat"], r["lon"]))), ("Region", region(r["lat"], r["lon"])), ("Covers", self.covers(r)),
                ("Antenna", i.get("antenna", "")), ("Listeners", f"{i['users']} of {i['users_max']}" if i.get("users") and i.get("users_max") else ""),
                ("Last try", f"{how}, {time.strftime('%d %b %H:%M', time.localtime(t))}" if how else ""), ("Address", url), ("Software", f"{r['kind']} {r['version']}")]

    def covers(self, r):
        if r["kind"] == "KiwiSDR":
            return "about 10 kHz to 30 MHz"
        k = self.kiwi
        if r["kind"] == "OpenWebRX" and k and self.want == r["url"] and self.width:
            return f"{self.low / 1e6:.6g} to {(self.low + self.width) / 1e6:.6g} MHz now" + (f", {len(k.profiles)} choices under Band" if len(k.profiles) > 1 else "")
        return "what its owner chose, shown when you connect" if r["kind"] == "OpenWebRX" else "opens in the browser"

    def update(self, get=fetch):
        """Download the list on its own thread."""
        if self.updating:
            return
        self.updating, self.note = True, "Downloading the list of receivers"

        def run():
            try:
                n = self.book.update(get)
                self.note = f"{n} receivers in the list. Double-click one to listen"
            except (OSError, ValueError, KeyError, TypeError) as e:
                self.note = f"No new list: {getattr(e, 'reason', None) or e}"
            self.updating = False
            self.changed += 1
        threading.Thread(target=run, daemon=True, name="receivers").start()

    # ---- what you do ----
    def listen(self, url):
        self.want = url
        self.info = {}
        k = self.kiwi
        if k:
            k.close()
        self.wake.set()

    @property
    def now(self):
        return self.want

    def leave(self):
        self.listen(None)

    def tune(self, freq, mode=None):
        self.freq, self.mode = freq, mode or self.mode
        if self.width == HF[1]:
            self.hf = freq, self.mode
        k = self.kiwi
        half = self.width / 2 ** self.zoom / 2
        if abs(freq - self.centre) > half * 0.9:
            self.look(freq)
        if k:
            try:
                k.tune(freq, self.mode)
            except OSError:
                pass                                    # the reading thread notices, and says so

    @property
    def modes(self):
        return self.kiwi.modes if isinstance(self.kiwi, OpenWeb) else MODES if self.width == HF[1] else WEB_MODES

    @property
    def tone(self):
        return TONE if self.width == HF[1] else WEB_TONE

    def view(self, k):
        """An OpenWebRX receiver says which part of the spectrum it shows."""
        self.low, self.width, self.zoom, self.centre = k.centre - k.width / 2, k.width, 0, k.centre
        if not self.low < self.freq < self.low + self.width or self.mode not in k.modes:
            names = {x[0]: n for n, x in WEB_MODES.items()}
            start = k.start if k.start and self.low < k.start < self.low + self.width else k.centre
            self.freq, self.mode = float(start), names.get(k.start_mode, "NFM")
        self.lines.clear()
        k.tune(self.freq, self.mode)
        self.changed += 1

    def home(self):
        """Back to shortwave, where you were."""
        if self.width != HF[1]:
            self.low, self.width = HF
            self.freq, self.mode, self.zoom = *self.hf, 8
            self.look(self.freq)

    def look(self, centre, zoom=None):
        self.zoom = min(ZOOMS, max(0, self.zoom if zoom is None else zoom))
        half = self.width / 2 ** self.zoom / 2
        self.centre = min(max(centre, self.low + half), self.low + self.width - half)
        k = self.kiwi
        if k:
            try:
                self.centre = k.look(centre, self.zoom)
            except OSError:
                pass

    def stop(self):
        super().stop()
        self.want = None
        k = self.kiwi
        if k:
            k.close()
        self.wake.set()

    # ---- the thread ----
    def run(self):
        if not self.book.loaded:
            self.book.load()
        self.changed += 1
        if self.book.all:
            self.note = "Double-click a receiver to listen through it"
        else:
            self.update()
        halt = self.halt
        while not halt.is_set():
            self.wake.wait(0.5)
            self.wake.clear()
            url = self.want
            if url and not halt.is_set():
                self.visit(url, halt)
        self.state = ""

    def visit(self, url, halt):
        """Listen to one receiver until you leave, it says no, or the connection drops for good."""
        r = self.one(url) or {"name": address(url)[1], "kind": "KiwiSDR"}
        name, tries, web = r["name"], 0, r["kind"] == "OpenWebRX"
        if not web:
            self.home()
        going = lambda: self.want == url and not halt.is_set()
        to = url
        while going():
            self.state, self.failed, self.note = "connecting", False, f"Connecting to {name}"
            if to == url and not self.info and not web:
                self.info = {"url": url, **about(url)}
                self.changed += 1
                if not going():
                    break
                if self.info.get("ext_api") == "0":
                    self.over(url, "No apps", f"{name} is only open to web browsers. Try another one")
                    return
            self.jitter, k = Jitter(), None
            heard = []

            def sound(x):
                if not heard:
                    heard.append(time.time())
                    self.state, self.note = "on", f"Listening through {name}"
                    if self.book.tried.get(url, [""])[0] != "Worked":
                        self.book.note(url, "Worked")
                        self.changed += 1
                self.jitter.put(x)
            try:
                line = lambda a, span, row: self.lines.append((a, span, row))
                if web:
                    k = OpenWeb(to, sound, line, self.view)
                else:
                    k = Kiwi(to, sound, line)
                    k.freq, k.mode, k.zoom, k.centre = self.freq, self.mode, self.zoom, self.centre
                self.kiwi = k
                if not going():
                    break
                if not web:
                    threading.Thread(target=self.draw, args=(k,), daemon=True, name="world spectrum").start()
                threading.Thread(target=self.speak, args=(k, self.jitter), daemon=True, name="world sound").start()
                k.sound()
            except Moved as e:
                tries += 1
                scheme, host, port = e.args[0]
                to = f"{scheme}://{f'[{host}]' if ':' in host else host}:{port}/"
                if tries > 3:
                    self.over(url, "Not found", f"{name} keeps sending the app elsewhere. Try another one")
                    return
                continue
            except Refused as e:
                if going():
                    self.over(url, "Refused" if "password" in str(e) else "Full" if "taken" in str(e) else "No", f"{name} said no: {e}. Try another one")
                return
            except (OSError, ValueError, struct.error) as e:
                if not going():
                    break
                if heard and time.time() - heard[0] > 20:
                    tries = 0
                tries += 1
                if tries > 2 or not heard:
                    why = "it took too long to answer" if isinstance(e, TimeoutError) else getattr(e, "strerror", None) or str(e)
                    self.over(url, "Worked" if heard else "No answer", f"{name}: {why}. Try another one")
                    return
                self.note = f"The connection to {name} dropped. Trying again"
                halt.wait(self.RETRY)
            finally:
                if k:
                    k.close()
                self.kiwi = None
        if self.want is None and not halt.is_set():
            self.state, self.note = "", "Double-click a receiver to listen through it"

    def over(self, url, how, note):
        self.book.note(url, how)
        if self.want == url:
            self.want = None
        self.state, self.note, self.failed = "", note, True
        self.changed += 1

    def draw(self, k):
        try:
            k.spectrum()
        except (Refused, Moved, OSError, ValueError, struct.error):
            pass                            # some receivers give apps the sound only

    def speak(self, k, jitter):
        while not k.closed:
            x = jitter.get()
            if x is None:
                time.sleep(0.02)
            else:
                self.play(x)
