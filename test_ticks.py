from datetime import datetime

import pravin_ticks as T


def tick(ts, price, vol, bid, ask, bq=1000, sq=800):
    return {"exchange_timestamp": datetime.fromisoformat(ts), "last_price": price, "volume_traded": vol,
            "depth": {"buy": [{"price": bid}], "sell": [{"price": ask}]}, "total_buy_quantity": bq, "total_sell_quantity": sq}


def test_classification_rules():
    rows = [T.flatten(t) for t in [
        tick("2026-12-02T09:30:01", 100.0, 1000, 99.5, 100.5),
        tick("2026-12-02T09:30:02", 100.5, 1100, 100.0, 101.0),   # at previous ask -> buy 100
        tick("2026-12-02T09:30:03", 100.0, 1150, 99.5, 100.5),    # at previous bid -> sell 50
        tick("2026-12-02T09:30:04", 100.2, 1180, 99.5, 100.5),    # between, uptick -> buy 30
        tick("2026-12-02T09:30:05", 100.2, 1190, 99.5, 100.5),    # between, same price -> previous side (buy) 10
        tick("2026-12-02T09:30:06", 100.2, 1190, 99.5, 100.5),    # no volume change -> ignored
    ]]
    c = T.classify(rows)
    assert [(dv, s) for _, dv, s in c] == [(100, "buy"), (50, "sell"), (30, "buy"), (10, "buy")]


def test_bars_cumulative_delta_imbalance_and_recorder(tmp_path):
    rec = T.Recorder(tmp_path)
    for t in [tick("2026-12-02T09:30:01", 100.0, 1000, 99.5, 100.5),
              tick("2026-12-02T09:31:00", 100.5, 1200, 100.0, 101.0),
              tick("2026-12-02T09:35:10", 99.0, 1500, 98.5, 99.5, bq=500, sq=1500)]:
        rec.write("NIFTYFUT", t)
    rows = rec.read("2026-12-02", "NIFTYFUT")
    b = T.bars(rows)
    assert [x["delta"] for x in b] == [200.0, -300.0] and b[-1]["cum_delta"] == -100.0
    assert b[-1]["imbalance"] == (500 - 1500) / 2000
    assert "WITHOUT buying" in T.confirmation(b, 1) and "sellers behind" in T.confirmation(b, -1)
    assert "not enough" in T.confirmation(b[:1], 1)
