from datetime import date, datetime, time

import pravin_journal as J
import pravin_straddle as SD
import pravin_trades as TR
from pravin_quant import IST

TUE = date(2026, 12, 8)                        # a NIFTY expiry (Tuesday)


class Cal:
    def is_session(self, d):
        return d.weekday() < 5


class Kite:
    def __init__(self):
        self.px = {"NIFTY2612825700CE": 48.0, "NIFTY2612825700PE": 45.0}
        self.spot = 25712.0

    def instruments(self, ex):
        return [{"name": "NIFTY", "instrument_type": t, "expiry": TUE, "strike": k, "tradingsymbol": f"NIFTY26128{k}{t}",
                 "lot_size": 65} for k in (25650, 25700, 25750) for t in ("CE", "PE")]

    def quote(self, keys):
        out = {}
        for k in keys:
            if k == "NSE:NIFTY 50":
                out[k] = {"last_price": self.spot}
            else:
                p = self.px.get(k.split(":")[1], 30.0)
                out[k] = {"last_price": p, "depth": {"buy": [{"price": p - 0.1}], "sell": [{"price": p + 0.1}]}}
        return out


def at(h, m):
    return datetime.combine(TUE, time(h, m), tzinfo=IST)


def test_only_on_expiry_days():
    assert SD.is_expiry(Cal(), TUE) and not SD.is_expiry(Cal(), date(2026, 12, 9))
    assert SD.step(Kite(), datetime(2026, 12, 9, 9, 21, tzinfo=IST), Cal(), [], SD.load(SD.STATE.parent / "nope.json")) == []


def test_a_full_expiry_day_open_stop_and_close(tmp_path):
    con, k, st = J.connect(tmp_path / "j.db"), Kite(), {"open": None, "closed": [], "skipped": []}
    m = SD.step(k, at(9, 20), Cal(), [], st, con)
    assert m[0][0] == "straddle" and "SELL NIFTY 25,700 CE at ₹47.90" in m[0][2] and "₹72.00" in m[0][2]
    assert SD.step(k, at(9, 21), Cal(), [], st, con) == []                       # once a day
    assert TR.get(con, "straddle-2026-12-08")["source"] == "straddle"
    k.px["NIFTY2612825700CE"] = 73.0                                            # the call runs up
    m = SD.step(k, at(11, 0), Cal(), [], st, con)
    assert m[0][1].startswith("🛑 CALL STOP HIT: BUY BACK NIFTY 25,700 CE") and "Keep the PE" in m[0][2]
    k.px["NIFTY2612825700PE"] = 5.0                                             # the put melts
    m = SD.step(k, at(15, 15), Cal(), [], st, con)
    head, why = m[-1][1], m[-1][2]
    assert head.startswith("⏰ 15:15") and "result" in why and st["open"] is None and len(st["closed"]) == 1
    net = st["closed"][0]["net_rs"]
    assert round((47.9 - 73.1 + 44.9 - 5.1) * 65 - st["closed"][0]["charges"]) == round(net)
    assert TR.get(con, "straddle-2026-12-08")["outcome_rs"] == net


def test_skipped_when_a_big_decision_is_in_market_hours(tmp_path):
    st = {"open": None, "closed": [], "skipped": []}
    ev = [{"name": "RBI monetary policy decision", "pause": (time(9, 45), time(10, 45))}]
    m = SD.step(Kite(), at(9, 20), Cal(), ev, st)
    assert m[0][1] == "⏭ EXPIRY STRADDLE SKIPPED TODAY" and st["skipped"][0]["why"].startswith("RBI")
    assert SD.step(Kite(), at(9, 22), Cal(), ev, st) == []
    assert "skipped" in SD.status_text(st)


def test_the_desk_checks_often_only_while_it_matters():
    st = {"open": None, "closed": [], "skipped": []}
    assert SD.active(Cal(), at(9, 20), st) and not SD.active(Cal(), at(10, 0), st)
    st["open"] = {"day": TUE.isoformat()}
    assert SD.active(Cal(), at(14, 0), st) and not SD.active(Cal(), at(15, 30), st)


def test_decay_check_waits_then_judges():
    base = {"avg_r": 0.18, "sd_r": 1.0, "worst_rs": -7909}
    mk = lambda rs: {"closed": [{"r": r, "net_rs": r * 1500} for r in rs], "open": None, "skipped": []}
    assert SD.decay(mk([0.5, -1.0]), base)["verdict"] == "early"
    assert SD.decay(mk([0.3, 0.2, -0.5, 0.6, 0.1, 0.4]), base)["verdict"] == "ok"
    assert SD.decay(mk([-1.0] * 12), base)["verdict"] == "warn"
    assert SD.decay({"closed": [{"r": -3, "net_rs": -15000}], "open": None, "skipped": []}, base)["text"].startswith("⚠️ A live loss")


def test_vix_is_kept_with_the_position(tmp_path):
    st = {"open": None, "closed": [], "skipped": []}
    SD.step(Kite(), at(9, 20), Cal(), [], st)
    assert "vix" in st["open"]


def test_a_straddle_left_open_by_a_closed_desk_is_settled_not_reused():
    st = {"open": {"day": "2026-12-08", "legs": []}, "closed": [], "skipped": []}
    later = datetime(2026, 12, 9, 10, 0, tzinfo=IST)                   # not an expiry: step only settles
    assert not SD.active(Cal(), later, st)
    SD.step(None, datetime(2026, 12, 15, 9, 0, tzinfo=IST), Cal(), [], st)
    assert st["open"] is None and st["skipped"][-1]["day"] == "2026-12-08"
