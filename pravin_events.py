"""Event calendar on the live desk: what today holds, and when to hold back new trade ideas.

Reads the same verified calendar the morning brief uses (events.csv: RBI policy, Fed decisions, CPI, GDP,
US jobs ...; only rows marked verified=yes count) and adds option expiry days, which are worked out here.

    python pravin_events.py today        # what today holds
    python pravin_events.py next 30      # the next 30 days

During an event inside market hours (for example 09:45-10:45 around a 10:00 RBI decision) the live desk
sends no new trade ideas: price swings there are news-driven, not setups. Events after 15:30 (US data,
India CPI) are warned about at the next open.
"""
from __future__ import annotations

import argparse
from datetime import date, datetime, time, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent
EVENTS = ROOT / "events.csv"
OPEN, CLOSE = time(9, 15), time(15, 30)
WINDOW = {"high": (15, 45), "medium": (10, 20)}        # minutes before / after an in-session event
LONG_EVENTS = {"budget": 120}                          # events that keep moving the market for longer


def _expiries(day: date, is_session) -> list[dict]:
    """NIFTY weekly expiry (Tuesday, or the session before when shut) and the monthly one (last of the month)."""
    if day < date(2025, 9, 1):
        return []
    tue = day + timedelta(days=(1 - day.weekday()) % 7)
    exp = tue
    while not is_session(exp) and exp > tue - timedelta(days=4):
        exp -= timedelta(days=1)
    if exp != day:
        return []
    monthly = (tue + timedelta(days=7)).month != tue.month
    return [{"name": "Monthly expiry (NIFTY and BANKNIFTY)" if monthly else "NIFTY weekly expiry", "impact": "medium",
             "kind": "info", "time": None, "pause": None,
             "note": "Option premiums melt fast today; moves after 14:00 can be sharp. Smaller size."}]


def for_day(day: date, is_session=lambda d: d.weekday() < 5, path: Path | None = None) -> list[dict]:
    """Everything that can move this session, most important first."""
    import pravin_brief as PB
    out = []
    p = path or EVENTS
    rows = PB.load_events(p, day, 1, is_session) if p.exists() else []
    for r in rows:
        if r["affects_session"] != day.isoformat():
            continue
        impact = (r.get("impact") or "medium").strip().lower()
        t_s = (r.get("time_ist") or "").strip()
        t = time.fromisoformat(t_s) if t_s else None
        live = r["date"] == day.isoformat() and t is not None and OPEN <= t < CLOSE
        pause = None
        if live:
            before, after = WINDOW.get(impact, WINDOW["medium"])
            after = next((m for k, m in LONG_EVENTS.items() if k in r["event"].lower()), after)
            at = datetime.combine(day, t)
            pause = ((at - timedelta(minutes=before)).time(), (at + timedelta(minutes=after)).time())
        name = r["event"] if live or r["date"] == day.isoformat() and t is None else \
            f"{r['event']} (released while India was closed)"
        out.append({"name": name, "impact": impact, "kind": "live" if live else "before_open", "time": t if live else None,
                    "pause": pause, "note": r.get("reading", "")})
    out += _expiries(day, is_session)
    order = {"high": 0, "medium": 1}
    return sorted(out, key=lambda e: (order.get(e["impact"], 2), e["time"] or time(0)))


def pause_at(now: datetime, events: list[dict]) -> dict | None:
    """The event whose no-new-trades window covers this moment, if any."""
    t = now.time()
    for e in events:
        if e.get("pause") and e["pause"][0] <= t < e["pause"][1]:
            return e
    return None


def line(e: dict) -> str:
    when = f" {e['time']:%H:%M}" if e.get("time") else ""
    win = f" · no new trades {e['pause'][0]:%H:%M}-{e['pause'][1]:%H:%M}" if e.get("pause") else ""
    icon = "🔴" if e["impact"] == "high" else "🟠"
    return f"{icon} {e['name']}{when}{win}"


def morning_message(day: date, events: list[dict], status: dict | None = None) -> str | None:
    stale = status is not None and not status.get("checked")
    if not events and not stale:
        return None
    L = [f"📅 Today ({day:%a %d %b}): what can move the market"]
    for e in events:
        L.append(line(e))
        if e.get("note"):
            L.append(f"   {e['note']}")
    if not events:
        L.append("Nothing scheduled in the calendar.")
    if any(e["impact"] == "high" for e in events):
        L.append("High-impact day: expect bigger swings. Smaller size, wider stops, or sit it out.")
    if stale:
        L.append(f"⚠️ The event calendar is not up to date ({status.get('detail')}). Ask Claude to re-check it.")
    return "\n".join(L)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["today", "next"])
    ap.add_argument("days", nargs="?", type=int, default=30)
    a = ap.parse_args(argv)
    from pravin_schedule import trading_calendar
    cal = trading_calendar()
    today = datetime.now().date()
    days = [today] if a.cmd == "today" else [today + timedelta(days=i) for i in range(a.days)]
    for d in days:
        if cal.is_session(d):
            ev = for_day(d, cal.is_session)
            if ev or a.cmd == "today":
                print(f"{d:%a %d %b}: " + ("; ".join(line(e) for e in ev) if ev else "nothing scheduled"))


if __name__ == "__main__":
    main()
