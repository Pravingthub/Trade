"""Hypothesis H1: the BANKNIFTY R1/S1 rejection, tested ONCE on its untouched holdout.

Pre-registered 8 Dec 2026, after experiment 1 (registry) showed, in its confirmation years:
the signal on all days +0.24R, and on mid-width CPR days +0.58R (101 trades), failing only the
strictest two checks. Experiment 1 opened its holdout only for passing cells, so the holdout
(the last 15% of sessions, the dates in results/exp1_BANKNIFTY.json) has never been looked at for
this signal. The rules below were fixed before this file was run and are not changed afterwards.

  H1A  BANKNIFTY, a red 5-minute candle reaching R1 and closing back below it (short), or a green
       one at S1 (long), 09:30-11:30, stop just beyond the candle, held to 15:15; every day.
  H1B  the same, only when the CPR width rank is in experiment 1's middle third.
  Each passes if, in the holdout: at least 30 trades (H1B: 15), average R above zero at normal AND
  double slippage, and one-sided p below 0.025 (two hypotheses). Otherwise REJECTED, for good.

Index points with futures charges (a proxy for trading BANKNIFTY futures). As a buyer, note that
the same signal in monthly BANKNIFTY options lost money (registry R11): an index edge is not an
option-buying edge. Read-only; result in results/h1_BANKNIFTY.json/.md, the registry and Telegram.

    python pravin_h1.py
"""
from __future__ import annotations

import json
from datetime import date, datetime

import numpy as np

import pravin_backtest as B
import pravin_exp as X
import pravin_lab as LAB
from pravin_quant import IST

OUT = B.RESULTS_DIR
ALPHA = 0.025


def run(daily, intraday, qty: int, exp1: dict) -> dict:
    h0, h1 = (date.fromisoformat(x) for x in exp1["periods"]["holdout"])
    lo, hi = (float(x) for x in exp1["thresholds"]["cpr_width"])
    ctxs = [c for c in B.build_contexts(daily, intraday) if h0 <= c.day <= h1]
    if not ctxs:
        raise ValueError("no holdout sessions in the stored data")
    res = {}
    for name, keep, need in (("H1A", lambda c: True, 30), ("H1B", lambda c: c.width_pct_rank is not None and lo < c.width_pct_rank <= hi, 15)):
        sub = [c for c in ctxs if keep(c)]
        t1 = [(t.day, float(t.r_net), float(t.net)) for t in LAB.run_rule(LAB.H1, sub, qty, 1.0)]
        t2 = [(t.day, float(t.r_net), float(t.net)) for t in LAB.run_rule(LAB.H1, sub, qty, 2.0)]
        s1, s2 = X.stats(t1), X.stats(t2)
        eq = np.cumsum([x[2] for x in t1]) if t1 else np.array([0.0])
        dd = float((eq - np.maximum.accumulate(eq)).min()) if len(eq) else 0.0
        years = {}
        for d, r, _ in t1:
            years[str(d.year)] = round(years.get(str(d.year), 0.0) + r, 2)
        checks = {f"{need}+ trades": s1["trades"] >= need, "positive": s1.get("avg_r", -1) > 0,
                  "positive at double slippage": s2.get("avg_r", -1) > 0, f"p < {ALPHA}": s1.get("p", 1) < ALPHA}
        res[name] = {"sessions": len(sub), "normal": s1, "double_slippage": s2, "max_drawdown_rs": dd,
                     "r_by_year": years, "checks": checks, "passed": all(checks.values())}
    return {"generated_at": datetime.now(IST).isoformat(timespec="seconds"), "holdout": [str(h0), str(h1)],
            "cpr_mid_band": [lo, hi], "results": res}


def text(rep: dict) -> str:
    L = [f"🔒 Hypothesis H1 (BANKNIFTY R1/S1 rejection), holdout opened once: {rep['holdout'][0]} to {rep['holdout'][1]}"]
    for k, r in rep["results"].items():
        s, s2 = r["normal"], r["double_slippage"]
        verdict = "PASSED → VALIDATED FOR PAPER TRADING" if r["passed"] else "REJECTED (" + ", ".join(
            n for n, ok in r["checks"].items() if not ok) + ")"
        L.append(f"{k}{' (mid CPR width)' if k == 'H1B' else ' (every day)'}: {s['trades']} trades, {s.get('avg_r', 0):+.2f}R "
                 f"({s2.get('avg_r', 0):+.2f}R at 2x slippage), Rs {s.get('rupees', 0):,.0f}/lot, p={s.get('p', 1):.3f}, "
                 f"worst drawdown Rs {r['max_drawdown_rs']:,.0f} → {verdict}")
    L.append("Either way, the desk keeps showing H1 as a paper signal so its live record builds up.")
    return "\n".join(L)


def main():
    from pravin_kite import LocalStore
    st = LocalStore()
    exp1 = json.loads((OUT / "exp1_BANKNIFTY.json").read_text())
    qty = int(st.meta().get("lot_sizes", {}).get("BANKNIFTY") or 1)
    rep = run(st.load("BANKNIFTY", "day"), st.load("BANKNIFTY", "5minute"), qty, exp1)
    (OUT / "h1_BANKNIFTY.json").write_text(json.dumps(rep, indent=1, default=str))
    msg = text(rep)
    (OUT / "h1_BANKNIFTY.md").write_text("# Hypothesis H1 holdout\n\n" + msg.replace("\n", "\n\n"))
    print(msg)
    try:
        import pravin_registry as REG
        ok = [k for k, r in rep["results"].items() if r["passed"]]
        REG.record("H1: BANKNIFTY R1/S1 rejection, holdout", "Pre-registered from Exp 1: the signal (H1A) and its mid-CPR "
                   "version (H1B) are positive on the untouched holdout", "BANKNIFTY", "Kite 5-minute, holdout only",
                   "2", "VALIDATED FOR PAPER TRADING" if ok else "REJECTED", ", ".join(ok) + " passed" if ok else "0 passed",
                   split="holdout opened once", holdout_opened="yes, once", report="results/h1_BANKNIFTY.md")
    except Exception as e:
        print("registry:", e)
    try:
        import pravin_notify as NT
        nt = NT.from_env()
        if nt:
            nt.notify(msg, loud=False, key=f"h1-{datetime.now(IST):%Y%m%d%H%M}", force=True)
    except Exception as e:
        print("telegram:", e)


if __name__ == "__main__":
    main()
