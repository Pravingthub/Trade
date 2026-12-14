"""12-year test of two ideas from the first live week (7-11 Dec 2026), pre-registered 14 Dec 2026:

  1. Level-reaction cards only WITH the EMA 21 trend (a CE card only when the 5-minute close is above
     EMA 21, a PE card only when below). Live week: with 16 cards +0.38R each, against 4 cards -0.45R.
  2. Better targets. Live week: many cards hit a nearby target and then ran 3-4R. Four exits:
       next      the next level (what the desk does today)
       next2     the level after next (2R if there is none)
       2R        a fixed 2 x the risk
       trail     no target: hold until a 5-minute close crosses back over EMA 21, the stop, or 15:15

8 versions (all cards / with EMA 21 only, x 4 exits). The cards are rebuilt exactly as the desk now makes
them: CPR, pivots, R1-S2, PDH / PDL, the opening range, Camarilla, R3 / S3, weekly / monthly CPR and
highs / lows, virgin CPRs and round numbers; a cooling level never hides another level's break.
(OI walls and VWAP are left out: no history for them.)

Judged the same way as every test: first 60% of days (discovery) positive; next 25% (confirmation) positive
at normal and double slippage, p below 0.05 / 8, 100+ cards; then the last 15% (holdout), opened only for
versions that pass. Index points with futures charges, entry at the next candle's open, flat by 15:15.

    python pravin_reactlab.py          # both indices, about 20-30 minutes; summary to Telegram
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime

import pravin_backtest as B
import pravin_exp as X
import pravin_ind as I
import pravin_live as LV
from pravin_quant import IST

OUT = B.RESULTS_DIR
EXITS = ("next", "next2", "2R", "trail")
FILTERS = ("all", "ema21")
VARIANTS = [(f, x) for f in FILTERS for x in EXITS]


def events(ctxs, daily, intraday, iid: str) -> list[dict]:
    """Every card the desk would have sent, with what each exit needs. Computed once, used by every version."""
    import pandas as pd
    ema = pd.Series(I.ema(intraday["close"].astype(float).to_numpy(), 21), index=intraday.index)
    dd = B._date_index(daily)
    out = []
    for ctx in ctxs:
        b = ctx.bars
        if len(b) < 5:
            continue
        c, f = ctx.cpr, ctx.pivots
        base = {"CPR top": c.top, "CPR bottom": c.bottom, "Pivot": c.pivot, "R1": f.r1, "S1": f.s1, "R2": f.r2, "S2": f.s2,
                "PDH": float(ctx.prev["high"]), "PDL": float(ctx.prev["low"])}
        try:
            more = I.all_levels(dd, ctx.day, iid, float(ctx.prev["close"]))
        except Exception:
            more = {}
        times = B._times(b)
        mem: dict = {}
        for k in range(1, len(b)):
            if not (LV.REACT_FROM <= times[k] <= LV.REACT_UNTIL):
                continue
            lv = {**{n: float(v) for n, v in more.items() if v}, **base}
            if k >= 3:
                lv["Opening-range high"], lv["Opening-range low"] = float(b["high"].iloc[:3].max()), float(b["low"].iloc[:3].min())
            close = float(b["close"].iloc[k])
            for name, (kk, price) in list(mem.items()):
                if abs(close - price) / price * 100 >= LV.REARM_PCT and (k - kk) * 5 >= LV.REACT_GAP_MIN:
                    mem.pop(name)
            armed = {n: v for n, v in lv.items() if n not in mem}
            for e in LV.level_reactions(b.iloc[: k + 1], armed):
                for m in e.get("members", [e["level"]]):
                    mem[m] = (k, e["price"])
                d = e["direction"]
                risk = abs(close - e["stop"])
                beyond = sorted(v for v in lv.values() if (v - close) * d >= 0.25 * risk)
                beyond = beyond if d == 1 else beyond[::-1]
                e21 = ema.get(b.index[k])
                out.append({"ctx": ctx, "k": k, "d": d, "stop": e["stop"], "next": e["target"],
                            "next2": beyond[1] if len(beyond) > 1 else close + d * 2 * risk,
                            "2R": close + d * 2 * risk, "with_ema": e21 is not None and (close > float(e21)) == (d == 1),
                            "ema": ema})
    return out


def _trail(ctx, k: int, d: int, stop: float, ema, qty: int, slip: float):
    """Hold until a 5-minute close crosses back over EMA 21 (exit at the next open), the stop, or 15:15."""
    b, t = ctx.bars, B._times(ctx.bars)
    j0 = k + 1
    if j0 >= len(b) or t[j0] >= B.EXIT_TIME:
        return None
    entry = float(b["open"].iloc[j0]) + d * slip
    risk = (entry - stop) * d
    if risk <= 0:
        return None
    exit_px = None
    for j in range(j0, len(b)):
        if t[j] >= B.EXIT_TIME:
            exit_px = float(b["open"].iloc[j]) - d * slip
            break
        o, hi, lo, cl = (float(b[x].iloc[j]) for x in ("open", "high", "low", "close"))
        if (lo <= stop) if d == 1 else (hi >= stop):
            gap = (o < stop) if d == 1 else (o > stop)
            exit_px = (o if gap else stop) - d * slip
            break
        e = ema.get(b.index[j])
        if e is not None and (cl - float(e)) * d < 0 and j + 1 < len(b):
            exit_px = float(b["open"].iloc[j + 1]) - d * slip
            break
    if exit_px is None:
        exit_px = float(b["close"].iloc[-1]) - d * slip
    gross = (exit_px - entry) * d * qty
    buy, sell = (entry, exit_px) if d == 1 else (exit_px, entry)
    net = gross - B.futures_charges(buy * qty, sell * qty, ctx.day)["total"]
    return net / (risk * qty), net


def trades(evs, exit_: str, filt: str, qty: int, slip: float) -> list[tuple]:
    out = []
    for e in evs:
        if filt == "ema21" and not e["with_ema"]:
            continue
        if exit_ == "trail":
            res = _trail(e["ctx"], e["k"], e["d"], e["stop"], e["ema"], qty, slip)
            if res:
                out.append((e["ctx"].day, res[0], res[1], {}))
            continue
        t = B.simulate(e["ctx"], B.Setup(e["k"], e["d"], e["stop"], e[exit_]), "LR", qty, slip)
        if t is not None:
            out.append((e["ctx"].day, float(t.r_net), float(t.net), {}))
    return out


def report(ctxs, evs, qty: int) -> dict:
    n = len(ctxs)
    a, b = int(n * 0.60), int(n * 0.85)
    part = {c.day: ("discovery" if i < a else "confirmation" if i < b else "holdout") for i, c in enumerate(ctxs)}
    alpha = 0.05 / len(VARIANTS)
    rows = []
    for filt, ex in VARIANTS:
        t1, t2 = trades(evs, ex, filt, qty, 1.0), trades(evs, ex, filt, qty, 2.0)
        sel = {p: [x for x in t1 if part[x[0]] == p] for p in ("discovery", "confirmation", "holdout")}
        sd, sc = X.stats(sel["discovery"]), X.stats(sel["confirmation"])
        s2 = X.stats([x for x in t2 if part[x[0]] == "confirmation"])
        checks = {"made money in discovery": sd.get("avg_r", -1) > 0, "positive in confirmation": sc.get("avg_r", -1) > 0,
                  "positive at double slippage": s2.get("avg_r", -1) > 0, f"p < {alpha:.4f}": sc.get("p", 1) < alpha,
                  "100+ confirmation cards": sc["trades"] >= 100}
        ok = all(checks.values())
        hold = X.stats(sel["holdout"]) if ok else None
        rows.append({"filter": filt, "exit": ex, "discovery": sd, "confirmation": sc, "confirmation_2x": s2,
                     "checks": checks, "passed_confirmation": ok, "holdout": hold,
                     "passed": bool(ok and hold and hold.get("avg_r", -1) > 0)})
    rows.sort(key=lambda r: (not r["passed"], -(r["confirmation"].get("avg_r") or -9)))
    return {"variants": rows, "alpha": alpha, "cards": len(evs), "days": n}


def run(iid, daily, intraday, qty, log=print) -> dict:
    ctxs = B.build_contexts(daily, intraday)
    log(f"{iid}: rebuilding every card over {len(ctxs)} days…")
    evs = events(ctxs, daily, intraday, iid)
    log(f"{iid}: {len(evs):,} cards; testing 8 versions…")
    return {"generated_at": datetime.now(IST).isoformat(timespec="seconds"), **report(ctxs, evs, qty)}


NAMES = {"all": "every card", "ema21": "only with EMA 21", "next": "next level", "next2": "level after next",
         "2R": "fixed 2R", "trail": "trail EMA 21"}


def markdown(iid, rep) -> str:
    L = [f"# Level-reaction cards: trend filter and targets, {iid}", "",
         f"{rep['cards']:,} cards over {rep['days']:,} days · p must be below {rep['alpha']:.4f}", "",
         "| Cards | Exit | Discovery R | Confirmation cards | Confirmation R | At 2x | Win rate | Holdout R | Result |",
         "|---|---|---|---|---|---|---|---|---|"]
    for r in rep["variants"]:
        h, c = r["holdout"] or {}, r["confirmation"]
        res = "PASS" if r["passed"] else ("failed holdout" if r["passed_confirmation"] else
                                          "failed: " + ", ".join(k for k, ok in r["checks"].items() if not ok))
        L.append(f"| {NAMES[r['filter']]} | {NAMES[r['exit']]} | {r['discovery'].get('avg_r', 0):+.3f} | {c['trades']} | "
                 f"{c.get('avg_r', 0):+.3f} | {r['confirmation_2x'].get('avg_r', 0):+.3f} | {100 * c.get('win_rate', 0):.0f}% | "
                 f"{h.get('avg_r', 0):+.3f} | {res} |")
    return "\n".join(L)


def summary(reps: dict) -> str:
    L = ["🧪 Trend filter and targets for the level-reaction cards (12 years, pre-registered 14 Dec 2026)"]
    for iid, rep in reps.items():
        if "error" in rep:
            L.append(f"{iid}: not run ({rep['error'][:100]})")
            continue
        v = {(r["filter"], r["exit"]): r for r in rep["variants"]}
        now, best = v[("all", "next")], rep["variants"][0]
        L.append(f"{iid}: {rep['cards']:,} cards. Today's cards: {now['confirmation'].get('avg_r', 0):+.2f}R each. "
                 f"With EMA 21 only: {v[('ema21', 'next')]['confirmation'].get('avg_r', 0):+.2f}R. "
                 f"Best: {NAMES[best['filter']]}, {NAMES[best['exit']]} {best['confirmation'].get('avg_r', 0):+.2f}R "
                 f"→ {'PASS' if best['passed'] else 'not proven'}")
    ok = [(i, r) for i, rep in reps.items() if "error" not in rep for r in rep["variants"] if r["passed"]]
    L.append("Verdict: " + ("passed: " + "; ".join(f"{i} {NAMES[r['filter']]}, {NAMES[r['exit']]}" for i, r in ok)
                            + ". Nothing changes on the desk until you decide." if ok else
                            "nothing passed every check. The cards stay as they are, with the verdict to guide you."))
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
            (OUT / f"reactlab_{iid}.json").write_text(json.dumps(rep, indent=1, default=str))
            md = markdown(iid, rep)
            (OUT / f"reactlab_{iid}.md").write_text(md)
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
                REG.record("Level-reaction cards: EMA 21 filter and targets", "Cards with the EMA 21 trend, or with farther / "
                           "trailing targets, make money", iid, "Kite 5-minute 2015-2026", f"{len(VARIANTS)} versions",
                           "VALIDATED FOR PAPER TRADING" if n_ok else "REJECTED", f"{n_ok} passed", report=f"results/reactlab_{iid}.md")
    except Exception as e:
        print("registry:", e)
    if not a.no_telegram:
        try:
            import pravin_notify as NT
            nt = NT.from_env()
            if nt:
                nt.notify(text, loud=False, key=f"reactlab-{datetime.now(IST):%Y%m%d%H%M}", force=True)
        except Exception as e:
            print("telegram:", e)


if __name__ == "__main__":
    main()
