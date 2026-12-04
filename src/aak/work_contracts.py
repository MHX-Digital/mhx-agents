"""Validate portable workflow evidence at a caller-supplied trust boundary.

The caller obtains TrustedEvidence from its authenticated ledger and collectors.
Never build it by digesting claims supplied by the workflow author. A digest binds
an attestation to its normalized record. The caller establishes its provenance.
Verification is advisory and does not authorize or perform an operation.
"""

from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import asdict, dataclass, field
import hashlib
from importlib import resources
import json
import os
from pathlib import Path
import stat
from typing import Any, Mapping, NoReturn

from jsonschema import Draft202012Validator


_TRANSITIONS = {
    "received": {"scoped"},
    "scoped": {"planned"},
    "planned": {"challenged", "policy_checked"},
    "challenged": {"planned", "policy_checked"},
    "policy_checked": {"running"},
    "running": {"verifying", "planned"},
    "verifying": {"integrating", "completed", "planned"},
    "integrating": {"completed"},
    "blocked": {"scoped", "cancelled", "failed"},
    "completed": set(),
    "cancelled": set(),
    "failed": set(),
}
_STOPPED = {"blocked", "failed", "cancelled"}
_TERMINAL = {"completed", "failed", "cancelled"}
_EFFECT_TRANSITIONS = {
    None: {"intent"},
    "intent": {"attempt"},
    "attempt": {"confirmed", "uncertain"},
    "uncertain": {"confirmed"},
    "confirmed": set(),
}


class ContractError(ValueError):
    """The workflow cannot substantiate its declared state."""


@dataclass(frozen=True)
class TrustedEvidence:
    """Snapshot from the caller's authenticated scope and evidence collectors.

    record_digests is the complete, task-bound inventory for the snapshot. Scope
    records come from inspection of the committed old and new paths at their
    exact refs and revisions. Effect and resource slots corroborate observed
    dispositions independently of progress. candidate_heads identifies source
    revisions, changed_repos comes from scoped repository inspection, target_bases
    identifies pending destination refs freshly read by the caller, and
    delivered_heads identifies reread target refs after integration.
    same_tree_staging_reviews contains host-observed full tree equality from
    each reconciled staging SHA to its originally reviewed source SHA. It is
    independent of workflow bundle claims and never substitutes for stage QA.
    """

    task_id: str
    record_digests: Mapping[str, str]
    candidate_heads: Mapping[str, str] = field(default_factory=dict)
    changed_repos: frozenset[str] = field(default_factory=frozenset)
    delivered_heads: Mapping[str, str] = field(default_factory=dict)
    target_bases: Mapping[str, Mapping[str, str]] = field(default_factory=dict)
    same_tree_staging_reviews: Mapping[str, Mapping[str, str]] = field(default_factory=dict)


@dataclass(frozen=True)
class PendingIntegration:
    repo: str
    base_ref: str
    base_sha: str
    head_sha: str


@dataclass(frozen=True)
class VerificationResult:
    state: str
    mode: str | None
    observed_roles: tuple[str, ...]
    passing_checks: tuple[str, ...] = ()
    failing_checks: tuple[str, ...] = ()
    skipped_checks: tuple[str, ...] = ()
    pending: tuple[PendingIntegration, ...] = ()


