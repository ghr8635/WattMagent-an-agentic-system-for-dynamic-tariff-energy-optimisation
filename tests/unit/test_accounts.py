"""Accounts without the web layer: hashing, sessions, lockout, per-user household."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from wattmagent.accounts.passwords import (
    DUMMY_HASH,
    WeakPassword,
    check_strength,
    hash_password,
    needs_rehash,
    verify_password,
)
from wattmagent.accounts.service import (
    MAX_HOUSEHOLD_BYTES,
    AccountService,
    AuthFailed,
    Conflict,
    InvalidInput,
    NotFound,
    normalise_email,
)
from wattmagent.accounts.store import AccountStore

T0 = datetime(2026, 3, 10, 12, 0, tzinfo=UTC)
PW = "correct horse battery"
HOUSE = Path(__file__).parents[2] / "config" / "households" / "example_battery.toml"


class Clock:
    def __init__(self) -> None:
        self.now = T0

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kw: float) -> None:
        self.now += timedelta(**kw)


def make(path: str | Path = ":memory:", **kw: object) -> tuple[AccountService, Clock]:
    clock = Clock()
    return AccountService(AccountStore(path), clock=clock, **kw), clock  # type: ignore[arg-type]


# ---- passwords ------------------------------------------------------------------------------


def test_a_hash_verifies_only_the_right_password_and_is_salted() -> None:
    h = hash_password(PW)
    assert verify_password(PW, h) and not verify_password(PW + "x", h)
    assert h != hash_password(PW)  # a fresh salt each time
    assert PW not in h


@pytest.mark.parametrize(
    "stored",
    ["", "plain", "scrypt$1$2$3", "scrypt$x$8$1$AA==$AA==", "bcrypt$16384$8$1$AA==$AA==",
     "scrypt$16384$8$1$!!!$!!!", f"scrypt${2**30}$8$1$AA==$AA==", "scrypt$16385$8$1$AA==$AA=="],
)  # fmt: skip
def test_a_damaged_or_hostile_stored_hash_never_verifies_and_never_crashes(stored: str) -> None:
    assert verify_password(PW, stored) is False
    assert needs_rehash(stored)


def test_a_hash_made_with_weaker_parameters_asks_to_be_rehashed() -> None:
    import base64
    import hashlib

    salt = b"0" * 16
    weak = hashlib.scrypt(PW.encode(), salt=salt, n=2**12, r=8, p=1, dklen=32)
    stored = (
        f"scrypt${2**12}$8$1${base64.b64encode(salt).decode()}${base64.b64encode(weak).decode()}"
    )
    assert verify_password(PW, stored) and needs_rehash(stored)
    assert not needs_rehash(hash_password(PW))


@pytest.mark.parametrize(
    ("password", "email"),
    [("short", ""), ("a" * 129, ""), ("password1234", ""), ("aaaaaaaaaaaaaa", ""),
     ("anna.mueller-2026", "anna.mueller@example.de")],
)  # fmt: skip
def test_weak_passwords_are_refused(password: str, email: str) -> None:
    with pytest.raises(WeakPassword):
        check_strength(password, email=email)


def test_a_long_passphrase_is_fine() -> None:
    check_strength("correct horse battery staple")


# ---- registration ---------------------------------------------------------------------------


def test_emails_are_normalised_and_checked() -> None:
    assert normalise_email("  Anna@Example.DE ") == "anna@example.de"
    for bad in ["", "no-at-sign", "a@b", "a b@example.de", "a@@example.de", "x" * 300 + "@a.de"]:
        with pytest.raises(InvalidInput):
            normalise_email(bad)


def test_a_second_account_with_the_same_email_is_refused_whatever_the_case() -> None:
    svc, _ = make()
    svc.register("anna@example.de", PW)
    with pytest.raises(Conflict):
        svc.register("ANNA@example.de", PW + "2")


def test_registration_rejects_a_weak_password_with_the_reason() -> None:
    svc, _ = make()
    with pytest.raises(InvalidInput, match="characters"):
        svc.register("anna@example.de", "short")


def test_the_password_is_not_stored_in_the_database(tmp_path: Path) -> None:
    db = tmp_path / "a.db"
    svc, _ = make(db)
    svc.register("anna@example.de", PW)
    svc.store.close()
    raw = sqlite3.connect(db)
    dump = "\n".join(str(r) for r in raw.execute("SELECT * FROM users"))
    assert PW not in dump and "scrypt$" in dump


# ---- sign-in and sessions -------------------------------------------------------------------


def test_sign_in_gives_a_session_that_identifies_the_user_until_it_expires() -> None:
    svc, clock = make(session_ttl=timedelta(hours=2))
    user = svc.register("anna@example.de", PW)
    s = svc.login("Anna@example.de", PW)
    assert svc.authenticate(s.token) == user and s.expires == T0 + timedelta(hours=2)
    clock.advance(hours=1, minutes=59)
    assert svc.authenticate(s.token) is not None
    clock.advance(minutes=2)
    assert svc.authenticate(s.token) is None


def test_the_token_is_stored_only_as_a_digest(tmp_path: Path) -> None:
    db = tmp_path / "a.db"
    svc, _ = make(db)
    svc.register("anna@example.de", PW)
    token = svc.login("anna@example.de", PW).token
    dump = "\n".join(str(r) for r in sqlite3.connect(db).execute("SELECT * FROM sessions"))
    assert token not in dump and len(token) >= 40


def test_two_sign_ins_give_different_tokens_and_logout_ends_only_one() -> None:
    svc, _ = make()
    svc.register("anna@example.de", PW)
    a, b = svc.login("anna@example.de", PW), svc.login("anna@example.de", PW)
    assert a.token != b.token
    svc.logout(a.token)
    assert svc.authenticate(a.token) is None and svc.authenticate(b.token) is not None


@pytest.mark.parametrize("token", [None, "", "x", "a" * 500, "' OR 1=1 --", "\x00"])
def test_junk_tokens_authenticate_nobody(token: str | None) -> None:
    svc, _ = make()
    svc.register("anna@example.de", PW)
    assert svc.authenticate(token) is None


def test_every_kind_of_failed_sign_in_gives_the_same_answer() -> None:
    svc, _ = make()
    svc.register("anna@example.de", PW)
    svc.register("bob@example.de", PW)
    svc.set_disabled(svc.store.by_email("bob@example.de").id, True)  # type: ignore[union-attr]
    answers = set()
    for email, pw in [
        ("anna@example.de", "wrong password!!"),
        ("nobody@example.de", PW),
        ("not an email", PW),
        ("bob@example.de", PW),
    ]:
        with pytest.raises(AuthFailed) as err:
            svc.login(email, pw)
        answers.add((err.value.status_code, str(err.value)))
    assert len(answers) == 1


def test_an_unknown_email_still_costs_a_password_check(monkeypatch: pytest.MonkeyPatch) -> None:
    import wattmagent.accounts.service as mod

    seen: list[str] = []
    real = mod.verify_password
    monkeypatch.setattr(mod, "verify_password", lambda p, h: seen.append(h) or real(p, h))
    svc, _ = make()
    with pytest.raises(AuthFailed):
        svc.login("nobody@example.de", PW)
    assert seen == [DUMMY_HASH]


def test_five_wrong_passwords_lock_the_account_even_for_the_right_one() -> None:
    svc, clock = make(max_failures=5, lock_s=600)
    svc.register("anna@example.de", PW)
    for _ in range(5):
        with pytest.raises(AuthFailed):
            svc.login("anna@example.de", "wrong password!!")
    with pytest.raises(AuthFailed):
        svc.login("anna@example.de", PW)  # locked: the right password does not help
    clock.advance(seconds=601)
    assert svc.login("anna@example.de", PW).token  # and the lock ends by itself


def test_a_right_password_resets_the_failure_count() -> None:
    svc, _ = make(max_failures=3)
    svc.register("anna@example.de", PW)
    for _ in range(2):
        with pytest.raises(AuthFailed):
            svc.login("anna@example.de", "wrong password!!")
    svc.login("anna@example.de", PW)
    for _ in range(2):
        with pytest.raises(AuthFailed):
            svc.login("anna@example.de", "wrong password!!")
    assert svc.login("anna@example.de", PW).token  # never reached three in a row


def test_lockout_is_per_account() -> None:
    svc, _ = make(max_failures=2)
    svc.register("anna@example.de", PW)
    svc.register("bob@example.de", PW)
    for _ in range(2):
        with pytest.raises(AuthFailed):
            svc.login("anna@example.de", "wrong password!!")
    assert svc.login("bob@example.de", PW).token


def test_disabling_a_user_ends_their_sessions_and_blocks_sign_in() -> None:
    svc, _ = make()
    user = svc.register("anna@example.de", PW)
    s = svc.login("anna@example.de", PW)
    svc.set_disabled(user.id, True)
    assert svc.authenticate(s.token) is None
    with pytest.raises(AuthFailed):
        svc.login("anna@example.de", PW)
    svc.set_disabled(user.id, False)
    assert svc.login("anna@example.de", PW).token
    with pytest.raises(NotFound):
        svc.set_disabled("0" * 32, True)


def test_too_many_open_sessions_are_cleared_rather_than_piling_up() -> None:
    svc, _ = make(max_sessions=3)
    user = svc.register("anna@example.de", PW)
    for _ in range(7):
        svc.login("anna@example.de", PW)
    assert svc.store.count_sessions(user.id) <= 3


def test_expired_sessions_are_removed_at_the_next_sign_in() -> None:
    svc, clock = make(session_ttl=timedelta(minutes=5))
    user = svc.register("anna@example.de", PW)
    svc.login("anna@example.de", PW)
    clock.advance(hours=1)
    svc.login("anna@example.de", PW)
    assert svc.store.count_sessions(user.id) == 1


# ---- password change and deletion -----------------------------------------------------------


def test_changing_the_password_ends_the_other_sessions_but_not_this_one() -> None:
    svc, _ = make()
    user = svc.register("anna@example.de", PW)
    mine, other = svc.login("anna@example.de", PW), svc.login("anna@example.de", PW)
    svc.change_password(user, mine.token, PW, "a brand new passphrase")
    assert svc.authenticate(mine.token) and svc.authenticate(other.token) is None
    with pytest.raises(AuthFailed):
        svc.login("anna@example.de", PW)
    assert svc.login("anna@example.de", "a brand new passphrase").token


def test_changing_the_password_needs_the_current_one_and_a_strong_new_one() -> None:
    svc, _ = make()
    user = svc.register("anna@example.de", PW)
    s = svc.login("anna@example.de", PW)
    with pytest.raises(AuthFailed):
        svc.change_password(user, s.token, "not the password", "a brand new passphrase")
    with pytest.raises(InvalidInput):
        svc.change_password(user, s.token, PW, "short")
    assert svc.login("anna@example.de", PW).token  # unchanged


def test_deleting_an_account_removes_sessions_and_household_and_needs_the_password() -> None:
    svc, _ = make()
    user = svc.register("anna@example.de", PW)
    s = svc.login("anna@example.de", PW)
    svc.set_household(user, HOUSE.read_text(encoding="utf-8"))
    with pytest.raises(AuthFailed):
        svc.delete_account(user, "wrong password!!")
    svc.delete_account(user, PW)
    assert svc.authenticate(s.token) is None and svc.store.get_household(user.id) is None
    assert svc.store.by_email("anna@example.de") is None


# ---- the household each user keeps ----------------------------------------------------------


def test_each_user_keeps_their_own_household() -> None:
    svc, _ = make()
    anna = svc.register("anna@example.de", PW)
    bob = svc.register("bob@example.de", PW)
    text = HOUSE.read_text(encoding="utf-8")
    svc.set_household(anna, text)
    with pytest.raises(NotFound):
        svc.household(bob)
    svc.set_household(bob, text.replace('name = "', 'name = "Bob: ', 1))
    assert svc.household(anna)[1].name != svc.household(bob)[1].name
    assert svc.household(bob)[1].name.startswith("Bob: ")


def test_saving_a_household_again_replaces_it() -> None:
    svc, clock = make()
    anna = svc.register("anna@example.de", PW)
    text = HOUSE.read_text(encoding="utf-8")
    svc.set_household(anna, text)
    clock.advance(hours=1)
    svc.set_household(anna, text.replace('name = "', 'name = "Second: ', 1))
    saved, household, updated = svc.household(anna)
    assert household.name.startswith("Second: ") and updated == clock.now and "Second" in saved


@pytest.mark.parametrize(
    "text",
    [
        "",
        "not toml [[[",
        "bogus_key = 1",
        'timezone = "Mars/Base"',
        "[" * 5000,
        "a = " + "[" * 3000,
    ],
)
def test_a_bad_household_is_refused_and_nothing_is_saved(text: str) -> None:
    svc, _ = make()
    anna = svc.register("anna@example.de", PW)
    with pytest.raises(InvalidInput):
        svc.set_household(anna, text)
    assert svc.store.get_household(anna.id) is None


def test_an_oversized_household_is_refused() -> None:
    svc, _ = make()
    anna = svc.register("anna@example.de", PW)
    with pytest.raises(InvalidInput, match="larger"):
        svc.set_household(anna, "# " + "x" * MAX_HOUSEHOLD_BYTES)


def test_accounts_survive_a_restart(tmp_path: Path) -> None:
    db = tmp_path / "accounts.db"
    svc, _ = make(db)
    svc.register("anna@example.de", PW)
    token = svc.login("anna@example.de", PW).token
    svc.store.close()
    again = AccountService(AccountStore(db), clock=lambda: T0)
    assert again.authenticate(token) is not None
    assert again.login("anna@example.de", PW).token


def test_a_user_disabled_behind_the_services_back_is_still_refused() -> None:
    svc, _ = make()
    user = svc.register("anna@example.de", PW)
    s = svc.login("anna@example.de", PW)
    svc.store._db.execute("UPDATE users SET disabled = 1 WHERE id = ?", (user.id,))
    assert svc.authenticate(s.token) is None  # the flag is checked, not only the session list


def test_disabling_at_the_store_level_ends_sessions() -> None:
    svc, _ = make()
    user = svc.register("anna@example.de", PW)
    svc.login("anna@example.de", PW)
    svc.store.set_disabled(user.id, True)
    assert svc.store.count_sessions(user.id) == 0
