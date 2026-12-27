"""Receivers: RTL-SDR (internal or USB) and HackRF One, through ctypes. Receive only.

Every device offers: open, set_freq, set_gain, read, cancel, close, and the facts the engine needs
(name, lo_hz, hi_hz, rates, gains, gain_cap). Samples are always handed on as unsigned 8-bit I/Q.
"""
import ctypes as C
import shutil
import threading
import time

import numpy as np

from . import mac

HF_EDGE = 24e6              # below this the R820T/R860 tuner is bypassed (direct sampling)


class SdrError(Exception):
    pass


class RtlSdr:
    CB = C.CFUNCTYPE(None, C.POINTER(C.c_ubyte), C.c_uint32, C.c_void_p)
    rates = (1200000, 2400000)
    gain_cap = 402

    def __init__(self, serial=None, force_hf=False, product=None):
        self.lib = self.library()
        self.serial, self.force_hf, self.product = serial, force_hf, product
        self.dev = C.c_void_p()
        self.lock = threading.Lock()
        self.closing = False        # set by cancel(). librtlsdr crashes if it gets a command while it stops streaming
        self.gains, self.gain = [], None
        self.name, self.internal, self.direct, self.hf = "RTL-SDR", False, False, False
        self.lo_hz, self.hi_hz = 24e6, 1766e6

    @staticmethod
    def library():
        try:
            lib = mac.library("rtlsdr") if mac.ON else C.CDLL("librtlsdr.so.0")
        except OSError:                     # what newer builds, such as Arch's, call it
            if mac.ON:
                raise
            lib = C.CDLL("librtlsdr.so.2")
        lib.rtlsdr_get_device_name.restype = C.c_char_p
        return lib

    @classmethod
    def found(cls):
        """[(index, maker, product, serial)] of the RTL-SDRs on USB."""
        lib, out = cls.library(), []
        for i in range(lib.rtlsdr_get_device_count()):
            m, p, s = (C.create_string_buffer(256) for _ in range(3))
            if lib.rtlsdr_get_device_usb_strings(i, m, p, s) == 0:
                out.append((i, *(x.value.decode("utf-8", "replace") for x in (m, p, s))))
            else:
                out.append((i, "", lib.rtlsdr_get_device_name(i).decode("utf-8", "replace"), ""))
        return out

    plain_name = "USB RTL-SDR"      # for a dongle that gives only its chip's name. settings.json: usb_sdr_name

    @staticmethod
    def describe(maker, product):
        """(friendly name, is internal, HF by direct sampling, lowest Hz)"""
        if "AIO" in product:
            return "HackerGadgets AIO v2", True, True, 100e3
        if maker == "HackerGadgets" and "mini" in product.lower():
            return "HackerGadgets Mini RTL-SDR", False, True, 100e3     # HF on the Q input, like the AIO v2
        if maker == "RTLSDRBlog" and "V4" in product:
            return "RTL-SDR Blog V4", False, False, 500e3       # librtlsdr drives its upconverter
        if maker == "RTLSDRBlog":
            return f"RTL-SDR {product}", False, True, 500e3     # V3: HF on the Q input
        if maker in ("Realtek", "Generic") and product.startswith("RTL283"):
            return RtlSdr.plain_name, False, False, 24e6       # the chip's own name: many dongles say no more
        return " ".join(x for x in (maker, product) if x) or "RTL-SDR", False, False, 24e6

    def present(self):
        return self._pick() is not None

    def _pick(self):
        for i, maker, product, serial in self.found():
            if self.serial is None:
                if "AIO" in product:
                    return i, maker, product
            elif serial == self.serial and self.product in (None, product):     # many dongles share the serial 00000001
                return i, maker, product
        return None

    def open(self, fs, freq, ppm=0):
        got = self._pick()
        if got is None:
            raise SdrError("That SDR is not connected.")
        self.closing = False
        i, maker, product = got
        self.name, self.internal, self.direct, self.lo_hz = self.describe(maker, product)
        self.name = NAMES.get(ident(self.serial, product), self.name) if self.serial is not None else self.name
        if self.force_hf and self.lo_hz >= HF_EDGE:
            self.direct, self.lo_hz = True, 100e3
        r = self.lib.rtlsdr_open(C.byref(self.dev), i)
        if r:
            self.dev = C.c_void_p()
            if r == -6:
                raise SdrError("The SDR is in use by another program. Close SDR++, gqrx or similar.")
            raise SdrError(f"The SDR did not open (librtlsdr error {r}).")
        self.hf = False
        self.lib.rtlsdr_set_sample_rate(self.dev, C.c_uint32(fs))
        if ppm:
            self.lib.rtlsdr_set_freq_correction(self.dev, int(ppm))
        self.lib.rtlsdr_set_bias_tee(self.dev, 0)
        self.lib.rtlsdr_set_agc_mode(self.dev, 0)
        self.lib.rtlsdr_set_tuner_gain_mode(self.dev, 1)
        n = self.lib.rtlsdr_get_tuner_gains(self.dev, None)
        g = (C.c_int * max(n, 1))()
        self.lib.rtlsdr_get_tuner_gains(self.dev, g)
        self.gains = sorted(g[:n]) or [0]
        self.set_freq(freq)
        self.lib.rtlsdr_reset_buffer(self.dev)

    def set_freq(self, hz):
        with self.lock:
            if not self.dev or self.closing:
                return
            want = self.direct and hz < HF_EDGE
            if want != self.hf:
                self.lib.rtlsdr_set_direct_sampling(self.dev, 2 if want else 0)      # 2 = Q input
                self.hf = want
                if not want:                    # the tuner was re-initialised
                    self.lib.rtlsdr_set_tuner_gain_mode(self.dev, 1)
                    if self.gain is not None:
                        self.lib.rtlsdr_set_tuner_gain(self.dev, self.gain)
            self.lib.rtlsdr_set_center_freq(self.dev, C.c_uint32(int(hz)))

    def set_gain(self, tenths):
        with self.lock:
            self.gain = int(tenths)
            if self.dev and not self.hf and not self.closing:
                self.lib.rtlsdr_set_tuner_gain(self.dev, self.gain)

    def set_bias(self, on):
        with self.lock:
            return bool(self.dev) and not self.closing and self.lib.rtlsdr_set_bias_tee(self.dev, int(on)) == 0

    def read(self, callback, nbytes):
        """Blocks until cancel() or the device goes away."""
        def cb(buf, n, _):
            callback(C.string_at(buf, n))
        self._cb = self.CB(cb)      # keep a reference while librtlsdr uses it
        r = 0 if self.closing else self.lib.rtlsdr_read_async(self.dev, self._cb, None, 12, nbytes)
        self.closing = True
        return r

    def cancel(self):
        with self.lock:             # close() frees the device, so never race it
            self.closing = True
            if self.dev:
                self.lib.rtlsdr_cancel_async(self.dev)

    def close(self):
        with self.lock:
            if self.dev:
                self.lib.rtlsdr_close(self.dev)
            self.dev = C.c_void_p()


