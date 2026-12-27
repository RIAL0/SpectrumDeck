"""Watches the uConsole's battery, power chip and temperatures. It warns, and says when the radio should go off before the uConsole does."""
import errno
import glob
import os
import threading
import time

from . import mac, system

BATTERY = "/sys/class/power_supply/axp20x-battery"
CPU_WARN, CPU_STOP = 75, 82             # degrees C. The processor slows itself down from 80 and is off at 110
CHIP_WARN, CHIP_STOP = 60, 70           # the power chip on the main board
INSIDE = 0.1                            # ohms. The voltage drops this much for every ampere drawn, however full the battery is
REST_WARN, REST_USB = 3.6, 3.65         # volts the battery would have without a load: nearly empty, and too low for a second SDR
VOLT_WARN, VOLT_STOP = 3.3, 3.2         # what really arrives. The uConsole gives up at about 2.9
LOG = os.path.join(os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"), "spectrumdeck", "power.log")


def number(path):
    with open(path) as f:
        return float(f.read())


_heat = None


def heat():
    """(file with the processor's temperature, where to warn, where the radio goes off). A PC's processor is made to run hot and looks after
    itself: it is only mentioned at its own limit, and the radio stays on."""
    global _heat
    if mac.ON:
        return "", 95, None                     # macOS keeps it to itself
    if _heat is None:
        zones = {}
        for d in sorted(glob.glob("/sys/class/thermal/thermal_zone*")):
            zones.setdefault((system.lines(f"{d}/type") or [""])[0], f"{d}/temp")
        for d in sorted(glob.glob("/sys/class/hwmon/hwmon*")):
            if (system.lines(f"{d}/name") or [""])[0] in ("coretemp", "k10temp", "zenpower") and os.path.exists(f"{d}/temp1_input"):    # Intel, AMD
                try:
                    top = number(f"{d}/temp1_crit") / 1000
                except (OSError, ValueError):
                    top = 0
                _heat = f"{d}/temp1_input", top if 80 <= top <= 115 else 95, None
                break
        else:
            _heat = zones.get("cpu-thermal") or zones.get("x86_pkg_temp") or "/sys/class/thermal/thermal_zone0/temp", CPU_WARN, CPU_STOP
            if "cpu-thermal" not in zones and "x86_pkg_temp" in zones:
                _heat = _heat[0], 95, None
    return _heat


def read():
    """What can be read now. chip: True, False when the power chip doesn't answer, None when this computer has none."""
    r = {"cpu": None, "board": None, "volts": None, "amps": None, "percent": None, "charging": None, "chip": None}
    try:
        r["cpu"] = number(heat()[0]) / 1000
    except (OSError, ValueError):
        pass
    if mac.ON:
        r["percent"], r["charging"] = mac.battery()
    if not os.path.isdir(BATTERY):
        return r
    try:
        r["volts"], r["amps"] = number(f"{BATTERY}/voltage_now") / 1e6, number(f"{BATTERY}/current_now") / 1e6
        r["percent"] = number(f"{BATTERY}/capacity")
        with open(f"{BATTERY}/status") as f:
            r["charging"] = f.read().strip() != "Discharging"
        r["chip"] = True
    except (OSError, ValueError) as e:
        r["chip"] = False if getattr(e, "errno", None) in (errno.ENXIO, errno.EIO, errno.EREMOTEIO, errno.ETIMEDOUT) else None
    for d in glob.glob("/sys/bus/iio/devices/iio:device*"):
        try:
            r["board"] = (number(f"{d}/in_temp_raw") + number(f"{d}/in_temp_offset")) * number(f"{d}/in_temp_scale") / 1000
            break
        except (OSError, ValueError):
            pass
    return r


def judge(r, external, warn=VOLT_WARN):
    """(0 fine, 1 warn or 2 radio off; what to tell). external: an SDR on the USB socket is in use."""
    cpu, board, volts = r["cpu"] or 0, r["board"] or 0, r["volts"] or 9
    rest = volts + INSIDE * max(0, -(r["amps"] or 0))       # the percentage isn't used: it can be tens of percent off
    if r["chip"] is False:
        return 2, "The uConsole's main board has stopped answering. Save your work, shut down, and check that the compute module (CM4 or CM5) sits firmly in its connectors."
    hot, off = heat()[1:]
    if off and cpu >= off or board >= CHIP_STOP:
        return 2, f"Too hot (processor {cpu:.0f} °C, power chip {board:.0f} °C). Let it cool down before you switch the radio on again."
    if r["charging"] is False and volts <= VOLT_STOP:
        return 2, f"The battery is nearly empty ({volts:.2f} V). Plug in the charger."
    if cpu >= hot or board >= CHIP_WARN:
        if not r["board"]:
            return 1, f"Getting hot: processor {cpu:.0f} °C."
        return 1, f"Getting hot: processor {cpu:.0f} °C, power chip {board:.0f} °C."
    if r["charging"] is False and (volts <= warn or rest <= (REST_USB if external else REST_WARN)):
        return 1, f"The battery is low ({volts:.2f} V), whatever percentage it shows. Plug in the charger" + (", or unplug the USB SDR." if external else ".")
    return 0, ""


class Guard(threading.Thread):
    """Reads every 5 seconds, on its own thread because a chip that doesn't answer can take a while to say so."""

    def __init__(self, source):
        super().__init__(daemon=True, name="power")
        self.source = source                    # () -> (source key, is the radio on)
        self.warn = VOLT_WARN
        self.meter = system.Meter()             # it reads along
        self.level, self.text, self.bad, self.had_chip, self.halt = 0, "", 0, False, threading.Event()

    def take(self, r, key, on):
        self.had_chip |= r["chip"] is True
        if r["chip"] is False and not self.had_chip:
            r = dict(r, chip=None)              # it never answered, so this says nothing about now
        level, text = judge(r, on and key != "internal", self.warn)
        self.bad = self.bad + 1 if level == 2 else 0
        self.level, self.text = (min(level, 1) if level == 2 and self.bad < 2 else level), text      # one odd reading doesn't stop the radio

    def run(self):
        told = 0
        while not self.halt.is_set():
            r, (key, on) = read(), self.source()
            old = self.level
            self.take(r, key, on)
            self.meter.take(r, key.split(":")[0] if on else "off")
            if time.time() - told >= 30 or self.level != old:
                told = time.time()
                self.write(r, key, on)
            self.halt.wait(5)

    def write(self, r, key, on):
        """One line every 30 seconds, put on the disk at once, so there is something to read after a crash."""
        def f(v, form):
            return "-" if v is None else format(v, form)
        try:
            os.makedirs(os.path.dirname(LOG), exist_ok=True)
            if os.path.exists(LOG) and os.path.getsize(LOG) > 500000:
                os.replace(LOG, LOG + ".old")
            with open(LOG, "a") as out:
                out.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} cpu {f(r['cpu'], '.0f')} C, power chip {f(r['board'], '.0f')} C, "
                          f"{f(r['volts'], '.2f')} V, {f(r['amps'], '.2f')} A, {f(r['percent'], '.0f')} %, load {os.getloadavg()[0]:.1f}, "
                          f"{'no answer' if r['chip'] is False else 'no battery' if r['charging'] is None else 'charger' if r['charging'] else 'battery'}, "
                          f"{key.split(':')[0] if on else 'radio off'}{', ' + self.text if self.text else ''}\n")
                out.flush()
                os.fsync(out.fileno())
        except OSError:
            pass
