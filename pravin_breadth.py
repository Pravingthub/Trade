"""Is the index move broad, or carried by a few heavyweights?

Contribution of a stock to the index move (points) = weight% x stock change% x index level / 10,000.
If the named heavyweights explain most of the move, the move is NARROW: it depends
on a few stocks and is easier to reverse. If they explain little, it is BROAD.
Weights come from NSE Indices' monthly factsheet (vriddhi_config.json, with source and
date); prices from Kite quotes. Context only, like everything here until tested.
"""
from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def load_weights(index: str) -> dict:
    try:
        return json.loads((ROOT / "vriddhi_config.json").read_text()).get("index_weights", {}).get(index, {})
    except (OSError, ValueError):
        return {}


def contribution(index_level: float, index_change_pct: float, stock_change_pct: dict[str, float],
                 weights: dict[str, float]) -> dict:
    if not weights:
        return {"available": False, "reason": "index weights not loaded (see vriddhi_config.json)"}
    move = index_level * index_change_pct / 100
    rows = sorted(({"symbol": s, "weight": w, "change_pct": stock_change_pct[s],
                    "points": index_level * w * stock_change_pct[s] / 10_000}
                   for s, w in weights.items() if s in stock_change_pct), key=lambda r: -abs(r["points"]))
    heavy = sum(r["points"] for r in rows)
    share = heavy / move if abs(move) > 1e-9 else None
    up = sum(1 for r in rows if r["change_pct"] > 0)
    down = sum(1 for r in rows if r["change_pct"] < 0)
    wsum = sum(weights[r["symbol"]] for r in rows)
    if share is None or abs(move) < index_level * 0.0005:
        verdict, text = "flat", "Index nearly flat: breadth reading not meaningful."
    elif share >= 0.6:
        verdict = "narrow"
        text = (f"Narrow move: {len(rows)} heavyweights ({wsum:.0f}% of the index) explain {share:.0%} of the "
                f"{move:+,.0f} points. It depends on a few stocks and reverses more easily.")
    elif share < 0:
        verdict = "divergent"
        text = (f"Heavyweights are moving against the index ({heavy:+,.0f} of {move:+,.0f} points): "
                "the rest of the market is carrying it.")
    else:
        verdict = "broad"
        text = f"Broad move: heavyweights explain only {share:.0%} of the {move:+,.0f} points."
    return {"available": True, "index_move_points": move, "heavyweight_points": heavy, "share": share,
            "verdict": verdict, "text": text, "rows": rows, "advancers": up, "decliners": down}


def changes_from_kite(kite, symbols: list[str]) -> dict[str, float]:
    keys = [f"NSE:{s}" for s in symbols]
    q = kite.quote(keys) if keys else {}
    out = {}
    for s, k in zip(symbols, keys):
        d = q.get(k) or {}
        prev = (d.get("ohlc") or {}).get("close")
        if d.get("last_price") and prev:
            out[s] = (d["last_price"] / prev - 1) * 100
    return out
