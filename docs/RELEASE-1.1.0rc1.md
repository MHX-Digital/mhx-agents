# MHX Agents 1.1.0rc1

This engineering preview preserves the `agent-architecture-kit` package, the `aak` CLI and the read-only architecture-map MCP. Existing strict decision consumers remain supported. The seven original schemas are retained alongside the workflow evidence contract.

Changes include operator-owned standing development policy, explicit PR base/head scope verification, independently collected completion evidence, caller-owned SQLite Git-resource leases, bounded native QA resource ownership and reconciliation, exact-candidate CI receipts, and a read-only release/recovery verifier.

The release assets are Python wheel and source distributions with checksums. Install into an isolated environment and use a disposable project first. No global configuration, active profile, production permission, deployment, migration or remote protection changes are made by installation.

CI validates Python 3.10/3.12, dependencies, installed wheel and sdist outside the source checkout, schemas, whitespace/secret checks and read-only MCP. Native QA tests exercise real processes and scratch cleanup on Linux. The optional local Docker adapter requires separate operational evidence; Compose/network/volume ownership is not supplied. A new native client smoke in the current restricted host was blocked before hook discovery by a read-only client state database, so this preview does not claim end-to-end native activation readiness.

Roll back by disabling the project/profile integration and restoring its previously pinned package and configuration after reconciling owned resources. Preserve ledgers, artifact receipts and additive schemas. Follow `DEVELOPMENT_POLICY.md`, `GIT_RESOURCE_LEASES.md`, `QA_RESOURCES.md`, `CI_CANDIDATE_RECEIPTS.md` and `RELEASE_EVIDENCE.md`; none is a replacement for sandbox permissions or authenticated remote protections.
