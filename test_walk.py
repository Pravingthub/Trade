from datetime import date

import numpy as np

import pravin_walk as W


def _trades(rotating: bool, seed=1):
    """30 rules, 2015-2022, ~6 trades a month each. With rotating=True one rule at a time has an edge
    for 18 months, then the next one takes over; everything else is noise slightly below zero."""
    rng = np.random.default_rng(seed)
    t1, t2 = {}, {}
    for i in range(30):
        rows = []
        for y in range(2015, 2023):
            for mth in range(1, 13):
                k = ((y - 2015) * 12 + mth - 1) // 18
                edge = 0.6 if rotating and k % 30 == i else -0.05
                for dday in (3, 7, 11, 15, 19, 23):
                    r = float(rng.normal(edge, 1.0))
                    rows.append((date(y, mth, dday), r, r * 1000))
        t1[f"R{i}"] = rows
        t2[f"R{i}"] = [(d, r - 0.05, rs - 50) for d, r, rs in rows]
    return t1, t2


def test_rotating_edges_are_found_on_unseen_months():
    t1, t2 = _trades(True)
    rep = W.evaluate(t1, t2, {k: k for k in t1}, reps=60)
    best = rep["configs"][0]
    assert best["passed"] and best["avg_r"] > 0.2 and best["beats_random"] >= 0.95
    assert best["config"]["lookback_months"] == 6                       # the short memory follows the rotation
    assert "Verdict: choosing recent winners DID work" in W.summary_text({"NIFTY50 index": rep})


def test_noise_does_not_pass():
    t1, t2 = _trades(False, seed=4)
    rep = W.evaluate(t1, t2, {k: k for k in t1}, reps=60)
    assert rep["passed"] == []
    assert "did not make money" in W.summary_text({"NIFTY50 index": rep})
    assert "| Way of choosing |" in W.to_markdown("NIFTY50", "index", rep)


def test_picks_only_use_the_past_and_sit_out_when_nothing_made_money():
    d = date(2020, 1, 10)
    t1 = {"A": [(date(2020, m, 10), -1.0, -100.0) for m in range(1, 13)],
          "B": [(date(2020, m, 10), (1.0 if m == 7 else -0.5), 0.0) for m in range(1, 13)]}
    w = W.walk(t1, t1, 6, 1, "total")
    picks = dict(w["picks"])
    assert picks[W._mi(date(2020, 7, 1))] == []                          # Jan-Jun: nothing made money -> no trade
    assert picks[W._mi(date(2020, 8, 1))] == ["B"] or picks[W._mi(date(2020, 8, 1))] == []
    assert all(t[0] >= date(2020, 7, 1) for t in w["trades"]) and d < date(2020, 7, 1)
