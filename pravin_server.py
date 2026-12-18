"""Vriddhi live server: one always-on process on a cloud machine.

  * LIVE    connects to Zerodha's feed (KiteTicker): every tick updates prices, levels,
            stance and alerts; option chain every 3 minutes; futures ticks for order flow.
  * REPLAY  plays a full demo trading day at speed, through exactly the same engine,
            so the live desk can be seen working before Zerodha is connected.
  * Desk    private web page that updates itself every second (WebSocket), with
            "I took it / Skipped" buttons. Telegram keeps alerting when you are not looking.
  * Login   Zerodha's daily login from your phone: /kite/login -> Zerodha -> /kite/callback.
  * Jobs    the built-in scheduler runs every daily job at the exact minute (IST).

    python pravin_server.py --replay            # demo day at speed (no Zerodha needed)
    python pravin_server.py                     # live (needs .env with Kite keys)

Never places orders. Access is private: run it behind Tailscale (see deploy/README.md),
and set VRIDDHI_PASSWORD for a second lock.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import math
import re
import threading
from collections import Counter, defaultdict, deque
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

import pandas as pd
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

import pravin_backtest as B
import pravin_drivers as DR
import pravin_problems as PB
import pravin_ticks as T
from pravin_live import REACT_UNTIL, Alert, Watcher, enrich_setup
from pravin_quant import IST, DailyGuard, RiskPolicy

ROOT = Path(__file__).resolve().parent


# ==================================================================== replay source
def bar_path(o: float, h: float, lo: float, c: float, n: int = 10) -> list[float]:
    """Prices inside one candle: open -> first extreme -> second extreme -> close
    (low first on an up candle, high first on a down candle), n points."""
    pts = [o, lo, h, c] if c >= o else [o, h, lo, c]
    seg = max(1, (n - 1) // 3)
    out = []
    for a, b in zip(pts, pts[1:]):
        out += [a + (b - a) * k / seg for k in range(seg)]
    out.append(c)
    return out[:n] if len(out) >= n else out + [c] * (n - len(out))


def replay_stream(bars: dict[str, pd.DataFrame], ticks_per_bar: int = 10):
    """Yields (ts, iid, price, volume_step) in time order across instruments for one day."""
    keys = sorted(set().union(*[set(b.index) for b in bars.values()]))
    cum = defaultdict(float)
    for t0 in keys:
        paths = {}
        for iid, b in bars.items():
            if t0 in b.index:
                r = b.loc[t0]
                paths[iid] = (bar_path(r.open, r.high, r.low, r.close, ticks_per_bar), float(r.get("volume", 0) or 0))
        for k in range(ticks_per_bar):
            ts = t0 + timedelta(seconds=300 * k / ticks_per_bar)
            for iid, (path, vol) in paths.items():
                cum[iid] += vol / ticks_per_bar
                yield ts.to_pydatetime() if hasattr(ts, "to_pydatetime") else ts, iid, float(path[k]), cum[iid]
    # one tick after the last bucket so the final candle is closed
    if keys:
        end = keys[-1] + timedelta(minutes=5)
        for iid, b in bars.items():
            yield end.to_pydatetime(), iid, float(b.iloc[-1].close), cum[iid]


def fake_depth_tick(ts: datetime, price: float, volume: float, prev_price: float | None) -> dict:
    """Kite-style full tick for replay order flow: trades at the ask on upticks, the bid on downticks."""
    up = prev_price is None or price >= prev_price
    return {"exchange_timestamp": ts, "last_price": price, "volume_traded": volume,
            "depth": {"buy": [{"price": price - (0.0 if not up else 0.05)}], "sell": [{"price": price + (0.0 if up else 0.05)}]},
            "total_buy_quantity": 1000 if up else 800, "total_sell_quantity": 800 if up else 1000}


MOM_NEAR_PCT = 0.05          # a "near miss" of the CPR: within 0.05% (NIFTY ~13 pts) without touching


def momentum_events(bars: pd.DataFrame, cpr, short: str, stance: str = "") -> list[tuple[str, str, str]]:
    """Information-only moves the tested rules ignore, judged on the candle that just finished:
    a bounce that stopped just short of the CPR (CPR-REJECTION needs a touch), and the first
    5-minute close beyond the opening range. Returns [(key, headline, why)]; not trade signals."""
    if bars is None or len(bars) < 4:
        return []
    idx = bars.index.tz_convert(IST) if bars.index.tz is not None else bars.index
    t = [x.time() for x in idx]
    k = len(bars) - 1
    if not (B.FIRST_SIGNAL <= t[k] <= B.LAST_SIGNAL):
        return []
    o, h, lo, c = (bars[x].astype(float).values for x in ("open", "high", "low", "close"))
    day_open = o[0]
    lean = {"LONG_BIAS": "leaning long", "SHORT_BIAS": "leaning short", "NEUTRAL": "no bias",
            "STAND_ASIDE": "stand aside", "DONE_FOR_DAY": "done for the day"}.get(stance, "")
    tail = (f" · Desk stance: {lean}" if lean else "") + " · No tested rule covers this: watch only, any trade is your own call."
    out = []

    if day_open > cpr.top:                                         # opened above: did a dip stop just short?
        m = lo[: k + 1].min()
        j = int(lo[: k + 1].argmin())
        near = cpr.top * (1 + MOM_NEAR_PCT / 100)
        first = k - j <= 3 and all(c[i] <= o[i] for i in range(j + 1, k))      # the first green candle after the low
        if cpr.top < m <= near and first and c[k] > o[k] and c[k] > cpr.top:
            out.append(("nearmiss-up", f"ℹ️ INFORMATION ONLY: {short} bounced {m - cpr.top:,.1f} pts above the CPR top",
                        f"Low {m:,.2f} at {idx[j]:%H:%M} stopped {m - cpr.top:,.1f} pts short of the CPR top {cpr.top:,.2f} "
                        f"(the tested CPR-REJECTION needs a touch). This candle closed green at {c[k]:,.2f}, "
                        f"{c[k] - m:,.0f} pts off the low." + tail))
    elif day_open < cpr.bottom:                                    # opened below: did a rally stop just short?
        m = h[: k + 1].max()
        j = int(h[: k + 1].argmax())
        near = cpr.bottom * (1 - MOM_NEAR_PCT / 100)
        first = k - j <= 3 and all(c[i] >= o[i] for i in range(j + 1, k))      # the first red candle after the high
        if near <= m < cpr.bottom and first and c[k] < o[k] and c[k] < cpr.bottom:
            out.append(("nearmiss-down", f"ℹ️ INFORMATION ONLY: {short} turned {cpr.bottom - m:,.1f} pts below the CPR bottom",
                        f"High {m:,.2f} at {idx[j]:%H:%M} stopped {cpr.bottom - m:,.1f} pts short of the CPR bottom {cpr.bottom:,.2f} "
                        f"(the tested CPR-REJECTION needs a touch). This candle closed red at {c[k]:,.2f}, "
                        f"{m - c[k]:,.0f} pts off the high." + tail))

    orh, orl = B._opening_range(bars)
    after = [i for i in range(k) if t[i] >= B.FIRST_SIGNAL]        # earlier candles in the signal window
    if c[k] > orh and all(c[i] <= orh for i in after):
        out.append(("orbreak-up", f"ℹ️ INFORMATION ONLY: {short} broke above the opening-range high {orh:,.0f}",
                    f"5-minute close {c[k]:,.2f}, {c[k] - orh:,.0f} pts above the first-15-minute high {orh:,.2f}; "
                    f"{c[k] - lo[: k + 1].min():,.0f} pts off the day's low." + tail))
    if c[k] < orl and all(c[i] >= orl for i in after):
        out.append(("orbreak-down", f"ℹ️ INFORMATION ONLY: {short} broke below the opening-range low {orl:,.0f}",
                    f"5-minute close {c[k]:,.2f}, {orl - c[k]:,.0f} pts below the first-15-minute low {orl:,.2f}; "
                    f"{h[: k + 1].max() - c[k]:,.0f} pts off the day's high." + tail))
    return out


def _hm(ts) -> str:
    return pd.Timestamp(ts).tz_convert(IST).strftime("%H:%M") if pd.Timestamp(ts).tz is not None else pd.Timestamp(ts).strftime("%H:%M")


def why_no_trade(w, px: float | None, now: datetime, expiry_note: str = "") -> dict:
    """The NO TRADE box, explained from the desk's own numbers: where price is, what kind of day it is,
    why each tested rule is quiet, and what could still happen. Facts only; no advice the tests don't back."""
    short = {"NIFTY 50": "NIFTY", "NIFTY BANK": "BANKNIFTY"}.get(w.name, w.name)
    bars = w.builder.frame()
    ctx, c = w.ctx, w.ctx.cpr
    if px is None or len(bars) == 0:
        return {"title": short, "lines": ["Waiting for the first 5-minute candle (the rules start at 09:30)."]}
    t = now.astimezone(IST).time()
    o, h, lo, cl = (bars[x].astype(float).values for x in ("open", "high", "low", "close"))
    idx = bars.index
    day_open = o[0]
    side = "above" if day_open > c.top else "below" if day_open < c.bottom else "inside"
    lines = []

    # where price is
    if px > c.top:
        where = f"{px - c.top:,.0f} pts above the CPR top {c.top:,.0f}"
    elif px < c.bottom:
        where = f"{c.bottom - px:,.0f} pts below the CPR bottom {c.bottom:,.0f}"
    else:
        where = f"inside the CPR ({c.bottom:,.0f}–{c.top:,.0f})"
    orh = orl = None
    if len(bars) >= 3:
        orh, orl = B._opening_range(bars)
        rng = ("inside" if orl <= px <= orh else "above" if px > orh else "below") + f" the morning range ({orl:,.0f}–{orh:,.0f})"
        where += " · " + rng
    lines.append(f"Price {px:,.2f} · {where}")

    # day type
    db = w.daily_before.tail(20)
    avg = float((db["high"] - db["low"]).mean()) if len(db) else 0.0
    day_rng = float(h.max() - lo.min())
    if orh is not None and avg > 0:
        after = [k for k in range(len(bars)) if idx[k].tz_convert(IST).time() >= B.FIRST_SIGNAL] \
            if idx.tz is not None else [k for k in range(len(bars)) if idx[k].time() >= B.FIRST_SIGNAL]
        held = all(orl <= cl[k] <= orh for k in after)
        share = day_rng / avg * 100
        if held:
            kind = "Sideways: every 5-min close since 09:30 has stayed inside the first-15-minute range"
        elif share >= 80 and (px > orh or px < orl):
            kind = f"Trending {'up' if px > orh else 'down'}: price has left the morning range"
        else:
            kind = "Mixed: price has poked out of the morning range but not run"
        lines.append(f"Day type · {kind}. Range so far {day_rng:,.0f} pts vs 20-day average {avg:,.0f} ({share:,.0f}%).")

    # each rule
    rules = []
    if side != "inside":
        rules.append(f"Inside-break: off · opened {side} the CPR ({day_open:,.2f}), not inside it")
    else:
        s = B.find_inside_breakout(ctx_with(ctx, bars), B.get_strategy("CPR-INSIDE-BREAK").params)
        rules.append(f"Inside-break: fired at {_hm(idx[s.signal_bar])} (see Alerts)" if s else
                     f"Inside-break: waiting · needs a 5-min close above {c.top:,.0f} or below {c.bottom:,.0f}")
    rank = ctx.width_pct_rank
    if rank is None or rank > 30:
        rules.append(f"Narrow-CPR (2 rules): off · CPR width {ctx.width_label}"
                     + (f" (rank {rank:,.0f}; needs 20 or less)" if rank is not None else ""))
    elif side == "inside":
        rules.append("Narrow-CPR (2 rules): off · they need an open outside the CPR")
    else:
        fired = [x for x in ("CPR-NARROW-OPEN", "CPR-NARROW-WEEKLY")
                 if B.get_strategy(x).find(ctx_with(ctx, bars), B.get_strategy(x).params)]
        lvl = max(c.top, orh or c.top) if side == "above" else min(c.bottom, orl or c.bottom)
        rules.append("Narrow-CPR: fired (see Alerts)" if fired else
                     f"Narrow-CPR: waiting · needs a 5-min close {'above' if side == 'above' else 'below'} {lvl:,.0f}")
    if side == "inside":
        rules.append("CPR rejection: off · it needs an open outside the CPR")
    else:
        s = B.find_cpr_rejection(ctx_with(ctx, bars), B.get_strategy("CPR-REJECTION").params)
        if s:
            rules.append(f"CPR rejection: fired at {_hm(idx[s.signal_bar])} (see Alerts)")
        elif side == "above" and (cl < c.bottom).any():
            rules.append("CPR rejection: off · price closed below the whole CPR, so the test failed")
        elif side == "below" and (cl > c.top).any():
            rules.append("CPR rejection: off · price closed above the whole CPR, so the test failed")
        elif side == "above":
            j = int(lo.argmin())
            gap = lo[j] - c.top
            rules.append(f"CPR rejection: closest call · low {lo[j]:,.2f} at {_hm(idx[j])}, {gap:,.1f} pts short of the touch"
                         if gap > 0 else f"CPR rejection: waiting · touched; needs a 5-min close back above {c.top:,.0f}")
        else:
            j = int(h.argmax())
            gap = c.bottom - h[j]
            rules.append(f"CPR rejection: closest call · high {h[j]:,.2f} at {_hm(idx[j])}, {gap:,.1f} pts short of the touch"
                         if gap > 0 else f"CPR rejection: waiting · touched; needs a 5-min close back below {c.bottom:,.0f}")
    st = getattr(w.stance, "stance", "")
    if st in ("STAND_ASIDE", "DONE_FOR_DAY"):
        rules.append("Stance: " + ("stand aside" if st == "STAND_ASIDE" else "done for the day")
                     + " · no rule can alert until that changes")

    # now
    if t < B.FIRST_SIGNAL:
        now_line = "Now · first 15 minutes: the rules start at 09:30."
    elif t > B.LAST_SIGNAL:
        now_line = "Now · after 14:30: no new entries. Manage or exit anything open by 15:15."
    else:
        waits = [r.split(" · ", 1)[1] for r in rules if ": waiting · " in r]
        if any(r.startswith("CPR rejection: closest call") for r in rules):
            waits.append(f"a dip that touches {c.top:,.0f} and closes back above it (long)" if side == "above"
                         else f"a rally that touches {c.bottom:,.0f} and closes back below it (short)")
        now_line = ("Now · watching for: " + "; or ".join(waits) + ".") if waits else \
            "Now · no tested rule can fire again today. Amber alerts still flag near-misses and range breaks."
    tested = "Tested for today · nothing intraday has passed the tests"
    if expiry_note:
        tested += f". {expiry_note}"
    day_word = ""
    if len(lines) > 1 and lines[1].startswith("Day type · "):
        day_word = lines[1][len("Day type · "):].split(":")[0].lower() + " day"
    rel = ("above CPR" if px > c.top else "below CPR" if px < c.bottom else "inside CPR")
    gap_cpr = px - c.top if px > c.top else c.bottom - px if px < c.bottom else 0
    head = f"{px:,.0f} · " + (f"{gap_cpr:,.0f} {rel}" if gap_cpr else rel)
    if orh is not None:
        head += " · " + ("inside" if orl <= px <= orh else "above" if px > orh else "below") + " morning range"
    if day_word:
        head += " · " + day_word
    brief = [_brief(r) for r in rules if not (r.startswith("Stance") and t > B.LAST_SIGNAL)]
    watch = now_line.split("watching for: ", 1)[1].rstrip(".") if "watching for: " in now_line else ""
    return {"title": short, "lines": lines, "rules": rules, "now": now_line, "tested": tested + ".",
            "head": head, "brief": "Rules: " + " · ".join(brief), "watch": watch}


