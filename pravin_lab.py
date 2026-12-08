"""Strategy lab: searches for intraday rules that survive real data, costs and luck.

About 140 rule variants per index, each with a reason behind it (no random rule-mining):

  CANDLE-<FAMILY>-<WHERE>   a candle pattern (pravin_candles) alone, or where it forms at the
                            CPR, the floor pivots (R1/S1/R2/S2), the previous day's high/low, or
                            any of them; optionally only in the direction of the CPR
  ORB-*                     opening-range breakout (15 or 30 min), the side the open favours
  IB-*                      first-hour (initial balance) breakout, optionally with the daily trend
  GAPFADE-*                 a big gap that fails, faded back towards the pivot
  WIDEFADE-*                on a wide-CPR day, R1/S1 touched and rejected, faded towards the pivot
  PULLBACK-*                opened beyond the CPR, came back to test it and held

Every variant is judged the same way, on the same costs and fills as pravin_backtest
(next-bar entry, stop before target inside a candle, exit by 15:15, Zerodha futures charges,
1 point slippage a side):

  1. discovery    first 60% of sessions: at least 30 trades, positive net expectancy, PF > 1
  2. confirmation next 25%, never seen in step 1: the backtest gate (PF > 1.2, net expectancy > 0,
                  survives double slippage, bootstrap 95% interval above zero), PLUS a
                  multiple-testing correction: the more variants reach this step, the stronger
                  the evidence each one needs (Bonferroni on a one-sided t-test of net R)
  3. stability    positive net expectancy in at least 60% of the years it traded (5+ trades)
  4. holdout      last 15%, looked at once, at the end: must still make money after costs

A survivor is a CANDIDATE for paper trading, not approved for money: the live desk then sends
its exact trades marked PAPER CANDIDATE, and your I took it / Skipped buttons record them.
Changing rules after seeing the holdout and running again spends the holdout: the report says
when it was first used.

    python pravin_lab.py                  # both indices (about 5-15 minutes on the server)
    python pravin_lab.py --id BANKNIFTY
"""
from __future__ import annotations

import argparse
import json
import math
from datetime import date, datetime, time
from pathlib import Path

import numpy as np
import pandas as pd

import pravin_backtest as B
import pravin_candles as CD
from pravin_quant import IST

RESULTS_DIR = B.RESULTS_DIR
LEVEL_GROUPS = {"CPR": ("CPR top", "CPR bottom", "Pivot"), "PIVOTS": ("R1", "S1", "R2", "S2"),
                "PREV": ("PDH", "PDL")}
LEVEL_GROUPS["ANY"] = sum(LEVEL_GROUPS.values(), ())
TOUCH_PCT = 0.05          # a candle "at" a level: within 0.05% of it
BUFFER_PCT = 0.03         # stop this far beyond the pattern / level
MIN_RISK_PCT = 0.05       # never a stop closer than this (noise would take it out)
MAX_RISK_PCT = 1.0        # never a stop further than this (not an intraday trade)


# ====================================================================== features
def levels(ctx) -> dict[str, float]:
    c, f, p = ctx.cpr, ctx.pivots, ctx.prev
    return {"CPR top": c.top, "CPR bottom": c.bottom, "Pivot": c.pivot, "R1": f.r1, "S1": f.s1,
            "R2": f.r2, "S2": f.s2, "PDH": p["high"], "PDL": p["low"]}


def feats(ctx) -> dict:
    """Arrays, times and candle patterns for the session so far; cached on the context."""
    n = len(ctx.bars)
    cached = getattr(ctx, "_lab", None)
    if cached is not None and cached["n"] == n:
        return cached
    b = ctx.bars
    o, h, lo, c = (b[x].to_numpy(float) for x in ("open", "high", "low", "close"))
    f = {"n": n, "o": o, "h": h, "l": lo, "c": c, "t": B._times(b) if n else [],
         "pat": [CD.detect(o, h, lo, c, k) for k in range(n)], "lv": levels(ctx)}
    ctx._lab = f
    return f


def _signal_bars(f):
    return [k for k, t in enumerate(f["t"]) if B.FIRST_SIGNAL <= t <= B.LAST_SIGNAL]


