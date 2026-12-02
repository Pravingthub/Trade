import pravin_breadth as B

W = {"HDFCBANK": 10.0, "ICICIBANK": 9.0, "RELIANCE": 8.0}


def test_narrow_move_hand_example():
    # index 25,000 up 0.4% = +100 pts; HDFCBANK +2% -> 25000*10*2/10000 = 50 pts; ICICI +1% -> 22.5; RELIANCE 0
    r = B.contribution(25000, 0.4, {"HDFCBANK": 2.0, "ICICIBANK": 1.0, "RELIANCE": 0.0}, W)
    assert abs(r["heavyweight_points"] - 72.5) < 1e-9 and r["verdict"] == "narrow"
    assert r["rows"][0]["symbol"] == "HDFCBANK" and "72%" in r["text"]


def test_broad_divergent_flat_and_missing():
    assert B.contribution(25000, 1.0, {"HDFCBANK": 0.2, "ICICIBANK": 0.1, "RELIANCE": 0.1}, W)["verdict"] == "broad"
    assert B.contribution(25000, 0.5, {"HDFCBANK": -1.0, "ICICIBANK": -0.5, "RELIANCE": 0.0}, W)["verdict"] == "divergent"
    assert B.contribution(25000, 0.01, {"HDFCBANK": 0.5}, W)["verdict"] == "flat"
    assert B.contribution(25000, 1.0, {}, {})["available"] is False


def test_weights_from_config_have_a_source():
    w = B.load_weights("NIFTY50")
    assert w["weights"]["HDFCBANK"] == 11.09 and "factsheet, 30 Nov 2026" in w["source"]


def test_changes_from_kite():
    class K:
        def quote(self, keys): return {"NSE:HDFCBANK": {"last_price": 102, "ohlc": {"close": 100}}}
    c = B.changes_from_kite(K(), ["HDFCBANK", "RELIANCE"])
    assert list(c) == ["HDFCBANK"] and abs(c["HDFCBANK"] - 2.0) < 1e-9          # no quote -> left out, not guessed
