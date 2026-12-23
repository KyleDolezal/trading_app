"""One daily decision. Only the explicitly armed production runner may submit orders."""

from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_CEILING
import sys
import time

from rotation import COST_BPS, LOOKBACK, Regime, allocation, signals
from .broker import Order, Paper
from .data import CT, OPEN, READY, STOP, check_window, now, sessions
from .network import TransientReadError
from .settings import CENT, Halt, ZERO, decimal


class InsufficientEntryCapital(Halt):
    """Initial size check only, before any order intent or submission."""


def validate_positions(account, expected):
    if account.shares != expected:
        raise Halt("Managed positions differ from the journal. Review in Schwab.")


def scheduled_day(instant):
    if sessions(instant.date())[-1] != instant.date():
        print("Skipped. This is not a full NYSE session.")
        return None
    if not READY <= instant.time() < STOP:
        raise Halt("Start between 08:25:05 and 08:35 Chicago time")
    return instant.date()


def signal_for(market, day, state):
    previous_day = date.fromisoformat(state["day"]) if state.get("day") else None
    days = sessions(day, previous_day)
    history = market.history(days, state.get("history", []))
    prior = Regime(state.get("regime", "neutral"))
    signal = signals(history, initial_regime=prior)[-1]
    if signal.snapshot.day != day:
        raise Halt("Signal date does not match requested session")
    cache = [(row.day.isoformat(), row.btc, row.eth) for row in history[-LOOKBACK:]]
    return signal, cache


def targets(regime, weight):
    return {k: Decimal(str(v)) for k, v in allocation(regime, weight).items() if v}


def holding_target(state, weights):
    return {s: decimal(w, "stored weight") for s, w in state.get("weights", {}).items()} == weights


