"""Deep search: the wider hunt for an edge, judged as strictly as the strategy lab.

Part 1  SWING (daily candles, hold 1-5 days). Costs are the same per trade as intraday, but the
        moves are several times bigger, so a much smaller edge is enough.
          SWING-CPRBREAK-*   a fresh daily close beyond the CPR (and the weekly CPR), held for days
          SWING-PULLBACK-*   in a daily trend, the first up (down) day after a 2-day pullback
          SWING-<FAMILY>-*   daily hammer / engulfing / star / harami at the weekly CPR or the pivots
Part 2  MODEL (5-minute candles). Instead of hand-written rules, a gradient-boosted model learns
        from about 30 facts at each 15-minute decision point (time of day, distance to every CPR /
        pivot / previous-day level, gap, CPR width, yesterday's range, trend, the session so far,
        candle shape) whether the next 30, 60 or 120 minutes go up or down. It trades only when it
        is confident (probability 55% or 60%), with a 0.6% stop, one trade a day.

The four stages are the strategy lab's (see pravin_lab): discovery, confirmation with the
correction for testing many variants, stability by year, and a holdout looked at once. For the
model, "discovery" means it is trained on the first 70% of the discovery years and must make money
on the last 30% it was not trained on; confirmation retrains on all discovery years and trades the
next 25%; the holdout retrains on both and trades the last 15%. The model never sees the period it
is judged on.

    python pravin_deep.py                 # both indices, both parts (about 5-10 minutes)
"""
from __future__ import annotations

import argparse
import json
import math
from datetime import datetime, time

import numpy as np

import pravin_backtest as B
import pravin_candles as CD
import pravin_lab as L
from pravin_quant import IST

RESULTS_DIR = B.RESULTS_DIR


# ====================================================================== part 1: swing
def _daily_frame(contexts):
    """One row per session (the session's own daily candle) aligned with its context."""
    rows = []
    for ctx in contexts:
        b = ctx.bars
        rows.append((b["open"].iloc[0], b["high"].max(), b["low"].min(), b["close"].iloc[-1]))
    a = np.array(rows, float)
    return {"o": a[:, 0], "h": a[:, 1], "l": a[:, 2], "c": a[:, 3]}


def swing_signal(rule: dict, contexts, D, i) -> B.Setup | None:
    """Signal on the close of session i (its candle complete); entry at session i+1's open."""
    ctx, o, h, lo, c = contexts[i], D["o"], D["h"], D["l"], D["c"]
    kind = rule["kind"]
    if kind == "cprbreak":
        cp, w = ctx.cpr, ctx.weekly_cpr
        if i < 1:
            return None
        if c[i] > cp.top and c[i - 1] <= cp.top and (w is None or c[i] > w.top):
            return B.Setup(i, 1, cp.bottom, B._rr_target(c[i], cp.bottom, 1, rule["rr"]) if rule["rr"] else math.inf)
        if c[i] < cp.bottom and c[i - 1] >= cp.bottom and (w is None or c[i] < w.bottom):
            return B.Setup(i, -1, cp.top, B._rr_target(c[i], cp.top, -1, rule["rr"]) if rule["rr"] else -math.inf)
        return None
    if kind == "pullback":
        if i < 3:
            return None
        if ctx.regime == "trending_bullish" and c[i] > c[i - 1] and c[i - 1] < c[i - 2] < c[i - 3]:
            stop = lo[i - 2:i + 1].min()
            return B.Setup(i, 1, stop, B._rr_target(c[i], stop, 1, rule["rr"]))
        if ctx.regime == "trending_bearish" and c[i] < c[i - 1] and c[i - 1] > c[i - 2] > c[i - 3]:
            stop = h[i - 2:i + 1].max()
            return B.Setup(i, -1, stop, B._rr_target(c[i], stop, -1, rule["rr"]))
        return None
    if kind == "candle":
        bull, bear, _ = CD.FAMILIES[rule["family"]]
        lv = ([ctx.weekly_cpr.top, ctx.weekly_cpr.bottom, ctx.weekly_cpr.pivot] if ctx.weekly_cpr else []) \
            if rule["where"] == "WEEKLY" else [ctx.pivots.s1, ctx.pivots.r1, ctx.pivots.s2, ctx.pivots.r2]
        tol = 0.15 / 100
        for name, d, plo, phi in CD.detect(o, h, lo, c, i):
            if name not in (bull, bear):
                continue
            hit = any(plo <= x * (1 + tol) and c[i] > x for x in lv) if d == 1 else \
                any(phi >= x * (1 - tol) and c[i] < x for x in lv)
            if hit:
                stop = plo * (1 - 0.001) if d == 1 else phi * (1 + 0.001)
                return B.Setup(i, d, stop, B._rr_target(c[i], stop, d, rule["rr"]))
    return None


