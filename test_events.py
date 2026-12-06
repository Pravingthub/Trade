from datetime import date, datetime, time

import pravin_events as EV
from pravin_quant import IST

HEAD = "date,time_ist,region,event,impact,verified,source,previous,expected,actual,actual_source\n"


def _cal(tmp_path, rows):
    p = tmp_path / "events.csv"
    p.write_text("# reviewed: 2027-02-01\n" + HEAD + "".join(r + "\n" for r in rows))
    return p


def test_an_in_session_rbi_decision_gets_a_no_trade_window(tmp_path):
    p = _cal(tmp_path, ["2027-02-05,10:00,IN,RBI monetary policy decision (MPC meets 3-5 Feb),high,yes,rbi.org.in,,,,",
                        "2027-02-05,11:00,IN,Unverified rumour,high,no,,,,,"])
    ev = EV.for_day(date(2027, 2, 5), path=p)
    assert len(ev) == 1                                                  # unverified rows never count
    rbi = ev[0]
    assert rbi["pause"] == (time(9, 45), time(10, 45)) and "Rate cut" in rbi["note"]
    assert EV.pause_at(datetime(2027, 2, 5, 10, 10, tzinfo=IST), ev) is rbi
    assert EV.pause_at(datetime(2027, 2, 5, 11, 0, tzinfo=IST), ev) is None
    assert "no new trades 09:45-10:45" in EV.line(rbi)


def test_events_while_india_is_closed_are_warned_at_the_next_open(tmp_path):
    p = _cal(tmp_path, ["2027-01-28,00:30,US,FOMC rate decision (2:00 PM ET on 27 Jan),high,yes,federalreserve.gov,,,,",
                        "2027-01-12,16:00,IN,India CPI inflation for December 2026 (after the close),high,yes,mospi.gov.in,,,,"])
    fed = EV.for_day(date(2027, 1, 28), path=p)
    assert fed and "FOMC" in fed[0]["name"] and fed[0]["pause"] is None and "closed" in fed[0]["name"]
    cpi = EV.for_day(date(2027, 1, 13), path=p)
    assert cpi and "CPI" in cpi[0]["name"] and not EV.for_day(date(2027, 1, 12), path=p)[:1] == cpi[:1]


def test_budget_keeps_trades_paused_longer(tmp_path):
    p = _cal(tmp_path, ["2027-02-01,11:00,IN,Union Budget 2027-28,high,yes,indiabudget.gov.in,,,,"])
    assert EV.for_day(date(2027, 2, 1), path=p)[0]["pause"] == (time(10, 45), time(13, 0))


def test_expiry_days_are_worked_out(tmp_path):
    p = _cal(tmp_path, [])
    assert EV.for_day(date(2026, 12, 8), path=p)[0]["name"] == "NIFTY weekly expiry"
    assert EV.for_day(date(2026, 12, 29), path=p)[0]["name"].startswith("Monthly expiry")
    shut = EV.for_day(date(2026, 12, 7), is_session=lambda d: d != date(2026, 12, 8) and d.weekday() < 5, path=p)
    assert shut and "expiry" in shut[0]["name"]                          # moved to Monday when Tuesday is shut


def test_morning_message_and_an_outdated_calendar(tmp_path):
    p = _cal(tmp_path, ["2027-02-05,10:00,IN,RBI monetary policy decision,high,yes,rbi.org.in,,,,"])
    msg = EV.morning_message(date(2027, 2, 5), EV.for_day(date(2027, 2, 5), path=p))
    assert msg.startswith("📅 Today") and "RBI monetary policy decision 10:00" in msg and "High-impact day" in msg
    assert EV.morning_message(date(2027, 2, 4), []) is None
    stale = EV.morning_message(date(2027, 2, 4), [], {"checked": False, "detail": "last reviewed 9 days ago"})
    assert "not up to date" in stale


def test_the_real_calendar_reads():
    ev = EV.for_day(date(2026, 12, 10))
    assert any("FOMC" in e["name"] for e in ev)
