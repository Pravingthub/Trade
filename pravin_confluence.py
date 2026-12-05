"""Confluence: trade only when several things a trader looks at agree, as discretionary traders say they do.

Every 5 minutes from 9:45 to 14:30, eleven conditions are scored for a long and for a short:
   1 CPR side           close above the CPR top (long) / below the bottom (short)
   2 session average    close above / below the session's average price (the index has no volume,
                        so this stands in for VWAP)
   3 RSI(14)            above 55 / below 45
   4 Supertrend(10, 3)  up / down
   5 MACD(12, 26, 9)    histogram above / below zero
   6 EMA 20 vs 50       on 5-minute candles, 20 above / below 50
   7 daily trend        the day's regime is trending up / down
   8 candle at a level  a bullish / bearish pattern (pravin_candles) at a CPR, pivot or previous-day
                        level within the last 3 candles
   9 FII positioning    the previous evening's FII index futures 55%+ long / 45% or less (NSE archives)
  10 put-call ratio     the previous evening's near-expiry PCR 1.1+ / 0.9 or less
  11 opening range      close beyond the first 30 minutes' high / low
The first candle where one side has at least N of 11 (and the other side fewer) is the signal;
entry at the next candle's open.

Stops: ATR (1.5 x the 14-candle average range) or SWING (beyond the last 6 candles' extreme).
Exits, the way traders manage them: 2R target, TRAIL (stop to entry at +1R, then trail), or
HALF (book half at +1R, trail the rest), always out by 15:15.
CORE variants also insist that conditions 1 and 7 (CPR side and daily trend) are among them.

Judged by the strategy lab's four stages, costs and fills.

    python pravin_confluence.py
"""
from __future__ import annotations

import argparse
import csv
import json
from datetime import date, datetime, time

import numpy as np
import pandas as pd

import pravin_backtest as B
import pravin_lab as L
from pravin_quant import IST

NSE_DIR = B.RESULTS_DIR.parent / "data" / "nse"
CONDITIONS = ["CPR side", "session average", "RSI", "Supertrend", "MACD", "EMA 20/50", "daily trend",
              "candle at a level", "FII positioning", "put-call ratio", "opening range"]


# ====================================================================== indicators (whole history, causal)
def _ema(x, n):
    return pd.Series(x).ewm(span=n, adjust=False).mean().to_numpy()


def _wilder(x, n):
    return pd.Series(x).ewm(alpha=1 / n, adjust=False).mean().to_numpy()


def indicators(intraday: pd.DataFrame) -> pd.DataFrame:
    """RSI, MACD histogram, EMA 20/50, ATR, Supertrend on the continuous 5-minute series: each value
    uses only candles up to and including its own."""
    o, h, lo, c = (intraday[x].to_numpy(float) for x in ("open", "high", "low", "close"))
    d = np.diff(c, prepend=c[0])
    up, dn = _wilder(np.clip(d, 0, None), 14), _wilder(np.clip(-d, 0, None), 14)
    rsi = 100 - 100 / (1 + up / np.where(dn == 0, 1e-12, dn))
    macd = _ema(c, 12) - _ema(c, 26)
    hist = macd - _ema(macd, 9)
    prev_c = np.concatenate([[c[0]], c[:-1]])
    tr = np.maximum(h - lo, np.maximum(abs(h - prev_c), abs(lo - prev_c)))
    atr = _wilder(tr, 14)
    atr10 = _wilder(tr, 10)
    mid = (h + lo) / 2
    ub, lb = mid + 3 * atr10, mid - 3 * atr10
    st_dir = np.ones(len(c))
    fub, flb = ub.copy(), lb.copy()
    for k in range(1, len(c)):
        fub[k] = ub[k] if ub[k] < fub[k - 1] or c[k - 1] > fub[k - 1] else fub[k - 1]
        flb[k] = lb[k] if lb[k] > flb[k - 1] or c[k - 1] < flb[k - 1] else flb[k - 1]
        st_dir[k] = 1 if c[k] > fub[k - 1] else -1 if c[k] < flb[k - 1] else st_dir[k - 1]
    return pd.DataFrame({"rsi": rsi, "macd_hist": hist, "ema20": _ema(c, 20), "ema50": _ema(c, 50), "atr": atr,
                         "st": st_dir}, index=intraday.index)


