import json
from datetime import datetime

import pravin_notify as NT
from pravin_quant import IST, RiskPolicy


class FakeTG:
    """Records Telegram API calls; can return queued getUpdates results."""
    def __init__(self, updates=None):
        self.calls, self.updates = [], updates or []

    def __call__(self, req, timeout):
        method = req.full_url.rsplit("/", 1)[1]
        params = dict(x.split("=", 1) for x in req.data.decode().split("&"))
        self.calls.append((method, params))
        body = {"ok": True, "result": self.updates if method == "getUpdates" else {}}
        return _Resp(json.dumps(body).encode())


class _Resp:
    def __init__(self, b): self.b = b
    def read(self): return self.b
    def __enter__(self): return self
    def __exit__(self, *a): return False


def notifier(tmp_path, when=datetime(2026, 11, 12, 10, 0, tzinfo=IST), updates=None):
    fake = FakeTG(updates)
    return NT.Notifier("T", "123", tmp_path / "sent.json", opener=fake, sleep=lambda s: None, clock=lambda: when), fake


def test_loud_and_silent(tmp_path):
    n, fake = notifier(tmp_path)
    n.notify("buzz", loud=True, key="a")
    n.notify("quiet", loud=False, key="b")
    assert fake.calls[0][1]["disable_notification"] == "false" and fake.calls[1][1]["disable_notification"] == "true"


def test_no_duplicates_and_quiet_hours(tmp_path):
    n, fake = notifier(tmp_path)
    assert n.notify("x", loud=True, key="k") == "sent" and n.notify("x", loud=True, key="k") == "duplicate"
    night, f2 = notifier(tmp_path, datetime(2026, 11, 12, 23, 0, tzinfo=IST))
    assert night.notify("y", loud=True, key="z") == "quiet_hours" and f2.calls == []
    early, _ = notifier(tmp_path, datetime(2026, 11, 12, 6, 30, tzinfo=IST))
    assert early.notify("y", loud=True, key="z2") == "quiet_hours"


def test_buttons_attached_to_setup(tmp_path):
    n, fake = notifier(tmp_path)
    n.notify(NT.setup_message("BUY ...", paper=True), loud=True, key="s", buttons=NT.setup_buttons("abc"))
    kb = json.loads(__import__("urllib.parse").parse.unquote_plus(fake.calls[0][1]["reply_markup"]))
    assert [b["callback_data"] for b in kb["inline_keyboard"][0]] == ["took:abc", "skip:abc"]


def test_took_and_skip_buttons_log_to_journal(tmp_path):
    import pravin_journal as J
    con = J.connect(tmp_path / "j.db")
    NT.remember_alert("a1", {"instrument": "NIFTY", "side": "long", "entry": 100, "stop": 95, "target": 110,
                             "qty": 65, "setup": "CPR-NARROW-OPEN", "validated": False}, tmp_path / "alerts.json")
    NT.remember_alert("a2", {"instrument": "NIFTY", "side": "short", "entry": 100, "stop": 105, "target": 90,
                             "qty": 65, "setup": "CPR-REJECTION"}, tmp_path / "alerts.json")
    ups = [{"update_id": 7, "callback_query": {"id": "q1", "data": "took:a1", "message": {"chat": {"id": 1}, "message_id": 9}}},
           {"update_id": 8, "callback_query": {"id": "q2", "data": "skip:a2", "message": {"chat": {"id": 1}, "message_id": 10}}}]
    n, fake = notifier(tmp_path, updates=ups)
    nxt = NT.handle_callbacks(n, con, RiskPolicy(capital=100_000), 0, tmp_path / "alerts.json")
    assert nxt == 9
    t = con.execute("SELECT * FROM trades").fetchone()
    assert t["mode"] == "live" and t["from_alert"] == 1 and t["setup"] == "CPR-NARROW-OPEN"
    assert con.execute("SELECT COUNT(*) FROM skipped").fetchone()[0] == 1
    answered = [p for m, p in fake.calls if m == "answerCallbackQuery"]
    assert len(answered) == 2 and "Logged+as+trade" in answered[0]["text"]


