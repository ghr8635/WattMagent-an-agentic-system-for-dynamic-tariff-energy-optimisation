"""The safety gate only refuses or reduces; it never makes a command stronger."""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from wattmagent.control.gate import GateLimits, KillSwitch, SafetyGate
from wattmagent.devices.control import Command

NOW = datetime(2026, 3, 10, 12, 0, tzinfo=UTC)


def review(gate: SafetyGate, cmds: list[Command], cur: dict[str, float] | None = None, **kw):  # type: ignore[no-untyped-def]
    return gate.review(cmds, now=NOW, current_kw=cur or {}, start_kw=kw.get("start_kw", {}))


def test_nothing_blocks_an_ordinary_command() -> None:
    d = review(SafetyGate(), [Command.power("ev", 5.0)])
    assert d.allowed == (Command.power("ev", 5.0),) and not d.blocked


def test_a_command_that_changes_nothing_is_dropped_and_counted() -> None:
    d = review(SafetyGate(), [Command.power("ev", 5.0)], {"ev": 5.0})
    assert d.allowed == () and d.unchanged == 1 and not d.blocked


# ---- kill switch ----------------------------------------------------------------------------


def test_a_tripped_kill_switch_lets_only_power_off_through() -> None:
    kill = KillSwitch()
    kill.trip("test")
    gate = SafetyGate(kill=kill)
    d = review(
        gate,
        [Command.power("ev", 5.0), Command.start("washer"), Command.power("tank", 0.0)],
        {"tank": 2.0, "ev": 0.0},
    )
    assert d.allowed == (Command.power("tank", 0.0),)
    assert {b.command.device_id for b in d.blocked} == {"ev", "washer"}
    assert all("kill switch" in b.reason for b in d.blocked)


def test_the_stop_file_engages_and_releases_the_kill_switch(tmp_path: Path) -> None:
    stop = tmp_path / "STOP"
    gate = SafetyGate(kill=KillSwitch(stop))
    assert review(gate, [Command.power("ev", 5.0)]).allowed
    stop.write_text("")
    assert not review(gate, [Command.power("ev", 5.0)]).allowed
    stop.unlink()
    assert review(gate, [Command.power("ev", 5.0)]).allowed
    assert gate.kill.reason == ""


# ---- allow list and caps --------------------------------------------------------------------


def test_only_listed_devices_can_be_commanded() -> None:
    gate = SafetyGate(GateLimits(allowed_devices=frozenset({"ev"})))
    d = review(gate, [Command.power("ev", 3.0), Command.power("oven", 3.0)])
    assert [c.device_id for c in d.allowed] == ["ev"]
    assert d.blocked[0].command.device_id == "oven"


def test_power_above_a_cap_is_reduced_not_refused_and_keeps_its_place_in_the_order() -> None:
    gate = SafetyGate(GateLimits(max_power_kw={"ev": 7.0, "battery": 3.0}))
    d = review(
        gate,
        [Command.power("tank", 1.0), Command.power("ev", 11.0), Command.power("battery", -5.0)],
    )
    assert [(c.device_id, c.power_kw) for c in d.allowed] == [
        ("tank", 1.0),
        ("ev", 7.0),
        ("battery", -3.0),
    ]
    assert d.capped == ("ev", "battery")


# ---- switch-on limit ------------------------------------------------------------------------


def test_switch_ons_are_limited_per_day_but_switching_off_never_is() -> None:
    gate = SafetyGate(GateLimits(max_starts_per_day=2))
    for _ in range(2):
        gate.note_start("tank", NOW)
    d = review(gate, [Command.power("tank", 2.0)], {"tank": 0.0})
    assert d.allowed == () and "too many" in d.blocked[0].reason
    off = review(gate, [Command.power("tank", 0.0)], {"tank": 2.0})
    assert off.allowed == (Command.power("tank", 0.0),)
    # a change of power while already on is not a new switch-on
    assert review(gate, [Command.power("tank", 1.0)], {"tank": 2.0}).allowed


