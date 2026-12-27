"""Close-only signals shared by historical, paper and live trading."""

from dataclasses import dataclass
from decimal import Decimal
from math import sqrt
from statistics import stdev

from .settings import Halt

WINDOW = 150
CASH_DAYS = 5


@dataclass(frozen=True)
class Signal:
    close: Decimal
    average: Decimal
    volatility: float
    target: str


def lookback(sgov):
    return WINDOW + (CASH_DAYS if sgov else 0)


def decide(closes, sgov=False):
    """Use only completed sessions before the intended trade date."""
    size = lookback(sgov)
    history = closes[-size:]
    if len(history) < size or any(p <= 0 for p in history):
        raise Halt(f"Need {size} positive QQQ closes")
    idle = 0
    for end in range(WINDOW, size + 1):
        close = history[end - 1]
        average = sum(history[end - WINDOW:end]) / WINDOW
        last = history[end - 21:end]
        vol = sqrt(252) * stdev(float(b / a - 1) for a, b in zip(last, last[1:]))
        idle = 0 if close > average and vol < 0.35 else idle + 1
    target = "TQQQ" if idle == 0 else "SGOV" if sgov and idle > CASH_DAYS else "CASH"
    return Signal(close, average, vol, target)
