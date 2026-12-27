# TQQQ swing strategy

Use `python app.py trend` for this strategy. The bare `python app.py` command is the legacy trading system and is blocked when `TRADING_MODE` is set.

At each regular US equity open, use the **previous completed QQQ session** to decide what to hold.

* Buy TQQQ when QQQ closed strictly above its 150-session simple moving average and annualized volatility was strictly below 35%. Volatility is the sample standard deviation of the latest 20 simple close-to-close returns times √252.
* Otherwise sell TQQQ and hold cash. With `TREND_SGOV=true`, move into SGOV on the sixth consecutive defensive signal. The count uses market history, including sessions before the app started.
* Return to TQQQ at the first eligible open. Hold unchanged positions without resizing. No inverse ETF, intraday stop or margin borrowing is part of the strategy.

TQQQ is leveraged and resets daily. Large losses and overnight gaps are possible. A missed or rejected exit can leave the account exposed. Monitor each run.

## Paper mode

Use Python 3.12 in a separate virtual environment. The trend commands do not require PostgreSQL or the legacy streaming stack.

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-trend.txt
cp -n .env.example .env
```

Edit the repository's `.env` without replacing existing credentials. Shell variables take precedence. Keep `.env` private.

| Setting | Meaning |
| --- | --- |
| `TRADING_MODE=paper` | Default. No Schwab connection or real orders. |
| `EQUITY_API_KEY` | Massive stocks key. Falls back to `MASSIVE_API_KEY`. Requires split-adjusted daily QQQ bars and real-time last NBBO for traded ETFs. |
| `PAPER_INITIAL_CASH=10000` | Starting balance for a new paper journal. Paper fills at the quoted limit, without distributions, interest or fees. |
| `MAX_TRADE_AMOUNT=uncapped` | Reinvest all spendable cash at each new entry. Default in paper mode. Production requires an explicit value. A positive dollar amount still limits each purchase. |
| `CASH_TO_SAVE=0` | Dollars of cash to leave untouched. Set explicitly in production. |
| `TREND_SGOV=false` | Optional five-session cash wait followed by SGOV when true. |

```bash
python app.py trend check
python app.py trend run
```

`check` previews the current session, or the next session after the close or on holidays. It submits no orders. Quotes shown outside market hours may be stale. A flat cash signal does not request ETF quotes.

Launch `run` **once each trading morning**, for example at 08:20 America/Chicago. It waits until 08:25 to prepare, then until the 08:30 open. It skips non-sessions, refuses new orders from 08:35 onward and exits after processing one session. It does not schedule tomorrow's run. If data is unavailable, inspect the failure before trying again. A completed session will not trade twice.

## Schwab production

Use one machine, one account and one runner. Start with no TQQQ or SGOV holdings and no open orders. Both tickers are reserved for this strategy even when SGOV is disabled. Disable dividend reinvestment for both. Avoid simultaneous manual or automated trades, including other strategies using the same cash.

**To enable full compounding**, replace `MAX_TRADE_AMOUNT=10000` with `MAX_TRADE_AMOUNT=uncapped` in your existing configuration. Review `CASH_TO_SAVE` first. This uses all eligible account cash above the reserve, including deposits and proceeds from unrelated sales. Existing numeric caps remain in effect. Missing or blank values stop production startup.

For example, after a sale leaves $15,500 in cash with a $500 reserve, the next entry can use up to $15,000, subject to Schwab limits and whole-share rounding. Losses also reduce the next purchase. Changing this setting leaves existing positions unchanged until the strategy exits and reenters.

Set `TRADING_MODE=production` and supply `APP_KEY`, `APP_SECRET`, `ACCOUNT_NUMBER` (Schwab account **hash**, not the displayed number) and the registered `SCHWAB_CALLBACK_URL` (default `https://127.0.0.1`). Authorize interactively on the machine and OS account that will run the strategy. Repeat authorization if refresh access expires.

```bash
python app.py trend authorize
python app.py trend check
```

Verify the account, positions, cash and signal before enabling orders. For full compounding, confirm that `check` shows `uncapped (all spendable cash)` and the intended cash reserve. Only the following command in production can send live orders.

```bash
python app.py trend run --execute-live
```

The runner sells first, verifies the fill and re-reads balances. It sizes whole shares using cash after reserve, reported trading funds and any optional numeric cap. It checks `cashAvailableForTrading` for cash accounts and `availableFundsNonMarginableTrade` for margin accounts, plus cash available for trading when reported. Neither this strategy nor legacy `api/account_status.py` uses `dayTradingBuyingPower`. Reported restrictions, margin debt or calls can still block the trend runner. If funds cannot buy one share, it stays in cash and reevaluates next session.

Orders are regular-session DAY limits at the ask for buys or bid for sells, rounded outward to cents. The runner rejects pre-open quotes, quotes over 10 seconds old, future timestamps and spreads over 0.5%. It requests cancellation for a still-working order after about 15 seconds of polling. **A timeout or process exit does not guarantee cancellation.** Inspect orders in Schwab immediately after any failure.

## Stopping and recovery

Private state lives in `~/.local/state/trading_app/trend/`. Protect the token database and separate paper and production SQLite journals. Create a file called `STOP` in that directory to block new orders. This also blocks exits and does not cancel existing orders. Remove it only after review.

Unresolved submissions, partial fills, open orders or positions inconsistent with the journal block normal trading. Never delete the production journal to resume. Check all fills and working orders in Schwab and manually reconcile positions first. Use **one** recovery command according to the verified position.

* `python app.py trend recover --confirm-flat` requires no TQQQ or SGOV.
* `python app.py trend recover --confirm-previous` requires the exact last completed holdings.

Recovery verifies holdings, records the reconciled state and pauses through today. It does not trade.

## Offline replay

```bash
python app.py trend backtest daily.csv --initial 10000 --bps 5
python app.py trend backtest daily.csv --cap 10000 --sgov
```

Supply ascending consecutive NYSE sessions with ISO dates and columns `date,qqq_close,tqqq_open,tqqq_close`. Add `sgov_open,sgov_close` for SGOV. Use split-adjusted QQQ closes and consistently adjusted ETF opens and closes, including distributions for total-return comparisons. The first 150 rows (155 with SGOV) are warm-up only.

Replay ignores `.env`. It compounds the entire balance by default, assumes fractional fills at the next open and charges five basis points per side, including liquidation at the final close. With a cap, it targets the study's capped allocation weight after entry costs. Drawdown uses open and close marks. Actual orders use whole shares, current quotes and the configured cash limits. The replay omits taxes, cash interest, intraday extremes and failed fills.

Run the standalone tests with `python -m pip install pytest` and `python -m pytest -q test_trend.py`. The full suite also needs the legacy dependencies.
