import numpy as np
import pandas as pd

import pravin_backtest as B
import pravin_ind as I
import pravin_read as R
from test_lab import _six_years


def test_the_read_calls_trend_up_down_and_flat():
    n = 20
    hi = np.array([100 + k for k in range(n)], float)
    lo = hi - 2
    c = hi - 1
    assert R.read(c, 90.0, 95.0, 93.0, hi, lo, n - 1, 4)[0] == "up"
    hd = np.array([200 - k for k in range(n)], float)
    assert R.read(hd - 1, 210.0, 205.0, 207.0, hd, hd - 2, n - 1, 4)[0] == "down"
    flat = np.full(n, 100.0)
    assert R.read(flat, 100.0, 100.0, 100.0, flat + 1, flat - 1, n - 1, 3)[0] == "flat"


def test_every_setting_trades_one_at_a_time_and_random_data_passes_nothing():
    d, i = _six_years()
    ctxs = B.build_contexts(d, i)[:300]
    ema = pd.Series(I.ema(i["close"].astype(float).to_numpy(), 21), index=i.index)
    for name, st in R.SETTINGS.items():
        trades = [x for ctx in ctxs for x in R.day_trades(ctx, ema, st, 65, 1.0)]
        assert trades, name
        assert {x[3]["kind"] for x in trades} <= {"pullback", "breakout", "range"}
        if not st["range"]:
            assert all(x[3]["kind"] == "pullback" for x in trades)
    rep = R.report(ctxs, i, 65)
    assert [r["setting"] for r in rep["settings"]] == ["strict", "balanced", "loose"]
    assert not any(r["passed"] for r in rep["settings"])
    md = R.markdown("NIFTY50", rep)
    assert "Trades per day" in md and "| strict |" in md
    assert "Today's desk for comparison" in R.summary({"NIFTY50": rep})
