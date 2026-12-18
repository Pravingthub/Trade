from datetime import date, datetime, time, timedelta

import pandas as pd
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
    assert '<span class="brand">VRIDDHI</span>' in c.get("/").text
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
    assert PS.due_jobs(at(2, 9, 9), done, cal.is_session) == ["news", "preopen"]   # 09:00 news caught up
    assert PS.due_jobs(at(2, 9, 9), done, cal.is_session) == []            # not twice
    assert PS.due_jobs(at(2, 9, 11), done, cal.is_session) == ["live"]     # 09:10, a minute late: still runs
    assert PS.due_jobs(at(2, 9, 29), done, cal.is_session) == []           # 10 minutes is the limit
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


def test_live_desk_waits_for_the_first_day_download():
    import pandas as pd

    class Store:
        def __init__(self, n): self.n = n
        def load(self, iid, interval): return pd.DataFrame({"close": range(self.n)})

    class Setup:
        def __init__(self, state): self.state = state
        def load(self): return {"state": self.state}
    assert PS.live_ready(Setup("running"), Store(500)) is False      # setup still downloading
    assert PS.live_ready(Setup("done"), Store(0)) is False           # no history yet
    assert PS.live_ready(Setup("done"), Store(500)) is True
    assert PS.live_ready(Setup("failed"), Store(500)) is True        # e.g. only NSE files failed


def test_mid_day_start_catches_up_without_telegram():
    e, ticks = PS.replay_engine()
    day = e.watchers["NIFTY50"].day
    sent = []

    class TG:
        def notify(self, *a, **k): sent.append(a)
    e.tg = TG()
    import pandas as pd

    import pravin_live as L
    from pravin_api import Service, make_provider
    s = Service(make_provider("fixture"))
    b5 = s.p.get_historical_candles("NIFTY50", "5minute")
    b5 = b5[b5.index.tz_convert(PS.IST).date == day].iloc[:36]          # 9:15 to 12:15
    calls = []
    orig = L.route
    L.route = lambda *a, **k: calls.append(a)
    try:
        n = e.catch_up({"NIFTY50": b5, "NOT_WATCHED": pd.DataFrame()})
    finally:
        L.route = orig
    assert n == 36 and e.caught_up == {"NIFTY50": 36}
    w = e.watchers["NIFTY50"]
    assert len(w.builder.done) >= 35 and w.opened                       # chart and opening case are filled in
    assert e.prices["NIFTY50"]["open"] == b5.iloc[0].open               # the real 9:15 open, not the start price
    assert calls == [] and sent == []                                    # nothing old goes to Telegram
    assert all(a.text.startswith("⏪") for a in e.alerts)
    assert all(a.status == "missed" for a in e.alerts if a.kind == "setup")
    assert e.tg is not None and e.catching_up is False                  # live alerts work again afterwards


def test_todays_bars_keeps_only_finished_candles():
    from datetime import datetime as DT

    class K:
        def historical_data(self, tok, s, e, iv):
            return [{"date": DT(2026, 12, 3, 9, 15) + PS.timedelta(minutes=5 * k), "open": 1, "high": 2, "low": 0.5,
                     "close": 1.5, "volume": 0} for k in range(40)]
    now = DT(2026, 12, 3, 12, 2, tzinfo=PS.IST)
    out = PS.todays_bars(K(), {1: ("index", "NIFTY50"), 2: ("future", "NIFTYFUT")}, now)
    assert list(out) == ["NIFTY50"] and out["NIFTY50"].index[-1].strftime("%H:%M") == "11:55"
    assert PS.todays_bars(K(), {1: ("index", "NIFTY50")}, DT(2026, 12, 3, 9, 16, tzinfo=PS.IST)) == {}


def test_lab_page(monkeypatch, tmp_path):
    import pravin_lab as LAB
    monkeypatch.setattr(LAB, "RESULTS_DIR", tmp_path)
    c = TestClient(PS.create_app(lambda: None, password=""))
    assert "has not run yet" in c.get("/lab").text
    (tmp_path / "lab_NIFTY50.md").write_text("# Strategy lab: NIFTY50\n| a <b> |")
    page = c.get("/lab").text
    assert "Strategy lab: NIFTY50" in page and "&lt;b&gt;" in page


def test_desk_installs_as_a_phone_app_without_caching_live_data():
    c = TestClient(PS.create_app(lambda: None, password="pw1"), follow_redirects=False)
    m = c.get("/manifest.webmanifest")                     # reachable before the desk password (browsers need it)
    assert m.status_code == 200 and m.json()["display"] == "standalone" and m.json()["start_url"] == "/"
    sizes = {i["sizes"] for i in m.json()["icons"]}
    assert {"192x192", "512x512"} <= sizes
    for i in m.json()["icons"]:
        r = c.get(i["src"])
        assert r.status_code == 200 and r.content[:8] == b"\x89PNG\r\n\x1a\n"
    sw = c.get("/sw.js")
    assert sw.status_code == 200 and "javascript" in sw.headers["content-type"]
    assert 'mode !== "navigate"' in sw.text and "caches" not in sw.text        # never serves stale prices
    assert c.get("/").status_code in (302, 303, 307)                           # the desk itself still needs the password
    page = (PS.ROOT / "live_template.html").read_text()
    assert 'rel="manifest"' in page and "serviceWorker" in page


def test_market_closed_shows_the_last_session(tmp_path):
    import json

    import pravin_kite as K
    from test_deep import planted_market
    d, i = planted_market(days=320)
    st = K.LocalStore(tmp_path)
    for iid in ("NIFTY50", "BANKNIFTY"):
        st.save(iid, "day", d)
        st.save(iid, "5minute", i)
    e = PS.last_session_engine(st)
    last = i.index[-1].tz_convert(PS.IST).date()
    assert e is not None and e.mode == "review" and e.review_day == last
    s = json.loads(json.dumps(e.state(), default=float))
    assert s["mode"] == "review" and s["review_day"] == str(last)
    assert e.caught_up["NIFTY50"] == 75 and e.watchers["NIFTY50"].opened       # the whole session, played through
    assert not any(a.text.startswith("⏪") for a in e.alerts)
    assert PS.last_session_engine(K.LocalStore(tmp_path / "empty")) is None      # nothing stored yet: no view
    page = (PS.ROOT / "live_template.html").read_text()
    assert "LAST SESSION" in page and "last session" in page


def test_desk_pages_are_never_cached_by_the_phone():
    c = TestClient(PS.create_app(lambda: None, password=""))
    assert c.get("/").headers.get("cache-control") == "no-store"
    assert c.get("/trades").headers.get("cache-control") == "no-store"


def test_what_do_i_do_now_answer():
    e, ticks = PS.replay_engine()
    assert e.state()["action"]["type"] == "none" and "NO NEW CARD" in e.state()["action"]["headline"]
    found = None
    for ts, iid, px, _extra in ticks:
        if iid in e.watchers:
            e.price(iid, ts, px)
        a = e.state()["action"]
        if a["type"] == "trade":
            found = a
            break
    assert found and found["demo"] is True
    o = found["option"]
    assert o["type"] in ("CE", "PE") and o["premium"] > 0 and o["stop"] < o["premium"] and o["qty"] % 65 == 0
    assert found["headline"].startswith("BUY NIFTY") and "exit by 15:15" in found["headline"]
    side = found["index"]["side"]
    assert (o["type"] == "CE") == (side == "long")                      # calls for longs, puts for shorts
    rec = next(r for r in e.alerts if r.id == found["id"])
    assert rec.text.startswith("🟢 DEMO TRADE") and "✅ BUY at:" in rec.text
    e.act(found["id"], "skip")
    assert e.state()["action"]["type"] != "trade" or e.state()["action"]["id"] != found["id"]
    e.mode = "review"
    assert e.state()["action"]["type"] in ("closed", "trade")


