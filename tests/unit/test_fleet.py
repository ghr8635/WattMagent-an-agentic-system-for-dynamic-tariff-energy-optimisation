"""Simulated devices: same physics as the planner, clamped commands, honest results."""

from __future__ import annotations

import math
from pathlib import Path

import pytest

from wattmagent.appliances.household import load_household
from wattmagent.appliances.models import BatterySpec, CycleSpec, TankSpec, battery_step, tank_step
from wattmagent.devices.control import Command, DeviceError, StepContext
from wattmagent.devices.ev import EVSession, EVSpec
from wattmagent.devices.fleet import Fleet, fleet_from_household
from wattmagent.devices.simulated import (
    SimulatedBattery,
    SimulatedCycle,
    SimulatedEV,
    SimulatedTank,
)

ROOT = Path(__file__).resolve().parents[2]
CTX = StepContext()
WASHER = CycleSpec("washer", (0.9, 0.5))
TANK = TankSpec("t", volume_l=200, power_kw=2.0, t_min_c=40, t_max_c=60, t_initial_c=50)
BAT = BatterySpec(
    "b",
    capacity_kwh=10,
    max_charge_kw=5,
    max_discharge_kw=4,
    min_soc=0.1,
    initial_soc=0.5,
    charge_efficiency=0.9,
    discharge_efficiency=0.9,
)


# ---- commands -------------------------------------------------------------------------------


@pytest.mark.parametrize("bad", ["", "Washer", "a b", "x" * 65, "../etc", "-x"])
def test_device_ids_are_restricted(bad: str) -> None:
    with pytest.raises(DeviceError):
        Command.start(bad)


@pytest.mark.parametrize("kw", [math.nan, math.inf, -math.inf, True])
def test_a_command_needs_a_finite_number(kw: float) -> None:
    with pytest.raises(DeviceError):
        Command.power("ev", kw)


def test_step_context_rejects_a_negative_draw() -> None:
    with pytest.raises(DeviceError):
        StepContext(tank_draw_kwh=-0.1)


# ---- cycle appliance ------------------------------------------------------------------------


def test_a_cycle_runs_its_profile_once_and_stops() -> None:
    d = SimulatedCycle("washer", WASHER)
    assert d.step(CTX) == 0.0  # idle draws nothing
    assert d.apply(Command.start("washer")).accepted
    assert [d.step(CTX) for _ in range(4)] == [0.9, 0.5, 0.0, 0.0]
    assert d.state == "done"


def test_a_cycle_cannot_be_started_twice_or_paused_or_driven_by_power() -> None:
    d = SimulatedCycle("washer", WASHER)
    assert d.apply(Command.start("washer")).accepted
    again = d.apply(Command.start("washer"))
    assert not again.accepted and "running" in again.reason
    pause = d.apply(Command.power("washer", 0.0))
    assert not pause.accepted and "paused" in pause.reason
    d2 = SimulatedCycle("washer", WASHER)
    assert not d2.apply(Command.power("washer", 1.0)).accepted
    assert d2.apply(Command.power("washer", 0.0)).accepted  # off while idle is a no-op
    assert d2.step(CTX) == 0.0


def test_a_finished_cycle_needs_a_new_day_before_it_can_run_again() -> None:
    d = SimulatedCycle("washer", WASHER)
    d.apply(Command.start("washer"))
    d.step(CTX), d.step(CTX)
    assert not d.apply(Command.start("washer")).accepted
    d.new_day()
    assert d.apply(Command.start("washer")).accepted
    assert d.snapshot()["hours_left"] == 2


def test_rearm_does_not_interrupt_a_running_programme() -> None:
    d = SimulatedCycle("washer", WASHER)
    d.apply(Command.start("washer"))
    d.step(CTX)
    d.new_day()
    assert d.state == "running" and d.step(CTX) == 0.5


# ---- tank -----------------------------------------------------------------------------------