def record_digest(record: Mapping[str, Any]) -> str:
    """SHA-256 over Python's canonical UTF-8 JSON encoding of a v1 record."""
    encoded = json.dumps(
        record, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _reject(message: str) -> NoReturn:
    raise ContractError(message)


def _validate_schema(bundle: Any) -> None:
    if __package__:
        schema = resources.files("aak.schemas").joinpath("workflow-contract.schema.json")
    else:
        schema = Path(__file__).with_name("workflow-contract.schema.json")
    validator = Draft202012Validator(json.loads(schema.read_text(encoding="utf-8")))
    error = next(validator.iter_errors(bundle), None)
    if error:
        # Schema errors can echo free text supplied by the requester.
        location = "/".join(str(part) for part in error.absolute_path)
        _reject(f"Invalid workflow schema at {location or '/'} ({error.validator})")


def _index(rows, key, label):
    indexed = {}
    for row in rows:
        identity = row[key]
        if identity in indexed:
            _reject(f"Duplicate {label}")
        indexed[identity] = row
    return indexed


def _path_parts(path: str) -> tuple[str, ...]:
    parts = tuple(path.split("/"))
    if any(part.casefold() in {"", ".", "..", ".git"} for part in parts):
        _reject("Unsafe repository-relative path")
    return parts


def _validate_ref(ref: str) -> None:
    if (
        ref.startswith(("-", "/"))
        or ref.endswith(("/", "."))
        or any(token in ref for token in ("..", "@{"))
        or any(c.isspace() or c in "~^:?*[\\\x7f" or ord(c) < 32 for c in ref)
        or any(p in {"", "."} or p.startswith(".") or p.endswith(".lock") for p in ref.split("/"))
        or ref == "@"
    ):
        _reject("Invalid repository ref")


def _check_scope(scopes, repo, path, action):
    if repo not in scopes:
        _reject("Repository is outside intake scope")
    scope = scopes[repo]
    _check_path_scope(scope, path)
    if action not in scope["effects"]:
        _reject("Effect is outside intake scope")


def _check_path_scope(scope, path):
    parts = _path_parts(path)
    if not any(parts[:len(prefix)] == prefix for prefix in map(_path_parts, scope["paths"])):
        _reject("Path is outside intake scope")


def _verify_artifact(artifact, repo_roots):
    repo = artifact["repo"]
    if repo not in repo_roots:
        _reject("Missing repository root for evidence artifact")
    *directories, filename = _path_parts(artifact["path"])
    directory_fd = None
    digest = hashlib.sha256()
    try:
        # Walk from an explicitly supplied root without following replaced
        # directories or symlinks. Nonblocking open avoids reading a named pipe.
        directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        directory_fd = os.open(repo_roots[repo], directory_flags)
        for directory in directories:
            child_fd = os.open(directory, directory_flags, dir_fd=directory_fd)
            os.close(directory_fd)
            directory_fd = child_fd
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(filename, flags, dir_fd=directory_fd), "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                _reject("Evidence artifact must be a regular file")
            for block in iter(lambda: handle.read(65536), b""):
                digest.update(block)
    except (OSError, TypeError, AttributeError, NotImplementedError):
        _reject("Evidence artifact could not be safely read")
    finally:
        if directory_fd is not None:
            os.close(directory_fd)
    if digest.hexdigest() != artifact["sha256"]:
        _reject("Evidence artifact hash mismatch")


def _verify_inventory(bundle, trusted: TrustedEvidence) -> None:
    intake, progress = bundle["intake"], bundle["progress"]
    recorded = {"intake": intake, "progress": progress}
    if bundle["plan"]:
        recorded["plan"] = bundle["plan"]
    completion = bundle["completion"] or {}
    dispositions = (
        ("effect", progress["effects"], {"confirmed"}),
        ("resource", progress["resources"], {"active", "ambiguous", "closed", "preserved"}),
    )
    for kind, rows, statuses in dispositions:
        for row in _index(rows, "id", kind).values():
            if row["status"] in statuses:
                recorded[f"{kind}:{row['id']}"] = {"task_id": intake["task_id"], **row}
    due = (
        ("challenge", bundle["challenges"]),
        ("runtime", bundle["runtime_events"]),
        ("handoff", bundle["handoffs"]),
        ("check", completion.get("checks", [])),
        ("integration", completion.get("integrations", [])),
        ("scope", completion.get("committed_scopes", [])),
    )
    for kind, rows in due:
        for row in _index(rows, "id", kind).values():
            recorded[f"{kind}:{row['id']}"] = row
    for slot, record in recorded.items():
        if trusted.record_digests.get(slot) != record_digest(record):
            _reject(f"Missing or mismatched trusted {slot.split(':', 1)[0]} attestation")
    if recorded.keys() != trusted.record_digests.keys():
        _reject("Workflow omits records from the trusted evidence inventory")


def _verify_intake(intake):
    scopes = _index(intake["scope"], "repo", "scope repository")
    criteria = _index(intake["criteria"], "id", "acceptance criterion")
    if not any(criterion["required"] for criterion in criteria.values()):
        _reject("Intake needs at least one required acceptance criterion")
    for scope in scopes.values():
        _validate_ref(scope["base_ref"])
        _validate_ref(scope["target_ref"])
        for path in scope["paths"]:
            _path_parts(path)
    required_checks = {(check["repo"], check["name"]) for check in intake["required_checks"]}
    if {repo for repo, _ in required_checks} != scopes.keys():
        _reject("Each scoped repository needs a required QA check")
    if any(criterion["repo"] not in scopes for criterion in criteria.values()):
        _reject("Acceptance criterion refers to an unscoped repository")
    if min(intake["budget"]["steps"], intake["budget"]["elapsed_seconds"]) <= 0:
        _reject("Intake needs positive step and elapsed time budgets")
    return scopes, criteria, required_checks


def _verify_plan(plan, progress, intake, scopes) -> None:
    if progress["plan_id"] != (plan["id"] if plan else None):
        _reject("Progress identifies a different plan")
    if not plan:
        if any(checkpoint["state"] == "planned" for checkpoint in progress["checkpoints"]):
            _reject("Planned state requires a plan")
        return
    if plan["task_id"] != intake["task_id"]:
        _reject("Plan belongs to a different task")
    steps = _index(plan["steps"], "id", "plan step")
    if len(steps) > intake["budget"]["steps"]:
        _reject("Plan exceeds the step budget")
    # Plan order is execution order; dependencies must already be listed.
    prior_steps = set()
    for step in steps.values():
        if not set(step["depends_on"]) <= prior_steps:
            _reject("Plan dependency is unknown, cyclic, or out of order")
        for path in step["paths"]:
            _check_scope(scopes, step["repo"], path, step["effect"])
        prior_steps.add(step["id"])


def _verify_progress(progress, intake, scopes):
    checkpoints = _index(progress["checkpoints"], "id", "progress checkpoint")
    states = [checkpoint["state"] for checkpoint in checkpoints.values()]
    if states[0] != "received":
        _reject("Progress must begin at received")
    if states.count("planned") > 3 or states.count("challenged") > 2:
        _reject("Progress exceeds the revision limit")
    budget = intake["budget"]
    previous_state = "received"
    previous_budget = dict.fromkeys(budget, 0)
    challenged_since_plan = False
    for index, checkpoint in enumerate(checkpoints.values()):
        state = checkpoint["state"]
        transitions = _TRANSITIONS[previous_state]
        if previous_state not in _TERMINAL:
            transitions = transitions | _STOPPED
        if index and (state == previous_state or state not in transitions):
            _reject("Invalid lifecycle transition")
        if state == "planned":
            challenged_since_plan = False
        elif state == "challenged":
            challenged_since_plan = True
        elif state == "policy_checked" and intake["review_required"] and not challenged_since_plan:
            _reject("Required challenge was skipped for the current plan")
        used = checkpoint["budget_used"]
        if any(used[key] < previous_budget[key] for key in budget):
            _reject("Budget counters must remain cumulative")
        if any(used[key] > budget[key] for key in budget):
            _reject("Progress exceeded the intake budget")
        previous_state, previous_budget = state, used
    effects = _index(progress["effects"], "id", "effect event")
    latest = {}
    for effect in effects.values():
        _check_scope(scopes, effect["repo"], effect["path"], effect["action"])
        prior = latest.get(effect["key"])
        if prior and any(
            effect[field] != prior[field] for field in ("repo", "path", "action", "parameters_sha256")
        ):
            _reject("Idempotency key was reused with changed parameters")
        status = effect["status"]
        if status not in _EFFECT_TRANSITIONS[prior["status"] if prior else None]:
            _reject("Invalid or repeated effect transition")
        if ("receipt_ref" in effect) != (status == "confirmed"):
            _reject("Confirmed effects require a receipt")
        latest[effect["key"]] = effect

    owned = []
    for resource in _index(progress["resources"], "id", "resource").values():
        if resource["repo"] not in scopes:
            _reject("Resource refers to an unscoped repository")
        if resource["ownership"] == "owned":
            owned.append(resource)
        elif resource["status"] == "closed":
            _reject("Preexisting resource cannot be closed as task-owned")
        if resource["status"] in {"closed", "preserved"} and "receipt_ref" not in resource:
            _reject("Resource disposition requires a receipt")
    if "running" not in states and (effects or progress["resources"]):
        _reject("Execution records require a running checkpoint")
    return states[-1], previous_budget, latest, owned


def _verify_challenges(challenges, plan, intake, scopes, repo_roots, review_heads=None,
                       stage_review_sources=None):
    objections = {}
    last = None
    owners = {intake["executor"]}
    if plan:
        owners.update(step["owner"] for step in plan["steps"])
        owners.add(plan["author"])
    for round_number, challenge in enumerate(challenges, start=1):
        if not plan or challenge["plan_id"] != plan["id"]:
            _reject("Challenge identifies a different plan")
        if challenge["reviewer"] in owners:
            _reject("An implementation owner or plan author cannot independently review their work")
        if challenge["round"] != round_number:
            _reject("Challenge rounds must be sequential")
        if challenge["candidate_heads"].keys() != scopes.keys():
            _reject("Challenge candidate repositories do not match the task")
        current = _index(challenge["objections"], "id", "objection")
        if any(
            prior["disposition"] == "open" and identity not in current
            for identity, prior in objections.items()
        ):
            _reject("Open objection disappeared without a resolution")
        for identity, objection in current.items():
            evidence = objection["evidence"]
            if evidence["repo"] not in challenge["candidate_heads"]:
                _reject("Objection evidence refers to an unscoped repository")
            if identity in objections and evidence != objections[identity]["evidence"]:
                _reject("Objection evidence changed across review rounds")
            _verify_artifact(evidence, repo_roots)
            if objection["disposition"] == "resolved":
                resolution = objection.get("resolution")
                if not resolution or resolution["repo"] != evidence["repo"]:
                    _reject("Resolved objection needs a repository-bound resolution artifact")
                _verify_artifact(resolution, repo_roots)
            elif "resolution" in objection:
                _reject("Open objection cannot claim resolution evidence")
        open_objections = any(item["disposition"] == "open" for item in current.values())
        if open_objections != (challenge["verdict"] == "changes_required"):
            _reject("Challenge verdict conflicts with its objections")
        objections.update(current)
        last = challenge
    if review_heads is not None and (intake["review_required"] or last):
        if not last or last["verdict"] != "accepted":
            _reject("Completion requires an accepted independent challenge")
        if last["plan_sha256"] != record_digest(plan):
            _reject("Challenge evidence is out of date for the current plan digest")
        if any(last["candidate_heads"][repo] not in (head, (stage_review_sources or {}).get(repo))
               for repo, head in review_heads.items()):
            _reject("Challenge evidence is out of date for a candidate head")


def _verify_handoffs(handoffs, events, plan, intake, trusted, repo_roots, budget_used):
    by_id = _index(handoffs, "id", "handoff")
    by_thread = {}
    for event in _index(events, "id", "runtime event").values():
        thread = event["thread_id"]
        prior = by_thread.get(thread)
        if event["status"] == "started":
            if prior or "handoff_id" in event or "artifact" in event:
                _reject("Invalid or repeated runtime start")
        elif not prior or prior["status"] != "started" or prior["agent_role"] != event["agent_role"]:
            _reject("Runtime terminal event needs a matching role and start")
        by_thread[thread] = event
        if event["status"] == "completed":
            if event.get("handoff_id") not in by_id or "artifact" not in event:
                _reject("Completed runtime role has no linked handoff and artifact")
            if by_id[event["handoff_id"]]["runtime_event_id"] != event["id"]:
                _reject("Runtime event and handoff references disagree")
        elif event["status"] != "started" and ("handoff_id" in event or "artifact" in event):
            _reject("Unsuccessful runtime event cannot claim completed handoff")

    observed = set()
    for handoff in by_id.values():
        if not plan or handoff["plan_id"] != plan["id"]:
            _reject("Handoff identifies a different plan")
        event = by_thread.get(handoff["thread_id"])
        if not event or event["status"] != "completed":
            _reject("Handoff lacks an observed completed runtime event")
        if (
            event["id"] != handoff["runtime_event_id"]
            or event["handoff_id"] != handoff["id"]
            or event["agent_role"] != handoff["role"]
            or event["artifact"] != handoff["artifact"]
        ):
            _reject("Runtime observation conflicts with handoff")
        repo = handoff["artifact"]["repo"]
        if trusted.candidate_heads.get(repo) != handoff["subject_sha"]:
            _reject("Handoff does not match the candidate repository and revision")
        if any(handoff["budget_used"][key] > budget_used[key] for key in budget_used):
            _reject("Handoff budget exceeds cumulative progress")
        _verify_artifact(handoff["artifact"], repo_roots)
        observed.add(handoff["role"])
    # Repeated runs of the same role are independent child-budget charges.
    if len(by_thread) > budget_used["child_runs"]:
        _reject("Observed child runs exceed cumulative progress")
    return observed, any(event["status"] == "started" for event in by_thread.values())


def _scope_key(repo, candidate):
    return repo, candidate["base_ref"], candidate["base_sha"], candidate["head_sha"]


def _check_change_paths(changes, scope) -> None:
    for change in changes:
        old, new = change["old_path"], change["new_path"]
        kind = change["kind"]
        # `edit` is the generic source-change capability; hosts may instead
        # authorize explicit Git change kinds. Path scope alone grants no effect.
        if "edit" not in scope["effects"] and kind not in scope["effects"]:
            _reject("Committed change effect is outside intake scope")
        if kind == "add":
            valid = old is None and new is not None
        elif kind == "delete":
            valid = old is not None and new is None
        elif kind == "modify":
            valid = old is not None and old == new
        else:
            valid = old is not None and new is not None and old != new
        if not valid:
            _reject("Committed change lacks paths for its recorded kind")
        for path in (old, new):
            if path is not None:
                _check_path_scope(scope, path)


def _verify_delivery_chain(completion, scopes, intake, trusted):
    deliveries = _index(completion["deliveries"], "repo", "delivery repository")
    if deliveries.keys() != scopes.keys() or deliveries.keys() != trusted.candidate_heads.keys():
        _reject("Delivery and trusted candidate repositories must match intake scope")
    changed = {repo for repo, delivery in deliveries.items() if delivery["code_changed"]}
    if changed != trusted.changed_repos:
        _reject("Declared changes do not match inspected repositories")

    intake_digest = record_digest(intake)
    observed_scopes = {}
    for observation in completion["committed_scopes"]:
        repo = observation["repo"]
        key = _scope_key(repo, observation["candidate"])
        if repo not in scopes or observation["intake_sha256"] != intake_digest or key in observed_scopes:
            _reject("Committed scope observation is duplicate or has a different task scope")
        _check_change_paths(observation["changes"], scopes[repo])
        observed_scopes[key] = observation

    def require_scope(repo, candidate):
        observation = observed_scopes.pop(_scope_key(repo, candidate), None)
        if not observation:
            _reject("Missing committed scope observation at the exact base and head")
        return observation

    completed = completion["mode"] == "completed"
    integrations = _index(completion["integrations"], "id", "integration")
    required_subjects = set()
    review_heads = {}
    staging_heads = {}
    pending = []
    for repo, delivery in deliveries.items():
        head = delivery["head_sha"]
        if head != trusted.candidate_heads[repo]:
            _reject("Delivery does not match exact candidate head")
        required_subjects.add((repo, head))
        review_heads[repo] = head
        receipt_ids = delivery["integration_ids"]
        next_candidate = delivery.get("pending")
        if repo not in changed:
            if receipt_ids or next_candidate:
                _reject("An unchanged repository cannot claim integration stages")
            continue
        scope = scopes[repo]
        stages = tuple(dict.fromkeys((scope["base_ref"], scope["target_ref"])))
        if len(receipt_ids) > len(stages) or completed and len(receipt_ids) != len(stages):
            _reject("Changed code requires merged integration receipts for its scoped destinations")
        if not completed and len(receipt_ids) == len(stages):
            _reject("Readiness requires a pending scoped destination")
        for ref, identity in zip(stages, receipt_ids):
            receipt = integrations.pop(identity, None)
            if not receipt:
                _reject("Missing or repeated integration receipt")
            if (
                receipt["repo"] != repo or receipt["head_sha"] != head
                or receipt["base_ref"] != ref or receipt["status"] != "merged"
            ):
                _reject("Integration receipt is not merged at the expected repository, ref and head")
            observation = require_scope(repo, receipt)
            if ref == stages[0] and not observation["changes"]:
                _reject("Changed repository has an empty initial committed diff")
            review_heads[repo] = head
            head = receipt["merge_sha"]
            if ref == stages[0] and len(stages) == 2:
                staging_heads[repo] = head
            required_subjects.add((repo, head))
        if completed:
            if next_candidate or trusted.delivered_heads.get(repo) != head:
                _reject("Integrated revision does not match delivered revision")
            continue
        ref = stages[len(receipt_ids)]
        live = trusted.target_bases.get(repo, {})
        if (
            not next_candidate or next_candidate["base_ref"] != ref
            or next_candidate["head_sha"] != head or next_candidate["base_sha"] != live.get(ref)
        ):
            _reject("Pending stage does not match the live target base and exact candidate head")
        if receipt_ids and live.get(stages[len(receipt_ids) - 1]) != head:
            _reject("The prior integration result no longer matches its live target ref")
        observation = require_scope(repo, next_candidate)
        if not receipt_ids and not observation["changes"]:
            _reject("Changed repository has an empty initial committed diff")
        review_heads[repo] = head
        pending.append(PendingIntegration(repo, **next_candidate))
    if integrations:
        _reject("Integration receipt is unrelated to the delivery")
    if observed_scopes:
        _reject("Committed scope observation is unrelated to an integration stage")
    if not completed and not pending:
        _reject("Readiness requires a pending integration")
    stage_review_sources = {}
    for repo, witness in trusted.same_tree_staging_reviews.items():
        staging = staging_heads.get(repo)
        source = trusted.candidate_heads.get(repo)
        if (staging is None or staging == source or review_heads.get(repo) != staging
                or witness != {staging: source}):
            _reject("Review tree equality does not bind the exact source and observed staging merge")
        stage_review_sources[repo] = source
    return required_subjects, review_heads, stage_review_sources, tuple(pending)


def _verify_completion(completion, scopes, intake, criteria, required_checks, trusted, repo_roots):
    required_subjects, review_heads, stage_review_sources, pending = _verify_delivery_chain(
        completion, scopes, intake, trusted
    )

    by_result = {"pass": [], "fail": [], "skip": []}
    by_check = {}
    for identity, check in _index(completion["checks"], "id", "check receipt").items():
        repo, name, sha = check["repo"], check["name"], check["subject_sha"]
        if repo not in scopes or check["artifact"]["repo"] != repo:
            _reject("Check receipt repository does not match its scope or artifact")
        _verify_artifact(check["artifact"], repo_roots)
        conclusion = check["conclusion"]
        by_result[conclusion].append(identity)
        by_check.setdefault((repo, sha, check["kind"], name), set()).add(conclusion)

    required = {(repo, "qa", name) for repo, name in required_checks}
    required.update(
        (item["repo"], "criterion", identity)
        for identity, item in criteria.items() if item["required"]
    )
    for repo, sha in sorted(required_subjects):
        for required_repo, kind, name in sorted(required):
            if repo != required_repo:
                continue
            conclusions = by_check.get((repo, sha, kind, name), set())
            if conclusions != {"pass"}:
                _reject(f"Required {kind} check {name} lacks an unambiguous pass at {sha}")
    return by_result, review_heads, stage_review_sources, pending


def verify_workflow(
    bundle: Mapping[str, Any], *, repo_roots: Mapping[str, Path], trusted: TrustedEvidence
) -> VerificationResult:
    """Validate a v1 workflow without running plan text or making provider calls.

    Partial, blocked, failed and cancelled snapshots carry no completion mode.
    VerificationResult.mode is set only when the corresponding evidence gates pass.
    The two-round review limit applies across integration stages. A changed
    stage candidate requiring a third review cannot obtain a readiness verdict.
    """
    _validate_schema(bundle)
    intake, plan, progress = bundle["intake"], bundle["plan"], bundle["progress"]
    task_id = intake["task_id"]
    completion = bundle["completion"]
    records = [progress, *bundle["challenges"], *bundle["handoffs"], *bundle["runtime_events"]]
    if completion:
        records.append(completion)
    if task_id != trusted.task_id or any(record["task_id"] != task_id for record in records):
        _reject("Workflow records identify different tasks")
    _verify_inventory(bundle, trusted)
    scopes, criteria, required_checks = _verify_intake(intake)
    _verify_plan(plan, progress, intake, scopes)
    state, budget_used, effects, resources_owned = _verify_progress(progress, intake, scopes)
    observed, running_children = _verify_handoffs(
        bundle["handoffs"], bundle["runtime_events"], plan, intake, trusted, repo_roots, budget_used
    )
    if not completion:
        if state == "completed":
            _reject("Completed state requires a verified completion record")
        _verify_challenges(bundle["challenges"], plan, intake, scopes, repo_roots)
        return VerificationResult(state, None, tuple(sorted(observed)))
    if not plan or completion["plan_id"] != plan["id"]:
        _reject("Completion identifies a different plan")
    mode = completion["mode"]
    expected_states = {"completed"} if mode == "completed" else {"verifying", "integrating"}
    if state not in expected_states:
        _reject("Completion mode conflicts with lifecycle state")
    if completion["integrations"] and state == "verifying":
        _reject("Prior integration receipts require the integrating state")
    if mode == "completed" and trusted.changed_repos and not any(
        checkpoint["state"] == "integrating" for checkpoint in progress["checkpoints"]
    ):
        _reject("Changed code must pass through the integrating state")
    if not set(intake["required_roles"]) <= observed:
        _reject("Missing required observed specialist handoff")
    if running_children:
        _reject("Completion cannot retain a running child")
    if any(item["status"] in {"attempt", "uncertain"} for item in effects.values()):
        _reject("Completion cannot retain an uncertain effect")
    if any(item["status"] == "intent" for item in effects.values()):
        _reject("Completion cannot retain an unexecuted effect intent")
    retained_git = (
        completion["mode"] == "ready_to_integrate"
    )
    if any(item["status"] != "closed" and not (
        retained_git and item.get("kind") in {"branch", "worktree", "pr"}
        and item["status"] == "active" and item.get("lease_ref") and item.get("receipt_ref")
    ) for item in resources_owned):
        _reject("Completion requires closure for every task-owned disposable resource")
    results, review_heads, stage_review_sources, pending = _verify_completion(
        completion, scopes, intake, criteria, required_checks, trusted, repo_roots
    )
    _verify_challenges(bundle["challenges"], plan, intake, scopes, repo_roots, review_heads,
                       stage_review_sources)
    return VerificationResult(
        state, mode, tuple(sorted(observed)),
        tuple(results["pass"]), tuple(results["fail"]), tuple(results["skip"]), pending,
    )


def _json_file(path: Path) -> Any:
    def unique_keys(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                _reject("Duplicate key in JSON input")
            result[key] = value
        return result

    def invalid_constant(_value):
        _reject("Non-finite value in JSON input")

    with path.open("rb") as handle:
        limit = 4 * 1024 * 1024
        data = handle.read(limit + 1)
    if len(data) > limit:
        _reject("JSON input exceeds the 4 MiB limit")
    return json.loads(data, object_pairs_hook=unique_keys, parse_constant=invalid_constant)


def main(argv: list[str] | None = None) -> int:
    """Run the offline evidence verifier with explicitly supplied observations."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bundle", type=Path)
    parser.add_argument("--observations", required=True, type=Path,
                        help="normalized snapshot from the caller's trusted evidence collector")
    parser.add_argument("--repo-root", action="append", default=[], metavar="OWNER/REPO=PATH")
    args = parser.parse_args(argv)
    try:
        repo_roots = {}
        for item in args.repo_root:
            repo, separator, directory = item.partition("=")
            if not repo or not separator or not directory or repo in repo_roots:
                _reject("Each --repo-root must bind a unique repository to one directory")
            repo_roots[repo] = Path(directory)
        observations = _json_file(args.observations)
        observations["changed_repos"] = frozenset(observations.get("changed_repos", ()))
        trusted = TrustedEvidence(**observations)
        result = verify_workflow(_json_file(args.bundle), repo_roots=repo_roots, trusted=trusted)
    except (OSError, TypeError, ValueError, AttributeError, RecursionError) as exc:
        error = str(exc) if isinstance(exc, ContractError) else "Invalid or unreadable verifier input"
        print(json.dumps({"verified": False, "error": error}))
        return 1
    print(json.dumps({"verified": True, **asdict(result)}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
