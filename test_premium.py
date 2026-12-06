from datetime import date, datetime, time, timedelta

import numpy as np
import pandas as pd

import pravin_premium as PR
from pravin_quant import IST


def _spot_df(path_vals):
    return pd.DataFrame({"m": np.arange(len(path_vals)), "high": path_vals + 2, "low": path_vals - 2, "close": path_vals})


def _opts(day, legs):
    """legs: {(strike, type): close array of 375}"""
    rows = []
    for (k, t), c in legs.items():
        for m, v in enumerate(c):
            rows.append({"day": day.isoformat(), "m": m, "strike": float(k), "type": t, "o": v, "h": v * 1.01, "l": v * 0.99, "c": v})
    return pd.DataFrame(rows)


def _flat_day(d, ce_path=None, pe_path=None, spot=None, expiry=None):
    spot = np.full(375, 20000.0) if spot is None else spot
    decay = np.linspace(100, 40, 375)
    legs = {(20000, "CE"): decay if ce_path is None else ce_path, (20000, "PE"): decay if pe_path is None else pe_path,
            (20100, "CE"): decay * 0.5, (19900, "PE"): decay * 0.5}
    return PR.Day(d, expiry or d + timedelta(days=2), _spot_df(spot), _opts(d, legs))


def test_extract_keeps_strikes_near_the_money_and_minute_numbers():
    d = date(2023, 12, 19)
    ts = [datetime.combine(d, time(9, 15), tzinfo=IST) + timedelta(minutes=m) for m in (0, 5)]
    rows = [{"timestamp": t.isoformat(), "open": 50, "high": 51, "low": 49, "close": 50, "volume": 1, "open_interest": 1,
             "trading_day": d.isoformat(), "symbol": "NIFTY", "strike": k, "option_type": "CE", "expiry": "2023-12-21"}
            for t in ts for k in (20000, 20300, 21000)]
    spot = pd.Series([20010.0, 20012.0], index=pd.DatetimeIndex(ts))
    out = PR.extract_expiry(pd.DataFrame(rows), spot, "NIFTY")
    assert sorted(out["strike"].unique()) == [20000.0, 20300.0] and sorted(out["m"].unique()) == [0, 5]
    assert out["expiry"].iloc[0] == "2023-12-21"


def test_selling_a_decaying_straddle_makes_money_and_a_spike_stops_the_leg():
    d = date(2023, 12, 19)
    t = PR.sell_pair(_flat_day(d), "S", "NIFTY", "09:20", 0, "LEG50", 50)
    assert t.direction == -1 and t.net > 0 and t.exit_reason == "time" and t.r_net > 0
    spike = np.linspace(100, 40, 375).copy()
    spike[100:] = 200.0                                                    # call doubles at 10:55
    t2 = PR.sell_pair(_flat_day(d, ce_path=spike), "S", "NIFTY", "09:20", 0, "LEG50", 50)
    assert t2.exit_reason == "stop" and t2.net < t.net
    t3 = PR.sell_pair(_flat_day(d, ce_path=spike), "S", "NIFTY", "09:20", 0, "COMB30", 50)
    assert t3.exit_reason == "stop"


def test_buying_a_breakout_uses_the_premium_and_hits_its_target():
    d = date(2023, 12, 19)
    spot = np.concatenate([np.full(40, 20000.0), np.linspace(20000, 20300, 335)])
    ce = np.concatenate([np.full(40, 100.0), np.linspace(100, 260, 335)])
    t = PR.buy_breakout(_flat_day(d, ce_path=ce, spot=spot), "B", "NIFTY", 30, "T60", 50)
    assert t is not None and t.direction == 1 and t.exit_reason == "target" and t.r_net > 1.5


def test_calm_days_compare_vix_with_its_own_recent_median():
    ds = [date(2024, 1, 1) + timedelta(days=i) for i in range(30)]
    vix = {d: {"close": 15.0} for d in ds}
    vix[ds[24]] = {"close": 10.0}
    assert ds[25] in PR.calm_days(vix) and ds[26] not in PR.calm_days(vix)


def test_rules_have_unique_ids():
    R = PR.rules()
    assert len(R) == 60 and len({r["id"] for r in R}) == 60


