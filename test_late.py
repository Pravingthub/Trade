from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pandas as pd

import pravin_backtest as B
import pravin_late as LT
from pravin_quant import IST
from test_lab import _six_years


def _ctx(rows, top=25676.0, bottom=25630.0, pdh=25803.0, pdl=25481.0):
    """rows: list of (open, high, low, close) from 09:15, every 5 minutes."""
    day = date(2026, 12, 7)
    idx = [datetime(2026, 12, 7, 9, 15, tzinfo=IST) + timedelta(minutes=5 * k) for k in range(len(rows))]
    bars = pd.DataFrame(rows, columns=["open", "high", "low", "close"], index=pd.DatetimeIndex(idx)).assign(volume=0.0)
    c = SimpleNamespace(top=top, bottom=bottom, pivot=(top + bottom) / 2)
    f = SimpleNamespace(r1=25849, s1=25500, r2=25950, s2=25307)
    return B.SessionContext(day, bars, {"high": pdh, "low": pdl, "close": 25699}, c, f, "normal", 55.6, None, "range_bound")


def _today():
    """Like 7 Dec: opening range 25,688-25,789, sideways all day, then a break above the morning high at 14:45."""
    rows = [(25726.9, 25789.2, 25700, 25760), (25760, 25770, 25700, 25710), (25710, 25720, 25688.4, 25700)]
    while len(rows) < 66:                                              # 09:30 to 14:40: inside the range
        rows.append((25730, 25750, 25715, 25735))
    rows.append((25735, 25795, 25730, 25792))                         # 14:45: first close above 25,789.2
    rows += [(25792, 25812, 25788, 25808), (25808, 25820, 25800, 25815)] * 3
    return rows


def test_finds_the_late_break_of_the_morning_high():
    ctx = _ctx(_today())
    p = {"level": "OR", "window": "1430", "side": "any", "stop": "candle", "exit": "close", "rr": 10.0}
    s = LT.find_late(ctx, p)
    assert s is not None and s.direction == 1 and ctx.bars.index[s.signal_bar].strftime("%H:%M") == "14:45"
    assert s.stop < 25730                                             # under the signal candle
    assert LT.find_late(ctx, {**p, "level": "PD"}) is not None        # 25,808 closes above PDH 25,803 at 14:50


def test_no_signal_outside_the_window_or_when_already_beyond():
    rows = _today()
    ctx = _ctx(rows)
    p = {"level": "OR", "window": "1430", "side": "any", "stop": "level", "exit": "target"}
    early = [r if k < 20 else (25790, 25800, 25780, 25795) for k, r in enumerate(rows)]    # beyond since 10:55
    assert LT.find_late(_ctx(early), p) is None                                           # not a fresh break
    assert LT.find_late(_ctx(rows[:66]), p) is None                                       # no break yet
    short_only = {**p, "side": "open"}
    assert LT.find_late(_ctx(rows, top=25800, bottom=25790), short_only) is None          # opened below: long not allowed
    assert LT.find_late(ctx, short_only) is not None


def test_64_variants_with_unique_ids():
    assert len(LT.STRATEGIES) == 64 and len({s.id for s in LT.STRATEGIES}) == 64


def test_random_market_late_rules_do_not_pass_and_report_saves(tmp_path):
    import pravin_lab as L
    d, i = _six_years()
    some = [s for s in LT.STRATEGIES if s.params["window"] == "1400" and s.params["side"] == "any"][:6]
    rep = L.run_lab(d, i, 65, strategies=some, log=lambda m: None)
    assert rep["candidates"] == []
    md = LT.save("NIFTY50", rep, tmp_path)
    assert md.startswith("# Late-session breakout test: NIFTY50") and (tmp_path / "late_NIFTY50.json").exists()
    assert not (tmp_path / "lab_NIFTY50.json").exists()               # never touches the live desk's lab file
    assert "cutoff stays" in LT.summary_text({"NIFTY50": rep})
