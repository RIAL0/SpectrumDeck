"""Wi-Fi monitor mode helper. Runs as root, on its own: python3 monitor.py INTERFACE [CHANNEL,CHANNEL...]

Puts the adapter in monitor mode, steps through the channels, and prints one JSON line a second with the access points
and devices it hears. It never transmits. A line on its input is a channel in MHz to stay on, 0 to step through them again, "r PATH" to save every
frame to a new pcap file, or "r" to end that file. When its input closes, or on SIGTERM, the adapter goes back to normal.
Only the standard library is used, because it runs with root's Python path.
"""
import fcntl
import json
import os
import pwd
import select
import signal
import socket
import struct
import subprocess
import sys
import time

CHANNELS = [2412, 2437, 2462, 2417, 2422, 2427, 2432, 2442, 2447, 2452, 2457, 2467, 2472, 5180, 5200, 5220, 5240, 5260, 5280, 5300,
            5320, 5500, 5520, 5540, 5560, 5580, 5660, 5680, 5700, 5720, 5745, 5765, 5785, 5805, 5825]
STATION, MONITOR = 2, 6


class Nl80211:
    """The few nl80211 calls needed, so the iw program doesn't have to be installed."""

    def __init__(self):
        self.s = socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, 16)
        self.s.bind((0, 0))
        self.s.settimeout(3)
        self.seq = 0
        got = self.call(16, 3, [(2, b"nl80211\0")], ack=False)      # CTRL_CMD_GETFAMILY
        self.family = struct.unpack("H", got[1][:2])[0]

    def call(self, family, cmd, attrs, ack=True):
        self.seq += 1
        body = struct.pack("BBH", cmd, 1, 0)
        for t, v in attrs:
            body += struct.pack("HH", 4 + len(v), t) + v + bytes(-len(v) % 4)
        self.s.send(struct.pack("IHHII", 16 + len(body), family, 1 | (4 if ack else 0), self.seq, 0) + body)
        data = self.s.recv(65536)
        n, kind = struct.unpack("IH", data[:6])
        if kind == 2:
            err = struct.unpack("i", data[16:20])[0]
            if err:
                raise OSError(-err, os.strerror(-err))
            return {}
        out, i = {}, 20
        while i + 4 <= n:
            size, t = struct.unpack("HH", data[i:i + 4])
            if size < 4:
                break
            out[t & 0x3FFF] = data[i + 4:i + size]
            i += size + 3 & ~3
        return out

    def mode(self, index, kind):
        self.call(self.family, 6, [(3, struct.pack("I", index)), (5, struct.pack("I", kind))])

    def tune(self, index, mhz):
        """Listen 80 MHz wide on 5 GHz where the adapter can, because that is how most data is sent there."""
        low = next((a for a in (5180, 5260, 5500, 5580, 5660, 5745) if a <= mhz <= a + 60), None)
        if low:
            try:
                self.call(self.family, 2, [(3, struct.pack("I", index)), (38, struct.pack("I", mhz)), (159, struct.pack("I", 3)), (160, struct.pack("I", low + 30))])
                return
            except OSError:
                pass
        self.call(self.family, 2, [(3, struct.pack("I", index)), (38, struct.pack("I", mhz)), (39, struct.pack("I", 0))])


def link(name, up):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        req = struct.pack("16sH14x", name.encode(), 0)
        flags = struct.unpack("16sH14x", fcntl.ioctl(s, 0x8913, req))[1]
        fcntl.ioctl(s, 0x8914, struct.pack("16sH14x", name.encode(), flags | 1 if up else flags & ~1))


def mac(b):
    return ":".join(f"{x:02X}" for x in b)


