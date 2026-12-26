"""Well-known frequencies that needn't be in any list, shown as hints on the spectrum.

Amateur ones: the Wireless Institute of Australia's band plan, February 2026. Satellites: SatNOGS DB. Weather charts: the Bureau
of Meteorology and hfunderground. Marine and aviation: the international channels. Everything else is worldwide or common in Australia."""
from bisect import bisect_left, bisect_right
from dataclasses import dataclass

LORA, APRS, SUBGHZ, ADSB, AIS, GPS, SATS, FINDER = 2, 3, 4, 6, 8, 9, 10, 11       # tabs
ISS, METEOR3, METEOR4 = 25544, 57166, 59051


@dataclass
class Hint:
    freq: float                 # Hz
    name: str
    mode: str
    tab: int | None = None      # what a click on it opens; None: it only tunes
    sat: int | None = None      # and the satellite to pick there


def _data(name, *khz):
    return [(k / 1e3, name, "USB") for k in khz]


TABLE = [
    # HF: FT8 and WSPR by their dial frequency, upper sideband
    *_data("FT8", 1840, 3573, 7074, 10136, 14074, 18100, 21074, 24915, 28074, 50313, 144174, 432313),
    *_data("WSPR beacons", 1836.6, 3568.6, 7038.6, 10138.6, 14094.6, 18104.6, 21094.6, 24924.6, 28124.6, 50293, 144489),
    *((f, "Beacons around the world", "CW") for f in (14.1, 18.11, 21.15, 24.93, 28.2)),
    *((f, "Amateur emergency", "LSB" if f < 10 else "USB") for f in (3.6, 7.11, 14.3, 18.16, 21.36)),
    *((f, "Pictures (SSTV)", "LSB" if f < 10 else "USB") for f in (7.171, 14.23, 21.34, 28.68)),
    *((f, "Time signal", "AM") for f in (2.5, 5.0, 10.0, 15.0, 20.0)),
    *((f, "Marine distress", "USB") for f in (2.182, 4.125, 6.215, 8.291, 12.29, 16.42)),
    *((f, "Marine distress, data", "USB") for f in (2.1875, 4.2075, 6.312, 8.4145, 12.577, 16.8045)),
    # weather charts from Charleville, Wiluna and Tokyo: 1.9 kHz under the frequency they are listed by, so that the picture is in the sound
    *_data("Weather charts, Charleville", 2626.1, 5098.1, 11028.1, 13918.1, 20467.1),
    *_data("Weather charts, Wiluna", 5753.1, 7533.1, 10553.1, 15613.1, 18058.1), *_data("Weather charts, Tokyo", 3620.6, 7793.1, 13986.6),
    (27.085, "CB emergency 9", "AM"), (27.355, "CB sideband calling 35", "LSB"),
    # VHF
    (50.11, "6 m calling, worldwide", "USB"), (50.15, "6 m calling", "USB"), (52.525, "6 m FM calling", "NFM"),
    (121.5, "Aircraft emergency", "AM"), (123.45, "Pilot to pilot", "AM"), (243.0, "Military aircraft emergency", "AM"),
    (131.45, "ACARS", "AM", ADSB), (131.55, "ACARS", "AM", ADSB), (136.975, "VDL2 aircraft data", "AM", ADSB),
    (137.1, "Meteor weather satellite", "FM", SATS, METEOR4), (137.9, "Meteor weather satellite", "FM", SATS, METEOR4),
    (144.1, "2 m calling", "USB"), (145.175, "APRS", "NFM", APRS), (146.5, "2 m FM calling", "NFM"),
    (145.8, "ISS voice and pictures", "FM", SATS, ISS), (145.825, "ISS and satellite APRS", "NFM", APRS),
    (145.9, "Satellite PO-101", "FM", SATS, 43678), (145.95, "Satellite AO-7", "USB", SATS, 7530), (145.96, "Satellite AO-91", "FM", SATS, 43017),
    (145.865, "Satellite JO-97", "USB", SATS, 43803),
    (156.3, "Marine 6, ship to ship", "NFM"), (156.375, "Marine 67, distress backup", "NFM"), (156.525, "Marine 70, distress data", "NFM"),
    (156.8, "Marine 16, distress", "NFM"), (161.975, "Ships (AIS)", "NFM", AIS), (162.025, "Ships (AIS)", "NFM", AIS),
    *((f, "Digital radio (DAB+)", "WFM") for f in (202.928, 204.64, 206.352)),
    # UHF
    (315.0, "Car remotes, imported", "AM", SUBGHZ), (401.5, "Weather balloons", "NFM", FINDER),
    *((f, "Distress beacons", "NFM", FINDER) for f in (406.025, 406.028, 406.031, 406.037, 406.04)),
    (432.1, "70 cm calling", "USB"), (433.92, "Sensors and remotes", "AM", SUBGHZ), (439.0, "70 cm FM calling", "NFM"),
    (435.4, "Satellite AO-123", "FM", SATS, 61781), (435.64, "Satellite RS-44", "USB", SATS, 44909), (435.85, "Satellite FO-29", "USB", SATS, 24278),
    (435.175, "JAMX01 pictures", "FM", None), (436.95, "QMR-KWT 2 pictures", "FM", None), (437.05, "Galapagos satellite pictures", "FM"),
    (437.18, "Luca pictures", "FM", None), (437.35, "SakhaCube pictures", "FM"), (437.625, "UmKA-1 pictures", "FM", SATS, 57172),
    (436.795, "Satellite SO-50", "FM", SATS, 27607), (437.55, "ISS pictures (SSTV)", "FM", SATS, ISS), (437.8, "ISS repeater", "FM", SATS, ISS),
    (476.525, "CB emergency 5", "NFM"), (477.275, "CB emergency 35", "NFM"), (476.675, "CB calling 11", "NFM"), (477.4, "CB road 40", "NFM"),
    (476.95, "CB data 22", "NFM"), (476.975, "CB data 23", "NFM"),
    (916.0, "Sensors and meters", "AM", SUBGHZ), (916.575, "MeshCore", "NFM", LORA), (919.875, "Meshtastic", "NFM", LORA),
    (1030.0, "Radar asking aircraft", "AM"), (1090.0, "Aircraft (ADS-B)", "AM", ADSB),
    (1176.45, "GPS L5", "WFM", GPS), (1227.6, "GPS L2", "WFM", GPS), (1296.1, "23 cm calling", "USB"), (1575.42, "GPS L1", "WFM", GPS),
    (1602.0, "GLONASS L1", "WFM", GPS), (1420.4058, "Hydrogen in space", "USB"), (1626.271, "Iridium satellites", "FM"),
]
KNOWN = sorted((Hint(round(f * 1e6), name, mode, *more) for f, name, mode, *more in TABLE), key=lambda h: h.freq)
NEAR = 1500                     # Hz: closer than this it is the same signal


