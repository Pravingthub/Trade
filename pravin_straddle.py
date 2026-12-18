"""Expiry-day straddle (PAPER): the one strategy that passed every test, followed live on real prices.

On every NIFTY expiry day, Vriddhi:
  09:20   picks the at-the-money strike, reads the call's and put's live prices from Zerodha and
          sends the trade (desk card with siren + Telegram): SELL both, stop each at +50% of its price
  then    watches both every few seconds: "🛑 CALL STOP HIT: buy back now" when a leg reaches its stop
  15:15   "⏰ buy back what is left now", and the day's result in rupees after charges
It skips the day when an RBI / Budget-type decision falls inside market hours (stops get blown through).
Nothing is ever ordered. Fills are taken at the real bid (when selling) and ask (when buying back).

    python pravin_straddle.py status
"""
from __future__ import annotations

import json
from datetime import date, datetime, time, timedelta
from pathlib import Path

import pravin_backtest as B

ROOT = Path(__file__).resolve().parent
STATE = ROOT / "data" / "straddle.json"
SETUP = "EXPIRY-STRADDLE-LEG50"
STOP_UP = 0.50                                   # a leg is bought back once it is 50% above its price at entry
OPEN_FROM, OPEN_UNTIL, CLOSE_AT = time(9, 20), time(9, 35), time(15, 15)
STEP = 50
R_SHARE = 0.30
PAST = "past record: +0.18R an expiry (~₹558 a lot after costs), worst day −₹7,909 a lot"


BASE = {"avg_r": 0.18, "sd_r": 1.0, "worst_rs": -7909}  # the backtest; replaced by results/final_NIFTY50.json when present
FIRST_CHECK = 6


def baseline() -> dict:
    try:
        rep = json.loads((B.RESULTS_DIR / "final_NIFTY50.json").read_text())
        v = next(x for x in rep["variants"] if x["id"] == "EXPIRY-STRADDLE-LEG50")["all"]
        return {"avg_r": v["avg_r"], "sd_r": v.get("sd_r") or BASE["sd_r"], "worst_rs": v.get("worst_rs", BASE["worst_rs"])}
    except Exception:
        return dict(BASE)


def decay(st: dict, base: dict | None = None) -> dict:
    """Is the live paper straddle doing as well as its backtest? Tolerant while there are few expiries."""
    base = base or baseline()
    done = st["closed"]
    n = len(done)
    worst = min((x["net_rs"] for x in done), default=0)
    if worst < 1.5 * base["worst_rs"]:
        return {"n": n, "verdict": "warn", "text": f"⚠️ A live loss of ₹{abs(worst):,.0f} is beyond 1.5x the backtest's worst "
                                                    f"day (₹{abs(base['worst_rs']):,.0f}). Check what happened before the next expiry."}
    if n < FIRST_CHECK:
        return {"n": n, "verdict": "early", "text": f"Live vs backtest: {n} expiry day(s) so far; the first fair check is after {FIRST_CHECK}."}
    live = sum(x["r"] for x in done) / n
    z = (live - base["avg_r"]) / (base["sd_r"] / n ** 0.5)
    if z < -2:
        v, t = "warn", (f"⚠️ BELOW BACKTEST: live {live:+.2f}R an expiry over {n} vs {base['avg_r']:+.2f}R tested. That is worse "
                        "than bad luck usually explains. Consider pausing it until it is re-checked.")
    elif z < -1.3:
        v, t = "watch", f"👀 WATCH: live {live:+.2f}R an expiry over {n} vs {base['avg_r']:+.2f}R tested. Running below, not yet alarming."
    else:
        v, t = "ok", f"✅ ON TRACK: live {live:+.2f}R an expiry over {n} vs {base['avg_r']:+.2f}R tested."
    return {"n": n, "verdict": v, "live_avg_r": round(live, 3), "z": round(z, 2), "text": t}


def load(path: Path = STATE) -> dict:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {"open": None, "closed": [], "skipped": []}


def save(st: dict, path: Path = STATE) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, indent=1, default=str))
    tmp.replace(path)


def is_expiry(cal, day: date) -> bool:
    import pravin_edges as E
    days = [day + timedelta(days=k) for k in range(-10, 11) if cal.is_session(day + timedelta(days=k))]
    return day in set(E.nifty_expiries(days))


def chain_today(kite, today: date) -> tuple[dict, int]:
    """{(strike, CE/PE): tradingsymbol} for NIFTY options expiring today, and the lot size."""
    rows = [r for r in kite.instruments("NFO") if r.get("name") == "NIFTY" and r.get("instrument_type") in ("CE", "PE")
            and r.get("expiry") == today]
    if not rows:
        raise RuntimeError("no NIFTY options expire today in Zerodha's list")
    chain = {(float(r["strike"]), r["instrument_type"]): r["tradingsymbol"] for r in rows}
    return chain, int(rows[0].get("lot_size") or 0)


