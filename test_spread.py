from collections import namedtuple
from datetime import datetime, timedelta

import pravin_depth as DR
import pravin_spread as SP
from pravin_quant import IST

Usage = namedtuple("Usage", "total used free")


def _record(tmp_path, half_atm=1.5, n=400):
    t0 = datetime(2026, 12, 8, 9, 40, tzinfo=IST)
    now = [t0]
    rec = DR.DepthRecorder(root=tmp_path, clock=lambda: now[0], disk=lambda p: Usage(1e11, 5e10, 5e10))
    rec.describe({256265: {"symbol": "NIFTY50", "kind": "index"},
                  11: {"symbol": "NIFTY26D0826100CE", "kind": "option", "name": "NIFTY", "expiry": "2026-12-08",
                       "strike": 26100.0, "type": "CE"},
                  12: {"symbol": "NIFTY26D0826300CE", "kind": "option", "name": "NIFTY", "expiry": "2026-12-08",
                       "strike": 26300.0, "type": "CE"}})
    for i in range(n):
        now[0] = t0 + timedelta(seconds=6 * i)
        rec.add([{"instrument_token": 256265, "last_price": 26100.0},
                 {"instrument_token": 11, "last_price": 80.0, "exchange_timestamp": now[0],
                  "depth": {"buy": [{"price": 80 - half_atm, "quantity": 65, "orders": 1}] * 5,
                            "sell": [{"price": 80 + half_atm, "quantity": 65, "orders": 1}] * 5}},
                 {"instrument_token": 12, "last_price": 10.0, "exchange_timestamp": now[0],
                  "depth": {"buy": [{"price": 9.8, "quantity": 65, "orders": 1}] * 5,
                            "sell": [{"price": 10.2, "quantity": 65, "orders": 1}] * 5}}])
    rec.flush()


def test_real_spreads_are_measured_and_compared_with_the_model(tmp_path):
    _record(tmp_path, half_atm=1.5)                     # real half-spread 1.5 pts on an 80 premium; model 0.5
    df = SP.load_day(tmp_path / "2026-12-08")
    assert set(df["away_bucket"]) == {"ATM", "3-5 away"} and df["expiry_day"].all()
    rep = SP.calibrate(df)
    atm = next(g for g in rep["groups"] if g["strikes"] == "ATM")
    assert atm["real_half_p50"] == 1.5 and atm["model_half"] == 0.5 and atm["model_vs_base"] == "too optimistic"
    far = next(g for g in rep["groups"] if g["strikes"] == "3-5 away")
    assert far["real_half_p50"] == 0.2 and far["model_vs_base"] == "fair or cautious"
    assert "cheaper than real median spreads" in SP.summary_text(rep)
    assert "| NIFTY | yes | ATM | 09:30-11:30 |" in SP.to_markdown(rep)


def test_a_fair_model_is_reported_as_such(tmp_path):
    _record(tmp_path, half_atm=0.25)
    rep = SP.calibrate(SP.load_day(tmp_path / "2026-12-08"))
    assert rep["too_optimistic"] == 0 and "at or above real median spreads" in SP.summary_text(rep)


def test_no_recordings_is_said_plainly():
    rep = {"days": [], "quotes": 0, "groups": [], "too_optimistic": 0, "atm_summary": []}
    assert "not enough recorded quotes" in SP.summary_text(rep)