def _bounded_stop(entry_ref, stop, d):
    """Keep the stop between MIN_RISK_PCT and MAX_RISK_PCT of price; None if too far."""
    risk = (entry_ref - stop) * d
    lo, hi = entry_ref * MIN_RISK_PCT / 100, entry_ref * MAX_RISK_PCT / 100
    if risk > hi:
        return None
    return entry_ref - d * max(risk, lo)


def _setup(k, d, ref, stop, rr=None, target=None):
    stop = _bounded_stop(ref, stop, d)
    if stop is None:
        return None
    if target is None or (target - ref) * d <= (ref - stop) * d * 0.8:   # a pivot target must be worth it
        target = B._rr_target(ref, stop, d, rr or 1.5)
    return B.Setup(k, d, stop, target)


def _side_ok(ctx, d, close, side):
    return side == "any" or (d == 1 and close > ctx.cpr.pivot) or (d == -1 and close < ctx.cpr.pivot)


# ====================================================================== slower exits
def simulate_exit(ctx, st: B.Setup, sid: str, qty: int, slippage: float, mode: str) -> B.Trade | None:
    """Like pravin_backtest.simulate, but with no fixed target:
      close  keep the stop, otherwise hold to 15:15
      trail  at +1R move the stop to entry, then trail it under (over) the last 3 finished candles
      half   at +1R book half the position, then trail the rest as above
    Stop first when a candle could have hit both; a gap through the stop fills at the open."""
    f = feats(ctx)
    t, o, h, lo, c = f["t"], f["o"], f["h"], f["l"], f["c"]
    k = st.signal_bar + 1
    if k >= f["n"] or t[k] >= B.EXIT_TIME:
        return None
    d = st.direction
    entry = o[k] + d * slippage
    risk = (entry - st.stop) * d
    if risk <= 0:
        return None
    stop, armed = st.stop, False
    exit_px = reason = exit_k = None
    half_px = None
    for j in range(k, f["n"]):
        if t[j] >= B.EXIT_TIME:
            exit_px, reason, exit_k = o[j] - d * slippage, "time", j
            break
        if (lo[j] <= stop) if d == 1 else (h[j] >= stop):
            gap = (o[j] < stop) if d == 1 else (o[j] > stop)
            exit_px, reason, exit_k = (o[j] if gap else stop) - d * slippage, "stop", j
            break
        if mode in ("trail", "half"):
            if not armed and ((h[j] - entry) * d >= risk if d == 1 else (entry - lo[j]) >= risk):
                armed, stop = True, max(stop, entry) if d == 1 else min(stop, entry)
                if mode == "half":
                    half_px = entry + d * risk - d * slippage
            if armed and j - 2 >= k:
                ref = lo[j - 2:j + 1].min() if d == 1 else h[j - 2:j + 1].max()
                stop = max(stop, ref) if d == 1 else min(stop, ref)
    if exit_px is None:
        exit_px, reason, exit_k = c[-1] - d * slippage, "session_end", f["n"] - 1
    extra = 0.0
    if half_px is not None:                       # half booked at +1R: the average exit of the two halves
        exit_px, reason, extra = (half_px + exit_px) / 2, reason + "+half", 20.0 * (1 + B.GST)
    gross = (exit_px - entry) * d * qty
    buy, sell = (entry, exit_px) if d == 1 else (exit_px, entry)
    ch = B.futures_charges(buy * qty, sell * qty, ctx.day)["total"] + extra
    idx = ctx.bars.index
    return B.Trade(sid, ctx.day, d, str(idx[k]), entry, st.stop, float("nan"), str(idx[exit_k]), exit_px, reason, qty,
                   risk, gross, ch, gross - ch, (exit_px - entry) * d / risk, (gross - ch) / (risk * qty),
                   ctx.regime, ctx.width_label)


def run_rule(s: B.Strategy, contexts, qty: int, slippage: float = 1.0) -> list[B.Trade]:
    mode = s.params.get("exit")
    if mode not in ("close", "trail", "half"):
        return B.run(s, contexts, qty, slippage)
    out = []
    for ctx in contexts:
        st = s.find(ctx, s.params)
        if st:
            tr = simulate_exit(ctx, st, s.id, qty, slippage, mode)
            if tr:
                out.append(tr)
    return out


