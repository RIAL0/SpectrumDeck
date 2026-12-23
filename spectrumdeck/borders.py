"""Which country a place is in, without internet.

The borders in borders.json.gz are from Natural Earth (naturalearthdata.com, public domain), simplified to about 1 km. They show who
runs a place, as far as Natural Earth knows, and are only used to pick a flag."""
import functools
import gzip
import json
import os

import numpy as np

NEAR = 0.6              # degrees from the coast that still count: small islands and piers are not on the map


@functools.lru_cache(1)
def edges():
    """[(country code, west, south, east, north, size, x, y)] of every piece of land."""
    with gzip.open(os.path.join(os.path.dirname(__file__), "borders.json.gz")) as f:
        lands = json.load(f)
    out = []
    for code, pieces in lands.items():
        for p in pieces:
            x, y = np.array(p[0::2]) / 100, np.array(p[1::2]) / 100
            size = abs(np.sum(x[:-1] * y[1:] - x[1:] * y[:-1])) / 2
            out.append((code, x.min(), y.min(), x.max(), y.max(), size, x, y))
    return out


@functools.lru_cache(20000)
def country(lat, lon):
    """The country code of a place, such as AU. Blank at sea."""
    inside, near = [], []
    for code, west, south, east, north, size, x, y in edges():
        if not (west - NEAR <= lon <= east + NEAR and south - NEAR <= lat <= north + NEAR):
            continue
        x1, y1, x2, y2 = x[:-1], y[:-1], x[1:], y[1:]
        cut = (y1 > lat) != (y2 > lat)
        if np.count_nonzero(lon < (x2 - x1)[cut] * (lat - y1[cut]) / (y2 - y1)[cut] + x1[cut]) % 2:
            inside.append((size, code))         # Lesotho lies in the outline of South Africa: the smaller one is right
            continue
        k = np.cos(np.radians(lat))             # how far to the nearest edge
        dx, dy, px, py = (x2 - x1) * k, y2 - y1, (lon - x1) * k, lat - y1
        t = np.clip((px * dx + py * dy) / np.maximum(dx * dx + dy * dy, 1e-12), 0, 1)
        near.append((float(np.min(np.hypot(px - t * dx, py - t * dy))), code))
    if inside:
        return min(inside)[1]
    far, code = min(near, default=(9, ""))
    return code if far <= NEAR else ""
