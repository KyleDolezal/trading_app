"""No network access or real credentials. Exercise paper and Schwab paths."""

import argparse
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal as D
import runpy
import sys
from unittest.mock import Mock

import pytest
import requests

from rotation import Snapshot
from rotation_cli import run
from rotation_live import cli
from rotation_live.broker import Account, Order, Paper, Schwab, parse_account
from rotation_live.data import CT, Massive, Quote, bar_start, sessions
from rotation_live.engine import check, paper_account, run_day, scheduled_day, signal_for
from rotation_live.journal import journal
from rotation_live.settings import Halt, Settings

DAY = date(2026, 12, 22)
AT = datetime(2026, 12, 22, 8, 30, 2, tzinfo=CT)
LIVE = dict(TRADING_MODE="production", CASH_TO_SAVE="500", MAX_TRADE_AMOUNT="1000",
            ACCOUNT_NUMBER="sample-account-hash", MASSIVE_API_KEY="placeholder",
            APP_KEY="placeholder", APP_SECRET="placeholder")


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Unexpected external request")
    monkeypatch.setattr(requests.Session, "request", forbidden)


@pytest.fixture
def cfg(tmp_path):
    return replace(Settings.load({"MASSIVE_API_KEY": "test", "PAPER_INITIAL_CASH": "1500",
                                  "MAX_TRADE_AMOUNT": "1000", "CASH_TO_SAVE": "500"}),
                   root=tmp_path)


class Market:
    def __init__(self, today=(110, 12), at=AT):
        self.today, self.at = today, at

    def history(self, days, cache):
        return [Snapshot(d, 100, 10) for d in days[:-1]] + [Snapshot(days[-1], *self.today)]

    def quote(self, symbol):
        cost = D({"ETHA": "30", "SETH": "25", "SGOV": "100"}[symbol])
        return Quote(cost - D(".01"), cost, self.at)


def response(data=None, code=200, headers=None):
    result = Mock(status_code=code, headers=headers or {})
    result.json.return_value = data
    return result


def balances(qty=0, cash=1500):
    return {"securitiesAccount": {
        "type": "CASH",
        "currentBalances": {"cashBalance": cash, "cashAvailableForTrading": cash},
        "positions": [{"instrument": {"symbol": "OTHER"}, "longQuantity": 7},
                      {"instrument": {"symbol": "ETHA"}, "longQuantity": qty,
                       "shortQuantity": 0}]}}


def test_defaults_and_credentials(cfg):
    assert cfg.mode == "paper" and cfg.account == "" and cfg.weight == D(".25")
    settings = Settings.load(dict(EQUITY_API_KEY="stk", CURRENCY_API_KEY="fx"))
    assert (settings.stocks_key, settings.crypto_key) == ("stk", "fx")
    assert "placeholder" not in repr(Settings.load(LIVE))


@pytest.mark.parametrize("overrides", [
    {"MAX_TRADE_AMOUNT": ""}, {"MAX_TRADE_AMOUNT": "-1"}, {"MAX_TRADE_AMOUNT": "nan"},
    {"MAX_TRADE_AMOUNT": "0"}, {"CASH_TO_SAVE": ""}, {"CASH_TO_SAVE": "1.234"},
    {"CASH_TO_SAVE": "-1"}, {"INVERSE_WEIGHT": "1.1"}, {"INVERSE_WEIGHT": "-0.1"},
    {"INVERSE_WEIGHT": "nan"}, {"ACCOUNT_NUMBER": ""}, {"TRADING_MODE": "prod"},
    {"MASSIVE_API_KEY": ""}])
def test_bad_settings_block_live_execution(overrides):
    with pytest.raises(Halt):
        Settings.load({**LIVE, **overrides})


@pytest.mark.parametrize("mode,armed", [("production", False), ("paper", True)])
def test_must_opt_in_twice(mode, armed):
    with pytest.raises(Halt, match="both"):
        cli.dispatch(argparse.Namespace(mode="run", execute_live=armed), {**LIVE, "TRADING_MODE": mode})


def test_no_abbreviated_live_flag():
    with pytest.raises(SystemExit) as exc:
        run(["rotation", "run", "--execute"])
    assert exc.value.code == 2


def test_no_argument_legacy_guard(monkeypatch):
    monkeypatch.setenv("TRADING_MODE", "paper")
    monkeypatch.setattr(sys, "argv", ["app.py"])
    with pytest.raises(SystemExit, match="Rotation configured"):
        runpy.run_path("app.py", run_name="__main__")


def test_full_calendar_and_utc_conversion():
    assert scheduled_day(AT) == DAY
    assert scheduled_day(AT.replace(day=20)) is None
    assert scheduled_day(AT.replace(day=25)) is None
    assert scheduled_day(AT.replace(day=24)) is None
    assert date(2026, 11, 27) not in sessions(DAY)
    assert bar_start(DAY) == int(datetime.fromisoformat("2026-12-22T14:24:00+00:00").timestamp() * 1000)
    assert bar_start(date(2026, 6, 1)) == int(
        datetime.fromisoformat("2026-06-01T13:24:00+00:00").timestamp() * 1000)


