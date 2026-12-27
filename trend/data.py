"""US equity session dates, Massive split-adjusted bars and live quotes."""

from dataclasses import dataclass
from datetime import datetime, time, timedelta
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from zoneinfo import ZoneInfo

import exchange_calendars as xc
import requests

from .broker import SYMBOLS
from .network import read_json
from .settings import CENT, Halt, decimal
from .strategy import lookback

CT = ZoneInfo("America/Chicago")
ET = ZoneInfo("America/New_York")
OPEN = time(8, 30)
STOP = time(8, 35)


def now():
    return datetime.now(CT)


def calendar(start, end):
    return xc.get_calendar("XNYS", start=start - timedelta(days=7), end=end + timedelta(days=7))


def trade_day(instant, *, preview=False):
    today = instant.date()
    cal = calendar(today, today + timedelta(days=14))
    if preview:
        # After the close (including early closes), preview the next session.
        for day in cal.sessions.date:
            if day >= today and instant < cal.session_close(day):
                return day
        raise Halt("Cannot find next trading session")
    if not cal.is_session(today):
        return None
    if instant.time() >= STOP:
        raise Halt("Order window closed for today")
    return today


def prior_sessions(day, sgov):
    cal = calendar(day - timedelta(days=365), day)
    return [d for d in cal.sessions.date if d < day][-lookback(sgov):]


@dataclass(frozen=True)
class Quote:
    bid: Decimal
    ask: Decimal
    stamp: datetime

    def validate(self, instant):
        if (not 0 <= (instant - self.stamp).total_seconds() <= 10
                or self.stamp.time() < OPEN or self.stamp.date() != instant.date()):
            raise Halt("Stale, future or pre-open quote")
        if self.ask - self.bid > self.bid * Decimal("0.005"):
            raise Halt("Bid/ask spread exceeds 50 basis points")

    def limit(self, side):
        if side == "BUY":
            return self.ask.quantize(CENT, rounding=ROUND_CEILING)
        return self.bid.quantize(CENT, rounding=ROUND_FLOOR)


class Massive:
    def __init__(self, settings, http=None):
        self.settings = settings
        self.http = http or requests.Session()

    def get(self, operation, path, key, **params):
        data = read_json(operation, self.http.get, "https://api.massive.com" + path,
                         headers={"Authorization": f"Bearer {key}"}, params=params,
                         timeout=(3, 12), allow_redirects=False)
        if not isinstance(data, dict) or data.get("status") != "OK":
            raise Halt(f"{operation} did not return an OK response")
        return data

    def closes(self, day):
        days = prior_sessions(day, self.settings.sgov)
        path = f"/v2/aggs/ticker/QQQ/range/1/day/{days[0]}/{days[-1]}"
        data = self.get("Massive QQQ daily bars", path, self.settings.stocks_key,
                        adjusted="true", sort="asc", limit=50000)
        if data.get("ticker") != "QQQ" or data.get("adjusted") is not True or data.get("next_url"):
            raise Halt("Unexpected, unadjusted or truncated QQQ response")
        prices = {}
        for row in data.get("results") or []:
            if type(row.get("t")) is not int:
                raise Halt("Invalid QQQ bar timestamp")
            session = datetime.fromtimestamp(row["t"] / 1000, ET).date()
            if session in prices or session not in days:
                raise Halt("Unexpected or duplicate QQQ bar")
            prices[session] = decimal(row.get("c"), "QQQ close")
        for session in days:
            if session not in prices:
                raise Halt(f"Missing QQQ bar for {session}. Check data access.")
        return [prices[d] for d in days]

    def quote(self, symbol):
        if symbol not in SYMBOLS:
            raise Halt("Unmanaged symbol")
        row = self.get(f"Massive {symbol} quote", f"/v2/last/nbbo/{symbol}",
                       self.settings.stocks_key)["results"]
        bid = decimal(row["p"], "bid")
        ask = decimal(row["P"], "ask")
        if (row.get("T") != symbol or not 1 <= bid <= ask
                or min(row["s"], row["S"]) <= 0 or type(row["t"]) is not int):
            raise Halt(f"Invalid {symbol} quote")
        return Quote(bid, ask, datetime.fromtimestamp(row["t"] / 1e9, CT))
