"""Vriddhi 2.0 experiments 1 and 3, pre-registered on 8 Dec 2026 before any result was seen.

EXPERIMENT 1  regime-conditioned expectancy of existing signals          python pravin_exp.py regimes
  Hypothesis: at least one existing signal has positive net expectancy inside a regime defined
  BEFORE the signal, even though it loses unconditionally (trend days reward breakouts and punish
  fades; calm days the opposite).
  Signals (5, fixed): CPR rejection, narrow-CPR open, inside-break, 15-minute opening-range
    breakout (hold to 15:15), R1/S1 rejection 09:30-11:30 (index points, hold to 15:15).
  Regimes (4 dimensions x 3 buckets, one dimension at a time): yesterday's India VIX percentile
    over the previous 60 sessions; range efficiency of the last 5 sessions (|net move| / total
    movement); size of today's opening gap; CPR width rank. Buckets = tertiles of the DISCOVERY years.
  60 cells. Split by date 60 / 25 / 15 (discovery, confirmation, holdout opened once at the end).
  A cell passes when: >= 50 discovery and >= 30 confirmation trades; positive in confirmation at
  normal AND double slippage; one-sided p < 0.05 / 60; at least +0.10R better than the same signal
  unconditionally in confirmation; better than 95% of random same-size samples of that signal's
  confirmation trades; positive in at least 2 confirmation years; then positive in the holdout.

EXPERIMENT 3  implied versus realised: is the morning straddle cheap or dear?   python pravin_exp.py ivrv
  Hypothesis: the ATM straddle bought at 09:20 implies a move to 15:15. When that implied move is
  in its cheapest fifth versus the moves of the last 20 sessions, BUYING the straddle pays after
  costs; when in its dearest fifth, SELLING pays (research only: you trade as a buyer).
  Implied move (an ESTIMATE from traded prices, not quotes): straddle price x sqrt(minutes 09:20 to
    15:15 / trading minutes left to expiry). Ratio = implied move / average |09:20 -> 15:15 move| of
    the 20 previous sessions. Quintile thresholds from discovery only.
  Cells: long straddle in the cheapest fifth; short straddle and iron fly (wings 4 strikes) in the
    dearest fifth; each for every day and for days to expiry 0, 1, 2, 3+; two exits (hold to 15:15,
    or a 50% stop on the whole position; the iron fly holds). 25 cells.
  Split by fixed dates: discovery to 30 Jun 2024, confirmation 1 Jul 2024 - 30 Sep 2025, holdout
    from 1 Oct 2025 (opened once). Before / after SEBI's 20 Nov 2024 expiry rules reported apart.
  Pass as experiment 1 (p < 0.05 / 25, +0.10R over the same structure every day, positive in both
  halves of confirmation), with the worst day and worst week reported beside the average.

Both: Zerodha charges and the modelled option spread (normal and double); read-only research;
results/exp1_<INDEX>.json/.md, results/exp3_<INDEX>.json/.md, a registry row and a Telegram summary.
"""
from __future__ import annotations

import argparse
import json
import math
from collections import defaultdict
from datetime import date, datetime, time

import numpy as np

import pravin_backtest as B
import pravin_lab as LAB
from pravin_quant import IST

OUT = B.RESULTS_DIR
SEED = 11


# ====================================================================== shared statistics
def p_one_sided(r) -> float:
    r = np.asarray(r, float)
    if len(r) < 2:
        return 1.0
    sd = float(r.std(ddof=1))
    if sd == 0:
        return 0.0 if r.mean() > 0 else 1.0
    return 0.5 * math.erfc(float(r.mean()) / (sd / math.sqrt(len(r))) / math.sqrt(2))


def beats_random(cell: np.ndarray, pool: np.ndarray, reps: int = 2000, seed: int = SEED) -> float:
    """Share of random same-size samples of the pool whose mean is below the cell's mean."""
    if len(cell) == 0 or len(pool) < len(cell):
        return 0.0
    rng = np.random.default_rng(seed)
    means = np.array([rng.choice(pool, len(cell), replace=False).mean() for _ in range(reps)])
    return float((means < cell.mean()).mean())


