"""What the controller says to a device, and what a device must be able to do.

A ``Command`` is a request, never an order that is always obeyed: a device clamps it to what the
hardware can do and says what it really applied. ``CommandResult`` carries that answer, so the
controller (and the audit log) never has to assume. Time is hourly slots, as in the planner.
"""

from __future__ import annotations

import math
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Literal

DEVICE_ID = re.compile(r"[a-z0-9][a-z0-9_.-]{0,63}")

Action = Literal["set_power", "start"]


class DeviceError(ValueError):
    """A device or fleet was described wrongly (not a refused command: those are results)."""


def check_device_id(device_id: str) -> str:
    if not isinstance(device_id, str) or not DEVICE_ID.fullmatch(device_id):
        raise DeviceError(f"device id {device_id!r}: use 1-64 of a-z, 0-9, '_', '.', '-'")
    return device_id


@dataclass(frozen=True, slots=True)
class Command:
    """``set_power``: run at ``power_kw`` until told otherwise (battery: + charge, - discharge).
    ``start``: begin the programme of a cycle appliance (it then runs to its end)."""

    device_id: str
    action: Action
    power_kw: float = 0.0

    def __post_init__(self) -> None:
        check_device_id(self.device_id)
        if self.action not in ("set_power", "start"):
            raise DeviceError(f"unknown action {self.action!r}")
        if isinstance(self.power_kw, bool) or not math.isfinite(self.power_kw):
            raise DeviceError("power_kw must be a finite number")

    @classmethod
    def power(cls, device_id: str, kw: float) -> Command:
        if isinstance(kw, bool):  # float(True) would pass as 1 kW
            raise DeviceError("power_kw must be a number, not a boolean")
        return cls(device_id, "set_power", float(kw))

    @classmethod
    def start(cls, device_id: str) -> Command:
        return cls(device_id, "start")


@dataclass(frozen=True, slots=True)
class CommandResult:
    device_id: str
    accepted: bool
    applied_kw: float | None  # what the device will really do now; None if refused
    reason: str = ""


@dataclass(frozen=True, slots=True)
class StepContext:
    """What the world does to the devices during one hourly slot."""

    tank_draw_kwh: float = 0.0  # thermal energy taken out of the hot-water tank

    def __post_init__(self) -> None:
        if not math.isfinite(self.tank_draw_kwh) or self.tank_draw_kwh < 0:
            raise DeviceError("tank_draw_kwh must be finite and not negative")


class Device(ABC):
    """One controllable thing. Implementations: simulated here, a real adapter later."""

    kind: str
    modulating: bool = False  # can run at any power up to its limit (so a command may be shrunk)

    def __init__(self, device_id: str) -> None:
        self.id = check_device_id(device_id)

    @abstractmethod
    def apply(self, command: Command) -> CommandResult: ...

    @abstractmethod
    def step(self, ctx: StepContext) -> float:
        """Advance one hour. Returns the AC energy exchanged with the house in kWh:
        positive drawn from the grid side, negative delivered to the house (battery)."""

    @abstractmethod
    def snapshot(self) -> dict[str, Any]:
        """The state a dashboard shows. Plain numbers and strings only."""

    def new_day(self) -> None:  # noqa: B027  (a device with no daily state has nothing to do)
        """A new planning day starts: put the day's state back to the household file's start."""

    def refuse(self, why: str) -> CommandResult:
        return CommandResult(self.id, False, None, why)