# ====================================================================== rule families
def find_candle(ctx, p) -> B.Setup | None:
    f = feats(ctx)
    bull, bear, kind = CD.FAMILIES[p["family"]]
    names = {bull, bear}
    group = LEVEL_GROUPS.get(p["where"], ())
    tol, buf = TOUCH_PCT / 100, BUFFER_PCT / 100
    for k in _signal_bars(f):
        close = f["c"][k]
        for name, d, plo, phi in f["pat"][k]:
            if name not in names or not _side_ok(ctx, d, close, p.get("side", "any")):
                continue
            if group:
                vals = [f["lv"][g] for g in group]
                if kind == "reversal":
                    hit = any(plo <= L * (1 + tol) and close > L for L in vals) if d == 1 else \
                        any(phi >= L * (1 - tol) and close < L for L in vals)
                else:
                    hit = any(plo <= L < close for L in vals) if d == 1 else any(phi >= L > close for L in vals)
                if not hit:
                    continue
            stop = plo - buf * close if d == 1 else phi + buf * close
            s = _setup(k, d, close, stop, p["rr"])
            if s:
                return s
    return None


def _first_minutes(f, minutes):
    end = (datetime.combine(date.min, time(9, 15)) + pd.Timedelta(minutes=minutes)).time()
    m = [k for k, t in enumerate(f["t"]) if t < end]
    return m, end


def find_orb(ctx, p) -> B.Setup | None:
    f = feats(ctx)
    if p.get("narrow") and not B._is_narrow(ctx, {"narrow_pct": 30}):
        return None
    m, end = _first_minutes(f, p["minutes"])
    if not m or f["n"] <= m[-1] + 1:
        return None
    orh, orl = f["h"][m].max(), f["l"][m].min()
    o, c = f["o"][0], ctx.cpr
    allow = {1, -1} if c.bottom <= o <= c.top else ({1} if o > c.top else {-1})
    for k in _signal_bars(f):
        if f["t"][k] < end:
            continue
        close = f["c"][k]
        if 1 in allow and close > orh:
            return _setup(k, 1, close, orl, p["rr"])
        if -1 in allow and close < orl:
            return _setup(k, -1, close, orh, p["rr"])
    return None


def find_ib(ctx, p) -> B.Setup | None:
    f = feats(ctx)
    m, end = _first_minutes(f, 60)
    if not m or f["n"] <= m[-1] + 1:
        return None
    ibh, ibl = f["h"][m].max(), f["l"][m].min()
    mid = (ibh + ibl) / 2
    for k in _signal_bars(f):
        if f["t"][k] < end:
            continue
        close = f["c"][k]
        if close > ibh and (not p.get("with_trend") or ctx.regime == "trending_bullish"):
            return _setup(k, 1, close, mid, p["rr"])
        if close < ibl and (not p.get("with_trend") or ctx.regime == "trending_bearish"):
            return _setup(k, -1, close, mid, p["rr"])
    return None


def find_gap_fade(ctx, p) -> B.Setup | None:
    f = feats(ctx)
    if f["n"] < 4:
        return None
    pc, o = ctx.prev["close"], f["o"][0]
    gap = (o - pc) / pc * 100
    if abs(gap) < p["gap_pct"] or (p.get("not_narrow") and ctx.width_label == "narrow"):
        return None
    m, end = _first_minutes(f, 15)
    if not m:                                   # session without its opening candles (special sessions)
        return None
    orh, orl = f["h"][m].max(), f["l"][m].min()
    d = -1 if gap > 0 else 1
    for k in _signal_bars(f):
        if f["t"][k] < end:
            continue
        close = f["c"][k]
        if (d == -1 and close < orl) or (d == 1 and close > orh):
            extreme = f["h"][:k + 1].max() if d == -1 else f["l"][:k + 1].min()
            stop = extreme + BUFFER_PCT / 100 * close if d == -1 else extreme - BUFFER_PCT / 100 * close
            return _setup(k, d, close, stop, 1.5, target=ctx.cpr.pivot)
    return None