def positioning(iid: str, nse_dir=NSE_DIR) -> dict:
    """{date: (fii_long_pct, near_pcr)} as published that evening."""
    sym = "NIFTY" if iid == "NIFTY50" else "BANKNIFTY"
    out = {}
    try:
        with (nse_dir / "participants.csv").open() as fh:
            for r in csv.DictReader(fh):
                try:
                    fl, fs = float(r["FII_fut_idx_long"]), float(r["FII_fut_idx_short"])
                    out.setdefault(r["date"], [None, None])[0] = 100 * fl / (fl + fs) if fl + fs else None
                except (ValueError, KeyError):
                    pass
        with (nse_dir / f"daily_{sym}.csv").open() as fh:
            for r in csv.DictReader(fh):
                try:
                    out.setdefault(r["date"], [None, None])[1] = float(r["near_pcr"])
                except (ValueError, KeyError):
                    pass
    except OSError:
        pass
    return out


# ====================================================================== scoring
class Scorer:
    def __init__(self, ind: pd.DataFrame, pos: dict):
        self.ind, self.pos, self.cache = ind, pos, {}
        self.days = sorted(pos)

    def _prev_pos(self, day: date):
        prev = [d for d in self.days if d < day.isoformat()]
        return self.pos[prev[-1]] if prev else (None, None)

    def arrays(self, ctx):
        n = len(ctx.bars)
        key = (ctx.day, n)
        if key in self.cache:
            return self.cache[key]
        f = L.feats(ctx)
        ind = self.ind.reindex(ctx.bars.index)
        c, h, lo = f["c"], f["h"], f["l"]
        avg = np.cumsum((h + lo + c) / 3) / np.arange(1, n + 1)
        cp = ctx.cpr
        fii, pcr = self._prev_pos(ctx.day)
        m = [k for k, t in enumerate(f["t"]) if t < time(9, 45)]
        orh, orl = (h[m].max(), lo[m].min()) if m else (np.inf, -np.inf)
        lv = list(f["lv"].values())
        tol = L.TOUCH_PCT / 100
        cand = np.zeros(n)
        for k in range(n):
            for _, d, plo, phi in f["pat"][k]:
                if (d == 1 and any(plo <= x * (1 + tol) and c[k] > x for x in lv)) or \
                        (d == -1 and any(phi >= x * (1 - tol) and c[k] < x for x in lv)):
                    cand[k:min(n, k + 3)] = d
        rsi, mh, e20, e50, st = (ind[x].to_numpy() for x in ("rsi", "macd_hist", "ema20", "ema50", "st"))
        trend = 1 if ctx.regime == "trending_bullish" else -1 if ctx.regime == "trending_bearish" else 0
        long_ = np.vstack([c > cp.top, c > avg, rsi > 55, st > 0, mh > 0, e20 > e50, np.full(n, trend == 1), cand == 1,
                           np.full(n, fii is not None and fii >= 55), np.full(n, pcr is not None and pcr >= 1.1), c > orh])
        short = np.vstack([c < cp.bottom, c < avg, rsi < 45, st < 0, mh < 0, e20 < e50, np.full(n, trend == -1),
                           cand == -1, np.full(n, fii is not None and fii <= 45), np.full(n, pcr is not None and pcr <= 0.9),
                           c < orl])
        out = (np.nan_to_num(long_).astype(bool), np.nan_to_num(short).astype(bool), ind["atr"].to_numpy())
        self.cache = {key: out} if len(self.cache) > 4 else {**self.cache, key: out}
        return out


SCORER: Scorer | None = None


def find_confluence(ctx, p) -> B.Setup | None:
    lg, sh, atr = SCORER.arrays(ctx)
    f = L.feats(ctx)
    ls, ss = lg.sum(axis=0), sh.sum(axis=0)
    for k in L._signal_bars(f):
        if k < 9:                                     # 9:45 onwards
            continue
        for d, sc, other, rows in ((1, ls[k], ss[k], lg), (-1, ss[k], ls[k], sh)):
            if sc >= p["n"] and other < p["n"] and (not p.get("core") or (rows[0, k] and rows[6, k])):
                close = f["c"][k]
                if p["stop"] == "atr":
                    a = atr[k] if atr[k] == atr[k] else close * 0.002
                    stop = close - d * 1.5 * a
                else:
                    lo6, hi6 = f["l"][max(0, k - 5):k + 1].min(), f["h"][max(0, k - 5):k + 1].max()
                    stop = lo6 - close * 0.0003 if d == 1 else hi6 + close * 0.0003
                s = L._setup(k, d, close, stop, p.get("rr", 2.0))
                if s:
                    return s
    return None


