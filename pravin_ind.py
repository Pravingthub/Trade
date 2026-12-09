"""Indicators and extra levels, shared by the live desk and the 12-year backtest.

Indicators (on 5-minute candles, computed on a continuous series so they carry across days):
  EMA 9 / 21 / 50 · RSI 14 (Wilder) · MACD 12/26/9 · ATR 14 (Wilder) · Supertrend 10/3 ·
  Bollinger 20/2 · ADX 14 with +DI/-DI · Stochastic 14/3 · Heikin-Ashi colour.
  VWAP needs volume: the index has none, so the desk uses the futures' day VWAP
  (Kite's average traded price); the backtest has no futures history, so VWAP is live-only.

Levels (from earlier sessions only):
  floor pivots P, R1-R3, S1-S3 · Camarilla H3/H4/L3/L4 · CPR for the previous day, week and month ·
  previous week's and month's high/low · first-hour range (09:15-10:15) · round numbers ·
  "virgin" CPRs (a recent day's CPR that price has not traded through since) ·
  the two-day CPR relationship (today's CPR against yesterday's) · NR7 and inside days.

Agreement: for a trade direction, how many indicators point the same way (context, never a block).
"""
from __future__ import annotations

from datetime import date

import numpy as np
import pandas as pd

ROUND = {"NIFTY50": 500.0, "BANKNIFTY": 1000.0}


# ====================================================================== indicators
def ema(x, n: int) -> np.ndarray:
    x = np.asarray(x, float)
    out = np.empty_like(x)
    if len(x) == 0:
        return out
    a = 2.0 / (n + 1)
    out[0] = x[0]
    for i in range(1, len(x)):
        out[i] = a * x[i] + (1 - a) * out[i - 1]
    return out


def _wilder(x, n: int) -> np.ndarray:
    x = np.asarray(x, float)
    out = np.full_like(x, np.nan)
    if len(x) < n:
        return out
    out[n - 1] = np.nanmean(x[:n])
    for i in range(n, len(x)):
        out[i] = (out[i - 1] * (n - 1) + x[i]) / n
    return out


def rsi(c, n: int = 14) -> np.ndarray:
    c = np.asarray(c, float)
    d = np.diff(c, prepend=c[0])
    up, dn = _wilder(np.clip(d, 0, None), n), _wilder(np.clip(-d, 0, None), n)
    with np.errstate(divide="ignore", invalid="ignore"):
        rs = up / dn
        out = 100 - 100 / (1 + rs)
    out[(dn == 0) & (up > 0)] = 100.0
    return out


def macd(c, fast: int = 12, slow: int = 26, sig: int = 9):
    m = ema(c, fast) - ema(c, slow)
    s = ema(m, sig)
    return m, s, m - s


def true_range(h, lo, c) -> np.ndarray:
    h, lo, c = (np.asarray(v, float) for v in (h, lo, c))
    pc = np.roll(c, 1)
    pc[0] = c[0]
    return np.maximum(h - lo, np.maximum(abs(h - pc), abs(lo - pc)))


def atr(h, lo, c, n: int = 14) -> np.ndarray:
    return _wilder(true_range(h, lo, c), n)


def supertrend(h, lo, c, n: int = 10, mult: float = 3.0):
    """(line, direction): direction +1 when price is above the line (up-trend), -1 below."""
    h, lo, c = (np.asarray(v, float) for v in (h, lo, c))
    a = atr(h, lo, c, n)
    mid = (h + lo) / 2
    ub, lb = mid + mult * a, mid - mult * a
    line = np.full_like(c, np.nan)
    dirn = np.zeros(len(c), int)
    fu, fl = ub.copy(), lb.copy()
    for i in range(len(c)):
        if np.isnan(a[i]):
            continue
        if i > 0 and not np.isnan(fu[i - 1]):
            fu[i] = ub[i] if (ub[i] < fu[i - 1] or c[i - 1] > fu[i - 1]) else fu[i - 1]
            fl[i] = lb[i] if (lb[i] > fl[i - 1] or c[i - 1] < fl[i - 1]) else fl[i - 1]
        prev = dirn[i - 1] if i > 0 and dirn[i - 1] != 0 else 1
        if prev == 1:
            dirn[i] = -1 if c[i] < fl[i] else 1
        else:
            dirn[i] = 1 if c[i] > fu[i] else -1
        line[i] = fl[i] if dirn[i] == 1 else fu[i]
    return line, dirn


def bollinger(c, n: int = 20, k: float = 2.0):
    s = pd.Series(np.asarray(c, float))
    mid = s.rolling(n).mean().to_numpy()
    sd = s.rolling(n).std(ddof=0).to_numpy()
    return mid, mid + k * sd, mid - k * sd


