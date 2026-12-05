"""Paper iron condor on NIFTY, with real option prices. Nothing is ever ordered.

The strategy lab's most promising result (weekly iron condor held to expiry, sell ±1.5%,
buy ±3%) passed every check except one: 65 test trades were too few to rule out luck, and its
option prices were estimates. This follows it forward on REAL prices so the evidence can grow:

  15:20 on the first session after a NIFTY expiry   open a paper condor for the next expiry:
        sell the call and put about 1.5% away, buy the wings (3% away, and a narrower 2% version
        that risks less), filled at the real bid (sells) and ask (buys) from Zerodha's quotes
  15:20 every other session                           mark it at real prices (shown on Telegram)
  15:40 on expiry day                                 settle at NIFTY's close, after charges

It also records what the lab's price model would have estimated for the same condor, so we learn
how far the backtest's prices are from real ones. Results: data/condor.json and Telegram.

    python pravin_condor.py run       # what the scheduler calls at 15:20 and 15:40
    python pravin_condor.py status
"""
from __future__ import annotations

import argparse
import json
from datetime import date, datetime, time, timedelta
from pathlib import Path

import pravin_backtest as B
import pravin_edges as E
from pravin_quant import IST

ROOT = Path(__file__).resolve().parent
STATE = ROOT / "data" / "condor.json"
VARIANTS = [{"id": "CONDOR-1.5-3", "short_pct": 1.5, "wing_pct": 3.0, "label": "standard (as tested)"},
            {"id": "CONDOR-1.5-2", "short_pct": 1.5, "wing_pct": 2.0, "label": "narrow wings (smaller max loss)"}]
OPEN_AT, SETTLE_AT = time(15, 20), time(15, 40)
ON_SHARE_DEFAULT = 0.38          # NIFTY's overnight share of daily movement, measured by pravin_edges


def load(path: Path = STATE) -> dict:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {"open": [], "closed": []}


def save(st: dict, path: Path = STATE) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, indent=1, default=str))
    tmp.replace(path)


def sessions_around(cal, today: date, back=21, ahead=21) -> list[date]:
    return [today + timedelta(days=k) for k in range(-back, ahead + 1) if cal.is_session(today + timedelta(days=k))]


def is_first_session_after_expiry(cal, today: date) -> bool:
    days = sessions_around(cal, today)
    exps = set(E.nifty_expiries(days))
    prev = [d for d in days if d < today]
    return bool(prev) and prev[-1] in exps and today not in exps


def nifty_options(kite, today: date) -> tuple[date, dict, int]:
    """Nearest NIFTY expiry after today, {(strike, CE/PE): tradingsymbol}, lot size."""
    rows = [r for r in kite.instruments("NFO") if r.get("name") == "NIFTY" and r.get("instrument_type") in ("CE", "PE")]
    exps = sorted({r["expiry"] for r in rows if r["expiry"] > today})
    if not exps:
        raise RuntimeError("no NIFTY option expiry found in Zerodha's instrument list")
    exp = exps[0]
    chain = {(float(r["strike"]), r["instrument_type"]): r["tradingsymbol"] for r in rows if r["expiry"] == exp}
    lot = next((int(r.get("lot_size") or 0) for r in rows if r["expiry"] == exp and r.get("lot_size")), 0)
    return exp, chain, lot


def _nearest(chain, target, kind):
    strikes = sorted(k for k, t in chain if t == kind)
    return min(strikes, key=lambda k: abs(k - target)) if strikes else None


def _bid_ask(q: dict) -> tuple[float, float]:
    lp = float(q.get("last_price") or 0)
    d = q.get("depth") or {}
    bid = next((float(x["price"]) for x in d.get("buy", []) if x.get("price")), 0.0)
    ask = next((float(x["price"]) for x in d.get("sell", []) if x.get("price")), 0.0)
    if bid <= 0 or ask <= 0 or ask < bid:                 # thin or missing depth: assume half a point each side
        bid, ask = max(lp - 0.5, 0.05), lp + 0.5
    return bid, ask


def _charges(sell_value, buy_value, day):
    """Four legs, one order each: two option_charges calls cover four orders' worth of brokerage."""
    return B.options_charges(buy_value / 2, sell_value / 2, day)["total"] + B.options_charges(buy_value / 2, sell_value / 2, day)["total"]


def _sid(p: dict) -> str:
    return f"condor-{p['variant']}-{p['expiry']}"


