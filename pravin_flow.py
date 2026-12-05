"""Positioning edges: does what big players hold tonight predict tomorrow? Uses the NSE archives
that pravin_history.py downloads (FII/DII positioning, open interest, put-call ratio, option prices),
judged with the same four stages as the strategy lab.

Signals are read after each day's close (when NSE publishes them) and traded the NEXT session:
  1D  from the next open to the next close        2D  from the next open to the close a day later
with a 1% protective stop, futures charges and 1 point slippage a side.

  FII-FOLLOW-x / FII-FADE-x   FII index futures long % at or above x (long) / at or below 100-x (short),
                              or the opposite (fading them)
  FII-CHANGE                  FIIs added longs and cut shorts (long), or the reverse (short)
  PCR-FOLLOW-x / PCR-FADE-x   near-expiry put-call ratio high (puts written: support) / low
  BUILDUP / BUILDUP-ALL       future price and open interest both up (long), price down and OI up
                              (short); ALL adds short covering (long) and long unwinding (short)
  WRITING / WRITING-BIG       more puts than calls written near expiry (long), or the reverse
  WALLS                       closed just above the biggest put OI strike (long) or just below the
                              biggest call OI strike (short)
  CONDOR-REAL-*               (NIFTY) the weekly iron condor again, on REAL option closing prices
                              from the bhavcopy instead of estimates; -FII only when FIIs are balanced

    python pravin_flow.py
"""
from __future__ import annotations

import argparse
import csv
import gzip
import json
from datetime import datetime

import pravin_backtest as B
import pravin_deep as P
from pravin_quant import IST

OUT = P.RESULTS_DIR
NSE_DIR = B.RESULTS_DIR.parent / "data" / "nse"
STOP_PCT = 1.0


# ====================================================================== data
def _read_csv(path):
    try:
        with path.open() as fh:
            return list(csv.DictReader(fh))
    except OSError:
        return []


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def load_frame(iid: str, daily, nse_dir=NSE_DIR) -> list[dict]:
    """One row per session: the index's daily candle + that evening's positioning."""
    sym = "NIFTY" if iid == "NIFTY50" else "BANKNIFTY"
    nse = {r["date"]: r for r in _read_csv(nse_dir / f"daily_{sym}.csv")}
    part = {r["date"]: r for r in _read_csv(nse_dir / "participants.csv")}
    rows = []
    for ts, c in daily.iterrows():
        d = ts.date() if hasattr(ts, "date") else ts
        n, p = nse.get(d.isoformat()), part.get(d.isoformat())
        if n is None:
            continue
        row = {"date": d, "open": float(c["open"]), "high": float(c["high"]), "low": float(c["low"]), "close": float(c["close"])}
        for k in ("fut_close", "fut_oi", "fut_chg_oi", "pcr", "near_pcr", "call_wall", "put_wall", "near_ce_oi",
                  "near_pe_oi", "near_ce_chg_oi", "near_pe_chg_oi"):
            row[k] = _f(n.get(k))
        if p:
            fl, fs = _f(p.get("FII_fut_idx_long")), _f(p.get("FII_fut_idx_short"))
            row["fii_long"], row["fii_short"] = fl, fs
            row["fii_long_pct"] = 100 * fl / (fl + fs) if fl is not None and fs and fl + fs > 0 else None
        rows.append(row)
    for a, b in zip(rows, rows[1:]):                      # day-on-day changes, known at b's close
        b["fut_ret"] = (b["fut_close"] / a["fut_close"] - 1) if a.get("fut_close") and b.get("fut_close") else None
        b["fii_dl"] = (b["fii_long"] - a["fii_long"]) if b.get("fii_long") is not None and a.get("fii_long") is not None else None
        b["fii_ds"] = (b["fii_short"] - a["fii_short"]) if b.get("fii_short") is not None and a.get("fii_short") is not None else None
    return rows


