"""Option chain intelligence: what Indian options traders read first.

From one option chain snapshot (per strike: call/put open interest, OI change,
last price) plus the underlying price:
  OI walls      biggest call OI above spot (resistance), biggest put OI below (support)
  OI shifts     where fresh writing happened today (largest OI additions)
  PCR           total put OI / total call OI (and the same for today's changes)
  Max pain      expiry price at which option buyers' total payout is smallest
  Build-up      price change x OI change: long build-up, short build-up,
                short covering, long unwinding (for futures and per strike)
  IV / VIX      ATM implied volatility and India VIX level/percentile
All context, never a trade signal on its own: shown beside the plan, and only
made into rules if testing shows they improve the setups.

Data: Kite quotes for the nearest expiry (oi, last_price), with yesterday's OI
from the snapshot saved at the close (data/chain/<date>_<underlying>.json).
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CHAIN_DIR = ROOT / "data" / "chain"


@dataclass
class Row:
    strike: float
    call_oi: float
    put_oi: float
    call_oi_chg: float = 0.0
    put_oi_chg: float = 0.0
    call_ltp: float | None = None
    put_ltp: float | None = None
    call_iv: float | None = None
    put_iv: float | None = None


def buildup(price_change: float, oi_change: float, eps: float = 1e-9) -> str:
    """The standard four-way reading used on Indian derivatives desks."""
    if abs(oi_change) <= eps or abs(price_change) <= eps:
        return "neutral"
    if price_change > 0:
        return "long build-up" if oi_change > 0 else "short covering"
    return "short build-up" if oi_change > 0 else "long unwinding"


BUILDUP_MEANING = {
    "long build-up": "price up with fresh positions: buyers adding, bullish",
    "short build-up": "price down with fresh positions: sellers adding, bearish",
    "short covering": "price up as positions close: shorts exiting, bullish but weaker",
    "long unwinding": "price down as positions close: longs exiting, bearish but weaker",
    "neutral": "no clear change",
}


def max_pain(rows: list[Row]) -> float:
    """Strike where total intrinsic value owed to option holders is smallest."""
    def payout(at: float) -> float:
        return sum(r.call_oi * max(0.0, at - r.strike) + r.put_oi * max(0.0, r.strike - at) for r in rows)
    return min((r.strike for r in rows), key=payout)


def analyse(rows: list[Row], spot: float, step: float, top: int = 3) -> dict:
    if not rows:
        return {"available": False, "reason": "empty option chain"}
    rows = sorted(rows, key=lambda r: r.strike)
    call_tot, put_tot = sum(r.call_oi for r in rows), sum(r.put_oi for r in rows)
    if call_tot <= 0 or put_tot <= 0:
        return {"available": False, "reason": "no open interest in the quotes (market closed, holiday, or a data problem)"}
    call_chg, put_chg = sum(r.call_oi_chg for r in rows), sum(r.put_oi_chg for r in rows)
    res = sorted([r for r in rows if r.strike >= spot], key=lambda r: -r.call_oi)[:top]
    sup = sorted([r for r in rows if r.strike <= spot], key=lambda r: -r.put_oi)[:top]
    atm = min(rows, key=lambda r: abs(r.strike - spot))
    pcr = put_tot / call_tot if call_tot else None
    pcr_chg = put_chg / call_chg if call_chg > 0 else None
    mp = max_pain(rows)
    walls_res = [{"strike": r.strike, "oi": r.call_oi, "chg": r.call_oi_chg} for r in res]
    walls_sup = [{"strike": r.strike, "oi": r.put_oi, "chg": r.put_oi_chg} for r in sup]
    fresh_calls = max(rows, key=lambda r: r.call_oi_chg)
    fresh_puts = max(rows, key=lambda r: r.put_oi_chg)
    lines = []
    if walls_res:
        lines.append(f"Biggest call OI (resistance): {walls_res[0]['strike']:,.0f}")
    if walls_sup:
        lines.append(f"Biggest put OI (support): {walls_sup[0]['strike']:,.0f}")
    if pcr is not None:
        tone = ("put-heavy (writers expect support)" if pcr > 1.2 else "call-heavy (writers expect a cap)"
                if pcr < 0.8 else "balanced")
        lines.append(f"PCR {pcr:.2f}: {tone}")
    lines.append(f"Max pain {mp:,.0f} ({(mp - spot):+,.0f} from spot)")
    if fresh_calls.call_oi_chg > 0:
        lines.append(f"Fresh call writing at {fresh_calls.strike:,.0f}")
    if fresh_puts.put_oi_chg > 0:
        lines.append(f"Fresh put writing at {fresh_puts.strike:,.0f}")
    iv = atm.call_iv if atm.call_iv is not None else atm.put_iv
    return {"available": True, "spot": spot, "step": step, "atm": atm.strike, "pcr": pcr, "pcr_change": pcr_chg,
            "max_pain": mp, "resistance": walls_res, "support": walls_sup,
            "fresh_call_writing": fresh_calls.strike if fresh_calls.call_oi_chg > 0 else None,
            "fresh_put_writing": fresh_puts.strike if fresh_puts.put_oi_chg > 0 else None,
            "atm_iv": iv, "summary": lines,
            "note": "Context, not a signal: OI shows where option writers are positioned, and it shifts intraday."}


def percentile(history: list[float], value: float, min_points: int = 30) -> float | None:
    """Percent of history at or below value; None until enough history exists."""
    h = [x for x in history if x is not None]
    if len(h) < min_points or value is None:
        return None
    return 100.0 * sum(1 for x in h if x <= value) / len(h)


def vix_context(vix_closes: list[float]) -> dict:
    if not vix_closes:
        return {"available": False, "reason": "India VIX history not loaded (needs Kite)"}
    v = vix_closes[-1]
    pct = percentile(vix_closes[-252:], v, 60)
    chg = (v / vix_closes[-2] - 1) * 100 if len(vix_closes) > 1 else None
    level = "high fear" if v >= 20 else "elevated" if v >= 16 else "calm" if v >= 11 else "very calm"
    return {"available": True, "vix": v, "change_pct": chg, "percentile_1y": pct, "level": level,
            "meaning": ("High VIX: wider ranges, costlier options, use smaller size." if v >= 20 else
                        "Low VIX: cheaper options, narrower ranges; breakouts can fail more often." if v < 11 else
                        "Normal volatility.")}


# ---------------------------------------------------------------- snapshots (yesterday's OI)
def save_snapshot(day: date, underlying: str, rows: list[Row], path: Path = CHAIN_DIR) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    p = path / f"{day.isoformat()}_{underlying}.json"
    p.write_text(json.dumps([r.__dict__ for r in rows]))
    return p


def load_snapshot(day: date, underlying: str, path: Path = CHAIN_DIR) -> dict[float, Row]:
    p = path / f"{day.isoformat()}_{underlying}.json"
    if not p.exists():
        return {}
    return {d["strike"]: Row(**d) for d in json.loads(p.read_text())}


def with_changes(rows: list[Row], previous: dict[float, Row]) -> list[Row]:
    """Fill OI change from yesterday's snapshot; unknown strikes keep zero change."""
    for r in rows:
        p = previous.get(r.strike)
        if p:
            r.call_oi_chg, r.put_oi_chg = r.call_oi - p.call_oi, r.put_oi - p.put_oi
    return rows


