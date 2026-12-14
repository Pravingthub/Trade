"""Break and retest: how level traders actually enter. Pre-registered 14 Dec 2026 before any result was seen.

A level break (a 5-minute close through a level or a zone of levels, exactly as the desk finds them) is NOT
entered on the break candle. The trade waits for price to come back to the broken level within the next
30 minutes (6 candles):
   long  a candle dips to the broken level (within 0.05%) and closes back above it, green: enter at the next open,
         stop just below that candle's low (or the level); old resistance is now support
   short the mirror
   if price closes back through the level by more than 0.05% first, the break failed: no trade

8 versions = entry (on the break candle | on the retest) x levels (all | key only) x trend (any | with EMA 21).
Key levels: CPR top / bottom, pivot, PDH / PDL, the opening range, weekly CPR, previous week's high / low.
Every version rides the EMA 21 trail (best exit in the 14 Dec test) or the stop, flat by 15:15, one trade at a
time per index. Index points with futures charges, entry at the next open.

Judged as always: discovery (first 60% of days) positive; confirmation (next 25%) positive at normal and double
slippage, p below 0.05 / 8, 100+ trades; then the holdout (last 15%) for versions that pass.

    python pravin_retest.py        # both indices; summary to Telegram
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime

import numpy as np
import pandas as pd

import pravin_backtest as B
import pravin_exp as X
import pravin_ind as I
import pravin_live as LV
import pravin_read as RD
from pravin_quant import IST

OUT = B.RESULTS_DIR
RETEST_BARS = 6
BAND_PCT = 0.05
KEY = {"CPR top", "CPR bottom", "Pivot", "PDH", "PDL", "Opening-range high", "Opening-range low",
       "Weekly CPR top", "Weekly CPR bottom", "Weekly pivot", "Prev week high", "Prev week low"}
VARIANTS = [(entry, lv, tr) for entry in ("break", "retest") for lv in ("all", "key") for tr in ("any", "ema21")]


def breaks(ctx, more: dict, key_only: bool) -> list[dict]:
    """Every level break the desk would see that day (zones, cooling, 09:30-15:00), in time order."""
    b = ctx.bars
    if len(b) < 5:
        return []
    c, f = ctx.cpr, ctx.pivots
    base = {"CPR top": c.top, "CPR bottom": c.bottom, "Pivot": c.pivot, "R1": f.r1, "S1": f.s1, "R2": f.r2, "S2": f.s2,
            "PDH": float(ctx.prev["high"]), "PDL": float(ctx.prev["low"])}
    times = B._times(b)
    mem, out = {}, []
    for k in range(1, len(b)):
        if not (LV.REACT_FROM <= times[k] <= LV.REACT_UNTIL):
            continue
        lv = {**{n: float(v) for n, v in more.items() if v}, **base}
        if k >= 3:
            lv["Opening-range high"], lv["Opening-range low"] = float(b["high"].iloc[:3].max()), float(b["low"].iloc[:3].min())
        if key_only:
            lv = {n: v for n, v in lv.items() if n in KEY}
        close = float(b["close"].iloc[k])
        for name, (kk, price) in list(mem.items()):
            if abs(close - price) / price * 100 >= LV.REARM_PCT and (k - kk) * 5 >= LV.REACT_GAP_MIN:
                mem.pop(name)
        armed = {n: v for n, v in lv.items() if n not in mem}
        for e in LV.level_reactions(b.iloc[: k + 1], armed):
            for m in e.get("members", [e["level"]]):
                mem[m] = (k, e["price"])
            if e["kind"] in ("break_up", "break_down"):
                out.append({"k": k, "d": e["direction"], "L": e["price"], "stop": e["stop"]})
    return out


def entries(ctx, evs: list[dict], how: str) -> list[tuple]:
    """(signal candle, direction, stop) for each break: the break candle itself, or its retest."""
    if how == "break":
        return [(e["k"], e["d"], e["stop"]) for e in evs]
    b = ctx.bars
    o, h, lo, c = (b[x].to_numpy(float) for x in ("open", "high", "low", "close"))
    t = B._times(b)
    out = []
    for e in evs:
        d, L = e["d"], e["L"]
        band = L * BAND_PCT / 100
        buf = L * LV.REACT_BUF_PCT / 100
        for m in range(e["k"] + 1, min(len(b), e["k"] + 1 + RETEST_BARS)):
            if t[m] > RD.LAST_ENTRY:
                break
            if (c[m] < L - band) if d == 1 else (c[m] > L + band):
                break                                          # the break failed before any retest
            if d == 1 and lo[m] <= L + band and c[m] > L and c[m] > o[m]:
                out.append((m, 1, min(lo[m], L) - buf))
                break
            if d == -1 and h[m] >= L - band and c[m] < L and c[m] < o[m]:
                out.append((m, -1, max(h[m], L) + buf))
                break
    return sorted(out)


def day_trades(ctx, evs, ema: np.ndarray, how: str, trend: str, qty: int, slip: float) -> list[tuple]:
    c = ctx.bars["close"].to_numpy(float)
    out, free_at = [], -1
    for m, d, stop in entries(ctx, evs, how):
        if m <= free_at:
            continue                                          # one trade at a time
        if trend == "ema21" and (np.isnan(ema[m]) or (c[m] > ema[m]) != (d == 1)):
            continue
        res = RD.simulate(ctx, m, d, stop, "trail", ema, qty, slip)
        if res is None:
            continue
        r, net, j = res
        out.append((ctx.day, r, net, {}))
        free_at = j
    return out


def report(ctxs, daily, intraday, iid, qty: int, log=print) -> dict:
    ema_s = pd.Series(I.ema(intraday["close"].astype(float).to_numpy(), 21), index=intraday.index)
    dd = B._date_index(daily)
    n = len(ctxs)
    a, b = int(n * 0.60), int(n * 0.85)
    part = {c.day: ("discovery" if i < a else "confirmation" if i < b else "holdout") for i, c in enumerate(ctxs)}
    conf_days = sum(1 for p in part.values() if p == "confirmation") or 1
    ev = {"all": {}, "key": {}}
    for i, ctx in enumerate(ctxs):
        try:
            more = I.all_levels(dd, ctx.day, iid, float(ctx.prev["close"]))
        except Exception:
            more = {}
        for lv in ("all", "key"):
            ev[lv][ctx.day] = breaks(ctx, more, lv == "key")
        if i and i % 500 == 0:
            log(f"  {i}/{n} days…")
    emas = {ctx.day: ema_s.reindex(ctx.bars.index).to_numpy(float) for ctx in ctxs}
    alpha = 0.05 / len(VARIANTS)
    rows = []
    for how, lv, tr in VARIANTS:
        t1 = [x for ctx in ctxs for x in day_trades(ctx, ev[lv][ctx.day], emas[ctx.day], how, tr, qty, 1.0)]
        t2 = [x for ctx in ctxs if part[ctx.day] == "confirmation"
              for x in day_trades(ctx, ev[lv][ctx.day], emas[ctx.day], how, tr, qty, 2.0)]
        sel = {p: [x for x in t1 if part[x[0]] == p] for p in ("discovery", "confirmation", "holdout")}
        sd, sc, s2 = X.stats(sel["discovery"]), X.stats(sel["confirmation"]), X.stats(t2)
        checks = {"made money in discovery": sd.get("avg_r", -1) > 0, "positive in confirmation": sc.get("avg_r", -1) > 0,
                  "positive at double slippage": s2.get("avg_r", -1) > 0, f"p < {alpha:.4f}": sc.get("p", 1) < alpha,
                  "100+ confirmation trades": sc["trades"] >= 100}
        ok = all(checks.values())
        hold = X.stats(sel["holdout"]) if ok else None
        rows.append({"entry": how, "levels": lv, "trend": tr, "discovery": sd, "confirmation": sc, "confirmation_2x": s2,
                     "per_day": sc["trades"] / conf_days, "checks": checks, "passed_confirmation": ok, "holdout": hold,
                     "passed": bool(ok and hold and hold.get("avg_r", -1) > 0)})
    rows.sort(key=lambda r: (not r["passed"], -(r["confirmation"].get("avg_r") or -9)))
    return {"variants": rows, "alpha": alpha, "days": n}


NAMES = {"break": "on the break", "retest": "on the retest", "all": "all levels", "key": "key levels",
         "any": "any direction", "ema21": "with EMA 21"}


def label(r) -> str:
    return f"{NAMES[r['entry']]}, {NAMES[r['levels']]}, {NAMES[r['trend']]}"


def markdown(iid, rep) -> str:
    L = [f"# Break and retest: {iid}", "", f"{rep['days']:,} days · p must be below {rep['alpha']:.4f}", "",
         "| Version | Trades per day | Discovery R | Confirmation R | At 2x | Win rate | Holdout R | Result |",
         "|---|---|---|---|---|---|---|---|"]
    for r in rep["variants"]:
        c, h = r["confirmation"], r["holdout"] or {}
        res = "PASS" if r["passed"] else ("failed holdout" if r["passed_confirmation"] else
                                          "failed: " + ", ".join(k for k, ok in r["checks"].items() if not ok))
        L.append(f"| {label(r)} | {r['per_day']:.1f} | {r['discovery'].get('avg_r', 0):+.3f} | {c.get('avg_r', 0):+.3f} | "
                 f"{r['confirmation_2x'].get('avg_r', 0):+.3f} | {100 * c.get('win_rate', 0):.0f}% | {h.get('avg_r', 0):+.3f} | {res} |")
    return "\n".join(L)


def summary(reps: dict) -> str:
    L = ["🎯 Break and retest (12 years, pre-registered 14 Dec 2026). Best so far: level cards with EMA 21 and the trail, "
         "-0.15R (NIFTY) / -0.14R (BANKNIFTY) per trade."]
    for iid, rep in reps.items():
        if "error" in rep:
            L.append(f"{iid}: not run ({rep['error'][:100]})")
            continue
        L.append(f"{iid}:")
        for r in rep["variants"][:8]:
            c = r["confirmation"]
            L.append(f"  {label(r)}: {r['per_day']:.1f}/day, {c.get('avg_r', 0):+.2f}R (win {100 * c.get('win_rate', 0):.0f}%)"
                     + (" → PASS" if r["passed"] else ""))
    ok = [f"{i}: {label(r)}" for i, rep in reps.items() if "error" not in rep for r in rep["variants"] if r["passed"]]
    L.append("Verdict: " + ("passed: " + "; ".join(ok) + ". Nothing changes on the desk until you decide." if ok else
                            "no version passed every check."))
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
            daily, intra = st.load(iid, "day"), st.load(iid, "5minute")
            ctxs = B.build_contexts(daily, intra)
            print(f"{iid}: finding every level break over {len(ctxs)} days…", flush=True)
            rep = {"generated_at": datetime.now(IST).isoformat(timespec="seconds"),
                   **report(ctxs, daily, intra, iid, int(lots.get(iid) or 1), log=lambda m: print(m, flush=True))}
            OUT.mkdir(parents=True, exist_ok=True)
            (OUT / f"retest_{iid}.json").write_text(json.dumps(rep, indent=1, default=str))
            md = markdown(iid, rep)
            (OUT / f"retest_{iid}.md").write_text(md)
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
                n_ok = sum(r["passed"] for r in rep["variants"])
                REG.record("Break and retest", "Entering a level break on the retest that holds (key levels, with the trend, "
                           "EMA 21 trail) makes money", iid, "Kite 5-minute 2015-2026", f"{len(VARIANTS)} versions",
                           "VALIDATED FOR PAPER TRADING" if n_ok else "REJECTED", f"{n_ok} passed",
                           report=f"results/retest_{iid}.md")
    except Exception as e:
        print("registry:", e)
    if not a.no_telegram:
        try:
            import pravin_notify as NT
            nt = NT.from_env()
            if nt:
                nt.notify(text, loud=False, key=f"retest-{datetime.now(IST):%Y%m%d%H%M}", force=True)
        except Exception as e:
            print("telegram:", e)


if __name__ == "__main__":
    main()
