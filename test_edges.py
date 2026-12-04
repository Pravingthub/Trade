import math
from datetime import date

import numpy as np

import pravin_backtest as B
import pravin_edges as E
from test_deep import planted_market


def _vix_from(d, scale):
    """A VIX series equal to `scale` x the realised volatility of the last 20 days (in %)."""
    c = d["close"].to_numpy()
    r = np.diff(np.log(c), prepend=np.log(c[0]))
    out = {}
    for k, ts in enumerate(d.index):
        rv = np.std(r[max(1, k - 20):k + 1]) * math.sqrt(252) * 100 if k > 5 else 12.0
        out[ts.date()] = {"open": rv * scale, "close": rv * scale}
    return out


def test_black_scholes_put_call_parity():
    S, K, T, s = 25_000, 25_100, 7 / 365, 0.14
    lhs = E.bs(S, K, T, s, "CE") - E.bs(S, K, T, s, "PE")
    assert abs(lhs - (S - K * math.exp(-E.R_RATE * T))) < 1e-6


def test_nifty_expiry_days_follow_the_rule_changes():
    days = [d.date() for d in __import__("pandas").bdate_range("2025-08-18", "2025-09-12")]
    days.remove(date(2025, 8, 28))                     # pretend Thursday 28 Aug is a holiday
    ex = E.nifty_expiries(days)
    assert date(2025, 8, 21) in ex and date(2025, 8, 27) in ex       # Thursday; holiday moves it to Wednesday
    assert date(2025, 9, 2) in ex and date(2025, 9, 9) in ex         # Tuesdays from September 2025


def test_no_edge_in_a_fair_random_market():
    """Random walk and options priced at their true volatility: nothing should pass."""
    d, i = planted_market(edge=False, seed=11)
    rep = E.run_edges(d, i, 65, vix=_vix_from(d, 1.0), log=lambda m: None)
    assert rep["candidates"] == [] and rep["errors"] == [], rep["candidates"]


def test_option_sellers_premium_is_found_when_it_exists():
    """Same market, but options priced well above the volatility that follows (a strong volatility risk premium)."""
    d, i = planted_market(edge=False, seed=11)
    rep = E.run_edges(d, i, 65, vix=_vix_from(d, 2.0), log=lambda m: None)
    assert any(c.startswith("OPT-") for c in rep["candidates"]), [(r["id"], r["reason"]) for r in rep["results"] if r["id"].startswith("OPT")]


def test_options_skipped_without_vix():
    d, i = planted_market(edge=False, seed=11)
    rep = E.run_edges(d, i, 65, vix=None, log=lambda m: None)
    assert not any(r["id"].startswith("OPT") for r in rep["results"]) and "skipped" in E.to_markdown("NIFTY50", rep)


def test_pre_holiday_sessions_are_found():
    d, i = planted_market(edge=False, seed=11, days=400)
    ctxs = B.build_contexts(d, i)
    k = 50
    ctxs = ctxs[:k + 1] + ctxs[k + 2:]                 # remove a weekday: session k is now before a holiday
    tr = E.run_prehol({"id": "P", "entry": "open"}, ctxs, range(1, len(ctxs) - 1), 1, 0.0)
    assert ctxs[k].day in [t.day for t in tr]
