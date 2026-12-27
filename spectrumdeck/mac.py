"""What works differently on a Mac: where Homebrew keeps the radio libraries, what is on USB, the sound (Core Audio's own queue, so no extra program), Wi-Fi and Bluetooth."""
import ctypes as C
import functools
import os
import re
import subprocess
import sys
import threading

ON = sys.platform == "darwin"
FOLDERS = ("/opt/homebrew/lib", "/usr/local/lib")       # Apple silicon, Intel
APP = "io.github.rial0.spectrumdeck"                    # the name macOS remembers permissions by
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def prepare():
    """An app that is started from the Finder doesn't know where Homebrew's programs are, nor the decoders that were built for it."""
    more = [f"{HERE}/tools/bin", f"{HERE}/build/tools/bin", "/opt/homebrew/bin", "/usr/local/bin", "/Applications/SatDump.app/Contents/MacOS"]
    now = os.environ.get("PATH", "/usr/bin:/bin").split(":")
    os.environ["PATH"] = ":".join([x for x in more if x not in now and os.path.isdir(x)] + now)


def library(name):
    """Homebrew's library, as in library("rtlsdr"). OSError when it isn't there, as from ctypes."""
    for folder in FOLDERS:
        try:
            return C.CDLL(f"{folder}/lib{name}.dylib")
        except OSError:
            pass
    raise OSError(f"lib{name} is not installed")


def usb():
    """{(vendor, product)} of what is on USB now."""
    try:
        text = subprocess.run(["/usr/sbin/ioreg", "-p", "IOUSB", "-w0", "-l"], capture_output=True, timeout=10).stdout.decode("utf-8", "replace")
    except (OSError, subprocess.TimeoutExpired):
        return set()
    out = set()
    for part in text.split("+-o ")[1:]:                 # one device each
        v, p = (re.search(rf'"{k}" = (\d+)', part) for k in ("idVendor", "idProduct"))
        if v and p:
            out.add((int(v[1]), int(p[1])))
    return out


class Player:
    """Plays 48 kHz mono, and answers to the three calls of PulseAudio's simple interface that sdr.Audio uses. It follows the output chosen in macOS."""
    SIZE, COUNT, AHEAD = 8192, 5, 3                     # bytes in a buffer, how many there are, how many are filled before it plays
    WAIT = 3                                            # seconds without a free buffer means the output has gone

    class Format(C.Structure):
        _fields_ = [("rate", C.c_double)] + [(n, C.c_uint32) for n in ("kind", "flags", "packet", "frames", "frame", "channels", "bits", "reserved")]

    class Buffer(C.Structure):
        _fields_ = [("capacity", C.c_uint32), ("data", C.c_void_p), ("size", C.c_uint32)]

    DONE = C.CFUNCTYPE(None, C.c_void_p, C.c_void_p, C.c_void_p)

    def __init__(self):
        self.lib = lib = C.CDLL("/System/Library/Frameworks/AudioToolbox.framework/AudioToolbox")
        lib.AudioQueueNewOutput.argtypes = [C.POINTER(self.Format), self.DONE, C.c_void_p, C.c_void_p, C.c_void_p, C.c_uint32, C.POINTER(C.c_void_p)]
        lib.AudioQueueAllocateBuffer.argtypes = [C.c_void_p, C.c_uint32, C.POINTER(C.c_void_p)]
        lib.AudioQueueEnqueueBuffer.argtypes = [C.c_void_p, C.c_void_p, C.c_uint32, C.c_void_p]
        lib.AudioQueueStart.argtypes = [C.c_void_p, C.c_void_p]
        lib.AudioQueuePause.argtypes = [C.c_void_p]
        lib.AudioQueueDispose.argtypes = [C.c_void_p, C.c_ubyte]
        self.free, self.some = [], threading.Condition()
        self.done = self.DONE(self._played)             # kept, because Core Audio calls it
        self.playing = False

    def _played(self, _, queue, buffer):
        with self.some:
            self.free.append(buffer)
            self.some.notify()

    def pa_simple_new(self, *a):
        """The last argument gets the error number."""
        f, q = self.Format(48000, 0x6C70636D, 12, 2, 1, 2, 1, 16, 0), C.c_void_p()     # "lpcm", signed and packed
        bad = self.lib.AudioQueueNewOutput(C.byref(f), self.done, None, None, None, 0, C.byref(q))
        self.free, self.playing = [], False
        for _ in range(0 if bad else self.COUNT):
            b = C.c_void_p()
            bad = bad or self.lib.AudioQueueAllocateBuffer(q, self.SIZE, C.byref(b))
            self.free.append(b.value)
        if bad:
            a[-1]._obj.value = bad
            self.pa_simple_free(q.value)
            return None
        return q.value

    def pa_simple_write(self, q, data, n, _):
        for k in range(0, n, self.SIZE):
            part = data[k:min(n, k + self.SIZE)]
            with self.some:
                if self.playing and len(self.free) == self.COUNT:       # it ran dry: fill up again first, or every block would click
                    self.lib.AudioQueuePause(q)
                    self.playing = False
                if not self.some.wait_for(lambda: self.free, self.WAIT):
                    return -1
                at = self.free.pop()
                ready = self.COUNT - len(self.free) >= self.AHEAD
            b = C.cast(at, C.POINTER(self.Buffer)).contents
            C.memmove(b.data, part, len(part))
            b.size = len(part)
            if self.lib.AudioQueueEnqueueBuffer(q, at, 0, None):
                return -1
            if ready and not self.playing:
                if self.lib.AudioQueueStart(q, None):
                    return -1
                self.playing = True
        return 0

    def pa_simple_free(self, q):
        if q:
            self.lib.AudioQueueDispose(q, 1)