@pytest.mark.parametrize("minute", [24, 35, 59])
def test_refuses_outside_window(minute):
    with pytest.raises(Halt, match="Start between"):
        scheduled_day(AT.replace(minute=minute))


def test_massive_batched_exact_bars_and_cache(cfg):
    http = Mock()
    days = sessions(DAY)

    def fetch(url, **kwargs):
        ticker = url.split("/")[6]
        start, end = map(int, url.split("/")[-2:])
        assert end - start < 50000 * 60000
        assert kwargs["headers"]["Authorization"] == "Bearer test"
        assert "apiKey" not in kwargs["params"]
        rows = [{"t": bar_start(d), "c": 12 if ticker == "X:ETHUSD" else 110}
                for d in days if start <= bar_start(d) <= end]
        rows.append({"t": end + 1, "c": 9999})  # later minute must never enter signal
        return response({"status": "OK", "ticker": ticker, "results": rows})

    http.get.side_effect = fetch
    market = Massive(cfg, http)
    signal, cache = signal_for(market, DAY, {})
    assert signal.snapshot == Snapshot(DAY, 110, 12)
    assert len(cache) == 50
    assert 4 <= http.get.call_count <= 8
    http.get.reset_mock()
    market.history(days, [(d.isoformat(), 110, 12) for d in days])
    assert http.get.call_count == 2


@pytest.mark.parametrize("problem", ["missing", "duplicate", "wrong", "truncated", "delayed"])
def test_rejects_incomplete_crypto_data(cfg, problem):
    row = {"t": bar_start(DAY), "c": 100}
    data = {"ticker": "X:BTCUSD", "status": "OK", "results": [row]}
    if problem == "missing":
        row["t"] -= 60000
    elif problem == "duplicate":
        data["results"].append(row)
    elif problem == "wrong":
        data["ticker"] = "X:ETHUSD"
    elif problem == "truncated":
        data["next_url"] = "unused"
    else:
        data["status"] = "DELAYED"
    http = Mock()
    http.get.return_value = response(data)
    with pytest.raises(Halt):
        Massive(cfg, http).history([DAY], [])


def test_real_quote_schema_and_tick_rounding(cfg):
    http = Mock()
    row = {"p": 20.001, "P": 20.019, "T": "SETH", "s": 2, "S": 10,
           "t": int(AT.timestamp()) * 10**9}
    http.get.return_value = response({"status": "OK", "results": row})
    quote = Massive(cfg, http).quote("SETH")
    quote.validate(AT)
    assert quote.limit("BUY") == D("20.02")
    assert quote.limit("SELL") == D("20.00")
    for patch in [{"p": 21}, {"p": 0}, {"s": 0}, {"T": "ETHA"}]:
        http.get.return_value = response({"status": "OK", "results": {**row, **patch}})
        with pytest.raises(Halt):
            Massive(cfg, http).quote("SETH")


@pytest.mark.parametrize("offset", [-3, -11, 1])
def test_preopen_stale_or_future_quote_rejected(cfg, offset):
    market = Market(at=AT + timedelta(seconds=offset))
    with journal(cfg) as log, pytest.raises(Halt, match="quote"):
        run_day(cfg, DAY, {}, market, Paper(1500, {}), log, clock=lambda: AT, sleep=lambda _: None)


def test_spread_and_stop_file(cfg):
    with pytest.raises(Halt, match="spread"):
        Quote(D(10), D("10.06"), AT).validate(AT)
    (cfg.root / "STOP").touch()
    with journal(cfg) as log, pytest.raises(Halt, match="STOP"):
        run_day(cfg, DAY, {}, Market(), Mock(), log, clock=lambda: AT)


def test_default_cli_paper_persists_and_never_connects_schwab(cfg, monkeypatch):
    monkeypatch.setattr(cli.Settings, "load", lambda env: cfg)
    monkeypatch.setattr(cli, "Massive", lambda settings: Market())
    monkeypatch.setattr(cli, "now", lambda: AT)
    monkeypatch.setattr(cli, "schwab_client", lambda *a: pytest.fail("Schwab in paper mode"))
    monkeypatch.setattr(cli, "run_day", lambda *args: run_day(*args, clock=lambda: AT))
    run(["rotation", "run"])
    run(["rotation", "run"])
    with journal(cfg) as log:
        state = log.last()
        assert state["shares"] == {"ETHA": 33} and D(state["cash"]) == 510
        assert log.db.execute("select count(*) from events").fetchone()[0] == 1


