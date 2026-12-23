"""Once-per-session crypto signals and a fractional-share portfolio simulator."""

from dataclasses import dataclass
from datetime import date
from enum import Enum
from math import fsum, isfinite
from typing import Mapping, Sequence


LOOKBACK = 50
STRENGTH = 20
# Estimated round-trip execution costs in basis points, split evenly by side.
COST_BPS = {"ETHA": 5, "SETH": 25, "SGOV": 2}


class Regime(Enum):
    BULL = "bull"
    NEUTRAL = "neutral"
    BEAR = "bear"


def allocation(regime: Regime, inverse_weight: float) -> dict[str, float]:
    if not 0 <= inverse_weight <= 1:
        raise ValueError("Inverse weight must be between 0 and 1")
    if regime == Regime.BULL:
        return {"ETHA": 1.0}
    if regime == Regime.BEAR and inverse_weight:
        return {"SETH": inverse_weight, "SGOV": 1 - inverse_weight}
    return {"SGOV": 1.0}


@dataclass(frozen=True)
class Snapshot:
    day: date
    btc: float
    eth: float

    @property
    def ratio(self):
        return self.eth / self.btc


@dataclass(frozen=True)
class Signal:
    snapshot: Snapshot
    regime: Regime
    btc_average: float
    eth_average: float
    relative_change: float


def signals(history: Sequence[Snapshot], initial_regime: Regime = Regime.NEUTRAL) -> list[Signal]:
    """Use only previous sessions for the means, and today's completed 08:25 CT prices."""
    if len(history) <= LOOKBACK:
        raise ValueError("Need at least 50 prior sessions plus a decision session")
    result = []
    previous = initial_regime
    for i, today in enumerate(history):
        if i and today.day <= history[i - 1].day:
            raise ValueError("Sessions must be unique and in increasing order")
        if not all(isfinite(x) and x > 0 for x in (today.btc, today.eth)):
            raise ValueError(f"{today.day} requires positive, finite coin prices")
        if i < LOOKBACK:
            continue
        past = history[i - LOOKBACK:i]
        btc_mean = fsum(row.btc for row in past) / LOOKBACK
        eth_mean = fsum(row.eth for row in past) / LOOKBACK
        change = today.ratio / history[i - STRENGTH].ratio - 1

        # Strength gates ETHA entry only. Weakness must persist to keep SETH.
        regime = Regime.NEUTRAL
        if today.btc > btc_mean and today.eth > eth_mean:
            if previous == Regime.BULL or change > 0:
                regime = Regime.BULL
        elif today.btc <= btc_mean and today.eth <= eth_mean and change < 0:
            regime = Regime.BEAR
        result.append(Signal(today, regime, btc_mean, eth_mean, change))
        previous = regime
    return result


@dataclass(frozen=True)
class Opening:
    prices: Mapping[str, float]
    distributions: Mapping[str, float]


@dataclass(frozen=True)
class Mark:
    day: date
    action: str
    regime: str
    positions: Mapping[str, float]  # Dollar values after the open
    equity: float
    drawdown: float
    fees: float


def backtest(decisions: Sequence[Signal], opens: Mapping[date, Opening],
             initial_cash: float = 10_000, inverse_weight: float = 0.25,
             cost_multiplier: float = 1.0) -> list[Mark]:
    """Simulate the open after each signal, reserving the last open for liquidation."""
    if len(decisions) < 2:
        raise ValueError("Backtesting needs at least two opens after warm-up")
    if not isfinite(initial_cash) or initial_cash <= 0:
        raise ValueError("Initial cash must be positive and finite")
    rates = {k: bps * cost_multiplier / 20_000 for k, bps in COST_BPS.items()}
    if not all(0 <= rate < 1 for rate in rates.values()):
        raise ValueError("Invalid trading cost multiplier")

    shares = {}
    previous = {}
    equity = peak = initial_cash
    marks = []
    for i, signal in enumerate(decisions):
        day = signal.snapshot.day
        opening = opens[day]
        prices = opening.prices
        # Only yesterday's holdings earn today's distribution. Reinvest at the open.
        for symbol in shares:
            shares[symbol] *= 1 + opening.distributions.get(symbol, 0) / prices[symbol]

        final = i == len(decisions) - 1
        target = {} if final else allocation(signal.regime, inverse_weight)
        fees = 0.0
        action = "hold"
        if target != previous:
            # Liquidate and rebuild only at a change of allocation. Otherwise weights drift.
            if shares:
                values = {k: qty * prices[k] for k, qty in shares.items()}
                fees = sum(v * rates[k] for k, v in values.items())
                equity = sum(values.values()) - fees
            action = "liquidate" if final else ("rotate" if shares else "open")
            shares = {}
            for symbol, weight in target.items():
                amount = equity * weight
                fee = amount * rates[symbol]
                fees += fee
                shares[symbol] = (amount - fee) / prices[symbol]
            previous = target

        positions = {k: qty * prices[k] for k, qty in shares.items()}
        if positions:
            equity = sum(positions.values())
        peak = max(peak, equity)
        marks.append(Mark(day, action, "cash" if final else signal.regime.value,
                          positions, equity, equity / peak - 1, fees))
    return marks