def test_desk_buttons_get_a_message_not_a_page(monkeypatch, tmp_path):
    import pravin_journal as J
    import pravin_trades as TR
    monkeypatch.setattr(J, "DB_PATH", tmp_path / "j.db")
    TR.record(J.connect(), "z9", datetime(2026, 12, 9, 10, 0, tzinfo=PS.IST),
              {"instrument": "NIFTY50", "side": "long", "entry": 1.0, "stop": 0.5, "target": 2.0, "qty": 65,
               "option_plan": {"symbol": "NIFTYX", "premium": 100.0, "stop": 80.0, "target": 140.0, "qty": 65, "lot": 65}},
              "x")
    c = TestClient(PS.create_app(lambda: None, password=""))
    r = c.post("/api/trades/z9/took", data={"fill": "101.5"}, headers={"x-desk": "1"})
    assert r.json()["message"].startswith("Logged as taken") and TR.get(J.connect(), "z9")["my_entry"] == 101.5
    page = (PS.ROOT / "live_template.html").read_text()
    assert "[hidden]{display:none!important}" in page and "connect/basket" in page and "navigator.vibrate" in page


def test_live_untested_setups_come_with_full_details_labelled_unproven(day):
    e, _ = day
    w = e.watchers["NIFTY50"]
    e.mode = "live"
    base = {"instrument": "NIFTY50", "side": "long", "entry": 25700.0, "stop": 25640.0, "target": 25820.0, "qty": 65,
            "setup": "CPR-NARROW-OPEN"}
    at = datetime(2026, 11, 30, 10, 0, tzinfo=IST)
    rec = e._alert(w, Alert("u-setup", "setup", "NIFTY: test", at, {**base, "validated": False}))
    assert rec.text.startswith("🟡 UNPROVEN · PAPER TRADE") and "✅ BUY at:" in rec.text and "🛑 STOP:" in rec.text
    act = e._action(at + timedelta(minutes=1), [])
    assert act["type"] == "trade" and act["unproven"] and act["option"]["premium"] > 0
    e.open_sugg.clear()                                  # the first idea has finished: one idea per index at a time
    rec2 = e._alert(w, Alert("v-setup", "setup", "NIFTY: test", at + timedelta(minutes=5), {**base, "validated": True}))
    assert rec2.text.startswith("🟢 TRADE NOW\n") and "NIFTY" in rec2.text


def _live_idea(e, key, at, side="long"):
    w = e.watchers["NIFTY50"]
    e.open_sugg.clear()                                  # the shared demo engine may hold ideas from other tests
    e.mode, e.con = "live", __import__("sqlite3").connect(":memory:")
    e.con.row_factory = __import__("sqlite3").Row
    d = 1 if side == "long" else -1
    data = {"instrument": "NIFTY50", "side": side, "entry": 25700.0, "stop": 25700.0 - d * 60, "target": 25700.0 + d * 120,
            "qty": 65, "setup": "CPR-NARROW-OPEN", "validated": False}
    return e._alert(w, Alert(key, "setup", "NIFTY: test", at, data))


def test_an_untaken_idea_that_reverses_is_called_off_on_desk_and_telegram(day):
    e, _ = day
    sent = []
    e.tg = type("T", (), {"notify": lambda self, text, **k: sent.append(text) or "sent"})()
    at = datetime(2026, 11, 30, 10, 0, tzinfo=IST)
    rec = _live_idea(e, "rev-setup", at)
    sent.clear()
    e._follow("NIFTY50", at + timedelta(minutes=3), 25690.0)                 # small wobble: nothing
    assert not sent and rec.status == "open"
    e._follow("NIFTY50", at + timedelta(minutes=4), 25668.0)                 # 32 of 60 points toward the stop
    assert sent and sent[0].startswith("❌ DON'T TAKE IT: NIFTY")
    a = e._action(at + timedelta(minutes=5), [])
    assert a["type"] == "notice" and a["style"] == "cancel"
    assert e._action(at + timedelta(minutes=9), [])["type"] != "notice"      # the warning card goes away
    e._follow("NIFTY50", at + timedelta(minutes=6), 25660.0)                 # warned once, not every tick
    assert len(sent) == 1


def test_a_taken_trade_gets_an_exit_call_at_the_stop_and_target(day):
    e, _ = day
    sent = []
    e.tg = type("T", (), {"notify": lambda self, text, **k: sent.append(text) or "sent"})()
    at = datetime(2026, 11, 30, 10, 0, tzinfo=IST)
    rec = _live_idea(e, "tk-setup", at, side="short")
    rec.status = "took"
    sent.clear()
    e._follow("NIFTY50", at + timedelta(minutes=30), 25580.0)                # short hit its target
    assert sent and sent[0].startswith("🎯 1st TARGET HIT: BOOK OR RIDE") and "tk-setup" not in str(e.open_sugg)
    rec2 = _live_idea(e, "late-setup", at + timedelta(minutes=40))
    sent.clear()
    e._follow("NIFTY50", at + timedelta(minutes=45), 25830.0)                # target before you got in
    assert rec2.status == "open" and sent[0].startswith("⌛ TOO LATE") and "If you did" in sent[0]


def test_a_closing_warning_at_1510_once_a_day(day):
    e, _ = day
    sent = []
    e.tg = type("T", (), {"notify": lambda self, text, **k: sent.append(text) or "sent"})()
    e.mode, e.catching_up = "live", False
    e._closing(datetime(2026, 11, 30, 15, 9, tzinfo=IST))
    assert not any(r.id.startswith("day-exit") for r in e.alerts)
    e._closing(datetime(2026, 11, 30, 15, 10, 5, tzinfo=IST))
    e._closing(datetime(2026, 11, 30, 15, 11, tzinfo=IST))
    notes = [r for r in e.alerts if r.id.startswith("day-exit")]
    assert len(notes) == 1 and "EXIT BY 15:15" in notes[0].text
    a = e._action(datetime(2026, 11, 30, 15, 11, tzinfo=IST), [])
    assert a["type"] == "notice" and a["style"] == "exit"


def test_the_alert_test_link_survives_the_password_page():
    c = TestClient(PS.create_app(lambda: None, password="pw1"), follow_redirects=False)
    assert c.get("/?test=buy").headers["location"] == "/login?next=/%3Ftest%3Dbuy"
    r = c.post("/login", content="pw=pw1&next=%2F%3Ftest%3Dbuy", headers={"content-type": "application/x-www-form-urlencoded"})
    assert r.headers["location"] == "/?test=buy"
    r = c.post("/login", content="pw=pw1&next=%2F%3Fx%3D%3Cscript%3E", headers={"content-type": "application/x-www-form-urlencoded"})
    assert r.headers["location"] == "/"


