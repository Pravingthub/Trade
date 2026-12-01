from datetime import date

import pravin_participants as P

HEADER = ("Client Type,Future Index Long,Future Index Short,Future Stock Long,Future Stock Short,"
          "Option Index Call Long,Option Index Put Long,Option Index Call Short,Option Index Put Short,"
          "Option Stock Call Long,Option Stock Put Long,Option Stock Call Short,Option Stock Put Short,"
          "Total Long Contracts,Total Short Contracts")


def report(fii_long, fii_short):
    return "\n".join(['"Participant wise Open Interest (no. of contracts) in Equity Derivatives as on Dec 01, 2026"', HEADER,
                      "Client,100,200,0,0,10,10,10,10,0,0,0,0,0,0",
                      f"FII,{fii_long},{fii_short},0,0,\"50,000\",30000,20000,45000,0,0,0,0,0,0",
                      "Pro,10,10,0,0,1,1,1,1,0,0,0,0,0,0", "TOTAL,1,1,0,0,1,1,1,1,0,0,0,0,0,0"])


def test_parse_skips_title_and_total_and_reads_commas():
    d = P.parse(report(30000, 70000))
    assert set(d) == {"Client", "FII", "Pro"} and d["FII"]["call_long"] == 50000


def test_fii_view_and_day_change():
    v = P.fii_view(P.parse(report(30000, 70000)), P.parse(report(25000, 75000)))
    assert round(v["fut_long_pct"]) == 30 and "bearish tilt" in v["summary"][0]
    assert "added 5,000 index-future longs and cut shorts: supportive" in v["summary"][1]
    assert v["net_calls"] == 30000 and v["net_puts"] == -15000


def test_bad_file_and_fetch_failure_are_reported():
    import pytest
    with pytest.raises(ValueError):
        P.parse("<html>blocked</html>")
    r = P.fetch(date(2026, 12, 1), lambda url: (_ for _ in ()).throw(OSError("HTTP 403")))
    assert not r["ok"] and "403" in r["reason"]
    ok = P.fetch(date(2026, 12, 1), lambda url: report(1, 1) if "01122026" in url else "")
    assert ok["ok"]
