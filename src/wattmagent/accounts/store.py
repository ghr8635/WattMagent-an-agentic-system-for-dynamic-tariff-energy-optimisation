"""SQLite storage for users, sessions and each user's household file.

One connection guarded by a lock (``check_same_thread=False``): right for one process and for a
few workers on one host sharing the file. Not for several machines (see
docs/production-checklist.md). Session tokens are stored only as SHA-256 digests, so a copy of
the database cannot be used to sign in. Times are UTC ISO-8601 text.
"""

from __future__ import annotations

import sqlite3
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    email TEXT NOT NULL UNIQUE,
    pw_hash TEXT NOT NULL,
    created TEXT NOT NULL,
    disabled INTEGER NOT NULL DEFAULT 0,
    failed INTEGER NOT NULL DEFAULT 0,
    locked_until TEXT);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created TEXT NOT NULL,
    expires TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS sessions_user ON sessions (user_id);
CREATE TABLE IF NOT EXISTS households (
    user_id TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    toml TEXT NOT NULL,
    updated TEXT NOT NULL);
"""


@dataclass(frozen=True, slots=True)
class User:
    id: str
    email: str
    pw_hash: str
    created: datetime
    disabled: bool
    failed: int
    locked_until: datetime | None


def _iso(t: datetime) -> str:
    return t.astimezone(UTC).isoformat()


def _parse(text: str | None) -> datetime | None:
    return datetime.fromisoformat(text) if text else None


class EmailTaken(Exception):
    pass


class AccountStore:
    def __init__(self, path: Path | str = ":memory:") -> None:
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path), check_same_thread=False, timeout=5.0)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock:
            self._db.execute("PRAGMA foreign_keys = ON")
            if str(path) != ":memory:":
                self._db.execute("PRAGMA journal_mode = WAL")
            self._db.executescript(_SCHEMA)

    # ---- users ------------------------------------------------------------------------------

    @staticmethod
    def _user(row: sqlite3.Row | None) -> User | None:
        if row is None:
            return None
        return User(
            row["id"],
            row["email"],
            row["pw_hash"],
            datetime.fromisoformat(row["created"]),
            bool(row["disabled"]),
            int(row["failed"]),
            _parse(row["locked_until"]),
        )

    def add_user(self, user_id: str, email: str, pw_hash: str, now: datetime) -> None:
        try:
            with self._lock, self._db:
                self._db.execute(
                    "INSERT INTO users (id, email, pw_hash, created) VALUES (?, ?, ?, ?)",
                    (user_id, email, pw_hash, _iso(now)),
                )
        except sqlite3.IntegrityError as exc:
            raise EmailTaken(email) from exc

    def by_email(self, email: str) -> User | None:
        with self._lock:
            return self._user(
                self._db.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
            )

    def by_id(self, user_id: str) -> User | None:
        with self._lock:
            return self._user(
                self._db.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            )

    def count_users(self) -> int:
        with self._lock:
            return int(self._db.execute("SELECT COUNT(*) FROM users").fetchone()[0])

    def set_password(self, user_id: str, pw_hash: str) -> None:
        with self._lock, self._db:
            self._db.execute("UPDATE users SET pw_hash = ? WHERE id = ?", (pw_hash, user_id))

    def record_failure(self, user_id: str, locked_until: datetime | None) -> int:
        """Count one failed sign-in (atomically) and optionally lock; returns the new count."""
        with self._lock, self._db:
            self._db.execute(
                "UPDATE users SET failed = failed + 1, locked_until = COALESCE(?, locked_until) "
                "WHERE id = ?",
                (_iso(locked_until) if locked_until else None, user_id),
            )
            row = self._db.execute("SELECT failed FROM users WHERE id = ?", (user_id,)).fetchone()
        return int(row[0]) if row else 0

    def clear_failures(self, user_id: str) -> None:
        with self._lock, self._db:
            self._db.execute(
                "UPDATE users SET failed = 0, locked_until = NULL WHERE id = ?", (user_id,)
            )

    def set_disabled(self, user_id: str, disabled: bool) -> None:
        with self._lock, self._db:
            self._db.execute(
                "UPDATE users SET disabled = ? WHERE id = ?", (1 if disabled else 0, user_id)
            )
            if disabled:
                self._db.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))

    def delete_user(self, user_id: str) -> None:
        with self._lock, self._db:
            self._db.execute("DELETE FROM users WHERE id = ?", (user_id,))

    # ---- sessions ---------------------------------------------------------------------------

    def add_session(self, token_hash: str, user_id: str, now: datetime, expires: datetime) -> None:
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO sessions (token_hash, user_id, created, expires) VALUES (?,?,?,?)",
                (token_hash, user_id, _iso(now), _iso(expires)),
            )

    def session_user(self, token_hash: str, now: datetime) -> User | None:
        with self._lock:
            row = self._db.execute(
                "SELECT u.* FROM sessions s JOIN users u ON u.id = s.user_id "
                "WHERE s.token_hash = ? AND s.expires > ?",
                (token_hash, _iso(now)),
            ).fetchone()
        return self._user(row)

    def end_session(self, token_hash: str) -> None:
        with self._lock, self._db:
            self._db.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))

    def end_sessions(self, user_id: str, *, keep: str | None = None) -> None:
        with self._lock, self._db:
            self._db.execute(
                "DELETE FROM sessions WHERE user_id = ? AND token_hash != ?", (user_id, keep or "")
            )

    def purge_expired(self, now: datetime) -> int:
        with self._lock, self._db:
            cur = self._db.execute("DELETE FROM sessions WHERE expires <= ?", (_iso(now),))
            return cur.rowcount

    def count_sessions(self, user_id: str) -> int:
        with self._lock:
            row = self._db.execute(
                "SELECT COUNT(*) FROM sessions WHERE user_id = ?", (user_id,)
            ).fetchone()
        return int(row[0])

    # ---- households -------------------------------------------------------------------------

    def put_household(self, user_id: str, toml: str, now: datetime) -> None:
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO households (user_id, toml, updated) VALUES (?,?,?) "
                "ON CONFLICT(user_id) DO UPDATE SET "
                "toml = excluded.toml, updated = excluded.updated",
                (user_id, toml, _iso(now)),
            )

    def get_household(self, user_id: str) -> tuple[str, datetime] | None:
        with self._lock:
            row = self._db.execute(
                "SELECT toml, updated FROM households WHERE user_id = ?", (user_id,)
            ).fetchone()
        return (row["toml"], datetime.fromisoformat(row["updated"])) if row else None

    def close(self) -> None:
        with self._lock:
            self._db.close()
