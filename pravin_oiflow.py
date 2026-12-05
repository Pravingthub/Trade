"""Intraday open interest: does how option writers move DURING the day predict the rest of the day?

Data: a free public dataset of 1-minute NIFTY / BANKNIFTY option candles WITH open interest
(Hugging Face: thetrademarkk/india-index-options-1m, May 2021 onward, CC BY-NC 4.0, personal use).
NIFTY has every weekly expiry; BANKNIFTY only the monthly ones.

Step 1, on the server (resumable; one expiry file at a time, then deleted; keeps a small summary):
    python pravin_oiflow.py fetch
Step 2, the test (same four stages as the lab):
    python pravin_oiflow.py test

For every 5-minute candle, from strikes within 10 steps of the morning's at-the-money strike of the
nearest expiry (the next one on expiry day), measured against the previous day's closing OI:
  CHG     puts added minus calls added, as a share of the morning's total
  WRITE   puts WRITTEN minus calls written near the money (OI up while the option's price fell)
  WALLS   the biggest put OI strike (support) moved up / the biggest call OI strike moved down
  NEAR    price just above the put wall (long) / just below the call wall (short)
  PCR     put OI / call OI in the window, high (long) or low (short)
Each is tested followed and faded, decided at 10:30 only or at the first of 10:30 / 11:30 / 13:00,
exiting at 15:15 or with a trailing stop; a 0.4% stop; futures charges and 1 point slippage.
Thresholds are the 70th / 85th / 95th percentiles of the DISCOVERY period only.
"""
from __future__ import annotations

import argparse
import json
from datetime import date, datetime, time, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

import pravin_backtest as B
import pravin_deep as P
import pravin_lab as L
from pravin_quant import IST

REPO = "thetrademarkk/india-index-options-1m"
DATA_DIR = B.RESULTS_DIR.parent / "data" / "oi1m"
OUT = P.RESULTS_DIR
SYMS = {"NIFTY50": "NIFTY", "BANKNIFTY": "BANKNIFTY"}
STEP = {"NIFTY": 50, "BANKNIFTY": 100}
LOOKBACK_DAYS = {"NIFTY": 16, "BANKNIFTY": 45}   # days before an expiry worth summarising
WINDOW = 10                                        # strikes either side of the morning's ATM
NEAR = 2                                           # "near the money" for writing
STOP_PCT = 0.4
DECIDE = {"1030": ("10:25",), "ANY": ("10:25", "11:25", "12:55")}   # 5-min candle starts; decided at their close
COLS = ["day", "bar", "expiry", "spot", "ce0", "pe0", "ce", "pe", "wce", "wpe", "cwall0", "pwall0", "cwall", "pwall", "n"]


# ====================================================================== step 1: summarise the raw minutes
def _ist(s) -> pd.Series:
    t = pd.to_datetime(s)
    if getattr(t.dt, "tz", None) is None:
        return t.dt.tz_localize(IST)
    return t.dt.tz_convert(IST)


def spot_minutes(index_df: pd.DataFrame) -> pd.Series:
    """1-minute index closes, indexed by IST minute."""
    s = pd.Series(index_df["close"].to_numpy(float), index=pd.DatetimeIndex(_ist(index_df["timestamp"])))
    return s[~s.index.duplicated(keep="last")].sort_index()


def summarise_expiry(opt: pd.DataFrame, spot: pd.Series, sym: str) -> list[dict]:
    """One row per (day, 5-minute candle) from one expiry's 1-minute option file."""
    step = STEP[sym]
    df = opt.copy()
    df["ts"] = _ist(df["timestamp"])
    df["d"] = df["ts"].dt.date
    df["oi"] = pd.to_numeric(df["open_interest"], errors="coerce").replace(0, np.nan)
    df["strike"] = df["strike"].astype(float)
    df["option_type"] = df["option_type"].astype(str)
    expiry = pd.to_datetime(str(df["expiry"].iloc[0])).date()
    days = sorted(d for d in df["d"].unique() if expiry - timedelta(days=LOOKBACK_DAYS[sym]) <= d <= expiry)
    all_days = sorted(df["d"].unique())
    out: list[dict] = []
    prev_oi: dict = {}
    prev_px: dict = {}
    for d in all_days:
        g = df[df["d"] == d]
        if d in days:
            out.extend(_summarise_day(g, d, expiry, spot, step, prev_oi, prev_px))
        last = g.sort_values("ts").groupby(["strike", "option_type"]).last()
        prev_oi.update({k: v for k, v in last["oi"].items() if v == v})
        prev_px.update({k: v for k, v in last["close"].items() if v == v})
    return out