def adx(h, lo, c, n: int = 14):
    """(adx, +DI, -DI), Wilder."""
    h, lo, c = (np.asarray(v, float) for v in (h, lo, c))
    upm = np.diff(h, prepend=h[0])
    dnm = -np.diff(lo, prepend=lo[0])
    pdm = np.where((upm > dnm) & (upm > 0), upm, 0.0)
    ndm = np.where((dnm > upm) & (dnm > 0), dnm, 0.0)
    tr = _wilder(true_range(h, lo, c), n)
    with np.errstate(divide="ignore", invalid="ignore"):
        pdi = 100 * _wilder(pdm, n) / tr
        ndi = 100 * _wilder(ndm, n) / tr
        dx = 100 * abs(pdi - ndi) / (pdi + ndi)
    dx = np.nan_to_num(dx, nan=0.0)
    return _wilder(dx, n), pdi, ndi


def stochastic(h, lo, c, n: int = 14, d: int = 3):
    hh = pd.Series(np.asarray(h, float)).rolling(n).max()
    ll = pd.Series(np.asarray(lo, float)).rolling(n).min()
    with np.errstate(divide="ignore", invalid="ignore"):
        k = (100 * (pd.Series(np.asarray(c, float)) - ll) / (hh - ll)).to_numpy()
    return k, pd.Series(k).rolling(d).mean().to_numpy()


def heikin_ashi(o, h, lo, c):
    o, h, lo, c = (np.asarray(v, float) for v in (o, h, lo, c))
    hc = (o + h + lo + c) / 4
    ho = np.empty_like(hc)
    ho[0] = (o[0] + c[0]) / 2
    for i in range(1, len(c)):
        ho[i] = (ho[i - 1] + hc[i - 1]) / 2
    return ho, hc                               # green when hc > ho


def compute(df: pd.DataFrame) -> pd.DataFrame:
    """Every indicator for a continuous 5-minute frame (open/high/low/close)."""
    o, h, lo, c = (df[x].astype(float).to_numpy() for x in ("open", "high", "low", "close"))
    out = pd.DataFrame(index=df.index)
    out["ema9"], out["ema21"], out["ema50"] = ema(c, 9), ema(c, 21), ema(c, 50)
    out["rsi"] = rsi(c)
    out["macd"], out["macd_signal"], out["macd_hist"] = macd(c)
    out["atr"] = atr(h, lo, c)
    out["st_line"], out["st_dir"] = supertrend(h, lo, c)
    out["bb_mid"], out["bb_up"], out["bb_dn"] = bollinger(c)
    out["adx"], out["pdi"], out["ndi"] = adx(h, lo, c)
    out["stoch_k"], out["stoch_d"] = stochastic(h, lo, c)
    ho, hc = heikin_ashi(o, h, lo, c)
    out["ha_green"] = hc > ho
    out["close"] = c
    return out


def agreement(row, direction: int, vwap: float | None = None) -> tuple[int, int, list[str]]:
    """How many indicators agree with a trade in `direction` at one candle: (agree, available, notes)."""
    d = direction
    notes, n, ok = [], 0, 0

    def add(cond, text_ok, text_no):
        nonlocal n, ok
        if cond is None:
            return
        n += 1
        ok += int(bool(cond))
        notes.append(("✓ " if cond else "✗ ") + (text_ok if cond else text_no))
    g = row.get if hasattr(row, "get") else (lambda k, default=None: getattr(row, k, default))
    e9, e21 = g("ema9"), g("ema21")
    if e9 is not None and e21 is not None and not np.isnan(e9) and not np.isnan(e21):
        add((e9 > e21) == (d == 1), "EMA 9/21 " + ("up" if e9 > e21 else "down"), "EMA 9/21 " + ("up" if e9 > e21 else "down"))
    st = g("st_dir")
    if st:
        add(int(st) == d, "Supertrend " + ("up" if st == 1 else "down"), "Supertrend " + ("up" if st == 1 else "down"))
    mh = g("macd_hist")
    if mh is not None and not np.isnan(mh):
        add((mh > 0) == (d == 1), f"MACD {'above' if mh > 0 else 'below'} signal", f"MACD {'above' if mh > 0 else 'below'} signal")
    r = g("rsi")
    if r is not None and not np.isnan(r):
        good = (50 < r < 75) if d == 1 else (25 < r < 50)
        add(good, f"RSI {r:.0f}", f"RSI {r:.0f}" + (" (stretched)" if r >= 75 or r <= 25 else ""))
    a, p, m = g("adx"), g("pdi"), g("ndi")
    if a is not None and not np.isnan(a) and p is not None and not np.isnan(p):
        add(a >= 20 and ((p > m) == (d == 1)), f"ADX {a:.0f}, trend your way", f"ADX {a:.0f}" + (" (weak trend)" if a < 20 else ", trend the other way"))
    ha = g("ha_green")
    if ha is not None:
        add(bool(ha) == (d == 1), "Heikin-Ashi " + ("green" if ha else "red"), "Heikin-Ashi " + ("green" if ha else "red"))
    c = g("close")
    if vwap and c is not None:
        add((c > vwap) == (d == 1), f"{'above' if c > vwap else 'below'} futures VWAP {vwap:,.0f}",
            f"{'above' if c > vwap else 'below'} futures VWAP {vwap:,.0f}")
    return ok, n, notes


