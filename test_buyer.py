from datetime import date, timedelta

import numpy as np
import pandas as pd

import pravin_buyer as BY
import pravin_premium as PR

PREV = {"high": 20100.0, "low": 19900.0, "close": 20000.0}      # pivot 20,000 · R1 20,100 · S1 19,900 · R2 20,200


def _day(d, spot, legs):
    sp = pd.DataFrame({"m": np.arange(375), "high": spot + 2, "low": spot - 2, "close": spot})
    rows = [{"day": d.isoformat(), "m": m, "strike": float(k), "type": t, "o": v, "h": v * 1.01, "l": v * 0.99, "c": v}
            for (k, t), c in legs.items() for m, v in enumerate(c)]
    return PR.Day(d, d + timedelta(days=2), sp, pd.DataFrame(rows))


def _rejection_spot():
    """Up to R1 by 10:35 (minute 80), a red candle closing back below it, then a slide."""
    s = np.concatenate([np.linspace(20000, 20099, 80), np.linspace(20098, 20080, 5), np.linspace(20080, 19950, 290)])
    return s


def test_levels_are_floor_pivots():
    lv = BY.levels(PREV)
    assert lv["R1"] == 20100 and lv["S1"] == 19900 and lv["R2"] == 20200 and lv["S2"] == 19800 and lv["PDH"] == 20100


def test_rejection_at_r1_signals_a_put_and_the_bought_put_hits_its_target():
    pe = np.concatenate([np.full(85, 80.0), np.linspace(80, 160, 60), np.full(230, 160.0)])
    d = _day(date(2024, 3, 5), _rejection_spot(), {(20100, "PE"): pe, (20100, "CE"): np.full(375, 60.0),
                                                 (20150, "PE"): pe * 1.4})
    sig = BY.signal(d, PREV, "REJ-R1S1", "EARLY")
    assert sig is not None and sig[1] == -1 and sig[0] == 84                # the 10:35-10:39 candle
    assert BY.signal(d, PREV, "REJ-R2S2", "ALL") is None                    # R2 never reached
    t = BY.buy(d, "B", "NIFTY", sig[0], sig[1], "ATM", "SWING", 65)
    assert t.direction == 1 and t.exit_reason == "target" and t.r_net > 1.5
    itm = BY.buy(d, "B", "NIFTY", sig[0], sig[1], "ITM1", "DAY", 65)
    assert itm is not None and itm.entry > t.entry                           # the in-the-money put costs more


def test_time_stop_and_premium_stop():
    flat = np.full(375, 80.0)
    d = _day(date(2024, 3, 5), _rejection_spot(), {(20100, "PE"): flat})
    t = BY.buy(d, "B", "NIFTY", 84, -1, "ATM", "QUICK", 65)
    assert t.exit_reason == "time" and t.net < 0                            # paid the spread and charges for nothing
    dying = np.concatenate([np.full(86, 80.0), np.linspace(80, 30, 289)])
    t2 = BY.buy(_day(date(2024, 3, 5), _rejection_spot(), {(20100, "PE"): dying}), "B", "NIFTY", 84, -1, "ATM", "DAY", 65)
    assert t2.exit_reason == "stop" and -1.4 < t2.r_net < -0.9


def test_run_break_needs_the_run_first():
    s = np.concatenate([np.linspace(20000, 20200, 15), np.linspace(20200, 19980, 105), np.full(255, 19975.0)])
    d = _day(date(2024, 3, 5), s, {(20000, "PE"): np.full(375, 80.0)})
    sig = BY.signal(d, PREV, "RUN-70", "ALL")
    assert sig is not None and sig[1] == -1                                  # 1% off the high, then below the opening range
    flat = _day(date(2024, 3, 5), np.concatenate([np.full(40, 20000.0), np.full(335, 19990.0)]), {(20000, "PE"): np.full(375, 80.0)})
    assert BY.signal(flat, PREV, "RUN-40", "ALL") is None


def test_144_unique_rules_and_a_planted_edge_is_found(monkeypatch):
    R = BY.rules()
    assert len(R) == 144 and len({r["id"] for r in R}) == 144
    days, d = [], date(2022, 1, 3)
    rng = np.random.default_rng(3)
    while len(days) < 300:
        if d.weekday() < 5:
            slide = np.linspace(80, 150 if len(days) % 4 else 60, 290) * (1 + rng.normal(0, 0.01, 290))
            pe = np.concatenate([np.full(85, 80.0), slide])
            days.append(_day(d, _rejection_spot(), {(20100, "PE"): pe, (20200, "PE"): pe * 1.4,
                                                    (20100, "CE"): np.full(375, 60.0)}))
        d += timedelta(days=1)
    monkeypatch.setattr(PR, "load_days", lambda sym, data_dir=None: days)
    daily = pd.DataFrame([PREV] * 1, index=[date(2021, 12, 31)])
    rep = BY.run_buyer("NIFTY50", 65, None, daily, log=lambda m: None)
    assert rep["sessions"] == 300 and any(c.startswith("BUY-REJ-R1S1") for c in rep["candidates"])
    assert not any(c.startswith("BUY-RUN") for c in rep["candidates"])
    assert "Option BUYER test" in BY.summary_text({"NIFTY50": rep})