DATA = {"brief": {"for_session": "2026-11-13", "demo": False, "events": [
            {"event": "India CPI inflation for October 2026 (after the close)", "date": "2026-11-12",
             "affects_session": "2026-11-13", "state": "read",
             "outcome": {"bias": "adverse", "text": "CPI 5.91% vs 5.54% last month: hotter → bad for markets ↓"}}]},
        "market_read": {"lean": "bearish", "score": -4, "how_to_use": "The overnight wind favours shorts."},
        "risk": {"max_trades": 3, "per_trade": 1000, "daily_stop": 2000},
        "instruments": [{"plan": {"symbol": "NIFTY 50", "call": "WATCH", "stance": "NEUTRAL", "cases": [
            {"if": "it opens above 100", "direction": "LONG", "trigger": "close above 100", "stop": "index 95", "target": "index 110"},
            {"if": "it opens inside", "direction": "WAIT", "trigger": "wait for a break"}]}}]}


def desk_file(tmp_path, data=DATA):
    p = tmp_path / "index.html"
    p.write_text("<script>const DATA = " + json.dumps(data) + ";\n</script>")
    return p


def test_plan_message_has_lean_event_cases_and_risk():
    m = NT.plan_message(DATA)
    assert "Overnight lean: BEARISH (-4)" in m and "CPI" in m and "If it opens above 100: LONG" in m and "₹2,000" in m


def test_auto_sends_plan_in_the_morning_only(tmp_path):
    n, fake = notifier(tmp_path, datetime(2026, 11, 13, 8, 52, tzinfo=IST))
    NT.auto(desk_file(tmp_path), n, datetime(2026, 11, 13, 8, 52, tzinfo=IST), state_path=tmp_path / "s.json")
    sent = [p["text"] for m, p in fake.calls if m == "sendMessage"]
    assert any("plan+for" in s for s in sent)
    n2, fake2 = notifier(tmp_path / "x", datetime(2026, 11, 13, 13, 0, tzinfo=IST))
    (tmp_path / "x").mkdir()
    NT.auto(desk_file(tmp_path), n2, datetime(2026, 11, 13, 13, 0, tzinfo=IST), state_path=tmp_path / "s2.json")
    assert not any("plan+for" in p["text"] for m, p in fake2.calls if m == "sendMessage")


def test_result_is_loud_only_when_it_changes_the_lean(tmp_path):
    st = tmp_path / "s.json"
    st.write_text(json.dumps({"lean": "neutral"}))
    n, fake = notifier(tmp_path, datetime(2026, 11, 12, 16, 35, tzinfo=IST))
    NT.auto(desk_file(tmp_path), n, datetime(2026, 11, 12, 16, 35, tzinfo=IST), state_path=st)
    res = [p for m, p in fake.calls if m == "sendMessage" and "is+out" in p["text"]]
    assert res and res[0]["disable_notification"] == "false"
    text, loud = NT.results_message(DATA["brief"]["events"][0], "bearish", "bearish")
    assert not loud


def test_unread_result_warns_and_failures_are_silent(tmp_path):
    d = json.loads(json.dumps(DATA))
    d["brief"]["events"][0].update(state="released_unread", state_reason="release not found")
    n, fake = notifier(tmp_path, datetime(2026, 11, 12, 16, 35, tzinfo=IST))
    NT.auto(desk_file(tmp_path, d), n, datetime(2026, 11, 12, 16, 35, tzinfo=IST), ["FRED fetch failed"], tmp_path / "s.json")
    texts = {p["text"]: p["disable_notification"] for m, p in fake.calls if m == "sendMessage"}
    assert any("has+not+been+read" in t for t in texts)
    assert [v for t, v in texts.items() if "job+notes" in t] == ["true"]


