"""Candlestick patterns on 5-minute candles.

Twenty classic patterns in ten bullish/bearish pairs, with textbook definitions made exact
(the books describe them in words; a backtest needs numbers). Each pattern is judged only from
the candle that completes it and the candles before it, never from later candles.

  family      bullish (buy)          bearish (sell)        kind
  PIN         hammer                 shooting star         reversal
  INVPIN      inverted hammer        hanging man           reversal
  DOJI        dragonfly doji         gravestone doji       reversal
  ENGULF      bullish engulfing      bearish engulfing     reversal
  PIERCE      piercing line          dark cloud cover      reversal
  HARAMI      bullish harami         bearish harami        reversal
  TWEEZER     tweezer bottom         tweezer top           reversal
  STAR        morning star           evening star          reversal
  SOLDIERS    three white soldiers   three black crows     continuation
  MARUBOZU    bullish marubozu       bearish marubozu      continuation

A pattern by itself is a weak signal in published tests. The strategy lab therefore tests each
family alone AND where it forms at a CPR / pivot / previous-day level, and keeps only what
survives out of sample after costs.
"""
from __future__ import annotations

import numpy as np

FAMILIES = {
    "PIN": ("hammer", "shooting_star", "reversal"),
    "INVPIN": ("inverted_hammer", "hanging_man", "reversal"),
    "DOJI": ("dragonfly_doji", "gravestone_doji", "reversal"),
    "ENGULF": ("bullish_engulfing", "bearish_engulfing", "reversal"),
    "PIERCE": ("piercing_line", "dark_cloud_cover", "reversal"),
    "HARAMI": ("bullish_harami", "bearish_harami", "reversal"),
    "TWEEZER": ("tweezer_bottom", "tweezer_top", "reversal"),
    "STAR": ("morning_star", "evening_star", "reversal"),
    "SOLDIERS": ("three_white_soldiers", "three_black_crows", "continuation"),
    "MARUBOZU": ("bullish_marubozu", "bearish_marubozu", "continuation"),
}
NAMES = {n: f for f, (b, s, _) in FAMILIES.items() for n in (b, s)}
LABEL = {n: n.replace("_", " ") for n in NAMES}
TREND_BARS = 3          # "after a fall / rise": the close 3 candles back is beyond the close before this one


def detect(o, h, lo, c, k: int) -> list[tuple[str, int, float, float]]:
    """Patterns completed by candle k. Each: (name, direction +1/-1, pattern low, pattern high)."""
    if k < 1:
        return []
    out = []
    rng = h[k] - lo[k]
    if rng <= 0:
        return out
    body = abs(c[k] - o[k])
    up = h[k] - max(o[k], c[k])
    dn = min(o[k], c[k]) - lo[k]
    bull, bear = c[k] > o[k], c[k] < o[k]
    k0 = max(0, k - 10)
    avg_body = float(np.mean(np.abs(c[k0:k] - o[k0:k]))) if k > k0 else body
    big = lambda j: abs(c[j] - o[j]) >= max(avg_body, 1e-9)               # noqa: E731
    fell = k >= TREND_BARS + 1 and c[k - 1] < c[k - 1 - TREND_BARS]
    rose = k >= TREND_BARS + 1 and c[k - 1] > c[k - 1 - TREND_BARS]

    def add(name, d, n):
        out.append((name, d, float(min(lo[k - n + 1:k + 1])), float(max(h[k - n + 1:k + 1]))))

    small_body = body <= 0.35 * rng
    if small_body and body > 0.02 * rng and dn >= 2 * body and up <= 0.15 * rng:
        if fell:
            add("hammer", 1, 1)
        if rose:
            add("hanging_man", -1, 1)
    if small_body and body > 0.02 * rng and up >= 2 * body and dn <= 0.15 * rng:
        if fell:
            add("inverted_hammer", 1, 1)
        if rose:
            add("shooting_star", -1, 1)
    if body <= 0.1 * rng:
        if dn >= 0.65 * rng and up <= 0.1 * rng and fell:
            add("dragonfly_doji", 1, 1)
        if up >= 0.65 * rng and dn <= 0.1 * rng and rose:
            add("gravestone_doji", -1, 1)

    p = k - 1
    pbody = abs(c[p] - o[p])
    pbull, pbear = c[p] > o[p], c[p] < o[p]
    if pbear and bull and c[k] >= o[p] and o[k] <= c[p] and body > pbody and fell:
        add("bullish_engulfing", 1, 2)
    if pbull and bear and c[k] <= o[p] and o[k] >= c[p] and body > pbody and rose:
        add("bearish_engulfing", -1, 2)
    mid = (o[p] + c[p]) / 2
    if pbear and big(p) and bull and o[k] <= c[p] and mid < c[k] < o[p] and fell:
        add("piercing_line", 1, 2)
    if pbull and big(p) and bear and o[k] >= c[p] and o[p] < c[k] < mid and rose:
        add("dark_cloud_cover", -1, 2)
    if pbear and big(p) and body <= 0.5 * pbody and min(o[k], c[k]) > c[p] and max(o[k], c[k]) < o[p] and fell:
        add("bullish_harami", 1, 2)
    if pbull and big(p) and body <= 0.5 * pbody and max(o[k], c[k]) < c[p] and min(o[k], c[k]) > o[p] and rose:
        add("bearish_harami", -1, 2)
    tol = 0.0003 * c[k]
    if pbear and bull and abs(lo[k] - lo[p]) <= tol and fell:
        add("tweezer_bottom", 1, 2)
    if pbull and bear and abs(h[k] - h[p]) <= tol and rose:
        add("tweezer_top", -1, 2)

    if k >= 2:
        a = k - 2
        abody = abs(c[a] - o[a])
        amid = (o[a] + c[a]) / 2
        if c[a] < o[a] and big(a) and pbody <= 0.4 * abody and bull and c[k] > amid and k >= 3 and c[a - 1] >= c[a]:
            add("morning_star", 1, 3)
        if c[a] > o[a] and big(a) and pbody <= 0.4 * abody and bear and c[k] < amid and k >= 3 and c[a - 1] <= c[a]:
            add("evening_star", -1, 3)
        three = range(k - 2, k + 1)
        if all(c[j] > o[j] and abs(c[j] - o[j]) >= 0.5 * (h[j] - lo[j]) > 0 for j in three) \
                and c[k - 2] < c[k - 1] < c[k] and o[k - 2] < o[k - 1] < o[k] \
                and all(h[j] - c[j] <= 0.3 * (h[j] - lo[j]) for j in three):
            add("three_white_soldiers", 1, 3)
        if all(c[j] < o[j] and abs(c[j] - o[j]) >= 0.5 * (h[j] - lo[j]) > 0 for j in three) \
                and c[k - 2] > c[k - 1] > c[k] and o[k - 2] > o[k - 1] > o[k] \
                and all(c[j] - lo[j] <= 0.3 * (h[j] - lo[j]) for j in three):
            add("three_black_crows", -1, 3)

    if body >= 0.9 * rng and big(k):
        add("bullish_marubozu" if bull else "bearish_marubozu", 1 if bull else -1, 1)
    return out


def scan(bars) -> list[list[tuple[str, int, float, float]]]:
    """Patterns completed by each candle of a session (a list per candle)."""
    o, h, lo, c = (bars[x].to_numpy(float) for x in ("open", "high", "low", "close"))
    return [detect(o, h, lo, c, k) for k in range(len(c))]
