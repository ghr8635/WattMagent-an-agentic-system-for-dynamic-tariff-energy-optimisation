"""The control loop: schedules, failure behaviour, and two whole simulated runs."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from wattmagent.api.ui_views import build_day_view, local_day_slots
from wattmagent.appliances.household import build_day_inputs, load_household
from wattmagent.appliances.models import AppliancePlan, CycleSpec, PlanStatus, TankSpec
from wattmagent.control.controller import Controller
from wattmagent.control.gate import GateLimits, KillSwitch, SafetyGate
from wattmagent.control.schedule import Schedule, appliance_schedule
from wattmagent.control.sources import EVPlanSource, HouseholdPlanSource
from wattmagent.data.prices import synthetic_prices
from wattmagent.devices.control import Command, StepContext
from wattmagent.devices.ev import EVSpec
from wattmagent.devices.fleet import Fleet, fleet_from_household
from wattmagent.devices.simulated import SimulatedCycle, SimulatedEV, SimulatedTank
from wattmagent.graph import AgentContext, AgentDeps
from wattmagent.safety.audit import InMemoryAuditLog

ROOT = Path(__file__).resolve().parents[2]
BERLIN = ZoneInfo("Europe/Berlin")
T0 = datetime(2026, 3, 10, 12, 0, tzinfo=UTC)
WASHER = CycleSpec("washer", (1.0, 0.5))
TANK = TankSpec("t", volume_l=200, power_kw=2.0, t_min_c=40, t_max_c=60, t_initial_c=50)


def hours(n: int, start: datetime = T0) -> list[datetime]:
    return [start + timedelta(hours=i) for i in range(n)]


def small_fleet() -> Fleet:
    return Fleet(
        [
            SimulatedCycle("washer", WASHER),
            SimulatedTank("tank", TANK),
            SimulatedEV("ev", EVSpec(), plugged=True),
        ]
    )


class Scripted:
    """A plan source that returns what it is told, one entry per call: schedules or an error."""

    def __init__(self, name: str, *replies: Sequence[Schedule] | Exception) -> None:
        self.name = name
        self.replies = list(replies)
        self.calls = 0

    def schedules(self, now: datetime) -> Sequence[Schedule]:
        self.calls += 1
        reply = (
            self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        )  # last one repeats
        if isinstance(reply, Exception):
            raise reply
        return reply


def sched(
    name: str, *slots: tuple[Command, ...], start: datetime = T0, decision: str = "optimised"
) -> Schedule:
    return Schedule(name, tuple(hours(len(slots), start)), tuple(slots), decision, start)


# ---- schedule ---------------------------------------------------------------------------------


def test_a_schedule_must_be_hourly_aware_and_complete() -> None:
    cmd = (Command.power("ev", 1.0),)
    with pytest.raises(ValueError):
        Schedule("x", (), (), "optimised", T0)
    with pytest.raises(ValueError):
        Schedule("x", (T0, T0 + timedelta(hours=2)), (cmd, cmd), "optimised", T0)
    with pytest.raises(ValueError):
        Schedule("x", (T0.replace(tzinfo=None),), (cmd,), "optimised", T0)
    with pytest.raises(ValueError):
        Schedule("x", (T0,), (cmd, cmd), "optimised", T0)


def test_a_schedule_answers_only_for_the_slot_that_contains_now() -> None:
    s = sched("x", (Command.power("ev", 1.0),), (Command.power("ev", 2.0),))
    assert s.commands_at(T0) == (Command.power("ev", 1.0),)
    assert s.commands_at(T0 + timedelta(minutes=59)) == (Command.power("ev", 1.0),)
    assert s.commands_at(T0 + timedelta(hours=1)) == (Command.power("ev", 2.0),)
    assert s.commands_at(T0 - timedelta(seconds=1)) == ()
    assert s.commands_at(T0 + timedelta(hours=2)) == ()
    assert s.ends == T0 + timedelta(hours=2) and not s.covers(s.ends)


def test_an_appliance_plan_becomes_start_and_power_commands() -> None:
    plan = AppliancePlan(
        PlanStatus.OPTIMAL,
        cycle_kw={"washer": [0.0, 1.0, 0.5, 0.0], "idle": [0.0] * 4},
        tank_kw=[0.0, 2.0, 2.0, 0.0],
        battery_charge_kw=[3.0, 0.0, 0.0, 0.0],
        battery_discharge_kw=[0.0, 0.0, 2.0, 0.0],
        heatpump_kw=[1.0] * 4,
    )
    s = appliance_schedule(plan, hours(4), decision="optimised", created_at=T0)
    assert s.slots[0] == (Command.power("tank", 0.0), Command.power("battery", 3.0))
    assert Command.start("washer") in s.slots[1] and s.slots[2].count(Command.start("washer")) == 0
    assert Command.power("battery", -2.0) in s.slots[2]
    assert s.device_ids == {"washer", "tank", "battery"}  # heat pump power goes nowhere
    assert (
        sum(c.action == "start" for slot in s.slots for c in slot) == 1
    )  # an unused cycle never starts


# ---- controller -------------------------------------------------------------------------------


def test_one_tick_applies_the_commands_of_the_current_hour_and_audits_them() -> None:
    audit = InMemoryAuditLog()
    src = Scripted("p", [sched("p", (Command.power("tank", 2.0), Command.start("washer")))])
    ctl = Controller(small_fleet(), [src], audit=audit)
    rep = ctl.tick(T0)
    assert rep.status == "ok" and all(r.accepted for r in rep.results)
    assert ctl.fleet.snapshot()["washer"]["state"] == "running"
    assert ctl.fleet.snapshot()["tank"]["power_kw"] == 2.0
    [entry] = audit.entries
    assert entry["kind"] == "control" and entry["status"] == "ok" and entry["blocked"] == []
    assert {a["device"] for a in entry["applied"]} == {"tank", "washer"}


def test_a_naive_time_is_refused() -> None:
    with pytest.raises(ValueError):
        Controller(small_fleet(), []).tick(datetime(2026, 3, 10, 12))


def test_when_no_plan_can_be_made_everything_switchable_is_switched_off() -> None:
    ctl = Controller(
        small_fleet(),
        [Scripted("p", [sched("p", (Command.power("ev", 7.0),))], RuntimeError("boom"))],
    )
    ctl.tick(T0)
    assert ctl.fleet.snapshot()["ev"]["power_kw"] == 7.0
    rep = ctl.tick(T0 + timedelta(hours=1))  # the old plan ended; the new one failed
    assert rep.status == "no_plan"
    assert ctl.fleet.snapshot()["ev"]["power_kw"] == 0.0
    assert any("RuntimeError" in n for n in rep.notes)


def test_a_failed_plan_falls_back_to_an_earlier_one_that_still_covers_the_hour() -> None:
    long = sched("p", *[(Command.power("tank", 2.0),)] * 3)
    ctl = Controller(small_fleet(), [Scripted("p", [long], ValueError("x"))])
    ctl.tick(T0)
    rep = ctl.tick(T0 + timedelta(hours=1))
    assert rep.status == "stale_plan" and "earlier plan" in " ".join(rep.notes)
    assert ctl.fleet.snapshot()["tank"]["power_kw"] == 2.0


def test_one_failing_source_does_not_stop_the_other_but_does_switch_off() -> None:
    good = Scripted("a", [sched("a", (Command.power("tank", 2.0),))])
    bad = Scripted("b", RuntimeError("no"))
    ctl = Controller(small_fleet(), [good, bad])
    rep = ctl.tick(T0)
    assert rep.status == "no_plan"
    assert ctl.fleet.snapshot()["tank"]["power_kw"] == 0.0


def test_the_kill_switch_switches_everything_off_and_blocks_all_commands(tmp_path: Path) -> None:
    stop = tmp_path / "STOP"
    src = Scripted("p", [sched("p", (Command.power("ev", 7.0), Command.start("washer")))])
    ctl = Controller(small_fleet(), [src], SafetyGate(kill=KillSwitch(stop)))
    ctl.tick(T0 - timedelta(hours=1))  # outside the schedule: nothing to do yet
    ctl.fleet.apply([Command.power("ev", 7.0)])
    stop.write_text("")
    rep = ctl.tick(T0)
    assert rep.status == "killed" and ctl.fleet.snapshot()["ev"]["power_kw"] == 0.0
    assert ctl.fleet.snapshot()["washer"]["state"] == "idle"
    assert src.calls == 1  # a killed system does not even ask the planner


def test_a_running_programme_that_cannot_be_paused_is_reported_when_switching_off() -> None:
    ctl = Controller(small_fleet(), [Scripted("p", RuntimeError("x"))])
    ctl.fleet.apply([Command.start("washer")])
    rep = ctl.tick(T0)
    assert any("cannot be paused" in n for n in rep.notes)
    assert ctl.fleet.snapshot()["washer"]["state"] == "running"


def test_the_gate_stops_a_plan_that_would_overload_the_connection() -> None:
    src = Scripted("p", [sched("p", (Command.power("ev", 11.0), Command.power("tank", 2.0)))])
    gate = SafetyGate(GateLimits(max_grid_kw=12.0))
    audit = InMemoryAuditLog()
    ctl = Controller(small_fleet(), [src], gate, audit)
    rep = ctl.tick(T0)
    assert [b.command.device_id for b in rep.blocked] == ["tank"]
    assert ctl.fleet.snapshot()["tank"]["power_kw"] == 0.0
    assert audit.entries[0]["blocked"][0]["why"] == "would exceed the grid limit"


def test_switch_ons_are_counted_only_when_a_device_really_turned_on() -> None:
    gate = SafetyGate(GateLimits(max_starts_per_day=1))
    on, off = (Command.power("tank", 2.0),), (Command.power("tank", 0.0),)
    ctl = Controller(small_fleet(), [Scripted("p", [sched("p", on, off, on)])], gate)
    ctl.tick(T0)
    ctl.tick(T0 + timedelta(hours=1))
    rep = ctl.tick(T0 + timedelta(hours=2))
    assert [b.reason for b in rep.blocked] == ["too many switch-ons in 24 hours"]
    assert ctl.fleet.snapshot()["tank"]["power_kw"] == 0.0


def test_changing_the_power_of_a_device_that_is_already_on_is_not_a_new_switch_on() -> None:
    gate = SafetyGate(GateLimits(max_starts_per_day=2))
    on, lower, off = (
        (Command.power("tank", 2.0),),
        (Command.power("tank", 1.0),),
        (Command.power("tank", 0.0),),
    )
    ctl = Controller(small_fleet(), [Scripted("p", [sched("p", on, lower, off, on)])], gate)
    reports = [ctl.tick(T0 + timedelta(hours=h)) for h in range(4)]
    assert all(not r.blocked for r in reports)  # one real start so far, the limit is two
    assert ctl.fleet.snapshot()["tank"]["power_kw"] == 2.0


def test_an_unplugged_car_refuses_the_command_and_the_loop_goes_on() -> None:
    fleet = small_fleet()
    ev = fleet.get("ev")
    assert isinstance(ev, SimulatedEV)
    ev.unplug()
    ctl = Controller(
        fleet, [Scripted("p", [sched("p", (Command.power("ev", 7.0), Command.power("tank", 2.0)))])]
    )
    rep = ctl.tick(T0)
    assert [(r.device_id, r.accepted) for r in rep.results] == [("ev", False), ("tank", True)]


def test_a_missed_hour_is_not_made_up() -> None:
    s = sched("p", (Command.start("washer"),), (Command.power("tank", 2.0),))
    ctl = Controller(small_fleet(), [Scripted("p", [s])])
    rep = ctl.tick(T0 + timedelta(hours=1))  # the tick for the first hour never happened
    assert ctl.fleet.snapshot()["washer"]["state"] == "idle"
    assert [r.device_id for r in rep.results] == ["tank"]


# ---- whole household day ----------------------------------------------------------------------


def house_ctx(now: datetime) -> AgentContext:
    prices = synthetic_prices(datetime(2026, 3, 9, tzinfo=UTC), 4, seed=1)
    return AgentContext(prices, now - timedelta(hours=1), BERLIN)


def test_a_whole_day_runs_the_plan_exactly_as_the_page_shows_it() -> None:
    house = load_household(ROOT / "config" / "households" / "example_battery.toml")
    day = local_day_slots(datetime(2026, 3, 10).date(), BERLIN)
    now0 = day[0] + timedelta(minutes=5)
    ctx = house_ctx(now0)
    audit = InMemoryAuditLog()
    ctl = Controller(
        fleet_from_household(house), [HouseholdPlanSource(house, lambda: ctx, audit)], audit=audit
    )
    view = build_day_view(house, ctx, now0)
    series = view["series"]
    draw = build_day_inputs(
        replace(house, heatpump=None, solar=None),
        [0.0] * 24,
        list(range(24)),
    ).tank_draw_kwh
    realised: list[dict[str, float]] = []
    for start in day:
        rep = ctl.tick(start)
        assert rep.status == "ok" and not rep.blocked
        realised.append(ctl.fleet.step(StepContext(tank_draw_kwh=draw[len(realised)])).kwh)
    assert len(realised) == 24
    for name, planned in series["cycles_kw"].items():
        key = name.replace(" ", "_")
        assert [r[key] for r in realised] == pytest.approx(planned, abs=1e-6)
    assert [r["tank"] for r in realised] == pytest.approx(series["tank_kw"], abs=1e-3)
    net = [
        c - d
        for c, d in zip(series["battery_charge_kw"], series["battery_discharge_kw"], strict=True)
    ]
    assert [r["battery"] for r in realised] == pytest.approx(
        net, abs=1e-3
    )  # the page rounds to 4 digits
    snap = ctl.fleet.snapshot()
    assert all(s["state"] == "done" for s in snap.values() if s["kind"] == "cycle")
    control = [e for e in audit.entries if e["kind"] == "control"]
    assert len(control) == 24 and all(e["blocked"] == [] for e in control)
    assert sum(1 for e in audit.entries if e["kind"] == "appliances") == 1  # planned once


def test_stale_prices_make_the_household_run_the_fallback_and_say_so() -> None:
    house = load_household(ROOT / "config" / "households" / "example_battery.toml")
    day = local_day_slots(datetime(2026, 3, 10).date(), BERLIN)
    ctx = AgentContext(
        synthetic_prices(datetime(2026, 3, 9, tzinfo=UTC), 4, seed=1),
        day[0] - timedelta(hours=60),
        BERLIN,
    )
    ctl = Controller(fleet_from_household(house), [HouseholdPlanSource(house, lambda: ctx)])
    rep = ctl.tick(day[0])
    assert any("fallback plan" in n for n in rep.notes)


# ---- a car charged overnight from a request in plain words ---------------------------------------


def test_a_car_is_charged_to_its_target_by_the_hour_it_leaves() -> None:
    req_at = datetime(2026, 3, 10, 18, 20, tzinfo=BERLIN)
    ctx = house_ctx(req_at)
    car = SimulatedEV("ev", EVSpec(), plugged=True)
    car.plug_in(0.30)
    audit = InMemoryAuditLog()
    src = EVPlanSource(
        AgentDeps(ctx, audit=audit), lambda: car.session.soc if car.plugged else None
    )
    resp = src.submit("charge the car to 80% by 7am, it is at 30%", req_at)
    assert resp.status == "planned"
    ctl = Controller(Fleet([car]), [src], audit=audit)
    drawn: list[float] = []
    price_at = {p.start: p.eur_per_kwh for p in ctx.prices}
    t = datetime(2026, 3, 10, 19, 0, tzinfo=BERLIN)
    while t < datetime(2026, 3, 11, 7, 0, tzinfo=BERLIN):
        rep = ctl.tick(t)
        assert rep.status == "ok" and not rep.blocked
        drawn.append(ctl.fleet.step().kwh["ev"])
        t += timedelta(hours=1)
    assert car.session.soc == pytest.approx(0.80, abs=0.01)
    assert car.session.soc >= 0.80 - 1e-6
    # it charged in the cheap hours, not at once: cheaper than starting at 19:00
    starts = [
        datetime(2026, 3, 10, 19, tzinfo=BERLIN) + timedelta(hours=i) for i in range(len(drawn))
    ]
    paid = sum(k * price_at[s.astimezone(UTC)] for k, s in zip(drawn, starts, strict=True))
    now_first, need = 0.0, sum(drawn)
    for s in starts:
        take = min(11.0, need)
        now_first += take * price_at[s.astimezone(UTC)]
        need -= take
    assert paid < now_first
    # after the departure hour the charger is off and the request is gone
    ctl.tick(datetime(2026, 3, 11, 7, 0, tzinfo=BERLIN))
    assert car.snapshot()["power_kw"] == 0.0 and src.validated is None


def test_charging_stops_when_the_car_arrives_fuller_than_assumed() -> None:
    req_at = datetime(2026, 3, 10, 18, 20, tzinfo=BERLIN)
    ctx = house_ctx(req_at)
    car = SimulatedEV("ev", EVSpec(), plugged=True)
    car.plug_in(0.30)
    src = EVPlanSource(AgentDeps(ctx), lambda: car.session.soc if car.plugged else None)
    src.submit("charge the car to 80% by 7am, it is at 30%", req_at)
    first = min(t for t, c in src._cmds.items() if c.power_kw > 0)  # an hour the plan charges in
    car.session.stored_kwh = 0.85 * car.spec.capacity_kwh  # someone topped it up meanwhile
    ctl = Controller(Fleet([car]), [src])
    rep = ctl.tick(first)
    assert car.snapshot()["power_kw"] == 0.0 and rep.status == "ok"


def test_an_unplugged_car_is_not_commanded_and_a_bad_request_is_not_kept() -> None:
    req_at = datetime(2026, 3, 10, 18, 20, tzinfo=BERLIN)
    ctx = house_ctx(req_at)
    car = SimulatedEV("ev", EVSpec(), plugged=True)
    src = EVPlanSource(AgentDeps(ctx), lambda: car.session.soc if car.plugged else None)
    assert src.submit("hello there", req_at).status != "planned" and src.validated is None
    assert src.schedules(req_at) == []
    src.submit("charge the car to 80% by 7am, it is at 30%", req_at)
    car.unplug()
    ctl = Controller(Fleet([car]), [src])
    rep = ctl.tick(datetime(2026, 3, 10, 19, 0, tzinfo=BERLIN))
    assert rep.status == "ok" and car.snapshot()["power_kw"] == 0.0


def test_replan_starts_from_the_charge_the_charger_really_adds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import wattmagent.control.sources as sources_mod

    req_at = datetime(2026, 3, 10, 18, 20, tzinfo=BERLIN)
    ctx = house_ctx(req_at)
    car = SimulatedEV("ev", EVSpec(), plugged=True)
    car.plug_in(0.30)
    src = EVPlanSource(AgentDeps(ctx), lambda: car.session.soc, margin_hours=0)
    src.submit("charge the car to 80% by 7am, it is at 30%", req_at)
    first = min(t for t, c in src._cmds.items() if c.power_kw > 0)
    seen: list[float] = []
    real = sources_mod.run_replan

    def spy(prev, soc, deps, now, **kw):  # type: ignore[no-untyped-def]
        seen.append(soc)
        return real(prev, soc, deps, now, **kw)

    monkeypatch.setattr(sources_mod, "run_replan", spy)
    src.schedules(first)
    assert seen == []  # ordering an hour does not replan; applying it does
    spec = ctx.ev
    gain_per_kw = spec.efficiency / spec.capacity_kwh
    # the gate gave only 4 kW of the ordered power: the replan must count 4 kW, not the order
    src.after_apply(first, {"ev": 4.0})
    assert seen == [pytest.approx(0.30 + 4.0 * gain_per_kw)]
    seen.clear()
    src.after_apply(first, {"ev": 99.0})  # never more than the charger can deliver
    assert seen == [pytest.approx(0.30 + spec.max_charge_kw * gain_per_kw)]


def _ev_source_with_plan(monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    import wattmagent.control.sources as sources_mod

    req_at = datetime(2026, 3, 10, 18, 20, tzinfo=BERLIN)
    ctx = house_ctx(req_at)
    car = SimulatedEV("ev", EVSpec(), plugged=True)
    car.plug_in(0.30)
    src = EVPlanSource(AgentDeps(ctx), lambda: car.session.soc, margin_hours=0)
    src.submit("charge the car to 80% by 7am, it is at 30%", req_at)
    seen: list[float] = []
    real = sources_mod.run_replan

    def spy(prev, soc, deps, now, **kw):  # type: ignore[no-untyped-def]
        seen.append(soc)
        return real(prev, soc, deps, now, **kw)

    monkeypatch.setattr(sources_mod, "run_replan", spy)
    return src, ctx, seen, req_at


def test_no_replan_once_the_charger_will_reach_the_target(monkeypatch: pytest.MonkeyPatch) -> None:
    src, ctx, seen, at = _ev_source_with_plan(monkeypatch)
    src.after_apply(at + timedelta(hours=1), {"ev": ctx.ev.max_charge_kw})
    assert seen  # one hour at full power is far from the target: it replans
    seen.clear()
    small = replace(ctx, ev=EVSpec(capacity_kwh=10.0))  # one hour now adds more than 50 points
    src._deps = AgentDeps(small)
    src.after_apply(at + timedelta(hours=1), {"ev": small.ev.max_charge_kw})
    assert seen == []


def test_no_replan_after_the_departure_time(monkeypatch: pytest.MonkeyPatch) -> None:
    src, _, seen, _ = _ev_source_with_plan(monkeypatch)
    assert src.validated is not None
    src.after_apply(src.validated.depart_at + timedelta(minutes=1), {"ev": 5.0})
    assert seen == []