def simulate_swing(contexts, D, st: B.Setup, rule: dict, qty: int, slippage: float) -> B.Trade | None:
    i, d = st.signal_bar, st.direction
    if i + 1 >= len(contexts):
        return None
    o, h, lo, c = D["o"], D["h"], D["l"], D["c"]
    entry = o[i + 1] + d * slippage
    risk = (entry - st.stop) * d
    if risk <= 0 or risk > entry * 0.05:                  # gapped through the stop, or not a swing-size stop
        return None
    last = min(i + rule["hold"], len(contexts) - 1)
    exit_px = reason = exit_j = None
    for j in range(i + 1, last + 1):
        if (lo[j] <= st.stop) if d == 1 else (h[j] >= st.stop):
            gap = (o[j] < st.stop) if d == 1 else (o[j] > st.stop)
            exit_px, reason, exit_j = (o[j] if gap else st.stop) - d * slippage, "stop", j
            break
        if math.isfinite(st.target) and ((h[j] >= st.target) if d == 1 else (lo[j] <= st.target)):
            gap = (o[j] > st.target) if d == 1 else (o[j] < st.target)
            exit_px, reason, exit_j = (o[j] if gap else st.target) - d * slippage, "target", j
            break
    if exit_px is None:
        exit_px, reason, exit_j = c[last] - d * slippage, "time", last
    gross = (exit_px - entry) * d * qty
    buy, sell = (entry, exit_px) if d == 1 else (exit_px, entry)
    ch = B.futures_charges(buy * qty, sell * qty, contexts[i + 1].day)["total"]
    ctx = contexts[i]
    return B.Trade(rule["id"], contexts[i + 1].day, d, str(contexts[i + 1].day), entry, st.stop,
                   st.target if math.isfinite(st.target) else float("nan"), str(contexts[exit_j].day), exit_px,
                   reason, qty, risk, gross, ch, gross - ch, (exit_px - entry) * d / risk, (gross - ch) / (risk * qty),
                   ctx.regime, ctx.width_label)


def run_swing(rule, contexts, D, idx_range, qty, slippage):
    out, busy_until = [], -1
    for i in idx_range:
        if i <= busy_until:                               # one position at a time
            continue
        st = swing_signal(rule, contexts, D, i)
        if st:
            tr = simulate_swing(contexts, D, st, rule, qty, slippage)
            if tr:
                out.append(tr)
                busy_until = i + rule["hold"]
    return out


def swing_rules() -> list[dict]:
    R = []
    for hold in (3, 5):
        for rr in (2.0, None):
            R.append({"id": f"SWING-CPRBREAK-{hold}D-{'2R' if rr else 'HOLD'}", "kind": "cprbreak", "hold": hold, "rr": rr,
                      "name": f"Fresh daily close beyond the CPR and weekly CPR, held up to {hold} days"
                              + (", 2R target" if rr else ", no target")})
        for rr in (1.5, 2.0):
            R.append({"id": f"SWING-PULLBACK-{hold}D-{rr:g}R", "kind": "pullback", "hold": hold, "rr": rr,
                      "name": f"Daily trend, first turn after a 2-day pullback, up to {hold} days, {rr:g}R target"})
    for fam in ("PIN", "ENGULF", "STAR", "HARAMI"):
        for where in ("WEEKLY", "PIVOTS"):
            b, s, _ = CD.FAMILIES[fam]
            R.append({"id": f"SWING-{fam}-{where}-5D", "kind": "candle", "family": fam, "where": where, "hold": 5,
                      "rr": 2.0, "name": f"Daily {CD.LABEL[b]} / {CD.LABEL[s]} at the "
                                         + ("weekly CPR" if where == "WEEKLY" else "pivots") + ", up to 5 days, 2R"})
    return R