_BRIEF = [
    (r"^Inside-break: off · opened (\w+)", r"inside-break off (opened \1)"),
    (r"^Inside-break: fired at (\d\d:\d\d)", r"inside-break fired \1"),
    (r"^Inside-break: waiting", "inside-break waiting"),
    (r"^Narrow-CPR \(2 rules\): off · CPR width (\w+)", r"narrow-CPR off (width \1)"),
    (r"^Narrow-CPR \(2 rules\): off · they need", "narrow-CPR off (opened inside)"),
    (r"^Narrow-CPR: fired", "narrow-CPR fired"),
    (r"^Narrow-CPR: waiting", "narrow-CPR waiting"),
    (r"^CPR rejection: off · it needs", "rejection off (opened inside)"),
    (r"^CPR rejection: fired at (\d\d:\d\d)", r"rejection fired \1"),
    (r"^CPR rejection: off · price closed", "rejection off (CPR broken)"),
    (r"^CPR rejection: closest call · (?:low|high) [\d,.]+ at (\d\d:\d\d), ([\d,.]+) pts", r"rejection missed by \2 pts (\1)"),
    (r"^CPR rejection: waiting", "rejection touched, waiting"),
    (r"^Stance: (.*?) · ", r"stance: \1"),
]


BULL_BUILD = {"long build-up": 1, "short covering": 1, "short build-up": -1, "long unwinding": -1}


def big_money_line(derivs: dict, iid: str, d: int) -> tuple[str, dict]:
    """Where the large players lean, in one card line: futures build-up, PCR, fresh writing, FII positioning.
    Each item is marked with you (✓) or against you (✗). Context only."""
    i = (derivs.get("indices") or {}).get(iid) or {}
    parts, info, score = [], {}, 0

    def mark(sign, text):
        nonlocal score
        if sign:
            score += 1 if sign == d else -1
        parts.append(("✓ " if sign == d else "✗ " if sign else "") + text)
    fv = i.get("futures") or {}
    if fv.get("available") and fv.get("buildup") in BULL_BUILD:
        info["futures"] = fv["buildup"]
        mark(BULL_BUILD[fv["buildup"]], f"futures {fv['buildup']}")
    ch = i.get("chain") or {}
    if ch.get("available") and ch.get("pcr") is not None:
        p = float(ch["pcr"])
        info["pcr"] = p
        mark(1 if p >= 1.2 else -1 if p <= 0.8 else 0, f"PCR {p:.2f}")
        fc, fp = ch.get("fresh_call_writing"), ch.get("fresh_put_writing")
        if fc or fp:
            info["fresh_calls"], info["fresh_puts"] = fc, fp
            parts.append("fresh writing " + " · ".join(x for x in (f"calls {fc:,.0f}" if fc else "", f"puts {fp:,.0f}" if fp else "") if x))
    f = derivs.get("fii") or {}
    if f.get("available") and f.get("fut_long_pct") is not None:
        lp = float(f["fut_long_pct"])
        info["fii_long_pct"] = lp
        mark(1 if lp >= 60 else -1 if lp <= 40 else 0, f"FII futures {lp:.0f}% long")
    if not parts:
        return "", {}
    info["score"] = score
    lean = "with you" if score > 0 else "against you" if score < 0 else "mixed"
    return f"Big money ({lean}): " + " · ".join(parts), info


def _brief(rule: str) -> str:
    for pat, rep in _BRIEF:
        m = re.match(pat, rule)
        if m:
            return m.expand(rep)
    return rule


def stance_weakening(w) -> str:
    """'' or why a LONG (SHORT) bias is weakening: the last finished 5-minute candle closed below (above)
    the opening range. The CPR stance itself is unchanged (it is what was tested); this only warns."""
    st = getattr(w.stance, "stance", "")
    if st not in ("LONG_BIAS", "SHORT_BIAS"):
        return ""
    try:
        bars = w.builder.frame()
    except Exception:
        return ""
    if len(bars) < 4:
        return ""
    idx = bars.index.tz_convert(IST) if bars.index.tz is not None else bars.index
    if idx[-1].time() < B.FIRST_SIGNAL:
        return ""
    orh, orl = B._opening_range(bars)
    c = float(bars["close"].iloc[-1])
    if st == "LONG_BIAS" and c < orl:
        hi = float(bars["high"].max())
        return (f"Weakening: the {idx[-1]:%H:%M} candle closed at {c:,.2f}, below the opening-range low {orl:,.2f}, "
                f"{hi - c:,.0f} pts off the day's high. Long ideas are riskier until it closes back above {orl:,.0f}.")
    if st == "SHORT_BIAS" and c > orh:
        lo = float(bars["low"].min())
        return (f"Weakening: the {idx[-1]:%H:%M} candle closed at {c:,.2f}, above the opening-range high {orh:,.2f}, "
                f"{c - lo:,.0f} pts off the day's low. Short ideas are riskier until it closes back below {orh:,.0f}.")
    return ""


def next_levels(w, px: float | None, n: int = 3) -> list[dict]:
    """The nearest levels beyond the classic ladder (S3 / R3, Camarilla, weekly / monthly CPR and highs / lows,
    virgin CPRs, round numbers): n above and n below price, so a trending market always shows its next support
    and resistance. (16 Dec: NIFTY fell through S2 and the panel showed nothing below it.)"""
    if px is None:
        return []
    try:
        more = dict(w.more_levels())
    except Exception:
        return []
    classic = [float(v) for v in w.levels.values() if v]
    near = px * 0.0002
    pts = [(float(v), k) for k, v in more.items() if v and k not in w.levels
           and all(abs(float(v) - c) > near for c in classic)]
    above = sorted(p for p in pts if p[0] > px)[:n]
    below = sorted((p for p in pts if p[0] < px), reverse=True)[:n]
    return [{"name": k, "price": v, "dist": v - px} for v, k in above + below]


def market_now(w) -> str:
    """One plain line: what the index has actually done since the open, whatever the stance says."""
    try:
        bars = w.builder.frame()
    except Exception:
        return ""
    if len(bars) < 2:
        return ""
    o, c = float(bars["open"].iloc[0]), float(bars["close"].iloc[-1])
    pts, pct = c - o, (c / o - 1) * 100
    word = "Rising since the open" if pct >= 0.1 else "Falling since the open" if pct <= -0.1 else "Flat since the open"
    parts = [f"{word}: {pts:+,.0f} pts ({pct:+.2f}%)"]
    v = getattr(w, "vwap_level", None)
    if v:
        parts.append(f"{'above' if c > v else 'below'} VWAP {v:,.0f}")
    row = w.indicators_now()
    e = (row or {}).get("ema21")
    if e is not None and e == e:
        parts.append(f"{'above' if c > e else 'below'} EMA 21")
    return " · ".join(parts)


def ctx_with(ctx, bars):
    return B.SessionContext(ctx.day, bars, ctx.prev, ctx.cpr, ctx.pivots, ctx.width_label, ctx.width_pct_rank,
                            ctx.weekly_cpr, ctx.regime)


# ==================================================================== engine
@dataclass
class AlertRec:
    id: str
    kind: str
    text: str
    at: str
    iid: str
    data: dict | None = None
    status: str | None = None          # setup alerts: open -> took / skipped


