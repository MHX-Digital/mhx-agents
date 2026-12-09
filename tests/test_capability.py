"""Synthetic probes through the managed dispatcher and local diagnostic CLI."""
from copy import deepcopy
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

import aak
from aak.capability import (
    CapabilityDenied, CapabilityDispatcher, CapabilityScope, OperationBinding,
    PrivateFilePolicy, manifest_digest,
)

ARTIFACT = b"synthetic adapter input"
SCOPE = CapabilityScope("task-1", "fixture", "codex")
OPERATION = "summarize"
REQUIRED_PERMISSIONS = frozenset({"document:read"})


def encode(document):
    return json.dumps(document).encode("utf-8")


@pytest.fixture
def manifest():
    return {
        "schemaVersion": "1.0",
        "capabilityId": "example.summarizer",
        "version": "1.0.0",
        "source": {
            "repository": "https://example.invalid/capabilities",
            "commit": "a" * 40,
        },
        "artifactDigest": "sha256:" + hashlib.sha256(ARTIFACT).hexdigest(),
        "expiresAt": "2099-12-01T00:00:00Z",
        "reviewRef": "synthetic-review",
        "environments": ["fixture", "other-fixture"],
        "clients": ["codex", "claude"],
        "operations": {OPERATION: ["document:read"], "alternate": ["document:read"]},
    }


@pytest.fixture
def policy(manifest):
    return {
        "schemaVersion": "1.0",
        "records": [{
            "capabilityId": manifest["capabilityId"],
            "version": manifest["version"],
            "status": "approved",
            "manifestDigest": manifest_digest(encode(manifest)),
            "expiresAt": "2099-12-01T00:00:00Z",
            "grants": [{
                "taskId": SCOPE.task_id,
                "environment": SCOPE.environment,
                "client": SCOPE.client,
                "expiresAt": "2099-12-01T00:00:00Z",
                "operations": {OPERATION: ["document:read"]},
            }],
        }],
    }


def runtime(manifest, read_policy, *, scope=SCOPE, artifact=ARTIFACT, permissions=REQUIRED_PERMISSIONS):
    calls = []

    def invoke(artifact_bytes, arguments):
        calls.append((artifact_bytes, arguments))
        return "fixture response"

    binding = OperationBinding(artifact, permissions, invoke)
    bindings = {
        (manifest["capabilityId"], manifest["version"], operation): binding
        for operation in manifest["operations"]
    }
    return CapabilityDispatcher(scope=scope, read_policy=read_policy, bindings=bindings), calls


def denied(dispatcher, calls, manifest_json, code, operation=OPERATION):
    previous = list(calls)
    with pytest.raises(CapabilityDenied) as failure:
        dispatcher.dispatch(manifest_json, operation, {"text": "synthetic"})
    assert failure.value.code == code
    assert calls == previous


def test_dispatch_binds_digest_to_verified_bytes_and_supplies_arguments(manifest, policy):
    dispatcher, calls = runtime(manifest, lambda: encode(policy))
    payload = {"text": "synthetic"}
    reformatted = json.dumps(manifest, sort_keys=True, indent=1).encode()
    assert dispatcher.dispatch(reformatted, OPERATION, payload) == "fixture response"
    assert calls == [(ARTIFACT, payload)]


@pytest.mark.parametrize(("field", "value"), [
    ("repository", "https://not^a-host.example/repo"),
    ("repository", "https://bad..example/repo"),
    ("repository", "https://-bad.example/repo"),
    ("repository", "https://git.example.invalid:65536/repo"),
    ("repository", "https://123.45.6.999/repo"),
    ("repository", "https://git.example.invalid/%XY"),
    ("reviewRef", "\x00"),
    ("reviewRef", "\u200b"),
    ("reviewRef", "a\nsecond line"),
])
def test_bad_provenance_cannot_be_hashed_or_dispatched(manifest, policy, field, value):
    dispatcher, calls = runtime(manifest, lambda: encode(policy))
    if field == "repository":
        manifest["source"][field] = value
    else:
        manifest[field] = value
    raw = encode(manifest)
    with pytest.raises(CapabilityDenied, match="^MANIFEST_INVALID$"):
        manifest_digest(raw)
    denied(dispatcher, calls, raw, "MANIFEST_INVALID")