def stats(trades) -> dict:
    if not trades:
        return {"trades": 0}
    r = np.array([t[1] for t in trades])
    rs = np.array([t[2] for t in trades])
    wins, losses = rs[rs > 0], rs[rs < 0]
    return {"trades": len(r), "avg_r": float(r.mean()), "rupees": float(rs.sum()),
            "win_rate": float((rs > 0).mean()), "profit_factor": float(wins.sum() / -losses.sum()) if len(losses) else None,
            "worst_trade_rs": float(rs.min()), "p": p_one_sided(r)}


# ====================================================================== experiment 1
def find_rej_r1s1(ctx, p):
    """A red 5-minute candle that reaches R1 and closes back below it (short), or the mirror at S1."""
    f = LAB.feats(ctx)
    buf = LAB.BUFFER_PCT / 100
    r1, s1 = float(ctx.pivots.r1), float(ctx.pivots.s1)
    for k in range(f["n"]):
        if not (time(9, 30) <= f["t"][k] <= time(11, 30)):
            continue
        o, h, lo, c = f["o"][k], f["h"][k], f["l"][k], f["c"][k]
        if h >= r1 > c and c < o:
            return LAB._setup(k, -1, c, h * (1 + buf), 10.0)
        if lo <= s1 < c and c > o:
            return LAB._setup(k, 1, c, lo * (1 - buf), 10.0)
    return None


def signals():
    live = {s.id: s for s in B.STRATEGIES}
    orb = next(s for s in LAB.STRATEGIES if s.id == "ORB-15-CLOSE")
    rej = B.Strategy("REJ-R1S1-IDX", "1.0", "R1/S1 rejection 09:30-11:30, hold to 15:15 (index points)",
                     "Fade the first test of R1/S1.", find_rej_r1s1, {"exit": "close", "rr": 10.0})
    return [live["CPR-REJECTION"], live["CPR-NARROW-OPEN"], live["CPR-INSIDE-BREAK"], orb, rej]


def regime_values(ctxs, daily, vix_daily) -> dict:
    """{day: {dimension: value}} using only what was known before the session (and its open)."""
    import bisect
    vd, vdays = {}, []
    if vix_daily is not None and len(vix_daily):
        v = B._date_index(vix_daily)["close"].astype(float)
        days, vals = list(v.index), v.to_numpy()
        for i in range(60, len(vals)):
            vd[days[i]] = float((vals[i - 60:i] < vals[i]).mean())     # VIX on day i vs its previous 60 closes
        vdays = sorted(vd)
    d = B._date_index(daily)
    dd, dc = list(d.index), d["close"].astype(float).to_numpy()
    out = {}
    for ctx in ctxs:
        x = {"vix": None, "efficiency": None}
        j = bisect.bisect_left(vdays, ctx.day) - 1                      # the last VIX day BEFORE this session
        if j >= 0:
            x["vix"] = vd[vdays[j]]
        i = bisect.bisect_left(dd, ctx.day)                             # closes of the 6 sessions before
        if i >= 6:
            c = dc[i - 6:i]
            tot = float(np.abs(np.diff(c)).sum())
            x["efficiency"] = abs(c[-1] - c[0]) / tot if tot else None
        pc = float(ctx.prev["close"])
        x["gap"] = abs(float(ctx.bars["open"].iloc[0]) - pc) / pc
        x["cpr_width"] = ctx.width_pct_rank
        out[ctx.day] = x
    return out


DIMENSIONS = ("vix", "efficiency", "gap", "cpr_width")
BUCKETS = ("low", "mid", "high")


def tertiles(values: list[float]) -> tuple[float, float] | None:
    v = [x for x in values if x is not None]
    if len(v) < 30:
        return None
    return float(np.percentile(v, 100 / 3)), float(np.percentile(v, 200 / 3))


def bucket(x, th) -> str | None:
    if x is None or th is None:
        return None
    return "low" if x <= th[0] else ("mid" if x <= th[1] else "high")