def _summarise_day(g, d, expiry, spot, step, prev_oi, prev_px) -> list[dict]:
    day_spot = spot[(spot.index.date == d)] if len(spot) else spot
    if day_spot.empty:
        return []
    atm0 = round(float(day_spot.iloc[0]) / step) * step
    lo, hi = atm0 - WINDOW * step, atm0 + WINDOW * step
    g = g[(g["strike"] >= lo) & (g["strike"] <= hi)]
    if g.empty:
        return []
    grid = pd.date_range(datetime.combine(d, time(9, 15)), datetime.combine(d, time(15, 29)), freq="1min", tz=IST)
    cols = ["strike", "option_type"]
    oi = g.pivot_table(index="ts", columns=cols, values="oi", aggfunc="last").reindex(grid).ffill()
    px = g.pivot_table(index="ts", columns=cols, values="close", aggfunc="last").reindex(oi.index).ffill()
    px = px.reindex(columns=oi.columns)
    keys = list(oi.columns)
    base_oi = pd.Series([prev_oi.get(k, np.nan) for k in keys], index=oi.columns, dtype=float)
    base_px = pd.Series([prev_px.get(k, np.nan) for k in keys], index=oi.columns, dtype=float)
    # a contract with no closing OI yesterday starts from its first reading today
    first = oi.bfill().iloc[0]
    both = base_oi.notna() & first.notna()
    if both.any():
        ratio = first[both].sum() / max(base_oi[both].sum(), 1.0)
        if not 0.2 <= ratio <= 5:                  # the data switched units (lots vs shares) overnight
            base_oi = first.copy()
    base_oi = base_oi.fillna(first)
    oi = oi.fillna(base_oi)
    base_px = base_px.fillna(px.bfill().iloc[0])
    px = px.fillna(base_px)
    good = [k for k in keys if base_oi[k] == base_oi[k]]
    if not good:
        return []
    ce_k = [k for k in good if k[1] == "CE"]
    pe_k = [k for k in good if k[1] == "PE"]
    if not ce_k or not pe_k:
        return []
    sp = day_spot.reindex(grid).ffill().bfill()
    rows = []
    for m in range(0, len(grid), 5):
        j = min(m + 4, len(grid) - 1)
        s = float(sp.iloc[j])
        o, p = oi.iloc[j], px.iloc[j]
        atm = round(s / step) * step
        near = [k for k in good if abs(k[0] - atm) <= NEAR * step]
        w = {"CE": 0.0, "PE": 0.0}
        for k in near:
            add = o[k] - base_oi[k]
            if add > 0 and p[k] < base_px[k]:
                w[k[1]] += add
        ce_now, pe_now = o[ce_k], o[pe_k]
        rows.append({"day": d.isoformat(), "bar": grid[m].strftime("%H:%M"), "expiry": expiry.isoformat(), "spot": round(s, 2),
                     "ce0": float(base_oi[ce_k].sum()), "pe0": float(base_oi[pe_k].sum()),
                     "ce": float(ce_now.sum()), "pe": float(pe_now.sum()), "wce": w["CE"], "wpe": w["PE"],
                     "cwall0": float(base_oi[ce_k].idxmax()[0]), "pwall0": float(base_oi[pe_k].idxmax()[0]),
                     "cwall": float(ce_now.idxmax()[0]), "pwall": float(pe_now.idxmax()[0]), "n": len(good)})
    return rows


def fetch(data_dir: Path = DATA_DIR, syms=("NIFTY", "BANKNIFTY"), log=print) -> dict:
    """Download each expiry file once, summarise it, delete it. Safe to stop and start again."""
    from huggingface_hub import hf_hub_download, list_repo_files
    files = list_repo_files(REPO, repo_type="dataset")
    tmp = data_dir / "_tmp"
    st = {"done": 0, "skipped": 0, "failed": 0}
    for sym in syms:
        out_dir = data_dir / sym
        out_dir.mkdir(parents=True, exist_ok=True)
        spot = spot_minutes(pd.read_parquet(hf_hub_download(REPO, f"index/{sym}.parquet", repo_type="dataset", local_dir=tmp)))
        exp = sorted(f for f in files if f.startswith(f"options/{sym}/") and f.endswith(".parquet"))
        log(f"{sym}: {len(exp)} expiries")
        for i, f in enumerate(exp):
            target = out_dir / (Path(f).stem + ".csv")
            if target.exists():
                st["skipped"] += 1
                continue
            try:
                p = hf_hub_download(REPO, f, repo_type="dataset", local_dir=tmp)
                rows = summarise_expiry(pd.read_parquet(p), spot, sym)
                pd.DataFrame(rows, columns=COLS).to_csv(target, index=False)
                Path(p).unlink(missing_ok=True)
                st["done"] += 1
                if i % 20 == 0:
                    log(f"  {sym} {i + 1}/{len(exp)} {Path(f).stem}: {len(rows)} rows")
            except Exception as e:
                st["failed"] += 1
                log(f"  {sym} {f}: {type(e).__name__}: {str(e)[:120]}")
    return st


