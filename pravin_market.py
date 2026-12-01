"""Derivatives and positioning jobs: runs all the analysis modules against Kite and NSE.

    python pravin_market.py snapshot   # during the day (the live watcher also calls it every 3 min)
    python pravin_market.py close      # 15:35: final snapshot, saves today's OI for tomorrow's changes
    python pravin_market.py preopen    # 09:09: indicative open vs CPR to Telegram (loud)
    python pravin_market.py evening    # 19:00: FII positioning (NSE) and tomorrow's F&O ban list

Everything is written to data/derivs.json, which the desk, the 08:50 plan and the live
alerts read. Every source can fail on its own; a failure is recorded with its reason
and never stops the others.
"""
from __future__ import annotations

import json
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

import pravin_breadth as BR
import pravin_derivs as D
import pravin_participants as PT
import pravin_profile as PF
import pravin_session as S
from pravin_quant import IST

ROOT = Path(__file__).resolve().parent
STATE = ROOT / "data" / "derivs.json"
UNDERLYINGS = {"NIFTY50": {"name": "NIFTY", "index": "NSE:NIFTY 50", "step": 50.0},
               "BANKNIFTY": {"name": "BANKNIFTY", "index": "NSE:NIFTY BANK", "step": 100.0}}
VIX = "NSE:INDIA VIX"


def load(path: Path = STATE) -> dict:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def save(state: dict, path: Path = STATE) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, indent=1, default=str))


def previous_session(d: date) -> date:
    from pravin_schedule import trading_calendar
    return trading_calendar().previous_session(d)


def nearest_future(instruments: list[dict], name: str, today: date) -> dict | None:
    f = [i for i in instruments if i.get("name") == name and i.get("instrument_type") == "FUT"
         and i.get("expiry") and i["expiry"] >= today]
    return min(f, key=lambda i: i["expiry"]) if f else None


def _safe(fn, *a, **k):
    try:
        return fn(*a, **k)
    except Exception as e:                      # one failing source never stops the others
        return {"available": False, "reason": f"{type(e).__name__}: {str(e)[:120]}"}


def snapshot(kite, today: date, save_close: bool = False, chain_dir: Path = D.CHAIN_DIR,
             state_path: Path = STATE, history=None) -> dict:
    """Option chains, futures build-up, VIX, expiry, heavyweights, yesterday's volume profile."""
    state = load(state_path)
    nfo = kite.instruments("NFO")
    prev_day = previous_session(today)
    idx = state.setdefault("indices", {})
    for iid, u in UNDERLYINGS.items():
        def one(iid=iid, u=u):
            q = kite.quote([u["index"]])[u["index"]]
            spot, prev_close = float(q["last_price"]), float((q.get("ohlc") or {}).get("close") or q["last_price"])
            rows = D.chain_from_kite(kite, nfo, u["name"], spot, u["step"], today=today)
            rows = D.with_changes(rows, D.load_snapshot(prev_day, u["name"], chain_dir))
            chain = D.analyse(rows, spot, u["step"])
            fut = nearest_future(nfo, u["name"], today)
            fut_view = {"available": False, "reason": "no current future in the instrument master"}
            if fut:
                key = f"NFO:{fut['tradingsymbol']}"
                fq = kite.quote([key])[key]
                f_prev = D.load_snapshot(prev_day, u["name"] + "_FUT", chain_dir).get(0.0)
                oi_chg = float(fq.get("oi") or 0) - f_prev.call_oi if f_prev else 0.0
                p_chg = float(fq["last_price"]) - float((fq.get("ohlc") or {}).get("close") or fq["last_price"])
                b = D.buildup(p_chg, oi_chg)
                fut_view = {"available": True, "symbol": fut["tradingsymbol"], "price": fq["last_price"],
                            "oi": fq.get("oi"), "oi_change": oi_chg if f_prev else None, "buildup": b,
                            "meaning": D.BUILDUP_MEANING[b] if f_prev else "OI change from tomorrow (needs yesterday's close snapshot)",
                            "basis": float(fq["last_price"]) - spot}
                if save_close:
                    D.save_snapshot(today, u["name"] + "_FUT", [D.Row(0.0, float(fq.get("oi") or 0), 0.0)], chain_dir)
                    if history is not None:
                        fb = history(fut["instrument_token"], today, today, "5minute")
                        if fb is not None and len(fb):
                            idx.setdefault(iid, {})["profile_for_next_session"] = PF.profile(fb)
            if save_close and rows:
                D.save_snapshot(today, u["name"], rows, chain_dir)
            exp = S.expiry_info(today, [i["expiry"] for i in nfo if i.get("name") == u["name"]
                                        and i.get("instrument_type") in ("CE", "PE") and i.get("expiry")])
            prev = idx.get(iid, {})
            out = {"spot": spot, "change_pct": (spot / prev_close - 1) * 100, "chain": chain, "futures": fut_view,
                   "expiry": exp, "profile_prev": prev.get("profile_for_next_session") if not save_close
                   else prev.get("profile_prev"), "updated": datetime.now(IST).isoformat(timespec="minutes")}
            if save_close:
                out["profile_for_next_session"] = idx.get(iid, {}).get("profile_for_next_session")
            return out
        idx[iid] = {**idx.get(iid, {}), **_safe(one)}
    vq = _safe(lambda: kite.quote([VIX])[VIX])
    if "last_price" in vq:
        hist = state.get("vix_history", [])
        if save_close or not hist:
            hist = (hist + [float(vq["last_price"])])[-400:]
            state["vix_history"] = hist
        state["vix"] = D.vix_context(hist[:-1] + [float(vq["last_price"])] if hist else [float(vq["last_price"])])
    else:
        state["vix"] = vq
    w = BR.load_weights("NIFTY50")
    ch = _safe(BR.changes_from_kite, kite, list(w.get("weights", {})))
    n = idx.get("NIFTY50", {})
    state["breadth"] = (BR.contribution(n["spot"], n["change_pct"], ch, w.get("weights", {}))
                        if "spot" in n and isinstance(ch, dict) and "available" not in ch else
                        {"available": False, "reason": "index or heavyweight quotes unavailable"})
    state["breadth"]["source"] = w.get("source")
    state["updated"] = datetime.now(IST).isoformat(timespec="minutes")
    save(state, state_path)
    return state