def experiment1(daily, intraday, qty: int, vix_daily=None, log=print) -> dict:
    ctxs = B.build_contexts(daily, intraday)
    if len(ctxs) < 300:
        raise ValueError(f"only {len(ctxs)} sessions")
    reg = regime_values(ctxs, daily, vix_daily)
    n = len(ctxs)
    a, b = int(n * 0.60), int(n * 0.85)
    disc_days = {c.day for c in ctxs[:a]}
    conf_days = {c.day for c in ctxs[a:b]}
    hold_days = {c.day for c in ctxs[b:]}
    th = {dim: tertiles([reg[d].get(dim) for d in disc_days]) for dim in DIMENSIONS}
    tests = len(signals()) * len(DIMENSIONS) * len(BUCKETS)
    alpha = 0.05 / tests
    cells = []
    for s in signals():
        log(f"  {s.id}…")
        t1 = [(t.day, float(t.r_net), float(t.net)) for t in LAB.run_rule(s, ctxs, qty, 1.0)]
        t2 = [(t.day, float(t.r_net), float(t.net)) for t in LAB.run_rule(s, ctxs, qty, 2.0)]
        conf_all = np.array([r for d, r, _ in t1 if d in conf_days])
        uncond = stats([t for t in t1 if t[0] in conf_days])
        for dim in DIMENSIONS:
            for bk in BUCKETS:
                def inb(d, dim=dim, bk=bk):
                    return bucket(reg.get(d, {}).get(dim), th[dim]) == bk
                dsc = [t for t in t1 if t[0] in disc_days and inb(t[0])]
                cnf = [t for t in t1 if t[0] in conf_days and inb(t[0])]
                cnf2 = [t for t in t2 if t[0] in conf_days and inb(t[0])]
                sd, sc, sc2 = stats(dsc), stats(cnf), stats(cnf2)
                years = defaultdict(float)
                for d, r, _ in cnf:
                    years[d.year] += r
                cell = {"signal": s.id, "name": s.name, "dimension": dim, "bucket": bk,
                        "threshold": th[dim], "discovery": sd, "confirmation": sc, "confirmation_2x": sc2,
                        "unconditional_confirmation": uncond, "years_positive": sum(1 for v in years.values() if v > 0),
                        "years": len(years)}
                checks = {}
                if sd["trades"] >= 50 and sd.get("avg_r", 0) > 0:
                    r = np.array([x[1] for x in cnf])
                    checks = {"30+ confirmation trades": sc["trades"] >= 30,
                              "positive in confirmation": sc.get("avg_r", -1) > 0,
                              "positive at double slippage": sc2.get("avg_r", -1) > 0,
                              f"p < {alpha:.5f}": sc.get("p", 1) < alpha,
                              "+0.10R over unconditional": sc.get("avg_r", -9) - uncond.get("avg_r", 0) >= 0.10,
                              "beats 95% of random samples": beats_random(r, conf_all) >= 0.95,
                              "positive in 2+ years": cell["years_positive"] >= 2}
                    cell["stage"] = "confirmation"
                else:
                    cell["stage"] = "discovery"
                    checks = {"50+ discovery trades and positive": False}
                cell["checks"] = checks
                cell["passed_confirmation"] = bool(checks) and all(checks.values())
                if cell["passed_confirmation"]:                         # the holdout, opened once, for passes only
                    hd = stats([t for t in t1 if t[0] in hold_days and inb(t[0])])
                    cell["holdout"] = hd
                    cell["passed"] = hd.get("avg_r", -1) > 0
                else:
                    cell["passed"] = False
                cells.append(cell)
    cells.sort(key=lambda c: (not c["passed"], not c["passed_confirmation"], -(c["confirmation"].get("avg_r") or -9)))
    return {"experiment": 1, "generated_at": datetime.now(IST).isoformat(timespec="seconds"), "sessions": n,
            "periods": {"discovery": [str(ctxs[0].day), str(ctxs[a - 1].day)],
                        "confirmation": [str(ctxs[a].day), str(ctxs[b - 1].day)],
                        "holdout": [str(ctxs[b].day), str(ctxs[-1].day)]},
            "tests": tests, "alpha": alpha, "thresholds": th, "cells": cells,
            "passed": [f"{c['signal']} · {c['dimension']} {c['bucket']}" for c in cells if c["passed"]]}


