import pravin_backtest as B
import pravin_reactlab as RL
from test_lab import _six_years


def test_every_version_is_built_judged_and_random_data_passes_nothing():
    d, i = _six_years()
    ctxs = B.build_contexts(d, i)[:400]                     # enough for the shape; the server runs all 12 years
    evs = RL.events(ctxs, d, i, "NIFTY50")
    assert len(evs) > len(ctxs)
    e = evs[0]
    assert e["d"] in (1, -1) and (e["next2"] - e["next"]) * e["d"] >= 0
    assert abs(e["2R"] - (float(e["ctx"].bars["close"].iloc[e["k"]]) + e["d"] * 2 * abs(float(e["ctx"].bars["close"].iloc[e["k"]]) - e["stop"]))) < 1e-6
    for ex in RL.EXITS:
        assert RL.trades(evs[:50], ex, "all", 65, 1.0)
    assert len(RL.trades(evs, "next", "ema21", 65, 1.0)) < len(RL.trades(evs, "next", "all", 65, 1.0))
    rep = RL.report(ctxs, evs, 65)
    assert len(rep["variants"]) == 8 and not any(v["passed"] for v in rep["variants"])  # too few cards to pass
    md = RL.markdown("NIFTY50", rep)
    assert "only with EMA 21" in md and "trail EMA 21" in md
    assert "nothing passed every check" in RL.summary({"NIFTY50": rep})
