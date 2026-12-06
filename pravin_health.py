"""Health guard: tells you (Telegram + a box on the desk) when something quietly stops working.

Checked every 20 seconds by the desk's supervisor:
  Zerodha login     no login by 09:05 on a trading day → no alerts or recording until you log in
  Live feed         no price update for 2 minutes during the session (and when it comes back)
  News              the news feeds failing for 10 minutes during the session
  Global markets    the 7:50 fetch did not produce today's file
  Disk              the server's disk more than 85% full
  Backup            the journal (every suggestion, decision and result) copied nightly at 23:30, 14 kept
  Restart           the desk restarting during market hours
"""
from __future__ import annotations

import shutil
import sqlite3
from datetime import datetime, time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
BACKUPS = ROOT / "data" / "backups"
KEEP_BACKUPS = 14
LOGIN_BY = time(9, 5)
FEED_QUIET_S = 120
NEWS_FAIL_S = 600
DISK_PCT = 85
BACKUP_AT = time(23, 30)


class Health:
    def __init__(self, notify=None, root: Path = ROOT):
        self.notify = notify or (lambda text, key: None)
        self.root = root
        self.sent: set[str] = set()
        self.items: dict[str, dict] = {}
        self.news_fail_since: datetime | None = None
        self.news_ok_at: datetime | None = None
        self.feed_down = False
        self.backup_day = None

    # ------------------------------------------------------------------ helpers
    def _say(self, key: str, text: str) -> None:
        if key not in self.sent:
            self.sent.add(key)
            try:
                self.notify(text, key)
            except Exception as e:
                print("health notify failed:", e)

    def _set(self, name: str, ok: bool | None, detail: str) -> None:
        self.items[name] = {"name": name, "ok": ok, "detail": detail}

    def snapshot(self) -> list[dict]:
        order = ["Zerodha login", "Live feed", "News", "Global markets", "Disk", "Backup"]
        return [self.items[k] for k in order if k in self.items]

    # ------------------------------------------------------------------ events from the supervisor
    def started(self, now: datetime, session: bool) -> None:
        if session and time(9, 0) <= now.time() < time(15, 30):
            self._say(f"restart-{now:%Y%m%d%H%M}", f"ℹ️ The desk restarted at {now:%H:%M}. Journal and today's alerts are kept; "
                                                    "it reads today's candles again before going live.")

    def note_news(self, ok: bool, now: datetime) -> None:
        if ok:
            self.news_ok_at, self.news_fail_since = now, None
        elif self.news_fail_since is None:
            self.news_fail_since = now

    # ------------------------------------------------------------------ the checks
    def check(self, now: datetime, session: bool, has_token: bool, engine=None, market: bool = False) -> None:
        t, day = now.time(), now.date()
        # Zerodha login
        if session and t >= LOGIN_BY and t < time(15, 30):
            if has_token:
                self._set("Zerodha login", True, "logged in for today")
            else:
                self._set("Zerodha login", False, "not logged in: no alerts or recording")
                self._say(f"login-{day}", "🔴 No Zerodha login yet: no alerts, no paper straddle and no recording today "
                                          "until you log in (desk → Zerodha login).")
        elif has_token:
            self._set("Zerodha login", True, "logged in for today")
        else:
            self._set("Zerodha login", None, "needed before 09:10 on trading days")
        # live feed
        if market and engine is not None and getattr(engine, "mode", "") == "live" and t >= time(9, 16):
            ticks = [w.last_tick for w in getattr(engine, "watchers", {}).values() if getattr(w, "last_tick", None)]
            last = max(ticks) if ticks else None
            quiet = (now - last).total_seconds() if last else None
            if quiet is not None and quiet <= FEED_QUIET_S:
                self._set("Live feed", True, f"last price {int(quiet)} s ago")
                if self.feed_down:
                    self.feed_down = False
                    self._say(f"feed-up-{now:%Y%m%d%H%M}", f"🟢 Live prices are flowing again ({now:%H:%M}).")
            else:
                self._set("Live feed", False, "no price update for over 2 minutes" if last else "no prices yet")
                if not self.feed_down:
                    self.feed_down = True
                    self._say(f"feed-down-{now:%Y%m%d%H%M}", "🔴 No live prices for over 2 minutes: alerts and stops are "
                                                             "not being watched. Check the desk; re-login if it says so.")
        elif not market:
            self._set("Live feed", None, "market closed")
        # news
        if market and self.news_fail_since and (now - self.news_fail_since).total_seconds() >= NEWS_FAIL_S:
            self._set("News", False, f"failing since {self.news_fail_since:%H:%M}")
            self._say(f"news-{now:%Y%m%d%H}", "🟠 The news feeds have been failing for 10 minutes: big-news pauses are off "
                                              "until they recover.")
        elif self.news_ok_at:
            self._set("News", True, f"checked {self.news_ok_at:%H:%M}")
        else:
            self._set("News", None, "checked every 2 minutes in market hours")
        # global markets (fetched 07:50 on trading days)
        if session and t >= time(8, 0):
            gf = self.root / "data" / "global.json"
            try:
                import json
                as_of = json.loads(gf.read_text()).get("as_of")
            except Exception:
                as_of = None
            if as_of == day.isoformat():
                self._set("Global markets", True, "today's file is in")
            else:
                self._set("Global markets", False, "today's 7:50 fetch is missing")
                self._say(f"global-{day}", "🟠 Global markets were not fetched this morning (FRED). The desk's Global box "
                                           "shows older numbers.")
        # disk
        try:
            u = shutil.disk_usage(self.root)
            pct = round(100 * u.used / u.total)
            self._set("Disk", pct < DISK_PCT, f"{pct}% used")
            if pct >= DISK_PCT:
                self._say(f"disk-{day}", f"🟠 The server's disk is {pct}% full. Tell Claude: old downloads can be cleared.")
        except OSError:
            pass
        # nightly backup
        if t >= BACKUP_AT and self.backup_day != day:
            self.backup_day = day
            try:
                f = backup(self.root / "journal.db", BACKUPS, day)
                self._set("Backup", True, f"journal saved {day:%d %b} ({f.name})")
            except Exception as e:
                self._set("Backup", False, f"failed: {str(e)[:60]}")
                self._say(f"backup-{day}", f"🟠 Tonight's journal backup failed: {str(e)[:100]}")
        elif "Backup" not in self.items:
            last = sorted(BACKUPS.glob("journal-*.db"))[-1:] if BACKUPS.exists() else []
            self._set("Backup", bool(last) or None, f"last: {last[0].stem[8:]}" if last else "nightly at 23:30")


def backup(db: Path, folder: Path, day, keep: int = KEEP_BACKUPS) -> Path:
    """A consistent copy of the SQLite journal (safe while the desk is writing), oldest copies pruned."""
    folder.mkdir(parents=True, exist_ok=True)
    dest = folder / f"journal-{day:%Y%m%d}.db"
    src = sqlite3.connect(db)
    try:
        out = sqlite3.connect(dest)
        with out:
            src.backup(out)
        out.close()
    finally:
        src.close()
    for old in sorted(folder.glob("journal-*.db"))[:-keep]:
        old.unlink(missing_ok=True)
    return dest

