from datetime import date, datetime, timedelta
from types import SimpleNamespace

import numpy as np
import pandas as pd

import pravin_backtest as B
import pravin_kite as K
import pravin_lab as L
from pravin_quant import IST
from test_setup import Zerodha


def ctx_from(rows, day=date(2026, 12, 4), **lv):
    idx = [datetime(day.year, day.month, day.day, 9, 15, tzinfo=IST) + timedelta(minutes=5 * k) for k in range(len(rows))]
    bars = pd.DataFrame(rows, columns=["open", "high", "low", "close"], index=pd.DatetimeIndex(idx)).assign(volume=0.0)
    c = SimpleNamespace(top=lv.get("top", 120), bottom=lv.get("bottom", 118), pivot=lv.get("pivot", 119))
    f = SimpleNamespace(r1=lv.get("r1", 130), s1=lv.get("s1", 100), r2=140, s2=90)
    return B.SessionContext(day, bars, {"high": 125, "low": 95, "close": 119}, c, f, "normal", 50.0, None, "range_bound")


def test_hammer_at_s1_gives_a_long_with_the_stop_under_the_hammer():
    flat = [(110, 110.5, 109.5, 110)] * 3
    fall = [(110, 110.5, 107, 108), (108, 108.5, 105, 106), (106, 106.5, 103, 104), (104, 104.3, 101, 102)]
    hammer_low = 99.95
    hammer = (100.6, 100.72, hammer_low, 100.7)      # long lower wick down to S1 = 100, closes back above
    rows = flat + fall + [(102, 102.3, 100.6, 101)] + [hammer] + [(100.7, 101, 100.6, 100.9)] * 3
    s = L.find_candle(ctx_from(rows), {"family": "PIN", "where": "PIVOTS", "rr": 2.0})
    assert s is not None and s.direction == 1 and s.signal_bar == len(rows) - 4
    assert s.stop < hammer_low and abs((s.target - 100.7) - 2 * (100.7 - s.stop)) < 1e-6
    assert L.find_candle(ctx_from(rows, s1=90), {"family": "PIN", "where": "PIVOTS", "rr": 2.0}) is None   # not at a level


def test_there_are_about_170_rules_with_unique_ids():
    assert 165 <= len(L.STRATEGIES) <= 180 and len(L.BY_ID) == len(L.STRATEGIES)


def _six_years(token=256265):
    z = Zerodha()
    d = K.candles_to_frame(z.historical_data(token, date(2021, 1, 1), date(2026, 12, 2), "day"), "day")
    i = K.candles_to_frame(z.historical_data(token, date(2021, 1, 1), date(2026, 12, 2), "5minute"), "5minute")
    return d, i


def test_random_market_gives_no_candidates():
    d, i = _six_years()
    some = [L.BY_ID[x] for x in ("CANDLE-ENGULF-ANY-2R", "ORB-15-2R", "IB-1.5R", "PULLBACK-2R", "GAPFADE-0.3")]
    rep = L.run_lab(d, i, 65, strategies=some, log=lambda m: None)
    assert rep["candidates"] == [] and len(rep["results"]) == 5


def test_a_real_edge_is_found_and_luck_is_not():
    """A rule that secretly knows how the day ends must pass every stage; the same rule
    trading the opposite way must not."""
    d, i = _six_years()

    def peek(ctx, p):
        b = ctx.bars
        if len(b) < 20:
            return None
        k = 6                                                         # 09:45 candle
        ref, last = b["close"].iloc[k], b["close"].iloc[-1]
        d_ = (1 if last > ref else -1) * p["sign"]
        risk = ref * 0.002
        return B.Setup(k, d_, ref - d_ * risk, ref + d_ * 1.5 * risk)
    good = B.Strategy("PEEK", "1", "knows the close", "test", peek, {"sign": 1})
    bad = B.Strategy("ANTI", "1", "wrong way", "test", peek, {"sign": -1})
    rep = L.run_lab(d, i, 65, strategies=[good, bad], log=lambda m: None)
    assert rep["candidates"] == ["PEEK"]
    r = {x["id"]: x for x in rep["results"]}
    assert r["ANTI"]["stage"] == 1 and r["PEEK"]["stage"] == 4 and r["PEEK"]["holdout"]["trades"] > 0


