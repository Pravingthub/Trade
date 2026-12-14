"""Every error the desk recovers from is printed AND counted here, so the end-of-day desk check can tell you
(and Claude) about it, instead of you having to find it."""
from __future__ import annotations

from collections import Counter, deque
from datetime import datetime

from pravin_quant import IST

LOG: deque = deque(maxlen=200)          # (time, what, detail)
COUNT: Counter = Counter()


def note(what: str, ex=None) -> None:
    detail = "" if ex is None else (repr(ex) if not isinstance(ex, str) else ex)
    print(f"{what}: {detail}".rstrip(": "), flush=True)
    LOG.append((datetime.now(IST), what, detail[:300]))
    COUNT[what] += 1


def today(day) -> list[tuple]:
    return [x for x in LOG if x[0].date() == day]


def reset() -> None:
    LOG.clear()
    COUNT.clear()
