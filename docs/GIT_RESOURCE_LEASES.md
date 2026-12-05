# Task, Git, and pull-request lease draft

The lease store implements the ownership and reconciliation layer of public issue #49. It uses the caller's SQLite connection, including the existing task ledger connection when adopted privately. The caller opens an idle connection with its timeout and durability settings. The lease tables retain reservations and receipts for existing task identities. The workflow state and authenticated request remain with the caller. [Issue #49](https://github.com/MHX-Digital/mhx-agents/issues/49), [workflow contract #51](https://github.com/MHX-Digital/mhx-agents/issues/51)

## Adopt the API

1. Configure a shared `LeasePolicy` for the ledger. Its default order is `test` then `main`. Pass an authenticated `LeaseRequest` and a bounded TTL to `acquire` before creating worktree or branch resources. Exact repeats return the same lease, including its current fence. Any change to the original reservation fails. The shared WIP limit counts unclosed leases, including expired ones.
2. Check `require_active(fence)` before a client effect. Inspect the actual Git repository, then record the checkout head, Git common directory and creation provenance with `record_checkout`. Use the existing client permissions and repository safeguards. The owner renews an active lease or reclaims an expired one after a reconciliation callback confirms observed resources and pending intents. Both operations increment the fence version.
3. Inject an independent integration gate into the host-side `LeaseStore` instance. Resolve the PR, source and destination refs, base and head SHAs, and current check receipts from trusted observations. Match the exact pending candidate returned by the #51 verifier before returning `PassingGate`. The code only returns a fresh effect indication once, after persisting a verified intent. A repeated `prepare_promotion` returns the stored intent for readback. A client must recheck the fence and actual remote base/head at effect time, then use repository protections and a compare-and-update API where supported.
4. Verify outcome with `confirm_promotion`. Its injected observer returns the exact merged result and receipt digest, or carries an independently observed closed-without-merge result. An uncertain outcome leaves the intent and its WIP slot reserved. Reopening the process after a merge uses the existing intent and observes its result. Starting a fresh PR after a confirmed no-merge observation requires a fresh gate.
5. Run `cleanup_plan` against the owning Git repository. It reports eligibility for verified task-created resources with clean worktrees and merged current tips. The worktree directory and its Gitfile must match the generation recorded at checkout. The cleanliness proof compares index flags and stages, committed modes and blob IDs, and the actual tracked bytes. It preserves ignored and untracked paths, modified or replaced worktrees, relocated registered worktrees, hidden index changes, detached or locked worktrees, preexisting resources, unmerged history and ambiguous ownership. Transformed files and unsupported repository layouts remain preserved when the proof cannot establish equality.
6. Reinspect and apply existing authorized, non-forced Git operations under the host's resource/effect fence. Supply that fence to `LeaseStore` as `closure_fence`. It must cover the named repository and coordinate with every host adapter that can modify its relevant refs or worktree registrations. `close` requires this fence for both completion and cancellation. It reinspects before persisting the receipt under the fence. Successful closure requires confirmed delivery and absent owned resources. Cancelled closure can record safe preservation. Uncertain resources keep the reservation until reconciled. The closure receipt identifies the task, fence, dispositions and delivered SHA. `promotions(task_id)` supplies its exact PRs, checks and observed results.

If an observed linked Gitfile has a newer `ctime` and the lease is active, a trusted host can call `reconcile_worktree_generation` under the same fence. The host observer must independently reconcile previous task effects and any observed promotion results. It returns a `WorktreeGenerationWitness` carrying precise filesystem creation timestamps in nanoseconds and the SHA-256 of the retained evidence. Use a host filesystem that can report both creation timestamps. Missing evidence keeps the generation closed to recovery.

The recovery checks the original directory and Gitfile device and inode, the forward and reverse Git registration, the reserved branch and source, the index and all worktree contents. A replacement, a Gitfile write newer than the original generation, a creation timestamp newer than that generation, or an unresolved promotion intent blocks recovery. The old and reconciled generations are recorded together under the unchanged lease version. Read these receipts with `generation_reconciliations(task_id)`. The receipt records current identity and the evidence reference. A historical lease without a Gitfile digest cannot establish the historical actor or rule out an earlier write and restoration with forged timestamps by an uncooperative filesystem writer. Continue to use the host's permission boundary and independent effect receipts. Keep the old checkout preserved if those observations do not support recovery.

When an independently reviewed change merges into the staging ref after a task's first confirmed merge, the host can explicitly bind the next promotion with `record_staging_advance`. The separately observed merge must have the task's confirmed staging result and the separately reviewed source as its exact parents. The host checks the independent change's scope, exact passing CI, merge tree, and current prospective PR pair. The stored receipt binds one subsequent PR to that approved merge. It leaves the task's confirmed first promotion intact. `prepare_promotion` still calls its configured integration gate on the next exact candidate and returns a dispatch only on the first authorized intent. If the pair changes after admission, preserve the existing receipt and reconcile separately.

## Verification and remaining integration work

The synthetic tests exercise a real disposable Git repository through two local merges and authorized fixture removal. Separate Python processes contend for the same branch, overlapping task budget and identical task intake. The test suite covers restarted promotion readback, known unmerged closure, stale and expired fences, separate development and integration capabilities, exact base/SHA checks, shared PR slots, and preservation of local artifacts. The review regressions reproduced hidden tracked edits, a replacement worktree with the same path and commit, and a ref appearing after the initial closure observation. The supplied governance patch contributed the read-only worktree inventory ideas.

The store's PR limit covers pending reservations in this ledger. The hosting adapter owns PR creation, reads the remote open-PR inventory and enforces the limit before an external PR operation. Actual Codex and Claude allow/deny receipts, a host-wide Git fence implementation, and published #51 gate wiring remain for the integration candidate. The test fence is a fixture lock. A host fence coordinates its participating processes, and repeat inspection detects changes it can observe. External Git or filesystem writers that ignore the fence can race any observation. This module performs no Git changes and preserves histories without ancestry proof, including some squash and rebase histories. Resource types beyond Git and PR ownership belong to #50. [Resource lifecycle #50](https://github.com/MHX-Digital/mhx-agents/issues/50)

### Metadata recovery before the first committed-head update

A task can commit a normal descendant and then encounter a Gitfile metadata change
before `record_checkout` records that head. The immutable ownership check still
rejects the changed generation. A trusted host can explicitly call
`reconcile_worktree_generation(..., observed_head=FULL_SHA)` to reconcile both
observations atomically, without moving Git references or rewriting task files.

The current reserved branch and worktree must name that exact commit, it must
descend from both the recorded head and reserved base, and the existing physical
identity, Gitfile target, write-time, birth-time, clean-content and host-fence
checks still apply. A different inode, untracked/dirty content, unconfirmed
promotion or head movement after a confirmed merge remains denied. Calling
without `observed_head` preserves the existing strict behavior.

The receipt format is unchanged: its `head_sha` retains the prior recorded head;
the updated lease checkout contains the accepted observed head. The trusted host
must independently retain the witness preimage binding task, old/new heads,
physical generation, Gitfile observations, clean-content checks and reconciled
effects to `witness.evidence_sha256`. Never fabricate an old digest or write time
that was not retained. Recovery reconciles evidence; it does not infer who changed
the metadata, authorize a new task, reset Git or repeat an effect.
