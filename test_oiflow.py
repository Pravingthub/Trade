from datetime import date, datetime, time, timedelta

import pandas as pd

import pravin_oiflow as O
from pravin_quant import IST
from test_lab import ctx_from


def _opt_file(expiry="2023-12-21"):
    """Two days of 1-minute rows; on day 2 puts are written at 19950 (OI up, price down)."""
    rows = []
    for d, pe_oi, pe_px in ((date(2023, 12, 18), 1000, 50.0), (date(2023, 12, 19), 3000, 30.0)):
        for m in range(0, 60):
            ts = datetime.combine(d, time(9, 15), tzinfo=IST) + timedelta(minutes=m)
            late = m >= 20
            for k, typ, oi, px in ((19950, "PE", pe_oi if (late or d.day == 18) else 1000, pe_px if late else 50.0),
                                   (20050, "CE", 1500, 40.0), (20100, "CE", 900, 20.0), (19900, "PE", 1200, 25.0)):
                rows.append({"timestamp": ts.isoformat(), "open": px, "high": px, "low": px, "close": px, "volume": 10,
                             "open_interest": oi, "trading_day": d.isoformat(), "symbol": "NIFTY", "strike": k,
                             "option_type": typ, "expiry": expiry})
    return pd.DataFrame(rows)


def _spot():
    idx = pd.date_range(datetime(2023, 12, 18, 9, 15), periods=375, freq="1min", tz=IST).append(
        pd.date_range(datetime(2023, 12, 19, 9, 15), periods=375, freq="1min", tz=IST))
    return O.spot_minutes(pd.DataFrame({"timestamp": idx.astype(str), "close": 20000.0}))


def test_summary_measures_put_writing_against_yesterdays_close():
    rows = O.summarise_expiry(_opt_file(), _spot(), "NIFTY")
    day2 = {r["bar"]: r for r in rows if r["day"] == "2023-12-19"}
    first, later = day2["09:15"], day2["10:25"]
    assert first["pe"] == first["pe0"] == 2200 and first["wpe"] == 0          # nothing changed yet
    assert later["pe"] - later["pe0"] == 2000 and later["wpe"] == 2000 and later["wce"] == 0
    assert later["pwall0"] == 19900 and later["pwall"] == 19950 and later["cwall"] == 20050
    m = O.measures(later)
    assert m["chg"] > 0 and m["write"] > 0 and m["pcr"] > 1.5


def test_features_use_the_next_expiry_not_the_one_expiring_today(tmp_path):
    d = tmp_path / "NIFTY"
    d.mkdir()
    base = {"bar": "10:25", "spot": 1, "ce0": 1, "pe0": 1, "ce": 1, "pe": 1, "wce": 0, "wpe": 0,
            "cwall0": 1, "pwall0": 1, "cwall": 1, "pwall": 1, "n": 1}
    pd.DataFrame([{**base, "day": "2023-12-21", "expiry": "2023-12-21"},
                  {**base, "day": "2023-12-20", "expiry": "2023-12-21"}]).to_csv(d / "2023-12-21.csv", index=False)
    pd.DataFrame([{**base, "day": "2023-12-21", "expiry": "2023-12-28", "spot": 2}]).to_csv(d / "2023-12-28.csv", index=False)
    f = O.load_features("NIFTY", tmp_path)
    assert f[date(2023, 12, 21)]["10:25"]["expiry"] == "2023-12-28" and f[date(2023, 12, 20)]["10:25"]["expiry"] == "2023-12-21"


def test_signals_follow_and_fade():
    r = {"spot": 20010, "ce0": 1000, "pe0": 1000, "ce": 1000, "pe": 1300, "wce": 0, "wpe": 200,
         "cwall0": 20200, "pwall0": 19900, "cwall": 20200, "pwall": 20000}
    assert O.signal({"kind": "chg", "th": 0.1}, r) == 1 and O.signal({"kind": "chg", "th": 0.1, "fade": True}, r) == -1
    assert O.signal({"kind": "write", "th": 0.2}, r) == 0
    assert O.signal({"kind": "walls"}, r) == 1 and O.signal({"kind": "near"}, r) == 1
    assert O.signal({"kind": "pcr", "hi": 1.3, "lo": 0.77}, r) == 1


def test_there_are_72_variants_with_unique_ids():
    R = O.rules({"chg": [0.1, 0.2, 0.3], "write": [0.01, 0.02, 0.03]})
    assert len(R) == 72 and len({r["id"] for r in R}) == 72


def test_a_planted_oi_edge_is_found_and_its_fade_rejected(monkeypatch):
    days, ctxs, feats = [], [], {}
    d = date(2021, 6, 1)
    while len(days) < 420:
        if d.weekday() < 5:
            days.append(d)
        d += timedelta(days=1)
    for i, day in enumerate(days):
        up = 1 if i % 2 else -1
        move = -up if i % 7 == 0 else up                                       # the OI is wrong one day in seven
        p = [20000.0] * 15 + [20000 + move * 12 * k for k in range(1, 61)]    # moves 3.6% after 10:30
        ctxs.append(ctx_from([(x, x + 2, x - 2, x) for x in p], day=day))
        r = {"spot": 20000, "ce0": 1000, "pe0": 1000, "ce": 1000 + (0 if up > 0 else 300), "pe": 1000 + (300 if up > 0 else 0),
             "wce": 0, "wpe": 0, "cwall0": 20500, "pwall0": 19500, "cwall": 20500, "pwall": 19500}
        feats[day] = {"10:25": r}
    monkeypatch.setattr(O, "load_features", lambda sym, data_dir=None: feats)
    monkeypatch.setattr(O.B, "build_contexts", lambda daily, intraday: ctxs)
    rep = O.run_oi("NIFTY50", None, None, 50, log=lambda m: None)
    assert rep["sessions"] == 420 and "OI-CHG-P70-FOLLOW-1030-CLOSE" in rep["candidates"]
    assert not any("FADE" in c for c in rep["candidates"])
    assert "Intraday OI test finished" in O.summary_text({"NIFTY50": rep})


def test_too_little_data_is_reported_not_crashed(monkeypatch):
    monkeypatch.setattr(O, "load_features", lambda sym, data_dir=None: {})
    monkeypatch.setattr(O.B, "build_contexts", lambda daily, intraday: [])
    try:
        O.run_oi("NIFTY50", None, None, 50)
        raise AssertionError("should have raised")
    except ValueError as e:
        assert "fetch" in str(e)


def test_a_units_switch_overnight_is_not_read_as_unwinding():
    f = _opt_file()
    day2 = f["trading_day"] == "2023-12-19"
    f.loc[day2, "open_interest"] = f.loc[day2, "open_interest"] / 50          # day 2 reported in lots
    later = {r["bar"]: r for r in O.summarise_expiry(f, _spot(), "NIFTY") if r["day"] == "2023-12-19"}["10:25"]
    assert later["pe0"] == 44 and later["pe"] == 84                             # measured against today's own start
