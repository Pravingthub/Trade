import pandas as pd

import pravin_profile as P


def bars(rows, start="2026-12-02 09:15"):
    idx = pd.date_range(start, periods=len(rows), freq="5min", tz="Asia/Kolkata")
    return pd.DataFrame(rows, columns=["open", "high", "low", "close", "volume"], index=idx)


def test_poc_and_value_area_hand_example():
    # 100-105 bin: 1000 of 1500 (67%, below 70%), so the value area must grow: up through the empty
    # 105-110 bin to 110-115 (400) -> 1400 of 1500.  120-125 (100) stays outside.
    b = bars([[101, 104, 101, 103, 500], [102, 104, 101, 102, 500], [111, 114, 111, 112, 400], [121, 124, 121, 122, 100]])
    p = P.profile(b, tick=5)
    assert p["poc"] == 102.5 and p["val"] == 102.5
    assert p["vah"] == 112.5 and abs(p["share"] - 1400 / 1500) < 1e-9
    one = P.profile(bars([[101, 104, 101, 103, 900], [111, 114, 111, 112, 100]]), tick=5)
    assert one["vah"] == one["val"] == one["poc"] == 102.5      # POC alone already holds 90%


def test_volume_spread_across_range_and_no_volume():
    b = bars([[100, 119, 100, 110, 400]])
    p = P.profile(b, tick=5)
    assert p["bins"] >= 4 and p["available"]
    assert P.profile(bars([[1, 2, 1, 2, 0]]))["available"] is False


def test_initial_balance_and_extension():
    rows = [[100, 105, 98, 101, 10]] * 12 + [[101, 110, 100, 108, 10]]     # 12 bars = first hour, then breaks up
    ib = P.initial_balance(bars(rows))
    assert (ib["high"], ib["low"], ib["extension"]) == (105, 98, "up")


def test_open_reading():
    prev = {"available": True, "vah": 110, "val": 100, "poc": 105}
    assert "above yesterday's value area" in P.read_open(115, prev)
    assert "inside" in P.read_open(105, prev) and P.read_open(1, {"available": False}) == ""