# ====================================================================== part 2: model
DECISION_FROM, DECISION_TO = time(9, 45), time(14, 15)
STOP_PCT = 0.6
LEVEL_KEYS = ("CPR top", "CPR bottom", "Pivot", "R1", "S1", "R2", "S2", "PDH", "PDL")
REGIMES = ("trending_bullish", "trending_bearish", "range_bound", "compressed", "high_volatility", "transition")
FEATURES = (["minutes", "since_open", "gap", "vs_cpr", "width_rank", "prev_range", "prev_close_pos", "range_so_far",
             "ret3", "ret6", "bar_size", "pattern", "vs_weekly", "weekday"] + [f"d_{k}" for k in LEVEL_KEYS]
            + [f"reg_{r}" for r in REGIMES])


def decision_points(ctx):
    """(bar index, feature vector) at each 15-minute decision point of a session."""
    f = L.feats(ctx)
    o, h, lo, c, t = f["o"], f["h"], f["l"], f["c"], f["t"]
    if not f["n"]:
        return []
    pc, ph, pl = ctx.prev["close"], ctx.prev["high"], ctx.prev["low"]
    cp, w = ctx.cpr, ctx.weekly_cpr
    out = []
    for k in range(f["n"]):
        if not (DECISION_FROM <= t[k] <= DECISION_TO) or t[k].minute % 15 != 0:
            continue
        x = c[k]
        avg = float(np.mean(h[max(0, k - 12):k + 1] - lo[max(0, k - 12):k + 1])) or 1e-9
        pat = sum(d for _, d, *_ in f["pat"][k])
        v = [t[k].hour * 60 + t[k].minute - 555, (x / o[0] - 1) * 100, (o[0] / pc - 1) * 100,
             1 if x > cp.top else -1 if x < cp.bottom else 0, ctx.width_pct_rank if ctx.width_pct_rank is not None else 50,
             (ph - pl) / pc * 100, (pc - pl) / (ph - pl) if ph > pl else 0.5,
             (h[:k + 1].max() - lo[:k + 1].min()) / x * 100,
             (x / c[max(0, k - 3)] - 1) * 100, (x / c[max(0, k - 6)] - 1) * 100, (h[k] - lo[k]) / avg, pat,
             0 if w is None else (1 if x > w.top else -1 if x < w.bottom else 0), ctx.day.weekday()]
        v += [(x / f["lv"][kk] - 1) * 100 for kk in LEVEL_KEYS]
        v += [1.0 if ctx.regime == r else 0.0 for r in REGIMES]
        out.append((k, v))
    return out


def _forward(ctx, k, H):
    """Long-side forward move from the next bar's open, H bars on or 15:15, as a fraction."""
    f = L.feats(ctx)
    k1 = k + 1
    if k1 >= f["n"]:
        return None
    end = k1 + H
    for j in range(k1, min(end, f["n"])):
        if f["t"][j] >= B.EXIT_TIME:
            end = j
            break
    end = min(end, f["n"] - 1)
    return (f["o"][end] if end > k1 else f["c"][k1]) / f["o"][k1] - 1


def dataset(contexts, H):
    X, y, where = [], [], []
    for ci, ctx in enumerate(contexts):
        for k, v in decision_points(ctx):
            r = _forward(ctx, k, H)
            if r is None:
                continue
            X.append(v)
            y.append(1 if r > 0 else 0)
            where.append((ci, k))
    return np.array(X, float), np.array(y, int), where


def _model():
    from sklearn.ensemble import HistGradientBoostingClassifier
    return HistGradientBoostingClassifier(max_depth=3, learning_rate=0.05, max_iter=150, l2_regularization=1.0,
                                          min_samples_leaf=80, random_state=7)


def trade_model(contexts, probs, where, H, theta, qty, slippage, sid):
    """First confident decision of each session becomes a trade: stop 0.6%, exit after H bars or 15:15."""
    best: dict[int, tuple] = {}
    for (ci, k), p in zip(where, probs):
        if ci in best:
            continue
        if p >= theta or p <= 1 - theta:
            best[ci] = (k, 1 if p >= theta else -1)
    out = []
    for ci, (k, d) in sorted(best.items()):
        ctx = contexts[ci]
        f = L.feats(ctx)
        ref = f["c"][k]
        st = B.Setup(k, d, ref * (1 - d * STOP_PCT / 100), math.inf if d == 1 else -math.inf)
        tr = _simulate_timed(ctx, st, H, qty, slippage, sid)
        if tr:
            out.append(tr)
    return out


