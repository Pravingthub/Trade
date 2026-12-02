from datetime import datetime, timedelta

import pravin_drivers as DR
from pravin_quant import IST

T0 = datetime(2026, 12, 2, 10, 0, tzinfo=IST)


def drv(changes: dict, index="BANKNIFTY"):
    d = DR.Drivers(indices={index: {"weights": {"HDFCBANK": 20.0, "ICICIBANK": 15.0, "SBIN": 10.0},
                                    "names": {"HDFCBANK": "HDFC Bank", "ICICIBANK": "ICICI Bank", "SBIN": "SBI"}, "source": "test"}})
    for sym, pct in changes.items():
        d.stock_tick(sym, 100 * (1 + pct / 100), 100.0)
    return d


def test_contribution_hand_example():
    # BANKNIFTY 50,000 -> 50,250 (+0.5%); HDFC +1% = 50,250*20*1/10000 = 100.5 pts = 40% of the move: broad
    v = drv({"HDFCBANK": 1.0, "ICICIBANK": 0.0, "SBIN": 0.0}).view("BANKNIFTY", 50_250, 50_000)
    h = next(r for r in v["rows"] if r["symbol"] == "HDFCBANK")
    assert abs(h["points"] - 100.5) < 1e-6 and v["up"] == 1 and v["down"] == 0 and v["read"].startswith("Broad")
    # HDFC +2.5% = 251 pts, i.e. the whole move: narrow
    n = drv({"HDFCBANK": 2.5, "ICICIBANK": 0.0, "SBIN": 0.0}).view("BANKNIFTY", 50_250, 50_000)
    assert n["read"].startswith("NARROW") and "HDFC Bank +2.5%" in n["read"]


def test_divergence_small_move_and_broad():
    assert drv({"HDFCBANK": -1.0, "ICICIBANK": -1.0, "SBIN": 0}).view("BANKNIFTY", 50_250, 50_000)["read"].startswith("DIVERGENCE")
    assert drv({"HDFCBANK": -0.05}).view("BANKNIFTY", 50_250, 50_000)["read"].startswith("Carried by the rest")
    assert drv({"HDFCBANK": 1.0}).view("BANKNIFTY", 50_050, 50_000)["read"].startswith("Small move")       # 0.1%
    b = drv({"HDFCBANK": 2.0, "ICICIBANK": 2.0, "SBIN": 2.0}).view("BANKNIFTY", 51_000, 50_000)   # all +2%: 459 of 1,000 pts
    assert b["read"].startswith("Broad")


def test_alert_needs_persistence_fires_once_and_resets_only_after_15_min():
    d = drv({"HDFCBANK": 2.5, "ICICIBANK": 0.0, "SBIN": 0.0})
    v = d.view("BANKNIFTY", 50_250, 50_000)
    assert d.alerts("BANKNIFTY", "NIFTY BANK", v, T0) == []                                 # just started
    first = d.alerts("BANKNIFTY", "NIFTY BANK", v, T0 + timedelta(seconds=60))
    assert [k for k, _ in first] == ["narrow"]
    assert d.alerts("BANKNIFTY", "NIFTY BANK", v, T0 + timedelta(minutes=30)) == []        # persists: silent
    flat = d.view("BANKNIFTY", 50_010, 50_000)
    d.alerts("BANKNIFTY", "NIFTY BANK", flat, T0 + timedelta(minutes=31))                 # briefly gone (< 15 min)
    assert d.alerts("BANKNIFTY", "NIFTY BANK", v, T0 + timedelta(minutes=40)) == []        # same episode
    d.alerts("BANKNIFTY", "NIFTY BANK", flat, T0 + timedelta(minutes=50))
    d.alerts("BANKNIFTY", "NIFTY BANK", flat, T0 + timedelta(minutes=70))                  # gone 20 min: reset
    d.alerts("BANKNIFTY", "NIFTY BANK", v, T0 + timedelta(minutes=75))
    assert [k for k, _ in d.alerts("BANKNIFTY", "NIFTY BANK", v, T0 + timedelta(minutes=76))] == ["narrow"]


def test_cross_index_once_a_day_and_no_alerts_after_1430():
    d = drv({})
    cross = {"self_vs_cpr": "above", "other_vs_cpr": "below", "other_name": "NIFTY 50"}
    v = d.view("BANKNIFTY", 50_010, 50_000, cross)
    d.alerts("BANKNIFTY", "NIFTY BANK", v, T0)
    assert [k for k, _ in d.alerts("BANKNIFTY", "NIFTY BANK", v, T0 + timedelta(minutes=1))] == ["cross"]
    v2 = d.view("NIFTY50", 25_000, 25_000, {"self_vs_cpr": "below", "other_vs_cpr": "above", "other_name": "NIFTY BANK"})
    d.alerts("NIFTY50", "NIFTY 50", v2, T0 + timedelta(minutes=2))
    assert d.alerts("NIFTY50", "NIFTY 50", v2, T0 + timedelta(minutes=3)) == []          # same fact, other index
    late = drv({"HDFCBANK": 2.5, "ICICIBANK": 0, "SBIN": 0})
    lv = late.view("BANKNIFTY", 50_250, 50_000)
    at = datetime(2026, 12, 2, 14, 40, tzinfo=IST)
    late.alerts("BANKNIFTY", "NIFTY BANK", lv, at)
    assert late.alerts("BANKNIFTY", "NIFTY BANK", lv, at + timedelta(minutes=2)) == []


def test_official_weights_have_sources():
    for idx in ("NIFTY50", "BANKNIFTY"):
        w = DR.load_index(idx)
        assert len(w["weights"]) == 10 and "30 Nov 2026" in w["source"] and set(w["names"]) == set(w["weights"])
    assert DR.load_index("BANKNIFTY")["weights"]["HDFCBANK"] == 19.36
