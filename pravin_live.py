"""Live market watcher: builds 5-minute candles from Zerodha ticks, watches
CPR/pivot levels, fires setup alerts for VALIDATED setups only, enforces the
daily risk guard, and pauses everything when the feed goes stale.

READ-ONLY: it never places orders. You decide and execute in Kite.

    python pravin_live.py                     # NIFTY 50 + NIFTY BANK, Telegram alerts
    python pravin_live.py --show-unvalidated  # also show setups that have not passed backtests (labelled)
    python pravin_live.py --paper             # paper-trade each alerted setup into the journal

Needs: a Kite Connect subscription, `python pravin_kite.py login` today,
local daily history (`python pravin_kite.py fetch`), and TELEGRAM_* in .env
for phone alerts (otherwise alerts print to the terminal).
"""
from __future__ import annotations

import argparse
import re
import threading
import time as _time
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Callable

import pandas as pd

import pravin_backtest as B
import pravin_problems as PB
from pravin_quant import IST, ClosedTrade, DailyGuard, RiskPolicy, position_size
from pravin_stance import StanceEngine

OPEN, CLOSE = time(9, 15), time(15, 30)


# ====================================================================== candles
class CandleBuilder:
    """Turns (timestamp, last price) ticks into 5-minute OHLC bars anchored to
    09:15 IST. A bar is emitted once a tick from a later bucket arrives or the
    clock passes the bucket end (flush)."""

    def __init__(self, minutes: int = 5):
        self.step = timedelta(minutes=minutes)
        self.cur: dict | None = None
        self.done: list[dict] = []

    def _bucket(self, ts: datetime) -> datetime:
        ts = ts.astimezone(IST)
        start = ts.replace(hour=9, minute=15, second=0, microsecond=0)
        return start + ((ts - start) // self.step) * self.step

    def on_tick(self, ts: datetime, price: float) -> list[dict]:
        t = ts.astimezone(IST).time()
        if not (OPEN <= t < CLOSE):
            return []
        b = self._bucket(ts)
        out = []
        if self.cur and b > self.cur["ts"]:
            out.append(self._close())
        if not self.cur:
            self.cur = {"ts": b, "open": price, "high": price, "low": price, "close": price, "ticks": 0}
        c = self.cur
        c["high"], c["low"], c["close"], c["ticks"] = max(c["high"], price), min(c["low"], price), price, c["ticks"] + 1
        return out

    def flush(self, now: datetime) -> list[dict]:
        if self.cur and now.astimezone(IST) >= self.cur["ts"] + self.step:
            return [self._close()]
        return []

    def _close(self) -> dict:
        bar, self.cur = self.cur, None
        self.done.append(bar)
        return bar

    def frame(self) -> pd.DataFrame:
        if not self.done:
            return pd.DataFrame(columns=["open", "high", "low", "close", "volume"])
        df = pd.DataFrame(self.done).set_index("ts")[["open", "high", "low", "close"]]
        df.index = pd.DatetimeIndex(df.index)
        return df.assign(volume=0.0)


# ====================================================================== alerts
@dataclass
class Alert:
    key: str
    kind: str          # level | setup | feed | stance | paper | news
    text: str
    at: datetime
    data: dict | None = None     # setup alerts: the plan, so a Telegram button can log it


OPTION_SPEC = {"NIFTY50": ("NIFTY", 50, "nearest weekly expiry"),
               "BANKNIFTY": ("BANKNIFTY", 100, "current monthly expiry")}


def option_line(iid: str, ref: float, direction: int, trailing: bool = False) -> str:
    """The option way to take an index setup: the at-the-money strike, exits set by the index levels."""
    name, step, expiry = OPTION_SPEC.get(iid, (iid, 50, "nearest expiry"))
    strike = round(ref / step) * step
    kind = "CE" if direction == 1 else "PE"
    when = "hits the (trailing) stop above" if trailing else "reaches the stop or the target above"
    return (f"Option way: BUY {name} {strike:,.0f} {kind} ({expiry}); exit it when {name} {when}, or by 15:15. "
            "Skip it if the bid-ask spread is wide.")


# ---------------------------------------------------------------- level reactions (your call, untested)
REACT_FROM, REACT_UNTIL = time(9, 30), time(15, 0)
REARM_PCT = 0.15            # after a card at a level, price must move this far away before the next one there
REACT_GAP_MIN = 15          # and at least this many minutes must pass
REACT_BUF_PCT = 0.03        # stop placed this far beyond the candle / level
REACT_TEXT = {"break_down": "broke below", "break_up": "broke above", "reject": "was rejected at", "reclaim": "bounced off"}


ZONE_PCT = 0.06        # levels closer than this (% of price) act as one zone: no CE at one and PE at the next
MIN_TARGET_R = 1.0     # the 1st target is the first level at least this many times the risk away


def zones(levels: dict[str, float], ref: float) -> list[dict]:
    """Levels within ZONE_PCT of each other merged into one zone (low, high, the names in it)."""
    pts = sorted((float(v), k) for k, v in levels.items() if v)
    out: list[dict] = []
    gap = ref * ZONE_PCT / 100
    for v, k in pts:
        if out and v - out[-1]["high"] <= gap:
            out[-1]["high"] = v
            out[-1]["names"].append(k)
        else:
            out.append({"low": v, "high": v, "names": [k]})
    return out


def level_reactions(bars: pd.DataFrame, levels: dict[str, float]) -> list[dict]:
    """What the candle that just closed did at a key level (or a zone of levels close together): a break,
    a rejection or a bounce. One idea per candle, the level nearest the close; a candle that gives a long
    idea at one level and a short idea at another gives none (the levels disagree). Untested."""
    if bars is None or len(bars) < 2:
        return []
    o, h, lo, c = (float(bars[x].iloc[-1]) for x in ("open", "high", "low", "close"))
    pc = float(bars["close"].iloc[-2])
    buf = c * REACT_BUF_PCT / 100
    found = {}
    for z in zones(levels, c):
        zl, zh = z["low"], z["high"]
        ev = None
        if pc >= zl > c:
            ev = ("break_down", -1, max(h, zh) + buf, zl)
        elif pc <= zh < c:
            ev = ("break_up", 1, min(lo, zl) - buf, zh)
        elif h >= zl > c and pc < zl and c < o:
            ev = ("reject", -1, max(h, zl) + buf, zl)
        elif lo <= zh < c and pc > zh and c > o:
            ev = ("reclaim", 1, min(lo, zh) - buf, zh)
        if ev is None:
            continue
        kind, d, stop, L = ev
        name = " / ".join(z["names"])
        if d not in found or abs(c - L) < abs(c - found[d]["price"]):
            found[d] = {"kind": kind, "direction": d, "level": name, "members": list(z["names"]), "price": L,
                        "entry": c, "stop": stop}
    if len(found) > 1:                     # a long and a short idea on the same candle: the levels disagree
        return []
    out = []
    srt = sorted((float(v), k) for k, v in levels.items() if v)
    for d, e in found.items():
        risk = abs(e["entry"] - e["stop"])
        if risk <= 0:
            continue
        beyond = [(v, k) for v, k in srt if (v >= e["entry"] + MIN_TARGET_R * risk if d == 1
                                             else v <= e["entry"] - MIN_TARGET_R * risk)]
        nxt = (beyond[0] if d == 1 else beyond[-1]) if beyond else None
        e["target"], e["target_name"] = (nxt if nxt else (e["entry"] + d * 1.5 * risk, "1.5x the risk"))
        e["rr"] = abs(e["target"] - e["entry"]) / risk
        out.append(e)
    return out


@dataclass
class Watcher:
    iid: str
    name: str
    daily_before: pd.DataFrame
    day: date
    validated: set[str]
    guard: DailyGuard
    lot_size: int | None = None
    show_unvalidated: bool = False
    stale_after: timedelta = timedelta(seconds=90)
    builder: CandleBuilder = field(default_factory=CandleBuilder)
    sent: set[str] = field(default_factory=set)
    last_tick: datetime | None = None
    stale: bool = False
    paper: object | None = None            # pravin_journal.PaperBook, to paper-trade alerts automatically
    guard_fn: Callable | None = None       # returns a DailyGuard rebuilt from the journal
    stance: StanceEngine | None = None     # intraday stance; setup alerts must agree with it
    opened: bool = False

    def __post_init__(self):
        self.ctx = B.make_context(self.daily_before, self.day, pd.DataFrame())
        c, f = self.ctx.cpr, self.ctx.pivots
        p = self.ctx.prev
        self.levels = {"CPR top": c.top, "CPR bottom": c.bottom, "R1": f.r1, "S1": f.s1, "R2": f.r2, "S2": f.s2,
                       "PDH": p["high"], "PDL": p["low"]}
        self.prev_close = None
        if self.stance is None:
            self.stance = StanceEngine(self.name, c.top, c.bottom)

    def _emit(self, key, kind, text, at) -> list[Alert]:
        if key in self.sent:
            return []
        self.sent.add(key)
        return [Alert(key, kind, f"{self.name}: {text}", at)]

    def _stance_alert(self, ch) -> list[Alert]:
        return [Alert(f"stance-{ch.at}-{ch.new}", "stance", ch.text(self.name), datetime.fromisoformat(ch.at))] if ch else []

    def on_news(self, impact: str, bias: str, title: str, at: datetime) -> list[Alert]:
        return self._stance_alert(self.stance.on_news(impact, bias, title, at))

    def on_proxy(self, label: str, change_pct: float, threshold_pct: float, at: datetime) -> list[Alert]:
        return self._stance_alert(self.stance.on_proxy(label, change_pct, threshold_pct, at))

    def on_tick(self, ts: datetime, price: float) -> list[Alert]:
        out = []
        if not self.opened and OPEN <= ts.astimezone(IST).time() < CLOSE:
            self.opened = True
            out += self._stance_alert(self.stance.on_open(price, ts))
        if self.stale:
            self.stale = False
            out += [Alert(f"feed-ok-{ts:%H%M%S}", "feed", f"{self.name}: data feed is back. Alerts resumed.", ts)]
        self.last_tick = ts
        for bar in self.builder.on_tick(ts, price):
            out += self.on_bar(bar)
        return out

    def check_clock(self, now: datetime) -> list[Alert]:
        out = []
        for bar in self.builder.flush(now):
            out += self.on_bar(bar)
        t = now.astimezone(IST).time()
        since = self.last_tick or datetime.combine(self.day, OPEN, IST)     # no tick yet: measure from the open
        if OPEN <= t < CLOSE and now - since > self.stale_after and not self.stale:
            self.stale = True
            what = f"no ticks for {int((now - since).total_seconds())}s" if self.last_tick else "no ticks received since the open"
            out.append(Alert(f"stale-{now:%H%M}", "feed", f"{self.name}: {what}. Feed is stale: all setup alerts are paused.", now))
        return out

    def on_bar(self, bar: dict) -> list[Alert]:
        out = []
        close, at = bar["close"], bar["ts"]
        if self.prev_close is not None:
            for name, lvl in self.levels.items():
                if self.prev_close <= lvl < close:
                    out += self._emit(f"{name}-up", "level", f"5-min close {close:,.2f} above {name} {lvl:,.2f}", at)
                elif self.prev_close >= lvl > close:
                    out += self._emit(f"{name}-down", "level", f"5-min close {close:,.2f} below {name} {lvl:,.2f}", at)
        self.prev_close = close
        if self.paper is not None:
            out += [Alert(f"paper-{at:%H%M}-{k}", "paper", f"{self.name}: {m}", at)
                    for k, m in enumerate(self.paper.on_bar(bar))]
        out += self._stance_alert(self.stance.on_bar(close, at, **self.stance_context()))
        g = (self.guard_fn(at) if self.guard_fn else self.guard).status(at)
        out += self._stance_alert(self.stance.on_guard(g, at))
        if not self.stale:
            out += self._setups(at)
            out += self._reactions(at)
        return out

    def more_levels(self) -> dict[str, float]:
        """Camarilla, R3/S3, weekly and monthly CPR, virgin CPRs and round numbers (from earlier sessions only)."""
        if getattr(self, "_more_lv", None) is None:
            import pravin_ind as I
            try:
                self._more_lv = I.all_levels(self.daily_before, self.day, self.iid, float(self.ctx.prev["close"]))
            except Exception as e:                   # extra levels never stop the desk
                PB.note("extra levels failed", e)
                self._more_lv = {}
        return self._more_lv

    def stance_context(self) -> dict:
        """What the stance needs besides the close: the day's open, the morning range, VWAP and EMA 21."""
        ctx = {}
        try:
            bars = self.builder.frame()
            if len(bars):
                ctx["day_open"] = float(bars["open"].iloc[0])
            if len(bars) >= 3:
                ctx["or_high"], ctx["or_low"] = float(bars["high"].iloc[:3].max()), float(bars["low"].iloc[:3].min())
            row = self.indicators_now()
            e = (row or {}).get("ema21")
            if e is not None and e == e:
                ctx["ema21"] = float(e)
            if getattr(self, "vwap_level", None):
                ctx["vwap"] = float(self.vwap_level)
        except Exception as ex:
            PB.note("stance context failed", ex)
        return ctx

    def indicator_frame(self):
        """Indicators for today's finished candles (yesterday's candles warm them up). None before the first candle."""
        bars = self.builder.frame()
        if not len(bars):
            return None
        cache = self.__dict__.setdefault("_ind_cache", {})
        if cache.get("n") != len(bars):
            import pravin_ind as I
            hist = getattr(self, "history", None)
            df = bars[["open", "high", "low", "close"]].astype(float)
            if hist is not None and len(hist):
                h = hist[["open", "high", "low", "close"]].astype(float).iloc[-300:]
                h = h[h.index < df.index[0]]
                df = pd.concat([h, df])
            try:
                cache.update(n=len(bars), frame=I.compute(df).iloc[-len(bars):])
            except Exception as e:
                PB.note("indicators failed", e)
                cache.update(n=len(bars), frame=None)
        return cache.get("frame")

    def indicators_now(self):
        """The indicator row for the last finished candle."""
        f = self.indicator_frame()
        return None if f is None or not len(f) else f.iloc[-1].to_dict()

    def reaction_levels(self) -> dict[str, float]:
        lv = {k: float(v) for k, v in self.more_levels().items() if v}
        lv.update({k: float(v) for k, v in self.levels.items() if v})
        if getattr(self, "vwap_level", None):         # the futures VWAP in index points, set by the desk every tick
            lv["VWAP"] = float(self.vwap_level)
        lv["Pivot"] = float(self.ctx.cpr.pivot)
        lv.update({k: float(v) for k, v in (getattr(self, "extra_levels", None) or {}).items() if v})
        bars = self.builder.frame()
        if len(bars) >= 4:
            orh, orl = B._opening_range(bars)
            lv["Opening-range high"], lv["Opening-range low"] = float(orh), float(orl)
        return lv

    def _reactions(self, at: datetime) -> list[Alert]:
        """A card for every break, rejection or bounce at a key level, 09:30-15:00, against the stance too.
        You asked for these on 9 Dec 2026: untested ideas, your call."""
        t = at.astimezone(IST).time() if at.tzinfo else at.time()
        if not (REACT_FROM <= t <= REACT_UNTIL) or self.stance.stance == "DONE_FOR_DAY" and t > REACT_UNTIL:
            return []
        bars = self.builder.frame()
        mem = self.__dict__.setdefault("_react_mem", {})
        close = float(bars["close"].iloc[-1]) if len(bars) else None
        for name, (when, price) in list(mem.items()):          # re-arm a level once price has moved away from it
            if close and abs(close - price) / price * 100 >= REARM_PCT and (at - when).total_seconds() >= REACT_GAP_MIN * 60:
                mem.pop(name)
        out = []
        armed = {k: v for k, v in self.reaction_levels().items() if k not in mem}   # a level still cooling down
        for e in level_reactions(bars, armed):                                        # never hides another level's break
            for m in e.get("members", [e["level"]]):                  # the whole zone cools down
                mem[m] = (at, e["price"])
            d, side = e["direction"], ("LONG" if e["direction"] == 1 else "SHORT")
            st = self.stance.stance
            agree = ("with the stance" if (st == "LONG_BIAS" and d == 1) or (st == "SHORT_BIAS" and d == -1) else
                     "AGAINST the stance" if st in ("LONG_BIAS", "SHORT_BIAS") else f"stance {st.replace('_', ' ').lower()}")
            name = f"Level reaction: {REACT_TEXT[e['kind']]} {e['level']}"
            lines = [f"LEVEL REACTION (untested idea, your call): 5-minute candle {REACT_TEXT[e['kind']]} {e['level']} "
                     f"{e['price']:,.2f}, closed {e['entry']:,.2f}. {side}, {agree}.",
                     f"Stop {e['stop']:,.2f} · target {e['target']:,.2f} ({e['target_name']}), reward {e['rr']:.1f}x the risk.",
                     f"Underlying risk {abs(e['entry'] - e['stop']):,.2f} points."]
            if e["rr"] < 1:
                lines.append("Low reward: the next level is closer than the stop.")
            if t >= time(14, 30):
                lines.append("Late in the day: little time before 15:15.")
            sz = None
            if self.lot_size:
                sz = position_size(self.guard.policy, e["entry"], e["stop"], self.lot_size, "long" if d == 1 else "short")
                lines.append(f"Size: {sz.lots} lot(s), ₹{sz.rupee_risk:,.0f} risk." if sz.ok else f"Size: NO TRADE ({sz.reason}).")
            lines.append(option_line(self.iid, e["entry"], d))
            key = f"setup-LR-{e['kind']}-{e['level']}-{at:%H%M}"
            emitted = self._emit(key, "setup", " ".join(lines), at)
            if emitted:
                emitted[0].data = {"instrument": self.iid, "side": "long" if d == 1 else "short", "entry": float(e["entry"]),
                                   "stop": float(e["stop"]), "target": float(e["target"]),
                                   "qty": int(sz.quantity) if sz is not None and sz.ok else int(self.lot_size or 1),
                                   "setup": f"LR-{e['kind']}", "validated": False, "kind": "future", "name": name,
                                   "reaction": True, "option": option_line(self.iid, e["entry"], d),
                                   "level": e["level"], "level_price": float(e["price"])}
            out += emitted
        return out

    def _setups(self, at: datetime) -> list[Alert]:
        bars = self.builder.frame()
        ctx = B.SessionContext(self.day, bars, self.ctx.prev, self.ctx.cpr, self.ctx.pivots,
                               self.ctx.width_label, self.ctx.width_pct_rank, self.ctx.weekly_cpr, self.ctx.regime)
        out = []
        import pravin_lab as LAB
        lab = [x for x in LAB.STRATEGIES if x.id in self.validated]      # lab rules only once they passed
        hyp = [x for x in getattr(LAB, "HYPOTHESES", []) if self.iid in x.params.get("only", [self.iid])]
        for s in list(B.STRATEGIES) + lab + hyp:
            ok = s.id in self.validated
            if not ok and not self.show_unvalidated:
                continue
            if s in hyp and s.params.get("cpr_mid_only") and not h1_mid(self.ctx.width_pct_rank)[0]:
                continue                                   # H1A was rejected on its holdout; only H1B days are shown
            setup = s.find(ctx, s.params)
            if not setup or setup.signal_bar != len(bars) - 1:
                continue                                   # only alert on the bar that just confirmed
            st = self.stance.stance
            if st == "DONE_FOR_DAY" or (not s.params.get("ignore_stance") and (
                    st == "STAND_ASIDE" or (st == "LONG_BIAS" and setup.direction == -1)
                    or (st == "SHORT_BIAS" and setup.direction == 1))):
                continue                                   # the stance overrides (a hypothesis is tested as written)
            side = "LONG" if setup.direction == 1 else "SHORT"
            ref = bars["close"].iloc[-1]
            gs = (self.guard_fn(at) if self.guard_fn else self.guard).status(at)
            sz = None
            lines = [f"{s.name} confirmed. {side}: enter at the open of the next 5-minute candle "
                     f"(signal candle closed at {ref:,.2f}).",
                     f"Stop {setup.stop:,.2f} · target {setup.target:,.2f} ({s.params.get('rr', 2):g}R).",
                     f"Underlying risk {abs(ref - setup.stop):,.2f} points."]
            if s.params.get("exit") in LAB.EXIT_TEXT:                  # a trailing / hold-to-close rule
                lines[1] = f"Stop {setup.stop:,.2f}. " + LAB.EXIT_TEXT[s.params["exit"]]
            if self.lot_size:
                sz = position_size(self.guard.policy, ref, setup.stop, self.lot_size, "long" if setup.direction == 1 else "short")
                lines.append(f"Size: {sz.lots} lot(s), ₹{sz.rupee_risk:,.0f} risk." if sz.ok else f"Size: NO TRADE ({sz.reason}).")
            if not gs["can_recommend"]:
                lines.insert(0, "RISK GUARD: no new trades (" + "; ".join(gs["reasons"]) + ").")
            if s in hyp:
                lines.insert(0, "PAPER HYPOTHESIS H1B (pre-registered 8 Dec 2026; holdout +0.24R over 57 trades, not yet "
                                "beyond luck): index/futures signal, not an option buy; "
                                f"CPR width rank today {self.ctx.width_pct_rank:.0f} ({h1_band(self.ctx.width_pct_rank)}).")
            elif not ok:
                lines.insert(0, "NOT VALIDATED (information only).")
            else:
                lines.insert(0, "PAPER CANDIDATE: passed the 6-year test; now being proven on live days.")
            lines.append(option_line(self.iid, ref, setup.direction, bool(s.params.get("exit"))))
            emitted = self._emit(f"setup-{s.id}", "setup", " ".join(lines), at)
            if emitted:
                emitted[0].data = {"instrument": self.iid, "side": "long" if setup.direction == 1 else "short",
                                   "entry": float(ref), "stop": float(setup.stop), "target": float(setup.target),
                                   "qty": int(sz.quantity) if sz is not None and sz.ok else int(self.lot_size or 1),
                                   "setup": s.id, "validated": ok, "kind": "future", "name": s.name,
                                   "option": option_line(self.iid, ref, setup.direction, bool(s.params.get("exit")))}
            if emitted and self.paper is not None and gs["can_recommend"] and sz is not None and sz.ok:
                self.paper.queue(self.iid, "long" if setup.direction == 1 else "short", setup.stop, setup.target,
                                 sz.quantity, s.id, ok)
                emitted[0].text += " Paper trade queued for the next bar."
            out += emitted
        return out


# ====================================================================== runner (Kite WebSocket)
def h1_mid(rank) -> tuple[bool, str]:
    """Hypothesis H1B's condition: CPR width in the middle third (thresholds from experiment 1's discovery years)."""
    try:
        import json as _j
        th = _j.loads((B.RESULTS_DIR / "exp1_BANKNIFTY.json").read_text())["thresholds"]["cpr_width"]
        lo, hi = float(th[0]), float(th[1])
    except Exception:
        lo, hi = 100 / 3, 200 / 3
    if rank is None:
        return False, "width unknown"
    ok = lo < rank <= hi
    return ok, f"H1B condition {'met' if ok else 'not met'}: mid band {lo:.0f}-{hi:.0f}"


def h1_band(rank) -> str:
    return h1_mid(rank)[1]


def run_live(ids: list[str], show_unvalidated: bool, capital: float, notify: Callable, paper: bool = False, tg=None):
    from kiteconnect import KiteTicker

    from pravin_kite import DEFAULT_INSTRUMENTS, LocalStore, kite_client, load_env, load_token, resolve_tokens
    env = load_env()
    kite = kite_client(env)
    store = LocalStore()
    tokens = resolve_tokens(kite, {i: DEFAULT_INSTRUMENTS[i] for i in ids})
    today = datetime.now(IST).date()
    import pravin_journal as J
    policy = RiskPolicy(capital=capital)
    guard = DailyGuard(policy)
    con = J.connect()
    mode = "paper" if paper else "live"
    book = J.PaperBook(con, policy, slippage=1.0) if paper else None

    def guard_fn(now):
        return J.guard_for(con, now, policy, mode)
    lots = store.meta().get("lot_sizes", {})
    watchers = {}
    for iid, tok in tokens.items():
        daily = B._date_index(store.load(iid, "day"))
        daily = daily[daily.index < today]
        rep = B.latest_results(iid) or {"results": []}
        validated = {r["strategy"]["id"] for r in rep["results"] if r["verdict"]["status"] == "candidate_for_paper_trading"}
        import pravin_lab as LAB
        validated |= LAB.candidates(iid)
        watchers[tok] = Watcher(iid, DEFAULT_INSTRUMENTS[iid][1], daily, today, validated, guard, lots.get(iid), show_unvalidated,
                                paper=book, guard_fn=guard_fn)
        notify(f"Watching {DEFAULT_INSTRUMENTS[iid][1]}: CPR {watchers[tok].ctx.cpr.bottom:,.2f}–{watchers[tok].ctx.cpr.top:,.2f}; "
               f"validated setups: {', '.join(sorted(validated)) or 'none'}")
    from pravin_kite import resolve_proxies
    proxies = resolve_proxies(kite)
    proxy_by_token = {v["token"]: (k, v) for k, v in proxies.items()}
    proxy_open: dict[int, float] = {}
    notify("Watching proxies: " + (", ".join(f"{k} ({v['symbol']})" for k, v in proxies.items()) or "none found"))
    import pravin_market as M
    import pravin_ticks as T
    nfo = kite.instruments("NFO")
    fut_tokens = {}
    for iid, u in M.UNDERLYINGS.items():
        f = M.nearest_future(nfo, u["name"], today)
        if f:
            fut_tokens[int(f["instrument_token"])] = (iid, u["name"] + "FUT")
    recorder = T.Recorder()
    notify("Recording order flow for: " + (", ".join(n for _, n in fut_tokens.values()) or "none found"))
    kt = KiteTicker(env["KITE_API_KEY"], load_token())
    lock = threading.Lock()

    def poll_derivs():
        while datetime.now(IST).time() < time(15, 30):
            try:
                M.snapshot(kite, today)
            except Exception as e:                  # option-chain problems never stop price monitoring
                PB.note("derivatives snapshot failed", e)
            _time.sleep(180)

    threading.Thread(target=poll_derivs, daemon=True).start()

    def enrich(a, w):
        if a.kind != "setup":
            return a
        name = next((n for i, n in fut_tokens.values() if i == w.iid), None)
        of = T.bars(recorder.read(today.isoformat(), name)) if name else []
        return enrich_setup(a, w.iid, datetime.now(IST), M.load(), of)

    def poll_news():
        import pravin_news as N
        con = N.connect()
        seen = {r[0] for r in con.execute("SELECT id FROM news")}
        while datetime.now(IST).time() < time(15, 30):
            try:
                N.fetch_all(con)
                fresh = [dict(r) for r in con.execute("SELECT * FROM news") if r["id"] not in seen]
                seen |= {r["id"] for r in fresh}
                with lock:
                    for item in fresh:
                        if item["impact"] in ("high", "medium"):
                            notify(f"📰 {item['publisher']}: {item['title']}", loud=item["impact"] == "high")
                        for w in watchers.values():
                            if not item["affects"] or w.iid in item["affects"]:
                                for a in w.on_news(item["impact"], item["bias"] or "", item["title"], datetime.now(IST)):
                                    notify(a)
            except Exception as e:                  # news problems never stop price monitoring
                PB.note("news poll failed", e)
            _time.sleep(300)

    threading.Thread(target=poll_news, daemon=True).start()

    def poll_buttons():
        import pravin_notify as NT
        off = 0
        while tg is not None and datetime.now(IST).time() < time(16, 0):
            try:
                with lock:
                    off = NT.handle_callbacks(tg, con, policy, off)
            except Exception as e:                  # a Telegram hiccup never stops the watcher
                PB.note("button poll failed", e)
            _time.sleep(3)

    threading.Thread(target=poll_buttons, daemon=True).start()

    def on_ticks(ws, ticks):
        with lock:
            for t in ticks:
                pr = proxy_by_token.get(t["instrument_token"])
                if pr:
                    px = float(t["last_price"])
                    base = proxy_open.setdefault(t["instrument_token"], px)
                    chg = (px / base - 1) * 100
                    for w in watchers.values():
                        for a in w.on_proxy(pr[0], chg, pr[1]["threshold_pct"], datetime.now(IST)):
                            notify(a)
                    continue
                fut = fut_tokens.get(t["instrument_token"])
                if fut:
                    try:
                        recorder.write(fut[1], t)
                    except Exception as e:          # recording must never stop alerts
                        PB.note("tick record failed", e)
                    continue
                w = watchers.get(t["instrument_token"])
                if w:
                    for a in w.on_tick(datetime.now(IST), float(t["last_price"])):
                        notify(enrich(a, w))

    def on_connect(ws, response):
        toks = list(watchers) + list(proxy_by_token)
        ws.subscribe(toks + list(fut_tokens))
        ws.set_mode(ws.MODE_LTP, toks)
        if fut_tokens:
            ws.set_mode(ws.MODE_FULL, list(fut_tokens))          # depth + volume for order flow

    def on_close(ws, code, reason):
        print(f"WebSocket closed ({code}): {reason}")

    def on_error(ws, code, reason):
        print(f"WebSocket error ({code}): {reason}")

    kt.on_ticks, kt.on_connect, kt.on_close, kt.on_error = on_ticks, on_connect, on_close, on_error
    kt.connect(threaded=True)
    try:
        while datetime.now(IST).time() < time(15, 31):
            _time.sleep(5)
            with lock:
                for w in watchers.values():
                    for a in w.check_clock(datetime.now(IST)):
                        notify(a)
    finally:
        kt.close()
        notify("Market closed. Live watch stopped.")


LOUD_KINDS = {"setup", "stance", "feed", "paper"}


def enrich_setup(alert: "Alert", iid: str, now: datetime, derivs: dict, of_bars: list[dict]) -> "Alert":
    """Add the context a professional checks before acting: order flow, option chain, time of day.
    Context only: it never changes whether the setup triggered."""
    if alert.kind != "setup":
        return alert
    import pravin_market as M
    import pravin_session as S
    import pravin_ticks as T
    direction = 1 if (alert.data or {}).get("side") == "long" else -1
    lines = [T.confirmation(of_bars, direction)]
    lines += M.summary_lines(derivs, iid)[:2]
    ph = S.phase(now)
    lines.append(f"Time: {ph['phase']}. {ph['note']}")
    alert.text = alert.text + "\n" + "\n".join(f"• {x}" for x in lines if x)
    return alert


def route(n, alert: Alert, paper: bool, desk_url: str | None = None, sid: str | None = None) -> str:
    """Send one alert with the right loudness. Setup alerts from the desk get a button that opens the
    desk's ideas page (desk_url + sid); the old two callback buttons only for the standalone watcher."""
    import pravin_notify as NT
    if n is None:
        return "no telegram"
    if alert.kind == "setup":
        if desk_url and sid:
            buttons = NT.desk_buttons(desk_url, sid)
        elif desk_url is None and sid is None:
            aid = f"{alert.at:%Y%m%d%H%M}-{abs(hash(alert.key)) % 10**6}"
            if alert.data:
                NT.remember_alert(aid, alert.data)
            buttons = NT.setup_buttons(aid)
        else:
            buttons = None                                   # the desk without a URL: no button that does nothing
        return n.notify(NT.setup_message(alert.text, paper), loud=True, key=alert.key + f"{alert.at:%Y%m%d}",
                        buttons=buttons)
    if alert.kind == "level":
        return n.notify("📍 " + alert.text, loud=False, key=alert.key + f"{alert.at:%Y%m%d}")
    if alert.kind == "driver":                   # one card per index and kind per hour, across restarts too
        base = alert.key.rsplit("-", 1)[0] if alert.key.count("-") >= 3 else alert.key
        mv = re.search(r"of the ([+-])", alert.text)
        base += {"+": "-up", "-": "-down"}.get(mv.group(1), "") if mv else ""    # a flip in direction is news
        return n.notify(NT.driver_card(alert.text), loud=False, key=base + f"{alert.at:%Y%m%d}", html=True,
                        cooldown_min=60)
    icon = {"stance": "🧭 ", "feed": "📡 ", "paper": "📝 ", "driver": "⚖️ "}.get(alert.kind, "")
    return n.notify(icon + alert.text, loud=alert.kind in LOUD_KINDS, key=alert.key + f"{alert.at:%Y%m%d}")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ids", default="NIFTY50,BANKNIFTY")
    ap.add_argument("--capital", type=float, default=100_000)
    ap.add_argument("--show-unvalidated", action="store_true")
    ap.add_argument("--paper", action="store_true", help="paper-trade every alerted setup into journal.db")
    a = ap.parse_args(argv)
    from pravin_brief import telegram_from_env
    from pravin_kite import load_env
    tg = telegram_from_env(load_env())

    def notify(x, loud=True):
        print(datetime.now(IST).strftime("%H:%M:%S"), x.text if isinstance(x, Alert) else x)
        if tg:
            try:
                if isinstance(x, Alert):
                    route(tg, x, a.paper)
                else:
                    tg.notify(x, loud=loud, key=f"{date.today()}-{x}")
            except Exception as e:      # alerts must never crash the watcher
                print("Telegram failed:", e)
    run_live(a.ids.split(","), a.show_unvalidated, a.capital, notify, a.paper, tg)


__all__ = ["CandleBuilder", "Watcher", "Alert", "ClosedTrade"]

if __name__ == "__main__":
    main()