def _simulate_timed(ctx, st, H, qty, slippage, sid):
    f = L.feats(ctx)
    t, o, h, lo, c = f["t"], f["o"], f["h"], f["l"], f["c"]
    k, d = st.signal_bar + 1, st.direction
    if k >= f["n"] or t[k] >= B.EXIT_TIME:
        return None
    entry = o[k] + d * slippage
    risk = (entry - st.stop) * d
    if risk <= 0:
        return None
    exit_px = reason = exit_k = None
    for j in range(k, f["n"]):
        if t[j] >= B.EXIT_TIME or j >= k + H:
            exit_px, reason, exit_k = o[j] - d * slippage, "time", j
            break
        if (lo[j] <= st.stop) if d == 1 else (h[j] >= st.stop):
            gap = (o[j] < st.stop) if d == 1 else (o[j] > st.stop)
            exit_px, reason, exit_k = (o[j] if gap else st.stop) - d * slippage, "stop", j
            break
    if exit_px is None:
        exit_px, reason, exit_k = c[-1] - d * slippage, "session_end", f["n"] - 1
    gross = (exit_px - entry) * d * qty
    buy, sell = (entry, exit_px) if d == 1 else (exit_px, entry)
    ch = B.futures_charges(buy * qty, sell * qty, ctx.day)["total"]
    idx = ctx.bars.index
    return B.Trade(sid, ctx.day, d, str(idx[k]), entry, st.stop, float("nan"), str(idx[exit_k]), exit_px, reason, qty,
                   risk, gross, ch, gross - ch, (exit_px - entry) * d / risk, (gross - ch) / (risk * qty),
                   ctx.regime, ctx.width_label)


MODEL_CONFIGS = [{"H": H, "theta": th, "id": f"MODEL-{H * 5}MIN-P{int(th * 100)}",
                  "name": f"Model: next {H * 5} minutes, trades when {int(th * 100)}%+ sure"}
                 for H in (6, 12, 24) for th in (0.55, 0.60)]


# ====================================================================== the four stages
def _stage(rule_rows, items, run_part, n_parts, alpha_note, log):
    """items: (id, name, params, runner) where runner(part) -> trades for part in discovery|confirmation|holdout."""
    stage1 = []
    for rid, name, params, runner in items:
        try:
            t1 = runner("discovery")
        except Exception as e:
            rule_rows.append({"id": rid, "name": name, "params": params, "stage": 1, "status": "error",
                              "reason": f"failed to run: {type(e).__name__}: {str(e)[:100]}"})
            continue
        m1 = B.metrics(t1, n_parts["discovery"])
        row = {"id": rid, "name": name, "params": params, "in_sample": _brief(m1)}
        if m1["trades"] < 30:
            rule_rows.append({**row, "stage": 1, "status": "rejected", "reason": f"only {m1['trades']} trades in discovery"})
        elif m1["expectancy_r"] <= 0 or (m1.get("profit_factor") or (float("inf") if m1["net"] > 0 else 0)) <= 1.0:
            rule_rows.append({**row, "stage": 1, "status": "rejected", "reason": "lost money in discovery after costs"})
        else:
            stage1.append((rid, name, params, runner, t1, m1))
    alpha = 0.05 / max(1, len(stage1))
    for rid, name, params, runner, t1, m1 in stage1:
        row = {"id": rid, "name": name, "params": params, "in_sample": _brief(m1)}
        try:
            t2 = runner("confirmation")
            s2 = runner("confirmation-2x")
        except Exception as e:
            rule_rows.append({**row, "stage": 2, "status": "error", "reason": f"failed to run: {e}"})
            continue
        m2 = B.metrics(t2, n_parts["confirmation"])
        row["out_of_sample"] = _brief(m2)
        v = B.verdict(m2, B.metrics(s2, n_parts["confirmation"]))
        p = L._one_sided_p(L._r(t2))
        if v["status"] != "candidate_for_paper_trading":
            why = v.get("reason") or ", ".join(k.replace("_", " ") for k, ok in v["checks"].items() if not ok)
            rule_rows.append({**row, "stage": 2, "status": "rejected", "reason": f"failed confirmation: {why}"})
            continue
        if p >= alpha:
            rule_rows.append({**row, "stage": 2, "status": "rejected",
                              "reason": f"could be luck: p={p:.4f}, needs < {alpha:.4f} ({alpha_note})"})
            continue
        ok, ytxt = L._years_ok(t1 + t2)
        if not ok:
            rule_rows.append({**row, "stage": 3, "status": "rejected", "reason": f"unstable: {ytxt}"})
            continue
        t3 = runner("holdout")
        m3 = B.metrics(t3, n_parts["holdout"])
        row["holdout"] = _brief(m3)
        good = m3["trades"] and m3["expectancy_r"] > 0 and m3["net"] > 0
        rule_rows.append({**row, "stage": 4, "status": "candidate_for_paper_trading" if good else "rejected",
                          "reason": f"passed all four; {ytxt}; p={p:.4f}" if good else "lost money on the holdout"})
    return len(stage1)


