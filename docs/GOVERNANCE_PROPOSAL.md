# Branch governance

The repository's `test` and `main` branches have classic GitHub branch
protection, applied and read back on 2026-12-05. Both require a pull request and
an up-to-date base with these GitHub Actions checks (app ID 15368):

- `Python 3.10`
- `Python 3.12`
- `Dependency audit`
- `Docker and Compose QA`

Required human approvals: **zero**. Code-owner approval and latest-push human
approval are not required. Technical review remains part of the engineering
evidence. The rules apply to administrators, with no configured bypass. Force
pushes and deletion of either permanent branch are disabled. Merge commits
remain available. A maintainer's automation can use the normal pull-request
merge API with an exact approved head after the checks pass; it must not use
an administrative bypass or push directly to a protected branch.

Use a task branch and PR into `test`, validate the staged commit, then promote
through a PR from `test` into `main` and verify the resulting main commit's CI.
A merge commit gives the target a different SHA. At rest, record both exact
tips, verify that main contains the staged head and that their full Git trees
are identical. This is content synchronization, not equality of branch SHAs.
Do not reset, force-push or temporarily remove protection to manufacture equal
tips. New work starts from the current target base and still needs current CI.

Inspect the actual branch-protection API before relying on these settings;
this document does not enforce them. Keep the previous configuration and
post-change readback in the maintainer's evidence store. A rollback is an
explicit administrative configuration change to a reviewed snapshot, separate
from reverting code through a new checked PR. Do not silently remove protection
as a workaround for a failed merge.

The consumer architecture-gate file is a template, not an active check in this
repository. Do not require its job names before a real workflow emits them.
CI includes PR, main/test push and manual events; a base/head change requires
fresh checks. Stable releases and production activation have separate criteria.
