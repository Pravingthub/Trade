"""Known edges: effects that published research has found in index markets, tested on your own
6 years of NIFTY / BANKNIFTY data, with the same four stages as the strategy lab.

  ITSM-*        intraday momentum: the move from yesterday's close to 9:45 (or 10:15) predicts the
                last half hour (Gao, Han, Li and Zhou, 2018; found in 12 of 16 markets later)
  OVERNIGHT-*   hold from the close to the next open (the "overnight drift")
  TOM-*         turn of the month: the last days of a month and the first days of the next
  PREHOL-*      the session before a market holiday
  TREND-*       daily trend following: with the market above / below its moving average
  OPT-*         NIFTY option selling with a fixed maximum loss (iron fly / iron condor),
                held OVERNIGHT, where Indian research finds the option sellers' premium is earned.
                Needs India VIX history (downloaded automatically while you are logged in).

Option prices for past days do not exist in Zerodha's history, so OPT-* prices are ESTIMATED
with Black-Scholes from India VIX (no volatility smile, one volatility for all strikes). Treat an
OPT-* pass as "worth paper trading", never as proof. The other tests use real index prices.

    python pravin_edges.py
"""
from __future__ import annotations

import argparse
import json
import math
from datetime import date, datetime, time, timedelta

import numpy as np

import pravin_backtest as B
import pravin_deep as P
from pravin_quant import IST

RESULTS_DIR = B.RESULTS_DIR


# ====================================================================== helpers
def _bar_at(ctx, hhmm: time):
    t = B._times(ctx.bars)
    for k, x in enumerate(t):
        if x == hhmm:
            return k
    return None


def _trade(sid, day, d, entry, exit_px, qty, risk_pts, ctx, reason="time", charges=None):
    gross = (exit_px - entry) * d * qty
    if charges is None:
        buy, sell = (entry, exit_px) if d == 1 else (exit_px, entry)
        charges = B.futures_charges(buy * qty, sell * qty, day)["total"]
    return B.Trade(sid, day, d, str(day), entry, float("nan"), float("nan"), str(day), exit_px, reason, qty, risk_pts,
                   gross, charges, gross - charges, (exit_px - entry) * d / risk_pts,
                   (gross - charges) / (risk_pts * qty), ctx.regime, ctx.width_label)


# ====================================================================== price effects
def run_itsm(rule, contexts, rng, qty, slip):
    out = []
    win = time(9, 40) if rule["window"] == 30 else time(10, 10)          # bar START times: closes 9:45 / 10:15
    for i in rng:
        ctx = contexts[i]
        b = ctx.bars
        ks, ke, k12 = _bar_at(ctx, win), _bar_at(ctx, time(15, 0)), _bar_at(ctx, time(14, 30))
        if ks is None or ke is None or ke >= len(b):
            continue
        r1 = b["close"].iloc[ks] / ctx.prev["close"] - 1
        if abs(r1) * 100 < rule["min_pct"]:
            continue
        d = 1 if r1 > 0 else -1
        if rule["confirm"] and k12 is not None:
            r12 = b["close"].iloc[ke - 1] / b["open"].iloc[k12] - 1
            if r12 * d <= 0:
                continue
        entry = b["open"].iloc[ke] + d * slip
        exit_px = b["close"].iloc[-1] - d * slip
        out.append(_trade(rule["id"], ctx.day, d, entry, exit_px, qty, entry * 0.0025, ctx))
    return out


def run_overnight(rule, contexts, rng, qty, slip):
    out = []
    for i in rng:
        if i + 1 >= len(contexts):
            continue
        ctx, nxt = contexts[i], contexts[i + 1]
        b = ctx.bars
        up = b["close"].iloc[-1] > b["open"].iloc[0]
        f = rule["filter"]
        if (f == "after_up" and not up) or (f == "after_down" and up) or (f == "no_weekend" and ctx.day.weekday() == 4):
            continue
        entry = b["close"].iloc[-1] + slip
        exit_px = nxt.bars["open"].iloc[0] - slip
        out.append(_trade(rule["id"], ctx.day, 1, entry, exit_px, qty, entry * 0.005, ctx))
    return out


