from datetime import date

import pravin_derivs as D
from pravin_derivs import Row


def test_buildup_four_way():
    assert D.buildup(+10, +500) == "long build-up"
    assert D.buildup(-10, +500) == "short build-up"
    assert D.buildup(+10, -500) == "short covering"
    assert D.buildup(-10, -500) == "long unwinding"
    assert D.buildup(0, 500) == "neutral"


def test_max_pain_hand_example():
    # at 100: puts at 110 owe 10*100 = 1000; at 110: calls at 100 owe 10*50 = 500  -> 110
    rows = [Row(100, call_oi=50, put_oi=0), Row(110, call_oi=0, put_oi=100), Row(120, call_oi=0, put_oi=0)]
    assert D.max_pain(rows) == 110


def test_walls_pcr_and_fresh_writing():
    rows = [Row(24800, 1000, 9000, 0, 2000), Row(24900, 3000, 5000), Row(25000, 4000, 3000),
            Row(25100, 12000, 1000, 5000, 0), Row(25200, 7000, 500)]
    a = D.analyse(rows, spot=24960, step=100)
    assert a["resistance"][0]["strike"] == 25100 and a["support"][0]["strike"] == 24800
    assert abs(a["pcr"] - 18500 / 27000) < 1e-9
    assert a["fresh_call_writing"] == 25100 and a["fresh_put_writing"] == 24800
    assert any("PCR 0.69: call-heavy" in s for s in a["summary"])
    assert D.analyse([], 1, 1)["available"] is False


def test_snapshot_round_trip_gives_oi_change(tmp_path):
    D.save_snapshot(date(2026, 12, 1), "NIFTY", [Row(25000, 1000, 2000)], tmp_path)
    t = D.with_changes([Row(25000, 1500, 1800)], D.load_snapshot(date(2026, 12, 1), "NIFTY", tmp_path))
    assert (t[0].call_oi_chg, t[0].put_oi_chg) == (500, -200)


def test_percentile_needs_history_and_vix_context():
    assert D.percentile([1, 2, 3], 2) is None
    assert D.percentile(list(range(100)), 49.5) == 50.0
    v = D.vix_context([12.0] * 70 + [21.0])
    assert v["level"] == "high fear" and v["percentile_1y"] == 100.0 and "smaller size" in v["meaning"]
    assert D.vix_context([])["available"] is False


def test_chain_from_kite_picks_nearest_expiry_and_window():
    inst = [{"name": "NIFTY", "instrument_type": t, "expiry": e, "strike": s, "tradingsymbol": f"N{e.day}_{s}{t}"}
            for e in (date(2026, 12, 8), date(2026, 12, 15)) for s in (24900, 25000, 25100, 26000) for t in ("CE", "PE")]

    class K:
        def quote(self, syms):
            self.asked = syms
            return {s: {"oi": 100, "last_price": 50} for s in syms}
    k = K()
    rows = D.chain_from_kite(k, inst, "NIFTY", 25010, 100, width=1, today=date(2026, 12, 1))
    assert [r.strike for r in rows] == [24900, 25000, 25100] and all(s.startswith("NFO:N8_") for s in k.asked)
    assert rows[0].call_oi == 100 and rows[0].put_ltp == 50
