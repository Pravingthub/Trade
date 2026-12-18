"""The checks every trade card gets before it reaches you, asked for on 10 Dec 2026.

Each card used to be judged on its own. These checks look at it against the rest of the picture:
the trend, VWAP, the indicators, the big money, the other index, the candle it came from, the room
to the target and how choppy the index has been. They never stop a card (you asked not to miss
anything); they give it a verdict at the top ("🟢 6 of 8 checks agree") and name every warning.

Separately, a card that is the opposite of an earlier card on the same index that is still running
says so first: exit the earlier one.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

import numpy as np

SHORT = {"NIFTY50": "NIFTY", "BANKNIFTY": "BANKNIFTY"}
OTHER_WINDOW_MIN = 15          # the other index's card counts for this long
CHOP_WINDOW_MIN = 30           # cards on the same index inside this window
CHOP_CARDS = 2                 # this many earlier cards in the window = choppy
CHASE_X = 2.0                  # signal candle this many times the usual candle = chasing
MOVE_PCT = 0.05                # the other index's 15-minute move must be at least this to count


@dataclass
class Card:
    """What is known about an earlier card, for the cross-checks."""
    id: str
    iid: str
    side: str                  # long / short
    at: datetime
    running: bool              # the market has not yet hit its stop or target
    took: bool = False
    label: str = ""            # e.g. "11:30 NIFTY 25,850 CE"


@dataclass
class Verdict:
    passed: int = 0
    total: int = 0
    lines: list = field(default_factory=list)      # ✓ / ✗ per check
    warnings: list = field(default_factory=list)   # ⚠️ lines, shown in full
    reverse: Card | None = None                     # an earlier opposite card on the same index, still running
    trend: bool | None = None                       # with the EMA 21 trend (True), against it (False), unknown
    slope_with: bool | None = None                  # EMA 9 vs 21 agrees with the card (None: unknown)

    @property
    def emoji(self) -> str:
        if not self.total:
            return "⚪"
        r = self.passed / self.total
        return "🟢" if r >= 0.7 else "🟡" if r >= 0.45 else "🔴"

    @property
    def headline(self) -> str:
        word = {"🟢": "strong", "🟡": "mixed", "🔴": "weak", "⚪": "no checks"}[self.emoji]
        trend = ""
        if self.trend and self.slope_with is False:      # 18 Dec: a PE "with the trend" while EMA 9 was above 21
            trend = " · ↪️ closed past EMA 21, but EMA 9/21 still point the other way"
        elif self.trend:
            trend = " · ✅ WITH THE TREND"
        return f"{self.emoji} {self.passed} of {self.total} checks agree: {word}{trend}"

    def as_dict(self) -> dict:
        return {"headline": self.headline, "emoji": self.emoji, "passed": self.passed, "total": self.total, "trend": self.trend,
                "lines": self.lines, "warnings": self.warnings,
                "reverse": None if self.reverse is None else {"id": self.reverse.id, "label": self.reverse.label,
                                                               "took": self.reverse.took}}


def _num(x):
    try:
        x = float(x)
    except (TypeError, ValueError):
        return None
    return None if np.isnan(x) else x


def check(*, iid: str, side: str, at: datetime, entry: float, stop: float, target: float,
          ind: dict | None = None, fut_price: float | None = None, fut_vwap: float | None = None,
          big_money_score: int | None = None, bars=None, earlier: list[Card] | None = None,
          other_move_pct: float | None = None) -> Verdict:
    """All checks for one card. `earlier` = today's earlier cards on BOTH indices."""
    v = Verdict()
    d = 1 if side == "long" else -1
    word = "CE" if d == 1 else "PE"

    def add(ok, yes, no):
        if ok is None:
            return
        v.total += 1
        v.passed += int(bool(ok))
        v.lines.append(("✓ " if ok else "✗ ") + (yes if ok else no))
        if not ok:
            v.warnings.append("⚠️ " + no)

    ind = ind or {}
    close, e21, e9 = _num(ind.get("close")), _num(ind.get("ema21")), _num(ind.get("ema9"))
    # 1. trend: the 5-minute close against EMA 21 (the orange line), with EMA 9 / 21 for the slope
    if close is not None and e21 is not None:
        up = close > e21
        v.trend = up == (d == 1)
        v.slope_with = None if e9 is None else (e9 > e21) == (d == 1)
        slope = "" if e9 is None else (", EMA 9 above 21" if e9 > e21 else ", EMA 9 below 21")
        add(up == (d == 1), f"with the trend (price {'above' if up else 'below'} EMA 21{slope})",
            f"AGAINST THE TREND: a {word} with price {'above' if up else 'below'} EMA 21{slope}")
    # 2. VWAP (futures)
    if fut_price and fut_vwap:
        up = fut_price > fut_vwap
        add(up == (d == 1), f"futures {'above' if up else 'below'} VWAP {fut_vwap:,.0f}",
            f"a {word} with futures {'above' if up else 'below'} VWAP {fut_vwap:,.0f}")
    # 3. indicators
    try:
        import pravin_ind as I
        ok, n, _ = I.agreement(ind, d) if ind else (0, 0, [])
    except Exception:
        ok, n = 0, 0
    if n:
        add(ok * 2 > n, f"indicators {ok}/{n} agree", f"only {ok} of {n} indicators agree")
    # 4. big money
    if big_money_score:
        add(big_money_score > 0, "big money leans your way", "big money leans the other way")
    earlier = [c for c in (earlier or []) if c.at < at]
    other = "BANKNIFTY" if iid == "NIFTY50" else "NIFTY50"
    # 5. the other index: its latest card in the last 15 minutes, else its 15-minute move
    recent = [c for c in earlier if c.iid == other and (at - c.at).total_seconds() <= OTHER_WINDOW_MIN * 60]
    if recent:
        c = max(recent, key=lambda x: x.at)
        same = c.side == side
        add(same, f"{SHORT[other]} agrees ({c.label})",
            f"{SHORT[other]} says the opposite ({c.label}): the two indices disagree")
    elif other_move_pct is not None and abs(other_move_pct) >= MOVE_PCT:
        add((other_move_pct > 0) == (d == 1), f"{SHORT[other]} moving your way ({other_move_pct:+.2f}% in 15 min)",
            f"{SHORT[other]} moving the other way ({other_move_pct:+.2f}% in 15 min)")
    # 6. chasing: the signal candle against the usual candle of the last hour
    if bars is not None and len(bars) >= 6:
        rng = (bars["high"] - bars["low"]).astype(float).to_numpy()
        last, usual = rng[-1], float(np.median(rng[-13:-1]))
        if usual > 0:
            add(last <= CHASE_X * usual, "signal candle normal size",
                f"Late: the signal candle moved {last:,.0f} points, {last / usual:.1f}x a usual candle; a pullback is likely")
    # 7. room to the target
    risk, reward = abs(entry - stop), abs(target - entry)
    if risk > 0:
        add(reward >= risk, f"target {reward / risk:.1f}x the risk",
            f"Next level only {reward:,.0f} points away, against {risk:,.0f} points of risk")
    # 8. choppy: earlier cards on the same index in the last 30 minutes
    mine = [c for c in earlier if c.iid == iid and (at - c.at).total_seconds() <= CHOP_WINDOW_MIN * 60]
    add(len(mine) < CHOP_CARDS, "a clean signal (no recent cards here)",
        f"Choppy: card {len(mine) + 1} on {SHORT.get(iid, iid)} in {CHOP_WINDOW_MIN} minutes")
    # the reversal: an earlier opposite card on this index that is still running
    opp = [c for c in earlier if c.iid == iid and c.side != side and c.running]
    if opp:
        v.reverse = max(opp, key=lambda x: x.at)
        v.warnings.insert(0, f"⚠️ Opposite of the {v.reverse.label} idea, still running: "
                             f"{'EXIT IT FIRST' if v.reverse.took else 'do not hold both'}")
    return v


def text_block(v: Verdict) -> str:
    """The lines that go on top of a card (Telegram and the trade log)."""
    return "\n".join([v.headline, *v.warnings])
