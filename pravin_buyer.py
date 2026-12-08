"""Option BUYER test: buy a PE or a CE on reversals and big-move breaks, with REAL option prices.

Asked for on 8 Dec 2026, after BANKNIFTY fell about 500 points from R2 with no trade on the desk.
Earlier reversal tests used index points, which is the best case for a buyer (no time decay, no
option spread). This one buys the actual option, at its real 1-minute prices (the same data as the
expiry-straddle test: NIFTY weekly options from 2021, BANKNIFTY monthly), pays Zerodha's charges
and slippage, and goes through the same four stages (discovery, confirmation with the many-rules
correction and double slippage, stability, holdout).

The signals, judged on 5-minute candles built from 1-minute index prices; one trade a day per rule:
  REJ-R1S1 / REJ-R2S2 / REJ-PD / REJ-ALL
      a candle reaches a resistance (R1, R2, PDH) and closes back below it, red -> buy a PE;
      the mirror at a support (S1, S2, PDL), green -> buy a CE. The first such candle of the day.
  RUN-40 / RUN-70
      after the index has come off its day's high by 0.4% (0.7%), the first 5-minute close below
      the opening range (first 15 minutes) -> buy a PE; the mirror from the low -> buy a CE.
Filters:  window 09:30-11:30 or 09:30-14:30 · any VIX, or only when India VIX is above its
          20-day median (nervous days move more)
Strike:   at the money, or one strike in the money (less time decay)
Exit:     QUICK  stop -30%, target +40%, out after 30 minutes
          SWING  stop -30%, target +60%, out after 45 minutes
          DAY    stop -30%, no target, out at 15:15
That is 6 signals x 2 windows x 2 VIX x 2 strikes x 3 exits = 144 variants per index.

Read-only research. Results go to results/buyer_<INDEX>.json and .md; nothing reaches the desk
unless a variant passes and you approve it.

    python pravin_buyer.py                 # both indices, Telegram summary
    python pravin_buyer.py --no-telegram
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime, time

import numpy as np

import pravin_backtest as B
import pravin_deep as DEEP  # the staged four-stage test every lab uses
import pravin_premium as PR
from pravin_quant import IST

OUT = PR.OUT
STOP = 0.30
EXITS = {"QUICK": (0.40, 30), "SWING": (0.60, 45), "DAY": (None, None)}
WINDOWS = {"EARLY": (time(9, 30), time(11, 30)), "ALL": (time(9, 30), time(14, 30))}
SIGNALS = ("REJ-R1S1", "REJ-R2S2", "REJ-PD", "REJ-ALL", "RUN-40", "RUN-70")
NAMES = {"REJ-R1S1": "rejection at R1/S1", "REJ-R2S2": "rejection at R2/S2", "REJ-PD": "rejection at PDH/PDL",
         "REJ-ALL": "rejection at R1/R2/PDH or S1/S2/PDL", "RUN-40": "opening-range break after a 0.4% run",
         "RUN-70": "opening-range break after a 0.7% run"}


def levels(prev: dict) -> dict:
    """Floor pivots from the previous session's high, low and close."""
    h, lo, c = prev["high"], prev["low"], prev["close"]
    p = (h + lo + c) / 3
    return {"R1": 2 * p - lo, "S1": 2 * p - h, "R2": p + (h - lo), "S2": p - (h - lo), "PDH": h, "PDL": lo}


def _m(t: time) -> int:
    return (t.hour - 9) * 60 + t.minute - 15


def bars5(day: PR.Day):
    """5-minute candles from the 1-minute index prices: (last minute index, open, high, low, close)."""
    out = []
    for s in range(0, PR.N_MIN - 4, 5):
        e = s + 4
        o = day.s_c[s - 1] if s else day.s_c[0]
        out.append((e, float(o), float(day.s_h[s:e + 1].max()), float(day.s_l[s:e + 1].min()), float(day.s_c[e])))
    return out


def signal(day: PR.Day, prev: dict, sig: str, window: str):
    """(minute of the signal candle's close, +1 buy CE / -1 buy PE) or None."""
    lo_t, hi_t = WINDOWS[window]
    bars = bars5(day)
    lv = levels(prev)
    res = {"REJ-R1S1": ["R1"], "REJ-R2S2": ["R2"], "REJ-PD": ["PDH"], "REJ-ALL": ["R1", "R2", "PDH"]}
    sup = {"REJ-R1S1": ["S1"], "REJ-R2S2": ["S2"], "REJ-PD": ["PDL"], "REJ-ALL": ["S1", "S2", "PDL"]}
    orh = float(day.s_h[:15].max())
    orl = float(day.s_l[:15].min())
    day_hi, day_lo = -np.inf, np.inf
    for e, o, h, lo, c in bars:
        prior_hi, prior_lo = day_hi, day_lo
        day_hi, day_lo = max(day_hi, h), min(day_lo, lo)
        in_win = _m(lo_t) <= e <= _m(hi_t)
        if sig.startswith("REJ"):
            if not in_win:
                continue
            if any(h >= lv[n] > c for n in res[sig]) and c < o:      # reached a resistance, closed red below it
                return e, -1
            if any(lo <= lv[n] < c for n in sup[sig]) and c > o:     # reached a support, closed green above it
                return e, 1
        else:
            if e < 14 or not in_win:
                continue
            need = (40 if sig == "RUN-40" else 70) / 10000
            if c < orl and prior_hi > -np.inf and (prior_hi - c) / prior_hi >= need:
                return e, -1
            if c > orh and prior_lo < np.inf and (c - prior_lo) / prior_lo >= need:
                return e, 1
    return None


