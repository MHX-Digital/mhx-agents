"""Process contention and disposable Git evidence for the public lease draft."""

from contextlib import contextmanager
from dataclasses import replace
import fcntl
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time

import pytest
from aak import lease as lease_module

from aak.lease import (
    Candidate, Checkout, LeaseError, LeasePolicy, LeaseRequest, LeaseStore, ObservedMerge, PassingGate,
)


DIGEST = "b" * 64


def test_worktree_alias_cannot_bypass_reservation_identity(tmp_path):
    canonical = tmp_path / "canonical"
    canonical.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(canonical, target_is_directory=True)
    with pytest.raises(LeaseError, match="canonical"):
        request(alias)


def request(folder, task="task-1", *, branch="work/task-1"):
    return LeaseRequest(task, "owner:engineer", "fictional/widget", branch, str(folder / task),
                        "main", "a" * 40, "delegation:demo")


@contextmanager
def fixture_fence(lease, repo_path):
    with (repo_path / ".git" / "fixture-lease-effect.lock").open("a+b") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def store(path, **kwargs):
    connection = sqlite3.connect(path, timeout=10, isolation_level=None)
    kwargs.setdefault("closure_fence", fixture_fence)
    return LeaseStore(connection, **kwargs)


def test_intake_is_idempotent_and_reserves_an_expired_resource(tmp_path):
    clock = [100]
    database = tmp_path / "ledger.sqlite"
    ledger = store(database, policy=LeasePolicy(max_leases=1), clock=lambda: clock[0])
    scope = request(tmp_path)
    first = ledger.acquire(scope, ttl=5)
    reopened = store(database, policy=ledger.policy, clock=lambda: clock[0])
    assert reopened.acquire(scope, ttl=5) == first
    for different in [replace(scope, owner="another"), replace(scope, base_sha="c" * 40)]:
        with pytest.raises(LeaseError, match="different parameters"):
            reopened.acquire(different, ttl=5)
    with pytest.raises(LeaseError, match="different parameters"):
        reopened.acquire(scope, ttl=6)
    with pytest.raises(LeaseError, match="shared ledger policy"):
        store(database)
    clock[0] = first.expires_at
    with pytest.raises(LeaseError, match="expired"):
        reopened.renew(first.fence, ttl=10)
    with pytest.raises(LeaseError, match="WIP limit"):
        reopened.acquire(request(tmp_path, "task-2", branch="work/task-2"), ttl=5)
    assert reopened.inspect(scope.task_id) == first
    with pytest.raises(LeaseError, match="unverified resources"):
        reopened.reclaim(first.fence, ttl=10, reconcile=lambda lease, history: False)
    renewed = reopened.reclaim(first.fence, ttl=10, reconcile=lambda lease, history: lease == first and history == ())
    assert renewed.fence.version == first.fence.version + 1
    with pytest.raises(LeaseError, match="stale"):
        ledger.renew(first.fence, ttl=10)
    assert reopened.renew(renewed.fence, ttl=10).fence.version == renewed.fence.version + 1


PROCESS = """
from dataclasses import asdict
import json
from pathlib import Path
import sqlite3, sys, time
from aak.lease import LeaseError, LeasePolicy, LeaseRequest, LeaseStore

path, signal, ready, task, branch, worktree, cap = sys.argv[1:]
connection = sqlite3.connect(path, timeout=10, isolation_level=None)
ledger = LeaseStore(connection, policy=LeasePolicy(max_leases=int(cap)))
Path(ready).touch()
deadline = time.monotonic() + 10
while not Path(signal).exists():
    if time.monotonic() > deadline:
        raise RuntimeError("worker start signal timed out")
    time.sleep(.01)
try:
    req = LeaseRequest(task, "owner:engineer", "fictional/widget", branch, worktree, "main", "a"*40, "delegation:demo")
    answer = {"fence": asdict(ledger.acquire(req, ttl=60).fence)}
except LeaseError as exc:
    answer = {"error": str(exc)}
print(json.dumps(answer), flush=True)
"""


