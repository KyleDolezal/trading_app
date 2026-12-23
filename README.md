# Trading app

## Choose a rotation command

| Command | Effect |
| --- | --- |
| `python app.py rotation backtest examples/rotation.csv` | Offline replay. No credentials. |
| `python app.py rotation signal examples/rotation.csv` | Offline signal for the last date in the file. |
| `python app.py rotation check` | Read Massive and inspect the selected account. Never submit an order. |
| `python app.py rotation run` | Process one session with paper fills. Requires paper mode. |
| `python app.py rotation authorize` | Interactive Schwab authorization in production mode. No orders. |
| `python app.py rotation run --execute-live` | **Can place real orders.** Requires production mode and an explicit cap and reserve. |

Use `python app.py rotation --help` for all commands. Avoid running `python app.py`
by itself. With no `TRADING_MODE` setting it starts the separate **legacy live
trader**. With that setting present it stops and directs you to rotation help.

## Start with paper trading

Use Python 3.12 in a dedicated environment. From the repository root on Linux
or macOS, run

```sh
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements-rotation.txt
```

Create a local `.env` next to `app.py`. Merge these entries into any existing
file and supply your own key. Exported variables take precedence. See
[.env.example](.env.example) for the complete list.

```dotenv
TRADING_MODE=paper
MASSIVE_API_KEY=
PAPER_INITIAL_CASH=10000
MAX_TRADE_AMOUNT=10000
CASH_TO_SAVE=0
INVERSE_WEIGHT=0.25
```

