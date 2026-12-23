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
    value = env.get(name, "").strip()
    if not value:
        raise Halt(f"Missing {name}")
    return value


def money(env, name, default=None):
    raw = env.get(name, "").strip() or default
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
    weight: Decimal
    paper_cash: Decimal
    crypto_key: str = field(repr=False)
    stocks_key: str = field(repr=False)
    account: str = field(repr=False)
    root: Path
    funding: str = "standard"

    @classmethod
    def load(cls, env):
        mode = env.get("TRADING_MODE", "paper")
        if mode not in ("paper", "production"):
            raise Halt("TRADING_MODE must be paper or production")
        live = mode == "production"
        funding = env.get("ROTATION_FUNDING", "standard")
        if funding not in ("standard", "cash"):
            raise Halt("ROTATION_FUNDING must be standard or cash")
        weight = decimal(env.get("INVERSE_WEIGHT", "0.25"), "INVERSE_WEIGHT")
        if not 0 <= weight <= 1:
            raise Halt("INVERSE_WEIGHT must be between 0 and 1")
        cap = money(env, "MAX_TRADE_AMOUNT", None if live else "10000")
        if cap <= 0:
            raise Halt("MAX_TRADE_AMOUNT must be positive")
        reserve = money(env, "CASH_TO_SAVE", None if live else "0")
        paper_cash = money(env, "PAPER_INITIAL_CASH", "10000") if not live else ZERO
        common = env.get("MASSIVE_API_KEY", "").strip()
        return cls(mode, cap, reserve, weight, paper_cash,
                   common or required(env, "CURRENCY_API_KEY"),
                   common or required(env, "EQUITY_API_KEY"),
                   required(env, "ACCOUNT_NUMBER") if live else "",
                   Path.home() / ".local" / "state" / "trading_app" / "rotation",
                   funding=funding)