def test_tank_follows_the_planners_temperature_model() -> None:
    big = TankSpec("big", volume_l=500, power_kw=2.0, t_min_c=40, t_max_c=70, t_initial_c=45)
    d = SimulatedTank("tank", big)
    temp = big.t_initial_c
    d.apply(Command.power("tank", 1.0))
    for draw in (0.0, 0.2, 0.4):
        kwh = d.step(StepContext(draw))
        temp = tank_step(big, temp, kwh, draw)
        assert d.temp_c == pytest.approx(temp, abs=1e-9)
        assert not d.thermostat_cut
        assert kwh == 2.0  # a fixed element runs at full power, not at the requested 1.0


def test_tank_thermostat_stops_the_element_at_the_ceiling_and_charges_only_what_it_used() -> None:
    d = SimulatedTank("tank", TANK)
    d.apply(Command.power("tank", 2.0))
    used = 0.0
    for _ in range(30):
        used += d.step(CTX)
        assert d.temp_c <= TANK.t_max_c + 1e-9
    assert d.temp_c == pytest.approx(TANK.t_max_c, abs=1e-6)
    assert d.thermostat_cut
    # the energy drawn is exactly what the heat balance needs (loss included), no more
    coasting = tank_step(TANK, TANK.t_max_c, 0.0, 0.0)
    need = (TANK.t_max_c - coasting) * TANK.heat_capacity_kwh_per_k
    assert d.step(CTX) == pytest.approx(need, rel=1e-6)


def test_tank_refuses_negative_power_and_start() -> None:
    d = SimulatedTank("tank", TANK)
    assert not d.apply(Command.power("tank", -1.0)).accepted
    assert not d.apply(Command.start("tank")).accepted


def test_tank_off_loses_heat() -> None:
    d = SimulatedTank("tank", TANK)
    assert d.step(CTX) == 0.0
    assert d.temp_c < TANK.t_initial_c


# ---- battery --------------------------------------------------------------------------------


def test_battery_matches_the_planners_energy_balance() -> None:
    d = SimulatedBattery("battery", BAT)
    soc = BAT.soc_initial_kwh
    for kw in (3.0, 1.5, -2.0, -4.0, 0.0):
        d.apply(Command.power("battery", kw))
        ac = d.step(CTX)
        soc = battery_step(BAT, soc, max(kw, 0.0), max(-kw, 0.0))
        assert d.stored_kwh == pytest.approx(soc, abs=1e-9)
        assert (ac > 0) == (kw > 0)


def test_battery_charging_draws_more_from_the_grid_than_it_stores() -> None:
    d = SimulatedBattery("battery", BAT)
    start = d.stored_kwh
    d.apply(Command.power("battery", 2.0))
    drawn = d.step(CTX)
    assert drawn == pytest.approx(2.0)
    assert d.stored_kwh - start == pytest.approx(2.0 * BAT.charge_efficiency)


def test_battery_clamps_power_and_reports_what_it_applied() -> None:
    d = SimulatedBattery("battery", BAT)
    assert d.apply(Command.power("battery", 99.0)).applied_kw == 5.0
    assert d.apply(Command.power("battery", -99.0)).applied_kw == -4.0


def test_battery_never_goes_past_full_or_below_its_reserve() -> None:
    d = SimulatedBattery("battery", BAT)
    d.apply(Command.power("battery", 5.0))
    for _ in range(10):
        d.step(CTX)
        assert d.stored_kwh <= BAT.capacity_kwh + 1e-9
    assert d.soc == pytest.approx(1.0)
    d.apply(Command.power("battery", -4.0))
    for _ in range(10):
        d.step(CTX)
        assert d.stored_kwh >= BAT.min_soc * BAT.capacity_kwh - 1e-9
    assert d.soc == pytest.approx(BAT.min_soc)


def test_battery_round_trip_loses_energy() -> None:
    d = SimulatedBattery("battery", BAT)
    start = d.stored_kwh
    d.apply(Command.power("battery", 2.0))
    drawn = d.step(CTX)
    gained = d.stored_kwh - start
    d.apply(Command.power("battery", -gained * BAT.discharge_efficiency))
    back = -d.step(CTX)  # take back exactly what was stored
    assert d.stored_kwh == pytest.approx(start)
    assert 0 < back < drawn