def find_wide_fade(ctx, p) -> B.Setup | None:
    if ctx.width_pct_rank is None or ctx.width_pct_rank < p["wide_pct"]:
        return None
    f = feats(ctx)
    r1, s1, buf = ctx.pivots.r1, ctx.pivots.s1, p["buffer_pct"] / 100
    for k in _signal_bars(f):
        close = f["c"][k]
        if f["h"][k] >= r1 > close:
            return _setup(k, -1, close, r1 * (1 + buf), 1.5, target=ctx.cpr.pivot)
        if f["l"][k] <= s1 < close:
            return _setup(k, 1, close, s1 * (1 - buf), 1.5, target=ctx.cpr.pivot)
    return None


def find_pullback(ctx, p) -> B.Setup | None:
    f = feats(ctx)
    if not f["n"]:
        return None
    c, o, tol = ctx.cpr, f["o"][0], TOUCH_PCT / 100
    if c.bottom <= o <= c.top:
        return None
    d = 1 if o > c.top else -1
    if p.get("with_trend") and ctx.regime != ("trending_bullish" if d == 1 else "trending_bearish"):
        return None
    for k in _signal_bars(f):
        close = f["c"][k]
        if d == 1:
            if close < c.bottom:
                return None
            if f["l"][k] <= c.top * (1 + tol) and close > c.top:
                return _setup(k, 1, close, c.bottom * (1 - BUFFER_PCT / 100), p["rr"])
        else:
            if close > c.top:
                return None
            if f["h"][k] >= c.bottom * (1 - tol) and close < c.bottom:
                return _setup(k, -1, close, c.top * (1 + BUFFER_PCT / 100), p["rr"])
    return None


def _candle_name(fam, where, side):
    b, s, _ = CD.FAMILIES[fam]
    at = {"NONE": "anywhere", "CPR": "at the CPR", "PIVOTS": "at R1/S1/R2/S2", "PREV": "at yesterday's high/low",
          "ANY": "at any CPR, pivot or previous-day level"}[where]
    return f"{CD.LABEL[b].capitalize()} / {CD.LABEL[s]} {at}" + (" (with the CPR side)" if side == "with_cpr" else "")