def test_waits_until_open_and_refuses_overslept_orders(cfg):
    early = AT.replace(minute=26)
    times = iter([early, AT.replace(minute=36)])
    broker = Mock()
    sleep = Mock()
    with journal(cfg) as log, pytest.raises(Halt, match="closed"):
        run_day(cfg, DAY, {}, Market(), broker, log, clock=lambda: next(times), sleep=sleep)
    sleep.assert_called_once_with(239)
    broker.execute.assert_not_called()


def test_continuity_hold_then_exit_then_net_sell_before_buy(cfg):
    cfg = replace(cfg, paper_cash=D(2000))
    with journal(cfg) as log:
        for date_, prices, expected in [
            (18, (110, 12), {"ETHA": 33}),
            (21, (120, 11), {"ETHA": 33}),  # no longer outperforming
            (22, (100, 10), {"SGOV": 10}),
            (23, (90, 8), {"SETH": 10, "SGOV": 7})]:
            instant = AT.replace(day=date_)
            state = log.last()
            broker = paper_account(cfg, state)
            broker.execute = Mock(wraps=broker.execute)
            run_day(cfg, instant.date(), state, Market(prices, instant), broker,
                    log, clock=lambda: instant)
            assert log.last()["shares"] == expected
            if date_ == 21:
                broker.execute.assert_not_called()
        assert [(a.args[0].symbol, a.args[0].side, a.args[0].quantity)
                for a in broker.execute.call_args_list] == [("SGOV", "SELL", 3), ("SETH", "BUY", 10)]


def test_bear_mix_respects_reserve_and_aggregate_cap(cfg):
    with journal(cfg) as log:
        broker = Paper(D(1400), {})
        run_day(cfg, DAY, {}, Market((90, 8)), broker, log, clock=lambda: AT)
        assert log.last()["shares"] == {"SETH": 9, "SGOV": 6}
        assert D(log.last()["cash"]) == 575


def test_read_only_check_and_unknown_holdings(cfg):
    broker = Mock()
    broker.snapshot.return_value = Account(1500, 1500, {})
    check(cfg, {}, Market(), broker, clock=lambda: AT)
    broker.execute.assert_not_called()
    broker.snapshot.return_value = Account(1500, 1500, {"SGOV": 1})
    with journal(cfg) as log, pytest.raises(Halt, match="differ"):
        run_day(cfg, DAY, {}, Market(), broker, log, clock=lambda: AT)
    broker.execute.assert_not_called()


def test_journal_exclusion_binding_and_interruption(cfg):
    with journal(cfg) as log:
        log.record("intent", symbol="ETHA")
        with pytest.raises(Halt, match="locked"), journal(cfg):
            pass
    with journal(cfg) as log, pytest.raises(Halt, match="Unresolved"):
        log.last()
    with pytest.raises(Halt, match="different account"), journal(replace(cfg, account="other")):
        pass
    with journal(replace(cfg, mode="production")) as log:
        assert log.last() == {}


def test_margin_cap_and_unsupported_positions():
    data = balances()
    account = data["securitiesAccount"]
    account["type"] = "MARGIN"
    account["currentBalances"].update(availableFundsNonMarginableTrade=900, dayTradingBuyingPower=750)
    assert parse_account(data).spendable(500) == 750
    account["positions"][1]["longQuantity"] = 1.2
    with pytest.raises(Halt):
        parse_account(data)
    account["positions"][1].update(longQuantity=1, shortQuantity=1)
    with pytest.raises(Halt):
        parse_account(data)


def schwab_fixtures():
    client = Mock()
    client.account_orders.return_value = response([])
    client.account_details.side_effect = [response(balances()), response(balances(33, 510))]
    client.place_order.return_value = response(code=201, headers={"Location": "/orders/42"})
    detail = {**Order("ETHA", "BUY", 33, D("30.00")).payload(),
              "orderId": 42, "status": "FILLED", "filledQuantity": 33}
    client.order_details.return_value = response(detail)
    return client, detail


def test_full_production_path_mocked_schwab(cfg, monkeypatch):
    live = replace(Settings.load(LIVE), root=cfg.root)
    client, detail = schwab_fixtures()
    monkeypatch.setattr(cli.Settings, "load", lambda env: live)
    monkeypatch.setattr(cli, "schwab_client", lambda *args, **kwargs: client)
    monkeypatch.setattr(cli, "Massive", lambda settings: Market())
    monkeypatch.setattr(cli, "now", lambda: AT)
    monkeypatch.setattr(cli, "run_day", lambda *args: run_day(*args, clock=lambda: AT))
    run(["rotation", "run", "--execute-live"])
    run(["rotation", "run", "--execute-live"])
    client.place_order.assert_called_once_with(live.account, {
        "session": "NORMAL", "duration": "DAY", "orderType": "LIMIT",
        "orderStrategyType": "SINGLE", "price": "30.00",
        "orderLegCollection": [{"instruction": "BUY", "quantity": 33,
                                "instrument": {"symbol": "ETHA", "assetType": "EQUITY"}}]})
    client.order_details.assert_called_once_with(live.account, "42")
    with journal(live) as log:
        assert log.last()["shares"] == {"ETHA": 33}
        assert [r[0] for r in log.db.execute("select kind from events order by rowid")] == [
            "intent", "submitted", "terminal", "complete"]


