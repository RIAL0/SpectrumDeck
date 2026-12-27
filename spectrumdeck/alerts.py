"""Messages that pop up over the app, and a list of the ones there have been. Each kind can be switched off."""
import json
import os
import re
import threading
import time
from collections import deque

from . import history, hints, sats, space

KEEP = 500
#       key: (name, what it needs, choices as {words: value}, value to start with)
SWITCH = {"Off": 0, "On": 1}
KINDS = {
    "passes": ("A satellite that sends pictures", "Before it rises, when it will climb above 30°", {"Off": 0, "5 min": 5, "10 min": 10, "30 min": 30}, 10),
    "iss": ("The space station", "Before it rises, when it will climb above 10°. The line stays until it sets", {"Off": 0, "5 min": 5, "10 min": 10}, 10),
    "fav": ("A favourite becomes active", "Only while it is in the part of the band on screen, or while scanning", SWITCH, 0),
    "craft": ("A plane or ship you choose", "While the ADS-B or AIS tab is open", SWITCH, 0),
    "sun": ("A solar flare or magnetic storm", "Shortwave may go quiet. Needs internet", SWITCH, 1),
    "far": ("Good conditions for far away VHF", "From the weather at the nearest city. Needs internet", SWITCH, 0),
    "storm": ("Thunderstorms nearby", "Now or in the next hours, at the nearest city. Needs internet", SWITCH, 1),
}
STAY = {"10 s": 10, "30 s": 30, "2 min": 120, "Until I click": 0}
BATTERY = {"3.5 V": 3.5, "3.4 V": 3.4, "3.3 V": 3.3}
NAMES = {k: v[0] for k, v in KINDS.items()} | {"battery": "Battery and heat"}


class Log:
    """The alerts there have been, the newest last, in a small file on this computer."""

    def __init__(self, folder=None):
        self.path, self.rows = os.path.join(folder or history.FOLDER, "alerts.jsonl"), deque(maxlen=KEEP)
        try:
            with open(self.path, encoding="utf-8") as f:
                for line in f:
                    try:
                        t, kind, text = json.loads(line)
                        self.rows.append((float(t), str(kind), str(text)))
                    except (ValueError, TypeError):
                        pass
        except OSError:
            pass
        self.count = len(self.rows)

    def add(self, kind, text, t=None):
        self.rows.append((t or time.time(), kind, text))
        self.count += 1
        try:
            os.makedirs(os.path.dirname(self.path), mode=0o700, exist_ok=True)
            whole = self.count > 2 * KEEP               # shorten the file now and then
            with open(self.path + ".part" if whole else self.path, "w" if whole else "a", encoding="utf-8") as f:
                for r in self.rows if whole else [self.rows[-1]]:
                    f.write(json.dumps(r, ensure_ascii=False) + "\n")
            if whole:
                os.replace(self.path + ".part", self.path)
                self.count = len(self.rows)
        except OSError:
            pass

    def clear(self):
        self.rows.clear()
        self.count = 0
        try:
            os.remove(self.path)
        except OSError:
            pass


def names_in(text):
    """What you typed to look out for: QFA401, DEMO FERRY."""
    return [w for w in (re.sub(r"\s+", " ", x).strip().upper() for x in text.split(",")) if len(w) >= 3]


