from datetime import datetime

import pytest
from fastapi.testclient import TestClient

import pravin_server as PS
from pravin_live import Alert
from pravin_quant import IST


def test_bar_path_hits_all_four_prices():
    up = PS.bar_path(100, 110, 95, 108, 10)
    assert len(up) == 10 and up[0] == 100 and up[-1] == 108 and min(up) == 95 and max(up) == 110
    assert up.index(95) < up.index(110)                    # up candle: low first, then high
    dn = PS.bar_path(100, 104, 90, 92, 10)
    assert dn.index(104) < dn.index(90)


@pytest.fixture(scope="module")
def day():
    e, ticks = PS.replay_engine()
    for ts, iid, px, vol in ticks:
        if iid.startswith("STK:"):
            e.stock(iid[4:], px)
        elif iid in e.futures:
            e.fut_tick(iid, PS.fake_depth_tick(ts, px, vol, None))
        else:
            e.price(iid, ts, px)
    return e, ticks


def test_replay_stream_is_time_ordered_and_complete(day):
    _, ticks = day
    ts = [t[0] for t in ticks]
    names = {t[1] for t in ticks}
    assert ts == sorted(ts) and {"NIFTY50", "BANKNIFTY", "NIFTYFUT"} <= names
    assert {n for n in names if n.startswith("STK:")} >= {"STK:HDFCBANK", "STK:ICICIBANK", "STK:RELIANCE"}
    assert ts[0].time().strftime("%H:%M") == "09:15"


def test_full_demo_day_produces_live_state(day):
    e, _ = day
    s = e.state()
    n = next(i for i in s["instruments"] if i["iid"] == "NIFTY50")
    assert n["price"] is not None and n["open"] is not None and n["vs_cpr"] in ("above", "below", "inside")
    assert any(a["kind"] == "stance" for a in s["alerts"])            # the open always sets a stance
    assert n["stance_history"] and n["levels"][0]["price"] >= n["levels"][-1]["price"]
    assert len(n["orderflow"]) >= 5 and n["derivs"] and s["derivs_simulated"]
    assert s["phase"]["phase"] in ("no new trades", "closed")


def test_buttons_log_once(day):
    e, _ = day
    w = e.watchers["NIFTY50"]
    a = Alert("x-setup", "setup", "NIFTY: test setup", datetime(2026, 11, 30, 10, 0, tzinfo=IST),
              {"instrument": "NIFTY50", "side": "long", "entry": 100.0, "stop": 95.0, "target": 110.0, "qty": 65,
               "setup": "CPR-NARROW-OPEN", "validated": False})
    rec = e._alert(w, a)
    assert "Logged as trade" in e.act(rec.id, "took")
    assert e.act(rec.id, "skip").startswith("Already marked")
    assert e.con.execute("SELECT COUNT(*) FROM trades").fetchone()[0] == 1
    rec2 = e._alert(w, Alert("y-setup", "setup", "t", datetime(2026, 11, 30, 10, 5, tzinfo=IST), {**a.data}))
    assert e.act(rec2.id, "skip") == "Logged as skipped." and e.act("nope", "took") == "Unknown alert."


def test_web_api_and_websocket(day):
    e, _ = day
    c = TestClient(PS.create_app(lambda: e, password=""))
    assert c.get("/api/state").json()["mode"] == "replay"
    assert "VRIDDHI · LIVE" in c.get("/").text
    with c.websocket_connect("/ws") as ws:
        assert '"mode": "replay"' in ws.receive_text()
    assert c.post("/api/replay/speed?x=120").json()["speed"] == 120


def test_password_lock(day):
    e, _ = day
    c = TestClient(PS.create_app(lambda: e, password="s3cret"), follow_redirects=False)
    assert c.get("/api/state").status_code in (302, 307) and c.get("/health").status_code == 200
    from starlette.websockets import WebSocketDisconnect
    with pytest.raises(WebSocketDisconnect) as locked:
        with c.websocket_connect("/ws") as ws:
            ws.receive_text()
    assert locked.value.code == 4401                       # refused because of the lock, nothing else
    r = c.post("/login", content="pw=wrong", headers={"content-type": "application/x-www-form-urlencoded"})
    assert r.headers["location"] == "/login"
    r = c.post("/login", content="pw=s3cret", headers={"content-type": "application/x-www-form-urlencoded"})
    assert r.status_code == 303 and "vt" in r.cookies
    c.cookies.set("vt", r.cookies["vt"])
    assert c.get("/api/state").status_code == 200


def test_phone_login_flow(monkeypatch):
    saved = {}

    class K:
        def login_url(self): return "https://kite.zerodha.com/connect/login?api_key=x"
        def generate_session(self, rt, api_secret=None): return {"access_token": "tok-" + rt}
    monkeypatch.setattr("pravin_kite.save_token", lambda t: saved.setdefault("t", t))
    monkeypatch.setattr("pravin_kite.load_env", lambda *a, **k: {"KITE_API_SECRET": "s"})
    import pravin_setup as S
    state = {"state": "not_started", "steps": []}
    started = []
    monkeypatch.setattr(S, "load", lambda *a, **k: state)
    monkeypatch.setattr(S, "start_background", lambda *a, **k: started.append(1) or True)
    c = TestClient(PS.create_app(lambda: None, kite_factory=K, password=""), follow_redirects=False)
    assert c.get("/kite/login").headers["location"].startswith("https://kite.zerodha.com/")
    page = c.get("/kite/callback?request_token=abc&status=success").text
    assert "Logged in" in page and saved["t"] == "tok-abc"
    assert started == [1] and "/setup" in page and "setting itself up" in page     # first login starts setup
    state["state"] = "done"
    page = c.get("/kite/callback?request_token=abd&status=success").text
    assert started == [1] and "live desk" in page                                 # later logins do not
    assert "not completed" in c.get("/kite/callback?status=cancelled").text