def test_big_news_pauses_new_ideas_and_rings_once(day):
    from datetime import timezone
    e, _ = day
    sent = []
    e.tg = type("T", (), {"notify": lambda self, text, **k: sent.append(text) or "sent"})()
    e.mode, e.catching_up, e.events = "live", False, []
    now = datetime(2026, 11, 30, 5, 30, tzinfo=timezone.utc)                       # 11:00 IST
    item = {"id": "n1", "title": "Missile strike near border; Sensex crashes 900 points", "publisher": "ET Markets",
            "impact": "high", "score": 13, "bias": "adverse", "reasons": "geopolitical shock",
            "published_utc": "2026-11-30T05:28:00+00:00"}
    old = {**item, "id": "n0", "published_utc": "2026-11-30T03:00:00+00:00"}       # 2.5 hours old: history
    assert e.on_news([old], now) == 0 and not sent
    assert e.on_news([item], now) == 1 and sent[-1].startswith("📰 BIG NEWS: Missile strike")
    assert e.on_news([item], now) == 0                                               # same headline: once
    a = e._action(now, [])
    assert a["type"] == "notice" and a["style"] == "news"
    rec = _live_idea(e, "news-setup", now + timedelta(minutes=5))
    assert rec.kind == "paused" and "held back" in rec.text and "11:15" in rec.text
    assert e._action(now + timedelta(minutes=6), [])["headline"].startswith("⏸ PAUSED")
    second = {**item, "id": "n2", "title": "War fears deepen", "published_utc": "2026-11-30T05:33:00+00:00"}
    n = len(sent)
    e.on_news([second], now + timedelta(minutes=4))
    assert len(sent) == n                                                            # quiet within 10 minutes
    rec2 = _live_idea(e, "after-setup", now + timedelta(minutes=30))
    assert rec2.kind == "setup"                                                      # pause over


def test_scheduled_event_window_holds_back_ideas(day):
    from datetime import time as T
    e, _ = day
    e.tg = None
    e.mode, e.catching_up = "live", False
    e._news_pause = None
    e.events = [{"name": "RBI policy decision", "impact": "high", "kind": "live", "time": T(10, 0),
                 "pause": (T(9, 45), T(10, 45)), "note": ""}]
    rec = _live_idea(e, "rbi-setup", datetime(2026, 11, 30, 10, 5, tzinfo=IST))
    assert rec.kind == "paused" and "RBI policy decision at 10:00" in rec.text
    e.events = []


def test_context_panel_shows_events_news_and_global(tmp_path):
    import json as _j
    from datetime import timezone

    import pravin_news as N
    ev = tmp_path / "events.csv"
    ev.write_text("# reviewed: 2026-12-06\ndate,time_ist,region,event,impact,verified,source,previous,expected,actual,actual_source\n"
                  "2026-12-08,10:00,IN,RBI monetary policy decision,high,yes,rbi.org.in,,,,\n")
    con = N.connect(tmp_path / "news.db")
    now = datetime(2026, 12, 7, 18, 0, tzinfo=IST)                                  # Monday evening: shows Tuesday
    items = [N.Item("et", "ET Markets", "Missile strike near border", "https://x/1", now.astimezone(timezone.utc)),
             N.Item("et", "ET Markets", "Nifty ends flat", "https://x/2", now.astimezone(timezone.utc))]
    N.store(con, items, "NIFTY50", now)
    con.close()
    gl = tmp_path / "global.json"
    gl.write_text(_j.dumps({"as_of": "2026-12-07", "tone": "risk-off", "shocks": [], "items": [
        {"name": "S&P 500", "value": 6000, "change": -1.1, "unit": "%", "effect": "adverse", "stale": False}]}))
    c = PS.context_panel(now, tmp_path / "news.db", ev, gl, is_session=lambda d: d.weekday() < 5)
    assert c["day"] == "2026-12-08"
    assert any("RBI" in e["line"] and e["pause"] == ["09:45", "10:45"] for e in c["events"])
    assert any("expiry" in e["line"] for e in c["events"])
    assert [n["title"] for n in c["news"]] == ["Missile strike near border"]                 # routine headlines left out
    assert c["global"]["tone"] == "risk-off" and c["calendar"]["checked"]


def test_the_straddle_card_reaches_desk_and_telegram(day):
    e, _ = day
    sent = []
    e.tg = type("T", (), {"notify": lambda self, text, **k: sent.append(text) or "sent"})()
    e.mode, e.catching_up = "live", False
    e.external_notice("straddle", "🟠 PROMISING · PAPER: EXPIRY STRADDLE", "SELL NIFTY 25,700 CE at ₹47.90 · SELL ...")
    assert sent and sent[-1].startswith("🟠 PROMISING · PAPER: EXPIRY STRADDLE")
    a = e._action(datetime.now(IST), [])
    assert a["type"] == "notice" and a["style"] == "straddle"


def test_each_live_idea_saves_what_the_desk_saw(day):
    import json as _json

    import pravin_trades as TR
    e, _ = day
    e.tg, e.events = None, []
    e._news_pause = None
    rec = _live_idea(e, "moment-setup", datetime(2026, 11, 30, 11, 0, tzinfo=IST))
    ctx = _json.loads(TR.get(e.con, rec.id)["context"])
    assert ctx["closes"] and ctx["entry"] == 25700.0 and ctx["vs_cpr"] in ("above CPR", "below CPR", "inside CPR")


def test_health_reaches_the_desk(day):
    e, _ = day
    e.health = [{"name": "Zerodha login", "ok": False, "detail": "not logged in"}]
    assert e.state()["health"][0]["ok"] is False


def test_information_only_when_price_nears_a_key_level(day):
    e, _ = day
    sent = []
    e.tg = type("T", (), {"notify": lambda self, text, **k: sent.append((text, k.get("loud"))) or "sent"})()
    e.mode, e.catching_up, e.events = "live", False, []
    e.alerts.clear()
    w = e.watchers["NIFTY50"]
    w.levels = {"CPR top": 25676.0, "CPR bottom": 25630.0, "PDH": 25803.0, "PDL": 25481.0}
    e._walls = {"NIFTY50": {"Put wall": 25700.0}}
    e._near, e._info_n = {}, {}
    t0 = datetime(2026, 12, 7, 12, 0, tzinfo=IST)
    e._approach(w, "NIFTY50", t0, 25760.0)                                 # far from everything
    assert not sent
    e._approach(w, "NIFTY50", t0 + timedelta(minutes=1), 25705.0)          # 5 pts above the put wall
    text, loud = sent[-1]
    assert text.startswith("ℹ️ <b>NIFTY near Put wall 25,700</b>\nPrice 25,705.00, 5 pts above the Put wall")
    assert "\nNext below: CPR top 25,676\n" in text
    assert loud is False and text.endswith("<i>Information only · no trade</i>") and "No trade yet" not in text
    e._approach(w, "NIFTY50", t0 + timedelta(minutes=2), 25703.0)          # still near: no repeat
    assert len(sent) == 1
    e._approach(w, "NIFTY50", t0 + timedelta(minutes=3), 25680.0)          # now near the CPR top
    assert "CPR top" in sent[-1][0] and "toward short (puts)" in sent[-1][0]
    a = e._action(t0 + timedelta(minutes=3, seconds=5), [])
    assert a["type"] == "notice" and a["style"] == "info"


def test_information_never_hides_a_trade_card(day):
    e, _ = day
    e.tg, e.events = None, []
    e._news_pause = None
    e.alerts.clear()
    t0 = datetime(2026, 11, 30, 11, 0, tzinfo=IST)
    _live_idea(e, "trade-first", t0)
    e._notice(None, t0 + timedelta(seconds=30), "info", "ℹ️ INFORMATION ONLY: x", "y", loud=False)
    assert e._action(t0 + timedelta(seconds=40), [])["type"] == "trade"


def _bars(rows, day=date(2026, 12, 7)):
    """rows: (hh, mm, open, high, low, close) -> a 5-minute frame like the live builder's."""
    idx = pd.DatetimeIndex([datetime.combine(day, time(hh, mm), tzinfo=IST) for hh, mm, *_ in rows])
    return pd.DataFrame([r[2:] for r in rows], index=idx, columns=["open", "high", "low", "close"])


class _CPR:
    top, bottom, pivot = 25675.90, 25629.90, 25652.90