def buy(day: PR.Day, rid: str, sym: str, m: int, d: int, strike: str, exit_: str, qty: int, mult: float = 1.0):
    """Buy the option at the next minute's open; stop -30%, target and time stop by exit_; out by 15:15."""
    e = m + 1
    if e >= PR.EXIT_M:
        return None
    step = PR.STEP[sym]
    atm = round(day.s_c[m] / step) * step
    typ = "CE" if d == 1 else "PE"
    k = atm if strike == "ATM" else (atm - step if d == 1 else atm + step)
    x = day.leg(k, typ, e)
    if x is None:
        return None
    paid = float(x["o"][e]) + PR.slip(float(x["o"][e]), mult)
    if paid <= 2:
        return None
    tgt_pct, hold = EXITS[exit_]
    stop_l = paid * (1 - STOP)
    tgt = paid * (1 + tgt_pct) if tgt_pct else None
    last = min(PR.EXIT_M, e + hold) if hold else PR.EXIT_M
    out, reason, xm = None, "time", last
    for j in range(e, last + 1):
        if x["o"][j] <= stop_l and j > e:
            out, reason, xm = float(x["o"][j]) - PR.slip(float(x["o"][j]), mult), "stop", j
            break
        if x["l"][j] <= stop_l:
            out, reason, xm = stop_l - PR.slip(stop_l, mult), "stop", j
            break
        if tgt and x["h"][j] >= tgt:
            out, reason, xm = tgt - PR.slip(tgt, mult), "target", j
            break
    if out is None:
        out = float(x["c"][last]) - PR.slip(float(x["c"][last]), mult)
    out = max(out, 0.05)
    charges = B.options_charges(paid * qty, out * qty, day.day)["total"]
    return PR._trade(rid, day, 1, e, paid, xm, out, reason, qty, STOP * paid, charges)


def rules() -> list[dict]:
    R = []
    for sig in SIGNALS:
        for win in WINDOWS:
            for vix in ("ANY", "HIGH"):
                for strike in ("ATM", "ITM1"):
                    for ex in EXITS:
                        R.append({"id": f"BUY-{sig}-{win}-{vix}-{strike}-{ex}", "sig": sig, "window": win, "vix": vix,
                                  "strike": strike, "exit": ex,
                                  "name": (f"Buy {'an at-the-money' if strike == 'ATM' else 'a one-strike in-the-money'} "
                                           f"PE/CE on a {NAMES[sig]}, {'09:30-11:30' if win == 'EARLY' else '09:30-14:30'}"
                                           f"{', India VIX above its 20-day median' if vix == 'HIGH' else ''}; "
                                           + {"QUICK": "stop -30%, target +40%, out after 30 min",
                                              "SWING": "stop -30%, target +60%, out after 45 min",
                                              "DAY": "stop -30%, out at 15:15"}[ex])})
    return R


def high_vix_days(vix: dict) -> set:
    ds = sorted(vix)
    return {d for d in ds[21:]} - PR.calm_days(vix)


def prev_sessions(days: list[PR.Day], daily=None) -> dict:
    """{session: previous session's high/low/close}: the official daily candles when given, else 1-minute data."""
    out = {}
    if daily is not None and len(daily):
        dd = {(i.date() if hasattr(i, "date") else i): r for i, r in daily.iterrows()}
        keys = sorted(dd)
        for d in days:
            before = [k for k in keys[-4000:] if k < d.day]
            if before:
                r = dd[before[-1]]
                out[d.day] = {"high": float(r["high"]), "low": float(r["low"]), "close": float(r["close"])}
        if out:
            return out
    for a, b in zip(days, days[1:]):
        out[b.day] = {"high": float(a.s_h.max()), "low": float(a.s_l.min()), "close": float(a.s_c[-1])}
    return out


def run_rule(rule, days, sym, qty, prevs: dict, high: set | None, mult=1.0) -> list[B.Trade]:
    out = []
    for d in days:
        if d.day not in prevs or rule["vix"] == "HIGH" and (high is None or d.day not in high):
            continue
        s = signal(d, prevs[d.day], rule["sig"], rule["window"])
        if s is None:
            continue
        t = buy(d, rule["id"], sym, s[0], s[1], rule["strike"], rule["exit"], qty, mult)
        if t is not None:
            out.append(t)
    return out


