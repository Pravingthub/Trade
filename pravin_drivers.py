"""Live drivers: what is actually moving the index, recomputed on every tick.

For the index on screen:
  * Heavyweights   each top-10 constituent's live change and its contribution in index points
                   (weight% x stock change% x index level / 10,000), weights from NSE's factsheet
  * Breadth        how many of the top 10 are up vs down, and the share of the move they explain
  * Cross-index    NIFTY vs BANKNIFTY: same side of their CPRs, or diverging
  * Futures premium (basis) and India VIX when available
Divergence alerts (each at most once per 30 minutes per index and type):
  * heavyweights pulling against the index move      -> the move is being carried by the rest
  * a move carried mostly by 1-2 stocks               -> narrow, reverses more easily
  * NIFTY and BANKNIFTY on opposite sides of their CPRs
Context only: shown beside every alert, never changes whether a setup triggered.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from datetime import time as _time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
COOLDOWN = timedelta(minutes=60)          # same kind, same index
PER_INDEX_GAP = timedelta(minutes=20)     # any driver alert, same index
MIN_MOVE_PCT = 0.30                       # smaller moves are noise for this purpose
PERSIST = timedelta(seconds=55)           # a condition must hold this long before it fires
RESET_AFTER = timedelta(minutes=15)       # ...and must be gone this long before it can fire again
WINDOW = (_time(9, 20), _time(14, 30))    # no driver alerts outside the trading window


def load_index(index: str) -> dict:
    try:
        return json.loads((ROOT / "vriddhi_config.json").read_text())["index_weights"][index]
    except (OSError, ValueError, KeyError):
        return {"weights": {}, "names": {}, "source": "not loaded"}


@dataclass
class Drivers:
    indices: dict = field(default_factory=lambda: {i: load_index(i) for i in ("NIFTY50", "BANKNIFTY")})
    stocks: dict = field(default_factory=dict)          # symbol -> {"prev": float, "last": float}
    last_alert: dict = field(default_factory=dict)      # (index, kind) -> datetime
    active: dict = field(default_factory=dict)          # (index, kind) -> currently true?
    since: dict = field(default_factory=dict)           # (index, kind) -> when it became true
    fired: dict = field(default_factory=dict)           # (index, kind) -> fired for the current episode
    false_since: dict = field(default_factory=dict)
    cross_told: set = field(default_factory=set)        # (date, configuration) already alerted today
    last_index_alert: dict = field(default_factory=dict)
    simulated: bool = False

    def symbols(self) -> list[str]:
        return sorted({s for x in self.indices.values() for s in x.get("weights", {})})

    def stock_tick(self, symbol: str, price: float, prev_close: float | None = None) -> None:
        s = self.stocks.setdefault(symbol, {"prev": prev_close, "last": price})
        s["last"] = price
        if prev_close:
            s["prev"] = prev_close

    def view(self, index: str, level: float | None, prev_close: float, other: dict | None = None,
             fut_price: float | None = None, vix: float | None = None) -> dict:
        cfg = self.indices.get(index, {})
        w, names = cfg.get("weights", {}), cfg.get("names", {})
        if level is None:
            return {"available": False, "reason": "waiting for the first index tick"}
        move = level - prev_close
        rows = []
        for sym, wt in w.items():
            s = self.stocks.get(sym)
            if not s or not s.get("prev"):
                continue
            chg = float((s["last"] / s["prev"] - 1) * 100)
            rows.append({"symbol": sym, "name": names.get(sym, sym), "weight": float(wt), "price": float(s["last"]),
                         "change_pct": chg, "points": float(level * wt * chg / 10_000)})
        rows.sort(key=lambda r: -r["weight"])
        hw = float(sum(r["points"] for r in rows))
        up, dn = int(sum(r["change_pct"] > 0 for r in rows)), int(sum(r["change_pct"] < 0 for r in rows))
        level, prev_close = float(level), float(prev_close)
        move = level - prev_close
        share = hw / move if abs(move) > 1e-9 else None
        top2 = sorted(rows, key=lambda r: -abs(r["points"]))[:2]
        out = {"available": bool(rows), "index": index, "rows": rows, "heavy_points": hw, "index_points": move,
               "share": share, "up": up, "down": dn, "source": cfg.get("source"), "simulated": self.simulated,
               "basis": float(fut_price - level) if fut_price else None, "vix": float(vix) if vix is not None else None}
        chg_pct = move / prev_close * 100
        if not rows:
            out["read"] = "Constituent prices not received yet."
        elif abs(chg_pct) < MIN_MOVE_PCT:
            out["read"] = f"Small move ({chg_pct:+.2f}%): top 10 {up} up / {dn} down, {hw:+,.0f} of {move:+,.0f} pts."
        elif share is not None and share < 0 and abs(hw) >= 0.25 * abs(move):
            out["read"] = (f"DIVERGENCE: index {move:+,.0f} pts but its top 10 are pulling {hw:+,.0f} pts the other way: "
                           "the move is being carried by smaller stocks.")
        elif share is not None and top2 and abs(sum(r["points"] for r in top2)) >= 0.7 * abs(move):
            who = " and ".join(f"{r['name']} {r['change_pct']:+.1f}%" for r in top2)
            out["read"] = f"NARROW: {who} explain most of the {move:+,.0f} pts. A move carried by 1-2 stocks reverses more easily."
        elif share is not None and share < 0.3:
            out["read"] = (f"Carried by the rest of the index: the top 10 explain only {hw:+,.0f} of the {move:+,.0f} pts "
                           f"({up} up / {dn} down).")
        else:
            out["read"] = (f"Broad: top 10 {up} up / {dn} down, they explain {hw:+,.0f} of the {move:+,.0f} pts.")
        if other:
            a, b = other.get("self_vs_cpr"), other.get("other_vs_cpr")
            out["cross"] = {"other": other.get("other_name"), "self": a, "other_side": b,
                            "agree": a == b and a != "inside",
                            "text": (f"{other.get('other_name')} is {b} its CPR too: confirms." if a == b and a != "inside" else
                                     f"{other.get('other_name')} is {b} its CPR while this is {a}: the two indices disagree."
                                     if a and b and "inside" not in (a, b) else
                                     f"{other.get('other_name')} is {b or '—'} its CPR: no confirmation yet.")}
        return out

    def alerts(self, index: str, name: str, view: dict, at: datetime) -> list[tuple[str, str]]:
        """(kind_key, text) pairs to emit now. An alert fires only when a condition STARTS (not while it
        persists), and at most once per 30 minutes per kind. The cross-index alert is shared by both
        indices, so it fires once, not once per index."""
        r = view.get("read", "")
        x = view.get("cross") or {}
        now_true = {
            (index, "diverge"): (r.startswith("DIVERGENCE"), f"{name}: {r}"),
            (index, "narrow"): (r.startswith("NARROW"), f"{name}: {r}"),
        }
        if x and x.get("self") and x.get("other_side"):
            pair = ("CROSS", "cross")
            bad = "inside" not in (x["self"], x["other_side"]) and not x["agree"]
            now_true[pair] = (bad, f"{name} is {x['self']} its CPR while {x.get('other')} is {x['other_side']} its CPR: "
                                   "the two indices disagree. A move carried by one sector is less reliable.")
        out = []
        in_window = WINDOW[0] <= at.time() < WINDOW[1]
        for key, (is_true, text) in now_true.items():
            if not is_true:
                self.false_since.setdefault(key, at)
                if at - self.false_since[key] >= RESET_AFTER:
                    self.active[key], self.fired[key] = False, False
                continue
            self.false_since.pop(key, None)
            if not in_window:
                continue
            if not self.active.get(key):
                self.active[key], self.since[key] = True, at
            if self.fired.get(key) or at - self.since[key] < PERSIST:
                continue
            if key[0] == "CROSS":                          # same disagreement: once a day; a flip is news
                conf = (at.date(), frozenset({x.get("self"), x.get("other_side")}), index if x.get("self") == "above" else "other")
                if conf in self.cross_told:
                    self.fired[key] = True
                    continue
            last = self.last_alert.get(key)
            gate = key[0] if key[0] != "CROSS" else "CROSS"
            last_any = self.last_index_alert.get(gate)
            if (last is None or at - last >= COOLDOWN) and (last_any is None or at - last_any >= PER_INDEX_GAP):
                self.last_alert[key], self.last_index_alert[gate], self.fired[key] = at, at, True
                if key[0] == "CROSS":
                    self.cross_told.add(conf)
                    other_conf = (at.date(), conf[1], "other" if conf[2] == index else index)
                    self.cross_told.add(other_conf)          # the same fact seen from the other index
                out.append((key[1], text))
        return out

    def line(self, view: dict) -> str:
        """One line for setup alerts and Telegram."""
        if not view.get("available"):
            return ""
        top = ", ".join(f"{r['name']} {r['change_pct']:+.1f}%" for r in view["rows"][:3])
        return f"Drivers: {view['read']} ({top})"


def simulated_constituents(index_path: list[tuple[datetime, float]], prev_close: float, symbols: list[str],
                           seed: int = 5, diverge: str | None = None, diverge_from: float = 0.55) -> dict:
    """DEMO ONLY: constituent prices that follow the index with their own noise, one of them
    diverging part-way through the day so the divergence alert can be seen. Labelled simulated."""
    import numpy as np
    rng = np.random.default_rng(seed)
    out = {}
    n = len(index_path)
    for sym in symbols:
        beta = rng.uniform(0.8, 1.3)
        base = rng.uniform(300, 3000)
        drift = np.cumsum(rng.normal(0, 0.0004, n))
        path = []
        for j, (ts, lv) in enumerate(index_path):
            r = beta * (lv / prev_close - 1) + drift[j]
            if sym == diverge and j >= diverge_from * n:
                r -= 0.012 * (j - diverge_from * n) / max(1, (1 - diverge_from) * n) + 2.2 * (lv / prev_close - 1)
            path.append((ts, base * (1 + r)))
        out[sym] = {"prev": base, "path": path}
    return out