def _bid_ask_last(q: dict) -> tuple[float, float, float]:
    lp = float(q.get("last_price") or 0)
    d = q.get("depth") or {}
    bid = next((float(x["price"]) for x in d.get("buy", []) if x.get("price")), 0.0)
    ask = next((float(x["price"]) for x in d.get("sell", []) if x.get("price")), 0.0)
    if bid <= 0 or ask <= 0 or ask < bid:                 # thin or missing depth: half a point each side
        bid, ask = max(lp - 0.5, 0.05), lp + 0.5
    return bid, ask, lp


def _leg_name(leg: dict) -> str:
    return f"NIFTY {leg['strike']:,.0f} {leg['type']}"


def open_position(kite, now: datetime, st: dict, events: list[dict], con=None) -> list[tuple]:
    """09:20: the trade, or the reason it is skipped today. Returns (style, headline, why) messages."""
    today = now.date().isoformat()
    if (st.get("open") and st["open"]["day"] == today) or any(x.get("day") == today for x in st["closed"] + st["skipped"]):
        return []
    big = next((e for e in events if e.get("pause")), None)
    if big:
        st["skipped"].append({"day": today, "why": big["name"]})
        return [("cancel", "⏭ EXPIRY STRADDLE SKIPPED TODAY",
                 f"{big['name']} falls inside market hours; on such days stops get blown through. No paper trade today.")]
    chain, lot = chain_today(kite, now.date())
    qx = kite.quote(["NSE:NIFTY 50", "NSE:INDIA VIX"])
    spot = float(qx["NSE:NIFTY 50"]["last_price"])
    vix = float((qx.get("NSE:INDIA VIX") or {}).get("last_price") or 0) or None
    atm = round(spot / STEP) * STEP
    legs = []
    for typ in ("CE", "PE"):
        sym = chain.get((float(atm), typ))
        if sym is None:
            st["skipped"].append({"day": today, "why": f"no {atm:.0f} {typ} in the option list"})
            return [("cancel", "⏭ EXPIRY STRADDLE SKIPPED TODAY", f"The {atm:,.0f} {typ} is not listed today.")]
        legs.append({"type": typ, "strike": float(atm), "symbol": sym})
    q = kite.quote(["NFO:" + x["symbol"] for x in legs])
    for x in legs:
        bid, ask, lp = _bid_ask_last(q.get("NFO:" + x["symbol"]) or {})
        if lp <= 1:
            st["skipped"].append({"day": today, "why": f"{_leg_name(x)} has no usable price"})
            return [("cancel", "⏭ EXPIRY STRADDLE SKIPPED TODAY", f"{_leg_name(x)} has no usable price right now.")]
        x.update(sold=bid, ref=lp, stop=round(lp * (1 + STOP_UP), 2), closed=None, bought=None, reason=None)
    pos = {"day": today, "opened": now.isoformat(timespec="seconds"), "spot": spot, "vix": vix, "lot": lot or 65, "legs": legs,
           "sid": f"straddle-{today}"}
    st["open"] = pos
    why = (" · ".join(f"SELL {_leg_name(x)} at ₹{x['sold']:,.2f} (stop: buy back at ₹{x['stop']:,.2f})" for x in legs)
           + f" · buy back whatever is left by 15:15 · 1 lot = {pos['lot']} each · {PAST}")
    if con is not None:
        import pravin_trades as TR
        TR.record(con, pos["sid"], now, {"instrument": "NIFTY", "setup": SETUP, "validated": False, "side": "short",
                                         "name": "Expiry-day straddle (PROMISING · PAPER)", "kind": "option", "qty": pos["lot"]},
                  "🟠 PROMISING · PAPER: EXPIRY STRADDLE\n" + why.replace(" · ", "\n"), source="straddle")
    return [("straddle", "🟠 PROMISING · PAPER: EXPIRY STRADDLE", why)]