# ====================================================================== step 2: the test
def load_features(sym: str, data_dir: Path = DATA_DIR) -> dict:
    """{day: {bar 'HH:MM': row}} using the nearest expiry after the day (the next one on expiry day)."""
    parts = [pd.read_csv(p) for p in sorted((data_dir / sym).glob("*.csv")) if p.stat().st_size > 0]
    parts = [p for p in parts if len(p)]
    if not parts:
        return {}
    df = pd.concat(parts, ignore_index=True)
    df = df[df["expiry"] > df["day"]]
    df = df[df["expiry"] == df.groupby("day")["expiry"].transform("min")]
    out: dict = {}
    for r in df.to_dict("records"):
        out.setdefault(date.fromisoformat(r["day"]), {})[r["bar"]] = r
    return out


def measures(r: dict) -> dict:
    tot = (r["ce0"] or 0) + (r["pe0"] or 0)
    if tot <= 0 or not r["ce"]:
        return {}
    return {"chg": ((r["pe"] - r["pe0"]) - (r["ce"] - r["ce0"])) / tot,
            "write": (r["wpe"] - r["wce"]) / tot,
            "pcr": r["pe"] / r["ce"]}


def signal(rule: dict, r: dict) -> int:
    k = rule["kind"]
    d = 0
    if k in ("chg", "write"):
        x = measures(r).get(k)
        if x is None:
            return 0
        if x == 0 or abs(x) < rule["th"]:       # no change is never a signal, even with a zero threshold
            return 0
        d = 1 if x > 0 else -1
    elif k == "pcr":
        x = measures(r).get("pcr")
        if x is None:
            return 0
        d = 1 if x >= rule["hi"] else -1 if x <= rule["lo"] else 0
    elif k == "walls":
        up = r["pwall"] > r["pwall0"] and r["cwall"] >= r["cwall0"]
        down = r["cwall"] < r["cwall0"] and r["pwall"] <= r["pwall0"]
        d = 1 if up else -1 if down else 0
    elif k == "near":
        s = r["spot"]
        if 0 <= (s - r["pwall"]) / s * 100 <= 0.15:
            d = 1
        elif 0 <= (r["cwall"] - s) / s * 100 <= 0.15:
            d = -1
    return -d if rule.get("fade") else d


def thresholds(feats: dict, days: list) -> dict:
    """70/85/95th percentiles of |measure| at the decision times, discovery days only."""
    vals: dict = {"chg": [], "write": []}
    for d in days:
        for b in DECIDE["ANY"]:
            r = feats.get(d, {}).get(b)
            if r:
                m = measures(r)
                for k in vals:
                    if k in m:
                        vals[k].append(abs(m[k]))
    return {k: [float(np.quantile(v, q)) if v else float("inf") for q in (0.70, 0.85, 0.95)] for k, v in vals.items()}


def rules(th: dict) -> list[dict]:
    base = []
    for kind, label in (("chg", "puts added minus calls added"), ("write", "puts written minus calls written near the money")):
        for q, t in zip((70, 85, 95), th[kind]):
            base.append({"kind": kind, "th": t, "tag": f"{kind.upper()}-P{q}", "name": f"{label} beyond its {q}th percentile"})
    base += [{"kind": "walls", "tag": "WALLS", "name": "put wall moved up (long) / call wall moved down (short)"},
             {"kind": "near", "tag": "NEAR", "name": "price within 0.15% above the put wall (long) / below the call wall (short)"},
             {"kind": "pcr", "hi": 1.3, "lo": 0.77, "tag": "PCR", "name": "intraday PCR 1.3+ (long) / 0.77 or less (short)"}]
    R = []
    for b in base:
        for fade in (False, True):
            for when in DECIDE:
                for mode in ("close", "trail"):
                    rid = f"OI-{b['tag']}-{'FADE' if fade else 'FOLLOW'}-{when}-{mode.upper()}"
                    nm = (f"{'Fade' if fade else 'Follow'}: {b['name']}; decide at "
                          f"{'10:30' if when == '1030' else '10:30/11:30/13:00'}; {L.EXIT_TEXT[mode]}")
                    R.append({**b, "fade": fade, "when": when, "mode": mode, "id": rid, "name": nm})
    return R


def run_rule(rule, contexts, feats, qty, slippage) -> list[B.Trade]:
    out = []
    for ctx in contexts:
        fd = feats.get(ctx.day)
        if not fd:
            continue
        f = L.feats(ctx)
        times = [t.strftime("%H:%M") for t in f["t"]]
        for b in DECIDE[rule["when"]]:
            r = fd.get(b)
            if r is None or b not in times:
                continue
            d = signal(rule, r)
            if not d:
                continue
            k = times.index(b)
            ref = f["c"][k]
            st = L._setup(k, d, ref, ref * (1 - d * STOP_PCT / 100), rr=2)
            if st is None:
                continue
            t = L.simulate_exit(ctx, st, rule["id"], qty, slippage, rule["mode"])
            if t is not None:
                out.append(t)
            break
    return out