def _today_like():
    """7 Dec: open 25,726.90 above the CPR, opening range 25,688-25,789, low 25,677 at 12:20, then a green candle."""
    return [(9, 15, 25726.9, 25789.2, 25700.0, 25760.0), (9, 20, 25760.0, 25770.0, 25700.0, 25710.0),
            (9, 25, 25710.0, 25720.0, 25688.4, 25700.0), (9, 30, 25700.0, 25740.0, 25695.0, 25730.0),
            (12, 15, 25700.0, 25705.0, 25685.0, 25690.0), (12, 20, 25690.0, 25692.0, 25677.0, 25684.0),
            (12, 25, 25684.0, 25712.0, 25683.0, 25708.0)]


def test_momentum_flags_a_cpr_near_miss_bounce():
    import pravin_server as S
    ev = S.momentum_events(_bars(_today_like()), _CPR, "NIFTY", "LONG_BIAS")
    assert [k for k, *_ in ev] == ["nearmiss-up"]
    _, head, why = ev[0]
    assert head == "ℹ️ INFORMATION ONLY: NIFTY bounced 1.1 pts above the CPR top"
    assert "Low 25,677.00 at 12:20" in why and "needs a touch" in why and "leaning long" in why and "watch only" in why


def test_momentum_quiet_when_the_rule_itself_fires_or_far_away():
    import pravin_server as S
    touched = _today_like()
    touched[5] = (12, 20, 25690.0, 25692.0, 25670.0, 25684.0)                  # a real touch: the tested rule handles it
    assert S.momentum_events(_bars(touched), _CPR, "NIFTY") == []
    far = _today_like()
    far[5] = (12, 20, 25690.0, 25692.0, 25690.0, 25691.0)                      # 14 pts away: not a near miss
    far[4] = (12, 15, 25700.0, 25705.0, 25695.0, 25696.0)
    far[6] = (12, 25, 25691.0, 25712.0, 25690.5, 25708.0)
    assert S.momentum_events(_bars(far), _CPR, "NIFTY") == []
    red = _today_like()
    red[6] = (12, 25, 25690.0, 25692.0, 25680.0, 25682.0)                      # no green candle yet
    assert S.momentum_events(_bars(red), _CPR, "NIFTY") == []


def test_momentum_flags_the_first_opening_range_break_once():
    import pravin_server as S
    rows = _today_like() + [(12, 30, 25708.0, 25795.0, 25705.0, 25792.0)]
    ev = S.momentum_events(_bars(rows), _CPR, "NIFTY")
    assert [k for k, *_ in ev] == ["orbreak-up"] and "broke above the opening-range high 25,789" in ev[0][1]
    rows.append((12, 35, 25792.0, 25800.0, 25790.0, 25798.0))                 # second close above: no repeat
    assert S.momentum_events(_bars(rows), _CPR, "NIFTY") == []


def test_momentum_reaches_the_desk_once_as_amber_information(day):
    e, _ = day
    sent = []
    e.tg = type("T", (), {"notify": lambda self, text, **k: sent.append((text, k.get("loud"))) or "sent"})()
    e.mode, e.catching_up, e.events = "live", False, []
    e.alerts.clear()
    e._mom_bars, e._mom_fired = {}, set()
    w = e.watchers["NIFTY50"]
    saved = (w.builder.done, w.ctx)
    try:
        w.builder.done = [{"ts": ix, "open": r.open, "high": r.high, "low": r.low, "close": r.close}
                          for ix, r in _bars(_today_like()).iterrows()]
        w.ctx = type("C", (), {"cpr": _CPR})()
        t = datetime(2026, 12, 7, 12, 30, 2, tzinfo=IST)
        e._momentum(w, "NIFTY50", t)
        e._momentum(w, "NIFTY50", t + timedelta(seconds=1))                    # same candle: nothing new
        assert len(sent) == 1 and sent[0][1] is False and "bounced 1.1 pts" in sent[0][0]
        a = e._action(t + timedelta(seconds=3), [])
        assert a["type"] == "notice" and a["style"] == "info"
    finally:
        w.builder.done, w.ctx = saved


def test_momentum_mirror_for_a_gap_down_day():
    import pravin_server as S
    rows = [(9, 15, 25600.0, 25610.0, 25540.0, 25560.0), (9, 20, 25560.0, 25590.0, 25550.0, 25580.0),
            (9, 25, 25580.0, 25600.0, 25570.0, 25590.0), (9, 30, 25590.0, 25600.0, 25580.0, 25595.0),
            (11, 0, 25595.0, 25622.0, 25590.0, 25618.0), (11, 5, 25618.0, 25619.0, 25596.0, 25598.0)]
    ev = S.momentum_events(_bars(rows), _CPR, "NIFTY", "SHORT_BIAS")
    assert [k for k, *_ in ev] == ["nearmiss-down"] and "7.9 pts below the CPR bottom" in ev[0][1]


def _why_watcher(e, rows, rank=55.6, label="normal"):
    import dataclasses
    w = e.watchers["NIFTY50"]
    saved = (w.builder.done, w.ctx)
    w.builder.done = [{"ts": ix, "open": r.open, "high": r.high, "low": r.low, "close": r.close}
                      for ix, r in _bars(rows).iterrows()]
    w.ctx = dataclasses.replace(w.ctx, cpr=_CPR(), width_pct_rank=rank, width_label=label)
    return w, saved


def test_no_trade_box_explains_today(day):
    import pravin_server as S
    e, _ = day
    w, saved = _why_watcher(e, _today_like())
    try:
        b = S.why_no_trade(w, 25740.0, datetime(2026, 12, 7, 14, 40, tzinfo=IST), "next: Tue 08 Dec")
        assert b["title"] == "NIFTY" and b["lines"][0].startswith("Price 25,740.00 · 64 pts above the CPR top 25,676")
        assert "inside the morning range (25,688–25,789)" in b["lines"][0]
        assert b["lines"][1].startswith("Day type · ") and "20-day average" in b["lines"][1]
        r = " | ".join(b["rules"])
        assert "Inside-break: off · opened above the CPR" in r and "rank 56; needs 20 or less" in r
        assert "low 25,677.00 at 12:20, 1.1 pts short of the touch" in r
        assert b["now"].startswith("Now · after 14:30") and "next: Tue 08 Dec" in b["tested"]
        mid = S.why_no_trade(w, 25740.0, datetime(2026, 12, 7, 13, 0, tzinfo=IST))
        assert "a dip that touches 25,676 and closes back above it" in mid["now"]
    finally:
        w.builder.done, w.ctx = saved


def test_no_trade_box_calls_a_sideways_day(day):
    import pravin_server as S
    e, _ = day
    rows = [(9, 15, 25726.9, 25789.2, 25700.0, 25760.0), (9, 20, 25760.0, 25770.0, 25700.0, 25710.0),
            (9, 25, 25710.0, 25720.0, 25688.4, 25700.0), (9, 30, 25700.0, 25740.0, 25695.0, 25730.0),
            (9, 35, 25730.0, 25760.0, 25720.0, 25750.0)]
    w, saved = _why_watcher(e, rows)
    try:
        b = S.why_no_trade(w, 25750.0, datetime(2026, 12, 7, 9, 40, tzinfo=IST))
        assert "Sideways: every 5-min close since 09:30" in b["lines"][1]
    finally:
        w.builder.done, w.ctx = saved


def test_no_trade_card_carries_the_explanation(day):
    e, _ = day
    e.mode, e.events, e.alerts = "live", [], e.alerts
    e.alerts.clear()
    e._news_pause = None
    w, saved = _why_watcher(e, _today_like())
    p0 = dict(e.prices.get("NIFTY50") or {})
    try:
        e.prices["NIFTY50"] = {"open": 25726.9, "price": 25740.0}
        e._exp_note = {date(2026, 12, 7): "next: Tue 08 Dec"}
        a = e._action(datetime(2026, 12, 7, 14, 40, tzinfo=IST), [])
        assert a["type"] == "none" and a["headline"] == "NO NEW CARD RIGHT NOW · here's what the desk is watching"
        assert any(b["title"] == "NIFTY" and "1.1 pts short" in " ".join(b["rules"]) for b in a["why"])
    finally:
        w.builder.done, w.ctx = saved
        e.prices["NIFTY50"] = p0


