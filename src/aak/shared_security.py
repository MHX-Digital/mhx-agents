"""Optional same-host admission state for read-only MCP workers."""

from __future__ import annotations

import hmac
import json
import os
import re
import sqlite3
import stat
import time
import uuid
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Callable

_APPLICATION_ID = 0x41414B53
_VERSION = 1
_TOOLS = frozenset({
    "search_capability", "get_component", "check_duplication", "list_adrs",
    "get_adr", "get_map_status", "verify_references",
})
_DENIALS = frozenset({
    "AUTHENTICATION_REQUIRED", "AUTHENTICATION_INVALID", "AUTHENTICATION_EXPIRED",
    "AUTHENTICATION_REVOKED", "AUTHORIZATION_DENIED", "RATE_LIMITED",
})
_SCHEMA = (
    """CREATE TABLE policy (
        singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
        state_id TEXT NOT NULL,
        audit_key BLOB NOT NULL,
        rate_limit INTEGER NOT NULL CHECK (rate_limit BETWEEN 1 AND 10000),
        retention_seconds INTEGER NOT NULL CHECK (retention_seconds BETWEEN 1 AND 31536000),
        max_events INTEGER NOT NULL CHECK (max_events BETWEEN 1 AND 100000),
        last_minute INTEGER NOT NULL DEFAULT -1
    )""",
    """CREATE TABLE quota (
        principal TEXT PRIMARY KEY,
        used INTEGER NOT NULL
    ) WITHOUT ROWID""",
    """CREATE TABLE revoked (
        digest TEXT PRIMARY KEY,
        expires_at INTEGER NOT NULL
    ) WITHOUT ROWID""",
    """CREATE TABLE audit (
        sequence INTEGER PRIMARY KEY AUTOINCREMENT,
        at INTEGER NOT NULL,
        request_id TEXT NOT NULL,
        principal TEXT,
        tool TEXT NOT NULL,
        decision TEXT NOT NULL,
        code TEXT NOT NULL
    )""",
)


class SharedStateError(RuntimeError):
    """The operator state cannot safely record or authorize the decision."""


@contextmanager
def _private_directory(path: Path):
    if os.name != "posix" or path.anchor != "/" or ".." in path.parts or len(path.parts) < 3:
        raise SharedStateError("state requires an absolute path in a private directory")

    uid = os.geteuid()
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open("/", flags)
    try:
        root_uid = os.fstat(fd).st_uid
        for part in path.parts[1:-1]:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
            info = os.fstat(fd)
            mode = stat.S_IMODE(info.st_mode)
            sticky_root = info.st_uid == root_uid and bool(mode & stat.S_ISVTX)
            if info.st_uid not in {root_uid, uid} or (mode & 0o022 and not sticky_root):
                raise SharedStateError("state directory ancestry is not trusted")
        info = os.fstat(fd)
        if info.st_uid != uid or stat.S_IMODE(info.st_mode) != 0o700:
            raise SharedStateError("state directory must be owned by the worker with mode 0700")
        yield fd
    finally:
        os.close(fd)


def _check_file(parent: int, name: str, *, optional: bool = False) -> None:
    try:
        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        if optional:
            return
        raise
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
        raise SharedStateError("state files must be private, owned regular files")