def _brief(m):
    return {k: m.get(k) for k in ("trades", "win_rate_pct", "profit_factor", "expectancy_r", "net", "max_drawdown_rs")}


def run_deep(daily, intraday, qty: int, slippage: float = 1.0, parts=("swing", "model"), log=print) -> dict:
    contexts = B.build_contexts(daily, intraday)
    if len(contexts) < 300:
        raise ValueError(f"Only {len(contexts)} usable sessions; need at least 300.")
    n = len(contexts)
    a, b = int(n * 0.60), int(n * 0.85)
    ranges = {"discovery": range(0, a), "confirmation": range(a, b), "holdout": range(b, n)}
    n_parts = {k: len(v) for k, v in ranges.items()}
    rows, reached = [], {}
    if "swing" in parts:
        log("  swing rules…")
        D = _daily_frame(contexts)
        items = []
        for rule in swing_rules():
            def runner(part, rule=rule):
                rng = ranges["confirmation" if part.startswith("confirmation") else part]
                return run_swing(rule, contexts, D, rng, qty, slippage * (2 if part.endswith("2x") else 1))
            items.append((rule["id"], rule["name"], {k: v for k, v in rule.items() if k not in ("id", "name")}, runner))
        reached["swing"] = _stage(rows, items, None, n_parts, "swing variants in confirmation", log)
    if "model" in parts:
        log("  model…")
        cache = {}

        def data(H, rng):
            key = (H, rng.start, rng.stop)
            if key not in cache:
                cache[key] = dataset([contexts[i] for i in rng], H)
            return cache[key]
        disc = ranges["discovery"]
        cut = disc.start + int(len(disc) * 0.7)
        items = []
        for cfg in MODEL_CONFIGS:
            def runner(part, cfg=cfg):
                H, th = cfg["H"], cfg["theta"]
                if part == "discovery":
                    tr_rng, te_rng = range(disc.start, cut), range(cut, disc.stop)
                elif part.startswith("confirmation"):
                    tr_rng, te_rng = disc, ranges["confirmation"]
                else:
                    tr_rng, te_rng = range(0, ranges["confirmation"].stop), ranges["holdout"]
                Xtr, ytr, _ = data(H, tr_rng)
                Xte, _, wte = data(H, te_rng)
                if len(Xtr) < 500 or not len(Xte):
                    return []
                m = _model().fit(Xtr, ytr)
                probs = m.predict_proba(Xte)[:, 1]
                sub = [contexts[i] for i in te_rng]
                return trade_model(sub, probs, wte, H, th, qty, slippage * (2 if part.endswith("2x") else 1), cfg["id"])
            items.append((cfg["id"], cfg["name"], {"H": cfg["H"], "theta": cfg["theta"]}, runner))
        reached["model"] = _stage(rows, items, None, {**n_parts, "discovery": len(disc) - (cut - disc.start)},
                                  "model variants in confirmation", log)
    order = {"candidate_for_paper_trading": 0, "rejected": 1, "error": 2}
    rows.sort(key=lambda r: (order[r["status"]], -r["stage"]))
    return {"generated_at": datetime.now(IST).isoformat(timespec="seconds"), "sessions": n,
            "periods": {k: [str(contexts[v.start].day), str(contexts[v.stop - 1].day)] for k, v in ranges.items()},
            "tested": len(rows), "through_discovery": reached, "parts": list(parts),
            "candidates": [r["id"] for r in rows if r["status"] == "candidate_for_paper_trading"],
            "errors": [r["id"] for r in rows if r["status"] == "error"], "results": rows,
            "assumptions": {"qty": qty, "slippage_points_per_side": slippage, "charges_as_of": B.CHARGES_AS_OF}}


