"""Offline tests. All market, clock and Schwab calls are local fakes."""
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from trend import cli
from trend.backtest import replay
from trend.broker import Order, Paper, Schwab, check_order_tree, parse_account
from trend.data import CT, ET, Massive, Quote, prior_sessions, trade_day
from trend.engine import budget, run_day
from trend.journal import journal
from trend.settings import Halt, Settings
from trend.strategy import decide

NOW = datetime(2026, 12, 24, 8, 31, tzinfo=CT)
DAY = NOW.date()
RISING = list(map(D, range(100, 255)))
FALLING = RISING[::-1]
ENV = dict(MASSIVE_API_KEY="sample")
PROD = dict(**ENV, TRADING_MODE="production", ACCOUNT_NUMBER="example",
            MAX_TRADE_AMOUNT="10000", CASH_TO_SAVE="500")


@pytest.fixture
def cfg(tmp_path):
    return replace(Settings.load(ENV), root=tmp_path)


def market(prices, instant=NOW):
    return SimpleNamespace(closes=lambda day: prices,
                           quote=lambda symbol: Quote(D("99.99"), D("100"), instant))


def process(cfg, log, broker, prices=RISING, instant=NOW, quote_time=None):
    run_day(cfg, instant.date(), log.last(), market(prices, quote_time or instant),
            broker, log, clock=lambda: instant, sleep=lambda _: None)


def test_trend_and_volatility_filters():
    assert decide(RISING).target == "TQQQ"
    assert decide([D(10)] * 150).target == "CASH"
    assert decide(FALLING).target == "CASH"
    spike = decide(RISING[:-1] + [D(300)])
    assert spike.close > spike.average and spike.volatility > .35
    assert spike.target == "CASH"
    with pytest.raises(Halt):
        decide(RISING[-149:])


def test_sgov_requires_six_defensive_signals_and_exits_immediately():
    closes = [D(100)] * 149 + [D(101)] + [D(99)] * 5
    assert decide(closes, True).target == "CASH"
    assert decide(closes + [D(99)], True).target == "SGOV"
    assert decide(closes + [D(99), D(102)], True).target == "TQQQ"


def test_calendar_and_early_close():
    assert trade_day(NOW) == DAY
    assert trade_day(NOW + timedelta(days=1)) is None
    assert trade_day(NOW.replace(hour=12), preview=True) == date(2026, 12, 28)
    with pytest.raises(Halt, match="closed"):
        trade_day(NOW.replace(minute=35))


def test_massive_uses_only_completed_sessions(cfg):
    days = prior_sessions(DAY, False)
    assert len(days) == 150 and days[-1] == DAY - timedelta(days=1)
    bars = [{"c": i + 1, "t": int(datetime(d.year, d.month, d.day, tzinfo=ET).timestamp()*1000)}
            for i, d in enumerate(days)]
    http = Mock()
    http.get.return_value.status_code = 200
    http.get.return_value.json.return_value = dict(status="OK", ticker="QQQ", adjusted=True,
                                                   results=bars)
    source = Massive(cfg, http)
    assert source.closes(DAY) == list(range(1, 151))
    assert http.get.call_args.args[0].endswith(str(days[-1]))
    bars.pop(12)
    with pytest.raises(Halt, match="Missing QQQ"):
        source.closes(DAY)


def test_check_does_not_place_orders(monkeypatch, cfg, capsys):
    source = Mock(wraps=market(RISING))
    source.http = Mock()
    monkeypatch.setattr(cli, "Massive", lambda _: source)
    monkeypatch.setattr(cli, "now", lambda: NOW)
    monkeypatch.setattr(Settings, "load", lambda env: cfg)
    monkeypatch.setattr(cli, "schwab_client", Mock(side_effect=AssertionError))
    monkeypatch.setattr(Paper, "execute", Mock(side_effect=AssertionError))
    cli.dispatch(SimpleNamespace(command="check"), ENV)
    assert "uncapped (all spendable cash)" in capsys.readouterr().out
    source.quote.assert_called_once_with("TQQQ")
    with journal(cfg) as log:
        assert log.last() == {}


def test_reinvest_profits_above_initial_cash_with_reserve(cfg):
    cfg = replace(cfg, reserve=D("500"))
    paper = Paper(D("10500"), {})
    with journal(cfg) as log:
        process(cfg, log, paper)
        assert log.last()["shares"] == {"TQQQ": 100}
        sale = NOW + timedelta(days=4)
        source = market(FALLING, sale)
        source.quote = lambda symbol: Quote(D("150"), D("150.01"), sale)
        run_day(cfg, sale.date(), log.last(), source, paper, log, clock=lambda: sale)
        assert paper.snapshot().cash == D("15500")
        process(cfg, log, paper, instant=NOW + timedelta(days=5))
        assert log.last()["shares"] == {"TQQQ": 150}
        assert paper.snapshot().cash == D("500")