def open_condors(kite, now: datetime, st: dict, on_share: float = ON_SHARE_DEFAULT, con=None) -> list[str]:
    today = now.date()
    exp, chain, lot = nifty_options(kite, today)
    q = kite.quote(["NSE:NIFTY 50", "NSE:INDIA VIX"])
    spot = float(q["NSE:NIFTY 50"]["last_price"])
    vix = float((q.get("NSE:INDIA VIX") or {}).get("last_price") or 0)
    msgs = []
    for v in VARIANTS:
        if any(p["variant"] == v["id"] and p["expiry"] == str(exp) for p in st["open"] + st["closed"]):
            continue
        k1 = _nearest(chain, spot * (1 + v["short_pct"] / 100), "CE")
        k2 = _nearest(chain, spot * (1 - v["short_pct"] / 100), "PE")
        k3 = _nearest(chain, spot * (1 + v["wing_pct"] / 100), "CE")
        k4 = _nearest(chain, spot * (1 - v["wing_pct"] / 100), "PE")
        if None in (k1, k2, k3, k4) or not (k4 < k2 < k1 < k3):
            msgs.append(f"📒 Paper condor {v['id']}: strikes not available for {exp}; skipped this week.")
            continue
        legs = {"sell_ce": (k1, "CE"), "sell_pe": (k2, "PE"), "buy_ce": (k3, "CE"), "buy_pe": (k4, "PE")}
        keys = {n: "NFO:" + chain[s] for n, s in legs.items()}
        lq = kite.quote(list(keys.values()))
        px = {}
        for n, key in keys.items():
            bid, ask = _bid_ask(lq.get(key) or {})
            px[n] = bid if n.startswith("sell") else ask           # sell at the bid, buy at the ask
        credit = px["sell_ce"] + px["sell_pe"] - px["buy_ce"] - px["buy_pe"]
        width = max(k3 - k1, k2 - k4)
        model = None
        if vix > 0:
            days = [today + timedelta(days=d) for d in range(0, (exp - today).days + 1)
                    if (today + timedelta(days=d)).weekday() < 5]
            T = E._variance_years(exp, today, now.time(), days, on_share)
            s = vix / 100
            model = (E.bs(spot, k1, T, s, "CE") + E.bs(spot, k2, T, s, "PE") - E.bs(spot, k3, T, s, "CE")
                     - E.bs(spot, k4, T, s, "PE"))
        pos = {"variant": v["id"], "label": v["label"], "opened": now.isoformat(timespec="seconds"), "expiry": str(exp),
               "spot": spot, "vix": vix, "strikes": {"sell_ce": k1, "sell_pe": k2, "buy_ce": k3, "buy_pe": k4},
               "symbols": {n: chain[s] for n, s in legs.items()}, "fills": px, "credit": credit, "lot": lot,
               "max_loss_pts": width - credit, "model_credit": model, "marks": []}
        if credit <= 0:
            msgs.append(f"📒 Paper condor {v['id']}: no credit at real prices ({credit:.2f}); skipped this week.")
            continue
        st["open"].append(pos)
        msgs.append(open_text(pos))
        if con is not None:
            import pravin_trades as TR
            TR.record(con, _sid(pos), now, {"instrument": "NIFTY", "setup": v["id"], "validated": False,
                                            "name": f"NIFTY iron condor, {v['label']}", "side": "short", "kind": "option",
                                            "qty": lot}, open_text(pos), source="condor")
    return msgs


def open_text(p: dict) -> str:
    f, s, lot = p["fills"], p["strikes"], p["lot"] or 1
    exp = date.fromisoformat(p["expiry"])
    model = f" The lab's price model would have estimated {p['model_credit']:.1f}." if p.get("model_credit") else ""
    return (f"📒 PAPER iron condor, NIFTY, expiry {exp:%a %d %b} ({p['label']}). Not a recommendation: being tested on real prices.\n"
            f"SELL {s['sell_ce']:,.0f} CE @ {f['sell_ce']:.2f} · SELL {s['sell_pe']:,.0f} PE @ {f['sell_pe']:.2f}\n"
            f"BUY {s['buy_ce']:,.0f} CE @ {f['buy_ce']:.2f} · BUY {s['buy_pe']:,.0f} PE @ {f['buy_pe']:.2f}\n"
            f"Credit {p['credit']:.2f} pts = ₹{p['credit'] * lot:,.0f} a lot ({lot}). Max loss {p['max_loss_pts']:.0f} pts = "
            f"₹{p['max_loss_pts'] * lot:,.0f} a lot. Held to expiry; NIFTY now {p['spot']:,.2f}.{model}")


def mark(kite, now: datetime, st: dict) -> list[str]:
    """Value of buying the open condors back now (shorts at the ask, longs at the bid)."""
    msgs = []
    for p in st["open"]:
        keys = {n: "NFO:" + sym for n, sym in p["symbols"].items()}
        try:
            q = kite.quote(list(keys.values()))
        except Exception as e:
            msgs.append(f"📒 Paper condor {p['variant']}: could not read prices ({str(e)[:80]}).")
            continue
        val = 0.0
        for n, key in keys.items():
            bid, ask = _bid_ask(q.get(key) or {})
            val += ask if n.startswith("sell") else -bid
        pnl = (p["credit"] - val) * (p["lot"] or 1)
        p["marks"].append({"at": now.isoformat(timespec="seconds"), "buyback": val, "pnl_rs": pnl})
        msgs.append(f"📒 Paper condor {p['variant']} (expiry {p['expiry']}): open, {'+' if pnl >= 0 else ''}₹{pnl:,.0f} "
                    "a lot if closed now (before charges).")
    return msgs


