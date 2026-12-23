"""Network-backed rotation commands. No automatic production fallback."""

import os
from contextlib import ExitStack
from pathlib import Path

from dotenv import dotenv_values

from .broker import Schwab, schwab_client
from .data import Massive, now
from .engine import InsufficientEntryCapital, check, paper_account, run_day, scheduled_day
from .journal import journal
from .network import read
from .settings import Halt, Settings


def dispatch(args, env):
    settings = Settings.load(env)
    live = settings.mode == "production"
    if args.mode == "run" and live != args.execute_live:
        raise Halt("Real orders require both TRADING_MODE=production and --execute-live. "
                   "For paper use TRADING_MODE=paper without that flag.")
    if args.mode in ("authorize", "recover") and not live:
        raise Halt("This command requires TRADING_MODE=production")
    day = None
    if args.mode == "run":
        day = scheduled_day(now())
        if not day:
            return
    print(f"Rotation | {settings.mode} | {args.mode}", flush=True)
    if live:
        print(f"ROTATION_FUNDING={settings.funding}", flush=True)
    with journal(settings) as log, ExitStack() as resources:
        def live_broker(interactive=False):
            client = read("Schwab session setup", schwab_client, env, settings.root,
                          interactive=interactive)
            resources.callback(client.close)
            return Schwab(client, settings.account, now, funding=settings.funding)

        if args.mode in ("authorize", "recover"):
            account = live_broker(interactive=args.mode == "authorize").snapshot()
            if args.mode == "authorize":
                print("Schwab account access verified. No orders submitted.")
                return
            if args.confirm_flat and account.shares:
                raise Halt("Recovery refused. Account still holds rotation ETFs.")
            state = {} if args.confirm_flat else log.previous()
            if not args.confirm_flat and (not args.confirm_previous or
                                          state.get("shares") != account.shares):
                raise Halt("Recovery refused. Positions differ from last completed session.")
            state.update(paused=now().date().isoformat(), shares=account.shares, cash=account.cash)
            log.record("complete", **state)
            print("Positions verified. Rotation paused through today.")
            return
        state = log.last()
        broker = live_broker() if live else paper_account(settings, state)
        if args.mode == "check":
            check(settings, state, Massive(settings), broker)
        else:
            run_day(settings, day, state, Massive(settings), broker, log)


def execute(args, parser):
    try:
        env = {**dotenv_values(Path(__file__).resolve().parents[1] / ".env"), **os.environ}
        dispatch(args, env)
    except InsufficientEntryCapital as exc:
        parser.exit(1, f"Stopped. {exc} This run submitted no orders.\n")
    except Halt as exc:
        message = str(exc)
    except Exception as exc:
        # Avoid leaking response bodies, credentials or account URLs in cron output.
        message = f"Unexpected {type(exc).__name__}. Check data, credentials and the journal."
    else:
        return
    if args.mode == "run" and args.execute_live:
        message += " Inspect any outstanding Schwab orders immediately."
    elif args.mode == "check":
        message += " This check did not place or cancel any orders."
    parser.exit(1, f"Stopped. {message}\n")
