import pravin_registry as REG


def test_seed_once_then_record_and_update(tmp_path, monkeypatch):
    monkeypatch.setattr(REG, "PATH", tmp_path / "registry.csv")
    assert REG.seed() == 13 and REG.seed() == 0
    rid = REG.record("Spread calibration", "h", "NIFTY", "d", "4 groups", "MEASUREMENT", "0 groups")
    assert rid == "R14"
    REG.record("Context filters and exits", "h", "NIFTY", "d", "360 per index", "REJECTED", "0 passed", run_id="R13")
    rows = REG._rows()
    assert len(rows) == 14 and next(r for r in rows if r["run_id"] == "R13")["label"] == "REJECTED"
    assert next(r for r in rows if r["run_id"] == "R05")["label"] == "VALIDATED FOR PAPER TRADING"