def radiotap(p):
    """(802.11 frame, signal dBm or None, MHz or None, has a checksum at the end, is damaged)"""
    size, present = struct.unpack("<HI", p[2:8])
    i, word = 8, present
    while word >> 31:
        word = struct.unpack("<I", p[i:i + 4])[0]
        i += 4
    sig = mhz = None
    flags = 0
    for bit, (align, n) in enumerate(((8, 8), (1, 1), (1, 1), (2, 4), (2, 2), (1, 1))):
        if present >> bit & 1:
            i += -i % align
            if bit == 1:
                flags = p[i]
            elif bit == 3:
                mhz = struct.unpack("<H", p[i:i + 2])[0]
            elif bit == 5:
                sig = p[i] - 256 if p[i] > 127 else p[i]
            i += n
    return p[size:], sig, mhz, bool(flags & 0x10), bool(flags & 0x40)


AKM = {1: "WPA2 Enterprise", 2: "WPA2", 3: "WPA2 Enterprise", 4: "WPA2", 5: "WPA2 Enterprise", 6: "WPA2", 8: "WPA3", 9: "WPA3",
       12: "WPA3 Enterprise", 18: "OWE", 24: "WPA3"}
CIPHER = {1: "WEP", 2: "TKIP", 4: "AES", 5: "WEP", 8: "GCMP", 9: "GCMP-256", 10: "CCMP-256"}


def rsn(b):
    """(security names, ciphers, management frame protection)"""
    n = struct.unpack("<H", b[6:8])[0]
    pair = [CIPHER.get(b[8 + 4 * k + 3], "?") for k in range(n)]
    i = 8 + 4 * n
    k = struct.unpack("<H", b[i:i + 2])[0]
    akm = [AKM.get(b[i + 2 + 4 * j + 3], "?") for j in range(k)]
    j = i + 2 + 4 * k
    cap = struct.unpack("<H", b[j:j + 2])[0] if len(b) >= j + 2 else 0
    return list(dict.fromkeys(akm)), list(dict.fromkeys(pair)), "required" if cap & 0x40 else "optional" if cap & 0x80 else "no"


def elements(b):
    i = 0
    while i + 2 <= len(b) and i + 2 + b[i + 1] <= len(b):
        yield b[i], b[i + 2:i + 2 + b[i + 1]]
        i += 2 + b[i + 1]


