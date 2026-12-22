"""Offline maps: fetches one area of the open Protomaps world map (OpenStreetMap data) and reads its vector tiles.

The world map is a single file that can be read in parts. Only the tiles for the chosen area are fetched, once, when the
user asks. Each area is kept in its own small SQLite file. Standard library and NumPy only.
"""
import gzip
import json
import math
import os
import re
import sqlite3
import time
import urllib.error
import urllib.request
from collections import namedtuple

import numpy as np

FOLDER = os.path.join(os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share"), "spectrumdeck-maps")
BUILDS = "https://build.protomaps.com/{}.pmtiles"           # one a day, each kept for about a week
CREDIT = "© OpenStreetMap, Protomaps"
AREAS = [("Town: 30 km around, all streets", 30, 14), ("Region: 150 km around, main roads", 150, 11),
         ("State: 500 km around, highways", 500, 9), ("Country: 2500 km around, outlines", 2500, 7), ("World, outlines", None, 5)]
MAX_TILES = 40000
Plan = namedtuple("Plan", "url parts bytes maxzoom bounds")     # parts: [(offset, length, [(z, x, y)])]


class Cancelled(Exception):
    pass


# ---------------------------------------------------------------- geometry
def world(lat, lon):
    """Web Mercator position, 0 to 1 each way from the top left of the world."""
    s = math.sin(math.radians(max(-85.05, min(85.05, lat))))
    return (lon + 180) / 360, 0.5 - math.log((1 + s) / (1 - s)) / (4 * math.pi)


def latlon(x, y):
    return math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * y)))), x * 360 - 180


def distance(a, b):
    """(km, bearing in degrees) from a to b, each (lat, lon)."""
    la, lb, d = math.radians(a[0]), math.radians(b[0]), math.radians(b[1] - a[1])
    h = math.sin((lb - la) / 2) ** 2 + math.cos(la) * math.cos(lb) * math.sin(d / 2) ** 2
    turn = math.atan2(math.sin(d) * math.cos(lb), math.cos(la) * math.sin(lb) - math.sin(la) * math.cos(lb) * math.cos(d))
    return 12742 * math.asin(min(1, math.sqrt(h))), math.degrees(turn) % 360


def compass(deg):
    return ("N", "NE", "E", "SE", "S", "SW", "W", "NW")[round(deg / 45) % 8]


def bounds(lat, lon, km):
    """(west, south, east, north) of a square that reaches km each way."""
    dy = km / 111.2
    dx = min(179.9, dy / max(0.05, math.cos(math.radians(lat))))
    return max(-180, lon - dx), max(-85, lat - dy), min(180, lon + dx), min(85, lat + dy)


def tiles_in(box, maxzoom):
    out = []
    for z in range(maxzoom + 1):
        n = 1 << z
        (x0, y0), (x1, y1) = world(box[3], box[0]), world(box[1], box[2])
        xs = range(max(0, int(x0 * n)), min(n - 1, int(x1 * n)) + 1)
        ys = range(max(0, int(y0 * n)), min(n - 1, int(y1 * n)) + 1)
        if len(out) + len(xs) * len(ys) > MAX_TILES:
            raise ValueError("that area is too large for this much detail")
        out += [(z, x, y) for x in xs for y in ys]
    return out


# ---------------------------------------------------------------- the PMTiles world file
def varints(b):
    """Every varint in a run of bytes, as uint64."""
    a = np.frombuffer(b, np.uint8)
    if not len(a):
        return np.zeros(0, np.uint64)
    ends = np.flatnonzero(a < 128)
    a = a[:ends[-1] + 1]
    starts = np.r_[0, ends[:-1] + 1]
    pos = np.arange(len(a)) - np.repeat(starts, ends - starts + 1)
    return np.add.reduceat((a & 127).astype(np.uint64) << (7 * pos).astype(np.uint64), starts)


def directory(raw):
    """(ids, runs, lengths, offsets) from one PMTiles directory."""
    v = varints(gzip.decompress(raw)).astype(np.int64)
    n = int(v[0])
    ids, runs, lengths, off = np.cumsum(v[1:n + 1]), v[n + 1:2 * n + 1], v[2 * n + 1:3 * n + 1], v[3 * n + 1:4 * n + 1].copy()
    for k in np.flatnonzero(off == 0):          # stored as offset + 1; zero means straight after the entry before
        off[k] = off[k - 1] + lengths[k - 1]
    return ids, runs, lengths, off - 1


def tile_id(z, x, y):
    """Position of a tile along the Hilbert curve the world file is sorted by."""
    out, s = ((1 << 2 * z) - 1) // 3, 1 << z >> 1
    while s:
        rx, ry = int(x & s > 0), int(y & s > 0)
        out += s * s * (3 * rx ^ ry)
        if not ry:
            if rx:
                x, y = s - 1 - (x & s - 1), s - 1 - (y & s - 1)
            x, y = y, x
        s >>= 1
    return out