@dataclass
class Engine:
    watchers: dict[str, Watcher]
    mode: str                                         # "live" | "replay"
    con: object = None                                # journal connection
    policy: RiskPolicy = field(default_factory=lambda: RiskPolicy(capital=100_000))
    tg: object = None                                 # Notifier, or None
    paper: bool = True
    futures: dict[str, str] = field(default_factory=dict)      # futures name -> index iid
    derivs_fn: object = None                          # () -> derivs state dict
    recorder: object = None                           # live: pravin_ticks.Recorder
    drivers: DR.Drivers = field(default_factory=DR.Drivers)
    fut_last: dict = field(default_factory=dict)      # index iid -> latest futures price
    fut_vwap: dict = field(default_factory=dict)      # index iid -> futures VWAP today (exchange average price)
    vix: float | None = None
    _drv_checked: dict = field(default_factory=dict)
    speed: float = 1.0
    paused: bool = False
    clock: datetime | None = None
    last_real_tick: datetime | None = None
    alerts: deque = field(default_factory=lambda: deque(maxlen=200))
    of_rows: dict = field(default_factory=lambda: defaultdict(list))
    prices: dict = field(default_factory=dict)
    version: int = 0
    lock: object = field(default_factory=threading.RLock)
    catching_up: bool = False
    review_day: date | None = None                    # "review": a closed session shown from stored candles
    open_sugg: dict = field(default_factory=dict)     # live suggestions still being followed: id -> plan
    riding: dict = field(default_factory=dict)        # taken trades past their 1st target, ridden on the EMA 21 trail
    kite: object = None                               # live only: for option quotes
    kite_key: str | None = None                       # the public API key: lets "Buy in Kite" pre-fill an order
    _nfo: dict = field(default_factory=dict)          # {"day": date, "rows": [...]}: NFO instruments, once a day
    caught_up: dict = field(default_factory=dict)      # iid -> number of earlier candles replayed

    def price(self, iid: str, ts: datetime, px: float) -> list[AlertRec]:
        if getattr(self, "feed_stopped", False):             # a stopped (old) feed never makes cards
            return []
        with self.lock:
            wall = datetime.now(IST)
            if self.mode == "live" and not self.catching_up and time(9, 15) <= wall.time() <= time(15, 30):
                gaps = self.__dict__.setdefault("feed_gaps", [])          # for the end-of-day desk check
                if self.last_real_tick is None:
                    self.__dict__.setdefault("first_tick", wall)
                elif (wall - self.last_real_tick).total_seconds() >= 90:
                    gaps.append((self.last_real_tick, (wall - self.last_real_tick).total_seconds()))
            self.clock, self.last_real_tick = ts, wall
            w = self.watchers.get(iid)
            if w is None:
                return []
            p = self.prices.setdefault(iid, {"open": None})
            if p["open"] is None and ts.astimezone(IST).time() >= time(9, 15):
                p["open"] = px
            p.update(price=px, ts=ts.isoformat())
            self._follow(iid, ts, px)
            self._closing(ts)
            out = [self._alert(w, a) for a in w.on_tick(ts, px)]
            last = self._drv_checked.get(iid)
            if not self.catching_up and (last is None or (ts - last).total_seconds() >= 30):
                self._drv_checked[iid] = ts
                v = self._drv_view(iid)
                for k, text in self.drivers.alerts(iid, w.name, v, ts):
                    out.append(self._alert(w, Alert(f"driver-{iid}-{k}-{ts:%H%M}", "driver", text, ts)))
            if self.mode == "live" and not self.catching_up:
                self._approach(w, iid, ts, px)
                self._momentum(w, iid, ts)
            self.version += 1
            return out

    ACT_FOR_MIN = 20                                   # a TRADE NOW card stays up this long, unless answered

    def _action(self, now: datetime, inst: list[dict]) -> dict:
        """One answer to "what do I do right now?" for the top of the desk."""
        info = None
        for r in self.alerts:                           # newest first
            if r.kind == "notice":
                age = (now - datetime.fromisoformat(r.at)).total_seconds()
                card = {"type": "notice", "id": r.id, "style": r.data["style"], "headline": r.data["headline"],
                        "lines": [r.data["why"]], "at": r.at}
                if r.data["style"] == "info":           # information only: shown when nothing more important is up
                    if info is None and 0 <= age <= self.INFO_FOR_S:
                        info = card
                    continue
                if 0 <= age <= self.NOTICE_FOR_S:
                    return card
                continue
            if r.kind != "setup" or r.status != "open" or not (r.data or {}).get("headline"):
                continue
            age = (now - datetime.fromisoformat(r.at)).total_seconds()
            if 0 <= age <= self.ACT_FOR_MIN * 60:
                o = r.data["option_plan"]
                return {"type": "trade", "id": r.id, "demo": self.mode != "live", "headline": r.data["headline"],
                        "side": r.data.get("side"),
                        "unproven": not r.data.get("validated"), "reaction": bool(r.data.get("reaction")),
                        "context": [x[2:] for x in r.text.splitlines() if x.startswith(("• Indicators", "• Big money"))],
                        "verdict": r.data.get("verdict"),
                        "setup": r.data.get("name") or r.data.get("setup"), "at": r.at, "age_s": age,
                        "index": {"side": r.data["side"], "entry": r.data["entry"], "stop": r.data["stop"],
                                  "target": r.data["target"], "instrument": r.data["instrument"]},
                        "option": o, "text": r.text}
        if info is not None:
            return info
        if self.mode in ("review", "idle"):
            return {"type": "closed", "headline": "Market closed",
                    "lines": ["The desk goes live at 09:10 on the next trading day, after your Zerodha login."]}
        lines = []
        for i in inst:
            st = {"LONG_BIAS": "leaning long", "SHORT_BIAS": "leaning short", "NEUTRAL": "no bias",
                  "STAND_ASIDE": "stand aside", "DONE_FOR_DAY": "done for the day"}.get(i["stance"], i["stance"])
            lines.append(f"{i['name']}: {st}" + (f" · price {i['vs_cpr']} the CPR" if i.get("vs_cpr") else ""))
        lines.append("A trade appears here (with sound) when a setup triggers: 🟢 TRADE NOW if it passed the tests, "
                     "🟡 UNPROVEN if not (none has passed yet, so treat it as paper).")
        import pravin_events as EV
        lines += ["📅 " + EV.line(ev) for ev in (getattr(self, "events", None) or [])]
        why = self._paused(now) if self.mode == "live" else None
        detail = self._why_blocks(now)
        if detail:                                    # the blocks replace the one-line stance summary
            lines = [x for x in lines if x.startswith("📅")]
        if why:
            return {"type": "none", "headline": "⏸ PAUSED · no new trades", "lines": [why] + lines, "why": detail}
        return {"type": "none", "headline": "NO NEW CARD RIGHT NOW · here's what the desk is watching" if detail
                else "NO NEW CARD RIGHT NOW · wait",
                "lines": lines, "why": detail, "now_short": self._now_short(now) if detail else ""}

    def _now_short(self, now: datetime) -> str:
        t = now.astimezone(IST).time()
        if t < B.FIRST_SIGNAL:
            s = "first 15 minutes; the rules start at 09:30"
        elif t > B.LAST_SIGNAL:
            s = "after 14:30, no new entries; flat by 15:15"
        else:
            s = "tested rules active until 14:30; level-reaction cards until 15:00"
        note = self._expiry_note(now.astimezone(IST).date())
        m = re.search(r"next: (.+?)\)", note)
        if m:
            s += f". Next tested idea: expiry straddle, {m.group(1)} (paper)"
        elif note:
            s += ". Expiry today: the paper straddle (09:20 entry) is the only tested idea"
        return "Now: " + s + "."

    def _expiry_note(self, today: date) -> str:
        """'Expiry straddle (paper) runs today' or the next expiry day, cached per day."""
        cache = self.__dict__.setdefault("_exp_note", {})
        if today not in cache:
            try:
                import pravin_straddle as SD
                from pravin_schedule import trading_calendar
                cal = trading_calendar()
                nxt = next(today + timedelta(days=k) for k in range(0, 15) if SD.is_expiry(cal, today + timedelta(days=k)))
                cache[today] = ("NIFTY expiry today: the paper expiry straddle (09:20 entry) is the only tested idea"
                                if nxt == today else f"The paper expiry straddle runs on expiry days only (next: {nxt:%a %d %b})")
            except Exception:
                cache[today] = ""
        return cache[today]

    def _why_blocks(self, now: datetime) -> list[dict]:
        if self.mode != "live":
            return []
        out = []
        for iid, w in self.watchers.items():
            try:
                px = (self.prices.get(iid) or {}).get("price")
                note = self._expiry_note(now.astimezone(IST).date()) if iid == "NIFTY50" else ""
                b = why_no_trade(w, px, now, note)
                b.update(self._watching(w, iid, px, now))
                out.append(b)
            except Exception as e:                                    # an explanation must never break the desk
                print("why_no_trade failed:", e)
        return out

    def _watching(self, w: Watcher, iid: str, px: float | None, now: datetime) -> dict:
        """What actually makes the next card on this index (15 Dec: 'both are below CPR, why no trade?').
        A card comes from an event (a candle breaking, rejecting or bouncing at a level), not from where price
        sits; and while an idea is running, the next one waits (one idea per index)."""
        out = {"market_now": market_now(w)}
        day = now.astimezone(IST).date()
        run = None
        for r in self.alerts:
            if r.kind == "setup" and r.iid == iid and r.data and r.data.get("side") and r.id in self.open_sugg:
                try:
                    at = datetime.fromisoformat(r.at)
                except (TypeError, ValueError):
                    continue
                sg = self.open_sugg[r.id]
                if at.astimezone(IST).date() == day and not sg.get("challenged") and not sg.get("trail_done"):
                    run = (at, r)
                    break                                  # newest first
        ema = self._ema_now(iid)
        if run is not None:
            at, r = run
            d = r.data
            word = "CE" if d["side"] == "long" else "PE"
            out["running"] = (f"{word} idea from {at.astimezone(IST):%H:%M} ({d.get('name') or d.get('setup')}) is still running: "
                              f"stop {d['stop']:,.0f}, trail exit on a 5-min close {'below' if word == 'CE' else 'above'} EMA 21"
                              + (f" ({ema:,.0f})" if ema else "") + ". The next card on this index waits for it.")
            return out
        if px is None or now.astimezone(IST).time() > REACT_UNTIL:
            return out
        mem = getattr(w, "_react_mem", {})
        lv = {k: v for k, v in w.reaction_levels().items() if k not in mem and v}
        below = max(((v, k) for k, v in lv.items() if v < px), default=None)
        above = min(((v, k) for k, v in lv.items() if v > px), default=None)
        parts = []
        if below:
            parts.append(f"a 5-min close below {below[1]} {below[0]:,.0f} (PE)")
        if above:
            parts.append(f"a close above {above[1]} {above[0]:,.0f} (CE)")
        if parts:
            out["next"] = "Next card: " + " or ".join(parts) + ", or a bounce or rejection at one of them."
        return out

    NOTICE_FOR_S = 180                                 # a "don't take it" / "exit now" card stays up this long
    INFO_FOR_S = 120                                   # an "information only" card stays up this long
    NEAR_PCT, AWAY_PCT = 0.03, 0.15                    # "near" a level: within 0.03% (NIFTY ~8 pts); re-armed beyond 0.15%
    INFO_COOLDOWN_MIN, INFO_MAX_PER_DAY = 30, 8        # per level / per index
    INFO_FROM, INFO_UNTIL = time(9, 30), time(15, 0)

    def _momentum(self, w: Watcher, iid: str, ts: datetime) -> None:
        """INFORMATION ONLY, once per finished 5-minute candle: a CPR near-miss bounce, or an opening-range break."""
        n = len(getattr(w.builder, "done", []) or [])
        seen = self.__dict__.setdefault("_mom_bars", {})
        if n == 0 or seen.get(iid) == n:
            return
        seen[iid] = n
        cpr = getattr(getattr(w, "ctx", None), "cpr", None)
        if cpr is None:
            return
        short = {"NIFTY50": "NIFTY", "BANKNIFTY": "BANKNIFTY"}.get(iid, w.name)
        fired = self.__dict__.setdefault("_mom_fired", set())
        stance = getattr(getattr(w, "stance", None), "stance", "")
        for key, headline, why in momentum_events(w.builder.frame(), cpr, short, stance):
            k = (iid, ts.astimezone(IST).date(), key)
            if k in fired:
                continue
            fired.add(k)
            self._notice(None, ts, "info", headline, why, nid=f"mom-{iid}-{key}-{ts:%Y%m%d%H%M}", loud=False,
                         tg_key=f"mom-{iid}-{key}-{ts.astimezone(IST):%Y%m%d}")

    def _approach(self, w: Watcher, iid: str, ts: datetime, px: float) -> None:
        """INFORMATION ONLY: price is about to test a key level (CPR, PDH/PDL, R1/S1, OI walls). Not a trade."""
        t = ts.astimezone(IST)
        if not (self.INFO_FROM <= t.time() < self.INFO_UNTIL) or px <= 0:
            return
        levels = {k: float(v) for k, v in w.levels.items() if v}
        levels.update(getattr(self, "_walls", {}).get(iid, {}))
        armed = self.__dict__.setdefault("_near", {}).setdefault(iid, {})
        count = self.__dict__.setdefault("_info_n", {})
        for name, lvl in levels.items():
            gap = abs(px - lvl) / px * 100
            st = armed.setdefault(name, {"armed": True, "last": None})
            if gap >= self.AWAY_PCT:
                st["armed"] = True
                continue
            if gap > self.NEAR_PCT or not st["armed"]:
                continue
            if st["last"] is not None and (t - st["last"]).total_seconds() < self.INFO_COOLDOWN_MIN * 60:
                continue
            key = (iid, t.date())
            if count.get(key, 0) >= self.INFO_MAX_PER_DAY:
                return
            st["armed"], st["last"] = False, t
            count[key] = count.get(key, 0) + 1
            above = px > lvl
            beyond = sorted((v for v in levels.values() if (v < lvl if above else v > lvl)), reverse=above)
            nxt = next((f"{n} {v:,.0f}" for v in beyond[:1] for n, vv in levels.items() if vv == v), None)
            if name.startswith("CPR"):
                then = (f"A break {'below' if above else 'above'} the CPR would turn the stance "
                        f"{'toward short (puts)' if above else 'toward long (calls)'}.")
            elif "wall" in name:
                then = "Option writers usually defend this strike; a clean break often runs to the next level."
            else:
                then = "A clean break could set up a trade."
            short = {"NIFTY50": "NIFTY", "BANKNIFTY": "BANKNIFTY"}.get(iid, w.name)
            why = (f"Price {px:,.2f}, {abs(px - lvl):,.0f} pts {'above' if above else 'below'} the {name} {lvl:,.0f}"
                   + (f" · next {'below' if above else 'above'}: {nxt}" if nxt else "") + f" · {then} · No trade yet.")
            self._notice(None, ts, "info", f"ℹ️ INFORMATION ONLY: {short} near {name} {lvl:,.0f}", why,
                         nid=f"info-{iid}-{name}-{t:%H%M%S}", loud=False,
                         tg_key=f"info-{iid}-{name}-{t:%Y%m%d}", cooldown_min=self.INFO_COOLDOWN_MIN)
            return
    REVERSAL_SHARE = 0.5                               # an untaken idea is called off once price goes this far toward its stop

    def _follow(self, iid: str, ts: datetime, px: float) -> None:
        """Track every live suggestion: tell you when to skip it (it reversed before you got in) and,
        once you took it, when to get out (stop, target or 15:15). Also records each outcome."""
        if not self.open_sugg and not self.riding:
            return
        import pravin_trades as TR
        if not self.catching_up:
            self._trail(iid, ts, px)
        for sid, sg in list(self.open_sugg.items()):
            if sg.get("instrument") != iid:
                continue
            rec = next((r for r in self.alerts if r.id == sid), None)
            took = rec is not None and rec.status == "took"
            try:
                age = (ts - datetime.fromisoformat(rec.at)).total_seconds() if rec else 1e9
            except (TypeError, ValueError):
                age = 1e9
            waiting = rec is not None and rec.status == "open" and age <= self.ACT_FOR_MIN * 60
            res = TR.track(sg, ts, px)
            if self.catching_up:                       # replaying the morning: record what happened, no alarms
                if res:
                    try:
                        TR.set_outcome(self.con, sid, res[0], res[1], ts)
                    except Exception as e:
                        PB.note("outcome not saved", e)
                    self.open_sugg.pop(sid, None)
                continue
            if res is None and waiting and not sg.get("warned"):
                d = 1 if sg["side"] == "long" else -1
                risk = abs(sg["entry"] - sg["stop"]) or 1e-9
                if (sg["entry"] - px) * d >= self.REVERSAL_SHARE * risk:
                    sg["warned"] = True                # still markable: you may already be in it
                    self._notice(rec, ts, "cancel", "❌ DON'T TAKE IT",
                                 f"{self._name(iid)} reversed to {px:,.0f}, more than halfway to the stop "
                                 f"{sg['stop']:,.0f}. The setup failed: skip it. If you already took it, "
                                 f"keep your stop; don't move it.")
            if res:
                kind = res[0]
                maybe = rec is not None and rec.status == "open" and not waiting   # unanswered on the desk (maybe taken on Telegram)
                if (took or maybe) and not sg.get("trail_done"):   # already out on the trail: no more alarms
                    ema = self._ema_now(iid)
                    msg = {"stop": ("exit", "🛑 STOP HIT: EXIT NOW", "the index reached the stop. Sell the option now."),
                           "target": ("profit", "🎯 1st TARGET HIT: BOOK OR RIDE",
                                      "the index reached the 1st target. Book the profit now, or ride the trend: exit when a "
                                      "5-minute candle closes back " + ("below" if sg["side"] == "long" else "above")
                                      + " EMA 21" + (f" (now {ema:,.0f})" if ema else "") + ". The desk will tell you."),
                           "time": ("exit", "⏰ 15:15: EXIT NOW", "time is up for the day. Sell the option now.")}[kind]
                    self._notice(rec, ts, msg[0], msg[1] if took else "IF YOU TOOK IT: " + msg[1],
                                 f"{self._name(iid)} at {px:,.0f}: {msg[2]}")
                    if kind == "target":
                        self.riding[sid] = {**sg, "took": took}
                elif waiting:                          # not answered yet: say both what to skip and what to do if in
                    if kind == "stop":
                        self._notice(rec, ts, "cancel", "❌ DON'T TAKE IT",
                                     f"{self._name(iid)} hit the stop {sg['stop']:,.0f}. If you didn't take it, skip it. "
                                     f"If you did: sell the option now.")
                    elif kind == "target":
                        self._notice(rec, ts, "cancel", "⌛ TOO LATE: DON'T CHASE",
                                     f"{self._name(iid)} already reached the target {sg['target']:,.0f}. If you didn't "
                                     f"take it, don't chase it. If you did: sell now and book the profit.")
                try:
                    TR.set_outcome(self.con, sid, res[0], res[1], ts)
                except Exception as e:
                    PB.note("outcome not saved", e)
                self.open_sugg.pop(sid, None)

    def _ema_now(self, iid: str) -> float | None:
        w = self.watchers.get(iid)
        row = w.indicators_now() if w is not None else None
        v = (row or {}).get("ema21")
        return float(v) if v is not None and v == v else None

    def _trail(self, iid: str, ts: datetime, px: float) -> None:
        """The EMA 21 trail (12-year test, 14 Dec: lost half as much as exiting at the next level).
        A taken trade gets one 'TRAIL EXIT' when a finished 5-minute candle closes back across EMA 21;
        a ridden trade (past its 1st target) also gets the 15:15 exit."""
        w = self.watchers.get(iid)
        if w is None:
            return
        bars = w.builder.frame()
        row = w.indicators_now()
        live = [(sid, sg, "running") for sid, sg in self.open_sugg.items() if sg.get("instrument") == iid] + \
               [(sid, sg, "riding") for sid, sg in self.riding.items() if sg.get("instrument") == iid]
        for sid, sg, how in live:
            rec = next((r for r in self.alerts if r.id == sid), None)
            took = (rec is not None and rec.status == "took") or (how == "riding" and sg.get("took"))
            if how == "running" and not took:
                continue                               # only trades you are in get trail exits
            if how == "riding" and ts.astimezone(IST).time() >= time(15, 15):
                self._notice(rec, ts, "exit", "⏰ 15:15: EXIT NOW" if took else "IF YOU TOOK IT: ⏰ 15:15: EXIT NOW",
                             f"{self._name(iid)} at {px:,.0f}: time is up for the day. Sell the option now.")
                self.riding.pop(sid, None)
                continue
            if sg.get("trail_done") or row is None or not len(bars) or rec is None:
                continue
            try:
                after = bars.index[-1] > datetime.fromisoformat(rec.at)
            except (TypeError, ValueError):
                after = False
            close, ema = row.get("close"), row.get("ema21")
            if not after or close is None or ema is None or ema != ema:
                continue
            d = 1 if sg["side"] == "long" else -1
            if (float(close) - float(ema)) * d < 0:
                sg["trail_done"] = True
                self._notice(rec, ts, "exit", "🔁 TRAIL EXIT: SELL NOW" if took else "IF YOU TOOK IT: 🔁 TRAIL EXIT: SELL NOW",
                             f"{self._name(iid)}: the 5-minute candle closed back {'below' if d == 1 else 'above'} EMA 21 "
                             f"({float(ema):,.0f}). The trend broke: sell the option now.")
                self.riding.pop(sid, None)

    NEWS_PAUSE_MIN = 15                                 # no new trade ideas this long after big news
    NEWS_ALERT_GAP_S = 600                              # at most one loud news alarm per 10 minutes
    NEWS_FRESH_MIN = 30                                 # older headlines are history, not news

    def _paused(self, at: datetime) -> str | None:
        """Why new trade ideas are held back right now (big news, or a scheduled event window), or None."""
        np_ = getattr(self, "_news_pause", None)
        if np_ and at < np_[0]:
            return f"big news at {np_[2].astimezone(IST):%H:%M} ({np_[1][:90]}); paused until {np_[0].astimezone(IST):%H:%M}"
        import pravin_events as EV
        ev = EV.pause_at(at.astimezone(IST), getattr(self, "events", None) or [])
        if ev:
            return f"{ev['name']} at {ev['time']:%H:%M}; no new trades {ev['pause'][0]:%H:%M}-{ev['pause'][1]:%H:%M}"
        return None

    def on_news(self, items: list[dict], now: datetime) -> int:
        """New high-impact headlines: one loud alarm (desk + Telegram), and a pause on new trade ideas."""
        with self.lock:
            seen = self.__dict__.setdefault("_news_seen", set())
            fresh = []
            for it in items:
                if it.get("id") in seen:
                    continue
                seen.add(it.get("id"))
                if it.get("impact") != "high":
                    continue
                try:
                    at = datetime.fromisoformat(it.get("published_utc") or it.get("ingested_utc") or "")
                except ValueError:
                    at = now
                at = at if at.tzinfo else at.replace(tzinfo=timezone.utc)
                if (now - at).total_seconds() <= self.NEWS_FRESH_MIN * 60:
                    fresh.append((it, at))
            if not fresh:
                return 0
            fresh.sort(key=lambda x: -(x[0].get("score") or 0))
            top, at = fresh[0]
            until = now + timedelta(minutes=self.NEWS_PAUSE_MIN)
            self._news_pause = (until, top["title"], now)
            last = getattr(self, "_news_alerted", None)
            if last is not None and (now - last).total_seconds() < self.NEWS_ALERT_GAP_S:
                for it, _ in fresh:                     # within 10 minutes of the last alarm: listed quietly
                    self.alerts.appendleft(AlertRec(f"news-{it['id']}", "news", f"📰 {it['title']} ({it.get('publisher', '')})",
                                                    now.isoformat(), "", None, None))
                self.version += 1
                return len(fresh)
            self._news_alerted = now
            more = f" (+{len(fresh) - 1} more)" if len(fresh) > 1 else ""
            lean = {"adverse": "usually bad for the market", "supportive": "usually good for the market"}.get(
                top.get("bias"), "direction unclear")
            why = (f"{top.get('publisher', '')} · {at.astimezone(IST):%H:%M} · {top.get('reasons', '')} ({lean}){more}. "
                   f"New trade ideas paused until {until.astimezone(IST):%H:%M}. If you hold a trade, keep your stop.")
            self._notice(None, now, "news", f"📰 BIG NEWS: {top['title'][:150]}", why, nid=f"news-{top['id']}")
            return len(fresh)

    def external_notice(self, style: str, headline: str, why: str) -> None:
        """A card + siren + Telegram from another part of Vriddhi (the paper expiry straddle)."""
        with self.lock:
            now = datetime.now(IST)
            self._notice(None, now, style, headline, why, nid=f"x-{style}-{now:%H%M%S%f}")

    CLOSING_AT = time(15, 10)

    def _closing(self, ts: datetime) -> None:
        """At 15:10 on a live day: a five-minute warning before the 15:15 exit (Telegram only if there was a trade idea)."""
        t = ts.astimezone(IST)
        if self.mode != "live" or self.catching_up or t.time() < self.CLOSING_AT or t.time() >= time(15, 30):
            return
        if getattr(self, "_closing_day", None) == t.date():
            return
        self._closing_day = t.date()
        today = t.date().isoformat()
        had_idea = any(r.kind == "setup" and r.at.startswith(today) for r in self.alerts)
        self._notice(None, ts, "exit", "⏰ MARKET CLOSING: EXIT BY 15:15",
                     "5 minutes left. Close any open intraday option positions now.", telegram=had_idea)

    def _name(self, iid: str) -> str:
        return {"NIFTY50": "NIFTY", "BANKNIFTY": "BANKNIFTY"}.get(iid, iid)

    def _notice(self, rec: AlertRec | None, ts: datetime, style: str, headline: str, why: str,
                telegram: bool = True, nid: str | None = None, loud: bool = True,
                tg_key: str | None = None, cooldown_min: int | None = None) -> None:
        """A follow-up to a trade card (or a day-level warning), on the desk (card + popup) and on Telegram."""
        if rec is not None:
            plan = (rec.data or {}).get("option_plan") or {}
            sym = plan.get("symbol") or (rec.data or {}).get("headline", "")[:40]
            exp = plan.get("expiry", "")
            title = f"{headline}: {sym}" + (f" ({exp})" if exp else "")
            hid = hashlib.sha1(headline.encode()).hexdigest()[:6]   # STOP HIT after OPPOSITE SIGNAL: both must arrive
            nid, iid, for_id = nid or f"{rec.id}-{style}-{hid}", rec.iid, rec.id
        else:
            title, iid, for_id = headline, "", None
            nid = nid or f"day-{style}-{ts:%Y%m%d%H%M}"
        text = f"{title}\n{why}"
        n = AlertRec(nid, "notice", text, ts.isoformat(), iid,
                     {"for": for_id, "style": style, "headline": title, "why": why}, None)
        self.alerts.appendleft(n)
        self.version += 1
        if telegram and self.tg is not None and not self.catching_up:
            try:
                if style == "info":                    # tidy card; same key = never repeated, even after a restart
                    import pravin_notify as NT
                    self.tg.notify(NT.info_card(title, why), loud=loud, key=tg_key or f"notice-{n.id}",
                                   html=True, cooldown_min=cooldown_min)
                else:
                    self.tg.notify(text, loud=loud, key=f"notice-{n.id}")
            except Exception as e:
                PB.note("telegram failed", e)

    def catch_up(self, bars: dict[str, pd.DataFrame], prefix: str = "⏪ Before the desk started: ") -> int:
        """Started mid-session: play today's finished 5-minute candles through the watchers first, so
        the chart, opening case, first-hour range and stance are as if the desk ran from 9:15.
        Nothing from this replay reaches Telegram; setups from the past are marked missed, not open."""
        bars = {i: b for i, b in bars.items() if i in self.watchers and b is not None and len(b)}
        if not bars:
            return 0
        with self.lock:
            tg, self.tg, self.catching_up = self.tg, None, True
            before = len(self.alerts)
            try:
                for ts, iid, px, _ in replay_stream(bars, ticks_per_bar=4):
                    self.price(iid, ts, px)
            finally:
                self.tg, self.catching_up = tg, False
            new = list(self.alerts)[:len(self.alerts) - before]
            for rec in new:
                rec.text = prefix + rec.text
                if rec.kind == "setup":
                    rec.status = "missed"
            self.caught_up = {i: len(b) for i, b in bars.items()}
            self.version += 1
            return sum(self.caught_up.values())

    def missed_summary(self, now: datetime) -> tuple[str, str]:
        """After a late start (a late Zerodha login, or a restart): what fired before the desk could watch.
        Facts only, with a plain warning not to chase an entry that has passed."""
        t = now.astimezone(IST)
        by = {}
        for r in reversed(self.alerts):                         # oldest first
            if r.kind == "setup" and r.status == "missed":
                by.setdefault(r.iid, []).append(r)
        parts = []
        for iid, w in self.watchers.items():
            short = {"NIFTY50": "NIFTY", "BANKNIFTY": "BANKNIFTY"}.get(iid, w.name)
            got = by.get(iid, [])
            if not got:
                parts.append(f"{short}: nothing fired")
                continue
            for r in got:
                d = r.data or {}
                at = datetime.fromisoformat(r.at).astimezone(IST)
                side = {"long": "long (CE)", "short": "short (PE)"}.get(d.get("side"), d.get("side") or "")
                tag = "TESTED" if d.get("validated") else "UNPROVEN"
                ref = f" at {d['entry']:,.2f}" if d.get("entry") else ""
                parts.append(f"{short}: {d.get('name') or d.get('setup') or 'setup'} fired at {at:%H:%M}, {side}{ref} ({tag}, missed)")
        head = f"⏪ Before the desk started (09:15–{t:%H:%M})"
        why = " · ".join(parts) + " · Don't chase a missed entry: the price and the timing have passed."
        return head, why

    def stock(self, symbol: str, price: float, prev_close: float | None = None) -> None:
        with self.lock:
            self.drivers.stock_tick(symbol, price, prev_close)

    def _vs_cpr(self, iid: str) -> str | None:
        w, px = self.watchers.get(iid), (self.prices.get(iid) or {}).get("price")
        if w is None or px is None:
            return None
        c = w.ctx.cpr
        return "above" if px > c.top else "below" if px < c.bottom else "inside"

    def _drv_view(self, iid: str) -> dict:
        w = self.watchers[iid]
        other = next((o for o in self.watchers if o != iid), None)
        cross = ({"self_vs_cpr": self._vs_cpr(iid), "other_vs_cpr": self._vs_cpr(other),
                  "other_name": self.watchers[other].name} if other else None)
        return self.drivers.view(iid, (self.prices.get(iid) or {}).get("price"), float(w.ctx.prev["close"]), cross,
                                 self.fut_last.get(iid), self.vix)

    def fut_tick(self, name: str, tick: dict) -> None:
        with self.lock:
            self.of_rows[name].append(T.flatten(tick))
            if name in self.futures and tick.get("last_price"):
                self.fut_last[self.futures[name]] = float(tick["last_price"])
                if tick.get("average_traded_price"):   # the futures' VWAP for the day, from the exchange
                    iid_ = self.futures[name]
                    self.fut_vwap[iid_] = float(tick["average_traded_price"])
                    px_ = (self.prices.get(iid_) or {}).get("price")
                    if px_ and iid_ in self.watchers:        # VWAP in index points (minus today's futures premium)
                        self.watchers[iid_].vwap_level = self.fut_vwap[iid_] - (self.fut_last[iid_] - px_)
            if self.recorder is not None:
                try:
                    self.recorder.write(name, tick)
                except Exception as e:                 # recording never stops the desk
                    PB.note("tick record failed", e)

    def _of_bars(self, iid: str) -> list[dict]:
        name = next((n for n, i in self.futures.items() if i == iid), None)
        return T.bars(self.of_rows.get(name, [])) if name else []

    OPT = {"NIFTY50": ("NIFTY", 50, 65), "BANKNIFTY": ("BANKNIFTY", 100, 30)}

    def _option_for(self, w: Watcher, ref: float, d: int, stop: float, target: float, at: datetime,
                    quote: bool = True) -> dict | None:
        """The exact option to buy for an index setup, with premium entry, stop and target.
        quote=False (ideas replayed after a restart): today's price is not that moment's, so the premium is estimated."""
        import pravin_edges as E
        import pravin_trades as TR
        name, step, lot0 = self.OPT.get(w.iid, (w.iid, 50, 1))
        lot = int(w.lot_size or lot0)
        kind = "CE" if d == 1 else "PE"
        strike = round(ref / step) * step
        sigma = (self.vix or 13.0) / 100
        today = at.astimezone(IST).date()
        symbol, expiry, premium, estimated = None, None, None, True
        if self.kite is not None:
            try:
                if self._nfo.get("day") != today:
                    self._nfo = {"day": today, "rows": [r for r in self.kite.instruments("NFO")
                                                        if r.get("name") in ("NIFTY", "BANKNIFTY")
                                                        and r.get("instrument_type") in ("CE", "PE")]}
                rows = [r for r in self._nfo["rows"] if r["name"] == name and r["instrument_type"] == kind
                        and r["expiry"] >= today]
                if rows:
                    expiry = min(r["expiry"] for r in rows)
                    near = [r for r in rows if r["expiry"] == expiry]
                    best = min(near, key=lambda r: abs(float(r["strike"]) - ref))
                    strike, symbol, lot = float(best["strike"]), best["tradingsymbol"], int(best.get("lot_size") or lot)
                    if quote:
                        q = self.kite.quote([f"NFO:{symbol}"])[f"NFO:{symbol}"]
                        ask = next((float(x["price"]) for x in (q.get("depth") or {}).get("sell", []) if x.get("price")), 0.0)
                        premium, estimated = (ask or float(q.get("last_price") or 0)) or None, False
            except Exception as e:                     # quotes trouble: fall back to an estimate, clearly marked
                PB.note("option quote failed", e)
        if expiry is None:                             # estimate: NIFTY's next Tuesday expiry
            expiry = today + timedelta(days=(1 - today.weekday()) % 7 or 7)
        T = max((expiry - today).days, 0.3) / 365
        if premium is None:
            premium = E.bs(ref, strike, T, sigma, kind)
        d1 = (math.log(ref / strike) + (sigma * sigma / 2) * T) / (sigma * math.sqrt(T))
        delta = 0.5 * (1 + math.erf(d1 / math.sqrt(2)))
        delta = delta if kind == "CE" else 1 - delta
        plan = TR.option_plan(ref, stop, target, d, premium, delta, lot, self.policy.risk_budget)
        plan.update(symbol=symbol or f"{name} {strike:,.0f} {kind}", strike=strike, type=kind, expiry=str(expiry),
                    name=name, estimated=estimated)
        tgt = f" · target ₹{plan['target']:,.2f}" if plan["target"] else " · trail the stop"
        size = (f"{plan['qty']} qty ({max(plan['lots'], 1)} lot) · risk ₹{plan['risk_rs']:,.0f}" if not plan["over_budget"]
                else f"1 lot ({lot}) risks ₹{plan['per_lot_risk']:,.0f}: above your ₹{self.policy.risk_budget:,.0f} limit")
        plan["headline"] = (f"BUY {name} {strike:,.0f} {kind} ({expiry:%a %d %b}) · up to ₹{plan['premium']:,.2f} · "
                            f"stop ₹{plan['stop']:,.2f}{tgt} · {size} · exit by 15:15"
                            + (" · premiums ESTIMATED" if estimated else ""))
        return plan

    def _alert(self, w: Watcher, a: Alert) -> AlertRec:
        if a.kind == "setup" and self.mode == "live" and not self.catching_up:
            why = self._paused(a.at)
            if why and (a.data or {}).get("reaction"):  # level reactions are never held back: warned instead
                a.text = f"⚠️ News pause active ({why}): extra risk. " + a.text
                why = None
            if why:                                    # news-driven swings are not setups: no trade card
                text = f"⏸ Trade idea held back: {why}. It was: {a.text[:160]}"
                rec = AlertRec(hashlib.sha1(f"{a.key}|{a.at.isoformat()}".encode()).hexdigest()[:10], "paused", text,
                               a.at.isoformat(), w.iid, None, None)
                self.alerts.appendleft(rec)
                if self.tg is not None:
                    try:
                        self.tg.notify(text, loud=False, key=f"paused-{rec.id}")
                    except Exception as e:
                        PB.note("telegram failed", e)
                return rec
        if a.kind == "setup" and a.data and a.data.get("side"):
            linked = self._one_idea_per_index(w, a)
            if linked is not None:
                return linked
        if a.kind == "setup":
            a = enrich_setup(a, w.iid, a.at, (self.derivs_fn() if self.derivs_fn else {}) or {}, self._of_bars(w.iid))
            dl = self.drivers.line(self._drv_view(w.iid))
            if dl:
                a.text += "\n• " + dl
            data = a.data or {}
            try:                                       # indicators and big-money positioning: context, never a filter
                import pravin_ind as I
                d_ = 1 if data.get("side") == "long" else -1
                it, info = I.card_line(w.indicators_now(), d_, self.fut_last.get(w.iid), self.fut_vwap.get(w.iid))
                if it:
                    a.text += "\n• " + it
                bm, bmi = big_money_line((self.derivs_fn() if self.derivs_fn else {}) or {}, w.iid, d_)
                if bm:
                    a.text += "\n• " + bm
                if data:
                    data["indicators"], data["big_money"] = info, bmi
            except Exception as e:
                PB.note("indicator line failed", e)
            verdict = None
            if data and data.get("side"):
                try:                                   # the cross-checks: trend, VWAP, other index, chasing, room, chop
                    verdict = self._checks(w, a, data)
                    data["verdict"] = verdict.as_dict()
                except Exception as e:
                    PB.note("checks failed", e)
            if data and not self.catching_up:
                try:
                    d = 1 if data["side"] == "long" else -1
                    plan = self._option_for(w, data["entry"], d, data["stop"], data["target"], a.at)
                    data["option_plan"], data["headline"] = plan, plan["headline"]
                    tag = ("🟢 DEMO TRADE (simulated day)" if self.mode != "live" else "🟢 TRADE NOW" if data.get("validated")
                           else "🟡 LEVEL REACTION · your call (untested)" if data.get("reaction")
                           else "🟡 UNPROVEN · PAPER TRADE (not tested, your call)")
                    import pravin_trades as TR
                    details = re.sub(r" ?Size: (NO TRADE \([^)]*\)|\d+ lot\(s\), ₹[\d,]+ risk)\.", "", a.text)
                    a.text = TR.trade_text(tag, plan, data, details=details, valid_min=self.ACT_FOR_MIN)
                except Exception as e:
                    PB.note("option plan failed", e)
            elif data and self.catching_up and self.mode == "live":
                try:                                   # an idea from before a restart: the option, premium estimated
                    d = 1 if data["side"] == "long" else -1
                    data["option_plan"] = self._option_for(w, data["entry"], d, data["stop"], data["target"], a.at, quote=False)
                except Exception as e:
                    PB.note("option plan failed", e)
            if verdict is not None:
                import pravin_checks as CK
                first, _, rest = a.text.partition("\n")    # the tag line stays first; the verdict right under it
                a.text = first + "\n" + CK.text_block(verdict) + ("\n" + rest if rest else "")
                if verdict.reverse is not None and self.mode == "live" and not self.catching_up:
                    old = next((r for r in self.alerts if r.id == verdict.reverse.id), None)
                    if old is not None and old.status in ("took", "open"):
                        took = old.status == "took"
                        self._notice(old, a.at, "exit", ("" if took else "IF YOU TOOK IT: ") + "🔁 OPPOSITE SIGNAL: EXIT",
                                     f"the desk now sees the opposite on {self._name(w.iid)} "
                                     f"({data.get('name') or data.get('setup')}). Sell this option now; don't hold both.")
        aid = hashlib.sha1(f"{a.key}|{a.at.isoformat()}".encode()).hexdigest()[:10]
        rec = AlertRec(aid, a.kind, a.text, a.at.isoformat(), w.iid, a.data, "open" if a.kind == "setup" else None)
        self.alerts.appendleft(rec)
        if a.kind == "setup" and a.data and self.mode == "live" and self.con is not None:
            try:                                       # every suggestion is kept, with what happens next; ideas from
                                                       # before a restart come back too (same id: your marks are kept)
                import pravin_trades as TR
                new = TR.record(self.con, aid, a.at, {**a.data, "context": self._moment(w, a)}, a.text,
                                replayed=self.catching_up)
                if new or not self.catching_up:        # an idea already finished before the restart is not followed again
                    self.open_sugg[aid] = {**a.data, "id": aid}
            except Exception as e:
                print("suggestion not recorded:", e)
        if self.tg is not None:
            try:
                import pravin_live as L
                L.route(self.tg, a, self.paper, desk_url=getattr(self, "desk_url", "") or "", sid=aid)
            except Exception as e:                     # Telegram problems never stop the desk
                PB.note("telegram failed", e)
        return rec

    def ideas(self, now: datetime) -> list[dict]:
        """Every trade idea suggested today, newest first, with the market's outcome and what you marked."""
        try:
            import pravin_journal as J
            import pravin_trades as TR
            day = now.astimezone(IST).date().isoformat()
            if self.mode != "live" or self.con is None:     # after the close (or before the login): your saved journal
                return TR.ideas(J.connect(), day)
            with self.lock:
                return TR.ideas(self.con, day)
        except Exception as e:
            PB.note("ideas list failed", e)
            return []

    def mark_closed(self, aid: str, exit_price: float) -> None:
        """After you record your exit: the desk shows the trade as closed."""
        with self.lock:
            rec = next((r for r in self.alerts if r.id == aid), None)
            if rec is not None:
                rec.status = f"closed at {exit_price:,.2f}"
                self.version += 1

    def act(self, aid: str, action: str, fill: float | None = None) -> str:
        """Screen buttons: same journal logging as the Telegram buttons."""
        import pravin_journal as J
        with self.lock:
            rec = next((r for r in self.alerts if r.id == aid), None)
            if rec is None or rec.kind != "setup":
                return "Unknown alert."
            if rec.status not in ("open", "missed") and not (rec.status == "skipped" and action == "took"):
                return f"Already marked as {rec.status}."
            import pravin_trades as TR
            if self.con is not None and TR.get(self.con, aid):           # a recorded suggestion: one place for decisions
                msg = TR.decide(self.con, aid, action, self.policy, self.paper, fill)
                if action in ("took", "skip") and not msg.startswith("Unknown"):
                    rec.status = "took" if action == "took" else "skipped"
                    self.version += 1
                return msg
            if action == "took" and rec.data:
                tid = J.open_trade(self.con, mode="paper" if self.paper else "live", instrument=rec.data["instrument"],
                                   kind=rec.data.get("kind", "future"), side=rec.data["side"], entry=rec.data["entry"],
                                   stop=rec.data["stop"], target=rec.data["target"], qty=rec.data["qty"],
                                   setup=rec.data["setup"], validated=rec.data.get("validated", False), from_alert=True,
                                   policy=self.policy, notes="logged from the live desk; confirm the fill")
                rec.status = "took"
                self.version += 1
                return f"Logged as trade #{tid}. Place your stop order now."
            if action == "skip":
                self.con.execute("CREATE TABLE IF NOT EXISTS skipped (alert_id TEXT PRIMARY KEY, at TEXT, setup TEXT)")
                self.con.execute("INSERT OR IGNORE INTO skipped VALUES (?,?,?)",
                                 (aid, datetime.now(IST).isoformat(), (rec.data or {}).get("setup", "")))
                self.con.commit()
                rec.status = "skipped"
                self.version += 1
                return "Logged as skipped."
            return "Unknown action."

    @staticmethod
    def _cap_note(w) -> str | None:
        used = sum(1 for c in w.stance.history if c.new not in ("STAND_ASIDE", "DONE_FOR_DAY"))
        if used >= w.stance.max_changes and w.stance.stance not in ("DONE_FOR_DAY",):
            return (f"Stance changes used up for today ({used} of {w.stance.max_changes}): the stance is frozen to "
                    "stop flip-flopping. No new bias until tomorrow; protective changes (stand aside, done) still apply.")
        return None

    def _one_idea_per_index(self, w: Watcher, a: Alert) -> AlertRec | None:
        """One idea per index at a time (14 Dec 2026: a CE at 12:35 and a PE at 12:40 on NIFTY).
        While an earlier card on this index is still running (no stop, target or trail exit yet):
          same direction  → no new card; a note that the running idea got another signal
          opposite        → no new card; a warning on the running idea ("in trouble, consider exiting").
                            The running idea is then marked challenged, so if the reversal holds, the next
                            opposite signal comes as a normal card.
        Nothing is lost: each of these is on the desk's alerts list (and the warning on Telegram)."""
        day = a.at.astimezone(IST).date()
        running = []
        for r in self.alerts:
            if r.kind != "setup" or r.iid != w.iid or not r.data or not r.data.get("side"):
                continue
            try:
                at = datetime.fromisoformat(r.at)
            except (TypeError, ValueError):
                continue
            sg = self.open_sugg.get(r.id)
            same = r.data["side"] == (a.data or {}).get("side")
            if at.astimezone(IST).date() == day and at < a.at and sg is not None and not sg.get("trail_done") \
                    and (same or not sg.get("challenged")):          # 18 Dec: a 2nd PE while the 11:50 PE was failing
                running.append((at, r, sg))
        if not running:
            return None
        at0, old, sg = max(running, key=lambda x: x[0])
        d = a.data
        word = lambda side: "CE" if side == "long" else "PE"   # noqa: E731
        head = (old.data.get("headline") or "").replace("BUY ", "").split(" (")[0] or word(old.data["side"])
        label = f"{at0.astimezone(IST):%H:%M} {head}"
        what = d.get("name") or d.get("setup") or "a new signal"
        rid = hashlib.sha1(f"{a.key}|{a.at.isoformat()}".encode()).hexdigest()[:10]
        if d["side"] == old.data["side"]:
            text = (f"{self._name(w.iid)}: {what} at {d['entry']:,.0f}, the same direction as the {label} idea, which is "
                    f"still running. No new card: one idea per index at a time.")
            rec = AlertRec(rid, "linked", text, a.at.isoformat(), w.iid, {"for": old.id}, None)
            self.alerts.appendleft(rec)
            self.version += 1
            return rec
        sg["challenged"] = True
        took = old.status == "took"
        if not self.catching_up:
            self._notice(old, a.at, "exit" if took else "info",
                         ("⚠️ REVERSAL: CONSIDER EXITING" if took else "⚠️ REVERSAL against the " + label + " idea"),
                         f"{self._name(w.iid)}: {what} at {d['entry']:,.0f}. The market is turning against the {label} "
                         f"idea. {'Consider selling it now.' if took else 'If you are in it, consider exiting.'} "
                         f"No {word(d['side'])} card yet: if the reversal holds, the next signal comes as a card.",
                         loud=took, nid=f"{old.id}-rev-{a.at:%H%M}")
        rec = AlertRec(rid, "linked", f"{self._name(w.iid)}: {what}: shown as a reversal warning on the {label} idea.",
                       a.at.isoformat(), w.iid, {"for": old.id}, None)
        self.alerts.appendleft(rec)
        self.version += 1
        return rec

    def _checks(self, w: Watcher, a: Alert, data: dict):
        """Every card checked against the rest of the picture (pravin_checks). Never stops a card."""
        import pravin_checks as CK
        day = a.at.astimezone(IST).date()
        earlier = []
        for r in self.alerts:
            if r.kind != "setup" or not r.data or not r.data.get("side"):
                continue
            at = datetime.fromisoformat(r.at)
            if at.astimezone(IST).date() != day:
                continue
            head = (r.data.get("headline") or "").replace("BUY ", "").split(" (")[0]
            earlier.append(CK.Card(r.id, r.iid, r.data["side"], at, r.id in self.open_sugg, r.status == "took",
                                   f"{at.astimezone(IST):%H:%M} {head or CK.SHORT.get(r.iid, r.iid)}"))
        other = next((x for k, x in self.watchers.items() if k != w.iid), None)
        move = None
        if other is not None:
            ob = other.builder.frame()
            if len(ob) >= 4:
                move = (float(ob["close"].iloc[-1]) / float(ob["close"].iloc[-4]) - 1) * 100
        return CK.check(iid=w.iid, side=data["side"], at=a.at, entry=data["entry"], stop=data["stop"], target=data["target"],
                        ind=w.indicators_now(), fut_price=self.fut_last.get(w.iid), fut_vwap=self.fut_vwap.get(w.iid),
                        big_money_score=(data.get("big_money") or {}).get("score"), bars=w.builder.frame(),
                        earlier=earlier, other_move_pct=move)

    def _moment(self, w: Watcher, a: Alert) -> dict:
        """What the desk saw when it made a suggestion: recent candles, VIX, CPR position, pauses, events."""
        bars = list(w.builder.done[-36:]) + ([w.builder.cur] if w.builder.cur else [])
        last = bars[-1]["close"] if bars else None
        c = w.ctx.cpr
        vs = None if last is None else ("above CPR" if last > c.top else "below CPR" if last < c.bottom else "inside CPR")
        d = a.data or {}
        return {"closes": [b["close"] for b in bars], "price": last, "vix": self.vix, "vs_cpr": vs,
                "entry": d.get("entry"), "stop": d.get("stop"), "target": d.get("target"),
                "paused": self._paused(a.at) if self.mode == "live" else None,
                "events": [e["name"] for e in (getattr(self, "events", None) or [])]}

    def _chart(self, iid: str, derivs: dict) -> dict:
        w = self.watchers[iid]
        bars = list(w.builder.done[-75:]) + ([w.builder.cur] if w.builder.cur else [])
        c = w.ctx.cpr
        lines = [{"name": k, "price": float(v)} for k, v in w.levels.items()]
        lines.append({"name": "Pivot", "price": float(c.pivot)})
        px_ = (self.prices.get(iid) or {}).get("price")
        lines += [{"name": x["name"], "price": x["price"], "more": True} for x in next_levels(w, px_)]
        ch = ((derivs.get("indices") or {}).get(iid) or {}).get("chain") or {}
        walls = {}
        if ch.get("available"):
            if ch.get("resistance"):
                walls["Call wall"] = float(ch["resistance"][0]["strike"])
            if ch.get("support"):
                walls["Put wall"] = float(ch["support"][0]["strike"])
            self.__dict__.setdefault("_walls", {})[iid] = walls
            w.extra_levels = walls                     # OI walls join the level-reaction levels
            if ch.get("resistance"):
                lines.append({"name": "Call wall", "price": float(ch["resistance"][0]["strike"]), "oi": True})
            if ch.get("support"):
                lines.append({"name": "Put wall", "price": float(ch["support"][0]["strike"]), "oi": True})
        overlays = {}
        try:                                           # EMA 9/21, Supertrend for the finished candles; switchable on the desk
            f = w.indicator_frame()
            if f is not None and len(f):
                f = f.iloc[-75:]
                clean = lambda xs: [None if x != x else round(float(x), 2) for x in xs]   # noqa: E731
                overlays = {"ema9": clean(f["ema9"]), "ema21": clean(f["ema21"]), "st": clean(f["st_line"]),
                            "st_dir": [int(x) if x == x else 0 for x in f["st_dir"]]}
            fl, fv, px = self.fut_last.get(iid), self.fut_vwap.get(iid), (self.prices.get(iid) or {}).get("price")
            if fl and fv and px:                       # the futures VWAP in index points (minus today's premium)
                overlays["vwap"] = round(fv - (fl - px), 2)
        except Exception as e:
            PB.note("chart overlays failed", e)
        return {"bars": [{"t": b["ts"].isoformat(), "o": b["open"], "h": b["high"], "l": b["low"], "c": b["close"]}
                         for b in bars], "cpr": [float(c.bottom), float(c.top)], "lines": lines, "overlays": overlays}

    def state(self) -> dict:
        import pravin_market as M
        import pravin_session as S
        with self.lock:
            derivs = (self.derivs_fn() if self.derivs_fn else {}) or {}
            now = self.clock or datetime.now(IST)
            inst = []
            for iid, w in self.watchers.items():
                p = self.prices.get(iid, {})
                px = p.get("price")
                prev = float(w.ctx.prev["close"])
                c = w.ctx.cpr
                lv = sorted(({"name": k, "price": float(v), "dist": (float(v) - px) if px else None}
                             for k, v in w.levels.items()), key=lambda d: -d["price"])
                last_stance = next((h for h in reversed(w.stance.history)), None)
                inst.append({"iid": iid, "name": w.name, "price": px, "prev_close": prev,
                             "change": (px - prev) if px else None, "change_pct": ((px / prev - 1) * 100) if px else None,
                             "open": p.get("open"), "cpr_top": float(c.top), "cpr_bottom": float(c.bottom),
                             "vs_cpr": None if px is None else ("above" if px > c.top else "below" if px < c.bottom else "inside"),
                             "stance": w.stance.stance, "stance_reason": last_stance.reason if last_stance else "Waiting for the open.",
                             "stance_cap": self._cap_note(w), "stance_weak": stance_weakening(w),
                             "market_now": market_now(w),
                             "stance_history": [{"at": h.at, "new": h.new, "reason": h.reason} for h in w.stance.history][-8:],
                             "levels": lv, "more_levels": next_levels(w, px), "stale": w.stale, "derivs": M.summary_lines(derivs, iid),
                             "orderflow": self._of_bars(iid)[-8:], "drivers": self._drv_view(iid),
                             "chart": self._chart(iid, derivs)})
            age = (datetime.now(IST) - self.last_real_tick).total_seconds() if self.last_real_tick else None
            g = next(iter(self.watchers.values())).guard.status(now) if self.watchers else {}
            action = self._action(now, inst)
            return {"mode": self.mode, "action": action, "kite_key": self.kite_key, "review_day": str(self.review_day) if self.review_day else None,
                    "speed": self.speed, "paused": self.paused, "clock": now.isoformat(timespec="seconds"),
                    "tick_age_s": age, "phase": S.phase(now), "version": self.version, "instruments": inst,
                    "alerts": [r.__dict__ for r in list(self.alerts)[:40]], "guard": g,
                    "ideas_count": sum(1 for x in self.ideas(now) if not x.get("replayed")),
                    "derivs_simulated": bool(derivs.get("simulated")), "context": self._context(),
                    "health": getattr(self, "health", None)}

    CONTEXT_EVERY_S = 60

    def _context(self) -> dict:
        """The 'today' panel: scheduled events, recent headlines and the overnight global picture (cached a minute)."""
        cached = getattr(self, "_ctx_cache", None)
        real_now = datetime.now(IST)
        if cached and (real_now - cached[0]).total_seconds() < self.CONTEXT_EVERY_S:
            return cached[1]
        ctx = {"day": None, "events": [], "calendar": None, "news": [], "global": None}
        if self.mode in ("live", "review", "idle"):           # the demo replay has no real calendar or news
            try:
                ctx.update(context_panel(real_now))
            except Exception as e:
                PB.note("context panel failed", e)
        self._ctx_cache = (real_now, ctx)
        return ctx


