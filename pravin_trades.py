"""Trade suggestions: every exact trade Vriddhi suggests, what you did, and how it worked out.

Each suggestion is stored the moment it is made (journal.db, table `suggestions`), with:
  the plan       instrument, side, entry, stop, target, the option way, the full alert text
  your decision  I took it / Skipped (desk, the Trades page, or later)
  what the market did   followed automatically: did price reach the target or the stop first,
                 or was it closed at 15:15 (for paper condors: the settled result)
  what YOU got   for a trade you took: your exit price, giving your real P&L after charges

So the page answers both questions honestly: were the suggestions any good (whether or not
you took them), and how did your own trades go.
"""
from __future__ import annotations

import json
from datetime import datetime, time
from html import escape

from pravin_quant import IST

SCHEMA = """
CREATE TABLE IF NOT EXISTS suggestions (
    id TEXT PRIMARY KEY, source TEXT NOT NULL, created_at TEXT NOT NULL, day TEXT NOT NULL,
    instrument TEXT, setup TEXT, setup_name TEXT, validated INTEGER, side TEXT,
    entry REAL, stop REAL, target REAL, qty INTEGER, kind TEXT, option_line TEXT, text TEXT,
    status TEXT NOT NULL DEFAULT 'open',      -- open | took | skipped
    decided_at TEXT, trade_id INTEGER,
    outcome TEXT NOT NULL DEFAULT 'pending',  -- pending | target | stop | time | settled
    outcome_r REAL, outcome_rs REAL, outcome_at TEXT,
    my_exit REAL, my_net REAL, my_r REAL, notes TEXT
);
"""
# added later: the option way to take an index suggestion (kept in the same table)
EXTRA = {"opt_symbol": "TEXT", "opt_strike": "REAL", "opt_type": "TEXT", "opt_expiry": "TEXT", "opt_premium": "REAL",
         "opt_stop": "REAL", "opt_target": "REAL", "opt_qty": "INTEGER", "opt_lot": "INTEGER", "opt_risk_rs": "REAL",
         "opt_estimated": "INTEGER", "my_entry": "REAL",
         "reason": "TEXT", "context": "TEXT",          # your one-tap reason; the readings + candles at the moment
         "replayed": "INTEGER",                         # 1: rebuilt from candles after a restart, never shown to you live
         "verdict": "TEXT"}                             # the checks' verdict: 🟢 / 🟡 / 🔴
REASONS = ["Setup looked right", "Gut feel", "FOMO", "Rule broken", "News", "Too late", "No capital / margin", "Not watching"]
EXIT_TIME = time(15, 15)


def ensure(con):
    con.executescript(SCHEMA)
    have = {r[1] for r in con.execute("PRAGMA table_info(suggestions)")}
    for col, typ in EXTRA.items():
        if col not in have:
            con.execute(f"ALTER TABLE suggestions ADD COLUMN {col} {typ}")
            if col == "replayed":                     # 9 Dec 2026, before this flag: replayed ideas are the ones
                con.execute("UPDATE suggestions SET replayed=1 WHERE day='2026-12-09' AND opt_estimated=1")   # priced by estimate
                con.commit()
    return con


