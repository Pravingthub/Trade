"""The week in real data: every card the desk sent you, what the market did with it, and what you did.

Two outputs, both read-only:
  scorecard(...)   the Friday Telegram summary, sent after the close on the last session of the week:
                   cards by verdict (🟢 / 🟡 / 🔴), by what you did (took / skipped / not marked), by time
                   of day, by kind of level reaction and by index. Average R and win rate for each.
  review(...)      one line per card for a deeper look (python pravin_scorecard.py review): verdict, result,
                   how far it went your way and against you before 15:15 (in R), which side of EMA 21 it
                   came from, plus the biggest moves of each day that came with no card.

"Win" = the index reached the card's own target, or closed in profit at 15:15.
Ideas only rebuilt from candles after a restart (never sent to you) are left out.
"""
from __future__ import annotations

import argparse
import re
from collections import defaultdict
from datetime import date, datetime, time, timedelta

import pandas as pd

from pravin_quant import IST

SHORT = {"NIFTY50": "NIFTY", "BANKNIFTY": "BANKNIFTY"}
BUCKETS = ((time(9, 15), time(11, 0), "09:15-11:00"), (time(11, 0), time(13, 0), "11:00-13:00"),
           (time(13, 0), time(15, 30), "13:00-15:00"))
MOVE_PCT = 0.40                # a "big move": this much in 30 minutes
MOVE_BARS = 6


def week_of(d: date) -> tuple[date, date]:
    mon = d - timedelta(days=d.weekday())
    return mon, mon + timedelta(days=4)


def cards(con, start: date, end: date) -> list[dict]:
    import pravin_trades as TR
    TR.ensure(con)
    rows = con.execute("SELECT * FROM suggestions WHERE day BETWEEN ? AND ? AND source='desk' AND COALESCE(replayed,0)=0 "
                       "ORDER BY created_at", (start.isoformat(), end.isoformat())).fetchall()
    return [dict(r) for r in rows]


def kind_of(name: str | None) -> str:
    n = (name or "").lower()
    if "level reaction" not in n:
        return "coded rule"
    for k in ("broke above", "broke below", "bounced off", "was rejected at", "rejected at"):
        if k in n:
            return {"broke above": "break", "broke below": "break", "bounced off": "bounce"}.get(k, "rejection")
    return "level reaction"


def level_of(name: str | None) -> str:
    m = re.search(r"(?:above|below|off|at) (.+)$", name or "")
    lv = (m.group(1) if m else "").strip()
    for fam, keys in (("Camarilla", ("Cam ",)), ("Weekly / monthly", ("Weekly", "Monthly", "Prev week", "Prev month")),
                      ("CPR", ("CPR",)), ("Pivot / R / S", ("Pivot", "R1", "R2", "R3", "S1", "S2", "S3")),
                      ("PDH / PDL", ("PDH", "PDL")), ("Opening range", ("Opening-range",)), ("Round number", ("Round",)),
                      ("OI wall", ("wall",)), ("VWAP", ("VWAP",)), ("Virgin CPR", ("Virgin",))):
        if any(k in lv for k in keys):
            return fam
    return lv or "other"


def _stats(rs: list[float]) -> str:
    if not rs:
        return "none"
    n, w = len(rs), sum(1 for r in rs if r > 0)
    return f"{n} card{'s' if n != 1 else ''} · won {w} ({100 * w / n:.0f}%) · avg {sum(rs) / n:+.2f}R · total {sum(rs):+.1f}R"


def scorecard(rows: list[dict], start: date, end: date) -> str:
    done = [r for r in rows if r.get("outcome_r") is not None]
    L = [f"📊 Week {start:%d %b}–{end:%d %b}: {len(rows)} cards sent, {len(done)} finished"]
    if not done:
        return L[0] + "\nNo finished cards this week."
    L.append("All cards (market, paper): " + _stats([r["outcome_r"] for r in done]))
    groups = [("By verdict", lambda r: r.get("verdict") or "before checks"),
              ("What you did", lambda r: {"took": "took", "skipped": "skipped"}.get(r["status"], "not marked")),
              ("Time of day", lambda r: next((b[2] for b in BUCKETS
                                              if b[0] <= datetime.fromisoformat(r["created_at"]).astimezone(IST).time() < b[1]),
                                             "other")),
              ("Kind", lambda r: kind_of(r.get("setup_name"))),
              ("Level", lambda r: level_of(r.get("setup_name"))),
              ("Index", lambda r: SHORT.get(r["instrument"], r["instrument"]))]
    for title, key in groups:
        g = defaultdict(list)
        for r in done:
            g[key(r)].append(r["outcome_r"])
        L.append(f"\n{title}")
        for k, rs in sorted(g.items(), key=lambda kv: -sum(kv[1]) / len(kv[1])):
            L.append(f"  {k}: {_stats(rs)}")
    mine = [r for r in rows if r["status"] == "took" and r.get("my_net") is not None]
    if mine:
        L.append(f"\nYour trades: {len(mine)} closed · ₹{sum(r['my_net'] for r in mine):,.0f} after charges")
    L.append("\nOne week is too few cards to judge anything; the pattern starts to mean something after 3-4 weeks.")
    return "\n".join(L)


# ---------------------------------------------------------------- the deeper look
def _ema(s: pd.Series, n: int) -> pd.Series:
    return s.ewm(span=n, adjust=False).mean()


