"""12-year backtest of every indicator and level concept added on 9 Dec 2026, and of the
level-reaction cards themselves. Pre-registered before any result was seen.

Families (index points, futures charges, entry at the next 5-minute open, flat by 15:15; the
first signal of the day per rule; each with two exits: a 1.5R target, or hold to 15:15):
  Camarilla       H3/L3 rejection (fade, stop beyond H4/L4) · H4/L4 breakout (stop back at H3/L3)
  R3/S3           rejection at the extreme floor pivots · breakout through them
  Weekly/monthly  CPR touch-and-reject (as the daily CPR rejection, on the weekly and monthly CPR)
  Two-day CPR     15-minute opening-range breakout only in the direction of the two-day relationship;
                  and both directions on "inside value" days
  Virgin CPR      a touch of an untouched recent CPR that closes back: fade
  NR7 / inside    15-minute opening-range breakout only after an NR7 or an inside day
  Indicators      EMA 9/21 cross with the EMA 50 slope · Supertrend flip · MACD cross with ADX > 20 ·
                  RSI 30/70 re-cross · Bollinger re-entry (fade) · ADX > 25 pullback to EMA 21 ·
                  Stochastic 20/80 cross · Heikin-Ashi colour change after 3 candles
All of these go through pravin_lab.run_lab: discovery, confirmation (many-rules correction,
double slippage), stability, holdout opened only for passes.

Level-reaction cards (the desk's cards, every break / rejection / bounce of CPR, pivot, R1-R2,
S1-S2, PDH/PDL and the opening range, 09:30-15:00, the card's own stop and target):
  every card · by kind (break, rejection, bounce) · only with 4+ / 5+ of 6 indicators agreeing ·
  only with the stance (price vs CPR) · with the stance AND 4+ indicators.
  Judged on the same 60/25/15 split: positive at normal and double slippage in confirmation,
  p below 0.05 / the number of variants, then the holdout.

Read-only research: results/indlab_<INDEX>.json/.md, the registry and a Telegram summary.

    python pravin_indlab.py              # both indices
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime, time

import numpy as np

import pravin_backtest as B
import pravin_exp as X
import pravin_ind as I
import pravin_lab as LAB
import pravin_live as LV
from pravin_quant import IST

OUT = B.RESULTS_DIR
IND: dict = {}                      # timestamp -> indicator row (filled once per index)
DAILY: dict = {"df": None}          # the daily candles, for weekly / monthly / virgin levels
BUF = LAB.BUFFER_PCT / 100


# ---------------------------------------------------------------- helpers
def _ind(ctx, k):
    return IND.get(ctx.bars.index[k])


def _hlc_prev(ctx):
    p = ctx.prev
    return float(p["high"]), float(p["low"]), float(p["close"])


def _window(f, k, end=time(14, 0)):
    return time(9, 30) <= f["t"][k] <= end


def _orb_break(ctx, allow: set):
    f = LAB.feats(ctx)
    if f["n"] < 4:
        return None
    orh, orl = float(f["h"][:3].max()), float(f["l"][:3].min())
    for k in range(3, f["n"]):
        if not _window(f, k):
            continue
        if 1 in allow and f["c"][k] > orh:
            return LAB._setup(k, 1, f["c"][k], orl, 1.5)
        if -1 in allow and f["c"][k] < orl:
            return LAB._setup(k, -1, f["c"][k], orh, 1.5)
    return None


# ---------------------------------------------------------------- level families
def find_level(ctx, p):
    """Rejection (fade) or breakout at a pair of levels: p['up'], p['dn'] (and p['stop_up'], p['stop_dn'])."""
    f = LAB.feats(ctx)
    lv = levels_for(ctx, p["set"])
    if not lv:
        return None
    up, dn = lv["up"], lv["dn"]
    for k in range(1, f["n"]):
        if not _window(f, k):
            continue
        o, h, lo, c, pc = f["o"][k], f["h"][k], f["l"][k], f["c"][k], f["c"][k - 1]
        if p["mode"] == "fade":
            if h >= up > c and c < o and pc < up:
                return LAB._setup(k, -1, c, max(h, lv.get("stop_up", h)) * (1 + BUF), p.get("rr", 1.5))
            if lo <= dn < c and c > o and pc > dn:
                return LAB._setup(k, 1, c, min(lo, lv.get("stop_dn", lo)) * (1 - BUF), p.get("rr", 1.5))
        else:
            if pc <= up < c:
                return LAB._setup(k, 1, c, lv.get("back_up", up) * (1 - BUF), p.get("rr", 1.5))
            if pc >= dn > c:
                return LAB._setup(k, -1, c, lv.get("back_dn", dn) * (1 + BUF), p.get("rr", 1.5))
    return None


def levels_for(ctx, which: str) -> dict | None:
    h, lo, c = _hlc_prev(ctx)
    if which == "cam_fade":
        m = I.camarilla(h, lo, c)
        return {"up": m["Cam H3"], "dn": m["Cam L3"], "stop_up": m["Cam H4"], "stop_dn": m["Cam L4"]}
    if which == "cam_break":
        m = I.camarilla(h, lo, c)
        return {"up": m["Cam H4"], "dn": m["Cam L4"], "back_up": m["Cam H3"], "back_dn": m["Cam L3"]}
    if which == "r3s3":
        m = I.floor_levels(h, lo, c)
        return {"up": m["R3"], "dn": m["S3"]}
    if which in ("weekly", "monthly"):
        hlc = I.period_hlc(DAILY["df"], ctx.day, "week" if which == "weekly" else "month")
        if not hlc:
            return None
        b, _, t = I.cpr(*hlc)
        return {"up": t, "dn": b}
    if which == "virgin":
        v = I.virgin_cprs(DAILY["df"], ctx.day)
        if not v:
            return None
        o = float(ctx.bars["open"].iloc[0])
        above = [x["bottom"] for x in v if x["bottom"] > o]
        below = [x["top"] for x in v if x["top"] < o]
        return {"up": min(above) if above else 1e12, "dn": max(below) if below else -1e12}
    return None


def find_period_reject(ctx, p):
    """Open above a weekly/monthly CPR, touch its top and close back above (long); the mirror below."""
    f = LAB.feats(ctx)
    hlc = I.period_hlc(DAILY["df"], ctx.day, p["period"])
    if not hlc or f["n"] < 2:
        return None
    b, _, t = I.cpr(*hlc)
    o0 = f["o"][0]
    for k in range(f["n"]):
        if not _window(f, k):
            continue
        if o0 > t and f["l"][k] <= t < f["c"][k]:
            return LAB._setup(k, 1, f["c"][k], f["l"][k] * (1 - BUF), p.get("rr", 1.5))
        if o0 < b and f["h"][k] >= b > f["c"][k]:
            return LAB._setup(k, -1, f["c"][k], f["h"][k] * (1 + BUF), p.get("rr", 1.5))
    return None


def find_two_day(ctx, p):
    d = DAILY["df"]
    prior = d[[x < ctx.day for x in d.index]]
    if len(prior) < 2:
        return None
    y2 = prior.iloc[-2]
    today = (ctx.cpr.bottom, ctx.cpr.pivot, ctx.cpr.top)
    yest = I.cpr(float(y2["high"]), float(y2["low"]), float(y2["close"]))
    rel, _ = I.two_day_relationship(today, yest)
    if p["mode"] == "bias":
        allow = {1} if rel in ("higher value", "overlapping higher") else {-1} if rel in ("lower value", "overlapping lower") else set()
    else:
        allow = {1, -1} if rel == "inside value" else set()
    return _orb_break(ctx, allow) if allow else None


def find_daypattern(ctx, p):
    pats = I.day_pattern(DAILY["df"], ctx.day)
    if not any(x.startswith(p["pattern"]) for x in pats):
        return None
    return _orb_break(ctx, {1, -1})


# ---------------------------------------------------------------- indicator families
def find_indicator(ctx, p):
    f = LAB.feats(ctx)
    for k in range(1, f["n"]):
        if not _window(f, k):
            continue
        a, b = _ind(ctx, k - 1), _ind(ctx, k)
        if a is None or b is None:
            continue
        c = f["c"][k]
        d = signal(p["ind"], a, b, c)
        if not d:
            continue
        atr_v = b["atr"] if not np.isnan(b["atr"]) else c * 0.002
        stop = c - d * 1.5 * atr_v
        return LAB._setup(k, d, c, stop, p.get("rr", 1.5))
    return None


def signal(kind: str, a, b, c) -> int:
    if kind == "ema":
        if a["ema9"] <= a["ema21"] and b["ema9"] > b["ema21"] and c > b["ema50"]:
            return 1
        if a["ema9"] >= a["ema21"] and b["ema9"] < b["ema21"] and c < b["ema50"]:
            return -1
    elif kind == "supertrend":
        if a["st_dir"] == -1 and b["st_dir"] == 1:
            return 1
        if a["st_dir"] == 1 and b["st_dir"] == -1:
            return -1
    elif kind == "macd":
        if b["adx"] > 20:
            if a["macd_hist"] <= 0 < b["macd_hist"]:
                return 1
            if a["macd_hist"] >= 0 > b["macd_hist"]:
                return -1
    elif kind == "rsi":
        if a["rsi"] < 30 <= b["rsi"]:
            return 1
        if a["rsi"] > 70 >= b["rsi"]:
            return -1
    elif kind == "bollinger":
        if a["close"] < a["bb_dn"] and b["close"] > b["bb_dn"]:
            return 1
        if a["close"] > a["bb_up"] and b["close"] < b["bb_up"]:
            return -1
    elif kind == "adx_pullback":
        if b["adx"] > 25:
            if b["pdi"] > b["ndi"] and a["close"] <= a["ema21"] < b["close"]:
                return 1
            if b["ndi"] > b["pdi"] and a["close"] >= a["ema21"] > b["close"]:
                return -1
    elif kind == "stochastic":
        if a["stoch_k"] < 20 and a["stoch_k"] <= a["stoch_d"] and b["stoch_k"] > b["stoch_d"]:
            return 1
        if a["stoch_k"] > 80 and a["stoch_k"] >= a["stoch_d"] and b["stoch_k"] < b["stoch_d"]:
            return -1
    elif kind == "heikin":
        if a.get("ha_run_red", 0) >= 3 and b["ha_green"]:
            return 1
        if a.get("ha_run_green", 0) >= 3 and not b["ha_green"]:
            return -1
    return 0


def strategies() -> list[B.Strategy]:
    S = []

    def add(sid, name, find, params):
        for ex, extra in (("TGT", {"rr": 1.5}), ("CLOSE", {"exit": "close", "rr": 10.0})):
            S.append(B.Strategy(f"{sid}-{ex}", "1.0", name + (", 1.5R target" if ex == "TGT" else ", hold to 15:15"),
                                "Pre-registered 9 Dec 2026.", find, {**params, **extra}))
    add("CAM-H3L3-FADE", "Camarilla H3/L3 rejection", find_level, {"set": "cam_fade", "mode": "fade"})
    add("CAM-H4L4-BREAK", "Camarilla H4/L4 breakout", find_level, {"set": "cam_break", "mode": "break"})
    add("R3S3-FADE", "R3/S3 rejection", find_level, {"set": "r3s3", "mode": "fade"})
    add("R3S3-BREAK", "R3/S3 breakout", find_level, {"set": "r3s3", "mode": "break"})
    add("WCPR-REJECT", "Weekly CPR touch and reject", find_period_reject, {"period": "week"})
    add("MCPR-REJECT", "Monthly CPR touch and reject", find_period_reject, {"period": "month"})
    add("TWODAY-BIAS-ORB", "Opening-range breakout in the two-day CPR direction", find_two_day, {"mode": "bias"})
    add("TWODAY-INSIDE-ORB", "Opening-range breakout on inside-value days", find_two_day, {"mode": "inside"})
    add("VIRGIN-FADE", "Virgin CPR touch, fade", find_level, {"set": "virgin", "mode": "fade"})
    add("NR7-ORB", "Opening-range breakout after an NR7 day", find_daypattern, {"pattern": "NR7"})
    add("INSIDE-ORB", "Opening-range breakout after an inside day", find_daypattern, {"pattern": "Inside day"})
    for ind, name in (("ema", "EMA 9/21 cross with the EMA 50"), ("supertrend", "Supertrend flip"),
                      ("macd", "MACD cross with ADX > 20"), ("rsi", "RSI 30/70 re-cross"),
                      ("bollinger", "Bollinger band re-entry (fade)"), ("adx_pullback", "ADX > 25 pullback to EMA 21"),
                      ("stochastic", "Stochastic 20/80 cross"), ("heikin", "Heikin-Ashi colour change after 3")):
        add(f"IND-{ind.upper()}", name, find_indicator, {"ind": ind})
    return S


def prepare(daily, intraday):
    """Fill the indicator lookup (continuous 5-minute series) and the daily frame."""
    ind = I.compute(intraday)
    green = ind["ha_green"].to_numpy()
    run_g = np.zeros(len(green), int)
    run_r = np.zeros(len(green), int)
    for i in range(len(green)):
        run_g[i] = (run_g[i - 1] + 1) if (i and green[i]) else int(green[i])
        run_r[i] = (run_r[i - 1] + 1) if (i and not green[i]) else int(not green[i])
    ind["ha_run_green"], ind["ha_run_red"] = run_g, run_r
    IND.clear()
    IND.update({ts: row for ts, row in zip(ind.index, ind.to_dict("records"))})
    DAILY["df"] = B._date_index(daily)


# ---------------------------------------------------------------- level-reaction cards
REACT_VARIANTS = ["all", "break", "reject", "reclaim", "agree4", "agree5", "with_stance", "stance_agree4"]


def reaction_trades(ctxs, qty: int, slippage: float) -> list[tuple]:
    """Every card the desk would have shown, simulated with its own stop and target. (day, r, rs, tags)."""
    out = []
    for ctx in ctxs:
        b = ctx.bars
        if len(b) < 5:
            continue
        c = ctx.cpr
        f = ctx.pivots
        base = {"CPR top": c.top, "CPR bottom": c.bottom, "Pivot": c.pivot, "R1": f.r1, "S1": f.s1, "R2": f.r2, "S2": f.s2,
                "PDH": float(ctx.prev["high"]), "PDL": float(ctx.prev["low"])}
        times = B._times(b)
        mem: dict = {}
        for k in range(1, len(b)):
            if not (LV.REACT_FROM <= times[k] <= LV.REACT_UNTIL):
                continue
            lv = dict(base)
            if k >= 3:
                lv["Opening-range high"], lv["Opening-range low"] = float(b["high"].iloc[:3].max()), float(b["low"].iloc[:3].min())
            close = float(b["close"].iloc[k])
            for name, (kk, price) in list(mem.items()):
                if abs(close - price) / price * 100 >= LV.REARM_PCT and (k - kk) * 5 >= LV.REACT_GAP_MIN:
                    mem.pop(name)
            for e in LV.level_reactions(b.iloc[: k + 1], lv):
                if e["level"] in mem:
                    continue
                for m in e.get("members", [e["level"]]):
                    mem[m] = (k, e["price"])
                st = B.Setup(k, e["direction"], e["stop"], e["target"])
                t = B.simulate(ctx, st, "LR", qty, slippage)
                if t is None:
                    continue
                row = IND.get(b.index[k])
                ok, n, _ = I.agreement(row, e["direction"]) if row is not None else (0, 0, [])
                stance = (close > c.top and e["direction"] == 1) or (close < c.bottom and e["direction"] == -1)
                out.append((ctx.day, float(t.r_net), float(t.net), {"kind": e["kind"], "agree": ok, "n": n, "stance": stance}))
    return out


def _keep(tags, v):
    return (v == "all" or (v == "break" and tags["kind"] in ("break_up", "break_down")) or (v == tags["kind"])
            or (v == "agree4" and tags["agree"] >= 4) or (v == "agree5" and tags["agree"] >= 5)
            or (v == "with_stance" and tags["stance"]) or (v == "stance_agree4" and tags["stance"] and tags["agree"] >= 4))


def reaction_report(ctxs, qty: int) -> dict:
    n = len(ctxs)
    a, b = int(n * 0.60), int(n * 0.85)
    part = {c.day: ("discovery" if i < a else "confirmation" if i < b else "holdout") for i, c in enumerate(ctxs)}
    t1, t2 = reaction_trades(ctxs, qty, 1.0), reaction_trades(ctxs, qty, 2.0)
    alpha = 0.05 / len(REACT_VARIANTS)
    rows = []
    for v in REACT_VARIANTS:
        sel = {p: [x for x in t1 if part[x[0]] == p and _keep(x[3], v)] for p in ("discovery", "confirmation", "holdout")}
        c2 = [x for x in t2 if part[x[0]] == "confirmation" and _keep(x[3], v)]
        sd, sc, s2 = X.stats(sel["discovery"]), X.stats(sel["confirmation"]), X.stats(c2)
        days = len({x[0] for x in sel["confirmation"]}) or 1
        checks = {"made money in discovery": sd.get("avg_r", -1) > 0, "positive in confirmation": sc.get("avg_r", -1) > 0,
                  "positive at double slippage": s2.get("avg_r", -1) > 0, f"p < {alpha:.4f}": sc.get("p", 1) < alpha,
                  "100+ confirmation cards": sc["trades"] >= 100}
        passed_c = all(checks.values())
        hold = X.stats(sel["holdout"]) if passed_c else None
        rows.append({"variant": v, "discovery": sd, "confirmation": sc, "confirmation_2x": s2,
                     "cards_per_day": sc["trades"] / days, "checks": checks, "passed_confirmation": passed_c,
                     "holdout": hold, "passed": bool(passed_c and hold and hold.get("avg_r", -1) > 0)})
    rows.sort(key=lambda r: (not r["passed"], -(r["confirmation"].get("avg_r") or -9)))
    return {"variants": rows, "alpha": alpha, "cards_total": len(t1)}


# ---------------------------------------------------------------- run
def run(iid, daily, intraday, qty: int, log=print) -> dict:
    prepare(daily, intraday)
    log(f"{iid}: {len(strategies())} indicator / level rules through the lab…")
    lab = LAB.run_lab(daily, intraday, qty, strategies=strategies(), log=log)
    log(f"{iid}: level-reaction cards…")
    ctxs = B.build_contexts(daily, intraday)
    react = reaction_report(ctxs, qty)
    return {"generated_at": datetime.now(IST).isoformat(timespec="seconds"), "lab": lab, "reactions": react}


def markdown(iid, rep) -> str:
    md = LAB.to_markdown(iid, rep["lab"]).replace("# Strategy lab:", "# Indicator and level lab:")
    L = [md, "", f"## Level-reaction cards, {iid}", "",
         f"{rep['reactions']['cards_total']:,} cards over 12 years · p must be below {rep['reactions']['alpha']:.4f}", "",
         "| Cards | Discovery R | Confirmation cards | Confirmation R | At 2x | Cards per day | Holdout R | Result |",
         "|---|---|---|---|---|---|---|---|"]
    for r in rep["reactions"]["variants"]:
        h = r["holdout"] or {}
        res = "PASS" if r["passed"] else ("failed holdout" if r["passed_confirmation"] else
                                          "failed: " + ", ".join(k for k, ok in r["checks"].items() if not ok))
        L.append(f"| {r['variant']} | {r['discovery'].get('avg_r', 0):+.3f} | {r['confirmation']['trades']} | "
                 f"{r['confirmation'].get('avg_r', 0):+.3f} | {r['confirmation_2x'].get('avg_r', 0):+.3f} | "
                 f"{r['cards_per_day']:.1f} | {h.get('avg_r', 0):+.3f} | {res} |")
    return "\n".join(L)


def summary(reps: dict) -> str:
    L = ["📐 Indicator, level and card backtest (12 years, pre-registered 9 Dec 2026)"]
    for iid, rep in reps.items():
        if "error" in rep:
            L.append(f"{iid}: not run ({rep['error'][:100]})")
            continue
        lab = rep["lab"]
        L.append(f"{iid}: {lab['tested']} indicator/level rules · {lab['through_discovery']} past discovery · "
                 f"{lab['through_confirmation']} past confirmation · {len(lab['candidates'])} passed all four")
        for c in lab["candidates"][:4]:
            r = next(x for x in lab["results"] if x["id"] == c)
            L.append(f"  ✅ {r['name']}: {(r['out_of_sample'] or {}).get('expectancy_r', 0):+.2f}R")
        best = [x for x in lab["results"] if x["status"] != "candidate_for_paper_trading"][:2]
        for r in best:
            i = r["out_of_sample"] or r["in_sample"] or {}
            L.append(f"  ✗ {r['name']}: {i.get('trades', 0)} trades, {i.get('expectancy_r') or 0:+.2f}R")
        rv = rep["reactions"]["variants"]
        allv = next(x for x in rv if x["variant"] == "all")
        L.append(f"  Level-reaction cards: {allv['cards_per_day']:.1f} a day, every card {allv['confirmation'].get('avg_r', 0):+.2f}R "
                 f"in confirmation; best version '{rv[0]['variant']}' {rv[0]['confirmation'].get('avg_r', 0):+.2f}R "
                 f"→ {'PASS' if rv[0]['passed'] else 'not proven'}")
    any_pass = any(r.get("lab", {}).get("candidates") or any(v["passed"] for v in r.get("reactions", {}).get("variants", []))
                   for r in reps.values() if "error" not in r)
    L.append("Verdict: something passed every check; nothing changes on the desk until you decide." if any_pass else
             "Verdict: nothing passed every check. The cards stay as your-call ideas, with the indicator line to help judge them.")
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
            rep = run(iid, st.load(iid, "day"), st.load(iid, "5minute"), int(lots.get(iid) or 1),
                      log=lambda m: print(m, flush=True))
            OUT.mkdir(parents=True, exist_ok=True)
            (OUT / f"indlab_{iid}.json").write_text(json.dumps(rep, indent=1, default=str))
            md = markdown(iid, rep)
            (OUT / f"indlab_{iid}.md").write_text(md)
            print(md, flush=True)
            reps[iid] = rep
        except (ValueError, KeyError) as e:
            reps[iid] = {"error": str(e)}
    text = summary(reps)
    print("\n" + text)
    try:
        import pravin_registry as REG
        for iid, rep in reps.items():
            if "error" in rep:
                continue
            n_ok = len(rep["lab"]["candidates"]) + sum(v["passed"] for v in rep["reactions"]["variants"])
            REG.record("Indicators, levels and level-reaction cards", "Camarilla, R3/S3, weekly/monthly/virgin CPR, two-day "
                       "CPR, NR7/inside days, 8 indicator signals, and the desk's level-reaction cards make money", iid,
                       "Kite 5-minute 2015-2026", f"{rep['lab']['tested']} rules + {len(REACT_VARIANTS)} card versions",
                       "VALIDATED FOR PAPER TRADING" if n_ok else "REJECTED", f"{n_ok} passed", report=f"results/indlab_{iid}.md")
    except Exception as e:
        print("registry:", e)
    if not a.no_telegram:
        try:
            import pravin_notify as NT
            nt = NT.from_env()
            if nt:
                nt.notify(text, loud=False, key=f"indlab-{datetime.now(IST):%Y%m%d%H%M}", force=True)
        except Exception as e:
            print("telegram:", e)


if __name__ == "__main__":
    main()

