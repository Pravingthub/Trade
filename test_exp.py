from datetime import date, timedelta

import numpy as np
import pandas as pd

import pravin_exp as X
import pravin_premium as PR
from pravin_quant import IST
from test_lab import _six_years


def test_regime_features_use_only_the_past():
    days = pd.date_range("2024-01-01", periods=80, freq="B")
    vix = pd.DataFrame({"close": np.r_[np.full(79, 12.0), 30.0]}, index=days.tz_localize(IST))
    daily = pd.DataFrame({"open": 1.0, "high": 1.0, "low": 1.0, "close": np.arange(80, dtype=float) + 100},
                         index=days.tz_localize(IST))

    class C:
        def __init__(self, d):
            self.day, self.prev = d, {"close": 100.0}
            self.bars = pd.DataFrame({"open": [101.0]})
            self.width_pct_rank = 40.0
    last = days[-1].date()
    reg = X.regime_values([C(last)], daily, vix)[last]
    assert reg["vix"] == 0.0                                  # the 30 on the session itself is NOT used
    assert reg["efficiency"] == 1.0 and abs(reg["gap"] - 0.01) < 1e-9 and reg["cpr_width"] == 40.0


def test_tertiles_and_buckets():
    th = X.tertiles(list(range(90)))
    assert X.bucket(5, th) == "low" and X.bucket(45, th) == "mid" and X.bucket(85, th) == "high"
    assert X.bucket(None, th) is None and X.tertiles([1.0] * 10) is None


def test_experiment1_on_a_random_market_passes_nothing():
    d, i = _six_years()
    rep = X.experiment1(d, i, 65, None, log=lambda m: None)
    assert rep["tests"] == 60 and len(rep["cells"]) == 60 and rep["passed"] == []
    assert "| Signal | Regime |" in X.exp1_markdown("NIFTY50", rep)


class FakeDay:
    def __init__(self, d, price, move, wing=5.0):
        self.day, self.expiry = d, d
        self.s_c = np.r_[np.full(6, 20000.0), np.linspace(20000, 20000 + move, 369)].astype(float)
        end = max(move, 1.0)
        ce = np.r_[np.full(6, price / 2), np.linspace(price / 2, end, 369)]
        pe = np.r_[np.full(6, price / 2), np.linspace(price / 2, 1.0, 369)]
        w = np.full(375, wing)
        self.legs = {(20000.0, "CE"): ce, (20000.0, "PE"): pe, (20200.0, "CE"): w, (19800.0, "PE"): w}

    def leg(self, k, t, at):
        c = self.legs.get((float(k), t))
        return None if c is None else {"o": c, "c": c, "h": c, "l": c, "traded": np.ones(375, bool)}


def test_experiment3_finds_a_planted_cheap_straddle(monkeypatch):
    days, d, n = [], date(2023, 9, 4), 0
    while d <= date(2025, 12, 31):
        if d.weekday() < 5:
            cheap = n % 5 == 0
            days.append(FakeDay(d, 40.0 if cheap else 100.0, 200.0 if cheap else 60.0))
            n += 1
        d += timedelta(days=1)
    monkeypatch.setattr(PR, "load_days", lambda sym, data_dir=None: days)
    rep = X.experiment3("NIFTY50", 65, lambda x: x.weekday() < 5, log=lambda m: None)
    assert rep["tests"] == 25
    assert any(p.startswith("long cheap dte all") for p in rep["passed"])
    assert "| Structure | When |" in X.exp3_markdown("NIFTY50", rep)
    assert "Verdict" in X.summary({"Exp 3 NIFTY50": rep})