def option_plan(ref: float, stop: float, target: float, direction: int, premium: float, delta: float, lot: int,
                risk_budget: float = 1000.0) -> dict:
    """Index levels turned into the option's own levels, which is what you type into Kite.
    The option moves about `delta` points for each index point (at the money, about 0.5)."""
    d = max(0.05, min(abs(delta), 1.0))
    prem_stop = max(0.05, premium - d * abs(ref - stop))
    prem_target = premium + d * abs(target - ref) if abs(target) < 1e8 else None
    per_lot = (premium - prem_stop) * lot
    lots = int(risk_budget // per_lot) if per_lot > 0 else 0
    return {"premium": round(premium, 2), "stop": round(prem_stop, 2),
            "target": round(prem_target, 2) if prem_target else None, "lot": lot, "lots": lots,
            "qty": max(lots, 1) * lot, "risk_rs": round(per_lot * max(lots, 1), 0), "delta": round(d, 2),
            "over_budget": lots == 0, "per_lot_risk": round(per_lot, 0)}


def record(con, sid: str, at: datetime, data: dict, text: str, source: str = "desk", replayed: bool = False) -> bool:
    ensure(con)
    cur = con.execute(
        "INSERT OR IGNORE INTO suggestions (id, source, created_at, day, instrument, setup, setup_name, validated, side, "
        "entry, stop, target, qty, kind, option_line, text) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (sid, source, at.isoformat(timespec="seconds"), at.date().isoformat(), data.get("instrument"), data.get("setup"),
         data.get("name") or data.get("setup"), int(bool(data.get("validated"))), data.get("side"), data.get("entry"),
         data.get("stop"), data.get("target"), data.get("qty"), data.get("kind", "future"), data.get("option"), text))
    if cur.rowcount == 1 and (data.get("verdict") or {}).get("emoji"):
        con.execute("UPDATE suggestions SET verdict=? WHERE id=?", (data["verdict"]["emoji"], sid))
    if cur.rowcount == 1 and replayed:
        con.execute("UPDATE suggestions SET replayed=1 WHERE id=?", (sid,))
    if cur.rowcount == 1 and data.get("context"):
        con.execute("UPDATE suggestions SET context=? WHERE id=?", (json.dumps(data["context"], default=str), sid))
    o = data.get("option_plan")
    if cur.rowcount == 1 and o:
        con.execute("UPDATE suggestions SET opt_symbol=?, opt_strike=?, opt_type=?, opt_expiry=?, opt_premium=?, opt_stop=?, "
                    "opt_target=?, opt_qty=?, opt_lot=?, opt_risk_rs=?, opt_estimated=? WHERE id=?",
                    (o.get("symbol"), o.get("strike"), o.get("type"), o.get("expiry"), o.get("premium"), o.get("stop"),
                     o.get("target"), o.get("qty"), o.get("lot"), o.get("risk_rs"), int(bool(o.get("estimated"))), sid))
    con.commit()
    return cur.rowcount == 1


def pending(con, day) -> list[dict]:
    ensure(con)
    return [dict(r) for r in con.execute("SELECT * FROM suggestions WHERE source='desk' AND outcome='pending' AND day=?",
                                         (str(day),))]


def track(s: dict, ts: datetime, price: float) -> tuple[str, float] | None:
    """Outcome of an index suggestion at this price, or None while still open (stop checked first)."""
    d = 1 if s["side"] == "long" else -1
    risk = abs(s["entry"] - s["stop"]) or 1e-9
    if (price - s["stop"]) * d <= 0:
        return "stop", (s["stop"] - s["entry"]) * d / risk
    if s.get("target") is not None and s["target"] == s["target"] and abs(s["target"]) < 1e8 \
            and (price - s["target"]) * d >= 0:
        return "target", (s["target"] - s["entry"]) * d / risk
    if ts.time() >= EXIT_TIME:
        return "time", (price - s["entry"]) * d / risk
    return None


def set_outcome(con, sid: str, outcome: str, r: float | None, at: datetime, rs: float | None = None):
    ensure(con)
    con.execute("UPDATE suggestions SET outcome=?, outcome_r=?, outcome_rs=?, outcome_at=? WHERE id=?",
                (outcome, r, rs, at.isoformat(timespec="seconds"), sid))
    con.commit()


def get(con, sid):
    ensure(con)
    r = con.execute("SELECT * FROM suggestions WHERE id=?", (sid,)).fetchone()
    return dict(r) if r else None


IDEA_COLS = ("id, created_at, instrument, setup, setup_name, side, entry, stop, target, opt_symbol, opt_premium, "
             "opt_stop, opt_target, opt_qty, status, outcome, outcome_r, outcome_rs, my_entry, my_exit, my_net, my_r, replayed, verdict")


def ideas(con, day: str) -> list[dict]:
    """Every suggestion of one day, newest first: what the market did and what you marked."""
    ensure(con)
    return [dict(r) for r in con.execute(f"SELECT {IDEA_COLS} FROM suggestions WHERE day=? ORDER BY created_at DESC", (day,))]


