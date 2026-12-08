"""Spread calibration: how wide are real option bid/ask spreads, versus what the backtests assume?

Every option backtest fills at the traded 1-minute price plus a MODELLED cost per side of
max(0.5 point, 0.5% of the premium) (pravin_premium.slip), because the historical data has no
quotes. Since 8 Dec 2026 the desk records the real 5-level order book for the at-the-money
+/- 5 strikes (pravin_depth). This measures the real half-spread (ask - bid) / 2 from those
recordings, by index, distance from the money, expiry day or not, and time of day, and compares
it with the model:

  optimistic  the median real half-spread        base  the 75th percentile
  stressed    the 95th percentile

A model at or above "base" is fair; below it, the option backtests were too kind and are re-run
with the measured costs. Read-only; results go to results/spread_calibration.json and .md.

    python pravin_spread.py              # every recorded day
    python pravin_spread.py --days 5     # the last 5 recorded days
"""
from __future__ import annotations

import argparse
import gzip
import json
from datetime import date, datetime
from pathlib import Path

import numpy as np
import pandas as pd

import pravin_depth as DR
from pravin_quant import IST

OUT = Path(__file__).resolve().parent / "results"
STEP = {"NIFTY": 50, "BANKNIFTY": 100}
INDEX_TOKEN_NAME = {"NIFTY50": "NIFTY", "BANKNIFTY": "BANKNIFTY", "NIFTY 50": "NIFTY", "NIFTY BANK": "BANKNIFTY"}
TIMES = [("09:15-09:30", 0, 15), ("09:30-11:30", 15, 135), ("11:30-14:30", 135, 315), ("14:30-15:30", 315, 375)]


def model_half(mid: np.ndarray) -> np.ndarray:
    """The backtests' cost per side (pravin_premium.slip at normal slippage)."""
    return np.maximum(0.5, 0.005 * mid)


def load_day(folder: Path) -> pd.DataFrame:
    """Option quotes of one recorded day with index level, distance from the money and time bucket."""
    f, inst_f = folder / "ticks.csv.gz", folder / "instruments.json"
    if not f.exists() or not inst_f.exists():
        return pd.DataFrame()
    inst = {int(k): v for k, v in json.loads(inst_f.read_text()).items()}
    with gzip.open(f, "rt") as g:
        df = pd.read_csv(g, usecols=["ts", "token", "ltp", "b1p", "a1p"], low_memory=False)
    df = df.dropna(subset=["token"])
    df["token"] = df["token"].astype(int)
    df["t"] = pd.to_datetime(df["ts"], utc=True, errors="coerce").dt.tz_convert(IST)
    df = df.dropna(subset=["t"]).sort_values("t")
    idx_tok = {k: INDEX_TOKEN_NAME.get(v.get("symbol", ""), INDEX_TOKEN_NAME.get(v.get("name", ""), ""))
               for k, v in inst.items() if v.get("kind") == "index"}
    spots = {}
    for tok, name in idx_tok.items():
        s = df[df["token"] == tok][["t", "ltp"]].dropna().rename(columns={"ltp": "spot"})
        if name and len(s):
            spots[name] = s
    rows = []
    for tok, meta in inst.items():
        if meta.get("kind") != "option" or meta.get("name") not in spots:
            continue
        q = df[(df["token"] == tok) & (df["b1p"] > 0) & (df["a1p"] > 0)][["t", "b1p", "a1p"]]
        if q.empty:
            continue
        q = pd.merge_asof(q, spots[meta["name"]], on="t", direction="backward").dropna(subset=["spot"])
        if q.empty:
            continue
        q["name"], q["strike"], q["type"] = meta["name"], float(meta["strike"]), meta["type"]
        q["expiry_day"] = str(q["t"].iloc[0].date()) == meta.get("expiry")
        rows.append(q)
    if not rows:
        return pd.DataFrame()
    out = pd.concat(rows, ignore_index=True)
    out = out[out["a1p"] >= out["b1p"]]
    out["mid"] = (out["a1p"] + out["b1p"]) / 2
    out["half"] = (out["a1p"] - out["b1p"]) / 2
    step = out["name"].map(STEP)
    out["away"] = ((out["strike"] - out["spot"]) / step).round().abs().astype(int)
    out["away_bucket"] = np.select([out["away"] == 0, out["away"] == 1, out["away"] == 2], ["ATM", "1 away", "2 away"], "3-5 away")
    m = (out["t"].dt.hour - 9) * 60 + out["t"].dt.minute - 15
    out["time"] = pd.cut(m, [-1] + [b for _, _, b in TIMES], labels=[n for n, _, _ in TIMES]).astype(str)
    out["day"] = out["t"].dt.date
    return out


