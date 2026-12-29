"""Password hashing (scrypt, standard library) and the rules a new password must meet.

A stored hash looks like ``scrypt$16384$8$1$<salt>$<hash>``: the cost parameters travel with
the hash, so they can be raised later and old hashes still verify (``needs_rehash``).
Passwords are never logged, stored or compared in plain form.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets

N, R, P = 2**14, 8, 1  # ~16 MiB, tens of milliseconds: a deliberate cost for each guess
_KEY_LEN = 32
_SALT_LEN = 16
MIN_LENGTH = 12
MAX_LENGTH = 128  # scrypt time grows with nothing here, but cap what we accept anyway

_COMMON = frozenset(
    {
        "password1234",
        "123456789012",
        "qwertyuiop12",
        "iloveyou1234",
        "administrator",
        "wattmagent123",
        "passwordpassword",
        "letmein12345",
    }
)


class WeakPassword(ValueError):
    """The password does not meet the rules; the message says which."""


def check_strength(password: str, *, email: str = "") -> None:
    if not MIN_LENGTH <= len(password) <= MAX_LENGTH:
        raise WeakPassword(f"the password must be {MIN_LENGTH} to {MAX_LENGTH} characters long")
    low = password.lower()
    if low in _COMMON or len(set(password)) < 5:
        raise WeakPassword("that password is too easy to guess")
    local = email.split("@")[0].lower()
    if local and (low == email.lower() or (len(local) >= 4 and local in low)):
        raise WeakPassword("the password must not contain your email name")


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _derive(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    return hashlib.scrypt(
        password.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=_KEY_LEN, maxmem=128 * n * r * 2
    )


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(_SALT_LEN)
    return f"scrypt${N}${R}${P}${_b64(salt)}${_b64(_derive(password, salt, N, R, P))}"


def _parse(stored: str) -> tuple[int, int, int, bytes, bytes] | None:
    parts = stored.split("$")
    if len(parts) != 6 or parts[0] != "scrypt":
        return None
    try:
        n, r, p = int(parts[1]), int(parts[2]), int(parts[3])
        salt = base64.b64decode(parts[4], validate=True)
        want = base64.b64decode(parts[5], validate=True)
    except ValueError:
        return None
    if n < 2**12 or n > 2**20 or r < 1 or r > 32 or p < 1 or p > 16 or n & (n - 1):
        return None  # a damaged or hostile record must not make the server allocate wildly
    return n, r, p, salt, want


def verify_password(password: str, stored: str) -> bool:
    parsed = _parse(stored)
    if parsed is None:
        return False
    n, r, p, salt, want = parsed
    return hmac.compare_digest(_derive(password, salt, n, r, p), want)


def needs_rehash(stored: str) -> bool:
    parsed = _parse(stored)
    return parsed is None or parsed[:3] != (N, R, P)


# Checked when the account does not exist, so "no such user" costs the same time as "wrong
# password" and a caller cannot tell the two apart by timing.
DUMMY_HASH = hash_password(secrets.token_urlsafe(16))
