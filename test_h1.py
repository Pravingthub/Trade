import pravin_h1 as H
import pravin_lab as LAB
from test_lab import _six_years


def test_h1_is_banknifty_only_and_ignores_the_stance():
    assert LAB.H1 in LAB.HYPOTHESES
    assert LAB.H1.params["only"] == ["BANKNIFTY"] and LAB.H1.params["ignore_stance"] and LAB.H1.params["exit"] == "close"


def test_holdout_run_reports_both_hypotheses():
    d, i = _six_years()
    days = sorted({x.date() for x in i.index})
    exp1 = {"periods": {"holdout": [str(days[-200]), str(days[-1])]}, "thresholds": {"cpr_width": [33.3, 66.7]}}
    rep = H.run(d, i, 30, exp1)
    assert set(rep["results"]) == {"H1A", "H1B"}
    a = rep["results"]["H1A"]
    assert a["sessions"] <= 200 and "p < 0.025" in a["checks"]
    assert "holdout opened once" in H.text(rep)