def test_before_login_summary_lists_missed_setups_and_says_dont_chase(day):
    e, _ = day
    e.alerts.clear()
    t = datetime(2026, 12, 7, 10, 20, tzinfo=IST)
    e.alerts.appendleft(PS.AlertRec("m1", "setup", "⏪ x", t.isoformat(), "BANKNIFTY",
                                    {"name": "CPR test and rejection", "side": "long", "entry": 64210.5, "validated": False},
                                    "missed"))
    head, why = e.missed_summary(datetime(2026, 12, 7, 11, 16, tzinfo=IST))
    assert head == "⏪ Before the desk started (09:15–11:16)"
    assert "NIFTY: nothing fired" in why
    assert "BANKNIFTY: CPR test and rejection fired at 10:20, long (CE) at 64,210.50 (UNPROVEN, missed)" in why
    assert "Don't chase" in why


def test_compact_no_trade_lines(day):
    import pravin_server as S
    e, _ = day
    w, saved = _why_watcher(e, _today_like())
    try:
        b = S.why_no_trade(w, 25834.15, datetime(2026, 12, 7, 15, 19, tzinfo=IST))
        assert b["head"].startswith("25,834 · 158 above CPR · above morning range · ")
        assert b["brief"] == ("Rules: inside-break off (opened above) · narrow-CPR off (width normal) · "
                              "rejection missed by 1.1 pts (12:20)")
        assert b["watch"] == ""
        mid = S.why_no_trade(w, 25740.0, datetime(2026, 12, 7, 13, 0, tzinfo=IST))
        assert mid["watch"].startswith("a dip that touches 25,676")
        e._exp_note = {date(2026, 12, 7): "The paper expiry straddle runs on expiry days only (next: Tue 08 Dec)"}
        assert e._now_short(datetime(2026, 12, 7, 15, 19, tzinfo=IST)) == (
            "Now: after 14:30, no new entries; flat by 15:15. Next tested idea: expiry straddle, Tue 08 Dec (paper).")
    finally:
        w.builder.done, w.ctx = saved


def test_stance_weakening_after_a_close_below_the_opening_range(day):
    import pravin_server as S
    e, _ = day
    w, saved = _why_watcher(e, _today_like())           # 12:20 closed 25,684, below the opening-range low 25,688.40
    st0 = w.stance.stance
    try:
        w.stance.stance = "LONG_BIAS"
        rows = _today_like()[:6]                         # last finished candle: 12:20, close 25,684
        w.builder.done = [{"ts": ix, "open": r.open, "high": r.high, "low": r.low, "close": r.close}
                          for ix, r in _bars(rows).iterrows()]
        msg = S.stance_weakening(w)
        assert msg.startswith("Weakening: the 12:20 candle closed at 25,684.00, below the opening-range low 25,688.40")
        assert "closes back above 25,688" in msg
        w.builder.done = [{"ts": ix, "open": r.open, "high": r.high, "low": r.low, "close": r.close}
                          for ix, r in _bars(_today_like()).iterrows()]   # 12:25 closed back above: no warning
        assert S.stance_weakening(w) == ""
        w.stance.stance = "NEUTRAL"
        assert S.stance_weakening(w) == ""
    finally:
        w.stance.stance = st0
        w.builder.done, w.ctx = saved


def test_level_reaction_cards_are_not_held_back_by_a_news_pause(day):
    import pravin_live as L
    e, _ = day
    e.mode, e.catching_up, e.tg = "live", False, None
    e._paused = lambda at: "Fed headline at 11:07, new ideas paused until 11:46"
    w = e.watchers["BANKNIFTY"]
    t = datetime(2026, 12, 9, 11, 20, tzinfo=IST)
    a = L.Alert("setup-LR-break_down-CPR bottom-1120", "setup", "BANKNIFTY: LEVEL REACTION (untested idea, your call): x", t)
    a.data = {"instrument": "BANKNIFTY", "side": "short", "entry": 64233.0, "stop": 64300.0, "target": 64098.0, "qty": 30,
              "setup": "LR-break_down", "validated": False, "kind": "future", "name": "Level reaction", "reaction": True}
    rec = e._alert(w, a)
    assert rec.kind == "setup" and rec.status == "open" and "News pause active" in rec.text
    b = L.Alert("setup-CPR-REJECTION", "setup", "BANKNIFTY: a normal setup", t)
    b.data = {**a.data, "reaction": False, "setup": "CPR-REJECTION"}
    assert e._alert(w, b).kind == "paused"                      # ordinary setups are still held back


def test_big_money_line_marks_each_item_with_or_against():
    import pravin_server as SV
    d = {"indices": {"NIFTY50": {"futures": {"available": True, "buildup": "short build-up"},
                                 "chain": {"available": True, "pcr": 0.7, "fresh_call_writing": 25500, "fresh_put_writing": None}}},
         "fii": {"available": True, "fut_long_pct": 30.0}}
    t, info = SV.big_money_line(d, "NIFTY50", -1)
    assert t.startswith("Big money (with you):") and "✓ futures short build-up" in t and "✓ PCR 0.70" in t
    assert "fresh writing calls 25,500" in t and info["score"] == 3
    t, info = SV.big_money_line(d, "NIFTY50", 1)
    assert "against you" in t and info["score"] == -3
    assert SV.big_money_line({}, "NIFTY50", 1) == ("", {})


def test_took_and_exit_work_from_another_thread_and_errors_come_back_as_messages(monkeypatch, tmp_path):
    """9 Dec: 'I took it' said 'could not reach the server' because the live journal connection was made in
    the thread that built the desk and the button was answered in another."""
    import threading

    import pravin_journal as J
    import pravin_trades as TR
    monkeypatch.setattr(J, "DB_PATH", tmp_path / "j.db")
    box = {}
    th = threading.Thread(target=lambda: box.update(con=J.connect()))     # made in a worker thread, like the live desk
    th.start()
    th.join()
    TR.record(box["con"], "t1", datetime(2026, 12, 9, 13, 0, tzinfo=PS.IST),
              {"instrument": "BANKNIFTY", "side": "short", "entry": 64308.0, "stop": 64394.0, "target": 64238.0, "qty": 30,
               "option_plan": {"symbol": "BANKNIFTY26DEC64300PE", "premium": 854.95, "stop": 812.58, "target": 889.27,
                               "qty": 30, "lot": 30}}, "x")
    assert TR.decide(box["con"], "t1", "took", fill=850.0).startswith("Logged as taken")   # used from this thread
    c = TestClient(PS.create_app(lambda: None, password=""))
    r = c.post("/api/trades/t1/close", data={"exit": "880"}, headers={"x-desk": "1"})
    assert r.json()["message"].startswith("Recorded: sold at ₹880.00")
    monkeypatch.setattr(TR, "decide", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("guard says stop")))
    r = c.post("/api/trades/zz/took", headers={"x-desk": "1"})
    assert r.status_code == 200 and r.json()["message"] == "Not recorded: guard says stop"
    page = (PS.ROOT / "live_template.html").read_text()
    assert "I exited" in page and "LEVEL REACTION · your call" in page


