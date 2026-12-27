"""Where schedules come from: the household's day plan, and a car-charging request.

``HouseholdPlanSource`` plans the household's local calendar day once, at the first tick of the
day, on the same inputs the web page uses (heat pump and solar are left out until a verified
weather forecast exists). It does not replan during the day yet.

``EVPlanSource`` holds one charging request. At every tick it replans from the car's real charge,
so a charge that ran ahead of or behind the plan corrects itself, and it stops when the target is
reached. Both sources go through the same safety pipeline as the API (verifier, fallback, audit).
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import date, datetime, timedelta

from wattmagent.api.ui_views import local_day_slots
from wattmagent.appliances.baselines import run_immediately
from wattmagent.appliances.household import Household, build_day_inputs
from wattmagent.appliances.models import AppliancePlan, DayInputs
from wattmagent.appliances.pipeline import plan_appliances_safely
from wattmagent.control.schedule import Schedule, appliance_schedule
from wattmagent.core.errors import ReplanError
from wattmagent.devices.control import Command
from wattmagent.graph.agent import AgentResponse, run_agent, run_replan
from wattmagent.graph.context import AgentContext, window_start_for
from wattmagent.graph.nodes import AgentDeps
from wattmagent.graph.validate import Validated
from wattmagent.safety.audit import AuditLog
from wattmagent.safety.freshness import PriceSnapshot, check_price_snapshot

_HOUR = timedelta(hours=1)


class HouseholdPlanSource:
    name = "household"

    def __init__(
        self,
        household: Household,
        context: Callable[[], AgentContext],
        audit: AuditLog | None = None,
    ) -> None:
        self.household = household
        self.context = context
        self.audit = audit
        self._day: date | None = None
        self._schedule: Schedule | None = None
        self.inputs: DayInputs | None = None  # what the current day was planned on

    def _plan(
        self, inputs: DayInputs, problems: list[str], now: datetime, day: date
    ) -> tuple[AppliancePlan, str, tuple[str, ...]]:
        """The day's plan, where it came from, and notes. Subclasses may plan differently."""
        safe = plan_appliances_safely(
            inputs,
            audit=self.audit,
            request_id=f"control-{day.isoformat()}",
            now=now,
            price_problems=problems,
        )
        return safe.plan, safe.decision.value, tuple(safe.reasons[:3])

    def schedules(self, now: datetime) -> list[Schedule]:
        ctx = self.context()
        day = now.astimezone(ctx.tz).date()
        if self._day == day and self._schedule is not None:
            return [self._schedule]
        starts = local_day_slots(day, ctx.tz)
        by_start = {p.start: p.eur_per_kwh for p in ctx.prices}
        prices = [by_start.get(s, 0.0) for s in starts]
        plannable = replace(self.household, heatpump=None, solar=None)
        inputs = build_day_inputs(plannable, prices, [s.astimezone(ctx.tz).hour for s in starts])
        if not inputs.jobs and inputs.tank is None and inputs.battery is None:
            raise ValueError("the household has nothing to plan")
        problems = check_price_snapshot(
            PriceSnapshot(ctx.prices, ctx.fetched_at),
            now=now,
            window_start=starts[0],
            slots=len(starts),
        )
        plan, decision, notes = self._plan(inputs, problems, now, day)
        self._schedule = appliance_schedule(
            plan, starts, decision=decision, created_at=now, notes=notes
        )
        self.inputs = inputs
        self._day = day
        return [self._schedule]


