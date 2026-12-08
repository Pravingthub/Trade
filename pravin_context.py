"""Context + exits test: take a buyer signal ONLY when the market around it agrees, exit like a trader.

Asked for on 8 Dec 2026. Every earlier test took each signal every time and exited at a fixed stop
or target; a discretionary trader skips the weak ones and manages the exit. This tests both, with
REAL option prices (the expiry-straddle data: NIFTY weekly options from 2021, BANKNIFTY monthly),
Zerodha's charges and slippage, through the usual four stages (discovery, confirmation with the
many-rules correction and double slippage, stability by year, holdout).

Base signals (from pravin_buyer, at-the-money option, the first signal of the day):
  REJ-R1S1, REJ-ALL (rejection at a resistance -> buy PE / at a support -> buy CE) and RUN-40
  (opening-range break after a 0.4% run), 09:30-11:30 or 09:30-14:30.
Context filters, judged at the signal candle's close, for a PE (the mirror for a CE):
  VIX    India VIX is above its 09:30 value (fear rising)
  OTHER  the other index is below its own open (NIFTY confirms BANKNIFTY and the other way)
  OI     option writers lean bearish: call open interest added more than put open interest since
         the previous close (from the 1-minute option data; days without it are skipped)
  TREND  the index itself is below its open (not a pullback in an up day)
  12 filter sets: none, each alone, each pair, all four.
Exits, all with the -30% premium stop and flat by 15:15:
  QUICK  target +40%, out after 30 minutes          DAY    no target, hold to 15:15
  TRAIL  get out when a 5-minute index candle closes beyond the previous candle's high (PE) / low (CE)
  FAIL   if the next 5-minute candle does not move your way, get out; otherwise trail as TRAIL
  BE     once the option is up 20%, the stop moves to the entry price; hold to 15:15
6 base signals x 12 filter sets x 5 exits = 360 variants per index.

Read-only research: results/context_<INDEX>.json and .md, plus a Telegram summary.

    python pravin_context.py
    python pravin_context.py --id NIFTY50 --no-telegram
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime, time, timedelta
from itertools import combinations

import numpy as np

import pravin_backtest as B
import pravin_buyer as BY
import pravin_deep as DEEP
import pravin_premium as PR
from pravin_quant import IST

OUT = PR.OUT
BASES = [("REJ-R1S1", "EARLY"), ("REJ-R1S1", "ALL"), ("REJ-ALL", "EARLY"), ("REJ-ALL", "ALL"),
         ("RUN-40", "EARLY"), ("RUN-40", "ALL")]
FILTERS = ("VIX", "OTHER", "OI", "TREND")
FILTER_SETS = [()] + [(f,) for f in FILTERS] + list(combinations(FILTERS, 2)) + [FILTERS]
EXITS = ("QUICK", "DAY", "TRAIL", "FAIL", "BE")
OTHER = {"NIFTY50": "BANKNIFTY", "BANKNIFTY": "NIFTY50"}
FTXT = {"VIX": "VIX rising", "OTHER": "the other index agrees", "OI": "option writers agree", "TREND": "the day's trend agrees"}
XTXT = {"QUICK": "stop -30%, target +40%, out after 30 min", "DAY": "stop -30%, hold to 15:15",
        "TRAIL": "stop -30%, trail behind each 5-minute candle", "FAIL": "out if the next candle fails, else trail",
        "BE": "stop -30%, to break-even at +20%, hold to 15:15"}


def _mins(ts) -> int:
    t = ts.tz_convert(IST) if getattr(ts, "tzinfo", None) else ts
    return (t.hour - 9) * 60 + t.minute - 15


def by_day_5m(df) -> dict:
    """{date: (end minutes array, closes array, day open)} from stored 5-minute candles."""
    out = {}
    if df is None or len(df) == 0:
        return out
    idx = df.index.tz_convert(IST)
    d = np.array([x.date() for x in idx])
    m = np.array([(x.hour - 9) * 60 + x.minute - 15 + 4 for x in idx])
    c, o = df["close"].to_numpy(float), df["open"].to_numpy(float)
    for day in np.unique(d):
        k = d == day
        out[day] = (m[k], c[k], float(o[k][0]))
    return out


def _at(series, e: int):
    """Close of the last 5-minute candle that ended at or before minute e."""
    if series is None:
        return None
    m, c, _ = series
    j = np.searchsorted(m, e, side="right") - 1
    return float(c[j]) if j >= 0 else None


def context(day: PR.Day, e: int, d: int, vix5, other5, oi_rows) -> dict:
    """Which filters agree with a trade in direction d (+1 CE, -1 PE) at the candle ending at minute e."""
    out = {}
    v = _at(vix5, e)
    v930 = _at(vix5, 14)
    if v is not None and v930:
        out["VIX"] = (v > v930) if d == -1 else (v < v930)
    oc = _at(other5, e)
    if oc is not None:
        out["OTHER"] = (oc < other5[2]) if d == -1 else (oc > other5[2])
    if oi_rows:
        key = (datetime.combine(day.day, time(9, 15)) + timedelta(minutes=max(e - 4, 0))).strftime("%H:%M")
        r = oi_rows.get(key)
        if r:
            tot = (r["ce0"] or 0) + (r["pe0"] or 0)
            if tot > 0:
                chg = ((r["pe"] - r["pe0"]) - (r["ce"] - r["ce0"])) / tot     # > 0: puts written more (bullish)
                if chg != 0:
                    out["OI"] = (chg < 0) if d == -1 else (chg > 0)
    o0 = float(day.s_c[0])
    out["TREND"] = (float(day.s_c[e]) < o0) if d == -1 else (float(day.s_c[e]) > o0)
    return out


def buy_managed(day: PR.Day, rid, sym, m: int, d: int, exit_: str, qty: int, mult: float = 1.0):
    """At-the-money option bought at the next minute's open, managed by exit_."""
    if exit_ in ("QUICK", "DAY"):
        return BY.buy(day, rid, sym, m, d, "ATM", exit_, qty, mult)
    e = m + 1
    if e >= PR.EXIT_M:
        return None
    step = PR.STEP[sym]
    k = round(day.s_c[m] / step) * step
    x = day.leg(k, "CE" if d == 1 else "PE", e)
    if x is None:
        return None
    paid = float(x["o"][e]) + PR.slip(float(x["o"][e]), mult)
    if paid <= 2:
        return None
    stop_l = paid * (1 - BY.STOP)
    be_armed = False
    bars = [b for b in BY.bars5(day) if b[0] > m]
    prev_hl = None                                          # (high, low) of the last finished 5-minute candle
    sig_close = float(day.s_c[m])
    first_bar_end = bars[0][0] if bars else PR.EXIT_M
    out, reason, xm = None, "time", PR.EXIT_M
    for j in range(e, PR.EXIT_M + 1):
        if x["o"][j] <= stop_l and j > e:
            out, reason, xm = float(x["o"][j]) - PR.slip(float(x["o"][j]), mult), ("breakeven" if be_armed else "stop"), j
            break
        if x["l"][j] <= stop_l:
            out, reason, xm = stop_l - PR.slip(stop_l, mult), ("breakeven" if be_armed else "stop"), j
            break
        if exit_ == "BE" and not be_armed and x["h"][j] >= paid * 1.20:
            be_armed, stop_l = True, paid
        bar = next((b for b in bars if b[0] == j), None)
        if bar is not None and exit_ in ("TRAIL", "FAIL"):
            _, bo, bh, bl, bc = bar
            if exit_ == "FAIL" and j == first_bar_end and not ((bc < sig_close) if d == -1 else (bc > sig_close)):
                out, reason, xm = float(x["c"][j]) - PR.slip(float(x["c"][j]), mult), "failed", j
                break
            if prev_hl is not None and ((d == -1 and bc > prev_hl[0]) or (d == 1 and bc < prev_hl[1])):
                out, reason, xm = float(x["c"][j]) - PR.slip(float(x["c"][j]), mult), "trail", j
                break
            prev_hl = (bh, bl)
    if out is None:
        out = float(x["c"][PR.EXIT_M]) - PR.slip(float(x["c"][PR.EXIT_M]), mult)
    out = max(out, 0.05)
    charges = B.options_charges(paid * qty, out * qty, day.day)["total"]
    return PR._trade(rid, day, 1, e, paid, xm, out, reason, qty, BY.STOP * paid, charges)


