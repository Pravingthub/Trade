import json

import build_dashboard as D


def build(tmp_path):
    out = tmp_path / "desk.html"
    D.build(out, "fixture", news_db=tmp_path / "none.db", journal_db=tmp_path / "j.db")
    html = out.read_text()
    return html, json.loads(html.split("const DATA = ")[1].split(";\n")[0])


def test_demo_data_can_never_produce_a_trade_call(tmp_path):
    _, d = build(tmp_path)
    for i in d["instruments"]:
        assert i["verdict"]["call"] == "NO TRADE"
        assert i["verdict"]["gates"][0]["gate"] == "Data live and verified" and not i["verdict"]["gates"][0]["ok"]
        assert i["provenance"]["status"] == "DEMO"
        assert all(c["decision"] == "NO_TRADE" for c in i["candidates"])
        for x in ((i.get("options") or {}).get("sides") or {}).values():
            assert x["status"] == "illustration" and all(r["lots"] == 0 for r in x["rows"])
            assert x["instruction"]["status"] == "illustration" and "ILLUSTRATION ONLY" in x["instruction"]["verdict"]


PROV = {"status": "LIVE_VERIFIED", "health": "HEALTHY"}
GUARD = {"can_recommend": True, "reasons": []}
BRIEF = {"event_risk_today": False, "announcement_risk": False, "calendar": {"checked": True, "status": "checked"}}


def test_verdict_logic():
    good = {"setups": [{"backtest_status": "candidate_for_paper_trading", "eligible": True}]}
    assert D.verdict(good, BRIEF, PROV, GUARD)["call"] == "WATCH"
    assert D.verdict({"setups": [{"backtest_status": "rejected", "eligible": False}]}, BRIEF, PROV, GUARD)["call"] == "STAND ASIDE"
    for bad_brief, bad_prov, bad_guard in [
        ({**BRIEF, "event_risk_today": True}, PROV, GUARD),
        ({**BRIEF, "calendar": {"checked": False, "status": "not_checked"}}, PROV, GUARD),
        (BRIEF, {**PROV, "status": "DELAYED"}, GUARD),
        (BRIEF, {**PROV, "health": "DEGRADED"}, GUARD),
        (BRIEF, PROV, {"can_recommend": False, "reasons": ["daily loss stop hit"]}),
    ]:
        assert D.verdict(good, bad_brief, bad_prov, bad_guard)["call"] == "NO TRADE"


def test_no_calculation_left_in_the_page(tmp_path):
    html, d = build(tmp_path)
    for banned in ("capital * 0.05", "max_trades - g.trades_opened_today", "breakeven_underlying - p.entry"):
        assert banned not in html
    assert d["risk"]["trades_left"] == 3 and d["risk"]["weekly_stop"] == 5000


def test_option_check_uses_the_same_trade_as_the_plan(tmp_path):
    _, d = build(tmp_path)
    n = d["instruments"][0]
    for side, x in n["options"]["sides"].items():
        c = next(c for c in n["candidates"] if c["strategy_id"] == x["plan"]["setup"] and c["direction"] == side)
        assert (x["plan"]["entry"], x["plan"]["stop"], x["plan"]["target"]) == (c["entry_level"], c["stop"], c["targets"][0])
        ins = x["instruction"]
        assert ins["headline"].startswith("BUY NIFTY ") and ins["kind"] == ("CE" if side == "long" else "PE")
        assert any(l.startswith("Exit: index stop") for l in ins["lines"]) and any("at most 90 minutes" in l for l in ins["lines"])
        row = next(r for r in x["rows"] if r["strike"] == ins["strike"])
        assert row["charges_per_unit"] < 5                  # charges spread over a lot, never charged to one unit
    case = next(c for c in n["plan"]["cases"] if c["direction"] == "LONG")
    assert case["option"].startswith("BUY NIFTY ") and "illustration only" in case["option"]


def test_page_loads_nothing_but_fonts_and_has_empty_states(tmp_path):
    html, d = build(tmp_path)
    assert "<script src" not in html
    assert d["news"] == [] and d["news_health"]["never_fetched"] is True
    assert d["journal"]["closed"] == 0 and d["guard"]["can_recommend"] is True


def test_tone_mapping():
    assert D.tone_of("x", "trending_bullish") == "bull" and D.tone_of("x", "below") == "bear"
    assert D.tone_of("x", "conflicted") == "warn" and D.tone_of("x", "normal") == "neutral"


def test_watch_and_behaviour_present_for_indices(tmp_path):
    _, d = build(tmp_path)
    for i in d["instruments"][:2]:
        w = i["watch"]
        assert w["headline"][0].startswith("Close ")
        assert all(z["low"] > i["brief"]["last_close"] for z in w["above"])
        assert all(z["high"] < i["brief"]["last_close"] for z in w["below"])
        assert [z["mid"] for z in w["above"]] == sorted(z["mid"] for z in w["above"])     # nearest first
        assert i["behaviour"]["insights"] and "Not a backtest" in i["behaviour"]["note"]


def test_index_plans_cross_check_each_other(tmp_path):
    _, d = build(tmp_path)
    n = next(i for i in d["instruments"] if i["meta"]["id"] == "NIFTY50")
    b = next(i for i in d["instruments"] if i["meta"]["id"] == "BANKNIFTY")
    assert n["plan"]["cross_check"]["other"] == "NIFTY BANK" and b["plan"]["cross_check"]["other"] == "NIFTY 50"
    if n["brief"]["cpr"]["day"]["close_position"] != b["brief"]["cpr"]["day"]["close_position"]:
        assert "disagree" in n["plan"]["cross_check"]["text"] or "inside" in n["plan"]["cross_check"]["text"]
    assert d["screen"] is None                               # never shown on demo prices


def test_demo_dates_follow_the_calendar_when_not_pinned(monkeypatch):
    from datetime import date

    from pravin_api import FixtureMarketDataProvider
    monkeypatch.delenv("PRAVIN_DEMO_LAST_SESSION", raising=False)
    p = FixtureMarketDataProvider(n_sessions=300)
    assert p.sessions[-1] > date(2026, 11, 10)           # no longer frozen on 10 November


def test_fed_minutes_after_release_are_released_not_unread(tmp_path):
    from datetime import datetime as DT

    import build_dashboard as D
    from pravin_quant import IST
    ev = tmp_path / "events.csv"
    ev.write_text("# reviewed: 2026-11-10\ndate,time_ist,region,event,impact,verified,source\n"
                  "2026-11-11,00:30,US,FOMC minutes of the 27-28 Oct meeting,medium,yes,federalreserve.gov\n")
    out = tmp_path / "d.html"
    D.build(out, "fixture", news_db=tmp_path / "n.db", journal_db=tmp_path / "j.db", events_path=ev,
            now=DT(2026, 11, 11, 10, 0, tzinfo=IST))
    import json as _j
    d = _j.loads(out.read_text().split("const DATA = ")[1].split(";\n")[0])
    assert [e["state"] for e in d["brief"]["events"]] == ["released"]