@pytest.mark.parametrize("reason,cap,branches,tasks", [
    ("branch or worktree", 2, ("work/base", "work/base/child"), ("task-a", "task-b")),
    ("WIP limit", 1, ("work/a", "work/b"), ("task-a", "task-b")),
    (None, 1, ("work/a", "work/a"), ("task-a", "task-a")),
])
def test_distinct_processes_share_wip_and_resource_fences(tmp_path, reason, cap, branches, tasks):
    db_path = tmp_path / "ledger.sqlite"
    ledger = store(db_path, policy=LeasePolicy(max_leases=cap))
    signal = tmp_path / "start"
    ready = [tmp_path / f"ready-{index}" for index in range(2)]
    workers = []
    try:
        for task, branch, receipt in zip(tasks, branches, ready):
            workers.append(subprocess.Popen([
                sys.executable, "-c", PROCESS, str(db_path), str(signal), str(receipt),
                task, branch, str(tmp_path / task), str(cap),
            ], cwd=tmp_path,
                env={"PATH": os.defpath, "HOME": str(tmp_path),
                     "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")},
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True))
        deadline = time.monotonic() + 10
        while not all(path.exists() for path in ready):
            if time.monotonic() > deadline:
                pytest.fail("lease subprocess did not reach the contention barrier")
            time.sleep(.01)
        signal.touch()
        results = []
        for child in workers:
            stdout, stderr = child.communicate(timeout=10)
            assert child.returncode == 0, stderr
            results.append(json.loads(stdout))
        assert ledger.db.execute("SELECT COUNT(*) FROM aak_leases").fetchone()[0] == 1
        if reason:
            assert sum("fence" in result for result in results) == 1
            denied = next(item["error"] for item in results if "error" in item)
            assert reason in denied
        else:
            assert results[0] == results[1] and "fence" in results[0]
    finally:
        for child in workers:
            if child.poll() is None:
                child.kill()
                child.communicate(timeout=5)