def test_review_and_shortlist_messages():
    rv = {"closed": 3, "net": -1200, "win_rate_pct": 33, "avg_r": -0.4,
          "discipline": {"late_stop_exits": 1, "late_stop_cost": 650, "off_plan_trades": 0, "off_plan_net": 0,
                         "trades_after_guard_said_stop": 1, "days_over_trade_limit": 0}}
    m = NT.review_message(rv, "Today's review")
    assert "late stop exits cost ₹650" in m and "after the risk guard" in m and "No discipline" not in m
    assert NT.review_message({"closed": 0}, "x").endswith("no closed trades.")
    sc = {"tradable": 400, "universe": 2100, "top": [{"symbol": "ABC", "lean": "long", "reasons": ["narrow CPR"],
          "event_risk": True, "plan": {"long": {"trigger": "5-minute close above 510.00 after 09:30", "stop": 507, "shares": 333}}}]}
    s = NT.shortlist_message(sc)
    assert "ABC" in s and "510.00" in s and "event risk" in s


def test_unconfigured_is_harmless(tmp_path):
    assert NT.auto(desk_file(tmp_path), None) == ["telegram not configured"]
    assert NT.from_env({}) is None


def test_unread_warning_is_sent_once_per_event(tmp_path):
    d = json.loads(json.dumps(DATA))
    d["brief"]["events"][0].update(state="released_unread", state_reason="no source")
    st = tmp_path / "s.json"
    sent = []
    for hh in (16, 17, 18):
        n, fake = notifier(tmp_path, datetime(2026, 11, 12, hh, 40, tzinfo=IST))
        NT.auto(desk_file(tmp_path, d), n, datetime(2026, 11, 12, hh, 40, tzinfo=IST), state_path=st)
        sent += [p for m, p in fake.calls if m == "sendMessage"]
    assert len(sent) == 1


def test_missed_plan_note_only_when_the_morning_run_never_came(tmp_path):
    d = json.loads(json.dumps(DATA)); d["brief"]["for_session"] = "2026-11-18"; d["brief"]["events"] = []
    n, fake = notifier(tmp_path, datetime(2026, 11, 18, 13, 27, tzinfo=IST))
    NT.auto(desk_file(tmp_path, d), n, datetime(2026, 11, 18, 13, 27, tzinfo=IST), state_path=tmp_path / "s.json")
    notes = [p for m, p in fake.calls if m == "sendMessage"]
    assert len(notes) == 1 and "plan+was+late" in notes[0]["text"] and notes[0]["disable_notification"] == "true"
    assert "Overnight+lean" in notes[0]["text"] and "demo+until+Zerodha" in notes[0]["text"]
    # if the plan did go out at 08:50, a late run sends nothing
    (tmp_path / "b").mkdir()
    n2, f2 = notifier(tmp_path / "b", datetime(2026, 11, 18, 8, 50, tzinfo=IST))
    NT.auto(desk_file(tmp_path, d), n2, datetime(2026, 11, 18, 8, 50, tzinfo=IST), state_path=tmp_path / "s2.json")
    n3, f3 = notifier(tmp_path / "b", datetime(2026, 11, 18, 13, 27, tzinfo=IST))
    NT.auto(desk_file(tmp_path, d), n3, datetime(2026, 11, 18, 13, 27, tzinfo=IST), state_path=tmp_path / "s2.json")
    assert [m for m, _ in f3.calls if m == "sendMessage"] == []


def test_manual_test_message_ignores_quiet_hours_but_automatic_ones_do_not(tmp_path):
    n, fake = notifier(tmp_path, datetime(2026, 11, 17, 23, 52, tzinfo=IST))
    assert n.notify("auto", loud=True, key="a") == "quiet_hours"
    assert n.notify("test", loud=True, key="t", force=True) == "sent"


def test_unreadable_event_never_triggers_the_unread_warning(tmp_path):
    d = json.loads(json.dumps(DATA))
    d["brief"]["events"] = [{"event": "FOMC minutes of the 27-28 Oct meeting", "date": "2026-11-19", "affects_session": "2026-11-19",
                             "state": "released", "reading": "Minutes that sound worried..."}]
    n, fake = notifier(tmp_path, datetime(2026, 11, 19, 17, 20, tzinfo=IST))
    NT.auto(desk_file(tmp_path, d), n, datetime(2026, 11, 19, 17, 20, tzinfo=IST), state_path=tmp_path / "s.json")
    assert not [p for m, p in fake.calls if m == "sendMessage" and "has+not+been+read" in p["text"]]