class Alerts:
    """Looks around every few seconds. look() gives the new messages: (kind, text, what a click opens)."""
    AGAIN = {"fav": 300, "craft": 1800, "sun": 6 * 3600, "far": 12 * 3600, "storm": 3 * 3600}       # seconds before the same thing is news again. A pass is news once
    SENDERS = {hints.METEOR3: "weather pictures", hints.METEOR4: "weather pictures", 57172: "pictures now and then"}

    def __init__(self, win, watch, log=None, find=sats.upcoming):
        self.win, self.watch, self.log, self.find = win, watch, log or Log(), find
        self.told, self.passes, self.until, self.busy, self.live = {}, [], 0, False, {}

    def value(self, key):
        v = (self.win.settings.get("alerts") or {}).get(key, KINDS[key][3])
        return v if v in KINDS[key][2].values() else KINDS[key][3]

    def put(self, key, value):
        self.win.settings.setdefault("alerts", {})[key] = value

    def news(self, key, what, t):
        """Whether to tell this now."""
        if t - self.told.get((key, what), -1e12) < self.AGAIN.get(key, 1e12):
            return False
        self.told[key, what] = t
        return True

    def look(self, now=None):
        t, out = now or time.time(), []
        for f in (self.passing, self.craft, self.sky):
            out += f(t)
        return out

    # ---- satellites ----
    def passing(self, t):
        lead, place = self.value("passes") * 60, self.win.sig.place()
        if not lead or not place:
            return []
        if t > self.until and not self.busy:
            self.busy, self.until = True, t + 1800          # sooner when it doesn't work out
            threading.Thread(target=self.work, args=(tuple(place[:2]), t), daemon=True, name="passes").start()
        out = []
        for v in self.passes:
            if v["high"] >= 30 and 0 < v["rise"] - t <= lead and self.news("passes", (v["id"], round(v["rise"] / 600)), t):
                out.append(("passes", f"{v['name']} rises at {time.strftime('%H:%M', time.localtime(v['rise']))} and climbs to {v['high']:.0f}°. It sends {self.SENDERS[v['id']]}", "passes"))
        return out

    def work(self, place, t):
        try:
            self.passes = self.find(list(self.SENDERS), place, low=30, hours=13)
            if self.passes:
                self.until = t + 6 * 3600
        except (RuntimeError, ValueError, OSError):
            pass                                            # the Satellites tab says what is wrong
        finally:
            self.busy = False

    # ---- planes and ships ----
    def craft(self, t):
        want = names_in(self.win.settings.get("look_out", ""))
        if not self.value("craft") or not want:
            return []
        out = []
        for tab, s in (("ADS-B", self.win.sig.adsb), ("AIS", self.win.sig.ais)):
            if not s.running:
                continue
            for v in s.items():
                known = {re.sub(r"\s+", " ", str(x)).strip().upper() for x in (v.get("id"), v.get("name"), v.get("call"), v.get("reg"), v.get("flight")) if x}
                hit = next((w for w in want if w in known), None)
                if hit and self.news("craft", hit, t):
                    out.append(("craft", f"{hit} is in reach, in the {tab} tab", tab))
        return out

    # ---- favourites: called with every spectrum ----
    def favourites(self, levels, threshold, tuned, t):
        """levels: {(Hz, name): dB above the noise}. Three looks in a row, so a click isn't news. It has to go quiet before it is news again."""
        out = []
        for (f, name), snr in levels.items():
            n, last = self.live.get(f, (0, 0))
            if snr < threshold - 3:
                self.live[f] = (0, last)
            elif snr >= threshold and n >= 0:
                n += 1
                if n >= 3:
                    if t - last >= self.AGAIN["fav"] and abs(f - tuned) > 1:
                        out.append(("fav", f"{name} is active on {f / 1e6:.4f} MHz", f))
                        last = t
                    n = -1
                self.live[f] = (n, last)
        return out

    # ---- the sun and the weather ----
    def place(self):
        p = self.win.sig.place()
        return space.nearest(p) if p else None

    def air_here(self, t=None):
        """The weather at the nearest city, or None when it isn't known or old."""
        w, here = self.watch, self.place()
        return w.air if w.air and here and w.place and w.place[0] == here[0] and (t or time.time()) - w.air["at"] < 3 * 3600 else None

    def sky(self, t):
        w, out = self.watch, []
        sun, far, storm = (self.value(k) for k in ("sun", "far", "storm"))
        here = self.place() if far or storm or self.win.pages.currentIndex() == 0 else None         # Main shows it for the channel
        if not sun and not here:
            return out
        if w.place is None or here is None or w.place[0] == here[0]:        # a page may be looking at another city
            w.want(here)
        if sun and w.sun:
            kp, now = w.sun.get("kp_now") or 0, w.sun.get("flare", "")
            if kp >= 5 and self.news("sun", "kp", t):
                out.append(("sun", f"Magnetic storm: Kp is {kp:.0f}. Shortwave over long distances may fade", "Propagation"))
            if space.flare(now) >= 1e-5 and self.news("sun", "flare", t):
                out.append(("sun", f"Solar flare, class {now}. Shortwave may be quiet on the day side for an hour or so", "Propagation"))
        if w.air and here and w.place and w.place[0] == here[0]:
            if storm and (w.air["storm"] or w.air["storm_soon"]) and self.news("storm", "storm", t):
                out.append(("storm", f"Thunderstorms {'now' if w.air['storm'] else 'expected'} near {here[0]}. Unplug antennas that are outside", "Weather"))
            if far and any(a.startswith("Far away VHF") for a, _ in space.verdict(w.air)[0]) and self.news("far", "far", t):
                out.append(("far", "Good conditions for far away VHF and UHF. Try the FM band and distant repeaters", "Weather"))
        return out