def test_placement_timeout_persists_block_until_flat_recovery(cfg, monkeypatch):
    live = replace(Settings.load(LIVE), root=cfg.root)
    client, _ = schwab_fixtures()
    client.place_order.side_effect = requests.Timeout()
    broker = Schwab(client, live.account, lambda: AT)
    with journal(live) as log, pytest.raises(requests.Timeout):
        run_day(live, DAY, {}, Market(), broker, log, clock=lambda: AT)
    with journal(live) as log, pytest.raises(Halt, match="Unresolved"):
        log.last()
    client.place_order.assert_called_once()
    monkeypatch.setattr(cli.Settings, "load", lambda env: live)
    monkeypatch.setattr(cli, "schwab_client", lambda *args, **kwargs: client)
    monkeypatch.setattr(cli, "now", lambda: AT)
    with pytest.raises(Halt, match="still holds"):
        cli.dispatch(argparse.Namespace(mode="recover", confirm_flat=True), LIVE)
    client.account_details.side_effect = [response(balances())]
    cli.dispatch(argparse.Namespace(mode="recover", confirm_flat=True), LIVE)
    with journal(live) as log:
        assert log.last()["paused"] == DAY.isoformat()
        run_day(live, DAY, log.last(), Market(), broker, log, clock=lambda: AT)
    client.place_order.assert_called_once()


@pytest.mark.parametrize("problem", ["working", "child", "bad status", "truncated"])
def test_open_orders_or_incomplete_response_prevent_trading(cfg, problem):
    client, _ = schwab_fixtures()
    working = {"status": "WORKING", "orderId": 1}
    data = {"working": [working],
            "child": [{"status": "FILLED", "childOrderStrategies": [working]}],
            "bad status": [{"status": "NEW_STATUS"}],
            "truncated": [{"status": "FILLED"}] * 3000}
    client.account_orders.return_value = response(data[problem])
    with journal(cfg) as log, pytest.raises(Halt):
        run_day(cfg, DAY, {}, Market(), Schwab(client, "acct", lambda: AT), log, clock=lambda: AT)
    client.place_order.assert_not_called()


@pytest.mark.parametrize("problem", ["rejected", "partial", "wrong id", "quantity", "http", "no id"])
def test_ambiguous_or_rejected_orders_block_replay(cfg, problem):
    client, detail = schwab_fixtures()
    if problem == "rejected":
        detail["status"] = "REJECTED"
    elif problem == "partial":
        detail.update(status="CANCELED", filledQuantity=2)
    elif problem == "wrong id":
        detail["orderId"] = 999
    elif problem == "quantity":
        detail["filledQuantity"] = 1
    elif problem == "http":
        client.place_order.return_value = response(code=400)
    else:
        client.place_order.return_value = response(code=201)
    with journal(cfg) as log, pytest.raises(Halt):
        run_day(cfg, DAY, {}, Market(), Schwab(client, "acct", lambda: AT), log, clock=lambda: AT)
    client.place_order.assert_called_once()
    with journal(cfg) as log, pytest.raises(Halt, match="Unresolved"):
        log.last()


def test_immediate_fill_missing_location_requires_unique_new_order(cfg):
    client, detail = schwab_fixtures()
    client.place_order.return_value = response(code=201)
    client.account_orders.side_effect = [response([]), response([detail]), response([detail])]
    with journal(cfg) as log:
        run_day(cfg, DAY, {}, Market(), Schwab(client, "acct", lambda: AT), log, clock=lambda: AT)
        assert log.last()["shares"] == {"ETHA": 33}
    client.place_order.assert_called_once()


def test_timeout_cancel_then_confirm_partial_fill_and_stop(cfg, monkeypatch):
    client, detail = schwab_fixtures()
    client.order_details.side_effect = [response({**detail, "status": "WORKING", "filledQuantity": 1}),
                                        response({**detail, "status": "CANCELED", "filledQuantity": 1})]
    client.cancel_order.return_value = response(code=200)
    broker = Schwab(client, "acct", lambda: AT, sleep=lambda _: None)
    with journal(cfg) as log, pytest.raises(Halt, match="Incomplete fill"):
        with monkeypatch.context() as patch:
            patch.setattr("rotation_live.broker.time.monotonic", Mock(side_effect=[0, 20]))
            broker.execute(Order("ETHA", "BUY", 33, D("30.00")), log, lambda: None)
    client.cancel_order.assert_called_once_with("acct", "42")
    assert client.order_details.call_count == 2


def test_position_lag_or_manual_interference_blocks_next_leg(cfg):
    broker = Mock()
    broker.snapshot.return_value = Account(D(1500), D(1500), {})
    with journal(cfg) as log, pytest.raises(Halt, match="reconcile"):
        run_day(cfg, DAY, {}, Market((90, 8)), broker, log, clock=lambda: AT, sleep=lambda _: None)
    assert broker.execute.call_count == 1