# ====================================================================== levels
def floor_levels(h: float, lo: float, c: float) -> dict:
    p = (h + lo + c) / 3
    return {"Pivot": p, "R1": 2 * p - lo, "S1": 2 * p - h, "R2": p + (h - lo), "S2": p - (h - lo),
            "R3": h + 2 * (p - lo), "S3": lo - 2 * (h - p)}


def camarilla(h: float, lo: float, c: float) -> dict:
    r = h - lo
    return {"Cam H3": c + r * 1.1 / 4, "Cam H4": c + r * 1.1 / 2, "Cam L3": c - r * 1.1 / 4, "Cam L4": c - r * 1.1 / 2}


def cpr(h: float, lo: float, c: float) -> tuple[float, float, float]:
    p = (h + lo + c) / 3
    bc = (h + lo) / 2
    tc = 2 * p - bc
    return min(bc, tc), p, max(bc, tc)


def period_hlc(daily: pd.DataFrame, day: date, kind: str):
    """High, low, close of the previous calendar week or month before `day` (daily index of dates)."""
    idx = pd.Index(daily.index)
    if kind == "week":
        key = lambda d: d.isocalendar()[:2]          # noqa: E731
    else:
        key = lambda d: (d.year, d.month)            # noqa: E731
    cur = key(day)
    prev = [d for d in idx if d < day and key(d) != cur]
    if not prev:
        return None
    k = key(prev[-1])
    rows = daily.loc[[d for d in prev if key(d) == k]]
    return float(rows["high"].max()), float(rows["low"].min()), float(rows["close"].iloc[-1])


def two_day_relationship(today: tuple, yesterday: tuple) -> tuple[str, str]:
    """Today's CPR (bottom, pivot, top) against yesterday's: (name, what it usually means)."""
    tb, _, tt = today
    yb, _, yt = yesterday
    if tb > yt:
        return "higher value", "bullish: buyers accepted higher prices"
    if tt < yb:
        return "lower value", "bearish: sellers accepted lower prices"
    if tb >= yb and tt <= yt:
        return "inside value", "a breakout day is more likely (range expansion)"
    if tb <= yb and tt >= yt:
        return "outside value", "a sideways, balanced day is more likely"
    if tt > yt:
        return "overlapping higher", "mildly bullish"
    return "overlapping lower", "mildly bearish"


def virgin_cprs(daily: pd.DataFrame, day: date, lookback: int = 5) -> list[dict]:
    """CPRs of recent sessions that price never traded through, then or since: magnets and turning points."""
    d = daily[[x < day for x in daily.index]]
    if len(d) < lookback + 2:
        return []
    out = []
    rows = list(d.itertuples())
    for i in range(len(rows) - lookback, len(rows)):
        if i < 1:
            continue
        prev, r = rows[i - 1], rows[i]
        b, _, t = cpr(prev.high, prev.low, prev.close)              # the CPR that applied on session i
        later = rows[i:]
        if all(x.low > t or x.high < b for x in later):
            out.append({"day": r.Index, "bottom": b, "top": t})
    return out


def day_pattern(daily: pd.DataFrame, day: date) -> list[str]:
    d = daily[[x < day for x in daily.index]]
    if len(d) < 7:
        return []
    rng = (d["high"] - d["low"]).to_numpy()
    out = []
    if rng[-1] == rng[-7:].min():
        out.append("NR7: yesterday was the narrowest day in 7 (a big move often follows)")
    if d["high"].iloc[-1] < d["high"].iloc[-2] and d["low"].iloc[-1] > d["low"].iloc[-2]:
        out.append("Inside day: yesterday stayed inside the day before (a breakout often follows)")
    return out


def round_levels(price: float, iid: str, n: int = 2) -> dict:
    step = ROUND.get(iid, 500.0)
    base = round(price / step) * step
    return {f"Round {base + k * step:,.0f}": base + k * step for k in range(-n, n + 1)}


