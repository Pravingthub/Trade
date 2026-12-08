"""Option trades on REAL 1-minute premiums: selling straddles and strangles, buying breakouts.

Everything before this judged trades on the index (or on estimated option prices). Here every
entry, stop and exit uses the actual option price of that minute, from the free public dataset
(Hugging Face: thetrademarkk/india-index-options-1m; NIFTY weekly expiries from mid-2021,
BANKNIFTY monthly ones from 2024; CC BY-NC 4.0, personal use).

Step 1, on the server (resumable; about an hour; keeps only strikes near the money):
    python pravin_premium.py fetch
Step 2, the test (same four stages, real option charges, slippage on every leg):
    python pravin_premium.py test

Strategies (each with filters: all days / expiry day only / not expiry day; and India VIX below
its own 20-day median, i.e. a calm market, or any VIX):
  SELL straddle   sell the at-the-money call and put at 09:20 or 10:30; stop each leg at +25% or
                  +50% of its price, or both together at +30%; buy back by 15:15
  SELL strangle   the same two strikes out of the money (NIFTY 100 / BANKNIFTY 200 points away)
  BUY breakout    when the index breaks the first 15 / 30 / 60 minutes' range, buy the at-the-money
                  call (up) or put (down); stop -30% of the premium; target +60% or exit 15:15
Results are in R: 1R = 30% of the premium collected (selling) or paid (buying).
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
from pravin_oiflow import REPO, SYMS, _ist, spot_minutes
from pravin_quant import IST

DATA_DIR = B.RESULTS_DIR.parent / "data" / "prem"
OUT = P.RESULTS_DIR
STEP = {"NIFTY": 50, "BANKNIFTY": 100}
KEEP = 6                                   # strikes either side of the morning's at-the-money strike
LOOKBACK_DAYS = {"NIFTY": 9, "BANKNIFTY": 40}
N_MIN = 375                                # 09:15 .. 15:29
EXIT_M = 359                               # positions closed at the 15:14 candle's close (15:15)
LAST_ENTRY_M = 315                         # no new buys after 14:30
R_SHARE = 0.30


def m_of(hhmm: str) -> int:
    h, m = map(int, hhmm.split(":"))
    return (h - 9) * 60 + m - 15


def slip(p: float, mult: float = 1.0) -> float:
    """Per leg, per side: half a point or 0.5% of the premium, whichever is larger."""
    return max(0.5, 0.005 * p) * mult


# ====================================================================== step 1: keep the premiums near the money
def extract_expiry(opt: pd.DataFrame, spot: pd.Series, sym: str) -> pd.DataFrame:
    step = STEP[sym]
    df = opt.copy()
    df["ts"] = _ist(df["timestamp"])
    df["d"] = df["ts"].dt.date
    expiry = pd.to_datetime(str(df["expiry"].iloc[0])).date()
    df = df[(df["d"] >= expiry - timedelta(days=LOOKBACK_DAYS[sym])) & (df["d"] <= expiry)]
    parts = []
    for d, g in df.groupby("d"):
        sd = spot[spot.index.date == d]
        if sd.empty:
            continue
        atm0 = round(float(sd.iloc[0]) / step) * step
        g = g[(g["strike"].astype(float) - atm0).abs() <= KEEP * step]
        if g.empty:
            continue
        m = ((g["ts"] - pd.Timestamp(datetime.combine(d, time(9, 15)), tz=IST)).dt.total_seconds() // 60).astype(int)
        parts.append(pd.DataFrame({"day": d.isoformat(), "m": m.to_numpy(), "strike": g["strike"].astype(float).to_numpy(),
                                   "type": g["option_type"].astype(str).to_numpy(), "o": g["open"].astype(float).to_numpy(),
                                   "h": g["high"].astype(float).to_numpy(), "l": g["low"].astype(float).to_numpy(),
                                   "c": g["close"].astype(float).to_numpy()}))
    out = pd.concat(parts, ignore_index=True) if parts else pd.DataFrame(columns=["day", "m", "strike", "type", "o", "h", "l", "c"])
    out = out[(out["m"] >= 0) & (out["m"] < N_MIN)]
    out["expiry"] = expiry.isoformat()
    return out


def fetch(data_dir: Path = DATA_DIR, syms=("NIFTY", "BANKNIFTY"), log=print) -> dict:
    from huggingface_hub import hf_hub_download, list_repo_files
    files = list_repo_files(REPO, repo_type="dataset")
    tmp = data_dir / "_tmp"
    st = {"done": 0, "skipped": 0, "failed": 0}
    for sym in syms:
        out_dir = data_dir / sym
        out_dir.mkdir(parents=True, exist_ok=True)
        idx = pd.read_parquet(hf_hub_download(REPO, f"index/{sym}.parquet", repo_type="dataset", local_dir=tmp))
        spot_file = data_dir / f"{sym}_spot.parquet"
        if not spot_file.exists():
            s = idx[["timestamp", "open", "high", "low", "close"]].copy()
            s["timestamp"] = _ist(s["timestamp"]).astype(str)
            s.to_parquet(spot_file, index=False)
        spot = spot_minutes(idx)
        exp = sorted(f for f in files if f.startswith(f"options/{sym}/") and f.endswith(".parquet"))
        log(f"{sym}: {len(exp)} expiries")
        for f in exp:
            target = out_dir / (Path(f).stem + ".parquet")
            if target.exists():
                st["skipped"] += 1
                continue
            try:
                p = hf_hub_download(REPO, f, repo_type="dataset", local_dir=tmp)
                extract_expiry(pd.read_parquet(p), spot, sym).to_parquet(target, index=False)
                Path(p).unlink(missing_ok=True)
                st["done"] += 1
            except Exception as e:
                st["failed"] += 1
                log(f"  {sym} {f}: {type(e).__name__}: {str(e)[:120]}")
    return st


# ====================================================================== step 2: the day's prices
import os  # noqa: E402

STALE_POLICY = os.environ.get("VRIDDHI_STALE", "allow")      # "allow" (the baseline) or "skip"
FILLS = {"entries": 0, "stale": 0}                           # counts option entries and stale ones


def stale_share() -> str:
    n = FILLS["entries"]
    return f"{FILLS['stale']:,} of {n:,} option entries ({FILLS['stale'] / n:.1%}) were at a stale price" if n else ""


class Day:
    """One session: 1-minute index prices and, per (strike, type), filled 1-minute option candles."""

    def __init__(self, day: date, expiry: date, spot: pd.DataFrame, opts: pd.DataFrame):
        self.day, self.expiry = day, expiry
        grid = np.arange(N_MIN)
        s = spot.drop_duplicates("m", keep="last").set_index("m").reindex(grid).ffill().bfill()
        self.s_h, self.s_l, self.s_c = (s[k].to_numpy(np.float32) for k in ("high", "low", "close"))
        self.legs = {}
        for (k, t), g in opts.groupby(["strike", "type"]):
            g = g.drop_duplicates("m", keep="last").set_index("m").reindex(grid)
            traded = g["c"].notna().to_numpy()
            c = g["c"].ffill()
            o = g["o"].fillna(c)
            self.legs[(float(k), t)] = {"o": o.to_numpy(np.float32), "h": g["h"].fillna(c).to_numpy(np.float32),
                                        "l": g["l"].fillna(c).to_numpy(np.float32), "c": c.to_numpy(np.float32),
                                        "traded": traded}               # float32: ~1,300 days fit in little memory

    def leg(self, strike: float, typ: str, at: int):
        """A leg is usable from minute `at` if it has traded at or before that minute.
        A fill at a minute the contract did not trade uses its LAST traded price (stale). Every entry
        is counted in FILLS; with STALE_POLICY "skip", a stale entry is refused instead."""
        x = self.legs.get((float(strike), typ))
        if x is None or not x["traded"][: at + 1].any() or np.isnan(x["o"][at]):
            return None
        stale = not bool(x["traded"][at])
        FILLS["entries"] += 1
        FILLS["stale"] += int(stale)
        if stale and STALE_POLICY == "skip":
            return None
        return x


def load_days(sym: str, data_dir: Path = DATA_DIR) -> list[Day]:
    files = sorted((data_dir / sym).glob("*.parquet"))
    spot_f = data_dir / f"{sym}_spot.parquet"
    if not files or not spot_f.exists():
        return []
    sp = pd.read_parquet(spot_f)
    t = _ist(sp["timestamp"])
    sp["d"] = t.dt.date
    sp["m"] = (t.dt.hour - 9) * 60 + t.dt.minute - 15
    sp = sp[(sp["m"] >= 0) & (sp["m"] < N_MIN)]
    spot_by_day = {d: g for d, g in sp.groupby("d")}
    by_day: dict = {}
    for f in files:                                       # nearest expiry on or after each day
        exp = date.fromisoformat(f.stem)
        for d in pd.read_parquet(f, columns=["day"])["day"].unique():
            dd = date.fromisoformat(d)
            if dd <= exp and (dd not in by_day or exp < by_day[dd][0]):
                by_day[dd] = (exp, f)
    days = []
    cache: dict = {}
    for d in sorted(by_day):
        exp, f = by_day[d]
        if d not in spot_by_day:
            continue
        if f not in cache:
            cache.clear()
            cache[f] = pd.read_parquet(f)
        opts = cache[f]
        opts = opts[opts["day"] == d.isoformat()]
        if not opts.empty:
            days.append(Day(d, exp, spot_by_day[d], opts))
    return days


# ====================================================================== the trades
def _trade(rid, day: Day, direction, entry_m, entry, exit_m, exit_, reason, qty, risk, charges) -> B.Trade:
    gross = (exit_ - entry) * direction * qty
    net = gross - charges
    rr = risk * qty or 1e-9
    return B.Trade(rid, day.day, direction, f"{entry_m}", entry, 0.0, 0.0, f"{exit_m}", exit_, reason, qty, risk,
                   gross, charges, net, gross / rr, net / rr, "", "")


def sell_pair(day: Day, rid: str, sym: str, entry_hhmm: str, width: int, stop: str, qty: int, mult: float = 1.0,
              wings: int = 0):
    """Sell a call and a put; legs stopped one by one (LEG25/LEG50) or together (COMB30); out by 15:15.
    wings > 0: also buy the call and put that many strikes away (an iron fly), held to 15:15, which caps the worst loss."""
    e = m_of(entry_hhmm)
    step = STEP[sym]
    atm = round(day.s_c[e - 1] / step) * step
    legs = [(atm + width * step, "CE"), (atm - width * step, "PE")]
    got = [day.leg(k, t, e) for k, t in legs]
    if any(x is None for x in got):
        return None
    wing = []
    if wings:
        wing = [day.leg(atm + wings * step, "CE", e), day.leg(atm - wings * step, "PE", e)]
        if any(x is None for x in wing):
            return None
    sold = [x["o"][e] - slip(x["o"][e], mult) for x in got]
    if min(sold) <= 1:
        return None
    exits, reasons = [None, None], ["time", "time"]
    if stop.startswith("LEG"):
        pct = int(stop[3:]) / 100
        for i, x in enumerate(got):
            lvl = x["o"][e] * (1 + pct)
            for m in range(e, EXIT_M + 1):
                if x["o"][m] >= lvl and m > e:           # opened above the stop: filled at the open
                    exits[i], reasons[i] = x["o"][m] + slip(x["o"][m], mult), "stop"
                    break
                if x["h"][m] >= lvl:
                    exits[i], reasons[i] = lvl + slip(lvl, mult), "stop"
                    break
    else:                                                 # COMB30: both legs together, on minute closes
        lvl = (got[0]["o"][e] + got[1]["o"][e]) * 1.30
        for m in range(e, EXIT_M + 1):
            if got[0]["c"][m] + got[1]["c"][m] >= lvl:
                exits = [x["c"][m] + slip(x["c"][m], mult) for x in got]
                reasons = ["stop", "stop"]
                break
    for i, x in enumerate(got):
        if exits[i] is None:
            exits[i] = x["c"][EXIT_M] + slip(x["c"][EXIT_M], mult)
    entry, exit_ = sum(sold), sum(exits)
    charges = sum(B.options_charges(b * qty, s * qty, day.day)["total"] for s, b in zip(sold, exits))
    risk = R_SHARE * entry                                   # 1R stays 30% of the premium sold, hedged or not
    for x in wing:
        paid = x["o"][e] + slip(x["o"][e], mult)
        got_back = max(x["c"][EXIT_M] - slip(x["c"][EXIT_M], mult), 0.0)
        entry, exit_ = entry - paid, exit_ - got_back
        charges += B.options_charges(paid * qty, got_back * qty, day.day)["total"]
    reason = "stop" if "stop" in reasons else "time"
    return _trade(rid, day, -1, e, entry, EXIT_M, exit_, reason, qty, risk, charges)


def buy_breakout(day: Day, rid: str, sym: str, or_min: int, exit_mode: str, qty: int, mult: float = 1.0):
    """First break of the opening range: buy the at-the-money call (up) or put (down)."""
    hi, lo = day.s_h[:or_min].max(), day.s_l[:or_min].min()
    step = STEP[sym]
    for m in range(or_min, LAST_ENTRY_M):
        up, dn = day.s_c[m] > hi, day.s_c[m] < lo
        if not (up or dn):
            continue
        typ, e = ("CE" if up else "PE"), m + 1
        x = day.leg(round(day.s_c[m] / step) * step, typ, e)
        if x is None:
            return None
        paid = x["o"][e] + slip(x["o"][e], mult)
        if paid <= 2:
            return None
        stop_l, tgt = paid * (1 - R_SHARE), (paid * 1.60 if exit_mode == "T60" else None)
        out, reason, xm = None, "time", EXIT_M
        for k in range(e, EXIT_M + 1):
            if x["o"][k] <= stop_l and k > e:
                out, reason, xm = x["o"][k] - slip(x["o"][k], mult), "stop", k
                break
            if x["l"][k] <= stop_l:
                out, reason, xm = stop_l - slip(stop_l, mult), "stop", k
                break
            if tgt and x["h"][k] >= tgt:
                out, reason, xm = tgt - slip(tgt, mult), "target", k
                break
        if out is None:
            out = x["c"][EXIT_M] - slip(x["c"][EXIT_M], mult)
        charges = B.options_charges(paid * qty, max(out, 0) * qty, day.day)["total"]
        return _trade(rid, day, 1, e, paid, xm, max(out, 0.05), reason, qty, R_SHARE * paid, charges)
    return None


def rules() -> list[dict]:
    R = []
    for days in ("ALL", "EXP", "NOTEXP"):
        for vix in ("ANY", "CALM"):
            dtxt = {"ALL": "every day", "EXP": "expiry day only", "NOTEXP": "not on expiry day"}[days]
            vtxt = " when India VIX is below its 20-day median" if vix == "CALM" else ""
            for t in ("09:20", "10:30"):
                for st in ("LEG25", "LEG50", "COMB30"):
                    stxt = {"LEG25": "each leg stopped at +25%", "LEG50": "each leg stopped at +50%",
                            "COMB30": "both legs stopped together at +30%"}[st]
                    R.append({"id": f"SELL-STRADDLE-{t.replace(':', '')}-{st}-{days}-{vix}", "kind": "sell", "width": 0,
                              "entry": t, "stop": st, "days": days, "vix": vix,
                              "name": f"Sell the at-the-money straddle at {t}, {stxt}, out by 15:15; {dtxt}{vtxt}"})
            for st in ("LEG50", "COMB30"):
                R.append({"id": f"SELL-STRANGLE-0920-{st}-{days}-{vix}", "kind": "sell", "width": 2, "entry": "09:20",
                          "stop": st, "days": days, "vix": vix,
                          "name": f"Sell the strangle two strikes out of the money at 09:20, "
                                  f"{'each leg stopped at +50%' if st == 'LEG50' else 'both legs stopped together at +30%'}, "
                                  f"out by 15:15; {dtxt}{vtxt}"})
    for orm in (15, 30, 60):
        for ex in ("T60", "CLOSE"):
            for vix in ("ANY", "CALM"):
                R.append({"id": f"BUY-ORB{orm}-{ex}-{vix}", "kind": "buy", "or": orm, "exit": ex, "days": "ALL", "vix": vix,
                          "name": f"Buy the at-the-money call/put on a break of the first {orm} minutes' range; stop -30%, "
                                  f"{'target +60%' if ex == 'T60' else 'no target'}; out by 15:15"
                                  f"{' when India VIX is below its 20-day median' if vix == 'CALM' else ''}"})
    return R


def calm_days(vix: dict) -> set:
    """Sessions whose previous VIX close was below the median of the 20 closes before it."""
    ds = sorted(vix)
    closes = [vix[d]["close"] for d in ds]
    out = set()
    for i in range(21, len(ds)):
        if closes[i - 1] < float(np.median(closes[i - 21:i - 1])):
            out.add(ds[i])
    return out


def run_rule(rule, days: list[Day], sym, qty, calm: set | None, mult=1.0) -> list[B.Trade]:
    out = []
    for d in days:
        if rule["days"] == "EXP" and d.day != d.expiry or rule["days"] == "NOTEXP" and d.day == d.expiry:
            continue
        if rule["vix"] == "CALM" and (calm is None or d.day not in calm):
            continue
        if rule["kind"] == "sell":
            t = sell_pair(d, rule["id"], sym, rule["entry"], rule["width"], rule["stop"], qty, mult)
        else:
            t = buy_breakout(d, rule["id"], sym, rule["or"], rule["exit"], qty, mult)
        if t is not None:
            out.append(t)
    return out


def run_premium(iid, qty, vix: dict | None, data_dir=DATA_DIR, log=print) -> dict:
    sym = SYMS[iid]
    days = load_days(sym, data_dir)
    n = len(days)
    if n < 150:
        raise ValueError(f"only {n} sessions of option prices; run 'pravin_premium.py fetch' first")
    a, b = int(n * 0.60), int(n * 0.85)
    parts = {"discovery": days[:a], "confirmation": days[a:b], "holdout": days[b:]}
    calm = calm_days(vix) if vix else None
    R = [r for r in rules() if calm is not None or r["vix"] == "ANY"]
    items = []
    for rule in R:
        def runner(part, rule=rule):
            mult = 2.0 if part.endswith("2x") else 1.0
            return run_rule(rule, parts["confirmation" if part.startswith("confirmation") else part], sym, qty, calm, mult)
        items.append((rule["id"], rule["name"], {k: v for k, v in rule.items() if k not in ("id", "name")}, runner))
    res: list = []
    reached = P._stage(res, items, None, {k: len(v) for k, v in parts.items()}, "option variants in confirmation", log)
    order = {"candidate_for_paper_trading": 0, "rejected": 1, "error": 2}
    res.sort(key=lambda r: (order[r["status"]], -r["stage"]))
    return {"generated_at": datetime.now(IST).isoformat(timespec="seconds"), "sessions": n, "lot": qty,
            "vix_filter": calm is not None, "periods": {k: [str(v[0].day), str(v[-1].day)] for k, v in parts.items()},
            "tested": len(res), "through_discovery": {"options": reached},
            "candidates": [r["id"] for r in res if r["status"] == "candidate_for_paper_trading"],
            "errors": [r["id"] for r in res if r["status"] == "error"], "results": res}


# ====================================================================== final check of the expiry-day straddle
FINAL = [  # chosen on 6 Dec 2026 from the confirmation results, BEFORE the holdout was looked at
    ("EXPIRY-STRADDLE-LEG25", "Expiry day: sell the 09:20 at-the-money straddle, each leg stopped at +25%", "LEG25", 0),
    ("EXPIRY-STRADDLE-LEG50", "Expiry day: sell the 09:20 at-the-money straddle, each leg stopped at +50%", "LEG50", 0),
    ("EXPIRY-FLY-LEG25", "The same with protection: also buy the call and put 4 strikes away (iron fly), legs at +25%", "LEG25", 4),
    ("EXPIRY-FLY-LEG50", "The same with protection: also buy the call and put 4 strikes away (iron fly), legs at +50%", "LEG50", 4),
]
LATE = [  # chosen on 7 Dec 2026, before any result: entries after a 10:30 login, the same two leg stops
    (f"EXPIRY-STRADDLE-{t.replace(':', '')}-{st}",
     f"Expiry day: sell the {t} at-the-money straddle, each leg stopped at +{st[3:]}%", st, 0, t)
    for t in ("10:35", "11:30", "12:30") for st in ("LEG25", "LEG50")]
ERAS = [("before SEBI's expiry rules (to 19 Nov 2024)", date(2000, 1, 1), date(2024, 11, 19)),
        ("new rules, Thursday expiry (20 Nov 2024 - Aug 2025)", date(2024, 11, 20), date(2025, 8, 31)),
        ("Tuesday expiry (Sep 2025 on)", date(2025, 9, 1), date(2100, 1, 1))]


def _sum(trades: list) -> dict:
    if not trades:
        return {"trades": 0}
    r = np.array([t.r_net for t in trades])
    net = np.array([t.net for t in trades])
    return {"trades": len(trades), "win_pct": round(float((net > 0).mean() * 100), 1), "avg_r": round(float(r.mean()), 3),
            "sd_r": round(float(r.std(ddof=1)), 3) if len(r) > 1 else None,
            "net_rs": round(float(net.sum())), "avg_rs": round(float(net.mean())), "worst_rs": round(float(net.min())),
            "pf": round(float(net[net > 0].sum() / -net[net < 0].sum()), 2) if (net < 0).any() else None}


def final_check(iid: str, qty: int, data_dir=DATA_DIR, variants=None) -> dict:
    sym = SYMS[iid]
    days = [d for d in load_days(sym, data_dir) if d.day == d.expiry]
    alld = load_days(sym, data_dir)
    n = len(alld)
    a, b = int(n * 0.60), int(n * 0.85)
    cut1, cut2 = alld[a].day, alld[b].day                    # the same three periods as the main test
    out = {"generated_at": datetime.now(IST).isoformat(timespec="seconds"), "lot": qty, "expiry_days": len(days),
           "periods": {"discovery": [str(alld[0].day), str(cut1)], "confirmation": [str(cut1), str(cut2)],
                       "holdout": [str(cut2), str(alld[-1].day)]}, "variants": []}
    for v in variants or FINAL:
        vid, name, stop, wings = v[:4]
        entry = v[4] if len(v) > 4 else "09:20"
        tr = [t for t in (sell_pair(d, vid, sym, entry, 0, stop, qty, 1.0, wings) for d in days) if t is not None]
        tr2 = [t for t in (sell_pair(d, vid, sym, entry, 0, stop, qty, 2.0, wings) for d in days) if t is not None]
        part = {"discovery": [t for t in tr if t.day < cut1], "confirmation": [t for t in tr if cut1 <= t.day < cut2],
                "holdout": [t for t in tr if t.day >= cut2]}
        hold2 = [t for t in tr2 if t.day >= cut2]
        years = {}
        for t in tr:
            years.setdefault(t.day.year, []).append(t)
        v = {"id": vid, "name": name, "all": _sum(tr), **{k: _sum(x) for k, x in part.items()},
             "holdout_2x_slippage": _sum(hold2),
             "years": {str(y): _sum(x) for y, x in sorted(years.items())},
             "eras": {label: _sum([t for t in tr if lo <= t.day <= hi]) for label, lo, hi in ERAS}}
        h = v["holdout"]
        v["holdout_ok"] = bool(h["trades"] and h["avg_r"] > 0 and v["holdout_2x_slippage"].get("avg_r", -1) > 0)
        last_era = v["eras"][ERAS[-1][0]]
        v["recent_ok"] = bool(last_era["trades"] and last_era["avg_r"] > 0)
        out["variants"].append(v)
    return out


def final_text(reps: dict, title: str = "🔎 Expiry-day straddle: final check (holdout looked at once)") -> str:
    L = [title]
    for iid, rep in reps.items():
        if "error" in rep:
            L.append(f"{iid}: not run ({rep['error'][:120]})")
            continue
        L.append(f"{iid}: {rep['expiry_days']} expiry days · lot {rep['lot']} · holdout {rep['periods']['holdout'][0]} "
                 f"to {rep['periods']['holdout'][1]}")
        for v in rep["variants"]:
            h, h2, al = v["holdout"], v["holdout_2x_slippage"], v["all"]
            L.append(f"  {v['id']}: all {al.get('trades', 0)} trades {al.get('avg_r', 0):+.2f}R ₹{al.get('avg_rs', 0):,}/trade "
                     f"worst ₹{al.get('worst_rs', 0):,} · holdout {h.get('trades', 0)} trades {h.get('avg_r', 0):+.2f}R "
                     f"(2x slip {h2.get('avg_r', 0):+.2f}R) {'✅' if v['holdout_ok'] else '❌'}")
            eras = " · ".join(f"{k.split(' (')[0]}: {x.get('trades', 0)}t {x.get('avg_r', 0):+.2f}R"
                              for k, x in v["eras"].items())
            L.append(f"     {eras}")
    good = [v["id"] for r in reps.values() if "error" not in r for v in r["variants"] if v["holdout_ok"] and v["recent_ok"]]
    L.append(("Holds up on the holdout and since the rule changes: " + ", ".join(good) + ". Send this to Claude.")
             if good else "Did not hold up on the holdout and/or since the rule changes.")
    return "\n".join(L)


# ====================================================================== the straddle by market type (diagnostic only)
def _bucket_gap(g):
    return None if g is None else "flat open (< 0.3%)" if g < 0.3 else "gap 0.3-0.8%" if g <= 0.8 else "big gap (> 0.8%)"


def regimes_report(days: list, qty: int, vix: dict | None, daily: pd.DataFrame | None, events_for=None,
                   live: list | None = None) -> dict:
    """Expiry-day straddle (+50% leg stops) split by VIX, opening gap, day type and event days.
    A diagnostic to know when it struggles; NOT a filter to pick the best-looking slice."""
    import pravin_trades as TR
    vix_days = sorted(vix) if vix else []
    dly = {}
    if daily is not None and len(daily):
        d2 = daily.copy()
        d2.index = [pd.Timestamp(i).date() for i in d2.index]
        prev = d2["close"].shift(1)
        for dd, r, pc in zip(d2.index, d2.itertuples(), prev):
            dly[dd] = {"open": r.open, "high": r.high, "low": r.low, "close": r.close, "prev_close": pc}

    def describe(day):
        v = None
        if vix_days:
            before = [x for x in vix_days if x < day]
            v = vix[before[-1]]["close"] if before else None
        x = dly.get(day) or {}
        gap = abs(x["open"] / x["prev_close"] - 1) * 100 if x.get("prev_close") else None
        rng = (x.get("high", 0) - x.get("low", 0)) if x else 0
        kind = None if not x or rng <= 0 else ("trend day" if abs(x["close"] - x["open"]) / rng >= 0.6 else "range day")
        ev = None
        if events_for is not None:
            names = [e["name"] for e in events_for(day) if e.get("impact") == "high"]
            ev = "event day" if names else "no big event"
        return {"vix": TR.vix_bucket(v), "gap": _bucket_gap(gap), "kind": kind, "event": ev}

    rows = []
    for d in days:
        t = sell_pair(d, "EXPIRY-STRADDLE-LEG50", "NIFTY", "09:20", 0, "LEG50", qty)
        if t is not None:
            rows.append({"day": str(d.day), "r": t.r_net, "rs": t.net, "src": "backtest", **describe(d.day)})
    for x in live or []:
        dd = date.fromisoformat(x["day"])
        dsc = describe(dd)
        if x.get("vix"):
            dsc["vix"] = TR.vix_bucket(x["vix"])
        rows.append({"day": x["day"], "r": x["r"], "rs": x["net_rs"], "src": "live", **dsc})

    def split(key):
        g: dict = {}
        for r in rows:
            if r[key]:
                g.setdefault(r[key], []).append(r)
        return [{"group": k, "n": len(v), "avg_r": round(float(np.mean([y["r"] for y in v])), 3),
                 "win_pct": round(100 * float(np.mean([y["rs"] > 0 for y in v])), 1),
                 "avg_rs": round(float(np.mean([y["rs"] for y in v]))),
                 "live_n": sum(y["src"] == "live" for y in v)} for k, v in sorted(g.items())]
    return {"generated_at": datetime.now(IST).isoformat(timespec="seconds"), "trades": len(rows),
            "live": sum(r["src"] == "live" for r in rows),
            "splits": {"VIX the day before": split("vix"), "Opening gap": split("gap"),
                       "Day type (known only after the day)": split("kind"), "Big scheduled event": split("event")}}


def regimes_md(rep: dict) -> str:
    L = ["# Expiry straddle by market type", "",
         f"{rep['trades']} expiry days ({rep['live']} live paper). A diagnostic to know when it struggles, not a filter: "
         "picking the best slice after the fact would just be fitting luck.", ""]
    for title, rows in rep["splits"].items():
        if not rows:
            continue
        L += [f"## {title}", "", "| Group | Days | Avg R | Profitable | ₹ per lot | Live days |", "| --- | --- | --- | --- | --- | --- |"]
        L += [f"| {r['group']} | {r['n']} | {r['avg_r']:+.2f} | {r['win_pct']}% | ₹{r['avg_rs']:,} | {r['live_n']} |" for r in rows]
        L.append("")
    return "\n".join(L)


def regimes_text(rep: dict) -> str:
    L = [f"🧭 Expiry straddle by market type ({rep['trades']} days, {rep['live']} live). Diagnostic, not a filter."]
    for title, rows in rep["splits"].items():
        if rows:
            L.append(title + ": " + " · ".join(f"{r['group']} {r['n']}d {r['avg_r']:+.2f}R" for r in rows))
    return "\n".join(L)


def summary_text(reps) -> str:
    out = ["🧾 Real-premium option test finished"]
    for iid, rep in reps.items():
        if "error" in rep:
            out.append(f"{iid}: not run ({rep['error'][:140]})")
            continue
        out.append(f"{iid}: {rep['tested']} variants on {rep['sessions']} days ({rep['periods']['discovery'][0]} to "
                   f"{rep['periods']['holdout'][1]}) · {rep['through_discovery']['options']} past discovery · "
                   f"{len(rep['candidates'])} candidate(s){'' if rep['vix_filter'] else ' · VIX filter skipped (no VIX history)'}")
        best = sorted((r for r in rep["results"] if r.get("out_of_sample")),
                      key=lambda r: -(r["out_of_sample"].get("expectancy_r") or -9))[:4]
        for r in best:
            i, o = r["in_sample"], r["out_of_sample"]
            out.append(f"  {r['id']}: {i.get('trades', 0)} / {o.get('trades', 0)} trades, "
                       f"{(i.get('expectancy_r') or 0):+.2f}R / {(o.get('expectancy_r') or 0):+.2f}R ({r['status']})")
    ran = [r for r in reps.values() if "error" not in r]
    if ran and not any(r["candidates"] for r in ran):
        out.append("Nothing survived every test.")
    elif ran:
        out.append("Send this to Claude: survivors become PAPER CANDIDATE suggestions.")
    return "\n".join(out)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("step", choices=["fetch", "test", "final", "final-late", "regimes"])
    ap.add_argument("--no-telegram", action="store_true")
    a = ap.parse_args(argv)
    if a.step == "fetch":
        st = fetch()
        text = (f"📦 Option prices ready: {st['done']} expiries saved, {st['skipped']} already there, {st['failed']} failed. "
                "Next: pravin_premium.py test")
    elif a.step == "regimes":
        import pravin_edges as E
        import pravin_events as EV
        import pravin_straddle as SD
        from pravin_kite import LocalStore
        from pravin_schedule import trading_calendar
        store = LocalStore()
        cal = trading_calendar()
        days = [d for d in load_days("NIFTY") if d.day == d.expiry]
        rep = regimes_report(days, int(store.meta().get("lot_sizes", {}).get("NIFTY50") or 65), E.load_vix(store) or None,
                             store.load("NIFTY50", "day"), lambda d: EV.for_day(d, cal.is_session), SD.load()["closed"])
        OUT.mkdir(parents=True, exist_ok=True)
        (OUT / "regimes_NIFTY50.json").write_text(json.dumps(rep, indent=1, default=str))
        (OUT / "regimes_NIFTY50.md").write_text(regimes_md(rep))
        print(regimes_md(rep))
        text = regimes_text(rep)
    elif a.step in ("final", "final-late"):
        from pravin_kite import LocalStore
        lots = LocalStore().meta().get("lot_sizes", {})
        late = a.step == "final-late"
        reps = {}
        for iid in (["NIFTY50"] if late else SYMS):          # BANKNIFTY failed recently: NIFTY only for later entries
            try:
                rep = final_check(iid, int(lots.get(iid) or 1), variants=LATE if late else None)
                OUT.mkdir(parents=True, exist_ok=True)
                (OUT / f"{'final_late' if late else 'final'}_{iid}.json").write_text(json.dumps(rep, indent=1, default=str))
                reps[iid] = rep
            except (ValueError, IndexError) as e:
                reps[iid] = {"error": str(e) or "no option data"}
        text = final_text(reps, "🔎 Later-entry straddle check: 10:35 / 11:30 / 12:30 (holdout seen before for 09:20)"
                          if late else "🔎 Expiry-day straddle: final check (holdout looked at once)")
    else:
        import pravin_edges as E
        from pravin_kite import LocalStore
        store = LocalStore()
        lots = store.meta().get("lot_sizes", {})
        vix = E.load_vix(store) or None
        reps = {}
        for iid in SYMS:
            try:
                rep = run_premium(iid, int(lots.get(iid) or 1), vix)
                OUT.mkdir(parents=True, exist_ok=True)
                (OUT / f"premium_{iid}.json").write_text(json.dumps(rep, indent=1, default=lambda o: o.item() if hasattr(o, "item") else str(o)))
                md = P.to_markdown(iid, rep).replace("# Deep search:", "# Real-premium options:")
                (OUT / f"premium_{iid}.md").write_text(md)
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
                nt.notify(text, loud=False, key=f"premium-{a.step}-{datetime.now(IST):%Y%m%d%H%M}", force=True)
        except Exception as e:
            print("telegram:", e)


if __name__ == "__main__":
    main()