def run_tom(rule, contexts, rng, qty, slip):
    days = [c.day for c in contexts]
    out, i = [], rng.start
    while i < rng.stop:
        d0 = days[i]
        same = [j for j in range(i, len(days)) if (days[j].year, days[j].month) == (d0.year, d0.month)]
        left = len(same) - 1 - (i - same[0]) if same else 0
        if left == rule["enter_left"] and i + 1 < len(days):
            nxt_month = [j for j in range(i + 1, len(days)) if (days[j].year, days[j].month) != (d0.year, d0.month)]
            if len(nxt_month) >= rule["exit_nth"]:
                j = nxt_month[rule["exit_nth"] - 1]
                entry = contexts[i].bars["close"].iloc[-1] + slip
                exit_px = contexts[j].bars["close"].iloc[-1] - slip
                out.append(_trade(rule["id"], contexts[i].day, 1, entry, exit_px, qty, entry * 0.01, contexts[i]))
                i = j
        i += 1
    return out


def run_prehol(rule, contexts, rng, qty, slip):
    out = []
    for i in rng:
        if i + 1 >= len(contexts) or i < 1:
            continue
        d0, d1 = contexts[i].day, contexts[i + 1].day
        gap_days = np.busday_count(d0, d1)                        # weekdays between them
        if gap_days <= 1:
            continue                                              # the next weekday is a session: not a pre-holiday
        ctx = contexts[i]
        if rule["entry"] == "prev_close":
            entry = contexts[i - 1].bars["close"].iloc[-1] + slip
        else:
            entry = ctx.bars["open"].iloc[0] + slip
        exit_px = ctx.bars["close"].iloc[-1] - slip
        out.append(_trade(rule["id"], ctx.day, 1, entry, exit_px, qty, entry * 0.005, ctx))
    return out


def run_trend(rule, contexts, rng, qty, slip):
    closes = np.array([c.bars["close"].iloc[-1] for c in contexts])
    alpha = 2 / (rule["ema"] + 1)
    ema = np.empty_like(closes)
    ema[0] = closes[0]
    for k in range(1, len(closes)):
        ema[k] = alpha * closes[k] + (1 - alpha) * ema[k - 1]
    out, pos, entry, entry_i = [], 0, None, None
    for i in rng:
        if i + 1 >= len(contexts):
            break
        want = 1 if closes[i] > ema[i] else (-1 if rule["mode"] == "long_short" else 0)
        if i < rule["ema"]:
            want = 0
        if want != pos:
            o = contexts[i + 1].bars["open"].iloc[0]
            if pos != 0:
                exit_px = o - pos * slip
                out.append(_trade(rule["id"], contexts[entry_i].day, pos, entry, exit_px, qty, entry * 0.02,
                                  contexts[entry_i], "signal"))
            pos = want
            if pos != 0:
                entry, entry_i = o + pos * slip, i + 1
    if pos != 0 and entry_i is not None:
        last = min(rng.stop, len(contexts)) - 1
        exit_px = contexts[last].bars["close"].iloc[-1] - pos * slip
        out.append(_trade(rule["id"], contexts[entry_i].day, pos, entry, exit_px, qty, entry * 0.02, contexts[entry_i], "end"))
    return out


# ====================================================================== option selling (estimated prices)
R_RATE = 0.065


def bs(S, K, T, sigma, kind):
    """Black-Scholes price (European; NIFTY options are European, cash settled)."""
    T = max(T, 1 / (365 * 24))
    if sigma <= 0:
        return max(0.0, (S - K) if kind == "CE" else (K - S))
    d1 = (math.log(S / K) + (R_RATE + sigma * sigma / 2) * T) / (sigma * math.sqrt(T))
    d2 = d1 - sigma * math.sqrt(T)
    N = lambda x: 0.5 * (1 + math.erf(x / math.sqrt(2)))     # noqa: E731
    if kind == "CE":
        return S * N(d1) - K * math.exp(-R_RATE * T) * N(d2)
    return K * math.exp(-R_RATE * T) * N(-d2) - S * N(-d1)