def run_buyer(iid, qty, vix: dict | None, daily=None, data_dir=PR.DATA_DIR, log=print) -> dict:
    sym = PR.SYMS[iid]
    days = PR.load_days(sym, data_dir)
    n = len(days)
    if n < 150:
        raise ValueError(f"only {n} sessions of option prices; run 'pravin_premium.py fetch' first")
    prevs = prev_sessions(days, daily)
    a, b = int(n * 0.60), int(n * 0.85)
    parts = {"discovery": days[:a], "confirmation": days[a:b], "holdout": days[b:]}
    high = high_vix_days(vix) if vix else None
    R = [r for r in rules() if high is not None or r["vix"] == "ANY"]
    items = []
    for rule in R:
        def runner(part, rule=rule):
            mult = 2.0 if part.endswith("2x") else 1.0
            return run_rule(rule, parts["confirmation" if part.startswith("confirmation") else part], sym, qty,
                            prevs, high, mult)
        items.append((rule["id"], rule["name"], {k: v for k, v in rule.items() if k not in ("id", "name")}, runner))
    res: list = []
    reached = DEEP._stage(res, items, None, {k: len(v) for k, v in parts.items()}, "buyer variants in confirmation", log)
    order = {"candidate_for_paper_trading": 0, "rejected": 1, "error": 2}
    res.sort(key=lambda r: (order[r["status"]], -r["stage"]))
    return {"generated_at": datetime.now(IST).isoformat(timespec="seconds"), "sessions": n, "lot": qty,
            "vix_filter": high is not None, "periods": {k: [str(v[0].day), str(v[-1].day)] for k, v in parts.items()},
            "tested": len(res), "through_discovery": {"options": reached},
            "candidates": [r["id"] for r in res if r["status"] == "candidate_for_paper_trading"],
            "errors": [r["id"] for r in res if r["status"] == "error"], "results": res}


def summary_text(reps: dict) -> str:
    L = ["🛒 Option BUYER test (real option prices): buy PE/CE on reversals and big-move breaks"]
    for iid, rep in reps.items():
        if "error" in rep:
            L.append(f"{iid}: not run ({rep['error'][:120]})")
            continue
        res = rep["results"]
        conf = sum(1 for r in res if r["stage"] >= 2)
        L.append(f"{iid}: {rep['tested']} variants on {rep['sessions']} sessions · {rep['through_discovery']['options']} past "
                 f"discovery · {conf} past confirmation · {len(rep['candidates'])} passed all four")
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
        L.append("Verdict: buying options on these signals did not make money reliably after charges.")
    elif ran:
        L.append("Verdict: at least one buyer rule passed all four stages. Nothing changes on the desk until you approve it.")
    return "\n".join(L)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--no-telegram", action="store_true")
    a = ap.parse_args(argv)
    import pravin_edges as E
    from pravin_kite import LocalStore
    store = LocalStore()
    lots = store.meta().get("lot_sizes", {})
    vix = E.load_vix(store) or None
    reps = {}
    for iid in PR.SYMS:
        try:
            try:
                daily = store.load(iid, "day")
            except Exception:
                daily = None
            rep = run_buyer(iid, int(lots.get(iid) or 1), vix, daily)
            OUT.mkdir(parents=True, exist_ok=True)
            (OUT / f"buyer_{iid}.json").write_text(json.dumps(rep, indent=1, default=lambda o: o.item() if hasattr(o, "item") else str(o)))
            md = DEEP.to_markdown(iid, rep).replace("# Deep search:", "# Option buyer test:")
            (OUT / f"buyer_{iid}.md").write_text(md)
            print(md)
            reps[iid] = rep
        except ValueError as e:
            reps[iid] = {"error": str(e)}
    try:
        import pravin_registry as REG
        ok = [c for r in reps.values() for c in r.get("candidates", [])]
        REG.record("Option buyer", "Buying PE/CE on level rejections or big-move breaks pays with real premiums",
                   "NIFTY, BANKNIFTY options", "HF option prices", "144 per index",
                   "PROMISING - NOT VALIDATED" if ok else "REJECTED", f"{len(ok)} passed all four stages",
                   report="results/buyer_*.md")
    except Exception as e:
        print("registry:", e)
    text = summary_text(reps) + ("\n" + PR.stale_share() if PR.stale_share() else "")
    print("\n" + text)
    if not a.no_telegram:
        try:
            import pravin_notify as NT
            nt = NT.from_env()
            if nt:
                nt.notify(text, loud=False, key=f"buyer-{datetime.now(IST):%Y%m%d%H%M}", force=True)
        except Exception as e:
            print("telegram:", e)


if __name__ == "__main__":
    main()
