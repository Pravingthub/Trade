from datetime import date

import numpy as np
import pandas as pd

import pravin_ind as I


def test_ema_rsi_and_atr_basics():
    x = np.arange(1, 101, dtype=float)
    assert abs(I.ema(x, 9)[-1] - 96.0) < 0.5
    assert I.rsi(x)[-1] == 100.0 and I.rsi(x[::-1])[-1] < 1
    h, lo, c = x + 1, x - 1, x
    assert abs(I.atr(h, lo, c)[-1] - 2.0) < 1e-9


def test_supertrend_and_adx_follow_the_trend():
    up = np.r_[np.linspace(100, 200, 120), np.linspace(200, 120, 120)]
    line, d = I.supertrend(up + 1, up - 1, up)
    assert d[110] == 1 and d[-1] == -1 and line[-1] > up[-1]
    a, p, n = I.adx(up + 1, up - 1, up)
    assert a[110] > 20 and p[110] > n[110] and n[-1] > p[-1]


def test_compute_and_agreement():
    c = np.r_[np.linspace(100, 150, 80)]
    df = pd.DataFrame({"open": c - 0.2, "high": c + 0.5, "low": c - 0.5, "close": c})
    f = I.compute(df)
    ok, n, notes = I.agreement(f.iloc[-1], 1, vwap=120.0)
    assert n >= 6 and ok >= 5 and any("VWAP" in x for x in notes)
    ok2, _, _ = I.agreement(f.iloc[-1], -1, vwap=120.0)
    assert ok2 <= 2


def test_levels_camarilla_cpr_relationships():
    cam = I.camarilla(110, 90, 100)
    assert cam["Cam H3"] == 100 + 20 * 1.1 / 4 and cam["Cam L4"] == 100 - 20 * 1.1 / 2
    fl = I.floor_levels(110, 90, 100)
    assert fl["R3"] == 110 + 2 * (fl["Pivot"] - 90)
    assert I.two_day_relationship((105, 106, 107), (100, 101, 102))[0] == "higher value"
    assert I.two_day_relationship((101, 101.5, 101.8), (100, 101, 102))[0] == "inside value"
    assert I.two_day_relationship((99, 101, 103), (100, 101, 102))[0] == "outside value"


def test_period_levels_virgin_cpr_and_day_patterns():
    days = pd.bdate_range("2026-10-01", "2026-12-08")
    n = len(days)
    base = np.linspace(25000, 26000, n)
    daily = pd.DataFrame({"open": base, "high": base + 100, "low": base - 100, "close": base + 20},
                         index=[d.date() for d in days])
    daily.iloc[-1, daily.columns.get_loc("high")] = daily["high"].iloc[-2] - 10     # an inside day
    daily.iloc[-1, daily.columns.get_loc("low")] = daily["low"].iloc[-2] + 10
    lv = I.all_levels(daily, date(2026, 12, 9), "NIFTY50", ref_price=25990)
    for k in ("Cam H3", "R3", "Weekly CPR top", "Monthly pivot", "Prev month high", "Round 26,000"):
        assert k in lv
    assert any(x.startswith("Inside day") for x in I.day_pattern(daily, date(2026, 12, 9)))
    assert isinstance(I.virgin_cprs(daily, date(2026, 12, 9)), list)


def test_morning_lines_and_card_line():
    from datetime import date as D

    import numpy as np
    import pandas as pd
    days = pd.bdate_range("2026-10-01", "2026-12-08")
    rng = np.random.default_rng(1)
    c = 25000 + rng.normal(0, 80, len(days)).cumsum()
    daily = pd.DataFrame({"open": c, "high": c + 60, "low": c - 60, "close": c + 10},
                         index=pd.Index([x.date() for x in days]))
    L = I.morning_lines(daily, D(2026, 12, 9), "NIFTY50")
    assert L[0].startswith("Two-day CPR:") and "Camarilla H3" in L[1] and "Weekly CPR" in L[2]
    row = {"ema9": 2, "ema21": 1, "st_dir": 1, "macd_hist": 0.5, "rsi": 60, "adx": 25, "pdi": 30, "ndi": 10,
           "ha_green": True, "close": 100.0}
    t, info = I.card_line(row, 1, fut_price=101, fut_vwap=100)
    assert t == "Indicators: 7/7 agree · all agree" and info["agree"] == 7 and info["vwap_ok"] is True
    t, info = I.card_line(row, -1)
    assert t.startswith("Indicators: 0/6 agree · against:") and "Supertrend up" in t
    assert I.card_line(None, 1) == ("", {})
