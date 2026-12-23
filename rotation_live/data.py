"""Full NYSE sessions, completed Chicago snapshots and real-time Massive quotes."""

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from zoneinfo import ZoneInfo

import exchange_calendars as xc
import requests

from rotation import COST_BPS, LOOKBACK, Snapshot
from .settings import CENT, Halt, decimal

CT = ZoneInfo("America/Chicago")
READY = time(8, 25, 5)
OPEN = time(8, 30)
STOP = time(8, 35)


def now():
    return datetime.now(CT)


def sessions(day, previous=None):
    """Include missing sessions since the previous decision plus the warm-up."""
    start = previous or day
    if start > day or day - start > timedelta(days=365):
        raise Halt("Unexpected last run date. Review the rotation journal.")
    calendar = xc.get_calendar("XNYS", start=date(day.year - 2, 1, 1), end=date(day.year, 12, 31))
    full = calendar.sessions.difference(calendar.early_closes)
    days = [d for d in full.date if d <= day]
    if previous:
        if previous not in days:
            raise Halt("Journal date is not a full NYSE session")
        offset = min(days.index(previous) + 1, len(days) - 1)
    else:
        offset = len(days) - 1
    if offset < LOOKBACK:
        raise Halt("Insufficient full NYSE sessions")
    return days[offset - LOOKBACK:]


def check_window(day, instant):
    if instant.date() != day or not OPEN <= instant.time() < STOP:
        raise Halt("Order window closed. Check positions before continuing.")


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


def bar_start(day):
    return int(datetime.combine(day, time(8, 24), CT).timestamp()) * 1000


class Massive:
    def __init__(self, settings, http=None):
        self.settings = settings
        self.http = http or requests.Session()

    def get(self, path, key, **params):
        try:
            response = self.http.get(
                "https://api.massive.com" + path,
                headers={"Authorization": f"Bearer {key}"}, params=params,
                timeout=(3, 12), allow_redirects=False)
            if response.status_code != 200:
                raise Halt(f"Massive HTTP {response.status_code}. Check plan and credentials.")
            data = response.json()
        except (requests.RequestException, ValueError):
            raise Halt("Massive request failed or returned invalid JSON") from None
        if not isinstance(data, dict) or data.get("status") != "OK":
            raise Halt("Massive did not return an OK response")
        return data

    def _closes(self, ticker, days):
        expected = {bar_start(d): d for d in days}
        prices = {}
        # Stay below the provider's 50,000 base-minute limit, including weekends.
        start, end = min(expected), max(expected) + 59999
        while start <= end:
            stop = min(start + 28 * 86400000 - 1, end)
            data = self.get(f"/v2/aggs/ticker/{ticker}/range/1/minute/{start}/{stop}",
                            self.settings.crypto_key, sort="asc", limit=50000)
            if data.get("ticker") != ticker or data.get("next_url"):
                raise Halt(f"Unexpected or truncated {ticker} response")
            for row in data.get("results") or []:
                day = expected.get(row["t"])
                if day is None:
                    continue
                price = decimal(row["c"], "crypto close")
                if day in prices or price <= 0:
                    raise Halt(f"Duplicate or invalid {ticker} close for {day}")
                prices[day] = float(price)
            start = stop + 1
        if len(prices) != len(days):
            missing = next(d for d in days if d not in prices)
            raise Halt(f"Missing {ticker} 08:24 CT bar for {missing}. Check real-time access.")
        return prices

    def history(self, days, cache):
        # Cache only completed prior sessions. Always request today's bar anew.
        known = {date.fromisoformat(d): Snapshot(date.fromisoformat(d), b, e)
                 for d, b, e in cache}
        need = [d for d in days if d == days[-1] or d not in known]
        btc = self._closes("X:BTCUSD", need)
        eth = self._closes("X:ETHUSD", need)
        known.update({d: Snapshot(d, btc[d], eth[d]) for d in need})
        return [known[d] for d in days]

    def quote(self, symbol):
        if symbol not in COST_BPS:
            raise Halt("Unmanaged symbol")
        row = self.get(f"/v2/last/nbbo/{symbol}", self.settings.stocks_key)["results"]
        bid = decimal(row["p"], "bid")
        ask = decimal(row["P"], "ask")
        if (row.get("T") != symbol or not 1 <= bid <= ask
                or min(row["s"], row["S"]) <= 0 or type(row["t"]) is not int):
            raise Halt(f"Invalid {symbol} quote")
        return Quote(bid, ask, datetime.fromtimestamp(row["t"] / 1e9, CT))