def _build() -> list[B.Strategy]:
    S = []
    for fam in CD.FAMILIES:
        for where in ("NONE", "CPR", "PIVOTS", "PREV", "ANY"):
            for rr in (1.5, 2.0):
                S.append(B.Strategy(f"CANDLE-{fam}-{where}-{rr:g}R", "1.0", _candle_name(fam, where, "any"),
                                    "A classic candle pattern marks a turn (or a push) where it forms.",
                                    find_candle, {"family": fam, "where": where, "rr": rr}))
        for where in ("NONE", "ANY"):
            S.append(B.Strategy(f"CANDLE-{fam}-{where}-SIDE-2R", "1.0", _candle_name(fam, where, "with_cpr"),
                                "Only patterns pointing the same way as price versus the pivot.",
                                find_candle, {"family": fam, "where": where, "rr": 2.0, "side": "with_cpr"}))
    for minutes in (15, 30):
        for narrow in (False, True):
            for rr in (1.5, 2.0):
                S.append(B.Strategy(f"ORB-{minutes}{'-NARROW' if narrow else ''}-{rr:g}R", "1.0",
                                    f"{minutes}-minute opening range breakout" + (" on narrow-CPR days" if narrow else ""),
                                    "The first move out of the opening range, on the side the open favours, continues.",
                                    find_orb, {"minutes": minutes, "narrow": narrow, "rr": rr}))
    for trend in (False, True):
        for rr in (1.5, 2.0):
            S.append(B.Strategy(f"IB-{'TREND-' if trend else ''}{rr:g}R", "1.0",
                                "First-hour breakout" + (" with the daily trend" if trend else ""),
                                "A break of the first hour's range starts the day's real move.",
                                find_ib, {"with_trend": trend, "rr": rr}))
    for gap in (0.3, 0.6):
        for nn in (False, True):
            S.append(B.Strategy(f"GAPFADE-{gap:g}{'-NOTNARROW' if nn else ''}", "1.0",
                                f"Gap of {gap:g}%+ that fails, faded to the pivot" + (" (not on narrow days)" if nn else ""),
                                "Big gaps that cannot hold the opening range fill back towards the pivot.",
                                find_gap_fade, {"gap_pct": gap, "not_narrow": nn}))
    for wide in (70, 80):
        for buf in (0.1, 0.2):
            S.append(B.Strategy(f"WIDEFADE-{wide}-{buf:g}", "1.0", f"Wide CPR (top {100 - wide}%): fade R1/S1 to the pivot",
                                "Wide-CPR days range; the first R1/S1 rejection returns to the pivot.",
                                find_wide_fade, {"wide_pct": wide, "buffer_pct": buf}))
    for trend in (False, True):
        for rr in (1.5, 2.0):
            S.append(B.Strategy(f"PULLBACK-{'TREND-' if trend else ''}{rr:g}R", "1.0",
                                "Opened beyond the CPR, retested it and held" + (" (with the daily trend)" if trend else ""),
                                "A held retest of the CPR after an open beyond it continues the open's direction.",
                                find_pullback, {"rr": rr, "with_trend": trend}))
    # slower exits: the same entries, but let winners run (costs are fixed, bigger moves need less edge)
    names = {"close": "hold to 15:15 with the stop", "trail": "trail the stop after +1R"}
    for ex in ("close", "trail"):
        for minutes in (15, 30):
            for narrow in (False, True):
                S.append(B.Strategy(f"ORB-{minutes}{'-NARROW' if narrow else ''}-{ex.upper()}", "1.0",
                                    f"{minutes}-minute opening range breakout" + (" on narrow-CPR days" if narrow else "")
                                    + f", {names[ex]}", "Breakout days that trend pay for many small losers.",
                                    find_orb, {"minutes": minutes, "narrow": narrow, "rr": 10.0, "exit": ex}))
        for trend in (False, True):
            S.append(B.Strategy(f"IB-{'TREND-' if trend else ''}{ex.upper()}", "1.0",
                                "First-hour breakout" + (" with the daily trend" if trend else "") + f", {names[ex]}",
                                "A first-hour break can run all afternoon.",
                                find_ib, {"with_trend": trend, "rr": 10.0, "exit": ex}))
            S.append(B.Strategy(f"PULLBACK-{'TREND-' if trend else ''}{ex.upper()}", "1.0",
                                "Held CPR retest" + (" with the daily trend" if trend else "") + f", {names[ex]}",
                                "A held retest after an open beyond the CPR can become a trend day.",
                                find_pullback, {"rr": 10.0, "with_trend": trend, "exit": ex}))
        for fam in ("PIN", "ENGULF", "STAR"):
            for where in ("CPR", "ANY"):
                S.append(B.Strategy(f"CANDLE-{fam}-{where}-{ex.upper()}", "1.0",
                                    _candle_name(fam, where, "any") + f", {names[ex]}",
                                    "A turn at a level can become the day's move.",
                                    find_candle, {"family": fam, "where": where, "rr": 10.0, "exit": ex}))
    return S


EXIT_TEXT = {"close": "No fixed target: keep the stop and exit by 15:15.",
             "trail": "No fixed target: at +1R move the stop to entry, then trail it under (over) the last 3 "
                      "5-minute candles; exit by 15:15."}
STRATEGIES = _build()
BY_ID = {s.id: s for s in STRATEGIES}


# ====================================================================== validation
def _r(trades):
    return np.array([t.r_net for t in trades], float)


def _one_sided_p(r) -> float:
    if len(r) < 3 or r.std(ddof=1) == 0:
        return 1.0
    t = r.mean() / (r.std(ddof=1) / math.sqrt(len(r)))
    return 0.5 * math.erfc(t / math.sqrt(2))


def _years_ok(trades) -> tuple[bool, str]:
    by = {}
    for t in trades:
        by.setdefault(t.day.year, []).append(t.r_net)
    yrs = {y: np.mean(v) for y, v in by.items() if len(v) >= 5}
    if not yrs:
        return False, "no year with 5+ trades"
    good = sum(v > 0 for v in yrs.values())
    return good / len(yrs) >= 0.6, f"positive in {good} of {len(yrs)} years"


