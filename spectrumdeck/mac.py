"""What works differently on a Mac: where Homebrew keeps the radio libraries, what is on USB, and the sound (Core Audio's own queue, so no extra program)."""
import ctypes as C
import re
import subprocess
import sys
import threading

ON = sys.platform == "darwin"
FOLDERS = ("/opt/homebrew/lib", "/usr/local/lib")       # Apple silicon, Intel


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
