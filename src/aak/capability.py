"""Authorization for an opt-in managed capability adapter.

The trusted host supplies the policy reader, authenticated task scope and
adapter registrations. Tool arguments and project manifests supply none of
those. The native client or supervising process must route every managed
invocation through the dispatcher and prevent direct adapter access.

The policy reader must fetch the latest operator decisions for each call and
raise if it cannot establish freshness. Do not serve cached approvals when the
authoritative reader fails. Revocation takes effect on subsequent policy reads.
The dispatcher does not cancel in-flight adapter work. The supervisor owns
cancellation and reconciliation when an already authorized operation is running.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import stat
from typing import Callable, Mapping
from urllib.parse import urlsplit

from jsonschema import Draft7Validator, FormatChecker

from .schema_resources import load_schema
from .shared_security import _private_directory

MANIFEST_LIMIT = 64 * 1024
POLICY_LIMIT = 256 * 1024
_MANIFEST_SCHEMA = "capability-manifest.schema.json"
_POLICY_SCHEMA = "capability-policy.schema.json"
_FORMATS = FormatChecker(formats=[])
_DNS_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")


def _expiry(value: str) -> datetime:
    return datetime.fromisoformat(value[:-1] + "+00:00")


@_FORMATS.checks("date-time", raises=ValueError)
def _valid_expiry(value: object) -> bool:
    # The schema pattern checks the UTC syntax. Check calendar validity here
    # because jsonschema's built-in date validator is optional.
    if isinstance(value, str):
        _expiry(value)
    return True


@_FORMATS.checks("https-repository", raises=ValueError)
def _valid_repository(value: object) -> bool:
    if not isinstance(value, str):
        return True
    # The schema pattern restricts the URL alphabet and component structure.
    # Resolve naming and port syntax without looking up or contacting a host.
    parsed = urlsplit(value)
    host = parsed.hostname
    if not host or parsed.port == 0:
        return False
    if ":" in host:
        ipaddress.IPv6Address(host)
        return True
    name = host.removesuffix(".")
    labels = name.split(".")
    if labels[-1].isdigit():
        ipaddress.IPv4Address(name)
        return True
    return len(name) <= 253 and all(_DNS_LABEL.fullmatch(label) for label in labels)


@_FORMATS.checks("review-reference")
def _valid_review_reference(value: object) -> bool:
    return not isinstance(value, str) or (bool(value.strip()) and value.isprintable())


class CapabilityDenied(ValueError):
    """Stable denial code safe to return without copying document contents."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class CapabilityScope:
    """Task identity already authenticated by the host, outside tool inputs."""

    task_id: str
    environment: str
    client: str


@dataclass(frozen=True)
class OperationBinding:
    """Trusted adapter, its required permissions, and exact artifact bytes."""

    artifact: bytes
    permissions: frozenset[str]
    invoke: Callable[[bytes, object], object]


@dataclass(frozen=True)
class PrivateFilePolicy:
    """Local POSIX policy reader for an operator-owned private directory.

    Configure from trusted host settings with all agent-writable roots excluded.
    The task must also lack write access to the policy, its ancestors and the
    host process. Mode checks cannot isolate actors sharing an operating system
    identity. Hosts with a different isolation mechanism can provide their own
    trusted policy reader.
    """

    path: Path
    writable_roots: tuple[Path, ...]

    def __call__(self) -> bytes:
        if not self.path.is_absolute() or not self.writable_roots:
            raise CapabilityDenied("POLICY_SOURCE_UNTRUSTED")
        if any(self.path.is_relative_to(root.resolve()) for root in self.writable_roots):
            raise CapabilityDenied("POLICY_SOURCE_UNTRUSTED")

        # Check each ancestor using directory handles and forbid symlinks.
        # Validate the opened file itself to support atomic policy replacement.
        with _private_directory(self.path) as parent:
            fd = os.open(
                self.path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=parent,
            )
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if (
                    not stat.S_ISREG(info.st_mode)
                    or stat.S_IMODE(info.st_mode) != 0o600
                    or info.st_uid != os.geteuid()
                    or info.st_nlink != 1
                ):
                    raise CapabilityDenied("POLICY_SOURCE_UNTRUSTED")
                return stream.read(POLICY_LIMIT + 1)


@lru_cache(maxsize=2)
def _validator(schema_name: str) -> Draft7Validator:
    return Draft7Validator(load_schema(schema_name), format_checker=_FORMATS)


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result: dict = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON member")
        result[key] = value
    return result


def _parse(raw: bytes, schema_name: str, limit: int, error: str) -> dict:
    if type(raw) is not bytes or len(raw) > limit:
        raise CapabilityDenied(error)
    try:
        document = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
        valid = _validator(schema_name).is_valid(document)
    except (ValueError, RecursionError):
        raise CapabilityDenied(error) from None
    if not valid:
        raise CapabilityDenied(error)
    return document