def check(kite, now: datetime, st: dict, con=None) -> list[tuple]:
    """Every few seconds: stops, and the 15:15 exit with the day's result."""
    pos = st.get("open")
    if not pos or pos["day"] != now.date().isoformat():
        return []
    live = [x for x in pos["legs"] if x["closed"] is None]
    if not live:
        return []
    q = kite.quote(["NFO:" + x["symbol"] for x in live])
    msgs = []
    closing = now.time() >= CLOSE_AT
    for x in live:
        bid, ask, lp = _bid_ask_last(q.get("NFO:" + x["symbol"]) or {})
        if lp <= 0:
            continue
        if lp >= x["stop"] and not closing:
            x.update(closed=now.isoformat(timespec="seconds"), bought=ask, reason="stop")
            other = next(o for o in pos["legs"] if o is not x)
            rest = (f"Keep the {other['type']}: its stop is ₹{other['stop']:,.2f}." if other["closed"] is None
                    else "Both legs are now closed.")
            msgs.append(("exit", f"🛑 {'CALL' if x['type'] == 'CE' else 'PUT'} STOP HIT: BUY BACK {_leg_name(x)} NOW",
                         f"{_leg_name(x)} at ₹{lp:,.2f} (sold at ₹{x['sold']:,.2f}): "
                         f"₹{(x['sold'] - ask) * pos['lot']:,.0f} on this leg a lot. {rest}"))
        elif closing:
            x.update(closed=now.isoformat(timespec="seconds"), bought=ask, reason="time")
    if all(x["closed"] for x in pos["legs"]):
        msgs.append(_settle(pos, now, st, con, closing))
    return msgs


def _settle(pos: dict, now: datetime, st: dict, con, at_time: bool) -> tuple:
    lot, day = pos["lot"], now.date()
    gross = sum((x["sold"] - x["bought"]) * lot for x in pos["legs"])
    charges = sum(B.options_charges(x["bought"] * lot, x["sold"] * lot, day)["total"] for x in pos["legs"])
    net = gross - charges
    r = net / max(R_SHARE * sum(x["ref"] for x in pos["legs"]) * lot, 1e-9)
    pos.update(settled=now.isoformat(timespec="seconds"), gross_rs=gross, charges=charges, net_rs=net, r=r)
    st["closed"].append(pos)
    st["open"] = None
    if con is not None:
        import pravin_trades as TR
        TR.set_outcome(con, pos["sid"], "target" if net > 0 else "stop", r, now, rs=net)
    done = st["closed"]
    tot, wins = sum(x["net_rs"] for x in done), sum(x["net_rs"] > 0 for x in done)
    legs = " · ".join(f"{_leg_name(x)} sold ₹{x['sold']:,.2f}, bought back ₹{x['bought']:,.2f}"
                      f"{' (stop)' if x['reason'] == 'stop' else ''}" for x in pos["legs"])
    head = "⏰ 15:15: BUY BACK THE STRADDLE NOW" if at_time else "📒 EXPIRY STRADDLE CLOSED"
    return ("profit" if net > 0 else "exit", head,
            f"{legs} · result {'+' if net >= 0 else '−'}₹{abs(net):,.0f} a lot after charges ({r:+.2f}R) · "
            f"so far {len(done)} expiry day(s): {wins} won, total ₹{tot:,.0f} a lot · {decay(st)['text']}")


def step(kite, now: datetime, cal, events: list[dict], st: dict, con=None) -> list[tuple]:
    """What the desk calls every few seconds during the session."""
    if not cal.is_session(now.date()) or not is_expiry(cal, now.date()):
        return []
    t = now.time()
    msgs = []
    old = st.get("open")
    if old and old.get("day") != now.date().isoformat():     # the desk was off at that day's 15:15
        st.setdefault("skipped", []).append({"day": old["day"], "why": "not closed: the desk was off at 15:15"})
        st["open"] = None
    if OPEN_FROM <= t < OPEN_UNTIL:
        msgs += open_position(kite, now, st, events, con)
    if st.get("open") and t >= OPEN_FROM:
        msgs += check(kite, now, st, con)
    return msgs


def active(cal, now: datetime, st: dict) -> bool:
    """True when the desk should check often: an expiry day between 09:20 and the close of the straddle."""
    if not cal.is_session(now.date()) or not (OPEN_FROM <= now.time() <= time(15, 16)):
        return False
    today_open = bool(st.get("open")) and st["open"].get("day") == now.date().isoformat()
    return today_open or (now.time() < OPEN_UNTIL and is_expiry(cal, now.date()))


def status_text(st: dict) -> str:
    done = st["closed"]
    tot, wins = sum(x["net_rs"] for x in done), sum(x["net_rs"] > 0 for x in done)
    L = [f"📒 Expiry straddle (paper): {len(done)} expiry day(s), {wins} won, total ₹{tot:,.0f} a lot"]
    for x in done[-10:]:
        L.append(f"  {x['day']}: {'+' if x['net_rs'] >= 0 else '−'}₹{abs(x['net_rs']):,.0f} ({x['r']:+.2f}R)")
    L.append("  " + decay(st)["text"])
    if st.get("open"):
        L.append(f"  open today: {', '.join(_leg_name(x) for x in st['open']['legs'])}")
    for s in st["skipped"][-5:]:
        L.append(f"  {s['day']}: skipped ({s['why']})")
    return "\n".join(L)


if __name__ == "__main__":
    print(status_text(load()))
