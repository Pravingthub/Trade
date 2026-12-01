"""Tick recording and APPROXIMATE order flow (delta), from Kite's full-mode feed.

Kite sends frequent snapshots (last price, cumulative volume, best bid/ask, total
pending buy/sell quantity), not every exchange trade tagged buyer/seller. So delta
here is an approximation, classified per volume increment:
  traded at/above the previous best ask  -> buyer-initiated
  traded at/below the previous best bid  -> seller-initiated
  in between                              -> tick rule (up = buy, down = sell, same = previous side)
Per 5-minute bar: buy volume, sell volume, delta, cumulative delta, and order-book
imbalance (pending buy vs sell quantity). Recorded from day one so the effect on
setups can be TESTED after a few months; until then it is shown as context only.
"""
from __future__ import annotations

import csv
import gzip
from collections import defaultdict
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
TICK_DIR = ROOT / "data" / "ticks"
FIELDS = ["ts", "price", "volume", "bid", "ask", "buy_qty", "sell_qty", "oi"]


def flatten(t: dict) -> dict:
    d = t.get("depth") or {}
    bid = (d.get("buy") or [{}])[0].get("price") or None
    ask = (d.get("sell") or [{}])[0].get("price") or None
    ts = t.get("exchange_timestamp") or t.get("last_trade_time") or datetime.now()
    return {"ts": ts.isoformat() if hasattr(ts, "isoformat") else str(ts), "price": t.get("last_price"),
            "volume": t.get("volume_traded"), "bid": bid, "ask": ask, "buy_qty": t.get("total_buy_quantity"),
            "sell_qty": t.get("total_sell_quantity"), "oi": t.get("oi")}


class Recorder:
    """Appends ticks to data/ticks/<date>_<name>.csv.gz (one file per instrument per day)."""

    def __init__(self, path: Path = TICK_DIR):
        self.path = path

    def write(self, name: str, tick: dict) -> None:
        row = flatten(tick)
        self.path.mkdir(parents=True, exist_ok=True)
        f = self.path / f"{row['ts'][:10]}_{name}.csv.gz"
        new = not f.exists()
        with gzip.open(f, "at", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=FIELDS)
            if new:
                w.writeheader()
            w.writerow(row)

    def read(self, day: str, name: str) -> list[dict]:
        f = self.path / f"{day}_{name}.csv.gz"
        if not f.exists():
            return []
        with gzip.open(f, "rt") as fh:
            return list(csv.DictReader(fh))


def _num(row: dict, key: str) -> float | None:
    v = row.get(key)
    return float(v) if v not in (None, "", "None") else None


def classify(rows: list[dict]) -> list[tuple[str, float, str]]:
    """(timestamp, volume increment, 'buy'|'sell') for each volume change."""
    out, prev, side = [], None, "buy"
    for r in rows:
        price, vol = _num(r, "price"), _num(r, "volume")
        if prev is not None and vol is not None and prev["volume"] is not None and vol > prev["volume"]:
            dv = vol - prev["volume"]
            if prev["ask"] is not None and price >= prev["ask"]:
                side = "buy"
            elif prev["bid"] is not None and price <= prev["bid"]:
                side = "sell"
            elif price > prev["price"]:
                side = "buy"
            elif price < prev["price"]:
                side = "sell"
            out.append((r["ts"], dv, side))
        prev = {"price": price, "volume": vol, "bid": _num(r, "bid"), "ask": _num(r, "ask")}
    return out


def bars(rows: list[dict], minutes: int = 5) -> list[dict]:
    """5-minute order-flow bars with cumulative delta and closing book imbalance."""
    agg = defaultdict(lambda: {"buy": 0.0, "sell": 0.0})
    for ts, dv, side in classify(rows):
        t = datetime.fromisoformat(ts)
        key = t.replace(minute=t.minute - t.minute % minutes, second=0, microsecond=0)
        agg[key][side] += dv
    last_book = {}
    for r in rows:
        if r.get("buy_qty") not in (None, "", "None") and r.get("sell_qty") not in (None, "", "None"):
            t = datetime.fromisoformat(r["ts"])
            key = t.replace(minute=t.minute - t.minute % minutes, second=0, microsecond=0)
            last_book[key] = (float(r["buy_qty"]), float(r["sell_qty"]))
    out, cum = [], 0.0
    for k in sorted(set(agg) | set(last_book)):
        b, s = agg[k]["buy"], agg[k]["sell"]
        cum += b - s
        bq, sq = last_book.get(k, (0.0, 0.0))
        out.append({"start": k.isoformat(), "buy": b, "sell": s, "delta": b - s, "cum_delta": cum,
                    "imbalance": (bq - sq) / (bq + sq) if bq + sq else None})
    return out


def confirmation(of_bars: list[dict], direction: int) -> str:
    """One line for an alert: are buyers (or sellers) behind the breakout bar?"""
    if len(of_bars) < 2:
        return "Order flow: not enough recorded ticks yet."
    last, prev = of_bars[-1], of_bars[-2]
    rising = last["cum_delta"] > prev["cum_delta"]
    if direction == 1:
        ok = last["delta"] > 0 and rising
        return ("Order flow: buyers behind the breakout (positive delta, cumulative delta rising)." if ok else
                "Order flow: breakout WITHOUT buying pressure (delta not positive); treat with caution.")
    ok = last["delta"] < 0 and not rising
    return ("Order flow: sellers behind the breakdown (negative delta, cumulative delta falling)." if ok else
            "Order flow: breakdown WITHOUT selling pressure (delta not negative); treat with caution.")