def decide(con, sid: str, action: str, policy=None, paper: bool = True, fill: float | None = None) -> str:
    """I took it / Skipped. Taking it opens a journal trade with the suggested plan.
    A skipped idea can still be marked as taken later (you changed your mind, or marked the wrong one)."""
    import pravin_journal as J
    s = get(con, sid)
    if s is None:
        return "Unknown suggestion."
    if not (s["status"] == "open" or (s["status"] == "skipped" and action == "took")):
        return f"Already marked as {s['status']}."
    now = datetime.now(IST).isoformat(timespec="seconds")
    if action == "skip":
        con.execute("UPDATE suggestions SET status='skipped', decided_at=? WHERE id=?", (now, sid))
        con.commit()
        return "Logged as skipped."
    if action != "took":
        return "Unknown action."
    tid = None
    if s["source"] == "desk" and s.get("opt_symbol") and (fill or s.get("opt_premium")):
        from pravin_quant import RiskPolicy
        e = fill or s["opt_premium"]                          # you bought the option: journal it in premium terms
        p0 = s.get("opt_premium") or e                        # the plan's stop and target move with your fill price
        stp = e - (p0 - s["opt_stop"]) if s.get("opt_stop") else e * 0.7
        tgt = e + (s["opt_target"] - p0) if s.get("opt_target") else e * 1.6
        tid = J.open_trade(con, mode="paper" if paper else "live", instrument=s["opt_symbol"], kind="option",
                           side="long", entry=e, stop=max(0.05, min(stp, e - 0.05)),
                           target=max(tgt, e + 0.05), qty=s["opt_qty"] or 1, setup=s["setup"] or "discretionary",
                           validated=bool(s["validated"]), from_alert=True, policy=policy or RiskPolicy(capital=100_000),
                           notes=f"option way of suggestion {sid}", enforce=False)
    elif s["source"] == "desk" and s["entry"] is not None:
        from pravin_quant import RiskPolicy
        tid = J.open_trade(con, mode="paper" if paper else "live", instrument=s["instrument"], kind=s["kind"] or "future",
                           side=s["side"], entry=s["entry"], stop=s["stop"], target=s["target"], qty=s["qty"] or 1,
                           setup=s["setup"] or "discretionary", validated=bool(s["validated"]), from_alert=True,
                           policy=policy or RiskPolicy(capital=100_000), notes="from a Vriddhi suggestion", enforce=False)
    con.execute("UPDATE suggestions SET status='took', decided_at=?, trade_id=?, my_entry=? WHERE id=?",
                (now, tid, fill if fill is not None else s.get("opt_premium"), sid))
    con.commit()
    warn = ""
    if tid:                                                   # you already traded: record it, and say if a limit is past
        g = con.execute("SELECT guard_ok, guard_reasons FROM trades WHERE id=?", (tid,)).fetchone()
        if g and not g["guard_ok"] and g["guard_reasons"]:
            warn = f" ⚠️ Note: your risk limits say stop ({g['guard_reasons']})."
    return f"Logged as taken{f' (journal trade #{tid})' if tid else ''}. Add your exit when you close it.{warn}"


def set_reason(con, sid: str, reason: str) -> str:
    """The one-tap why behind I took it / Skipped."""
    if reason not in REASONS:
        return "Pick one of the listed reasons."
    if get(con, sid) is None:
        return "Unknown suggestion."
    con.execute("UPDATE suggestions SET reason=? WHERE id=?", (reason, sid))
    con.commit()
    return f"Saved: {reason}."


def _ctx(r: dict) -> dict:
    try:
        return json.loads(r.get("context") or "{}")
    except ValueError:
        return {}


def vix_bucket(v) -> str | None:
    if v is None:
        return None
    return "calm (VIX < 13)" if v < 13 else "normal (VIX 13-18)" if v <= 18 else "nervous (VIX > 18)"


def breakdown(con) -> dict:
    """When do suggestions (and your choices) work best: by hour, by your reason, by VIX, took vs skipped."""
    ensure(con)
    rows = [dict(r) for r in con.execute("SELECT * FROM suggestions WHERE outcome != 'pending' AND outcome_r IS NOT NULL")]

    def group(key):
        g: dict = {}
        for r in rows:
            k = key(r)
            if k:
                g.setdefault(k, []).append(r["outcome_r"])
        return [{"group": k, "n": len(v), "worked": round(100 * sum(x > 0 for x in v) / len(v)),
                 "avg_r": round(sum(v) / len(v), 2)} for k, v in sorted(g.items())]
    return {"finished": len(rows),
            "by_choice": group(lambda r: {"took": "You took it", "skipped": "You skipped it"}.get(r["status"], "Not answered")),
            "by_hour": group(lambda r: f"{datetime.fromisoformat(r['created_at']).hour:02d}:00-{datetime.fromisoformat(r['created_at']).hour:02d}:59"),
            "by_reason": group(lambda r: r.get("reason")),
            "by_vix": group(lambda r: vix_bucket(_ctx(r).get("vix"))),
            "by_kind": group(lambda r: {"condor": "Paper condor", "straddle": "Expiry straddle"}.get(r["source"], "Setup ideas"))}