# ==================================================================== builders
def replay_engine(day: date | None = None, speed: float = 60.0) -> tuple[Engine, list]:
    """Engine over the demo provider's last session; returns (engine, ordered ticks)."""
    import build_dashboard as BD
    import pravin_journal as J
    from pravin_api import Service, make_provider
    s = Service(make_provider("fixture"))
    day = day or s.p.sessions[-1]
    policy = RiskPolicy(capital=100_000)
    guard = DailyGuard(policy)
    watchers, bars = {}, {}
    for iid in ("NIFTY50", "BANKNIFTY"):
        daily = B._date_index(s.p.get_historical_candles(iid, "day"))
        watchers[iid] = Watcher(iid, s.p.instrument(iid).symbol, daily[daily.index < day], day, set(), guard,
                                None, show_unvalidated=True)
        b5 = s.p.get_historical_candles(iid, "5minute")
        watchers[iid].history = b5[b5.index.tz_convert(IST).date < day].iloc[-300:]
        bars[iid] = b5[b5.index.tz_convert(IST).date == day]
    fb = s.p.get_historical_candles("NIFTYFUT", "5minute")
    bars["NIFTYFUT"] = fb[fb.index.tz_convert(IST).date == day]
    cache = {}

    def derivs():
        spot = (e.prices.get("NIFTY50") or {}).get("price")
        key = round(spot / 50) if spot else None
        if key not in cache:                                    # refresh as price moves, like live
            insts = [{"meta": {"id": i}, "brief": {"last_close": (e.prices.get(i) or {}).get("price")
                                                   or float(w.ctx.prev["close"])}} for i, w in watchers.items()]
            cache.clear()
            cache[key] = BD.demo_derivs(s, insts, day)
        return cache[key]
    e = Engine(watchers, "replay", con=J.connect(":memory:"), policy=policy, futures={"NIFTYFUT": "NIFTY50"},
               derivs_fn=derivs, speed=speed)
    e.drivers.simulated = True
    ticks = list(replay_stream(bars))
    paths = {iid: [(ts, px) for ts, i, px, _ in ticks if i == iid] for iid in ("NIFTY50", "BANKNIFTY")}
    bank = set(e.drivers.indices["BANKNIFTY"]["weights"])
    extra = []
    for iid, syms in (("BANKNIFTY", sorted(bank)), ("NIFTY50", sorted(set(e.drivers.indices["NIFTY50"]["weights"]) - bank))):
        prev = float(watchers[iid].ctx.prev["close"])
        sim = DR.simulated_constituents(paths[iid], prev, syms, seed=7 if iid == "BANKNIFTY" else 9,
                                        diverge="HDFCBANK" if iid == "BANKNIFTY" else None)
        for sym, d in sim.items():
            e.stock(sym, d["prev"], d["prev"])
            extra += [(ts, "STK:" + sym, px, 0.0) for k, (ts, px) in enumerate(d["path"]) if k % 2 == 0]
    ticks = sorted(ticks + extra, key=lambda t: t[0])
    return e, ticks