class HackRf:
    """HackRF One, 1 MHz to 6 GHz. No transmit call exists here. The amplifier stays off, and antenna power too until you turn it on."""

    class Transfer(C.Structure):
        _fields_ = [("device", C.c_void_p), ("buffer", C.POINTER(C.c_ubyte)), ("buffer_length", C.c_int),
                    ("valid_length", C.c_int), ("rx_ctx", C.c_void_p), ("tx_ctx", C.c_void_p)]

    CB = C.CFUNCTYPE(C.c_int, C.POINTER(Transfer))
    rates = (2400000,)              # the hardware needs at least 2 MS/s
    gains = list(range(0, 1021, 40))
    gain_cap = 640                  # both stages: 40 + 24 dB. More only lifts the noise
    internal = direct = hf = False
    name, lo_hz, hi_hz = "HackRF One", 1e6, 6e9

    def __init__(self, serial=None):
        self.lib = self.library()
        self.dev, self.lock, self.stop = C.c_void_p(), threading.Lock(), threading.Event()

    @staticmethod
    def library():
        lib = mac.library("hackrf") if mac.ON else C.CDLL("libhackrf.so.0")
        lib.hackrf_set_freq.argtypes = [C.c_void_p, C.c_uint64]
        lib.hackrf_set_sample_rate.argtypes = [C.c_void_p, C.c_double]
        for f in ("lna_gain", "vga_gain"):
            getattr(lib, f"hackrf_set_{f}").argtypes = [C.c_void_p, C.c_uint32]
        for f in ("amp_enable", "antenna_enable"):
            getattr(lib, f"hackrf_set_{f}").argtypes = [C.c_void_p, C.c_uint8]
        for f in ("close", "stop_rx", "is_streaming"):
            getattr(lib, f"hackrf_{f}").argtypes = [C.c_void_p]
        lib.hackrf_start_rx.argtypes = [C.c_void_p, HackRf.CB, C.c_void_p]
        return lib

    @staticmethod
    def split(tenths):
        """Total gain in tenths of a dB -> (LNA dB in steps of 8, VGA dB in steps of 2). The first stage comes first: gain after it can't
        bring back what is already below the noise."""
        total = tenths / 10
        lna = min(40, int(total // 8) * 8)
        return lna, min(62, int((total - lna) // 2) * 2)

    def present(self):
        return usb_has(0x1d50, 0x6089)

    def _ok(self, r, what):
        if r:
            raise SdrError(f"HackRF: {what} failed (error {r}). Is it in HackRF mode, and free?")

    @property
    def closing(self):
        return self.stop.is_set()

    def open(self, fs, freq, ppm=0):
        self.stop.clear()
        self.lib.hackrf_init()
        dev = C.c_void_p()
        self._ok(self.lib.hackrf_open(C.byref(dev)), "opening")
        self.dev = dev
        self._ok(self.lib.hackrf_set_sample_rate(dev, float(fs)), "setting the sample rate")
        self.lib.hackrf_set_amp_enable(dev, 0)
        self.lib.hackrf_set_antenna_enable(dev, 0)
        self.set_freq(freq)

    def set_freq(self, hz):
        with self.lock:
            if self.dev and not self.closing:
                self.lib.hackrf_set_freq(self.dev, int(max(hz, self.lo_hz)))

    def set_gain(self, tenths):
        with self.lock:
            if self.dev and not self.closing:
                lna, vga = self.split(tenths)
                self.lib.hackrf_set_lna_gain(self.dev, lna)
                self.lib.hackrf_set_vga_gain(self.dev, vga)

    def set_bias(self, on):
        with self.lock:
            return bool(self.dev) and not self.closing and self.lib.hackrf_set_antenna_enable(self.dev, int(on)) == 0

    def read(self, callback, nbytes):
        left = [b""]

        def cb(t):
            t = t.contents
            raw = np.frombuffer(C.string_at(t.buffer, t.valid_length), np.uint8) ^ 0x80     # signed -> unsigned
            data = left[0] + raw.tobytes()
            k = 0
            while len(data) - k >= nbytes:
                callback(data[k:k + nbytes])
                k += nbytes
            left[0] = data[k:]
            return 1 if self.stop.is_set() else 0
        self._cb = self.CB(cb)
        self._ok(self.lib.hackrf_start_rx(self.dev, self._cb, None), "starting reception")
        time.sleep(0.3)
        while not self.stop.wait(0.2) and self.lib.hackrf_is_streaming(self.dev) == 1:
            pass
        self.lib.hackrf_stop_rx(self.dev)

    def cancel(self):
        self.stop.set()

    def close(self):
        with self.lock:
            if self.dev:
                self.lib.hackrf_close(self.dev)
            self.dev = C.c_void_p()


def usb_has(vid, pid):
    if mac.ON:
        return (vid, pid) in mac.usb()
    import glob
    want = (f"{vid:04x}", f"{pid:04x}")
    for d in glob.glob("/sys/bus/usb/devices/*/idVendor"):
        try:
            with open(d) as a, open(d.replace("idVendor", "idProduct")) as b:
                if (a.read().strip(), b.read().strip()) == want:
                    return True
        except OSError:
            pass
    return False


NAMES = {}                  # the names you gave your radios: ident -> name. settings.json: sdr_names
_board = [False]


def board():
    """Does this computer have the AIO v2 board (a uConsole)? Once seen it stays true: its SDR leaves USB while its power is off."""
    if not _board[0]:
        try:
            _board[0] = bool(shutil.which("aiov2_ctl")) or any("AIO" in x[2] for x in RtlSdr.found())
        except OSError:
            pass
    return _board[0]


def ident(serial, product):
    """What tells one RTL-SDR from another: the serial alone doesn't, because many are sold with the same one."""
    return f"{serial}|{product}"


def radio(key):
    """The part of a source key that names the radio, the same with and without HF: the key of NAMES."""
    return key.partition(":")[2] if key.startswith("rtl") else key


def split(key):
    """(serial, product or None) of an rtl: or rtlhf: key. Keys from before 4.4 have no product."""
    serial, bar, product = radio(key).partition("|")
    return serial, product if bar else None


def full_key(key):
    """An old key (serial only) with the product added, once that radio is plugged in. Other keys are returned as they are."""
    if key and key.startswith("rtl") and split(key)[1] is None:
        try:
            for _, _, product, serial in RtlSdr.found():
                if serial == split(key)[0] and "AIO" not in product:
                    return f"{key.partition(':')[0]}:{ident(serial, product)}"
        except OSError:
            pass
    return key


def choices():
    """[(key, label)] for the source picker. A uConsole's internal SDR is always offered: its power can be switched on."""
    out = [("internal", "HackerGadgets AIO v2 (internal), 0.1 to 1766 MHz")] if board() else []
    try:
        for _, maker, product, serial in RtlSdr.found():
            name, internal, _, low = RtlSdr.describe(maker, product)
            if not internal:
                me = ident(serial, product)
                name = NAMES.get(me, name)
                out.append((f"rtl:{me}", f"{name}, {low / 1e6:g} to 1766 MHz (serial {serial or 'none'})"))
                if low >= HF_EDGE and "nesdr" not in name.lower():      # it can't tell us whether HF is wired
                    out.append((f"rtlhf:{me}", f"{name} with HF direct sampling, 0.1 to 1766 MHz "
                                               f"(serial {serial or 'none'})"))
    except OSError:
        pass
    if usb_has(0x1d50, 0x6089):
        out.append(("hackrf", f"{NAMES.get('hackrf', 'HackRF One')}, 1 MHz to 6 GHz"))
    return out


def first():
    """The key of the first radio on USB, or None."""
    return next((k for k, _ in choices() if k != "internal"), None)


def make(key):
    if key == "hackrf":
        dev = HackRf()
        dev.name = NAMES.get("hackrf", dev.name)
        return dev
    if key and key.startswith(("rtl:", "rtlhf:")):
        serial, product = split(key)
        return RtlSdr(serial, key.startswith("rtlhf:"), product)
    return RtlSdr()
