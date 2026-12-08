"""Walk-forward test: do the rules that worked RECENTLY keep working next month?

The lab asks "does one fixed rule make money across all years?" (no rule passed, 12 years, both
indices). This asks the question a trader who adapts would ask: each month, look only at the last
6 or 12 months, pick the 1 or 3 rules that did best there, trade only those next month, on data the
pick never saw; then move forward a month and repeat. If edges rotate (a rule works for a while,
then another one takes over), this makes money on the unseen months. If it loses, the recent
winners were mostly luck too.

Two families, each with every rule's trades computed once for the whole history:
  index   the 172 lab rules + the 4 desk rules, in index points (5-minute candles, 2015-2026).
          For an option BUYER this is the best case: no time decay, no option spread.
  buyer   the 144 option-buyer rules with REAL option prices (NIFTY from 2021, BANKNIFTY from 2024).
8 ways of choosing per family: look back 6 or 12 months · keep the best 1 or 3 · rank by total R
or by average R (at least 8 trades). A rule is only picked if it made money in the look-back.

A way of choosing passes only if, on the unseen months: it made money after charges at normal AND
double slippage, the average is above zero beyond luck (one-sided p below 0.05/8, for trying 8 ways),
and it beat picking rules at random (better than 95% of 300 random pickers). Read-only research:
results go to results/walk_<INDEX>.json and .md and a Telegram summary.

    python pravin_walk.py                  # both indices, both families
    python pravin_walk.py --family index --id NIFTY50 --no-telegram
"""
from __future__ import annotations

import argparse
import json
import math
from collections import defaultdict
from datetime import date, datetime

import numpy as np

import pravin_backtest as B
from pravin_quant import IST

OUT = B.RESULTS_DIR
LOOKBACKS = (6, 12)
KEEP = (1, 3)
SCORES = ("total", "average")
MIN_TRADES_AVG = 8
RANDOM_REPS = 300
CONFIGS = [(lb, k, sc) for lb in LOOKBACKS for k in KEEP for sc in SCORES]
ALPHA = 0.05 / len(CONFIGS)


def _mi(d: date) -> int:
    return d.year * 12 + d.month - 1


def _label(m: int) -> str:
    return f"{m // 12}-{m % 12 + 1:02d}"


# ---------------------------------------------------------------- every rule's trades, once
def index_trades(daily, intraday, qty: int, log=print) -> tuple[dict, dict, dict]:
    """{rule_id: [(day, r_net, net_rs)]} at normal and double slippage, plus {rule_id: name}."""
    import pravin_lab as LAB
    ctxs = B.build_contexts(daily, intraday)
    rules = list(LAB.STRATEGIES) + [s for s in B.STRATEGIES if s.id not in {x.id for x in LAB.STRATEGIES}]
    t1, t2, names = {}, {}, {}
    for k, s in enumerate(rules, 1):
        try:
            a = LAB.run_rule(s, ctxs, qty, 1.0)
            b = LAB.run_rule(s, ctxs, qty, 2.0)
        except Exception as e:                       # one faulty rule never stops the rest
            log(f"  {s.id} failed: {type(e).__name__}")
            continue
        t1[s.id] = [(t.day, float(t.r_net), float(t.net)) for t in a]
        t2[s.id] = [(t.day, float(t.r_net), float(t.net)) for t in b]
        names[s.id] = s.name
        if k % 25 == 0:
            log(f"  index rules: {k}/{len(rules)}")
    return t1, t2, names


