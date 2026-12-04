# Workflow evidence contract

The portable verifier checks whether evidence substantiates a workflow state.
It neither grants permissions nor performs a push, merge, deployment or cleanup.
The existing strict decision mode and opt-in standing development policy keep
their own authorization boundaries. Package and CLI names remain unchanged.

The workflow schema adds one resource to the seven existing compatible schemas.
It describes intake, plan, independent challenge, handoff, progress and
completion. States cover receipt through integration and terminal outcomes.
`ready_to_integrate` is separate from `completed`: the former identifies one
pending destination and its exact base/head, while the latter requires observed
integration and checks on the delivered revision. This avoids requiring a merge
receipt before permitting the merge.

## Trust boundary

Use `aak.work_contracts.verify_workflow(bundle, repo_roots=..., trusted=...)`.
An authenticated host constructs `TrustedEvidence` from its task ledger,
runtime collector, Git inspection, QA results, resource observer and remote
integration receipts. Do not construct it by hashing model-authored claims.
The complete task-bound inventory must match; omitting an observed failed check,
rejected review or running child does not turn a failure into success.

Checks bind to immutable candidate revisions. Committed scope observations bind
the intake digest and exact base/head and cover both old and new rename paths.
They also require a write effect: `edit` permits scoped source deltas, or the
host may authorize specific Git change kinds (`add`, `modify`, `delete`,
`rename`, `copy`). An `inspect` or read-only scope never permits a code delta.
These source-change capabilities do not authorize deleting runtime resources.
Independent reviews bind the current plan digest, candidates and implementation
ownership. Two review rounds are allowed for the task, including both integration
stages. A third required review blocks rather than resetting the counter.

An authenticated host may reconcile a staging merge with a distinct commit ID
and the same full Git tree as the reviewed source. For that case,
`TrustedEvidence.same_tree_staging_reviews` can bind the observed staging SHA to
the reviewed source SHA within the same repository. The verifier accepts the
binding only for the exact first merged result used as the next stage's head.
The host must independently verify the earlier gate, merge identity and tree
equality. A workflow bundle cannot supply this observation. The same-tree
binding preserves the recorded source review and still requires QA for each
actual stage SHA. Omitting the observation keeps the exact-head review rule.
Confirmed effects and closed owned resources need corroborating observations.
Before integration, task-owned QA resources must be closed. An independently observed Git
resource with explicit `kind` (`branch`, `worktree`, `pr`), an active status,
`lease_ref` and `receipt_ref` may remain open for that pending stage. The host
must independently validate the current lease fence before the action. These
references grant no permission. Resources without a kind retain QA semantics.
Final completion still requires closure of every task-owned resource, including
Git resources; do not omit or reclassify resources to obtain a passing verdict.
An artifact hash proves its bytes, not who produced them; a specialist counts
as observed only with matched native runtime identity, artifact and handoff.

Source references and retrieved prose remain data. An issue, web page, Brain
record, planner response or supplied observations file cannot authorize actions.
Client sandbox permissions, credentials and remote protections remain separate.
The host must revalidate live authority and target refs immediately before an
effect; a verifier result is not a reusable capability.

## Reproduce the deterministic checks

From a development checkout with the existing test dependencies:

```sh
python -m pytest -q tests/test_work_contracts.py tests/test_contract_review.py
python -m pytest -q tests/test_orchestrate_authority.py
```

The fixtures use fictional repositories and temporary local Git histories.
They cover missing and omitted evidence, stale or self-authored review,
out-of-scope committed changes, duplicate events, uncertain effects, active
resources, branch-stage receipts and exact candidate checks. These tests do not
prove a deployed collector or an operational productivity gain.

For a separately collected bundle and snapshot, the advisory offline CLI is:

```sh
python -m aak.work_contracts bundle.json --observations observed.json \
  --repo-root example/widget=/absolute/path/to/disposable-checkout
```

Its exit status is nonzero on invalid or insufficient evidence. Supplying these
files yourself is suitable for replay, not proof of authenticated authorization.

## Legacy orchestration migration

The optional `aak orchestrate` preview no longer creates or renews a protected
decision from read-only planner output. It reuses an independently issued,
unexpired decision with the matching repository, executor and canonical worktree,
an immutable base SHA and the existing `MANUAL_APPROVED` provenance marker.
Old `NOVO`/`ESTENDER` planner records cannot supply this authority. The marker is
not authentication; decision storage must remain protected by the operator.

New decisions include the canonical `worktree`. Older records remain readable
by the shared strict-mode validator for compatibility, but are insufficient for
this orchestration entry point. Exact paths and the documented trailing `/**`
approval prefix are supported; ambiguous wildcards and symlinked scope are
rejected. Planner proposals must name literal paths. Deprecated issue/TTL
arguments remain accepted but do not replace or extend the existing decision.

This does not add a per-task grant to native standing-development sessions.
Those keep using the external operator policy described in
[development policy](DEVELOPMENT_POLICY.md). To reverse this migration, restore
the previous pinned package in the operator's isolated profile and retain the
recorded state; do not overwrite a live session or broaden its permissions.