def _row(s, stage, status, reason, m_in=None, m_oos=None, m_hold=None, extra=None):
    f = lambda m: None if not m else {k: m.get(k) for k in ("trades", "win_rate_pct", "profit_factor",   # noqa: E731
                                                           "expectancy_r", "net", "max_drawdown_rs")}
    return {"id": s.id, "name": s.name, "hypothesis": s.hypothesis, "params": s.params, "stage": stage,
            "status": status, "reason": reason, "in_sample": f(m_in), "out_of_sample": f(m_oos),
            "holdout": f(m_hold), **(extra or {})}


def run_lab(daily, intraday, qty: int, slippage: float = 1.0, strategies=None, log=print) -> dict:
    strategies = strategies or STRATEGIES
    contexts = B.build_contexts(daily, intraday)
    if len(contexts) < 300:
        raise ValueError(f"Only {len(contexts)} usable sessions; need at least 300.")
    ins, oos, hold = B.split(contexts)
    rows, stage1 = [], []
    for k, s in enumerate(strategies, 1):
        try:
            t_in = run_rule(s, ins, qty, slippage)
        except Exception as e:                  # one faulty rule must not stop the other 143
            rows.append(_row(s, 1, "error", f"rule failed to run: {type(e).__name__}: {str(e)[:100]}"))
            continue
        m_in = B.metrics(t_in, len(ins))
        if m_in["trades"] < 30:
            rows.append(_row(s, 1, "rejected", f"only {m_in['trades']} trades in discovery", m_in))
        elif m_in["expectancy_r"] <= 0 or (m_in.get("profit_factor") or 0) <= 1.0:
            rows.append(_row(s, 1, "rejected", "lost money in discovery after costs", m_in))
        else:
            stage1.append((s, t_in, m_in))
        if k % 20 == 0:
            log(f"  discovery: {k}/{len(strategies)} tested, {len(stage1)} through")
    alpha = 0.05 / max(1, len(stage1))
    stage2 = []
    for s, t_in, m_in in stage1:
        try:
            t_oos = run_rule(s, oos, qty, slippage)
            slip2 = B.metrics(run_rule(s, oos, qty, slippage * 2), len(oos))
        except Exception as e:
            rows.append(_row(s, 2, "error", f"rule failed to run: {type(e).__name__}: {str(e)[:100]}", m_in))
            continue
        m_oos = B.metrics(t_oos, len(oos))
        v = B.verdict(m_oos, slip2)
        pval = _one_sided_p(_r(t_oos))
        if v["status"] != "candidate_for_paper_trading":
            why = v.get("reason") or ", ".join(k.replace("_", " ") for k, ok in v["checks"].items() if not ok)
            rows.append(_row(s, 2, "rejected", f"failed confirmation: {why}", m_in, m_oos))
            continue
        if pval >= alpha:
            rows.append(_row(s, 2, "rejected", f"could be luck: p={pval:.4f}, needs < {alpha:.4f} "
                             f"with {len(stage1)} variants in confirmation", m_in, m_oos))
            continue
        ok, ytxt = _years_ok(t_in + t_oos)
        if not ok:
            rows.append(_row(s, 3, "rejected", f"unstable: {ytxt}", m_in, m_oos))
            continue
        stage2.append((s, m_in, m_oos, pval, ytxt))
    for s, m_in, m_oos, pval, ytxt in stage2:
        try:
            m_h = B.metrics(run_rule(s, hold, qty, slippage), len(hold))
        except Exception as e:
            rows.append(_row(s, 4, "error", f"rule failed to run: {type(e).__name__}: {str(e)[:100]}", m_in, m_oos))
            continue
        if m_h["trades"] and m_h["expectancy_r"] > 0 and m_h["net"] > 0:
            rows.append(_row(s, 4, "candidate_for_paper_trading", f"passed all four; {ytxt}; p={pval:.4f}",
                             m_in, m_oos, m_h))
        else:
            rows.append(_row(s, 4, "rejected", "lost money on the holdout" if m_h["trades"] else "no holdout trades",
                             m_in, m_oos, m_h))
    order = {"candidate_for_paper_trading": 0, "rejected": 1, "error": 2}
    rows.sort(key=lambda r: (order[r["status"]], -r["stage"], -((r["out_of_sample"] or r["in_sample"] or {})
                                                             .get("expectancy_r") or -9)))
    return {"generated_at": datetime.now(IST).isoformat(timespec="seconds"), "sessions": len(contexts),
            "periods": {"discovery": [str(ins[0].day), str(ins[-1].day)],
                        "confirmation": [str(oos[0].day), str(oos[-1].day)],
                        "holdout": [str(hold[0].day), str(hold[-1].day)]},
            "tested": len(strategies), "through_discovery": len(stage1), "through_confirmation": len(stage2),
            "candidates": [r["id"] for r in rows if r["status"] == "candidate_for_paper_trading"],
            "errors": [r["id"] for r in rows if r["status"] == "error"],
            "bonferroni_alpha": alpha,
            "assumptions": {"qty": qty, "slippage_points_per_side": slippage, "charges_as_of": B.CHARGES_AS_OF},
            "results": rows}