@pytest.mark.parametrize("repository", [
    "https://git.example.invalid:8443/team/project.git",
    "https://[2001:db8::1]/team/project.git",
])
def test_valid_https_sources_and_printable_review_references(manifest, policy, repository):
    manifest["source"]["repository"] = repository
    manifest["reviewRef"] = "Revisão sintética"
    raw = encode(manifest)
    policy["records"][0]["manifestDigest"] = manifest_digest(raw)
    dispatcher, calls = runtime(manifest, lambda: encode(policy))
    assert dispatcher.dispatch(raw, OPERATION, {}) == "fixture response"
    assert calls == [(ARTIFACT, {})]


@pytest.mark.parametrize(("status", "code"), [
    ("revoked", "CAPABILITY_REVOKED"), ("suspended", "CAPABILITY_SUSPENDED"),
])
def test_dispatch_rechecks_policy_after_same_session_was_allowed(manifest, policy, status, code):
    dispatcher, calls = runtime(manifest, lambda: encode(policy))
    dispatcher.dispatch(encode(manifest), OPERATION, {})
    policy["records"][0]["status"] = status
    denied(dispatcher, calls, encode(manifest), code)
    assert len(calls) == 1


@pytest.mark.parametrize(("field", "value", "code"), [
    ("task_id", "task-2", "SCOPE_DENIED"),
    ("environment", "other-fixture", "SCOPE_DENIED"),
    ("environment", "unknown-environment", "INCOMPATIBLE_SCOPE"),
    ("client", "claude", "SCOPE_DENIED"),
    ("client", "unknown-client", "INCOMPATIBLE_SCOPE"),
])
def test_dispatch_rejects_scope_changes(manifest, policy, field, value, code):
    dispatcher, calls = runtime(manifest, lambda: encode(policy), scope=replace(SCOPE, **{field: value}))
    denied(dispatcher, calls, encode(manifest), code)


@pytest.mark.parametrize(("case", "code"), [
    ("unadmitted", "CAPABILITY_UNKNOWN"),
    ("unknown-version", "OPERATION_UNKNOWN"),
    ("tampered-manifest", "MANIFEST_DIGEST_MISMATCH"),
    ("tampered-artifact", "ARTIFACT_DIGEST_MISMATCH"),
    ("invalid-schema", "MANIFEST_INVALID"),
    ("unknown-field", "MANIFEST_INVALID"),
    ("mutable-source", "MANIFEST_INVALID"),
    ("malformed-expiry", "MANIFEST_INVALID"),
    ("manifest-expired", "MANIFEST_EXPIRED"),
    ("policy-expired", "AUTHORIZATION_EXPIRED"),
    ("task-grant-expired", "AUTHORIZATION_EXPIRED"),
    ("extra-permission", "PERMISSION_DENIED"),
    ("undeclared-permission", "PERMISSION_DENIED"),
    ("unknown-operation", "OPERATION_UNKNOWN"),
    ("ungranted-operation", "OPERATION_DENIED"),
    ("ambiguous-decision", "POLICY_AMBIGUOUS"),
    ("ambiguous-grant", "POLICY_AMBIGUOUS"),
])
def test_dispatch_never_invokes_adapter_on_denial(manifest, policy, case, code):
    artifact = ARTIFACT
    required = REQUIRED_PERMISSIONS
    operation = OPERATION
    original = deepcopy(manifest)
    if case == "unadmitted":
        policy["records"].clear()
    elif case == "unknown-version":
        manifest["version"] = "2.0"
    elif case == "tampered-manifest":
        manifest["reviewRef"] = "untrusted-review"
    elif case == "tampered-artifact":
        artifact += b" changed"
    elif case == "invalid-schema":
        manifest["schemaVersion"] = "2.0"
    elif case == "unknown-field":
        manifest["executeCommand"] = "ignored"
    elif case == "mutable-source":
        manifest["source"]["commit"] = "main"
    elif case == "malformed-expiry":
        manifest["expiresAt"] = "2099-02-31T00:00:00Z"
    elif case == "manifest-expired":
        manifest["expiresAt"] = "2000-01-01T00:00:00Z"
        policy["records"][0]["manifestDigest"] = manifest_digest(encode(manifest))
    elif case == "policy-expired":
        policy["records"][0]["expiresAt"] = "2000-01-01T00:00:00Z"
    elif case == "task-grant-expired":
        policy["records"][0]["grants"][0]["expiresAt"] = "2000-01-01T00:00:00Z"
    elif case in {"extra-permission", "undeclared-permission"}:
        required = required | {"document:write"}
        if case == "extra-permission":
            manifest["operations"][OPERATION].append("document:write")
            policy["records"][0]["manifestDigest"] = manifest_digest(encode(manifest))
    elif case == "unknown-operation":
        operation = "unregistered"
    elif case == "ungranted-operation":
        operation = "alternate"
    elif case == "ambiguous-decision":
        policy["records"].append(policy["records"][0])
    elif case == "ambiguous-grant":
        grants = policy["records"][0]["grants"]
        grants.append(grants[0])

    dispatcher, calls = runtime(original, lambda: encode(policy), artifact=artifact, permissions=required)
    denied(dispatcher, calls, encode(manifest), code, operation)


