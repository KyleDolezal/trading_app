"""Explicit paper, production, and offline commands for the TQQQ strategy."""

import argparse
from contextlib import ExitStack
from datetime import datetime, time
import os
from pathlib import Path
from time import sleep

from dotenv import dotenv_values

from .backtest import replay
from .broker import Paper, Schwab, schwab_client
from .data import CT, Massive, now, trade_day
from .engine import check, run_day
from .journal import journal
from .settings import Halt, Settings, decimal


def dispatch(args, env):
    cfg = Settings.load(env)
    live = cfg.mode == "production"
    print(f"Trend | {cfg.mode} | {args.command} | SGOV {cfg.sgov}", flush=True)
    if args.command in ("check", "run"):
        sizing = "uncapped (all spendable cash)" if cfg.cap is None else f"cap ${cfg.cap:.2f}"
        print(f"Entry sizing | {sizing} | cash reserve ${cfg.reserve:.2f}", flush=True)
    if args.command == "run" and live != args.execute_live:
        raise Halt("Live orders require TRADING_MODE=production and --execute-live together")
    if args.command in ("authorize", "recover") and not live:
        raise Halt("Requires TRADING_MODE=production")
    if args.command in ("run", "check"):
        instant = now()
        day = trade_day(instant, preview=args.command == "check")
        if day is None:
            print("No NYSE session today.")
            return
        if args.command == "run":
            delay = (datetime.combine(day, time(8, 25), CT) - instant).total_seconds()
            if delay > 0:
                print(f"Waiting until {day} 08:25 Chicago time.", flush=True)
                sleep(delay)
    with journal(cfg) as log, ExitStack() as resources:
        if live:
            client = schwab_client(env, cfg.root, interactive=args.command == "authorize")
            resources.callback(client.close)
            broker = Schwab(client, cfg.account, now)
        if args.command == "authorize":
            broker.snapshot()
            print("Schwab account access verified. No orders submitted.")
            return
        if args.command == "recover":
            account = broker.snapshot()
            expected = {} if args.confirm_flat else log.previous().get("shares")
            if account.shares != expected:
                raise Halt("Recovery refused. Positions do not match confirmation.")
            log.record("complete", day=now().date().isoformat(), shares=account.shares,
                       cash=account.cash, recovery=True)
            print("Positions verified. Paused through today.")
            return
        state = log.last()
        if not live:
            broker = Paper(decimal(state.get("cash", cfg.paper_cash), "paper cash"),
                           state.get("shares", {}))
        market = Massive(cfg)
        resources.callback(market.http.close)
        if args.command == "check":
            check(cfg, market, day, broker, state)
        else:
            run_day(cfg, day, state, market, broker, log)


def main(argv):
    parser = argparse.ArgumentParser(prog="python app.py trend", allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    test = commands.add_parser("backtest", help="simulate historical CSV without network access")
    test.add_argument("csv")
    test.add_argument("--sgov", action="store_true")
    test.add_argument("--initial", default="10000")
    test.add_argument("--cap")
    test.add_argument("--bps", default="5")
    commands.add_parser("authorize", help="interactive Schwab authorization, no orders")
    commands.add_parser("check", help="read-only signal and account check")
    run = commands.add_parser("run", allow_abbrev=False, help="process today's open once")
    run.add_argument("--execute-live", action="store_true")
    recovery = commands.add_parser("recover", help="reconcile manually reviewed Schwab state")
    group = recovery.add_mutually_exclusive_group(required=True)
    group.add_argument("--confirm-flat", action="store_true")
    group.add_argument("--confirm-previous", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.command == "backtest":
            replay(args.csv, sgov=args.sgov, initial=args.initial, cap=args.cap, bps=args.bps)
        else:
            env = {**dotenv_values(Path(__file__).resolve().parents[1] / ".env"), **os.environ}
            dispatch(args, env)
    except Halt as exc:
        message = str(exc)
    except Exception as exc:
        # API exceptions can contain credentials, account URLs and response bodies.
        message = f"Unexpected {type(exc).__name__}. Check inputs, credentials and journal."
    else:
        return
    if args.command == "run" and args.execute_live:
        message += " Inspect any outstanding Schwab orders immediately."
    parser.exit(1, f"Stopped. {message}\n")
