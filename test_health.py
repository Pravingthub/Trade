import sqlite3
from datetime import date, datetime, time, timedelta

import pravin_health as H
from pravin_quant import IST


def _global(root):
    (root / "data").mkdir(exist_ok=True)
    (root / "data" / "global.json").write_text('{"as_of": "2026-12-08"}')


def at(h, m, d=date(2026, 12, 8)):
    return datetime.combine(d, time(h, m), tzinfo=IST)


class W:
    def __init__(self, t):
        self.last_tick = t


class E:
    mode = "live"

    def __init__(self, t):
        self.watchers = {"NIFTY50": W(t)}


def test_login_missing_at_1045_alerts_once(tmp_path):
    _global(tmp_path)
    sent = []
    h = H.Health(lambda text, key: sent.append(text), root=tmp_path)
    h.check(at(10, 30), True, False)                                       # your usual login time: no alarm yet
    assert not sent
    h.check(at(10, 45), True, False)
    h.check(at(10, 46), True, False)
    assert len(sent) == 1 and sent[0].startswith("🔴 No Zerodha login")
    assert next(x for x in h.snapshot() if x["name"] == "Zerodha login")["ok"] is False


def test_feed_silence_and_recovery(tmp_path):
    _global(tmp_path)
    sent = []
    h = H.Health(lambda text, key: sent.append(text), root=tmp_path)
    h.check(at(10, 0), True, True, E(at(9, 59)), market=True)
    assert not sent
    h.check(at(10, 3), True, True, E(at(10, 0)), market=True)
    h.check(at(10, 4), True, True, E(at(10, 0)), market=True)
    assert len(sent) == 1 and sent[0].startswith("🔴 No live prices")
    h.check(at(10, 6), True, True, E(at(10, 6)), market=True)
    assert sent[-1].startswith("🟢 Live prices are flowing again")


def test_news_failing_for_ten_minutes(tmp_path):
    sent = []
    h = H.Health(lambda text, key: sent.append(text), root=tmp_path)
    h.note_news(False, at(11, 0))
    h.check(at(11, 5), True, True, market=True)
    assert not any("news" in s.lower() for s in sent)
    h.check(at(11, 10), True, True, market=True)
    assert any(s.startswith("🟠 The news feeds") for s in sent)
    h.note_news(True, at(11, 12))
    h.check(at(11, 12), True, True, market=True)
    assert next(x for x in h.snapshot() if x["name"] == "News")["ok"] is True


def test_global_file_missing_after_eight(tmp_path):
    sent = []
    h = H.Health(lambda text, key: sent.append(text), root=tmp_path)
    h.check(at(8, 5), True, True)
    assert any("Global markets were not fetched" in s for s in sent)
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "global.json").write_text('{"as_of": "2026-12-08"}')
    h.check(at(8, 6), True, True)
    assert next(x for x in h.snapshot() if x["name"] == "Global markets")["ok"] is True


def test_backup_copies_the_journal_and_keeps_fourteen(tmp_path):
    db = tmp_path / "journal.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE t (x)")
    con.execute("INSERT INTO t VALUES (42)")
    con.commit()
    folder = tmp_path / "b"
    for k in range(16):
        H.backup(db, folder, date(2026, 11, 1) + timedelta(days=k))
    files = sorted(folder.glob("journal-*.db"))
    assert len(files) == 14 and files[-1].name == "journal-20261116.db"
    assert sqlite3.connect(files[-1]).execute("SELECT x FROM t").fetchone()[0] == 42


def test_restart_in_market_hours_is_reported(tmp_path):
    sent = []
    h = H.Health(lambda text, key: sent.append(text), root=tmp_path)
    h.started(at(7, 0), True)
    assert not sent
    h.started(at(11, 0), True)
    assert sent and sent[0] == "🔄 Desk restarted 11:00 · alerts kept"