def _spark(ctx: dict) -> str:
    """A small chart of the candles at the moment of the suggestion, with its entry and stop."""
    cl = [float(x) for x in (ctx.get("closes") or []) if x is not None]
    if len(cl) < 3:
        return ""
    marks = [v for v in (ctx.get("entry"), ctx.get("stop"), ctx.get("target")) if v]
    lo, hi = min(cl + marks), max(cl + marks)
    span = (hi - lo) or 1
    W, H = 300, 70
    y = lambda v: round(H - 6 - (v - lo) / span * (H - 12), 1)
    pts = " ".join(f"{round(i * (W - 8) / (len(cl) - 1) + 4, 1)},{y(v)}" for i, v in enumerate(cl))
    lines = ""
    for v, colour in ((ctx.get("entry"), "#9ab"), (ctx.get("stop"), "#f0625a"), (ctx.get("target"), "#35c47c")):
        if v:
            lines += f"<line x1='0' x2='{W}' y1='{y(v)}' y2='{y(v)}' stroke='{colour}' stroke-dasharray='4 3'/>"
    return (f"<svg viewBox='0 0 {W} {H}' width='100%' height='{H}' style='max-width:{W}px;background:#0e1116;border-radius:6px'>"
            f"{lines}<polyline points='{pts}' fill='none' stroke='#e6e6e6' stroke-width='1.5'/></svg>")


def _breakdown_html(b: dict) -> str:
    if not b["finished"]:
        return ("<div class='card muted'><b>When do I trade best?</b><br>Appears once suggestions have finished: by your "
                "choice, hour, reason and VIX level. Most useful after 4-6 weeks of marked ideas.</div>")
    parts = []
    for key, title in (("by_choice", "Took vs skipped: is your judgement adding value?"), ("by_kind", "By kind"),
                       ("by_hour", "By hour"), ("by_reason", "By your reason"), ("by_vix", "By VIX at the moment")):
        rows = b[key]
        if not rows:
            continue
        body = "".join(f"<tr><td>{escape(r['group'])}</td><td>{r['n']}</td><td>{r['worked']}%</td><td>{r['avg_r']:+.2f}R</td></tr>"
                       for r in rows)
        parts.append(f"<div class='muted' style='margin-top:8px'>{title}</div><table><tr><th></th><th>n</th><th>worked</th>"
                     f"<th>avg</th></tr>{body}</table>")
    return (f"<div class='card'><b>When do I trade best?</b> <span class='muted'>({b['finished']} finished; small numbers "
            "are mostly luck)</span>" + "".join(parts) + "</div>")


def close_mine(con, sid: str, exit_price: float, notes: str = "") -> str:
    """Your own exit for a suggestion you took: real P&L after charges."""
    import pravin_journal as J
    s = get(con, sid)
    if s is None or s["status"] != "took":
        return "Mark it as taken first."
    if s["source"] in ("condor", "straddle"):
        net = exit_price                                      # for a condor or straddle you enter your result in rupees
        con.execute("UPDATE suggestions SET my_exit=NULL, my_net=?, notes=? WHERE id=?", (net, notes, sid))
        con.commit()
        return f"Recorded your result: ₹{net:,.0f}."
    if s.get("opt_symbol") and s.get("my_entry") and s["trade_id"]:   # the option: premium in, premium out
        t = J.close_trade(con, s["trade_id"], exit_price, "manual")
        con.execute("UPDATE suggestions SET my_exit=?, my_net=?, my_r=?, notes=? WHERE id=?",
                    (exit_price, t["net"], t["r_multiple"], notes, sid))
        con.commit()
        r = t["r_multiple"]
        return f"Recorded: sold at ₹{exit_price:,.2f}, ₹{t['net']:,.0f} after charges" + (f" ({r:+.2f}R)." if r is not None else ".")
    if abs(exit_price - s["entry"]) > 0.1 * abs(s["entry"]):  # an index idea: an option premium typed here is a mistake
        return (f"That exit ({exit_price:,.2f}) is far from this idea's index entry ({s['entry']:,.2f}). This idea was "
                "recorded on the index, so enter the index level you exited at.")
    if s["trade_id"]:
        t = J.close_trade(con, s["trade_id"], exit_price, "manual")
        net, r = t["net"], t["r_multiple"]
    else:
        d = 1 if s["side"] == "long" else -1
        net = (exit_price - s["entry"]) * d * (s["qty"] or 1)
        r = (exit_price - s["entry"]) * d / (abs(s["entry"] - s["stop"]) or 1e-9)
    con.execute("UPDATE suggestions SET my_exit=?, my_net=?, my_r=?, notes=? WHERE id=?", (exit_price, net, r, notes, sid))
    con.commit()
    return f"Recorded: exit {exit_price:,.2f}, ₹{net:,.0f} after charges ({r:+.2f}R)."