def exp1_markdown(iid, rep) -> str:
    L = [f"# Experiment 1: regime-conditioned signals, {iid}", "",
         f"{rep['sessions']} sessions · {rep['tests']} cells · p must be below {rep['alpha']:.5f} · periods {rep['periods']}", "",
         "| Signal | Regime | Discovery trades | Discovery R | Confirmation trades | Confirmation R | At 2x | Unconditional R | Holdout R | Result |",
         "|---|---|---|---|---|---|---|---|---|---|"]
    for c in rep["cells"]:
        d, k, k2, u = c["discovery"], c["confirmation"], c["confirmation_2x"], c["unconditional_confirmation"]
        h = c.get("holdout") or {}
        res = "PASS" if c["passed"] else ("failed holdout" if c["passed_confirmation"] else
                                          ("failed: " + ", ".join(n for n, ok in c["checks"].items() if not ok)))
        L.append(f"| {c['signal']} | {c['dimension']} {c['bucket']} | {d['trades']} | {d.get('avg_r', 0):+.2f} | {k['trades']} | "
                 f"{k.get('avg_r', 0):+.2f} | {k2.get('avg_r', 0):+.2f} | {u.get('avg_r', 0):+.2f} | "
                 f"{h.get('avg_r', 0):+.2f} | {res[:90]} |")
    return "\n".join(L)


# ====================================================================== experiment 3
EXP3_DISC_END, EXP3_CONF_END = date(2024, 6, 30), date(2025, 9, 30)
SEBI_RULES = date(2024, 11, 20)
ENTRY_M = 5                       # 09:20
WINGS = 4


def _minutes_to_expiry(day: date, expiry: date, is_session) -> int:
    """Trading minutes from 09:20 today to 15:30 on expiry day."""
    d, n = day, 0
    while d < expiry:
        d = date.fromordinal(d.toordinal() + 1)
        if is_session(d):
            n += 1
    return 370 + n * 375


def straddle_trade(day, sym, kind: str, exit_: str, qty: int, mult: float, PR):
    """kind: long | short | fly. Entry at the 09:20 minute's open; out at 15:15 or the stop."""
    e = ENTRY_M
    step = PR.STEP[sym]
    k = round(day.s_c[e - 1] / step) * step
    legs = [day.leg(k, "CE", e), day.leg(k, "PE", e)]
    if any(x is None for x in legs):
        return None
    wings = []
    if kind == "fly":
        wings = [day.leg(k + WINGS * step, "CE", e), day.leg(k - WINGS * step, "PE", e)]
        if any(x is None for x in wings):
            return None
    side = 1 if kind == "long" else -1
    px0 = [float(x["o"][e]) for x in legs]
    entry = sum(p + side * PR.slip(p, mult) for p in px0)
    if entry <= 2:
        return None
    stop_lvl = entry * (0.5 if side == 1 else 1.5)
    xm, reason = PR.EXIT_M, "time"
    if exit_ == "STOP50":
        for m in range(e + 1, PR.EXIT_M + 1):
            v = sum(float(x["c"][m]) for x in legs)
            if (side == 1 and v <= stop_lvl) or (side == -1 and v >= stop_lvl):
                xm, reason = m, "stop"
                break
    out = sum(float(x["c"][xm]) - side * PR.slip(float(x["c"][xm]), mult) for x in legs)
    out = max(out, 0.05)
    gross = (out - entry) * side * qty
    if side == 1:
        charges = sum(B.options_charges(b * qty, s * qty, day.day)["total"]
                      for b, s in zip([p + PR.slip(p, mult) for p in px0],
                                      [float(x["c"][xm]) - PR.slip(float(x["c"][xm]), mult) for x in legs]))
        risk = entry * (0.5 if exit_ == "STOP50" else 1.0)
    else:
        charges = sum(B.options_charges(float(x["c"][xm]) * qty, p * qty, day.day)["total"] for x, p in zip(legs, px0))
        risk = entry * 0.5
    for w in wings:                                                    # bought wings, held to 15:15
        paid = float(w["o"][e]) + PR.slip(float(w["o"][e]), mult)
        back = max(float(w["c"][PR.EXIT_M]) - PR.slip(float(w["c"][PR.EXIT_M]), mult), 0.0)
        gross += (back - paid) * qty
        charges += B.options_charges(paid * qty, back * qty, day.day)["total"]
    net = gross - charges
    return (day.day, net / (risk * qty), net, reason)