def test_schwabdev_real_client_signatures_without_oauth_or_network(cfg, monkeypatch):
    import schwabdev
    # Exercise SDK validation, argument names and URLs through the actual methods.
    monkeypatch.setattr("schwabdev.client.Tokens", Mock())
    client = schwabdev.Client("test", "test")
    fake, detail = schwab_fixtures()
    client._session.request = Mock(side_effect=[response([]), response(balances()),
                                                fake.place_order.return_value, response(detail)])
    broker = Schwab(client, LIVE["ACCOUNT_NUMBER"], lambda: AT)
    broker.snapshot()
    with journal(cfg) as log:
        broker.execute(Order("ETHA", "BUY", 33, D("30.00")), log, lambda: None)
    calls = client._session.request.call_args_list
    assert [c.args[0] for c in calls] == ["GET", "GET", "POST", "GET"]
    assert calls[-1].args[1].endswith("/orders/42")


def test_recovery_only_accepts_verified_previous_positions(cfg, monkeypatch):
    live = replace(Settings.load(LIVE), root=cfg.root)
    client, _ = schwab_fixtures()
    with journal(live) as log:
        log.record("complete", day="2026-12-21", shares={"ETHA": 33}, regime="bull",
                   weights={"ETHA": "1.0"}, cash="510.00")
        log.record("terminal", status="REJECTED")
    monkeypatch.setattr(cli.Settings, "load", lambda env: live)
    monkeypatch.setattr(cli, "schwab_client", lambda *args, **kwargs: client)
    monkeypatch.setattr(cli, "now", lambda: AT)
    args = argparse.Namespace(mode="recover", confirm_flat=False, confirm_previous=True)
    with pytest.raises(Halt, match="differ"):
        cli.dispatch(args, LIVE)
    cli.dispatch(args, LIVE)
    with journal(live) as log:
        assert log.last()["shares"] == {"ETHA": 33}
        assert log.last()["paused"] == DAY.isoformat()
    client.place_order.assert_not_called()


def test_no_duplicate_or_replay_if_stop_appears_during_execution(cfg):
    broker = Paper(D(1500), {})
    original = broker.execute

    def first(order, log, guard):
        original(order, log, guard)
        (cfg.root / "STOP").touch()

    broker.execute = Mock(side_effect=first)
    with journal(cfg) as log, pytest.raises(Halt, match="STOP"):
        run_day(cfg, DAY, {}, Market((90, 8)), broker, log, clock=lambda: AT)
    assert broker.execute.call_count == 1
    with journal(cfg) as log:
        assert not log.last()  # partial paper run is atomic


def test_verified_broker_cash_limits_second_leg(cfg):
    broker = Mock()
    broker.snapshot.side_effect = [
        Account(D(1500), D(1500), {}),
        Account(D(510), D(510), {"SETH": 10}),
    ]
    with journal(cfg) as log, pytest.raises(Halt, match="allocation"):
        run_day(cfg, DAY, {}, Market((90, 8)), broker, log, clock=lambda: AT)
    assert broker.execute.call_count == 1


def test_paper_broker_does_not_use_schwab_keys_when_present(cfg):
    assert Settings.load({**LIVE, "TRADING_MODE": "paper"}).account == ""


def test_do_not_trade_if_ask_is_unaffordable(cfg):
    broker = Mock()
    broker.snapshot.return_value = Account(D(529), D(529), {})
    with journal(cfg) as log, pytest.raises(Halt, match="capital"):
        run_day(cfg, DAY, {}, Market(), broker, log, clock=lambda: AT)
    broker.execute.assert_not_called()


def test_missing_positions_in_nonempty_account_fails_closed():
    data = balances()
    del data["securitiesAccount"]["positions"]
    data["securitiesAccount"]["currentBalances"]["longMarketValue"] = 1000
    with pytest.raises(Halt, match="omitted positions"):
        parse_account(data)


def test_authorize_and_check_are_read_only_even_in_production(cfg, monkeypatch):
    live = replace(Settings.load(LIVE), root=cfg.root)
    client, _ = schwab_fixtures()
    client.account_details.side_effect = [response(balances()), response(balances())]
    monkeypatch.setattr(cli.Settings, "load", lambda env: live)
    factory = Mock(return_value=client)
    monkeypatch.setattr(cli, "schwab_client", factory)
    monkeypatch.setattr(cli, "Massive", lambda settings: Market())
    monkeypatch.setattr(cli, "now", lambda: AT)
    monkeypatch.setattr(cli, "check", lambda *args: check(*args, clock=lambda: AT))
    run(["rotation", "authorize"])
    run(["rotation", "check"])
    assert [call.kwargs["interactive"] for call in factory.call_args_list] == [True, False]
    assert client.close.call_count == 2
    client.place_order.assert_not_called()
    client.cancel_order.assert_not_called()