def strategies() -> list[B.Strategy]:
    S = []
    exits = {"2R": {"rr": 2.0}, "TRAIL": {"rr": 10.0, "exit": "trail"}, "HALF": {"rr": 10.0, "exit": "half"}}
    for n in (5, 6, 7, 8):
        for stop in ("atr", "swing"):
            for ex, ep in exits.items():
                S.append(B.Strategy(f"CONF-{n}-{stop.upper()}-{ex}", "1.0",
                                    f"{n}+ of 11 conditions agree, {stop.upper()} stop, exit {ex.lower()}",
                                    "When most of what traders look at agrees, the move follows.",
                                    find_confluence, {"n": n, "stop": stop, **ep}))
    for n in (6, 7):
        for ex, ep in (("TRAIL", exits["TRAIL"]), ("HALF", exits["HALF"])):
            S.append(B.Strategy(f"CONF-{n}-CORE-{ex}", "1.0",
                                f"{n}+ of 11 including CPR side and daily trend, ATR stop, exit {ex.lower()}",
                                "Agreement that includes the two things trend traders never trade against.",
                                find_confluence, {"n": n, "stop": "atr", "core": True, **ep}))
    return S


def run_confluence(iid, daily, intraday, qty, nse_dir=NSE_DIR, slippage=1.0, log=print) -> dict:
    global SCORER
    SCORER = Scorer(indicators(intraday), positioning(iid, nse_dir))
    rep = L.run_lab(daily, intraday, qty, slippage, strategies=strategies(), log=log)
    rep["conditions"] = CONDITIONS
    rep["positioning_days"] = len(SCORER.pos)
    return rep


def summary_text(reps) -> str:
    out = ["🧩 Confluence test finished"]
    for iid, rep in reps.items():
        if "error" in rep:
            out.append(f"{iid}: not run ({rep['error'][:140]})")
            continue
        out.append(f"{iid}: {rep['tested']} variants · {rep['through_discovery']} past discovery · "
                   f"{rep['through_confirmation']} past confirmation · {len(rep['candidates'])} candidate(s)")
        best = sorted((r for r in rep["results"] if r.get("in_sample")),
                      key=lambda r: -((r.get("out_of_sample") or r["in_sample"]).get("expectancy_r") or -9))[:3]
        for r in best:
            i, o = r.get("in_sample") or {}, r.get("out_of_sample") or {}
            out.append(f"  {r['id']}: {i.get('trades')} trades {i.get('expectancy_r') or 0:+.2f}R"
                       + (f" → {o.get('trades')} trades {o.get('expectancy_r') or 0:+.2f}R" if o else "") + f" ({r['status']})")
    ran = [r for r in reps.values() if "error" not in r]
    if ran and not any(r["candidates"] for r in ran):
        out.append("Nothing survived every test.")
    elif ran:
        out.append("Send this to Claude: survivors become TRADE NOW suggestions.")
    return "\n".join(out)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--no-telegram", action="store_true")
    a = ap.parse_args(argv)
    from pravin_kite import LocalStore
    st = LocalStore()
    lots = st.meta().get("lot_sizes", {})
    reps = {}
    for iid in ("NIFTY50", "BANKNIFTY"):
        print(f"{iid}: confluence…")
        try:
            rep = run_confluence(iid, st.load(iid, "day"), st.load(iid, "5minute"), int(lots.get(iid) or 1))
            L.RESULTS_DIR.mkdir(parents=True, exist_ok=True)
            (L.RESULTS_DIR / f"confluence_{iid}.json").write_text(
                json.dumps(rep, indent=1, default=lambda o: o.item() if hasattr(o, "item") else str(o)))
            md = L.to_markdown(iid, rep).replace("# Strategy lab:", "# Confluence:")
            (L.RESULTS_DIR / f"confluence_{iid}.md").write_text(md)
            print(md)
            reps[iid] = rep
        except ValueError as e:
            reps[iid] = {"error": str(e)}
    text = summary_text(reps)
    print("\n" + text)
    if not a.no_telegram:
        try:
            import pravin_notify as NT
            nt = NT.from_env()
            if nt:
                nt.notify(text, loud=False, key=f"confluence-{datetime.now(IST):%Y%m%d%H%M}", force=True)
        except Exception as e:
            print("telegram:", e)


if __name__ == "__main__":
    main()