def buyer_trades(iid: str, qty: int, vix, daily, log=print) -> tuple[dict, dict, dict]:
    import pravin_buyer as BY
    import pravin_premium as PR
    sym = PR.SYMS[iid]
    days = PR.load_days(sym)
    if len(days) < 150:
        raise ValueError(f"only {len(days)} sessions of option prices")
    prevs = BY.prev_sessions(days, daily)
    high = BY.high_vix_days(vix) if vix else None
    t1, t2, names = {}, {}, {}
    R = [r for r in BY.rules() if high is not None or r["vix"] == "ANY"]
    for k, r in enumerate(R, 1):
        a = BY.run_rule(r, days, sym, qty, prevs, high, 1.0)
        b = BY.run_rule(r, days, sym, qty, prevs, high, 2.0)
        t1[r["id"]] = [(t.day, float(t.r_net), float(t.net)) for t in a]
        t2[r["id"]] = [(t.day, float(t.r_net), float(t.net)) for t in b]
        names[r["id"]] = r["name"]
        if k % 24 == 0:
            log(f"  buyer rules: {k}/{len(R)}")
    return t1, t2, names


# ---------------------------------------------------------------- the walk
def _by_month(trades: dict) -> dict:
    out = defaultdict(lambda: defaultdict(list))
    for rid, ts in trades.items():
        for d, r, rs in ts:
            out[rid][_mi(d)].append((d, r, rs))
    return out


def _score(rows: list, how: str) -> float | None:
    if not rows:
        return None
    rs = [r for _, r, _ in rows]
    if how == "total":
        return float(sum(rs))
    return float(np.mean(rs)) if len(rs) >= MIN_TRADES_AVG else None


class Grid:
    """Every rule's R summed per calendar month (and trade counts), for fast look-backs."""

    def __init__(self, t1: dict):
        self.ids = sorted(t1)
        months = sorted({_mi(d) for ts in t1.values() for d, _, _ in ts})
        self.m0 = months[0] if months else 0
        self.n_m = (months[-1] - self.m0 + 1) if months else 0
        self.sum = np.zeros((len(self.ids), self.n_m))
        self.cnt = np.zeros((len(self.ids), self.n_m))
        for i, rid in enumerate(self.ids):
            for d, r, _ in t1[rid]:
                j = _mi(d) - self.m0
                self.sum[i, j] += r
                self.cnt[i, j] += 1
        z = np.zeros((len(self.ids), 1))
        self.cs = np.hstack([z, np.cumsum(self.sum, axis=1)])
        self.cc = np.hstack([z, np.cumsum(self.cnt, axis=1)])

    def window(self, j: int, lookback: int):
        a = max(0, j - lookback)
        return self.cs[:, j] - self.cs[:, a], self.cc[:, j] - self.cc[:, a]


def _choose(g: Grid, j: int, lookback: int, keep: int, score: str) -> list[int]:
    tot, n = g.window(j, lookback)
    if score == "total":
        sc = np.where(n > 0, tot, -np.inf)
    else:
        sc = np.where(n >= MIN_TRADES_AVG, tot / np.maximum(n, 1), -np.inf)
    order = np.argsort(-sc, kind="stable")
    return [int(i) for i in order[:keep] if sc[i] > 0]


def walk(t1: dict, t2: dict, lookback: int, keep: int, score: str, grid: Grid | None = None) -> dict:
    """Month by month: pick from the look-back only, trade the next month. Returns the unseen trades."""
    g = grid or Grid(t1)
    m1, m2 = _by_month(t1), _by_month(t2)
    got, got2, picks, months = [], [], [], []
    for j in range(lookback, g.n_m):
        m = g.m0 + j
        chosen = [g.ids[i] for i in _choose(g, j, lookback, keep, score)]
        months.append(m)
        picks.append((m, chosen))
        for rid in chosen:
            got += m1[rid].get(m, [])
            got2 += m2.get(rid, {}).get(m, [])
    return {"months": months, "trades": got, "trades_2x": got2, "picks": picks}


def random_avg(g: Grid, lookback: int, keep: int, rng) -> float:
    """Average R of a picker that chooses `keep` rules at random among those that traded in the look-back."""
    tot = cnt = 0.0
    for j in range(lookback, g.n_m):
        _, n = g.window(j, lookback)
        pool = np.flatnonzero(n > 0)
        if len(pool) == 0:
            continue
        ch = rng.choice(pool, size=min(keep, len(pool)), replace=False)
        tot += g.sum[ch, j].sum()
        cnt += g.cnt[ch, j].sum()
    return tot / cnt if cnt else 0.0


