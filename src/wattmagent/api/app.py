"""HTTP API: plain-language charging request in, verified plan out.

Order of checks on ``POST /v1/plans``: API key, rate limit, body validation, idempotency,
then the agent. Every response carries ``X-Request-ID`` (an inbound id is kept if it is
safe, otherwise one is generated). Planning itself is in ``service.py``.

This module deliberately has no ``from __future__ import annotations``: FastAPI resolves
the annotations of the handlers defined inside ``create_app`` at definition time.
"""

import hashlib
import importlib.resources
import logging
import math
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Annotated, Any
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from wattmagent import __version__
from wattmagent.accounts.service import (
    AccountError,
    AccountService,
    summarise,
)
from wattmagent.accounts.store import AccountStore, User
from wattmagent.api.backends import IdempotencyBackend, PlanBackend, RateLimitBackend
from wattmagent.api.idempotency import IdempotencyStore, Kind, StoredResponse
from wattmagent.api.metrics import ApiMetrics
from wattmagent.api.plans import PlanStore
from wattmagent.api.ratelimit import RateLimiter
from wattmagent.api.security import KeyRing
from wattmagent.api.service import (
    ConsumptionSource,
    ContextProvider,
    CsvContextProvider,
    LiveContextProvider,
    PlanService,
    ServiceUnavailable,
)
from wattmagent.api.ui_views import UiError
from wattmagent.core.config import Settings
from wattmagent.core.errors import ReplanError
from wattmagent.core.logsetup import configure_logging
from wattmagent.graph.request import MAX_REQUEST_CHARS
from wattmagent.safety.audit import InMemoryAuditLog, JsonlAuditLog

log = logging.getLogger("wattmagent.api")

_REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_IDEMPOTENCY_KEY = re.compile(r"^[A-Za-z0-9._-]{8,128}$")
_PLAN_ID = re.compile(r"^[0-9a-f]{32}$")


class PlanRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=MAX_REQUEST_CHARS)


class ReplanRequest(BaseModel):
    """What the client knows now: the car's real charge, and optionally the battery's."""

    model_config = ConfigDict(extra="forbid")
    current_percent: float = Field(ge=0, le=100)
    battery_percent: float | None = Field(default=None, ge=0, le=100)


def service_from_settings(settings: Settings) -> PlanService:
    tz = ZoneInfo(settings.timezone)
    provider: ContextProvider
    if settings.price_source == "smard":
        from wattmagent.data.smard_live import HttpxFetch

        provider = LiveContextProvider(HttpxFetch(), tz, refresh_s=settings.price_refresh_s)
    elif settings.price_source == "csv":
        if settings.price_csv is None:
            raise RuntimeError("WATTMAGENT_PRICE_CSV is not set: no price data to plan on")
        provider = CsvContextProvider(settings.price_csv, tz)
    else:
        raise RuntimeError(f"unknown price source: {settings.price_source!r}")
    audit = JsonlAuditLog(settings.audit_log) if settings.audit_log else InMemoryAuditLog()
    llm = None
    if settings.language_backend == "llm":
        from wattmagent.llm.factory import build_client

        llm = build_client(settings)
    elif settings.language_backend != "rules":
        raise RuntimeError(f"unknown language backend: {settings.language_backend!r}")
    household = None
    if settings.household_file is not None:
        from wattmagent.appliances.catalogue import ConfigError
        from wattmagent.appliances.household import load_household

        try:
            household = load_household(settings.household_file)
        except (ConfigError, OSError) as exc:
            raise RuntimeError(f"WATTMAGENT_HOUSEHOLD_FILE cannot be used: {exc}") from exc
    plans: PlanBackend = PlanStore(settings.plan_ttl_s)
    if settings.state_file is not None:
        from wattmagent.api.sqlite_state import SqlitePlanStore

        plans = SqlitePlanStore(settings.state_file, settings.plan_ttl_s)
    consumption: ConsumptionSource | None = None
    # URL and token alone are for the publisher; only an energy entity asks for measured use
    if settings.ha_energy_entity:
        from wattmagent.integrations.ha_history import HomeAssistantHistory

        token = settings.ha_token.get_secret_value()
        try:
            consumption = HomeAssistantHistory(
                settings.ha_url, token, settings.ha_energy_entity, settings.ha_energy_unit
            )
        except ValueError as exc:
            raise RuntimeError(
                f"the Home Assistant history settings cannot be used: {exc}"
            ) from exc
    return PlanService(
        provider, audit=audit, llm=llm, store=plans, household=household, consumption=consumption
    )