def to_markdown(iid: str, rep: dict, holdout_first_used: str | None = None) -> str:
    p = rep["periods"]
    L = [f"# Strategy lab: {iid}", "",
         f"{rep['tested']} rule variants on {rep['sessions']} sessions. Discovery {p['discovery'][0]} to "
         f"{p['discovery'][1]}, confirmation {p['confirmation'][0]} to {p['confirmation'][1]}, holdout "
         f"{p['holdout'][0]} to {p['holdout'][1]}.",
         f"Through discovery: {rep['through_discovery']}. Through confirmation and stability: "
         f"{rep['through_confirmation']}. **Candidates for paper trading: {len(rep['candidates'])}.**", ""]
    if holdout_first_used:
        L.append(f"Holdout first used {holdout_first_used}. Results after rule changes made since then are optimistic.")
        L.append("")
    f = lambda v, d=2: "—" if v is None else f"{v:,.{d}f}"   # noqa: E731
    L += ["| Rule | Result | Stage | Disc. trades / exp R | Conf. trades / exp R / PF | Holdout exp R | Why |",
          "|---|---|---|---|---|---|---|"]
    for r in rep["results"][:40]:
        i, o, h = r["in_sample"] or {}, r["out_of_sample"] or {}, r["holdout"] or {}
        L.append(f"| {r['name']} (`{r['id']}`) | {'✅ candidate' if r['status'] == 'candidate_for_paper_trading' else r['status']} | "
                 f"{r['stage']} | {i.get('trades', '—')} / {f(i.get('expectancy_r'))} | {o.get('trades', '—')} / "
                 f"{f(o.get('expectancy_r'))} / {f(o.get('profit_factor'))} | {f(h.get('expectancy_r'))} | {r['reason']} |")
    if len(rep["results"]) > 40:
        L.append(f"| … {len(rep['results']) - 40} more, all rejected (see the JSON file) | | | | | | |")
    L += ["", "Stage 1 discovery, 2 confirmation (with the correction for testing many rules), 3 stability by year, "
          "4 holdout. A candidate is sent live as PAPER CANDIDATE trades; real money only after it holds up there too."]
    return "\n".join(L)


def save(iid: str, rep: dict, results_dir: Path | None = None) -> str:
    d = results_dir or RESULTS_DIR
    d.mkdir(parents=True, exist_ok=True)
    prev = latest(iid, d)
    first = (prev or {}).get("holdout_first_used") or rep["generated_at"]
    rep = {**rep, "holdout_first_used": first}
    (d / f"lab_{iid}.json").write_text(json.dumps(rep, indent=1, default=lambda o: o.item() if hasattr(o, "item") else str(o)))
    md = to_markdown(iid, rep, first if prev else None)
    (d / f"lab_{iid}.md").write_text(md)
    return md


def latest(iid: str, results_dir: Path | None = None) -> dict | None:
    p = (results_dir or RESULTS_DIR) / f"lab_{iid}.json"
    try:
        return json.loads(p.read_text())
    except (OSError, ValueError):
        return None


def candidates(iid: str, results_dir: Path | None = None) -> set[str]:
    rep = latest(iid, results_dir) or {}
    return {c for c in rep.get("candidates", []) if c in BY_ID}