# ---------------------------------------------------------------- Wi-Fi and Bluetooth
def as_app():
    """macOS ends a program that uses Bluetooth without saying why, and only the app says why. So this is asked first."""
    try:
        from Foundation import NSBundle
        return NSBundle.mainBundle().bundleIdentifier() == APP
    except ImportError:
        return False


def need_app():
    if not as_app():
        raise RuntimeError("this tab only works when SpectrumDeck is started as an app, not from a terminal")


_asker = []


def may_locate():
    """Location Services: "yes", "no", or "asked" after putting the question. macOS also wants it before it tells the names of Wi-Fi networks."""
    import CoreLocation
    from PyObjCTools import AppHelper
    state = CoreLocation.CLLocationManager.alloc().init().authorizationStatus()
    if state in (3, 4):
        return "yes"
    if state:
        return "no"
    if not _asker:
        _asker.append(None)

        def ask():
            _asker[0] = CoreLocation.CLLocationManager.alloc().init()       # kept, or the question goes away again
            _asker[0].requestWhenInUseAuthorization()
        AppHelper.callAfter(ask)
    return "asked"


@functools.lru_cache(1)
def _follower():
    from Foundation import NSObject

    class SpectrumDeckPlace(NSObject):
        def locationManager_didUpdateLocations_(self, m, places):
            for p in places:
                c, near = p.coordinate(), p.horizontalAccuracy()
                if near >= 0:                           # below 0: not valid
                    self.box.got = float(c.latitude), float(c.longitude), float(near), float(p.timestamp().timeIntervalSince1970())

        def locationManager_didFailWithError_(self, m, wrong):
            self.box.failed = True                      # it goes on trying
    return SpectrumDeckPlace


