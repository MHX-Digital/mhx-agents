"""Real disposable Git objects and synthetic GitHub runner events."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


_draft = Path(__file__).with_name("write_candidate_receipt.py")
_source = _draft if _draft.is_file() else Path(__file__).resolve().parents[1] / "scripts/ci/write_candidate_receipt.py"
_spec = importlib.util.spec_from_file_location("candidate_receipt_fixture", _source)
receipt = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
_spec.loader.exec_module(receipt)
REPO = "example/widget"
CLOCK = 1_775_000_000
CHECK = "Python 3.12"


@pytest.fixture
def candidate(tmp_path):
    repo = tmp_path / "fixture checkout"
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(["git", "-C", str(repo), *args], text=True,
                                       stderr=subprocess.PIPE, timeout=8).strip()

    git("init", "-qb", "main", "--template=")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.invalid")
    git("config", "commit.gpgsign", "false")
    for name, contents in ((receipt.WORKFLOW, "name: Fictional QA\n"),
                           (receipt.PRODUCER, _source.read_text())):
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(contents)
    git("add", ".")
    git("commit", "-qm", "Shared baseline")
    shared = git("rev-parse", "HEAD")
    git("switch", "-qc", "task/fixture")
    (repo / "code with spaces.txt").write_text("new fixture\n")
    git("add", ".")
    git("commit", "-qm", "Fixture head")
    head = git("rev-parse", "HEAD")
    git("switch", "-q", "main")
    git("commit", "--allow-empty", "-qm", "Advance base")
    base = git("rev-parse", "HEAD")
    git("merge", "--no-ff", "--no-edit", head)
    tested = git("rev-parse", "HEAD")
    event = {"number": 17, "repository": {"full_name": REPO, "id": 333},
             "pull_request": {"number": 17, "state": "open", "body": "arbitrary body and secret-like text",
                              "base": {"repo": {"full_name": REPO}, "ref": "main", "sha": base},
                              "head": {"repo": {"full_name": "another-owner/widget"}, "ref": "task/fixture",
                                       "sha": head}},
             "raw_metadata": {"path": "/private/test/host"}}
    slot = tmp_path / "event fixture.json"
    env = {"GITHUB_EVENT_PATH": str(slot), "GITHUB_EVENT_NAME": "pull_request", "GITHUB_REPOSITORY": REPO,
           "GITHUB_REPOSITORY_ID": "333", "GITHUB_SHA": tested, "GITHUB_REF": "refs/pull/17/merge",
           "GITHUB_WORKFLOW_REF": f"{REPO}/{receipt.WORKFLOW}@refs/pull/17/merge",
           "GITHUB_WORKFLOW_SHA": tested, "GITHUB_RUN_ID": "9889", "GITHUB_RUN_ATTEMPT": "2",
           "GITHUB_JOB": "test", "SYNTHETIC_SECRET": "fictional hidden token"}

    def build():
        slot.write_text(json.dumps(event))
        return receipt.build_receipt(repo, CHECK, env, recorded_at_unix=CLOCK)

    return repo, git, shared, env, event, build


def test_exact_pr_parent_order_tree_runner_identity_and_privacy(candidate):
    repo, git, _, env, event, build = candidate
    data = build()
    base, head = event["pull_request"]["base"]["sha"], event["pull_request"]["head"]["sha"]
    assert data["tested_sha"] == env["GITHUB_SHA"]
    assert data["tested_tree_sha"] == git("rev-parse", "HEAD^{tree}")
    assert data["tested_parent_shas"] == [base, head]
    assert data["base_sha"] == base and data["head_sha"] == head
    assert data["pull_request_number"] == 17 and data["head_repository"] == "another-owner/widget"
    assert data["recorded_at_unix"] == CLOCK and (data["run_id"], data["run_attempt"]) == (9889, 2)
    for field, filename in (("workflow", receipt.WORKFLOW), ("producer", receipt.PRODUCER)):
        assert data[field + "_sha256"] == hashlib.sha256((repo / filename).read_bytes()).hexdigest()
        assert data[field + "_blob_oid"] == git("rev-parse", "HEAD:" + filename)
    encoded = receipt.encode_receipt(data).decode()
    assert all(value not in encoded for value in ("arbitrary body", "/private/test", "fictional hidden token", str(repo)))
    assert receipt.encode_receipt(build()) == encoded.encode()


def test_same_source_at_another_base_cannot_reuse_old_merge(candidate):
    _, _, shared, _, event, build = candidate
    old = build()
    event["pull_request"]["base"]["sha"] = shared
    assert old["head_sha"] == event["pull_request"]["head"]["sha"]
    with pytest.raises(receipt.ReceiptError, match="parents do not match"):
        build()


@pytest.mark.parametrize("mutation,error", [
    (lambda env, event: event["pull_request"]["head"].update(sha=env["GITHUB_SHA"]), "parents do not match"),
    (lambda env, event: event["pull_request"]["head"].update(sha="HEAD"), "full nonzero"),
    (lambda env, event: event["pull_request"]["head"].update(ref="unsafe branch"), "invalid branch ref"),
    (lambda env, event: event["pull_request"]["head"].update(ref="bad..branch"), "invalid branch ref"),
    (lambda env, event: event["pull_request"]["base"]["repo"].update(full_name="outside/widget"), "base repository"),
    (lambda env, event: event["pull_request"].update(number=18), "numbers differ"),
    (lambda env, event: event["pull_request"].update(state="closed"), "open pull request"),
    (lambda env, event: env.update(GITHUB_REPOSITORY_ID="444"), "repository does not match"),
    (lambda env, event: env.update(GITHUB_REF="refs/pull/18/merge"), "open pull request"),
    (lambda env, event: env.update(GITHUB_WORKFLOW_REF="outside/source"), "workflow ref"),
    (lambda env, event: env.update(GITHUB_RUN_ATTEMPT="0"), "numeric run attempt"),
    (lambda env, event: env.update(GITHUB_EVENT_NAME="workflow_dispatch"), "unsupported event"),
])
def test_wrong_event_identity_cannot_emit_receipt(candidate, mutation, error):
    _, _, _, env, event, build = candidate
    mutation(env, event)
    with pytest.raises(receipt.ReceiptError, match=error):
        build()


@pytest.mark.parametrize("merge", [False, True])
def test_push_binds_delivered_commit_with_one_or_two_parents(candidate, merge):
    _, git, _, env, event, build = candidate
    if not merge:
        git("commit", "--allow-empty", "-qm", "One-parent delivered commit")
    committed = git("rev-parse", "HEAD")
    env.update(GITHUB_SHA=committed, GITHUB_WORKFLOW_SHA=committed, GITHUB_EVENT_NAME="push", GITHUB_REF="refs/heads/main",
               GITHUB_WORKFLOW_REF=f"{REPO}/{receipt.WORKFLOW}@refs/heads/main")
    event.update(ref="refs/heads/main", after=committed, deleted=False)
    data = build()
    assert data["tested_sha"] == data["after_sha"] == committed
    assert data["ref"] == "refs/heads/main"
    assert len(data["tested_parent_shas"]) == (2 if merge else 1)
    assert not ({"base_sha", "head_sha", "pull_request_number"} & data.keys())
    event["after"] = data["tested_parent_shas"][0]
    with pytest.raises(receipt.ReceiptError, match="does not identify"):
        build()


def test_pr_head_only_checkout_cannot_claim_merged_candidate(candidate):
    _, git, _, env, event, build = candidate
    head = event["pull_request"]["head"]["sha"]
    git("checkout", "--detach", head)
    env["GITHUB_SHA"] = head
    with pytest.raises(receipt.ReceiptError, match="parents do not match"):
        build()


def test_workflow_and_producer_direct_bytes_must_match_git_objects(candidate):
    repo, git, shared, env, _, build = candidate
    env["GITHUB_WORKFLOW_SHA"] = shared  # ancestor with the exact same blob
    build()
    (repo / receipt.WORKFLOW).write_text("name: Altered workflow\n")
    with pytest.raises(receipt.ReceiptError, match="checked-out workflow differs"):
        build()
    git("checkout", "--", receipt.WORKFLOW)
    (repo / receipt.PRODUCER).write_text("print('changed source')\n")
    with pytest.raises(receipt.ReceiptError, match="receipt producer differs"):
        build()


def test_hidden_index_flags_rejected_even_when_git_diff_is_clean(candidate):
    repo, git, _, _, _, build = candidate
    git("update-index", "--assume-unchanged", "code with spaces.txt")
    (repo / "code with spaces.txt").write_text("unobserved local delta\n")
    assert not git("diff", "HEAD", "--", "code with spaces.txt")
    with pytest.raises(receipt.ReceiptError, match="hidden index flags"):
        build()


def test_cli_rechecks_same_candidate_and_preserves_existing_receipt(candidate, tmp_path):
    if sys.version_info[:2] not in ((3, 10), (3, 12)):
        pytest.skip("CLI only records the two configured Python jobs")
    repo, git, _, env, _, build = candidate
    build()
    path = tmp_path / "candidate.json"
    args = [sys.executable, "-I", str(repo / receipt.PRODUCER), "--repo", str(repo),
            "--check-name", f"Python {sys.version_info.major}.{sys.version_info.minor}"]

    def cli(option):
        return subprocess.run([*args, option, str(path)], env={**os.environ, **env},
                              capture_output=True, timeout=8, check=False).returncode

    assert cli("--output") == 0
    original = path.read_bytes()
    assert cli("--verify") == 0
    assert cli("--output") == 1
    assert path.read_bytes() == original
    path.write_bytes(original + b"\n")
    assert cli("--verify") == 1
    path.write_bytes(original)
    git("commit", "--allow-empty", "-qm", "Changed after initial receipt")
    assert cli("--verify") == 1
    assert path.read_bytes() == original


def test_duplicate_event_keys_are_rejected_without_printing_contents(candidate, capsys):
    repo, _, _, env, _, build = candidate
    build()
    slot = Path(env["GITHUB_EVENT_PATH"])
    slot.write_bytes(slot.read_bytes().rstrip()[:-1] + b',"number":777,"body":"sensitive-tester-marker"}')
    with pytest.raises(receipt.ReceiptError, match="duplicate field"):
        receipt.build_receipt(repo, CHECK, env, recorded_at_unix=CLOCK)
    assert capsys.readouterr().err == ""