async def run_replay(e: Engine, ticks: list, tick_seconds: float = 30.0, loop_forever: bool = True):
    """tick_seconds: market seconds between ticks (10 ticks per 5-minute candle = 30 s); speed divides it."""
    prev = {}
    while True:
        for ts, iid, px, vol in ticks:
            while e.paused:
                await asyncio.sleep(0.2)
            if iid.startswith("STK:"):
                e.stock(iid[4:], px)
                continue                                                # constituents ride along in the same time slot
            if iid in e.futures:
                e.fut_tick(iid, fake_depth_tick(ts, px, vol, prev.get(iid)))
                prev[iid] = px
            else:
                e.price(iid, ts, px)
            await asyncio.sleep(tick_seconds / max(e.speed, 0.1) / 3)    # 3 instruments share each tick slot
        if not loop_forever:
            return
        await asyncio.sleep(10)
        fresh, ticks2 = replay_engine(speed=e.speed)
        with e.lock:
            e.watchers, e.alerts, e.of_rows, e.prices = fresh.watchers, fresh.alerts, fresh.of_rows, fresh.prices
            e.derivs_fn, e.drivers, e.fut_last, e._drv_checked = fresh.derivs_fn, fresh.drivers, fresh.fut_last, {}
            e.fut_vwap = fresh.fut_vwap
        ticks = ticks2


