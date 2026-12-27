"""Simulated devices: the same physics the planner and verifier use, behind the device interface.

Nothing here talks to hardware. Every figure the specs carry is an assumption of the catalogue
(see ``appliances/catalogue.toml``), so a result measured on these devices is a SIMULATED result.
A device clamps what it is told to what it can physically do, as the real one would.
"""

from __future__ import annotations

from typing import Any

from wattmagent.appliances.models import BatterySpec, CycleSpec, TankSpec, tank_step
from wattmagent.devices.control import Command, CommandResult, Device, StepContext
from wattmagent.devices.ev import EVSession, EVSpec

_EPS = 1e-9


class SimulatedCycle(Device):
    """Washing machine, dishwasher, dryer: a programme that runs once and cannot be paused."""

    kind = "cycle"

    def __init__(self, device_id: str, spec: CycleSpec) -> None:
        super().__init__(device_id)
        self.spec = spec
        self.state = "idle"  # idle -> running -> done
        self._k = 0

    def apply(self, command: Command) -> CommandResult:
        if command.action == "start":
            if self.state != "idle":
                return self.refuse(f"cannot start: the programme is {self.state}")
            self.state = "running"
            self._k = 0
            return CommandResult(self.id, True, self.spec.profile_kw[0])
        if command.power_kw > _EPS:
            return self.refuse("a cycle appliance runs a fixed programme: use start")
        if self.state == "running":
            return self.refuse("a running programme cannot be paused")
        return CommandResult(self.id, True, 0.0)

    def step(self, ctx: StepContext) -> float:
        if self.state != "running":
            return 0.0
        kwh = self.spec.profile_kw[self._k]
        self._k += 1
        if self._k >= self.spec.duration:
            self.state = "done"
        return kwh

    def new_day(self) -> None:
        """A finished programme can be started again. A running one is not interrupted."""
        if self.state == "done":
            self.state = "idle"
            self._k = 0

    def snapshot(self) -> dict[str, Any]:
        running = self.state == "running"
        return {
            "kind": self.kind,
            "state": self.state,
            "power_kw": self.spec.profile_kw[self._k] if running else 0.0,
            "hours_left": self.spec.duration - self._k if running else 0,
        }


class SimulatedTank(Device):
    """Electric hot-water tank. The thermostat stops the element at the ceiling temperature."""

    kind = "tank"

    def __init__(self, device_id: str, spec: TankSpec) -> None:
        super().__init__(device_id)
        self.spec = spec
        self.modulating = spec.modulating
        self.temp_c = spec.t_initial_c
        self._kw = 0.0
        self.thermostat_cut = False

    def apply(self, command: Command) -> CommandResult:
        if command.action != "set_power":
            return self.refuse("a tank is switched with set_power")
        if command.power_kw < -_EPS:
            return self.refuse("a tank cannot deliver power")
        if self.spec.modulating:
            self._kw = min(command.power_kw, self.spec.power_kw)
        else:  # an element is off or at full power
            self._kw = self.spec.power_kw if command.power_kw > _EPS else 0.0
        return CommandResult(self.id, True, self._kw)

    def step(self, ctx: StepContext) -> float:
        s = self.spec
        coasting = tank_step(s, self.temp_c, 0.0, ctx.tank_draw_kwh)
        headroom_kw = max(0.0, (s.t_max_c - coasting) * s.heat_capacity_kwh_per_k / s.efficiency)
        kw = min(self._kw, headroom_kw)
        self.thermostat_cut = kw < self._kw - _EPS
        self.temp_c = tank_step(s, self.temp_c, kw, ctx.tank_draw_kwh)
        return kw

    def new_day(self) -> None:
        self.temp_c = self.spec.t_initial_c
        self._kw = 0.0
        self.thermostat_cut = False

    def snapshot(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "temp_c": self.temp_c,
            "power_kw": self._kw,
            "thermostat_cut": self.thermostat_cut,
            "comfort_ok": self.temp_c >= self.spec.t_min_c - 1e-6,
        }


class SimulatedBattery(Device):
    """Home battery: positive power charges, negative discharges, within its limits."""

    kind = "battery"
    modulating = True

    def __init__(self, device_id: str, spec: BatterySpec) -> None:
        super().__init__(device_id)
        self.spec = spec
        self.stored_kwh = spec.soc_initial_kwh
        self._kw = 0.0

    @property
    def soc(self) -> float:
        return self.stored_kwh / self.spec.capacity_kwh

    def apply(self, command: Command) -> CommandResult:
        if command.action != "set_power":
            return self.refuse("a battery is switched with set_power")
        s = self.spec
        self._kw = min(max(command.power_kw, -s.max_discharge_kw), s.max_charge_kw)
        return CommandResult(self.id, True, self._kw)

    def step(self, ctx: StepContext) -> float:
        s = self.spec
        if self._kw >= 0:
            room = max(s.capacity_kwh - self.stored_kwh, 0.0)
            gain = min(self._kw * s.charge_efficiency, room)
            self.stored_kwh += gain
            return gain / s.charge_efficiency
        usable = max(self.stored_kwh - s.min_soc * s.capacity_kwh, 0.0)
        delivered = min(-self._kw, usable * s.discharge_efficiency)
        self.stored_kwh -= delivered / s.discharge_efficiency
        return -delivered

    def new_day(self) -> None:
        self.stored_kwh = self.spec.soc_initial_kwh
        self._kw = 0.0

    def snapshot(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "soc": self.soc,
            "stored_kwh": self.stored_kwh,
            "power_kw": self._kw,
        }


class SimulatedEV(Device):
    """An electric car behind a power-limited, lossy charger; it must be plugged in to charge."""

    kind = "ev"
    modulating = True

    def __init__(self, device_id: str, spec: EVSpec, plugged: bool = True) -> None:
        super().__init__(device_id)
        self.spec = spec
        self.session = EVSession(spec)
        self.plugged = plugged
        self._kw = 0.0

    def plug_in(self, soc: float) -> None:
        """The car arrives with ``soc`` (0..1) and is connected."""
        if not 0.0 <= soc <= 1.0:
            raise ValueError("soc must be in [0, 1]")
        self.session.stored_kwh = soc * self.spec.capacity_kwh
        self.plugged = True

    def unplug(self) -> None:
        self.plugged = False
        self._kw = 0.0

    def apply(self, command: Command) -> CommandResult:
        if command.action != "set_power":
            return self.refuse("a car is switched with set_power")
        if command.power_kw < -_EPS:
            return self.refuse("this charger cannot feed power back")
        if not self.plugged and command.power_kw > _EPS:
            return self.refuse("the car is not plugged in")
        self._kw = min(command.power_kw, self.spec.max_charge_kw)
        return CommandResult(self.id, True, self._kw)

    def step(self, ctx: StepContext) -> float:
        return self.session.charge(self._kw) if self.plugged else 0.0

    def snapshot(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "plugged": self.plugged,
            "soc": self.session.soc,
            "power_kw": self._kw if self.plugged else 0.0,
            "target_soc": self.spec.target_soc,
            "target_met": self.session.target_met,
        }
