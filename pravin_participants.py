"""FII / DII / Pro / Client positioning in index derivatives (NSE, daily after the close).

NSE's participant-wise open interest report (fao_participant_oi_DDMMYYYY.csv) gives
long and short contracts per participant type. What professionals read from it:
  FII index futures long %   share of FII index-futures positions that are long
                             (high = foreign money positioned for upside, low = for downside)
  day-on-day change          whether FIIs added longs or shorts today
  FII index options          net calls and net puts (long minus short)
Published after the close: it describes positioning going INTO the next session.
Fetch from your own computer (NSE blocks many cloud servers). The address follows the
published file name; it is verified on the first real run, and a failure is reported, never guessed.
"""
from __future__ import annotations

import csv
import io
import urllib.request
from datetime import date

URL = "https://archives.nseindia.com/content/nsccl/fao_participant_oi_{d:%d%m%Y}.csv"
COLS = {"fut_idx_long": "Future Index Long", "fut_idx_short": "Future Index Short",
        "call_long": "Option Index Call Long", "put_long": "Option Index Put Long",
        "call_short": "Option Index Call Short", "put_short": "Option Index Put Short"}


def parse(text: str) -> dict[str, dict]:
    """{'FII': {'fut_idx_long': ..., ...}, 'DII': ..., 'Pro': ..., 'Client': ...}; tolerant of the title row."""
    lines = [ln for ln in text.splitlines() if ln.strip()]
    start = next((i for i, ln in enumerate(lines) if "Client Type" in ln), None)
    if start is None:
        raise ValueError("header row 'Client Type' not found")
    rdr = csv.DictReader(io.StringIO("\n".join(lines[start:])))
    rdr.fieldnames = [f.strip() for f in rdr.fieldnames]
    missing = [v for v in COLS.values() if v not in rdr.fieldnames]
    if missing:
        raise ValueError(f"columns missing: {missing}")
    out = {}
    for row in rdr:
        who = (row.get("Client Type") or "").strip()
        if who.upper() == "TOTAL" or not who:
            continue
        out[who] = {k: float(str(row[v]).replace(",", "").strip() or 0) for k, v in COLS.items()}
    return out


def fii_view(today: dict[str, dict], yesterday: dict[str, dict] | None = None) -> dict:
    f = today.get("FII")
    if not f:
        return {"available": False, "reason": "FII row not found"}
    tot = f["fut_idx_long"] + f["fut_idx_short"]
    long_pct = 100 * f["fut_idx_long"] / tot if tot else None
    net_calls, net_puts = f["call_long"] - f["call_short"], f["put_long"] - f["put_short"]
    lines = []
    if long_pct is not None:
        tone = "bullish tilt" if long_pct >= 60 else "bearish tilt" if long_pct <= 40 else "balanced"
        lines.append(f"FII index futures {long_pct:.0f}% long ({tone})")
    chg = None
    if yesterday and yesterday.get("FII"):
        y = yesterday["FII"]
        dl, ds = f["fut_idx_long"] - y["fut_idx_long"], f["fut_idx_short"] - y["fut_idx_short"]
        chg = {"longs_added": dl, "shorts_added": ds}
        if dl > 0 and ds <= 0:
            lines.append(f"FIIs added {dl:,.0f} index-future longs and cut shorts: supportive")
        elif ds > 0 and dl <= 0:
            lines.append(f"FIIs added {ds:,.0f} index-future shorts and cut longs: adverse")
        else:
            lines.append(f"FIIs changed longs by {dl:+,.0f} and shorts by {ds:+,.0f}")
    lines.append(f"FII index options: net calls {net_calls:+,.0f}, net puts {net_puts:+,.0f}")
    return {"available": True, "fut_long_pct": long_pct, "net_calls": net_calls, "net_puts": net_puts,
            "change": chg, "summary": lines,
            "note": "End-of-day positioning: context for the next session, not a timing signal."}


def fetch(day: date, getter=None) -> dict:
    def _get(url):
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Vriddhi personal research)"})
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.read().decode("utf-8", "ignore")
    try:
        return {"ok": True, "data": parse((getter or _get)(URL.format(d=day)))}
    except Exception as e:
        return {"ok": False, "reason": f"participant OI for {day} not read ({str(e)[:100]})"}