def test_switch_ons_older_than_a_day_do_not_count() -> None:
    gate = SafetyGate(GateLimits(max_starts_per_day=1))
    gate.note_start("tank", NOW - timedelta(hours=24, seconds=1))
    assert review(gate, [Command.power("tank", 2.0)], {"tank": 0.0}).allowed
    gate.note_start("tank", NOW - timedelta(hours=23))
    assert not review(gate, [Command.power("tank", 2.0)], {"tank": 0.0}).allowed


def test_a_per_device_start_limit_overrides_the_default() -> None:
    gate = SafetyGate(GateLimits(max_starts_per_day=1, starts_override={"battery": 99}))
    gate.note_start("battery", NOW)
    gate.note_start("tank", NOW)
    assert review(gate, [Command.power("battery", 2.0)], {"battery": 0.0}).allowed
    assert not review(gate, [Command.power("tank", 2.0)], {"tank": 0.0}).allowed


# ---- grid limit -----------------------------------------------------------------------------


def test_a_command_that_would_pass_the_grid_limit_is_refused() -> None:
    gate = SafetyGate(GateLimits(max_grid_kw=10.0, base_load_kw=1.0))
    d = review(gate, [Command.power("ev", 7.0), Command.power("tank", 3.0)], {})
    assert [c.device_id for c in d.allowed] == ["ev"]  # 1 + 7 = 8; the tank's 3 would make 11
    assert d.blocked[0].command.device_id == "tank" and "grid limit" in d.blocked[0].reason


def test_a_reduction_in_the_same_batch_makes_room_for_an_increase() -> None:
    gate = SafetyGate(GateLimits(max_grid_kw=8.0))
    d = review(
        gate,
        [Command.power("tank", 2.0), Command.power("ev", 0.0)],
        {"ev": 7.0, "tank": 0.0},
    )
    assert {c.device_id for c in d.allowed} == {"ev", "tank"}  # ev off first, then tank on
    assert [c.device_id for c in d.allowed] == ["tank", "ev"]  # but reported in plan order


def test_when_already_over_the_limit_reductions_still_pass() -> None:
    gate = SafetyGate(GateLimits(max_grid_kw=5.0, base_load_kw=4.0))
    d = review(gate, [Command.power("ev", 3.0), Command.power("tank", 1.0)], {"ev": 6.0})
    assert d.allowed == (Command.power("ev", 3.0),)
    assert d.blocked[0].command.device_id == "tank"


def test_a_shrinkable_device_is_cut_to_the_room_left_instead_of_refused() -> None:
    gate = SafetyGate(GateLimits(max_grid_kw=14.0, base_load_kw=1.0, shrinkable=frozenset({"ev"})))
    d = review(gate, [Command.power("ev", 11.0)], {"tank": 3.0})
    assert d.allowed == (Command.power("ev", 10.0),) and d.fitted == ("ev",)
    assert not d.blocked


def test_the_shrunk_power_is_never_more_than_ordered() -> None:
    gate = SafetyGate(GateLimits(max_grid_kw=40.0, shrinkable=frozenset({"ev"})))
    d = review(gate, [Command.power("ev", 5.0)], {})
    assert d.allowed == (Command.power("ev", 5.0),) and d.fitted == ()


def test_a_shrinkable_device_is_refused_when_the_room_is_a_trickle() -> None:
    gate = SafetyGate(GateLimits(max_grid_kw=10.0, base_load_kw=1.0, shrinkable=frozenset({"ev"})))
    d = review(gate, [Command.power("ev", 5.0)], {"tank": 8.7})  # 0.3 kW left
    assert d.allowed == () and "grid limit" in d.blocked[0].reason


def test_a_device_not_listed_as_shrinkable_is_refused_not_shrunk() -> None:
    gate = SafetyGate(GateLimits(max_grid_kw=10.0, shrinkable=frozenset({"ev"})))
    d = review(gate, [Command.power("tank", 6.0)], {"other": 6.0})
    assert d.allowed == () and d.fitted == () and "grid limit" in d.blocked[0].reason


def test_a_fixed_load_makes_a_running_shrinkable_device_yield() -> None:
    gate = SafetyGate(GateLimits(max_grid_kw=14.0, shrinkable=frozenset({"ev"})))
    d = review(gate, [Command.power("tank", 3.0)], {"ev": 11.0, "battery": 2.0})
    assert Command.power("tank", 3.0) in d.allowed
    assert Command.power("ev", 9.0) in d.allowed  # 11 + 2 + 3 = 16 -> the car gives up 2 kW
    assert d.yielded == ("ev",)


