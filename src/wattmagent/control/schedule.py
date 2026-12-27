"""A plan turned into what to tell each device, hour by hour.

A schedule holds, for every hourly slot, the commands to send when that slot begins. A
``set_power`` command stays in force until the next one, so every slot restates the power of each
device it controls (including zero): after any missed hour the device is never left on a stale value
for longer than the schedule runs. A ``start`` is sent once, in the slot the plan starts the cycle.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from wattmagent.appliances.models import AppliancePlan
from wattmagent.devices.control import Command

_HOUR = timedelta(hours=1)
_EPS = 1e-9


@dataclass(frozen=True, slots=True)
class Schedule:
    name: str
    starts: tuple[datetime, ...]  # timezone-aware, consecutive hours
    slots: tuple[tuple[Command, ...], ...]  # commands for each slot
    decision: str  # "optimised" or "fallback": where the plan came from
    created_at: datetime
    notes: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.starts or len(self.starts) != len(self.slots):
            raise ValueError("a schedule needs one command list per slot, and at least one slot")
        if any(s.tzinfo is None for s in self.starts) or self.created_at.tzinfo is None:
            raise ValueError("schedule times must be timezone-aware")
        if any(b - a != _HOUR for a, b in zip(self.starts, self.starts[1:], strict=False)):
            raise ValueError("schedule slots must be consecutive hours")

    @property
    def ends(self) -> datetime:
        return self.starts[-1] + _HOUR

    def index_at(self, now: datetime) -> int | None:
        """The slot that contains ``now``, or None if the schedule does not cover it."""
        if now < self.starts[0] or now >= self.ends:
            return None
        return int((now - self.starts[0]) / _HOUR)

    def covers(self, now: datetime) -> bool:
        return self.index_at(now) is not None

    def commands_at(self, now: datetime) -> tuple[Command, ...]:
        i = self.index_at(now)
        return () if i is None else self.slots[i]

    @property
    def device_ids(self) -> frozenset[str]:
        return frozenset(c.device_id for slot in self.slots for c in slot)


def appliance_schedule(
    plan: AppliancePlan,
    starts: Sequence[datetime],
    *,
    decision: str,
    created_at: datetime,
    notes: Sequence[str] = (),
) -> Schedule:
    """Cycles start in their first planned slot; the tank and battery are set every slot.

    The heat pump is not a device yet, so a plan's heat-pump power is not sent anywhere.
    """
    n = len(starts)
    slots: list[list[Command]] = [[] for _ in range(n)]
    for name, series in plan.cycle_kw.items():
        first = next((t for t in range(min(n, len(series))) if series[t] > _EPS), None)
        if first is not None:
            slots[first].append(Command.start(name))
    if plan.tank_kw:
        for t in range(min(n, len(plan.tank_kw))):
            slots[t].append(Command.power("tank", max(plan.tank_kw[t], 0.0)))
    if plan.battery_charge_kw or plan.battery_discharge_kw:
        for t in range(min(n, len(plan.battery_charge_kw), len(plan.battery_discharge_kw))):
            net = plan.battery_charge_kw[t] - plan.battery_discharge_kw[t]
            slots[t].append(Command.power("battery", net))
    return Schedule(
        "household",
        tuple(starts),
        tuple(tuple(s) for s in slots),
        decision,
        created_at,
        tuple(notes),
    )
