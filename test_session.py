from datetime import date, datetime

import pravin_session as S
from pravin_quant import IST


def test_preopen_cases_and_large_gap():
    r = S.read_preopen(prev_close=25000, indicative_open=25210, cpr_top=25040, cpr_bottom=25020, atr=300)
    assert r["vs_cpr"] == "above" and r["kind"] == "large gap up" and "do not chase" in r["text"]
    assert "LONG case" in r["case"]
    r2 = S.read_preopen(25000, 25010, 25040, 25000, 300)
    assert r2["kind"] == "flat open" and r2["vs_cpr"] == "inside" and r2["caution"] == ""
    assert S.read_preopen(25000, 24900, 25040, 25000, 300)["vs_cpr"] == "below"


def test_preopen_from_kite():
    class K:
        def quote(self, s): return {"NSE:NIFTY 50": {"last_price": 25100.5, "ohlc": {"close": 25000}}}
    assert S.preopen_from_kite(K()) == (25100.5, 25000.0)

    class Empty:
        def quote(self, s): return {}
    assert S.preopen_from_kite(Empty()) is None


def test_expiry_rules_from_the_instrument_master():
    ex = [date(2026, 12, 8), date(2026, 12, 15), date(2026, 12, 1)]
    assert S.expiry_info(date(2026, 12, 8), ex)["is_expiry_day"]
    assert "13:30" in " ".join(S.expiry_info(date(2026, 12, 8), ex)["rules"])
    assert S.expiry_info(date(2026, 12, 7), ex)["days_to_expiry"] == 1
    assert S.expiry_info(date(2026, 12, 2), ex)["text"].startswith("Next expiry")
    assert S.expiry_info(date(2027, 1, 1), ex)["known"] is False


def test_ban_list_parsing_and_failure():
    txt = "Securities in Ban For Trade Date 02-DEC-2026:\n1,SAIL\n2,M&M FIN\n3,IDEA\n"
    assert S.parse_ban_list(txt) == ["SAIL", "IDEA"]          # malformed names are skipped, not guessed
    ok = S.fetch_ban_list(lambda url: txt)
    assert ok["ok"] and ok["symbols"] == ["SAIL", "IDEA"]

    def blocked(url):
        raise OSError("HTTP 403")
    bad = S.fetch_ban_list(blocked)
    assert not bad["ok"] and "403" in bad["reason"]


def test_phases():
    at = lambda h, m: datetime(2026, 12, 2, h, m, tzinfo=IST)
    assert S.phase(at(9, 20))["phase"] == "opening volatility"
    assert S.phase(at(12, 0))["phase"] == "midday lull"
    assert S.phase(at(14, 45))["phase"] == "no new trades"
    assert S.phase(at(16, 0))["phase"] == "closed"