def rules() -> list[dict]:
    R = []
    for sig, win in BASES:
        for fs in FILTER_SETS:
            for ex in EXITS:
                ftag = "+".join(fs) if fs else "NONE"
                R.append({"id": f"CTX-{sig}-{win}-{ftag}-{ex}", "sig": sig, "window": win, "filters": list(fs), "exit": ex,
                          "name": (f"Buy an at-the-money PE/CE on a {BY.NAMES[sig]}, "
                                   f"{'09:30-11:30' if win == 'EARLY' else '09:30-14:30'}"
                                   + (", only when " + " and ".join(FTXT[f] for f in fs) if fs else ", every signal")
                                   + f"; {XTXT[ex]}")})
    return R


def run_rule(rule, days, sym, qty, prevs, ctx_data, mult=1.0) -> list[B.Trade]:
    vix5, other5, oi = ctx_data
    out = []
    for dy in days:
        if dy.day not in prevs:
            continue
        s = BY.signal(dy, prevs[dy.day], rule["sig"], rule["window"])
        if s is None:
            continue
        if rule["filters"]:
            c = context(dy, s[0], s[1], vix5.get(dy.day), other5.get(dy.day), oi.get(dy.day))
            if not all(c.get(f) is True for f in rule["filters"]):      # unknown (no data) counts as "no"
                continue
        t = buy_managed(dy, rule["id"], sym, s[0], s[1], rule["exit"], qty, mult)
        if t is not None:
            out.append(t)
    return out


