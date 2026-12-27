"""One session per invocation. Sell first and require a reconciled fill before buying."""

from datetime import datetime
import time

from .broker import Order
from .data import CT, OPEN, STOP, now, trade_day
from .settings import Halt
from .strategy import decide


def decision(settings, market, day):
    signal = decide(market.closes(day), settings.sgov)
    print(f"{day} | prior QQQ close {signal.close:.2f} | SMA150 {signal.average:.2f} | "
          f"20-day volatility {signal.volatility:.2%} | target {signal.target}", flush=True)
    return signal.target


def verified_book(broker, state):
    book = broker.snapshot()
    if book.shares != state.get("shares", {}) or len(book.shares) > 1:
        raise Halt("Managed positions differ from the journal. Review holdings.")
    return book


def budget(settings, book):
    funds = book.spendable(settings.reserve)
    return funds if settings.cap is None else min(settings.cap, funds)


def check(settings, market, day, broker, state):
    target = decision(settings, market, day)
    book = verified_book(broker, state)
    print(f"Read only | shares {book.shares} | spendable cash after reserve and limits "
          f"${budget(settings, book):.2f}")
    if (book.capacity < book.cash - settings.reserve
            and (settings.cap is None or book.capacity < settings.cap)):
        print(f"Limited by {book.capacity_source}")
    for symbol in sorted(set(book.shares) | ({target} if target != "CASH" else set())):
        quote = market.quote(symbol)
        print(f"{symbol} bid {quote.bid} ask {quote.ask} at {quote.stamp.isoformat()}")
    print("Fresh regular-session quotes are required for orders.")


def run_day(settings, day, state, market, broker, log, clock=now, sleep=time.sleep):
    if state.get("day", "") >= day.isoformat():
        print("Session already processed. No orders.")
        return

    if trade_day(clock()) != day:
        raise Halt("Not today's trading session")

    def guard():
        instant = clock()
        if instant.date() != day or not OPEN <= instant.time() < STOP:
            raise Halt("Outside the 08:30–08:35 Chicago order window")
        if (settings.root / "STOP").exists():
            raise Halt("STOP file present. No new orders allowed.")
        return instant

    def fresh(symbol):
        for attempt in range(6):
            guard()
            quote = market.quote(symbol)
            instant = guard()
            try:
                quote.validate(instant)
                return quote
            except Halt:
                if attempt == 5:
                    raise
                sleep(1)

    def send(book, order, quote):
        def before_post():
            quote.validate(guard())

        expected = order.positions_after(book.shares)
        print(f"{settings.mode} {order.side} {order.quantity} {order.symbol} "
              f"limit {order.price}", flush=True)
        broker.execute(order, log, before_post)
        for attempt in range(5):
            updated = broker.snapshot()
            if updated.shares == expected:
                return updated
            if updated.shares != book.shares or attempt == 4:
                raise Halt("Positions after fill do not reconcile. Review in Schwab.")
            sleep(1)

    target = decision(settings, market, day)
    seconds = (datetime.combine(day, OPEN, CT) - clock()).total_seconds()
    if seconds > 0:
        print("Waiting for the regular session open.", flush=True)
        sleep(seconds)
    guard()
    book = verified_book(broker, state)
    held = next(iter(book.shares), "CASH")
    if held == target:
        print("Hold. No daily resizing.")
    else:
        if held != "CASH":
            quote = fresh(held)
            sell = Order(held, "SELL", book.shares[held], quote.limit("SELL"))
            book = send(book, sell, quote)
        if target != "CASH":
            # Only count confirmed spendable funds, never estimated sale proceeds.
            quote = fresh(target)
            limit = quote.limit("BUY")
            quantity = int(budget(settings, book) // limit)
            if quantity:
                book = send(book, Order(target, "BUY", quantity, limit), quote)
            else:
                print(f"Insufficient cash for one {target} share. Staying in cash.")
    log.record("complete", day=day.isoformat(), target=target, shares=book.shares, cash=book.cash)
    print(f"Completed {settings.mode} | shares {book.shares} | cash {book.cash:.2f}")