class EVPlanSource:
    name = "ev"

    def __init__(
        self,
        deps: AgentDeps | Callable[[], AgentDeps],
        soc: Callable[[], float | None],
        device_id: str = "ev",
        margin_hours: int = 1,
    ) -> None:
        # A function is asked on every use, so the prices (and the time they were fetched) are
        # the current ones. A fixed AgentDeps is only right for a short run: its prices age.
        self._deps = deps
        self.soc = soc  # the car's real charge (0..1), or None when it is not plugged in
        self.device_id = device_id
        # Plan to be ready this many hours before the departure when that is possible, so that an
        # hour the gate shrinks (or a slow charger) can still be made up. The exact departure is
        # the fallback when there is no room for a margin.
        self.margin_hours = margin_hours
        self.validated: Validated | None = None
        self._cmds: dict[datetime, Command] = {}
        self._decision = "optimised"
        self._notes: tuple[str, ...] = ()

    @property
    def deps(self) -> AgentDeps:
        return self._deps() if callable(self._deps) else self._deps

    def submit(self, text: str, now: datetime) -> AgentResponse:
        """Take a charging request in plain words. Only a validated request is kept."""
        resp = run_agent(text, self.deps, now)
        if resp.status == "planned" and resp.validated is not None and resp.result is not None:
            self.validated = resp.validated
            self._cmds = {}
            with contextlib.suppress(ReplanError):  # else keep the plan the request produced
                resp = self._replan(resp.validated, resp.validated.current_soc, now) or resp
            self._store(resp, now)
        return resp

    def _replan(self, v: Validated, soc: float, now: datetime) -> AgentResponse | None:
        """A plan that is ready ``margin_hours`` early if one exists, else the exact deadline."""
        if self.margin_hours > 0:
            early = replace(v, depart_at=v.depart_at - timedelta(hours=self.margin_hours))
            if early.depart_at >= window_start_for(now) + _HOUR:
                try:
                    resp = run_replan(early, soc, self.deps, now)
                except ReplanError:
                    resp = None
                if (
                    resp is not None
                    and resp.status == "planned"
                    and resp.result is not None
                    and (resp.facts or {}).get("request_satisfied") is not False
                ):
                    return resp
        return run_replan(v, soc, self.deps, now)

    def cancel(self) -> None:
        self.validated = None
        self._cmds = {}

    def _store(self, resp: AgentResponse, now: datetime) -> None:
        assert resp.result is not None  # noqa: S101  (callers checked)
        start = window_start_for(now)
        for i, kw in enumerate(resp.result.plan.ev_kw):
            self._cmds[start + i * _HOUR] = Command.power(self.device_id, max(kw, 0.0))
        self._decision = resp.result.decision.value
        self._notes = tuple((resp.facts or {}).get("notes", ()))[:3]

    def _off(self, now: datetime) -> list[Schedule]:
        slot = now.replace(minute=0, second=0, microsecond=0)
        return [
            Schedule(
                self.name,
                (slot,),
                ((Command.power(self.device_id, 0.0),),),
                "optimised",
                now,
                ("car target reached or car not connected",),
            )
        ]

    def schedules(self, now: datetime) -> list[Schedule]:
        """What is ordered for the car now. Replanning happens after the hour's commands are
        applied (``after_apply``), when what the charger really does is known."""
        v = self.validated
        if v is None:
            return []
        if now >= v.depart_at:
            self.cancel()
            return self._off(now)  # the car leaves: say "off" once, then forget the request
        soc = self.soc()
        if soc is None or soc >= v.target_soc - 1e-6:
            return self._off(now)
        return self._follow(v, soc, now)

    def _follow(self, v: Validated, soc: float, now: datetime) -> list[Schedule]:
        return [self._build(now)] if self._cmds else []

    def after_apply(self, now: datetime, running_kw: Mapping[str, float]) -> None:
        """Replan the remaining hours from the charge the car will have at the end of this hour,
        given the power its charger really runs at (the gate may have reduced or refused the
        order). A request that is over, or a car that is not connected, needs no new plan."""
        v = self.validated
        soc = self.soc()
        if v is None or soc is None or now >= v.depart_at or soc >= v.target_soc - 1e-6:
            return
        spec = self.deps.context.ev
        kw = min(max(running_kw.get(self.device_id, 0.0), 0.0), spec.max_charge_kw)
        projected = min(1.0, soc + kw * spec.efficiency / spec.capacity_kwh)
        if projected >= v.target_soc - 1e-6:
            return
        try:
            resp = self._replan(v, projected, now)
        except ReplanError:
            return  # under an hour left: keep following what was already ordered
        if resp is None or resp.status != "planned" or resp.result is None:
            raise RuntimeError("replan gave no plan")
        self._store(resp, now)

    def _build(self, now: datetime) -> Schedule:
        first = min(self._cmds)
        last = max(self._cmds)
        # slots with no command (the hour of the request itself) get an explicit "off"
        starts, slots = [], []
        t = first
        while t <= last:
            starts.append(t)
            slots.append((self._cmds.get(t, Command.power(self.device_id, 0.0)),))
            t += _HOUR
        end = last + _HOUR
        starts.append(end)
        slots.append((Command.power(self.device_id, 0.0),))
        return Schedule(self.name, tuple(starts), tuple(slots), self._decision, now, self._notes)


# ---- the rules the optimiser is compared against (same devices, same gate, no optimiser) ----


class BaselineHouseholdSource(HouseholdPlanSource):
    """Every cycle at the earliest start of its window, the tank on a thermostat, battery idle."""

    def _plan(
        self, inputs: DayInputs, problems: list[str], now: datetime, day: date
    ) -> tuple[AppliancePlan, str, tuple[str, ...]]:
        return run_immediately(inputs), "baseline", ()


class ImmediateEVSource(EVPlanSource):
    """Charge at full power from the moment the car is connected until the target is reached."""

    def after_apply(self, now: datetime, running_kw: Mapping[str, float]) -> None:
        return  # nothing to plan ahead

    def _follow(self, v: Validated, soc: float, now: datetime) -> list[Schedule]:
        slot = now.replace(minute=0, second=0, microsecond=0)
        kw = self.deps.context.ev.max_charge_kw
        return [
            Schedule(
                self.name,
                (slot,),
                ((Command.power(self.device_id, kw),),),
                "baseline",
                now,
                ("charging at once",),
            )
        ]