def merge(lists, shown, tab_for):
    """What to hint at, sorted: the channels of your other lists, then the well-known ones. Nothing that is in the shown list, unless a click
    on it opens something the list doesn't know about. lists: the channels of every list. tab_for: the tab that reads a channel, or None."""
    here = sorted(c.freq for c in shown)

    def taken(f, among):
        k = bisect_left(among, f - NEAR)
        return k < len(among) and among[k] <= f + NEAR
    out, used = [], []
    for c in sorted(lists, key=lambda c: c.freq):
        if not taken(c.freq, here) and not (used and c.freq - used[-1] < NEAR):
            out.append(Hint(c.freq, c.name, c.mode, tab_for(c)))
            used.append(c.freq)
    opened = [h.freq for h in out if h.tab is not None]
    marked = sorted([*opened, *(c.freq for c in shown if tab_for(c) is not None)])
    for h in KNOWN:
        if h.tab is None and not taken(h.freq, here) and not taken(h.freq, used):
            out.append(h)
        elif h.tab is not None and not taken(h.freq, marked):
            k = next((k for k, o in enumerate(out) if abs(o.freq - h.freq) <= NEAR), None)
            if k is None:
                out.append(h)
            else:                                       # your own name for it, and where it leads
                out[k] = Hint(out[k].freq, out[k].name, out[k].mode, h.tab, h.sat)
    return sorted(out, key=lambda h: h.freq)


def between(hints, a, b):
    """The ones from a to b Hz."""
    at = [h.freq for h in hints]
    return hints[bisect_left(at, a):bisect_right(at, b)]


def at(hints, f):
    """The hint at a frequency, or None."""
    return min((h for h in between(hints, f - NEAR, f + NEAR)), key=lambda h: abs(h.freq - f), default=None)