def test_plan_message_includes_real_derivatives_but_not_simulated():
    d = json.loads(json.dumps(DATA))
    d["instruments"][0]["meta"] = {"symbol": "NIFTY 50"}
    d["instruments"][0]["derivs_lines"] = ["Option chain: call wall 25,300 · put wall 24,700 · PCR 1.10 · max pain 25,000"]
    d["derivs"] = {"indices": {}}
    assert "call wall 25,300" in NT.plan_message(d)
    d["derivs"] = {"simulated": True}
    assert "call wall" not in NT.plan_message(d)


def test_calendar_review_reminder_before_and_after_expiry(tmp_path):
    d = json.loads(json.dumps(DATA))
    d["brief"]["calendar"] = {"reviewed": "2026-11-23"}
    n, fake = notifier(tmp_path, datetime(2026, 11, 29, 12, 0, tzinfo=IST))     # 6 days: quiet warning
    NT.auto(desk_file(tmp_path, d), n, datetime(2026, 11, 29, 12, 0, tzinfo=IST), state_path=tmp_path / "s.json")
    warn = [p for m, p in fake.calls if m == "sendMessage" and "calendar" in p["text"]]
    assert warn and "expires+tomorrow" in warn[0]["text"] and warn[0]["disable_notification"] == "true"
    (tmp_path / "b").mkdir()
    n2, f2 = notifier(tmp_path / "b", datetime(2026, 12, 2, 12, 0, tzinfo=IST))  # 9 days: loud
    NT.auto(desk_file(tmp_path, d), n2, datetime(2026, 12, 2, 12, 0, tzinfo=IST), state_path=tmp_path / "s2.json")
    exp = [p for m, p in f2.calls if m == "sendMessage" and "EXPIRED" in p["text"]]
    assert exp and exp[0]["disable_notification"] == "false"
    (tmp_path / "c").mkdir()
    d["brief"]["calendar"] = {"reviewed": "2026-12-01"}                           # fresh: silence
    n3, f3 = notifier(tmp_path / "c", datetime(2026, 12, 2, 12, 0, tzinfo=IST))
    NT.auto(desk_file(tmp_path, d), n3, datetime(2026, 12, 2, 12, 0, tzinfo=IST), state_path=tmp_path / "s3.json")
    assert not [p for m, p in f3.calls if m == "sendMessage" and "calendar" in p["text"]]


def test_info_and_driver_cards_are_short_bold_and_escaped():
    import pravin_notify as NT
    c = NT.driver_card("NIFTY BANK: NARROW: Kotak Bank -1.9% and IDFC First Bank -4.4% explain most of the -285 pts. "
                       "A move carried by 1-2 stocks reverses more easily.")
    assert c == ("⚖️ <b>NIFTY BANK · narrow move (−285 pts)</b>\nMostly Kotak Bank −1.9%, IDFC First Bank −4.4%\n"
                 "A move carried by 1–2 stocks reverses more easily\n<i>Information only</i>")
    i = NT.info_card("ℹ️ INFORMATION ONLY: A<B near X", "Price 1 · next above: Y · No trade yet.")
    assert i == "ℹ️ <b>A&lt;B near X</b>\nPrice 1\nNext above: Y\n<i>Information only · no trade</i>"


def test_cooldown_dedupe_survives_a_restart(tmp_path):
    from datetime import datetime, timedelta

    import pravin_notify as NT
    from pravin_quant import IST
    calls, now = [], [datetime(2026, 12, 7, 13, 22, tzinfo=IST)]

    def mk():
        n = NT.Notifier("t", "c", sent_path=tmp_path / "sent.json", clock=lambda: now[0])
        n.call = lambda method, p: calls.append(p) or {"ok": True}
        return n
    assert mk().notify("<b>x</b>", loud=False, key="info-BANKNIFTY-CPR top-20261207", html=True, cooldown_min=30) == "sent"
    assert calls[-1]["parse_mode"] == "HTML"
    now[0] += timedelta(minutes=1)                              # the desk restarted: a fresh notifier
    assert mk().notify("<b>x</b>", loud=False, key="info-BANKNIFTY-CPR top-20261207", html=True, cooldown_min=30) == "duplicate"
    now[0] += timedelta(minutes=31)
    assert mk().notify("<b>x</b>", loud=False, key="info-BANKNIFTY-CPR top-20261207", html=True, cooldown_min=30) == "sent"