# ---- EV -------------------------------------------------------------------------------------


def test_ev_matches_the_charging_model() -> None:
    spec = EVSpec()
    d = SimulatedEV("ev", spec)
    ref = EVSession(spec)
    d.apply(Command.power("ev", 7.0))
    for _ in range(5):
        assert d.step(CTX) == pytest.approx(ref.charge(7.0))
    assert d.snapshot()["soc"] == pytest.approx(ref.soc)


def test_ev_cannot_charge_unplugged_and_stops_when_unplugged() -> None:
    d = SimulatedEV("ev", EVSpec(), plugged=False)
    res = d.apply(Command.power("ev", 7.0))
    assert not res.accepted and "plugged" in res.reason
    assert d.step(CTX) == 0.0
    d.plug_in(0.4)
    assert d.apply(Command.power("ev", 7.0)).accepted
    d.unplug()
    assert d.step(CTX) == 0.0 and d.snapshot()["power_kw"] == 0.0


def test_ev_clamps_to_charger_and_refuses_feed_in() -> None:
    d = SimulatedEV("ev", EVSpec(max_charge_kw=11.0))
    assert d.apply(Command.power("ev", 50.0)).applied_kw == 11.0
    assert not d.apply(Command.power("ev", -1.0)).accepted


def test_ev_plug_in_validates_the_charge_level() -> None:
    with pytest.raises(ValueError):
        SimulatedEV("ev", EVSpec()).plug_in(1.5)


# ---- fleet ----------------------------------------------------------------------------------


def test_fleet_refuses_duplicate_ids() -> None:
    with pytest.raises(DeviceError):
        Fleet([SimulatedCycle("a", WASHER), SimulatedCycle("a", WASHER)])


def test_fleet_answers_an_unknown_device_with_a_refusal() -> None:
    fleet = Fleet([SimulatedCycle("washer", WASHER)])
    [res] = fleet.apply([Command.power("ghost", 1.0)])
    assert not res.accepted and res.reason == "unknown device"
    with pytest.raises(DeviceError):
        fleet.get("ghost")


def test_fleet_step_sums_what_the_devices_drew() -> None:
    fleet = Fleet([SimulatedCycle("washer", WASHER), SimulatedBattery("battery", BAT)])
    fleet.apply([Command.start("washer"), Command.power("battery", 2.0)])
    report = fleet.step()
    assert report.kwh["washer"] == 0.9
    assert report.total_kwh == pytest.approx(sum(report.kwh.values()))
    assert report.kwh["battery"] > 0


def test_fleet_from_household_builds_what_the_file_lists() -> None:
    house = load_household(ROOT / "config" / "households" / "example_battery.toml")
    fleet = fleet_from_household(house, EVSpec())
    assert fleet.ids == [
        "washing_machine",
        "dishwasher",
        "tumble_dryer_heat_pump",
        "tank",
        "battery",
        "ev",
    ]
    snap = fleet.snapshot()
    assert snap["battery"]["soc"] == pytest.approx(house.battery.initial_soc)  # type: ignore[union-attr]
    assert snap["tank"]["comfort_ok"] is True
    assert fleet_from_household(house).ids == fleet.ids[:-1]  # no car unless one is given


def test_a_whole_simulated_day_keeps_every_device_inside_its_limits() -> None:
    house = load_household(ROOT / "config" / "households" / "example_battery.toml")
    fleet = fleet_from_household(house, EVSpec())
    fleet.apply(
        [
            Command.power("ev", 11.0),
            Command.power("battery", -9.0),
            Command.power("tank", 1.0),
            Command.start("washing_machine"),
        ]
    )
    for hour in range(24):
        fleet.step(StepContext(tank_draw_kwh=0.3))
        snap = fleet.snapshot()
        assert 0.0 <= snap["ev"]["soc"] <= 1.0
        assert 0.0 <= snap["battery"]["soc"] <= 1.0
        assert snap["tank"]["temp_c"] <= 80.0, hour
    assert fleet.snapshot()["washing_machine"]["state"] == "done"
