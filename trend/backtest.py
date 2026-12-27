"""Next-open replay of a contiguous daily history. No broker or credentials."""

import csv
from datetime import date
from decimal import Decimal

from .data import calendar
from .settings import Halt, ZERO, decimal
from .strategy import decide, lookback


def replay(path, *, sgov=False, initial="10000", cap=None, bps="5"):
    start = cash = decimal(initial, "initial cash")
    limit = decimal(cap, "cap") if cap is not None else None
    cost = decimal(bps, "cost") / 10000
    if start <= 0 or (limit is not None and limit <= 0) or not 0 <= cost < 1:
        raise Halt("Require positive cash and cap, and a cost in [0, 10000) bps")
    with open(path, newline="", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    warm = lookback(sgov)
    if len(rows) <= warm:
        raise Halt(f"Provide {warm} warm-up sessions and at least one trading session")
    days = [date.fromisoformat(row["date"]) for row in rows]
    cal = calendar(days[0], days[-1])
    if days != list(cal.sessions_in_range(days[0], days[-1]).date):
        raise Halt("CSV dates must be consecutive NYSE sessions in ascending order")
    closes = [decimal(row["qqq_close"], "QQQ close") for row in rows]
    if min(closes) <= 0:
        raise Halt("Invalid QQQ price")
    position, shares, orders = "CASH", ZERO, 0
    peak, drawdown = start, ZERO
    for i in range(warm, len(rows)):
        target = decide(closes[i - warm:i], sgov).target

        def price(symbol, field):
            value = decimal(rows[i].get(f"{symbol.lower()}_{field}"), f"{symbol} {field}")
            if value <= 0:
                raise Halt("Nonpositive ETF price")
            return value

        if target != position:
            if shares:
                cash += shares * price(position, "open") * (1 - cost)
                orders += 1
                shares = ZERO
            if target != "CASH":
                budget = min(limit, cash) if limit else cash
                # Preserve the study's capped target weight after deducting buy costs.
                # shares * price / (cash - budget * cost) = target weight.
                if budget < cash:
                    budget /= 1 - cost + cost * budget / cash
                shares = budget * (1 - cost) / price(target, "open")
                cash -= budget
                orders += 1
            position = target
        for field in ("open", "close"):
            value = cash + (shares * price(position, field) if shares else ZERO)
            if field == "close" and i == len(rows) - 1 and shares:
                value -= shares * price(position, field) * cost
                orders += 1
            peak = max(peak, value)
            drawdown = min(drawdown, value / peak - 1)
    print(f"{days[warm]} through {days[-1]} | ending ${value:.2f} | "
          f"return {value/start-1:.2%} | max drawdown {drawdown:.2%} | orders {orders}")
    return value