def test_production_compounding_honors_reserve_and_schwab_limits():
    cfg = Settings.load({**PROD, "MAX_TRADE_AMOUNT": "uncapped"})
    book = margin(cashBalance=15500, availableFundsNonMarginableTrade=20000)
    assert budget(cfg, book) == 15000
    assert budget(Settings.load(PROD), book) == 10000
    assert budget(cfg, margin(cashBalance=15500, availableFundsNonMarginableTrade=11200)) == 11200
    with pytest.raises(Halt, match="MAX_TRADE_AMOUNT"):
        Settings.load({k: v for k, v in PROD.items() if k != "MAX_TRADE_AMOUNT"})


def test_cash_hold_exit_and_duplicate_launch(cfg):
    cfg = replace(cfg, reserve=D("100.01"))
    paper = Paper(D(10000), {})
    with journal(cfg) as log:
        process(cfg, log, paper)
        assert log.last()["shares"] == {"TQQQ": 98}
        assert paper.snapshot().cash == 200
        process(cfg, log, paper, FALLING)
        assert paper.snapshot().shares == {"TQQQ": 98}
    with journal(cfg) as log:
        process(replace(cfg, cap=D(500)), log, paper, instant=NOW + timedelta(days=4))
        assert paper.snapshot().shares == {"TQQQ": 98}
        process(cfg, log, paper, FALLING, NOW + timedelta(days=5))
        assert paper.snapshot().shares == {}
        assert paper.snapshot().cash == D("9999.02")


def test_sgov_sale_funds_next_buy(cfg):
    cfg = replace(cfg, sgov=True, cap=D(300))
    paper = Paper(D(350), {})
    with journal(cfg) as log:
        process(cfg, log, paper, FALLING)
        assert log.last()["shares"] == {"SGOV": 3}
        process(cfg, log, paper, instant=NOW + timedelta(days=4))
        assert paper.snapshot().shares == {"TQQQ": 3}
        assert paper.snapshot().cash == D("49.97")


def test_preopen_wait_and_no_partial_shares(cfg):
    clock = [NOW.replace(minute=25)]
    start = NOW.replace(minute=30)

    def sleep(seconds):
        clock[0] += timedelta(seconds=seconds)

    with journal(cfg) as log:
        run_day(cfg, DAY, {}, market(RISING, start), Paper(D(99), {}), log,
                clock=lambda: clock[0], sleep=sleep)
        assert clock[0] == start
        assert log.last()["shares"] == {}


def test_refuse_stale_quotes_untracked_positions_and_stop(cfg):
    paper = Paper(D(1000), {})
    with journal(cfg) as log:
        with pytest.raises(Halt, match="Stale"):
            process(cfg, log, paper, quote_time=NOW - timedelta(seconds=11))
        with pytest.raises(Halt, match="positions differ"):
            process(cfg, log, Paper(D(0), {"TQQQ": 10}))
        (cfg.root / "STOP").touch()
        with pytest.raises(Halt, match="STOP"):
            process(cfg, log, paper)
        assert log.last() == {} and paper.snapshot().cash == 1000


@pytest.mark.parametrize("env,flag", [(PROD, False), (ENV, True)])
def test_live_requires_both_switches(env, flag):
    with pytest.raises(Halt, match="--execute-live"):
        cli.dispatch(SimpleNamespace(command="run", execute_live=flag), env)


@pytest.mark.parametrize("key,value", [("CASH_TO_SAVE", ""), ("CASH_TO_SAVE", "-1"),
                                       ("MAX_TRADE_AMOUNT", ""), ("MAX_TRADE_AMOUNT", "uncap"),
                                       ("MAX_TRADE_AMOUNT", "0"), ("MAX_TRADE_AMOUNT", "NaN"),
                                       ("TREND_SGOV", "yes")])
def test_production_settings_fail_closed(key, value):
    with pytest.raises(Halt):
        Settings.load({**PROD, key: value})


def margin(**fields):
    balances = {"cashBalance": 1000, "availableFundsNonMarginableTrade": 950, **fields}
    return parse_account({"securitiesAccount": {"type": "MARGIN", "currentBalances": balances}})


def test_cash_limits_survive_removal_of_dtbp():
    assert margin().spendable(D(0)) == 950
    assert margin(dayTradingBuyingPower=0).spendable(D(100)) == 900
    assert margin(dayTradingBuyingPower=None, cashAvailableForTrading=400).spendable(D(100)) == 400
    assert margin(cashBalance=-1, buyingPower=10000).spendable(D(0)) == 0
    with pytest.raises(Halt):
        margin(maintenanceCall=10)
    with pytest.raises(Halt):
        margin(marginBalance=-1)
    with pytest.raises(Halt):
        check_order_tree({"status": "FILLED", "childOrderStrategies": [{"status": "WORKING"}]})


