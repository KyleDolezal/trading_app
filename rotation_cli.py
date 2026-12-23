"""Rotation commands. CSV workflows never load network or broker clients."""

import argparse
import csv
from datetime import date
from math import isfinite
from pathlib import Path

import exchange_calendars as xc

from rotation import COST_BPS, LOOKBACK, Opening, Snapshot, allocation, backtest, signals


def number(row, key):
    try:
        value = float(row[key])
        if isfinite(value):
            return value
    except (TypeError, ValueError, KeyError):
        pass
    raise ValueError(f"Missing or invalid {key} on {row.get('date')}")


def opening(row):
    prices = {sym: number(row, sym.lower() + "_open") for sym in COST_BPS}
    dividends = {}
    for sym in prices:
        key = sym.lower() + "_distribution"
        if key in row:
            dividends[sym] = number(row, key)
    if min(prices.values()) <= 0 or any(v < 0 for v in dividends.values()):
        raise ValueError(f"Invalid opening price or distribution on {row['date']}")
    return Opening(prices, dividends)


def read_history(path, with_opens):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream, strict=True)
        fields = reader.fieldnames or []
        if not {"date", "btc_0825", "eth_0825"}.issubset(fields):
            raise ValueError("CSV requires date, btc_0825 and eth_0825")
        if len(fields) != len(set(fields)):
            raise ValueError("Duplicate CSV columns")
        rows = list(reader)

    history = []
    opens = {}
    for i, row in enumerate(rows):
        if None in row or not row["date"]:
            raise ValueError(f"Malformed CSV row {i + 2}")
        day = date.fromisoformat(row["date"])
        history.append(Snapshot(day, number(row, "btc_0825"), number(row, "eth_0825")))
        if with_opens and i >= LOOKBACK:
            opens[day] = opening(row)

    decisions = signals(history)
    # A missing session would silently shift both the moving averages and the ratio.
    calendar = xc.get_calendar("XNYS", start=history[0].day, end=history[-1].day)
    expected = calendar.sessions.difference(calendar.early_closes)
    if [s.day for s in history] != list(expected.date):
        raise ValueError("Supply every full NYSE session exactly once, excluding early closes")
    return decisions, opens


def write_ledger(path, marks):
    with path.open("x", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        writer.writerow(["date", "action", "regime", "etha_usd", "seth_usd", "sgov_usd",
                         "fees_usd", "equity_usd", "drawdown_pct"])
        for m in marks:
            values = [f"{m.positions.get(k, 0):.2f}" for k in COST_BPS]
            writer.writerow([m.day, m.action, m.regime, *values, f"{m.fees:.4f}",
                             f"{m.equity:.2f}", f"{m.drawdown * 100:.4f}"])


def run(argv):
    parser = argparse.ArgumentParser(
        description="ETF rotation. The default mode for rotation run is paper.",
        epilog="With no arguments and no TRADING_MODE the original app can place real orders.")
    parser.add_argument("strategy", choices=["rotation"])
    commands = parser.add_subparsers(dest="mode", required=True)
    for name, summary in [("signal", "Show the latest CSV signal offline"),
                          ("backtest", "Replay a CSV offline")]:
        offline = commands.add_parser(name, help=summary, allow_abbrev=False)
        offline.add_argument("history", type=Path, help="One 08:25 Chicago snapshot per session")
        offline.add_argument("--inverse-weight", type=float, default=0.25)
        if name == "backtest":
            offline.add_argument("--initial-cash", type=float, default=10000)
            offline.add_argument("--cost-multiplier", type=float, default=1.0)
            offline.add_argument("--ledger", type=Path, help="New CSV for daily portfolio marks")
    daily = commands.add_parser("run", help="Process one full session", allow_abbrev=False)
    daily.add_argument("--execute-live", action="store_true",
                       help="Allow real orders only with TRADING_MODE=production")
    commands.add_parser("check", help="Read market data and verify the account without ordering")
    commands.add_parser("authorize", help="Interactive Schwab login without ordering")
    recover = commands.add_parser("recover", help="Verify positions after an execution halt",
                                  allow_abbrev=False)
    choice = recover.add_mutually_exclusive_group(required=True)
    choice.add_argument("--confirm-flat", action="store_true")
    choice.add_argument("--confirm-previous", action="store_true")
    args = parser.parse_args(argv)
    if args.mode not in ("signal", "backtest"):
        from rotation_live.cli import execute
        return execute(args, parser)
    try:
        decisions, opens = read_history(args.history, args.mode == "backtest")
        if args.mode == "signal":
            latest = decisions[-1]
            target = allocation(latest.regime, args.inverse_weight)
            print(f"Simulation | {latest.snapshot.day} 08:25 CT | {latest.regime.value}")
            print(f"Prior 50-session means: BTC {latest.btc_average:.2f}, "
                  f"ETH {latest.eth_average:.2f}")
            print(f"20-session ETH/BTC change: {latest.relative_change:+.2%}")
            print("Allocation at entry:", ", ".join(f"{v:.1%} {k}" for k, v in target.items()))
            return

        marks = backtest(decisions, opens, args.initial_cash, args.inverse_weight,
                         args.cost_multiplier)
        if args.ledger:
            write_ledger(args.ledger, marks)
        final = marks[-1].equity
        print(f"Simulation | {marks[0].day} to {marks[-1].day} | {len(marks)} opens | "
              f"{sum(m.action == 'rotate' for m in marks)} rotations")
        print(f"Ending balance: ${final:,.2f}")
        print(f"Total profit/loss: ${final - args.initial_cash:,.2f}")
        print(f"Total return: {final / args.initial_cash - 1:+.2%}")
        print(f"Maximum drawdown: {min(m.drawdown for m in marks):.2%}")
    except (OSError, ValueError, csv.Error) as exc:
        parser.error(str(exc))
