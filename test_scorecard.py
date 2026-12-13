from datetime import date, datetime, timedelta

import pandas as pd

import pravin_journal as J
import pravin_scorecard as SC
import pravin_trades as TR
from pravin_quant import IST


def _card(con, sid, at, side, outcome, r, verdict=None, status=None, name="Level reaction: broke above Cam H4", iid="NIFTY50",
          replayed=False):
    TR.record(con, sid, at, {"instrument": iid, "side": side, "entry": 25900.0, "stop": 25880.0 if side == "long" else 25920.0,
                             "target": 25940.0 if side == "long" else 25860.0, "qty": 65, "name": name,
                             "verdict": {"emoji": verdict} if verdict else None}, "x", replayed=replayed)
    TR.set_outcome(con, sid, outcome, r, at + timedelta(minutes=30))
    if status:
        TR.decide(con, sid, status)


def test_the_friday_scorecard_groups_real_cards():
    con = J.connect(":memory:")
    d = datetime(2026, 12, 9, 10, 0, tzinfo=IST)
    _card(con, "a", d, "long", "target", 2.0, "🟢", "took")
    _card(con, "b", d + timedelta(hours=3), "short", "stop", -1.0, "🔴", "skip", name="Level reaction: broke below CPR bottom")
    _card(con, "c", d + timedelta(hours=1, minutes=30), "long", "stop", -1.0, "🔴", iid="BANKNIFTY")
    _card(con, "z", d, "long", "stop", -1.0, "🔴", replayed=True)                       # never sent: left out
    rows = SC.cards(con, *SC.week_of(date(2026, 12, 9)))
    assert [r["id"] for r in rows] == ["a", "c", "b"]
    t = SC.scorecard(rows, *SC.week_of(date(2026, 12, 9)))
    assert "3 cards sent, 3 finished" in t
    assert "🟢: 1 card · won 1 (100%) · avg +2.00R" in t and "🔴: 2 cards · won 0 (0%) · avg -1.00R" in t
    assert "took: 1 card" in t and "skipped: 1 card" in t and "not marked: 1 card" in t
    assert "Camarilla: 2 cards" in t and "CPR: 1 card" in t and "09:15-11:00" in t


def test_the_review_line_and_the_missed_big_move():
    idx = pd.date_range("2026-12-09 09:15", periods=60, freq="5min", tz=IST)
    close = [25900.0] * 30 + [25900 - 20 * k for k in range(1, 31)]                  # a fall from 11:45 with no card
    bars = pd.DataFrame({"open": close, "high": [c + 5 for c in close], "low": [c - 5 for c in close], "close": close}, index=idx)
    c = {"id": "a", "day": "2026-12-09", "created_at": "2026-12-09T10:00:00+05:30", "instrument": "NIFTY50", "side": "long",
         "entry": 25900.0, "stop": 25880.0, "target": 25940.0, "setup_name": "Level reaction: broke above Cam H4",
         "outcome": "stop", "outcome_r": -1.0, "status": "took", "verdict": "🔴"}
    best, worst, side = SC.excursion(bars, c)
    assert best == 0.25 and worst < -20
    t = SC.review([c], {("NIFTY50", date(2026, 12, 9)): bars})
    assert "10:00 NIFTY CE Level reaction: broke above Cam H4 · 🔴" in t and "stop -1.0R" in t
    assert "with no card" in t and "NIFTY 11:" in t


def test_last_session_of_the_week():
    sess = lambda d: d.weekday() < 5 and d != date(2026, 12, 25)                   # noqa: E731
    assert SC.last_session_of_week(date(2026, 12, 11), sess)
    assert not SC.last_session_of_week(date(2026, 12, 10), sess)
    assert SC.last_session_of_week(date(2026, 12, 24), sess)                         # Christmas Friday off
