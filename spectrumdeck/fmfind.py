"""Sweep 87.5-108 MHz and list the broadcast stations that are actually receivable here."""
import time

import numpy as np

from .channels import Channel
from .dsp import FFT_N


def pick_stations(freqs, power_db, min_rise=4.0):
    """Local peaks on the 100 kHz raster that stand clear of the band's quiet parts."""
    base = np.percentile(power_db, 25)
    out = []
    for i, (f, p) in enumerate(zip(freqs, power_db)):
        near = power_db[max(0, i - 3):i + 4]
        if p >= base + min_rise and p == near.max():
            out.append((f, float(p - base)))
    return out


def find_fm(engine, progress=lambda pct: None, settle=0.45):
    fs = engine.fs
    df, half = fs / FFT_N, fs * 0.38
    freqs, power = [], []
    americas = engine.deemph_us == 75           # stations there sit on odd tenths only
    centre = 87.4e6 + half
    while centre - half < 108.0e6:
        engine.tune(centre - fs / 8, "WFM", 180e3, lo=centre)
        time.sleep(settle)
        got = [fr for fr in list(engine.frames) if fr["lo"] == int(round(centre)) and fr["fs"] == fs][-6:]
        if not got:
            raise RuntimeError("the SDR is not delivering samples")
        p = np.mean([10 ** (fr["psd"] / 10) for fr in got], axis=0)
        w = int(75e3 / df)
        for c in np.arange(np.ceil((centre - half) / 1e5) * 1e5, centre + half - 1, 1e5):
            if 87.45e6 < c < 108.05e6 and not (americas and round(c / 1e5) % 2 == 0):
                i = int(round((c - centre) / df)) + FFT_N // 2
                freqs.append(c)
                power.append(10 * np.log10(p[i - w:i + w].sum()))
        centre += 2 * half
        progress(min(100, int((centre - half - 87.4e6) / 20.6e4)))
    return [Channel(f"FM {f / 1e6:.1f}", round(f), "WFM", step=100e3, comment=f"found by sweep, {rise:.0f} dB rise")
            for f, rise in pick_stations(np.array(freqs), np.array(power))]
