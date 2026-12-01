"""Volume profile and initial balance, from futures candles (the index has no volume).

POC         price level with the most volume (point of control)
Value area  the price range holding 70% of the day's volume (VAH = top, VAL = bottom)
IB          initial balance: high and low of the first hour (09:15-10:15)
Each candle's volume is spread evenly across the price bins its range touches,
the standard approximation when tick-level volume at price is not available.
Yesterday's POC/VAH/VAL are levels like the CPR: watched, and tested before use.
"""
from __future__ import annotations

import math
from datetime import time

import numpy as np
import pandas as pd


def profile(bars: pd.DataFrame, tick: float = 5.0, value_share: float = 0.70) -> dict:
    """bars: open/high/low/close/volume for one session (any intraday interval)."""
    b = bars[bars["volume"] > 0]
    if b.empty:
        return {"available": False, "reason": "no volume (index candles have none: use the futures contract)"}
    lo, hi = math.floor(b["low"].min() / tick) * tick, math.ceil(b["high"].max() / tick) * tick
    edges = np.arange(lo, hi + tick, tick)
    vol = np.zeros(len(edges))
    for r in b.itertuples():
        i0 = int((math.floor(r.low / tick) * tick - lo) / tick)
        i1 = int((math.floor(r.high / tick) * tick - lo) / tick)
        n = i1 - i0 + 1
        vol[i0:i1 + 1] += r.volume / n
    poc_i = int(vol.argmax())
    total, inside = vol.sum(), vol[poc_i]
    a, z = poc_i, poc_i
    while inside < value_share * total and (a > 0 or z < len(vol) - 1):
        up = vol[z + 1] if z < len(vol) - 1 else -1
        dn = vol[a - 1] if a > 0 else -1
        if up >= dn:
            z += 1
            inside += up
        else:
            a -= 1
            inside += dn
    mid = lambda i: float(edges[i] + tick / 2)
    return {"available": True, "poc": mid(poc_i), "vah": mid(z), "val": mid(a), "tick": tick,
            "share": float(inside / total), "bins": len(vol)}


def initial_balance(bars: pd.DataFrame, start: time = time(9, 15), end: time = time(10, 15)) -> dict:
    t = bars.index.time
    first = bars[(t >= start) & (t < end)]
    if first.empty:
        return {"available": False}
    ib_hi, ib_lo = float(first["high"].max()), float(first["low"].min())
    rest = bars[t >= end]
    broke = ("up" if not rest.empty and rest["high"].max() > ib_hi else "") + \
            ("down" if not rest.empty and rest["low"].min() < ib_lo else "")
    return {"available": True, "high": ib_hi, "low": ib_lo, "range": ib_hi - ib_lo,
            "extension": {"": "none yet", "up": "up", "down": "down", "updown": "both ways"}[broke]}


def read_open(open_price: float, prev: dict) -> str:
    """How today's open sits against yesterday's value area: a common profile reading."""
    if not prev.get("available"):
        return ""
    if open_price > prev["vah"]:
        return "Opened above yesterday's value area: acceptance up there favours continuation; a move back inside favours a return to the POC."
    if open_price < prev["val"]:
        return "Opened below yesterday's value area: acceptance down there favours continuation; a move back inside favours a return to the POC."
    return "Opened inside yesterday's value area: balance; expect rotation between VAL and VAH unless it breaks out."
