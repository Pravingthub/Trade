import gzip
from collections import namedtuple
from datetime import date, datetime, timedelta

import pravin_depth as DR
from pravin_quant import IST

Usage = namedtuple("Usage", "total used free")


def _tick(tok, px, t):
    return {"instrument_token": tok, "last_price": px, "last_traded_quantity": 65, "volume_traded": 1000,
            "average_traded_price": px - 1, "oi": 5000, "total_buy_quantity": 900, "total_sell_quantity": 700,
            "exchange_timestamp": t, "last_trade_time": t,
            "depth": {"buy": [{"price": px - 0.5, "quantity": 130, "orders": 2}] * 5,
                      "sell": [{"price": px + 0.5, "quantity": 65, "orders": 1}] * 5}}


def test_row_keeps_all_five_levels_and_blanks_for_index_ticks():
    t = datetime(2026, 12, 8, 9, 20, 1, tzinfo=IST)
    r = DR.row(_tick(1, 120.25, t), t)
    assert len(r) == len(DR.COLUMNS)
    d = dict(zip(DR.COLUMNS, r))
    assert d["ts"] == "2026-12-08T09:20:01+05:30" and d["ltp"] == "120.25" and d["b5p"] == "119.75" and d["a1q"] == "65"
    idx = dict(zip(DR.COLUMNS, DR.row({"instrument_token": 256265, "last_price": 25800.0}, t)))
    assert idx["ltp"] == "25800" and idx["b1p"] == "" and idx["oi"] == ""


def test_option_picks_nearest_expiry_atm_plus_minus_five():
    nfo = []
    for exp in (date(2026, 12, 8), date(2026, 12, 15)):
        for k in range(25400, 26301, 50):
            for typ in ("CE", "PE"):
                nfo.append({"name": "NIFTY", "instrument_type": typ, "segment": "NFO-OPT", "expiry": exp,
                            "strike": float(k), "tradingsymbol": f"N{exp:%d}{k}{typ}", "instrument_token": hash((exp, k, typ)) % 10**8})
    p = DR.option_picks(nfo, {"NIFTY50": 25834.15}, date(2026, 12, 8))
    strikes = sorted({m["strike"] for m in p.values()})
    assert strikes == [25600.0 + 50 * i for i in range(11)] and len(p) == 22
    assert {m["expiry"] for m in p.values()} == {"2026-12-08"}


def test_recorder_appends_one_valid_gzip_per_day(tmp_path):
    now = [datetime(2026, 12, 8, 9, 20, tzinfo=IST)]
    rec = DR.DepthRecorder(root=tmp_path, clock=lambda: now[0], disk=lambda p: Usage(100e9, 50e9, 50e9))
    rec.describe({1: {"symbol": "NIFTY26D0825800CE", "kind": "option"}})
    rec.add([_tick(1, 120.0, now[0])])
    now[0] += timedelta(seconds=6)
    rec.add([_tick(1, 121.0, now[0])])                     # flush: both rows written
    now[0] += timedelta(seconds=6)
    rec.add([_tick(1, 122.0, now[0])])                     # second flush appends another gzip member
    with gzip.open(tmp_path / "2026-12-08" / "ticks.csv.gz", "rt") as g:
        lines = g.read().splitlines()
    assert lines[0].startswith("ts,token,ltp") and len(lines) == 4 and lines[-1].split(",")[2] == "122"
    assert (tmp_path / "2026-12-08" / "instruments.json").exists()


def test_recorder_ignores_after_hours_stops_on_low_disk_and_prunes(tmp_path):
    said = []
    old = tmp_path / "2026-01-02"
    old.mkdir()
    now = [datetime(2026, 12, 8, 15, 45, tzinfo=IST)]
    rec = DR.DepthRecorder(root=tmp_path, clock=lambda: now[0], say=said.append,
                           disk=lambda p: Usage(100e9, 98e9, 2e9))
    rec.add([_tick(1, 1.0, now[0])])
    assert rec.buf == []                                    # after 15:30: nothing kept
    now[0] = datetime(2026, 12, 8, 10, 0, tzinfo=IST)
    rec.add([_tick(1, 1.0, now[0])])
    now[0] += timedelta(seconds=6)
    rec.add([_tick(1, 1.0, now[0])])
    assert said and "only 2.0 GB free" in said[0] and not (tmp_path / "2026-12-08" / "ticks.csv.gz").exists()
    assert not old.exists()                                 # older than the keep window: deleted
    rec.add([_tick(1, 1.0, now[0] + timedelta(seconds=30))])
    assert rec.buf == [] and len(said) == 1                 # stopped for the day, said once
