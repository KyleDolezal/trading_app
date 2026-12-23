"""Cash-constrained portfolios and the synchronous Schwab trader adapter."""

from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
import logging
import time

from rotation import COST_BPS
from .network import read_json
from .settings import Halt, ZERO, decimal, required

TERMINAL = {"FILLED", "CANCELED", "REJECTED", "EXPIRED", "REPLACED"}


@dataclass(frozen=True)
class Account:
    cash: Decimal
    capacity: Decimal
    shares: dict[str, int]
    capacity_source: str = "paper cash"
    intraday_reference: Decimal | None = None

    def spendable(self, reserve):
        return max(ZERO, min(self.cash - reserve, self.capacity))


@dataclass(frozen=True)
class Order:
    symbol: str
    side: str
    quantity: int
    price: Decimal

    def __post_init__(self):
        if (self.symbol not in COST_BPS or self.side not in {"BUY", "SELL"}
                or type(self.quantity) is not int or self.quantity < 1 or self.price <= 0):
            raise Halt("Invalid rotation order")

    def positions_after(self, shares):
        updated = shares.copy()
        change = self.quantity if self.side == "BUY" else -self.quantity
        updated[self.symbol] = updated.get(self.symbol, 0) + change
        if updated[self.symbol] < 0:
            raise Halt("Would sell more shares than owned")
        return {k: v for k, v in updated.items() if v}

    def payload(self):
        return {"session": "NORMAL", "duration": "DAY", "orderType": "LIMIT",
                "orderStrategyType": "SINGLE", "price": str(self.price),
                "orderLegCollection": [{"instruction": self.side, "quantity": self.quantity,
                                        "instrument": {"symbol": self.symbol,
                                                       "assetType": "EQUITY"}}]}


class Paper:
    def __init__(self, cash, shares):
        self.book = Account(cash, cash, shares)

    def snapshot(self):
        return self.book

    def execute(self, order, log, guard):
        guard()
        cost = order.quantity * order.price
        cash = self.book.cash + (cost if order.side == "SELL" else -cost)
        self.book = Account(cash, cash, order.positions_after(self.book.shares))


def schwab_client(env, root, interactive=False):
    # Keep this import and OAuth entirely out of paper and historical workflows.
    import schwabdev

    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Prevent raw API responses and callback URLs from entering unattended logs.
    logging.getLogger("Schwabdev").disabled = True
    client = schwabdev.Client(
        required(env, "APP_KEY"), required(env, "APP_SECRET"),
        callback_url=env.get("SCHWAB_CALLBACK_URL") or "https://127.0.0.1",
        tokens_db=str(root / "schwab-tokens.sqlite3"), timeout=5,
        call_on_auth=None if interactive else lambda url: None,
        open_browser_for_auth=interactive)
    if not client.tokens.access_token:
        raise Halt("Schwab authorization required. Run rotation authorize interactively.")
    return client


def check_cash_funding(account):
    """Do not switch to cash sizing in the presence of a reported margin issue."""
    for key in ("currentBalances", "projectedBalances"):
        balances = account.get(key, {})
        if balances.get("isInCall"):
            raise Halt("Schwab reports a margin call. Review the account before trading.")
        for name in ("maintenanceCall", "regTCall", "dayTradingBuyingPowerCall",
                     "dayTradingEquityCall"):
            if name in balances and decimal(balances[name], name) != 0:
                raise Halt(f"Schwab reports a nonzero {name}. Review the account before trading.")
    current = account["currentBalances"]
    if decimal(current.get("marginBalance", 0), "marginBalance") != 0:
        raise Halt("Cash sizing requires a zero margin balance. Review the account.")


def parse_account(data, *, funding="standard"):
    account = data["securitiesAccount"]
    if account.get("isClosingOnlyRestricted") or account.get("pfcbFlag"):
        raise Halt("Schwab account restricted")
    balances = account["currentBalances"]
    if not account.get("positions") and decimal(
            balances.get("longMarketValue", 0), "long market value") > 0:
        raise Halt("Schwab omitted positions for a nonempty account")
    cash = decimal(balances["cashBalance"], "cash balance")
    intraday_reference = None
    if account["type"] == "CASH":
        fields = ["cashAvailableForTrading"]
    elif account["type"] == "MARGIN":
        fields = ["availableFundsNonMarginableTrade"]
        if funding == "cash":
            check_cash_funding(account)
            # Keep the reserve and current non-marginable limit. Never add
            # intraday buying power or general margin buying power to cash.
            if "cashAvailableForTrading" in balances:
                fields.append("cashAvailableForTrading")
            if "dayTradingBuyingPower" in balances:
                intraday_reference = decimal(balances["dayTradingBuyingPower"], "dayTradingBuyingPower")
                if intraday_reference < 0:
                    raise Halt("Schwab reports negative dayTradingBuyingPower. Review the account.")
        elif "dayTradingBuyingPower" in balances:
            fields.append("dayTradingBuyingPower")
    else:
        raise Halt("Unsupported Schwab account type")
    limits = {name: decimal(balances[name], name) for name in fields}
    capacity = min(limits.values())
    source = " and ".join(name for name, value in limits.items() if value == capacity)
    shares = {}
    for position in account.get("positions", []):
        symbol = position["instrument"]["symbol"]
        if symbol not in COST_BPS:
            continue
        quantity = decimal(position["longQuantity"], "long quantity")
        if (symbol in shares or quantity < 0 or quantity != int(quantity)
                or decimal(position["shortQuantity"], "short quantity") != 0):
            raise Halt(f"Unsupported or ambiguous {symbol} holding")
        if quantity:
            shares[symbol] = int(quantity)
    return Account(cash, capacity, shares, source, intraday_reference)