# ====================================================================== signals
def signal(rule: dict, r: dict) -> int:
    k = rule["kind"]
    if k == "fii":
        x = r.get("fii_long_pct")
        if x is None:
            return 0
        d = 1 if x >= rule["x"] else -1 if x <= 100 - rule["x"] else 0
        return d * (-1 if rule.get("fade") else 1)
    if k == "fii_change":
        dl, ds = r.get("fii_dl"), r.get("fii_ds")
        if dl is None or ds is None:
            return 0
        return 1 if dl > 0 and ds <= 0 else -1 if ds > 0 and dl <= 0 else 0
    if k == "pcr":
        x = r.get("near_pcr")
        if x is None:
            return 0
        d = 1 if x >= rule["hi"] else -1 if x <= rule["lo"] else 0
        return d * (-1 if rule.get("fade") else 1)
    if k == "buildup":
        ret, doi = r.get("fut_ret"), r.get("fut_chg_oi")
        if ret is None or doi is None:
            return 0
        if doi > 0:
            return 1 if ret > 0 else -1
        return (1 if ret > 0 else -1) if rule.get("all") else 0
    if k == "writing":
        pe, ce, tot = r.get("near_pe_chg_oi"), r.get("near_ce_chg_oi"), (r.get("near_ce_oi") or 0) + (r.get("near_pe_oi") or 0)
        if pe is None or ce is None or not tot:
            return 0
        diff = (pe - ce) / tot
        return 1 if diff > rule["min"] else -1 if diff < -rule["min"] else 0
    if k == "walls":
        c, cw, pw = r["close"], r.get("call_wall"), r.get("put_wall")
        if pw and 0 <= (c - pw) / c * 100 <= 0.5:
            return 1
        if cw and 0 <= (cw - c) / c * 100 <= 0.5:
            return -1
    return 0


def run_rule(rule, rows, idx, qty, slip):
    out, busy = [], -1
    for i in idx:
        if i <= busy or i + rule["hold"] >= len(rows):
            continue
        d = signal(rule, rows[i])
        if not d:
            continue
        e, last = rows[i + 1], rows[i + rule["hold"]]
        entry = e["open"] + d * slip
        stop = entry * (1 - d * STOP_PCT / 100)
        exit_px, reason = None, "time"
        for j in range(i + 1, i + rule["hold"] + 1):
            x = rows[j]
            if (x["low"] <= stop) if d == 1 else (x["high"] >= stop):
                gap = (x["open"] < stop) if d == 1 else (x["open"] > stop)
                exit_px, reason = (x["open"] if gap and j > i + 1 else stop) - d * slip, "stop"
                break
        if exit_px is None:
            exit_px = last["close"] - d * slip
        risk = abs(entry - stop)
        gross = (exit_px - entry) * d * qty
        buy, sell = (entry, exit_px) if d == 1 else (exit_px, entry)
        ch = B.futures_charges(buy * qty, sell * qty, e["date"])["total"]
        out.append(B.Trade(rule["id"], e["date"], d, str(e["date"]), entry, stop, float("nan"), str(last["date"]), exit_px,
                           reason, qty, risk, gross, ch, gross - ch, (exit_px - entry) * d / risk,
                           (gross - ch) / (risk * qty), "", ""))
        busy = i + rule["hold"] - 1
    return out


# ====================================================================== condor on real prices
def load_options(nse_dir=NSE_DIR) -> dict:
    """{(date, expiry): {(strike, 'CE'|'PE'): price}} from the saved NIFTY option closes."""
    out: dict = {}
    try:
        with gzip.open(nse_dir / "nifty_options_eod.csv.gz", "rt") as fh:
            for r in csv.DictReader(fh):
                px = _f(r["close"]) or _f(r["settle"])
                if px:
                    out.setdefault((r["date"], r["expiry"]), {})[(float(r["strike"]), r["type"])] = px
    except OSError:
        pass
    return out