def nifty_expiries(days: list[date]) -> list[date]:
    """NIFTY weekly expiry sessions: Thursday until Aug 2025, Tuesday from Sep 2025, moved to the
    previous session when the exchange is shut (NSE circulars)."""
    sess, out = set(days), []
    d = days[0]
    while d <= days[-1] + timedelta(days=7):
        wd = 3 if d < date(2025, 9, 1) else 1
        if d.weekday() == wd:
            e = d
            while e not in sess and e > d - timedelta(days=4):
                e -= timedelta(days=1)
            if e in sess:
                out.append(e)
        d += timedelta(days=1)
    return sorted(set(out))


SESSION_START, SESSION_END = time(9, 15), time(15, 30)


def overnight_share(contexts) -> float:
    """Share of a day's price variance that happens between the close and the next open, measured on
    the data (used so overnight hours are priced as they actually move, not like trading hours)."""
    on, full = [], []
    for a, b in zip(contexts, contexts[1:]):
        c0, o1, c1 = a.bars["close"].iloc[-1], b.bars["open"].iloc[0], b.bars["close"].iloc[-1]
        on.append(math.log(o1 / c0) ** 2)
        full.append(math.log(c1 / c0) ** 2)
    if not full or sum(full) <= 0:
        return 0.2
    return float(min(0.9, max(0.0, sum(on) / sum(full))))


def _variance_years(expiry: date, now_day: date, now_t: time, sessions: list[date], on_share: float) -> float:
    """Time to expiry in 'variance years': each session counts (1 - on_share)/252 spread over its
    trading hours, each overnight (including weekends and holidays) counts on_share/252."""
    def frac_left(t):
        a = datetime.combine(date.min, max(min(t, SESSION_END), SESSION_START))
        return (datetime.combine(date.min, SESSION_END) - a).total_seconds() / (6.25 * 3600)
    if now_day > expiry:
        return 1e-6
    later = [d for d in sessions if now_day < d <= expiry]
    if not later and expiry > now_day:                      # expiry beyond the data: count weekdays
        later = [now_day + timedelta(days=k) for k in range(1, (expiry - now_day).days + 1)
                 if (now_day + timedelta(days=k)).weekday() < 5]
    day_units = frac_left(now_t) * (1 - on_share) + len(later) * (1 - on_share) + len(later) * on_share
    return max(day_units, 1 / (6.25 * 60)) / 252


def _structure_value(S, strikes, T, sig):
    """Value (to buy back) of: short CE k1, short PE k2, long CE k3, long PE k4."""
    k1, k2, k3, k4 = strikes
    return (bs(S, k1, T, sig, "CE") + bs(S, k2, T, sig, "PE") - bs(S, k3, T, sig, "CE") - bs(S, k4, T, sig, "PE"))


def _opt_trade(rid, day, credit, debit, legs_in, legs_out, qty, max_loss_pts, ctx, slip_leg, reason):
    """credit/debit per unit (structure); legs_*: (sell premium, buy premium) per unit for charges."""
    credit -= 4 * slip_leg
    debit += 4 * slip_leg if reason != "expiry" else 0
    gross = (credit - debit) * qty
    four_legs = 40.0 * (1 + B.GST)                  # options_charges counts 2 orders; an iron fly/condor has 4
    ch = B.options_charges(legs_in[1] * qty, legs_in[0] * qty, day)["total"] + four_legs   # open: buy wings, sell body
    ch += (B.options_charges(legs_out[0] * qty, legs_out[1] * qty, day)["total"] + four_legs) if reason != "expiry" else 0.0
    risk = max(max_loss_pts, 1e-6)
    return B.Trade(rid, day, -1, str(day), credit, float("nan"), float("nan"), str(day), debit, reason, qty, risk,
                   gross, ch, gross - ch, (credit - debit) / risk, (gross - ch) / (risk * qty), ctx.regime, ctx.width_label)


