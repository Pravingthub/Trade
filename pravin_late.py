"""Late-session breakout test: do breaks after 14:30 make money, or is the 14:30 cutoff right?

Prompted by 7 Dec 2026, when NIFTY broke the morning high and PDH at about 14:45, after the
desk's last-entry time. One day proves nothing, so this runs the same four-stage lab test as
every other rule (pravin_lab.run_lab: discovery, confirmation with the many-rules correction
and double slippage, stability by year, holdout), on the same costs and fills.

The rule family (64 variants per index):
  level    ORH/ORL (first 15 minutes) · IB (first hour) high/low · PDH/PDL · the day's high/low so far
  window   signal between 14:30 and 15:00, or 14:00 and 15:00
  side     either way, or only the side the session opened on versus the CPR
  stop     under (over) the signal candle, or back beyond the broken level
  exit     hold to 15:15 with the stop, or a 1.5R target
A signal is the FIRST 5-minute close beyond the level inside the window, with the candle
before it still on the other side (a fresh break, not a market that was already beyond it).
Entry is the next candle's open; everything is flat at 15:15.

Read-only. Results go to results/late_<INDEX>.json and .md; nothing reaches the live desk.

    python pravin_late.py                  # both indices
    python pravin_late.py --id NIFTY50 --no-telegram
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime, time
from pathlib import Path

import pravin_backtest as B
import pravin_lab as LAB
from pravin_quant import IST

RESULTS_DIR = B.RESULTS_DIR
WINDOWS = {"1430": (time(14, 30), time(15, 0)), "1400": (time(14, 0), time(15, 0))}
LEVELS = ("OR", "IB", "PD", "HOD")
NAMES = {"OR": "the first-15-minute high/low", "IB": "the first-hour high/low", "PD": "yesterday's high/low",
         "HOD": "the day's high/low so far"}


def _levels(f, ctx, kind, k):
    """(upper, lower) for candle k, using only what was known before it."""
    t = f["t"]
    if kind in ("OR", "IB"):
        end = time(9, 30) if kind == "OR" else time(10, 15)
        m = [j for j in range(k) if t[j] < end]
        if not m:
            return None
        return f["h"][m].max(), f["l"][m].min()
    if kind == "PD":
        return float(ctx.prev["high"]), float(ctx.prev["low"])
    if k < 2:
        return None
    return f["h"][:k].max(), f["l"][:k].min()                   # HOD: every earlier candle


def find_late(ctx, p) -> B.Setup | None:
    f = LAB.feats(ctx)
    if f["n"] < 3:
        return None
    lo_t, hi_t = WINDOWS[p["window"]]
    c, o0 = ctx.cpr, f["o"][0]
    allow = {1, -1}
    if p["side"] == "open":
        if c.bottom <= o0 <= c.top:
            return None
        allow = {1} if o0 > c.top else {-1}
    buf = LAB.BUFFER_PCT / 100
    for k in range(1, f["n"]):
        if not (lo_t <= f["t"][k] <= hi_t):
            continue
        lv = _levels(f, ctx, p["level"], k)
        if lv is None:
            continue
        up, dn = lv
        close, prev = f["c"][k], f["c"][k - 1]
        prev_up, prev_dn = (_levels(f, ctx, p["level"], k - 1) or lv) if p["level"] == "HOD" else lv
        d = 1 if (close > up and prev <= prev_up) else -1 if (close < dn and prev >= prev_dn) else 0
        if not d or d not in allow:
            continue
        if p["stop"] == "candle":
            stop = f["l"][k] - buf * close if d == 1 else f["h"][k] + buf * close
        else:
            stop = (up if d == 1 else dn) * (1 - buf * d)
        rr = 10.0 if p["exit"] == "close" else 1.5
        return LAB._setup(k, d, close, stop, rr)
    return None


def build() -> list[B.Strategy]:
    S = []
    for level in LEVELS:
        for window in WINDOWS:
            for side in ("any", "open"):
                for stop in ("candle", "level"):
                    for ex in ("close", "target"):
                        p = {"level": level, "window": window, "side": side, "stop": stop, "exit": ex}
                        if ex == "close":
                            p["rr"] = 10.0
                        sid = f"LATE-{level}-{window}-{side.upper()}-{stop.upper()}-{ex.upper()}"
                        name = (f"Late break of {NAMES[level]} ({window[:2]}:{window[2:]}–15:00)"
                                + (", open side only" if side == "open" else "")
                                + (", stop under the candle" if stop == "candle" else ", stop beyond the level")
                                + (", hold to 15:15" if ex == "close" else ", 1.5R target"))
                        S.append(B.Strategy(sid, "1.0", name,
                                            "A fresh break late in the session runs into the close.", find_late, p))
    return S


STRATEGIES = build()


def save(iid: str, rep: dict, results_dir: Path | None = None) -> str:
    d = results_dir or RESULTS_DIR
    d.mkdir(parents=True, exist_ok=True)
    (d / f"late_{iid}.json").write_text(json.dumps(rep, indent=1, default=lambda o: o.item() if hasattr(o, "item") else str(o)))
    md = LAB.to_markdown(iid, rep).replace("# Strategy lab:", "# Late-session breakout test:")
    (d / f"late_{iid}.md").write_text(md)
    return md


def summary_text(reps: dict) -> str:
    L = ["🌇 Late-session breakout test (after 14:30)"]
    for iid, rep in reps.items():
        if "error" in rep:
            L.append(f"{iid}: not run ({rep['error'][:120]})")
            continue
        L.append(f"{iid}: {rep['tested']} variants · {rep['through_discovery']} past discovery · "
                 f"{rep['through_confirmation']} past confirmation · {len(rep['candidates'])} passed all four")
        for c in rep["candidates"][:5]:
            r = next(x for x in rep["results"] if x["id"] == c)
            o, h = r["out_of_sample"] or {}, r["holdout"] or {}
            L.append(f"  ✅ {r['name']}: {o.get('trades')} trades, {o.get('expectancy_r', 0):+.2f}R; "
                     f"holdout {h.get('expectancy_r', 0):+.2f}R")
        best = [r for r in rep["results"] if r["status"] != "candidate_for_paper_trading"][:3]
        for r in best:
            i = r["out_of_sample"] or r["in_sample"] or {}
            L.append(f"  ✗ {r['name']}: {i.get('trades', 0)} trades, {i.get('expectancy_r') or 0:+.2f}R · {r['reason']}")
    ran = [r for r in reps.values() if "error" not in r]
    if ran and not any(r.get("candidates") for r in ran):
        L.append("Verdict: late breaks did not make money reliably. The 14:30 cutoff stays.")
    elif ran:
        L.append("Verdict: at least one late rule passed. Nothing changes on the desk until you approve it.")
    return "\n".join(L)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--id", choices=["NIFTY50", "BANKNIFTY"])
    ap.add_argument("--slippage", type=float, default=1.0)
    ap.add_argument("--no-telegram", action="store_true")
    a = ap.parse_args(argv)
    from pravin_kite import LocalStore
    st = LocalStore()
    lots = st.meta().get("lot_sizes", {})
    reps = {}
    for iid in ([a.id] if a.id else ["NIFTY50", "BANKNIFTY"]):
        print(f"{iid}: testing {len(STRATEGIES)} late-session variants…")
        try:
            rep = LAB.run_lab(st.load(iid, "day"), st.load(iid, "5minute"), int(lots.get(iid) or 1), a.slippage,
                              strategies=STRATEGIES)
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
                n.notify(text, loud=False, key=f"late-{datetime.now(IST):%Y%m%d%H%M}", force=True)
        except Exception as e:
            print("telegram:", e)


if __name__ == "__main__":
    main()
