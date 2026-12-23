import csv
from datetime import date, timedelta
from pathlib import Path

import pytest

from rotation import Opening, Regime, Snapshot, allocation, backtest, signals
from rotation_cli import read_history, run


EXAMPLE = Path(__file__).parent / "examples" / "rotation.csv"


def history(*observations):
    pairs = [(100, 10)] * 50 + list(observations)
    return [Snapshot(date(2024, 1, 2) + timedelta(days=i), *p)
            for i, p in enumerate(pairs)]


def test_averages_exclude_today_and_ratio_uses_twenty_sessions_ago():
    rows = history((110, 12), (150, 30))
    rows[30] = Snapshot(rows[30].day, 100, 13)
    first, second = signals(rows)
    assert signals(rows[:-1]) == [first]
    assert first.btc_average == 100
    assert first.eth_average == pytest.approx(10.06)
    assert first.relative_change == pytest.approx((12 / 110) / (13 / 100) - 1)
    assert first.regime == Regime.NEUTRAL
    assert second.regime == Regime.BULL


def test_strength_is_entry_only_for_etha_but_checked_daily_for_seth():
    rows = history((110, 12), (120, 11), (99, 11), (90, 8), (90, 9.5), (90, 8))
    assert [s.regime for s in signals(rows)] == [
        Regime.BULL, Regime.BULL, Regime.NEUTRAL,
        Regime.BEAR, Regime.NEUTRAL, Regime.BEAR,
    ]


@pytest.mark.parametrize("prices, expected", [
    ((100, 10), Regime.NEUTRAL),  # An unchanged ratio is not weakness.
    ((100, 9), Regime.BEAR),
    ((110, 11), Regime.NEUTRAL),
    ((95, 11), Regime.NEUTRAL),
    ((110, 9), Regime.NEUTRAL),
])
def test_boundaries_and_mixed_signals(prices, expected):
    assert signals(history(prices))[0].regime == expected


def test_mixed_portfolio_drifts_and_reinvests_without_daily_rebalancing():
    decisions = signals(history((90, 8), (89, 7), (88, 6)))
    opens = {
        s.snapshot.day: Opening({"ETHA": 10, "SETH": price, "SGOV": 100}, {"SETH": div})
        for s, price, div in zip(decisions, (10, 19, 10), (5, 1, 0))
    }
    first, second, last = backtest(decisions, opens, cost_multiplier=0)
    assert first.positions == {"SETH": 2500, "SGOV": 7500}
    assert second.action == "hold"
    assert second.positions["SETH"] == pytest.approx(5000)
    assert last.action == "liquidate" and last.positions == {}
    assert last.equity == pytest.approx(7500 + 5000 * 10 / 19)
    assert last.drawdown == pytest.approx(last.equity / 12500 - 1)


def test_costs_and_final_open_which_must_not_buy_a_new_position():
    decisions = signals(history((110, 12), (90, 8), (110, 12)))
    opens = {s.snapshot.day: Opening({"ETHA": 10, "SETH": 10, "SGOV": 10}, {})
             for s in decisions}
    marks = backtest(decisions, opens)
    assert [m.action for m in marks] == ["open", "rotate", "liquidate"]
    assert marks[0].fees == pytest.approx(2.50)
    expected = 10000 * (1 - 0.00025) ** 2 * (
        0.25 * (1 - 0.00125) ** 2 + 0.75 * (1 - 0.0001) ** 2
    )
    assert marks[-1].equity == pytest.approx(expected)
    assert sum(m.fees for m in marks) == pytest.approx(10000 - expected)
    assert marks[-1].drawdown == pytest.approx(expected / 10000 - 1)


def test_zero_inverse_weight_holds_treasuries_on_bear_signal():
    decisions = signals(history((100, 10), (90, 8), (90, 8)))
    opens = {s.snapshot.day: Opening({"ETHA": 1, "SETH": 1, "SGOV": 100}, {})
             for s in decisions}
    marks = backtest(decisions, opens, inverse_weight=0)
    assert marks[1].action == "hold"
    assert marks[1].positions.keys() == {"SGOV"}
    assert marks[1].fees == 0


def test_rejects_insufficient_history_and_invalid_weights():
    with pytest.raises(ValueError, match="50 prior"):
        signals(history())
    with pytest.raises(ValueError, match="weight"):
        allocation(Regime.BEAR, 1.1)


@pytest.mark.parametrize("bad", [0, -1, float("nan"), float("inf")])
def test_rejects_invalid_prices(bad):
    with pytest.raises(ValueError, match="coin prices"):
        signals(history((bad, 1)))


@pytest.mark.parametrize("problem", ["gap", "duplicate", "weekend", "early close", "bad price"])
def test_input_validation_including_calendar(tmp_path, problem):
    lines = EXAMPLE.read_text().splitlines()
    if problem == "gap":
        del lines[10]
    elif problem == "duplicate":
        lines.insert(1, lines[1])
    elif problem == "weekend":
        lines.insert(1, "2025-08-31,100,10,,,,,")
    elif problem == "early close":
        # Day after Thanksgiving is not a full session.
        lines.extend(f"2025-11-{n},100,10,20,20,100,0,0" for n in [24, 25, 26, 28])
    else:
        lines[-1] = lines[-1].replace("22.8", "nan")
    path = tmp_path / "invalid.csv"
    path.write_text("\n".join(lines))
    with pytest.raises(ValueError):
        read_history(path, with_opens=True)


def test_cli_signal_needs_no_etf_quotes(tmp_path, capsys):
    path = tmp_path / "coins.csv"
    path.write_text("\n".join(",".join(r.split(",")[:3])
                              for r in EXAMPLE.read_text().splitlines()))
    run(["rotation", "signal", str(path)])
    assert "100.0% ETHA" in capsys.readouterr().out


def test_cli_backtest_exports_ledger_without_overwriting(tmp_path, capsys):
    path = tmp_path / "run.csv"
    args = ["rotation", "backtest", str(EXAMPLE), "--ledger", str(path)]
    run(args)
    assert "$9,166.62" in capsys.readouterr().out
    with path.open() as stream:
        rows = list(csv.DictReader(stream))
    assert len(rows) == 9
    assert rows[0]["date"] == "2025-11-11"
    assert rows[-1]["equity_usd"] == "9166.62"
    assert rows[-1]["action"] == "liquidate"
    with pytest.raises(SystemExit) as exc:
        run(args)
    assert exc.value.code == 2


def test_offline_entrypoint_does_not_load_live_clients(monkeypatch, capsys):
    import runpy
    import sys

    # Fail if app.py tries to start a live client, even before reading the CSV.
    for name in ["orchestrate", "api.equity_quote", "api.currency_quote", "pg_adapter"]:
        monkeypatch.setitem(sys.modules, name, None)
    monkeypatch.setattr(sys, "argv", ["app.py", "rotation", "signal", str(EXAMPLE)])
    runpy.run_path(str(EXAMPLE.parents[1] / "app.py"), run_name="__main__")
    assert "Simulation" in capsys.readouterr().out