def run_options(rule, contexts, rng, qty, slip, vix: dict, on_share: float = 0.2):
    days = [c.day for c in contexts]
    exps = nifty_expiries(days)
    out = []
    step = 50
    slip_leg = 0.75 * (slip if slip > 0 else 1)
    i = rng.start
    while i < rng.stop:
        ctx = contexts[i]
        v = vix.get(ctx.day)
        nxt_exp = next((e for e in exps if e > ctx.day), None)
        if v is None or nxt_exp is None or i + 1 >= len(contexts):
            i += 1
            continue
        sig = v["close"] / 100
        S = ctx.bars["close"].iloc[-1]
        atm = round(S / step) * step
        w_in, w_out = rule["short_pct"], rule["wing_pct"]
        k1 = atm if w_in == 0 else round(S * (1 + w_in / 100) / step) * step
        k2 = atm if w_in == 0 else round(S * (1 - w_in / 100) / step) * step
        k3, k4 = round(S * (1 + w_out / 100) / step) * step, round(S * (1 - w_out / 100) / step) * step
        strikes = (k1, k2, k3, k4)
        if rule.get("min_vix") and v["close"] < rule["min_vix"]:
            i += 1
            continue
        if rule["hold"] == "overnight" and contexts[i + 1].day > nxt_exp:
            i += 1
            continue
        T0 = _variance_years(nxt_exp, ctx.day, time(15, 25), days, on_share)
        sell_in = bs(S, k1, T0, sig, "CE") + bs(S, k2, T0, sig, "PE")
        buy_in = bs(S, k3, T0, sig, "CE") + bs(S, k4, T0, sig, "PE")
        credit = sell_in - buy_in
        width = max(k3 - k1, k2 - k4)
        max_loss = width - credit
        if credit <= 0 or max_loss <= 0:
            i += 1
            continue
        if rule["hold"] == "overnight":
            j = i + 1
            nb = contexts[j]
            S1 = nb.bars["open"].iloc[0]
            sig1 = (vix.get(nb.day) or v)["open"] / 100
            T1 = _variance_years(nxt_exp, nb.day, time(9, 20), days, on_share)
            sell_out = bs(S1, k1, T1, sig1, "CE") + bs(S1, k2, T1, sig1, "PE")
            buy_out = bs(S1, k3, T1, sig1, "CE") + bs(S1, k4, T1, sig1, "PE")
            out.append(_opt_trade(rule["id"], ctx.day, credit, sell_out - buy_out, (sell_in, buy_in), (sell_out, buy_out),
                                  qty, max_loss, ctx, slip_leg, "next_open"))
            i += 1
            continue
        # hold to expiry, checking the stop at each close
        reason, debit, legs_out, j = "expiry", None, (0.0, 0.0), i + 1
        while j < len(contexts) and contexts[j].day <= nxt_exp:
            cj = contexts[j]
            Sj = cj.bars["close"].iloc[-1]
            sj = (vix.get(cj.day) or v)["close"] / 100
            if cj.day == nxt_exp:
                payoff = max(0, Sj - k1) + max(0, k2 - Sj) - max(0, Sj - k3) - max(0, k4 - Sj)
                debit, reason = payoff, "expiry"
                break
            Tj = _variance_years(nxt_exp, cj.day, time(15, 25), days, on_share)
            val = _structure_value(Sj, strikes, Tj, sj)
            if rule.get("stop_x") and val - credit >= rule["stop_x"] * credit:
                so = bs(Sj, k1, Tj, sj, "CE") + bs(Sj, k2, Tj, sj, "PE")
                bo = bs(Sj, k3, Tj, sj, "CE") + bs(Sj, k4, Tj, sj, "PE")
                debit, legs_out, reason = val, (so, bo), "stop"
                break
            j += 1
        if debit is None:
            i += 1
            continue
        out.append(_opt_trade(rule["id"], ctx.day, credit, debit, (sell_in, buy_in), legs_out, qty, max_loss, ctx,
                              slip_leg, reason))
        i = j + 1
    return out


