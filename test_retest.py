import numpy as np
import pandas as pd

import pravin_backtest as B
import pravin_retest as RT
from test_lab import _six_years


class _Ctx:
    def __init__(self, bars):
        self.bars, self.day = bars, bars.index[0].date()


def test_a_retest_entry_waits_for_the_level_to_hold():
    idx = pd.date_range("2026-12-14 11:00", periods=8, freq="5min", tz="Asia/Kolkata")
    #             break  pull back to 100, green close above   …
    c = [99.0, 100.6, 100.4, 100.3, 101.0, 101.5, 102.0, 102.5]
    o = [98.8, 99.5, 100.5, 100.05, 100.2, 101.0, 101.5, 102.0]
    h = [99.2, 100.8, 100.7, 100.5, 101.2, 101.7, 102.2, 102.7]
    lo = [98.7, 99.4, 100.2, 99.98, 100.1, 100.9, 101.4, 101.9]
    ctx = _Ctx(pd.DataFrame({"open": o, "high": h, "low": lo, "close": c}, index=idx))
    ev = [{"k": 1, "d": 1, "L": 100.0, "stop": 99.3}]
    assert RT.entries(ctx, ev, "break") == [(1, 1, 99.3)]
    (m, d, stop), = RT.entries(ctx, ev, "retest")
    assert m == 3 and d == 1 and stop < 99.98                   # the candle that dipped to 100 and closed above, green
    failed = ctx.bars.assign(close=[99.0, 100.6, 99.8, 99.5, 99.4, 99.3, 99.2, 99.1])
    assert RT.entries(_Ctx(failed), ev, "retest") == []        # closed back below first: no trade


def test_every_version_runs_and_random_data_passes_nothing():
    d, i = _six_years()
    ctxs = B.build_contexts(d, i)[:250]
    rep = RT.report(ctxs, d, i, "NIFTY50", 65, log=lambda m: None)
    assert len(rep["variants"]) == 8 and not any(v["passed"] for v in rep["variants"])
    assert any(v["confirmation"]["trades"] > 0 for v in rep["variants"] if v["entry"] == "retest")
    assert "on the retest, key levels, with EMA 21" in RT.markdown("NIFTY50", rep)
    assert "Break and retest" in RT.summary({"NIFTY50": rep})
    _ = np