def preopen(kite, daily_by_iid: dict, today: date) -> str:
    """09:09 message: where each index will open against today's CPR."""
    import pravin_quant as Q
    lines = [f"🔔 Pre-open {today:%d %b}: indicative opens"]
    for iid, u in UNDERLYINGS.items():
        po = _safe(S.preopen_from_kite, kite, u["index"])
        daily = daily_by_iid.get(iid)
        if not po or isinstance(po, dict) or daily is None or len(daily) < 20:
            lines.append(f"{u['name']}: not available yet")
            continue
        ind, prev_close = po
        last = daily.iloc[-1]
        cpr = Q.cpr(last.high, last.low, last.close)
        atr = float(Q.atr(daily["high"], daily["low"], daily["close"]).iloc[-1])
        lines.append(f"{u['name']}: " + S.read_preopen(prev_close, ind, cpr.top, cpr.bottom, atr)["text"])
    return "\n".join(lines)


def evening(today: date, state_path: Path = STATE, getter=None, part_dir: Path = ROOT / "data" / "participants") -> dict:
    state = load(state_path)
    part_dir.mkdir(parents=True, exist_ok=True)
    got = PT.fetch(today, getter)
    if got["ok"]:
        (part_dir / f"{today.isoformat()}.json").write_text(json.dumps(got["data"]))
        prev = None
        d = today - timedelta(days=1)
        for _ in range(7):
            f = part_dir / f"{d.isoformat()}.json"
            if f.exists():
                prev = json.loads(f.read_text())
                break
            d -= timedelta(days=1)
        state["fii"] = {**PT.fii_view(got["data"], prev), "as_of": today.isoformat()}
    else:
        state["fii"] = {"available": False, "reason": got["reason"]}
    ban = S.fetch_ban_list(getter if getter else None)
    state["ban_list"] = {**ban, "fetched": datetime.now(IST).isoformat(timespec="minutes")}
    save(state, state_path)
    return state


def summary_lines(state: dict, iid: str = "NIFTY50") -> list[str]:
    """Short lines for the plan message and the desk's 'Before you trade'."""
    out = []
    i = (state.get("indices") or {}).get(iid, {})
    ch = i.get("chain") or {}
    if ch.get("available"):
        r = ch["resistance"][0]["strike"] if ch.get("resistance") else None
        s = ch["support"][0]["strike"] if ch.get("support") else None
        out.append(f"Option chain: call wall {r:,.0f} · put wall {s:,.0f} · PCR {ch['pcr']:.2f} · max pain {ch['max_pain']:,.0f}"
                   if r and s and ch.get("pcr") is not None else "Option chain: partial data")
    fv = i.get("futures") or {}
    if fv.get("available") and fv.get("oi_change") is not None:
        out.append(f"Futures: {fv['buildup']} ({fv['meaning']})")
    v = state.get("vix") or {}
    if v.get("available"):
        out.append(f"India VIX {v['vix']:.2f} ({v['level']}). {v['meaning']}")
    e = i.get("expiry") or {}
    if e.get("known"):
        out.append(e["text"])
    f = state.get("fii") or {}
    if f.get("available"):
        out += f["summary"][:2]
    b = state.get("breadth") or {}
    if b.get("available") and b.get("verdict") != "flat":
        out.append(b["text"])
    p = i.get("profile_prev") or {}
    if p.get("available"):
        out.append(f"Yesterday's value area {p['val']:,.0f}–{p['vah']:,.0f}, POC {p['poc']:,.0f} (futures)")
    return out


def main(argv=None):
    import argparse

    from pravin_kite import DEFAULT_INSTRUMENTS, LocalStore, fetch_history, kite_client
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("job", choices=["snapshot", "close", "preopen", "evening"])
    a = ap.parse_args(argv)
    today = datetime.now(IST).date()
    if a.job == "evening":
        s = evening(today)
        print(json.dumps({k: s.get(k) for k in ("fii", "ban_list")}, indent=1, default=str))
        return
    kite = kite_client()
    if a.job in ("snapshot", "close"):
        hist = lambda tok, s, e, iv: fetch_history(kite, tok, s, e, iv, log=lambda *x: None)
        s = snapshot(kite, today, save_close=a.job == "close", history=hist)
        for iid in UNDERLYINGS:
            print(iid, summary_lines(s, iid))
        return
    store = LocalStore()
    msg = preopen(kite, {i: store.load(i, "day") for i in DEFAULT_INSTRUMENTS}, today)
    print(msg)
    import pravin_notify as NT
    n = NT.from_env()
    if n:
        n.notify(msg, loud=True, key=f"preopen-{today}")


if __name__ == "__main__":
    sys.exit(main())
