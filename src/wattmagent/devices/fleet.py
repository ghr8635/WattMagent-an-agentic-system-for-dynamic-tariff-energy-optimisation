"""All devices of one household, driven together: apply commands, advance one hour, read state."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from wattmagent.appliances.household import Household, battery_spec, tank_spec
from wattmagent.appliances.models import CycleSpec
from wattmagent.devices.control import (
    Command,
    CommandResult,
    Device,
    DeviceError,
    StepContext,
)
from wattmagent.devices.ev import EVSpec
from wattmagent.devices.simulated import (
    SimulatedBattery,
    SimulatedCycle,
    SimulatedEV,
    SimulatedTank,
)


@dataclass(frozen=True, slots=True)
class HourReport:
    """Energy each device exchanged with the house in one hour (kWh; battery may be negative)."""

    kwh: dict[str, float]

    @property
    def total_kwh(self) -> float:
        return sum(self.kwh.values())


class Fleet:
    def __init__(self, devices: Iterable[Device]) -> None:
        self._devices: dict[str, Device] = {}
        for device in devices:
            if device.id in self._devices:
                raise DeviceError(f"two devices share the id {device.id!r}")
            self._devices[device.id] = device

    @property
    def ids(self) -> list[str]:
        return list(self._devices)

    def get(self, device_id: str) -> Device:
        try:
            return self._devices[device_id]
        except KeyError:
            raise DeviceError(f"unknown device {device_id!r}") from None

    def apply(self, commands: Sequence[Command]) -> list[CommandResult]:
        """Hand each command to its device. An unknown device is a refusal, not a crash."""
        results: list[CommandResult] = []
        for command in commands:
            device = self._devices.get(command.device_id)
            if device is None:
                results.append(CommandResult(command.device_id, False, None, "unknown device"))
            else:
                results.append(device.apply(command))
        return results

    def step(self, ctx: StepContext | None = None) -> HourReport:
        ctx = ctx or StepContext()
        return HourReport({d.id: d.step(ctx) for d in self._devices.values()})

    def new_day(self) -> None:
        """Start a planning day: cycles can run again, the tank and battery start where the
        household file says. The car keeps its charge (it is not part of the household day)."""
        for device in self._devices.values():
            device.new_day()

    def snapshot(self) -> dict[str, dict[str, Any]]:
        return {d.id: d.snapshot() for d in self._devices.values()}

    def current_kw(self) -> dict[str, float]:
        """What each device draws right now (battery: negative while discharging)."""
        return {i: float(s.get("power_kw", 0.0)) for i, s in self.snapshot().items()}

    def start_kw(self) -> dict[str, float]:
        """What each cycle appliance would draw in the first hour of its programme."""
        return {
            d.id: d.spec.profile_kw[0]
            for d in self._devices.values()
            if isinstance(d, SimulatedCycle)
        }

    def modulating_ids(self) -> frozenset[str]:
        """Devices that can run at any power up to their limit: a command to them may be shrunk."""
        return frozenset(d.id for d in self._devices.values() if d.modulating)

    def safe_off_commands(self) -> list[Command]:
        """Switch off everything that can be switched off. A running programme cannot be paused."""
        return [
            Command.power(d.id, 0.0)
            for d in self._devices.values()
            if not isinstance(d, SimulatedCycle)
        ]


def fleet_from_household(household: Household, ev: EVSpec | None = None) -> Fleet:
    """Simulated devices for what a household file lists. ``ev`` adds a car (id ``ev``).

    Ids: each cycle appliance by its name, ``tank``, ``battery``, ``ev``. Heat pump, solar and
    the fixed loads are not controllable devices yet (the heat pump comes with the next update).
    """
    devices: list[Device] = []
    for entry in household.cycles:
        spec = CycleSpec(entry.name, entry.model.profile_kw, entry.model.description)
        devices.append(SimulatedCycle(entry.name, spec))
    if household.tank is not None:
        devices.append(SimulatedTank("tank", tank_spec(household.tank)))
    if household.battery is not None:
        devices.append(SimulatedBattery("battery", battery_spec(household.battery)))
    if ev is not None:
        devices.append(SimulatedEV("ev", ev))
    return Fleet(devices)