def run_oi(iid, daily, intraday, qty, slippage=1.0, data_dir=DATA_DIR, log=print) -> dict:
    sym = SYMS[iid]
    feats = load_features(sym, data_dir)
    contexts = [c for c in B.build_contexts(daily, intraday) if c.day in feats]
    n = len(contexts)
    if n < 250:
        raise ValueError(f"only {n} sessions with intraday OI; run 'pravin_oiflow.py fetch' first")
    a, b = int(n * 0.60), int(n * 0.85)
    parts = {"discovery": contexts[:a], "confirmation": contexts[a:b], "holdout": contexts[b:]}
    th = thresholds(feats, [c.day for c in parts["discovery"]])
    items = []
    for rule in rules(th):
        def runner(part, rule=rule):
            sl = slippage * (2 if part.endswith("2x") else 1)
            return run_rule(rule, parts["confirmation" if part.startswith("confirmation") else part], feats, qty, sl)
        items.append((rule["id"], rule["name"], {k: v for k, v in rule.items() if k not in ("id", "name")}, runner))
    res: list = []
    reached = P._stage(res, items, None, {k: len(v) for k, v in parts.items()}, "intraday OI variants in confirmation", log)
    order = {"candidate_for_paper_trading": 0, "rejected": 1, "error": 2}
    res.sort(key=lambda r: (order[r["status"]], -r["stage"]))
    return {"generated_at": datetime.now(IST).isoformat(timespec="seconds"), "sessions": n,
            "periods": {k: [str(v[0].day), str(v[-1].day)] for k, v in parts.items()},
            "thresholds": th, "tested": len(res), "through_discovery": {"oi": reached},
            "candidates": [r["id"] for r in res if r["status"] == "candidate_for_paper_trading"],
            "errors": [r["id"] for r in res if r["status"] == "error"], "results": res}


def summary_text(reps) -> str:
    out = ["📈 Intraday OI test finished"]
    for iid, rep in reps.items():
        if "error" in rep:
            out.append(f"{iid}: not run ({rep['error'][:140]})")
            continue
        out.append(f"{iid}: {rep['tested']} variants on {rep['sessions']} days · {rep['through_discovery']['oi']} past "
                   f"discovery · {len(rep['candidates'])} candidate(s)")
        best = sorted((r for r in rep["results"] if r.get("in_sample")),
                      key=lambda r: -((r.get("out_of_sample") or r["in_sample"]).get("expectancy_r") or -9))[:3]
        for r in best:
            i, o = r.get("in_sample") or {}, r.get("out_of_sample") or {}
            out.append(f"  {r['id']}: {i.get('trades', 0)} / {o.get('trades', '—')} trades, "
                       f"{(i.get('expectancy_r') or 0):+.2f}R / {(o.get('expectancy_r') or 0):+.2f}R ({r['status']})")
    ran = [r for r in reps.values() if "error" not in r]
    if ran and not any(r["candidates"] for r in ran):
        out.append("Nothing survived every test.")
    elif ran:
        out.append("Send this to Claude: survivors become PAPER CANDIDATE suggestions.")
    return "\n".join(out)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("step", choices=["fetch", "test"])
    ap.add_argument("--no-telegram", action="store_true")
    a = ap.parse_args(argv)
    if a.step == "fetch":
        st = fetch()
        text = (f"📦 Intraday OI data ready: {st['done']} expiries summarised, {st['skipped']} already there, "
                f"{st['failed']} failed. Next: pravin_oiflow.py test")
    else:
        from pravin_kite import LocalStore
        store = LocalStore()
        lots = store.meta().get("lot_sizes", {})
        reps = {}
        for iid in SYMS:
            try:
                rep = run_oi(iid, store.load(iid, "day"), store.load(iid, "5minute"), int(lots.get(iid) or 1))
                OUT.mkdir(parents=True, exist_ok=True)
                (OUT / f"oi_{iid}.json").write_text(json.dumps(rep, indent=1, default=lambda o: o.item() if hasattr(o, "item") else str(o)))
                md = P.to_markdown(iid, rep).replace("# Deep search:", "# Intraday OI:")
                (OUT / f"oi_{iid}.md").write_text(md)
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
                nt.notify(text, loud=False, key=f"oi-{a.step}-{datetime.now(IST):%Y%m%d%H%M}", force=True)
        except Exception as e:
            print("telegram:", e)


if __name__ == "__main__":
    main()