# ---------------------------------------------------------------- Kite
def chain_from_kite(kite, instruments: list[dict], underlying: str, spot: float, step: float, width: int = 15,
                    today: date | None = None) -> list[Row]:
    """Nearest-expiry chain, +-width strikes around spot, from one batched quote call."""
    today = today or date.today()
    opts = [i for i in instruments if i.get("name") == underlying and i.get("instrument_type") in ("CE", "PE")
            and i.get("expiry") and i["expiry"] >= today]
    if not opts:
        return []
    expiry = min(i["expiry"] for i in opts)
    atm = round(spot / step) * step
    wanted = {atm + k * step for k in range(-width, width + 1)}
    sel = [i for i in opts if i["expiry"] == expiry and float(i["strike"]) in wanted]
    q = kite.quote([f"NFO:{i['tradingsymbol']}" for i in sel]) if sel else {}
    by: dict[float, Row] = {}
    for i in sel:
        d = q.get(f"NFO:{i['tradingsymbol']}", {})
        r = by.setdefault(float(i["strike"]), Row(float(i["strike"]), 0.0, 0.0))
        if i["instrument_type"] == "CE":
            r.call_oi, r.call_ltp = float(d.get("oi", 0) or 0), d.get("last_price")
        else:
            r.put_oi, r.put_ltp = float(d.get("oi", 0) or 0), d.get("last_price")
    return sorted(by.values(), key=lambda r: r.strike)


# ---------------------------------------------------------------- demo chain (clearly simulated)
def simulated_chain(spot: float, step: float, width: int = 15, seed: int = 7) -> list[Row]:
    """SIMULATED chain for the demo desk and tests only; always labelled as such."""
    import numpy as np
    rng = np.random.default_rng(seed)
    atm = round(spot / step) * step
    rows = []
    for k in range(-width, width + 1):
        call = 2e6 * np.exp(-((k - 4) ** 2) / 30) * (1.6 if k == 6 else 1) * rng.uniform(0.7, 1.3)
        put = 2e6 * np.exp(-((k + 4) ** 2) / 30) * (1.5 if k == -5 else 1) * rng.uniform(0.7, 1.3)
        rows.append(Row(atm + k * step, round(call), round(put), round(call * rng.uniform(-0.1, 0.25)),
                        round(put * rng.uniform(-0.1, 0.25))))
    return rows