def test_missing_adapter_and_policy_failure_fail_closed(manifest):
    def unavailable():
        raise RuntimeError("synthetic private service failure")

    dispatcher, calls = runtime(manifest, unavailable)
    denied(dispatcher, calls, encode(manifest), "POLICY_UNAVAILABLE")

    empty = CapabilityDispatcher(scope=SCOPE, read_policy=unavailable, bindings={})
    denied(empty, [], encode(manifest), "OPERATION_UNKNOWN")


def test_duplicate_json_members_cannot_select_authority(manifest, policy):
    dispatcher, calls = runtime(manifest, lambda: b'{"schemaVersion":"2.0",' + encode(policy)[1:])
    denied(dispatcher, calls, b'{"schemaVersion":"2.0",' + encode(manifest)[1:], "MANIFEST_INVALID")
    denied(dispatcher, calls, encode(manifest), "POLICY_INVALID")


@pytest.mark.skipif(os.name != "posix", reason="fixture exercises POSIX private policy placement")
def test_cli_and_dispatch_read_current_private_file_without_mutating_state(tmp_path, manifest, policy):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    policy_path = private / "policy.json"
    policy_path.write_bytes(encode(policy))
    policy_path.chmod(0o600)
    manifest_path = workspace / "manifest.json"
    manifest_path.write_bytes(encode(manifest))
    artifact_path = workspace / "artifact"
    artifact_path.write_bytes(ARTIFACT)

    command = [
        sys.executable, "-m", "aak", "guard", "capability-check",
        "--manifest", str(manifest_path), "--artifact", str(artifact_path),
        "--operator-policy", str(policy_path), "--writable-root", str(workspace),
        "--task-id", SCOPE.task_id, "--environment", SCOPE.environment, "--client", SCOPE.client,
        "--operation", OPERATION, "--permission", "document:read",
    ]
    env = {**os.environ, "PYTHONPATH": str(Path(aak.__file__).resolve().parents[1])}
    good = subprocess.run(command, cwd=workspace, env=env, capture_output=True, timeout=15)
    assert good.returncode == 0, good.stderr
    assert json.loads(good.stdout) == {
        "allowed": True, "diagnosticOnly": True, "code": "CAPABILITY_ALLOWED",
    }

    dispatcher, calls = runtime(manifest, PrivateFilePolicy(policy_path, (workspace,)))
    dispatcher.dispatch(encode(manifest), OPERATION, {})
    policy["records"][0]["status"] = "revoked"
    replacement = private / "replacement.json"
    replacement.write_bytes(encode(policy))
    replacement.chmod(0o600)
    replacement.replace(policy_path)
    denied(dispatcher, calls, encode(manifest), "CAPABILITY_REVOKED")
    bad = subprocess.run(command, cwd=workspace, env=env, capture_output=True, timeout=15)
    assert bad.returncode == 2, bad.stderr
    assert json.loads(bad.stdout) == {
        "allowed": False, "diagnosticOnly": True, "code": "CAPABILITY_REVOKED",
    }
    assert json.loads(policy_path.read_bytes()) == policy


@pytest.mark.skipif(os.name != "posix", reason="fixture exercises POSIX private policy placement")
def test_worktree_policy_and_policy_symlink_do_not_grant_authority(tmp_path, manifest, policy):
    workspace = tmp_path / "workspace"
    workspace.mkdir(mode=0o700)
    policy_path = workspace / "policy.json"
    policy_path.write_bytes(encode(policy))
    policy_path.chmod(0o600)

    dispatcher, calls = runtime(manifest, PrivateFilePolicy(policy_path, (workspace,)))
    denied(dispatcher, calls, encode(manifest), "POLICY_SOURCE_UNTRUSTED")

    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    alias = private / "policy.json"
    alias.symlink_to(policy_path)
    dispatcher, calls = runtime(manifest, PrivateFilePolicy(alias, (workspace,)))
    denied(dispatcher, calls, encode(manifest), "POLICY_UNAVAILABLE")
