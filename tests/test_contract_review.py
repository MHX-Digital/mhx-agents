"""Synthetic denial regressions from the independent workflow contract review."""

from dataclasses import replace
import subprocess

import pytest

import test_work_contracts as examples


@pytest.fixture
def workflow():
    fixture = examples.WorkflowContractTests("test_ready_before_merge_with_observed_specialist")
    fixture.setUp()
    try:
        yield fixture
    finally:
        fixture.doCleanups()


def test_cannot_omit_known_failed_check(workflow):
    checks = workflow.completion["checks"]
    checks.append({**checks[0], "id": "failed-qa", "conclusion": "fail"})
    trusted = workflow.evidence()
    with pytest.raises(examples.ContractError, match="unambiguous pass"):
        workflow.verify(trusted)

    checks.pop()
    with pytest.raises(examples.ContractError):
        workflow.verify(trusted)


def test_cannot_omit_known_rejected_challenge(workflow):
    challenges = workflow.bundle["challenges"]
    challenges.append({
        **challenges[0], "id": "review-02", "round": 2, "verdict": "changes_required",
        "objections": [{
            "id": "missing-case", "description": "The empty case needs another test",
            "evidence": workflow.log, "disposition": "open",
        }],
    })
    trusted = workflow.evidence()
    with pytest.raises(examples.ContractError, match="accepted independent challenge"):
        workflow.verify(trusted)

    challenges.pop()
    with pytest.raises(examples.ContractError):
        workflow.verify(trusted)


def test_cannot_omit_known_running_child(workflow):
    events = workflow.bundle["runtime_events"]
    events.append({**events[0], "id": "start-02", "thread_id": "thread-02"})
    workflow.progress["checkpoints"][-1]["budget_used"]["child_runs"] = 2
    trusted = workflow.evidence()
    with pytest.raises(examples.ContractError, match="running child"):
        workflow.verify(trusted)

    events.pop()
    with pytest.raises(examples.ContractError):
        workflow.verify(trusted)


def test_exact_candidate_head_does_not_prove_changed_path_scope(workflow):
    def git(*args):
        return subprocess.check_output([
            "git", "-C", str(workflow.root), "-c", "user.name=Fixture",
            "-c", "user.email=fixture@example.invalid", *args,
        ], text=True, timeout=10).strip()

    git("init", "--quiet", "--template=")
    git("commit", "--quiet", "--allow-empty", "-m", "Synthetic base")
    workflow.artifact("docs/unrelated.txt", b"Fictional out-of-scope change\n")
    git("add", "docs/unrelated.txt")
    git("commit", "--quiet", "-m", "Synthetic candidate")
    assert git("diff", "--name-only", "HEAD^", "HEAD") == "docs/unrelated.txt"
    candidate = git("rev-parse", "HEAD")
    observed_heads = {examples.REPO: candidate}
    workflow.bundle["handoffs"][0]["subject_sha"] = candidate
    workflow.bundle["challenges"][0]["candidate_heads"] = observed_heads
    workflow.completion["deliveries"][0]["head_sha"] = candidate
    workflow.completion["checks"] = workflow.checks(candidate)

    with pytest.raises(examples.ContractError):
        workflow.verify(workflow.evidence(candidate_heads=observed_heads))


def test_challenge_cannot_survive_changed_plan_with_same_id(workflow):
    trusted = workflow.evidence()
    workflow.plan["steps"][0]["work"] = "Render and record the empty state"
    new_plan = examples.record_digest(workflow.plan)
    revised = replace(trusted, record_digests={**trusted.record_digests, "plan": new_plan})
    with pytest.raises(examples.ContractError):
        workflow.verify(revised)


def test_challenger_cannot_review_implementation_step_they_own(workflow):
    reviewer = workflow.bundle["challenges"][0]["reviewer"]
    workflow.plan["steps"][0]["owner"] = reviewer
    with pytest.raises(examples.ContractError):
        workflow.verify()


def test_inspection_scope_cannot_integrate_code_changes(workflow):
    workflow.intake["scope"][0]["effects"] = ["inspect"]
    workflow.plan["steps"][0]["effect"] = "inspect"
    digest = examples.record_digest(workflow.intake)
    for observed in workflow.completion["committed_scopes"]:
        observed["intake_sha256"] = digest
    for review in workflow.bundle["challenges"]:
        review["plan_sha256"] = examples.record_digest(workflow.plan)
    with pytest.raises(examples.ContractError, match="effect"):
        workflow.verify()


def test_ready_retains_only_independently_leased_git_resources(workflow):
    workflow.progress["resources"] = [{
        "id": "task-branch", "repo": examples.REPO, "ownership": "owned",
        "kind": "branch", "status": "active", "lease_ref": "lease-fence-1",
        "receipt_ref": "current-lease-observation",
    }]
    assert workflow.verify(workflow.evidence(observe_dispositions=True)).mode == "ready_to_integrate"
    workflow.progress["resources"][0].pop("lease_ref")
    with pytest.raises(examples.ContractError, match="closure|lease"):
        workflow.verify(workflow.evidence(observe_dispositions=True))


def test_completion_never_retains_a_leased_git_resource(workflow):
    workflow.complete()
    workflow.progress["resources"] = [{
        "id": "task-branch", "repo": examples.REPO, "ownership": "owned",
        "kind": "branch", "status": "active", "lease_ref": "lease-fence-1",
        "receipt_ref": "current-lease-observation",
    }]
    with pytest.raises(examples.ContractError, match="closure"):
        workflow.verify(workflow.evidence(observe_dispositions=True))


@pytest.mark.parametrize("kind", ["effect", "resource"])
def test_receipt_identifier_without_corroborating_observation_is_insufficient(workflow, kind):
    if kind == "effect":
        workflow.progress["effects"] = [
            workflow.effect("intent-01", "intent"),
            workflow.effect("attempt-01", "attempt"),
            workflow.effect("confirm-01", "confirmed", receipt_ref="unobserved-write"),
        ]
    else:
        workflow.progress["resources"] = [{
            "id": "resource-01", "repo": examples.REPO, "ownership": "owned",
            "status": "closed", "receipt_ref": "unobserved-closure",
        }]
    with pytest.raises(examples.ContractError):
        workflow.verify()