def edit_mine(con, sid: str, buy: float | None = None, sell: float | None = None, clear_exit: bool = False) -> str:
    """Correct what you recorded: your buy price, your sell price, or take the exit back off (still open)."""
    s = get(con, sid)
    if s is None or s["status"] != "took":
        return "Only a trade you marked as taken can be edited."
    tid = s["trade_id"]
    if tid:
        t = dict(con.execute("SELECT * FROM trades WHERE id=?", (tid,)).fetchone())
        exit_px = None if clear_exit else (sell if sell is not None else t["exit"])
        if buy is not None and buy != t["entry"]:             # the stop and target keep their distance from your price
            shift = buy - t["entry"]
            con.execute("UPDATE trades SET entry=?, stop=?, target=? WHERE id=?",
                        (buy, max(0.05, t["stop"] + shift), t["target"] + shift, tid))
        con.execute("UPDATE trades SET closed_at=NULL, exit=NULL, exit_reason=NULL, gross=NULL, charges=NULL, net=NULL, "
                    "r_multiple=NULL WHERE id=?", (tid,))
        con.commit()
        con.execute("UPDATE suggestions SET my_entry=?, my_exit=NULL, my_net=NULL, my_r=NULL WHERE id=?",
                    (buy if buy is not None else s["my_entry"], sid))
        con.commit()
        if exit_px is None:
            return "Updated. The trade is open again: record your exit when you sell."
        msg = close_mine(con, sid, exit_px)
        return msg.replace("Recorded:", "Updated:")
    if buy is not None:                                       # an idea with no journal trade (index only)
        con.execute("UPDATE suggestions SET my_entry=? WHERE id=?", (buy, sid))
    con.execute("UPDATE suggestions SET my_exit=NULL, my_net=NULL, my_r=NULL WHERE id=?", (sid,))
    con.commit()
    if clear_exit or (sell is None and s["my_exit"] is None):
        return "Updated. The trade is open again: record your exit when you sell."
    return close_mine(con, sid, sell if sell is not None else s["my_exit"]).replace("Recorded:", "Updated:")


def untake(con, sid: str) -> str:
    """Marked as taken by mistake: back to not marked, and its journal trade removed."""
    s = get(con, sid)
    if s is None or s["status"] != "took":
        return "It isn't marked as taken."
    if s["trade_id"]:
        con.execute("DELETE FROM trades WHERE id=?", (s["trade_id"],))
    con.execute("UPDATE suggestions SET status='open', decided_at=NULL, trade_id=NULL, my_entry=NULL, my_exit=NULL, "
                "my_net=NULL, my_r=NULL WHERE id=?", (sid,))
    con.commit()
    return "Undone: it is back to not marked."


def stats(con) -> dict:
    ensure(con)
    rows = [dict(r) for r in con.execute("SELECT * FROM suggestions")]
    done = [r for r in rows if r["outcome"] != "pending" and r["outcome_r"] is not None]
    took = [r for r in rows if r["status"] == "took"]
    mine = [r for r in took if r["my_net"] is not None]
    return {"suggested": len(rows), "decided": sum(r["status"] != "open" for r in rows), "took": len(took),
            "skipped": sum(r["status"] == "skipped" for r in rows),
            "finished": len(done), "worked": sum(r["outcome_r"] > 0 for r in done),
            "total_r": sum(r["outcome_r"] for r in done),
            "mine_closed": len(mine), "mine_won": sum(r["my_net"] > 0 for r in mine),
            "mine_net": sum(r["my_net"] for r in mine)}