# ====================================================================== rules
def rules(with_options: bool) -> list[dict]:
    R = []
    for window in (30, 60):
        for mn in (0.0, 0.3):
            for confirm in (False, True):
                R.append({"id": f"ITSM-{window}-{mn:g}{'-CONF' if confirm else ''}", "kind": "itsm", "window": window,
                          "min_pct": mn, "confirm": confirm,
                          "name": f"Intraday momentum: close-to-{'9:45' if window == 30 else '10:15'} move"
                                  + (f" over {mn:g}%" if mn else "") + (", confirmed 14:30-15:00" if confirm else "")
                                  + ", traded 15:00 to close"})
    for f in ("all", "after_up", "after_down", "no_weekend"):
        R.append({"id": f"OVERNIGHT-{f.upper()}", "kind": "overnight", "filter": f,
                  "name": "Overnight drift: buy at the close, sell at the next open" + ("" if f == "all" else f" ({f.replace('_', ' ')})")})
    for left, nth in ((3, 3), (1, 1)):
        R.append({"id": f"TOM-{left}-{nth}", "kind": "tom", "enter_left": left, "exit_nth": nth,
                  "name": f"Turn of the month: buy {left + 1} sessions before month end, sell on session {nth} of the next"})
    for e in ("prev_close", "open"):
        R.append({"id": f"PREHOL-{e.upper()}", "kind": "prehol", "entry": e,
                  "name": "Session before a market holiday, " + ("from the previous close" if e == "prev_close" else "open to close")})
    for ema in (20, 50, 100):
        for mode in ("long_only", "long_short"):
            R.append({"id": f"TREND-EMA{ema}-{'LO' if mode == 'long_only' else 'LS'}", "kind": "trend", "ema": ema,
                      "mode": mode, "name": f"Daily trend: {'long' if mode == 'long_only' else 'long or short'} with the "
                                            f"{ema}-day average"})
    if with_options:
        for wing in (1.5, 2.5):
            for mv in (None, 14):
                R.append({"id": f"OPT-IRONFLY-ON-W{wing:g}{'-VIX14' if mv else ''}", "kind": "options", "hold": "overnight",
                          "short_pct": 0, "wing_pct": wing, "min_vix": mv,
                          "name": f"NIFTY iron fly overnight: sell ATM straddle at the close, wings ±{wing:g}%, buy back "
                                  "next open" + (" (VIX 14+)" if mv else "") + " [estimated prices]"})
        for s in (1.5, 2.5):
            for stop in (None, 1.5):
                R.append({"id": f"OPT-CONDOR-EXP-S{s:g}{'-STOP' if stop else ''}", "kind": "options", "hold": "expiry",
                          "short_pct": s, "wing_pct": s + 1.5, "stop_x": stop,
                          "name": f"NIFTY weekly iron condor to expiry: sell ±{s:g}%, buy ±{s + 1.5:g}%"
                                  + (", exit if the loss reaches 1.5x the credit" if stop else "") + " [estimated prices]"})
    return R


RUNNERS = {"itsm": run_itsm, "overnight": run_overnight, "tom": run_tom, "prehol": run_prehol, "trend": run_trend}


def run_edges(daily, intraday, qty: int, slippage: float = 1.0, vix: dict | None = None, log=print) -> dict:
    contexts = B.build_contexts(daily, intraday)
    if len(contexts) < 300:
        raise ValueError(f"Only {len(contexts)} usable sessions; need at least 300.")
    n = len(contexts)
    a, b = int(n * 0.60), int(n * 0.85)
    ranges = {"discovery": range(0, a), "confirmation": range(a, b), "holdout": range(b, n)}
    n_parts = {k: len(v) for k, v in ranges.items()}
    on_share = overnight_share(contexts[:a])                   # measured on discovery years only
    items = []
    for rule in rules(bool(vix)):
        def runner(part, rule=rule):
            rng = ranges["confirmation" if part.startswith("confirmation") else part]
            sl = slippage * (2 if part.endswith("2x") else 1)
            if rule["kind"] == "options":
                return run_options(rule, contexts, rng, qty, sl, vix, on_share)
            return RUNNERS[rule["kind"]](rule, contexts, rng, qty, sl)
        items.append((rule["id"], rule["name"], {k: v for k, v in rule.items() if k not in ("id", "name")}, runner))
    rows = []
    reached = P._stage(rows, items, None, n_parts, "known-edge variants in confirmation", log)
    order = {"candidate_for_paper_trading": 0, "rejected": 1, "error": 2}
    rows.sort(key=lambda r: (order[r["status"]], -r["stage"]))
    return {"generated_at": datetime.now(IST).isoformat(timespec="seconds"), "sessions": n,
            "periods": {k: [str(contexts[v.start].day), str(contexts[v.stop - 1].day)] for k, v in ranges.items()},
            "tested": len(rows), "through_discovery": {"edges": reached}, "options_tested": bool(vix),
            "candidates": [r["id"] for r in rows if r["status"] == "candidate_for_paper_trading"],
            "errors": [r["id"] for r in rows if r["status"] == "error"], "results": rows,
            "assumptions": {"qty": qty, "slippage_points_per_side": slippage, "charges_as_of": B.CHARGES_AS_OF,
                            "options": "Black-Scholes on India VIX, no smile, time measured in trading variance "
                                       f"(overnight share {on_share:.0%} of a day's movement); 0.75 point slippage a leg a side"}}