def test_journal_lock_and_owner(cfg):
    with journal(cfg) as log:
        log.record("complete", shares={})
        with pytest.raises(Halt, match="locked"), journal(cfg):
            pass
    with pytest.raises(Halt, match="different account"), journal(replace(cfg, account="other")):
        pass


def test_uncertain_post_blocks_repeat(cfg):
    client = Mock()
    client.place_order.side_effect = TimeoutError
    broker = Schwab(client, "example", lambda: NOW)
    with journal(cfg) as log, pytest.raises(TimeoutError):
        broker.execute(Order("TQQQ", "BUY", 2, D(100)), log, lambda: None)
    with journal(cfg) as log, pytest.raises(Halt, match="Unresolved"):
        log.last()
    client.place_order.assert_called_once()


@pytest.mark.parametrize("status,qty", [("CANCELED", 1), ("FILLED", 1), ("REJECTED", 0)])
def test_incomplete_sale_never_proceeds_to_buy(cfg, status, qty):
    client = Mock()
    broker = Schwab(client, "example", lambda: NOW)
    broker.snapshot = Mock(return_value=Paper(D(500), {"SGOV": 2}).snapshot())
    client.place_order.return_value = SimpleNamespace(status_code=201, headers={"Location": "/12"})
    expected = Order("SGOV", "SELL", 2, D("99.99")).payload()
    response = client.order_details.return_value
    response.status_code = 200
    response.json.return_value = dict(expected, orderId=12, status=status, filledQuantity=qty)
    with journal(cfg) as log:
        log.record("complete", shares={"SGOV": 2})
        with pytest.raises(Halt, match="Incomplete fill"):
            process(cfg, log, broker)
        with pytest.raises(Halt, match="Unresolved"):
            log.last()
    client.place_order.assert_called_once_with("example", expected)


def test_replay_only_sees_yesterdays_close(tmp_path):
    path = tmp_path / "history.csv"
    lines = ["date,qqq_close,tqqq_open,tqqq_close"]
    lines.extend(f"{d},{i+100},10,10" for i, d in enumerate(prior_sessions(DAY, False)))
    # Today's QQQ plunge must not prevent the previous close's entry at $10.
    lines.append(f"{DAY},1,10,12")
    path.write_text("\n".join(lines))
    assert replay(path, bps="0") == 12000
    assert replay(path, bps="0", cap="5000") == 11000
    assert replay(path) == 12000 * D(".9995")**2
    lines.pop(50)
    path.write_text("\n".join(lines))
    with pytest.raises(Halt, match="warm-up"):
        replay(path)


def test_live_fill_reconciled_before_completion(cfg):
    cfg = replace(cfg, mode="production", account="mock")
    client = Mock()
    client.account_orders.return_value.status_code = 200
    client.account_orders.return_value.json.side_effect = [[], [{"orderId": 42, "status": "FILLED"}]]
    client.account_details.return_value.status_code = 200

    def snapshot(cash, positions):
        balances = dict(cashBalance=cash, availableFundsNonMarginableTrade=cash,
                        dayTradingBuyingPower=0)
        return {"securitiesAccount": dict(type="MARGIN", currentBalances=balances,
                                          positions=positions)}

    position = dict(instrument={"symbol": "TQQQ"}, longQuantity=3, shortQuantity=0)
    client.account_details.return_value.json.side_effect = [snapshot(350, []), snapshot(50, [position])]
    client.place_order.return_value = SimpleNamespace(status_code=201, headers={"Location": "/42"})
    expected = Order("TQQQ", "BUY", 3, D("100.00")).payload()
    client.order_details.return_value.status_code = 200
    client.order_details.return_value.json.return_value = dict(expected, orderId=42, status="FILLED",
                                                               filledQuantity=3)
    with journal(cfg) as log:
        process(cfg, log, Schwab(client, "mock", lambda: NOW))
        assert log.last()["shares"] == {"TQQQ": 3}
    client.place_order.assert_called_once_with("mock", expected)


def test_cancel_unfilled_limit_and_require_recovery(cfg, monkeypatch):
    client = Mock()
    order = Order("TQQQ", "BUY", 3, D("100.00"))
    client.place_order.return_value = SimpleNamespace(status_code=201, headers={"Location": "/42"})
    client.order_details.return_value.status_code = 200
    client.order_details.return_value.json.side_effect = [
        dict(order.payload(), orderId=42, status=status, filledQuantity=0)
        for status in ("WORKING", "CANCELED")]
    client.cancel_order.return_value.status_code = 200
    broker = Schwab(client, "mock", lambda: NOW, sleep=lambda _: None)
    monkeypatch.setattr("trend.broker.time", SimpleNamespace(monotonic=Mock(side_effect=[0, 16])))
    with journal(cfg) as log:
        with pytest.raises(Halt, match="Incomplete"):
            broker.execute(order, log, lambda: None)
        with pytest.raises(Halt, match="Unresolved"):
            log.last()
    client.cancel_order.assert_called_once_with("mock", "42")
    client.place_order.assert_called_once()
