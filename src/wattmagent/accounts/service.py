"""Accounts: register, sign in, sessions, password change, one household file per user.

Rules this module keeps:
- A failed sign-in says only "invalid email or password", whether the email exists, the password
  is wrong, the account is locked or disabled. The reason goes to the log, never to the caller.
- An unknown email costs one password check against a dummy hash, so timing does not tell.
- After ``max_failures`` wrong passwords in a row an account is locked for ``lock_s`` seconds,
  even against the right password. A right password before that resets the count.
- A session token is 256 random bits; only its SHA-256 is stored. It expires after ``ttl``.
- Changing the password ends every other session. Disabling or deleting a user ends all.
"""

from __future__ import annotations

import hashlib
import logging
import re
import secrets
import tomllib
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from wattmagent.accounts.passwords import (
    DUMMY_HASH,
    WeakPassword,
    check_strength,
    hash_password,
    needs_rehash,
    verify_password,
)
from wattmagent.accounts.store import AccountStore, EmailTaken, User
from wattmagent.appliances.catalogue import ConfigError
from wattmagent.appliances.household import Household, parse_household

log = logging.getLogger(__name__)

MAX_HOUSEHOLD_BYTES = 32_768
_EMAIL = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,189}\.[^@\s.]{2,63}$")
GENERIC_FAILURE = "invalid email or password"


class AccountError(Exception):
    """A request the caller can fix; ``status_code`` is the HTTP status to answer with."""

    status_code = 400


class InvalidInput(AccountError):
    status_code = 422


class AuthFailed(AccountError):
    status_code = 401

    def __init__(self, message: str = GENERIC_FAILURE) -> None:
        super().__init__(message)


class Conflict(AccountError):
    status_code = 409


class NotFound(AccountError):
    status_code = 404


@dataclass(frozen=True, slots=True)
class Session:
    token: str  # shown once, at sign-in; only its digest is kept
    expires: datetime
    user: User


