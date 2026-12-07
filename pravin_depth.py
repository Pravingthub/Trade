"""Depth recorder: every live tick WITH 5 levels of market depth, for options and futures.

pravin_ticks.Recorder already keeps the futures' top-of-book ticks (data/ticks/<date>_<name>.csv.gz)
for the desk's approximate order flow. This adds what that file lacks, for a later order-flow and
option-flow test: the at-the-money options, and the full 5-level order book for options and futures.
Zerodha sells no tick history, so this can only be recorded from today on.

What it records, during market hours only, from the same Kite connection the desk already uses:
  - NIFTY 50 and NIFTY BANK index ticks (price only: indices carry no depth)
  - the near-month NIFTY and BANKNIFTY futures, full mode (5 levels of bids and asks)
  - the nearest-expiry NIFTY and BANKNIFTY options, at-the-money +/- 5 strikes, calls and puts,
    full mode. As the index moves, new strikes are added every 5 minutes (old ones are kept).

Where: data/ticks_depth/<date>/ticks.csv.gz (one gzip CSV per day, columns in COLUMNS) plus
instruments.json (what each token is). Days older than KEEP_DAYS are deleted. If the disk gets
below MIN_FREE_GB free, recording stops for the day and says so once; the desk never stops.

Read-only towards the market: it subscribes to prices, it never places or changes orders.

    python pravin_depth.py status            # what has been recorded, and the disk space left
"""
from __future__ import annotations

import argparse
import gzip
import json
import shutil
import threading
from datetime import date, datetime, time, timedelta
from pathlib import Path

from pravin_quant import IST

ROOT = Path(__file__).resolve().parent / "data" / "ticks_depth"
KEEP_DAYS = 150                      # about 7 months of sessions
MIN_FREE_GB = 5.0
STRIKES_EACH_SIDE = 5
UNDERLYINGS = {"NIFTY": {"index": "NIFTY50", "step": 50}, "BANKNIFTY": {"index": "BANKNIFTY", "step": 100}}
FLUSH_SECONDS = 5
OPEN, CLOSE = time(9, 15), time(15, 30)

COLUMNS = (["ts", "token", "ltp", "ltq", "ltt", "volume", "avg_price", "oi", "buy_qty", "sell_qty"]
           + [f"b{i}p" for i in range(1, 6)] + [f"b{i}q" for i in range(1, 6)] + [f"b{i}o" for i in range(1, 6)]
           + [f"a{i}p" for i in range(1, 6)] + [f"a{i}q" for i in range(1, 6)] + [f"a{i}o" for i in range(1, 6)])


def _ts(x) -> str:
    if isinstance(x, datetime):
        return (x if x.tzinfo else x.replace(tzinfo=IST)).astimezone(IST).isoformat(timespec="seconds")
    return "" if x is None else str(x)


def _num(x) -> str:
    if x is None:
        return ""
    if isinstance(x, float):
        return f"{x:.2f}".rstrip("0").rstrip(".") if x != int(x) else str(int(x))
    return str(x)


def row(t: dict, now: datetime) -> list[str]:
    """One Kite tick -> one CSV row (empty cells for what an LTP or index tick does not carry)."""
    d = t.get("depth") or {}
    buy = (d.get("buy") or []) + [{}] * 5
    sell = (d.get("sell") or []) + [{}] * 5
    out = [_ts(t.get("exchange_timestamp") or now), str(t.get("instrument_token", "")), _num(t.get("last_price")),
           _num(t.get("last_traded_quantity")), _ts(t.get("last_trade_time")), _num(t.get("volume_traded")),
           _num(t.get("average_traded_price")), _num(t.get("oi")), _num(t.get("total_buy_quantity")),
           _num(t.get("total_sell_quantity"))]
    for side in (buy, sell):
        lv = side[:5]
        out += [_num(x.get("price")) for x in lv] + [_num(x.get("quantity")) for x in lv] + [_num(x.get("orders")) for x in lv]
    return out


def option_picks(nfo: list[dict], spots: dict[str, float], today: date, each_side: int = STRIKES_EACH_SIDE) -> dict[int, dict]:
    """Nearest-expiry options at the money +/- each_side strikes, per underlying. {token: meta}."""
    out = {}
    for name, u in UNDERLYINGS.items():
        spot = spots.get(u["index"])
        if not spot:
            continue
        rows = [r for r in nfo if r.get("name") == name and r.get("instrument_type") in ("CE", "PE")
                and r.get("segment") == "NFO-OPT" and r.get("expiry") and _d(r["expiry"]) >= today]
        if not rows:
            continue
        exp = min(_d(r["expiry"]) for r in rows)
        atm = round(spot / u["step"]) * u["step"]
        want = {atm + k * u["step"] for k in range(-each_side, each_side + 1)}
        for r in rows:
            if _d(r["expiry"]) == exp and float(r["strike"]) in want:
                out[int(r["instrument_token"])] = {"symbol": r["tradingsymbol"], "kind": "option", "name": name,
                                                   "expiry": exp.isoformat(), "strike": float(r["strike"]),
                                                   "type": r["instrument_type"]}
    return out