def _p_one_sided(r: list[float]) -> float:
    n = len(r)
    if n < 2:
        return 1.0
    sd = float(np.std(r, ddof=1))
    if sd == 0:
        return 0.0 if np.mean(r) > 0 else 1.0
    t = float(np.mean(r)) / (sd / math.sqrt(n))
    return 0.5 * math.erfc(t / math.sqrt(2))


def summarise(w: dict) -> dict:
    r = [x[1] for x in w["trades"]]
    r2 = [x[1] for x in w["trades_2x"]]
    rs = [x[2] for x in w["trades"]]
    bym = defaultdict(float)
    for d, x, _ in w["trades"]:
        bym[_mi(d)] += x
    act = [w for w in w["months"] if w in bym]
    byy = defaultdict(float)
    for d, x, _ in w["trades"]:
        byy[d.year] += x
    return {"months": len(w["months"]), "months_traded": len(act),
            "months_positive": sum(1 for m in act if bym[m] > 0), "trades": len(r),
            "avg_r": float(np.mean(r)) if r else 0.0, "total_r": float(sum(r)),
            "avg_r_2x": float(np.mean(r2)) if r2 else 0.0, "rupees_per_lot": float(sum(rs)),
            "p": _p_one_sided(r), "by_year": {str(y): round(v, 1) for y, v in sorted(byy.items())},
            "first": _label(w["months"][0]) if w["months"] else "", "last": _label(w["months"][-1]) if w["months"] else ""}


def evaluate(t1: dict, t2: dict, names: dict, seed: int = 7, reps: int = RANDOM_REPS) -> dict:
    rng = np.random.default_rng(seed)
    g = Grid(t1)
    out = []
    for lb, k, sc in CONFIGS:
        w = walk(t1, t2, lb, k, sc, g)
        s = summarise(w)
        rand = [random_avg(g, lb, k, rng) for _ in range(reps)]
        s["beats_random"] = float(np.mean([s["avg_r"] > x for x in rand])) if rand else 0.0
        s["random_avg_r"] = float(np.mean(rand)) if rand else 0.0
        checks = {"made money after charges": s["avg_r"] > 0,
                  "survives double slippage": s["avg_r_2x"] > 0,
                  f"beyond luck (p < {ALPHA:.4f})": s["p"] < ALPHA,
                  "beats 95% of random pickers": s["beats_random"] >= 0.95}
        s["checks"] = checks
        s["passed"] = all(checks.values()) and s["trades"] >= 30
        s["recent_picks"] = [{"month": _label(m), "rules": [names.get(c, c) for c in cs]} for m, cs in w["picks"][-6:]]
        s["config"] = {"lookback_months": lb, "keep": k, "rank_by": sc}
        out.append(s)
    out.sort(key=lambda x: (not x["passed"], -x["avg_r"]))
    return {"configs": out, "rules": len(t1), "passed": [c["config"] for c in out if c["passed"]]}


def describe(c: dict) -> str:
    cf = c["config"]
    return (f"last {cf['lookback_months']} months, best {cf['keep']} by {'total' if cf['rank_by'] == 'total' else 'average'} R")


def to_markdown(iid: str, fam: str, rep: dict) -> str:
    L = [f"# Walk-forward test: {iid}, {fam} rules", "",
         f"{rep['rules']} rules. Each month: pick from the look-back only, trade the next month (unseen).", "",
         "| Way of choosing | Unseen months | Trades | Avg R | Avg R at 2x slippage | Rs per lot | p | vs random | Months +ve | Passed |",
         "|---|---|---|---|---|---|---|---|---|---|"]
    for c in rep["configs"]:
        L.append(f"| {describe(c)} | {c['first']} to {c['last']} | {c['trades']} | {c['avg_r']:+.3f} | {c['avg_r_2x']:+.3f} | "
                 f"{c['rupees_per_lot']:,.0f} | {c['p']:.4f} | {c['beats_random'] * 100:.0f}% | "
                 f"{c['months_positive']}/{c['months_traded']} | {'YES' if c['passed'] else 'no'} |")
    best = rep["configs"][0]
    L += ["", f"Best: {describe(best)}. R by year: {best['by_year']}", "", "Its most recent picks:"]
    for p in best["recent_picks"]:
        L.append(f"- {p['month']}: " + ("; ".join(p["rules"]) if p["rules"] else "nothing made money in the look-back: sat out"))
    return "\n".join(L)


