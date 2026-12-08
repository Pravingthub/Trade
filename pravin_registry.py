"""Experiment registry: one row per test run, kept forever (results/registry.csv).

Every research run records what was searched and how it ended, so later passes can be judged
against the real number of attempts, and no failed experiment quietly disappears. The first 13
rows (Nov - 8 Dec 2026) are seeded from the record of those runs; later runs add themselves.

    python pravin_registry.py            # print the registry
    python pravin_registry.py seed       # add the 13 earlier runs (once; skipped if present)
"""
from __future__ import annotations

import argparse
import csv
import subprocess
from datetime import datetime
from pathlib import Path

from pravin_quant import IST

PATH = Path(__file__).resolve().parent / "results" / "registry.csv"
FIELDS = ["run_id", "date", "name", "hypothesis", "instruments", "data", "code_version", "variants", "split",
          "costs", "holdout_opened", "label", "result", "report"]

SEED = [
    ("R01", "2026-11", "Strategy lab, 6 years", "Common price patterns (candles, breakouts, gaps, CPR fades) make money after costs",
     "NIFTY50, BANKNIFTY", "Kite 5-minute, about 6 years", "172 per index", "60/25/15 by date", "no", "REJECTED", "0 passed"),
    ("R02", "2026-11", "Deep search: swing and model", "Daily swing rules or a trained model predict moves after costs",
     "NIFTY50, BANKNIFTY", "Kite daily and 5-minute", "several dozen", "60/25/15", "no", "REJECTED", "0 passed"),
    ("R03", "2026-11", "Published edges", "Momentum, overnight drift, turn of month, pre-holiday, trend effects hold in India",
     "NIFTY50, BANKNIFTY", "Kite + VIX", "several dozen", "60/25/15", "no", "REJECTED", "0 passed"),
    ("R04", "2026-12-06", "Intraday option OI", "Option writers' intraday OI changes predict the rest of the day",
     "NIFTY50, BANKNIFTY", "HF 1-minute option OI 2021-2026", "72 per index", "60/25/15", "no", "REJECTED", "0 passed"),
    ("R05", "2026-12-06", "Real-premium options", "Straddles, strangles, iron flies or breakout option buys pay after costs",
     "NIFTY, BANKNIFTY options", "HF 1-minute option prices 2021-2026", "60 per index", "60/25/15", "yes (NIFTY straddle)",
     "VALIDATED FOR PAPER TRADING", "NIFTY expiry straddle 09:20 LEG50 passed: +0.18R, holdout +0.14R"),
    ("R06", "2026-12-06", "Straddle by market type", "Descriptive split of the passed straddle by VIX and day type",
     "NIFTY options", "Same as R05", "descriptive", "all", "used holdout days", "NOT A TEST", "calm +0.03R, normal +0.23R, nervous +0.29R"),
    ("R07", "2026-12-07", "Straddle, later entries", "The straddle still pays when entered at 10:35, 11:30 or 12:30",
     "NIFTY options", "Same as R05", "6", "60/25/15", "yes (second time)", "UNKNOWN", "result not recorded"),
    ("R08", "2026-12-07", "Late-session breaks", "Fresh breaks after 14:30 run into the close",
     "NIFTY50, BANKNIFTY", "Kite 5-minute", "64 per index", "60/25/15", "no", "REJECTED", "0 passed"),
    ("R09", "2026-12-07", "Straddle on 6 fresh expiries", "The passed straddle holds on expiries after the dataset",
     "NIFTY options", "User's Zerodha export Sep-Dec 2026", "1", "fresh", "fresh data", "CONSISTENT", "+0.24R avg, 5 of 6, +Rs 5,083"),
    ("R10", "2026-12-08", "Strategy lab, 12 years", "As R01 on twice the history",
     "NIFTY50, BANKNIFTY", "Kite 5-minute 2015-2026", "176 per index", "60/25/15", "no", "REJECTED", "0 passed"),
    ("R11", "2026-12-08", "Option buyer", "Buying PE/CE on level rejections or big-move breaks pays with real premiums",
     "NIFTY, BANKNIFTY options", "HF option prices", "144 per index", "60/25/15", "no", "REJECTED",
     "best UNPROVEN: NIFTY R1/S1 rejection +0.15R over 114 unseen trades"),
    ("R12", "2026-12-08", "Walk-forward selection", "Trading last months' best rules pays on the next month",
     "NIFTY50, BANKNIFTY", "R10 + R11 rules", "32 ways", "monthly walk-forward", "no", "REJECTED", "0 of 32 ways"),
    ("R13", "2026-12-08", "Context filters and exits", "Buyer signals pay when VIX, the other index, OI and trend agree, with trader exits",
     "NIFTY, BANKNIFTY options", "HF option prices, VIX, OI", "360 per index", "60/25/15", "pending", "RUNNING", ""),
]


def _rows() -> list[dict]:
    if not PATH.exists():
        return []
    with PATH.open(newline="") as f:
        return list(csv.DictReader(f))


def _write(rows: list[dict]) -> None:
    PATH.parent.mkdir(parents=True, exist_ok=True)
    with PATH.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in FIELDS})


def code_version() -> str:
    try:
        return subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True,
                              cwd=Path(__file__).resolve().parent, timeout=5).stdout.strip() or "unknown"
    except Exception:
        return "unknown"


def record(name: str, hypothesis: str, instruments: str, data: str, variants: str, label: str, result: str,
           split: str = "60/25/15 by date", costs: str = "Zerodha charges; modelled option spread",
           holdout_opened: str = "no", report: str = "", run_id: str | None = None) -> str:
    """Append (or, for the same run_id, update) one run. Returns its run id."""
    rows = _rows()
    rid = run_id or f"R{len(rows) + 1:02d}"
    row = {"run_id": rid, "date": datetime.now(IST).strftime("%Y-%m-%d %H:%M"), "name": name, "hypothesis": hypothesis,
           "instruments": instruments, "data": data, "code_version": code_version(), "variants": variants, "split": split,
           "costs": costs, "holdout_opened": holdout_opened, "label": label, "result": result, "report": report}
    rows = [r for r in rows if r["run_id"] != rid] + [row]
    _write(rows)
    return rid


def seed() -> int:
    rows = _rows()
    have = {r["run_id"] for r in rows}
    added = 0
    for rid, d, name, hyp, inst, data, var, split, hold, label, res in SEED:
        if rid in have:
            continue
        rows.append({"run_id": rid, "date": d, "name": name, "hypothesis": hyp, "instruments": inst, "data": data,
                     "code_version": "baseline-2026-12-08", "variants": var, "split": split,
                     "costs": "Zerodha charges; modelled option spread", "holdout_opened": hold, "label": label,
                     "result": res, "report": ""})
        added += 1
    rows.sort(key=lambda r: r["run_id"])
    _write(rows)
    return added


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", nargs="?", choices=["seed", "show"], default="show")
    a = ap.parse_args(argv)
    if a.cmd == "seed":
        print(f"added {seed()} earlier runs")
    for r in _rows():
        print(f"{r['run_id']} {r['date']:<16} {r['label']:<28} {r['name']} · {r['variants']} · {r['result']}")


if __name__ == "__main__":
    main()