def test_more_variants_need_stronger_evidence():
    assert L._one_sided_p(np.array([0.1] * 50 + [0.12] * 50)) < 1e-6
    noisy = np.random.default_rng(1).normal(0.02, 1, 200)
    assert L._one_sided_p(noisy) > 0.05 / 40                         # fine alone, luck among 40 variants


def test_report_saved_and_holdout_use_remembered(tmp_path):
    d, i = _six_years()
    rep = L.run_lab(d, i, 65, strategies=[L.BY_ID["ORB-15-2R"]], log=lambda m: None)
    md = L.save("NIFTY50", rep, tmp_path)
    assert "Strategy lab: NIFTY50" in md and (tmp_path / "lab_NIFTY50.json").exists()
    first = L.latest("NIFTY50", tmp_path)["holdout_first_used"]
    md2 = L.save("NIFTY50", {**rep, "generated_at": "2027-01-01T10:00:00+05:30"}, tmp_path)
    assert L.latest("NIFTY50", tmp_path)["holdout_first_used"] == first and "Holdout first used" in md2
    assert L.candidates("NIFTY50", tmp_path) == set()
    assert "No rule survived" in L.summary_text({"NIFTY50": rep})


def test_session_without_its_opening_candles_is_skipped_not_a_crash():
    rows = [(100, 101, 99, 100.5)] * 20
    ctx = ctx_from(rows)
    ctx.bars.index = ctx.bars.index + timedelta(minutes=45)          # first candle at 10:00
    ctx.prev["close"] = 95                                             # a 5% gap
    for sid in ("GAPFADE-0.3", "ORB-15-2R", "IB-1.5R"):
        assert L.BY_ID[sid].find(ctx, L.BY_ID[sid].params) is None


def test_one_broken_rule_does_not_stop_the_lab():
    d, i = _six_years()

    def broken(ctx, p):
        raise ValueError("boom")
    rep = L.run_lab(d, i, 65, strategies=[B.Strategy("BROKEN", "1", "x", "x", broken, {}), L.BY_ID["ORB-15-2R"]],
                    log=lambda m: None)
    assert rep["errors"] == ["BROKEN"] and len(rep["results"]) == 2
    assert "could not run" in L.summary_text({"NIFTY50": rep})
    assert "could not finish" in L.summary_text({"NIFTY50": {"error": "x"}})


def _bars_ctx(prices, **kw):
    rows = [(p, p + 1, p - 1, p) for p in prices]
    return ctx_from(rows, **kw)


def test_trailing_exit_lets_a_winner_run_and_locks_it_in():
    up = [100 + k for k in range(30)] + [129 - 3 * k for k in range(10)]    # runs 30 points, then falls back
    ctx = _bars_ctx(up)
    st = B.Setup(0, 1, 97.0, 1e9)
    tr = L.simulate_exit(ctx, st, "X", 1, 0.0, "trail")
    assert tr.exit_reason == "stop" and tr.exit > 115 and tr.r_gross > 5          # far more than a 2R target
    tr2 = L.simulate_exit(ctx, st, "X", 1, 0.0, "close")
    assert tr2.exit_reason in ("stop", "time", "session_end")


def test_trailing_stop_moves_to_entry_after_one_r():
    p = [100, 101, 102, 104.5, 104, 103, 101.5, 100.5, 99, 98, 97, 96]       # reaches +1R (stop 3 below), then fails
    tr = L.simulate_exit(_bars_ctx(p), B.Setup(0, 1, 98.0, 1e9), "X", 1, 0.0, "trail")
    assert tr.exit_reason == "stop" and tr.exit >= 101 - 1e-9                    # no loss once armed


def test_slower_exit_rules_exist_and_alert_without_a_fixed_target():
    ids = [s.id for s in L.STRATEGIES if s.params.get("exit")]
    assert len(ids) == 28 and "ORB-15-TRAIL" in ids
    import pravin_live as LV
    assert "trailing" in LV.option_line("NIFTY50", 25_000, 1, True)
