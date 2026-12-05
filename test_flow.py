import csv
import gzip
import io
import math
import zipfile
from datetime import date, timedelta

import numpy as np
import pandas as pd

import pravin_edges as E
import pravin_flow as F
import pravin_history as H
from pravin_quant import IST

# ---------------------------------------------------------------- the downloader
OLD = ("INSTRUMENT,SYMBOL,EXPIRY_DT,STRIKE_PR,OPTION_TYP,OPEN,HIGH,LOW,CLOSE,SETTLE_PR,CONTRACTS,VAL_INLAKH,OPEN_INT,CHG_IN_OI,TIMESTAMP\n"
       "FUTIDX,NIFTY,26-Dec-2023,0,XX,1,1,1,21500,21500,1,1,1000000,50000,20-DEC-2023\n"
       "FUTIDX,NIFTY,25-Jan-2024,0,XX,1,1,1,21600,21600,1,1,200000,1000,20-DEC-2023\n"
       "OPTIDX,NIFTY,21-Dec-2023,21600,CE,1,1,1,40,41,1,1,900,100,20-DEC-2023\n"
       "OPTIDX,NIFTY,21-Dec-2023,21400,PE,1,1,1,35,36,1,1,1200,300,20-DEC-2023\n"
       "OPTIDX,NIFTY,21-Dec-2023,21800,CE,1,1,1,8,8,1,1,1500,-50,20-DEC-2023\n"
       "OPTSTK,RELIANCE,28-Dec-2023,2500,CE,1,1,1,5,5,1,1,10,1,20-DEC-2023\n")
NEW = ("TradDt,BizDt,Sgmt,Src,FinInstrmTp,FinInstrmId,ISIN,TckrSymb,SctySrs,XpryDt,FininstrmActlXpryDt,StrkPric,OptnTp,"
       "FinInstrmNm,OpnPric,HghPric,LwPric,ClsPric,LastPric,PrvsClsgPric,UndrlygPric,SttlmPric,OpnIntrst,ChngInOpnIntrst\n"
       "2026-12-03,2026-12-03,FO,NSE,IDF,1,,NIFTY,,2026-12-29,2026-12-29,,,x,1,1,1,25700,1,1,25650,25700,900000,-20000\n"
       "2026-12-03,2026-12-03,FO,NSE,IDO,2,,NIFTY,,2026-12-08,2026-12-08,26000,CE,x,1,1,1,30,1,1,25650,30,5000,800\n"
       "2026-12-03,2026-12-03,FO,NSE,IDO,3,,NIFTY,,2026-12-08,2026-12-08,25000,PE,x,1,1,1,25,1,1,25650,25,7000,1500\n"
       "2026-12-03,2026-12-03,FO,NSE,IDO,4,,BANKNIFTY,,2026-12-30,2026-12-30,64000,PE,x,1,1,1,300,1,1,63000,300,100,5\n"
       "2026-12-03,2026-12-03,FO,NSE,STO,5,,RELIANCE,,2026-12-30,2026-12-30,1500,CE,x,1,1,1,9,1,1,1490,9,10,1\n")


def test_both_bhavcopy_formats_parse_the_same_way():
    old = H.parse_bhav(OLD)
    assert {r["symbol"] for r in old} == {"NIFTY"} and len(old) == 5
    a = H.aggregate(old, "NIFTY", date(2023, 12, 20))
    assert a["fut_close"] == 21500 and a["fut_oi"] == 1_000_000 and a["call_wall"] == 21800 and a["put_wall"] == 21400
    assert a["near_pcr"] == round(1200 / 2400, 4) and a["near_pe_chg_oi"] == 300
    new = H.parse_bhav(NEW)
    a = H.aggregate(new, "NIFTY", date(2026, 12, 3))
    assert a["fut_close"] == 25700 and a["fut_chg_oi"] == -20000 and a["call_wall"] == 26000 and a["near_pcr"] == 1.4
    assert len(H.option_rows(new, date(2026, 12, 3), 25700)) == 2


def _zip(text):
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        z.writestr("x.csv", text)
    return b.getvalue()


def test_download_is_resumable_and_skips_holidays(tmp_path):
    import urllib.error
    calls = []
    part = ("NSE,,\nClient Type,Future Index Long,Future Index Short,Option Index Call Long,Option Index Put Long,"
            "Option Index Call Short,Option Index Put Short\nFII,60000,40000,1,2,3,4\nDII,1,2,3,4,5,6\nPro,1,2,3,4,5,6\nClient,1,2,3,4,5,6\n")

    def getter(url):
        calls.append(url)
        if "20231221" in url or "21DEC2023" in url or "21122023" in url:
            raise urllib.error.HTTPError(url, 404, "nf", None, None)
        return part.encode() if "participant" in url else _zip(OLD)
    days = [date(2023, 12, 20), date(2023, 12, 21)]
    st = H.collect(days, getter, tmp_path, pause=0)
    assert st["bhav"] == 1 and st["participants"] == 1 and st["missing"] >= 2
    n = len(calls)
    H.collect(days[:1], getter, tmp_path, pause=0)
    assert len(calls) == n                                       # already saved: not downloaded again
    with gzip.open(tmp_path / "nifty_options_eod.csv.gz", "rt") as fh:
        assert len(list(csv.DictReader(fh))) == 3