def test_every_idea_today_stays_listed_for_marking_later():
    import pravin_journal as J
    import pravin_trades as TR
    e = PS.Engine({}, "live", con=J.connect(":memory:"))
    now = datetime(2026, 12, 9, 13, 40, tzinfo=PS.IST)
    for k, (sid, sym) in enumerate((("a1", "BANKNIFTY26DEC64300PE"), ("a2", "NIFTY26DEC25700CE"))):
        TR.record(e.con, sid, now - timedelta(minutes=40 - 10 * k),
                  {"instrument": "BANKNIFTY", "side": "short", "entry": 64308.0, "stop": 64394.0, "target": 64238.0, "qty": 30,
                   "setup": "LR-break_down", "name": "Level reaction: broke below Pivot",
                   "option_plan": {"symbol": sym, "premium": 854.95, "stop": 812.58, "target": 889.27, "qty": 30, "lot": 30}}, "x")
    TR.record(e.con, "old", now - timedelta(days=1), {"instrument": "NIFTY50", "side": "long", "entry": 1.0, "stop": 0.5,
                                                       "target": 2.0, "qty": 1}, "x")
    got = e.ideas(now)
    assert [x["id"] for x in got] == ["a2", "a1"] and got[1]["opt_symbol"] == "BANKNIFTY26DEC64300PE"
    TR.decide(e.con, "a1", "took", fill=850.0)
    assert next(x for x in e.ideas(now) if x["id"] == "a1")["my_entry"] == 850.0
    page = (PS.ROOT / "live_template.html").read_text()
    assert 'href="/ideas"' in page and "ideascard" not in page          # its own page, off the desk


def test_a_taken_trade_never_blocks_the_top_of_the_desk():
    import pravin_journal as J
    import pravin_trades as TR
    e = PS.Engine({}, "live", con=J.connect(":memory:"))
    now = datetime(2026, 12, 9, 13, 50, tzinfo=PS.IST)
    TR.record(e.con, "p1", now - timedelta(minutes=5),
              {"instrument": "BANKNIFTY", "side": "short", "entry": 64308.0, "stop": 64394.0, "target": 64238.0, "qty": 30,
               "setup": "LR-break_down", "name": "Level reaction: broke below Pivot",
               "option_plan": {"symbol": "BANKNIFTY26DEC64300PE", "premium": 854.95, "stop": 812.58, "target": 889.27,
                               "qty": 30, "lot": 30}}, "x")
    TR.decide(e.con, "p1", "took", fill=850.0)
    assert e._action(now, [])["type"] != "position"          # taken trades live on the ideas page, not on top


def test_ideas_from_before_a_restart_are_kept_and_everything_is_markable(day):
    """9 Dec: the ideas list showed 2 of the day's 8 cards. Cards replayed after a restart are now recorded too
    (same id, so anything you marked is kept), a skipped idea can be marked taken, and 'I exited' works from any row."""
    import pravin_journal as J
    import pravin_trades as TR
    e, _ = day
    w = e.watchers["NIFTY50"]
    con0, mode0 = e.con, e.mode
    e.con, e.mode, e.catching_up = J.connect(":memory:"), "live", True
    try:
        at = datetime(2026, 12, 9, 11, 5, tzinfo=IST)
        base = {"instrument": "NIFTY50", "side": "short", "entry": 25900.0, "stop": 25930.0, "target": 25850.0, "qty": 65,
                "setup": "LR-break_down", "name": "Level reaction: broke below Cam L3", "reaction": True}
        rec = e._alert(w, Alert("setup-LR-x-1105", "setup", "NIFTY: card", at, dict(base)))
        e.catching_up = False
        rows = e.ideas(at)
        assert [r["id"] for r in rows] == [rec.id] and rows[0]["status"] == "open" and rows[0]["replayed"] == 1
        assert rows[0]["opt_symbol"] and rows[0]["opt_premium"] > 0                    # option priced (estimated)
        assert TR.decide(e.con, rec.id, "skip") == "Logged as skipped."
        assert TR.decide(e.con, rec.id, "took", fill=120.0).startswith("Logged as taken")   # changed my mind
        assert TR.close_mine(e.con, rec.id, 150.0).startswith("Recorded: sold at ₹150.00")
        e.catching_up = True                                                             # a second restart: marks survive
        e._alert(w, Alert("setup-LR-x-1105", "setup", "NIFTY: card", at, dict(base)))
        e.catching_up = False
        r = e.ideas(at)[0]
        assert r["status"] == "took" and r["my_exit"] == 150.0
        # a taken trade never blocks the top: a fresh card still shows there
        e.con.execute("UPDATE suggestions SET my_net=NULL WHERE id=?", (rec.id,))
        e._alert(w, Alert("u2", "setup", "NIFTY: new", at + timedelta(minutes=10), {**base, "validated": False}))
        act = e._action(at + timedelta(minutes=11), [])
        assert act["type"] != "position"
    finally:
        e.con, e.mode, e.catching_up = con0, mode0, False
    c = TestClient(PS.create_app(lambda: None, password=""))
    page = c.get("/ideas").text
    assert "I exited" in page and "/api/ideas" in page
    assert c.get("/api/ideas?day=2026-12-09").json()["day"] == "2026-12-09"


def test_ideas_stay_after_the_close(monkeypatch, tmp_path):
    import pravin_journal as J
    import pravin_trades as TR
    monkeypatch.setattr(J, "DB_PATH", tmp_path / "j.db")
    at = datetime(2026, 12, 9, 13, 45, tzinfo=PS.IST)
    TR.record(J.connect(), "c1", at, {"instrument": "NIFTY50", "side": "long", "entry": 1.0, "stop": 0.5, "target": 2.0, "qty": 1}, "x")
    e = PS.Engine({}, "review", con=J.connect(":memory:"))               # the desk after 15:30
    assert [x["id"] for x in e.ideas(at.replace(hour=16, minute=30))] == ["c1"]


def test_an_opposite_card_says_exit_the_earlier_one_and_every_card_gets_a_verdict(day):
    e, _ = day
    e.open_sugg.clear()
    w = e.watchers["NIFTY50"]
    mode0 = e.mode
    e.mode = "live"
    try:
        at = datetime(2026, 12, 10, 11, 30, tzinfo=IST)
        base = {"instrument": "NIFTY50", "entry": 25870.0, "qty": 65, "setup": "LR-break_up", "reaction": True,
                "name": "Level reaction: broke above S1"}
        ce = e._alert(w, Alert("ce1", "setup", "NIFTY: ce", at, {**base, "side": "long", "stop": 25847.0, "target": 25908.0}))
        e.open_sugg[ce.id] = dict(ce.data)
        ce.status = "took"
        first = e._alert(w, Alert("pe0", "setup", "NIFTY: pe", at + timedelta(minutes=5),
                                  {**base, "side": "short", "entry": 25865.0, "stop": 25880.0, "target": 25800.0,
                                   "name": "Level reaction: was rejected at R1"}))
        assert first.kind == "linked"                              # the first reversal: a warning on the CE you took
        assert any(r.kind == "notice" and "REVERSAL: CONSIDER EXITING" in r.text for r in e.alerts)
        pe = e._alert(w, Alert("pe1", "setup", "NIFTY: pe", at + timedelta(minutes=10),
                               {**base, "side": "short", "entry": 25860.0, "stop": 25880.0, "target": 25800.0,
                                "name": "Level reaction: broke below Pivot"}))
        v = pe.data["verdict"]
        assert v["reverse"]["id"] == ce.id and "EXIT IT FIRST" in v["warnings"][0]
        assert pe.text.splitlines()[1] == v["headline"]
        assert any(r.kind == "exit" and "OPPOSITE SIGNAL: EXIT" in r.text for r in e.alerts) or \
            any("OPPOSITE SIGNAL" in (getattr(r, "text", "") or "") for r in e.alerts)
    finally:
        e.mode = mode0


