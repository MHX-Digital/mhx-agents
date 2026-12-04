# Privacy and data handling

This notice describes the `agent-architecture-kit` software and this project's
GitHub CI. A deployment's coding client, repository host, and other tools can
process the same data under their own settings.

| Feature | Data processed and destination |
| --- | --- |
| Scanning and verification | The scanner reads files under the configured source roots and Git revision metadata locally. The generated map records repository ID, relative component paths, exports and other extracted architecture metadata, the source commit, and a generation timestamp. Generated maps and Markdown belong to the repository. Review them before committing or sharing. |
| Decisions and client hooks | The local guard handles tool events and Git paths to check scope. State under `AAK_STATE_ROOT` can include repository, worktree, branch, commit, allowed paths, optional issue references, expiration, override reasons, and hook bookkeeping. Override receipts may also be written into the checkout. Keep this state and operator configuration outside agent-writable areas. |
| Read-only architecture MCP | The stdio server reads the configured repository's manifest, map, architecture decisions, and duplication context. It receives tool arguments and authentication claims and may return selected content, including ADR text, to the calling client. It records local authorization events in memory. When `AAK_MCP_AUDIT_PATH` is configured it appends events to a file. Fields can include timestamps, tool, outcome, correlation ID and the accepted subject, project, and tenant. Pattern-based redaction can miss sensitive content. |
| Optional client orchestration | When invoked, `aak orchestrate` passes the task request to the configured Codex planner. A scoped Claude Code run can receive the request and planning output and can read project files within its permissions. The clients' provider and data handling settings govern transmission and retention. The kit captures their output and removes its temporary plan file during normal teardown. |
| Optional indexing, leases, and QA | Local publication state can keep candidate indexes and rollback snapshots. The lease store records task and owner references, worktree, Git refs and receipt metadata in the caller's SQLite database. The QA journal records run ownership and can retain up to 64 KiB of combined process output and its digest. Commands supplied to QA run with their own effective permissions and can process data themselves. |
| Project GitHub CI | GitHub Actions checks out this repository and uploads exact candidate receipts, test reports, synthetic package and MCP receipts, and a dependency inventory. Pull requests, workflow logs and uploaded assets can be visible under the repository's GitHub settings. Keep CI fixtures fictional. |

The scanner, verifier and stdio architecture server have no built-in telemetry
upload. Review any command, client, or integration you enable before providing
source or other sensitive information. Limit clients and indexes to data they
need, and keep credentials and personal data out of task text, overrides,
logs, and reports.

## Retention and removal

The project's CI configures seven days of retention for uploaded Actions
artifacts. That setting does not set the lifetime of workflow logs, Git commits,
or release assets. Decision and override expiry ends their validity and does
not erase records. The kit has no automatic retention schedule for operator
state, MCP audit files, SQLite leases, retained index snapshots, or QA receipts
and output. QA cleanup targets scratch and resources with verified ownership.
Apply your deployment's access, retention and backup procedures to the
retained files. Removing a file from a checkout leaves copies in Git history,
archives or backups unless those stores are addressed separately.

If you need help with data you shared with the project, use the
[organization contact](mailto:contato@mhxdigital.com). Keep sensitive data out
of the initial request. See the [security policy](SECURITY.md) for suspected
vulnerabilities or exposure.