class Place:
    """Where macOS thinks this Mac is, mostly from the Wi-Fi networks around it. Only used while "This Mac" is picked in the GPS tab. It stays in this program."""
    AGAIN = 300                                         # seconds. macOS says nothing while the Mac stands still, so it is asked again

    def __init__(self):
        self.got, self.failed, self.m = None, False, None       # got: (lat, lon, metres it can be off, when)
        self.on = True
        self._main(self._start)

    @staticmethod
    def _main(do):
        from PyObjCTools import AppHelper
        AppHelper.callAfter(do)                         # Core Location answers on the thread that has the window

    def _start(self):
        import CoreLocation
        if self.on and self.m is None:
            self.d = _follower().alloc().init()
            self.d.box = self
            self.m = CoreLocation.CLLocationManager.alloc().init()
            self.m.setDelegate_(self.d)
            self.m.setDesiredAccuracy_(100.0)
        if self.on:
            self.failed = False
            self.m.startUpdatingLocation()

    def again(self):
        def do():
            if self.m:
                self.m.stopUpdatingLocation()
            self._start()
        self._main(do)

    def stop(self):
        def do():
            self.on = False
            if self.m:
                self.m.stopUpdatingLocation()
                self.m.setDelegate_(None)
        self._main(do)


@functools.lru_cache(1)
def wifi_name():
    """The built-in adapter, such as en0, or None."""
    try:
        import CoreWLAN
        face = CoreWLAN.CWWiFiClient.sharedWiFiClient().interface()
        return face and str(face.interfaceName())
    except ImportError:
        return None


SAFE = ((11, "WPA3"), (4, "WPA2"), (3, "WPA1 WPA2"), (2, "WPA1"), (12, "WPA3 802.1X"), (9, "WPA2 802.1X"), (8, "WPA1 WPA2 802.1X"), (7, "WPA1 802.1X"), (13, "WPA2 WPA3"), (14, "OWE"), (1, "WEP"), (0, ""))
WIDE = {1: 20, 2: 40, 3: 80, 4: 160}


def mhz(band, n):
    """The middle of a Wi-Fi channel. band: 1 for 2.4 GHz, 2 for 5 GHz, 3 for 6 GHz."""
    return (2484 if n == 14 else 2407 + 5 * n) if band == 1 else 5950 + 5 * n if band == 3 else 5000 + 5 * n


def wifi_rows(found, joined=""):
    """What signals.Wifi.parse wants, in nmcli's order, from CoreWLAN's networks."""
    out = []
    for n in found:
        c = n.wlanChannel()
        if c is None or not n.bssid():
            continue
        band, chan = c.channelBand(), c.channelNumber()
        safe = next((words for k, words in SAFE if n.supportsSecurity_(k)), "")
        addr = ":".join(x.zfill(2) for x in str(n.bssid()).upper().split(":"))
        out.append([str(n.ssid() or ""), addr, str(chan), str(mhz(band, chan)), str(WIDE.get(c.channelWidth(), 20)),
                    str(max(0, min(100, 2 * (n.rssiValue() + 100)))), safe, "", "", "", "Ad-Hoc" if n.ibss() else "Infra", "yes" if addr == joined else "no"])
    return out


def scan_wifi():
    """(rows for signals.Wifi.parse, how many access points were heard). There are no rows while macOS keeps the names to itself."""
    import CoreWLAN
    import objc
    with objc.autorelease_pool():
        face = CoreWLAN.CWWiFiClient.sharedWiFiClient().interface()
        if face is None or not face.powerOn():
            raise RuntimeError("the Mac's Wi-Fi is switched off")
        found, wrong = face.scanForNetworksWithName_error_(None, None)
        if found is None:
            raise OSError(str(wrong.localizedDescription()) if wrong else "scan refused")
        joined = ":".join(x.zfill(2) for x in str(face.bssid() or "").upper().split(":"))
        return wifi_rows(found, joined), len(found)


def long_id(u):
    """A Bluetooth service number in full, as BlueZ writes it."""
    u = str(u).lower()
    return f"0000{u}-0000-1000-8000-00805f9b34fb" if len(u) == 4 else f"{u}-0000-1000-8000-00805f9b34fb" if len(u) == 8 else u