OUTCOME = {"pending": "⏳ still open", "target": "✅ reached the target", "stop": "❌ hit the stop",
           "time": "⏱ closed at 15:15", "settled": "📒 settled at expiry"}


def page_html(con, message: str = "") -> str:
    ensure(con)
    rows = [dict(r) for r in con.execute("SELECT * FROM suggestions ORDER BY created_at DESC LIMIT 200")]
    st = stats(con)
    css = ("body{font-family:system-ui;background:#0e1116;color:#e6e6e6;margin:0;padding:12px;max-width:820px;margin:auto}"
           "a{color:#9ab}.card{background:#161b22;border:1px solid #2a2f38;border-radius:10px;padding:12px;margin:10px 0}"
           ".muted{color:#8b949e;font-size:13px}.k{display:inline-block;min-width:44%;margin:3px 0}"
           "button{padding:9px 14px;font-size:15px;border-radius:8px;border:1px solid #2a2f38;background:#21262d;color:#e6e6e6}"
           "button.go{background:#1f6f43;border-color:#2ea043}input{padding:8px;font-size:15px;width:9em;background:#0e1116;"
           "color:#e6e6e6;border:1px solid #2a2f38;border-radius:6px}pre{white-space:pre-wrap;font-family:inherit;margin:6px 0}"
           ".tag{font-size:11px;padding:2px 6px;border-radius:4px;background:#2a2f38;margin-left:6px}"
           "table{border-collapse:collapse;width:100%;font-size:14px}td,th{padding:4px 6px;border-bottom:1px solid #2a2f38;"
           "text-align:left}select{padding:8px;font-size:15px;background:#0e1116;color:#e6e6e6;border:1px solid #2a2f38;border-radius:6px}")
    head = (f"<div class='card'><b>So far</b><br>"
            f"<span class='k'>Suggestions: <b>{st['suggested']}</b></span><span class='k'>You took: <b>{st['took']}</b>, "
            f"skipped: <b>{st['skipped']}</b></span><br>"
            f"<span class='k'>Finished: <b>{st['finished']}</b>, worked: <b>{st['worked']}</b></span>"
            f"<span class='k'>All suggestions together: <b>{st['total_r']:+.2f}R</b></span><br>"
            f"<span class='k'>Your closed trades: <b>{st['mine_closed']}</b> ({st['mine_won']} won)</span>"
            f"<span class='k'>Your result: <b>₹{st['mine_net']:,.0f}</b> after charges</span></div>")
    cards = []
    for r in rows:
        when = datetime.fromisoformat(r["created_at"]).strftime("%a %d %b, %H:%M")
        tag = {"condor": "PAPER CONDOR", "straddle": "PROMISING · PAPER STRADDLE"}.get(r["source"]) or ("PAPER CANDIDATE" if r["validated"] else "UNVALIDATED")
        plan = escape(r["text"] or "")
        out = OUTCOME.get(r["outcome"], r["outcome"])
        if r["outcome_r"] is not None:
            out += f" ({r['outcome_r']:+.2f}R" + (f", ₹{r['outcome_rs']:,.0f}" if r["outcome_rs"] is not None else "") + ")"
        act = ""
        if r["status"] == "open":
            act = (f"<form method='post' action='/api/trades/{r['id']}/took' style='display:inline'>"
                   f"<input name='fill' inputmode='decimal' placeholder='my buy price'> <button class='go'>I took it</button></form> "
                   f"<form method='post' action='/api/trades/{r['id']}/skip' style='display:inline'><button>Skipped</button></form>")
        elif r["status"] == "took" and r["my_net"] is None:
            label = ("My result in ₹ (− for a loss)" if r["source"] in ("condor", "straddle") else
                     "I sold the option at ₹" if r.get("opt_symbol") and r.get("my_entry") else "My exit price (index level)")
            act = (f"<form method='post' action='/api/trades/{r['id']}/close'><span class='muted'>{label}</span><br>"
                   f"<input name='exit' inputmode='decimal' required> <button class='go'>Save</button></form>")
        mine = ""
        if r["status"] == "took":
            mine = "You took it." + (f" Your result: <b>₹{r['my_net']:,.0f}</b>" + (f" ({r['my_r']:+.2f}R)" if r["my_r"] is not None else "")
                                     if r["my_net"] is not None else " Waiting for your exit.")
        elif r["status"] == "skipped":
            mine = "You skipped it."
        if r["status"] in ("took", "skipped"):
            opts = "".join(f"<option{' selected' if r.get('reason') == x else ''}>{escape(x)}</option>" for x in REASONS)
            act += (f"<form method='post' action='/api/trades/{r['id']}/reason' style='margin-top:6px'>"
                    f"<span class='muted'>Why?</span> <select name='reason'><option value=''>choose</option>{opts}</select> "
                    f"<button>Save</button></form>")
        ctx = _ctx(r)
        spark = _spark(ctx)
        seen = " · ".join(x for x in (f"VIX {ctx['vix']:.1f}" if ctx.get("vix") else "",
                                      f"{ctx['vs_cpr']}" if ctx.get("vs_cpr") else "",
                                      "paused: " + ctx["paused"] if ctx.get("paused") else "",
                                      "events: " + ", ".join(ctx["events"]) if ctx.get("events") else "") if x)
        cards.append(f"<div class='card'><b>{escape(r['setup_name'] or r['setup'] or '')}</b><span class='tag'>{tag}</span>"
                     f"<div class='muted'>{when} · {escape(r['instrument'] or '')}</div>{spark}"
                     + (f"<div class='muted'>At that moment: {escape(seen)}</div>" if seen else "")
                     + f"<pre>{plan}</pre>"
                     f"<div>Market: {out}</div><div>{mine}</div>{act}</div>")
    empty = ("<div class='card muted'>No trade suggestions yet. Vriddhi only suggests exact trades for rules that passed "
             "the lab, and the paper condors (the first opens Wednesday 9 Dec at 15:20). They appear here, and on "
             "Telegram, the moment they are made.</div>") if not rows else ""
    msg = f"<div class='card'>{escape(message)}</div>" if message else ""
    return ("<!doctype html><meta name='viewport' content='width=device-width,initial-scale=1'><meta name='theme-color' content='#0e1116'>"
            f"<title>Vriddhi trades</title><style>{css}</style><p><a href='/'>← Live desk</a></p><h2>Trade suggestions</h2>"
            + msg + head + _breakdown_html(breakdown(con)) + empty + "".join(cards))


