from datetime import datetime, timedelta

import numpy as np
import pandas as pd

import pravin_backtest as B
import pravin_deep as P
from pravin_quant import IST
from test_lab import _six_years


def planted_market(days=900, seed=3, edge=True):
    """Each day's first half hour picks a direction; with edge=True the rest of the day keeps it."""
    rng = np.random.default_rng(seed)
    px, rows, drows = 20000.0, [], []
    day = datetime(2023, 1, 2)
    made = 0
    while made < days:
        if day.weekday() < 5:
            s = rng.choice([-1, 1])
            o = px
            bars = []
            for k in range(75):
                drift = s * 0.0012 if k < 6 else (s * 0.0005 if edge else 0.0)
                nx = px * (1 + drift + rng.normal(0, 0.0006))
                t = datetime(day.year, day.month, day.day, 9, 15, tzinfo=IST) + timedelta(minutes=5 * k)
                bars.append((t, px, max(px, nx) * 1.0003, min(px, nx) * 0.9997, nx))
                px = nx
            rows += bars
            drows.append((pd.Timestamp(day, tz=IST), o, max(b[2] for b in bars), min(b[3] for b in bars), bars[-1][4]))
            made += 1
        day += timedelta(days=1)
    i = pd.DataFrame([r[1:] for r in rows], columns=["open", "high", "low", "close"],
                     index=pd.DatetimeIndex([r[0] for r in rows])).assign(volume=0.0)
    d = pd.DataFrame([r[1:] for r in drows], columns=["open", "high", "low", "close"],
                     index=pd.DatetimeIndex([r[0] for r in drows])).assign(volume=0.0)
    return d, i


def test_model_finds_a_real_pattern():
    d, i = planted_market(edge=True)
    rep = P.run_deep(d, i, 65, parts=("model",), log=lambda m: None)
    assert rep["candidates"], [(r["id"], r["reason"]) for r in rep["results"]]
    assert all(c.startswith("MODEL-") for c in rep["candidates"])


def test_model_finds_nothing_when_there_is_nothing():
    d, i = planted_market(edge=False, seed=4)
    rep = P.run_deep(d, i, 65, parts=("model",), log=lambda m: None)
    assert rep["candidates"] == []


def test_random_market_swing_and_model_find_nothing():
    d, i = _six_years()
    rep = P.run_deep(d, i, 65, log=lambda m: None)
    assert rep["candidates"] == [] and rep["errors"] == []
    assert {r["id"] for r in rep["results"]} >= {"SWING-CPRBREAK-5D-2R", "MODEL-60MIN-P55"}
    assert "Nothing survived" in P.summary_text({"NIFTY50": rep})


def test_features_use_only_the_past():
    d, i = planted_market(days=320)
    ctx = B.build_contexts(d, i)[-1]
    full = dict(P.decision_points(ctx))
    cut = B.SessionContext(ctx.day, ctx.bars.iloc[:20], ctx.prev, ctx.cpr, ctx.pivots, ctx.width_label,
                           ctx.width_pct_rank, ctx.weekly_cpr, ctx.regime)
    part = dict(P.decision_points(cut))
    for k, v in part.items():                       # same features whether or not later candles exist
        assert np.allclose(v, full[k])


def test_swing_stop_and_gap_fill():
    d, i = planted_market(days=300)
    ctxs = B.build_contexts(d, i)
    D = P._daily_frame(ctxs)
    j = 5
    D["o"][j + 1] = D["c"][j]
    st = B.Setup(j, 1, D["c"][j] * 0.99, D["c"][j] * 1.5)
    D["o"][j + 2] = D["c"][j] * 0.98                  # gaps below the stop next morning
    D["l"][j + 1] = D["c"][j] * 0.995
    D["h"][j + 1] = D["c"][j] * 1.001
    D["l"][j + 2] = D["o"][j + 2]
    tr = P.simulate_swing(ctxs, D, st, {"id": "T", "hold": 5}, 1, 0.0)
    assert tr.exit_reason == "stop" and abs(tr.exit - D["o"][j + 2]) < 1e-9    # filled at the open, worse than the stop
