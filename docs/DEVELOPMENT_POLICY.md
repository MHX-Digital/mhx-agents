# Standing development access, separate release access

This opt-in policy removes per-task decision creation for ordinary development.
Existing integrations remain in **strict** mode when no policy arguments are
provided. Package `agent-architecture-kit`, CLI `aak`, all seven packaged schemas,
and the read-only MCP interface are unchanged. No Brain service authorizes work.

## Operator setup, once per repository / worktree / client profile

1. Install a reviewed, pinned kit in an operator-controlled runtime outside the
   checkout. Preserve the old runtime and client entry point for rollback.
2. Provision an external JSON policy and pin its SHA-256 in the **trusted client
   configuration / launcher**, also outside all agent-writable directories.
   Protect both with client/OS sandbox write rules. Read-only file permissions
   alone are insufficient when the agent runs as the same user (it can chmod).
3. Bind the exact origin, canonical clone, worktree, client and development
   branch patterns. Use development path groups, not per-task file lists.
   Example values below are fictional; resolve the paths on the target host.

```json
{
  "version": 1,
  "mode": "development",
  "repoId": "example/widget",
  "origin": "https://example.invalid/widget.git",
  "clone": "/workspace/widget",
  "worktree": "/workspace/widget",
  "client": "codex",
  "developmentBranches": ["dev/*", "fix/*"],
  "protectedBranches": ["test", "release/*"],
  "writePaths": ["src/**", "tests/**", "docs/**"]
}
```

A linked worktree needs its **own** binding: `clone` stays the canonical clone;
`worktree` becomes the linked checkout. Claude uses `"client": "claude"`.
No in-repository file, environment variable, prompt, issue or retrieved document
can select development mode. A partial binding, unreadable policy, bad digest,
unknown version, wrong client/origin/clone/worktree, detached HEAD or unapproved
branch fails closed. `main` and `master` are always excluded. Control paths
(`.git`, `.agent-architecture`, `.claude`, `.codex`, `.github`, `.env` files) stay
excluded even under a broad path pattern. Keep release/migration directories
outside the operator's write paths.

4. In the trusted native PreToolUse command, select the policy explicitly:

```sh
aak guard pretool --client codex --policy-file /operator/widget.json --policy-sha256 REVIEWED_SHA256
```

Use `--client claude` for Claude Code. `guard posttool` and `guard precommit`
accept the same binding (`precommit` also accepts `--client`). The exact native
hook installation/trust mechanism depends on the client version; discovering a
hook file does not prove it is loaded. Verify real allow/deny tool receipts.
Do not allow the client to rewrite its hook or launcher. An agent must not create
or re-pin its own policy. A policy edit is a separate operator action.

For Claude's default permission mode, a successful hook exit alone is neutral:
the client can still request approval. An operator may explicitly add
`--claude-approve-edits` to the trusted **PreToolUse** command. With both policy
arguments valid, this emits native `permissionDecision: allow` only for native
`Edit` or `Write` with one absolute, policy-checked `file_path`. It never approves
shell, notebook or unknown tools. Without the extra flag, existing hook behavior
is unchanged; strict mode cannot use it. Explicit native deny/ask rules and the
client/OS sandbox remain separate boundaries. Do not combine it with unreviewed
hooks that rewrite tool input. On a Claude version supporting `onFailure:
"block"`, configure that field on the command hook so launch failure or timeout
also blocks the action, and test that behavior on the installed version.

5. Add a **single** fail-fast check before the native client launch, using the
   same pinned arguments on every normal opening:

```sh
aak policy diagnose --client codex --policy-file /operator/widget.json --policy-sha256 REVIEWED_SHA256
# Launch the native client only on exit 0. On exit 2, show the JSON once and stop.
```

It reports effective mode, client, clone/worktree, branch, policy/state source,
policy/version digests, exact denial and one next step. There is no retry loop.
`aak hook session-start` accepts the same flags as optional advisory context;
it does not replace the fail-fast launcher. Do not run `aak task start` in this
mode. Task two and a reopened session reuse the same policy without owner action.
The agent can run local tests and commit on its permitted development branch.

## Release controls are a different boundary

Hooks inspect intent for guardrails and diagnostics. Their shell pattern list is
**not a sandbox**: arbitrary Python, aliases, scripts and subprocesses can evade
command matching. A hook cannot make Git branches immutable or constrain an
unrestricted credential. Before rollout, independently enforce:

- A native client / OS sandbox that permits writes only to this development
  worktree (plus its narrowly needed Git metadata and ephemeral client state),
  denies policy/runtime/credentials/other worktrees and production targets.
- Scoped credentials without production deployment, migration or main-promotion
  powers. A development checkout must not inherit a privileged shell environment.
  Hide production Unix sockets as well as files: a read-only mount does not
  revoke socket/API authority. Remove production credentials from the tool environment.
- Remote branch protections and required review for protected branches. Local
  commits are not promotion. Release operators use a separate profile/credential.

Codex's default `workspace-write` also protects `.git`, so a policy alone does
not grant local commit access. On a client supporting named permission profiles,
the operator can extend `:workspace` and explicitly grant the bound worktree's
Git metadata, keeping Git config/hooks read-only. Verify this on the installed
client; do not switch to full access or disable hook trust to make commits work.
See the [official permission-profile reference](https://learn.chatgpt.com/docs/permissions).
For linked worktrees, identify the exact shared Git metadata required and avoid
implicitly granting another worktree. A profile that cannot express that scope
is not ready for standing commit access.

Known direct push/merge/destructive commands receive an early hook denial as
**defense in depth**, not security proof. Test indirect attempts at the actual
sandbox/remote boundary using disposable targets. Never claim production release
protection from a hook fixture or the public kit's green CI.

## Consumer PR enforcement versus kit CI

The consumer template `ci/github/architecture-gate.yml` checks the actual committed
`--base "$PR_BASE" --head "$PR_HEAD"` delta. It does not stage files, inspect an
empty clean index, or substitute the workflow merge SHA for the PR head. Refs
must exist locally (full fetch); invalid/missing refs deny. Modified, added,
deleted, both sides of renamed paths and paths containing spaces are checked.

`aak verify --staged` remains the local index gate. Do not combine it with
`--base/--head`. An operator can also pass the explicit policy flags to `verify`
for a standing-policy consumer; CI must obtain them from its protected runner
configuration, never a PR file or PR-controlled workflow. Protect the consumer
workflow itself. Strict consumers continue using their decision/state workflow.
The kit's own tests verify these contracts; consumers still need their own real
positive and negative runs. Schema/drift checks and the read-only MCP guarantees
remain separate from authorization and from duplication detection.

## Evidence, migration and rollback

Record the kit commit, installed bytes, client version, trusted hook hash,
external policy SHA-256, task ID, QA output and receipt hash. If Ecosystem/Brain
is configured, send only its authorized evidence metadata; SQLite remains the
Ecosystem source of truth. A failed evidence projection is visible but never a
new authority source. This policy does not install a Brain connector.

Migrate one disposable profile first; test task one, reopen, task two, another
worktree denial, strict fallback and release controls. Preserve the existing
strict entry point without mixing its per-task grant into the development mode.
To roll back, close only the disposable session, remove that profile's policy
arguments/hook binding, restore its previous reviewed strict entry point, and
verify protected writes again require an operator decision. Removing a selected
policy file **without removing its binding** denies; it never broadens access.
Keep evidence outside the disposable workspace before removing it.