def experiment3(iid: str, qty: int, is_session, log=print) -> dict:
    import pravin_premium as PR
    sym = PR.SYMS[iid]
    days = PR.load_days(sym)
    if len(days) < 150:
        raise ValueError(f"only {len(days)} sessions of option prices")
    moves, feat = [], {}
    for d in days:
        s0, s1 = float(d.s_c[ENTRY_M]), float(d.s_c[PR.EXIT_M])
        step = PR.STEP[sym]
        k = round(float(d.s_c[ENTRY_M - 1]) / step) * step
        ce, pe = d.leg(k, "CE", ENTRY_M), d.leg(k, "PE", ENTRY_M)
        past = moves[-20:]
        if ce is not None and pe is not None and len(past) == 20:
            S = float(ce["o"][ENTRY_M]) + float(pe["o"][ENTRY_M])
            implied = S * math.sqrt(355 / _minutes_to_expiry(d.day, d.expiry, is_session))
            feat[d.day] = {"ratio": implied / float(np.mean(past)) if np.mean(past) > 0 else None,
                           "dte": sum(1 for x in range(d.day.toordinal() + 1, d.expiry.toordinal() + 1)
                                      if is_session(date.fromordinal(x))),
                           "implied": implied, "realised": abs(s1 - s0)}
        moves.append(abs(s1 - s0))
    disc = [d for d in days if d.day <= EXP3_DISC_END]
    q = [feat[d.day]["ratio"] for d in disc if d.day in feat and feat[d.day]["ratio"] is not None]
    if len(q) < 100:
        raise ValueError("too few discovery days with a straddle price")
    q20, q80 = float(np.percentile(q, 20)), float(np.percentile(q, 80))
    cells_def = []
    for dte in ("all", "0", "1", "2", "3+"):
        for ex in ("HOLD", "STOP50"):
            cells_def.append(("long", "cheap", dte, ex))
            cells_def.append(("short", "dear", dte, ex))
        cells_def.append(("fly", "dear", dte, "HOLD"))
    tests = len(cells_def)
    alpha = 0.05 / tests

    def dte_ok(d, want):
        x = feat[d]["dte"]
        return want == "all" or (want == "3+" and x >= 3) or str(x) == want

    def part(d):
        return "discovery" if d <= EXP3_DISC_END else ("confirmation" if d <= EXP3_CONF_END else "holdout")

    cache = {}

    def trades(kind, ex, mult):
        key = (kind, ex, mult)
        if key not in cache:
            cache[key] = [t for t in (straddle_trade(d, sym, kind, ex, qty, mult, PR) for d in days if d.day in feat)
                          if t is not None]
        return cache[key]
    cells = []
    for kind, cond, dte, ex in cells_def:
        log(f"  {kind} {cond} dte {dte} {ex}…")
        t1, t2 = trades(kind, ex, 1.0), trades(kind, ex, 2.0)

        def sel(ts, which, cond=cond, dte=dte):
            out = []
            for t in ts:
                f = feat.get(t[0])
                if f is None or f["ratio"] is None or part(t[0]) != which or not dte_ok(t[0], dte):
                    continue
                if (cond == "cheap" and f["ratio"] <= q20) or (cond == "dear" and f["ratio"] >= q80):
                    out.append(t)
            return out
        every = [t for t in t1 if part(t[0]) == "confirmation" and t[0] in feat and dte_ok(t[0], dte)]
        dsc, cnf, cnf2 = sel(t1, "discovery"), sel(t1, "confirmation"), sel(t2, "confirmation")
        sd, sc, sc2, se = stats(dsc), stats(cnf), stats(cnf2), stats(every)
        halves = [stats([t for t in cnf if t[0] < date(2025, 2, 15)]), stats([t for t in cnf if t[0] >= date(2025, 2, 15)])]
        pre_post = {"before SEBI rules": stats([t for t in cnf + dsc if t[0] < SEBI_RULES]),
                    "after SEBI rules": stats([t for t in cnf if t[0] >= SEBI_RULES])}
        weeks = defaultdict(float)
        for t in dsc + cnf:
            weeks[t[0].isocalendar()[:2]] += t[2]
        cell = {"structure": kind, "condition": cond, "dte": dte, "exit": ex, "discovery": sd, "confirmation": sc,
                "confirmation_2x": sc2, "every_day_confirmation": se, "halves": halves, "sebi_split": pre_post,
                "worst_week_rs": float(min(weeks.values())) if weeks else None}
        if sd["trades"] >= 30 and sd.get("avg_r", 0) > 0:
            r = np.array([t[1] for t in cnf])
            pool = np.array([t[1] for t in every])
            checks = {"30+ confirmation trades": sc["trades"] >= 30,
                      "positive in confirmation": sc.get("avg_r", -1) > 0,
                      "positive at double slippage": sc2.get("avg_r", -1) > 0,
                      f"p < {alpha:.4f}": sc.get("p", 1) < alpha,
                      "+0.10R over every day": sc.get("avg_r", -9) - se.get("avg_r", 0) >= 0.10,
                      "beats 95% of random days": beats_random(r, pool) >= 0.95,
                      "positive in both halves": all(h.get("avg_r", -1) > 0 for h in halves)}
        else:
            checks = {"30+ discovery trades and positive": False}
        cell["checks"] = checks
        cell["passed_confirmation"] = all(checks.values())
        if cell["passed_confirmation"]:
            cell["holdout"] = stats(sel(t1, "holdout"))
            cell["passed"] = cell["holdout"].get("avg_r", -1) > 0
        else:
            cell["passed"] = False
        cells.append(cell)
    cells.sort(key=lambda c: (not c["passed"], not c["passed_confirmation"], -(c["confirmation"].get("avg_r") or -9)))
    ratios = [f["ratio"] for f in feat.values() if f["ratio"] is not None]
    return {"experiment": 3, "generated_at": datetime.now(IST).isoformat(timespec="seconds"), "sessions": len(days),
            "with_straddle": len(feat), "cheap_below": q20, "dear_above": q80,
            "median_ratio": float(np.median(ratios)) if ratios else None, "tests": tests, "alpha": alpha,
            "cells": cells, "passed": [f"{c['structure']} {c['condition']} dte {c['dte']} {c['exit']}" for c in cells if c["passed"]]}