def _sha256(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _manifest_digest(manifest: dict) -> str:
    normalized = json.dumps(manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return _sha256(normalized.encode("ascii"))


def manifest_digest(manifest_json: bytes) -> str:
    """Hash the complete, validated v1 document using compact sorted JSON."""
    return _manifest_digest(_parse(manifest_json, _MANIFEST_SCHEMA, MANIFEST_LIMIT, "MANIFEST_INVALID"))


def _policy_records(read_policy: Callable[[], bytes]) -> dict[tuple[str, str], dict]:
    try:
        raw = read_policy()
    except CapabilityDenied as error:
        code = "POLICY_SOURCE_UNTRUSTED" if error.code == "POLICY_SOURCE_UNTRUSTED" else "POLICY_UNAVAILABLE"
        raise CapabilityDenied(code) from None
    except Exception:
        # Provider exceptions may contain private details.
        raise CapabilityDenied("POLICY_UNAVAILABLE") from None

    policy = _parse(raw, _POLICY_SCHEMA, POLICY_LIMIT, "POLICY_INVALID")
    records = {}
    for record in policy["records"]:
        key = (record["capabilityId"], record["version"])
        if key in records:
            raise CapabilityDenied("POLICY_AMBIGUOUS")
        records[key] = record
    return records


def _scope_key(grant: dict) -> tuple[str, str, str]:
    return grant["taskId"], grant["environment"], grant["client"]


def _authorize(
    manifest: dict, artifact: bytes, operation: str, permissions: frozenset[str],
    scope: CapabilityScope, read_policy: Callable[[], bytes],
) -> None:
    if scope.environment not in manifest["environments"] or scope.client not in manifest["clients"]:
        raise CapabilityDenied("INCOMPATIBLE_SCOPE")
    declared = manifest["operations"].get(operation)
    if declared is None:
        raise CapabilityDenied("OPERATION_UNKNOWN")
    if not permissions <= set(declared):
        raise CapabilityDenied("PERMISSION_DENIED")
    if type(artifact) is not bytes or _sha256(artifact) != manifest["artifactDigest"]:
        raise CapabilityDenied("ARTIFACT_DIGEST_MISMATCH")

    # Read current operator decisions after hashing the artifact, directly
    # before checking admission and invoking the adapter.
    record = _policy_records(read_policy).get((manifest["capabilityId"], manifest["version"]))
    if record is None:
        raise CapabilityDenied("CAPABILITY_UNKNOWN")
    if record["status"] != "approved":
        raise CapabilityDenied("CAPABILITY_" + record["status"].upper())
    if _manifest_digest(manifest) != record["manifestDigest"]:
        raise CapabilityDenied("MANIFEST_DIGEST_MISMATCH")
    now = datetime.now(timezone.utc)
    if now >= _expiry(manifest["expiresAt"]):
        raise CapabilityDenied("MANIFEST_EXPIRED")
    if now >= _expiry(record["expiresAt"]):
        raise CapabilityDenied("AUTHORIZATION_EXPIRED")

    grants = [grant for grant in record["grants"] if _scope_key(grant) == (
        scope.task_id, scope.environment, scope.client,
    )]
    if not grants:
        raise CapabilityDenied("SCOPE_DENIED")
    if len(grants) != 1:
        raise CapabilityDenied("POLICY_AMBIGUOUS")
    grant = grants[0]
    if now >= _expiry(grant["expiresAt"]):
        raise CapabilityDenied("AUTHORIZATION_EXPIRED")
    granted = grant["operations"].get(operation)
    if granted is None:
        raise CapabilityDenied("OPERATION_DENIED")
    if not permissions <= set(granted):
        raise CapabilityDenied("PERMISSION_DENIED")


def check_capability(
    manifest_json: bytes, artifact: bytes, operation: str, permissions: frozenset[str],
    *, scope: CapabilityScope, read_policy: Callable[[], bytes],
) -> None:
    """Evaluate a candidate for diagnostics without invoking an adapter."""
    manifest = _parse(manifest_json, _MANIFEST_SCHEMA, MANIFEST_LIMIT, "MANIFEST_INVALID")
    _authorize(manifest, artifact, operation, permissions, scope, read_policy)


class CapabilityDispatcher:
    """Run only host-registered adapters whose current authorization succeeds.

    Register operations by exact (capabilityId, version, operation) tuple.
    Adapter code is part of the trusted host and validates its own arguments.
    It receives the exact bytes verified by this dispatcher. It must not
    substitute mutable paths, download another runtime or expand permissions.
    """

    def __init__(
        self, *, scope: CapabilityScope, read_policy: Callable[[], bytes],
        bindings: Mapping[tuple[str, str, str], OperationBinding],
    ):
        self._scope = scope
        self._read_policy = read_policy
        self._bindings = dict(bindings)

    def dispatch(self, manifest_json: bytes, operation: str, arguments: object) -> object:
        manifest = _parse(manifest_json, _MANIFEST_SCHEMA, MANIFEST_LIMIT, "MANIFEST_INVALID")
        if type(operation) is not str:
            raise CapabilityDenied("OPERATION_UNKNOWN")
        binding = self._bindings.get((manifest["capabilityId"], manifest["version"], operation))
        if binding is None:
            raise CapabilityDenied("OPERATION_UNKNOWN")
        _authorize(manifest, binding.artifact, operation, binding.permissions, self._scope, self._read_policy)
        return binding.invoke(binding.artifact, arguments)
