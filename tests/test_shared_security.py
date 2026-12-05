import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing, contextmanager
from pathlib import Path

import pytest

from aak.security import SecurityBoundary, issue_token

KEY = b"fictional-local-test-material"
PREVIOUS_KEY = b"fictional-previous-test-material"
NOW = 1_800_000_000
TOOL = "get_map_status"
PROJECT = "example/catalog"
TENANT = "tenant-example"


def _token(*, subject="reader-a", jti="opaque-id-a", kid="current", project=PROJECT, tenant=TENANT,
           expires_at=NOW + 3600):
    return issue_token(kid, KEY if kid == "current" else PREVIOUS_KEY, {
        "sub": subject, "project": project, "tenant": tenant, "role": "reader",
        "tools": [TOOL], "exp": expires_at, "jti": jti,
    })


def _authorize(boundary, token, *, project=PROJECT, tenant=TENANT, tool=TOOL):
    return boundary.authorize(
        token=token, tool=tool, project=project, tenant=tenant, correlation_id="caller-supplied-0001",
    )


def _environment(monkeypatch, path):
    keys = {"current": KEY.decode(), "previous": PREVIOUS_KEY.decode()}
    monkeypatch.setenv("AAK_MCP_AUTH_KEYS", json.dumps(keys))
    monkeypatch.setenv("AAK_MCP_SHARED_STATE", str(path))
    monkeypatch.setenv("AAK_MCP_BOUND_SUBJECT", "reader-a")
    monkeypatch.delenv("AAK_MCP_SHARED_STATE_ID", raising=False)
    monkeypatch.delenv("AAK_MCP_AUDIT_PATH", raising=False)
    monkeypatch.delenv("AAK_MCP_REVOKED_JTIS", raising=False)


def _boundary(tmp_path, *, now=NOW):
    boundary = SecurityBoundary.from_environment(tmp_path / "checkout")
    boundary._clock = lambda: now
    return boundary


def _outcome(boundary, token, **scope):
    claims, _, error = _authorize(boundary, token, **scope)
    if error is not None:
        assert claims is None
        return error["error"]["code"]
    assert claims is not None
    return "OK"


def _state(tmp_path, monkeypatch, *, limit=3, retention=60, capacity=40):
    from aak.shared_security import SharedSecurityState

    if os.name != "posix":
        pytest.skip("shared security state requires POSIX file ownership and permissions")
    path = tmp_path / "security.sqlite3"
    store = SharedSecurityState.initialize(
        path, rate_limit=limit, retention_seconds=retention, max_events=capacity,
    )
    _environment(monkeypatch, path)
    monkeypatch.setenv("AAK_MCP_SHARED_STATE_ID", store.inspect()["state_id"])
    return path, store


def _audit(path):
    with closing(sqlite3.connect(path)) as db:
        return db.execute(
            "SELECT sequence, at, request_id, principal, tool, decision, code FROM audit ORDER BY sequence"
        ).fetchall()


_WORKER = """
import json
import os
import sys
from pathlib import Path
from aak.security import SecurityBoundary

request = json.loads(sys.stdin.readline())
boundary = SecurityBoundary.from_environment(Path(request["repo"]))
boundary._clock = lambda: request["now"]
claims, request_id, error = boundary.authorize(
    token=request["token"], tool="get_map_status", project="example/catalog",
    tenant="tenant-example", correlation_id="client-selected-1234",
)
print(json.dumps([error["error"]["code"] if error else "OK", request_id]))
"""


def _workers(tmp_path, cases, *, now=NOW):
    workers = []
    try:
        for bound_subject, token in cases:
            env = {**os.environ, "AAK_MCP_BOUND_SUBJECT": bound_subject}
            env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
            process = subprocess.Popen(
                [sys.executable, "-c", _WORKER], env=env, text=True,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            source = json.dumps({"token": token, "now": now, "repo": str(tmp_path / "checkout")})
            workers.append((process, source))
        for process, source in workers:
            process.stdin.write(source + "\n")
            process.stdin.flush()
        results = []
        for process, _ in workers:
            output, errors = process.communicate(timeout=10)
            assert process.returncode == 0, errors
            results.append(json.loads(output))
        return results
    finally:
        for process, _ in workers:
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=5)