def summary_text(reps: dict) -> str:
    L = ["🔁 Walk-forward test: pick last months' best rules, trade the next month (unseen)"]
    any_pass = False
    for key, rep in reps.items():
        if "error" in rep:
            L.append(f"{key}: not run ({rep['error'][:100]})")
            continue
        b = rep["configs"][0]
        ok = [c for c in rep["configs"] if c["passed"]]
        any_pass |= bool(ok)
        L.append(f"{key}: {rep['rules']} rules · {len(ok)} of {len(rep['configs'])} ways passed")
        L.append(f"  best: {describe(b)} → {b['trades']} trades, {b['avg_r']:+.2f}R avg "
                 f"({b['avg_r_2x']:+.2f}R at 2x slippage), Rs {b['rupees_per_lot']:,.0f}/lot, "
                 f"beat {b['beats_random'] * 100:.0f}% of random pickers, {b['months_positive']}/{b['months_traded']} months up")
    L.append("Verdict: choosing recent winners DID work on unseen months. Nothing changes on the desk until you approve."
             if any_pass else
             "Verdict: picking last months' best rules did not make money on the following months beyond luck.")
    return "\n".join(L)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--id", choices=["NIFTY50", "BANKNIFTY"])
    ap.add_argument("--family", choices=["index", "buyer"])
    ap.add_argument("--no-telegram", action="store_true")
    a = ap.parse_args(argv)
    import pravin_edges as E
    from pravin_kite import LocalStore
    st = LocalStore()
    lots = st.meta().get("lot_sizes", {})
    vix = E.load_vix(st) or None
    reps = {}
    for iid in ([a.id] if a.id else ["NIFTY50", "BANKNIFTY"]):
        for fam in ([a.family] if a.family else ["index", "buyer"]):
            key = f"{iid} {fam}"
            print(f"{key}: computing every rule's trades…", flush=True)
            try:
                daily = st.load(iid, "day")
                qty = int(lots.get(iid) or 1)
                if fam == "index":
                    t1, t2, names = index_trades(daily, st.load(iid, "5minute"), qty)
                else:
                    t1, t2, names = buyer_trades(iid, qty, vix, daily)
                rep = evaluate(t1, t2, names)
                OUT.mkdir(parents=True, exist_ok=True)
                (OUT / f"walk_{iid}_{fam}.json").write_text(json.dumps(rep, indent=1, default=str))
                md = to_markdown(iid, fam, rep)
                (OUT / f"walk_{iid}_{fam}.md").write_text(md)
                print(md, flush=True)
                reps[key] = rep
            except (ValueError, KeyError) as e:
                reps[key] = {"error": str(e) or type(e).__name__}
    try:
        import pravin_registry as REG
        n_ok = sum(len(r.get("passed", [])) for r in reps.values())
        REG.record("Walk-forward selection", "Trading last months' best rules pays on the next month", "NIFTY50, BANKNIFTY",
                   "lab + buyer rules", "8 ways x families", "PROMISING - NOT VALIDATED" if n_ok else "REJECTED",
                   f"{n_ok} ways passed", split="monthly walk-forward", report="results/walk_*.md")
    except Exception as e:
        print("registry:", e)
    text = summary_text(reps)
    print("\n" + text)
    if not a.no_telegram:
        try:
            import pravin_notify as NT
            nt = NT.from_env()
            if nt:
                nt.notify(text, loud=False, key=f"walk-{datetime.now(IST):%Y%m%d%H%M}", force=True)
        except Exception as e:
            print("telegram:", e)


if __name__ == "__main__":
    main()