def refresh_recent(kite, store, tokens: dict, today, days: int = 10, sleep=None) -> dict:
    """Before the desk starts: download the last ~10 days of daily and 5-minute candles, so a missed
    day (no login, so no end-of-day download) can never leave the levels built on an older day."""
    from pravin_kite import fetch_history
    kw = {"log": lambda *_: None}
    if sleep is not None:
        kw["sleep"] = sleep
    last = {}
    for iid, tok in tokens.items():
        for iv in ("day", "5minute"):
            df = fetch_history(kite, tok, today - timedelta(days=days), today - timedelta(days=1), iv, **kw)
            if not df.empty:
                store.save(iid, iv, df)
                if iv == "day":
                    last[iid] = max(x.date() for x in df.index.tz_convert(IST))
    return last


def levels_problem(store, iids, today, previous_session, kite_last: dict | None = None) -> str:
    """'' when every index has the previous session's daily candle; otherwise what is missing.
    The desk refuses to start on old levels (18 Dec: Thursday's levels were used on Friday).
    kite_last: the newest daily candle Zerodha itself has. When the stored data matches it, the data is
    as fresh as it can be (an exchange holiday the holiday file doesn't know yet is not an error)."""
    out, kite_last = [], kite_last or {}
    for iid in iids:
        d = store.load(iid, "day")
        days = sorted({x.date() for x in d.index.tz_convert(IST)} if not d.empty else set())
        before = [x for x in days if x < today]
        last = before[-1] if before else None
        if last != previous_session and not (last is not None and kite_last.get(iid) == last):
            out.append(f"{iid}: last daily candle {last}, needed {previous_session}")
    return "; ".join(out)


def live_engine(tg=None, paper: bool = True) -> tuple[Engine, dict]:
    """Engine on today's Kite data; returns (engine, token -> (kind, id))."""
    import pravin_journal as J
    import pravin_market as M
    from pravin_kite import DEFAULT_INSTRUMENTS, LocalStore, kite_client, resolve_tokens
    kite = kite_client()
    store = LocalStore()
    today = datetime.now(IST).date()
    policy = RiskPolicy(capital=100_000)
    con = J.connect()
    guard = DailyGuard(policy)
    tokens = resolve_tokens(kite, DEFAULT_INSTRUMENTS)
    from pravin_schedule import trading_calendar
    prev_session = trading_calendar().previous_session(today)
    kite_last = {}
    try:
        kite_last = refresh_recent(kite, store, tokens, today)
    except Exception as ex:                        # checked just below: a failed download can't slip through
        PB.note("recent candles download failed", ex)
    problem = levels_problem(store, tokens, today, prev_session, kite_last)
    if problem:
        raise RuntimeError(f"levels data is not up to date, so no cards today until it is ({problem})")
    watchers, routes = {}, {}
    for iid, tok in tokens.items():
        try:                                       # CPR from NSE's official (closing-auction) close, not the last trade
            from pravin_kite import official_close_fix
            fixed = official_close_fix(kite, store, iid, DEFAULT_INSTRUMENTS[iid], today, prev_session)
            if fixed:
                print("official close:", fixed)
                if tg is not None:
                    tg.notify(f"🧮 Yesterday's official close used for the CPR · {fixed}", loud=False,
                              key=f"offclose-{iid}-{today}")
        except Exception as ex:
            PB.note("official close check failed", ex)
        daily = B._date_index(store.load(iid, "day"))
        rep = B.latest_results(iid) or {"results": []}
        validated = {r["strategy"]["id"] for r in rep["results"] if r["verdict"]["status"] == "candidate_for_paper_trading"}
        import pravin_lab as LAB
        validated |= LAB.candidates(iid)
        watchers[iid] = Watcher(iid, DEFAULT_INSTRUMENTS[iid][1], daily[daily.index < today], today,
                                validated, guard, store.meta().get("lot_sizes", {}).get(iid),
                                show_unvalidated=True)       # untested setups come labelled UNPROVEN
        try:                                       # yesterday's candles warm the indicators up
            i5 = store.load(iid, "5minute")
            watchers[iid].history = i5[i5.index.tz_convert(IST).date < today].iloc[-300:]
        except Exception as ex:
            print("indicator warm-up unavailable:", ex)
        routes[tok] = ("index", iid)
    nfo = kite.instruments("NFO")
    futures = {}
    for iid, u in M.UNDERLYINGS.items():
        f = M.nearest_future(nfo, u["name"], today)
        if f:
            futures[u["name"] + "FUT"] = iid
            routes[int(f["instrument_token"])] = ("future", u["name"] + "FUT")
    e = Engine(watchers, "live", con=con, policy=policy, tg=tg, paper=paper, futures=futures, derivs_fn=M.load,
               recorder=T.Recorder())
    import pravin_trades as TR
    e.open_sugg = {sg["id"]: sg for sg in TR.pending(con, today)}      # a restart keeps following today's suggestions
    nse = kite.instruments("NSE")
    wanted = set(e.drivers.symbols())
    for row in nse:
        if row.get("tradingsymbol") in wanted and row.get("instrument_type") == "EQ":
            routes[int(row["instrument_token"])] = ("stock", row["tradingsymbol"])
        elif row.get("tradingsymbol") == "INDIA VIX":
            routes[int(row["instrument_token"])] = ("vix", "INDIA VIX")
    e.kite = kite
    from pravin_kite import load_env
    e.kite_key = load_env().get("KITE_API_KEY") or None
    e.desk_url = (load_env().get("VRIDDHI_URL") or "").rstrip("/")
    e._nfo = {"day": today, "rows": [r for r in nfo if r.get("name") in ("NIFTY", "BANKNIFTY")
                                     and r.get("instrument_type") in ("CE", "PE")]}
    return e, routes


def last_session_engine(store=None) -> Engine | None:
    """Market closed: the last stored session, played instantly through the real engine from Zerodha's
    5-minute candles (no login needed). Shows how the day went: chart, levels, stance changes, alerts."""
    import pravin_journal as J
    import pravin_lab as LAB
    import pravin_market as M
    from pravin_kite import DEFAULT_INSTRUMENTS, LocalStore
    store = store or LocalStore()
    policy = RiskPolicy(capital=100_000)
    guard = DailyGuard(policy)
    watchers, bars, day = {}, {}, None
    for iid in DEFAULT_INSTRUMENTS:
        i5 = store.load(iid, "5minute")
        daily = B._date_index(store.load(iid, "day"))
        if i5.empty or len(daily) < 2:
            return None
        d = i5.index[-1].tz_convert(IST).date()
        day = d if day is None else min(day, d)
    for iid in DEFAULT_INSTRUMENTS:
        daily = B._date_index(store.load(iid, "day"))
        i5 = store.load(iid, "5minute")
        rep = B.latest_results(iid) or {"results": []}
        validated = {r["strategy"]["id"] for r in rep["results"] if r["verdict"]["status"] == "candidate_for_paper_trading"}
        validated |= LAB.candidates(iid)
        watchers[iid] = Watcher(iid, DEFAULT_INSTRUMENTS[iid][1], daily[daily.index < day], day, validated, guard,
                                store.meta().get("lot_sizes", {}).get(iid))
        watchers[iid].history = i5[i5.index.tz_convert(IST).date < day].iloc[-300:]
        bars[iid] = i5[i5.index.tz_convert(IST).date == day]
    e = Engine(watchers, "review", con=J.connect(":memory:"), policy=policy, derivs_fn=M.load)
    e.catch_up(bars, prefix="")
    e.review_day = day
    return e


def todays_bars(kite, routes: dict, now: datetime) -> dict[str, pd.DataFrame]:
    """Today's finished 5-minute index candles from Kite (the one still forming is left to the live feed)."""
    from pravin_kite import candles_to_frame
    out = {}
    start = datetime.combine(now.date(), time(9, 15), IST)
    if now < start + timedelta(minutes=5):
        return out
    for tok, (kind, iid) in routes.items():
        if kind != "index":
            continue
        try:
            df = candles_to_frame(kite.historical_data(tok, start.replace(tzinfo=None), now.replace(tzinfo=None),
                                                       "5minute"), "5minute")
        except Exception as ex:                        # no catch-up is better than no desk
            print("catch-up fetch failed:", ex)
            continue
        df = df[(df.index >= start) & (df.index + timedelta(minutes=5) <= now)]
        if len(df):
            out[iid] = df
    return out


def holiday_gap(today, path=None, ahead_days: int = 21) -> str:
    """The exchange calendar comes from nse_holidays.csv. Warn when it doesn't reach 3 weeks ahead:
    an unknown holiday makes the desk expect a session that never happens (expiries, levels, scorecard)."""
    from pravin_kite import HOLIDAY_FILE
    try:
        rows = [ln.split(",")[0] for ln in (path or HOLIDAY_FILE).read_text().splitlines()
                if ln[:2] == "20" and ln[4:5] == "-" and ",NSE/" in ln]       # only a year NSE has published counts
        last_year = max(int(r[:4]) for r in rows)
    except (OSError, ValueError):
        return "🗓 The NSE holiday list (nse_holidays.csv) can't be read: ask Claude to fix it."
    need = (today + timedelta(days=ahead_days)).year
    if last_year >= need:
        return ""
    return (f"🗓 The desk's NSE holiday list stops at {last_year}. Ask Claude to add NSE's {need} trading-holiday "
            f"circular (usually out in late December), or expiries and levels around those holidays will be wrong.")


def feed_stale(feed_day, now: datetime) -> bool:
    """A feed belongs to the day it started, and stops at 15:31. On 18 Dec Thursday's feed stayed connected
    overnight and kept sending cards on Thursday's levels with no login: this is the guard against that."""
    return now.date() != feed_day or now.time() >= time(15, 31)


def stop_live_feed(e) -> None:
    """Close the engine's Zerodha connection for good (no reconnect) and silence it."""
    if e is None:
        return
    e.feed_stopped = True
    kt = getattr(e, "ticker", None)
    if kt is None:
        return
    e.ticker = None
    for step in ("stop_retry", "close"):
        try:
            getattr(kt, step)()
        except Exception as ex:
            PB.note(f"ticker {step} failed", ex)


def start_live_feed(e: Engine, routes: dict, api_key: str, access_token: str) -> None:
    import logging

    from kiteconnect import KiteTicker
    logging.basicConfig(level=logging.WARNING)            # the ticker's own warnings and errors reach the server log

    import pravin_market as M
    kt = KiteTicker(api_key, access_token)
    feed_day = datetime.now(IST).date()
    e.ticker = kt
    depth = None
    try:                                                   # full-depth recording for a later order-flow test
        import pravin_depth as DR
        say = (lambda text: e.tg.notify(text, loud=False, key=f"depth-stop-{datetime.now(IST):%Y%m%d}")) if e.tg else None
        depth = DR.DepthRecorder(say=say)
        depth.describe({int(k): {"symbol": v[1], "kind": v[0]} for k, v in routes.items()})
    except Exception as ex:
        print("depth recorder off:", ex)
    opt_tokens: set[int] = set()

    def on_ticks(ws, ticks):
        try:
            _on_ticks(ticks)
        except Exception:                                  # never lose ticks silently: the error goes to the log
            import traceback
            PB.note("tick handling failed", traceback.format_exc()[-300:])

    def _on_ticks(ticks):
        now = datetime.now(IST)
        if feed_stale(feed_day, now):                      # yesterday's feed must never trade today
            stop_live_feed(e)
            return
        if depth is not None:
            try:
                depth.add(ticks)
            except Exception as ex:                        # recording never stops the desk
                PB.note("depth record failed", ex)
        for t in ticks:
            kind, name = routes.get(t["instrument_token"], (None, None))
            if kind == "index":
                e.price(name, now, float(t["last_price"]))
            elif kind == "future":
                e.fut_tick(name, t)
            elif kind == "stock":
                e.stock(name, float(t["last_price"]), (t.get("ohlc") or {}).get("close"))
            elif kind == "vix":
                e.vix = float(t["last_price"])

    def on_connect(ws, response):
        idx = [k for k, v in routes.items() if v[0] == "index"]
        fut = [k for k, v in routes.items() if v[0] == "future"]
        quote = [k for k, v in routes.items() if v[0] in ("stock", "vix")]      # quote mode carries the previous close
        ws.subscribe(idx + fut + quote)
        ws.set_mode(ws.MODE_LTP, idx)
        if quote:
            ws.set_mode(ws.MODE_QUOTE, quote)
        if fut:
            ws.set_mode(ws.MODE_FULL, fut)
        if opt_tokens:                                     # after a reconnect: the options again
            ws.subscribe(sorted(opt_tokens))
            ws.set_mode(ws.MODE_FULL, sorted(opt_tokens))

    def on_close(ws, code, reason):                       # logged so a silent feed can be explained afterwards
        print(f"ticker closed: {code} {reason}", flush=True)

    def on_error(ws, code, reason):
        print(f"ticker error: {code} {reason}", flush=True)

    def on_noreconnect(ws):
        print("ticker gave up reconnecting", flush=True)

    kt.on_ticks, kt.on_connect = on_ticks, on_connect
    kt.on_close, kt.on_error, kt.on_noreconnect = on_close, on_error, on_noreconnect
    kt.connect(threaded=True)

    def options_loop():
        """Every 5 minutes: subscribe the at-the-money +/- 5 strikes (old ones stay), in full mode."""
        nfo = None
        while datetime.now(IST).time() < time(15, 31) and depth is not None:
            try:
                if nfo is None:
                    nfo = e.kite.instruments("NFO")
                spots = {i: (e.prices.get(i) or {}).get("price") for i in ("NIFTY50", "BANKNIFTY")}
                picks = DR.option_picks(nfo, spots, datetime.now(IST).date())
                new = sorted(set(picks) - opt_tokens)
                if new and kt.is_connected():
                    kt.subscribe(new)
                    kt.set_mode(kt.MODE_FULL, new)
                    opt_tokens.update(new)
                    depth.describe({k: picks[k] for k in new})
            except Exception as ex:
                PB.note("option subscribe failed", ex)
            threading.Event().wait(300)
        if depth is not None:
            depth.flush()
    threading.Thread(target=options_loop, daemon=True).start()

    def derivs_loop():
        while datetime.now(IST).time() < time(15, 31):
            try:
                M.snapshot(e.kite, datetime.now(IST).date())
                e.version += 1
            except Exception as ex:                       # never stops the price feed
                PB.note("derivatives snapshot failed", ex)
            threading.Event().wait(180)
    threading.Thread(target=derivs_loop, daemon=True).start()


# ==================================================================== scheduler (exact IST minutes)
JOB_GRACE_MIN = 10                                     # a job still runs if the desk reaches it up to 10 minutes late


def due_jobs(now: datetime, done: set, is_session) -> list[str]:
    from pravin_schedule import JOBS
    out = []
    for job, slots in JOBS.items():
        for h, m in slots:
            key = (job, now.date().isoformat(), h, m)
            weekly_ok = job == "weekly" and now.weekday() == 5
            day_ok = weekly_ok or (job != "weekly" and is_session(now.date()))
            late = (now.hour * 60 + now.minute) - (h * 60 + m)
            if day_ok and 0 <= late < JOB_GRACE_MIN and key not in done:     # a slow job or a restart can't skip one
                done.add(key)
                out.append(job)
    return out


# ==================================================================== web app
def _cookie(password: str) -> str:
    return hmac.new(password.encode(), b"vriddhi-desk", hashlib.sha256).hexdigest()