def device(number, name, rssi, said):
    """One Bluetooth advertisement in BlueZ's words. said: Core Bluetooth's dictionary."""
    d = {"Address": number, "AddressType": "kept", "Adapter": "mac", "RSSI": int(rssi)}
    name = said.get("kCBAdvDataLocalName") or name
    if name:
        d["Name"] = str(name)
    raw = bytes(said.get("kCBAdvDataManufacturerData") or b"")
    if len(raw) >= 2:
        d["ManufacturerData"] = {int.from_bytes(raw[:2], "little"): raw[2:]}
    d["ServiceData"] = {long_id(k.UUIDString()): bytes(v) for k, v in (said.get("kCBAdvDataServiceData") or {}).items()}
    d["UUIDs"] = [long_id(k.UUIDString()) for k in said.get("kCBAdvDataServiceUUIDs") or ()]
    if said.get("kCBAdvDataTxPowerLevel") is not None:
        d["TxPower"] = int(said["kCBAdvDataTxPowerLevel"])
    return d


@functools.lru_cache(1)
def _listener():
    from Foundation import NSObject

    class SpectrumDeckBluetooth(NSObject):
        def centralManagerDidUpdateState_(self, m):
            self.box.state = m.state()
            if m.state() == 5:
                m.scanForPeripheralsWithServices_options_(None, {"kCBScanOptionAllowDuplicates": True})

        def centralManager_didDiscoverPeripheral_advertisementData_RSSI_(self, m, who, said, rssi):
            if int(rssi) < 0:                           # 127: not measured
                number = str(who.identifier().UUIDString())
                d = device(number, who.name(), rssi, said)
                with self.box.lock:
                    old = self.box.heard.get(number, {})
                    self.box.heard[number] = {**old, **{k: v for k, v in d.items() if v or k == "RSSI"}}     # name and data often come in separate messages
    return SpectrumDeckBluetooth


class Scan:
    """Listens to low energy Bluetooth. It never connects to anything."""
    WHY = {2: "this Mac has no Bluetooth that can do this", 3: "macOS doesn't allow it. Switch SpectrumDeck on in System Settings, Privacy & Security, Bluetooth, then press Start", 4: "Bluetooth is switched off"}

    def __init__(self):
        import CoreBluetooth
        import libdispatch
        self.lock, self.heard, self.state = threading.Lock(), {}, 0
        self.d = _listener().alloc().init()
        self.d.box = self
        self.m = CoreBluetooth.CBCentralManager.alloc().initWithDelegate_queue_options_(self.d, libdispatch.dispatch_queue_create(b"spectrumdeck.bluetooth", None), None)

    def take(self):
        """What was heard since the last time."""
        if self.state in self.WHY:
            raise RuntimeError(self.WHY[self.state])
        with self.lock:
            out, self.heard = list(self.heard.values()), {}
        return out

    def stop(self):
        if self.state == 5:
            self.m.stopScan()
        self.m.setDelegate_(None)


# ---------------------------------------------------------------- the computer itself
def counters(r):
    """Fills in system.raw()'s numbers."""
    try:
        import psutil
    except ImportError:
        return
    t, me, m, d = psutil.cpu_times(), psutil.Process(), psutil.virtual_memory(), psutil.disk_io_counters()
    r["all"], r["busy"] = sum(t), sum(t) - t.idle
    c = me.cpu_times()
    r["own"], r["mine"] = c.user + c.system, me.memory_info().rss / 1e6
    r["total"], r["free"] = m.total / 1e6, m.available / 1e6
    if d:
        r["read"], r["write"] = d.read_bytes / 1e6, d.write_bytes / 1e6


def battery():
    """(percent, is it charging or plugged in), or (None, None)."""
    try:
        import psutil
        b = psutil.sensors_battery()
        return (b.percent, bool(b.power_plugged)) if b else (None, None)
    except (ImportError, OSError):
        return None, None


def serial_ports():
    """[(path, maker, product, vendor number)] of the USB serial ports."""
    try:
        from serial.tools import list_ports
    except ImportError:
        return []
    return [(p.device, p.manufacturer or "", p.product or "", p.vid) for p in sorted(list_ports.comports(), key=lambda p: p.device) if p.vid]