UI_HEADERS = {
    # only its own files, only this server, nothing inline, nothing framed
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
        "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-cache",
}


class Credentials(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: str = Field(max_length=254)
    password: str = Field(max_length=256)


class PasswordChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    current_password: str = Field(max_length=256)
    new_password: str = Field(max_length=256)


class PasswordConfirm(BaseModel):
    model_config = ConfigDict(extra="forbid")
    password: str = Field(max_length=256)


class HouseholdBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    toml: str = Field(max_length=40_000)


@dataclass(frozen=True, slots=True)
class Principal:
    """Who is calling: a signed-in user (Bearer session) or a service holding an API key."""

    who: str  # "user:<id>" or the API key's short id; used for limits, ownership, logs
    user: User | None = None
    token: str = ""


def _user_json(u: User) -> dict[str, Any]:
    return {"id": u.id, "email": u.email, "created": u.created.isoformat()}


def create_app(
    settings: Settings | None = None,
    *,
    service: PlanService | None = None,
    limiter: RateLimitBackend | None = None,
    store: IdempotencyBackend | None = None,
    metrics: ApiMetrics | None = None,
    accounts_service: AccountService | None = None,
) -> FastAPI:
    """Build the app. Refuses to start without API keys. Tests inject ``service``."""
    cfg = settings or Settings()
    configure_logging(cfg.log_format, cfg.log_level)
    keys = KeyRing(cfg.api_key_set)  # raises if none or too short
    svc = service or service_from_settings(cfg)
    rate: RateLimitBackend
    idem: IdempotencyBackend
    if cfg.state_file is not None:
        from wattmagent.api.sqlite_state import SqliteIdempotencyStore, SqliteRateLimiter

        rate = limiter or SqliteRateLimiter(cfg.state_file, cfg.rate_limit_per_min)
        idem = store or SqliteIdempotencyStore(cfg.state_file, cfg.idempotency_ttl_s)
    else:
        rate = limiter or RateLimiter(cfg.rate_limit_per_min)
        idem = store or IdempotencyStore(cfg.idempotency_ttl_s)
    accounts = accounts_service or AccountService(
        AccountStore(cfg.accounts_file or ":memory:"),
        session_ttl=timedelta(hours=cfg.session_ttl_h),
        max_failures=cfg.max_login_failures,
        lock_s=cfg.login_lock_s,
    )
    auth_rate = RateLimiter(cfg.auth_attempts_per_min)
    meter = metrics or ApiMetrics(__version__)
    meter.price_age_fn = svc.price_age_hours

    app = FastAPI(title="WattMagent", version=__version__)

    @app.middleware("http")
    async def request_id_and_log(request: Request, call_next: Any) -> Response:
        inbound = request.headers.get("x-request-id", "")
        rid = inbound if _REQUEST_ID.match(inbound) else uuid.uuid4().hex
        request.state.request_id = rid
        started = time.monotonic()
        status = 500  # what a client sees if the app raises past every handler
        try:
            response: Response = await call_next(request)
            status = response.status_code
            response.headers["X-Request-ID"] = rid
            return response
        finally:
            elapsed = time.monotonic() - started
            route = getattr(request.scope.get("route"), "path", None) or "unmatched"
            meter.observe_request(request.method, route, status, elapsed)
            log.info(
                "request",
                extra={
                    "request_id": rid,
                    "method": request.method,
                    "path": request.url.path,
                    "status": status,
                    "duration_ms": round(elapsed * 1000),
                    "key_id": getattr(request.state, "key_id", "-"),
                },
            )

    def _limit(who: str, request: Request) -> None:
        request.state.key_id = who
        wait = rate.check(who)
        if wait > 0:
            meter.rate_limited.inc()
            raise HTTPException(
                429, "rate limit exceeded", headers={"Retry-After": str(math.ceil(wait))}
            )

    def require_principal(
        request: Request,
        x_api_key: Annotated[str | None, Header()] = None,
        authorization: Annotated[str | None, Header()] = None,
    ) -> Principal:
        """A Bearer session token if one is sent (and then only that), else an API key."""
        if authorization is not None:
            scheme, _, token = authorization.partition(" ")
            user = accounts.authenticate(token.strip()) if scheme.lower() == "bearer" else None
            if user is None:
                meter.auth_failures.inc()
                raise HTTPException(
                    401,
                    "missing, invalid or expired session",
                    headers={"WWW-Authenticate": "Bearer"},
                )
            who = f"user:{user.id}"
            _limit(who, request)
            return Principal(who, user, token.strip())
        key = keys.authenticate(x_api_key)
        if key is None:
            meter.auth_failures.inc()
            raise HTTPException(
                401, "missing or invalid credentials", headers={"WWW-Authenticate": "Bearer"}
            )
        _limit(key, request)
        return Principal(key)

    def require_key(principal: Annotated[Principal, Depends(require_principal)]) -> str:
        """Either kind of caller; the value is the id used for limits and plan ownership."""
        return principal.who

    def require_user(principal: Annotated[Principal, Depends(require_principal)]) -> Principal:
        if principal.user is None:
            raise HTTPException(403, "this needs a signed-in user, not an API key")
        return principal

    def require_admin(principal: Annotated[Principal, Depends(require_principal)]) -> Principal:
        if principal.user is not None:
            raise HTTPException(403, "this needs the service API key")
        return principal

    def throttle_auth(request: Request) -> None:
        host = request.client.host if request.client else "unknown"
        wait = auth_rate.check(f"auth:{host}")
        if wait > 0:
            meter.rate_limited.inc()
            raise HTTPException(
                429, "too many attempts, slow down", headers={"Retry-After": str(math.ceil(wait))}
            )

    def account_call(fn: Callable[[], Any]) -> Any:
        try:
            return fn()
        except AccountError as exc:
            if exc.status_code == 401:
                meter.auth_failures.inc()
            raise HTTPException(exc.status_code, str(exc)) from exc

    @app.exception_handler(ServiceUnavailable)
    async def unavailable(request: Request, exc: ServiceUnavailable) -> JSONResponse:
        return JSONResponse(
            {"detail": str(exc), "request_id": request.state.request_id}, status_code=503
        )

    @app.exception_handler(ReplanError)
    async def replan_refused(request: Request, exc: ReplanError) -> JSONResponse:
        return JSONResponse(
            {"detail": str(exc), "request_id": request.state.request_id},
            status_code=exc.status_code,
        )

    @app.exception_handler(Exception)
    async def unexpected(request: Request, exc: Exception) -> JSONResponse:
        rid = getattr(request.state, "request_id", "-")
        log.exception("unhandled error request_id=%s", rid)
        return JSONResponse(
            {"detail": "internal error", "request_id": rid},
            status_code=500,
            headers={"X-Request-ID": rid},
        )

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        """Liveness: the process is up. No dependencies are checked."""
        return {"status": "ok", "version": __version__}

    @app.get("/readyz")
    def readyz() -> JSONResponse:
        """Readiness: prices are present, fresh and cover the planning window."""
        reasons = svc.ready()
        if reasons:
            return JSONResponse({"status": "not_ready", "reasons": reasons}, status_code=503)
        return JSONResponse({"status": "ready"})

    def idempotent(
        who: str,
        key: str | None,
        fingerprint: str,
        run: Callable[[], tuple[int, dict[str, Any]]],
    ) -> JSONResponse:
        """Run ``run`` once per (caller, Idempotency-Key); a repeat gets the stored answer."""
        if key is not None and not _IDEMPOTENCY_KEY.match(key):
            raise HTTPException(
                422, "Idempotency-Key must be 8-128 characters of letters, digits, . _ -"
            )
        if key is not None:
            begun = idem.begin(who, key, fingerprint)
            if begun.kind is Kind.REPLAY and begun.stored is not None:
                meter.replays.inc()
                return JSONResponse(
                    begun.stored.body,
                    status_code=begun.stored.status_code,
                    headers={"Idempotent-Replay": "true"},
                )
            if begun.kind is Kind.CONFLICT:
                raise HTTPException(
                    409, "Idempotency-Key was already used with a different request"
                )
            if begun.kind is Kind.IN_FLIGHT:
                raise HTTPException(409, "a request with this Idempotency-Key is still running")
        try:
            status, payload = run()
        except BaseException:
            if key is not None:
                idem.abort(who, key)  # nothing was stored: the client may retry
            raise
        if key is not None:
            idem.finish(who, key, StoredResponse(status, payload))
        return JSONResponse(payload, status_code=status)

    @app.post("/v1/plans")
    def create_plan(
        body: PlanRequest,
        request: Request,
        who: Annotated[str, Depends(require_key)],
        idempotency_key: Annotated[str | None, Header()] = None,
    ) -> JSONResponse:
        def run() -> tuple[int, dict[str, Any]]:
            status, payload = svc.plan(body.text, request.state.request_id, owner=who)
            meter.plans.inc(str(payload["status"]), str(payload.get("decision") or "none"))
            return status, payload

        fingerprint = hashlib.sha256(body.text.encode("utf-8")).hexdigest()
        return idempotent(who, idempotency_key, fingerprint, run)

    @app.post("/v1/plans/{plan_id}/replan")
    def replan_plan(
        plan_id: str,
        body: ReplanRequest,
        request: Request,
        who: Annotated[str, Depends(require_key)],
        idempotency_key: Annotated[str | None, Header()] = None,
    ) -> JSONResponse:
        if not _PLAN_ID.match(plan_id):
            meter.replans.inc("not_found")
            raise HTTPException(404, "unknown or expired plan")

        def run() -> tuple[int, dict[str, Any]]:
            try:
                status, payload = svc.replan(
                    plan_id,
                    who,
                    body.current_percent,
                    body.battery_percent,
                    request.state.request_id,
                )
            except ReplanError as exc:
                meter.replans.inc("not_found" if exc.status_code == 404 else "rejected")
                raise
            meter.replans.inc("planned" if payload["status"] == "planned" else "needs_attention")
            return status, payload

        fingerprint = hashlib.sha256(
            f"{plan_id}|{body.current_percent}|{body.battery_percent}".encode()
        ).hexdigest()
        return idempotent(who, idempotency_key, fingerprint, run)

    # ---- accounts ----------------------------------------------------------------------------
    no_store = {"Cache-Control": "no-store"}

    @app.post("/v1/auth/register", status_code=201)
    def register(body: Credentials, _t: Annotated[None, Depends(throttle_auth)]) -> JSONResponse:
        """Open sign-up, only when WATTMAGENT_ALLOW_SIGNUP is true."""
        if not cfg.allow_signup:
            raise HTTPException(403, "sign-up is closed; ask the operator for an account")
        user = account_call(lambda: accounts.register(body.email, body.password))
        return JSONResponse(_user_json(user), status_code=201, headers=no_store)

    @app.post("/v1/admin/users", status_code=201)
    def admin_create_user(
        body: Credentials, _p: Annotated[Principal, Depends(require_admin)]
    ) -> JSONResponse:
        user = account_call(lambda: accounts.register(body.email, body.password))
        return JSONResponse(_user_json(user), status_code=201, headers=no_store)

    @app.post("/v1/admin/users/{user_id}/{action}")
    def admin_user_action(
        user_id: str, action: str, _p: Annotated[Principal, Depends(require_admin)]
    ) -> JSONResponse:
        if action not in ("disable", "enable") or not _PLAN_ID.match(user_id):
            raise HTTPException(404, "unknown action or user")
        account_call(lambda: accounts.set_disabled(user_id, action == "disable"))
        return JSONResponse({"user_id": user_id, "disabled": action == "disable"})

    @app.post("/v1/auth/login")
    def login(body: Credentials, _t: Annotated[None, Depends(throttle_auth)]) -> JSONResponse:
        session = account_call(lambda: accounts.login(body.email, body.password))
        return JSONResponse(
            {
                "token": session.token,
                "token_type": "Bearer",
                "expires": session.expires.isoformat(),
                "user": _user_json(session.user),
            },
            headers=no_store,
        )

    @app.post("/v1/auth/logout", status_code=204)
    def logout(p: Annotated[Principal, Depends(require_user)]) -> Response:
        accounts.logout(p.token)
        return Response(status_code=204)

    @app.get("/v1/me")
    def me(p: Annotated[Principal, Depends(require_user)]) -> JSONResponse:
        assert p.user is not None  # noqa: S101  (require_user guarantees it)
        return JSONResponse(_user_json(p.user), headers=no_store)

    @app.post("/v1/me/password", status_code=204)
    def change_password(
        body: PasswordChange, p: Annotated[Principal, Depends(require_user)]
    ) -> Response:
        assert p.user is not None  # noqa: S101
        user = p.user
        account_call(
            lambda: accounts.change_password(
                user, p.token, body.current_password, body.new_password
            )
        )
        return Response(status_code=204)

    @app.delete("/v1/me", status_code=204)
    def delete_me(
        body: PasswordConfirm, p: Annotated[Principal, Depends(require_user)]
    ) -> Response:
        assert p.user is not None  # noqa: S101
        user = p.user
        account_call(lambda: accounts.delete_account(user, body.password))
        return Response(status_code=204)

    @app.put("/v1/me/household")
    def put_household(
        body: HouseholdBody, p: Annotated[Principal, Depends(require_user)]
    ) -> JSONResponse:
        assert p.user is not None  # noqa: S101
        user = p.user
        household = account_call(lambda: accounts.set_household(user, body.toml))
        return JSONResponse({"saved": True, "household": summarise(household)})

    @app.get("/v1/me/household")
    def get_household(p: Annotated[Principal, Depends(require_user)]) -> JSONResponse:
        assert p.user is not None  # noqa: S101
        user = p.user
        text, household, updated = account_call(lambda: accounts.household(user))
        return JSONResponse(
            {"toml": text, "household": summarise(household), "updated": updated.isoformat()}
        )

    # ---- the web page: static files, no build step; data comes from the key-protected routes ----
    ui_files = {
        "": ("index.html", "text/html; charset=utf-8"),
        "/app.js": ("app.js", "text/javascript; charset=utf-8"),
        "/style.css": ("style.css", "text/css; charset=utf-8"),
    }

    def ui_asset(name: str, media_type: str) -> Response:
        body = importlib.resources.files("wattmagent.api").joinpath("ui", name).read_bytes()
        return Response(body, media_type=media_type, headers=UI_HEADERS)

    for route, (file_name, media) in ui_files.items():
        # the page itself carries no data and no key; the browser sends the key with each data call
        app.add_api_route(
            f"/ui{route}",
            (lambda n=file_name, m=media: ui_asset(n, m)),
            methods=["GET"],
            include_in_schema=False,
        )

    @app.get("/v1/ui/day")
    def ui_day(who: Annotated[str, Depends(require_key)], day: str = "today") -> JSONResponse:
        try:
            return JSONResponse({**svc.day_view(day), "banner": cfg.ui_banner})
        except UiError as exc:
            raise HTTPException(exc.status_code, str(exc)) from exc

    @app.get("/v1/ui/consumption")
    def ui_consumption(
        who: Annotated[str, Depends(require_key)], day: str = "today"
    ) -> JSONResponse:
        try:
            return JSONResponse(svc.measured_day(day))
        except UiError as exc:
            raise HTTPException(exc.status_code, str(exc)) from exc

    @app.get("/v1/ui/decisions")
    def ui_decisions(who: Annotated[str, Depends(require_key)], limit: int = 20) -> JSONResponse:
        return JSONResponse({"decisions": svc.recent_decisions(limit)})

    @app.get("/metrics")
    def metrics_endpoint() -> Response:
        """Prometheus scrape target. Keep it off the public proxy (see deploy/Caddyfile)."""
        return Response(meter.render(), media_type="text/plain; version=0.0.4; charset=utf-8")

    return app