def check_order_tree(order):
    # An existing order can change a position or encumber the cash reserve.
    if order["status"] not in TERMINAL:
        raise Halt("Schwab has a nonterminal order. Review open orders before trading.")
    for child in order.get("childOrderStrategies", []):
        check_order_tree(child)


def matches(detail, order):
    legs = detail.get("orderLegCollection", [])
    return (len(legs) == 1 and legs[0]["instrument"]["symbol"] == order.symbol
            and legs[0]["instruction"] == order.side and legs[0]["quantity"] == order.quantity
            and detail.get("orderType") == "LIMIT"
            and decimal(detail["price"], "order limit") == order.price)


class Schwab:
    def __init__(self, client, account, clock, sleep=time.sleep, *, funding="standard"):
        self.client = client
        self.account = account
        self.clock = clock
        self.sleep = sleep
        self.funding = funding
        self.known = set()

    def orders(self):
        end = self.clock()
        rows = read_json("Schwab order history", self.client.account_orders,
                         self.account, end - timedelta(days=364), end, maxResults=3000)
        if not isinstance(rows, list) or len(rows) >= 3000:
            raise Halt("Incomplete Schwab order history")
        return rows

    def snapshot(self):
        rows = self.orders()
        for order in rows:
            check_order_tree(order)
        self.known = {str(item["orderId"]) for item in rows}
        data = read_json("Schwab balances and positions",
                         self.client.account_details, self.account, fields="positions")
        return parse_account(data, funding=self.funding)

    def _details(self, order_id, order):
        row = read_json("Schwab order status", self.client.order_details, self.account, order_id)
        if str(row["orderId"]) != order_id or not matches(row, order):
            raise Halt("Order details differ from the submitted order")
        return row

    def _wait(self, order_id, order, log):
        deadline = time.monotonic() + 15
        while True:
            row = self._details(order_id, order)
            if row["status"] in TERMINAL:
                return row
            if time.monotonic() >= deadline:
                break
            self.sleep(1)
        log.record("cancel requested", order_id=order_id)
        result = self.client.cancel_order(self.account, order_id)
        if result.status_code not in (200, 202, 204):
            raise Halt("Schwab cancellation unconfirmed. Inspect the order immediately.")
        for _ in range(5):
            self.sleep(1)
            row = self._details(order_id, order)
            if row["status"] in TERMINAL:
                return row
        raise Halt("Cancellation still pending. Inspect the order immediately.")

    def execute(self, order, log, guard):
        guard()
        log.record("intent", **vars(order))
        guard()
        # Never retry a POST. Even a timeout may mean a real order was filled.
        result = self.client.place_order(self.account, order.payload())
        if result.status_code != 201:
            raise Halt(f"Schwab placement HTTP {result.status_code}. Review before recovery.")
        order_id = result.headers.get("Location", "").rstrip("/").split("/")[-1]
        if not order_id:
            # Immediately filled orders can lack a Location header. Never infer a
            # working order ID for cancellation or resubmit when state is unclear.
            found = [row for row in self.orders() if str(row["orderId"]) not in self.known
                     and row["status"] == "FILLED" and matches(row, order)]
            if len(found) != 1:
                raise Halt("Unknown Schwab order ID. Inspect orders immediately.")
            order_id = str(found[0]["orderId"])
        if not order_id.isdecimal() or order_id in self.known:
            raise Halt("Invalid Schwab order ID")
        log.record("submitted", order_id=order_id)
        print(f"Schwab order {order_id} submitted", flush=True)
        row = self._wait(order_id, order, log)
        log.record("terminal", order_id=order_id, status=row["status"],
                   filled=row.get("filledQuantity"))
        if row["status"] != "FILLED" or row.get("filledQuantity") != order.quantity:
            raise Halt("Incomplete fill. No more orders will be sent. Check Schwab.")