def test_a_silent_feed_reconnects_by_itself_at_most_three_times(tmp_path):
    sent, exits = [], []

    class TG:
        def notify(self, text, **k):
            sent.append(text)

    class Kite:
        def profile(self):
            return {}

    class BadKite:
        def profile(self):
            raise type("TokenException", (Exception,), {})("Incorrect `api_key` or `access_token`.")
    f = tmp_path / "r.json"
    t0 = datetime(2026, 12, 11, 13, 53, tzinfo=PS.IST)
    assert PS.feed_recover(BadKite(), TG(), "https://x", t0, f, exits.append) == "login"
    assert "Zerodha login is no longer valid" in sent[-1] and exits == []
    assert PS.feed_recover(Kite(), TG(), "https://x", t0 + timedelta(minutes=1), f, exits.append) == "waiting"
    for k in range(3):
        assert PS.feed_recover(Kite(), TG(), "https://x", t0 + timedelta(minutes=11 * (k + 1)), f, exits.append) == "restart"
    assert exits == [75, 75, 75] and "3 of 3" in sent[-1]
    assert PS.feed_recover(Kite(), TG(), "https://x", t0 + timedelta(minutes=60), f, exits.append) == "gave up"
    assert "3 automatic reconnects didn't fix it" in sent[-1] and len(exits) == 3


def test_the_ema21_trail_tells_you_when_to_exit_a_taken_trade(day):
    import pandas as pd
    e, _ = day
    e.open_sugg.clear()
    w = e.watchers["NIFTY50"]
    mode0 = e.mode
    e.mode = "live"
    try:
        at = datetime(2026, 12, 10, 12, 45, tzinfo=IST)
        rec = e._alert(w, Alert("pe-trail", "setup", "NIFTY: pe", at,
                                {"instrument": "NIFTY50", "side": "short", "entry": 25800.0, "stop": 25830.0, "target": 25760.0,
                                 "qty": 65, "reaction": True, "name": "Level reaction: broke below PDL"}))
        e.open_sugg[rec.id] = {**rec.data, "id": rec.id}
        rec.status = "took"
        bars = pd.DataFrame({"open": [1.0, 1.0], "high": [1.0, 1.0], "low": [1.0, 1.0], "close": [1.0, 1.0]},
                            index=pd.DatetimeIndex([at, at + timedelta(minutes=30)]))
        w.builder.frame = lambda: bars
        w.indicators_now = lambda: {"close": 25750.0, "ema21": 25770.0}            # still below EMA 21: ride on
        e._follow("NIFTY50", at + timedelta(minutes=31), 25755.0)                    # past the 1st target 25,760
        assert rec.id in e.riding and any("1st TARGET HIT: BOOK OR RIDE" in r.text for r in e.alerts)
        w.indicators_now = lambda: {"close": 25775.0, "ema21": 25768.0}            # a close back above EMA 21
        e._follow("NIFTY50", at + timedelta(minutes=36), 25776.0)
        assert any("TRAIL EXIT: SELL NOW" in r.text and "back above EMA 21 (25,768)" in r.text for r in e.alerts)
        assert rec.id not in e.riding
        n = len(e.alerts)
        e._follow("NIFTY50", at + timedelta(minutes=41), 25780.0)
        assert len(e.alerts) == n                                                    # said once
    finally:
        e.mode = mode0


def test_the_desk_checks_itself_at_the_end_of_the_day(day):
    """14 Dec: 'every now and then I have to find something and ask you to fix it.' The desk now reports its own
    problems: a late start, feed gaps, unmarked cards, big moves with no card, choppy stance, recovered errors."""
    import pravin_problems as PB
    e, _ = day
    now = datetime(2026, 12, 14, 15, 25, tzinfo=IST)
    e.first_tick = now.replace(hour=13, minute=50)
    e.feed_gaps = [(now.replace(hour=13, minute=51), 3600.0)]
    PB.reset()
    PB.note("indicator line failed", ValueError("boom"))
    PB.LOG[-1] = (now, *PB.LOG[-1][1:])
    t = PS.desk_check(e, now)
    assert t.startswith("🩺 Desk check, Mon 14 Dec:") and "thing(s) to look at" in t
    assert "went live only at 13:50" in t and "longest was 60 min from 13:51" in t
    assert "indicator line failed x1" in t and "forward this message to Claude" in t
    PB.reset()


def test_one_idea_per_index_a_reversal_warns_the_running_idea_instead_of_a_new_card(day):
    """14 Dec 12:35 NIFTY CE (broke above Weekly pivot) then 12:40 NIFTY PE (rejected at Weekly CPR top)."""
    e, _ = day
    e.open_sugg.clear()
    w = e.watchers["NIFTY50"]
    mode0 = e.mode
    e.mode = "live"
    try:
        at = datetime(2026, 12, 14, 12, 35, tzinfo=IST)
        base = {"instrument": "NIFTY50", "qty": 65, "reaction": True}
        ce = e._alert(w, Alert("ce", "setup", "NIFTY: ce", at, {**base, "side": "long", "entry": 25888.85, "stop": 25841.28,
                                                                   "target": 25903.35, "name": "Level reaction: broke above Weekly pivot"}))
        assert ce.kind == "setup"
        e.open_sugg[ce.id] = {**ce.data, "id": ce.id}
        same = e._alert(w, Alert("ce2", "setup", "NIFTY: ce2", at + timedelta(minutes=3),
                                 {**base, "side": "long", "entry": 25895.0, "stop": 25880.0, "target": 25930.0,
                                  "name": "Level reaction: broke above R1"}))
        assert same.kind == "linked" and "same direction" in same.text
        pe = e._alert(w, Alert("pe", "setup", "NIFTY: pe", at + timedelta(minutes=5),
                               {**base, "side": "short", "entry": 25884.10, "stop": 25907.27, "target": 25865.17,
                                "name": "Level reaction: was rejected at Weekly CPR top"}))
        assert pe.kind == "linked" and "reversal warning" in pe.text
        assert any(r.kind == "notice" and "REVERSAL against the 12:35" in r.text for r in e.alerts)
        assert e.open_sugg[ce.id]["challenged"]
        pe2 = e._alert(w, Alert("pe2", "setup", "NIFTY: pe2", at + timedelta(minutes=15),
                                {**base, "side": "short", "entry": 25860.0, "stop": 25880.0, "target": 25800.0,
                                 "name": "Level reaction: broke below CPR top"}))
        assert pe2.kind == "setup"                                  # the reversal held: now a normal card
        e.open_sugg[pe2.id] = {**pe2.data, "id": pe2.id, "challenged": True}   # then the PE itself is warned
        pe3 = e._alert(w, Alert("pe3", "setup", "NIFTY: pe3", at + timedelta(minutes=25),
                                {**base, "side": "short", "entry": 25850.0, "stop": 25870.0, "target": 25800.0,
                                 "name": "Level reaction: broke below S1"}))
        assert pe3.kind == "linked"                  # 18 Dec: no second PE on top of a failing PE
    finally:
        e.mode = mode0


def test_every_follow_up_of_a_card_reaches_telegram(day):
    """18 Dec audit: OPPOSITE SIGNAL: EXIT and a later STOP HIT shared one Telegram key; the stop was dropped."""
    e, _ = day

    class TG:
        def __init__(self): self.keys = []
        def notify(self, text, loud, key=None, **kw):
            if key in self.keys:
                return "duplicate"
            self.keys.append(key)
            return "sent"
    tg0, e.tg = e.tg, TG()
    try:
        rec = next(r for r in e.alerts if r.kind == "setup")
        at = datetime(2026, 12, 18, 11, 50, tzinfo=IST)
        e._notice(rec, at, "exit", "🔁 OPPOSITE SIGNAL: EXIT", "x")
        e._notice(rec, at + timedelta(minutes=30), "exit", "🛑 STOP HIT: EXIT NOW", "y")
        e._notice(rec, at + timedelta(minutes=31), "exit", "🛑 STOP HIT: EXIT NOW", "y")   # a repeat stays one
        assert len(e.tg.keys) == 2
    finally:
        e.tg = tg0