def calibrate(df: pd.DataFrame) -> dict:
    """Real half-spread percentiles by group, and how the model compares."""
    groups = []
    for keys, g in df.groupby(["name", "expiry_day", "away_bucket", "time"]):
        if len(g) < 200:
            continue
        mh = float(np.median(model_half(g["mid"].to_numpy())))
        p50, p75, p95 = (float(np.percentile(g["half"], q)) for q in (50, 75, 95))
        groups.append({"index": keys[0], "expiry_day": bool(keys[1]), "strikes": keys[2], "time": keys[3],
                       "quotes": int(len(g)), "median_premium": round(float(g["mid"].median()), 2),
                       "real_half_p50": round(p50, 2), "real_half_p75": round(p75, 2), "real_half_p95": round(p95, 2),
                       "model_half": round(mh, 2),
                       "model_vs_base": "fair or cautious" if mh >= p75 else ("between median and base" if mh >= p50
                                                                              else "too optimistic")})
    flags = [g for g in groups if g["model_vs_base"] == "too optimistic"]
    atm = [g for g in groups if g["strikes"] == "ATM"]
    return {"generated_at": datetime.now(IST).isoformat(timespec="seconds"),
            "days": sorted({str(d) for d in df["day"].unique()}) if len(df) else [],
            "quotes": int(len(df)), "groups": groups, "too_optimistic": len(flags),
            "atm_summary": atm}


def to_markdown(rep: dict) -> str:
    L = ["# Spread calibration: real option quotes vs the backtest model", "",
         f"Days: {', '.join(rep['days']) or 'none'} · {rep['quotes']:,} quotes. Half-spread = (ask - bid) / 2, in points.", "",
         "| Index | Expiry day | Strikes | Time | Quotes | Premium | Real median | Real 75th | Real 95th | Model | Verdict |",
         "|---|---|---|---|---|---|---|---|---|---|---|"]
    for g in sorted(rep["groups"], key=lambda x: (x["index"], not x["expiry_day"], x["strikes"], x["time"])):
        L.append(f"| {g['index']} | {'yes' if g['expiry_day'] else 'no'} | {g['strikes']} | {g['time']} | {g['quotes']:,} | "
                 f"{g['median_premium']:,.1f} | {g['real_half_p50']} | {g['real_half_p75']} | {g['real_half_p95']} | "
                 f"{g['model_half']} | {g['model_vs_base']} |")
    return "\n".join(L)


def summary_text(rep: dict) -> str:
    if not rep["groups"]:
        return "📏 Spread calibration: not enough recorded quotes yet (needs at least one full recorded session)."
    L = [f"📏 Spread calibration: {len(rep['days'])} recorded day(s), {rep['quotes']:,} option quotes"]
    for g in rep["atm_summary"][:8]:
        L.append(f"{g['index']} ATM {'expiry' if g['expiry_day'] else 'non-expiry'} {g['time']}: real half-spread "
                 f"{g['real_half_p50']} (median) / {g['real_half_p75']} (75th) vs model {g['model_half']} → {g['model_vs_base']}")
    L.append(f"{rep['too_optimistic']} of {len(rep['groups'])} groups: the backtest model is cheaper than real median spreads."
             if rep["too_optimistic"] else "The backtest model is at or above real median spreads in every group.")
    return "\n".join(L)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--days", type=int, default=0, help="only the last N recorded days")
    ap.add_argument("--no-telegram", action="store_true")
    a = ap.parse_args(argv)
    folders = sorted(d for d in DR.ROOT.iterdir() if d.is_dir()) if DR.ROOT.exists() else []
    folders = [d for d in folders if _is_date(d.name)]
    if a.days:
        folders = folders[-a.days:]
    parts = [load_day(d) for d in folders]
    parts = [p for p in parts if len(p)]
    df = pd.concat(parts, ignore_index=True) if parts else pd.DataFrame(columns=["day"])
    rep = calibrate(df) if len(df) else {"generated_at": "", "days": [], "quotes": 0, "groups": [], "too_optimistic": 0,
                                         "atm_summary": []}
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "spread_calibration.json").write_text(json.dumps(rep, indent=1, default=str))
    md = to_markdown(rep)
    (OUT / "spread_calibration.md").write_text(md)
    print(md)
    try:
        import pravin_registry as REG
        REG.record("Spread calibration", "The backtests' modelled option spread is at or above real quoted spreads",
                   "NIFTY, BANKNIFTY options", f"Recorded order book, {len(rep['days'])} day(s)", f"{len(rep['groups'])} groups",
                   "MEASUREMENT", f"{rep['too_optimistic']} groups where the model is cheaper than the real median",
                   split="none", costs="n/a", report="results/spread_calibration.md")
    except Exception as e:
        print("registry:", e)
    text = summary_text(rep)
    print("\n" + text)
    if not a.no_telegram:
        try:
            import pravin_notify as NT
            nt = NT.from_env()
            if nt:
                nt.notify(text, loud=False, key=f"spread-{datetime.now(IST):%Y%m%d%H%M}", force=True)
        except Exception as e:
            print("telegram:", e)


def _is_date(s: str) -> bool:
    try:
        date.fromisoformat(s)
        return True
    except ValueError:
        return False


if __name__ == "__main__":
    main()