# ---------------------------------------------------------------- the tests of the edges
def _market(n=700, planted=False, seed=5, premium=1.0):
    """Index candles + NSE files. planted: FII long % really predicts the next session."""
    rng = np.random.default_rng(seed)
    days, d = [], date(2022, 1, 3)
    while len(days) < n:
        if d.weekday() < 5:
            days.append(d)
        d += timedelta(days=1)
    px, rows, nse, part = 18000.0, [], [], []
    fii = 50 + rng.normal(0, 12, n)
    for k, day in enumerate(days):
        drift = (0.004 if fii[k - 1] >= 60 else -0.004 if fii[k - 1] <= 40 else 0.0) if planted and k else 0.0
        o = px * (1 + rng.normal(0, 0.002))
        c = o * (1 + drift + rng.normal(0, 0.008))
        h, lo = max(o, c) * 1.002, min(o, c) * 0.998
        rows.append((pd.Timestamp(day, tz=IST), o, h, lo, c))
        nse.append({"date": day.isoformat(), "fut_close": c * 1.001, "fut_oi": 1e6, "fut_chg_oi": rng.normal(0, 1e4),
                    "near_pcr": 1 + rng.normal(0, 0.2), "call_wall": round(c * 1.02, -2), "put_wall": round(c * 0.98, -2),
                    "near_ce_oi": 1e6, "near_pe_oi": 1e6, "near_ce_chg_oi": rng.normal(0, 1e4), "near_pe_chg_oi": rng.normal(0, 1e4),
                    "pcr": 1.0})
        L = max(1.0, min(99.0, fii[k]))
        part.append({"date": day.isoformat(), "FII_fut_idx_long": L * 1000, "FII_fut_idx_short": (100 - L) * 1000})
        px = c
    daily = pd.DataFrame([r[1:] for r in rows], columns=["open", "high", "low", "close"],
                         index=pd.DatetimeIndex([r[0] for r in rows]))
    return days, daily, nse, part


def _write(tmp, nse, part, sym="NIFTY"):
    tmp.mkdir(parents=True, exist_ok=True)
    for name, rows in ((f"daily_{sym}.csv", nse), ("participants.csv", part)):
        with (tmp / name).open("w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=list(rows[0]))
            w.writeheader()
            w.writerows(rows)


def test_a_planted_positioning_edge_is_found(tmp_path):
    days, daily, nse, part = _market(planted=True)
    _write(tmp_path, nse, part, "BANKNIFTY")
    rep = F.run_flow("BANKNIFTY", daily, 30, nse_dir=tmp_path, log=lambda m: None)
    assert any(c.startswith("FII-FOLLOW") for c in rep["candidates"]), [(r["id"], r["reason"]) for r in rep["results"][:6]]
    assert not any(c.startswith("FII-FADE") for c in rep["candidates"])


def test_random_positioning_finds_nothing(tmp_path):
    days, daily, nse, part = _market(planted=False, seed=9)
    _write(tmp_path, nse, part, "BANKNIFTY")
    rep = F.run_flow("BANKNIFTY", daily, 30, nse_dir=tmp_path, log=lambda m: None)
    assert rep["candidates"] == [] and rep["errors"] == []


def _options(days, daily, tmp, premium):
    """NIFTY weekly options priced by Black-Scholes at `premium` x the volatility that really follows."""
    closes = daily["close"].to_numpy()
    rv = 0.008 * math.sqrt(252)
    exps = [d for d in days if d.weekday() == 3]
    rows = []
    for k, d in enumerate(days):
        nxt = [e for e in exps if e >= d][:2]
        S = closes[k]
        for e in nxt:
            T = max((days.index(e) - k) if e in days else 1, 0.2) / 252
            for strike in np.arange(round(S * 0.93, -2), S * 1.07, 50):
                for t in ("CE", "PE"):
                    rows.append({"date": d.isoformat(), "expiry": e.isoformat(), "strike": float(strike), "type": t,
                                 "close": round(max(0.05, E.bs(S, strike, T, rv * premium, t)), 2), "settle": "", "oi": 1})
    with gzip.open(tmp / "nifty_options_eod.csv.gz", "wt", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=H.OPT_COLS)
        w.writeheader()
        w.writerows(rows)


def test_real_price_condor_needs_a_real_premium(tmp_path):
    days, daily, nse, part = _market(n=820, seed=3)
    for prem, expect in ((1.0, False), (2.2, True)):
        d = tmp_path / str(prem)
        _write(d, nse, part, "NIFTY")
        _options(days, daily, d, prem)
        rep = F.run_flow("NIFTY50", daily, 65, nse_dir=d, log=lambda m: None)
        assert rep["real_option_prices"]
        got = any(c.startswith("CONDOR-REAL") for c in rep["candidates"])
        assert got is expect, [(r["id"], r["reason"]) for r in rep["results"] if r["id"].startswith("CONDOR")]


def test_signals_use_only_that_evenings_data():
    r = {"fii_long_pct": 66.0, "near_pcr": 1.35, "fut_ret": 0.01, "fut_chg_oi": 5.0, "near_pe_chg_oi": 50.0,
         "near_ce_chg_oi": 10.0, "near_ce_oi": 500.0, "near_pe_oi": 500.0, "close": 100.0, "call_wall": 100.4, "put_wall": 90}
    assert F.signal({"kind": "fii", "x": 65}, r) == 1 and F.signal({"kind": "fii", "x": 65, "fade": True}, r) == -1
    assert F.signal({"kind": "pcr", "hi": 1.3, "lo": 0.7}, r) == 1 and F.signal({"kind": "buildup"}, r) == 1
    assert F.signal({"kind": "writing", "min": 0.03}, r) == 1 and F.signal({"kind": "walls"}, r) == -1