def test_schwab_auth_not_requested_in_scheduled_run(cfg, monkeypatch):
    from rotation_live.broker import schwab_client
    factory = Mock()
    factory.return_value.tokens.access_token = None
    monkeypatch.setattr("schwabdev.Client", factory)
    with pytest.raises(Halt, match="authorization"):
        schwab_client(LIVE, cfg.root)
    assert factory.call_args.kwargs["open_browser_for_auth"] is False
    assert factory.call_args.kwargs["call_on_auth"]("example") is None


@pytest.fixture
def live_check(cfg, monkeypatch):
    settings = replace(Settings.load(LIVE), root=cfg.root)
    client, _ = schwab_fixtures()
    client.account_details.side_effect = None
    client.account_details.return_value = response(balances())
    monkeypatch.setattr(cli.Settings, "load", lambda env: settings)
    monkeypatch.setattr(cli, "schwab_client", lambda *args, **kwargs: client)
    monkeypatch.setattr(cli, "Massive", lambda settings: Market())
    monkeypatch.setattr(cli, "check", lambda *args: check(*args, clock=lambda: AT))
    monkeypatch.setattr("rotation_live.engine.time.sleep", lambda _: None)
    yield client
    client.place_order.assert_not_called()
    client.cancel_order.assert_not_called()
    with journal(settings) as log:
        assert log.last() == {}


def test_check_retries_transient_read_once_and_rechecks_orders(live_check, capsys):
    live_check.account_details.side_effect = [
        requests.ConnectionError("private-url"), response(balances())]
    run(["rotation", "check"])
    assert live_check.account_orders.call_count == live_check.account_details.call_count == 2
    output = capsys.readouterr()
    assert "Schwab balances and positions" in output.err and "Retrying" in output.err
    assert "private-url" not in output.err
    assert "Read-only check" in output.out


@pytest.mark.parametrize("error, reason, attempts", [
    (requests.ConnectionError, "connection error", 2),
    (requests.ReadTimeout, "timed out", 2),
    (requests.exceptions.SSLError, "TLS", 1),
    (requests.exceptions.ProxyError, "proxy", 1),
])
def test_check_reports_sanitized_schwab_failure(live_check, capsys, error, reason, attempts):
    live_check.account_orders.side_effect = error("private-url-with-account-id")
    with pytest.raises(SystemExit) as exc:
        run(["rotation", "check"])
    assert exc.value.code == 1
    assert live_check.account_orders.call_count == attempts
    live_check.account_details.assert_not_called()
    message = capsys.readouterr().err
    assert "Schwab order history" in message and reason in message
    assert "did not place or cancel" in message
    assert "outstanding" not in message and "private-url" not in message


def test_check_reports_nested_dns_failure_without_request_url(live_check, capsys):
    import socket
    from urllib3.exceptions import MaxRetryError, NameResolutionError

    reason = NameResolutionError("private-host", None, socket.gaierror())
    live_check.account_orders.side_effect = requests.ConnectionError(
        MaxRetryError(None, "private-url", reason))
    with pytest.raises(SystemExit):
        run(["rotation", "check"])
    message = capsys.readouterr().err
    assert "DNS" in message and "private" not in message
    live_check.account_orders.assert_called_once()


def test_check_auth_failure_does_not_retry_or_warn_about_orders(live_check, capsys):
    live_check.account_orders.return_value = response(code=401)
    with pytest.raises(SystemExit):
        run(["rotation", "check"])
    live_check.account_orders.assert_called_once()
    message = capsys.readouterr().err
    assert "Schwab order history returned HTTP 401" in message
    assert "outstanding" not in message


def test_check_distinguishes_session_failure_from_account_reads(live_check, monkeypatch, capsys):
    monkeypatch.setattr(cli, "schwab_client", Mock(side_effect=ConnectionError("private-token")))
    with pytest.raises(SystemExit):
        run(["rotation", "check"])
    live_check.account_orders.assert_not_called()
    message = capsys.readouterr().err
    assert "Schwab session setup" in message and "private-token" not in message


def test_check_distinguishes_massive_and_does_not_repeat_broker_reads(
        cfg, live_check, monkeypatch, capsys):
    http = Mock()
    http.get.side_effect = requests.ConnectionError("private-api-key")
    monkeypatch.setattr(cli, "Massive", lambda settings: Massive(cfg, http))
    with pytest.raises(SystemExit):
        run(["rotation", "check"])
    live_check.account_orders.assert_called_once()
    http.get.assert_called_once()
    message = capsys.readouterr().err
    assert "Massive X:BTCUSD minute bars" in message
    assert "private-api-key" not in message and "outstanding" not in message


