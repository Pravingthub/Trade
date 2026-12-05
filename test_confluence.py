import numpy as np

import pravin_confluence as CF
from test_deep import planted_market
from test_lab import _six_years


def test_indicators_use_only_the_past():
    d, i = planted_market(days=60)
    full = CF.indicators(i)
    cut = CF.indicators(i.iloc[:2000])
    assert np.allclose(full.iloc[:2000].to_numpy(), cut.to_numpy(), equal_nan=True)


def test_rsi_and_supertrend_behave():
    d, i = planted_market(days=40)
    ind = CF.indicators(i)
    assert ind["rsi"].between(0, 100).all() and set(np.unique(ind["st"])) <= {-1.0, 1.0}


def test_finds_a_real_trend_edge_and_nothing_in_noise():
    d, i = planted_market(days=900, edge=True)
    rep = CF.run_confluence("NIFTY50", d, i, 65, log=lambda m: None)
    assert rep["candidates"] and rep["errors"] == []
    d, i = _six_years()
    rep = CF.run_confluence("NIFTY50", d, i, 65, log=lambda m: None)
    assert rep["candidates"] == [] and len(rep["results"]) == len(CF.strategies())


def test_half_exit_books_half_at_one_r():
    import pravin_backtest as B
    import pravin_lab as L
    from test_lab import _bars_ctx
    up = [100 + k for k in range(12)] + [111 - 2 * k for k in range(10)]
    t = L.simulate_exit(_bars_ctx(up), B.Setup(0, 1, 97.0, 1e9), "X", 1, 0.0, "half")
    assert t.exit_reason.endswith("+half") and t.exit > 101