def run_condor(rule, rows, idx, qty, slip, opts):
    dates = [r["date"].isoformat() for r in rows]
    by_date = {r["date"].isoformat(): r for r in rows}
    expiries = sorted({e for (_, e) in opts})
    exp_set = set(expiries)
    out, i = [], idx.start
    four = 40.0 * (1 + B.GST)
    while i < idx.stop:
        d0 = dates[i]
        if i == 0 or dates[i - 1] not in exp_set:          # open only on the first session after an expiry
            i += 1
            continue
        nxt = min((e for e in expiries if e > d0), default=None)
        book = opts.get((d0, nxt))
        if nxt is None or not book or (rule.get("fii_balanced") and not (40 <= (rows[i].get("fii_long_pct") or 0) <= 60)):
            i += 1
            continue
        S = rows[i]["close"]
        def pick(target, kind, book=book):
            ks = [k for (k, t) in book if t == kind]
            return min(ks, key=lambda k: abs(k - target)) if ks else None
        k1, k2 = pick(S * (1 + rule["short_pct"] / 100), "CE"), pick(S * (1 - rule["short_pct"] / 100), "PE")
        k3, k4 = pick(S * (1 + rule["wing_pct"] / 100), "CE"), pick(S * (1 - rule["wing_pct"] / 100), "PE")
        if None in (k1, k2, k3, k4) or not (k4 < k2 < k1 < k3):
            i += 1
            continue
        sell_in, buy_in = book[(k1, "CE")] + book[(k2, "PE")], book[(k3, "CE")] + book[(k4, "PE")]
        credit = sell_in - buy_in - 4 * slip
        width = max(k3 - k1, k2 - k4)
        max_loss = width - credit
        if credit <= 0 or max_loss <= 0:
            i += 1
            continue
        debit, reason, legs_out, j = None, "expiry", (0.0, 0.0), i + 1
        while j < len(rows) and dates[j] <= nxt:
            if dates[j] == nxt:
                C = by_date[nxt]["close"]
                debit = max(0, C - k1) + max(0, k2 - C) - max(0, C - k3) - max(0, k4 - C)
                break
            bk = opts.get((dates[j], nxt)) or {}
            if rule.get("stop_x") and all(x in bk for x in ((k1, "CE"), (k2, "PE"), (k3, "CE"), (k4, "PE"))):
                so, bo = bk[(k1, "CE")] + bk[(k2, "PE")], bk[(k3, "CE")] + bk[(k4, "PE")]
                if (so - bo) - credit >= rule["stop_x"] * credit:
                    debit, reason, legs_out = so - bo + 4 * slip, "stop", (so, bo)
                    break
            j += 1
        if debit is None:
            i += 1
            continue
        gross = (credit - debit) * qty
        ch = B.options_charges(buy_in * qty, sell_in * qty, rows[i]["date"])["total"] + four
        if reason == "stop":
            ch += B.options_charges(legs_out[0] * qty, legs_out[1] * qty, rows[i]["date"])["total"] + four
        out.append(B.Trade(rule["id"], rows[i]["date"], -1, d0, credit, float("nan"), float("nan"), nxt, debit, reason, qty,
                           max_loss, gross, ch, gross - ch, (credit - debit) / max_loss, (gross - ch) / (max_loss * qty), "", ""))
        i = j + 1
    return out


# ====================================================================== rules and stages
def rules(with_condor: bool) -> list[dict]:
    R = []
    for hold in (1, 2):
        h = f"{hold}D"
        for x in (55, 60, 65):
            R.append({"id": f"FII-FOLLOW-{x}-{h}", "kind": "fii", "x": x, "hold": hold,
                      "name": f"Follow FIIs: long when their index futures are {x}%+ long, short at {100 - x}% or less ({h})"})
            R.append({"id": f"FII-FADE-{x}-{h}", "kind": "fii", "x": x, "fade": True, "hold": hold,
                      "name": f"Fade FIIs: short when they are {x}%+ long, long at {100 - x}% or less ({h})"})
        R.append({"id": f"FII-CHANGE-{h}", "kind": "fii_change", "hold": hold,
                  "name": f"FIIs added longs and cut shorts (long), or the reverse (short) ({h})"})
        for hi, lo in ((1.2, 0.8), (1.3, 0.7)):
            R.append({"id": f"PCR-FOLLOW-{hi:g}-{h}", "kind": "pcr", "hi": hi, "lo": lo, "hold": hold,
                      "name": f"Near-expiry PCR {hi:g}+ long (puts written), {lo:g} or less short ({h})"})
            R.append({"id": f"PCR-FADE-{hi:g}-{h}", "kind": "pcr", "hi": hi, "lo": lo, "fade": True, "hold": hold,
                      "name": f"Near-expiry PCR {hi:g}+ short (crowded), {lo:g} or less long ({h})"})
        R.append({"id": f"BUILDUP-{h}", "kind": "buildup", "hold": hold, "name": f"Futures long / short build-up ({h})"})
        R.append({"id": f"BUILDUP-ALL-{h}", "kind": "buildup", "all": True, "hold": hold,
                  "name": f"Futures build-up, short covering and long unwinding ({h})"})
        R.append({"id": f"WRITING-{h}", "kind": "writing", "min": 0.0, "hold": hold,
                  "name": f"More puts written than calls near expiry (long), or the reverse ({h})"})
        R.append({"id": f"WRITING-BIG-{h}", "kind": "writing", "min": 0.03, "hold": hold,
                  "name": f"Clearly more puts written than calls (3% of OI) near expiry, or the reverse ({h})"})
        R.append({"id": f"WALLS-{h}", "kind": "walls", "hold": hold,
                  "name": f"Closed just above the put wall (long) / just below the call wall (short) ({h})"})
    if with_condor:
        for wing in (3.0, 2.0):
            for stop in (None, 1.5):
                R.append({"id": f"CONDOR-REAL-1.5-{wing:g}{'-STOP' if stop else ''}", "kind": "condor", "short_pct": 1.5,
                          "wing_pct": wing, "stop_x": stop,
                          "name": f"NIFTY weekly iron condor on REAL prices: sell ±1.5%, buy ±{wing:g}%"
                                  + (", stop at 1.5x credit" if stop else "")})
        R.append({"id": "CONDOR-REAL-1.5-3-FII", "kind": "condor", "short_pct": 1.5, "wing_pct": 3.0, "fii_balanced": True,
                  "name": "NIFTY weekly iron condor on REAL prices, only when FIIs are balanced (40-60% long)"})
    return R