def test_failure_during_armed_run_still_warns_and_does_not_retry(monkeypatch, capsys):
    fake = Mock(side_effect=requests.ConnectionError("secret"))
    monkeypatch.setattr(cli, "dispatch", fake)
    with pytest.raises(SystemExit):
        run(["rotation", "run", "--execute-live"])
    fake.assert_called_once()
    message = capsys.readouterr().err
    assert "outstanding Schwab orders" in message and "secret" not in message


@pytest.mark.parametrize("constraint", [
    "cash balance after CASH_TO_SAVE", "cashAvailableForTrading",
    "availableFundsNonMarginableTrade", "dayTradingBuyingPower", "MAX_TRADE_AMOUNT",
])
def test_check_identifies_binding_limit_without_orders(
        cfg, live_check, monkeypatch, capsys, constraint):
    settings = replace(Settings.load(LIVE), root=cfg.root)
    data = balances()
    account = data["securitiesAccount"]
    values = account["currentBalances"]
    if constraint == "MAX_TRADE_AMOUNT":
        settings = replace(settings, cap=D("99.99"))
    elif constraint == "cash balance after CASH_TO_SAVE":
        values["cashBalance"] = settings.reserve
    elif constraint == "cashAvailableForTrading":
        values[constraint] = 0
    else:
        account["type"] = "MARGIN"
        values.update(availableFundsNonMarginableTrade=900, dayTradingBuyingPower=750)
        values[constraint] = 0
    live_check.account_details.return_value = response(data)
    monkeypatch.setattr(cli.Settings, "load", lambda env: settings)
    monkeypatch.setattr(cli, "Massive", lambda settings: Market((100, 10)))
    with pytest.raises(SystemExit) as exc:
        run(["rotation", "check"])
    assert exc.value.code == 1
    output = capsys.readouterr()
    assert f"limited by {constraint}" in output.out
    assert "target shares 0" in output.out
    assert "Insufficient capital for SGOV" in output.err
    assert "$100.00" in output.err
    assert "outstanding" not in output.err


def test_zero_spendable_live_stops_before_intent_and_does_not_warn_about_orders(
        cfg, live_check, monkeypatch, capsys):
    live_check.account_details.return_value = response(balances(cash=500))
    monkeypatch.setattr(cli, "now", lambda: AT)
    monkeypatch.setattr(cli, "Massive", lambda settings: Market((100, 10)))
    monkeypatch.setattr(cli, "run_day", lambda *args: run_day(*args, clock=lambda: AT))
    with pytest.raises(SystemExit) as exc:
        run(["rotation", "run", "--execute-live"])
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "CASH_TO_SAVE" in err and "This run submitted no orders." in err
    assert "outstanding" not in err


def test_preview_whole_share_boundary_and_weighted_minimum(cfg, capsys):
    from rotation_live.engine import size_rotation
    quotes = {"SGOV": Quote(D("100.32"), D("100.32"), AT),
              "SETH": Quote(D("20"), D("20.01"), AT)}
    weights = {"SGOV": D(".75"), "SETH": D(".25")}
    with pytest.raises(Halt, match="133.76"):
        size_rotation(cfg, Account(D("633.75"), D(1000), {}), weights, quotes)
    budget, desired = size_rotation(cfg, Account(D("633.76"), D(1000), {}),
                                    weights, quotes, preview=True)
    assert budget == D("133.76") and desired == {"SGOV": 1, "SETH": 1}
    assert "minimum for these weights $133.76" in capsys.readouterr().out


def test_check_hold_with_no_free_cash_is_not_a_new_order(cfg, capsys):
    book = Paper(D(0), {"SGOV": 10})
    state = {"shares": {"SGOV": 10}, "weights": {"SGOV": "1.0"}}
    check(cfg, state, Market((100, 10)), book, clock=lambda: AT)
    assert "Unchanged allocation" in capsys.readouterr().out


def test_preflight_rejects_rotation_before_selling_existing_position(cfg):
    broker = Mock()
    broker.snapshot.return_value = Account(D(500), D(0), {"ETHA": 1})
    state = {"shares": {"ETHA": 1}, "weights": {"ETHA": "1.0"}}
    with journal(cfg) as log:
        with pytest.raises(Halt, match="Insufficient capital for SGOV"):
            run_day(cfg, DAY, state, Market((100, 10)), broker, log, clock=lambda: AT)
        assert not log.last()
    broker.execute.assert_not_called()


def margin_data(**changes):
    data = balances(cash=15000)
    account = data["securitiesAccount"]
    account["type"] = "MARGIN"
    account["currentBalances"] = {
        "cashBalance": 15000, "availableFundsNonMarginableTrade": 12000,
        "dayTradingBuyingPower": 0, "marginBalance": 0, "regTCall": 0,
        "maintenanceCall": 0, **changes,
    }
    return data