def test_card_details_drop_the_futures_size_that_contradicts_the_option_size():
    import re as _re
    txt = ("LONG, stance x. Stop 1 · target 2. Underlying risk 39.90 points. Size: NO TRADE (one lot risks ₹2,594, "
           "above the ₹1,000 budget). Option way: BUY")
    out = _re.sub(r" ?Size: (NO TRADE \([^)]*\)|\d+ lot\(s\), ₹[\d,]+ risk)\.", "", txt)
    assert "NO TRADE" not in out and "Option way" in out
    import inspect
    assert "Size: (NO TRADE" in inspect.getsource(PS.Engine._alert)


def test_the_no_card_box_says_what_actually_makes_the_next_card(day):
    """15 Dec: 'both are below CPR, why no trade?' The box talked about the old CPR rules only."""
    e, _ = day
    e.open_sugg.clear()
    w = e.watchers["NIFTY50"]
    now = datetime(2026, 12, 15, 10, 30, tzinfo=IST)
    px = float(w.builder.frame()["close"].iloc[-1]) if len(w.builder.frame()) else 25800.0
    out = e._watching(w, "NIFTY50", px, now)
    assert out["next"].startswith("Next card: a ") and ("(PE)" in out["next"] or "(CE)" in out["next"])
    at = now - timedelta(minutes=20)
    mode0, e.mode = e.mode, "live"
    rec = e._alert(w, Alert("run-pe", "setup", "NIFTY: pe", at, {"instrument": "NIFTY50", "side": "short", "entry": px,
                                                                 "stop": px + 20, "target": px - 40, "qty": 65, "reaction": True,
                                                                 "name": "Level reaction: broke below CPR bottom"}))
    e.open_sugg[rec.id] = {**rec.data, "id": rec.id}
    out = e._watching(w, "NIFTY50", px, now)
    assert out["running"].startswith("PE idea from 10:10 (Level reaction: broke below CPR bottom) is still running")
    assert "next" not in out
    e.open_sugg.clear()
    e.mode = mode0


def test_the_levels_panel_shows_the_next_support_and_resistance_beyond_s2_r2(day):
    """16 Dec: NIFTY fell through S2 and the panel showed nothing below it."""
    e, _ = day
    w = e.watchers["NIFTY50"]
    vals = sorted(v for k, v in w.more_levels().items() if k not in w.levels)
    px = vals[len(vals) // 2] + 0.5
    got = PS.next_levels(w, px)
    above, below = [x for x in got if x["price"] > px], [x for x in got if x["price"] < px]
    assert 1 <= len(above) <= 3 and 1 <= len(below) <= 3
    assert below[0]["price"] == max(v for v in vals if v < px)                # the nearest support first
    assert all(x["name"] not in w.levels for x in got)
    assert "more_levels" in e.state()["instruments"][0]


def test_old_feed_is_stale_next_day_and_after_close():
    d = date(2026, 12, 17)
    assert not PS.feed_stale(d, datetime(2026, 12, 17, 13, 20, tzinfo=IST))
    assert PS.feed_stale(d, datetime(2026, 12, 17, 15, 31, tzinfo=IST))
    assert PS.feed_stale(d, datetime(2026, 12, 18, 9, 30, tzinfo=IST))   # 18 Dec: Thursday's feed sent cards


def test_stop_live_feed_closes_ticker_and_silences_engine():
    class KT:
        def __init__(self): self.calls = []
        def stop_retry(self): self.calls.append("stop_retry")
        def close(self): self.calls.append("close")

    class E:
        pass
    e, kt = E(), KT()
    e.ticker = kt
    PS.stop_live_feed(e)
    assert kt.calls == ["stop_retry", "close"] and e.feed_stopped and e.ticker is None
    PS.stop_live_feed(e)                    # twice is harmless
    PS.stop_live_feed(None)


def test_desk_refuses_levels_from_an_older_day(tmp_path):
    import pravin_kite as K
    st = K.LocalStore(tmp_path)
    idx = pd.DatetimeIndex(["2026-12-16", "2026-12-17"]).tz_localize(IST)
    frame = pd.DataFrame({"open": [1.0, 2.0], "high": [3.0, 4.0], "low": [0.5, 1.5], "close": [2.0, 3.0],
                          "volume": [0, 0]}, index=idx)
    st.save("NIFTY50", "day", frame)
    msg = PS.levels_problem(st, ["NIFTY50"], date(2026, 12, 21), date(2026, 12, 18))
    assert "2026-12-17" in msg and "2026-12-18" in msg                  # Monday on Thursday's levels: refused
    assert PS.levels_problem(st, ["NIFTY50"], date(2026, 12, 18), date(2026, 12, 17)) == ""
    assert "None" in PS.levels_problem(st, ["BANKNIFTY"], date(2026, 12, 18), date(2026, 12, 17))


def test_refresh_recent_downloads_the_missed_day(tmp_path):
    import pravin_kite as K
    st = K.LocalStore(tmp_path)
    asked = []

    class Kite:
        def historical_data(self, tok, s, e, iv):
            asked.append((tok, iv, e))
            if iv != "day":
                return []
            return [{"date": datetime(2026, 12, 18, tzinfo=IST), "open": 1, "high": 2, "low": 0.5, "close": 1.5,
                     "volume": 0}]
    PS.refresh_recent(Kite(), st, {"NIFTY50": 256265}, date(2026, 12, 21), sleep=lambda s: None)
    assert {iv for _, iv, _ in asked} == {"day", "5minute"}
    assert PS.levels_problem(st, ["NIFTY50"], date(2026, 12, 21), date(2026, 12, 18)) == ""


def test_a_holiday_the_file_does_not_know_does_not_block_the_desk(tmp_path):
    import pravin_kite as K
    st = K.LocalStore(tmp_path)
    idx = pd.DatetimeIndex(["2027-01-22", "2027-01-25"]).tz_localize(IST)
    st.save("NIFTY50", "day", pd.DataFrame({"open": [1.0, 2.0], "high": [3.0, 4.0], "low": [0.5, 1.5],
                                            "close": [2.0, 3.0], "volume": [0, 0]}, index=idx))
    # 27 Jan 2027: a calendar without Republic Day expects a 26 Jan candle; Zerodha's newest is 25 Jan
    assert PS.levels_problem(st, ["NIFTY50"], date(2027, 1, 27), date(2027, 1, 26))
    assert PS.levels_problem(st, ["NIFTY50"], date(2027, 1, 27), date(2027, 1, 26), {"NIFTY50": date(2027, 1, 25)}) == ""


def test_holiday_list_must_reach_three_weeks_ahead(tmp_path):
    f = tmp_path / "h.csv"
    f.write_text("date,type,name,source\n2026-12-25,holiday,Christmas,NSE/CMTR/1\n")
    assert PS.holiday_gap(date(2026, 12, 1), f) == ""
    assert "2027" in PS.holiday_gap(date(2026, 12, 19), f)
    f.write_text("date,type,name,source\n2026-12-25,holiday,Christmas,NSE/CMTR/1\n"
                 "2027-01-26,holiday,Republic Day,pending NSE circular\n")
    assert "2027" in PS.holiday_gap(date(2026, 12, 19), f)          # a placeholder doesn't silence the warning
    f.write_text("date,type,name,source\n2027-01-26,holiday,Republic Day,NSE/CMTR/2\n")
    assert PS.holiday_gap(date(2026, 12, 19), f) == ""
