"""Accounts over HTTP: sign-up rules, bearer sessions, isolation between users, rate limits."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi.testclient import TestClient  # noqa: E402

from tests.unit.test_api_core import KEY, TEXT, fresh_service  # noqa: E402
from wattmagent.api.app import create_app  # noqa: E402
from wattmagent.core.config import Settings  # noqa: E402

HOUSE = (Path(__file__).parents[2] / "config" / "households" / "example_battery.toml").read_text(
    encoding="utf-8"
)
PW = "correct horse battery"
ADMIN = {"X-API-Key": KEY}


def app_client(tmp_path: Path, **cfg: Any) -> TestClient:
    s = Settings(api_keys=KEY, _env_file=None, rate_limit_per_min=1000, **cfg)  # type: ignore[call-arg]
    return TestClient(create_app(s, service=fresh_service(tmp_path)))


def make_user(c: TestClient, email: str = "anna@example.de", pw: str = PW) -> dict[str, str]:
    assert (
        c.post("/v1/admin/users", json={"email": email, "password": pw}, headers=ADMIN).status_code
        == 201
    )
    r = c.post("/v1/auth/login", json={"email": email, "password": pw})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def test_sign_up_is_closed_by_default_and_open_when_enabled(tmp_path: Path) -> None:
    c = app_client(tmp_path)
    body = {"email": "anna@example.de", "password": PW}
    assert c.post("/v1/auth/register", json=body).status_code == 403
    open_ = app_client(tmp_path, allow_signup=True)
    r = open_.post("/v1/auth/register", json=body)
    assert r.status_code == 201 and r.json()["email"] == "anna@example.de"
    assert "password" not in r.text and "pw_hash" not in r.text
    assert open_.post("/v1/auth/register", json=body).status_code == 409


def test_only_the_service_key_can_create_users(tmp_path: Path) -> None:
    c = app_client(tmp_path)
    body = {"email": "anna@example.de", "password": PW}
    assert c.post("/v1/admin/users", json=body).status_code == 401
    assert c.post("/v1/admin/users", json=body, headers={"X-API-Key": "x" * 20}).status_code == 401
    assert c.post("/v1/admin/users", json=body, headers=ADMIN).status_code == 201
    user = make_user(c, "bob@example.de")
    assert (
        c.post("/v1/admin/users", json=body, headers=user).status_code == 403
    )  # a user is no admin


def test_login_returns_a_token_that_opens_me_and_logout_closes_it(tmp_path: Path) -> None:
    c = app_client(tmp_path)
    h = make_user(c)
    me = c.get("/v1/me", headers=h)
    assert me.status_code == 200 and me.json()["email"] == "anna@example.de"
    assert me.headers["cache-control"] == "no-store"
    assert c.post("/v1/auth/logout", headers=h).status_code == 204
    assert c.get("/v1/me", headers=h).status_code == 401


def test_wrong_credentials_all_look_the_same(tmp_path: Path) -> None:
    c = app_client(tmp_path)
    make_user(c)
    seen = set()
    for body in [
        {"email": "anna@example.de", "password": "wrong password!!"},
        {"email": "nobody@example.de", "password": PW},
        {"email": "garbage", "password": PW},
    ]:
        r = c.post("/v1/auth/login", json=body)
        seen.add((r.status_code, r.json()["detail"]))
    assert seen == {(401, "invalid email or password")}


def test_unknown_fields_and_oversized_input_are_rejected(tmp_path: Path) -> None:
    c = app_client(tmp_path)
    assert (
        c.post(
            "/v1/auth/login", json={"email": "a@b.de", "password": PW, "admin": True}
        ).status_code
        == 422
    )
    assert (
        c.post("/v1/auth/login", json={"email": "a@b.de", "password": "x" * 10_000}).status_code
        == 422
    )


@pytest.mark.parametrize(
    "header",
    ["Bearer", "Bearer ", "Bearer nonsense", "Basic abc", "bearer " + "a" * 500, "Token abc"],
)
def test_bad_authorization_headers_get_401_even_with_a_good_api_key(
    tmp_path: Path, header: str
) -> None:
    c = app_client(tmp_path)
    r = c.post("/v1/plans", json={"text": TEXT}, headers={"Authorization": header, **ADMIN})
    assert r.status_code == 401  # a bad session is not rescued by a key sent alongside


def test_session_routes_refuse_an_api_key(tmp_path: Path) -> None:
    c = app_client(tmp_path)
    for method, path in [
        ("get", "/v1/me"),
        ("get", "/v1/me/household"),
        ("post", "/v1/auth/logout"),
    ]:
        assert getattr(c, method)(path, headers=ADMIN).status_code == 403


def test_a_user_can_plan_and_the_plan_is_theirs_alone(tmp_path: Path) -> None:
    c = app_client(tmp_path)
    anna, bob = make_user(c), make_user(c, "bob@example.de")
    r = c.post("/v1/plans", json={"text": TEXT}, headers=anna)
    assert r.status_code == 200 and r.json()["status"] == "planned"
    plan_id = r.json()["plan_id"]
    own = c.post(f"/v1/plans/{plan_id}/replan", json={"current_percent": 50}, headers=anna)
    assert own.status_code == 200
    other = c.post(f"/v1/plans/{plan_id}/replan", json={"current_percent": 50}, headers=bob)
    assert other.status_code == 404  # same answer as for a plan that never existed
    service = c.post(f"/v1/plans/{plan_id}/replan", json={"current_percent": 50}, headers=ADMIN)
    assert service.status_code == 404  # an API key does not see user plans either


def test_idempotency_keys_are_per_user(tmp_path: Path) -> None:
    c = app_client(tmp_path)
    anna, bob = make_user(c), make_user(c, "bob@example.de")
    repeat = {"Idempotency-Key": "-".join(["retry"] * 3)}  # built, so no secret-like literal
    a = c.post("/v1/plans", json={"text": TEXT}, headers={**anna, **repeat})
    b = c.post("/v1/plans", json={"text": TEXT}, headers={**bob, **repeat})
    assert a.json()["plan_id"] != b.json()["plan_id"] and "idempotent-replay" not in b.headers


def test_the_household_is_saved_per_user_and_validated(tmp_path: Path) -> None:
    c = app_client(tmp_path)
    anna, bob = make_user(c), make_user(c, "bob@example.de")
    assert c.get("/v1/me/household", headers=anna).status_code == 404
    put = c.put("/v1/me/household", json={"toml": HOUSE}, headers=anna)
    assert put.status_code == 200 and put.json()["household"]["battery"] is True
    got = c.get("/v1/me/household", headers=anna).json()
    assert got["toml"] == HOUSE and got["household"]["cycle_appliances"]
    assert c.get("/v1/me/household", headers=bob).status_code == 404  # bob sees nothing of anna's
    bad = c.put("/v1/me/household", json={"toml": "bogus = 1"}, headers=anna)
    assert bad.status_code == 422 and "unknown key" in bad.json()["detail"]
    assert c.get("/v1/me/household", headers=anna).json()["toml"] == HOUSE  # unchanged


def test_changing_the_password_over_http_ends_the_other_session(tmp_path: Path) -> None:
    c = app_client(tmp_path)
    first = make_user(c)
    second = {
        "Authorization": "Bearer "
        + c.post("/v1/auth/login", json={"email": "anna@example.de", "password": PW}).json()[
            "token"
        ]
    }
    new = "another long passphrase"
    r = c.post("/v1/me/password", json={"current_password": PW, "new_password": new}, headers=first)
    assert r.status_code == 204
    assert c.get("/v1/me", headers=first).status_code == 200
    assert c.get("/v1/me", headers=second).status_code == 401
    assert (
        c.post("/v1/auth/login", json={"email": "anna@example.de", "password": new}).status_code
        == 200
    )


def test_deleting_the_account_over_http(tmp_path: Path) -> None:
    c = app_client(tmp_path)
    h = make_user(c)
    assert (
        c.request("DELETE", "/v1/me", json={"password": "nope nope nope"}, headers=h).status_code
        == 401
    )
    assert c.request("DELETE", "/v1/me", json={"password": PW}, headers=h).status_code == 204
    assert c.get("/v1/me", headers=h).status_code == 401
    assert (
        c.post("/v1/auth/login", json={"email": "anna@example.de", "password": PW}).status_code
        == 401
    )


def test_an_admin_can_disable_and_enable_a_user(tmp_path: Path) -> None:
    c = app_client(tmp_path)
    h = make_user(c)
    uid = c.get("/v1/me", headers=h).json()["id"]
    assert c.post(f"/v1/admin/users/{uid}/disable", headers=ADMIN).status_code == 200
    assert c.get("/v1/me", headers=h).status_code == 401
    assert c.post(f"/v1/admin/users/{uid}/enable", headers=ADMIN).status_code == 200
    assert (
        c.post("/v1/auth/login", json={"email": "anna@example.de", "password": PW}).status_code
        == 200
    )
    assert c.post(f"/v1/admin/users/{uid}/explode", headers=ADMIN).status_code == 404
    assert c.post("/v1/admin/users/../disable", headers=ADMIN).status_code in (404, 405)
    assert c.post(f"/v1/admin/users/{'0' * 32}/disable", headers=ADMIN).status_code == 404
    fresh = make_user(c, "bob@example.de")
    assert c.post(f"/v1/admin/users/{uid}/disable", headers=fresh).status_code == 403


def test_repeated_wrong_passwords_lock_the_account_over_http(tmp_path: Path) -> None:
    c = app_client(tmp_path, max_login_failures=3, auth_attempts_per_min=1000)
    make_user(c)
    for _ in range(3):
        assert (
            c.post(
                "/v1/auth/login", json={"email": "anna@example.de", "password": "wrong password!!"}
            ).status_code
            == 401
        )
    assert (
        c.post("/v1/auth/login", json={"email": "anna@example.de", "password": PW}).status_code
        == 401
    )


def test_sign_in_attempts_are_rate_limited_per_address(tmp_path: Path) -> None:
    c = app_client(tmp_path, auth_attempts_per_min=3)
    codes = [
        c.post("/v1/auth/login", json={"email": "a@example.de", "password": "x" * 12}).status_code
        for _ in range(5)
    ]
    assert codes[:3] == [401, 401, 401] and codes[3:] == [429, 429]
    r = c.post("/v1/auth/login", json={"email": "a@example.de", "password": "x" * 12})
    assert int(r.headers["retry-after"]) >= 1


def test_the_openapi_schema_does_not_expose_secrets_in_examples(tmp_path: Path) -> None:
    c = app_client(tmp_path)
    assert PW not in c.get("/openapi.json").text


def test_accounts_in_a_file_survive_a_new_app(tmp_path: Path) -> None:
    db = tmp_path / "accounts.db"
    c = app_client(tmp_path, accounts_file=db)
    h = make_user(c)
    again = app_client(tmp_path, accounts_file=db)
    assert again.get("/v1/me", headers=h).status_code == 200


def test_only_the_bearer_scheme_carries_a_session(tmp_path: Path) -> None:
    c = app_client(tmp_path)
    token = make_user(c)["Authorization"].split(" ")[1]
    assert c.get("/v1/me", headers={"Authorization": f"Basic {token}"}).status_code == 401
    assert c.get("/v1/me", headers={"Authorization": f"Token {token}"}).status_code == 401
    assert c.get("/v1/me", headers={"Authorization": f"bearer {token}"}).status_code == 200


def test_signed_in_users_are_rate_limited_per_user(tmp_path: Path) -> None:
    s = Settings(api_keys=KEY, _env_file=None, rate_limit_per_min=3)  # type: ignore[call-arg]
    c = TestClient(create_app(s, service=fresh_service(tmp_path)))
    assert (
        c.post(
            "/v1/admin/users", json={"email": "a@example.de", "password": PW}, headers=ADMIN
        ).status_code
        == 201
    )
    token = c.post("/v1/auth/login", json={"email": "a@example.de", "password": PW}).json()["token"]
    h = {"Authorization": f"Bearer {token}"}
    codes = [c.get("/v1/me", headers=h).status_code for _ in range(5)]
    assert codes[:3] == [200, 200, 200] and codes[3:] == [429, 429]
