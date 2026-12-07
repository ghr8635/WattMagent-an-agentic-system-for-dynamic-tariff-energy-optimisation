"""The safety gate: the last check before any command reaches a device.

Whatever produced a command (optimiser, fallback, a bug, a hostile request) passes through here.
The gate never makes a plan; it only refuses or reduces. Rules:

- the kill switch (a stop file or a manual trip) lets only "power off" through;
- only listed devices can be commanded;
- power above a device's cap is reduced to the cap;
- switching a device on is limited to N times in 24 hours; switching off is never blocked;
- the household's total draw (base load plus all devices) may not exceed the grid limit:
  a command that would raise it past the limit is refused, reductions always pass.

Any command the gate lets through is still clamped again by the device itself.
"""

from __future__ import annotations

import math
from collections import defaultdict, deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path

from wattmagent.devices.control import Command

_EPS = 1e-9
_DAY = timedelta(hours=24)


@dataclass(frozen=True, slots=True)
class GateLimits:
    max_power_kw: Mapping[str, float] = field(default_factory=dict)  # per-device cap
    max_grid_kw: float | None = None  # household connection limit
    base_load_kw: float = 0.0  # other load assumed on top of the devices (conservative)
    max_starts_per_day: int = 12  # off -> on switches per device in any 24 hours
    starts_override: Mapping[str, int] = field(default_factory=dict)
    allowed_devices: frozenset[str] | None = None  # None: any device the fleet has

    def __post_init__(self) -> None:
        if self.max_grid_kw is not None and not (
            math.isfinite(self.max_grid_kw) and self.max_grid_kw > 0
        ):
            raise ValueError("max_grid_kw must be a positive number")
        if not math.isfinite(self.base_load_kw) or self.base_load_kw < 0:
            raise ValueError("base_load_kw must be a number of at least 0")
        if self.max_starts_per_day < 1 or any(v < 1 for v in self.starts_override.values()):
            raise ValueError("a start limit must allow at least one start a day")
        if any(not math.isfinite(v) or v < 0 for v in self.max_power_kw.values()):
            raise ValueError("a power cap must be a number of at least 0")

    def start_limit(self, device_id: str) -> int:
        return self.starts_override.get(device_id, self.max_starts_per_day)


class KillSwitch:
    """Engaged while the stop file exists or after ``trip``. Checked on every tick."""

    def __init__(self, stop_file: Path | None = None) -> None:
        self.stop_file = stop_file
        self._reason = ""

    def trip(self, reason: str = "tripped by hand") -> None:
        self._reason = reason

    def reset(self) -> None:
        self._reason = ""

    @property
    def engaged(self) -> bool:
        return bool(self._reason) or bool(self.stop_file and self.stop_file.exists())

    @property
    def reason(self) -> str:
        if self._reason:
            return self._reason
        return "stop file present" if self.engaged else ""


@dataclass(frozen=True, slots=True)
class Blocked:
    command: Command
    reason: str


@dataclass(frozen=True, slots=True)
class GateDecision:
    allowed: tuple[Command, ...]
    blocked: tuple[Blocked, ...]
    capped: tuple[str, ...]  # device ids whose power was reduced to a cap
    unchanged: int  # commands dropped because the device already runs at that power


class SafetyGate:
    def __init__(self, limits: GateLimits | None = None, kill: KillSwitch | None = None) -> None:
        self.limits = limits or GateLimits()
        self.kill = kill or KillSwitch()
        self._starts: dict[str, deque[datetime]] = defaultdict(deque)

    def note_start(self, device_id: str, now: datetime) -> None:
        """Record a real switch-on (call it only for commands that were applied)."""
        self._starts[device_id].append(now)

    def _starts_in_last_day(self, device_id: str, now: datetime) -> int:
        q = self._starts[device_id]
        while q and now - q[0] >= _DAY:
            q.popleft()
        return len(q)

    def review(
        self,
        commands: Sequence[Command],
        *,
        now: datetime,
        current_kw: Mapping[str, float],
        start_kw: Mapping[str, float],
    ) -> GateDecision:
        """``current_kw``: what each device draws now. ``start_kw``: what a cycle draws in the
        first hour of its programme (so a start counts against the grid limit)."""
        lim = self.limits
        killed = self.kill.engaged
        blocked: list[Blocked] = []
        capped: list[str] = []
        unchanged = 0

        # first pass: per-command rules that do not depend on the other commands
        staged: list[tuple[int, Command, float]] = []  # (plan order, command, kW it would draw)
        for i, cmd in enumerate(commands):
            dev = cmd.device_id
            if lim.allowed_devices is not None and dev not in lim.allowed_devices:
                blocked.append(Blocked(cmd, "device is not on the allowed list"))
                continue
            if cmd.action == "start":
                if killed:
                    blocked.append(Blocked(cmd, f"kill switch: {self.kill.reason}"))
                    continue
                staged.append((i, cmd, start_kw.get(dev, 0.0)))
                continue
            power = cmd.power_kw
            if killed and power > _EPS:
                blocked.append(Blocked(cmd, f"kill switch: {self.kill.reason}"))
                continue
            cap = lim.max_power_kw.get(dev)
            if cap is not None and abs(power) > cap:
                power = math.copysign(cap, power)
                cmd = replace(cmd, power_kw=power)
                capped.append(dev)
            now_kw = current_kw.get(dev, 0.0)
            if abs(power - now_kw) <= _EPS:
                unchanged += 1
                continue
            switching_on = abs(now_kw) <= _EPS and abs(power) > _EPS
            if switching_on and self._starts_in_last_day(dev, now) >= lim.start_limit(dev):
                blocked.append(Blocked(cmd, "too many switch-ons in 24 hours"))
                continue
            staged.append((i, cmd, power))

        # second pass: the grid limit. Reductions pass first, so they free room for increases.
        def is_reduction(cmd: Command, kw: float) -> bool:
            return cmd.action == "set_power" and kw <= max(current_kw.get(cmd.device_id, 0.0), 0.0)

        projected = dict(current_kw)
        passed: list[tuple[int, Command]] = []
        for i, cmd, kw in staged:
            if is_reduction(cmd, kw):
                projected[cmd.device_id] = kw
                passed.append((i, cmd))
        for i, cmd, kw in staged:
            if is_reduction(cmd, kw):
                continue
            if lim.max_grid_kw is not None:
                trial = {**projected, cmd.device_id: kw}
                total = lim.base_load_kw + sum(max(v, 0.0) for v in trial.values())
                if total > lim.max_grid_kw + _EPS:
                    blocked.append(Blocked(cmd, "would exceed the grid limit"))
                    continue
            projected[cmd.device_id] = kw
            passed.append((i, cmd))
        allowed = [cmd for _, cmd in sorted(passed, key=lambda t: t[0])]  # plan order
        return GateDecision(tuple(allowed), tuple(blocked), tuple(capped), unchanged)