def test_configured_missing_state_denies_and_is_not_created(tmp_path, monkeypatch):
    state = tmp_path / "missing.sqlite3"
    _environment(monkeypatch, state)
    monkeypatch.setenv("AAK_MCP_SHARED_STATE_ID", "a" * 32)
    boundary = SecurityBoundary.from_environment(tmp_path / "checkout")
    boundary._clock = lambda: NOW
    claims, _, error = _authorize(boundary, _token())
    assert claims is None
    assert error["error"]["code"] == "SECURITY_STATE_UNAVAILABLE"
    assert not state.exists()


def test_quota_and_redacted_audit_survive_concurrent_processes_restart_and_rotation(tmp_path, monkeypatch):
    path, store = _state(tmp_path, monkeypatch)
    cases = [("reader-a", _token(jti=f"individual-id-{i}", kid="previous" if i % 2 else "current")) for i in range(8)]
    results = _workers(tmp_path, cases)
    codes = [code for code, _ in results]
    assert codes.count("OK") == 3 and codes.count("RATE_LIMITED") == 5

    restarted = _workers(tmp_path, [
        ("reader-a", _token(jti="new-post-restart-id")),
        ("reader-b", _token(subject="reader-b", jti="new-independent-id")),
        ("reader-b", _token(jti="valid-but-mismatched-subject")),
    ])
    assert [code for code, _ in restarted] == ["RATE_LIMITED", "OK", "AUTHORIZATION_DENIED"]
    assert _workers(tmp_path, [("reader-a", _token())], now=NOW + 60)[0][0] == "OK"

    receipts = _audit(path)
    assert [row[0] for row in receipts] == list(range(1, 13))
    assert {row[2] for row in receipts[:8]} == {request_id for _, request_id in results}
    assert len({row[2] for row in receipts}) == len(receipts)
    assert {row[3] for row in receipts[:8]} == {receipts[-1][3]}
    independent = next(row for row in receipts if row[2] == restarted[1][1])
    assert independent[3] != receipts[0][3]
    assert any(row[3] is None and row[6] == "AUTHORIZATION_DENIED" for row in receipts)
    assert store.inspect()["latest_retained_sequence"] == 12
    raw = path.read_bytes()
    for secret in (PROJECT, TENANT, "reader-a", "reader-b", "individual-id-1", "client-selected-1234"):
        assert secret.encode() not in raw
    assert cases[0][1].encode() not in raw


def test_scope_isolation_and_durable_expiring_revocation(tmp_path, monkeypatch):
    path, store = _state(tmp_path, monkeypatch, limit=1)
    boundary = _boundary(tmp_path)
    assert _outcome(boundary, _token(), tenant="different-tenant") == "AUTHORIZATION_DENIED"
    assert _outcome(boundary, _token(), project="different/project") == "AUTHORIZATION_DENIED"
    assert _outcome(boundary, _token(), tool="unknown with private content") == "AUTHORIZATION_DENIED"
    assert _outcome(boundary, _token()) == "OK"
    assert _outcome(boundary, _token(project="other/catalog"), project="other/catalog") == "OK"
    assert _outcome(boundary, _token(tenant="other-tenant"), tenant="other-tenant") == "OK"
    identity = store.inspect()["state_id"]
    store.revoke(expected_state_id=identity, jti="revoked-id", expires_at=NOW + 3601)
    store.revoke(expected_state_id=identity, jti="revoked-id", expires_at=NOW + 1)
    assert _workers(tmp_path, [("reader-a", _token(jti="revoked-id", kid="previous"))])[0][0] == "AUTHENTICATION_REVOKED"
    assert store.prune(expected_state_id=identity, now=NOW + 1) == {"audit": 0, "revoked": 0}
    assert store.prune(expected_state_id=identity, now=NOW + 3601)["revoked"] == 1
    assert b"revoked-id" not in path.read_bytes()


