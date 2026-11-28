"""HTTP behaviour of the API. Skipped where FastAPI or httpx is not installed."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi.testclient import TestClient  # noqa: E402

from tests.unit.test_api_core import KEY, NOW, TEXT, fresh_service  # noqa: E402
from wattmagent.api.app import create_app  # noqa: E402
from wattmagent.api.ratelimit import RateLimiter  # noqa: E402
from wattmagent.api.service import CsvContextProvider, PlanService  # noqa: E402
from wattmagent.core.config import Settings  # noqa: E402
from wattmagent.safety.audit import InMemoryAuditLog  # noqa: E402

AUTH = {"X-API-Key": KEY}


def settings() -> Settings:
    return Settings(api_keys=KEY, _env_file=None)


def client(service: PlanService, limiter: RateLimiter | None = None, **kw: Any) -> TestClient:
    return TestClient(create_app(settings(), service=service, limiter=limiter), **kw)


def test_health_and_ready(tmp_path: Path) -> None:
    c = client(fresh_service(tmp_path))
    assert c.get("/healthz").json()["status"] == "ok"
    assert c.get("/readyz").json() == {"status": "ready"}


def test_not_ready_when_prices_are_missing(tmp_path: Path) -> None:
    provider = CsvContextProvider(tmp_path / "nope.csv", ZoneInfo("Europe/Berlin"))
    c = client(PlanService(provider, clock=lambda: NOW))
    r = c.get("/readyz")
    assert r.status_code == 503 and r.json()["status"] == "not_ready"


def test_plans_require_a_valid_key(tmp_path: Path) -> None:
    c = client(fresh_service(tmp_path))
    assert c.post("/v1/plans", json={"text": TEXT}).status_code == 401
    assert (
        c.post("/v1/plans", json={"text": TEXT}, headers={"X-API-Key": "wrong"}).status_code == 401
    )


def test_plan_succeeds_and_carries_a_request_id(tmp_path: Path) -> None:
    c = client(fresh_service(tmp_path))
    r = c.post("/v1/plans", json={"text": TEXT}, headers=AUTH)
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "planned" and body["decision"] == "optimised"
    assert r.headers["X-Request-ID"] == body["request_id"]


def test_inbound_request_id_is_kept_only_if_safe(tmp_path: Path) -> None:
    c = client(fresh_service(tmp_path))
    ok = c.get("/healthz", headers={"X-Request-ID": "trace-123"})
    assert ok.headers["X-Request-ID"] == "trace-123"
    bad = c.get("/healthz", headers={"X-Request-ID": "bad id with spaces"})
    assert bad.headers["X-Request-ID"] != "bad id with spaces"


@pytest.mark.parametrize("payload", [{}, {"text": ""}, {"text": "x" * 501}, {"text": "a", "x": 1}])
def test_invalid_bodies_are_rejected(tmp_path: Path, payload: dict[str, Any]) -> None:
    c = client(fresh_service(tmp_path))
    assert c.post("/v1/plans", json=payload, headers=AUTH).status_code == 422


def test_unclear_request_returns_questions(tmp_path: Path) -> None:
    c = client(fresh_service(tmp_path))
    r = c.post("/v1/plans", json={"text": "charge my car"}, headers=AUTH)
    assert r.status_code == 200 and r.json()["status"] == "needs_input"


def test_rate_limit_returns_429_with_retry_after(tmp_path: Path) -> None:
    c = client(fresh_service(tmp_path), limiter=RateLimiter(2))
    for _ in range(2):
        assert c.post("/v1/plans", json={"text": TEXT}, headers=AUTH).status_code == 200
    r = c.post("/v1/plans", json={"text": TEXT}, headers=AUTH)
    assert r.status_code == 429 and int(r.headers["Retry-After"]) >= 1


def test_idempotency_replays_instead_of_planning_twice(tmp_path: Path) -> None:
    audit = InMemoryAuditLog()
    c = client(fresh_service(tmp_path, audit))
    headers = {**AUTH, "Idempotency-Key": "booking-0001"}
    first = c.post("/v1/plans", json={"text": TEXT}, headers=headers)
    second = c.post("/v1/plans", json={"text": TEXT}, headers=headers)
    assert first.status_code == second.status_code == 200
    assert second.headers["Idempotent-Replay"] == "true"
    assert second.json() == first.json()
    assert len(audit.entries) == 1  # the agent ran once


def test_idempotency_key_reused_for_another_request_is_a_conflict(tmp_path: Path) -> None:
    c = client(fresh_service(tmp_path))
    headers = {**AUTH, "Idempotency-Key": "booking-0002"}
    assert c.post("/v1/plans", json={"text": TEXT}, headers=headers).status_code == 200
    r = c.post("/v1/plans", json={"text": "80% by 7am"}, headers=headers)
    assert r.status_code == 409


def test_malformed_idempotency_key_is_rejected(tmp_path: Path) -> None:
    c = client(fresh_service(tmp_path))
    r = c.post("/v1/plans", json={"text": TEXT}, headers={**AUTH, "Idempotency-Key": "short"})
    assert r.status_code == 422


def test_unreadable_prices_give_503(tmp_path: Path) -> None:
    provider = CsvContextProvider(tmp_path / "nope.csv", ZoneInfo("Europe/Berlin"))
    c = client(PlanService(provider, clock=lambda: NOW))
    r = c.post("/v1/plans", json={"text": TEXT}, headers=AUTH)
    assert r.status_code == 503 and "request_id" in r.json()


def test_unexpected_error_gives_500_without_details(tmp_path: Path) -> None:
    class Boom(PlanService):
        def plan(self, text: str, request_id: str, owner: str = "") -> tuple[int, dict[str, Any]]:
            raise RuntimeError("secret internals")

    base = fresh_service(tmp_path)
    c = client(Boom(base.provider, clock=lambda: NOW), raise_server_exceptions=False)
    r = c.post("/v1/plans", json={"text": TEXT}, headers=AUTH)
    assert r.status_code == 500
    assert "secret" not in r.text and r.json()["detail"] == "internal error"


def test_app_refuses_to_start_without_keys(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        create_app(Settings(api_keys="", _env_file=None), service=fresh_service(tmp_path))


# ------------------------------------------------------------------------- metrics


def scrape(c: TestClient) -> str:
    r = c.get("/metrics")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/plain")
    return r.text


def test_metrics_count_requests_by_route_template_and_outcome(tmp_path: Path) -> None:
    c = client(fresh_service(tmp_path))
    c.post("/v1/plans", json={"text": TEXT}, headers=AUTH)
    c.get("/does-not-exist/with-secret-looking-part")
    text = scrape(c)
    assert 'wattmagent_http_requests_total{method="POST",route="/v1/plans",status="200"} 1' in text
    assert 'route="unmatched",status="404"' in text
    assert "secret-looking" not in text  # request paths never become labels
    assert 'wattmagent_plan_results_total{status="planned",decision="optimised"} 1' in text
    assert "wattmagent_http_request_duration_seconds_count" in text


def test_metrics_count_auth_failures_replays_and_rate_limits(tmp_path: Path) -> None:
    c = client(fresh_service(tmp_path), limiter=RateLimiter(3))
    c.post("/v1/plans", json={"text": TEXT})  # no key: 401, not counted by the limiter
    headers = {**AUTH, "Idempotency-Key": "metrics-0001"}
    for _ in range(2):
        c.post("/v1/plans", json={"text": TEXT}, headers=headers)  # one plan, one replay
    c.post("/v1/plans", json={"text": TEXT}, headers=AUTH)  # third allowed call
    c.post("/v1/plans", json={"text": TEXT}, headers=AUTH)  # over the limit: 429
    text = scrape(c)
    assert "wattmagent_auth_failures_total 1" in text
    assert "wattmagent_idempotent_replays_total 1" in text
    assert "wattmagent_rate_limited_total 1" in text


def test_price_age_gauge_appears_once_prices_were_used(tmp_path: Path) -> None:
    sample = re.compile(r"^wattmagent_price_age_hours ", re.MULTILINE)  # a value, not HELP/TYPE
    c = client(fresh_service(tmp_path))
    assert sample.search(scrape(c)) is None
    c.get("/readyz")
    assert sample.search(scrape(c)) is not None


def test_server_errors_are_counted_as_500(tmp_path: Path) -> None:
    class Boom(PlanService):
        def plan(self, text: str, request_id: str, owner: str = "") -> tuple[int, dict[str, Any]]:
            raise RuntimeError("boom")

    base = fresh_service(tmp_path)
    c = client(Boom(base.provider, clock=lambda: NOW), raise_server_exceptions=False)
    assert c.post("/v1/plans", json={"text": TEXT}, headers=AUTH).status_code == 500
    assert 'route="/v1/plans",status="500"} 1' in scrape(c)


# ------------------------------------------------------------------------- replanning


def plan_id_of(c: TestClient) -> str:
    r = c.post("/v1/plans", json={"text": TEXT}, headers=AUTH)
    assert r.status_code == 200
    pid: str = r.json()["plan_id"]
    return pid


def test_replan_returns_a_new_version_and_what_it_replaced(tmp_path: Path) -> None:
    c = client(fresh_service(tmp_path))
    pid = plan_id_of(c)
    r = c.post(f"/v1/plans/{pid}/replan", json={"current_percent": 60}, headers=AUTH)
    assert r.status_code == 200
    body = r.json()
    assert body["plan_id"] == pid and body["version"] == 2 and body["previous"]["version"] == 1
    assert r.headers["X-Request-ID"] == body["request_id"]


def test_replan_of_an_unknown_plan_is_404(tmp_path: Path) -> None:
    c = client(fresh_service(tmp_path))
    for pid in ("0" * 32, "not-a-plan-id"):
        r = c.post(f"/v1/plans/{pid}/replan", json={"current_percent": 50}, headers=AUTH)
        assert r.status_code == 404


def test_another_key_cannot_replan_my_plan(tmp_path: Path) -> None:
    other = "o" * 20
    app = create_app(
        Settings(api_keys=f"{KEY},{other}", _env_file=None), service=fresh_service(tmp_path)
    )
    c = TestClient(app)
    pid = plan_id_of(c)
    r = c.post(
        f"/v1/plans/{pid}/replan", json={"current_percent": 50}, headers={"X-API-Key": other}
    )
    assert r.status_code == 404


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"current_percent": -1},
        {"current_percent": 101},
        {"current_percent": 50, "x": 1},
        {"current_percent": 50, "battery_percent": 120},
    ],
)
def test_replan_rejects_bad_bodies(tmp_path: Path, payload: dict[str, Any]) -> None:
    c = client(fresh_service(tmp_path))
    pid = plan_id_of(c)
    assert c.post(f"/v1/plans/{pid}/replan", json=payload, headers=AUTH).status_code == 422


def test_replan_needs_a_key(tmp_path: Path) -> None:
    c = client(fresh_service(tmp_path))
    pid = plan_id_of(c)
    assert c.post(f"/v1/plans/{pid}/replan", json={"current_percent": 50}).status_code == 401


def test_replan_is_idempotent(tmp_path: Path) -> None:
    c = client(fresh_service(tmp_path))
    pid = plan_id_of(c)
    headers = {**AUTH, "Idempotency-Key": "replan-0001"}
    first = c.post(f"/v1/plans/{pid}/replan", json={"current_percent": 60}, headers=headers)
    again = c.post(f"/v1/plans/{pid}/replan", json={"current_percent": 60}, headers=headers)
    assert again.headers["Idempotent-Replay"] == "true" and again.json() == first.json()
    assert first.json()["version"] == 2  # replayed, not replanned to version 3
    other = c.post(f"/v1/plans/{pid}/replan", json={"current_percent": 70}, headers=headers)
    assert other.status_code == 409


def test_replan_outcomes_are_counted(tmp_path: Path) -> None:
    c = client(fresh_service(tmp_path))
    pid = plan_id_of(c)
    c.post(f"/v1/plans/{pid}/replan", json={"current_percent": 60}, headers=AUTH)
    c.post(f"/v1/plans/{'0' * 32}/replan", json={"current_percent": 60}, headers=AUTH)
    text = scrape(c)
    assert 'wattmagent_replans_total{outcome="planned"} 1' in text
    assert 'wattmagent_replans_total{outcome="not_found"} 1' in text
    assert 'route="/v1/plans/{plan_id}/replan"' in text  # the template, never the id


# --- appliance requests over HTTP ---------------------------------------------------------------

HOUSEHOLD_FILE = Path(__file__).resolve().parents[2] / "config" / "households" / "example.toml"


def test_appliance_request_over_http(tmp_path: Path) -> None:
    from wattmagent.appliances.household import load_household

    svc = fresh_service(tmp_path)
    svc.household = load_household(HOUSEHOLD_FILE)
    c = client(svc)
    r = c.post("/v1/plans", json={"text": "run the washing machine by 6am"}, headers=AUTH)
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "planned" and body["explanation_source"] == "template"
    assert body["facts"]["cycles"][0]["appliance"] == "washing machine"
    assert "plan_id" not in body
    # the same request twice with one Idempotency-Key is answered once
    headers = {**AUTH, "Idempotency-Key": "appliance-key-0001"}
    first = c.post("/v1/plans", json={"text": "dishwasher by 6am"}, headers=headers)
    again = c.post("/v1/plans", json={"text": "dishwasher by 6am"}, headers=headers)
    assert first.json() == again.json()


def test_household_file_setting(tmp_path: Path) -> None:
    from tests.unit.test_api_core import write_prices
    from wattmagent.api.app import service_from_settings

    csv = tmp_path / "prices.csv"
    write_prices(csv)
    ok = Settings(
        api_keys=KEY,
        price_source="csv",
        price_csv=csv,
        household_file=HOUSEHOLD_FILE,
        _env_file=None,
    )
    assert service_from_settings(ok).household is not None
    broken = tmp_path / "broken.toml"
    broken.write_text('[[cycle]]\nappliance = "toaster"\n', encoding="utf-8")
    bad = Settings(
        api_keys=KEY, price_source="csv", price_csv=csv, household_file=broken, _env_file=None
    )
    with pytest.raises(RuntimeError, match="WATTMAGENT_HOUSEHOLD_FILE"):
        service_from_settings(bad)
    missing = Settings(
        api_keys=KEY, price_source="csv", price_csv=csv,
        household_file=tmp_path / "nope.toml", _env_file=None,
    )  # fmt: skip
    with pytest.raises(RuntimeError, match="WATTMAGENT_HOUSEHOLD_FILE"):
        service_from_settings(missing)


def test_home_assistant_settings_enable_measured_use_only_with_an_entity(tmp_path: Path) -> None:
    from tests.unit.test_api_core import write_prices
    from wattmagent.api.app import service_from_settings

    csv = tmp_path / "prices.csv"
    write_prices(csv)
    base = {"api_keys": KEY, "price_source": "csv", "price_csv": csv, "_env_file": None}
    token = "t" * 30
    # the publisher needs the URL and token; that must not switch measured use on or break start-up
    only_publisher = Settings(**base, ha_url="http://ha.local:8123", ha_token=token)
    assert service_from_settings(only_publisher).consumption is None
    assert service_from_settings(Settings(**base)).consumption is None
    both = Settings(
        **base, ha_url="http://ha.local:8123", ha_token=token, ha_energy_entity="sensor.grid_in"
    )
    assert service_from_settings(both).consumption is not None
    incomplete = Settings(**base, ha_energy_entity="sensor.grid_in")  # no URL, no token
    with pytest.raises(RuntimeError, match="Home Assistant history settings"):
        service_from_settings(incomplete)


def test_two_workers_on_one_state_file_share_idempotency_and_plans(tmp_path: Path) -> None:
    state = tmp_path / "state.sqlite3"
    cfg = Settings(api_keys=KEY, state_file=state, _env_file=None)
    audit = InMemoryAuditLog()
    worker_1 = TestClient(create_app(cfg, service=fresh_service(tmp_path, audit)))
    worker_2 = TestClient(create_app(cfg, service=fresh_service(tmp_path, audit)))
    headers = {**AUTH, "Idempotency-Key": "shared-0001"}
    first = worker_1.post("/v1/plans", json={"text": TEXT}, headers=headers)
    second = worker_2.post("/v1/plans", json={"text": TEXT}, headers=headers)
    assert first.status_code == second.status_code == 200
    assert second.headers["Idempotent-Replay"] == "true" and second.json() == first.json()
    assert len(audit.entries) == 1  # planned once, although two workers were asked
    assert state.exists()


# --- the web page and its data routes ------------------------------------------------------------


def house_service(tmp_path: Path, audit: InMemoryAuditLog | None = None) -> PlanService:
    from wattmagent.appliances.household import load_household

    svc = fresh_service(tmp_path, audit)
    svc.household = load_household(
        Path(__file__).resolve().parents[2] / "config" / "households" / "example_battery.toml"
    )
    return svc


def test_the_page_is_served_without_a_key_with_a_strict_policy(tmp_path: Path) -> None:
    c = client(fresh_service(tmp_path))
    for path, kind in (
        ("/ui", "text/html"),
        ("/ui/app.js", "javascript"),
        ("/ui/style.css", "text/css"),
    ):
        r = c.get(path)
        assert r.status_code == 200 and kind in r.headers["content-type"], path
        csp = r.headers["content-security-policy"]
        assert "default-src 'none'" in csp and "script-src 'self'" in csp
        assert "unsafe-inline" not in csp and "unsafe-eval" not in csp
        assert "frame-ancestors 'none'" in csp and r.headers["x-content-type-options"] == "nosniff"


def test_the_data_routes_need_a_key(tmp_path: Path) -> None:
    c = client(house_service(tmp_path))
    assert c.get("/v1/ui/day").status_code == 401
    assert c.get("/v1/ui/decisions").status_code == 401
    assert c.get("/v1/ui/day", headers={"X-API-Key": "wrong"}).status_code == 401


def test_the_day_route_returns_the_view_and_the_banner(tmp_path: Path) -> None:
    app = create_app(
        Settings(api_keys=KEY, ui_banner="SYNTHETIC", _env_file=None),
        service=house_service(tmp_path),
    )
    r = TestClient(app).get("/v1/ui/day", headers=AUTH)
    assert r.status_code == 200
    body = r.json()
    assert (
        body["decision"] == "optimised"
        and body["banner"] == "SYNTHETIC"
        and len(body["slots"]) == 24
    )


def test_the_day_route_refuses_what_it_cannot_show(tmp_path: Path) -> None:
    c = client(house_service(tmp_path))
    assert c.get("/v1/ui/day?day=yesterday", headers=AUTH).status_code == 422
    assert client(fresh_service(tmp_path)).get("/v1/ui/day", headers=AUTH).status_code == 404


def test_the_decisions_route_lists_recent_decisions_newest_first(tmp_path: Path) -> None:
    c = client(house_service(tmp_path, InMemoryAuditLog()))
    assert c.get("/v1/ui/decisions", headers=AUTH).json() == {"decisions": []}
    c.post("/v1/plans", json={"text": "run the dishwasher by 10pm"}, headers=AUTH)
    rows = c.get("/v1/ui/decisions?limit=5", headers=AUTH).json()["decisions"]
    assert len(rows) == 1 and rows[0]["decision"] in ("optimised", "fallback")


def test_the_data_routes_share_the_rate_limit(tmp_path: Path) -> None:
    c = client(house_service(tmp_path), limiter=RateLimiter(2))
    codes = [c.get("/v1/ui/decisions", headers=AUTH).status_code for _ in range(3)]
    assert codes == [200, 200, 429]


def test_the_consumption_route_needs_a_key_and_says_when_it_is_not_connected(
    tmp_path: Path,
) -> None:
    c = client(fresh_service(tmp_path))
    assert c.get("/v1/ui/consumption").status_code == 401
    r = c.get("/v1/ui/consumption", headers=AUTH)
    assert r.status_code == 404 and "not configured" in r.json()["detail"]


def test_the_consumption_route_returns_measured_hours_or_a_clean_502(tmp_path: Path) -> None:
    from tests.unit.test_ha_history import FakeMeter

    svc = fresh_service(tmp_path)
    svc.consumption = FakeMeter()
    body = client(svc).get("/v1/ui/consumption", headers=AUTH).json()
    assert body["hours_known"] == 18 and body["source"] == "fake meter"
    svc.consumption = FakeMeter(fail=True)
    svc._measured = None
    r = client(svc).get("/v1/ui/consumption", headers=AUTH)
    assert r.status_code == 502 and "could not be read" in r.json()["detail"]
    assert client(svc).get("/v1/ui/consumption?day=x", headers=AUTH).status_code == 422
