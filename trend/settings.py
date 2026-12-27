"""Explicit mode selection and shared risk controls."""

from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path

CENT = Decimal("0.01")
ZERO = Decimal(0)


class Halt(Exception):
    """An operator-facing message that contains no credentials or raw responses."""


def decimal(value, name):
    try:
        number = Decimal(str(value))
        if number.is_finite() and abs(number) < 10**15:
            return number
    except InvalidOperation:
        pass
    raise Halt(f"Invalid {name}")


def required(env, name):
    value = (env.get(name) or "").strip()
    if not value:
        raise Halt(f"Missing {name}")
    return value


def money(env, name, default=None):
    raw = (env.get(name) or "").strip() or default
    if raw is None:
        raise Halt(f"Set {name} explicitly in production")
    value = decimal(raw, name)
    if value < 0 or value != value.quantize(CENT):
        raise Halt(f"{name} must be nonnegative with at most two decimal places")
    return value


@dataclass(frozen=True)
class Settings:
    mode: str
    cap: Decimal
    reserve: Decimal
    paper_cash: Decimal
    sgov: bool
    stocks_key: str = field(repr=False)
    account: str = field(repr=False)
    root: Path

    @classmethod
    def load(cls, env):
        mode = env.get("TRADING_MODE", "paper")
        if mode not in ("paper", "production"):
            raise Halt("TRADING_MODE must be paper or production")
        live = mode == "production"
        bills = env.get("TREND_SGOV", "false")
        if bills not in ("true", "false"):
            raise Halt("TREND_SGOV must be true or false")
        cap = money(env, "MAX_TRADE_AMOUNT", None if live else "10000")
        if not cap:
            raise Halt("MAX_TRADE_AMOUNT must be positive")
        return cls(mode, cap, money(env, "CASH_TO_SAVE", None if live else "0"),
                   ZERO if live else money(env, "PAPER_INITIAL_CASH", "10000"),
                   bills == "true", (env.get("EQUITY_API_KEY") or "").strip()
                   or required(env, "MASSIVE_API_KEY"),
                   required(env, "ACCOUNT_NUMBER") if live else "",
                   Path.home() / ".local" / "state" / "trading_app" / "trend")
