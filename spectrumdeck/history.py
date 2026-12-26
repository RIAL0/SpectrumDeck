"""Everything SpectrumDeck has heard, kept between sessions in a small database on this computer.

Signals: one row for each thing heard (a network, an aircraft, a channel...), with when it was first and last heard and how often it
came back. Messages: every packet, transmission and decoded message, one row each. Pager messages are only a number and a length,
because that is all the app reads. The computer's own position is never written here."""
import json
import os
import queue
import re
import sqlite3
import threading
import time

from . import channels as ch

FOLDER = os.path.join(os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share"), "spectrumdeck-history")
AWAY = 600                                  # silent for this many seconds, then heard: it came back
EVERY = 5                                   # seconds between looks at the tabs
MOST_SIGNALS, MOST_MESSAGES = 100_000, 200_000      # the oldest go first
TIMES = {"Time", "Date", "First seen", "Last seen", "First heard", "Last heard", "Heard", "Pause before"}        # kept as real dates instead


def day(t):
    return time.strftime("%Y-%m-%d", time.localtime(t))


def date(t):
    return time.strftime("%d %b %Y %H:%M" if day(t)[:4] != day(time.time())[:4] else "%d %b %H:%M", time.localtime(t))


def number(text):
    """(-62.0, 'dBm') from '-62 dBm'."""
    m = re.match(r"\s*(-?\d+(?:\.\d+)?)\s*(\D*)$", str(text or ""))
    return (float(m[1]), m[2].strip()) if m else (None, "")


def info(columns, row):
    return {c: str(v) for c, v in zip(columns, row) if c not in TIMES and v not in ("", None)}


# ---------------------------------------------------------------- what each tab has heard
def packet(tab, row):
    """(key, name, MHz, best) of the sender of one packet, or None when it doesn't say who sent it."""
    if tab == "ATC":
        return row[2], row[1], row[2], row[4]
    if tab == "Sub-GHz":
        return ("|".join((row[1], row[3], row[4])) if row[3] else f"{row[1]}|{float(row[2] or 0):.2f}"), f"{row[1]} {row[3]}".strip(), row[2], row[7]
    if tab == "LoRa":
        return None if row[2] in ("", "?") else (row[2], row[2], "", row[7])
    return row[2], row[2], "", ""           # APRS


def kind_words(tab, name, details):
    """What sort of signal it is, in a few words."""
    if tab == "Main":
        return {"WFM": "FM radio", "FM": "Voice, FM", "NFM": "Voice, FM", "AM": "Voice, AM", "USB": "Voice, SSB", "LSB": "Voice, SSB", "DSB": "Voice, DSB", "CW": "Morse"}.get(details.get("Mode"), "Radio")
    if tab == "Finder":
        return details.get("Kind") or "Data"
    return {"Wi-Fi": "Wi-Fi network", "Wi-Fi monitor": "Wi-Fi device", "BT": "Bluetooth device", "ADS-B": "Aircraft", "ACARS": "Aircraft messages", "AIS": "Ship", "ATC": "Voice, AM",
            "GPS": "Navigation satellite", "Sub-GHz": "Sensor or remote", "Band sweep": "Unknown", "APRS": "APRS packets", "LoRa": "LoRa mesh", "Satellites": "Satellite", "Int.Rdo": "Internet"}.get(tab, "")


def band_words(tab, mhz):
    """The band it was heard in."""
    fixed = {"Wi-Fi monitor": "Wi-Fi", "BT": "Bluetooth", "ADS-B": "1090 MHz", "ACARS": "Airband", "AIS": "Marine", "GPS": "L band", "APRS": "2 m", "LoRa": "LoRa 915", "Int.Rdo": "Internet"}
    if tab in fixed:
        return fixed[tab]
    f = number(mhz)[0]
    if not f:
        return ""
    if tab == "Wi-Fi":
        return "2.4 GHz" if f < 3000 else "5 GHz" if f < 5925 else "6 GHz"
    band = ch.pick_of(f * 1e6)
    return band[1] if band else next(w for top, w in ((0.3, "Long wave"), (3, "Medium wave"), (30, "HF"), (300, "VHF"), (3000, "UHF"), (1e9, "SHF")) if f < top)


def finder_key(key):
    """One aircraft is one signal, whatever it says. The Finder itself gives every message a row."""
    if len(key) == 5:                       # (ACARS or VDL2, tail, flight, label, text)
        return "aircraft|" + (str(key[1]) or str(key[2]))
    return "|".join(str(k) for k in key)


def sweep_key(f):
    return f"{round(f / 1e5) / 10:.1f}" if 87.5e6 <= f <= 108e6 else f"{round(f / 25e3) * 0.025:.3f}"


LISTS = {"Wi-Fi": (6, 0, 2, 4), "Wi-Fi monitor": (6, 1, 4, 2), "BT": (5, 0, None, 3), "ADS-B": (5, 0, None, 13), "AIS": (1, 0, None, None)}
#       where each table has its key, name, MHz and signal strength


def key_of(tab, source, key):
    """The history's key for a row picked in a tab, or None."""
    if tab in ("Wi-Fi", "BT", "ADS-B", "AIS", "Wi-Fi monitor"):
        return str(key[1] if tab == "Wi-Fi" else key)
    if tab in ("Finder", "ACARS"):
        return finder_key(key)
    if tab in ("ATC", "Sub-GHz", "LoRa", "APRS"):
        row = dict(zip(source.keys(), source.rows())).get(key)
        who = packet(tab, row) if row else None
        return who and who[0]
    return None


def comment_key(tab, key):
    """Where a comment is kept. Tabs that hear the same thing share it."""
    return ("ACARS" if key.startswith("aircraft|") else "Wi-Fi" if tab == "Wi-Fi monitor" else tab), key


def signals_in(tab, s):
    """[(key, name, MHz, first, last, best text, details)] of a tab that keeps a list."""
    if tab in LISTS:
        k, n, f, b = LISTS[tab]
        got = {"Wi-Fi": lambda: {v["bssid"]: v for v in s.networks()}, "BT": lambda: {v["addr"]: v for v in s.devices()},
               "Wi-Fi monitor": lambda: {v["addr"]: v for v in s.entries() if v["sig"] is not None}}.get(tab, lambda: {v["id"]: v for v in s.items()})()
        for row in s.rows():
            v = got.get(row[k])
            if v:
                yield str(row[k]), row[n], row[f] if f is not None else "", v["first"], v["t"], row[b] if b is not None else "", info(s.columns, row)
    elif tab in ("Finder", "ACARS"):
        with s.lock:
            seen = list(s.seen.items())
        for key, v in seen:
            pairs = {k: str(x) for k, x in v["pairs"] if x not in ("", None) and not re.match(r"\d\d:\d\d", k)}       # times: single pager messages
            yield (finder_key(key), v["who"] or v["kind"], f"{v['f'] / 1e6:.4f}" if v["f"] else "", v["at"], v["at"],
                   f"{v['level']:.0f} dB" if v["level"] is not None else "", {"Kind": v["kind"], **pairs})
    elif tab == "GPS" and s.running:
        with s.lock:
            sats = [v for v in s.satellites() if v["db"]]
        for v in sats:
            t = time.time()
            yield f"{v['system']} {v['n']}", f"{v['system']} {v['n']}", "", t, t, f"{v['db']} dB", {}
    elif tab == "Band sweep":
        for v, row in zip(s.seen, s.rows()):
            if v["count"] >= 3:                                         # a single blip is as likely to be noise
                yield sweep_key(v["f"]), f"{sweep_key(v['f'])} MHz", f"{v['f'] / 1e6:.3f}", v["first"], v["last"], row[2], info(s.columns, row)


# ---------------------------------------------------------------- the database
class History:
    def __init__(self, folder=None, on=True):
        self.path = os.path.join(folder or FOLDER, "history.db")
        self.on, self.note, self.sent, self.since = on, "", {}, 0
        self.q, self.db = queue.Queue(), None
        self.comments = {(t, k): c for t, k, c in self.read("select tab, key, text from comments")}
        self.thread = threading.Thread(target=self.write, daemon=True, name="history")
        self.thread.start()

    @staticmethod
    def open(path):
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        db = sqlite3.connect(path, timeout=10)
        os.chmod(path, 0o600)
        db.executescript("""pragma journal_mode=wal; pragma synchronous=normal;
            create table if not exists signals (tab text, key text, name text, mhz text, first real, last real, visits int, days int,
                best real, unit text, details text, prev real, primary key (tab, key)) without rowid;
            create index if not exists by_last on signals (last);
            create table if not exists messages (t real, tab text, name text, details text);
            create index if not exists by_t on messages (t);
            create index if not exists by_tab on messages (tab, t);
            create table if not exists comments (tab text, key text, name text, text text, changed real, primary key (tab, key)) without rowid;""")
        if "prev" not in [r[1] for r in db.execute("pragma table_info(signals)")]:        # made by version 2.2 or older
            db.execute("alter table signals add column prev real")
            db.commit()
        return db

    # ---- writing, on its own thread, so a slow SSD never holds up the screen ----
    def write(self):
        db = None
        while True:
            job = self.q.get()
            try:
                if job is None:
                    break
                db = db or self.open(self.path)
                job(db)
                db.commit()
                self.note = ""
            except (sqlite3.Error, OSError) as e:
                self.note = f"The history can't be saved: {e}"
                if db:
                    try:
                        db.rollback()
                    except sqlite3.Error:
                        db = None
            finally:
                self.q.task_done()
        if db:
            db.close()

    def save(self, signals, messages):
        def job(db):
            for tab, key, name, mhz, first, last, best, details in signals:
                top, unit = number(best)
                old = db.execute("select first, last, visits, days, best, details, name, prev from signals where tab=? and key=?", (tab, key)).fetchone()
                before = None                                   # when the visit before this one ended
                if old:
                    before = old[1] if last - old[1] > AWAY else old[7]
                    visits, days = old[2] + (last - old[1] > AWAY), old[3] + (day(last) > day(old[1]))
                    details = {**json.loads(old[5]), **details}
                    top = max((x for x in (top, old[4]) if x is not None), default=None)
                    first, last, name = min(first, old[0]), max(last, old[1]), name or old[6]
                else:
                    visits = days = 1
                db.execute("insert or replace into signals values (?,?,?,?,?,?,?,?,?,?,?,?)", (
                    tab, key, str(name), str(mhz), first, last, visits, days, top, unit, json.dumps(details, ensure_ascii=False), before))
            db.executemany("insert into messages values (?,?,?,?)", ((t, tab, str(n), json.dumps(d, ensure_ascii=False)) for t, tab, n, d in messages))
        if signals or messages:
            self.q.put(job)

    def comment(self, tab, key):
        return self.comments.get(comment_key(tab, key), "") if key else ""

    def set_comment(self, tab, key, name, text):
        """Keep, replace or (when empty) remove your comment on a signal. It is kept even when the history is off or cleared.
        Returns False when it could not be saved."""
        at, text = comment_key(tab, key), text.strip()

        def job(db):
            if text:
                db.execute("insert or replace into comments values (?,?,?,?,?)", (*at, str(name), text, time.time()))
            else:
                db.execute("delete from comments where tab=? and key=?", at)
        self.q.put(job)
        self.q.join()
        if self.note:
            return False
        self.comments.pop(at, None)
        if text:
            self.comments[at] = text
        return True

    def tidy(self):
        def job(db):
            db.execute("delete from signals where last < (select last from signals order by last desc limit 1 offset ?)", (MOST_SIGNALS,))
            db.execute("delete from messages where t < (select t from messages order by t desc limit 1 offset ?)", (MOST_MESSAGES,))
        self.q.put(job)

    def clear(self):
        def job(db):
            db.execute("delete from signals")
            db.execute("delete from messages")
            db.commit()
            db.execute("vacuum")
            db.execute("pragma wal_checkpoint(truncate)")
        self.since = time.time()
        self.sent.clear()
        self.q.put(job)
        self.q.join()

    def close(self):
        self.q.put(None)
        self.thread.join(5)
        if self.db:
            self.db.close()
            self.db = None

    # ---- collecting ----
    def take(self, sources, heard=(), all_of_it=False):
        """sources: {tab: source}. heard: [(Hz, channel name, first, last, best dB, details)] from the Main tab."""
        signals, messages, now = [], [], time.time()

        def add(tab, key, name, mhz, first, last, best, details):
            was = self.sent.get((tab, key), 0)
            if self.on and last > max(was, self.since) and (all_of_it or not was or last - was >= 2 * EVERY):
                self.sent[tab, key] = last
                signals.append((tab, key, name, mhz, max(first, self.since), last, best, details))
        for tab, s in sources.items():
            fresh = getattr(s, "fresh", None)
            while fresh:
                t, row = fresh.popleft()
                if not self.on or t < self.since:
                    continue
                if tab in ("Finder", "ACARS"):
                    kind, f, who, text = row
                    messages.append((t, tab, who or kind, {"Kind": kind, "MHz": f"{f / 1e6:.4f}" if f else "", "Message": text}))
                    continue
                d, who = info(s.columns, row), packet(tab, row)
                messages.append((t, tab, who[1] if who else "", d))
                if who:
                    self.sent[tab, who[0]] = t
                    signals.append((tab, who[0], who[1], who[2], t, t, who[3], d))
            if self.on:
                for item in signals_in(tab, s):
                    add(tab, *item)
        for f, name, first, last, best, details in heard:
            add("Main", f"{f / 1e6:.4f}", name or f"{f / 1e6:.4f} MHz", f"{f / 1e6:.4f}", first, last, f"{best:.0f} dB", details)
        if len(self.sent) > 20000:
            self.sent = {k: t for k, t in self.sent.items() if now - t < 3600}
        self.save(signals, messages)

    # ---- reading, from the screen's thread ----
    def read(self, sql, args=()):
        try:
            if self.db is None:
                if not os.path.exists(self.path):
                    return []
                self.db = sqlite3.connect(self.path, timeout=0.2)
            return self.db.execute(sql, args).fetchall()
        except sqlite3.Error:
            return []

    def last_ones(self, tab, most):
        """[(time, {column: text})] of a tab's last messages, the newest first."""
        return [(t, json.loads(d)) for t, d in self.read("select t, details from messages where tab=? order by t desc, rowid desc limit ?", (tab, most))]

    def known(self, tab, key):
        """(first, last, visits, days) or None."""
        return next(iter(self.read("select first, last, visits, days from signals where tab=? and key=?", (tab, key))), None) if key else None

    def pairs(self, tab, key):
        k = self.known(tab, key)
        if not k:
            return []
        # Not saved yet since the app started: then the last time it was heard belongs to the visit before
        before = k[1] if (tab, key) not in self.sent and time.time() - k[1] > AWAY else self.before(tab, key)
        return [("First heard ever", date(k[0])), *([("Previous visit", date(before))] if before else []), ("Detected", f"{k[2]:,} times, on {k[3]:,} day{'s' * (k[3] > 1)}" if k[2] > 1 else "for the first time")]

    def before(self, tab, key):
        """When it was last heard on its visit before this one, or None. An older history has no such column until something is saved."""
        return next(iter(self.read("select prev from signals where tab=? and key=?", (tab, key))), (None,))[0]

    def where(self, tab, text, also="details", at="last", since=0, until=0):
        """at: the column that says when. since and until: seconds since 1970, or 0."""
        sql, args = [], []
        for way, x in ((">=", since), ("<", until)):
            if x:
                sql.append(f"{at} {way} ?")
                args.append(x)
        if tab:
            sql.append("tab = ?")
            args.append(tab)
        for word in text.split():
            sql.append("(name like ? escape '!' or details like ? escape '!' or tab like ? escape '!' or " + also + " like ? escape '!')")
            args += ["%" + re.sub(r"([%_!])", r"!\1", word) + "%"] * 4
        return " where " + " and ".join(sql) if sql else "", args

    def signals(self, tab="", text="", most=-1, keys=False, since=0, until=0, least=None, noted=False):
        """keys: also (tab, key, name) of every row, as a second list. least: only what reached this many dB above the noise. noted: only with a comment."""
        w, a = self.where(tab, text, "comment", "last", since, until)
        for more, x in (("unit = 'dB' and best >= ?", least), ("comment <> ''", None)):
            if x is not None or noted and more.startswith("comment"):
                w += (" and " if w else " where ") + more
                a += [x] if x is not None else []
        got = self.read(f"""select tab, key, name, mhz, first, last, visits, days, best, unit, details, comment from (select s.*, coalesce(c.text, '') as comment
            from signals s left join comments c on c.key = s.key and c.tab = case when s.key like 'aircraft|%' then 'ACARS'
            when s.tab = 'Wi-Fi monitor' then 'Wi-Fi' else s.tab end){w} order by last desc limit ?""", (*a, most))
        rows = [(t, n, kind_words(t, n, json.loads(j)), f, band_words(t, f), date(x), date(y), v, d, f"{b:.0f} {u}".strip() if b is not None else "", c, self.words(j))
                for t, _, n, f, x, y, v, d, b, u, j, c in got]
        return (rows, [r[:3] for r in got]) if keys else rows

    def commented(self, tab="", text="", most=-1, keys=False, since=0, until=0, **_):
        w, a = self.where(tab, text, "details", "changed", since, until)
        got = self.read(f"select tab, key, name, details, changed from (select tab, key, name, text as details, changed from comments){w} order by changed desc limit ?", (*a, most))
        rows = [(t, n, c, date(x)) for t, _, n, c, x in got]
        return (rows, [r[:3] for r in got]) if keys else rows

    def messages(self, tab="", text="", most=-1, keys=False, since=0, until=0, **_):
        w, a = self.where(tab, text, "details", "t", since, until)
        rows = [(time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t)), b, n, self.words(j))
                for t, b, n, j in self.read(f"select t, tab, name, details from messages{w} order by t desc limit ?", (*a, most))]
        return (rows, []) if keys else rows

    def hours(self, tab, since):
        """{hour since 1970: how much was heard in it}, for the bars of the logbook."""
        out = {}
        for sql in ("select cast(t / 3600 as int), count(*) from messages where t >= ?{} group by 1", "select cast(last / 3600 as int), count(*) from signals where last >= ?{} group by 1"):
            for h, n in self.read(sql.format(" and tab = ?" if tab else ""), (since, *([tab] if tab else []))):
                out[h] = out.get(h, 0) + n
        return out

    def take_back(self, path):
        """Put the comments of a backup back, and its signals and messages when it has them. Raises OSError when that fails."""
        def job(db):
            old = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            try:
                have = {r[0] for r in old.execute("select name from sqlite_master where type = 'table'")}
                for name, columns in (("comments", "tab, key, name, text, changed"), ("signals", "tab, key, name, mhz, first, last, visits, days, best, unit, details, prev"), ("messages", "t, tab, name, details")):
                    if name in have:
                        db.execute(f"delete from {name}")
                        db.executemany(f"insert into {name} ({columns}) values ({', '.join('?' * (columns.count(',') + 1))})", old.execute(f"select {columns} from {name}"))
            finally:
                old.close()
        self.q.put(job)
        self.q.join()
        if self.note:
            raise OSError(5, self.note)
        self.sent.clear()
        self.comments = {(t, k): c for t, k, c in self.read("select tab, key, text from comments")}

    @staticmethod
    def words(j):
        return ", ".join(f"{k}: {v}" for k, v in json.loads(j).items() if v)

    def count(self):
        return tuple((self.read(f"select count(*) from {t}") or [(0,)])[0][0] for t in ("signals", "messages"))

    def size(self):
        return sum(os.path.getsize(self.path + x) for x in ("", "-wal") if os.path.exists(self.path + x))


SIGNALS = ("Tab", "Name", "Type", "MHz", "Band", "First heard", "Last heard", "Times", "Days", "Best signal", "Comment", "Details")
COMMENTS = ("Tab", "Name", "Comment", "Changed")
MESSAGES = ("Time", "Tab", "From", "Message")