def settle(kite, now: datetime, st: dict, con=None) -> list[str]:
    today = now.date()
    due = [p for p in st["open"] if p["expiry"] == str(today)]
    if not due:
        return []
    q = kite.quote(["NSE:NIFTY 50"])["NSE:NIFTY 50"]
    close = float((q.get("ohlc") or {}).get("close") or 0) if now.time() < time(15, 30) else float(q["last_price"])
    close = close or float(q["last_price"])
    msgs = []
    for p in due:
        s, lot = p["strikes"], p["lot"] or 1
        payoff = (max(0, close - s["sell_ce"]) + max(0, s["sell_pe"] - close)
                  - max(0, close - s["buy_ce"]) - max(0, s["buy_pe"] - close))
        f = p["fills"]
        ch = _charges((f["sell_ce"] + f["sell_pe"]) * lot, (f["buy_ce"] + f["buy_pe"]) * lot, today)
        net = (p["credit"] - payoff) * lot - ch
        p.update(settled=now.isoformat(timespec="seconds"), settle_close=close, payoff_pts=payoff, charges=ch, net_rs=net,
                 r=net / max(p["max_loss_pts"] * lot, 1e-9))
        st["open"].remove(p)
        st["closed"].append(p)
        if con is not None:
            import pravin_trades as TR
            TR.set_outcome(con, _sid(p), "settled", p["r"], now, rs=net)
        same = [x for x in st["closed"] if x["variant"] == p["variant"]]
        tot = sum(x["net_rs"] for x in same)
        wins = sum(x["net_rs"] > 0 for x in same)
        msgs.append(f"📒 Paper condor {p['variant']} settled: NIFTY closed {close:,.2f}. "
                    f"{'Kept' if net >= 0 else 'Lost'} ₹{abs(net):,.0f} a lot after charges ({p['r']:+.2f}R). "
                    f"So far {len(same)} week(s): {wins} won, total ₹{tot:,.0f}.")
    return msgs


def run(kite, now: datetime, cal, notify=print, path: Path = STATE, on_share: float = ON_SHARE_DEFAULT,
        con=None) -> list[str]:
    st = load(path)
    today, msgs = now.date(), []
    if not cal.is_session(today):
        return ["not a trading day"]
    if now.time() >= SETTLE_AT:
        msgs += settle(kite, now, st, con)
    elif now.time() >= OPEN_AT:
        if st["open"]:
            msgs += mark(kite, now, st)
        if is_first_session_after_expiry(cal, today):         # a full expiry cycle, as the lab tested it
            msgs += open_condors(kite, now, st, on_share, con)
    save(st, path)
    for m in msgs:
        try:
            notify(m)
        except Exception as e:                            # Telegram trouble never loses the record
            print("telegram:", e)
    return msgs


def status_text(st: dict) -> str:
    L = ["📒 Paper condors"]
    for v in VARIANTS:
        done = [x for x in st["closed"] if x["variant"] == v["id"]]
        op = [x for x in st["open"] if x["variant"] == v["id"]]
        tot = sum(x["net_rs"] for x in done)
        L.append(f"{v['id']} ({v['label']}): {len(done)} settled, {sum(x['net_rs'] > 0 for x in done)} won, "
                 f"total ₹{tot:,.0f} a lot; {len(op)} open")
        gaps = [x["credit"] - x["model_credit"] for x in done + op if x.get("model_credit")]
        if gaps:
            L.append(f"  real credit minus the model's estimate: {sum(gaps) / len(gaps):+.2f} pts on average")
    return "\n".join(L)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["run", "status"])
    a = ap.parse_args(argv)
    if a.cmd == "status":
        print(status_text(load()))
        return
    import pravin_kite as K
    import pravin_notify as NT
    from pravin_schedule import trading_calendar
    nt = NT.from_env()
    notify = (lambda t: nt.notify(t, loud=False, key=f"condor-{hash(t) & 0xffffff}", force=True)) if nt else print
    on_share = ON_SHARE_DEFAULT
    try:
        rep = json.loads((B.RESULTS_DIR / "edges_NIFTY50.json").read_text())
        txt = rep["assumptions"]["options"]
        on_share = float(txt.split("overnight share ")[1].split("%")[0]) / 100
    except Exception:
        pass
    import pravin_journal as J
    for m in run(K.kite_client(), datetime.now(IST), trading_calendar(), notify, on_share=on_share, con=J.connect()):
        print(m)


if __name__ == "__main__":
    main()
