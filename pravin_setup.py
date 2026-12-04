"""First-day setup with Zerodha: runs by itself on the server right after your first Kite login.

Every step records PASS / WARN / FAIL with a plain explanation, shown on the desk's Setup page
and summarised on Telegram. Nothing here places orders.

  1. Zerodha login     the token works and belongs to the expected Client ID
  2. Instruments       NIFTY 50, NIFTY BANK, India VIX, the current futures and the 15 heavyweights
                       resolve in Kite's instrument master; today's lot sizes are saved
  3. History           6 years of daily and 5-minute candles for both indices
  4. Data checks       5-minute candles rebuild the daily candles; no missing recent sessions
  5. Levels to compare today's CPR and pivots, for you to check against Kite's chart once
  6. Option chain      a first snapshot; the biggest OI strikes, for you to check against Kite
  7. Backtests         the four CPR setups on real history, out of sample, after costs
  8. NSE files         FII positioning and the F&O ban list (NSE blocks some servers)
  9. Summary desk      the private desk rebuilt from real data

    python pravin_setup.py            # run it by hand (normally the server starts it)
"""
from __future__ import annotations

import json
import threading
import traceback
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent
STATUS = ROOT / "data" / "setup.json"
_lock = threading.Lock()
RECENT_SESSIONS = 60          # today's levels and alerts come from these: they must be right
RECENT_WARN_PCT = 0.15
RECENT_FAIL_PCT = 0.5
ODD_DAY_PCT = 0.25            # an older session counts as odd above this
AUCTION_NOTE_PCT = 0.3        # mention closing-auction moves bigger than this (they are not errors)
STEPS = ["Zerodha login", "Instruments", "History", "Data checks", "Levels to compare", "Option chain",
         "Backtests", "NSE files", "Summary desk"]


def now_ist() -> datetime:
    from pravin_quant import IST
    return datetime.now(IST)


def load(path: Path = STATUS) -> dict:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {"state": "not_started", "steps": []}


def save(st: dict, path: Path = STATUS) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, indent=1, default=str))
    tmp.replace(path)


def is_running(path: Path = STATUS) -> bool:
    return load(path).get("state") == "running"


def clear_interrupted(path: Path = STATUS) -> bool:
    """At server start nothing can be running yet: a saved "running" means the server stopped mid-way."""
    st = load(path)
    if st.get("state") != "running" or _lock.locked():
        return False
    for s in st.get("steps", []):
        if s.get("status") == "waiting":
            s.update(status="fail", detail="Interrupted: the server restarted. Press Run setup again.")
    st["state"] = "failed"
    save(st, path)
    return True


def needs_setup(path: Path = STATUS) -> bool:
    return load(path).get("state") in ("not_started", "failed")


class Run:
    def __init__(self, path: Path):
        self.path = path
        self.st = {"state": "running", "started": now_ist().isoformat(timespec="seconds"),
                   "steps": [{"name": n, "status": "waiting", "detail": ""} for n in STEPS]}
        save(self.st, path)

    def step(self, name: str, status: str, detail: str, extra: dict | None = None) -> None:
        for s in self.st["steps"]:
            if s["name"] == name:
                s.update(status=status, detail=detail, at=now_ist().isoformat(timespec="seconds"), **(extra or {}))
        save(self.st, self.path)

    def finish(self) -> dict:
        bad = [s for s in self.st["steps"] if s["status"] == "fail"]
        self.st["state"] = "failed" if bad else "done"
        self.st["finished"] = now_ist().isoformat(timespec="seconds")
        save(self.st, self.path)
        return self.st