def to_markdown(iid, rep):
    md = P.to_markdown(iid, rep).replace("# Deep search:", "# Known edges:")
    if not rep.get("options_tested"):
        md += "\n\nOption-selling tests were skipped: India VIX history was not available (log in to Zerodha and run again)."
    return md


def summary_text(reps):
    out = ["📚 Known-edges test finished"]
    for iid, rep in reps.items():
        if "error" in rep:
            out.append(f"{iid}: not run ({rep['error'][:120]})")
            continue
        out.append(f"{iid}: {rep['tested']} variants · {rep['through_discovery']['edges']} past discovery · "
                   f"{len(rep['candidates'])} candidate(s)" + ("" if rep.get("options_tested") else " · options skipped (no VIX history)"))
        for c in rep["candidates"][:6]:
            r = next(x for x in rep["results"] if x["id"] == c)
            o = r.get("out_of_sample") or {}
            out.append(f"  ✅ {r['name']}: {o.get('trades')} trades, {o.get('win_rate_pct') or 0:.0f}% wins, "
                       f"{o.get('expectancy_r') or 0:+.2f}R a trade after costs")
    ran = [r for r in reps.values() if "error" not in r]
    if ran and not any(r["candidates"] for r in ran):
        out.append("Nothing survived every test.")
    elif ran:
        out.append("Send this to Claude: survivors get wired to the desk as PAPER CANDIDATE trades.")
    return "\n".join(out)


def load_vix(store, log=print) -> dict:
    """India VIX daily history: from the local store, or downloaded now if logged in to Zerodha."""
    import pravin_kite as K
    df = store.load("INDIAVIX", "day")
    if df.empty or (datetime.now(IST).date() - df.index[-1].date()).days > 5:
        try:
            kite = K.kite_client()
            tok = K.resolve_tokens(kite, {"INDIAVIX": ("NSE", "INDIA VIX")})["INDIAVIX"]
            end = datetime.now(IST).date()
            got = K.fetch_history(kite, tok, end - timedelta(days=365 * 6 + 30), end, "day", log=lambda m: None)
            if not got.empty:
                store.save("INDIAVIX", "day", got)
                df = store.load("INDIAVIX", "day")
        except Exception as e:
            log(f"India VIX history not downloaded ({type(e).__name__}: {str(e)[:100]}); option tests skipped")
    if df.empty:
        return {}
    return {ts.date(): {"open": float(r.open), "close": float(r.close)} for ts, r in df.iterrows()}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--no-telegram", action="store_true")
    a = ap.parse_args(argv)
    from pravin_kite import LocalStore
    st = LocalStore()
    lots = st.meta().get("lot_sizes", {})
    vix = load_vix(st)
    reps = {}
    for iid in ("NIFTY50", "BANKNIFTY"):
        print(f"{iid}: known edges…")
        try:
            rep = run_edges(st.load(iid, "day"), st.load(iid, "5minute"), int(lots.get(iid) or 1),
                            vix=vix if iid == "NIFTY50" else None)
            md = to_markdown(iid, rep)
            RESULTS_DIR.mkdir(parents=True, exist_ok=True)
            (RESULTS_DIR / f"edges_{iid}.json").write_text(json.dumps(rep, indent=1, default=lambda o: o.item() if hasattr(o, "item") else str(o)))
            (RESULTS_DIR / f"edges_{iid}.md").write_text(md)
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
                nt.notify(text, loud=False, key=f"edges-{datetime.now(IST):%Y%m%d%H%M}", force=True)
        except Exception as e:
            print("telegram:", e)


if __name__ == "__main__":
    main()