def test_a_planted_selling_edge_is_found(monkeypatch):
    days, d = [], date(2022, 1, 3)
    rng = np.random.default_rng(1)
    while len(days) < 300:
        if d.weekday() < 5:
            noise = 1 + rng.normal(0, 0.02, 375).cumsum() * 0.05
            decay = np.linspace(100, 45, 375) * noise
            ce = decay.copy()
            if len(days) % 5 == 0:
                ce[60:] = 260.0                                           # one day in five the call explodes
            days.append(_flat_day(d, ce_path=ce, pe_path=decay))
        d += timedelta(days=1)
    monkeypatch.setattr(PR, "load_days", lambda sym, data_dir=None: days)
    rep = PR.run_premium("NIFTY50", 50, None, log=lambda m: None)
    assert rep["sessions"] == 300 and not rep["vix_filter"]
    assert any(c.startswith("SELL-STRADDLE-0920") for c in rep["candidates"])
    assert not any(c.startswith("BUY") for c in rep["candidates"])
    assert "Real-premium option test finished" in PR.summary_text({"NIFTY50": rep})


def _fly_day(d, ce_path=None, expiry=None):
    decay = np.linspace(100, 40, 375)
    legs = {(20000, "CE"): decay if ce_path is None else ce_path, (20000, "PE"): decay,
            (20200, "CE"): np.linspace(20, 2, 375), (19800, "PE"): np.linspace(20, 2, 375)}
    return PR.Day(d, expiry or d, _spot_df(np.full(375, 20000.0)), _opts(d, legs))


def test_the_iron_fly_costs_a_little_on_quiet_days_and_saves_on_a_spike():
    d = date(2025, 10, 7)
    naked = PR.sell_pair(_fly_day(d), "N", "NIFTY", "09:20", 0, "LEG50", 65)
    fly = PR.sell_pair(_fly_day(d), "F", "NIFTY", "09:20", 0, "LEG50", 65, wings=4)
    assert 0 < fly.net < naked.net and fly.risk_points == naked.risk_points
    assert PR.sell_pair(_flat_day(d), "F", "NIFTY", "09:20", 0, "LEG50", 65, wings=4) is None   # no wing prices: skipped


def test_final_check_reports_years_eras_and_the_holdout(monkeypatch):
    days, d = [], date(2023, 1, 3)
    while d < date(2026, 7, 1):
        if d.weekday() == 1:                                              # one expiry a week
            days.append(_fly_day(d))
            days.append(_fly_day(d + timedelta(days=1), expiry=d + timedelta(days=8)))   # a non-expiry day
        d += timedelta(days=1)
    monkeypatch.setattr(PR, "load_days", lambda sym, data_dir=None: days)
    rep = PR.final_check("NIFTY50", 65)
    assert rep["expiry_days"] == len(days) // 2 and len(rep["variants"]) == 4
    v = rep["variants"][0]
    assert v["holdout"]["trades"] > 10 and v["holdout_ok"] and v["recent_ok"]
    assert set(v["years"]) >= {"2023", "2024", "2025", "2026"} and len(v["eras"]) == 3
    txt = PR.final_text({"NIFTY50": rep})
    assert txt.startswith("🔎 Expiry-day straddle") and "Holds up" in txt


def test_market_type_report_splits_the_straddle(monkeypatch):
    days = [_flat_day(date(2024, 1, 2) + timedelta(days=7 * k), expiry=date(2024, 1, 2) + timedelta(days=7 * k)) for k in range(10)]
    idx = pd.to_datetime([d.day for d in days])
    daily = pd.DataFrame({"open": [100.0, 101, 99, 100, 102, 100, 100, 98, 100, 100], "high": 103.0, "low": 97.0,
                          "close": [101.0, 100, 100, 102, 100, 100, 99, 100, 100, 101]}, index=idx)
    vix = {d.day - timedelta(days=1): {"close": 11.0 if k % 2 else 20.0} for k, d in enumerate(days)}
    ev = lambda d: [{"name": "RBI", "impact": "high"}] if d == days[3].day else []
    rep = PR.regimes_report(days, 65, vix, daily, ev, live=[{"day": "2024-03-12", "r": 0.4, "net_rs": 600, "vix": 12.0}])
    assert rep["trades"] == 11 and rep["live"] == 1
    sp = rep["splits"]
    assert {r["group"] for r in sp["VIX the day before"]} >= {"calm (VIX < 13)", "nervous (VIX > 18)"}
    assert sum(r["n"] for r in sp["Big scheduled event"]) == 11
    assert "| Group | Days |" in PR.regimes_md(rep) and PR.regimes_text(rep).startswith("🧭")