These amounts illustrate paper trading. Choose your own limits before enabling
production. Instead of a single `MASSIVE_API_KEY`, you can leave it blank
and set both `CURRENCY_API_KEY` and `EQUITY_API_KEY`. The common key takes
priority. Verify plan access to real-time [crypto minute bars](https://massive.com/docs/rest/crypto/aggregates/custom-bars)
and [US stock NBBO quotes](https://massive.com/docs/rest/stocks/trades-quotes/last-quote).
No PostgreSQL or Schwab access is needed in paper mode.

1. Run `python app.py rotation check`. Review prices, timestamps, the signal and available cash. Outside the order window this checks connectivity and prints the latest quotes, which may be from a prior session.
2. On a full NYSE day, run `python app.py rotation run` at **8:26 a.m. Chicago time**. The process waits for the open, carries out one decision and exits. No scheduler is installed.
3. Review the console and local journal. Paper fills occur at the submitted limit. Paper cash and whole shares carry forward across sessions. `PAPER_INITIAL_CASH` only initializes a new book. The paper model omits distributions, splits, fees, slippage beyond the limit and partial fills.

A weekday cron example for a host whose scheduler uses America/Chicago follows.
Replace the directory with your own absolute path. Monitor nonzero exits and
missed runs. Run on one host under one OS user with an accurate clock.

```cron
26 8 * * 1-5 cd /path/to/trading_app && .venv/bin/python app.py rotation run
```

## Enabling Schwab execution

**Real orders have financial consequences.** Test the paper workflow, disable
any paper schedule before switching modes and use an account where this runner
has exclusive control of ETHA, SETH and SGOV. Do not run a second copy on
another host or use the legacy trader on the same account.

1. Set `TRADING_MODE=production`. Set `MAX_TRADE_AMOUNT` to a positive dollar cap and `CASH_TO_SAVE` to a nonnegative dollar reserve. Both settings are mandatory and accept cents. Retain the Massive setup. Set `APP_KEY`, `APP_SECRET` and `ACCOUNT_NUMBER` to your Schwab developer credentials and account **hash**. Use the registered `SCHWAB_CALLBACK_URL` (default `https://127.0.0.1`).
2. Run `python app.py rotation authorize` interactively on the runner. Complete [Schwabdev's OAuth flow](https://github.com/tylerebowers/Schwabdev) privately. The runner uses a dedicated token database. Repeat authorization when prompted by a failed credential check. Unattended runs never open a browser or wait for input.
3. Run `python app.py rotation check` in production mode. Verify balances and every quote. Start without pre-existing holdings in the three funds. An existing holding, unexpected fill, split or fractional reinvestment can cause reconciliation to stop. The runner cannot adopt outside positions.
4. Only when ready to submit real orders, run `python app.py rotation run --execute-live` at 8:26 a.m. Chicago time. Both the exact flag and production mode are required each time. The command does not schedule itself or close the portfolio at the end of the day.

### Troubleshooting a failed check

`python app.py rotation check` cannot submit or cancel an order. In production
it first opens a Schwab session and reads order history, balances and positions.
It then reads Massive crypto bars and ETF quotes. A transient Schwab account
read failure gets one additional snapshot attempt during `check` only. This
does not retry order placement. A failed check exits with a nonzero status.

- For a connection error, check network access to the named provider. Retry the read-only check before changing credentials. A connection error alone does not establish an authorization failure.
- For a Schwab authorization error, verify the configured account hash and run `python app.py rotation authorize` interactively if required.
- To isolate Massive on Linux or macOS, run `TRADING_MODE=paper python app.py rotation check`. This overrides the mode for that command alone. A passing paper check does not verify Schwab.

### When the budget is too small

The read-only check reports the effective reserve and cap, cash less the
reserve, the limiting account field and the estimated target share counts.
Keep this output private. `MAX_TRADE_AMOUNT` sets a ceiling. Raising it
cannot free cash held back by the reserve or increase broker capacity.
For a cash account, the app uses `cashAvailableForTrading`. For a margin
account, the default `ROTATION_FUNDING=standard` uses the lower of `availableFundsNonMarginableTrade` and
`dayTradingBuyingPower` when the latter is present. A reported zero counts.
Verify the field in Schwab and the effective settings before changing anything.

At an allocation change, the minimum budget for each ETF is its buy limit
divided by its target weight. The largest of these amounts, rounded up to
the cent, is the minimum total budget. A failed initial size check stops
before any sale or purchase. Unchanged holdings need no new entry budget.
The live run repeats the calculation with fresh quotes. A later failure
can leave orders or positions in the account.

Wait for the production check to succeed before attempting live execution.
When requesting help, share only the sanitized error line. Keep account
balances, keys, tokens and OAuth callback URLs private.

### Cash-funded sizing in a Schwab margin account

The default settings can give a zero budget when `dayTradingBuyingPower` is zero.
Schwab distinguishes [cash available to trade](https://www.schwab.com/content/how-to-understand-account-balance-and-available-margin)
from [intraday margin buying power](https://www.schwab.com/learn/story/understanding-intraday-margin-buying-power).
The rotation can hold positions overnight. To preview cash-funded sizing on
Linux or macOS, keep production mode selected and override only this one check.

```sh
ROTATION_FUNDING=cash python app.py rotation check
```

With `cash`, a nonnegative `dayTradingBuyingPower` is informational. The
runner checks `cashBalance` less `CASH_TO_SAVE`, requires
`availableFundsNonMarginableTrade` and also respects `cashAvailableForTrading`
when present in current balances. A zero in either applicable funds field
still limits purchases to zero. The total cap and whole-share rules still
apply. The runner stops on negative intraday power, a reported nonzero
margin balance, account restrictions or a detected margin call. The funding
setting does not change cash accounts, the paper book or offline simulations.

Check **Accounts → Balances → Funds Available → To Trade → Cash & Cash
Investments** in Schwab. Review the order preview and resolve any unexplained
restrictions with Schwab before enabling live purchases. This setting changes
the app's sizing calculation only. It cannot change account permissions,
enforce cash settlement at the broker or guarantee that no interest accrues.

Setting `ROTATION_FUNDING=cash` in `.env` also changes future live runs,
including existing schedules. A purchase previously blocked by a zero intraday
limit can then go through. Keep the default unless that is intentional.

### How daily execution works

- The runner accepts starts from 08:25:05 until just before 08:35 Chicago time. It skips weekends, holidays and early closes. It fetches the completed 08:24 one-minute bars for `X:BTCUSD` and `X:ETHUSD` from Massive. The first run fetches 50 prior full sessions. Later runs cache history and replay any missed decisions without submitting historical orders. The first signal starts neutral. A missing bar stops the run.
- Orders use fresh regular-session quotes from 08:30 until just before 08:35. The runner rejects pre-open, future, crossed or more than 10-second-old quotes and spreads over 50 basis points. It uses regular-session DAY limit orders at the bid for sales and ask for purchases, rounded outward to cents. This cannot guarantee auction prices or fills.
- At a change of allocation, the dollar budget is the smaller of the cap and the value of managed holdings at the bid plus available cash after the reserve, subject to the account and funding limits above. The runner floors each share count, keeps overlapping holdings, sells excess first and verifies fills and new positions before proceeding. Uninvested cash can remain. If the broker has not credited proceeds, purchases may stop.
- `MAX_TRADE_AMOUNT` applies across all legs at entry or rotation. The cap and reserve apply to sizing before fees. Market appreciation can increase exposure. Changing the cap or reserve alone does not resize an unchanged allocation. The runner leaves unrelated holdings alone. Any active account order, restricted account, unsupported managed position, or truncated order history (3,000 orders over 364 days) stops execution.
- Offline simulation uses fractional shares and opening prices. The live feed uses USD pairs, which can differ from historical USDT pairs. Paper and broker results will differ from historical returns.

### Monitoring, shutdown and recovery

The account-bound production journal, paper journal and Schwab tokens are
separate SQLite files under `~/.local/state/trading_app/rotation/`. Protect
that directory and the local `.env` as private credentials. Use persistent
local storage. A single-run lock excludes concurrent processes with the same
journal. A completed session will not run twice. Never delete the production
journal to clear an error.

- Create the file `~/.local/state/trading_app/rotation/STOP` to block new orders. Remove it to allow future runs. This does **not** cancel open orders or liquidate holdings. Use Schwab directly for urgent intervention.
- Each real order intent is committed before submission. The runner checks the order ID, symbol, side, limit, quantity, terminal status and reconciled positions. After 15 seconds of polling it requests cancellation of a still-working order and checks for confirmation. Network delays can extend that time. A crash, timeout or unconfirmed cancellation can leave an order active for the session.
- On a failure, immediately inspect Schwab's open orders, executions and holdings. The journal blocks automatic retries after an unresolved intent, rejection or partial fill. For recent events run `sqlite3 ~/.local/state/trading_app/rotation/production.sqlite3 'SELECT created_utc,kind,detail FROM events ORDER BY rowid DESC LIMIT 6'` after the runner exits.
- Resolve outstanding orders in Schwab. When the managed quantities exactly match the prior completed book, use `python app.py rotation recover --confirm-previous`. If all three positions are zero, use `python app.py rotation recover --confirm-flat`. Both verify broker state, send no trades and pause through the current Chicago date. Other discrepancies require manual review. Run `rotation check` again before resuming.

### Verification

```sh
python -m pip install pytest
python -m pytest -q test_rotation.py test_rotation_live.py
```

The tests use mocked market and brokerage responses, including the installed
SDK's request methods. They do not establish account permissions or verify
real fills.

## Try a replay

From the repository root, use a Python 3.12 environment. For simulation alone,
the only package needed is the exchange calendar.

```sh
python -m pip install 'exchange-calendars>=4.8,<5'
python app.py rotation backtest examples/rotation.csv --ledger demo-ledger.csv
python app.py rotation signal examples/rotation.csv
```

The example is synthetic and exercises all three allocations. With default
costs, the nine simulated opens end at $9,166.62. The signal command reports
the final day's rule even though a backtest reserves that open for liquidation.
Choose a new ledger filename for each run. Existing files are never overwritten.

For your own history, change the input path. Compare the default strategy with
a Treasury-only reserve, or increase the assumed execution costs.

```sh
python app.py rotation backtest rotation_history.csv --initial-cash 10000 --ledger daily.csv
python app.py rotation backtest rotation_history.csv --inverse-weight 0
python app.py rotation backtest rotation_history.csv --cost-multiplier 2
```

## Rules

At 8:25 a.m. Chicago time, compare BTC and ETH with their respective means
over the **previous 50 full US trading sessions**, excluding today. Compare
today's ETH/BTC ratio with its value 20 sessions ago.

| Allocation at entry | Conditions |
| --- | --- |
| 100% ETHA | Both prices are above their means and ETH/BTC has increased. Keep holding while both stay above their means, even if relative strength fades. |
| 25% SETH and 75% SGOV | Both prices are at or below their means and ETH/BTC has decreased. Recheck all three conditions each session and exit when any fails. |
| 100% SGOV | Neither position qualifies. |

`--inverse-weight` controls the fraction in SETH on bearish days, from 0 to 1.
The remainder goes into SGOV. SETH targets the inverse of a **daily** benchmark
move. Use the fund's own returns for longer holding periods.

## CSV format

Provide one row per full NYSE session in ascending order. Skip holidays,
weekends and early closes. A missing full session or duplicate date fails
validation. Use [the example](examples/rotation.csv) as a template.

| Columns | Values |
| --- | --- |
| `date` | Local session date in YYYY-MM-DD format. |
| `btc_0825`, `eth_0825` | Prices in the same quote currency known at 8:25 a.m. Chicago time. For one-minute bars, use the close of the bar starting at 8:24. |
| `etha_open`, `seth_open`, `sgov_open` | Split-adjusted opening prices at 8:30 a.m. Chicago time or comparable total-return indices. Required for backtesting after the warm-up. |
| `etha_distribution`, `seth_distribution`, `sgov_distribution` | Optional split-adjusted cash per share. Use zero when none is due. Omit these columns if the price series already includes distributions. |

The first 50 rows supply coin history only. A signal needs at least 51 rows,
and a backtest needs at least 52. Each invocation replays from the beginning
with no prior position. Append new observations to the same history to preserve
the ETHA holding rule. For a pre-open signal, only the first three columns are
needed. Check the printed date because the program does not verify data freshness.

## Accounting and tests

The simulation starts with $10,000 by default. It values fractional positions
at the open and credits distributions to existing holders before any switch.
Roll distributions on skipped sessions into the next full-session row. This
assumes immediate reinvestment. Weights drift between allocation changes.
Each switch sells the old allocation and buys the new one, including any
overlapping SGOV holding. The last open closes all positions.

Round-trip friction is 0.05% for ETHA, 0.25% for SETH and 0.02% for SGOV,
split equally between purchase and sale. The ledger records daily dollar
holdings, fees, account value and drawdown from the running peak. Returns
cover the full period. The model excludes taxes, liquidity constraints and
intraday drawdowns. Opening prices do not guarantee fills.

## Original live app

The original workflow is separate. It needs its own compatible Schwab client,
a logs directory and PostgreSQL migrations. Its `order_place` and `order_cancel`
methods are absent in the rotation environment's `schwabdev` 4.0.0. Keep the
legacy environment separate.

### How the original live app sizes trades

The existing Polygon client requests real-time stock and forex data using
`EQUITY_API_KEY` and `CURRENCY_API_KEY`. Verify that your
[Massive](https://massive.com/blog/polygon-is-now-massive) plan covers both
feeds. The live trader does not fetch BTC and ETH for the rotation strategy.

For each purchase, [AccountStatus](api/account_status.py) takes the smaller of
Schwab's day-trading buying power and its cash balance less `CASH_TO_SAVE`
(the reserve is truncated to whole dollars). It divides that amount by the
symbol's bid and rounds to the nearest whole share. `NUM_CLIENTS` is parsed
but does not divide the budget. There is no fixed per-trade dollar limit.
Rounding up and a fill above the bid can both reduce the intended reserve.