def run(kite=None, *, path: Path = STATUS, store=None, years: float = 6.0, today: date | None = None,
        notify=None, build_desk=True, market=None, sleep=None) -> dict:
    """The whole first-day setup. Each step is isolated: one failure never stops the rest
    unless a later step cannot run without it (history needs instruments, for example)."""
    import pravin_kite as K
    from pravin_quant import IST
    if not _lock.acquire(blocking=False):
        return load(path)
    try:
        r = Run(path)
        today = today or datetime.now(IST).date()
        kite = kite or K.kite_client()
        store = store or K.LocalStore()

        # 1. login
        try:
            p = kite.profile()
            env_id = K.load_env().get("KITE_CLIENT_ID", "").strip().upper()
            who = f"{p.get('user_name', '')} ({p.get('user_id', '')})".strip()
            if env_id and env_id != str(p.get("user_id", "")).upper():
                r.step("Zerodha login", "fail", f"Logged in as {who}, but .env says KITE_CLIENT_ID={env_id}.")
            else:
                r.step("Zerodha login", "pass", f"Logged in as {who}. Read-only use: no order is ever placed.")
        except Exception as e:
            r.step("Zerodha login", "fail", f"The Zerodha token did not work ({_short(e)}). Log in again from the desk.")
            return _end(r, notify)

        # 2. instruments + lot sizes
        tokens, missing = {}, []
        try:
            import pravin_drivers as DR
            import pravin_market as M
            tokens = K.resolve_tokens(kite, K.DEFAULT_INSTRUMENTS)
            missing += [i for i in K.DEFAULT_INSTRUMENTS if i not in tokens]
            nse = kite.instruments("NSE")
            have = {row.get("tradingsymbol") for row in nse}
            if "INDIA VIX" not in have:
                missing.append("INDIA VIX")
            stocks = DR.Drivers().symbols()
            missing += [s for s in stocks if s not in have]
            nfo = kite.instruments("NFO")
            futs = {u["name"]: M.nearest_future(nfo, u["name"], today) for u in M.UNDERLYINGS.values()}
            missing += [f"{n} futures" for n, f in futs.items() if not f]
            lots = K.current_lot_sizes(kite, list(K.DEFAULT_INSTRUMENTS), today)
            store.set_meta("lot_sizes", lots)
            detail = ("All found. Lot sizes today: " + ", ".join(f"{k} {v}" for k, v in lots.items())
                      + f". Current futures: {', '.join(f['tradingsymbol'] for f in futs.values() if f)}.")
            if missing:
                r.step("Instruments", "warn", f"Not found in Kite's list: {', '.join(missing)}. " + detail.replace("All found. ", ""))
            else:
                r.step("Instruments", "pass", detail, {"lot_sizes": lots})
        except Exception as e:
            r.step("Instruments", "fail", f"Instrument master not read ({_short(e)}).")
        if not tokens:
            for n in STEPS[2:]:
                r.step(n, "skipped", "Needs the instruments step.")
            return _end(r, notify)

        # 3. history
        end, start = today, today - timedelta(days=int(365 * years))
        got = {}
        for iid, tok in tokens.items():
            for iv in ("day", "5minute"):
                r.step("History", "running", f"Downloading {iid} {iv} candles…")
                try:
                    kw = {"log": lambda *a: None}
                    if sleep is not None:
                        kw["sleep"] = sleep
                    df = K.fetch_history(kite, tok, start, end, iv, **kw)
                    if not df.empty:
                        store.save(iid, iv, df)
                    got[(iid, iv)] = len(df)
                except Exception as e:
                    got[(iid, iv)] = f"failed: {_short(e)}"
        failed = {k: v for k, v in got.items() if not isinstance(v, int) or v == 0}
        summary = "; ".join(f"{i} {iv}: {v:,} candles" if isinstance(v, int) else f"{i} {iv}: {v}"
                            for (i, iv), v in got.items())
        r.step("History", "fail" if failed else "pass", summary)

        # 4. data checks: strict on recent sessions (what today's levels and alerts use); for the older
        # years, count and name the odd days instead of failing on the single worst one.
        try:
            prov = K.StoreProvider(store)
            notes, level = [], "pass"
            rank = {"pass": 0, "warn": 1, "fail": 2}
            for iid in tokens:
                d = store.load(iid, "day")
                if d.empty:
                    notes.append(f"{iid}: no daily data")
                    level = "fail"
                    continue
                cmp_ = prov.daily_vs_intraday(iid)
                g = cmp_["gap_pct"]
                big_close = cmp_["close_pct"].iloc[-RECENT_SESSIONS:]
                big_close = big_close[big_close > AUCTION_NOTE_PCT]
                recent, older = g.iloc[-RECENT_SESSIONS:], g.iloc[:-RECENT_SESSIONS]
                r_missing = int(recent.isna().sum())
                r_worst = float(recent.max(skipna=True)) if recent.notna().any() else 0.0
                odd = older[older > ODD_DAY_PCT].sort_values(ascending=False)
                o_missing = int(older.isna().sum())
                last = d.index[-1]
                last_d = last.date() if hasattr(last, "date") else last
                lag = (today - last_d).days
                lvl = ("fail" if r_worst > RECENT_FAIL_PCT or r_missing > 1 or lag > 4 else
                       "warn" if r_worst > RECENT_WARN_PCT or r_missing or len(odd) + o_missing > 0.02 * max(len(older), 1)
                       else "pass")
                level = max(level, lvl, key=rank.get)
                text = (f"{iid}: last {len(recent)} sessions (to {last_d:%d %b}) agree within {r_worst:.2f}% (open, high, low)"
                        + (f", {r_missing} without 5-minute data" if r_missing else "")
                        + f"; older {len(older):,} sessions: {len(odd)} odd day(s) over {ODD_DAY_PCT}%")
                if len(odd):
                    text += " (" + ", ".join(f"{t:%d %b %Y} {v:.2f}%" for t, v in odd.head(5).items()) + \
                            (", …" if len(odd) > 5 else "") + ")"
                if o_missing:
                    text += f", {o_missing} without 5-minute data"
                if len(big_close):
                    text += ("; official close set in the closing auction, away from the last 5-minute "
                             "candle, on " + ", ".join(f"{t:%d %b} {v:.2f}%" for t, v in big_close.items()) +
                             " (expected: levels use the official close, as Kite does)")
                if lag > 4:
                    text += f"; last stored session is {lag} days old"
                notes.append(text)
            if level != "fail" and notes:
                notes.append("Odd days are usually special sessions or gaps in Zerodha's 5-minute history: "
                             "they only affect backtests of those days, not today's levels")
            r.step("Data checks", level, "; ".join(notes))
        except Exception as e:
            r.step("Data checks", "fail", f"Could not check the data ({_short(e)}).")

        # 5. levels to compare
        try:
            import pravin_quant as Q
            lines = []
            for iid in tokens:
                d = store.load(iid, "day")
                last = d.iloc[-1]
                c = Q.cpr(last.high, last.low, last.close)
                fl = Q.floor_pivots(last.high, last.low, last.close)
                lines.append(f"{K.DEFAULT_INSTRUMENTS[iid][1]} for the next session (from {d.index[-1]:%d %b}): "
                             f"TC {c.tc:,.2f}, Pivot {c.pivot:,.2f}, BC {c.bc:,.2f}, R1 {fl.r1:,.2f}, S1 {fl.s1:,.2f}")
            r.step("Levels to compare", "check",
                   " | ".join(lines) + ". Open the same index on Kite, add the 'Pivot Points' indicator (daily, "
                   "Traditional/Floor): R1, Pivot and S1 should match to the paisa. Tell Claude if any differ.")
        except Exception as e:
            r.step("Levels to compare", "fail", f"Could not compute levels ({_short(e)}).")

        # 6. option chain
        try:
            import pravin_market as M
            m = market or M
            s = m.snapshot(kite, today)
            parts = []
            for iid, x in (s.get("indices") or {}).items():
                ch = x.get("chain") or {}
                if ch.get("available") and ch.get("resistance") and ch.get("support"):
                    pcr = f"{ch['pcr']:.2f}" if ch.get("pcr") is not None else "n/a"
                    parts.append(f"{iid}: call wall {ch['resistance'][0]['strike']:,.0f}, put wall "
                                 f"{ch['support'][0]['strike']:,.0f}, PCR {pcr}")
                else:
                    parts.append(f"{iid}: {x.get('reason') or ch.get('reason') or 'no chain'}")
            ok = all("wall" in p for p in parts) and parts
            r.step("Option chain", "check" if ok else "warn",
                   "; ".join(parts) + (". Compare the biggest OI strikes with Kite's Option Chain screen." if ok else ""))
        except Exception as e:
            r.step("Option chain", "warn", f"First snapshot not taken ({_short(e)}). It is retried during market hours.")

        # 7. backtests
        try:
            import pravin_backtest as B
            lots = store.meta().get("lot_sizes", {})
            out = []
            for iid in tokens:
                qty = lots.get(iid)
                if not qty:
                    out.append(f"{iid}: skipped (lot size unknown)")
                    continue
                try:
                    rep = B.backtest_instrument(store.load(iid, "day"), store.load(iid, "5minute"), int(qty), 1.0, False)
                except ValueError as e:                     # e.g. not enough history: a per-index answer
                    out.append(f"{iid}: not run ({str(e)[:120]})")
                    continue
                B.save_report(iid, rep)
                verdicts = [f"{x['strategy']['id']} {x['verdict']['status'].replace('_', ' ')}" for x in rep["results"]]
                out.append(f"{iid}: " + ", ".join(verdicts))
            any_ok = any("candidate for paper trading" in o for o in out)
            ran = [o for o in out if "not run" not in o and "skipped" not in o]
            r.step("Backtests", "pass" if ran else "warn", "; ".join(out) + (
                ". A 'candidate' still has to pass 6–8 weeks of paper trading before any real money." if any_ok else
                ". No setup passed: that is a real result, not a failure. Next: test your own setups."))
        except Exception as e:
            r.step("Backtests", "fail", f"Backtests did not run ({_short(e)}).")

        # 8. NSE files
        try:
            import pravin_market as M
            s = (market or M).evening(today)
            fii, ban = s.get("fii") or {}, s.get("ban_list") or {}
            parts = [("FII positioning read" if fii.get("available") else f"FII: {fii.get('reason', 'not read')}"),
                     (f"ban list: {len(ban.get('symbols', []))} stocks" if ban.get("ok") else f"ban list: {ban.get('reason', 'not read')}")]
            r.step("NSE files", "pass" if fii.get("available") and ban.get("ok") else "warn",
                   "; ".join(parts) + ("" if fii.get("available") and ban.get("ok") else
                                       ". NSE may block this server's address; the rest of Vriddhi does not need these files."))
        except Exception as e:
            r.step("NSE files", "warn", f"Not fetched ({_short(e)}).")

        # 9. summary desk
        if build_desk:
            try:
                import build_dashboard as BD
                BD.build(ROOT / "dashboard.html", "kite")
                r.step("Summary desk", "pass", "Rebuilt from real Zerodha data: open Summary on the desk.")
            except Exception as e:
                r.step("Summary desk", "fail", f"Not built ({_short(e)}).")
        else:
            r.step("Summary desk", "skipped", "Not requested.")
        return _end(r, notify)
    except Exception as e:                      # last line of defence: the status file always says what happened
        st = load(path)
        st.update(state="failed", error=_short(e), trace=traceback.format_exc()[-800:])
        save(st, path)
        return st
    finally:
        _lock.release()


def _short(e: Exception) -> str:
    return f"{type(e).__name__}: {str(e)[:140]}"


def _end(r: Run, notify) -> dict:
    st = r.finish()
    if notify:
        icon = {"pass": "✅", "warn": "⚠️", "fail": "❌", "check": "👀", "skipped": "⏭"}
        lines = [f"{'✅' if st['state'] == 'done' else '⚠️'} Vriddhi first-day setup {st['state'].upper()}"]
        lines += [f"{icon.get(s['status'], '•')} {s['name']}: {s['detail'][:300]}" for s in st["steps"]]
        try:
            notify("\n".join(lines))
        except Exception:                       # Telegram trouble never changes the result
            pass
    return st


def start_background(notify=None, **kw) -> bool:
    if is_running(kw.get("path", STATUS)):
        return False
    threading.Thread(target=run, kwargs={"notify": notify, **kw}, daemon=True).start()
    return True


if __name__ == "__main__":
    import pravin_notify as NT
    n = NT.from_env()
    res = run(notify=(lambda t: n.notify(t, loud=True, key=f"setup-{now_ist():%Y%m%d%H%M}")) if n else None)
    for s in res.get("steps", []):
        print(f"{s['status'].upper():8} {s['name']}: {s['detail']}")