def normalise_email(email: str) -> str:
    cleaned = email.strip().lower()
    if len(cleaned) > 254 or not _EMAIL.match(cleaned):
        raise InvalidInput("that does not look like an email address")
    return cleaned


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class AccountService:
    def __init__(
        self,
        store: AccountStore,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        session_ttl: timedelta = timedelta(hours=12),
        max_failures: int = 5,
        lock_s: int = 900,
        max_sessions: int = 10,
    ) -> None:
        self.store = store
        self._clock = clock
        self.ttl = session_ttl
        self.max_failures = max_failures
        self.lock = timedelta(seconds=lock_s)
        self.max_sessions = max_sessions

    # ---- registration and sign-in -------------------------------------------------------------

    def register(self, email: str, password: str) -> User:
        addr = normalise_email(email)
        try:
            check_strength(password, email=addr)
        except WeakPassword as exc:
            raise InvalidInput(str(exc)) from exc
        user_id = uuid.uuid4().hex
        try:
            self.store.add_user(user_id, addr, hash_password(password), self._clock())
        except EmailTaken as exc:
            raise Conflict("an account with that email already exists") from exc
        log.info("account created", extra={"user_id": user_id})
        user = self.store.by_id(user_id)
        assert user is not None  # noqa: S101  (just inserted)
        return user

    def login(self, email: str, password: str) -> Session:
        now = self._clock()
        try:
            addr = normalise_email(email)
        except InvalidInput:
            verify_password(password, DUMMY_HASH)
            raise AuthFailed() from None
        user = self.store.by_email(addr)
        if user is None:
            verify_password(password, DUMMY_HASH)
            log.info("sign-in refused", extra={"reason": "unknown email"})
            raise AuthFailed()
        locked = user.locked_until is not None and user.locked_until > now
        ok = verify_password(password, user.pw_hash)  # always checked: same time either way
        if user.disabled or locked:
            log.info(
                "sign-in refused",
                extra={"user_id": user.id, "reason": "disabled" if user.disabled else "locked"},
            )
            raise AuthFailed()
        if not ok:
            lock_until = now + self.lock if user.failed + 1 >= self.max_failures else None
            self.store.record_failure(user.id, lock_until)
            log.info(
                "sign-in refused",
                extra={"user_id": user.id, "reason": "wrong password", "locking": bool(lock_until)},
            )
            raise AuthFailed()
        self.store.clear_failures(user.id)
        if needs_rehash(user.pw_hash):
            self.store.set_password(user.id, hash_password(password))
        return self._open_session(user, now)

    def _open_session(self, user: User, now: datetime) -> Session:
        self.store.purge_expired(now)
        if self.store.count_sessions(user.id) >= self.max_sessions:
            # sign-ins pile up (forgotten browsers): end them all rather than refuse the owner
            self.store.end_sessions(user.id)
        token = secrets.token_urlsafe(32)
        expires = now + self.ttl
        self.store.add_session(_digest(token), user.id, now, expires)
        log.info("signed in", extra={"user_id": user.id})
        return Session(token, expires, user)

    # ---- who is calling -----------------------------------------------------------------------

    def authenticate(self, token: str | None) -> User | None:
        """The user a session token belongs to, or None (unknown, expired, user disabled)."""
        if not token or len(token) > 200:
            return None
        user = self.store.session_user(_digest(token), self._clock())
        return None if user is None or user.disabled else user

    def logout(self, token: str) -> None:
        self.store.end_session(_digest(token))

    # ---- account changes ----------------------------------------------------------------------

    def change_password(self, user: User, token: str, current: str, new: str) -> None:
        fresh = self.store.by_id(user.id)
        if fresh is None or not verify_password(current, fresh.pw_hash):
            raise AuthFailed("the current password is wrong")
        try:
            check_strength(new, email=fresh.email)
        except WeakPassword as exc:
            raise InvalidInput(str(exc)) from exc
        self.store.set_password(user.id, hash_password(new))
        self.store.end_sessions(user.id, keep=_digest(token))  # everything but this sign-in
        log.info("password changed", extra={"user_id": user.id})

    def delete_account(self, user: User, password: str) -> None:
        fresh = self.store.by_id(user.id)
        if fresh is None or not verify_password(password, fresh.pw_hash):
            raise AuthFailed("the password is wrong")
        self.store.delete_user(user.id)  # sessions and household go with it
        log.info("account deleted", extra={"user_id": user.id})

    def set_disabled(self, user_id: str, disabled: bool) -> None:
        if self.store.by_id(user_id) is None:
            raise NotFound("no such user")
        self.store.set_disabled(user_id, disabled)

    # ---- the household each user keeps --------------------------------------------------------

    def set_household(self, user: User, toml_text: str) -> Household:
        """Keep a household file after checking it with the same parser the planner uses."""
        if len(toml_text.encode("utf-8")) > MAX_HOUSEHOLD_BYTES:
            raise InvalidInput(f"the household file is larger than {MAX_HOUSEHOLD_BYTES} bytes")
        household = parse_household_text(toml_text)
        self.store.put_household(user.id, toml_text, self._clock())
        return household

    def household(self, user: User) -> tuple[str, Household, datetime]:
        found = self.store.get_household(user.id)
        if found is None:
            raise NotFound("no household has been saved yet")
        text, updated = found
        return text, parse_household_text(text), updated


def parse_household_text(text: str) -> Household:
    try:
        raw: dict[str, Any] = tomllib.loads(text)
    except (tomllib.TOMLDecodeError, RecursionError) as exc:
        raise InvalidInput(f"not valid TOML: {exc}") from exc
    try:
        household = parse_household(raw)
    except ConfigError as exc:
        raise InvalidInput(str(exc)) from exc
    if not (
        household.cycles
        or household.tank
        or household.battery
        or household.heatpump
        or household.solar
    ):
        raise InvalidInput("the household lists no devices to control")
    return household


def summarise(h: Household) -> dict[str, Any]:
    return {
        "name": h.name,
        "timezone": h.timezone,
        "cycle_appliances": [c.name for c in h.cycles],
        "hot_water_tank": h.tank is not None,
        "battery": h.battery is not None,
        "heat_pump": h.heatpump is not None,
        "solar": h.solar is not None,
        "max_grid_kw": h.max_grid_kw,
    }