def beacon(body):
    """What an access point says about itself in a beacon or probe response."""
    stamp, gap, cap = struct.unpack("<QHH", body[:12])
    a = {"uptime": stamp // 1000000, "interval": gap, "security": "WEP" if cap & 0x10 else "open", "phy": "802.11a/b/g", "width": 20}
    for t, v in elements(body[12:]):
        if t == 0:
            a["ssid"] = v.decode("utf-8", "replace") if any(v) else ""
        elif t == 3 and v:
            a["chan"] = v[0]
        elif t == 7 and len(v) >= 2:
            a["country"] = v[:2].decode("ascii", "replace")
        elif t == 11 and len(v) >= 3:
            a["clients_said"], a["load"] = v[0] | v[1] << 8, round(v[2] / 2.55)
        elif t == 48 and len(v) >= 8:
            names, pair, pmf = rsn(v)
            a["security"], a["cipher"], a["pmf"] = " ".join(names), " ".join(pair), pmf
        elif t == 45:
            a["phy"] = "Wi-Fi 4 (n)"
        elif t == 61 and len(v) >= 2:
            a.setdefault("chan", v[0])
            a["width"] = 40 if v[1] & 3 else 20
        elif t == 191:
            a["phy"] = "Wi-Fi 5 (ac)"
        elif t == 192 and len(v) >= 3 and v[0]:
            a["width"] = 80 if v[0] == 1 and not v[2] else 160
        elif t == 255 and v and v[0] == 35:
            a["phy"] = "Wi-Fi 6 (ax)"
        elif t == 255 and v and v[0] == 108:
            a["phy"] = "Wi-Fi 7 (be)"
        elif t == 221 and v[:4] == b"\x00\x50\xf2\x01" and a["security"] in ("open", "WEP"):
            a["security"] = "WPA"
        elif t == 221 and v[:4] == b"\x00\x50\xf2\x04":
            a["wps"] = True
    return a


class Air:
    """Everything heard so far."""
    KINDS = {0: "management", 1: "control", 2: "data"}

    def __init__(self):
        self.ap, self.sta, self.frames = {}, {}, {"management": 0, "control": 0, "data": 0, "damaged": 0}

    def packet(self, p, now, tuned):
        f, sig, mhz, checksum, bad = radiotap(p)
        if bad:
            self.frames["damaged"] += 1
            return
        if checksum:
            f = f[:-4]
        if len(f) < 10:
            return
        kind, sub = f[0] >> 2 & 3, f[0] >> 4
        if kind not in self.KINDS:
            return
        self.frames[self.KINDS[kind]] += 1
        if kind == 1 or len(f) < 24:
            return
        mhz = mhz or tuned
        a1, a2, a3 = f[4:10], f[10:16], f[16:22]
        if kind == 0 and sub in (8, 5) and len(f) >= 36:
            a = self.ap.setdefault(mac(a3), {"first": now, "beacons": 0, "data": 0, "freq": mhz})
            info = beacon(f[24:])
            if not info.get("ssid"):
                info.pop("ssid", None)                  # keep a hidden name learned another way
                a["hides"] = True
            elif a.get("hides"):
                a["told"] = True                        # its answer to a device that knows the name
            a.update(info, t=now, sig=sig, freq=self.channel(info.get("chan"), mhz))
            a["beacons"] += 1
        elif kind == 0 and sub == 4:
            s = self.station(a2, now, sig, mhz)
            name = next((v for t, v in elements(f[24:]) if t == 0), b"")
            if any(name):
                name = name.decode("utf-8", "replace")
                if name not in s["asks"] and len(s["asks"]) < 20:
                    s["asks"].append(name)
                self.learn(a3, name)                    # asked of one access point, by a device that knows it
        elif kind == 0:
            if sub in (0, 2):                           # a device joining says the name, hidden or not
                name = next((v for t, v in elements(f[28 if sub == 0 else 34:]) if t == 0), b"")
                if any(name):
                    self.learn(a3, name.decode("utf-8", "replace"))
            if a2 != a3:
                self.station(a2, now, sig, mhz)["ap"] = mac(a3)
        else:
            to_ds, from_ds = f[1] & 1, f[1] >> 1 & 1
            if to_ds == from_ds:
                return                                  # direct or bridged links
            ap, dev = (a1, a2) if to_ds else (a2, a1)
            if mac(ap) in self.ap:
                self.ap[mac(ap)]["data"] += 1
            if dev[0] & 1:
                return                                  # broadcast and multicast are not devices
            s = self.station(dev, now, sig if to_ds else None, mhz)
            s["ap"] = mac(ap)
            s["data"] += 1
            s["bytes"] += len(f)

    def learn(self, addr, name):
        a = self.ap.get(mac(addr))
        if a and not a.get("ssid"):
            a["ssid"], a["told"] = name, True

    @staticmethod
    def channel(ch, mhz):
        """A strong 2.4 GHz beacon leaks into the next channels; the channel it names is the true one."""
        return 2484 if ch == 14 else 2407 + 5 * ch if ch and mhz < 3000 and ch < 14 else mhz

    def station(self, addr, now, sig, mhz):
        s = self.sta.setdefault(mac(addr), {"first": now, "frames": 0, "data": 0, "bytes": 0, "asks": [], "ap": "", "sig": None})
        s["t"], s["frames"], s["freq"] = now, s["frames"] + 1, mhz
        if sig is not None:
            s["sig"] = sig
        return s


class Capture:
    """Saves every frame as it came, in a pcap file that Wireshark opens. The file is made with the rights of the person who started
    the app, not with root's, so it can only land where they could have put it themselves."""
    HEAD, MIN_FREE = struct.pack("<IHHiIII", 0xA1B2C3D4, 2, 4, 0, 0, 262144, 127), 2 * 1024 ** 3      # 127: 802.11 with a radiotap header

    def __init__(self):
        self.f, self.path, self.frames, self.bytes, self.error = None, "", 0, 0, ""

    def start(self, path):
        self.stop()
        self.path, self.frames, self.bytes, self.error = path, 0, 0, ""
        who = int(os.environ.get("SUDO_UID") or os.environ.get("PKEXEC_UID") or os.getuid())
        root = os.geteuid() == 0 and who
        try:
            if root:
                gid = pwd.getpwuid(who).pw_gid
                os.setgroups([gid])
                os.setegid(gid)
                os.seteuid(who)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)       # only for its owner: it holds other people's devices
            self.f = os.fdopen(fd, "wb", 1 << 18)
            self.write(self.HEAD)
        except (OSError, KeyError) as e:
            self.stop(getattr(e, "strerror", None) or str(e))
        finally:
            if root:
                os.seteuid(0)
                os.setegid(0)

    def write(self, b):
        self.f.write(b)
        self.bytes += len(b)

    def packet(self, p, t):
        if self.f:
            try:
                self.write(struct.pack("<IIII", int(t), int(t % 1 * 1e6), len(p), len(p)) + p)
                self.frames += 1
            except OSError as e:
                self.stop(e.strerror)

    def check(self):
        """Once a second: put what is waiting on the disk, and stop before the disk is full."""
        if self.f:
            try:
                self.f.flush()
                d = os.fstatvfs(self.f.fileno())
                if d.f_bavail * d.f_frsize < self.MIN_FREE:
                    self.stop("less than 2 GB of disk is free")
            except OSError as e:
                self.stop(e.strerror)
        return {"on": bool(self.f), "path": self.path, "frames": self.frames, "bytes": self.bytes, "error": self.error}

    def stop(self, why=""):
        f, self.f = self.f, None
        self.error = why
        if f:
            try:
                f.close()
            except OSError as e:
                self.error = why or e.strerror


