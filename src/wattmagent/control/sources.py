"""Where schedules come from: the household's day plan, and a car-charging request.

``HouseholdPlanSource`` plans the household's local calendar day once, at the first tick of the
day, on the same inputs the web page uses (heat pump and solar are left out until a verified
weather forecast exists). It does not replan during the day yet.

``EVPlanSource`` holds one charging request. At every tick it replans from the car's real charge,
so a charge that ran ahead of or behind the plan corrects itself, and it stops when the target is
reached. Both sources go through the same safety pipeline as the API (verifier, fallback, audit).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import date, datetime, timedelta

from wattmagent.api.ui_views import local_day_slots
from wattmagent.appliances.household import Household, build_day_inputs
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
        safe = plan_appliances_safely(
            inputs,
            audit=self.audit,
            request_id=f"control-{day.isoformat()}",
            now=now,
            price_problems=problems,
        )
        notes = safe.reasons[:3]
        self._schedule = appliance_schedule(
            safe.plan, starts, decision=safe.decision.value, created_at=now, notes=notes
        )
        self._day = day
        return [self._schedule]


class EVPlanSource:
    name = "ev"

    def __init__(
        self, deps: AgentDeps, soc: Callable[[], float | None], device_id: str = "ev"
    ) -> None:
        self.deps = deps
        self.soc = soc  # the car's real charge (0..1), or None when it is not plugged in
        self.device_id = device_id
        self.validated: Validated | None = None
        self._cmds: dict[datetime, Command] = {}
        self._decision = "optimised"
        self._notes: tuple[str, ...] = ()

    def submit(self, text: str, now: datetime) -> AgentResponse:
        """Take a charging request in plain words. Only a validated request is kept."""
        resp = run_agent(text, self.deps, now)
        if resp.status == "planned" and resp.validated is not None and resp.result is not None:
            self.validated = resp.validated
            self._cmds = {}
            self._store(resp, now)
        return resp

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

    def _expected_gain(self, now: datetime) -> float:
        """The charge the already-ordered command for this hour will add (share of capacity)."""
        slot = now.replace(minute=0, second=0, microsecond=0)
        cmd = self._cmds.get(slot)
        if cmd is None:
            return 0.0
        spec = self.deps.context.ev
        kw = min(cmd.power_kw, spec.max_charge_kw)
        return kw * spec.efficiency / spec.capacity_kwh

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
        v = self.validated
        if v is None:
            return []
        if now >= v.depart_at:
            self.cancel()
            return self._off(now)  # the car leaves: say "off" once, then forget the request
        soc = self.soc()
        if soc is None:
            return self._off(now)
        if soc >= v.target_soc - 1e-6:
            return self._off(now)
        # replan from the charge the car will have once this hour's ordered charging is done
        projected = min(1.0, soc + self._expected_gain(now))
        if projected < v.target_soc - 1e-6:
            try:
                resp = run_replan(v, projected, self.deps, now)
            except ReplanError:
                resp = None  # under an hour left: keep following what was already ordered
            if resp is not None:
                if resp.status != "planned" or resp.result is None:
                    raise RuntimeError(f"replan gave status {resp.status}")
                self._store(resp, now)
        return [self._build(now)]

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