def read(url, start, size, tries=3):
    req = urllib.request.Request(url, headers={"Range": f"bytes={start}-{start + size - 1}", "User-Agent": "SpectrumDeck"})
    for k in range(tries):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                if r.status != 206:
                    raise OSError("the map server sent something unexpected")
                data = r.read()
            if len(data) == size:
                return data
        except urllib.error.HTTPError:
            raise
        except OSError:
            if k == tries - 1:
                raise
        time.sleep(1 + k)
    raise OSError("the map server stopped part way")


def newest():
    """(address, header) of the latest world file."""
    for back in range(9):
        url = BUILDS.format(time.strftime("%Y%m%d", time.gmtime(time.time() - 86400 * back)))
        try:
            head = read(url, 0, 127)
        except urllib.error.HTTPError as e:
            if e.code in (403, 404, 416):
                continue
            raise
        if head[:8] == b"PMTiles\x03" and head[97] == 2 and head[98] == 2:
            return url, head
    raise OSError("no world map was found on the server")


def plan(box, maxzoom, tell=lambda t: None, halted=lambda: False):
    """Work out which parts of the world file an area needs, and so exactly how big the download is."""
    tell("Looking for the newest map")
    url, head = newest()
    f = [int.from_bytes(head[8 + 8 * k:16 + 8 * k], "little") for k in range(8)]
    leaf_at, data_at = f[4], f[6]
    want = sorted((tile_id(*t), t) for t in tiles_in(box, maxzoom))
    found = {}

    def look(raw, wanted, depth=0):
        ids, runs, lengths, offs = directory(raw)
        k = np.searchsorted(ids, np.array([w[0] for w in wanted]), "right") - 1
        below = {}
        for e, w in zip(k.tolist(), wanted):
            if e < 0:
                continue
            if runs[e] == 0:
                below.setdefault(e, []).append(w)
            elif w[0] < ids[e] + runs[e]:
                found.setdefault((int(offs[e]), int(lengths[e])), []).append(w[1])
        for n, (e, some) in enumerate(below.items()):
            if halted():
                raise Cancelled
            tell(f"Measuring the download, {n + 1} of {len(below)}")
            if depth < 3:
                look(read(url, leaf_at + int(offs[e]), int(lengths[e])), some, depth + 1)
    look(read(url, f[0], f[1]), want)
    if not found:
        raise OSError("the map has nothing for that area")
    parts = [(data_at + o, n, t) for (o, n), t in sorted(found.items())]
    return Plan(url, parts, sum(p[1] for p in parts), maxzoom, box)


def fetch(p, name, area, tell=lambda done: None, halted=lambda: False, folder=None):
    """Download a plan into a new map file. Neighbouring tiles are read together to keep the number of requests low."""
    folder = folder or FOLDER
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, re.sub(r"[^\w .+-]+", "-", name).strip(" .-")[:60] + ".map")
    part = path + ".part"
    if os.path.exists(part):
        os.remove(part)
    db = sqlite3.connect(part)
    try:
        db.execute("create table tiles (z integer, x integer, y integer, data blob, primary key (z, x, y)) without rowid")
        db.execute("create table info (k text primary key, v text)")
        groups = []
        for q in p.parts:
            g = groups[-1] if groups else None
            if g and q[0] - g["end"] < 32768 and q[0] + q[1] - g["start"] < 4 << 20:
                g["parts"].append(q)
                g["end"] = max(g["end"], q[0] + q[1])
            else:
                groups.append({"start": q[0], "end": q[0] + q[1], "parts": [q]})
        done = 0
        for g in groups:
            if halted():
                raise Cancelled
            raw = read(p.url, g["start"], g["end"] - g["start"])
            for at, n, tiles in g["parts"]:
                body = raw[at - g["start"]:at - g["start"] + n]
                db.executemany("insert or replace into tiles values (?, ?, ?, ?)", [(*t, body) for t in tiles])
                done += n
            tell(done)
        db.executemany("insert into info values (?, ?)", [
            ("name", name), ("area", area), ("maxzoom", str(p.maxzoom)), ("bounds", json.dumps(p.bounds)),
            ("made", time.strftime("%Y-%m-%d")), ("source", p.url), ("credit", CREDIT)])
        db.commit()
        db.close()
        os.replace(part, path)
    except BaseException:
        db.close()
        if os.path.exists(part):
            os.remove(part)
        raise
    return path