class SharedSecurityState:
    def __init__(self, path: Path, *, expected_state_id: str | None = None):
        self.path = path
        self._state_id = expected_state_id

    @classmethod
    def initialize(
        cls, path: Path, *, rate_limit: int, retention_seconds: int, max_events: int,
    ) -> SharedSecurityState:
        """Provision a new store explicitly without replacing any existing file."""
        settings = ((rate_limit, 10_000), (retention_seconds, 31_536_000), (max_events, 100_000))
        if any(type(value) is not int or not 1 <= value <= cap for value, cap in settings):
            raise SharedStateError("invalid shared state policy")
        try:
            with _private_directory(path) as parent:
                for suffix in ("-journal", "-wal", "-shm"):
                    try:
                        os.stat(path.name + suffix, dir_fd=parent, follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    raise SharedStateError("unexpected existing sidecar beside new state")
                fd = os.open(
                    path.name, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=parent,
                )
                os.close(fd)
        except (OSError, ValueError) as exc:
            raise SharedStateError("could not provision shared state") from exc

        state = cls(path, expected_state_id=uuid.uuid4().hex)
        with state._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            for statement in _SCHEMA:
                db.execute(statement)
            db.execute(f"PRAGMA application_id = {_APPLICATION_ID}")
            db.execute(f"PRAGMA user_version = {_VERSION}")
            db.execute(
                "INSERT INTO policy VALUES (1, ?, ?, ?, ?, ?, -1)",
                (state._state_id, os.urandom(32), rate_limit, retention_seconds, max_events),
            )
        return state

    @contextmanager
    def _connect(self):
        try:
            with _private_directory(self.path) as parent:
                _check_file(parent, self.path.name)
                _check_file(parent, self.path.name + "-journal", optional=True)
                for suffix in ("-wal", "-shm"):
                    try:
                        os.stat(self.path.name + suffix, dir_fd=parent, follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    raise SharedStateError("unexpected SQLite sidecar")
                uri = self.path.as_uri() + "?mode=rw"
                with closing(sqlite3.connect(uri, uri=True, timeout=1.0)) as db, db:
                    db.row_factory = sqlite3.Row
                    db.execute("PRAGMA trusted_schema = OFF")
                    if db.execute("PRAGMA journal_mode").fetchone()[0] != "delete":
                        raise SharedStateError("state requires the SQLite DELETE journal mode")
                    db.execute("PRAGMA synchronous = FULL")
                    db.execute("PRAGMA secure_delete = ON")
                    yield db
        except (OSError, ValueError, OverflowError, sqlite3.Error) as exc:
            raise SharedStateError("could not use shared state") from exc

    @contextmanager
    def _transaction(self):
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if (db.execute("PRAGMA application_id").fetchone()[0] != _APPLICATION_ID
                    or db.execute("PRAGMA user_version").fetchone()[0] != _VERSION):
                raise SharedStateError("unrecognized shared state")
            policy = db.execute(
                "SELECT state_id, audit_key, rate_limit, retention_seconds, max_events, last_minute "
                "FROM policy WHERE singleton = 1"
            ).fetchone()
            if (policy is None or not isinstance(policy["state_id"], str)
                    or not re.fullmatch(r"[0-9a-f]{32}", policy["state_id"])
                    or (self._state_id is not None and self._state_id != policy["state_id"])):
                raise SharedStateError("unexpected state identity")
            if (not isinstance(policy["audit_key"], bytes) or len(policy["audit_key"]) != 32
                    or type(policy["last_minute"]) is not int
                    or any(type(policy[name]) is not int or not 1 <= policy[name] <= cap
                           for name, cap in (("rate_limit", 10_000), ("retention_seconds", 31_536_000),
                                             ("max_events", 100_000)))):
                raise SharedStateError("invalid persisted state policy")
            self._state_id = policy["state_id"]
            yield db, policy

    def record(
        self, *, now: int, request_id: str, tool: str, denial: str | None,
        principal: tuple[str, str, str] | None = None, jti: str | None = None,
        clock: Callable[[], float] | None = None, expires_at: int | None = None,
    ) -> str | None:
        """Commit both the admission decision and its bounded audit record."""
        if (not re.fullmatch(r"[0-9a-f]{32}", request_id)
                or (denial is not None and denial not in _DENIALS)
                or (denial is None and (principal is None or jti is None))):
            raise SharedStateError("invalid admission metadata")
        with self._transaction() as (db, policy):
            if clock is not None:
                now = int(clock())
            if denial is None and expires_at is not None and expires_at <= now:
                denial = "AUTHENTICATION_EXPIRED"
            if db.execute("SELECT COUNT(*) FROM audit").fetchone()[0] >= policy["max_events"]:
                raise SharedStateError("shared audit capacity exhausted")
            pseudonym = None
            if denial is None and principal is not None and jti is not None:
                encoded = json.dumps(principal, ensure_ascii=True, separators=(",", ":")).encode()
                pseudonym = hmac.digest(policy["audit_key"], encoded, "sha256").hex()
                denial = self._admission(db, policy, now, pseudonym, jti)
            db.execute(
                "INSERT INTO audit (at, request_id, principal, tool, decision, code) VALUES (?, ?, ?, ?, ?, ?)",
                (now, request_id, pseudonym, tool if isinstance(tool, str) and tool in _TOOLS else "unknown",
                 "allow" if denial is None else "deny", denial or "OK"),
            )
        return denial

    @staticmethod
    def _admission(db: sqlite3.Connection, policy: sqlite3.Row, now: int, principal: str, jti: str) -> str | None:
        digest = _revocation_digest(policy["audit_key"], jti)
        if db.execute("SELECT 1 FROM revoked WHERE digest = ? AND expires_at > ?", (digest, now)).fetchone():
            return "AUTHENTICATION_REVOKED"
        minute = now // 60
        if minute < policy["last_minute"]:
            raise SharedStateError("clock is behind the stored quota window")
        if minute > policy["last_minute"]:
            db.execute("DELETE FROM quota")
            db.execute("UPDATE policy SET last_minute = ? WHERE singleton = 1", (minute,))
        row = db.execute("SELECT used FROM quota WHERE principal = ?", (principal,)).fetchone()
        if row is not None and row["used"] >= policy["rate_limit"]:
            return "RATE_LIMITED"
        if row is None and db.execute("SELECT COUNT(*) FROM quota").fetchone()[0] >= policy["max_events"]:
            raise SharedStateError("shared quota capacity exhausted")
        db.execute(
            "INSERT INTO quota VALUES (?, 1) ON CONFLICT (principal) DO UPDATE SET used = used + 1",
            (principal,),
        )
        return None

    def inspect(self) -> dict:
        """Return policy and integrity metadata without credentials or audit contents."""
        with self._transaction() as (db, policy):
            if [row[0] for row in db.execute("PRAGMA quick_check")] != ["ok"]:
                raise SharedStateError("shared state failed SQLite integrity check")
            metadata = {
                key: policy[key] for key in ("state_id", "rate_limit", "retention_seconds", "max_events", "last_minute")
            }
            counts = db.execute("SELECT COUNT(*), MIN(at), MAX(sequence) FROM audit").fetchone()
            metadata.update(audit_events=counts[0], oldest_audit_at=counts[1], latest_retained_sequence=counts[2])
            metadata["revocations"] = db.execute("SELECT COUNT(*) FROM revoked").fetchone()[0]
            return metadata

    def prune(self, *, expected_state_id: str, now: int | None = None) -> dict[str, int]:
        """Remove only expired records from the identified operator store."""
        now = int(time.time()) if now is None else now
        with self._transaction() as (db, policy):
            if expected_state_id != policy["state_id"]:
                raise SharedStateError("prune state identity does not match")
            return {
                "audit": db.execute("DELETE FROM audit WHERE at <= ?", (now - policy["retention_seconds"],)).rowcount,
                "revoked": db.execute("DELETE FROM revoked WHERE expires_at <= ?", (now,)).rowcount,
            }

    def revoke(self, *, expected_state_id: str, jti: str, expires_at: int) -> None:
        """Retain a durable denial until all tokens with the given JTI expire."""
        if (not isinstance(jti, str) or not 1 <= len(jti) <= 256
                or type(expires_at) is not int or not 0 < expires_at < 2**63):
            raise SharedStateError("invalid revocation metadata")
        with self._transaction() as (db, policy):
            if expected_state_id != policy["state_id"]:
                raise SharedStateError("revocation state identity does not match")
            digest = _revocation_digest(policy["audit_key"], jti)
            exists = db.execute("SELECT 1 FROM revoked WHERE digest = ?", (digest,)).fetchone()
            if not exists and db.execute("SELECT COUNT(*) FROM revoked").fetchone()[0] >= policy["max_events"]:
                raise SharedStateError("shared revocation capacity exhausted")
            db.execute(
                "INSERT INTO revoked VALUES (?, ?) ON CONFLICT (digest) DO UPDATE SET "
                "expires_at = MAX(expires_at, excluded.expires_at)",
                (digest, expires_at),
            )


def _revocation_digest(key: bytes, jti: str) -> str:
    return hmac.digest(key, b"revoke\0" + jti.encode(), "sha256").hex()
