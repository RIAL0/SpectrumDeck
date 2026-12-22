"""Finders and decoders for the Signals page. Each one runs in its own thread and only listens.

A source has: columns, start(), stop(), rows() (newest state of the table), note (one line of status).
"""
import base64
import json
import os
import re
import shutil
import subprocess
import threading
import time
from collections import OrderedDict, deque

import numpy as np

HEARD = 500             # packets kept in a table


def now():
    return time.strftime("%H:%M:%S")


class Source:
    columns = ()

    def __init__(self):
        self.note, self.running, self.thread, self.lock = "", False, None, threading.Lock()
        self.halt = threading.Event()
        self.changed = 0                    # goes up when the table changes

    def start(self):
        if self.running:
            return
        self.running, self.note = True, "Starting"
        self.thread = threading.Thread(target=self._guard, args=(self.thread,), daemon=True, name=type(self).__name__)
        self.thread.start()

    def _guard(self, before):
        if before is not None:
            before.join(15)                 # the previous run may still be letting go of the radio
        with self.lock:
            if not self.running:
                return
            self.halt = threading.Event()
        try:
            self.run()
        except Exception as e:              # a missing tool or radio must never take the app down
            if self.running and self.thread is threading.current_thread():
                self.note = f"Stopped: {e}"
        if self.thread is threading.current_thread():
            self.running = False

    def stop(self):
        with self.lock:
            if self.running:
                self.halt.set()
                self.running = False
                self.note = "Stopped"


# ---------------------------------------------------------------- Wi-Fi
def split_terse(line):
    """nmcli -t output: fields split on ':' with '\\' escapes."""
    out, cur, esc = [], "", False
    for ch in line:
        if esc:
            cur, esc = cur + ch, False
        elif ch == "\\":
            esc = True
        elif ch == ":":
            out.append(cur)
            cur = ""
        else:
            cur += ch
    return out + [cur]


def wifi_adapters(root="/sys/class/net"):
    """[(interface, label)], built-in first."""
    out = []
    for n in sorted(os.listdir(root)):
        if not os.path.exists(os.path.join(root, n, "wireless")) and not os.path.exists(os.path.join(root, n, "phy80211")):
            continue
        dev = os.path.realpath(os.path.join(root, n, "device"))
        usb = os.path.basename(os.path.realpath(os.path.join(dev, "subsystem"))) == "usb"
        try:
            with open(os.path.join(os.path.dirname(dev), "idVendor")) as a, \
                    open(os.path.join(os.path.dirname(dev), "idProduct")) as b:
                ac1200 = (a.read().strip(), b.read().strip()) == ("0e8d", "7961")
        except OSError:
            ac1200 = False
        out.append((usb, n, "AC1200" if ac1200 else "USB Wi-Fi" if usb else "Built-in"))
    return [(n, label) for _, n, label in sorted(out)]


