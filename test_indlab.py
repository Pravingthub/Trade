import pravin_backtest as B
import pravin_indlab as IL
import pravin_lab as LAB
from test_lab import _six_years


def test_every_family_runs_and_random_data_passes_nothing():
    d, i = _six_years()
    IL.prepare(d, i)
    S = IL.strategies()
    assert len(S) == 38 and len({s.id for s in S}) == 38
    rep = LAB.run_lab(d, i, 65, strategies=S, log=lambda m: None)
    assert len(rep["results"]) == 38 and rep["candidates"] == []
    fired = [r for r in rep["results"] if (r["in_sample"] or {}).get("trades", 0) > 0]
    assert len(fired) >= 30, [r["id"] for r in rep["results"] if r not in fired]


def test_level_reaction_cards_are_counted_and_judged():
    d, i = _six_years()
    IL.prepare(d, i)
    ctxs = B.build_contexts(d, i)
    rep = IL.reaction_report(ctxs, 65)
    assert rep["cards_total"] > len(ctxs)             # several cards a day
    assert [v["variant"] for v in rep["variants"]].count("all") == 1
    assert not any(v["passed"] for v in rep["variants"])
    md = IL.markdown("NIFTY50", {"lab": LAB.run_lab(d, i, 65, strategies=IL.strategies()[:2], log=lambda m: None),
                                 "reactions": rep})
    assert "Level-reaction cards" in md
    assert "nothing passed" in IL.summary({"NIFTY50": {"lab": {"tested": 2, "through_discovery": 0, "through_confirmation": 0,
                                                              "candidates": [], "results": []}, "reactions": rep}})
