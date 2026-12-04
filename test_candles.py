"""Each pattern on hand-made candles: it must be found, and not found when one rule is broken."""
import numpy as np
import pytest

import pravin_candles as CD


def run(rows):
    a = np.array(rows, float)
    return {n for n, *_ in CD.detect(a[:, 0], a[:, 1], a[:, 2], a[:, 3], len(rows) - 1)}


DOWN = [(110, 111, 107, 108), (108, 109, 105, 106), (106, 107, 103, 104), (104, 105, 101, 102)]   # falling
UP = [(90, 93, 89, 92), (92, 95, 91, 94), (94, 97, 93, 96), (96, 99, 95, 98)]                     # rising

CASES = [
    ("hammer", DOWN + [(100, 100.6, 96, 100.5)]),
    ("hanging_man", UP + [(100, 100.6, 96, 100.5)]),
    ("inverted_hammer", DOWN + [(100, 104, 99.9, 100.5)]),
    ("shooting_star", UP + [(100, 104, 99.9, 100.5)]),
    ("dragonfly_doji", DOWN + [(100, 100.1, 96, 100.05)]),
    ("gravestone_doji", UP + [(100, 104, 99.95, 100.05)]),
    ("bullish_engulfing", DOWN + [(103, 103.5, 100.5, 101), (100.8, 104, 100.5, 103.6)]),
    ("bearish_engulfing", UP + [(97, 99.5, 96.8, 99), (99.2, 99.4, 96, 96.5)]),
    ("piercing_line", DOWN + [(104, 104.2, 99.8, 100), (99.8, 103, 99.5, 102.6)]),
    ("dark_cloud_cover", UP + [(96, 100.2, 95.8, 100), (100.2, 100.4, 97, 97.4)]),
    ("bullish_harami", DOWN + [(105, 105.2, 99.8, 100), (101, 102.2, 100.8, 102)]),
    ("bearish_harami", UP + [(95, 100.2, 94.8, 100), (99, 99.2, 97.8, 98)]),
    ("tweezer_bottom", DOWN + [(102, 102.2, 99, 99.5), (99.6, 101.5, 99, 101.2)]),
    ("tweezer_top", UP + [(98, 101, 97.8, 100.5), (100.4, 101, 98.5, 98.8)]),
    ("morning_star", DOWN + [(104, 104.2, 99.8, 100), (99.8, 100.4, 99.2, 100.1), (100.2, 103.5, 100, 103.2)]),
    ("evening_star", UP + [(96, 100.2, 95.8, 100), (100.2, 100.8, 99.6, 99.9), (99.8, 100, 96.4, 96.8)]),
    ("three_white_soldiers", DOWN + [(100, 102.2, 99.8, 102), (101, 103.7, 100.8, 103.5), (102.5, 105.3, 102.3, 105)]),
    ("three_black_crows", UP + [(100, 100.2, 97.8, 98), (99, 99.2, 96.3, 96.5), (97.5, 97.7, 94.7, 95)]),
    ("bullish_marubozu", DOWN + [(100, 104.05, 99.98, 104)]),
    ("bearish_marubozu", UP + [(100, 100.02, 95.95, 96)]),
]


@pytest.mark.parametrize("name,rows", CASES, ids=[c[0] for c in CASES])
def test_pattern_found(name, rows):
    assert name in run(rows)


def test_reversal_needs_the_move_before_it():
    hammer = (100, 100.6, 96, 100.5)
    assert "hammer" in run(DOWN + [hammer]) and "hammer" not in run(UP + [hammer])
    assert "hanging_man" in run(UP + [hammer])          # same shape after a rise is the bearish one


def test_broken_rule_is_not_a_pattern():
    assert "hammer" not in run(DOWN + [(100, 102.5, 96, 100.5)])          # long upper wick too
    assert "bullish_engulfing" not in run(DOWN + [(103, 103.5, 100.5, 101), (101.5, 102.5, 101, 102)])  # too small
    assert "morning_star" not in run(DOWN + [(104, 104.2, 99.8, 100), (99.8, 103, 99.2, 102.5), (102.6, 103.5, 102, 103.2)])


def test_all_twenty_patterns_are_covered():
    assert {c[0] for c in CASES} == set(CD.NAMES) and len(CD.NAMES) == 20