def main(name, channels):
    index = socket.if_nametoindex(name)
    nl = Nl80211()
    stop = []
    for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(s, lambda *_: stop.append(1))

    def nm(managed):
        subprocess.run(["nmcli", "device", "set", name, "managed", managed], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def become(kind):
        link(name, False)
        nl.mode(index, kind)
        link(name, True)
    save, typed = Capture(), b""
    nm("no")
    try:
        time.sleep(0.5)
        become(MONITOR)
        cap = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(3))
        cap.bind((name, 0))
        air, k, hop, told, ok, stay, rounds = Air(), -1, 0, 0, list(channels), 0, 0
        while not stop and ok:
            now = time.time()
            if now >= hop and (len(ok) > 1 or k < 0):
                busy = {v["freq"] for v in air.ap.values()} | {v["freq"] for v in air.sta.values()}
                if stay in ok:
                    k = ok.index(stay)
                else:
                    for _ in ok:                        # empty channels get a turn every fourth round
                        k = (k + 1) % len(ok)
                        rounds += not k
                        if ok[k] in busy or rounds % 4 == 1:
                            break
                try:
                    nl.tune(index, ok[k])
                except OSError:
                    ok.pop(k)                           # not allowed or not supported here
                    k -= 1
                    continue
                hop = now + (30 if stay in ok else 1.0 if ok[k] in busy else 0.25)
            ready = select.select([cap, sys.stdin], [], [], 0.05)[0]
            if sys.stdin in ready:
                got = os.read(0, 4096)
                if not got:
                    break
                *lines, typed = (typed + got).split(b"\n")
                for said in lines:
                    if said[:1] == b"r":
                        save.start(os.fsdecode(said[2:])) if said[2:] else save.stop()
                        continue
                    stay, hop = int(said), 0
                    if stay and stay not in ok:
                        ok.append(stay)
            if cap in ready:
                p = cap.recv(65535)
                save.packet(p, time.time())
                try:
                    air.packet(p, now, ok[k])
                except (struct.error, IndexError):
                    air.frames["damaged"] += 1
            if now - told > 1:
                told = now
                print(json.dumps({"ap": air.ap, "sta": air.sta, "frames": air.frames, "mhz": ok[k], "channels": len(ok), "capture": save.check()}), flush=True)
    finally:
        save.stop()
        try:
            become(STATION)
        finally:
            nm("yes")


if __name__ == "__main__":
    main(sys.argv[1], [int(x) for x in sys.argv[2].split(",")] if len(sys.argv) > 2 else CHANNELS)
