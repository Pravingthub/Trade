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


def test_option_plan_turns_index_levels_into_premium_levels():
    o = TR.option_plan(25_600, 25_560, 25_680, 1, premium=120.0, delta=0.5, lot=65)
    assert o["stop"] == 100.0 and o["target"] == 160.0 and o["lots"] == 0 and o["over_budget"]   # ₹1,300 a lot > ₹1,000
    o = TR.option_plan(25_600, 25_580, 25_640, 1, premium=120.0, delta=0.5, lot=65, risk_budget=2000)
    assert o["stop"] == 110.0 and o["lots"] == 3 and o["qty"] == 195 and o["risk_rs"] == 1950


def test_taking_the_option_way_records_premium_pnl():
    con = J.connect(":memory:")
    plan = {**PLAN, "option_plan": {"symbol": "NIFTY25D0925600CE", "strike": 25_600, "type": "CE", "expiry": "2026-12-15",
                                    "premium": 120.0, "stop": 100.0, "target": 160.0, "qty": 65, "lot": 65, "risk_rs": 1300}}
    TR.record(con, "o1", at(9, 50), plan, "BUY NIFTY 25,600 CE")
    TR.decide(con, "o1", "took", fill=121.5)
    s = TR.get(con, "o1")
    assert s["my_entry"] == 121.5 and s["opt_symbol"] == "NIFTY25D0925600CE"
    msg = TR.close_mine(con, "o1", 150.0)
    s = TR.get(con, "o1")
    assert abs(s["my_net"] - ((150 - 121.5) * 65 - J.charges_for("option", 121.5 * 65, 150 * 65, at(9, 50).date()))) < 1e-6
    assert "sold at ₹150.00" in msg and s["my_r"] > 1


def test_reasons_snapshots_and_the_breakdown(tmp_path):
    from datetime import datetime as _dt

    import pravin_journal as J
    import pravin_trades as TR
    from pravin_quant import IST as _IST
    con = J.connect(tmp_path / "j.db")
    ctx = {"closes": [25600, 25620, 25650, 25690, 25700], "vix": 12.1, "vs_cpr": "above CPR", "entry": 25700,
           "stop": 25640, "target": 25820, "events": ["NIFTY weekly expiry"]}
    for i, (h, status, r) in enumerate(((10, "took", 1.2), (10, "skipped", -1.0), (13, "took", -1.0))):
        sid = f"s{i}"
        TR.record(con, sid, _dt(2026, 12, 8, h, 5, tzinfo=_IST), {"instrument": "NIFTY50", "setup": "X", "side": "long",
                                                                 "entry": 25700, "stop": 25640, "target": 25820,
                                                                 "context": ctx}, "plan")
        TR.decide(con, sid, "took" if status == "took" else "skip")
        TR.set_outcome(con, sid, "target" if r > 0 else "stop", r, _dt(2026, 12, 8, 15, 0, tzinfo=_IST))
    assert TR.set_reason(con, "s0", "Setup looked right").startswith("Saved") and TR.set_reason(con, "s1", "FOMO")
    assert TR.set_reason(con, "s0", "whatever") == "Pick one of the listed reasons."
    b = TR.breakdown(con)
    took = next(x for x in b["by_choice"] if x["group"] == "You took it")
    assert b["finished"] == 3 and took["n"] == 2 and took["avg_r"] == 0.1
    assert [x["group"] for x in b["by_hour"]] == ["10:00-10:59", "13:00-13:59"]
    assert b["by_vix"][0]["group"].startswith("calm") and {x["group"] for x in b["by_reason"]} == {"Setup looked right", "FOMO"}
    page = TR.page_html(con)
    assert "When do I trade best?" in page and "<polyline" in page and "VIX 12.1" in page and "Why?" in page


def test_took_it_is_never_refused_by_the_risk_guard_only_flagged():
    """10 Dec: 'Not recorded: weekly loss stop hit'. A trade you took has happened; it is recorded, with a note."""
    from datetime import datetime as DT

    import pravin_journal as J
    import pravin_trades as TR
    from pravin_quant import IST, RiskPolicy
    con = J.connect(":memory:")
    pol = RiskPolicy(capital=100_000)
    for _ in range(3):                                         # three losing paper trades today: daily limits past
        tid = J.open_trade(con, mode="paper", instrument="X", kind="option", side="long", entry=100, stop=90, target=130,
                           qty=65, policy=pol, enforce=False)
        J.close_trade(con, tid, 60, "manual")
    at = DT.now(IST)
    TR.record(con, "g1", at, {"instrument": "NIFTY50", "side": "long", "entry": 25870.0, "stop": 25847.0, "target": 25908.0,
                              "qty": 65, "option_plan": {"symbol": "NIFTY26D1525850CE", "premium": 190.75, "stop": 178.77,
                                                         "target": 210.52, "qty": 65, "lot": 65}}, "x")
    msg = TR.decide(con, "g1", "took", pol, True, 191.0)
    assert msg.startswith("Logged as taken") and "risk limits say stop" in msg
    assert TR.get(con, "g1")["status"] == "took"


def test_an_option_price_typed_on_an_index_idea_is_caught():
    from datetime import datetime as DT

    import pravin_journal as J
    import pravin_trades as TR
    from pravin_quant import IST
    con = J.connect(":memory:")
    TR.record(con, "i1", DT.now(IST), {"instrument": "NIFTY50", "side": "long", "entry": 25870.0, "stop": 25847.0,
                                       "target": 25908.0, "qty": 65}, "x")
    TR.decide(con, "i1", "took")
    assert "recorded on the index" in TR.close_mine(con, "i1", 205.0)
    assert TR.close_mine(con, "i1", 25900.0).startswith("Recorded: exit 25,900.00")


def test_you_can_correct_a_recorded_trade_or_undo_it():
    """14 Dec: once saved, a trade could not be edited."""
    from datetime import datetime as DT

    import pravin_journal as J
    import pravin_trades as TR
    from pravin_quant import IST
    con = J.connect(":memory:")
    TR.record(con, "e1", DT.now(IST), {"instrument": "BANKNIFTY", "side": "short", "entry": 64193.0, "stop": 64295.0,
                                       "target": 64074.0, "qty": 30, "option_plan": {"symbol": "BANKNIFTY26DEC64200PE",
                                       "premium": 815.0, "stop": 764.62, "target": 874.0, "qty": 30, "lot": 30}}, "x")
    TR.decide(con, "e1", "took", fill=815.0)
    TR.close_mine(con, "e1", 975.0)
    assert TR.get(con, "e1")["my_exit"] == 975.0
    m = TR.edit_mine(con, "e1", buy=810.0, sell=990.0)                       # both prices corrected
    g = TR.get(con, "e1")
    assert m.startswith("Updated: sold at ₹990.00") and g["my_entry"] == 810.0 and g["my_exit"] == 990.0
    t = con.execute("SELECT * FROM trades WHERE id=?", (g["trade_id"],)).fetchone()
    assert t["entry"] == 810.0 and t["exit"] == 990.0 and t["net"] > 30 * 170
    assert TR.edit_mine(con, "e1", clear_exit=True).startswith("Updated. The trade is open again")
    assert TR.get(con, "e1")["my_exit"] is None
    assert TR.untake(con, "e1").startswith("Undone") and TR.get(con, "e1")["status"] == "open"
    assert con.execute("SELECT count(*) FROM trades").fetchone()[0] == 0