def _d(x) -> date:
    return x if isinstance(x, date) and not isinstance(x, datetime) else (x.date() if isinstance(x, datetime) else date.fromisoformat(str(x)[:10]))


class DepthRecorder:
    def __init__(self, root: Path = ROOT, clock=lambda: datetime.now(IST), say=None,
                 keep_days: int = KEEP_DAYS, min_free_gb: float = MIN_FREE_GB, disk=shutil.disk_usage):
        self.root, self.clock, self.say = root, clock, say
        self.keep_days, self.min_free_gb, self.disk = keep_days, min_free_gb, disk
        self.buf: list[list[str]] = []
        self.meta: dict[int, dict] = {}
        self.lock = threading.Lock()
        self.last_flush = clock()
        self.stopped_day: date | None = None
        self.rows_today = 0
        self.day: date | None = None

    # ------------------------------------------------------------------ what each token is
    def describe(self, meta: dict[int, dict]) -> None:
        with self.lock:
            self.meta.update(meta)
            self._write_instruments()

    def _dir(self, d: date) -> Path:
        return self.root / d.isoformat()

    def _write_instruments(self) -> None:
        d = self.clock().astimezone(IST).date()
        p = self._dir(d)
        p.mkdir(parents=True, exist_ok=True)
        (p / "instruments.json").write_text(json.dumps({str(k): v for k, v in sorted(self.meta.items())}, indent=0))

    # ------------------------------------------------------------------ ticks
    def add(self, ticks: list[dict]) -> None:
        now = self.clock().astimezone(IST)
        if not (OPEN <= now.time() < CLOSE) or self.stopped_day == now.date():
            return
        with self.lock:
            for t in ticks:
                if t.get("instrument_token") is not None:
                    self.buf.append(row(t, now))
            if not 0 <= (now - self.last_flush).total_seconds() < FLUSH_SECONDS:
                self._flush(now)

    def flush(self) -> None:
        with self.lock:
            self._flush(self.clock().astimezone(IST))

    def _flush(self, now: datetime) -> None:
        self.last_flush = now
        if not self.buf:
            return
        if self.day != now.date():
            self.day, self.rows_today = now.date(), 0
            self._prune(now.date())
        free_gb = self.disk(str(self.root if self.root.exists() else self.root.parent)).free / 1e9
        if free_gb < self.min_free_gb:
            self.buf.clear()
            self.stopped_day = now.date()
            if self.say:
                self.say(f"🛑 Depth recording stopped for today: only {free_gb:.1f} GB free on the server "
                         f"(it needs {self.min_free_gb:.0f} GB). The desk itself is unaffected.")
            return
        p = self._dir(now.date())
        p.mkdir(parents=True, exist_ok=True)
        f = p / "ticks.csv.gz"
        new = not f.exists()
        with gzip.open(f, "at", compresslevel=6) as g:      # each flush appends a gzip member: still one valid file
            if new:
                g.write(",".join(COLUMNS) + "\n")
            g.write("".join(",".join(r) + "\n" for r in self.buf))
        self.rows_today += len(self.buf)
        self.buf.clear()

    def _prune(self, today: date) -> None:
        if not self.root.exists():
            return
        cut = today - timedelta(days=self.keep_days)
        for d in self.root.iterdir():
            try:
                if d.is_dir() and date.fromisoformat(d.name) < cut:
                    shutil.rmtree(d)
            except ValueError:
                continue


def status(root: Path = ROOT) -> str:
    if not root.exists():
        return "No depth ticks recorded yet."
    days = sorted(d for d in root.iterdir() if d.is_dir())
    size = sum(f.stat().st_size for d in days for f in d.iterdir()) / 1e6
    free = shutil.disk_usage(str(root)).free / 1e9
    last = days[-1] if days else None
    lines = [f"Depth recorder: {len(days)} day(s), {size:,.0f} MB in total, {free:,.1f} GB free on the disk."]
    if last:
        f = last / "ticks.csv.gz"
        n = 0
        if f.exists():
            with gzip.open(f, "rt") as g:
                n = sum(1 for _ in g) - 1
        inst = json.loads((last / "instruments.json").read_text()) if (last / "instruments.json").exists() else {}
        lines.append(f"Last day {last.name}: {n:,} ticks from {len(inst)} instruments, "
                     f"{(f.stat().st_size if f.exists() else 0) / 1e6:,.1f} MB.")
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["status"])
    ap.parse_args(argv)
    print(status())


if __name__ == "__main__":
    main()