def test_setup_and_summary_pages(monkeypatch, tmp_path):
    import pravin_setup as S
    st = {"state": "running", "steps": [{"name": "History", "status": "pass", "detail": "NIFTY50 day: 1,500 candles"},
                                        {"name": "Backtests", "status": "waiting", "detail": ""}]}
    monkeypatch.setattr(S, "load", lambda *a, **k: st)
    monkeypatch.setattr(PS, "ROOT", tmp_path)
    c = TestClient(PS.create_app(lambda: None, password=""), follow_redirects=False)
    page = c.get("/setup").text
    assert "http-equiv='refresh'" in page and "1,500 candles" in page and "Run setup" not in page
    assert c.get("/api/setup").json()["steps"][0]["name"] == "History"
    st["state"] = "failed"
    assert "Run setup again" in c.get("/setup").text and "refresh" not in c.get("/setup").text
    monkeypatch.setattr("pravin_kite.load_token", lambda: None)
    assert c.post("/api/setup/run").headers["location"] == "/kite/login"          # no token yet: log in first
    assert "not been built yet" in c.get("/summary").text
    (tmp_path / "dashboard.html").write_text("<h1>summary</h1>")
    assert c.get("/summary").text == "<h1>summary</h1>"


def test_interrupted_setup_is_cleared_on_restart(tmp_path):
    import pravin_setup as S
    p = tmp_path / "setup.json"
    S.save({"state": "running", "steps": [{"name": "History", "status": "pass", "detail": "ok"},
                                          {"name": "Backtests", "status": "waiting", "detail": ""}]}, p)
    assert S.clear_interrupted(p) is True
    st = S.load(p)
    assert st["state"] == "failed" and "restarted" in st["steps"][1]["detail"] and st["steps"][0]["status"] == "pass"
    assert S.clear_interrupted(p) is False


def test_scheduler_runs_each_job_once_at_its_minute():
    from pravin_schedule import trading_calendar
    cal, done = trading_calendar(), set()
    at = lambda d, h, m: datetime(2026, 12, d, h, m, tzinfo=IST)
    assert PS.due_jobs(at(2, 9, 9), done, cal.is_session) == ["preopen"]
    assert PS.due_jobs(at(2, 9, 9), done, cal.is_session) == []            # not twice
    assert PS.due_jobs(at(5, 10, 0), done, cal.is_session) == ["weekly"]   # Saturday
    assert PS.due_jobs(at(6, 8, 50), done, cal.is_session) == []           # Sunday: nothing
    assert "brief" in PS.due_jobs(at(2, 8, 50), done, cal.is_session)


def test_drivers_chart_and_quiet_alerts_over_a_full_day(day):
    e, _ = day
    s = e.state()
    b = next(i for i in s["instruments"] if i["iid"] == "BANKNIFTY")
    assert b["drivers"]["available"] and b["drivers"]["simulated"] and len(b["drivers"]["rows"]) == 10
    assert b["chart"]["bars"] and b["chart"]["cpr"][0] <= b["chart"]["cpr"][1]
    assert {"CPR top", "PDH", "Pivot"} <= {l["name"] for l in b["chart"]["lines"]}
    drivers = [a for a in s["alerts"] if a["kind"] == "driver"]
    assert 1 <= len(drivers) <= 8                                    # signal, not noise
    import json
    json.dumps(s)                                                    # plain numbers only: the API must serialise


def test_setup_alert_carries_a_drivers_line(day):
    e, _ = day
    w = e.watchers["BANKNIFTY"]
    a = Alert("drv-setup", "setup", "NIFTY BANK: test", datetime(2026, 11, 30, 11, 0, tzinfo=IST),
              {"instrument": "BANKNIFTY", "side": "long", "entry": 1.0, "stop": 0.5, "target": 2.0, "qty": 30,
               "setup": "CPR-NARROW-OPEN", "validated": False})
    assert "Drivers:" in e._alert(w, a).text


def test_password_login_returns_to_the_zerodha_link():
    c = TestClient(PS.create_app(lambda: None, password="pw1"), follow_redirects=False)
    assert c.get("/kite/login").headers["location"] == "/login?next=/kite/login"
    assert 'value="/kite/login"' in c.get("/login?next=/kite/login").text
    r = c.post("/login", content="pw=pw1&next=%2Fkite%2Flogin", headers={"content-type": "application/x-www-form-urlencoded"})
    assert r.headers["location"] == "/kite/login"
    r = c.post("/login", content="pw=pw1&next=https%3A%2F%2Fevil.example", headers={"content-type": "application/x-www-form-urlencoded"})
    assert r.headers["location"] == "/"                                           # never an outside address
    c2 = TestClient(PS.create_app(lambda: None, password="pw1"), follow_redirects=False)
    assert "not completed" in c2.get("/kite/callback?status=cancelled").text       # Zerodha's return is not blocked