def trade_text(tag: str, plan: dict, data: dict, details: str = "", valid_min: int = 20) -> str:
    """The trade alert as a short card: the numbers you act on first, one per line; the reasoning last."""
    up = data.get("side") == "long"
    exp = plan.get("expiry", "")
    try:
        exp = datetime.fromisoformat(str(exp)).strftime("%a %d %b")
    except ValueError:
        pass
    est = " (estimated)" if plan.get("estimated") else ""
    if plan.get("over_budget"):
        size = f"1 lot = {plan.get('lot')} qty · risk ₹{plan['per_lot_risk']:,.0f} ⚠️ above your limit"
    else:
        size = f"{max(plan.get('lots') or 1, 1)} lot = {plan['qty']} qty · risk ₹{plan['risk_rs']:,.0f}"
    sym = f"{plan.get('name', '')} {plan['strike']:,.0f} {plan['type']}".strip()
    L = [tag.strip().rstrip(":"),
         "",
         f"📈 {sym}" if up else f"📉 {sym}",
         f"Expiry: {exp}",
         f"View: market {'UP' if up else 'DOWN'} → BUY the {'call (CE)' if plan['type'] == 'CE' else 'put (PE)'}",
         "",
         f"✅ BUY at:    ₹{plan['premium']:,.2f} or lower{est}",
         f"🛑 STOP:      ₹{plan['stop']:,.2f}  (sell if it falls here)",
         (f"🎯 1st TARGET: ₹{plan['target']:,.2f}  (book here, or ride the trend)" if plan.get("target")
          else "🎯 TARGET:    none, trail the stop"),
         "🔁 TRAIL:     exit when a 5-min candle closes back " + ("below" if up else "above") + " EMA 21 (the orange line"
         + (f", now {data['indicators']['ema21']:,.0f}" if (data.get("indicators") or {}).get("ema21") else "") + ")",
         "⏰ EXIT by:   15:15 at the latest",
         f"📦 SIZE:      {size}",
         "",
         f"Index: {plan.get('name') or data.get('instrument', '')} entry {data['entry']:,.0f} · "
         f"index stop {data['stop']:,.0f} · index target {data['target']:,.0f}",
         f"Valid for about {valid_min} minutes."]
    if details:
        L += ["", "Details: " + details]
    return "\n".join(L)