def run_flow(iid, daily, qty, slippage=1.0, nse_dir=NSE_DIR, log=print) -> dict:
    rows = load_frame(iid, daily, nse_dir)
    if len(rows) < 250:
        raise ValueError(f"Only {len(rows)} days of NSE history; run pravin_history.py first (needs ~250+).")
    n = len(rows)
    a, b = int(n * 0.60), int(n * 0.85)
    ranges = {"discovery": range(0, a), "confirmation": range(a, b), "holdout": range(b, n)}
    opts = load_options(nse_dir) if iid == "NIFTY50" else {}
    items = []
    for rule in rules(bool(opts)):
        def runner(part, rule=rule):
            rng = ranges["confirmation" if part.startswith("confirmation") else part]
            sl = slippage * (2 if part.endswith("2x") else 1)
            if rule["kind"] == "condor":
                return run_condor(rule, rows, rng, qty, 0.75 * sl, opts)
            return run_rule(rule, rows, rng, qty, sl)
        items.append((rule["id"], rule["name"], {k: v for k, v in rule.items() if k not in ("id", "name")}, runner))
    res = []
    reached = P._stage(res, items, None, {k: len(v) for k, v in ranges.items()}, "positioning variants in confirmation", log)
    order = {"candidate_for_paper_trading": 0, "rejected": 1, "error": 2}
    res.sort(key=lambda r: (order[r["status"]], -r["stage"]))
    return {"generated_at": datetime.now(IST).isoformat(timespec="seconds"), "sessions": n,
            "periods": {k: [str(rows[v.start]["date"]), str(rows[v.stop - 1]["date"])] for k, v in ranges.items()},
            "tested": len(res), "through_discovery": {"flow": reached}, "real_option_prices": bool(opts),
            "candidates": [r["id"] for r in res if r["status"] == "candidate_for_paper_trading"],
            "errors": [r["id"] for r in res if r["status"] == "error"], "results": res}


def summary_text(reps):
    out = ["🧭 Positioning test finished"]
    for iid, rep in reps.items():
        if "error" in rep:
            out.append(f"{iid}: not run ({rep['error'][:140]})")
            continue
        out.append(f"{iid}: {rep['tested']} variants on {rep['sessions']} days · {rep['through_discovery']['flow']} past "
                   f"discovery · {len(rep['candidates'])} candidate(s)")
        for c in rep["candidates"][:6]:
            r = next(x for x in rep["results"] if x["id"] == c)
            o = r.get("out_of_sample") or {}
            out.append(f"  ✅ {r['name']}: {o.get('trades')} trades, {o.get('win_rate_pct') or 0:.0f}% wins, "
                       f"{o.get('expectancy_r') or 0:+.2f}R a trade after costs")
        cond = [r for r in rep["results"] if r["id"].startswith("CONDOR-REAL")]
        for r in cond[:3]:
            i, o = r.get("in_sample") or {}, r.get("out_of_sample") or {}
            out.append(f"  condor {r['id']}: {i.get('trades', 0)} / {o.get('trades', '—')} trades, "
                       f"{(i.get('expectancy_r') or 0):+.2f}R / {(o.get('expectancy_r') or 0):+.2f}R ({r['status']})")
    ran = [r for r in reps.values() if "error" not in r]
    if ran and not any(r["candidates"] for r in ran):
        out.append("Nothing survived every test.")
    elif ran:
        out.append("Send this to Claude: survivors become PAPER CANDIDATE suggestions.")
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
        try:
            rep = run_flow(iid, B._date_index(st.load(iid, "day")), int(lots.get(iid) or 1))
            OUT.mkdir(parents=True, exist_ok=True)
            (OUT / f"flow_{iid}.json").write_text(json.dumps(rep, indent=1, default=lambda o: o.item() if hasattr(o, "item") else str(o)))
            md = P.to_markdown(iid, rep).replace("# Deep search:", "# Positioning edges:")
            (OUT / f"flow_{iid}.md").write_text(md)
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
                nt.notify(text, loud=False, key=f"flow-{datetime.now(IST):%Y%m%d%H%M}", force=True)
        except Exception as e:
            print("telegram:", e)


if __name__ == "__main__":
    main()
