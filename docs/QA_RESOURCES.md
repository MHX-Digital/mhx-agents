# Disposable QA resources

Issue #50 tracks cleanup of resources allocated by a QA run. This draft extends
the task identified by #49 and supplies a resource observation to the #51
verifier. It records resource state in a bounded local journal. The caller's
existing task ledger owns task state, approved argv, candidate SHA and
integration. The journal contains no decisions, agent configuration or task
status.

Use a trusted runner with a canonical, private journal directory. Pass an argv
approved for the task. The runner starts the process with a minimal environment
and an owned scratch directory. It inherits no credentials or Docker context
variables from the caller. Use absolute executable paths when an executable is
outside the system PATH.

```sh
python -m aak.qa_resources --state /absolute/path/to/private-journal \
  run --task example-50 --timeout 30 -- python3 -c 'print("fixture passed")'

python -m aak.qa_resources --state /absolute/path/to/private-journal \
  reconcile RUN_ID

python -m aak.qa_resources --state /absolute/path/to/private-journal \
  reconcile RUN_ID --apply
```

The launcher records a private task/run lease before allocating scratch or
starting the job. Each native run has a dedicated Linux subreaper process.
Kernel ancestry includes children that detach into another session, and adopted
descendants stay under that subreaper when the launcher is killed. Cleanup
checks the supervisor's UID, start time, PID namespace and active subreaper role
before selecting descendants. It signals through a pidfd and verifies
that live descendants are gone. A bounded SIGTERM grace period precedes SIGKILL
for the leased process tree. The supervisor stops when the owner disappears.
Loss of both processes after job intent leaves process closure unresolved.
The reconciler preserves that condition for an authorized recovery.

Scratch is a fixed relative child of the leased run directory. Cleanup binds it
to device, inode and a private nonce marker. It moves the verified directory to
a lease-specific quarantine with atomic no-replace rename and rechecks its
held inode before deleting. A raced replacement is restored without overwrite
or preserved in quarantine. Unmarked, symlinked, mounted and ambiguous paths
produce an unresolved receipt. The only recursive cleanup is fd-based removal
inside the verified quarantine after scoped processes and containers settle.
Preserve the print
stream capped at 64 KiB, latest receipt and attempt receipts separately from
scratch. Apply your evidence retention to these records through existing
operations policy. The QA tool does not expire them.

Dry-run output lists the exact leased scratch path and identity, registered
container name and ID when applicable, and the process verification status.
Active runs are left with their owner. Reconciliation takes one run ID,
serializes recovery through the private journal lock, and reuses a verified
closure receipt on replay. Receipt identity binds the exact lease and its
retained observation. A live supervisor or contradictory scratch inventory
blocks closure and prevents the journal from releasing a concurrency slot.
A journal admits two active or unresolved runs by
default. In-process callers may configure one through eight. Job duration is
bounded to one hour, plus bounded setup and cleanup calls. Job exits preserve
their code. Timeout returns 124, graceful cancellation returns 128 plus signal,
and recovered owner loss records 125. Cleanup failure overrides these with 70.
The original outcome and code remain in the receipt.

For completion, a trusted host records the run ID as the owned resource and
links the hashed receipt on the exact tested candidate. A resource observation
is `closed` only when `cleanup == "closed"` and `left == []`. A successful
QA check also requires `outcome == "passed"` and `job_exit_code == 0`. The host
independently validates scope and retains the transaction and current
resource inventory. A caller-created JSON file grants no authority. Leave the
profile unchanged to roll back use. Recover a known outstanding run first, and
keep the journal and receipts for the task.

## Local Docker support and remaining evidence

The optional single-container backend uses the existing local Unix socket and
an immutable, already-present image ID. It checks the daemon identity and
reserves the run before creation. It inspects the immutable container ID, exact
name, image and nonce label. It stops and removes one verified container by
ID, with no volumes or network created for the run. Image-declared volumes are
rejected. The container uses no network, mounts, capabilities or healthcheck,
with a read-only root, unprivileged user, and CPU, memory, PIDs and logs capped.
Shares, Compose projects and independently created Docker networks and volumes
need their own ownership adapters and tests before they can enter this cleanup
path. Neither a matching name prefix nor a caller-provided label alone suffices.

Linux with pidfd and atomic no-replace rename support is required. The operator
must keep the journal and its quarantine exclusive to the trusted runner.
Concurrent writers with access to that private state are outside the supported
boundary. Use a stable host/PID namespace. The lease is a task boundary and
cleanup record. Actual client/OS permissions still govern what a QA command
can launch or modify. Keep side effects through independent daemons outside the
native QA command's capabilities and use the dedicated adapter when available.

```sh
python -m pytest -q tests/test_qa_resources.py
AAK_QA_TEST_IMAGE=sha256:APPROVED_LOCAL_IMAGE_ID \
  python -m pytest -q tests/test_qa_resources.py -k real_docker
```

The second command requires a verified local image with `/bin/sh` and a
runner that already has Docker socket access. A skipped or denied fixture
provides no Docker runtime evidence.