def exp3_markdown(iid, rep) -> str:
    L = [f"# Experiment 3: is the morning straddle cheap or dear? {iid}", "",
         f"{rep['with_straddle']} sessions with a 09:20 straddle · median implied/realised ratio {rep['median_ratio']:.2f} · "
         f"cheap <= {rep['cheap_below']:.2f}, dear >= {rep['dear_above']:.2f} · {rep['tests']} cells, p < {rep['alpha']:.4f}", "",
         "| Structure | When | Days to expiry | Exit | Discovery trades | Discovery R | Confirmation trades | "
         "Confirmation R | At 2x | Every day R | Worst trade Rs | Result |",
         "|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for c in rep["cells"]:
        d, k, k2, e = c["discovery"], c["confirmation"], c["confirmation_2x"], c["every_day_confirmation"]
        res = "PASS" if c["passed"] else ("failed holdout" if c["passed_confirmation"] else
                                          "failed: " + ", ".join(n for n, ok in c["checks"].items() if not ok))
        L.append(f"| {c['structure']} | {c['condition']} | {c['dte']} | {c['exit']} | {d['trades']} | {d.get('avg_r', 0):+.2f} | "
                 f"{k['trades']} | {k.get('avg_r', 0):+.2f} | {k2.get('avg_r', 0):+.2f} | {e.get('avg_r', 0):+.2f} | "
                 f"{(k.get('worst_trade_rs') or 0):,.0f} | {res[:80]} |")
    return "\n".join(L)


# ====================================================================== summaries and main
def summary(reps: dict) -> str:
    L = ["🧪 Vriddhi 2.0 experiments (pre-registered 8 Dec 2026)"]
    for key, rep in reps.items():
        if "error" in rep:
            L.append(f"{key}: not run ({rep['error'][:100]})")
            continue
        conf = [c for c in rep["cells"] if c.get("passed_confirmation")]
        L.append(f"{key}: {rep['tests']} cells · {len(conf)} passed confirmation · {len(rep['passed'])} passed the holdout")
        best = rep["cells"][0]
        k = best["confirmation"]
        label = (f"{best['signal']} · {best['dimension']} {best['bucket']}" if rep["experiment"] == 1 else
                 f"{best['structure']} straddle, {best['condition']}, dte {best['dte']}, {best['exit']}")
        L.append(f"  best in confirmation: {label}: {k['trades']} trades, {k.get('avg_r', 0):+.2f}R")
    any_pass = any(r.get("passed") for r in reps.values() if "error" not in r)
    L.append("Verdict: a regime/condition passed every check → VALIDATED FOR PAPER TRADING, nothing goes live without you."
             if any_pass else "Verdict: no cell passed. Recorded as REJECTED in the registry.")
    return "\n".join(L)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("experiment", choices=["regimes", "ivrv", "both"])
    ap.add_argument("--id", choices=["NIFTY50", "BANKNIFTY"])
    ap.add_argument("--no-telegram", action="store_true")
    a = ap.parse_args(argv)
    from pravin_kite import LocalStore
    st = LocalStore()
    lots = st.meta().get("lot_sizes", {})
    reps = {}
    ids = [a.id] if a.id else ["NIFTY50", "BANKNIFTY"]
    if a.experiment in ("regimes", "both"):
        try:
            vix = st.load("INDIAVIX", "day")
        except Exception:
            vix = None
        for iid in ids:
            key = f"Exp 1 {iid}"
            print(f"{key}…", flush=True)
            try:
                rep = experiment1(st.load(iid, "day"), st.load(iid, "5minute"), int(lots.get(iid) or 1), vix,
                                  log=lambda m: print(m, flush=True))
                OUT.mkdir(parents=True, exist_ok=True)
                (OUT / f"exp1_{iid}.json").write_text(json.dumps(rep, indent=1, default=str))
                md = exp1_markdown(iid, rep)
                (OUT / f"exp1_{iid}.md").write_text(md)
                print(md, flush=True)
                reps[key] = rep
            except (ValueError, KeyError) as e:
                reps[key] = {"error": str(e)}
    if a.experiment in ("ivrv", "both"):
        from pravin_schedule import trading_calendar
        cal = trading_calendar()
        for iid in ids:
            key = f"Exp 3 {iid}"
            print(f"{key}…", flush=True)
            try:
                rep = experiment3(iid, int(lots.get(iid) or 1), cal.is_session, log=lambda m: print(m, flush=True))
                OUT.mkdir(parents=True, exist_ok=True)
                (OUT / f"exp3_{iid}.json").write_text(json.dumps(rep, indent=1, default=str))
                md = exp3_markdown(iid, rep)
                (OUT / f"exp3_{iid}.md").write_text(md)
                print(md, flush=True)
                reps[key] = rep
            except (ValueError, KeyError) as e:
                reps[key] = {"error": str(e)}
    text = summary(reps)
    print("\n" + text)
    try:
        import pravin_registry as REG
        for key, rep in reps.items():
            if "error" in rep:
                continue
            e1 = rep["experiment"] == 1
            REG.record("Exp 1: regime-conditioned signals" if e1 else "Exp 3: implied vs realised straddle",
                       "An existing signal pays inside a regime defined before it" if e1 else
                       "Buying the 09:20 straddle pays when cheap vs recent moves (selling when dear)",
                       key.split()[-1], "Kite 5-minute 2015-2026 + VIX" if e1 else "HF option prices 2021-2026",
                       f"{rep['tests']} cells", "VALIDATED FOR PAPER TRADING" if rep["passed"] else "REJECTED",
                       f"{len(rep['passed'])} cells passed", holdout_opened="only for confirmation passes",
                       report=f"results/exp{rep['experiment']}_{key.split()[-1]}.md")
    except Exception as e:
        print("registry:", e)
    if not a.no_telegram:
        try:
            import pravin_notify as NT
            nt = NT.from_env()
            if nt:
                nt.notify(text, loud=False, key=f"exp-{datetime.now(IST):%Y%m%d%H%M}", force=True)
        except Exception as e:
            print("telegram:", e)


if __name__ == "__main__":
    main()