def test_driver_alerts_route_as_cards_once_an_hour(tmp_path):
    from datetime import datetime, timedelta

    import pravin_live as L
    import pravin_notify as NT
    from pravin_live import Alert
    from pravin_quant import IST
    now = [datetime(2026, 12, 7, 12, 47, tzinfo=IST)]
    calls = []
    n = NT.Notifier("t", "c", sent_path=tmp_path / "s.json", clock=lambda: now[0])
    n.call = lambda method, p: calls.append(p) or {"ok": True}
    txt = "NIFTY BANK: NARROW: Kotak Bank -2.0% and IDFC First Bank -3.7% explain most of the -272 pts. A move."
    assert L.route(n, Alert("driver-BANKNIFTY-narrow-1247", "driver", txt, now[0]), False) == "sent"
    now[0] += timedelta(minutes=30)                                      # 13:17, after a restart: same story
    assert L.route(n, Alert("driver-BANKNIFTY-narrow-1317", "driver", txt, now[0]), False) == "duplicate"
    assert len(calls) == 1 and calls[0]["text"].startswith("⚖️ <b>NIFTY BANK · narrow move (−272 pts)</b>")


def test_driver_direction_flip_is_sent_within_the_hour(tmp_path):
    from datetime import datetime, timedelta

    import pravin_live as L
    import pravin_notify as NT
    from pravin_live import Alert
    from pravin_quant import IST
    now = [datetime(2026, 12, 7, 12, 47, tzinfo=IST)]
    n = NT.Notifier("t", "c", sent_path=tmp_path / "s.json", clock=lambda: now[0])
    n.call = lambda method, p: {"ok": True}
    down = "NIFTY BANK: NARROW: Kotak Bank -2.0% explain most of the -272 pts. A move."
    up = "NIFTY BANK: NARROW: Kotak Bank +2.0% explain most of the +240 pts. A move."
    assert L.route(n, Alert("driver-BANKNIFTY-narrow-1247", "driver", down, now[0]), False) == "sent"
    now[0] += timedelta(minutes=25)
    assert L.route(n, Alert("driver-BANKNIFTY-narrow-1312", "driver", up, now[0]), False) == "sent"


def test_every_message_carries_its_date(tmp_path):
    n, fake = notifier(tmp_path, when=datetime(2026, 12, 17, 13, 50, tzinfo=IST))
    n.stamp = True
    n.notify("🛑 STOP HIT", loud=True, key="s")
    text = __import__("urllib.parse").parse.unquote_plus(fake.calls[0][1]["text"])
    assert text.startswith("🗓 Thu 17 Dec · 13:50\n🛑 STOP HIT")
    assert NT.from_env({"TELEGRAM_BOT_TOKEN": "x", "TELEGRAM_CHAT_ID": "1"}).stamp


def test_desk_cards_keep_their_own_header_and_open_the_desk(tmp_path):
    from datetime import datetime as dt

    import pravin_live as L
    from pravin_live import Alert
    assert NT.setup_message("🟡 LEVEL REACTION · your call (untested)\nx", True).startswith("🟡 LEVEL REACTION")
    n, fake = notifier(tmp_path)
    a = Alert("k1", "setup", "🟡 LEVEL REACTION · your call (untested)\nx", dt(2026, 12, 21, 10, 0, tzinfo=IST), {"side": "long"})
    assert L.route(n, a, True, desk_url="https://v.ts.net", sid="abc123") == "sent"
    kb = json.loads(__import__("urllib.parse").parse.unquote_plus(fake.calls[0][1]["reply_markup"]))
    assert kb["inline_keyboard"][0][0]["url"] == "https://v.ts.net/ideas#abc123"
    assert "callback_data" not in kb["inline_keyboard"][0][0]          # nothing on the desk reads button taps
    a2 = Alert("k2", "setup", "x", dt(2026, 12, 21, 10, 5, tzinfo=IST), {"side": "long"})
    L.route(n, a2, True, desk_url="", sid="abc124")
    assert "reply_markup" not in fake.calls[-1][1]                    # no URL known: no dead button