def test_yielding_is_all_or_nothing() -> None:
    gate = SafetyGate(GateLimits(max_grid_kw=10.0, shrinkable=frozenset({"ev"})))
    d = review(gate, [Command.power("tank", 3.0)], {"ev": 2.0, "other": 8.0})  # needs 3, car has 2
    assert d.allowed == () and d.yielded == ()
    assert "grid limit" in d.blocked[0].reason


def test_a_cycle_start_counts_its_first_hour_against_the_grid_limit() -> None:
    gate = SafetyGate(GateLimits(max_grid_kw=3.0))
    d = review(gate, [Command.start("washer")], {"ev": 2.5}, start_kw={"washer": 2.0})
    assert d.allowed == () and "grid limit" in d.blocked[0].reason
    ok = review(gate, [Command.start("washer")], {"ev": 0.5}, start_kw={"washer": 2.0})
    assert ok.allowed == (Command.start("washer"),)


def test_battery_discharge_does_not_count_against_the_grid_limit() -> None:
    gate = SafetyGate(GateLimits(max_grid_kw=3.0))
    d = review(gate, [Command.power("battery", -4.0)], {"battery": 0.0, "ev": 3.0})
    assert d.allowed == (Command.power("battery", -4.0),)


def test_a_battery_that_is_discharging_leaves_room_for_other_devices() -> None:
    gate = SafetyGate(GateLimits(max_grid_kw=3.0))
    d = review(gate, [Command.power("ev", 3.0)], {"battery": -3.0, "ev": 0.0})
    assert d.allowed == (Command.power("ev", 3.0),)  # 3 kW of ev, battery supplies the house


# ---- limits are validated -------------------------------------------------------------------


@pytest.mark.parametrize(
    "kw",
    [
        {"max_grid_kw": 0.0},
        {"max_grid_kw": float("nan")},
        {"base_load_kw": -1.0},
        {"max_starts_per_day": 0},
        {"starts_override": {"x": 0}},
        {"max_power_kw": {"x": -1.0}},
    ],
)
def test_bad_limits_are_refused_at_construction(kw: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        GateLimits(**kw)  # type: ignore[arg-type]


# ---- property: the gate never makes anything stronger ----------------------------------------


def test_over_random_batches_the_gate_never_raises_power_or_breaks_the_grid_limit() -> None:
    rng = random.Random(7)  # noqa: S311  (seeded test data, not security)
    ids = ["ev", "tank", "battery", "washer"]
    for _ in range(400):
        limits = GateLimits(
            max_grid_kw=rng.choice([None, 4.0, 9.0]),
            base_load_kw=rng.choice([0.0, 1.0]),
            max_power_kw={"ev": rng.choice([3.0, 11.0])},
            max_starts_per_day=rng.randint(1, 4),
        )
        gate = SafetyGate(limits)
        cur = {i: rng.choice([0.0, 0.0, 1.0, 3.5]) for i in ids[:3]}
        cmds = [
            Command.power(i, rng.uniform(-6, 12)) if i != "washer" else Command.start(i)
            for i in rng.sample(ids, rng.randint(1, 4))
        ]
        d = gate.review(cmds, now=NOW, current_kw=cur, start_kw={"washer": 1.0})
        asked = {c.device_id: c for c in cmds}
        for c in d.allowed:
            if c.action == "set_power":
                assert abs(c.power_kw) <= abs(asked[c.device_id].power_kw) + 1e-9
        assert len(d.allowed) + len(d.blocked) + d.unchanged == len(cmds)
        if limits.max_grid_kw is not None:
            after = dict(cur)
            for c in d.allowed:
                after[c.device_id] = c.power_kw if c.action == "set_power" else 1.0
            total = limits.base_load_kw + sum(max(v, 0.0) for v in after.values())
            before = limits.base_load_kw + sum(max(v, 0.0) for v in cur.values())
            assert total <= max(limits.max_grid_kw, before) + 1e-9
