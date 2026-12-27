"""The simulated household runner: the same devices and gate run with and without the optimiser."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from functools import cache
from pathlib import Path

import pytest

from wattmagent.appliances.household import Household, load_household
from wattmagent.control.gate import KillSwitch
from wattmagent.control.simulation import (
    CarVisit,
    FakeDay,
    RunResult,
    compare,
    fake_users,
    format_comparison,
    simulate,
    without_junk,
)
from wattmagent.data.prices import PricePoint, synthetic_prices
from wattmagent.graph.request import parse_with_rules

HOUSE = Path(__file__).parents[2] / "config" / "households" / "example_battery.toml"
FIRST = date(2026, 3, 9)


@cache
def household() -> Household:
    return load_household(HOUSE)


def prices_for(first: date, days: int, seed: int = 1) -> list[PricePoint]:
    start = datetime(first.year, first.month, first.day, tzinfo=UTC) - timedelta(days=1)
    return synthetic_prices(start, days + 4, seed)


# ---- the fake users -------------------------------------------------------------------------


def test_fake_users_are_the_same_for_the_same_seed() -> None:
    assert fake_users(FIRST, 6, 7) == fake_users(FIRST, 6, 7)
    assert fake_users(FIRST, 6, 7) != fake_users(FIRST, 6, 8)


def test_the_last_day_has_no_car_so_every_visit_can_finish() -> None:
    for seed in range(20):
        assert fake_users(FIRST, 4, seed)[-1].car is None


def test_a_car_request_parses_back_to_the_numbers_it_was_made_from() -> None:
    seen = 0
    for seed in range(30):
        for d in fake_users(FIRST, 5, seed):
            if d.car is None:
                continue
            seen += 1
            p = parse_with_rules(d.car.request_text())
            assert p.target_percent == pytest.approx(d.car.target_soc * 100)
            assert p.current_percent == pytest.approx(d.car.arrival_soc * 100)
            assert not p.ambiguous_percent
    assert seen > 20


def test_days_must_be_positive_and_consecutive() -> None:
    days = fake_users(FIRST, 3, 1)
    assert [d.day for d in days] == [FIRST + timedelta(days=i) for i in range(3)]
    with pytest.raises(ValueError):
        simulate(household(), prices_for(FIRST, 1), [], mode="optimised")
    with pytest.raises(ValueError):
        simulate(household(), prices_for(FIRST, 1), days, mode="nonsense")


# ---- the comparison -------------------------------------------------------------------------


@cache
def three_days() -> tuple[list[FakeDay], list[PricePoint]]:
    return fake_users(FIRST, 3, 1), prices_for(FIRST, 3)


@cache
def result_pair() -> tuple[RunResult, RunResult]:
    days, prices = three_days()
    c = compare(household(), prices, days)
    return c.optimised, c.baseline


def test_the_optimised_run_costs_less_and_serves_no_worse() -> None:
    o, b = result_pair()
    assert o.total_eur < b.total_eur
    assert o.car_target_missed <= b.car_target_missed
    assert o.tank_cold_hours <= b.tank_cold_hours
    assert o.unfinished_cycles <= b.unfinished_cycles
    assert o.car_visits == b.car_visits > 0


def test_every_tick_ran_and_the_gate_never_stopped_the_plan() -> None:
    o, _ = result_pair()
    assert set(o.ticks) == {"ok"} and sum(o.ticks.values()) >= 72
    assert o.fallback_plans == 0
    assert o.refused_commands == 0 and o.blocked_commands == 0  # the gate made room, not refused


def test_the_same_inputs_give_the_same_result() -> None:
    days, prices = three_days()
    again = simulate(household(), prices, days, mode="optimised")
    o, _ = result_pair()
    assert again.total_eur == pytest.approx(o.total_eur)
    assert again.kwh == o.kwh


def test_nonsense_requests_change_nothing() -> None:
    days, prices = three_days()
    assert any(d.junk for d in days)
    o, _ = result_pair()
    clean = simulate(household(), prices, without_junk(days), mode="optimised")
    assert o.junk_requests > 0 and o.junk_accepted == 0
    assert clean.total_eur == pytest.approx(o.total_eur)
    assert clean.kwh == o.kwh


def test_a_tripped_kill_switch_draws_nothing_and_costs_nothing() -> None:
    days, prices = three_days()
    kill = KillSwitch()
    kill.trip("test")
    r = simulate(household(), prices, days, mode="optimised", kill_switch=kill)
    assert set(r.ticks) == {"killed"}
    assert r.ev_eur == 0.0
    assert r.car_target_missed == r.car_visits  # nothing was charged, and that is reported


def test_both_modes_run_across_the_spring_clock_change() -> None:
    first = date(2026, 3, 28)  # Europe/Berlin changes to summer time on 29 March
    days = fake_users(first, 3, 3)
    c = compare(household(), prices_for(first, 3, seed=3), days)
    assert sum(c.optimised.ticks.values()) == sum(c.baseline.ticks.values()) == 71


def test_the_report_says_simulated_and_shows_the_service_numbers() -> None:
    days, prices = three_days()
    o, b = result_pair()
    from wattmagent.control.simulation import Comparison

    text = format_comparison(Comparison(o, b), price_source="synthetic", days=3, seed=1)
    assert text.startswith("SIMULATED RESULT")
    assert "car target missed at departure" in text and "saving:" in text
    _ = days, prices


def test_a_car_visit_text_is_plain_english() -> None:
    v = CarVisit(FIRST, 18, 0.3, 7, 0.8)
    assert v.request_text() == "charge the car to 80% by 7am, it is at 30%"


def test_the_command_line_writes_a_simulated_report(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import json
    import sys

    from wattmagent.control.__main__ import main

    out = tmp_path / "r.json"
    argv = ["x", "--household", str(HOUSE), "--days", "3", "--seed", "1", "--json", str(out)]
    monkeypatch.setattr(sys, "argv", argv)
    main()
    text = capsys.readouterr().out
    assert text.startswith("SIMULATED RESULT") and "SYNTHETIC" in text
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["simulated"] is True and data["saving_eur"] > 0
    assert data["optimised"]["car_target_missed"] == 0