def create_app(get_engine, kite_factory=None, password: str | None = None):
    app = FastAPI(title="Vriddhi live desk")
    if password is None:                               # the server's .env, read the same way as the Kite keys
        from pravin_kite import load_env
        password = load_env().get("VRIDDHI_PASSWORD") or None

    def authed(cookies) -> bool:
        return not password or cookies.get("vt") == _cookie(password)

    @app.middleware("http")
    async def gate(request: Request, call_next):
        # /kite/callback stays open: Zerodha sends the phone here, and its one-time request token is
        # useless without the API secret that only this server holds
        open_paths = ("/login", "/health", "/kite/callback") + PWA_PATHS
        if request.url.path.startswith(open_paths) or authed(request.cookies):
            return await call_next(request)
        from urllib.parse import quote
        nxt = request.url.path if request.url.path.startswith("/") and not request.url.path.startswith("//") else "/"
        if nxt == "/" and re.fullmatch(r"test=[a-z]+", request.url.query or ""):
            nxt = "/?" + request.url.query                 # the desk's alert test survives the password page
        return RedirectResponse("/login" + (f"?next={quote(nxt)}" if nxt != "/" else ""))

    def _safe_next(nxt: str) -> str:
        if re.fullmatch(r"/\?test=[a-z]+", nxt or ""):
            return nxt
        return nxt if nxt in ("/", "/kite/login", "/setup", "/summary", "/trades", "/ideas", "/lab") else "/"

    @app.get("/login", response_class=HTMLResponse)
    def login_form(next: str = "/"):
        from html import escape
        return ('<!doctype html><meta name="viewport" content="width=device-width,initial-scale=1">'
                '<body style="font-family:system-ui;background:#0e1116;color:#e6e6e6;display:grid;place-items:center;height:100vh">'
                '<form method="post" action="/login"><h3>Vriddhi</h3><input type="password" name="pw" autofocus '
                f'style="padding:10px;font-size:16px"><input type="hidden" name="next" value="{escape(_safe_next(next))}"> '
                '<button style="padding:10px">Open</button></form>')

    @app.post("/login")
    async def login_post(request: Request):
        form = dict(x.split("=", 1) for x in (await request.body()).decode().split("&") if "=" in x)
        from urllib.parse import unquote_plus
        if password and hmac.compare_digest(unquote_plus(form.get("pw", "")), password):
            r = RedirectResponse(_safe_next(unquote_plus(form.get("next", "/"))), status_code=303)
            r.set_cookie("vt", _cookie(password), httponly=True, samesite="strict", max_age=30 * 86400)
            return r
        return RedirectResponse("/login", status_code=303)

    @app.get("/health")
    def health():
        e = get_engine()
        return {"ok": True, "mode": e.mode if e else None}

    @app.get("/", response_class=HTMLResponse)
    def desk():
        # never kept by the phone: after an update the app always shows the new desk
        return HTMLResponse((ROOT / "live_template.html").read_text(), headers={"Cache-Control": "no-store"})

    @app.get("/ideas", response_class=HTMLResponse)
    def ideas_page():
        return HTMLResponse((ROOT / "ideas_template.html").read_text(), headers={"Cache-Control": "no-store"})

    @app.get("/api/ideas")
    def ideas_api(day: str = ""):
        import pravin_journal as J
        import pravin_trades as TR
        d = day if re.fullmatch(r"\d{4}-\d{2}-\d{2}", day or "") else datetime.now(IST).date().isoformat()
        e = get_engine()
        rows = e.ideas(datetime.fromisoformat(d + "T12:00:00+05:30")) if e is not None and e.mode == "live" and \
            d == datetime.now(IST).date().isoformat() else TR.ideas(J.connect(), d)
        return JSONResponse(json.loads(json.dumps({"day": d, "ideas": rows}, default=float)))

    @app.get("/api/state")
    def state():
        e = get_engine()
        return JSONResponse(json.loads(json.dumps(e.state() if e else {"mode": "idle"}, default=float)))

    @app.post("/api/alerts/{aid}/{action}")
    def act(aid: str, action: str):
        e = get_engine()
        try:
            return {"message": e.act(aid, action) if e else "Not running."}
        except Exception as ex:
            print("alert action failed:", repr(ex))
            return {"message": f"Not recorded: {ex}"}

    @app.post("/api/replay/{cmd}")
    def replay_ctl(cmd: str, x: float = 60.0):
        e = get_engine()
        if not e or e.mode != "replay":
            return {"message": "Only in replay mode."}
        if cmd == "pause":
            e.paused = True
        elif cmd == "resume":
            e.paused = False
        elif cmd == "speed":
            e.speed = max(1.0, min(600.0, x))
        return {"paused": e.paused, "speed": e.speed}

    @app.websocket("/ws")
    async def ws(sock: WebSocket):
        if password and sock.cookies.get("vt") != _cookie(password):
            await sock.close(code=4401)
            return
        await sock.accept()
        try:
            while True:
                e = get_engine()
                await sock.send_text(json.dumps(e.state() if e else {"mode": "idle"}, default=float))
                await asyncio.sleep(1)
        except (WebSocketDisconnect, RuntimeError):
            return

    @app.get("/manifest.webmanifest")
    def manifest():
        return JSONResponse(MANIFEST, media_type="application/manifest+json")

    @app.get("/sw.js")
    def service_worker():
        from fastapi.responses import Response
        return Response(SERVICE_WORKER, media_type="application/javascript", headers={"Cache-Control": "no-cache"})

    for _name in ("icon-192.png", "icon-512.png", "icon-maskable-512.png", "apple-touch-icon.png"):
        def _icon(name=_name):
            from fastapi.responses import FileResponse
            return FileResponse(ROOT / name, media_type="image/png", headers={"Cache-Control": "max-age=604800"})
        app.add_api_route(f"/{_name}", _icon, methods=["GET"])

    @app.get("/setup", response_class=HTMLResponse)
    def setup_page():
        import pravin_setup as S
        return setup_html(S.load())

    @app.get("/api/setup")
    def setup_state():
        import pravin_setup as S
        return JSONResponse(json.loads(json.dumps(S.load(), default=str)))

    @app.post("/api/setup/run")
    def setup_run():
        import pravin_setup as S
        from pravin_kite import load_token
        if load_token() is None:
            return RedirectResponse("/kite/login", status_code=303)
        S.start_background(_setup_notifier())
        return RedirectResponse("/setup", status_code=303)

    @app.get("/trades", response_class=HTMLResponse)
    def trades_page(msg: str = ""):
        import pravin_journal as J
        import pravin_trades as TR
        return HTMLResponse(TR.page_html(J.connect(), msg), headers={"Cache-Control": "no-store"})

    @app.post("/api/trades/{sid}/{action}")
    async def trades_action(sid: str, action: str, request: Request):
        from urllib.parse import parse_qs, quote

        import pravin_journal as J
        import pravin_trades as TR
        form = {k: v[0] for k, v in parse_qs((await request.body()).decode()).items()}
        e = get_engine()
        fill = None
        try:
            fill = float(form["fill"].replace(",", "")) if form.get("fill") else None
        except ValueError:
            fill = None
        try:
            if action in ("took", "skip"):
                if e is not None and any(r.id == sid for r in e.alerts):
                    msg = e.act(sid, action, fill)             # keeps the desk's buttons in step
                else:
                    msg = TR.decide(J.connect(), sid, action, fill=fill)
            elif action == "reason":
                msg = TR.set_reason(J.connect(), sid, form.get("reason", ""))
            elif action == "close":
                try:
                    px = float(form.get("exit", "").replace(",", ""))
                except ValueError:
                    px = None
                if px is None:
                    msg = "Please enter a number."
                else:
                    msg = TR.close_mine(J.connect(), sid, px, form.get("notes", ""))
                    if e is not None and msg.startswith("Recorded"):
                        e.mark_closed(sid, px)
            elif action == "edit":                       # correct your buy / sell price, or take the exit back off
                def num(k):
                    v = (form.get(k) or "").replace(",", "").strip()
                    return float(v) if v else None
                try:
                    buy, sell = num("buy"), num("sell")
                except ValueError:
                    msg = "Please enter numbers."
                else:
                    msg = TR.edit_mine(J.connect(), sid, buy, sell, clear_exit=form.get("clear") == "1")
            elif action == "untake":
                msg = TR.untake(J.connect(), sid)
                rec = next((r for r in e.alerts if r.id == sid), None) if e is not None else None
                if rec is not None and msg.startswith("Undone"):
                    rec.status = "open"
            else:
                msg = "Unknown action."
        except Exception as ex:                          # say what went wrong instead of a blank server error
            PB.note("trade action failed", ex)
            msg = f"Not recorded: {ex}"
        if request.headers.get("x-desk") == "1":         # the desk's own buttons want the message, not a page
            return JSONResponse({"message": msg})
        return RedirectResponse(f"/trades?msg={quote(msg)}", status_code=303)

    @app.get("/lab", response_class=HTMLResponse)
    def lab_page():
        from html import escape

        import pravin_lab as LAB
        parts = []
        reports = (("lab", "the lab"), ("deep", "the deep search"), ("edges", "the known-edges test"),
                   ("flow", "the positioning test"), ("confluence", "the confluence test"),
                   ("oi", "the intraday OI test"), ("premium", "the real-premium option test"),
                   ("regimes", "the expiry straddle by market type"))
        for kind, label in reports:
            for iid in ("NIFTY50", "BANKNIFTY"):
                f = LAB.RESULTS_DIR / f"{kind}_{iid}.md"
                parts.append(f"<pre style='white-space:pre-wrap;font-size:13px'>{escape(f.read_text())}</pre>"
                             if f.exists() else f"<p>{iid}: {label} has not run yet.</p>")
        return ("<!doctype html><meta name='viewport' content='width=device-width,initial-scale=1'><title>Vriddhi lab</title>"
                "<body style='font-family:system-ui;background:#0e1116;color:#e6e6e6;padding:16px;max-width:1100px;margin:auto'>"
                "<p><a style='color:#9ab' href='/'>← Live desk</a></p><h2>Strategy lab</h2>" + "".join(parts))

    @app.get("/summary", response_class=HTMLResponse)
    def summary():
        f = ROOT / "dashboard.html"
        if not f.exists():
            return ("<h3 style='font-family:system-ui'>The summary page has not been built yet. "
                    "It is built at 8:50 every trading morning, and once at the end of the first-day setup.</h3>")
        return f.read_text()

    @app.get("/kite/login")
    def kite_login():
        k = (kite_factory or _kite_noauth)()
        return RedirectResponse(k.login_url())

    @app.get("/kite/callback", response_class=HTMLResponse)
    def kite_callback(request_token: str = "", status: str = ""):
        from pravin_kite import load_env, save_token
        if status != "success" or not request_token:
            return "<h3>Zerodha login was not completed.</h3>"
        k = (kite_factory or _kite_noauth)()
        sess = k.generate_session(request_token, api_secret=load_env().get("KITE_API_SECRET"))
        save_token(sess["access_token"])
        import pravin_setup as S
        started = S.load().get("state") == "not_started" and S.start_background(_setup_notifier())
        extra = ("<p>First time: Vriddhi is now setting itself up with your Zerodha data (about 15–30 minutes). "
                 "<a href='/setup'>Watch the Setup page</a>; Telegram tells you when it is done.</p>" if started else
                 "<p><a href='/'>Open the live desk</a> · <a href='/setup'>Setup</a></p>")
        return ("<!doctype html><meta name='viewport' content='width=device-width,initial-scale=1'>"
                "<body style='font-family:system-ui;background:#0e1116;color:#e6e6e6;padding:24px'>"
                "<h3>✅ Logged in to Zerodha for today.</h3>" + extra)

    return app


PWA_PATHS = ("/manifest.webmanifest", "/sw.js", "/icon-192.png", "/icon-512.png", "/icon-maskable-512.png",
             "/apple-touch-icon.png")
MANIFEST = {
    "name": "Vriddhi", "short_name": "Vriddhi", "description": "Your private NIFTY / BANKNIFTY trading desk",
    "start_url": "/", "scope": "/", "display": "standalone", "orientation": "any",
    "background_color": "#0e1116", "theme_color": "#0e1116",
    "icons": [{"src": "/icon-192.png", "sizes": "192x192", "type": "image/png"},
              {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png"},
              {"src": "/icon-maskable-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"}],
    "shortcuts": [{"name": "Trades", "url": "/trades"}, {"name": "Zerodha login", "url": "/kite/login"},
                  {"name": "Summary", "url": "/summary"},
                  {"name": "Lab", "url": "/lab"}],
}
# The app shell only: live numbers always come from the server, never from a cache.
SERVICE_WORKER = """
const OFFLINE = `<!doctype html><meta name=viewport content="width=device-width,initial-scale=1">
<body style="font-family:system-ui;background:#0e1116;color:#e6e6e6;padding:24px">
<h3>Can't reach your Vriddhi server</h3><p>Is Tailscale switched on? Then pull down to retry.</p>
<p>Nothing shown here is live: Vriddhi never shows old prices as if they were current.</p>`;
self.addEventListener("install", e => self.skipWaiting());
self.addEventListener("activate", e => e.waitUntil(self.clients.claim()));
self.addEventListener("fetch", e => {
  if (e.request.mode !== "navigate") return;          // API, websocket, images: straight to the network
  e.respondWith(fetch(e.request).catch(() => new Response(OFFLINE, {headers: {"content-type": "text/html"}})));
});
"""


def _setup_notifier():
    import pravin_notify as NT
    n = NT.from_env()
    if not n:
        return None
    return lambda text: n.notify(text, loud=True, key=f"setup-{datetime.now(IST):%Y%m%d%H%M}", force=True)


SETUP_ICON = {"pass": "✅", "warn": "⚠️", "fail": "❌", "check": "👀", "skipped": "⏭", "waiting": "⏳", "running": "⏳"}


def setup_html(st: dict) -> str:
    """The Setup page: one row per step; refreshes itself while the setup runs."""
    from html import escape
    state = st.get("state", "not_started")
    head = {"not_started": "Not started. It starts by itself after your first Zerodha login.",
            "running": "Running… this page refreshes every 5 seconds.",
            "done": "Done. Check the two 👀 rows against Kite once; ⚠️ rows are explained.",
            "failed": "Something failed (❌). The row says why; fix it and press Run again."}.get(state, state)
    rows = "".join(
        f"<tr><td>{SETUP_ICON.get(x.get('status'), '•')}</td><td><b>{escape(x.get('name', ''))}</b></td>"
        f"<td>{escape(str(x.get('detail', '')))}</td></tr>" for x in st.get("steps", []))
    button = ("" if state == "running" else
              "<form method='post' action='/api/setup/run'><button style='padding:10px 16px;font-size:15px'>"
              f"{'Run setup' if state == 'not_started' else 'Run setup again'}</button></form>")
    refresh = "<meta http-equiv='refresh' content='5'>" if state == "running" else ""
    return ("<!doctype html><meta name='viewport' content='width=device-width,initial-scale=1'>" + refresh +
            "<title>Vriddhi setup</title><body style='font-family:system-ui;background:#0e1116;color:#e6e6e6;"
            "padding:16px;max-width:900px;margin:auto'><p><a style='color:#9ab' href='/'>← Live desk</a></p>"
            f"<h2>First-day setup</h2><p>{escape(head)}</p>"
            "<table style='border-collapse:collapse;width:100%'>" + rows.replace(
                "<td>", "<td style='border-top:1px solid #2a2f38;padding:8px;vertical-align:top'>") +
            "</table><br>" + button)


def _kite_noauth():
    from kiteconnect import KiteConnect

    from pravin_kite import load_env
    return KiteConnect(api_key=load_env()["KITE_API_KEY"])


def main(argv=None):
    import argparse

    import uvicorn
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--replay", action="store_true", help="play a demo day at speed (no Zerodha needed)")
    ap.add_argument("--speed", type=float, default=60.0)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8000)
    a = ap.parse_args(argv)
    holder = {"engine": None}
    app = create_app(lambda: holder["engine"])

    from pravin_kite import load_env
    has_kite = bool(load_env().get("KITE_API_KEY"))

    @app.on_event("startup")
    async def start():
        if a.replay or not has_kite:                  # no Zerodha yet: the demo day keeps the desk alive
            e, ticks = replay_engine(speed=a.speed)
            holder["engine"] = e
            asyncio.create_task(run_replay(e, ticks))
        if not a.replay:                              # the scheduled jobs always run on the server
            asyncio.create_task(live_supervisor(holder, provider="kite" if has_kite else "fixture", live=has_kite))
    uvicorn.run(app, host=a.host, port=a.port)