def saved(folder=None):
    """[{path, name, area, maxzoom, bounds, made, size}] of the maps on this computer, most detailed first."""
    folder, out = folder or FOLDER, []
    for f in sorted(os.listdir(folder)) if os.path.isdir(folder) else []:
        if not f.endswith(".map"):
            continue
        path = os.path.join(folder, f)
        try:
            db = sqlite3.connect(f"file:{urllib.request.pathname2url(path)}?mode=ro", uri=True)
            try:
                i = dict(db.execute("select k, v from info"))
            finally:
                db.close()
            out.append(dict(path=path, name=i["name"], area=i["area"], maxzoom=int(i["maxzoom"]), bounds=json.loads(i["bounds"]),
                            made=i["made"], size=os.path.getsize(path)))
        except (sqlite3.Error, KeyError, ValueError):
            continue
    return sorted(out, key=lambda m: -m["maxzoom"])


class Store:
    """Finds the best tile the saved maps have for a place. Use it from one thread."""

    def __init__(self, folder=None):
        self.dbs = []
        for m in saved(folder):
            self.dbs.append((m["maxzoom"], sqlite3.connect(f"file:{urllib.request.pathname2url(m['path'])}?mode=ro", uri=True)))
        self.top = max((z for z, _ in self.dbs), default=-1)

    def find(self, z, x, y):
        """(z, x, y, bytes) of the tile itself, or of the nearest larger tile that covers it, or None."""
        for up in range(max(0, z - self.top), z + 1):
            t = z - up, x >> up, y >> up
            for top, db in self.dbs:
                if top >= t[0]:
                    r = db.execute("select data from tiles where z = ? and x = ? and y = ?", t).fetchone()
                    if r:
                        return (*t, r[0])
        return None

    def close(self):
        for _, db in self.dbs:
            db.close()


# ---------------------------------------------------------------- vector tiles
def fields(b):
    """(number, value) of each field of a protocol buffer message; value is an int or bytes."""
    i, n = 0, len(b)

    def number():
        nonlocal i
        v = s = 0
        while True:
            c = b[i]
            i += 1
            v |= (c & 127) << s
            if c < 128:
                return v
            s += 7
    while i < n:
        k = number()
        t = k & 7
        if t == 0:
            yield k >> 3, number()
        elif t == 2:
            size = number()
            yield k >> 3, b[i:i + size]
            i += size
        elif t in (1, 5):
            size = 8 if t == 1 else 4
            yield k >> 3, b[i:i + size]
            i += size
        else:
            raise ValueError("damaged map tile")


def _value(b):
    for k, v in fields(b):
        if k == 1:
            return v.decode("utf-8", "replace")
        if k in (4, 5):
            return v
        if k == 6:
            return v >> 1 ^ -(v & 1)
        if k == 7:
            return bool(v)
        return float(np.frombuffer(v, "<f4" if k == 2 else "<f8")[0])
    return None


def shapes(b):
    """Point lists (N x 2 arrays) of one feature's geometry."""
    v = varints(b).astype(np.int64)
    at, starts, take, count, i = [], [], [], 0, 0
    while i < len(v):
        cmd, n = int(v[i]) & 7, int(v[i]) >> 3
        i += 1
        if cmd == 7:
            continue
        if cmd == 1:
            starts.append(count)
        take.append((i, i + 2 * n))
        count += n
        i += 2 * n
    if not count:
        return []
    raw = np.concatenate([v[a:z] for a, z in take])
    at = np.cumsum((raw >> 1 ^ -(raw & 1)).reshape(-1, 2), axis=0)
    return np.split(at, starts[1:])


def layers(raw, wanted):
    """{layer: (extent, [(attributes, kind of shape, geometry bytes)])} of a compressed vector tile."""
    out = {}
    for k, layer in fields(gzip.decompress(raw)):
        if k != 3:
            continue
        name, feats, keys, values, extent = "", [], [], [], 4096
        for n, v in fields(layer):
            if n == 1:
                name = v.decode()
                if name not in wanted:
                    break
            elif n == 2:
                feats.append(v)
            elif n == 3:
                keys.append(v.decode())
            elif n == 4:
                values.append(v)
            elif n == 5:
                extent = v
        if name not in wanted:
            continue
        known, rows = {}, []
        for f in feats:
            tags, shape, geo = b"", 0, b""
            for n, v in fields(f):
                if n == 2:
                    tags = v
                elif n == 3:
                    shape = v
                elif n == 4:
                    geo = v
            t = varints(tags).tolist()
            a = {}
            for i in range(0, len(t) - 1, 2):
                if t[i + 1] not in known:
                    known[t[i + 1]] = _value(values[t[i + 1]])
                a[keys[t[i]]] = known[t[i + 1]]
            rows.append((a, shape, geo))
        out[name] = (extent, rows)
    return out