def coverage(days, ctx_data) -> dict:
    vix5, other5, oi = ctx_data
    n = len(days) or 1
    return {"VIX": sum(1 for d in days if d.day in vix5) / n, "OTHER": sum(1 for d in days if d.day in other5) / n,
            "OI": sum(1 for d in days if d.day in oi) / n}


def run_context(iid, qty, daily, ctx_data, data_dir=PR.DATA_DIR, log=print) -> dict:
    sym = PR.SYMS[iid]
    days = PR.load_days(sym, data_dir)
    n = len(days)
    if n < 150:
        raise ValueError(f"only {n} sessions of option prices")
    prevs = BY.prev_sessions(days, daily)
    a, b = int(n * 0.60), int(n * 0.85)
    parts = {"discovery": days[:a], "confirmation": days[a:b], "holdout": days[b:]}
    items = []
    for rule in rules():
        def runner(part, rule=rule):
            mult = 2.0 if part.endswith("2x") else 1.0
            return run_rule(rule, parts["confirmation" if part.startswith("confirmation") else part], sym, qty, prevs,
                            ctx_data, mult)
        items.append((rule["id"], rule["name"], {k: v for k, v in rule.items() if k not in ("id", "name")}, runner))
    res: list = []
    reached = DEEP._stage(res, items, None, {k: len(v) for k, v in parts.items()}, "context variants in confirmation", log)
    order = {"candidate_for_paper_trading": 0, "rejected": 1, "error": 2}
    res.sort(key=lambda r: (order[r["status"]], -r["stage"]))
    return {"generated_at": datetime.now(IST).isoformat(timespec="seconds"), "sessions": n, "lot": qty,
            "coverage": coverage(days, ctx_data), "periods": {k: [str(v[0].day), str(v[-1].day)] for k, v in parts.items()},
            "tested": len(res), "through_discovery": {"options": reached},
            "candidates": [r["id"] for r in res if r["status"] == "candidate_for_paper_trading"],
            "errors": [r["id"] for r in res if r["status"] == "error"], "results": res}


