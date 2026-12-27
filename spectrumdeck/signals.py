"""Finders and decoders for the Signals page. Each one runs in its own thread and only listens.

A source has: columns, start(), stop(), rows() (newest state of the table), note (one line of status).
"""
import base64
import glob
import hmac
import json
import os
import re
import shutil
import subprocess
import threading
import time
from collections import OrderedDict, deque

import numpy as np

from . import aprs, kinds, mac, names, system

HEARD = 500             # packets kept in a table


def now():
    return time.strftime("%H:%M:%S")


def clock(t):
    return time.strftime("%H:%M:%S", time.localtime(t))


class Source:
    columns = ()

    def keys(self):
        """One stable name per table row, so a picked row stays picked when the table is sorted again."""
        return None

    def details(self, key):
        """[(label, value)] of everything known about one row."""
        return []

    def __init__(self):
        self.note, self.running, self.thread, self.lock = "", False, None, threading.Lock()
        self.halt = threading.Event()
        self.changed = 0                    # goes up when the table changes
        self.failed = False                 # it stopped by itself, and the note says why

    def start(self):
        if self.running:
            return
        self.running, self.failed, self.note = True, False, "Starting"
        self.thread = threading.Thread(target=self._guard, args=(self.thread,), daemon=True, name=type(self).__name__)
        self.thread.start()

    def _guard(self, before):
        if before is not None:
            before.join(15)                 # the previous run may still be letting go of the radio
        with self.lock:
            if not self.running or self.thread is not threading.current_thread():
                return                      # stopped, or started again since: the newest thread takes over
            self.halt = threading.Event()
        try:
            self.run()
        except Exception as e:              # a missing tool or radio must never take the app down
            if self.running and self.thread is threading.current_thread():
                self.note, self.failed = f"Stopped: {e}", True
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
    if mac.ON:
        return [(mac.wifi_name(), "Built-in")] if mac.wifi_name() else []
    out = []
    for n in sorted(os.listdir(root) if os.path.isdir(root) else []):
        if not os.path.exists(os.path.join(root, n, "wireless")) and not os.path.exists(os.path.join(root, n, "phy80211")):
            continue
        out.append((*whose(os.path.join(root, n)), n))
    return [(n, label) for _, label, n in sorted(out, key=lambda v: (v[0], v[2]))]


def whose(path):
    """(is it USB, label) of the card behind a Wi-Fi or Bluetooth adapter's folder in /sys."""
    dev = os.path.realpath(os.path.join(path, "device"))
    usb = os.path.basename(os.path.realpath(os.path.join(dev, "subsystem"))) == "usb"
    try:
        with open(os.path.join(os.path.dirname(dev), "idVendor")) as a, open(os.path.join(os.path.dirname(dev), "idProduct")) as b:
            ac1200 = (a.read().strip(), b.read().strip()) == ("0e8d", "7961")
    except OSError:
        ac1200 = False
    return usb, "AC1200" if ac1200 else "USB adapter" if usb else "Built-in"


def bluetooth_adapters(root="/sys/class/bluetooth"):
    """[(adapter, label)], built-in first."""
    if mac.ON:
        return [("mac", "Built-in")]
    names_ = [n for n in (os.listdir(root) if os.path.isdir(root) else []) if re.fullmatch(r"hci\d+", n)]
    out = sorted((*whose(os.path.join(root, n)), n) for n in names_)
    return [(n, label) for _, label, n in out]


def unhide(addr, known):
    """What to call a network that hides its name: the name if a device was heard joining it, or the box it seems to be in.
    One box numbers its networks almost alike, so two addresses that share the middle four bytes probably belong together."""
    if known.get(addr):
        return known[addr]
    kin = next((n for a, n in sorted(known.items()) if a[3:14] == addr[3:14]), None)
    return f"(hidden, same box as {kin})" if kin else "(hidden)"


def may_scan():
    """False when Linux refuses to scan for this program, as it does for one that was started over SSH: nmcli then gives its old list and says nothing."""
    try:
        out = subprocess.run(["nmcli", "-t", "-f", "PERMISSION,VALUE", "general", "permissions"], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.TimeoutExpired):
        return True
    return not re.search(r"^org\.freedesktop\.NetworkManager\.wifi\.scan:(no|auth)\b", out, re.M)