def to_markdown(iid, rep):
    f = lambda v, d=2: "—" if v is None else f"{v:,.{d}f}"   # noqa: E731
    p = rep["periods"]
    L_ = [f"# Deep search: {iid}", "", f"{rep['tested']} variants (swing rules and models) on {rep['sessions']} "
          f"sessions. Discovery {p['discovery'][0]} to {p['discovery'][1]}, confirmation {p['confirmation'][0]} to "
          f"{p['confirmation'][1]}, holdout {p['holdout'][0]} to {p['holdout'][1]}.",
          f"**Candidates: {len(rep['candidates'])}.**", "",
          "| Variant | Result | Stage | Disc. trades / exp R | Conf. trades / exp R / PF | Holdout exp R | Why |",
          "|---|---|---|---|---|---|---|"]
    for r in rep["results"]:
        i, o, h = r.get("in_sample") or {}, r.get("out_of_sample") or {}, r.get("holdout") or {}
        L_.append(f"| {r['name']} (`{r['id']}`) | {'✅ candidate' if r['status'] == 'candidate_for_paper_trading' else r['status']}"
                  f" | {r['stage']} | {i.get('trades', '—')} / {f(i.get('expectancy_r'))} | {o.get('trades', '—')} / "
                  f"{f(o.get('expectancy_r'))} / {f(o.get('profit_factor'))} | {f(h.get('expectancy_r'))} | {r['reason']} |")
    return "\n".join(L_)


def save(iid, rep, results_dir=None):
    d = results_dir or RESULTS_DIR
    d.mkdir(parents=True, exist_ok=True)
    (d / f"deep_{iid}.json").write_text(json.dumps(rep, indent=1, default=lambda o: o.item() if hasattr(o, "item") else str(o)))
    md = to_markdown(iid, rep)
    (d / f"deep_{iid}.md").write_text(md)
    return md


def summary_text(reps):
    out = ["🔬 Deep search finished"]
    for iid, rep in reps.items():
        if "error" in rep:
            out.append(f"{iid}: not run ({rep['error'][:120]})")
            continue
        td = rep["through_discovery"]
        out.append(f"{iid}: {rep['tested']} variants · past discovery: swing {td.get('swing', 0)}, model "
                   f"{td.get('model', 0)} · {len(rep['candidates'])} candidate(s)")
        for c in rep["candidates"][:5]:
            r = next(x for x in rep["results"] if x["id"] == c)
            o = r.get("out_of_sample") or {}
            out.append(f"  ✅ {r['name']}: {o.get('trades')} trades, {o.get('win_rate_pct') or 0:.0f}% wins, "
                       f"{o.get('expectancy_r') or 0:+.2f}R a trade after costs")
        if rep.get("errors"):
            out.append(f"  ⚠️ {len(rep['errors'])} variant(s) could not run; tell Claude.")
    ran = [r for r in reps.values() if "error" not in r]
    if not ran:
        out.append("The search could not finish, so there is no verdict yet.")
    elif not any(r["candidates"] for r in ran):
        out.append("Nothing survived every test: none of these would have made money reliably.")
    else:
        out.append("Tell Claude: a survivor gets wired to the desk as PAPER CANDIDATE trades.")
    return "\n".join(out)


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
        print(f"{iid}: deep search…")
        try:
            rep = run_deep(st.load(iid, "day"), st.load(iid, "5minute"), int(lots.get(iid) or 1))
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
            nt = NT.from_env()
            if nt:
                nt.notify(text, loud=False, key=f"deep-{datetime.now(IST):%Y%m%d%H%M}", force=True)
        except Exception as e:
            print("telegram:", e)


if __name__ == "__main__":
    main()
