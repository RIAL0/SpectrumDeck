"""Backups of the lists, favourites, settings, comments and history, each in one zip file."""
import glob
import json
import os
import shutil
import sqlite3
import tempfile
import time
import zipfile

from . import mac, record

MARK = "SpectrumDeck backup"
EVERY = {"Off": 0, "Every day": 86400, "Every week": 7 * 86400}
KEEP = {"5": 5, "10": 10, "All": 0}


def folder(settings):
    return settings.get("backup_to") or os.path.join(record.HOME, "Backups")


def drives():
    """[(name, path)] of the USB drives and cards that can be written to."""
    if mac.ON:
        return [(os.path.basename(p), p) for p in sorted(glob.glob("/Volumes/*")) if os.path.ismount(p) and not os.path.islink(p) and os.access(p, os.W_OK)]
    user = os.environ.get("USER") or os.path.basename(os.path.expanduser("~"))
    return [(os.path.basename(p), p) for d in (f"/media/{user}", f"/run/media/{user}") for p in sorted(glob.glob(d + "/*")) if os.path.ismount(p) and os.access(p, os.W_OK)]


def make(channels, settings, history, to, extra=(), auto=False):
    """Writes one backup and returns its path. extra: any of history, pictures and system. Comments are always in it."""
    os.makedirs(to, exist_ok=True)
    path = record.unique(os.path.join(to, f"{MARK} {record.stamp()}{' auto' if auto else ''}.zip"))
    size = os.path.getsize(history) if "history" in extra and os.path.exists(history) else 0
    if shutil.disk_usage(to).free < 3 * size + 50e6:
        raise OSError(28, "There is not enough room for a backup")
    with tempfile.TemporaryDirectory(dir=to, prefix=".making-") as tmp:
        part, db = os.path.join(tmp, "part.zip"), os.path.join(tmp, "history.db")
        with zipfile.ZipFile(part, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as z:
            z.writestr("settings.json", json.dumps(settings, indent=1))
            for p in sorted(glob.glob(os.path.join(channels, "*.csv"))):
                z.write(p, "channels/" + os.path.basename(p))
            if os.path.exists(history):
                old, new = sqlite3.connect(f"file:{history}?mode=ro", uri=True, timeout=10), sqlite3.connect(db)
                try:
                    if "history" in extra:
                        old.backup(new, pages=2000, sleep=0.01)
                    else:
                        new.execute("create table comments (tab text, key text, name text, text text, changed real, primary key (tab, key)) without rowid")
                        new.executemany("insert into comments values (?,?,?,?,?)", old.execute("select tab, key, name, text, changed from comments").fetchall())
                        new.commit()
                finally:
                    old.close()
                    new.close()
                z.write(db, "history.db")
            for kind, d, some in (("pictures", "Pictures", "*"), ("system", "Logs", "System *.csv")):
                if kind in extra:
                    for p in sorted(glob.glob(os.path.join(record.HOME, d, some))):
                        z.write(p, f"{d}/{os.path.basename(p)}", zipfile.ZIP_STORED if d == "Pictures" else None)
            z.comment = json.dumps({"what": MARK, "extra": sorted(extra), "auto": auto}).encode()
        os.replace(part, path)
    return path


def listing(to):
    """[(path, when, size, what is in it, was it made by itself)], the newest first."""
    out = []
    for p in glob.glob(os.path.join(glob.escape(to), MARK + "*.zip")):
        try:
            with zipfile.ZipFile(p) as z:
                about = json.loads(z.comment)
            words = ["Lists, favourites, comments, settings", *{"history": "history", "pictures": "pictures", "system": "system log"}.items()]
            out.append((p, os.path.getmtime(p), os.path.getsize(p), ", ".join([words[0]] + [w for k, w in words[1:] if k in about["extra"]]), about["auto"]))
        except (OSError, ValueError, KeyError, TypeError, zipfile.BadZipFile):
            pass
    return sorted(out, key=lambda v: -v[1])


def due(settings, now=None):
    every = settings.get("backup_every", 0)
    return bool(every) and (now or time.time()) - settings.get("backup_last", 0) >= every


def tidy(to, keep):
    """Of the ones made by themselves, only the newest stay. The ones you made are never removed."""
    gone = [v[0] for v in listing(to) if v[4]][keep:] if keep else []
    for p in gone:
        os.remove(p)
    return gone


def restore(path, channels, history):
    """Puts the lists back, and the comments and history through the open history. Returns the saved settings. Raises ValueError for another kind of file."""
    with zipfile.ZipFile(path) as z, tempfile.TemporaryDirectory() as tmp:
        try:
            if json.loads(z.comment)["what"] != MARK:
                raise ValueError
        except (ValueError, KeyError, TypeError):
            raise ValueError("That isn't a SpectrumDeck backup") from None
        names = z.namelist()
        settings = json.loads(z.read("settings.json"))
        lists = [n for n in names if n.startswith("channels/") and n.endswith(".csv") and n.count("/") == 1]
        for n in lists:
            with open(os.path.join(channels, os.path.basename(n)), "wb") as f:
                f.write(z.read(n))
        if "history.db" in names:
            db = os.path.join(tmp, "history.db")
            with open(db, "wb") as f:
                f.write(z.read("history.db"))
            history.take_back(db)
        for n in names:                                     # pictures and system logs that are gone. What is there stays as it is
            d, _, name = n.partition("/")
            if d in ("Pictures", "Logs") and name and "/" not in name and not os.path.exists(os.path.join(record.folder(d), name)):
                with open(os.path.join(record.folder(d), name), "wb") as f:
                    f.write(z.read(n))
    return settings
