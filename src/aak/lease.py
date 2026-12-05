"""Durable Git task ownership on a caller-owned SQLite connection.

Adapters supply authenticated identities and independent observations. This
module serializes reservations and receipts. It never performs Git mutations.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import time
from typing import Callable, ContextManager


class LeaseError(ValueError):
    pass


_MAX_WORKTREE_BYTES = 512 * 1024 * 1024
_MAX_WORKTREE_FILES = 20000
_MAX_GITFILE_BYTES = 4096


def _json(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _hash(value) -> str:
    return hashlib.sha256(_json(value).encode()).hexdigest()


def _sha(value: str) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", value))


def _digest(value: str) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"[a-f0-9]{64}", value))


def _id(value: str) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", value))


def _ref(value: str) -> bool:
    return (
        isinstance(value, str) and bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}", value))
        and value != "HEAD" and not value.startswith("refs/") and ".." not in value
        and all(part and not part.startswith(".") and not part.endswith((".", ".lock")) for part in value.split("/"))
    )


def _path(value: str) -> str:
    if not isinstance(value, str) or not Path(value).is_absolute() or any(ord(char) < 32 for char in value):
        raise LeaseError("worktree and Git directory paths must be absolute")
    normalized = os.path.normpath(value)
    if str(Path(normalized).resolve()) != normalized:
        raise LeaseError("worktree and Git directory paths must be canonical without symlink aliases")
    return normalized


def _overlap(left: str, right: str) -> bool:
    return left == right or left.startswith(right + "/") or right.startswith(left + "/")


def _worktrees_overlap(left: str, right: str) -> bool:
    left_path, right_path = Path(left), Path(right)
    return left_path.is_relative_to(right_path) or right_path.is_relative_to(left_path)


@dataclass(frozen=True)
class LeasePolicy:
    targets: tuple[str, ...] = ("test", "main")
    max_leases: int = 3
    max_pending_prs: int = 3
    max_ttl_seconds: int = 86400

    def __post_init__(self):
        if (
            not isinstance(self.targets, tuple) or not 1 <= len(self.targets) <= 8
            or any(not _ref(ref) for ref in self.targets)
            or len(set(self.targets)) != len(self.targets)
            or any(_overlap(left, right) for index, left in enumerate(self.targets) for right in self.targets[index + 1:])
            or any(type(cap) is not int or cap < 1 for cap in (self.max_leases, self.max_pending_prs, self.max_ttl_seconds))
        ):
            raise LeaseError("invalid lease policy")


@dataclass(frozen=True)
class LeaseRequest:
    task_id: str
    owner: str
    repo: str
    branch: str
    worktree: str
    base_ref: str
    base_sha: str
    delegation_id: str

    def __post_init__(self):
        if (
            not all(map(_id, (self.task_id, self.owner, self.delegation_id)))
            or not isinstance(self.repo, str)
            or not re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,99}/[a-z0-9][a-z0-9_.-]{0,99}", self.repo)
            or not _ref(self.branch) or not _ref(self.base_ref) or not _sha(self.base_sha)
        ):
            raise LeaseError("invalid task reservation")
        canonical_path = _path(self.worktree)
        if canonical_path == Path(canonical_path).anchor:
            raise LeaseError("worktree cannot be a filesystem root")
        object.__setattr__(self, "worktree", canonical_path)


@dataclass(frozen=True)
class Fence:
    task_id: str
    owner: str
    version: int


@dataclass(frozen=True)
class Checkout:
    """Trusted adapter observation of the exact reserved checkout and ownership."""

    head_sha: str
    git_common_dir: str
    branch_created: bool
    worktree_created: bool
    worktree_generation: tuple[int, int, int, int, int] | None = None

    def __post_init__(self):
        if not _sha(self.head_sha) or type(self.branch_created) is not bool or type(self.worktree_created) is not bool:
            raise LeaseError("invalid checkout observation")
        object.__setattr__(self, "git_common_dir", _path(self.git_common_dir))
        if self.worktree_generation is not None:
            value = self.worktree_generation
            if (not self.worktree_created or not isinstance(value, (tuple, list)) or len(value) != 5
                    or any(type(member) is not int or member < 0 for member in value)):
                raise LeaseError("invalid worktree generation")
            object.__setattr__(self, "worktree_generation", tuple(value))


@dataclass(frozen=True)
class Lease:
    request: LeaseRequest
    fence: Fence
    expires_at: int
    checkout: Checkout | None
    disposition: str | None


@dataclass(frozen=True)
class Candidate:
    task_id: str
    repo: str
    pr: int
    source_ref: str
    target_ref: str
    base_sha: str
    head_sha: str

    def __post_init__(self):
        if (type(self.pr) is not int or self.pr < 1 or not _ref(self.source_ref) or not _ref(self.target_ref)
                or not _sha(self.base_sha) or not _sha(self.head_sha)):
            raise LeaseError("invalid integration candidate")


@dataclass(frozen=True)
class PassingGate:
    candidate: Candidate
    checks: tuple[str, ...]
    verification_sha256: str


@dataclass(frozen=True)
class ObservedMerge:
    candidate: Candidate
    result_sha: str | None
    receipt_sha256: str
    outcome: str = "merged"


@dataclass(frozen=True)
class Promotion:
    intent_id: str
    candidate: Candidate
    checks: tuple[str, ...]
    verification_sha256: str
    observed: ObservedMerge | None = None


@dataclass(frozen=True)
class Closure:
    task_id: str
    lease_version: int
    branch: str
    worktree: str
    branch_state: str
    worktree_state: str
    delivered_sha: str | None


@dataclass(frozen=True)
class WorktreeGenerationWitness:
    """Host evidence for precise creation times and reconciled task effects."""

    worktree_birth_ns: int
    gitfile_birth_ns: int
    evidence_sha256: str

    def __post_init__(self):
        if (any(type(value) is not int or value <= 0 for value in (self.worktree_birth_ns, self.gitfile_birth_ns))
                or not _digest(self.evidence_sha256)):
            raise LeaseError("invalid trusted worktree generation evidence")


@dataclass(frozen=True)
class WorktreeGenerationReconciliation:
    task_id: str
    lease_version: int
    previous_generation: tuple[int, int, int, int, int]
    generation: tuple[int, int, int, int, int]
    head_sha: str
    gitfile_sha256: str
    promotion_history_sha256: str
    witness: WorktreeGenerationWitness
    observed_at: int


@dataclass(frozen=True)
class StagingAdvance:
    lease_version: int
    prior_merge_sha: str
    candidate: Candidate
    staged_merge: ObservedMerge
    tree_sha: str
    evidence_sha256: str


class LeaseStore:
    def __init__(
        self,
        db: sqlite3.Connection,
        *,
        policy: LeasePolicy = LeasePolicy(),
        clock: Callable[[], float] = time.time,
        integration_gate: Callable[[Lease, Candidate], PassingGate | None] | None = None,
        observe_merge: Callable[[Candidate], ObservedMerge | None] | None = None,
        closure_fence: Callable[[Lease, Path], ContextManager[None]] | None = None,
    ):
        self.db = db
        self.policy = policy
        self.clock = clock
        self.integration_gate = integration_gate
        self.observe_merge = observe_merge
        self.closure_fence = closure_fence
        with self._write():
            db.execute("CREATE TABLE IF NOT EXISTS aak_lease_policy (id INTEGER PRIMARY KEY CHECK(id=1), policy TEXT NOT NULL)")
            db.execute("""
                CREATE TABLE IF NOT EXISTS aak_leases (
                    task_id TEXT PRIMARY KEY, request TEXT NOT NULL, initial_ttl INTEGER NOT NULL,
                    version INTEGER NOT NULL, expires_at INTEGER NOT NULL, checkout TEXT,
                    disposition TEXT, closure TEXT
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS aak_promotions (
                    intent_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, repo TEXT NOT NULL,
                    pr INTEGER NOT NULL, candidate TEXT NOT NULL, gate TEXT NOT NULL, observation TEXT,
                    UNIQUE(repo,pr)
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS aak_generation_reconciliations (
                    task_id TEXT NOT NULL, previous_ctime_ns INTEGER NOT NULL, receipt TEXT NOT NULL,
                    PRIMARY KEY(task_id, previous_ctime_ns)
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS aak_staging_advances (
                    task_id TEXT PRIMARY KEY, receipt TEXT NOT NULL
                )
            """)
            value = _json(asdict(policy))
            db.execute("INSERT OR IGNORE INTO aak_lease_policy(id,policy) VALUES(1,?)", (value,))
            if db.execute("SELECT policy FROM aak_lease_policy WHERE id=1").fetchone()[0] != value:
                raise LeaseError("lease policy differs from the shared ledger policy")

    @contextmanager
    def _write(self):
        if self.db.in_transaction:
            raise LeaseError("lease operations require a connection with no active transaction")
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.execute("COMMIT")
        except BaseException:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise

    def _now(self) -> int:
        return int(self.clock())

    def _ttl(self, ttl: int) -> None:
        if type(ttl) is not int or not 1 <= ttl <= self.policy.max_ttl_seconds:
            raise LeaseError("lease TTL outside policy")

    def _row(self, task_id: str):
        return self.db.execute(
            "SELECT request,initial_ttl,version,expires_at,checkout,disposition FROM aak_leases WHERE task_id=?",
            (task_id,),
        ).fetchone()

    @staticmethod
    def _lease(row) -> Lease:
        data = json.loads(row[0])
        request = LeaseRequest(**data)
        return Lease(request, Fence(request.task_id, request.owner, row[2]), row[3],
                     Checkout(**json.loads(row[4])) if row[4] else None, row[5])

    def _bound(self, fence: Fence, *, allow_expired: bool = False) -> Lease:
        row = self._row(fence.task_id)
        if row is None:
            raise LeaseError("task lease missing")
        lease = self._lease(row)
        if lease.fence != fence or lease.disposition is not None:
            raise LeaseError("stale or closed lease fence")
        if not allow_expired and lease.expires_at <= self._now():
            raise LeaseError("lease expired; reconcile before reclaiming")
        return lease

    def acquire(self, request: LeaseRequest, *, ttl: int) -> Lease:
        self._ttl(ttl)
        if request.base_ref not in self.policy.targets or any(
            _overlap(request.branch, target) for target in self.policy.targets
        ):
            raise LeaseError("task branch and integration refs must be separate")
        encoded = _json(asdict(request))
        with self._write():
            row = self._row(request.task_id)
            if row is not None:
                if row[0] != encoded or row[1] != ttl:
                    raise LeaseError("task ID already reserved with different parameters")
                return self._lease(row)
            if Path(request.worktree).resolve() != Path(request.worktree):
                raise LeaseError("reservation worktree path must be canonical")
            active = self.db.execute("SELECT request FROM aak_leases WHERE disposition IS NULL").fetchall()
            for item in active:
                existing = json.loads(item[0])
                same_branch = request.repo == existing["repo"] and _overlap(request.branch, existing["branch"])
                if same_branch or _worktrees_overlap(request.worktree, existing["worktree"]):
                    raise LeaseError("branch or worktree already reserved")
            if len(active) >= self.policy.max_leases:
                raise LeaseError("task WIP limit reached")
            self.db.execute(
                "INSERT INTO aak_leases(task_id,request,initial_ttl,version,expires_at) VALUES(?,?,?,1,?)",
                (request.task_id, encoded, ttl, self._now() + ttl),
            )
            return self._lease(self._row(request.task_id))

    def inspect(self, task_id: str) -> Lease | None:
        row = self._row(task_id)
        return self._lease(row) if row else None

    def require_active(self, fence: Fence) -> Lease:
        """Check ownership immediately before an external adapter effect."""
        return self._bound(fence)

    def renew(self, fence: Fence, *, ttl: int) -> Lease:
        self._ttl(ttl)
        with self._write():
            self._bound(fence)
            return self._rotate(fence, ttl)

    def reclaim(self, fence: Fence, *, ttl: int, reconcile: Callable[[Lease, tuple[Promotion, ...]], bool]) -> Lease:
        """Re-fence an expired lease after a host reconciliation of owned resources."""
        self._ttl(ttl)
        previous = self._bound(fence, allow_expired=True)
        if previous.expires_at > self._now():
            raise LeaseError("active lease must be renewed")
        promotions = self.promotions(fence.task_id)
        if reconcile(previous, promotions) is not True:
            raise LeaseError("expired lease has unverified resources")
        with self._write():
            if self._bound(fence, allow_expired=True) != previous or self.promotions(fence.task_id) != promotions:
                raise LeaseError("lease changed during reconciliation")
            return self._rotate(fence, ttl)

    def _rotate(self, fence: Fence, ttl: int) -> Lease:
        self.db.execute("UPDATE aak_leases SET version=version+1,expires_at=? WHERE task_id=?",
                        (self._now() + ttl, fence.task_id))
        return self._lease(self._row(fence.task_id))

    def record_checkout(self, fence: Fence, checkout: Checkout, *, previous_head: str | None = None) -> Lease:
        with self._write():
            lease = self._bound(fence)
            current = lease.checkout
            if checkout.worktree_created:
                observed = _worktree_generation(Path(lease.request.worktree))
                if checkout.worktree_generation is not None and checkout.worktree_generation != observed:
                    raise LeaseError("worktree generation does not match the reserved path")
                checkout = replace(checkout, worktree_generation=observed)
            if current == checkout:
                return lease
            if any(p.observed is None or p.observed.outcome == "merged" for p in self.promotions(fence.task_id)):
                raise LeaseError("checkout cannot change after promotion begins")
            if current is not None:
                if current.head_sha != previous_head:
                    raise LeaseError("checkout head changed")
                if checkout != replace(current, head_sha=checkout.head_sha):
                    raise LeaseError("checkout ownership is immutable")
            elif previous_head is not None:
                raise LeaseError("checkout was never recorded")
            self.db.execute("UPDATE aak_leases SET checkout=? WHERE task_id=?",
                            (_json(asdict(checkout)), fence.task_id))
            return self._lease(self._row(fence.task_id))

    def promotions(self, task_id: str) -> tuple[Promotion, ...]:
        rows = self.db.execute(
            "SELECT intent_id,candidate,gate,observation FROM aak_promotions WHERE task_id=? ORDER BY rowid",
            (task_id,),
        ).fetchall()
        result = []
        for intent_id, data, gate, observed in rows:
            target = Candidate(**json.loads(data))
            gate_data = json.loads(gate)
            receipt = ObservedMerge(target, **json.loads(observed)) if observed else None
            result.append(Promotion(intent_id, target, tuple(gate_data["checks"]), gate_data["sha256"], receipt))
        return tuple(result)

    def _promotion_candidate(self, lease: Lease, candidate: Candidate, history: tuple[Promotion, ...]) -> Promotion | None:
        if candidate.task_id != lease.request.task_id or candidate.repo != lease.request.repo:
            raise LeaseError("promotion falls outside the task reservation")
        for entry in history:
            if entry.candidate.pr == candidate.pr:
                if entry.candidate != candidate:
                    raise LeaseError("PR already reserved with different parameters")
                return entry
            if entry.observed is None:
                raise LeaseError("previous integration outcome requires reconciliation")
        applied = tuple(entry for entry in history if entry.observed.outcome == "merged")
        if lease.checkout is None or len(applied) >= len(self.policy.targets):
            raise LeaseError("missing checkout or no remaining integration stage")
        prior = applied[-1] if applied else None
        source = prior.candidate.target_ref if prior else lease.request.branch
        head = prior.observed.result_sha if prior else lease.checkout.head_sha
        target = self.policy.targets[len(applied)]
        advance = self.staging_advance(lease.request.task_id) if len(applied) == 1 else None
        if advance is not None:
            if (advance.lease_version != lease.fence.version or advance.prior_merge_sha != head
                    or advance.candidate != candidate):
                raise LeaseError("integration candidate does not match the next fenced stage")
            head = advance.staged_merge.result_sha
        if (candidate.source_ref, candidate.head_sha, candidate.target_ref) != (source, head, target):
            raise LeaseError("integration candidate does not match the next fenced stage")
        return None

    def record_staging_advance(
        self, fence: Fence, repo_path: Path, candidate: Candidate, *, staged_merge: ObservedMerge,
        observe: Callable[[Lease, tuple[Promotion, ...], Candidate, ObservedMerge], str | None],
    ) -> StagingAdvance:
        """Bind one separately reviewed staging merge to the next exact promotion pair."""
        lease = self._bound(fence)
        history = self.promotions(fence.task_id)
        existing = self.staging_advance(fence.task_id)
        if existing is not None:
            if (existing.lease_version != fence.version or existing.candidate != candidate
                    or existing.staged_merge != staged_merge):
                raise LeaseError("recorded staging advance parameters changed")
            return existing
        if (len(self.policy.targets) < 2 or len(history) != 1 or history[0].observed is None
                or history[0].observed.outcome != "merged" or lease.checkout is None
                or not lease.checkout.branch_created or not lease.checkout.worktree_created):
            raise LeaseError("staging advance requires an owned checkout and one reconciled first merge")
        if self.closure_fence is None:
            raise LeaseError("trusted Git host fence required before staging advance")
        first, second = self.policy.targets[:2]
        prior = history[0]
        reviewed = staged_merge.candidate
        if ((candidate.task_id, candidate.repo, candidate.source_ref, candidate.target_ref) != (
                lease.request.task_id, lease.request.repo, first, second,
            ) or prior.candidate.target_ref != first or prior.candidate.head_sha != lease.checkout.head_sha
                or (reviewed.repo, reviewed.target_ref, reviewed.base_sha) != (
                    candidate.repo, first, prior.observed.result_sha,
                ) or staged_merge.result_sha != candidate.head_sha or staged_merge.outcome != "merged"
                or not _digest(staged_merge.receipt_sha256) or not _id(reviewed.task_id)
                or reviewed.task_id == candidate.task_id or reviewed.source_ref in (*self.policy.targets, lease.request.branch)
                or len({candidate.pr, reviewed.pr, prior.candidate.pr}) != 3):
            raise LeaseError("staging advance does not bind the exact separate staging merge and next PR")
        root = Path(_path(os.fspath(repo_path)))
        with self.closure_fence(lease, root):
            report = inspect_cleanup(lease, root, None)
            if (report.branch_state, report.worktree_state) != ("preserve_unmerged", "preserve_unmerged"):
                raise LeaseError("staging advance requires the original clean task checkout")
            parents = _git_output(root, "rev-list", "--parents", "-n", "1", candidate.head_sha).decode().split()
            if parents != [candidate.head_sha, reviewed.base_sha, reviewed.head_sha]:
                raise LeaseError("staging advance does not have the exact verified merge parents")
            tree = _git_output(root, "rev-parse", f"{candidate.head_sha}^{{tree}}").decode().strip()
            evidence = observe(lease, history, candidate, staged_merge)
            if not _digest(evidence):
                raise LeaseError("trusted host evidence of exact staging validation is required")
            with self._write():
                if (self._bound(fence) != lease or self.promotions(fence.task_id) != history
                        or self.staging_advance(fence.task_id) is not None):
                    raise LeaseError("lease or promotion history changed during staging advance")
                if inspect_cleanup(lease, root, None) != report:
                    raise LeaseError("task checkout changed during staging advance")
                self._bound(fence)
                receipt = StagingAdvance(fence.version, reviewed.base_sha, candidate, staged_merge, tree, evidence)
                self.db.execute("INSERT INTO aak_staging_advances(task_id,receipt) VALUES(?,?)",
                                (fence.task_id, _json(asdict(receipt))))
        return receipt

    def staging_advance(self, task_id: str) -> StagingAdvance | None:
        row = self.db.execute("SELECT receipt FROM aak_staging_advances WHERE task_id=?", (task_id,)).fetchone()
        if row is None:
            return None
        body = json.loads(row[0])
        body["candidate"] = Candidate(**body["candidate"])
        staged = body["staged_merge"]
        staged["candidate"] = Candidate(**staged["candidate"])
        body["staged_merge"] = ObservedMerge(**staged)
        return StagingAdvance(**body)

    def prepare_promotion(self, fence: Fence, candidate: Candidate) -> tuple[Promotion, bool]:
        """Reserve an exact PR promotion. True is issued only for a new intent."""
        lease = self._bound(fence)
        history = self.promotions(fence.task_id)
        previous = self._promotion_candidate(lease, candidate, history)
        if previous is not None:
            return previous, False
        gate = self.integration_gate(lease, candidate) if self.integration_gate else None
        if (
            not isinstance(gate, PassingGate) or gate.candidate != candidate or not _digest(gate.verification_sha256)
            or not isinstance(gate.checks, tuple) or not gate.checks
            or not all(map(_id, gate.checks)) or len(gate.checks) != len(set(gate.checks))
        ):
            raise LeaseError("trusted passing gate for the exact candidate required")
        with self._write():
            current = self._bound(fence)
            prior = self.promotions(fence.task_id)
            previous = self._promotion_candidate(current, candidate, prior)
            if previous is not None:
                return previous, False
            if current != lease or prior != history:
                raise LeaseError("lease changed during promotion verification")
            if self.db.execute("SELECT 1 FROM aak_promotions WHERE repo=? AND pr=?", (candidate.repo, candidate.pr)).fetchone():
                raise LeaseError("PR already owned by another task")
            total = self.db.execute("SELECT COUNT(*) FROM aak_promotions WHERE observation IS NULL").fetchone()[0]
            if total >= self.policy.max_pending_prs:
                raise LeaseError("promotion PR WIP limit reached")
            intent_id = _hash(asdict(candidate))
            self.db.execute(
                "INSERT INTO aak_promotions(intent_id,task_id,repo,pr,candidate,gate) VALUES(?,?,?,?,?,?)",
                (intent_id, fence.task_id, candidate.repo, candidate.pr, _json(asdict(candidate)),
                 _json({"checks": gate.checks, "sha256": gate.verification_sha256})),
            )
            self._bound(fence)
            return Promotion(intent_id, candidate, gate.checks, gate.verification_sha256), True

    def confirm_promotion(self, fence: Fence, intent_id: str) -> Promotion:
        """Read the remote outcome through the trusted observer; never replay the intent."""
        self._bound(fence)
        prior = self._promotion(fence, intent_id)
        if prior.observed is not None:
            return prior
        observed = self.observe_merge(prior.candidate) if self.observe_merge else None
        if (not isinstance(observed, ObservedMerge) or observed.candidate != prior.candidate
                or not _digest(observed.receipt_sha256)
                or not ((observed.outcome == "merged" and _sha(observed.result_sha))
                        or (observed.outcome == "closed_without_merge" and observed.result_sha is None))):
            raise LeaseError("promotion outcome uncertain; retain the intent for reconciliation")
        with self._write():
            self._bound(fence)
            latest = self._promotion(fence, intent_id)
            if latest.observed is not None:
                if latest.observed != observed:
                    raise LeaseError("promotion observation conflicts with the recorded outcome")
                return latest
            payload = {"result_sha": observed.result_sha, "receipt_sha256": observed.receipt_sha256,
                       "outcome": observed.outcome}
            self.db.execute("UPDATE aak_promotions SET observation=? WHERE intent_id=?", (_json(payload), intent_id))
            self._bound(fence)
            return self._promotion(fence, intent_id)

    def _promotion(self, fence: Fence, intent_id: str) -> Promotion:
        entry = next((p for p in self.promotions(fence.task_id) if p.intent_id == intent_id), None)
        if entry is None:
            raise LeaseError("promotion intent is outside the task reservation")
        return entry

    def _delivered(self, history: tuple[Promotion, ...]) -> str | None:
        confirmed = [entry.observed.result_sha for entry in history
                     if entry.observed is not None and entry.observed.outcome == "merged"]
        if len(confirmed) == len(self.policy.targets):
            return confirmed[-1]
        return None

    def cleanup_plan(self, task_id: str, repo_path: Path) -> Closure:
        """Inspect Git without modifying it. Expired leases remain reserved."""
        lease = self.inspect(task_id)
        if lease is None:
            raise LeaseError("task lease missing")
        return inspect_cleanup(lease, repo_path, self._delivered(self.promotions(task_id)))

    def reconcile_worktree_generation(
        self, fence: Fence, repo_path: Path, *,
        observe: Callable[[Lease, tuple[Promotion, ...]], WorktreeGenerationWitness | None],
        observed_head: str | None = None,
    ) -> WorktreeGenerationReconciliation:
        """Recover Gitfile metadata under the existing host resource fence.

        A caller may explicitly name the current committed head of the reserved
        worktree to reconcile its fast-forward atomically. The trusted host
        observer must retain evidence binding both heads to the task, file
        identity and reconciled effects. The receipt retains the prior head,
        and the updated checkout records the observed head.
        """
        lease = self._bound(fence)
        checkout = lease.checkout
        if checkout is None or not checkout.branch_created or not checkout.worktree_created:
            raise LeaseError("generation recovery requires a recorded, task-owned checkout")
        if observed_head is not None and not _sha(observed_head):
            raise LeaseError("invalid observed head for generation recovery")
        head = checkout.head_sha if observed_head is None else observed_head
        advancing = head != checkout.head_sha
        previous = checkout.worktree_generation
        if previous is None or self.closure_fence is None:
            raise LeaseError("recorded generation and trusted Git host fence required before recovery")
        history = self.promotions(fence.task_id)
        if any(entry.observed is None for entry in history):
            raise LeaseError("promotion outcome requires reconciliation before generation recovery")
        if advancing and any(entry.observed.outcome == "merged" for entry in history):
            raise LeaseError("checkout cannot change after promotion begins")
        root = Path(_path(os.fspath(repo_path)))
        delivered = self._delivered(history)
        with self.closure_fence(lease, root):
            observation = _linked_gitfile(lease)
            generation, mtime, gitfile_sha = observation
            if generation[:4] != previous[:4]:
                raise LeaseError("worktree or Gitfile physical identity changed")
            if generation[-1] <= previous[-1]:
                raise LeaseError("no newer Gitfile metadata generation to reconcile")
            if mtime > previous[-1]:
                raise LeaseError("Gitfile write time is newer than the recorded generation")
            updated = replace(checkout, head_sha=head, worktree_generation=generation)
            refreshed = replace(lease, checkout=updated)
            report = inspect_cleanup(refreshed, root, delivered)
            if (report.branch_state not in {"preserve_unmerged", "preserve_checked_out"}
                    or report.worktree_state not in {"preserve_unmerged", "eligible"}):
                raise LeaseError("worktree identity, registration or contents are no longer consistent")
            if advancing:
                _require_generation_ancestry(root, lease, head)
            witness = observe(lease, history)
            if not isinstance(witness, WorktreeGenerationWitness):
                raise LeaseError("trusted host evidence of file identity and reconciled effects is required")
            if max(witness.worktree_birth_ns, witness.gitfile_birth_ns) > previous[-1]:
                raise LeaseError("worktree or Gitfile birth time is newer than the recorded generation")
            with self._write():
                if self._bound(fence) != lease or self.promotions(fence.task_id) != history:
                    raise LeaseError("lease or promotion history changed during generation recovery")
                if inspect_cleanup(refreshed, root, delivered) != report or _linked_gitfile(lease) != observation:
                    raise LeaseError("Git resources changed during generation recovery")
                if advancing:
                    _require_generation_ancestry(root, lease, head)
                self._bound(fence)
                receipt = WorktreeGenerationReconciliation(
                    fence.task_id, fence.version, previous, generation, checkout.head_sha, gitfile_sha,
                    _hash([asdict(entry) for entry in history]), witness, self._now(),
                )
                self.db.execute(
                    "INSERT INTO aak_generation_reconciliations(task_id,previous_ctime_ns,receipt) VALUES(?,?,?)",
                    (fence.task_id, previous[-1], _json(asdict(receipt))),
                )
                self.db.execute("UPDATE aak_leases SET checkout=? WHERE task_id=?",
                                (_json(asdict(updated)), fence.task_id))
        return receipt

    def generation_reconciliations(self, task_id: str) -> tuple[WorktreeGenerationReconciliation, ...]:
        """Read the prior and replacement generations without modifying the lease."""
        receipts = []
        for (raw,) in self.db.execute(
            "SELECT receipt FROM aak_generation_reconciliations WHERE task_id=? ORDER BY previous_ctime_ns", (task_id,),
        ):
            body = json.loads(raw)
            body["previous_generation"] = tuple(body["previous_generation"])
            body["generation"] = tuple(body["generation"])
            body["witness"] = WorktreeGenerationWitness(**body["witness"])
            receipts.append(WorktreeGenerationReconciliation(**body))
        return tuple(receipts)

    def close(self, fence: Fence, repo_path: Path, *, disposition: str) -> Closure:
        if disposition not in {"completed", "cancelled"}:
            raise LeaseError("invalid closure disposition")
        existing = self._closed(fence, disposition)
        if existing is not None:
            return existing
        lease = self._bound(fence)
        history = self.promotions(fence.task_id)
        if any(entry.observed is None for entry in history):
            raise LeaseError("promotion outcome requires reconciliation before closure")
        if self.closure_fence is None:
            raise LeaseError("trusted Git resource fence required before closure")
        delivered = self._delivered(history)
        with self.closure_fence(lease, repo_path):
            report = inspect_cleanup(lease, repo_path, delivered)
            uncertain = {"preserve_unverified", "preserve_repository_mismatch", "preserve_generation_changed",
                         "preserve_generation_moved", "preserve_ancestry_unknown", "preserve_ambiguous"}
            if {report.branch_state, report.worktree_state} & uncertain:
                raise LeaseError("Git resource ownership requires reconciliation before closure")
            if disposition == "completed" and (
                report.delivered_sha is None
                or any(state not in {"absent", "preserve_preexisting"} for state in (report.branch_state, report.worktree_state))
            ):
                raise LeaseError("completed closure requires delivery and verified disposal of owned Git resources")
            with self._write():
                existing = self._closed(fence, disposition)
                if existing is not None:
                    return existing
                if self._bound(fence) != lease or self.promotions(fence.task_id) != history:
                    raise LeaseError("lease changed during closure inspection")
                if inspect_cleanup(lease, repo_path, delivered) != report:
                    raise LeaseError("Git resources changed during closure inspection")
                self._bound(fence)
                self.db.execute("UPDATE aak_leases SET disposition=?,closure=? WHERE task_id=?",
                                (disposition, _json(asdict(report)), fence.task_id))
        return report

    def _closed(self, fence: Fence, disposition: str) -> Closure | None:
        lease = self.inspect(fence.task_id)
        if lease is None or lease.disposition is None:
            return None
        if lease.fence != fence or lease.disposition != disposition:
            raise LeaseError("closed lease differs from the requested fence or disposition")
        return self.closure(fence.task_id)

    def closure(self, task_id: str) -> Closure | None:
        row = self.db.execute("SELECT closure FROM aak_leases WHERE task_id=?", (task_id,)).fetchone()
        return Closure(**json.loads(row[0])) if row and row[0] else None


def _git(root: Path, *args: str) -> subprocess.CompletedProcess:
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_NO_REPLACE_OBJECTS="1",
               GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    try:
        return subprocess.run(["git", "-C", str(root), *args], capture_output=True, env=env, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        raise LeaseError("Git inspection unavailable") from None


def _git_output(root: Path, *args: str) -> bytes:
    result = _git(root, *args)
    if result.returncode:
        raise LeaseError("Git inspection failed")
    return result.stdout


def _require_generation_ancestry(root: Path, lease: Lease, head: str) -> None:
    previous = lease.checkout.head_sha
    if _git(root, "merge-base", "--is-ancestor", previous, head).returncode != 0:
        raise LeaseError("observed head is not a verified fast-forward of the recorded checkout head")
    base = lease.request.base_sha
    if base != previous and _git(root, "merge-base", "--is-ancestor", base, head).returncode != 0:
        raise LeaseError("observed head does not descend from the reserved base")


def _worktrees(root: Path) -> list[dict[bytes, bytes]]:
    output = _git_output(root, "worktree", "list", "--porcelain", "-z")
    return [dict(line.partition(b" ")[::2] for line in block.split(b"\0") if line)
            for block in output.split(b"\0\0") if block]


def _worktree_generation(path: Path) -> tuple[int, int, int, int, int] | None:
    """Identify the registered directory and its linked-worktree Gitfile."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            directory = os.fstat(fd)
            gitfile = os.stat(".git", dir_fd=fd, follow_symlinks=False)
        finally:
            os.close(fd)
    except (OSError, AttributeError, NotImplementedError):
        return None
    if not stat.S_ISREG(gitfile.st_mode):
        return None
    return directory.st_dev, directory.st_ino, gitfile.st_dev, gitfile.st_ino, gitfile.st_ctime_ns


def _read_gitfile(directory_fd: int, name: str) -> tuple[os.stat_result, bytes]:
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
    with os.fdopen(fd, "rb") as handle:
        before = os.fstat(handle.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or not 0 < before.st_size <= _MAX_GITFILE_BYTES:
            raise LeaseError("linked Gitfile must be one bounded regular file")
        contents = handle.read(_MAX_GITFILE_BYTES + 1)
        after = os.fstat(handle.fileno())
        if (before.st_size != len(contents) or before.st_ctime_ns != after.st_ctime_ns
                or contents.count(b"\n") != 1 or not contents.endswith(b"\n")):
            raise LeaseError("linked Gitfile changed or has invalid contents")
        return after, contents


def _linked_gitfile(lease: Lease) -> tuple[tuple[int, int, int, int, int], int, str]:
    """Observe the original worktree's canonical forward and reverse Git links."""
    worktree = Path(lease.request.worktree)
    common = Path(lease.checkout.git_common_dir)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        worktree_fd = os.open(worktree, flags)
        try:
            directory = os.fstat(worktree_fd)
            gitfile, contents = _read_gitfile(worktree_fd, ".git")
            if not contents.startswith(b"gitdir: "):
                raise LeaseError("invalid linked Gitfile destination")
            admin = Path(_path(os.fsdecode(contents[len(b"gitdir: "):-1])))
            if admin.parent != common / "worktrees":
                raise LeaseError("linked Gitfile destination differs from the reserved Git store")
            admin_fd = os.open(admin, flags)
            try:
                _, backlink = _read_gitfile(admin_fd, "gitdir")
            finally:
                os.close(admin_fd)
            if backlink != os.fsencode(worktree / ".git") + b"\n":
                raise LeaseError("linked Gitfile reverse registration differs from the reserved worktree")
            generation = (directory.st_dev, directory.st_ino, gitfile.st_dev, gitfile.st_ino, gitfile.st_ctime_ns)
            if _worktree_generation(worktree) != generation:
                raise LeaseError("linked Gitfile identity changed during inspection")
            return generation, gitfile.st_mtime_ns, hashlib.sha256(contents).hexdigest()
        finally:
            os.close(worktree_fd)
    except (OSError, AttributeError, NotImplementedError) as exc:
        raise LeaseError("linked worktree identity could not be verified") from exc


def _worktree_absence(entries: list[dict[bytes, bytes]], generation: tuple[int, int, int, int, int]) -> str:
    for entry in entries:
        try:
            info = os.stat(entry[b"worktree"], follow_symlinks=False)
        except FileNotFoundError:
            continue
        except (OSError, NotImplementedError):
            return "preserve_unverified"
        # Git may rewrite the Gitfile during a move. The directory identity
        # still locates the original worktree in the repository registration.
        if stat.S_ISDIR(info.st_mode) and (info.st_dev, info.st_ino) == generation[:2]:
            return "preserve_generation_moved"
    return "absent"


def _file_version(info: os.stat_result) -> tuple[int, ...]:
    return info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _tracked_blob(directory: int, parts: list[bytes], mode: bytes, oid: bytes, budget: int) -> tuple[bool, int]:
    """Read the path without following symlinks outside the observed worktree."""
    *parents, name = parts
    cursor = os.dup(directory)
    try:
        for part in parents:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=cursor)
            os.close(cursor)
            cursor = child
        before = os.stat(name, dir_fd=cursor, follow_symlinks=False)
        digest = hashlib.new("sha1" if len(oid) == 40 else "sha256")
        if mode == b"120000" and stat.S_ISLNK(before.st_mode):
            data = os.readlink(name, dir_fd=cursor)
            size = len(data)
            if size > budget:
                return False, 0
            digest.update(b"blob %d\0" % size)
            digest.update(data)
            after = os.stat(name, dir_fd=cursor, follow_symlinks=False)
        elif mode in {b"100644", b"100755"} and stat.S_ISREG(before.st_mode):
            if bool(before.st_mode & stat.S_IXUSR) != (mode == b"100755") or before.st_size > budget:
                return False, 0
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=cursor)
            with os.fdopen(fd, "rb") as handle:
                if _file_version(os.fstat(handle.fileno())) != _file_version(before):
                    return False, 0
                size = before.st_size
                digest.update(b"blob %d\0" % size)
                remaining = size
                while remaining:
                    block = handle.read(min(remaining, 65536))
                    if not block:
                        return False, 0
                    digest.update(block)
                    remaining -= len(block)
                after = os.fstat(handle.fileno())
            if _file_version(os.stat(name, dir_fd=cursor, follow_symlinks=False)) != _file_version(after):
                return False, 0
        else:
            return False, 0
        return _file_version(before) == _file_version(after) and digest.hexdigest().encode() == oid, size
    finally:
        os.close(cursor)


def _worktree_content_state(path: Path, head_sha: str) -> str:
    """Independently check index flags/stages, tracked Git blobs and all extra paths."""
    try:
        # No exclude rules: an ignored file can still be operator data.
        if _git_output(path, "ls-files", "--others", "-z"):
            return "preserve_dirty"
        tracked = {}
        tree = _git_output(path, "ls-tree", "-r", "-z", "--full-tree", head_sha).split(b"\0")
        if len(tree) > _MAX_WORKTREE_FILES + 1:
            return "preserve_unverified"
        for entry in filter(None, tree):
            attributes, name = entry.split(b"\t", 1)
            mode, kind, oid = attributes.split()
            if kind != b"blob" or not _sha(os.fsdecode(oid)):
                return "preserve_unverified"
            tracked[name] = (mode, oid)
        index = {}
        for entry in filter(None, _git_output(path, "ls-files", "--stage", "-v", "-z").split(b"\0")):
            attributes, name = entry.split(b"\t", 1)
            flag, mode, oid, stage = attributes.split()
            if flag != b"H":
                return "preserve_index_flags"
            if stage != b"0" or name in index:
                return "preserve_dirty"
            index[name] = (mode, oid)
        if index != tracked:
            return "preserve_dirty"
        budget = _MAX_WORKTREE_BYTES
        directory = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            for name, (mode, oid) in tracked.items():
                parts = name.split(b"/")
                if any(part.lower() in {b"", b".", b"..", b".git"} for part in parts):
                    return "preserve_unverified"
                same, size = _tracked_blob(directory, parts, mode, oid, budget)
                if not same:
                    return "preserve_dirty"
                budget -= size
        finally:
            os.close(directory)
    except (OSError, AttributeError, NotImplementedError, ValueError):
        return "preserve_unverified"
    return "clean"


def inspect_cleanup(lease: Lease, repo_path: Path, delivered_sha: str | None) -> Closure:
    request, checkout = lease.request, lease.checkout

    def report(branch: str, worktree: str) -> Closure:
        return Closure(request.task_id, lease.fence.version, request.branch, request.worktree,
                       branch, worktree, delivered_sha)

    if checkout is None:
        return report("preserve_unverified", "preserve_unverified")
    repo = Path(repo_path)
    common = _git_output(repo, "rev-parse", "--path-format=absolute", "--git-common-dir").rstrip(b"\n")
    if Path(os.fsdecode(common)).resolve() != Path(checkout.git_common_dir):
        return report("preserve_repository_mismatch", "preserve_repository_mismatch")
    entries = _worktrees(repo)
    ref = f"refs/heads/{request.branch}"
    listed = [entry for entry in entries if os.fsdecode(entry[b"worktree"]) == request.worktree]
    raw_refs = _git_output(repo, "for-each-ref", "--format=%(refname) %(objectname)", ref)
    head = next((value for key, value in (line.split(" ", 1) for line in os.fsdecode(raw_refs).splitlines())
                 if key == ref), None)

    merged = False
    if delivered_sha and head == checkout.head_sha:
        merge = _git(repo, "merge-base", "--is-ancestor", head, delivered_sha)
        if merge.returncode > 1:
            return report("preserve_ancestry_unknown", "preserve_ancestry_unknown")
        merged = merge.returncode == 0

    if not checkout.worktree_created:
        worktree_state = "preserve_preexisting"
    elif checkout.worktree_generation is None:
        worktree_state = "preserve_unverified"
    elif Path(request.worktree).resolve() != Path(request.worktree):
        worktree_state = "preserve_ambiguous"
    elif not listed and not os.path.lexists(request.worktree):
        worktree_state = _worktree_absence(entries, checkout.worktree_generation)
    elif len(listed) != 1 or (entries and listed[0] is entries[0]):
        worktree_state = "preserve_ambiguous"
    else:
        entry = listed[0]
        if b"locked" in entry or b"prunable" in entry:
            worktree_state = "preserve_locked_or_prunable"
        elif entry.get(b"branch") != os.fsencode(ref) or entry.get(b"HEAD") != checkout.head_sha.encode():
            worktree_state = "preserve_checkout_changed"
        elif _worktree_generation(Path(request.worktree)) != checkout.worktree_generation:
            worktree_state = "preserve_generation_changed"
        else:
            worktree_state = _worktree_content_state(Path(request.worktree), checkout.head_sha)
            if _worktree_generation(Path(request.worktree)) != checkout.worktree_generation:
                worktree_state = "preserve_generation_changed"
            elif worktree_state == "clean":
                worktree_state = "eligible" if merged else "preserve_unmerged"

    if not checkout.branch_created:
        branch_state = "preserve_preexisting"
    elif head is None:
        branch_state = "absent"
    elif head != checkout.head_sha:
        branch_state = "preserve_branch_changed"
    elif not merged:
        branch_state = "preserve_unmerged"
    elif any(entry.get(b"branch") == os.fsencode(ref) for entry in entries):
        branch_state = "preserve_checked_out"
    else:
        branch_state = "eligible"
    return report(branch_state, worktree_state)