def test_audit_cap_expiry_scoped_prune_and_sequence_continuation(tmp_path, monkeypatch):
    from aak.shared_security import SharedStateError

    path, store = _state(tmp_path, monkeypatch, capacity=2, retention=90)
    foreign = tmp_path / "unrelated.txt"
    foreign.write_text("preserve this fixture")
    identifier = store.inspect()["state_id"]
    boundary = _boundary(tmp_path)
    assert _outcome(boundary, None) == "AUTHENTICATION_REQUIRED"
    assert _outcome(boundary, _token()) == "OK"
    assert _outcome(_boundary(tmp_path), _token()) == "SECURITY_STATE_UNAVAILABLE"
    assert store.inspect()["audit_events"] == 2
    with pytest.raises(SharedStateError, match="identity"):
        store.prune(expected_state_id="different-state", now=NOW + 90)
    assert store.prune(expected_state_id=identifier, now=NOW + 89) == {"audit": 0, "revoked": 0}
    assert store.prune(expected_state_id=identifier, now=NOW + 90) == {"audit": 2, "revoked": 0}
    assert _outcome(_boundary(tmp_path, now=NOW + 90), _token()) == "OK"
    assert [row[0] for row in _audit(path)] == [3]
    assert foreign.read_text() == "preserve this fixture"


def test_state_policy_and_host_binding_fail_closed(tmp_path, monkeypatch):
    path, store = _state(tmp_path, monkeypatch)
    monkeypatch.delenv("AAK_MCP_BOUND_SUBJECT")
    assert _outcome(_boundary(tmp_path), _token()) == "SECURITY_STATE_UNAVAILABLE"
    monkeypatch.setenv("AAK_MCP_BOUND_SUBJECT", "reader-a")
    monkeypatch.setenv("AAK_MCP_SHARED_STATE_ID", "a" * 32)
    assert _outcome(_boundary(tmp_path), _token()) == "SECURITY_STATE_UNAVAILABLE"
    monkeypatch.setenv("AAK_MCP_SHARED_STATE_ID", store.inspect()["state_id"])
    monkeypatch.setenv("AAK_MCP_AUDIT_PATH", str(tmp_path / "legacy.log"))
    assert _outcome(_boundary(tmp_path), _token()) == "SECURITY_STATE_UNAVAILABLE"
    assert not (tmp_path / "legacy.log").exists()
    monkeypatch.delenv("AAK_MCP_AUDIT_PATH")
    assert _outcome(_boundary(tmp_path, now=NOW + 60), _token()) == "OK"
    assert _outcome(_boundary(tmp_path), _token()) == "SECURITY_STATE_UNAVAILABLE"
    assert len(_audit(path)) == 1


def test_environment_requires_a_pinned_store_identity_before_admission(tmp_path, monkeypatch):
    _, store = _state(tmp_path, monkeypatch, limit=1)
    identifier = store.inspect()["state_id"]
    monkeypatch.delenv("AAK_MCP_SHARED_STATE_ID")
    assert _outcome(_boundary(tmp_path), _token()) == "SECURITY_STATE_UNAVAILABLE"
    for invalid_id in ("", "bad-state-identity"):
        monkeypatch.setenv("AAK_MCP_SHARED_STATE_ID", invalid_id)
        assert _outcome(_boundary(tmp_path), _token()) == "SECURITY_STATE_UNAVAILABLE"
    assert store.inspect()["audit_events"] == 0
    monkeypatch.setenv("AAK_MCP_SHARED_STATE_ID", identifier)
    assert _outcome(_boundary(tmp_path), _token()) == "OK"
    assert store.inspect()["audit_events"] == 1


def test_path_and_busy_errors_fail_closed_without_fallback(tmp_path, monkeypatch):
    from aak.shared_security import SharedSecurityState, SharedStateError

    path, store = _state(tmp_path, monkeypatch)
    path.chmod(0o644)
    assert _outcome(_boundary(tmp_path), _token()) == "SECURITY_STATE_UNAVAILABLE"
    path.chmod(0o600)
    for name, create in (("symlink", Path.symlink_to), ("hardlink", Path.hardlink_to)):
        link = tmp_path / name
        create(link, path)
        monkeypatch.setenv("AAK_MCP_SHARED_STATE", str(link))
        assert _outcome(_boundary(tmp_path), _token()) == "SECURITY_STATE_UNAVAILABLE"
        link.unlink()
    directory_link = tmp_path / "linked-directory"
    directory_link.symlink_to(tmp_path, target_is_directory=True)
    monkeypatch.setenv("AAK_MCP_SHARED_STATE", str(directory_link / path.name))
    assert _outcome(_boundary(tmp_path), _token()) == "SECURITY_STATE_UNAVAILABLE"
    monkeypatch.setenv("AAK_MCP_SHARED_STATE", str(path))
    with pytest.raises(SharedStateError):
        SharedSecurityState.initialize(path, rate_limit=1, retention_seconds=60, max_events=1)
    with closing(sqlite3.connect(path)) as locker, locker:
        locker.execute("BEGIN IMMEDIATE")
        assert _outcome(_boundary(tmp_path), _token()) == "SECURITY_STATE_UNAVAILABLE"
    assert store.inspect()["audit_events"] == 0
    path.write_bytes(b"invalid store")
    assert _outcome(_boundary(tmp_path), _token()) == "SECURITY_STATE_UNAVAILABLE"


