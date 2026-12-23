# Trading app

## Choose the mode before starting

| Command | What happens |
| --- | --- |
| `python app.py rotation backtest examples/rotation.csv` | Replay the sample offline with simulated positions and fills. |
| `python app.py rotation signal examples/rotation.csv` | Show the allocation for the last date in the file. |
| `python app.py --help` | Show the offline command options. |
| `python app.py` | **Live trading.** The existing broker workflow can place real orders. |

The rotation strategy is simulation-only. Both rotation commands read local
files without connecting to Schwab, Polygon or PostgreSQL. Neither command
fetches live data, schedules future runs or updates a brokerage account.
Running the app without arguments starts the original trading strategy.

**No `.env` file or API keys are needed for rotation.** The simulation settings
are command-line options. There is no `PROD` or `TEST_MODE` environment switch.

[.env.example](.env.example) documents the separate live app's inputs.
It contains no credentials or recommended trading thresholds. Keep your own
account hash, API keys and PostgreSQL credentials in the ignored local `.env`.
The live path also needs a compatible `schwabdev` installation, an existing
`logs/` directory and the database migrations. Verify compatibility before
live use. For example, this repository calls `order_place` and `order_cancel`,
which are absent in `schwabdev` 4.0.0.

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

Run the rotation tests without broker credentials.

```sh
python -m pip install pytest
python -m pytest -q test_rotation.py
```
