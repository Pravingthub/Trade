"""The trading day's structure: pre-open gap, expiry day, F&O ban list, time-of-day phase.

Pre-open (09:08)  NSE's pre-open session fixes the opening price at 09:08. Reading
                  the indicative open against yesterday's close and today's CPR tells
                  you which plan case is live before 09:15 (the gap surprise problem).
Expiry day        weekly index options lose time value fastest on expiry day; the
                  rules tighten (no fresh option buying late in the day).
F&O ban list      NSE's daily list of stocks where new F&O positions are not allowed
                  (official file: archives.nseindia.com/content/fo/fo_secban.csv;
                  fetch it from your own computer: NSE blocks many cloud servers).
Phase             opening volatility, trend window, midday lull, afternoon, no new trades.
"""
from __future__ import annotations

import re
import urllib.request
from datetime import date, datetime, time

BAN_URL = "https://archives.nseindia.com/content/fo/fo_secban.csv"


# ---------------------------------------------------------------- pre-open
def read_preopen(prev_close: float, indicative_open: float, cpr_top: float, cpr_bottom: float, atr: float) -> dict:
    gap = indicative_open - prev_close
    gap_pct = gap / prev_close * 100
    size = abs(gap) / atr if atr else 0.0
    kind = ("flat open" if abs(gap_pct) < 0.15 else
            ("large gap up" if gap > 0 else "large gap down") if size >= 0.5 else
            ("gap up" if gap > 0 else "gap down"))
    if indicative_open > cpr_top:
        side, case = "above", "LONG case is live: wait for a 5-minute close above the CPR top after 09:30"
    elif indicative_open < cpr_bottom:
        side, case = "below", "SHORT case is live: wait for a 5-minute close below the CPR bottom after 09:30"
    else:
        side, case = "inside", "INSIDE case: no trade until a 5-minute close outside the CPR after 09:30"
    caution = ("Large gaps often retrace part of the move in the first 15-30 minutes: do not chase the open."
               if size >= 0.5 else "")
    return {"indicative_open": indicative_open, "gap": gap, "gap_pct": gap_pct, "gap_atr": size, "kind": kind,
            "vs_cpr": side, "case": case, "caution": caution,
            "text": f"Pre-open: indicative {indicative_open:,.2f} ({gap_pct:+.2f}%, {kind}), {side} the CPR. {case}."
                    + (f" {caution}" if caution else "")}


def preopen_from_kite(kite, symbol: str = "NSE:NIFTY 50") -> tuple[float, float] | None:
    """(indicative open, previous close) once the 09:08 price is set; None before that."""
    q = kite.quote([symbol]).get(symbol) or {}
    ltp, prev = q.get("last_price"), (q.get("ohlc") or {}).get("close")
    return (float(ltp), float(prev)) if ltp and prev else None


# ---------------------------------------------------------------- expiry day
def expiry_info(today: date, expiries: list[date]) -> dict:
    """Nearest expiry from the instrument master (never hard-coded weekdays: NSE changes them)."""
    future = sorted(e for e in set(expiries) if e >= today)
    if not future:
        return {"known": False, "text": "Expiry dates unknown: download the Kite instrument master."}
    nxt = future[0]
    days = (nxt - today).days
    if days == 0:
        rules = ["Expiry day: option premiums lose time value fastest today.",
                 "No fresh option buying after 13:30; prefer in-the-money strikes or next week's expiry.",
                 "Moves near big OI strikes can be pinned; breakouts need extra confirmation."]
    elif days == 1:
        rules = ["Day before expiry: weekly options already decay quickly; size down or use next week's expiry."]
    else:
        rules = []
    return {"known": True, "next_expiry": nxt.isoformat(), "days_to_expiry": days, "is_expiry_day": days == 0,
            "rules": rules, "text": rules[0] if rules else f"Next expiry {nxt:%a %d %b} ({days} days)."}


# ---------------------------------------------------------------- F&O ban list
def parse_ban_list(text: str) -> list[str]:
    """NSE's file: a header line, then 'n,SYMBOL' lines (format has varied; parse defensively)."""
    out = []
    for line in text.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) >= 2 and parts[0].isdigit() and re.fullmatch(r"[A-Z0-9&\-]{1,20}", parts[1]):
            out.append(parts[1])
    return out


def fetch_ban_list(getter=None) -> dict:
    def _get(url):
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Vriddhi personal research)",
                                                   "Accept": "text/csv,*/*"})
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.read().decode("utf-8", "ignore")
    try:
        text = (getter or _get)(BAN_URL)
    except Exception as e:                       # never block the day on this file
        return {"ok": False, "symbols": [], "reason": f"ban list not fetched ({str(e)[:80]}); check nseindia.com"}
    head = text.splitlines()[0] if text else ""
    return {"ok": True, "symbols": parse_ban_list(text), "header": head[:80]}


# ---------------------------------------------------------------- time of day
PHASES = [(time(9, 0), time(9, 15), "pre-open", "Opening price being discovered."),
          (time(9, 15), time(9, 30), "opening volatility", "No entries: let the open settle."),
          (time(9, 30), time(11, 30), "trend window", "Main window for CPR breakouts."),
          (time(11, 30), time(13, 30), "midday lull", "Lower follow-through: be selective, breakouts fail more often."),
          (time(13, 30), time(14, 30), "afternoon", "Moves can resume; last entries before 14:30."),
          (time(14, 30), time(15, 30), "no new trades", "Manage or exit open positions; flat by 15:15.")]


def phase(now: datetime) -> dict:
    t = now.time()
    for a, b, name, note in PHASES:
        if a <= t < b:
            return {"phase": name, "note": note}
    return {"phase": "closed", "note": "Market closed."}
