from datetime import date, datetime

import pravin_condor as C
from pravin_quant import IST, ExchangeCalendar

CAL = ExchangeCalendar(holidays=frozenset(), extra_sessions=frozenset(), source="test")
EXP = date(2026, 12, 15)                                   # Tuesday


class Kite:
    def __init__(self, spot=25_600.0, vix=13.5):
        self.spot, self.vix, self.px = spot, vix, {}

    def instruments(self, exch):
        out = []
        for k in range(24_000, 27_200, 50):
            for t in ("CE", "PE"):
                for e in (EXP, date(2026, 12, 22)):
                    out.append({"name": "NIFTY", "instrument_type": t, "expiry": e, "strike": k, "lot_size": 65,
                                "tradingsymbol": f"NIFTY{e:%d%m}{k}{t}"})
        return out

    def quote(self, keys):
        out = {}
        for k in keys:
            if k == "NSE:NIFTY 50":
                out[k] = {"last_price": self.spot, "ohlc": {"close": self.spot}}
            elif k == "NSE:INDIA VIX":
                out[k] = {"last_price": self.vix}
            else:
                strike, kind = float(k[-7:-2]), k[-2:]
                intrinsic = max(0, self.spot - strike) if kind == "CE" else max(0, strike - self.spot)
                lp = self.px.get(k, intrinsic + max(1.0, 60 - abs(self.spot - strike) / 10))
                out[k] = {"last_price": lp, "depth": {"buy": [{"price": lp - 0.5}], "sell": [{"price": lp + 0.5}]}}
        return out


def test_opens_only_on_the_first_session_after_expiry():
    assert C.is_first_session_after_expiry(CAL, date(2026, 12, 9))            # Wed after Tue 8 Dec expiry
    assert not C.is_first_session_after_expiry(CAL, date(2026, 12, 10))
    assert not C.is_first_session_after_expiry(CAL, date(2026, 12, 8))


def test_open_mark_and_settle_a_paper_condor(tmp_path):
    k, sent = Kite(), []
    path = tmp_path / "condor.json"
    C.run(k, datetime(2026, 12, 9, 15, 20, tzinfo=IST), CAL, sent.append, path)
    st = C.load(path)
    assert {p["variant"] for p in st["open"]} == {"CONDOR-1.5-3", "CONDOR-1.5-2"}
    p = next(x for x in st["open"] if x["variant"] == "CONDOR-1.5-3")
    s = p["strikes"]
    assert s["buy_pe"] < s["sell_pe"] < 25_600 < s["sell_ce"] < s["buy_ce"] and p["expiry"] == "2026-12-15"
    assert abs(s["sell_ce"] - 25_600 * 1.015) <= 25 and abs(s["buy_ce"] - 25_600 * 1.03) <= 25
    assert p["fills"]["sell_ce"] < p["fills"]["buy_ce"] + 1e9 and p["credit"] > 0 and p["model_credit"] is not None
    assert "PAPER iron condor" in sent[0] and "SELL" in sent[0] and "Max loss" in sent[0]
    # the next day: marked, not opened again
    C.run(k, datetime(2026, 12, 10, 15, 20, tzinfo=IST), CAL, sent.append, path)
    st = C.load(path)
    assert len(st["open"]) == 2 and len(st["open"][0]["marks"]) == 1
    # expiry day after the close: NIFTY finished inside the short strikes, so the whole credit is kept
    C.run(k, datetime(2026, 12, 15, 15, 40, tzinfo=IST), CAL, sent.append, path)
    st = C.load(path)
    assert st["open"] == [] and len(st["closed"]) == 2
    won = st["closed"][0]
    assert won["payoff_pts"] == 0 and won["net_rs"] == won["credit"] * 65 - won["charges"]
    assert "settled" in sent[-1] and "Kept" in sent[-1]


def test_a_big_move_loses_but_never_more_than_the_max_loss(tmp_path):
    k = Kite()
    path = tmp_path / "c.json"
    C.run(k, datetime(2026, 12, 9, 15, 20, tzinfo=IST), CAL, lambda m: None, path)
    k.spot = 23_500.0                                       # a crash below the long put
    C.run(k, datetime(2026, 12, 15, 15, 40, tzinfo=IST), CAL, lambda m: None, path)
    for p in C.load(path)["closed"]:
        assert p["net_rs"] < 0
        assert abs(p["net_rs"] + p["charges"]) <= p["max_loss_pts"] * 65 + 1e-6


def test_holidays_do_nothing(tmp_path):
    assert C.run(Kite(), datetime(2026, 12, 12, 15, 20, tzinfo=IST), CAL, print, tmp_path / "x.json") == ["not a trading day"]