def git(root, *args):
    env = dict(os.environ, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    result = subprocess.run([
        "git", "-C", str(root), "-c", "user.name=Fixture Engineer", "-c", "user.email=fixture@example.invalid",
        "-c", "commit.gpgsign=false", "-c", f"core.hooksPath={os.devnull}", *args,
    ], capture_output=True, text=True, env=env, check=True, timeout=10)
    return result.stdout.strip()


def repository(folder):
    root = folder / "repo"
    root.mkdir()
    git(root, "init", "--initial-branch=main")
    (root / ".gitignore").write_text("private.cache\n", encoding="utf-8")
    (root / "README").write_text("fixture\n", encoding="utf-8")
    git(root, "add", ".gitignore", "README")
    git(root, "commit", "-m", "initial")
    git(root, "branch", "test")
    return root


def checkout(root, ledger, folder, *, owned=True):
    base = git(root, "rev-parse", "main")
    scope = replace(request(folder), base_sha=base)
    lease = ledger.acquire(scope, ttl=60)
    worktree = Path(scope.worktree)
    git(root, "worktree", "add", "-b", scope.branch, str(worktree), base)
    (worktree / "README").write_text("tested change\n", encoding="utf-8")
    git(worktree, "commit", "-am", "task candidate")
    observed = Checkout(git(worktree, "rev-parse", "HEAD"),
                        git(root, "rev-parse", "--path-format=absolute", "--git-common-dir"), owned, owned)
    return ledger.record_checkout(lease.fence, observed), worktree


def detect_merge(root, candidate):
    present = git(root, "rev-parse", candidate.target_ref)
    if present == candidate.base_sha:
        return None
    git(root, "merge-base", "--is-ancestor", candidate.head_sha, present)
    return ObservedMerge(candidate, present, DIGEST)


def gate_from_local_git(root, candidate):
    if (
        git(root, "rev-parse", candidate.source_ref) == candidate.head_sha
        and git(root, "rev-parse", candidate.target_ref) == candidate.base_sha
    ):
        return PassingGate(candidate, ("fixture:checked",), DIGEST)
    return None


def test_local_git_delivery_partial_restart_and_readonly_closure(tmp_path):
    root = repository(tmp_path)
    db_path = tmp_path / "ledger.sqlite"
    configured = {
        "integration_gate": lambda lease, candidate: gate_from_local_git(root, candidate),
        "observe_merge": lambda candidate: detect_merge(root, candidate),
    }
    ledger = store(db_path, **configured)
    lease, worktree = checkout(root, ledger, tmp_path)
    test_candidate = Candidate(lease.request.task_id, lease.request.repo, 1, lease.request.branch, "test",
                               git(root, "rev-parse", "test"), lease.checkout.head_sha)
    dev_only = store(db_path)
    with pytest.raises(LeaseError, match="trusted passing gate"):
        dev_only.prepare_promotion(lease.fence, test_candidate)
    with pytest.raises(LeaseError, match="trusted passing gate"):
        ledger.prepare_promotion(lease.fence, replace(test_candidate, base_sha="c" * 40))
    with pytest.raises(LeaseError, match="next fenced stage"):
        ledger.prepare_promotion(lease.fence, replace(test_candidate, target_ref="main"))

    first, fresh = ledger.prepare_promotion(lease.fence, test_candidate)
    assert fresh and ledger.prepare_promotion(lease.fence, test_candidate) == (first, False)
    assert dev_only.prepare_promotion(lease.fence, test_candidate) == (first, False)
    with pytest.raises(LeaseError, match="outcome uncertain"):
        ledger.confirm_promotion(lease.fence, first.intent_id)
    with pytest.raises(LeaseError, match="before closure"):
        ledger.close(lease.fence, root, disposition="cancelled")
    assert git(root, "rev-parse", "test") == test_candidate.base_sha

    # Only fixture code carries out Git mutations. Reopen after a merge
    # without a database receipt to prove that the intent is reconciled.
    git(root, "switch", "test")
    git(root, "merge", "--no-ff", "--no-edit", lease.request.branch)
    reopened = store(db_path, **configured)
    assert reopened.prepare_promotion(lease.fence, test_candidate) == (first, False)
    stage_one = reopened.confirm_promotion(lease.fence, first.intent_id)
    assert stage_one.observed.result_sha == git(root, "rev-parse", "test")
    assert reopened.confirm_promotion(lease.fence, first.intent_id) == stage_one

    main_candidate = Candidate(lease.request.task_id, lease.request.repo, 2, "test", "main",
                               git(root, "rev-parse", "main"), stage_one.observed.result_sha)
    with pytest.raises(LeaseError, match="next fenced stage"):
        reopened.prepare_promotion(lease.fence, replace(main_candidate, head_sha=lease.checkout.head_sha))
    second, fresh = reopened.prepare_promotion(lease.fence, main_candidate)
    assert fresh
    git(root, "switch", "main")
    git(root, "merge", "--no-ff", "--no-edit", "test")
    final = reopened.confirm_promotion(lease.fence, second.intent_id)
    assert final.observed.result_sha == git(root, "rev-parse", "main")

    ignored = worktree / "private.cache"
    ignored.write_text("local material\n", encoding="utf-8")
    dirty = reopened.cleanup_plan(lease.request.task_id, root)
    assert dirty.worktree_state == "preserve_dirty"
    assert dirty.branch_state == "preserve_checked_out"
    assert ignored.is_file()
    with pytest.raises(LeaseError, match="verified disposal"):
        reopened.close(lease.fence, root, disposition="completed")
    ignored.unlink()
    assert reopened.cleanup_plan(lease.request.task_id, root).worktree_state == "eligible"
    git(root, "worktree", "remove", str(worktree))
    assert reopened.cleanup_plan(lease.request.task_id, root).branch_state == "eligible"
    git(root, "branch", "-d", lease.request.branch)
    closure = reopened.close(lease.fence, root, disposition="completed")
    assert (closure.branch_state, closure.worktree_state) == ("absent", "absent")
    assert closure.delivered_sha == final.observed.result_sha
    assert reopened.closure(lease.request.task_id) == closure
    assert reopened.close(lease.fence, root, disposition="completed") == closure


def test_owned_unmerged_and_preexisting_work_are_preserved(tmp_path):
    for owned, expected in ((True, "preserve_unmerged"), (False, "preserve_preexisting")):
        folder = tmp_path / str(owned)
        folder.mkdir()
        root = repository(folder)
        ledger = store(folder / "ledger.sqlite")
        lease, worktree = checkout(root, ledger, folder, owned=owned)
        report = ledger.cleanup_plan(lease.request.task_id, root)
        assert (report.branch_state, report.worktree_state) == (expected, expected)
        assert ledger.close(lease.fence, root, disposition="cancelled") == report
        assert worktree.is_dir()
        assert git(root, "rev-parse", lease.request.branch) == lease.checkout.head_sha


def test_callback_cannot_authorize_changed_lease_snapshot(tmp_path):
    root = repository(tmp_path)
    db_path = tmp_path / "ledger.sqlite"
    actor = store(db_path)
    lease, worktree = checkout(root, actor, tmp_path)

    def racing_gate(observed, candidate):
        actor.renew(lease.fence, ttl=60)
        return PassingGate(candidate, ("fixture:checked",), DIGEST)

    ledger = store(db_path, integration_gate=racing_gate)
    candidate = Candidate(lease.request.task_id, lease.request.repo, 1, lease.request.branch, "test",
                          git(root, "rev-parse", "test"), lease.checkout.head_sha)
    with pytest.raises(LeaseError, match="stale"):
        ledger.prepare_promotion(lease.fence, candidate)
    assert ledger.promotions(lease.request.task_id) == ()


def test_preexisting_ownership_cannot_be_upgraded(tmp_path):
    root = repository(tmp_path)
    ledger = store(tmp_path / "ledger.sqlite")
    lease, _ = checkout(root, ledger, tmp_path, owned=False)
    with pytest.raises(LeaseError, match="ownership is immutable"):
        ledger.record_checkout(lease.fence, replace(lease.checkout, worktree_created=True),
                               previous_head=lease.checkout.head_sha)


def test_closed_unmerged_pr_is_observed_before_a_new_intent_or_cancellation(tmp_path):
    root = repository(tmp_path)
    effects = {}
    ledger = store(tmp_path / "ledger.sqlite",
                   integration_gate=lambda lease, candidate: gate_from_local_git(root, candidate),
                   observe_merge=lambda candidate: effects.get(candidate.pr))
    lease, worktree = checkout(root, ledger, tmp_path)
    first = Candidate(lease.request.task_id, lease.request.repo, 1, lease.request.branch, "test",
                      git(root, "rev-parse", "test"), lease.checkout.head_sha)
    pending, fresh = ledger.prepare_promotion(lease.fence, first)
    assert fresh
    alternate = replace(first, pr=2)
    with pytest.raises(LeaseError, match="requires reconciliation"):
        ledger.prepare_promotion(lease.fence, alternate)
    effects[1] = ObservedMerge(first, None, DIGEST, "closed_without_merge")
    assert ledger.confirm_promotion(lease.fence, pending.intent_id).observed == effects[1]
    assert ledger.prepare_promotion(lease.fence, first) == (ledger.promotions(first.task_id)[0], False)
    replacement, fresh = ledger.prepare_promotion(lease.fence, alternate)
    assert fresh
    effects[2] = ObservedMerge(alternate, None, DIGEST, "closed_without_merge")
    ledger.confirm_promotion(lease.fence, replacement.intent_id)
    assert ledger.close(lease.fence, root, disposition="cancelled").worktree_state == "preserve_unmerged"
    assert worktree.is_dir()


def test_pr_identity_and_pending_work_budget_are_shared(tmp_path):
    database = tmp_path / "pr.sqlite"
    policy = LeasePolicy(max_pending_prs=1)
    gate = lambda lease, candidate: PassingGate(candidate, ("fixture:checked",), DIGEST)
    first_store = store(database, policy=policy, integration_gate=gate)
    other_store = store(database, policy=policy, integration_gate=gate)
    one = first_store.acquire(request(tmp_path, "one", branch="work/one"), ttl=30)
    two = other_store.acquire(request(tmp_path, "two", branch="work/two"), ttl=30)
    for ledger, lease in [(first_store, one), (other_store, two)]:
        ledger.record_checkout(lease.fence, Checkout("d" * 40, str(tmp_path / "db"), False, False))
    first = Candidate(one.request.task_id, one.request.repo, 3, "work/one", "test", "a" * 40, "d" * 40)
    second = replace(first, task_id=two.request.task_id, source_ref="work/two")
    first_store.prepare_promotion(one.fence, first)
    with pytest.raises(LeaseError, match="PR already owned"):
        other_store.prepare_promotion(two.fence, second)
    with pytest.raises(LeaseError, match="PR WIP limit"):
        other_store.prepare_promotion(two.fence, replace(second, pr=4))


def test_expiry_during_verification_cannot_register_promotion(tmp_path):
    clock = [0]

    def gate(lease, candidate):
        clock[0] = lease.expires_at
        return PassingGate(candidate, ("fixture:checked",), DIGEST)

    ledger = store(tmp_path / "ledger.sqlite", clock=lambda: clock[0], integration_gate=gate)
    lease = ledger.acquire(request(tmp_path), ttl=1)
    ledger.record_checkout(lease.fence, Checkout("d" * 40, str(tmp_path / "db"), False, False))
    candidate = Candidate(lease.request.task_id, lease.request.repo, 1, lease.request.branch, "test",
                          lease.request.base_sha, "d" * 40)
    with pytest.raises(LeaseError, match="lease expired"):
        ledger.prepare_promotion(lease.fence, candidate)
    assert ledger.promotions(lease.request.task_id) == ()


def test_unverified_checkout_keeps_ambiguous_ownership_reserved(tmp_path):
    root = repository(tmp_path)
    ledger = store(tmp_path / "ledger.sqlite")
    lease = ledger.acquire(request(tmp_path), ttl=30)
    report = ledger.cleanup_plan(lease.request.task_id, root)
    assert (report.branch_state, report.worktree_state) == ("preserve_unverified", "preserve_unverified")
    with pytest.raises(LeaseError, match="resource ownership requires reconciliation"):
        ledger.close(lease.fence, root, disposition="cancelled")
    with pytest.raises(LeaseError, match="branch or worktree"):
        ledger.acquire(request(tmp_path, "another"), ttl=30)


def test_a_worktree_path_cannot_overlap_in_another_repository(tmp_path):
    ledger = store(tmp_path / "ledger.sqlite")
    primary = request(tmp_path)
    ledger.acquire(primary, ttl=30)
    other = replace(request(tmp_path, "other"), repo="fictional/other", branch="work/other",
                    worktree=str(Path(primary.worktree) / "nested"))
    with pytest.raises(LeaseError, match="branch or worktree"):
        ledger.acquire(other, ttl=30)


@pytest.mark.parametrize("flag", ["--assume-unchanged", "--skip-worktree"])
def test_git_index_flags_never_hide_dirty_worktree_from_cleanup(tmp_path, flag):
    root = repository(tmp_path)
    ledger = store(tmp_path / "ledger.sqlite")
    current, worktree = checkout(root, ledger, tmp_path)
    git(worktree, "update-index", flag, "README")
    (worktree / "README").write_text("local modification\n", encoding="utf-8")
    assert git(worktree, "status", "--porcelain") == ""
    report = lease_module.inspect_cleanup(current, root, current.checkout.head_sha)
    assert report.worktree_state == "preserve_index_flags"
    assert (worktree / "README").read_text() == "local modification\n"


def test_worktree_replaced_with_same_ref_and_head_remains_reserved(tmp_path):
    root = repository(tmp_path)
    ledger = store(tmp_path / "ledger.sqlite")
    current, worktree = checkout(root, ledger, tmp_path)
    moved = tmp_path / "held"
    git(root, "worktree", "move", str(worktree), str(moved))
    git(moved, "checkout", "--detach", current.checkout.head_sha)
    git(root, "worktree", "add", str(worktree), current.request.branch)
    assert git(worktree, "rev-parse", "HEAD") == current.checkout.head_sha
    assert lease_module.inspect_cleanup(current, root, current.checkout.head_sha).worktree_state == (
        "preserve_generation_changed"
    )
    with pytest.raises(LeaseError, match="resource ownership requires reconciliation"):
        ledger.close(current.fence, root, disposition="cancelled")


def change_gitfile_metadata(gitfile):
    original = gitfile.stat()
    os.chmod(gitfile, original.st_mode ^ 0o100)
    os.chmod(gitfile, original.st_mode)
    current = gitfile.stat()
    assert (original.st_dev, original.st_ino, original.st_mtime_ns) == (
        current.st_dev, current.st_ino, current.st_mtime_ns,
    )
    assert current.st_ctime_ns > original.st_ctime_ns


def generation_witness(previous, history):
    # Supply a trusted host witness in these disposable ledger fixtures.
    ctime = previous.checkout.worktree_generation[-1]
    return lease_module.WorktreeGenerationWitness(ctime - 2, ctime - 1, DIGEST)


def advance_worktree(worktree):
    (worktree / "README").write_text("verified revision\n", encoding="utf-8")
    git(worktree, "commit", "-am", "verified revision")
    return git(worktree, "rev-parse", "HEAD")


def test_generation_reconciliation_records_fast_forward_before_checkout_update(tmp_path):
    root = repository(tmp_path)
    database = tmp_path / "ledger.sqlite"
    ledger = store(database, integration_gate=lambda lease, candidate: gate_from_local_git(root, candidate))
    lease, worktree = checkout(root, ledger, tmp_path)
    gitfile = worktree / ".git"
    content = gitfile.read_bytes()
    change_gitfile_metadata(gitfile)
    observed_head = advance_worktree(worktree)
    with pytest.raises(LeaseError, match="ownership is immutable"):
        ledger.record_checkout(
            lease.fence, replace(lease.checkout, head_sha=observed_head, worktree_generation=None),
            previous_head=lease.checkout.head_sha,
        )
    with pytest.raises(LeaseError, match="identity, registration or contents"):
        ledger.reconcile_worktree_generation(lease.fence, root, observe=generation_witness)
    assert ledger.inspect(lease.request.task_id) == lease

    receipt = ledger.reconcile_worktree_generation(
        lease.fence, root, observe=generation_witness, observed_head=observed_head,
    )

    reopened = store(database, integration_gate=lambda lease, candidate: gate_from_local_git(root, candidate))
    task = lease.request.task_id
    refreshed = reopened.require_active(lease.fence)
    assert refreshed.checkout == replace(lease.checkout, head_sha=observed_head, worktree_generation=receipt.generation)
    assert receipt.previous_generation == lease.checkout.worktree_generation
    assert receipt.head_sha == lease.checkout.head_sha
    assert reopened.generation_reconciliations(task) == (receipt,)
    assert gitfile.read_bytes() == content
    assert git(worktree, "status", "--porcelain") == ""
    assert git(worktree, "rev-parse", "HEAD") == observed_head
    candidate = Candidate(task, lease.request.repo, 1, lease.request.branch, "test",
                          git(root, "rev-parse", "test"), observed_head)
    assert reopened.prepare_promotion(lease.fence, candidate)[1]


@pytest.mark.parametrize("condition,error", [
    ("invalid_sha", "observed head"),
    ("wrong_ref", "registration or contents"),
    ("non_fast_forward", "recorded checkout head"),
    ("missing_base_ancestry", "reserved base"),
    ("dirty", "registration or contents"),
    ("new_inode", "physical identity"),
    ("new_birth", "birth time"),
    ("unobserved", "host evidence"),
    ("stale_fence", "stale"),
    ("worktree_changed_while_observing", "changed during"),
    ("already_promoted", "checkout cannot change after promotion begins"),
])
def test_generation_reconciliation_rejects_unverified_head_advance(tmp_path, condition, error):
    root = repository(tmp_path)
    ledger = store(
        tmp_path / "ledger.sqlite",
        integration_gate=lambda lease, candidate: gate_from_local_git(root, candidate),
        observe_merge=lambda candidate: detect_merge(root, candidate),
    )
    lease, worktree = checkout(root, ledger, tmp_path)
    task = lease.request.task_id
    gitfile = worktree / ".git"
    witness = generation_witness
    if condition == "already_promoted":
        candidate = Candidate(task, lease.request.repo, 1, lease.request.branch, "test",
                              git(root, "rev-parse", "test"), lease.checkout.head_sha)
        promotion, _ = ledger.prepare_promotion(lease.fence, candidate)
        git(root, "switch", "test")
        git(root, "merge", "--no-ff", "--no-edit", lease.request.branch)
        ledger.confirm_promotion(lease.fence, promotion.intent_id)
    elif condition == "missing_base_ancestry":
        tree = git(worktree, "rev-parse", "HEAD^{tree}")
        independent = git(worktree, "commit-tree", tree, "-m", "unrelated root")
        git(worktree, "reset", "--hard", independent)
        lease = ledger.record_checkout(lease.fence, replace(lease.checkout, head_sha=independent),
                                       previous_head=lease.checkout.head_sha)
    elif condition == "non_fast_forward":
        git(worktree, "reset", "--hard", lease.request.base_sha)

    observed_head = advance_worktree(worktree)
    change_gitfile_metadata(gitfile)
    fence = lease.fence
    if condition == "invalid_sha":
        observed_head = lease.request.branch
    elif condition == "wrong_ref":
        git(worktree, "commit", "--allow-empty", "-m", "different checkout head")
    elif condition == "dirty":
        (worktree / "README").write_text("pending edit\n", encoding="utf-8")
    elif condition == "new_inode":
        replacement = worktree / "replacement"
        replacement.write_bytes(gitfile.read_bytes())
        replacement.replace(gitfile)
    elif condition == "new_birth":
        def witness(previous, history):
            return replace(generation_witness(previous, history), gitfile_birth_ns=gitfile.stat().st_ctime_ns)
    elif condition == "unobserved":
        witness = lambda previous, history: None
    elif condition == "stale_fence":
        lease = ledger.renew(fence, ttl=60)
    elif condition == "worktree_changed_while_observing":
        def witness(previous, history):
            git(worktree, "commit", "--allow-empty", "-m", "head changed during observation")
            return generation_witness(previous, history)

    with pytest.raises(LeaseError, match=error):
        ledger.reconcile_worktree_generation(fence, root, observe=witness, observed_head=observed_head)
    assert ledger.inspect(task) == lease
    assert ledger.generation_reconciliations(task) == ()


def test_generation_reconciliation_keeps_confirmed_promotion_and_audit(tmp_path):
    root = repository(tmp_path)
    db_path = tmp_path / "ledger.sqlite"
    configured = {
        "integration_gate": lambda lease, candidate: gate_from_local_git(root, candidate),
        "observe_merge": lambda candidate: detect_merge(root, candidate),
    }
    ledger = store(db_path, **configured)
    lease, worktree = checkout(root, ledger, tmp_path)
    task = lease.request.task_id
    candidate = Candidate(task, lease.request.repo, 1, lease.request.branch, "test",
                          git(root, "rev-parse", "test"), lease.checkout.head_sha)
    promotion, fresh = ledger.prepare_promotion(lease.fence, candidate)
    assert fresh
    git(root, "switch", "test")
    git(root, "merge", "--no-ff", "--no-edit", lease.request.branch)
    confirmed = ledger.confirm_promotion(lease.fence, promotion.intent_id)
    gitfile = worktree / ".git"
    content = gitfile.read_bytes()
    change_gitfile_metadata(gitfile)
    assert gitfile.read_bytes() == content
    assert ledger.cleanup_plan(task, root).worktree_state == "preserve_generation_changed"

    def observe(previous, history):
        assert previous == lease and history == (confirmed,)
        return generation_witness(previous, history)

    receipt = ledger.reconcile_worktree_generation(lease.fence, root, observe=observe)
    reopened = store(db_path, **configured)
    assert reopened.generation_reconciliations(task) == (receipt,)
    assert receipt.previous_generation == lease.checkout.worktree_generation
    assert receipt.generation == reopened.inspect(task).checkout.worktree_generation
    assert receipt.head_sha == lease.checkout.head_sha
    assert receipt.witness.evidence_sha256 == DIGEST
    assert reopened.require_active(lease.fence).fence == lease.fence
    assert reopened.cleanup_plan(task, root).worktree_state == "preserve_unmerged"
    assert reopened.prepare_promotion(lease.fence, candidate) == (confirmed, False)
    with pytest.raises(LeaseError, match="no newer"):
        reopened.reconcile_worktree_generation(lease.fence, root, observe=observe)
    assert reopened.generation_reconciliations(task) == (receipt,)


@pytest.mark.parametrize("change", ["replace", "rewrite", "dirty", "new_birth"])
def test_generation_reconciliation_rejects_changed_identity_or_content(tmp_path, change):
    root = repository(tmp_path)
    ledger = store(tmp_path / "ledger.sqlite")
    lease, worktree = checkout(root, ledger, tmp_path)
    gitfile = worktree / ".git"
    witness = generation_witness
    if change == "replace":
        replacement = worktree / "replacement"
        replacement.write_bytes(gitfile.read_bytes())
        replacement.replace(gitfile)
        assert gitfile.stat().st_ino != lease.checkout.worktree_generation[3]
        assert git(worktree, "rev-parse", "HEAD") == lease.checkout.head_sha
    elif change == "rewrite":
        gitfile.write_bytes(gitfile.read_bytes())
        assert gitfile.stat().st_ino == lease.checkout.worktree_generation[3]
    else:
        change_gitfile_metadata(gitfile)
        if change == "dirty":
            (worktree / "private.cache").write_text("untracked operator data")
        else:
            witness = lambda previous, history: replace(
                generation_witness(previous, history), gitfile_birth_ns=gitfile.stat().st_ctime_ns,
            )
    assert ledger.cleanup_plan(lease.request.task_id, root).worktree_state == "preserve_generation_changed"
    with pytest.raises(LeaseError, match="identity|contents|birth|write time"):
        ledger.reconcile_worktree_generation(lease.fence, root, observe=witness)
    assert ledger.inspect(lease.request.task_id) == lease
    assert ledger.generation_reconciliations(lease.request.task_id) == ()


def test_generation_reconciliation_requires_host_fence_and_resolved_effects(tmp_path):
    root = repository(tmp_path)
    db_path = tmp_path / "ledger.sqlite"
    ledger = store(db_path, integration_gate=lambda lease, candidate: gate_from_local_git(root, candidate))
    lease, worktree = checkout(root, ledger, tmp_path)
    change_gitfile_metadata(worktree / ".git")
    unprotected = store(db_path, closure_fence=None)
    with pytest.raises(LeaseError, match="host fence"):
        unprotected.reconcile_worktree_generation(lease.fence, root, observe=generation_witness)
    with pytest.raises(LeaseError, match="host evidence"):
        ledger.reconcile_worktree_generation(lease.fence, root, observe=lambda *args: None)
    candidate = Candidate(lease.request.task_id, lease.request.repo, 1, lease.request.branch, "test",
                          git(root, "rev-parse", "test"), lease.checkout.head_sha)
    ledger.prepare_promotion(lease.fence, candidate)
    with pytest.raises(LeaseError, match="promotion outcome"):
        ledger.reconcile_worktree_generation(lease.fence, root, observe=generation_witness)
    assert ledger.inspect(lease.request.task_id) == lease


def test_staging_advance_uses_only_one_independently_verified_pair(tmp_path):
    root = repository(tmp_path)
    db_path = tmp_path / "ledger.sqlite"
    configured = {
        "integration_gate": lambda lease, candidate: gate_from_local_git(root, candidate),
        "observe_merge": lambda candidate: detect_merge(root, candidate),
    }
    ledger = store(db_path, **configured)
    lease, _ = checkout(root, ledger, tmp_path)
    scope = lease.request
    first = Candidate(scope.task_id, scope.repo, 1, scope.branch, "test",
                      git(root, "rev-parse", "test"), lease.checkout.head_sha)
    intent, fresh = ledger.prepare_promotion(lease.fence, first)
    assert fresh
    git(root, "switch", "test")
    git(root, "merge", "--no-ff", "--no-edit", scope.branch)
    observed = ledger.confirm_promotion(lease.fence, intent.intent_id)

    git(root, "switch", "-c", "work/separate-review")
    (root / "policy.txt").write_text("reviewed maintenance\n", encoding="utf-8")
    git(root, "add", "policy.txt")
    git(root, "commit", "-m", "reviewed maintenance")
    admitted = Candidate("maintenance", scope.repo, 2, "work/separate-review", "test",
                         observed.observed.result_sha, git(root, "rev-parse", "HEAD"))
    git(root, "switch", "test")
    git(root, "merge", "--no-ff", "--no-edit", admitted.source_ref)
    bridge = ObservedMerge(admitted, git(root, "rev-parse", "test"), DIGEST)
    promote = Candidate(scope.task_id, scope.repo, 3, "test", "main",
                        git(root, "rev-parse", "main"), bridge.result_sha)

    with pytest.raises(LeaseError, match="next fenced stage"):
        ledger.prepare_promotion(lease.fence, promote)
    with pytest.raises(LeaseError, match="host evidence"):
        ledger.record_staging_advance(lease.fence, root, promote, staged_merge=bridge, observe=lambda *args: None)
    with pytest.raises(LeaseError, match="exact|parents"):
        ledger.record_staging_advance(lease.fence, root, promote,
                                      staged_merge=replace(bridge, candidate=replace(admitted, head_sha=first.head_sha)),
                                      observe=lambda *args: DIGEST)
    assert ledger.staging_advance(scope.task_id) is None

    def observe(previous, history, pair, staging_merge):
        assert previous == lease and history == (observed,)
        assert pair == promote and staging_merge == bridge
        return DIGEST

    receipt = ledger.record_staging_advance(lease.fence, root, promote, staged_merge=bridge, observe=observe)
    reopened = store(db_path, **configured)
    assert reopened.staging_advance(scope.task_id) == receipt
    assert reopened.record_staging_advance(lease.fence, root, promote, staged_merge=bridge, observe=observe) == receipt
    assert reopened.promotions(scope.task_id) == (observed,)
    with pytest.raises(LeaseError, match="parameters changed"):
        reopened.record_staging_advance(lease.fence, root, replace(promote, pr=4), staged_merge=bridge, observe=observe)
    with pytest.raises(LeaseError, match="next fenced stage"):
        reopened.prepare_promotion(lease.fence, replace(promote, head_sha=observed.observed.result_sha))
    with pytest.raises(LeaseError, match="next fenced stage"):
        reopened.prepare_promotion(lease.fence, replace(promote, pr=4))
    with pytest.raises(LeaseError, match="trusted passing gate"):
        store(db_path).prepare_promotion(lease.fence, promote)
    main_intent, fresh = reopened.prepare_promotion(lease.fence, promote)
    assert fresh
    assert reopened.prepare_promotion(lease.fence, promote) == (main_intent, False)
    assert reopened.promotions(scope.task_id)[0] == observed


def test_original_worktree_moved_to_another_registered_path_is_not_absent(tmp_path):
    root = repository(tmp_path)
    ledger = store(tmp_path / "ledger.sqlite")
    current, worktree = checkout(root, ledger, tmp_path)
    moved = tmp_path / "held"
    git(root, "worktree", "move", str(worktree), str(moved))
    assert not worktree.exists() and moved.is_dir()
    assert ledger.cleanup_plan(current.request.task_id, root).worktree_state == "preserve_generation_moved"
    with pytest.raises(LeaseError, match="resource ownership requires reconciliation"):
        ledger.close(current.fence, root, disposition="cancelled")
    assert ledger.closure(current.request.task_id) is None


def test_closure_without_a_host_fence_or_with_a_changed_ref_cannot_release_slot(tmp_path, monkeypatch):
    root = repository(tmp_path)
    database = tmp_path / "ledger.sqlite"
    ledger = store(database)
    unprotected = store(database, closure_fence=None)
    scope = replace(request(tmp_path), base_sha=git(root, "rev-parse", "main"))
    lease = ledger.acquire(scope, ttl=30)
    git(root, "worktree", "add", "-b", scope.branch, scope.worktree, scope.base_sha)
    common = git(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
    lease = ledger.record_checkout(lease.fence, Checkout(scope.base_sha, common, True, True))
    git(root, "worktree", "remove", scope.worktree)
    git(root, "branch", "-d", scope.branch)
    with pytest.raises(LeaseError, match="trusted Git resource fence"):
        unprotected.close(lease.fence, root, disposition="cancelled")

    observation = lease_module.inspect_cleanup
    changed = False

    def observe_then_change(*args):
        nonlocal changed
        report = observation(*args)
        if not changed:
            assert report.branch_state == "absent"
            # Model a competing external writer that ignores the fixture lock.
            git(root, "branch", scope.branch, scope.base_sha)
            changed = True
        return report

    monkeypatch.setattr(lease_module, "inspect_cleanup", observe_then_change)
    with pytest.raises(LeaseError, match="Git resources changed during closure inspection"):
        ledger.close(lease.fence, root, disposition="cancelled")
    assert ledger.closure(scope.task_id) is None
    assert ledger.require_active(lease.fence) == lease
    assert git(root, "rev-parse", scope.branch) == scope.base_sha