def live_ready(setup_mod, store=None) -> bool:
    """The live desk needs the levels' history first: on a first login mid-session it waits for the
    setup's download instead of starting with empty levels and staying that way all day."""
    from pravin_kite import DEFAULT_INSTRUMENTS, LocalStore
    if setup_mod.load().get("state") == "running":
        return False
    store = store or LocalStore()
    try:
        return all(len(store.load(iid, "day")) >= 2 for iid in DEFAULT_INSTRUMENTS)
    except Exception:
        return False


def context_panel(now: datetime, news_db: Path | None = None, events_path: Path | None = None,
                  global_path: Path | None = None, is_session=None) -> dict:
    """Events for today (or the next session when the market is shut), the last 6 hours of
    medium/high-impact headlines, and the overnight global markets summary."""
    import pravin_brief as PB
    import pravin_events as EV
    import pravin_global as G
    import pravin_news as N
    if is_session is None:
        from pravin_schedule import trading_calendar
        is_session = trading_calendar().is_session
    day = now.date()
    if not is_session(day) or now.time() >= time(15, 30):
        day += timedelta(days=1)
        while not is_session(day):
            day += timedelta(days=1)
    ep = events_path or EV.EVENTS
    events = [{"line": EV.line(e), "impact": e["impact"], "note": e.get("note", ""),
               "pause": [e["pause"][0].strftime("%H:%M"), e["pause"][1].strftime("%H:%M")] if e.get("pause") else None}
              for e in EV.for_day(day, is_session, ep)]
    cal = PB.calendar_status(ep, now.date())
    news = []
    db = news_db or N.DB_PATH
    if db.exists():
        con = N.connect(db)
        try:
            for r in N.latest(con, hours=6, min_impact="medium", now=now)[:40]:
                t = r.get("published_utc") or r.get("ingested_utc")
                try:
                    at = datetime.fromisoformat(t).astimezone(IST).strftime("%H:%M")
                except (TypeError, ValueError):
                    at = ""
                news.append({"title": r["title"], "publisher": r["publisher"], "link": r.get("link"), "at": at,
                             "impact": r["impact"], "bias": r.get("bias"), "reasons": r.get("reasons"),
                             "results": "results" in (r.get("reasons") or "")})
        finally:
            con.close()
        news.sort(key=lambda x: x["at"], reverse=True)
    gl = G.load(global_path) if global_path else G.load()
    return {"day": day.isoformat(), "events": events, "news": news[:12],
            "calendar": {"checked": cal.get("checked"), "detail": cal.get("detail")},
            "global": {"tone": gl.get("tone"), "as_of": gl.get("as_of"), "shocks": gl.get("shocks", []),
                       "items": [{k: i.get(k) for k in ("name", "value", "change", "unit", "effect", "stale", "date")}
                                 for i in gl.get("items", [])]} if gl else None}


def _straddle_step(kite, cal, events) -> tuple[list[tuple], bool]:
    """One check of the paper expiry straddle (runs in a worker thread with its own journal connection)."""
    import pravin_journal as J
    import pravin_straddle as SD
    st = SD.load()
    now = datetime.now(IST)
    con = J.connect()
    try:
        msgs = SD.step(kite, now, cal, events, st, con)
    finally:
        con.close()
    SD.save(st)
    return msgs, SD.active(cal, now, st)


def _poll_news() -> list[dict]:
    """Fetch every news feed once and return the last hour's high-impact headlines (runs in a worker thread)."""
    import pravin_news as N
    con = N.connect()
    try:
        N.fetch_all(con)
        return N.latest(con, hours=1, min_impact="high")
    finally:
        con.close()


def desk_check(e, now: datetime) -> str:
    """The desk checks itself at the end of the day, so you don't have to find the problems.
    Lists only what needs attention; forward it to Claude if anything looks wrong."""
    import pravin_scorecard as SC
    day = now.date()
    issues, good = [], []
    first = getattr(e, "first_tick", None)
    if first is None:
        issues.append("No live prices today at all: was the Zerodha login done?")
    elif first.time() > time(9, 25):
        issues.append(f"The desk went live only at {first:%H:%M} (Zerodha login). Cards before that were missed.")
    else:
        good.append(f"live from {first:%H:%M}")
    gaps = getattr(e, "feed_gaps", [])
    if gaps:
        worst = max(gaps, key=lambda g: g[1])
        issues.append(f"Live prices stopped {len(gaps)} time(s); the longest was {worst[1] / 60:.0f} min from {worst[0]:%H:%M}.")
    else:
        good.append("no feed gaps")
    cards = [r for r in e.alerts if r.kind == "setup" and r.data and r.data.get("side")
             and datetime.fromisoformat(r.at).astimezone(IST).date() == day]
    sent = [r for r in cards if r.status != "missed"]
    v = Counter((r.data.get("verdict") or {}).get("emoji", "?") for r in sent)
    good.append(f"{len(sent)} cards sent ({v.get('🟢', 0)} 🟢 · {v.get('🟡', 0)} 🟡 · {v.get('🔴', 0)} 🔴)")
    unmarked = [r for r in sent if r.status == "open"]
    if unmarked:
        issues.append(f"{len(unmarked)} card(s) not marked as taken or skipped: mark them on the ideas tab so the "
                      "scorecard can learn from your choices.")
    rows = [{"created_at": r.at, "instrument": r.iid} for r in cards]
    for iid, w in e.watchers.items():
        try:
            bars = w.builder.frame()
            if bars.index.tz is None:
                bars = bars.tz_localize(IST)
            for line in SC.big_moves(bars, rows, iid):
                issues.append("Missed move: " + line.strip())
        except Exception as ex:
            PB.note("desk check: moves failed", ex)
        st = [h for h in w.stance.history]
        flips = sum(1 for h in st if h.new in ("LONG_BIAS", "SHORT_BIAS", "NEUTRAL"))
        if flips >= 4:
            issues.append(f"{w.name}: the stance changed {flips} times (choppy day).")
    probs = PB.today(day)
    if probs:
        kinds = Counter(p[1] for p in probs)
        issues.append("Errors the desk recovered from: " + ", ".join(f"{k} x{n}" for k, n in kinds.most_common(5))
                      + ". Forward this to Claude.")
    L = [f"🩺 Desk check, {now:%a %d %b}: " + ("all clear" if not issues else f"{len(issues)} thing(s) to look at")]
    L.append("✅ " + " · ".join(good))
    L += ["⚠️ " + x for x in issues]
    if issues:
        L.append("If anything here looks wrong, forward this message to Claude.")
    return "\n".join(L)


FEED_RESTART_AFTER_S = 60          # after the 2-minute "no prices" alert, wait this long, then reconnect
FEED_RESTARTS_PER_DAY = 3
FEED_RESTART_GAP_MIN = 10


def last_session_of_week_(d, is_session) -> bool:
    return is_session(d) and not any(is_session(d + timedelta(days=k)) for k in range(1, 5 - d.weekday()))


def feed_recover(kite, tg, url: str, now: datetime, state_file: Path | None = None, exit_fn=None) -> str:
    """The live feed has been silent for 3 minutes in market hours. A stale Zerodha login → ask you to log in.
    Otherwise restart the desk (systemd brings it back in 5 seconds; it catches up and reconnects).
    At most 3 times a day, 10 minutes apart, so a real outage can't loop."""
    import json
    import os
    state_file = state_file or (ROOT / "data" / "feed_restarts.json")
    try:
        st = json.loads(state_file.read_text())
    except (OSError, ValueError):
        st = {}
    day = now.date().isoformat()
    if st.get("day") != day:
        st = {"day": day, "count": 0, "last": None}
    if st.get("last") and (now - datetime.fromisoformat(st["last"])).total_seconds() < FEED_RESTART_GAP_MIN * 60:
        return "waiting"
    if st["count"] >= FEED_RESTARTS_PER_DAY:
        if not st.get("gave_up") and tg:
            tg.notify("🔴 Live prices keep stopping and 3 automatic reconnects didn't fix it. Log in to Zerodha again: "
                      f"{url}/kite/login . If that doesn't help, tell Claude.", loud=True, key=f"feed-gaveup-{day}")
        st["gave_up"] = True
        state_file.parent.mkdir(parents=True, exist_ok=True)
        state_file.write_text(json.dumps(st))
        return "gave up"
    st["last"] = now.isoformat()
    try:
        if kite is not None:
            kite.profile()                             # a cheap call: fails if the Zerodha login is no longer valid
    except Exception as ex:
        if "token" in type(ex).__name__.lower() or "token" in str(ex).lower():
            state_file.parent.mkdir(parents=True, exist_ok=True)
            state_file.write_text(json.dumps(st))
            if tg:
                tg.notify(f"🔴 Live prices stopped because the Zerodha login is no longer valid. Log in again: "
                          f"{url}/kite/login", loud=True, key=f"feed-token-{now:%Y%m%d%H}")
            return "login"
    st["count"] += 1
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(json.dumps(st))
    if tg:
        tg.notify(f"🔁 Live prices stopped. Restarting the desk to reconnect ({st['count']} of {FEED_RESTARTS_PER_DAY} "
                  f"today); it should be back within a minute.", loud=False, key=f"feed-restart-{now:%Y%m%d%H%M}")
    print("feed silent: restarting the desk to reconnect", flush=True)
    (exit_fn or os._exit)(75)                          # systemd: Restart=always
    return "restart"


async def live_supervisor(holder: dict, provider: str = "kite", live: bool = True):
    """Runs the scheduled jobs at exact minutes and (with Zerodha) starts the live feed once logged in."""
    import subprocess
    import sys

    import pravin_events as EV
    import pravin_notify as NT
    import pravin_setup as S
    from pravin_kite import load_env, load_token
    from pravin_schedule import trading_calendar
    cal, done, tg = trading_calendar(), set(), NT.from_env()
    retry_at: dict = {}
    url = load_env().get("VRIDDHI_URL", "").rstrip("/")
    last_news = None
    import pravin_health as H  # tells you when something quietly stops working
    health = H.Health((lambda text, key: tg.notify(text, loud=True, key=key)) if tg else None)
    health.started(datetime.now(IST), cal.is_session(datetime.now(IST).date()))
    S.clear_interrupted()                                # a restart mid-setup leaves "running" behind
    while True:
        now = datetime.now(IST)
        if live and load_token() and S.load().get("state") == "not_started":
            S.start_background(_setup_notifier())         # logged in but never set up (e.g. a restart)
        if f"holidays-{now.date()}" not in done:
            done.add(f"holidays-{now.date()}")
            gap = holiday_gap(now.date())
            if gap and tg:
                tg.notify(gap, loud=False, key=f"holidays-{now.date():%Y%m}")
        for job in due_jobs(now, done, cal.is_session):
            if job == "login":
                if live and load_token() is None and tg:
                    tg.notify(f"🔑 Log in to Zerodha for today: {url}/kite/login", loud=True, key=f"login-{now.date()}")
            elif job == "live":
                pass                                   # handled below, as soon as a token exists
            elif job == "events":
                import pravin_brief as PB
                msg = EV.morning_message(now.date(), EV.for_day(now.date(), cal.is_session),
                                         PB.calendar_status(EV.EVENTS, now.date()))
                if msg and tg:
                    tg.notify(msg, loud=False, key=f"events-{now.date()}")
            else:
                await asyncio.to_thread(subprocess.run, [sys.executable, "pravin_schedule.py", "run", job,
                                                         "--provider", provider], cwd=ROOT)
        market = live and cal.is_session(now.date()) and time(9, 10) <= now.time() < time(15, 31)
        cur = holder["engine"]
        if live and not market and cur is None and live_ready(S):
            try:                                       # market closed: show the last session instead of an empty desk
                if load_token() and cal.is_session(now.date()) and now.time() >= time(15, 31):
                    await asyncio.to_thread(subprocess.run, [sys.executable, "pravin_kite.py", "fetch", "--years", "0.02"],
                                            cwd=ROOT)        # today's candles first, so the review is today
                holder["engine"] = await asyncio.to_thread(last_session_engine)
            except Exception as ex:
                print("last-session view failed:", ex)
        if market and (cur is None or cur.mode == "review") and load_token() and live_ready(S) \
                and now >= retry_at.get("live", now):
            retry_at["live"] = now + timedelta(minutes=5)   # a failed start is retried every 5 minutes, not every 20 s
            try:
                e, routes = await asyncio.to_thread(live_engine, tg, True)
                earlier = await asyncio.to_thread(todays_bars, e.kite, routes, datetime.now(IST))
                n = await asyncio.to_thread(e.catch_up, earlier)
                e.events = EV.for_day(now.date(), cal.is_session)
                holder["engine"] = e
                if n:
                    t_ = datetime.now(IST)
                    k_ = sum(1 for r in e.alerts if r.kind == "setup" and r.status == "missed")
                    line = (f"⏪ Desk started at {t_:%H:%M}: {k_} earlier idea{'s' if k_ != 1 else ''} from today "
                            f"{'are' if k_ != 1 else 'is'} on the Today's trade ideas tab (not sent again; don't chase "
                            f"them). Live alerts from now." if k_ else f"⏪ Desk started at {t_:%H:%M}. Live alerts from now.")
                    e._notice(None, t_, "info", "⏪ Desk started", line[2:], telegram=False,
                              nid=f"catchup-{t_:%Y%m%d%H%M}", loud=False)
                    if tg:
                        tg.notify(line, loud=False, key=f"catchup-{t_:%Y%m%d%H%M}")
                start_live_feed(e, routes, load_env()["KITE_API_KEY"], load_token())
            except Exception as ex:
                if tg:
                    tg.notify(f"🛠 Live desk could not start: {str(ex)[:150]}", loud=False, key=f"livefail-{now:%Y%m%d%H}")
        cur = holder["engine"]
        sd_active = False
        if market and cur is not None and cur.mode == "live" and getattr(cur, "kite", None) is not None:
            try:                                       # the paper expiry straddle: open at 09:20, stops, 15:15
                sd_msgs, sd_active = await asyncio.to_thread(_straddle_step, cur.kite, cal, getattr(cur, "events", None) or [])
                for m in sd_msgs:
                    cur.external_notice(*m)
            except Exception as ex:
                PB.note("straddle step failed", ex)
        if market and cur is not None and cur.mode == "live" and (last_news is None or (now - last_news).total_seconds() >= 120):
            last_news = now                            # sudden news: every 2 minutes during the session
            try:
                cur.on_news(await asyncio.to_thread(_poll_news), datetime.now(timezone.utc))
                health.note_news(True, now)
            except Exception as ex:
                health.note_news(False, now)
                PB.note("news check failed", ex)
        try:
            health.check(now, cal.is_session(now.date()), bool(live and load_token()), holder["engine"], market)
            if holder["engine"] is not None:
                holder["engine"].health = health.snapshot()
        except Exception as ex:
            PB.note("health check failed", ex)
        eng = holder["engine"]
        if market and eng is not None and eng.mode == "live" and health.feed_down and health.feed_down_since \
                and (now - health.feed_down_since).total_seconds() >= FEED_RESTART_AFTER_S and now.time() < time(15, 15):
            await asyncio.to_thread(feed_recover, getattr(eng, "kite", None), tg, url, now)
        if live and eng is not None and eng.mode == "live" and time(15, 22) <= now.time() < time(15, 31) \
                and f"deskcheck-{now.date()}" not in done:
            done.add(f"deskcheck-{now.date()}")
            try:
                text = desk_check(eng, now)
                print(text, flush=True)
                if tg:
                    tg.notify(text, loud=False, key=f"deskcheck-{now.date()}")
            except Exception as ex:
                PB.note("desk check failed", ex)
        if live and now.time() >= time(15, 50) and last_session_of_week_(now.date(), cal.is_session) \
                and f"scorecard-{now.date()}" not in done:
            done.add(f"scorecard-{now.date()}")
            await asyncio.to_thread(subprocess.run, [sys.executable, "pravin_scorecard.py", "scorecard", "--telegram"],
                                    cwd=ROOT)
        if live and not market and holder["engine"] is not None and holder["engine"].mode == "live" \
                and now.time() >= time(15, 31):
            stop_live_feed(holder["engine"])           # the old feed must not keep running into tomorrow
            holder["engine"] = None
        await asyncio.sleep(5 if sd_active else 20)    # every 5 seconds while the paper straddle is open


if __name__ == "__main__":
    main()