def test_audit_failure_rolls_back_quota(tmp_path, monkeypatch):
    path, store = _state(tmp_path, monkeypatch, limit=1)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "CREATE TRIGGER fail_audit BEFORE INSERT ON audit "
            "BEGIN SELECT RAISE(ABORT, 'synthetic write failure'); END"
        )
    assert _outcome(_boundary(tmp_path), _token()) == "SECURITY_STATE_UNAVAILABLE"
    assert store.inspect()["audit_events"] == 0
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DROP TRIGGER fail_audit")
    assert _outcome(_boundary(tmp_path), _token()) == "OK"
    assert _outcome(_boundary(tmp_path), _token(jti="after-audit-repair")) == "RATE_LIMITED"


def test_expiry_and_quota_use_time_after_the_sqlite_write_lock(tmp_path, monkeypatch):
    path, store = _state(tmp_path, monkeypatch, limit=1)
    boundary = _boundary(tmp_path)
    observed_time = NOW
    boundary._clock = lambda: observed_time
    transaction = boundary._shared_state._transaction

    @contextmanager
    def delayed_transaction():
        nonlocal observed_time
        with transaction() as locked:
            observed_time = NOW + 60
            yield locked

    monkeypatch.setattr(boundary._shared_state, "_transaction", delayed_transaction)
    assert _outcome(boundary, _token(expires_at=NOW + 60)) == "AUTHENTICATION_EXPIRED"
    assert store.inspect()["last_minute"] == -1
    assert [(row[1], row[5], row[6]) for row in _audit(path)] == [
        (NOW + 60, "deny", "AUTHENTICATION_EXPIRED"),
    ]

    observed_time = NOW
    assert _outcome(boundary, _token(jti="fresh-after-lock")) == "OK"
    assert store.inspect()["last_minute"] == (NOW + 60) // 60
    assert _audit(path)[-1][1] == NOW + 60


def test_verified_snapshot_preserves_policy_audit_quota_and_revocation(tmp_path, monkeypatch):
    from aak.shared_security import SharedSecurityState

    path, store = _state(tmp_path, monkeypatch, limit=1)
    identity = store.inspect()["state_id"]
    store.revoke(expected_state_id=identity, jti="snapshot-revocation", expires_at=NOW + 3600)
    assert _outcome(_boundary(tmp_path), _token()) == "OK"
    snapshot = store.inspect()
    backup = tmp_path / "verified-copy.sqlite3"
    fd = os.open(backup, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    with closing(sqlite3.connect(path)) as source, closing(sqlite3.connect(backup)) as destination:
        source.backup(destination)

    restored = SharedSecurityState(backup, expected_state_id=identity)
    assert restored.inspect() == snapshot
    assert _audit(backup) == _audit(path)
    monkeypatch.setenv("AAK_MCP_SHARED_STATE", str(backup))
    assert _outcome(_boundary(tmp_path), _token(jti="post-recovery-id")) == "RATE_LIMITED"
    assert _outcome(_boundary(tmp_path), _token(jti="snapshot-revocation")) == "AUTHENTICATION_REVOKED"
    assert store.inspect() == snapshot


def test_unset_shared_state_preserves_existing_local_lane(tmp_path, monkeypatch):
    _environment(monkeypatch, tmp_path / "unused.sqlite3")
    monkeypatch.delenv("AAK_MCP_SHARED_STATE")
    boundary = _boundary(tmp_path)
    claims, correlation, error = _authorize(boundary, _token())
    assert claims is not None and error is None
    assert correlation == "caller-supplied-0001"
    assert len(boundary.events) == 1
