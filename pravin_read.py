"""Read first, then enter: a new engine for the desk, built 14 Dec 2026 and tested here before it replaces
anything. Pre-registered before any result was seen.

How it trades (one index, 5-minute candles, from 09:45; entries until 14:30; flat by 15:15):

1. READ THE MARKET every candle, from four facts:
     price vs VWAP · price vs EMA 21 · EMA 21 slope over the last 30 minutes · swing structure
     (the last hour's second half made a higher high and a higher low than its first half, or the reverse)
   TRENDING UP    enough facts up and at most one down
   TRENDING DOWN  the mirror
   RANGE          not trending, EMA 21 flat and price crossed VWAP at least twice in the last hour:
                  the last hour's high and low are the range
   UNCLEAR        anything else: no trade, just wait
2. ENTER ONLY IN THE DIRECTION OF THE READ
   trend up   CE on a pullback: the candle dips to EMA 21 or VWAP (within a small band) and closes back above,
              green; or (balanced / loose) a breakout: a close above the day's high so far
   trend down PE, the mirror
   range      CE when a green candle bounces off the range low; PE when a red candle turns at the range high
   Stop: beyond the signal candle (and the line it touched). One trade at a time per index.
3. MANAGE IT
   trend trades ride the EMA 21 trail (exit when a 5-minute close crosses back over EMA 21) or the stop
   range trades take profit at the other side of the range, or the stop

Three settings, to find the sweet spot between too many cards and too few:
   strict    trend needs 4 of 4 facts; pullbacks only; no range trades
   balanced  trend needs 3 of 4; pullbacks and breakouts; range trades
   loose     as balanced, with a wider pullback band (0.10% instead of 0.05%)

History has no futures volume, so VWAP is approximated by the day's average typical price (live: the real
futures VWAP). Judged like every test: discovery (first 60% of days) positive; confirmation (next 25%) positive at
normal and double slippage with p below 0.05 / 3; then the holdout (last 15%) for settings that pass.
Index points with futures charges, entry at the next candle's open.

    python pravin_read.py        # both indices; summary to Telegram
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime, time

import numpy as np
import pandas as pd

import pravin_backtest as B
import pravin_exp as X
import pravin_ind as I
from pravin_quant import IST

OUT = B.RESULTS_DIR
SETTINGS = {
    "strict":   {"facts": 4, "band": 0.05, "breakout": False, "range": False},
    "balanced": {"facts": 3, "band": 0.05, "breakout": True, "range": True},
    "loose":    {"facts": 3, "band": 0.10, "breakout": True, "range": True},
}
START, LAST_ENTRY = time(9, 45), time(14, 30)
SLOPE_BARS, SLOPE_PCT = 6, 0.03          # EMA 21 change over 30 minutes that counts as rising / falling (% of price)
SWING_BARS = 12
BUF_PCT = 0.03


def read(c, vwap, ema, ema_then, hi, lo, k: int, need: int) -> tuple[str, dict]:
    """The read at candle k. hi / lo: arrays of the day's highs / lows. Returns (read, details)."""
    px = c[k]
    slope = (ema - ema_then) / px * 100
    up = [px > vwap, px > ema, slope > SLOPE_PCT]
    dn = [px < vwap, px < ema, slope < -SLOPE_PCT]
    if k + 1 >= SWING_BARS:
        a, b = slice(k + 1 - SWING_BARS, k + 1 - SWING_BARS // 2), slice(k + 1 - SWING_BARS // 2, k + 1)
        up.append(hi[b].max() > hi[a].max() and lo[b].min() > lo[a].min())
        dn.append(hi[b].max() < hi[a].max() and lo[b].min() < lo[a].min())
    nu, nd = sum(up), sum(dn)
    det = {"up": nu, "down": nd, "slope": slope}
    if nu >= need and nd <= 1:
        return "up", det
    if nd >= need and nu <= 1:
        return "down", det
    return "flat", det


def day_trades(ctx, ema_s: pd.Series, setting: dict, qty: int, slip: float) -> list[tuple]:
    b = ctx.bars
    n = len(b)
    if n < SWING_BARS + 2:
        return []
    t = B._times(b)
    o, h, lo, c = (b[x].to_numpy(float) for x in ("open", "high", "low", "close"))
    tp = (h + lo + c) / 3
    vwap = np.cumsum(tp) / np.arange(1, n + 1)                    # history: average typical price (no volume)
    ema = ema_s.reindex(b.index).to_numpy(float)
    out, k = [], 1
    while k < n - 1:
        if t[k] < START or t[k] > LAST_ENTRY or np.isnan(ema[k]) or k < SLOPE_BARS:
            k += 1
            continue
        r, _ = read(c, vwap[k], ema[k], ema[k - SLOPE_BARS], h, lo, k, setting["facts"])
        band = c[k] * setting["band"] / 100
        buf = c[k] * BUF_PCT / 100
        sig = None
        if r == "up":
            touch = min(abs(lo[k] - ema[k]), abs(lo[k] - vwap[k]))
            if touch <= band and c[k] > max(ema[k], vwap[k]) and c[k] > o[k]:
                sig = (1, min(lo[k], ema[k]) - buf, "trail", "pullback")
            elif setting["breakout"] and c[k] > h[:k].max():
                sig = (1, lo[k] - buf, "trail", "breakout")
        elif r == "down":
            touch = min(abs(h[k] - ema[k]), abs(h[k] - vwap[k]))
            if touch <= band and c[k] < min(ema[k], vwap[k]) and c[k] < o[k]:
                sig = (-1, max(h[k], ema[k]) + buf, "trail", "pullback")
            elif setting["breakout"] and c[k] < lo[:k].min():
                sig = (-1, h[k] + buf, "trail", "breakout")
        elif setting["range"] and k >= SWING_BARS:
            w = slice(k + 1 - SWING_BARS, k + 1)
            crosses = int(np.sum(np.diff(np.sign(c[w] - vwap[w])) != 0))
            flat = abs((ema[k] - ema[k - SLOPE_BARS]) / c[k] * 100) <= SLOPE_PCT
            rh, rl = h[w].max(), lo[w].min()
            if flat and crosses >= 2 and rh > rl:
                edge = (rh - rl) * 0.15
                if lo[k] <= rl + edge and c[k] > o[k] and c[k] > rl + edge:
                    sig = (1, rl - buf, rh - edge, "range")
                elif h[k] >= rh - edge and c[k] < o[k] and c[k] < rh - edge:
                    sig = (-1, rh + buf, rl + edge, "range")
        if sig is None:
            k += 1
            continue
        d, stop, exit_, kind = sig
        res = simulate(ctx, k, d, stop, exit_, ema, qty, slip)
        if res is None:
            k += 1
            continue
        r_net, net, j = res
        out.append((ctx.day, r_net, net, {"kind": kind, "read": r}))
        k = max(j, k + 1)                                         # one trade at a time
    return out


def simulate(ctx, k: int, d: int, stop: float, exit_, ema, qty: int, slip: float):
    """Entry at the next open; stop first inside a candle; 'trail' = exit at the next open after a close back over
    EMA 21; a number = take profit there. Flat at 15:15. Returns (R, rupees, index of the exit candle)."""
    b, t = ctx.bars, B._times(ctx.bars)
    j0 = k + 1
    if j0 >= len(b) or t[j0] >= B.EXIT_TIME:
        return None
    o, h, lo, c = (b[x].to_numpy(float) for x in ("open", "high", "low", "close"))
    entry = o[j0] + d * slip
    risk = (entry - stop) * d
    if risk <= 0:
        return None
    px, j = None, j0
    for j in range(j0, len(b)):
        if t[j] >= B.EXIT_TIME:
            px = o[j] - d * slip
            break
        if (lo[j] <= stop) if d == 1 else (h[j] >= stop):
            gap = (o[j] < stop) if d == 1 else (o[j] > stop)
            px = (o[j] if gap else stop) - d * slip
            break
        if exit_ == "trail":
            if not np.isnan(ema[j]) and (c[j] - ema[j]) * d < 0 and j + 1 < len(b):
                px, j = o[j + 1] - d * slip, j + 1
                break
        elif (h[j] >= exit_) if d == 1 else (lo[j] <= exit_):
            px = exit_ - d * slip
            break
    if px is None:
        px = c[-1] - d * slip
    gross = (px - entry) * d * qty
    buy, sell = (entry, px) if d == 1 else (px, entry)
    net = gross - B.futures_charges(buy * qty, sell * qty, ctx.day)["total"]
    return net / (risk * qty), net, j


def report(ctxs, intraday, qty: int) -> dict:
    ema = pd.Series(I.ema(intraday["close"].astype(float).to_numpy(), 21), index=intraday.index)
    n = len(ctxs)
    a, b = int(n * 0.60), int(n * 0.85)
    part = {c.day: ("discovery" if i < a else "confirmation" if i < b else "holdout") for i, c in enumerate(ctxs)}
    conf_days = sum(1 for p in part.values() if p == "confirmation") or 1
    alpha = 0.05 / len(SETTINGS)
    rows = []
    for name, st in SETTINGS.items():
        t1 = [x for ctx in ctxs for x in day_trades(ctx, ema, st, qty, 1.0)]
        t2 = [x for ctx in ctxs for x in day_trades(ctx, ema, st, qty, 2.0) if part[ctx.day] == "confirmation"]
        sel = {p: [x for x in t1 if part[x[0]] == p] for p in ("discovery", "confirmation", "holdout")}
        sd, sc, s2 = X.stats(sel["discovery"]), X.stats(sel["confirmation"]), X.stats(t2)
        by = {}
        for kind in ("pullback", "breakout", "range"):
            by[kind] = X.stats([x for x in sel["confirmation"] if x[3]["kind"] == kind])
        checks = {"made money in discovery": sd.get("avg_r", -1) > 0, "positive in confirmation": sc.get("avg_r", -1) > 0,
                  "positive at double slippage": s2.get("avg_r", -1) > 0, f"p < {alpha:.4f}": sc.get("p", 1) < alpha,
                  "100+ confirmation trades": sc["trades"] >= 100}
        ok = all(checks.values())
        hold = X.stats(sel["holdout"]) if ok else None
        rows.append({"setting": name, "discovery": sd, "confirmation": sc, "confirmation_2x": s2, "by_kind": by,
                     "per_day": sc["trades"] / conf_days, "checks": checks, "passed_confirmation": ok,
                     "holdout": hold, "passed": bool(ok and hold and hold.get("avg_r", -1) > 0)})
    return {"settings": rows, "alpha": alpha, "days": n}


def run(iid, daily, intraday, qty, log=print) -> dict:
    ctxs = B.build_contexts(daily, intraday)
    log(f"{iid}: reading the market over {len(ctxs)} days at 3 settings…")
    return {"generated_at": datetime.now(IST).isoformat(timespec="seconds"), **report(ctxs, intraday, qty)}


def markdown(iid, rep) -> str:
    L = [f"# Read first, then enter: {iid}", "", f"{rep['days']:,} days · p must be below {rep['alpha']:.4f}", "",
         "| Setting | Trades per day | Discovery R | Confirmation R | At 2x | Win rate | Pullback R | Breakout R | Range R | Holdout R | Result |",
         "|---|---|---|---|---|---|---|---|---|---|---|"]
    for r in rep["settings"]:
        c, h, k = r["confirmation"], r["holdout"] or {}, r["by_kind"]
        res = "PASS" if r["passed"] else ("failed holdout" if r["passed_confirmation"] else
                                          "failed: " + ", ".join(x for x, ok in r["checks"].items() if not ok))
        L.append(f"| {r['setting']} | {r['per_day']:.1f} | {r['discovery'].get('avg_r', 0):+.3f} | {c.get('avg_r', 0):+.3f} | "
                 f"{r['confirmation_2x'].get('avg_r', 0):+.3f} | {100 * c.get('win_rate', 0):.0f}% | "
                 f"{k['pullback'].get('avg_r', 0):+.2f} ({k['pullback']['trades']}) | {k['breakout'].get('avg_r', 0):+.2f} "
                 f"({k['breakout']['trades']}) | {k['range'].get('avg_r', 0):+.2f} ({k['range']['trades']}) | "
                 f"{h.get('avg_r', 0):+.3f} | {res} |")
    return "\n".join(L)


def summary(reps: dict) -> str:
    L = ["📖 Read first, then enter (12 years, pre-registered 14 Dec 2026). Today's desk for comparison: "
         "about 7-8 cards a day per index, -0.29R (NIFTY) / -0.24R (BANKNIFTY) each."]
    for iid, rep in reps.items():
        if "error" in rep:
            L.append(f"{iid}: not run ({rep['error'][:100]})")
            continue
        L.append(f"{iid}:")
        for r in rep["settings"]:
            c = r["confirmation"]
            L.append(f"  {r['setting']}: {r['per_day']:.1f} trades a day, {c.get('avg_r', 0):+.2f}R each "
                     f"(win {100 * c.get('win_rate', 0):.0f}%) → {'PASS' if r['passed'] else 'not proven'}")
    ok = [f"{i} {r['setting']}" for i, rep in reps.items() if "error" not in rep for r in rep["settings"] if r["passed"]]
    L.append("Verdict: " + ("passed: " + ", ".join(ok) + ". Pick the setting you want; nothing changes until you do."
                            if ok else "no setting passed every check. Compare each row with today's desk before deciding."))
    return "\n".join(L)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--id", choices=["NIFTY50", "BANKNIFTY"])
    ap.add_argument("--no-telegram", action="store_true")
    a = ap.parse_args(argv)
    from pravin_kite import LocalStore
    st = LocalStore()
    lots = st.meta().get("lot_sizes", {})
    reps = {}
    for iid in ([a.id] if a.id else ["NIFTY50", "BANKNIFTY"]):
        try:
            rep = run(iid, st.load(iid, "day"), st.load(iid, "5minute"), int(lots.get(iid) or 1), log=lambda m: print(m, flush=True))
            OUT.mkdir(parents=True, exist_ok=True)
            (OUT / f"read_{iid}.json").write_text(json.dumps(rep, indent=1, default=str))
            md = markdown(iid, rep)
            (OUT / f"read_{iid}.md").write_text(md)
            print(md, flush=True)
            reps[iid] = rep
        except (ValueError, KeyError) as e:
            reps[iid] = {"error": str(e)}
    text = summary(reps)
    print("\n" + text)
    try:
        import pravin_registry as REG
        for iid, rep in reps.items():
            if "error" not in rep:
                n_ok = sum(r["passed"] for r in rep["settings"])
                REG.record("Read first, then enter", "Trading only in the direction of a market read (trend / range), one "
                           "trade at a time with the EMA 21 trail, makes money", iid, "Kite 5-minute 2015-2026",
                           "3 settings", "VALIDATED FOR PAPER TRADING" if n_ok else "REJECTED", f"{n_ok} passed",
                           report=f"results/read_{iid}.md")
    except Exception as e:
        print("registry:", e)
    if not a.no_telegram:
        try:
            import pravin_notify as NT
            nt = NT.from_env()
            if nt:
                nt.notify(text, loud=False, key=f"read-{datetime.now(IST):%Y%m%d%H%M}", force=True)
        except Exception as e:
            print("telegram:", e)


if __name__ == "__main__":
    main()