def test_cash_funding_requires_explicit_selection():
    assert Settings.load(LIVE).funding == "standard"
    assert Settings.load({**LIVE, "ROTATION_FUNDING": "cash"}).funding == "cash"
    for value in ("", "true", "margin", "CASH"):
        with pytest.raises(Halt, match="ROTATION_FUNDING"):
            Settings.load({**LIVE, "ROTATION_FUNDING": value})
    assert parse_account(margin_data()).spendable(5000) == 0
    assert parse_account(margin_data(dayTradingBuyingPower=400)).spendable(5000) == 400


@pytest.mark.parametrize("changes,expected", [
    ({}, 10000),
    ({"cashBalance": 5100}, 100),
    ({"cashBalance": 4900, "dayTradingBuyingPower": 80000}, 0),
    ({"availableFundsNonMarginableTrade": 501}, 501),
    ({"availableFundsNonMarginableTrade": 0}, 0),
    ({"cashAvailableForTrading": 121}, 121),
    ({"cashAvailableForTrading": 0}, 0),
])
def test_opt_in_cash_sizing_keeps_cash_and_broker_bounds(changes, expected):
    account = parse_account(margin_data(**changes), funding="cash")
    assert account.spendable(5000) == expected
    assert account.intraday_reference == changes.get("dayTradingBuyingPower", 0)


@pytest.mark.parametrize("changes", [
    {"dayTradingBuyingPower": -1}, {"dayTradingBuyingPower": "nan"},
    {"availableFundsNonMarginableTrade": None}, {"cashAvailableForTrading": None},
    {"marginBalance": -10}, {"marginBalance": 10}, {"isInCall": True},
    {"dayTradingBuyingPowerCall": 5}, {"maintenanceCall": 1}, {"regTCall": 10},
])
def test_cash_sizing_blocks_margin_issues_and_invalid_balances(changes):
    with pytest.raises(Halt):
        parse_account(margin_data(**changes), funding="cash")


def test_cash_sizing_respects_restrictions_and_cash_accounts():
    for flag in ("isClosingOnlyRestricted", "pfcbFlag"):
        data = margin_data()
        data["securitiesAccount"][flag] = True
        with pytest.raises(Halt, match="restricted"):
            parse_account(data, funding="cash")
    data = margin_data()
    data["securitiesAccount"]["projectedBalances"] = {"isInCall": True}
    with pytest.raises(Halt, match="margin call"):
        parse_account(data, funding="cash")
    assert parse_account(balances(), funding="cash") == parse_account(balances())


def test_sgov_cash_preview_and_execution_agree_with_zero_intraday_power(
        tmp_path, monkeypatch, capsys):
    from pathlib import Path

    env = {**LIVE, "MAX_TRADE_AMOUNT": "10000", "CASH_TO_SAVE": "5000"}
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(cli, "dotenv_values", lambda path: env)
    for key in (*env, "ROTATION_FUNDING"):
        monkeypatch.delenv(key, raising=False)
    client, _ = schwab_fixtures()
    client.account_details.side_effect = None
    client.account_details.return_value = response(margin_data())
    market = Market((100, 10))
    quote = market.quote
    market.quote = lambda s: Quote(D("100.32"), D("100.32"), AT) if s == "SGOV" else quote(s)
    monkeypatch.setattr(cli, "Massive", lambda settings: market)
    monkeypatch.setattr(cli, "now", lambda: AT)
    monkeypatch.setattr(cli, "schwab_client", lambda *args, **kwargs: client)
    monkeypatch.setattr(cli, "check", lambda *args: check(*args, clock=lambda: AT))
    monkeypatch.setattr(cli, "run_day", lambda *args: run_day(*args, clock=lambda: AT))

    with pytest.raises(SystemExit):
        run(["rotation", "check"])
    assert "limited by dayTradingBuyingPower" in capsys.readouterr().out

    monkeypatch.setenv("ROTATION_FUNDING", "cash")
    run(["rotation", "check"])
    preview = capsys.readouterr().out
    assert "ROTATION_FUNDING=cash" in preview
    assert "dayTradingBuyingPower $0.00 (informational" in preview
    assert "SGOV 100.00% | allocation $10000.00 | buy limit $100.32 | target shares 99" in preview
    client.place_order.assert_not_called()
    client.cancel_order.assert_not_called()
    with pytest.raises(SystemExit):
        run(["rotation", "run"])
    client.place_order.assert_not_called()

    order = Order("SGOV", "BUY", 99, D("100.32"))
    filled = margin_data(cashBalance=5068.32, availableFundsNonMarginableTrade=68.32)
    filled["securitiesAccount"]["positions"] = [
        {"instrument": {"symbol": "SGOV"}, "longQuantity": 99, "shortQuantity": 0}]
    client.account_details.side_effect = [response(margin_data()), response(filled)]
    client.order_details.return_value = response({
        **order.payload(), "orderId": 42, "status": "FILLED", "filledQuantity": 99})
    run(["rotation", "run", "--execute-live"])
    client.place_order.assert_called_once_with(env["ACCOUNT_NUMBER"], order.payload())
    assert order.price * order.quantity == D("9931.68")
