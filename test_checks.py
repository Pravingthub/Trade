from datetime import datetime, timedelta

import pandas as pd

import pravin_checks as CK
from pravin_quant import IST

AT = datetime(2026, 12, 10, 11, 30, tzinfo=IST)
UP = {"close": 25870.0, "ema9": 25880.0, "ema21": 25900.0, "ema50": 25950.0, "st_dir": -1, "macd_hist": -2.0,
      "rsi": 46.0, "adx": 9.0, "pdi": 12.0, "ndi": 20.0, "ha_green": False}


def bars(last_range=20.0):
    n = 20
    hi = [25900.0 + 10] * (n - 1) + [25900 + last_range]
    return pd.DataFrame({"open": [25900.0] * n, "high": hi, "low": [25900.0] * n, "close": [25905.0] * n})


def test_the_11_30_ce_from_10_dec_is_called_weak():
    """10 Dec 11:30: a NIFTY CE while price sat below the orange EMA 21, 1 of 7 indicators agreeing,
    futures below VWAP and the big money against. The verdict says so first."""
    v = CK.check(iid="NIFTY50", side="long", at=AT, entry=25870, stop=25847, target=25908, ind=UP,
                 fut_price=25990, fut_vwap=26016, big_money_score=-2, bars=bars())
    assert v.emoji == "🔴" and v.headline.startswith("🔴 ")
    assert any("AGAINST THE TREND: a CE with price below EMA 21" in w for w in v.warnings)
    assert any("futures below VWAP 26,016" in w for w in v.warnings)


def test_other_index_opposite_and_reverse_and_chop():
    earlier = [CK.Card("a", "BANKNIFTY", "long", AT - timedelta(minutes=5), True, label="11:25 BANKNIFTY 64,100 CE"),
               CK.Card("b", "NIFTY50", "long", AT - timedelta(minutes=20), True, took=True, label="11:10 NIFTY 25,850 CE"),
               CK.Card("c", "NIFTY50", "short", AT - timedelta(minutes=10), False, label="11:20 NIFTY 25,800 PE")]
    v = CK.check(iid="NIFTY50", side="short", at=AT, entry=25870, stop=25890, target=25820, earlier=earlier, bars=bars())
    assert v.reverse.id == "b" and v.warnings[0].startswith("⚠️ Opposite of the 11:10 NIFTY 25,850 CE idea") \
        and "EXIT IT FIRST" in v.warnings[0]
    assert any("BANKNIFTY says the opposite (11:25 BANKNIFTY 64,100 CE)" in w for w in v.warnings)
    assert any("Choppy: card 3 on NIFTY" in w for w in v.warnings)
    agree = CK.check(iid="NIFTY50", side="long", at=AT, entry=25870, stop=25850, target=25920, earlier=earlier[:1])
    assert "✓ BANKNIFTY agrees (11:25 BANKNIFTY 64,100 CE)" in agree.lines and agree.reverse is None


def test_chasing_room_and_other_index_move():
    v = CK.check(iid="BANKNIFTY", side="short", at=AT, entry=64300, stop=64400, target=64250, bars=bars(80), other_move_pct=-0.2)
    assert any(w.startswith("⚠️ Late: the signal candle moved 80 points") for w in v.warnings)
    assert any("Next level only 50 points away, against 100 points of risk" in w for w in v.warnings)
    assert "✓ NIFTY moving your way (-0.20% in 15 min)" in v.lines
    good = CK.check(iid="BANKNIFTY", side="short", at=AT, entry=64300, stop=64350, target=64200, bars=bars(),
                    ind={**UP, "close": 64300.0, "ema9": 64350.0, "ema21": 64380.0}, fut_price=64350, fut_vwap=64400,
                    big_money_score=2, other_move_pct=-0.2)
    assert good.emoji == "🟢" and good.warnings == []


def test_with_the_trend_is_marked_in_the_headline():
    v = CK.check(iid="NIFTY50", side="short", at=AT, entry=25870, stop=25890, target=25820, ind=UP)
    assert v.trend is True and v.headline.endswith("✅ WITH THE TREND")
    v = CK.check(iid="NIFTY50", side="long", at=AT, entry=25870, stop=25850, target=25920, ind=UP)
    assert v.trend is False and "WITH THE TREND" not in v.headline


def test_with_the_trend_only_when_ema_slope_agrees_too():
    import pravin_checks as CK
    v = CK.Verdict(trend=True, slope_with=False, passed=4, total=8)
    assert "WITH THE TREND" not in v.headline and "EMA 9/21 still point the other way" in v.headline
    assert "✅ WITH THE TREND" in CK.Verdict(trend=True, slope_with=True, passed=4, total=8).headline
