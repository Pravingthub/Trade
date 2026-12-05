from datetime import datetime

from fastapi.testclient import TestClient

import pravin_condor as C
import pravin_journal as J
import pravin_server as PS
import pravin_trades as TR
from pravin_quant import IST
from test_condor import CAL, Kite

PLAN = {"instrument": "NIFTY50", "side": "long", "entry": 25_600.0, "stop": 25_560.0, "target": 25_680.0, "qty": 65,
        "setup": "ORB-15-2R", "validated": True, "kind": "future", "name": "15-minute opening range breakout",
        "option": "Option way: BUY NIFTY 25,600 CE (nearest weekly expiry)"}


def at(h, m):
    return datetime(2026, 12, 9, h, m, tzinfo=IST)


def test_outcomes_target_stop_and_time():
    s = {**PLAN}
    assert TR.track(s, at(10, 0), 25_620) is None
    assert TR.track(s, at(10, 5), 25_681) == ("target", 2.0)
    assert TR.track(s, at(10, 5), 25_555) == ("stop", -1.0)
    out, r = TR.track(s, at(15, 15), 25_610)
    assert out == "time" and abs(r - 0.25) < 1e-9


def test_suggestion_decision_and_my_result():
    con = J.connect(":memory:")
    assert TR.record(con, "a1", at(9, 50), PLAN, "LONG NIFTY ...") and not TR.record(con, "a1", at(9, 50), PLAN, "x")
    assert "taken" in TR.decide(con, "a1", "took")
    assert "Already" in TR.decide(con, "a1", "skip")
    msg = TR.close_mine(con, "a1", 25_660.0)
    s = TR.get(con, "a1")
    assert s["my_exit"] == 25_660.0 and s["my_net"] < 60 * 65 and s["my_r"] > 1.0 and "Recorded" in msg
    TR.set_outcome(con, "a1", "target", 2.0, at(10, 30))
    st = TR.stats(con)
    assert st["took"] == 1 and st["worked"] == 1 and st["mine_won"] == 1 and st["total_r"] == 2.0


def test_engine_records_live_suggestions_and_follows_them(tmp_path):
    e, ticks = PS.replay_engine()
    e.mode, e.con = "live", J.connect(":memory:")
    w = e.watchers["NIFTY50"]
    from pravin_live import Alert
    rec = e._alert(w, Alert("setup-X", "setup", "LONG ...", at(9, 50), data=dict(PLAN)))
    assert TR.get(e.con, rec.id)["status"] == "open" and rec.id in e.open_sugg
    e._follow("NIFTY50", at(10, 0), 25_700.0)
    s = TR.get(e.con, rec.id)
    assert s["outcome"] == "target" and rec.id not in e.open_sugg
    assert "taken" in e.act(rec.id, "took") and rec.status == "took"


def test_trades_page_buttons_and_exit(monkeypatch, tmp_path):
    monkeypatch.setattr(J, "DB_PATH", tmp_path / "j.db")
    con = J.connect()
    TR.record(con, "b2", at(9, 55), PLAN, "LONG NIFTY 25,600 · stop 25,560 · target 25,680")
    c = TestClient(PS.create_app(lambda: None, password=""), follow_redirects=True)
    page = c.get("/trades").text
    assert "15-minute opening range breakout" in page and "I took it" in page and "PAPER CANDIDATE" in page
    page = c.post("/api/trades/b2/took").text
    assert "Logged as taken" in page and "My exit price" in page
    page = c.post("/api/trades/b2/close", data={"exit": "25,650"}).text
    assert "Recorded" in page and "Your result" in page
    assert "No trade suggestions yet" in TR.page_html(J.connect(tmp_path / "empty.db"))


def test_paper_condor_appears_with_its_settled_result(tmp_path):
    con = J.connect(":memory:")
    k = Kite()
    C.run(k, datetime(2026, 12, 9, 15, 20, tzinfo=IST), CAL, lambda m: None, tmp_path / "c.json", con=con)
    rows = [dict(r) for r in con.execute("SELECT * FROM suggestions WHERE source='condor'")]
    assert len(rows) == 2 and all(r["outcome"] == "pending" for r in rows)
    C.run(k, datetime(2026, 12, 15, 15, 40, tzinfo=IST), CAL, lambda m: None, tmp_path / "c.json", con=con)
    rows = [dict(r) for r in con.execute("SELECT * FROM suggestions WHERE source='condor'")]
    assert all(r["outcome"] == "settled" and r["outcome_rs"] > 0 for r in rows)
    assert "PAPER CONDOR" in TR.page_html(con)