def all_levels(daily: pd.DataFrame, day: date, iid: str, ref_price: float | None = None) -> dict:
    """Every extra level for `day`, from earlier sessions only."""
    d = daily[[x < day for x in daily.index]]
    if len(d) < 2:
        return {}
    h, lo, c = (float(d[x].iloc[-1]) for x in ("high", "low", "close"))
    lv = {k: v for k, v in floor_levels(h, lo, c).items() if k in ("R3", "S3")}
    lv.update(camarilla(h, lo, c))
    for kind, tag in (("week", "Weekly"), ("month", "Monthly")):
        hlc = period_hlc(daily, day, kind)
        if hlc:
            b, p, t = cpr(*hlc)
            lv[f"{tag} CPR top"], lv[f"{tag} pivot"], lv[f"{tag} CPR bottom"] = t, p, b
            lv[f"Prev {kind} high"], lv[f"Prev {kind} low"] = hlc[0], hlc[1]
    for v in virgin_cprs(daily, day):
        lv[f"Virgin CPR {v['day']:%d %b}"] = (v["bottom"] + v["top"]) / 2
    if ref_price:
        lv.update(round_levels(ref_price, iid))
    return lv


def morning_lines(daily: pd.DataFrame, day: date, iid: str) -> list[str]:
    """Three short lines for the morning plan: the two-day CPR, yesterday's pattern, the extra levels."""
    d = daily[[x < day for x in daily.index]]
    if len(d) < 3:
        return []
    y, y2 = d.iloc[-1], d.iloc[-2]
    today = cpr(float(y["high"]), float(y["low"]), float(y["close"]))
    rel, why = two_day_relationship(today, cpr(float(y2["high"]), float(y2["low"]), float(y2["close"])))
    first = f"Two-day CPR: {rel} ({why})"
    pats = [p.split(":")[0] for p in day_pattern(daily, day)]
    if pats:
        first += f" · yesterday {' + '.join(pats)}: a bigger move often follows"
    cam = camarilla(float(y["high"]), float(y["low"]), float(y["close"]))
    fl = floor_levels(float(y["high"]), float(y["low"]), float(y["close"]))
    L = [first, f"Camarilla H3 {cam['Cam H3']:,.0f} / L3 {cam['Cam L3']:,.0f} (fade) · H4 {cam['Cam H4']:,.0f} / "
                f"L4 {cam['Cam L4']:,.0f} (breakout) · R3 {fl['R3']:,.0f} / S3 {fl['S3']:,.0f}"]
    parts = []
    for kind, tag in (("week", "Weekly"), ("month", "Monthly")):
        hlc = period_hlc(daily, day, kind)
        if hlc:
            b, _, t = cpr(*hlc)
            parts.append(f"{tag} CPR {min(b, t):,.0f}–{max(b, t):,.0f}")
    v = virgin_cprs(daily, day)
    if v:
        parts.append("virgin CPR " + ", ".join(f"{x['day']:%d %b} {min(x['bottom'], x['top']):,.0f}–{max(x['bottom'], x['top']):,.0f}"
                                                for x in v[-2:]))
    if parts:
        L.append(" · ".join(parts))
    return L


def card_line(row, direction: int, fut_price: float | None = None, fut_vwap: float | None = None) -> tuple[str, dict]:
    """One line for a trade card: how many indicators agree, and which do not. Context, not a filter."""
    if row is None:
        return "", {}
    ok, n, notes = agreement(row, direction)
    vw = None
    if fut_price and fut_vwap:
        vw = (fut_price > fut_vwap) == (direction == 1)
        ok, n = ok + int(vw), n + 1
        notes.append(("✓ " if vw else "✗ ") + f"futures {'above' if fut_price > fut_vwap else 'below'} VWAP {fut_vwap:,.0f}")
    if not n:
        return "", {}
    against = [x[2:] for x in notes if x.startswith("✗")]
    text = f"Indicators: {ok}/{n} agree" + (f" · against: {', '.join(against)}" if against else " · all agree")
    info = {k: (None if v is None or (isinstance(v, float) and np.isnan(v)) else (bool(v) if isinstance(v, (bool, np.bool_)) else float(v)))
            for k, v in (row.items() if hasattr(row, "items") else [])
            if k in ("ema9", "ema21", "ema50", "rsi", "macd_hist", "atr", "st_dir", "adx", "pdi", "ndi", "stoch_k", "ha_green", "bb_up", "bb_dn")}
    info.update({"agree": ok, "of": n, "fut_vwap": fut_vwap, "vwap_ok": vw})
    return text, info