def summary_text(reps: dict) -> str:
    L = ["🎯 Context + exits test: buyer signals taken only when the market agrees, exits like a trader"]
    for iid, rep in reps.items():
        if "error" in rep:
            L.append(f"{iid}: not run ({rep['error'][:120]})")
            continue
        res = rep["results"]
        cov = rep.get("coverage", {})
        L.append(f"{iid}: {rep['tested']} variants on {rep['sessions']} sessions · {rep['through_discovery']['options']} made "
                 f"money in discovery · {len(rep['candidates'])} passed all four · data: VIX {cov.get('VIX', 0):.0%}, "
                 f"other index {cov.get('OTHER', 0):.0%}, option OI {cov.get('OI', 0):.0%} of days")
        for c in rep["candidates"][:5]:
            r = next(x for x in res if x["id"] == c)
            o, h = r.get("out_of_sample") or {}, r.get("holdout") or {}
            L.append(f"  ✅ {r['name']}: {o.get('trades')} trades, {o.get('expectancy_r') or 0:+.2f}R; "
                     f"holdout {h.get('expectancy_r') or 0:+.2f}R")
        for r in [x for x in res if x["status"] != "candidate_for_paper_trading"][:3]:
            i = r.get("out_of_sample") or r.get("in_sample") or {}
            L.append(f"  ✗ {r['name']}: {i.get('trades', 0)} trades, {i.get('expectancy_r') or 0:+.2f}R · {r['reason'][:90]}")
    ran = [r for r in reps.values() if "error" not in r]
    if ran and not any(r.get("candidates") for r in ran):
        L.append("Verdict: even with context filters and trader-style exits, buying on these signals did not make money reliably.")
    elif ran:
        L.append("Verdict: at least one filtered, managed buyer rule passed all four stages. Nothing changes on the desk "
                 "until you approve it.")
    return "\n".join(L)


def load_context(store, iid) -> tuple[dict, dict, dict]:
    import pravin_oiflow as OF
    try:
        vix5 = by_day_5m(store.load("INDIAVIX", "5minute"))
    except Exception:
        vix5 = {}
    try:
        other5 = by_day_5m(store.load(OTHER[iid], "5minute"))
    except Exception:
        other5 = {}
    try:
        oi = OF.load_features(PR.SYMS[iid])
    except Exception:
        oi = {}
    return vix5, other5, oi


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--id", choices=["NIFTY50", "BANKNIFTY"])
    ap.add_argument("--no-telegram", action="store_true")
    a = ap.parse_args(argv)
    from pravin_kite import LocalStore
    store = LocalStore()
    lots = store.meta().get("lot_sizes", {})
    reps = {}
    for iid in ([a.id] if a.id else list(PR.SYMS)):
        print(f"{iid}: testing {len(rules())} context + exit variants…", flush=True)
        try:
            try:
                daily = store.load(iid, "day")
            except Exception:
                daily = None
            rep = run_context(iid, int(lots.get(iid) or 1), daily, load_context(store, iid),
                              log=lambda m: print(m, flush=True))
            OUT.mkdir(parents=True, exist_ok=True)
            (OUT / f"context_{iid}.json").write_text(json.dumps(rep, indent=1, default=lambda o: o.item() if hasattr(o, "item") else str(o)))
            md = DEEP.to_markdown(iid, rep).replace("# Deep search:", "# Context + exits test:")
            (OUT / f"context_{iid}.md").write_text(md)
            print(md, flush=True)
            reps[iid] = rep
        except ValueError as e:
            reps[iid] = {"error": str(e)}
    try:
        import pravin_registry as REG
        ok = [c for r in reps.values() for c in r.get("candidates", [])]
        REG.record("Context filters and exits", "Buyer signals pay when VIX, the other index, OI and trend agree, with trader exits",
                   "NIFTY, BANKNIFTY options", "HF option prices, VIX, OI", "360 per index",
                   "PROMISING - NOT VALIDATED" if ok else "REJECTED", f"{len(ok)} passed all four stages",
                   report="results/context_*.md", run_id="R13")
    except Exception as e:
        print("registry:", e)
    text = summary_text(reps) + ("\n" + PR.stale_share() if PR.stale_share() else "")
    print("\n" + text)
    if not a.no_telegram:
        try:
            import pravin_notify as NT
            nt = NT.from_env()
            if nt:
                nt.notify(text, loud=False, key=f"context-{datetime.now(IST):%Y%m%d%H%M}", force=True)
        except Exception as e:
            print("telegram:", e)


if __name__ == "__main__":
    main()