class Wifi(Source):
    columns = ("Network", "Channel", "MHz", "Width", "Signal", "Security", "Access point", "Adapter", "Last seen", "Maker", "Speed")

    def __init__(self):
        super().__init__()
        self.seen, self.radios, self.heard = {}, [], {}         # heard: hidden names that monitor mode picked up
        self.old = False                        # Linux refuses to scan, so the list is an old one

    def use(self, radios):
        """Scan with these. What the others heard goes."""
        with self.lock:
            self.radios = list(radios)
            self.seen = {k: v for k, v in self.seen.items() if k[0] in dict(self.radios).values()}
            self.changed += 1

    def run(self):
        if mac.ON:
            self.run_on_mac()
            return
        if not shutil.which("nmcli"):
            raise RuntimeError("NetworkManager (nmcli) is not installed")
        if not self.radios:
            raise RuntimeError("no Wi-Fi adapter found")
        while not self.halt.is_set():
            self.old = not may_scan()
            jobs = [(label, subprocess.Popen(
                ["nmcli", "-t", "-f", "SSID,BSSID,CHAN,FREQ,BANDWIDTH,SIGNAL,SECURITY,RATE,WPA-FLAGS,RSN-FLAGS,MODE,ACTIVE",
                 "dev", "wifi", "list", "ifname", n,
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

    def run_on_mac(self):
        """The Mac's own Wi-Fi. Adapters on USB have no driver there."""
        mac.need_app()
        while not self.halt.is_set():
            may = mac.may_locate()
            try:
                rows, n = mac.scan_wifi()
            except OSError as e:                # busy, mostly
                self.note = f"The scan didn't work: {e}. Trying again"
                self.halt.wait(6)
                continue
            if rows:
                self.parse(rows)
            else:
                self.note = f"{n} access points heard. " + ("macOS only shows their names if you allow Location Services" if may == "asked" else
                                                            "To see them, switch SpectrumDeck on in System Settings, Privacy & Security, Location Services" if may == "no" else "None gave its name")
                self.changed += 1
            self.halt.wait(6)

    def parse(self, text, label="Built-in"):
        t = time.time()
        with self.lock:
            for f in [split_terse(x) for x in text.splitlines()] if isinstance(text, str) else text:
                if len(f) < 7:
                    continue
                n = [int(re.sub(r"\D", "", x) or 0) for x in f[2:6]]
                f += [""] * (12 - len(f))
                old = self.seen.get((label, f[1]), {"first": t, "best": 0})
                self.seen[label, f[1]] = dict(
                    adapter=label, ssid=f[0] or "(hidden)", bssid=f[1], chan=n[0], freq=n[1], width=n[2] or 20, signal=n[3],
                    security=f[6] or "open", rate=f[7], wpa=f[8].strip("() "), rsn=f[9].strip("() "), mode=f[10],
                    active=f[11] == "yes", first=old["first"], best=max(n[3], old["best"]), t=t)
            self.seen = {k: v for k, v in self.seen.items() if t - v["t"] < 60}
            aps = {v["bssid"]: v["freq"] for v in self.seen.values()}
            a = sum(f < 3000 for f in aps.values())
            self.note = f"{len(aps)} access points: {a} on 2.4 GHz, {len(aps) - a} on 5 or 6 GHz"
            if len(self.radios) > 1:
                self.note += ". " + ", ".join(f"{n} hears {sum(k[0] == n for k in self.seen)}" for _, n in self.radios)
            if self.old:
                self.note = "This list is old: Linux doesn't let SpectrumDeck scan, because it wasn't started from this desktop. Close it and open it from the menu"
            self.changed += 1

    def networks(self):
        with self.lock:
            known = {**self.heard, **{v["bssid"]: v["ssid"] for v in self.seen.values() if v["ssid"] != "(hidden)"}}
            return sorted((dict(v, ssid=unhide(v["bssid"], known)) if v["ssid"] == "(hidden)" else v for v in self.seen.values()),
                          key=lambda v: -v["signal"])

    def rows(self):
        return [(v["ssid"], v["chan"], v["freq"], f"{v['width']} MHz", f"{v['signal']} %", v["security"], v["bssid"], v["adapter"],
                 clock(v["t"]), names.maker(v["bssid"]), v["rate"]) for v in self.networks()]

    def keys(self):
        return [(v["adapter"], v["bssid"]) for v in self.networks()]

    def details(self, key):
        v = next((v for v in self.networks() if (v["adapter"], v["bssid"]) == key), None)
        if not v:
            return []
        same = sorted({f"{x['chan']} ({x['bssid'][-5:]})" for x in self.networks() if x["ssid"] == v["ssid"] and not x["ssid"].startswith("(hidden")})
        return [("Network", v["ssid"]), ("Access point", v["bssid"]), ("Maker", names.maker(v["bssid"])),
                ("Channel", f"{v['chan']} at {v['freq']} MHz, {v['width']} MHz wide"), ("Signal", f"{v['signal']} %, best {v['best']} %"),
                ("Top speed", v["rate"]), ("Security", v["security"]), ("WPA settings", v["wpa"].replace("_", " ")),
                ("WPA2/3 settings", v["rsn"].replace("_", " ")), ("Mode", v["mode"]), ("Connected", "yes" if v["active"] else "no"),
                ("Same name on channels", ", ".join(same) if len(same) > 1 else ""), ("Heard by", v["adapter"]),
                ("First seen", clock(v["first"])), ("Last seen", clock(v["t"]))]


class Monitor(Source):
    """Wi-Fi monitor mode: listens to every frame on each channel in turn, through a small helper that runs as root."""
    columns = ("Kind", "Name", "Signal", "Channel", "MHz", "Security", "Address", "Maker", "On network", "Frames", "Devices", "Last seen")

    def __init__(self):
        super().__init__()
        self.radios, self.data, self.helper = [], {"ap": {}, "sta": {}, "frames": {}}, None
        self.capture = {}                       # how the capture file is doing, from the helper
        self.using = None, ""                   # (interface, label) of the adapter that listens
        self.heard, self.names, self.rate, self.last, self.held = {}, {}, 0.0, (0.0, 0), 0   # heard: names of networks that hide them

    def choose(self, found, wanted=None):
        """The USB adapters to try, from [(interface, label)]: only the one picked in the menu, or all of them with the AC1200 first."""
        usb = [r for r in found if r[1] != "Built-in"]
        self.radios = [wanted] if wanted in usb else sorted(usb, key=lambda r: r[1] != "AC1200")

    @staticmethod
    def connected(radio):
        return subprocess.run(["nmcli", "-g", "GENERAL.STATE", "device", "show", radio], capture_output=True, text=True).stdout.startswith("100")

    def run(self):
        if not self.radios:
            raise RuntimeError("monitor mode needs a USB Wi-Fi adapter. Plug one in, or switch the AC1200's USB power on in the AIO v2 app")
        radio, label = next((r for r in self.radios if not self.connected(r[0])), (None, ""))
        self.using = radio, label
        if not radio:
            raise RuntimeError("the USB Wi-Fi adapter is carrying your network connection. Disconnect it first, then try again")
        helper = os.path.join(os.path.dirname(os.path.abspath(__file__)), "monitor.py")
        root = ["sudo", "-n"] if subprocess.run(["sudo", "-n", "true"], capture_output=True).returncode == 0 else ["pkexec"]
        self.note = f"Switching the {label} to monitor mode"
        self.capture = {}
        self.data, self.last, self.rate, self.held = {"ap": {}, "sta": {}, "frames": {}}, (0.0, 0), 0.0, 0
        p = subprocess.Popen([*root, "/usr/bin/python3", helper, radio], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True)
        self.helper = p
        halt = self.halt
        threading.Thread(target=lambda: (halt.wait(), p.stdin.close()), daemon=True).start()
        err = deque(maxlen=20)
        threading.Thread(target=lambda: err.extend(p.stderr), daemon=True).start()
        for line in p.stdout:
            self.take(json.loads(line))
        p.wait(20)
        if not self.halt.is_set():
            self.halt.set()
            why = err[-1].strip() if err else "no reason given"
            if "not supported" in why:
                why = f"this {label} can't do it with its present driver"
            raise RuntimeError(f"monitor mode ended: {why[:120]}")

    def take(self, d):
        with self.lock:
            self.data = d
            if self.capture:
                self.capture = {**self.capture, **{k: v for k, v in d.get("capture", {}).items() if d["capture"]["path"] == self.capture["path"]}}
            t, n = time.time(), sum(d["frames"].values())
            if self.last[0]:
                self.rate += ((n - self.last[1]) / max(0.2, t - self.last[0]) - self.rate) * 0.3
            self.last = t, n
            self.heard.update({k: v["ssid"] for k, v in d["ap"].items() if v.get("told") and v.get("ssid")})
            self.names = {**self.heard, **{k: v["ssid"] for k, v in d["ap"].items() if v.get("ssid")}}
            hid = [k for k, v in d["ap"].items() if not self.names.get(k)]
            self.note = (f"Monitor mode is on, using the {self.using[1] or 'USB adapter'}. {len(hid)} networks hide their name. A name appears when a device joins while "
                         "this is listening. Click a network to stay on its channel")
            self.changed += 1

    def where(self):
        d = self.data
        return f"Staying on {self.held} MHz" if self.held else f"Now on {d.get('mhz', '-')} MHz, stepping through {d.get('channels', 0)} channels"

    def stay(self, mhz):
        """Listen on one channel only, or 0 to step through them all again."""
        self.held = mhz
        self.send(mhz)

    def send(self, line):
        try:
            self.helper.stdin.write(f"{line}\n")
            self.helper.stdin.flush()
        except (AttributeError, OSError, ValueError):
            pass                                    # not running

    def save(self, path=""):
        """Save every frame to a new file, or end the file. Returns the path of the one that ended."""
        was, self.capture = self.capture.get("path", ""), {"path": path, "bytes": 0, "error": ""} if path else {}
        self.send(f"r {path}" if path else "r")
        return was

    def counts(self):
        """(devices, networks, frames, frames a second) for the banner."""
        with self.lock:
            d = self.data
            return sum(k not in d["ap"] for k in d["sta"]), len(d["ap"]), sum(d["frames"].values()), self.rate

    def entries(self):
        with self.lock:
            d = self.data
        ap = [dict(v, addr=k, is_ap=True) for k, v in d["ap"].items()]
        sta = [dict(v, addr=k, is_ap=False) for k, v in d["sta"].items() if k not in d["ap"]]
        return sorted(sta, key=lambda v: -(v["sig"] or -200)) + sorted(ap, key=lambda v: -(v["sig"] or -200))     # devices first: a normal scan can't show them

    def networks(self):
        """For the channel chart, with dBm turned into the 0-100 scale NetworkManager uses."""
        return [dict(ssid=v.get("ssid") or unhide(v["addr"], self.names), bssid=v["addr"], freq=v["freq"], width=v.get("width", 20),
                     signal=max(3, min(100, 2 * ((v["sig"] or -95) + 100)))) for v in self.entries() if v["is_ap"] and time.time() - v["t"] < 60]

    def keys(self):
        return [v["addr"] for v in self.entries()]

    def name_of(self, addr):
        return self.names.get(addr) or addr

    def members(self, addr):
        return [k for k, v in self.data["sta"].items() if v["ap"] == addr]

    def rows(self):
        out = []
        for v in self.entries():
            sig = f"{v['sig']} dBm" if v["sig"] is not None else ""
            chan = str((v["freq"] - 2407) // 5 if v["freq"] < 2484 else 14 if v["freq"] == 2484 else (v["freq"] - 5000) // 5)
            if v["is_ap"]:
                out.append(("Access point", v.get("ssid") or unhide(v["addr"], self.names), sig, chan, v["freq"], v["security"], v["addr"],
                            names.maker(v["addr"]), "", v["beacons"] + v["data"], len(self.members(v["addr"])), clock(v["t"])))
            else:
                out.append(("Device", "", sig, chan, v["freq"], "", v["addr"], names.maker(v["addr"]),
                            self.name_of(v["ap"]) if v["ap"] else "Looking for one" if v["asks"] else "", v["frames"], "", clock(v["t"])))
        return out

    def details(self, key):
        v = next((v for v in self.entries() if v["addr"] == key), None)
        if v is None:
            return []
        sig = f"{v['sig']} dBm" if v["sig"] is not None else "Only heard about, not heard"
        seen = [("First seen", clock(v["first"])), ("Last seen", clock(v["t"]))]
        if not v["is_ap"]:
            return [("Device", key), ("Maker", names.maker(key)), ("On network", self.name_of(v["ap"]) if v["ap"] else ""),
                    ("Access point", v["ap"]), ("Looking for", ", ".join(v["asks"])), ("Signal", sig), ("Heard on", f"{v['freq']} MHz"),
                    ("Frames", f"{v['frames']:,}"), ("Data frames", f"{v['data']:,}"), ("Data size", f"{v['bytes'] / 1024:,.0f} KB"), *seen]
        up = v["uptime"]
        return [("Network", v.get("ssid") or unhide(key, self.names)), ("Name", "hidden, but a device said it while joining" if v.get("told") else ""), ("Access point", key), ("Maker", names.maker(key)), ("Signal", sig),
                ("Channel", f"{v['freq']} MHz, {v['width']} MHz wide"), ("Generation", v["phy"]), ("Security", v["security"]),
                ("Cipher", v.get("cipher", "")), ("Protected management", v.get("pmf", "")), ("WPS button", "yes" if v.get("wps") else "no"),
                ("Country", v.get("country", "")), ("Running for", f"{up // 86400} d {up % 86400 // 3600} h"),
                ("Channel in use", f"{v['load']} %" if "load" in v else ""), ("Devices it reports", v.get("clients_said", "")),
                ("Devices heard", ", ".join(self.members(key))), ("Beacons", f"{v['beacons']:,}"), ("Data frames", f"{v['data']:,}"), *seen]


# ---------------------------------------------------------------- Bluetooth
def near(rssi):
    return "very close" if rssi > -45 else "same room" if rssi > -65 else "nearby" if rssi > -80 else "far or behind walls"


class Bluetooth(Source):
    columns = ("Name", "What it is", "Maker", "Signal", "Adapter", "Address", "Address type", "Kind", "Services", "First seen", "Last seen")

    def __init__(self):
        super().__init__()
        self.seen, self.radios = {}, []

    def use(self, radios):
        with self.lock:
            self.radios, self.seen = list(radios), {}

    def run_on_mac(self):
        mac.need_app()
        scan = mac.Scan()
        try:
            while not self.halt.is_set():
                self.update(scan.take())
                if not scan.state:
                    self.note = "Waiting for macOS to allow Bluetooth"
                self.halt.wait(1.5)
        finally:
            scan.stop()

    def run(self):
        if mac.ON:
            self.run_on_mac()
            return
        import dbus
        bus = dbus.SystemBus(private=True)
        om = dbus.Interface(bus.get_object("org.bluez", "/"), "org.freedesktop.DBus.ObjectManager")
        found = {str(p): i["org.bluez.Adapter1"] for p, i in om.GetManagedObjects().items() if "org.bluez.Adapter1" in i
                 and (not self.radios or str(p).rsplit("/", 1)[-1] in dict(self.radios))}
        if not found:
            raise RuntimeError("no Bluetooth adapter found")
        using, why = [], ""
        for path in found:                  # the built-in radio and the AC1200's, whichever are switched on
            a = dbus.Interface(bus.get_object("org.bluez", path), "org.bluez.Adapter1")
            try:
                a.SetDiscoveryFilter({"Transport": "auto", "DuplicateData": dbus.Boolean(True)})
                a.StartDiscovery()
                using.append(a)
            except dbus.DBusException as e:
                why = e.get_dbus_message()
        if not using:
            raise RuntimeError(f"Bluetooth can't scan ({why or 'switched off'})")
        try:
            while not self.halt.is_set():
                heard = [i["org.bluez.Device1"] for i in om.GetManagedObjects().values() if "org.bluez.Device1" in i]
                self.update([d for d in heard if str(d["Adapter"]) in found])
                self.halt.wait(1.5)
        finally:
            for a in using:
                try:
                    a.StopDiscovery()
                except dbus.DBusException:
                    pass
            bus.close()

    def update(self, devices):
        t, fresh, each, labels = time.time(), {}, {}, dict(self.radios)
        for d in devices:
            if "RSSI" in d:                 # without it: known from before, not heard in this scan
                addr = str(d["Address"])
                hci = str(d.get("Adapter", "")).rsplit("/", 1)[-1]
                each.setdefault(addr, {})[labels.get(hci, hci)] = int(d["RSSI"])
                if addr not in fresh or int(d["RSSI"]) > int(fresh[addr]["RSSI"]):
                    fresh[addr] = d         # heard by both adapters: keep the stronger
        with self.lock:
            for addr, d in fresh.items():
                old = self.seen.get(addr, {"first": t, "best": -200, "n": 0})
                raw = {int(k): bytes(bytearray(v)) for k, v in d.get("ManufacturerData", {}).items()}
                extra = {str(k): bytes(bytearray(v)) for k, v in d.get("ServiceData", {}).items()}
                uuids = list(dict.fromkeys([str(u) for u in d.get("UUIDs", [])] + list(extra)))
                what, maker, more = names.bluetooth(raw, uuids, str(d.get("Icon", "")))
                random = str(d.get("AddressType", "public")) == "random"
                kept = d.get("AddressType") == "kept"           # macOS gives a number of its own instead of the address
                top = int(addr[:2], 16) >> 6
                rssi = int(d["RSSI"])
                self.seen[addr] = dict(
                    name=str(d.get("Name", "")) or old.get("name", ""), addr=addr, rssi=rssi, best=max(rssi, old["best"]), what=what,
                    maker=maker or ("" if random or kept else names.maker(addr)), more=more, raw=raw, extra=extra,
                    addr_type="Hidden by macOS" if kept else ("Fixed random" if top == 3 else "Changes for privacy") if random else "Fixed",
                    kind="Classic" if "Class" in d else "Low energy", services=[names.service(u) for u in uuids],
                    tx=int(d["TxPower"]) if "TxPower" in d else None, paired=bool(d.get("Paired")), linked=bool(d.get("Connected")),
                    cls=int(d["Class"]) if "Class" in d else None, first=old["first"], n=old["n"] + 1, t=t, by=each[addr])
            self.note = f"{sum(t - v['t'] < 10 for v in self.seen.values())} devices in range, " \
                        f"{len(self.seen)} seen since start"
            self.changed += 1

    def devices(self):
        with self.lock:
            return sorted(self.seen.values(), key=lambda v: -v["rssi"])

    def keys(self):
        return [v["addr"] for v in self.devices()]

    def rows(self):
        return [(v["name"], v["what"], v["maker"], f"{v['rssi']} dBm", " + ".join(sorted(v["by"], key=lambda k: -v["by"][k])), v["addr"], v["addr_type"], v["kind"], ", ".join(v["services"]),
                 clock(v["first"]), clock(v["t"])) for v in self.devices()]

    def details(self, key):
        v = self.seen.get(key)
        if not v:
            return []
        out = [("Name", v["name"] or "Not given"), ("What it is", v["what"]), ("Maker", v["maker"]), *v["more"],
               ("Signal", f"{v['rssi']} dBm, {near(v['rssi'])}"), *((f"Heard by {k or 'adapter'}", f"{r} dBm") for k, r in v["by"].items()),
               ("Best signal", f"{v['best']} dBm"),
               ("Transmit power", f"{v['tx']} dBm" if v["tx"] is not None else ""), ("Address", v["addr"]), ("Address type", v["addr_type"]),
               ("Kind", v["kind"]), ("Class", f"0x{v['cls']:06X}" if v["cls"] is not None else ""), ("Services", ", ".join(v["services"])),
               ("Paired", "yes" if v["paired"] else "no"), ("Connected", "yes" if v["linked"] else "no")]
        out += [(f"Data, {names.COMPANY.get(k, f'0x{k:04X}')}", b.hex(" ")) for k, b in v["raw"].items()]
        out += [(f"Data, {names.service(k)}", b.hex(" ")) for k, b in v["extra"].items()]
        return out + [("First seen", clock(v["first"])), ("Last seen", clock(v["t"]))]


# ---------------------------------------------------------------- decoders fed by the SDR
class Packets(Source):
    def __init__(self):
        super().__init__()
        self.log, self.ids, self.count = deque(maxlen=HEARD), deque(maxlen=HEARD), 0
        self.fresh = deque(maxlen=5000)                         # (time, row) that the history has not collected yet

    def number(self):
        self.count += 1
        return self.count

    def add(self, row, key=None):
        with self.lock:
            self.log.appendleft(row)
            self.fresh.append((time.time(), row))
            self.ids.appendleft(key or self.number())
            self.changed += 1

    def keys(self):
        with self.lock:
            return list(self.ids)

    def details(self, key):
        return list(zip(self.columns, dict(zip(self.keys(), self.rows())).get(key, ())))

    def rows(self):
        with self.lock:
            return list(self.log)


def on_day(t):
    """The date for a table, with the year only when it isn't this one."""
    d = time.localtime(t)
    return time.strftime("%d %b" if d.tm_year == time.localtime().tm_year else "%d %b %Y", d)


class Kept:
    """Packets that are still in the list after the app was closed: the history gives them back. They have a Date after their Time."""
    def add(self, row, key=None):
        super().add((row[0], on_day(time.time()), *row[1:]), key)

    def restore(self, old):
        """old: [(time, {column: text})], the newest first. They go under what came in already, with keys below 0."""
        with self.lock:
            for n, (t, d) in enumerate(old[:self.log.maxlen - len(self.log)]):
                self.log.append((clock(t), on_day(t), *(d.get(c, "") for c in self.columns[2:])))
                self.ids.append(-1 - n)
            self.changed += 1

    def forget(self):
        """Take the ones from the history out again, when it is cleared."""
        with self.lock:
            stay = [(k, r) for k, r in zip(self.ids, self.log) if k > 0]
            self.ids.clear()
            self.log.clear()
            self.ids.extend(k for k, _ in stay)
            self.log.extend(r for _, r in stay)
            self.changed += 1


class Piped(Packets):
    """Feeds a decoder program through stdin and reads lines from its stdout."""
    tool, package = "", ""

    def command(self):
        raise NotImplementedError

    def run(self):
        if not shutil.which(self.tool):
            raise RuntimeError(f"{self.tool} is not installed ({system.get(self.package)})")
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


def aprs_position(info, to=""):
    """"lat, lon" from any of the three ways APRS writes a place, or "". to: where the packet is addressed, which Mic-E hides the latitude in."""
    m = re.search(r"(\d\d)(\d\d\.\d\d)([NS]).(\d\d\d)(\d\d\.\d\d)([EW])", info)
    if m:
        lat = (int(m[1]) + float(m[2]) / 60) * (1 if m[3] == "N" else -1)
        lon = (int(m[4]) + float(m[5]) / 60) * (1 if m[6] == "E" else -1)
    elif info[:1] in ("`", "'"):
        got = mic_e(info, to)
        if not got:
            return ""
        lat, lon = got
    else:
        at = {"!": 1, "=": 1, "/": 8, "@": 8, ";": 18}.get(info[:1])          # past the time, or an object's name
        c = info[at:at + 10] if at else ""
        if not re.fullmatch(r"[/\\A-Za-j][!-|]{8}[!-~]", c):
            return ""
        y, x = (sum((ord(v) - 33) * 91 ** (3 - k) for k, v in enumerate(c[n:n + 4])) for n in (1, 5))
        lat, lon = 90 - y / 380926, x / 190463 - 180
    return f"{lat:.4f}, {lon:.4f}" if abs(lat) <= 90 and abs(lon) <= 180 and (lat or lon) else ""


def mic_e(info, to):
    """(lat, lon) of a packet from a Mic-E radio, most car and hand-held sets, or None."""
    to = to.split("-")[0]
    if not re.fullmatch(r"[0-9A-LP-Z]{3}[0-9LP-Z]{3}", to) or len(info) < 4:
        return None
    n = [int(c) if c.isdigit() else 0 if c in "KLZ" else ord(c) - (65 if c < "K" else 80) for c in to]
    lat = n[0] * 10 + n[1] + (n[2] * 10 + n[3] + (n[4] * 10 + n[5]) / 100) / 60
    d, m, h = (ord(c) - 28 for c in info[1:4])
    d += 100 * (to[4] >= "P")
    d -= 80 if 180 <= d <= 189 else 190 if 190 <= d <= 199 else 0
    m -= 60 * (m >= 60)
    if not (0 <= d < 180 and 0 <= m < 60 and 0 <= h < 100):
        return None
    lon = d + (m + h / 100) / 60
    return lat * (1 if to[3] >= "P" else -1), lon * (-1 if to[5] >= "P" else 1)


class Aprs(Kept, Piped):
    columns = ("Time", "Date", "From", "Message", "Kind", "Position", "To", "Path", "Packet")
    tool, package = "multimon-ng", "multimon-ng"
    RATE, NORMAL, ISS = 22050, 145.175e6, 145.825e6     # the Australian channel, and the one of the space station and other satellites
    freq = NORMAL

    @property
    def listening(self):
        return f"Listening for packets on {self.freq / 1e6:.3f} MHz" + (". The ISS is only heard while it passes over" if self.freq == self.ISS else "")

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
            self.add((now(), m[1], m[2], m[3].strip(","), APRS_KIND.get(info[:1], "Other"), aprs_position(info, m[2]), info))
            self.note = f"{self.count} packets, last from {m[1]}. Listening on {self.freq / 1e6:.3f} MHz"

    def add(self, row, key=None):
        """row: (time, from, to, path, kind, position, packet)"""
        t, who, to, path, kind, place, info = row
        super().add((t, who, aprs.words(info, to), kind, place, to, path, info), key)

    def restore(self, old):
        """Versions up to 2.5 kept the packet as "Content", without its message."""
        out = []
        for t, d in old:
            info = d.get("Packet") or d.get("Content", "")
            out.append((t, {**d, "Packet": info, "Message": aprs.words(info, d.get("To", ""))}))
        super().restore(out)

    def points(self):
        """For the map: the newest place of every station and object in the list, faint after an hour."""
        out, t, new = {}, now(), on_day(time.time())
        for key, r in zip(self.keys(), self.rows()):
            who = r[8][1:10].strip() if r[4] == "Object" else r[8][1:].split(">")[0] if r[4] == "Relayed" else r[2]
            if r[5] and who not in out:
                lat, lon = (float(x) for x in r[5].split(","))
                fresh = r[1] == new and minutes(t) - minutes(r[0]) < 60
                out[who] = who, lat, lon, None, 0 if fresh else 100, key, None
        return list(out.values())


def minutes(clock):
    return int(clock[:2]) * 60 + int(clock[3:5])


class Unread:
    """Notices signals around the APRS channel that brought no message, and says why that may be."""
    RISE, NEAR = 20, 12e3           # dB above what is usually there; Hz from the channel that still count as on it

    def __init__(self, channel):
        self.channel, self.usual, self.on, self.off, self.f, self.count = channel, None, 0, 0, [], 0

    def feed(self, psd, lo, fs, count):
        """One line of the spectrum in dB, and how many messages there are so far. Returns something to tell, or None."""
        if self.usual is None or len(psd) != len(self.usual[1]) or self.usual[0] != (lo, fs):
            self.usual, self.on = ((lo, fs), np.array(psd, float)), 0
            return None
        rise = psd - self.usual[1]
        rise = rise - np.median(rise)                       # the gain may have changed
        k = int(np.argmax(rise))
        if rise[k] >= self.RISE:
            if not self.on:
                self.count, self.f = count, []
            near = np.arange(max(0, k - 30), min(len(psd), k + 31))
            near = near[rise[near] > rise[k] - 12]
            self.f.append(lo + (near.mean() / len(psd) - 0.5) * fs)
            self.on, self.off = self.on + 1, 0
            if self.on > 400:                               # it stays, so it belongs there
                self.usual, self.on = None, 0
            return None
        self.usual[1][:] += 0.05 * (psd - self.usual[1])
        self.off += 1
        if not self.on or self.off < 40:                    # the decoder needs a moment
            return None
        long, self.on = self.on, 0
        if long < 6 or count > self.count:
            return None
        f = round(float(np.median(self.f)) / 5e3) * 5e3
        if abs(f - self.channel) <= self.NEAR:
            return f"There was a signal at {now()[:5]}, but no APRS message that could be read."
        return f"There was a signal on about {f / 1e6:.3f} MHz. This tab is reading {self.channel / 1e6:.3f} MHz."


def split_two(v):
    """Two groups in a list of lengths: (short, long, threshold), or None when they are all alike. One odd length in a hundred is no group."""
    v = np.sort(np.asarray(v, float))
    few = -(-len(v) // 100)
    while len(v) >= 4 and v[-1] >= 1.6 * v[0]:
        k = int(np.argmax(v[1:] / np.maximum(v[:-1], 1))) + 1
        if v[k] <= 1.4 * v[k - 1]:
            return None
        if k >= few and len(v) - k >= few:
            return float(np.median(v[:k])), float(np.median(v[k:])), float((v[k - 1] + v[k]) / 2)
        v = v[k:] if k < few else v[:k]
    return None


class Bursts:
    """Notices short transmissions, whether or not anything can decode them, and measures how they are keyed."""
    SHORT = 95                  # us. Remotes and sensors key slower than this. Faster is mostly a network or noise, chopped up
    QUIET = 3500                # points of silence that end a transmission (remotes pause up to 30 ms between repeats)

    def __init__(self):
        self.on, self.env, self.iq, self.quiet, self.floor, self.idle = False, [], [], 0, None, None
        self.fs, self.step = 1200000, 12        # one envelope point every 10 us

    def feed(self, raw, lo, fs):
        self.fs, self.step = fs, fs // 100000
        x = ((np.frombuffer(raw, np.uint8).astype(np.float32) - 127.4) / 128).view(np.complex64)
        x = x - x.mean()
        n = len(x) // self.step * self.step
        e = np.mean(np.abs(x[:n].reshape(-1, self.step)) ** 2, axis=1)
        low = float(np.percentile(e, 20))
        if self.floor is None:
            self.floor = low
        hot = e > max(self.floor * 8, 2e-5)
        out = []
        if hot.sum() >= 10:                     # at least 0.1 ms of signal
            if not self.on:
                self.on, self.env, self.iq = True, [], []
            if len(self.iq) < 12:
                self.iq.append(x)
        elif not self.on:
            self.floor += 0.1 * (low - self.floor)
            p = self.power(x)
            self.idle = p if self.idle is None or len(p) != len(self.idle) else 0.8 * self.idle + 0.2 * p
        if self.on:
            self.env.append(e)
            k = np.flatnonzero(hot)
            self.quiet = len(e) - 1 - k[-1] if len(k) else self.quiet + len(e)
            size = sum(map(len, self.env))
            if self.quiet > self.QUIET or size > 300000:
                self.on = False
                if size > 300000:               # three seconds without a break: a carrier, not a remote
                    self.floor = low
                got = self.describe(np.concatenate(self.env), lo, fs)
                self.quiet = 0
                if got:
                    out.append(got)
        return out

    @staticmethod
    def power(x, n=4096):
        w = np.hanning(n).astype(np.float32)
        if len(x) < n:
            x = np.r_[x, np.zeros(n - len(x), x.dtype)]
        return np.mean([np.abs(np.fft.fft(x[i:i + n] * w)) ** 2 for i in range(0, len(x) - n + 1, n)], axis=0)

    def describe(self, e, lo, fs):
        p = np.max([self.power(x) for x in self.iq], axis=0)
        rise = p / self.idle if self.idle is not None else p
        rise = np.convolve(np.r_[rise[-2:], rise, rise[:2]], np.ones(5) / 5, "valid")
        k = int(np.argmax(rise * (p > p.max() / 300)))      # strong, and not there before: skips steady interference
        freq = lo + np.fft.fftfreq(len(p), 1 / fs)[k]
        top = float(np.percentile(e, 99.5))
        cut = max(self.floor * 6, top / 6)
        out = self.read(e, cut, freq, top)
        if out and out.get("odd"):                              # in splinters: a weak car key shows when the noise is averaged out
            soft = np.convolve(e, np.ones(7) / 7, "same")
            again = self.read(soft, float(np.percentile(soft, 99.5)) / 2.5, freq, top)
            if again and again["what"].endswith("for a car"):
                return again
        if out and out["mod"] == "FSK" and out.pop("ms") < 600:
            out.update(self.shifts(freq - lo))
        return out

    def read(self, e, cut, freq, top):
        """The keying of a burst, from its strength over time."""
        on = np.r_[False, e > cut, False].astype(np.int8)
        edge = np.flatnonzero(np.diff(on))
        rise_at, fall_at = edge[0::2], edge[1::2]
        us = 1e6 * self.step / self.fs
        if len(rise_at) > 8:                                # a weak signal has splinters: mend its pulses where they are clearly longer
            crumb = np.median(fall_at - rise_at) / 5
            if crumb * 5 * us >= self.SHORT:
                keep = rise_at[1:] - fall_at[:-1] >= crumb
                rise_at, fall_at = rise_at[np.r_[True, keep]], fall_at[np.r_[keep, True]]
                keep = fall_at - rise_at >= crumb
                rise_at, fall_at = rise_at[keep], fall_at[keep]
        pulses = (fall_at - rise_at) * us
        if not len(pulses) or pulses.sum() < 400:
            return None                                     # a click, not a transmission
        gaps = (rise_at[1:] - fall_at[:-1]) * us
        total = (fall_at[-1] - rise_at[0]) * us / 1000
        out = {"freq": freq, "snr": 10 * np.log10(top / max(self.floor, 1e-9)), "what": "Unknown signal", "mod": "OOK"}
        if len(pulses) < 9 or np.median(pulses) > 6000:
            f = self.wobble()
            out["mod"] = "FSK" if f > 8e3 else "Carrier"
            out["text"] = f"{total:.0f} ms, {len(pulses)} part{'s' * (len(pulses) > 1)}" + (f", shifts about {f / 1e3:.0f} kHz" if f > 8e3 else "")
            out["ms"] = total
            return out
        out.update(self.keying(pulses, gaps, total))
        return out

    def shifts(self, offset):
        """How a frequency-keyed burst is coded: "wake" for a long even start signal, "coded" for a message in Manchester code,
        "key" for the one after the other."""
        x, fs = np.concatenate(self.iq), self.fs
        f = np.fft.fftfreq(4096, 1 / fs)
        p = self.power(x) * (np.abs(f - offset) < 150e3)
        p = p * (p > p.max() / 30)
        x = x * np.exp(-2j * np.pi * float((f * p).sum() / p.sum()) / fs * np.arange(len(x)))      # its middle, between the two tones
        n = max(int(fs / 200e3), 2)
        x = np.convolve(x, np.ones(n) / n, "same")
        e = np.convolve(np.abs(x) ** 2, np.ones(n * 4) / (n * 4), "same")
        on = np.flatnonzero(e > np.percentile(e, 99) / 8)
        out = {"wake": False, "coded": False, "key": False}
        for part in np.split(on, np.flatnonzero(np.diff(on) > fs * 0.005) + 1):       # one burst can hold several, with short silences
            if len(part) < 100 * n:
                continue
            y = x[part]
            d = np.convolve(np.angle(y[1:] * np.conj(y[:-1])), np.ones(n) / n, "valid")
            runs = np.diff(np.flatnonzero(np.diff(d > (np.percentile(d, 90) + np.percentile(d, 10)) / 2))) * 1e6 / fs
            if len(runs) < 80:
                continue
            unit = float(np.median(runs[runs < 1.5 * np.percentile(runs, 20)]))
            if not 20 <= unit <= 300:
                continue
            one, two = np.abs(runs / unit - 1) < 0.4, np.abs(runs / unit - 2) < 0.4
            if len(runs) >= 300 and 25 <= 1000 * len(part) / fs <= 150 and one.mean() > 0.97:
                out["wake"] = True
            elif two.mean() > 0.1 and (one | two).mean() > 0.95:
                out["coded"] = True
                out["key"] = out["key"] or out["wake"]
        return out

    def wobble(self):
        """Half the frequency spread of the strongest part, in Hz: large for frequency keying."""
        x = max(self.iq, key=lambda v: float(np.mean(np.abs(v) ** 2)))
        spec = self.power(x)
        k = np.fft.fftfreq(len(spec), 1 / self.fs)
        hot = k[spec > spec.max() / 30]
        return float(hot.max() - hot.min()) / 2 if len(hot) > 3 else 0.0

    @staticmethod
    def wakes(pulses, gaps):
        """100 even pulses to wake a sleeping receiver, of which some may be damaged, and a message with pulses twice as long."""
        unit = float(np.median(pulses))
        if len(pulses) < 130 or unit < Bursts.SHORT:
            return False
        even = (np.abs(pulses[:-1] / unit - 1) < 0.35) & (np.abs(gaps / unit - 1) < 0.5)
        return bool(np.convolve(even, np.ones(100), "valid").max() >= 88 and np.sum(np.abs(pulses / unit - 2) < 0.5) >= 8)

    @staticmethod
    def keying(pulses, gaps, total):
        """Split into repeats, then read each pulse as a bit where the lengths make that possible."""
        usual = float(np.median(gaps))
        ends = np.flatnonzero(gaps > max(5 * usual, 2500))
        words, at = [], 0
        for k in [*ends, len(pulses) - 1]:
            words.append((pulses[at:k + 1], gaps[at:k]))
            at = k + 1
        words = [w for w in words if len(w[0]) >= 8] or [(pulses, gaps)]
        inner = np.concatenate([g for _, g in words])
        by_pulse, by_gap = split_two(np.concatenate([p for p, _ in words])), split_two(inner)
        texts = []
        for p, g in words:
            if by_pulse:
                texts.append("".join("1" if v > by_pulse[2] else "0" for v in p))
            elif by_gap:
                texts.append("".join("1" if v > by_gap[2] else "0" for v in g))
        shape = "/".join(f"{v:.0f}" for v in (by_pulse or by_gap or (float(np.median(pulses)),))[:2])
        head = f"{total:.0f} ms, {shape} us {'pulses' if by_pulse or not by_gap else 'gaps'}"
        if not texts:
            return {"what": "Unknown signal", "text": f"{head}, {len(pulses)} pulses"}
        best = max(set(texts), key=lambda v: (texts.count(v), len(v)))
        n = len(best)
        code = f"{int(best, 2):0{(n + 3) // 4}X}"
        two = by_pulse or by_gap
        v = np.concatenate([p for p, _ in words]) if by_pulse else inner
        off = np.minimum(np.abs(v - two[0]) / two[0], np.abs(v - two[1]) / two[1])      # a real sender has two lengths, noise has all sorts
        fast = float(np.median(pulses)) < Bursts.SHORT
        few = min(best.count("0"), best.count("1"))             # a code that is nearly all ones or zeros holds nothing
        real = not fast and few > 2 and np.mean(off < 0.35) > 0.75
        what = "Unknown remote or sensor"
        if real and 11 <= n <= 33 and texts.count(best) > 1:
            what = "Remote, fixed code"
        elif real and 60 <= n <= 80:
            what = "Remote, rolling code"
        elif Bursts.wakes(pulses, gaps):
            what = "Remote, probably for a car"
        return {"what": what, "bits": n, "times": texts.count(best), "odd": fast, "text": f"{n} bits {code}, sent {texts.count(best)} time{'s' * (texts.count(best) > 1)}. {head}"}


class SubGhz(Piped):
    columns = ("Time", "Device", "MHz", "Id", "Channel", "Readings", "Modulation", "Signal")
    tool, package, listening = "rtl_433", "rtl-433", "Listening for sensors, remotes and meters"

    def __init__(self):
        super().__init__()
        self.freq, self.fs = 433920000, 1200000
        self.bursts, self.held, self.known_at = Bursts(), [], 0.0
        self.shifted = []                       # frequency-keyed bursts of the last seconds
        self.recent, self.noise = [], None      # unknown signals of the last half minute, and the line that interference goes into

    def command(self):
        return ["rtl_433", "-r", "cu8:-", "-s", str(self.fs), "-f", str(int(self.freq)), "-F", "json", "-M", "level"]

    def feed(self, raw, lo, fs):
        if fs != self.fs:
            return
        self.push(raw)
        t = time.time()
        for b in self.bursts.feed(raw, lo, fs):
            self.held.append((t, now(), b))
            if b.get("wake") or b.get("coded"):
                self.shifted = [v for v in self.shifted if t - v[0] < 5] + [(t, b)]
        while self.held and t - self.held[0][0] > 1.2:          # give rtl_433 time to name it first
            at, when, b = self.held.pop(0)
            if self.car_key(at, b):
                b["what"] = "Remote, probably for a car"
            if abs(self.known_at - at) > 1.5:
                self.sort_out(at, when, b)

    def car_key(self, at, b):
        """Whether a burst belongs to a wake-up signal with a message right after it. Tyre and weather sensors send the message alone."""
        if not (b.get("wake") or b.get("coded")):
            return False
        near = [(t, v) for t, v in self.shifted if abs(t - at) < 1 and abs(v["freq"] - b["freq"]) < 150e3]
        return any(v["key"] for _, v in near) or any(w["wake"] and v["coded"] and 0 < t - s < 0.8 for s, w in near for t, v in near)

    def sort_out(self, t, when, b):
        """A line for one signal that rtl_433 didn't name, or one line for all of a constant stream that nobody meant as a message."""
        g = self.noise
        if g and (t - g["last"] > 120 or g["tuned"] != self.freq):
            g = self.noise = None
        self.recent = [r for r in self.recent if t - r[0] < 30 and r[4] == self.freq]
        unknown = "bits" in b and not b["what"].startswith("Remote")
        if g and unknown and b["snr"] < g["best"] + 10 and (b["odd"] or b["times"] < 2 and abs(b["freq"] - g["f"]) < 15e3):
            self.fold(t, when, [b])
            return
        key = self.number()
        self.add((when, b["what"], f"{b['freq'] / 1e6:.3f}", "", "", b["text"], b["mod"], f"{b['snr']:.0f} dB"), key)
        self.note = f"{len(self.log)} signals, last: {b['what'].lower()} on {b['freq'] / 1e6:.3f} MHz"
        if not unknown:
            return
        self.recent.append((t, when, key, b, self.freq))
        odd = [r for r in self.recent if r[3]["odd"]]
        near = [r for r in self.recent if abs(r[3]["freq"] - b["freq"]) < 15e3]
        some = odd if len(odd) >= 3 else near if len(near) >= 5 and len({r[3]["bits"] for r in near}) >= 4 else []     # one sender repeats itself
        if some:
            keys = {r[2] for r in some}
            with self.lock:
                left = [(k, row) for k, row in zip(self.ids, self.log) if k not in keys]
                gone = {id(row) for k, row in zip(self.ids, self.log) if k in keys}
                self.ids, self.log = deque((k for k, _ in left), HEARD), deque((row for _, row in left), HEARD)
                self.fresh = deque((x for x in self.fresh if id(x[1]) not in gone), 5000)
            self.recent = [r for r in self.recent if r[2] not in keys]
            self.fold(t, when, [r[3] for r in some], some[0][1])

    def fold(self, t, when, some, since=None):
        """Count signals in the line for interference, which stays on top while it goes on."""
        g, new = self.noise, not self.noise
        if new:
            f = [b["freq"] for b in some]
            g = self.noise = dict(id=self.number(), n=0, since=since or when, tuned=self.freq, lo=min(f), hi=max(f), best=-99.0,
                                  f=max(f, key=lambda v: sum(abs(v - x) < 5e3 for x in f)))
        for b in some:
            g["n"], g["best"] = g["n"] + 1, max(g["best"], b["snr"])
            g["lo"], g["hi"] = min(g["lo"], b["freq"]), max(g["hi"], b["freq"])
        g["last"] = t
        lo, hi = f"{g['lo'] / 1e6:.3f}", f"{g['hi'] / 1e6:.3f}"
        row = (when, "Probably interference", f"{g['f'] / 1e6:.3f}", "", "", f"{g['n']} pieces since {g['since']}" + (f", {lo} to {hi} MHz" if lo != hi else ""),
               "OOK", f"{g['best']:.0f} dB")
        with self.lock:
            left = [(k, r) for k, r in zip(self.ids, self.log) if k != g["id"]]
            self.ids, self.log = deque([g["id"], *(k for k, _ in left)], HEARD), deque([row, *(r for _, r in left)], HEARD)
            if new:
                self.fresh.append((time.time(), row))           # once in the history, not every time it grows
            self.changed += 1
        self.note = f"{len(self.log)} lines. Probably interference on {row[2]} MHz: {g['n']} pieces so far"

    def line(self, s):
        d = json.loads(s)
        drop = {"time", "model", "id", "channel", "mod", "freq", "freq1", "freq2", "rssi", "snr", "noise", "mic"}
        vals = ", ".join(f"{k.replace('_', ' ')} {v}" for k, v in d.items() if k not in drop)
        f, snr = d.get("freq") or d.get("freq1"), d.get("snr")
        self.known_at = time.time()
        self.add((now(), d.get("model", "?"), f"{f:.3f}" if f else "", str(d.get("id", "")), str(d.get("channel", "")), vals, d.get("mod", ""),
                  f"{snr:.0f} dB" if snr is not None else ""))
        self.note = f"{len(self.log)} messages, last from {d.get('model', '?')}"


class Voice(Packets):
    """Log of airband transmissions the scanner stops on. The signals page fills it in."""
    columns = ("Time", "Channel", "MHz", "Lasted", "Best signal", "Place", "Used for", "Heard", "Pause before", "Note")
    live, beat, lit = None, 0.0, False
    steady = {}             # the scanner's list of carriers without a voice

    def run(self):
        self.note, self.live, self.beat, self.lit = "Scanning the airband", None, 0.0, False
        self.halt.wait()
        self.heard(None, 0, False)          # stopped halfway through a transmission: it goes in the list as it is

    def __init__(self):
        super().__init__()
        self.past = {}          # {Hz: (how many transmissions, when the last one ended)}

    def row(self, v, lasted, note):
        """One transmission as a row. Heard counts the channel's transmissions since the app started."""
        c = v["c"]
        n, end = self.past.get(c.freq, (0, 0))
        s = max(0, v["t"] - end)
        pause = "" if not n else f"{s:.0f} s" if s < 60 else f"{s / 60:.0f} min" if s < 5400 else f"{s / 3600:.0f} h"
        return (clock(v["t"]), c.name, f"{c.freq / 1e6:.3f}", lasted, f"{v['snr']:.0f} dB", *kinds.station(c.name),
                "1 time" if not n else f"{n + 1} times", pause, note)

    def hearing(self, key):
        """True for the row of what you hear at this moment."""
        v = self.live
        return bool(v and v["id"] == key and time.time() - v["last"] < 0.7)

    def heard(self, c, snr, opened):
        """Called for every measured block, with the channel the scanner is holding, or None."""
        t = time.time()
        v = self.live
        if v and (c is not v["c"] or t - v["last"] > 2.5):
            if v["last"] - v["t"] > 0.3:
                self.add(self.row(v, f"{v['last'] - v['t']:.1f} s", "Steady signal, no voice" if self.steady.get(v["c"].freq, (0, 0))[1] >= v["t"]
                                  else v["c"].comment), v["id"])
                self.past[v["c"].freq] = self.past.get(v["c"].freq, (0, 0))[0] + 1, v["last"]
                self.note = f"{len(self.log)} signals, last on {v['c'].name}"
                old = sorted(f for f, (_, when) in self.steady.items() if t - when < 300)
                if old:
                    self.note += ". Passing over steady signals without a voice: " + ", ".join(f"{f / 1e6:.3f}" for f in old)
            self.live = v = None
        if c is not None and opened:
            if v is None:
                self.live = v = {"c": c, "t": t, "snr": snr, "last": t, "id": self.number()}
            v["last"], v["snr"] = t, max(v["snr"], snr)
        lit = bool(self.live and self.hearing(self.live["id"]))
        if self.live and t - self.beat > 1 or lit != self.lit:
            self.beat, self.lit, self.changed = t, lit, self.changed + 1

    def held(self):
        """Seconds the present signal has lasted, and its channel."""
        v = self.live
        return (v["last"] - v["t"], v["c"]) if v else (0, None)

    def rows(self):
        v = self.live
        now_ = [self.row(v, f"{v['last'] - v['t']:.0f} s so far", v["c"].comment)] if v else []
        return now_ + super().rows()

    def keys(self):
        v = self.live
        return ([v["id"]] if v else []) + super().keys()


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
CORE_SYNC = 0x14, 0x24
PRESETS["MeshCore Victoria (916.575)"] = (916.575e6, 7, 62.5, 7, CORE_SYNC)       # MeshCore's own list, December 2026: "Australia (Narrow)"
PRESETS["MeshCore QLD, SA, WA (923.125)"] = (923.125e6, 8, 62.5, 8, CORE_SYNC)
PRESETS["MeshCore Australia (915.8)"] = (915.8e6, 10, 250, 5, CORE_SYNC)
PRESETS["MeshCore Australia Mid (915.075)"] = (915.075e6, 9, 125, 5, CORE_SYNC)
PRESETS.move_to_end("MeshCore Victoria (916.575)", last=False)
CORE = {0: "Request", 1: "Response", 2: "Direct message", 3: "Acknowledgement", 4: "Advert", 5: "Channel message",
        6: "Channel data", 7: "Anonymous request", 8: "Path", 9: "Trace"}
PORTS = {1: "Text", 3: "Position", 4: "Node info", 5: "Routing", 6: "Admin", 8: "Waypoint", 67: "Telemetry",
         70: "Traceroute", 71: "Neighbours", 73: "Map report"}
CORE_PUBLIC = base64.b64decode("izOH6cXN6mrJ5e26oRXNcg==")      # MeshCore's published "Public" channel key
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
    """(from, to, hops, kind, content) of a MeshCore frame. Adverts and the Public channel are readable; the rest is encrypted."""
    try:
        route, kind = raw[0] & 3, raw[0] >> 2 & 15
        i = 5 if route in (0, 3) else 1                 # these two carry region codes first
        size, count = (raw[i] >> 6) + 1, raw[i] & 63
        body = raw[i + 1 + size * count:]
        if raw[0] >> 6 or size == 4 or not body:
            raise ValueError("not MeshCore")
    except (IndexError, ValueError):
        return "?", "", "", "Unknown LoRa", raw.hex()
    hops, name = str(count) if route < 2 else "direct", CORE.get(kind, f"Type {kind}")
    if kind == 4 and len(body) > 100:                   # public key, time, signature, then what it says about itself
        flags, i, spot = body[100], 101, ""
        if flags & 0x10:
            spot = "{:.4f}, {:.4f}".format(*(int.from_bytes(body[k:k + 4], "little", signed=True) / 1e6 for k in (101, 105)))
            i += 8
        i += 2 * bool(flags & 0x20) + 2 * bool(flags & 0x40)
        who = body[i:].decode("utf-8", "replace").rstrip("\0") if flags & 0x80 else ""
        what = {1: "Companion", 2: "Repeater", 3: "Room", 4: "Sensor"}.get(flags & 15, "Node")
        return who or body[:4].hex(), "everyone", hops, name, f"{what} {body[:4].hex()}" + (f" at {spot}" if spot else "")
    if kind == 5 and len(body) > 3:                     # channel number, checksum, then the encrypted text
        mac, data = body[1:3], body[3:]
        if len(data) % 16 == 0 and hmac.new(CORE_PUBLIC.ljust(32, b"\0"), data, "sha256").digest()[:2] == mac:
            try:
                from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
                d = Cipher(algorithms.AES(CORE_PUBLIC), modes.ECB()).decryptor()        # MeshCore's own choice of mode
                who, colon, text = d.update(data)[5:].decode("utf-8", "replace").rstrip("\0").partition(": ")
                return (who, "Public", hops, name, text) if colon else ("?", "Public", hops, name, who)
            except ImportError:
                return "?", "Public", hops, name, "python3-cryptography is needed to read this"
        return "?", f"channel {body[0]:02x}", hops, name, "private channel"
    if kind in (0, 1, 2, 8) and len(body) > 1:
        return f"{body[1]:02x}", f"{body[0]:02x}", hops, name, f"{len(body)} bytes, encrypted"
    return "?", "", hops, name, f"{len(body)} bytes"


def pin_user():
    """Names whatever else has the GPIO chip open."""
    for fd in glob.glob("/proc/[0-9]*/fd/*"):
        pid = fd.split("/")[2]
        try:
            if int(pid) != os.getpid() and os.readlink(fd).startswith("/dev/gpiochip"):
                with open(f"/proc/{pid}/comm") as f:
                    return f.read().strip()
        except OSError:
            continue
    system = subprocess.run(["pgrep", "-x", "meshtasticd"], capture_output=True).returncode == 0      # another user's files are hidden
    return "meshtasticd" if system else "another program"


class Lora(Kept, Packets):
    """Receive-only SX1262 driver over GPIO, so no SPI overlay or boot change is needed."""
    columns = ("Time", "Date", "From", "To", "Hops", "Kind", "Content", "RSSI", "SNR")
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
            raise RuntimeError(f"the LoRa radio is in use by {pin_user()}. Close it, then press Start") from None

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
        c(0x8C, 0, 32 if sync == CORE_SYNC and sf < 9 else 16, 0, 0xFF, 1, 0)       # preamble length, explicit header, CRC, normal IQ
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
            self.note = f"{self.count} packets, last {sig[0]}"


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


USUAL = (     # MHz from, to, what is normally there in Australia. The first match wins, so narrow ranges come first
    (3.5, 3.8, "80 m amateur"), (3.9, 4.0, "75 m broadcast"), (4.75, 5.06, "60 m broadcast"), (5.9, 6.2, "49 m broadcast"),
    (7.0, 7.2, "40 m amateur"), (7.2, 7.45, "41 m broadcast, amateur"), (9.4, 9.9, "31 m broadcast"),
    (10.1, 10.15, "30 m amateur"), (11.6, 12.1, "25 m broadcast"), (13.57, 13.87, "22 m broadcast"), (14.0, 14.35, "20 m amateur"),
    (15.1, 15.8, "19 m broadcast"), (17.48, 17.9, "16 m broadcast"), (18.068, 18.168, "17 m amateur"), (21.0, 21.45, "15 m amateur"),
    (21.45, 21.85, "13 m broadcast"), (3.0, 30.0, "shortwave: aircraft, ships, data and others"),
    (87.5, 108.0, "FM broadcast"), (108.0, 117.975, "aircraft navigation beacons"), (121.45, 121.55, "aircraft emergency"),
    (117.975, 137.0, "aircraft voice"), (145.8, 146.0, "2 m amateur, satellites"), (144.0, 148.0, "2 m amateur"),
    (156.7875, 156.8125, "marine channel 16, distress and calling"), (161.9625, 161.9875, "AIS, ship positions"),
    (162.0125, 162.0375, "AIS, ship positions"), (156.0, 162.05, "marine radio"), (162.05, 174.0, "two-way radio"),
    (433.05, 434.79, "sensors, remotes, amateur"), (430.0, 450.0, "70 cm amateur"), (476.4125, 477.425, "UHF CB"),
    (450.0, 520.0, "two-way radio"), (915.0, 928.0, "LoRa, meters and other unlicensed devices"),
    (863.0, 870.0, "868 MHz devices made for Europe"), (1089.0, 1091.0, "aircraft transponders, ADS-B"),
    (960.0, 1164.0, "aircraft navigation and transponders"))


def usual(f):
    """What is normally found at f (Hz) in Australia, from band plans. A guide, not an identification."""
    m = f / 1e6
    if 2401 <= m <= 2483.5:
        n = min(13, max(1, round((m - 2407) / 5)))
        return f"Wi-Fi near channel {n}, Bluetooth, Zigbee"
    if 5150 <= m <= 5350 or 5470 <= m <= 5850:
        return f"Wi-Fi near channel {round((m - 5000) / 20) * 4 if m < 5735 else round((m - 5745) / 20) * 4 + 149}"
    return next((t for a, b, t in USUAL if a <= m < b), "")


class SweepLog:
    """Follows each signal of a band sweep over time."""
    columns = ("MHz", "Above noise", "Best", "Level", "Width", "On air", "Pattern", "First heard", "Last heard", "Probably", "In your lists")

    def __init__(self, start=0, stop=1):
        self.start, self.stop, self.n, self.seen, self.names, self.past = start, stop, 0, [], {}, {}

    def feed(self, row, now=None):
        """Take one finished sweep. Returns how many signals are in it."""
        now, hz = now or time.time(), (self.stop - self.start) / len(row)
        fm = 87e6 <= self.start and self.stop <= 109e6
        if fm:                                      # music moves a station's peaks about: look at 90 kHz at a time
            k = max(1, int(90e3 / hz)) | 1
            power = np.pad(10 ** (np.asarray(row, float) / 10), k // 2, mode="edge")
            row = 10 * np.log10(np.convolve(power, np.ones(k) / k, "valid"))
        floor, near = float(np.median(row)), max(2.5 * hz, 12e3)
        gap = 1.5e6 if self.start > 2e9 else 200e3 if fm else 25e3
        self.n += 1
        hits = peaks(row, self.start, self.stop, gap=gap)
        near = max(near, gap / 2)
        even = np.maximum(row, np.maximum(np.r_[row[1:], row[-1]], np.r_[row[0], row[:-1]]))     # closes one-bin gaps

        far = int(200e3 / hz) if fm else len(row)   # weak neighbours on the FM band run into each other

        def around(r, i, cut):
            a = b = i
            while a > max(0, i - far) and r[a - 1] >= cut:
                a -= 1
            while b < min(len(r) - 1, i + far) and r[b + 1] >= cut:
                b += 1
            return a, b
        for s in self.seen:
            s["on"] = False
        taken, count = [], 0
        for f, lv, up in hits:                      # strongest first
            i = min(len(row) - 1, int((f - self.start) / hz))
            if any(p <= i <= q for p, q in taken):  # a ripple on the side of a stronger signal
                continue
            taken.append(around(even, i, max(lv - 35, floor + 6)))
            count += 1
            a, b = around(even, i, max(lv - 10, floor + 4))
            a, b = (a + 1, b - 1) if b - a >= 2 else (a, b)         # `even` made it one bin wider on each side
            f = self.start + ((a + b) / 2 + 0.5) * hz
            s = min((x for x in self.seen if not x["on"]), key=lambda x: abs(x["f"] - f), default=None)
            if s is None or abs(s["f"] - f) > near:
                s = {"f": f, "first": now, "from": self.n, "count": 0, "best": -1e9, "low": 1e9, "width": 0}
                self.seen.append(s)
            s["count"] += 1
            s["f"] += (f - s["f"]) / min(s["count"], 20)
            s.update(on=True, up=up, level=lv, last=now, low=min(s["low"], up), best=max(s["best"], up), bin=hz,
                     width=max(s["width"], (b - a + 1) * hz))
        # peaks of noise go again after a few seconds; so do the weakest when there are too many
        self.seen = [s for s in self.seen if s["on"] or now - s["last"] < 8 or
                     s["count"] > 2 and (s["best"] >= 14 or s["count"] / (self.n - s["from"] + 1) > 0.3)]
        self.seen.sort(key=lambda s: -s["best"])
        del self.seen[80:]
        self.comb(hz)
        return count

    def comb(self, hz):
        """Marks five or more steady signals at one even spacing: electronics, very often the computer itself."""
        for s in self.seen:
            s["every"] = 0
        if not 30e6 < self.start < 2e9 or 87e6 <= self.start and self.stop <= 109e6 or self.n < 5:
            return                                  # stations on a grid would look the same
        always = sorted((s for s in self.seen if s["count"] / (self.n - s["from"] + 1) > 0.9), key=lambda s: s["f"])
        best = []
        for i, a in enumerate(always):
            for b in always[i + 1:]:
                d = b["f"] - a["f"]
                if d < 400e3:
                    continue
                line = [a, b]
                while True:
                    want = line[-1]["f"] + (line[-1]["f"] - a["f"]) / (len(line) - 1)
                    x = min(always, key=lambda s: abs(s["f"] - want))
                    if abs(x["f"] - want) > 1.5 * hz:
                        break
                    line.append(x)
                if len(line) > len(best):
                    best = line
        if len(best) >= 5:
            for s in best:
                s["every"] = (best[-1]["f"] - best[0]["f"]) / (len(best) - 1)

    def pattern(self, s):
        """How it behaves, once there are enough sweeps to say."""
        passes = self.n - s["from"] + 1
        if passes < 5:
            return ""
        share = s["count"] / passes
        if share > 0.95:
            return "steady" if s["best"] - s["low"] < 6 else "always there, varies"
        return "most of the time" if share > 0.5 else "comes and goes" if share > 0.1 else "rare"

    def rows(self, known=lambda f: "", now=None, before=lambda f: None):
        """before: when the history first heard this frequency, or None."""
        now = now or time.time()

        def first(s):
            t = min(s["first"], before(s["f"]) or s["first"])
            return time.strftime("%H:%M:%S" if now - t < 43200 else "%d %b %H:%M" if now - t < 300 * 86400 else "%d %b %Y", time.localtime(t))

        def ago(t):
            d = int(now - t)
            return "now" if d < 2 else f"{d} s ago" if d < 90 else f"{d // 60} min ago" if d < 5400 else f"{d // 3600} h ago"

        def wide(s):
            w = s["width"]
            return f"under {s['bin'] / 1e3:.0f} kHz" if w <= s["bin"] * 1.01 else f"{w / 1e3:.0f} kHz" if w < 1e6 else f"{w / 1e6:.1f} MHz"
        return [(f"{s['f'] / 1e6:.3f}", f"{s['up']:.0f} dB" if s["on"] else "", f"{s['best']:.0f} dB", f"{s['level']:.0f} dBFS" if s["on"] else "",
                 wide(s), f"{100 * s['count'] / (self.n - s['from'] + 1):.0f} %", self.pattern(s), first(s),
                 "now" if s["on"] else ago(s["last"]),
                 f"probably interference, every {s['every'] / 1e6:.2f} MHz" if s.get("every") else usual(s["f"]), known(s["f"])) for s in self.seen]


def peaks(row, start, stop, rise=8.0, limit=40, gap=25e3):
    """Strongest separate signals in a sweep: [(Hz, dB, dB above the floor)]."""
    floor, hz = np.median(row), (stop - start) / len(row)
    gap, out = max(2, int(gap / hz)), []
    for i in np.argsort(-row):
        if row[i] < floor + rise or len(out) >= limit:
            break
        if all(abs(i - j) > gap for j, _, _ in out):
            out.append((int(i), float(row[i]), float(row[i] - floor)))
    return [(start + (i + 0.5) * hz, a, b) for i, a, b in out]