class Wifi(Source):
    columns = ("Network", "Channel", "MHz", "Width", "Signal", "Security", "Access point", "Adapter", "Last seen")

    def __init__(self):
        super().__init__()
        self.seen, self.radios = {}, []

    def use(self, radios):
        with self.lock:
            self.radios, self.seen = list(radios), {}

    def run(self):
        if not shutil.which("nmcli"):
            raise RuntimeError("NetworkManager (nmcli) is not installed")
        if not self.radios:
            raise RuntimeError("no Wi-Fi adapter found")
        while not self.halt.is_set():
            jobs = [(label, subprocess.Popen(
                ["nmcli", "-t", "-f", "SSID,BSSID,CHAN,FREQ,BANDWIDTH,SIGNAL,SECURITY", "dev", "wifi", "list", "ifname", n,
                 "--rescan", "yes"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True))
                    for n, label in self.radios]
            bad = []
            for label, p in jobs:           # the adapters scan at the same time
                try:
                    out, err = p.communicate(timeout=40)
                except subprocess.TimeoutExpired:
                    p.kill()
                    out, err = p.communicate()
                if p.returncode and not out:
                    bad.append(f"{label}: {err.strip()[:90] or 'scan refused'}")
                else:
                    self.parse(out, label)
            if bad:
                self.note = "; ".join(bad)
            self.halt.wait(6)

    def parse(self, text, label="Built-in"):
        t = time.time()
        with self.lock:
            for line in text.splitlines():
                f = split_terse(line)
                if len(f) < 7:
                    continue
                n = [int(re.sub(r"\D", "", x) or 0) for x in f[2:6]]
                self.seen[label, f[1]] = dict(adapter=label, ssid=f[0] or "(hidden)", bssid=f[1], chan=n[0], freq=n[1], width=n[2] or 20,
                                       signal=n[3], security=f[6] or "open", t=t)
            self.seen = {k: v for k, v in self.seen.items() if t - v["t"] < 60}
            aps = {v["bssid"]: v["freq"] for v in self.seen.values()}
            a = sum(f < 3000 for f in aps.values())
            self.note = f"{len(aps)} access points: {a} on 2.4 GHz, {len(aps) - a} on 5 or 6 GHz"
            if len(self.radios) > 1:
                self.note += ". " + ", ".join(f"{n} hears {sum(k[0] == n for k in self.seen)}" for _, n in self.radios)
            self.changed += 1

    def networks(self):
        with self.lock:
            return sorted(self.seen.values(), key=lambda v: -v["signal"])

    def rows(self):
        return [(v["ssid"], v["chan"], v["freq"], f"{v['width']} MHz", f"{v['signal']} %", v["security"], v["bssid"], v["adapter"],
                 time.strftime("%H:%M:%S", time.localtime(v["t"]))) for v in self.networks()]


# ---------------------------------------------------------------- Bluetooth
MAKERS = {0x004C: "Apple", 0x0006: "Microsoft", 0x0075: "Samsung", 0x00E0: "Google", 0x0157: "Huami",
          0x0087: "Garmin", 0x012D: "Sony", 0x0059: "Nordic", 0x02E5: "Espressif"}


class Bluetooth(Source):
    columns = ("Name", "Address", "Signal", "Maker", "Kind", "First seen", "Last seen")

    def __init__(self):
        super().__init__()
        self.seen = {}

    def run(self):
        import dbus
        bus = dbus.SystemBus(private=True)
        om = dbus.Interface(bus.get_object("org.bluez", "/"), "org.freedesktop.DBus.ObjectManager")
        path = next((p for p, i in om.GetManagedObjects().items() if "org.bluez.Adapter1" in i), None)
        if path is None:
            raise RuntimeError("no Bluetooth adapter found")
        adapter = dbus.Interface(bus.get_object("org.bluez", path), "org.bluez.Adapter1")
        adapter.SetDiscoveryFilter({"Transport": "auto", "DuplicateData": dbus.Boolean(True)})
        adapter.StartDiscovery()
        try:
            while not self.halt.is_set():
                self.update([i["org.bluez.Device1"] for i in om.GetManagedObjects().values()
                             if "org.bluez.Device1" in i])
                self.halt.wait(1.5)
        finally:
            try:
                adapter.StopDiscovery()
            except dbus.DBusException:
                pass
            bus.close()

    def update(self, devices):
        t = time.time()
        with self.lock:
            for d in devices:
                if "RSSI" not in d:
                    continue            # known from before, not heard in this scan
                addr = str(d["Address"])
                old = self.seen.get(addr, {"first": t})
                maker = ", ".join(MAKERS.get(int(k), f"id {int(k):04X}") for k in d.get("ManufacturerData", {}))
                self.seen[addr] = dict(name=str(d.get("Name", "")) or "(no name)", addr=addr, rssi=int(d["RSSI"]),
                                       maker=maker, kind=str(d.get("Icon", "")) or (
                                           "Classic" if "Class" in d else "Low energy"), first=old["first"], t=t)
            self.note = f"{sum(t - v['t'] < 10 for v in self.seen.values())} devices in range, " \
                        f"{len(self.seen)} seen since start"
            self.changed += 1

    def devices(self):
        with self.lock:
            return sorted(self.seen.values(), key=lambda v: -v["rssi"])

    def rows(self):
        f = "%H:%M:%S"
        return [(v["name"], v["addr"], f"{v['rssi']} dBm", v["maker"], v["kind"],
                 time.strftime(f, time.localtime(v["first"])), time.strftime(f, time.localtime(v["t"])))
                for v in self.devices()]


# ---------------------------------------------------------------- decoders fed by the SDR
class Packets(Source):
    def __init__(self):
        super().__init__()
        self.log = deque(maxlen=HEARD)

    def add(self, row):
        with self.lock:
            self.log.appendleft(row)
            self.changed += 1

    def rows(self):
        with self.lock:
            return list(self.log)


class Piped(Packets):
    """Feeds a decoder program through stdin and reads lines from its stdout."""
    tool, package = "", ""

    def command(self):
        raise NotImplementedError

    def run(self):
        if not shutil.which(self.tool):
            raise RuntimeError(f"{self.tool} is not installed (sudo apt install {self.package})")
        self.q, self.ev = deque(maxlen=64), threading.Event()
        p = subprocess.Popen(self.command(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL)
        reader = threading.Thread(target=self._read, args=(p,), daemon=True)
        reader.start()
        self.note = self.listening
        try:
            while not self.halt.is_set() and p.poll() is None:
                if not self.q:
                    self.ev.wait(0.3)
                    self.ev.clear()
                    continue
                p.stdin.write(self.q.popleft())
                p.stdin.flush()
        except BrokenPipeError:
            pass
        finally:
            try:
                p.stdin.close()
            except OSError:
                pass
            try:
                p.wait(2)
            except subprocess.TimeoutExpired:
                p.kill()
        if not self.halt.is_set():
            raise RuntimeError(f"{self.tool} ended unexpectedly")

    def push(self, data):
        if self.running and hasattr(self, "q"):
            self.q.append(data)
            self.ev.set()

    def _read(self, p):
        for line in p.stdout:
            try:
                self.line(line.decode("utf-8", "replace").rstrip("\r\n"))
            except (ValueError, KeyError, IndexError):
                pass


APRS_KIND = {"!": "Position", "=": "Position", "/": "Position", "@": "Position", ";": "Object", ")": "Item",
             ":": "Message", ">": "Status", "T": "Telemetry", "_": "Weather", "`": "Mic-E position",
             "'": "Mic-E position", "?": "Query", "}": "Relayed"}


def aprs_position(info):
    m = re.search(r"(\d\d)(\d\d\.\d\d)([NS]).(\d\d\d)(\d\d\.\d\d)([EW])", info)
    if not m:
        return ""
    lat = (int(m[1]) + float(m[2]) / 60) * (1 if m[3] == "N" else -1)
    lon = (int(m[4]) + float(m[5]) / 60) * (1 if m[6] == "E" else -1)
    return f"{lat:.4f}, {lon:.4f}"


class Aprs(Piped):
    columns = ("Time", "From", "To", "Path", "Kind", "Position", "Content")
    tool, package, listening = "multimon-ng", "multimon-ng", "Listening for packets on 145.175 MHz"
    RATE = 22050

    def command(self):
        return ["multimon-ng", "-q", "-t", "raw", "-c", "-a", "AFSK1200", "-A", "-"]

    def feed(self, hz):
        """Demodulated audio in Hz of deviation at 48 kHz, resampled without gaps between blocks."""
        if not self.running:
            return
        x = np.concatenate([getattr(self, "tail", np.zeros(1)), hz])
        pos = np.arange(getattr(self, "phase", 1.0), len(x) - 1, 48000 / self.RATE)
        y = np.interp(pos, np.arange(len(x)), x)
        self.phase = (pos[-1] + 48000 / self.RATE if len(pos) else self.phase) - (len(x) - 1)
        self.tail = x[-1:]
        self.push((np.clip(y / 5000, -1, 1) * 28000).astype("<i2").tobytes())

    def line(self, s):
        m = re.match(r"(?:APRS: )?([A-Z0-9-]+)>([A-Z0-9-]+)((?:,[^:]+)?):(.*)", s)
        if m:
            info = m[4]
            self.add((now(), m[1], m[2], m[3].strip(","), APRS_KIND.get(info[:1], "Other"), aprs_position(info), info))
            self.note = f"{len(self.log)} packets, last from {m[1]}"


class SubGhz(Piped):
    columns = ("Time", "Device", "Id", "Channel", "Readings", "Modulation")
    tool, package, listening = "rtl_433", "rtl-433", "Listening for sensors, remotes and meters"

    def __init__(self):
        super().__init__()
        self.freq, self.fs = 433920000, 1200000

    def command(self):
        return ["rtl_433", "-r", "cu8:-", "-s", str(self.fs), "-f", str(int(self.freq)), "-F", "json", "-M", "level"]

    def feed(self, raw, lo, fs):
        if fs == self.fs:
            self.push(raw)

    def line(self, s):
        d = json.loads(s)
        drop = {"time", "model", "id", "channel", "mod", "freq", "freq1", "freq2", "rssi", "snr", "noise", "mic"}
        vals = ", ".join(f"{k.replace('_', ' ')} {v}" for k, v in d.items() if k not in drop)
        self.add((now(), d.get("model", "?"), str(d.get("id", "")), str(d.get("channel", "")), vals, d.get("mod", "")))
        self.note = f"{len(self.log)} messages, last from {d.get('model', '?')}"


# ---------------------------------------------------------------- LoRa, on the AIO v2's SX1262
def meshtastic_slot(name, start, stop, bw):
    """Centre frequency (Hz) of Meshtastic's default slot for a preset: djb2 hash of its name."""
    h = 5381
    for c in name.encode():
        h = (h * 33 + c) & 0xFFFFFFFF
    n = int(round((stop - start) / bw))
    return start + bw / 2 + (h % n) * bw


ANZ = (915e6, 928e6)
PRESETS = OrderedDict((k, (meshtastic_slot(n, *ANZ, 250e3), sf, 250, 5, (0x24, 0xB4))) for k, n, sf in (
    ("Meshtastic LongFast (ANZ)", "LongFast", 11), ("Meshtastic MediumFast (ANZ)", "MediumFast", 9),
    ("Meshtastic ShortFast (ANZ)", "ShortFast", 7)))
PRESETS["MeshCore Victoria"] = (916.575e6, 7, 62.5, 8, (0x14, 0x24))      # EastMesh wiki, December 2026
CORE = {0: "Request", 1: "Response", 2: "Direct message", 3: "Acknowledgement", 4: "Advert", 5: "Channel message",
        6: "Channel data", 7: "Anonymous request", 8: "Path", 9: "Trace"}
PORTS = {1: "Text", 3: "Position", 4: "Node info", 5: "Routing", 6: "Admin", 8: "Waypoint", 67: "Telemetry",
         70: "Traceroute", 71: "Neighbours", 73: "Map report"}
PUBLIC_KEY = base64.b64decode("1PG7OiApB1nwvP+rz05pAQ==")       # Meshtastic's published default channel key


def varint(b, i):
    v = s = 0
    while True:
        v |= (b[i] & 0x7F) << s
        s += 7
        i += 1
        if not b[i - 1] & 0x80:
            return v, i


def fields(b):
    """Minimal protobuf reader: {field number: last value}."""
    out, i = {}, 0
    while i < len(b):
        tag, i = varint(b, i)
        n, w = tag >> 3, tag & 7
        if w == 0:
            out[n], i = varint(b, i)
        elif w == 2:
            k, i = varint(b, i)
            if i + k > len(b):
                raise ValueError("truncated")
            out[n], i = b[i:i + k], i + k
        elif w in (1, 5):
            k = 8 if w == 1 else 4
            out[n], i = b[i:i + k], i + k
        else:
            raise ValueError("bad wire type")
    return out


def mesh_packet(raw):
    """(from, to, hops, kind, content) of a Meshtastic frame. Only the public default channel is readable."""
    if len(raw) < 16:
        return "?", "?", "", "Unknown LoRa", raw.hex()
    to, frm, pid = (int.from_bytes(raw[k:k + 4], "little") for k in (0, 4, 8))
    flags = raw[12]
    hops = f"{(flags >> 5) - (flags & 7)} of {flags >> 5}" if flags >> 5 else ""
    names = f"!{frm:08x}", "everyone" if to == 0xFFFFFFFF else f"!{to:08x}"
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        nonce = pid.to_bytes(8, "little") + frm.to_bytes(4, "little") + bytes(4)
        d = Cipher(algorithms.AES(PUBLIC_KEY), modes.CTR(nonce)).decryptor()
        f = fields(d.update(raw[16:]))
        port, body = f[1], f.get(2, b"")
        if port not in PORTS or not isinstance(body, bytes):
            raise ValueError("not the public channel")
        text = ""
        if port == 1:
            text = body.decode("utf-8")
        elif port == 4:
            u = fields(body)
            text = f"{u.get(2, b'').decode('utf-8')} ({u.get(3, b'').decode('utf-8')})"
        elif port == 3:
            u = fields(body)
            if isinstance(u.get(1), bytes) and isinstance(u.get(2), bytes):
                lat, lon = (int.from_bytes(u[k], "little", signed=True) / 1e7 for k in (1, 2))
                text = f"{lat:.4f}, {lon:.4f}"
        return (*names, hops, PORTS[port], text)
    except (ImportError, KeyError, ValueError, IndexError, TypeError):
        return (*names, hops, "Private channel", f"{len(raw) - 16} encrypted bytes")


def core_packet(raw):
    """MeshCore frames show their type only; the content is encrypted or binary."""
    if not raw:
        return "?", "", "", "Empty", ""
    kind = raw[0] >> 2 & 15
    return "?", "", "", f"MeshCore {CORE.get(kind, f'type {kind}').lower()}", f"{len(raw)} bytes: {raw[:24].hex()}"


class Lora(Packets):
    """Receive-only SX1262 driver over GPIO, so no SPI overlay or boot change is needed."""
    columns = ("Time", "From", "To", "Hops", "Kind", "Content", "RSSI", "SNR")
    CS, MISO, MOSI, CLK, BUSY, RST, IRQ = 18, 19, 20, 21, 24, 25, 26

    def __init__(self):
        super().__init__()
        self.preset = next(iter(PRESETS))
        self.rssi = deque(maxlen=600)

    def _open(self):
        import lgpio
        self.g = lgpio
        for c in range(16):
            try:
                h = lgpio.gpiochip_open(c)
            except lgpio.error:
                continue
            info = lgpio.gpio_get_chip_info(h)
            if "rp1" in str(info[3]) or "bcm2711" in str(info[3]):
                break
            lgpio.gpiochip_close(h)
        else:
            raise RuntimeError("GPIO chip not found")
        self.h = h
        try:
            for p, v in ((self.CS, 1), (self.MOSI, 0), (self.CLK, 0), (self.RST, 1)):
                lgpio.gpio_claim_output(h, p, v)
            for p in (self.MISO, self.BUSY, self.IRQ):
                lgpio.gpio_claim_input(h, p)
        except lgpio.error:
            lgpio.gpiochip_close(h)
            raise RuntimeError("the LoRa radio's pins are in use by another program (meshtasticd?)") from None

    def cmd(self, *data):
        g, h = self.g, self.h
        t = time.time()
        while g.gpio_read(h, self.BUSY):
            if time.time() - t > 1:
                raise RuntimeError("the LoRa radio does not answer")
        g.gpio_write(h, self.CS, 0)
        out = bytearray()
        for v in data:
            r = 0
            for k in range(7, -1, -1):
                g.gpio_write(h, self.MOSI, v >> k & 1)
                g.gpio_write(h, self.CLK, 1)
                r = r << 1 | g.gpio_read(h, self.MISO)
                g.gpio_write(h, self.CLK, 0)
            out.append(r)
        g.gpio_write(h, self.CS, 1)
        return bytes(out)

    def setup(self):
        g = self.g
        g.gpio_write(self.h, self.RST, 0)
        time.sleep(0.01)
        g.gpio_write(self.h, self.RST, 1)
        time.sleep(0.03)
        if self.cmd(0x1D, 0x07, 0x40, 0, 0, 0)[4:] != b"\x14\x24":
            raise RuntimeError("no SX1262 found on the AIO v2")
        freq, sf, bw, cr, sync = PRESETS[self.preset]
        c = self.cmd
        c(0x80, 0x00)                                       # standby
        c(0x97, 0x02, 0x00, 0x01, 0x40)                     # DIO3 powers the TCXO at 1.8 V
        c(0x89, 0x7F)                                       # calibrate everything
        time.sleep(0.01)
        c(0x9D, 0x01)                                       # DIO2 drives the antenna switch
        c(0x96, 0x01)                                       # DC-DC regulator
        c(0x8A, 0x01)                                       # LoRa
        c(0x98, 0xE1, 0xE9)                                 # image calibration, 902-928 MHz
        c(0x86, *int(round(freq * 2 ** 25 / 32e6)).to_bytes(4, "big"))
        c(0x8F, 0x00, 0x00)
        c(0x8B, sf, {62.5: 3, 125: 4, 250: 5, 500: 6}[bw], cr - 4, 1 if 2 ** sf / bw > 16 else 0)
        c(0x8C, 0, 16, 0, 0xFF, 1, 0)                       # 16-symbol preamble, explicit header, CRC, normal IQ
        c(0x0D, 0x07, 0x40, *sync)                          # Meshtastic 0x2B, MeshCore 0x12
        c(0x0D, 0x08, 0xAC, 0x96)                           # boosted receive gain
        c(0x08, 0x02, 0x62, 0x02, 0x62, 0, 0, 0, 0)         # RxDone, header error, CRC error, timeout on DIO1
        c(0x02, 0xFF, 0xFF)
        c(0x82, 0xFF, 0xFF, 0xFF)                           # receive until told otherwise
        self.note = f"Listening on {freq / 1e6:.3f} MHz, SF{sf}, {bw} kHz"

    def run(self):
        from .sdr import rail_is_on, set_rail
        was_on = rail_is_on("LORA")
        if not was_on:
            set_rail("LORA", True)
            time.sleep(0.6)
        self._open()
        try:
            self.setup()
            while not self.halt.wait(0.02):
                if self.g.gpio_read(self.h, self.IRQ):
                    self.receive()
                self.rssi.append(-self.cmd(0x15, 0, 0)[2] / 2)
            self.cmd(0x80, 0x00)
        finally:
            self.g.gpiochip_close(self.h)
            if not was_on:
                set_rail("LORA", False)

    def receive(self):
        flags = int.from_bytes(self.cmd(0x12, 0, 0, 0)[2:], "big")
        n, start = self.cmd(0x13, 0, 0, 0)[2:]
        raw = self.cmd(0x1E, start, 0, *([0] * n))[3:]
        st = self.cmd(0x14, 0, 0, 0, 0)[2:]
        self.cmd(0x02, 0xFF, 0xFF)
        snr = (st[1] - 256 if st[1] > 127 else st[1]) / 4
        sig = f"{-st[0] / 2:.0f} dBm", f"{snr:.1f} dB"
        if flags & 0x60:
            self.add((now(), "?", "", "", "Damaged packet", "failed its checksum", *sig))
        elif flags & 0x02:
            decode = core_packet if self.preset.startswith("MeshCore") else mesh_packet
            self.add((now(), *decode(raw), *sig))
            self.note = f"{len(self.log)} packets, last {sig[0]}"


# ---------------------------------------------------------------- band sweeps
SWEEPS = [("433 MHz sub-GHz devices", 430e6, 440e6), ("868 MHz sub-GHz devices", 863e6, 870e6),
          ("915 MHz LoRa and ISM", 915e6, 928e6), ("Airband", 118e6, 137e6), ("2 m amateur", 144e6, 148e6),
          ("70 cm amateur", 430e6, 450e6), ("UHF CB and neighbours", 470e6, 480e6), ("Marine VHF", 156e6, 163e6),
          ("FM broadcast", 87.5e6, 108e6), ("Shortwave 3-23 MHz", 3e6, 23e6), ("Aircraft ADS-B", 1085e6, 1095e6),
          ("2.4 GHz Wi-Fi and Bluetooth", 2400e6, 2500e6), ("5 GHz Wi-Fi, lower", 5150e6, 5350e6),
          ("5 GHz Wi-Fi, upper", 5470e6, 5850e6)]


class HackRfSweep(Source):
    """hackrf_sweep covers 100 MHz in a blink; hopping with the ordinary receiver would take seconds."""

    def __init__(self, start, stop):
        super().__init__()
        self.lo, self.hi, self.frames = start, stop, deque(maxlen=8)

    def run(self):
        a, b = int(self.lo // 1e6), int(-(-self.hi // 1e6))
        p = subprocess.Popen(["hackrf_sweep", "-f", f"{a}:{b}", "-w", "100000", "-a", "0", "-p", "0", "-l", "24", "-g",
                              "24"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        self.note = "Sweeping with the HackRF"
        threading.Thread(target=lambda: (self.halt.wait(), p.terminate()), daemon=True).start()
        self.row, self.stamp = None, None
        for line in p.stdout:
            self.line(line)
        if not self.halt.is_set():
            self.halt.set()
            raise RuntimeError("hackrf_sweep ended. Is the HackRF in HackRF mode?")

    def line(self, line):
        f = [x.strip() for x in line.split(",")]
        if len(f) < 7:
            return
        lo, w, vals = float(f[2]), float(f[4]), np.array(f[6:], float)
        k = int((self.hi - self.lo) / 1e5)
        if lo <= self.lo and self.row is not None and np.isfinite(self.row).mean() > 0.5:
            r = np.where(np.isfinite(self.row), self.row, np.nanmin(self.row))
            self.frames.append({"sweep": r.astype(np.float32), "start": self.lo, "stop": self.hi})
            self.row = None
        if self.row is None:
            self.row = np.full(k, np.nan)
        i = ((lo + (np.arange(len(vals)) + 0.5) * w - self.lo) / 1e5).astype(int)
        ok = (i >= 0) & (i < k)
        self.row[i[ok]] = vals[ok]


def peaks(row, start, stop, rise=8.0, limit=40):
    """Strongest separate signals in a sweep: [(Hz, dB, dB above the floor)]."""
    floor, hz = np.median(row), (stop - start) / len(row)
    gap, out = max(2, int(25e3 / hz)), []
    for i in np.argsort(-row):
        if row[i] < floor + rise or len(out) >= limit:
            break
        if all(abs(i - j) > gap for j, _, _ in out):
            out.append((int(i), float(row[i]), float(row[i] - floor)))
    return [(start + (i + 0.5) * hz, a, b) for i, a, b in out]