def summary_text(reps: dict[str, dict]) -> str:
    L = ["🧪 Strategy lab finished"]
    for iid, rep in reps.items():
        if "error" in rep:
            L.append(f"{iid}: not run ({rep['error'][:120]})")
            continue
        L.append(f"{iid}: {rep['tested']} rules tested · {rep['through_discovery']} past discovery · "
                 f"{rep['through_confirmation']} past confirmation · {len(rep['candidates'])} candidate(s)")
        for c in rep["candidates"][:5]:
            r = next(x for x in rep["results"] if x["id"] == c)
            o = r["out_of_sample"] or {}
            L.append(f"  ✅ {r['name']}: {o.get('trades')} trades, {o.get('win_rate_pct', 0):.0f}% wins, "
                     f"{o.get('expectancy_r', 0):+.2f}R a trade after costs")
    ran = [r for r in reps.values() if "error" not in r]
    errs = sum(len(r.get("errors", [])) for r in ran)
    if errs:
        L.append(f"⚠️ {errs} rule(s) could not run; the report lists them. Tell Claude.")
    if not ran:
        L.append("The lab could not finish, so there is no verdict yet.")
    elif not any(rep.get("candidates") for rep in ran):
        L.append("No rule survived every test. That is a real answer: none of these would have made money reliably.")
    else:
        L.append("Candidates now appear on the desk and Telegram as PAPER CANDIDATE trades, with exact entry, stop and target.")
    return "\n".join(L)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--id", choices=["NIFTY50", "BANKNIFTY"], help="one index (default: both)")
    ap.add_argument("--slippage", type=float, default=1.0)
    ap.add_argument("--no-telegram", action="store_true")
    a = ap.parse_args(argv)
    from pravin_kite import LocalStore
    st = LocalStore()
    lots = st.meta().get("lot_sizes", {})
    reps = {}
    for iid in ([a.id] if a.id else ["NIFTY50", "BANKNIFTY"]):
        print(f"{iid}: testing {len(STRATEGIES)} rules…")
        try:
            rep = run_lab(st.load(iid, "day"), st.load(iid, "5minute"), int(lots.get(iid) or 1), a.slippage)
            print(save(iid, rep))
            reps[iid] = rep
        except ValueError as e:
            print(f"{iid}: {e}")
            reps[iid] = {"error": str(e)}
    text = summary_text(reps)
    print("\n" + text)
    if not a.no_telegram:
        try:
            import pravin_notify as NT
            n = NT.from_env()
            if n:
                n.notify(text, loud=False, key=f"lab-{datetime.now(IST):%Y%m%d%H%M}", force=True)
        except Exception as e:                              # Telegram trouble never hides the result
            print("telegram:", e)


if __name__ == "__main__":
    main()


# ====================================================================== pre-registered hypotheses (paper only)
def find_rej_r1s1(ctx, p):
    """A red 5-minute candle that reaches R1 and closes back below it (short), or the mirror at S1,
    09:30-11:30; stop just beyond the candle; held to 15:15 (Vriddhi 2.0 experiment 1 signal)."""
    f = feats(ctx)
    buf = BUFFER_PCT / 100
    r1, s1 = float(ctx.pivots.r1), float(ctx.pivots.s1)
    for k in range(f["n"]):
        if not (time(9, 30) <= f["t"][k] <= time(11, 30)):
            continue
        o, h, lo, c = f["o"][k], f["h"][k], f["l"][k], f["c"][k]
        if h >= r1 > c and c < o:
            return _setup(k, -1, c, h * (1 + buf), 10.0)
        if lo <= s1 < c and c > o:
            return _setup(k, 1, c, lo * (1 - buf), 10.0)
    return None


H1 = B.Strategy("H1-R1S1", "1.0", "R1/S1 rejection (hypothesis H1, paper only)",
                "Pre-registered 8 Dec 2026 from experiment 1; on paper until its holdout and live record say otherwise.",
                find_rej_r1s1, {"exit": "close", "rr": 10.0, "only": ["BANKNIFTY"], "ignore_stance": True,
                                "cpr_mid_only": True})   # H1A (every day) rejected on its holdout, 8 Dec 2026
HYPOTHESES = [H1]