def size_rotation(settings, book, weights, quotes, *, preview=False):
    """Use identical entry limits in the read-only check and before the first trade."""
    owned = sum((quotes[s].limit("SELL") * n for s, n in book.shares.items()), ZERO)
    limits = {
        "MAX_TRADE_AMOUNT": settings.cap,
        "cash balance after CASH_TO_SAVE": owned + (book.cash - settings.reserve),
        book.capacity_source: owned + book.capacity,
    }
    binding = min(limits.values())
    budget = max(ZERO, binding)
    sources = " and ".join(name for name, value in limits.items() if value == binding)
    prices = {s: quotes[s].limit("BUY") for s in weights}
    desired = {s: int(budget * w // prices[s]) for s, w in weights.items()}
    minimum = max(prices[s] / w for s, w in weights.items()).quantize(CENT, rounding=ROUND_CEILING)
    if preview:
        print(f"Estimated rotation budget ${budget:.2f} | limited by {sources} | "
              f"minimum for these weights ${minimum:.2f}")
        for s, w in weights.items():
            print(f"{s} {w:.2%} | allocation ${budget * w:.2f} | "
                  f"buy limit ${prices[s]:.2f} | target shares {desired[s]}")
    missing = [s for s, qty in desired.items() if qty < 1]
    if missing:
        raise InsufficientEntryCapital(
            f"Insufficient capital for {', '.join(missing)}. At these quotes the target "
            f"weights require a total budget of at least ${minimum:.2f}. Limited by {sources}.")
    return budget, desired


def describe(signal, weights):
    print(f"{signal.snapshot.day} 08:25 CT | {signal.regime.value} | "
          + ", ".join(f"{value:.2%} {symbol}" for symbol, value in weights.items()))
    print(f"BTC {signal.snapshot.btc:.2f} vs {signal.btc_average:.2f}, "
          f"ETH {signal.snapshot.eth:.2f} vs {signal.eth_average:.2f}, "
          f"20-session ETH/BTC change {signal.relative_change:+.2%}")


def check(settings, state, market, broker, clock=now):
    """Probe feeds and account without execution, including outside order hours."""
    instant = clock()
    day = instant.date() if instant.time() >= READY else instant.date() - timedelta(days=1)
    day = sessions(day)[-1]
    try:
        account = broker.snapshot()
    except TransientReadError as exc:
        # Only the read-only check gets a second snapshot. Recheck orders as
        # well as balances so we never combine results from separate attempts.
        print(f"{exc} Retrying the read-only account check once.", file=sys.stderr, flush=True)
        time.sleep(1)
        account = broker.snapshot()
    validate_positions(account, state.get("shares", {}))
    print(f"Managed shares {account.shares} | spendable cash after limits "
          f"${account.spendable(settings.reserve):.2f} | MAX_TRADE_AMOUNT ${settings.cap:.2f}")
    print(f"CASH_TO_SAVE ${settings.reserve:.2f} | "
          f"cash minus reserve ${account.cash - settings.reserve:.2f} | "
          f"{account.capacity_source} ${account.capacity:.2f}")
    if account.intraday_reference is not None:
        print(f"dayTradingBuyingPower ${account.intraday_reference:.2f} "
              "(informational only for cash sizing)")
    signal, _ = signal_for(market, day, state)
    weights = targets(signal.regime, settings.weight)
    describe(signal, weights)
    quotes = {}
    for symbol in COST_BPS:
        quote = market.quote(symbol)
        quotes[symbol] = quote
        instant = clock()
        if day == instant.date() and OPEN <= instant.time() < STOP:
            quote.validate(instant)
        print(f"{symbol} bid {quote.bid} ask {quote.ask} at {quote.stamp.isoformat()}")
    print("Read-only check. Quote freshness is enforced during the order window.")
    if holding_target(state, weights):
        print("Unchanged allocation. No new shares needed.")
    else:
        size_rotation(settings, account, weights, quotes, preview=True)


def rotate(settings, day, broker, market, log, book, weights, clock, sleep):
    """Sell excess shares first, then recheck available cash for each whole-share buy."""
    def guard():
        check_window(day, clock())
        if (settings.root / "STOP").exists():
            raise Halt("STOP file present. No new orders allowed.")

    def fresh_quote(symbol):
        # At the bell the last published quote can still be a pre-market quote.
        for attempt in range(6):
            guard()
            quote = market.quote(symbol)
            guard()
            try:
                quote.validate(clock())
                return quote
            except Halt:
                if attempt == 5:
                    raise
                sleep(1)

    def send(order, book, quote):
        def check_before_submit():
            guard()
            quote.validate(clock())

        after = order.positions_after(book.shares)
        if order.side == "BUY" and order.quantity * order.price > book.spendable(settings.reserve):
            raise Halt("Insufficient verified cash for purchase")
        print(f"{settings.mode} {order.side} {order.quantity} {order.symbol} "
              f"limit {order.price}", flush=True)
        broker.execute(order, log, check_before_submit)
        # Positions may lag fills. Never advance solely on the placement response.
        for attempt in range(5):
            updated = broker.snapshot()
            if updated.shares == after:
                return updated
            if updated.shares != book.shares or attempt == 4:
                raise Halt("Positions after fill do not reconcile. Review in Schwab.")
            sleep(1)

    guard()
    # Estimate available rotation capital conservatively. Never count other assets.
    symbols = sorted(set(weights) | set(book.shares))
    quotes = {symbol: fresh_quote(symbol) for symbol in symbols}
    for quote in quotes.values():
        quote.validate(clock())
    budget, desired = size_rotation(settings, book, weights, quotes)
    for s, qty in sorted(book.shares.items()):
        excess = qty - desired.get(s, 0)
        if excess > 0:
            quote = fresh_quote(s)
            book = send(Order(s, "SELL", excess, quote.limit("SELL")), book, quote)

    # A retained SGOV position counts toward the cap. Each leg is independently
    # capped at its target dollars, even if reported broker cash lags a prior fill.
    available = book.spendable(settings.reserve)
    retained = sum((quotes[s].limit("BUY") * n for s, n in book.shares.items()), ZERO)
    budget = min(budget, available + retained)
    if any(budget * w < quotes[s].limit("BUY") for s, w in weights.items()):
        raise Halt("Insufficient confirmed proceeds to establish target allocation")
    for s, weight in weights.items():
        held = book.shares.get(s, 0)
        if held >= desired[s]:
            continue
        quote = fresh_quote(s)
        limit = quote.limit("BUY")
        remaining = min(available, book.spendable(settings.reserve),
                        budget * weight - held * quotes[s].limit("BUY"))
        quantity = min(desired[s] - held, int(remaining // limit))
        if quantity <= 0:
            raise Halt("Price changed beyond available allocation")
        book = send(Order(s, "BUY", quantity, limit), book, quote)
        available -= quantity * limit
    return book


def run_day(settings, day, state, market, broker, log, clock=now, sleep=time.sleep):
    if state.get("day") == day.isoformat() or state.get("paused") == day.isoformat():
        print(f"{day} already processed. No orders.")
        return
    if (settings.root / "STOP").exists():
        raise Halt("STOP file present. No new orders allowed.")
    signal, history = signal_for(market, day, state)
    weights = targets(signal.regime, settings.weight)
    describe(signal, weights)
    opening = datetime.combine(day, OPEN, CT)
    delay = (opening - clock()).total_seconds()
    if delay > 0:
        print("Waiting for the regular session open", flush=True)
        sleep(delay + 1)
    check_window(day, clock())
    book = broker.snapshot()
    validate_positions(book, state.get("shares", {}))
    if holding_target(state, weights):
        print("Hold existing shares. No daily rebalancing.")
    else:
        book = rotate(settings, day, broker, market, log, book, weights, clock, sleep)
    log.record("complete", day=day.isoformat(), regime=signal.regime.value, weights=weights,
               shares=book.shares, cash=book.cash, history=history)
    print(f"Completed {settings.mode} | shares {book.shares} | cash {book.cash:.2f}")


def paper_account(settings, state):
    return Paper(decimal(state.get("cash", settings.paper_cash), "paper cash"),
                 state.get("shares", {}))