def excursion(bars: pd.DataFrame, c: dict) -> tuple[float, float, str]:
    """Best and worst move in R before 15:15 after the card, and the side of EMA 21 it came from."""
    at = datetime.fromisoformat(c["created_at"]).astimezone(IST)
    d = 1 if c["side"] == "long" else -1
    risk = abs(c["entry"] - c["stop"]) or 1e-9
    ema = _ema(bars["close"], 21)
    before = bars[bars.index <= at]
    side = "?"
    if len(before):
        above = float(before["close"].iloc[-1]) > float(ema[before.index[-1]])
        side = ("with" if above == (d == 1) else "against") + " EMA 21"
    after = bars[(bars.index > at) & (bars.index.time <= time(15, 15))]
    if not len(after):
        return 0.0, 0.0, side
    best = float(((after["high"] if d == 1 else after["low"]) - c["entry"]).mul(d).max()) / risk
    worst = float(((after["low"] if d == 1 else after["high"]) - c["entry"]).mul(d).min()) / risk
    return best, worst, side


def big_moves(bars: pd.DataFrame, day_cards: list[dict], iid: str) -> list[str]:
    """Moves of MOVE_PCT in 30 minutes with no card on this index from 10 minutes before to the end."""
    out, b = [], bars[bars.index.time <= time(15, 15)]
    k = MOVE_BARS
    while k < len(b):
        a, z = float(b["close"].iloc[k - MOVE_BARS]), float(b["close"].iloc[k])
        pct = (z / a - 1) * 100
        if abs(pct) >= MOVE_PCT:
            t0, t1 = b.index[k - MOVE_BARS], b.index[k]
            got = [c for c in day_cards if c["instrument"] == iid and
                   t0 - timedelta(minutes=10) <= datetime.fromisoformat(c["created_at"]).astimezone(IST) <= t1]
            if not got:
                out.append(f"  {SHORT[iid]} {t0:%H:%M}-{t1:%H:%M}: {pct:+.2f}% ({a:,.0f} → {z:,.0f}) with no card")
            k += MOVE_BARS
        else:
            k += 1
    return out


def review(rows: list[dict], candles: dict) -> str:
    """candles: {(iid, day): frame of 5-minute bars, including the previous session for EMA warm-up}."""
    L, by_day = [], defaultdict(list)
    for r in rows:
        by_day[r["day"]].append(r)
    for day in sorted(by_day | {d.isoformat(): [] for (_, d) in candles}):
        dcards = by_day.get(day, [])
        L.append(f"\n== {datetime.fromisoformat(day):%a %d %b}: {len(dcards)} cards")
        for c in dcards:
            bars = candles.get((c["instrument"], date.fromisoformat(day)))
            best = worst = None
            side = "?"
            if bars is not None and len(bars):
                best, worst, side = excursion(bars, c)
            at = datetime.fromisoformat(c["created_at"]).astimezone(IST)
            res = f"{c['outcome'] or 'open'} {c['outcome_r']:+.1f}R" if c.get("outcome_r") is not None else (c["outcome"] or "open")
            ex = f" · best {best:+.1f}R · worst {worst:+.1f}R" if best is not None else ""
            you = {"took": "took", "skipped": "skipped"}.get(c["status"], "not marked")
            L.append(f"{at:%H:%M} {SHORT.get(c['instrument'], c['instrument'])} {'CE' if c['side'] == 'long' else 'PE'} "
                     f"{c.get('setup_name') or c.get('setup')} · {c.get('verdict') or '-'} · {side} · {res}{ex} · {you}")
        for iid in SHORT:
            bars = candles.get((iid, date.fromisoformat(day)))
            if bars is not None and len(bars):
                today = bars[bars.index.date == date.fromisoformat(day)]
                L += big_moves(today, dcards, iid)
    return "\n".join(L)


def fetch_candles(days: list[date]) -> dict:
    """The server's saved 5-minute candles (fetched after every close); Zerodha only for what is missing."""
    out = {}
    try:
        from pravin_kite import LocalStore
        st = LocalStore()
        for iid in SHORT:
            df = st.load(iid, "5minute")
            for d in days:
                part = df[(df.index.date <= d) & (df.index.date >= d - timedelta(days=4))]
                if len(part) and part.index[-1].date() == d:
                    out[(iid, d)] = part
    except Exception as ex:
        print("saved candles unavailable:", ex)
    if all((iid, d) in out for iid in SHORT for d in days):
        return out
    import pravin_kite as K
    k = K.kite_client()
    for iid, tok in K.resolve_tokens(k).items():
        if iid not in SHORT:
            continue
        for d in days:
            if (iid, d) in out:
                continue
            rows = k.historical_data(tok, d - timedelta(days=4), d, "5minute")
            df = K.candles_to_frame(rows, "5minute")
            out[(iid, d)] = df[df.index.date <= d]
    return out


def last_session_of_week(d: date, is_session) -> bool:
    return is_session(d) and not any(is_session(d + timedelta(days=k)) for k in range(1, 5 - d.weekday()))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("what", choices=["scorecard", "review"])
    ap.add_argument("--week-of", help="any date in the week, YYYY-MM-DD (default: this week, or last week at the weekend)")
    ap.add_argument("--telegram", action="store_true")
    a = ap.parse_args(argv)
    import pravin_journal as J
    today = datetime.now(IST).date()
    ref = date.fromisoformat(a.week_of) if a.week_of else (today - timedelta(days=2) if today.weekday() >= 5 else today)
    start, end = week_of(ref)
    rows = cards(J.connect(), start, end)
    if a.what == "scorecard":
        text = scorecard(rows, start, end)
    else:
        days = [start + timedelta(days=k) for k in range(5) if start + timedelta(days=k) <= today]
        text = review(rows, fetch_candles(days))
    print(text)
    if a.telegram:
        import pravin_notify as NT
        nt = NT.from_env()
        if nt:
            nt.notify(text, loud=False, key=f"{a.what}-{start}", force=True)


if __name__ == "__main__":
    main()
