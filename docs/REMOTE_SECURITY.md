# Shared security state for read-only MCP

The existing read-only stdio MCP can share admission state across its workers on one POSIX host. Every worker must use the same operator-owned SQLite store and the same service UID. Keep the store outside the repository on a persistent local filesystem that supports SQLite locking. The operator controls the directory, process identity and signing keys. Treat that UID, filesystem administrators and the issuer as trusted.

## Configure the launcher

| Setting | Value |
|---|---|
| `AAK_MCP_SHARED_STATE` | Absolute path to the initialized database. Omitting the variable preserves the existing local boundary. An empty or unusable value denies shared admissions. |
| `AAK_MCP_BOUND_SUBJECT` | Exact signed subject assigned to the authenticated host principal by the trusted launcher. Required for each worker in shared mode. |
| `AAK_MCP_SHARED_STATE_ID` | Required store identity returned by inspection. Supply the exact 32 lowercase hexadecimal characters to pin the store across restarts. A missing, malformed or mismatched identity denies admission. |
| `AAK_MCP_AUTH_KEYS` | Existing signing-key configuration, supplied by the operator's secret channel. The existing `AAK_MCP_REVOKED_JTIS` check also applies. |

Provision the store's parent with mode `0700` and the worker UID. Its ancestors must be owned by the worker UID or filesystem root account and protected against writes by other users. A root-owned sticky ancestor is supported. The DB and any recovery journal must be regular, singly linked files owned by that UID with mode `0600`. Directory or file symlinks and WAL sidecars are rejected.

Use a restricted host-side launcher that authenticates each transport principal, selects a fixed repository and scope, and supplies the associated signed subject. Do not forward client-chosen environment variables into the worker. Signed project, tenant and tool scope checks still apply. Provision process slots and session deadlines at the launcher. Use the existing local JSONL audit setting only with the local boundary.

## Provision and inspect

Run the installed candidate as the dedicated service UID. Choose the rate, retention and audit cap for the observed admission volume before starting any workers. The example creates a store with three admissions per principal per UTC minute, seven days of audit retention and capacity for 10,000 admission records.

```python
from pathlib import Path

from aak.shared_security import SharedSecurityState

path = Path("/srv/aak-state/security.sqlite3")
store = SharedSecurityState.initialize(path, rate_limit=3, retention_seconds=604800, max_events=10000)
print(store.inspect())
```

Initialization is exclusive. A second initialization rejects an existing database. Record the returned `state_id`, rate, retention and capacity. Use `SharedSecurityState(path, expected_state_id=recorded_id).inspect()` at startup, after restart and before and after maintenance. Inspection runs SQLite integrity checks and reports the quota minute, retained audit count, oldest timestamp, latest retained sequence and revocation count.

## Admission and retention

An admission is counted by signed subject, project and tenant in the current UTC minute. A rotated signing key or token ID does not reset that count. The synchronous SQLite transaction checks durable revocation, claims quota and appends the admission audit before releasing the worker to read. If the database is unavailable, the lock wait expires, audit capacity is exhausted or the clock moves behind the stored quota minute, the worker returns `SECURITY_STATE_UNAVAILABLE` without granting access.

Each audit row carries a sequence, UTC timestamp, server-generated request ID, fixed tool label, decision and code. In-scope credentials add a store-local HMAC pseudonym. Caller-supplied request IDs, raw claims, tokens, arguments and responses are excluded. Audit records describe admission. They do not record the outcome or freshness of the subsequent repository read. Export scope-specific evidence only through the operator's approved process.

Run expiry maintenance using the recorded store identity. Verify the UTC cutoff and read back the result. Prune applies the configured retention and removes only expired audit rows and revocation entries from that store. The admission path never evicts unexpired events. Audit space must be available before a request can proceed. SQLite secure deletion applies to deleted row content in the database. Apply the same retention policy separately to backups, filesystem snapshots and any exports.

```python
store = SharedSecurityState(path, expected_state_id=recorded_id)
print(store.inspect())
print(store.prune(expected_state_id=recorded_id))
print(store.inspect())
```

For durable revocation, run `store.revoke(expected_state_id=recorded_id, jti=token_id, expires_at=latest_token_expiry)` through the operator channel. Specify the latest signed expiry for that token ID. Revocation persists across workers and restarts and applies to later admissions. Use unique token IDs and withdraw affected issuer keys when their security is uncertain.

## Recovery

For a worker restart, reopen the same pinned store and verify its identity, policy, retained sequence and capacity. Keep all affected workers paused while replacing a database. Preserve the failed database and its journal for reconciliation, and recover only the exact owned store from a verified SQLite backup. Before restarting, validate ownership and integrity, verify the expected identity and reconcile any newer audit or revocation records lost since the backup. Keep admission paused while an affected quota minute is still current or any potentially missing revocations remain unresolved. Access after recovery needs the same trusted launcher binding and a scoped read verification.

Rollback of an activation withdraws the restricted launcher binding or stops its owned workers while retaining the store and receipts. Resume the remote lane only with a verified shared store. Integration with a real restricted transport, concurrent session limits, observation over time and distributed enforcement require their own deployment evidence.
