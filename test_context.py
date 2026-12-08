from datetime import date, timedelta

import numpy as np

import pravin_context as CX
import pravin_premium as PR
from test_buyer import PREV, _day, _rejection_spot


def _vix(day, rising: bool):
    m = np.arange(4, 375, 5)
    c = np.where(m >= 14, 14.0 + (0.8 if rising else -0.8) * (m > 30), 14.0)
    return (m, c, 14.0)


def test_context_reads_each_filter_for_a_put():
    d = _day(date(2024, 3, 5), _rejection_spot(), {(20100, "PE"): np.full(375, 80.0)})
    other = (np.arange(4, 375, 5), np.full(75, 49000.0), 49500.0)          # other index below its open
    oi = {"10:35": {"ce0": 1000.0, "pe0": 1000.0, "ce": 1300.0, "pe": 1050.0}}   # calls written more: bearish
    c = CX.context(d, 84, -1, _vix(d.day, True), other, oi)
    assert c == {"VIX": True, "OTHER": True, "OI": True, "TREND": False}            # still above its open: no trend yet
    c2 = CX.context(d, 84, 1, _vix(d.day, True), other, oi)                  # the same facts argue against a call
    assert c2 == {"VIX": False, "OTHER": False, "OI": False, "TREND": True}
    assert "OI" not in CX.context(d, 84, -1, None, None, None) and "VIX" not in CX.context(d, 84, -1, None, None, None)


def test_trail_rides_the_move_and_fail_gets_out_early():
    s = _rejection_spot()
    pe = np.concatenate([np.full(85, 80.0), np.linspace(80, 200, 200), np.full(90, 200.0)])
    d = _day(date(2024, 3, 5), s, {(20100, "PE"): pe})
    trail = CX.buy_managed(d, "T", "NIFTY", 84, -1, "TRAIL", 65)
    quick = CX.buy_managed(d, "Q", "NIFTY", 84, -1, "QUICK", 65)
    assert trail.exit > quick.exit                                          # rode the slide past the +40% target
    up = np.concatenate([s[:85], np.linspace(20080, 20150, 290)])            # the index goes the wrong way
    d2 = _day(date(2024, 3, 5), up, {(20100, "PE"): np.concatenate([np.full(85, 80.0), np.linspace(80, 60, 290)])})
    f = CX.buy_managed(d2, "F", "NIFTY", 84, -1, "FAIL", 65)
    assert f.exit_reason == "failed" and f.exit > 60 * 0.95                 # out after one candle, small loss


def test_break_even_stop_after_plus_20():
    pe = np.concatenate([np.full(86, 80.0), np.linspace(80, 100, 20), np.linspace(100, 50, 269)])
    d = _day(date(2024, 3, 5), _rejection_spot(), {(20100, "PE"): pe})
    t = CX.buy_managed(d, "B", "NIFTY", 84, -1, "BE", 65)
    assert t.exit_reason == "breakeven" and abs(t.r_gross) < 0.1


def test_360_rules_and_a_filter_that_matters_is_found(monkeypatch):
    R = CX.rules()
    assert len(R) == 360 and len({r["id"] for r in R}) == 360
    days, vix, d = [], {}, date(2022, 1, 3)
    rng = np.random.default_rng(5)
    while len(days) < 300:
        if d.weekday() < 5:
            rising = len(days) % 2 == 0
            end = 110 if rising and len(days) % 10 != 0 else 50             # the put mostly pays only when fear rises
            pe = np.concatenate([np.full(85, 80.0), np.linspace(80, end, 290) * (1 + rng.normal(0, 0.01, 290))])
            days.append(_day(d, _rejection_spot(), {(20100, "PE"): pe, (20100, "CE"): np.full(375, 60.0)}))
            vix[d] = _vix(d, rising)
        d += timedelta(days=1)
    monkeypatch.setattr(PR, "load_days", lambda sym, data_dir=None: days)
    import pandas as pd
    rep = CX.run_context("NIFTY50", 65, pd.DataFrame([PREV], index=[date(2021, 12, 31)]), (vix, {}, {}),
                         log=lambda m: None)
    assert any("-VIX-" in c and c.startswith("CTX-REJ-R1S1") for c in rep["candidates"])
    assert not any("-NONE-" in c for c in rep["candidates"])                 # every signal, unfiltered: not good enough
    assert not any("OTHER" in c or "-OI-" in c for c in rep["candidates"])   # no data for those: never taken
    assert "Context + exits test" in CX.summary_text({"NIFTY50": rep})
