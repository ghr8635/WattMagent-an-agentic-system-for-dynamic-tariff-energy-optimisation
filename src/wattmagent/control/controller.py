"""The control loop: once per tick, plan -> schedule -> gate -> devices -> audit.

``tick(now)`` is meant to be called at the start of each hour. It never raises because a plan
failed: if no plan can be had it switches everything that can be switched off (``no_plan``), and
if a plan failed but an earlier one still covers this hour it keeps following that (``stale_plan``).
A missed tick is not made up: only the commands of the slot that contains ``now`` are sent, so a
cycle whose start hour was missed stays unstarted (and the audit log says nothing was sent).
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from wattmagent.control.gate import Blocked, SafetyGate
from wattmagent.control.schedule import Schedule
from wattmagent.devices.control import Command, CommandResult
from wattmagent.devices.fleet import Fleet
from wattmagent.safety.audit import SCHEMA_VERSION, AuditLog

log = logging.getLogger(__name__)


class PlanSource(Protocol):
    name: str

    def schedules(self, now: datetime) -> Sequence[Schedule]:
        """Schedules in force at ``now`` (possibly none). May raise if no plan can be made."""
        ...


@dataclass(frozen=True, slots=True)
class TickReport:
    at: datetime
    status: str  # ok | stale_plan | no_plan | killed
    results: tuple[CommandResult, ...]
    blocked: tuple[Blocked, ...]
    unchanged: int
    notes: tuple[str, ...]


class Controller:
    def __init__(
        self,
        fleet: Fleet,
        sources: Sequence[PlanSource],
        gate: SafetyGate | None = None,
        audit: AuditLog | None = None,
    ) -> None:
        self.fleet = fleet
        self.sources = list(sources)
        self.gate = gate or SafetyGate()
        self.audit = audit
        self._last: dict[str, Sequence[Schedule]] = {}

    def tick(self, now: datetime) -> TickReport:
        if now.tzinfo is None:
            raise ValueError("now must be timezone-aware")
        notes: list[str] = []
        if self.gate.kill.engaged:
            status = "killed"
            notes.append(f"kill switch: {self.gate.kill.reason}")
            report = self._safe_off(now, status, notes)
        else:
            commands, status, failed = self._gather(now, notes)
            if failed and status == "no_plan":
                report = self._safe_off(now, status, notes)
            else:
                report = self._execute(now, commands, status, notes)
        self._audit(report)
        return report

    # ---------------------------------------------------------------- internals

    def _gather(self, now: datetime, notes: list[str]) -> tuple[list[Command], str, bool]:
        commands: list[Command] = []
        status, failed = "ok", False
        for source in self.sources:
            try:
                schedules = list(source.schedules(now))
            except Exception as exc:  # noqa: BLE001  (a failing planner must never stop the loop)
                failed = True
                log.warning("plan source %s failed: %s", source.name, type(exc).__name__)
                notes.append(f"{source.name}: no plan ({type(exc).__name__})")
                schedules = [s for s in self._last.get(source.name, ()) if s.covers(now)]
                if not schedules:
                    return [], "no_plan", True
                status = "stale_plan"
                notes.append(f"{source.name}: following the earlier plan")
            else:
                self._last[source.name] = schedules
            for schedule in schedules:
                commands.extend(schedule.commands_at(now))
                if schedule.decision != "optimised":
                    notes.append(f"{schedule.name}: {schedule.decision} plan")
        return commands, status, failed

    def _execute(
        self, now: datetime, commands: list[Command], status: str, notes: list[str]
    ) -> TickReport:
        before = self.fleet.current_kw()
        decision = self.gate.review(
            commands, now=now, current_kw=before, start_kw=self.fleet.start_kw()
        )
        results = self.fleet.apply(decision.allowed)
        for cmd, res in zip(decision.allowed, results, strict=True):
            was_off = abs(before.get(cmd.device_id, 0.0)) <= 1e-9
            if res.accepted and cmd.action == "set_power" and was_off and (res.applied_kw or 0) > 0:
                self.gate.note_start(cmd.device_id, now)
        for dev in decision.capped:
            notes.append(f"{dev}: power reduced to its cap")
        for dev in decision.fitted:
            notes.append(f"{dev}: power reduced to fit the grid limit")
        for dev in decision.yielded:
            notes.append(f"{dev}: reduced to make room for a device that cannot be shrunk")
        self._after_apply(now)
        return TickReport(
            now, status, tuple(results), decision.blocked, decision.unchanged, tuple(notes)
        )

    def _after_apply(self, now: datetime) -> None:
        """Tell sources that plan ahead what the devices are really doing now."""
        running = self.fleet.current_kw()
        for source in self.sources:
            hook = getattr(source, "after_apply", None)
            if hook is None:
                continue
            try:
                hook(now, running)
            except Exception as exc:  # noqa: BLE001  (an old plan stays in force)
                log.warning("plan source %s could not replan: %s", source.name, type(exc).__name__)

    def _safe_off(self, now: datetime, status: str, notes: list[str]) -> TickReport:
        """Switch off whatever can be switched off. This path skips the gate: it only reduces."""
        results = self.fleet.apply(self.fleet.safe_off_commands())
        running = [
            i
            for i, s in self.fleet.snapshot().items()
            if s.get("kind") == "cycle" and s.get("state") == "running"
        ]
        for i in running:
            notes.append(f"{i}: a running programme cannot be paused")
        return TickReport(now, status, tuple(results), (), 0, tuple(notes))

    def _audit(self, r: TickReport) -> None:
        if self.audit is None:
            return
        entry: dict[str, Any] = {
            "schema": SCHEMA_VERSION,
            "kind": "control",
            "at": r.at.isoformat(),
            "status": r.status,
            "applied": [
                {"device": x.device_id, "accepted": x.accepted, "kw": x.applied_kw, "why": x.reason}
                for x in r.results
            ],
            "blocked": [
                {
                    "device": b.command.device_id,
                    "action": b.command.action,
                    "kw": b.command.power_kw,
                    "why": b.reason,
                }
                for b in r.blocked
            ],
            "unchanged": r.unchanged,
            "notes": list(r.notes),
        }
        self.audit.record(entry)
