"""Bind a CI job's checkout to trusted runner identity and exact Git objects."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Mapping


WORKFLOW = ".github/workflows/mcp-release-gates.yml"
PRODUCER = "scripts/ci/write_candidate_receipt.py"
CHECKS = frozenset({"Python 3.10", "Python 3.12"})
MAX_EVENT = 16 * 1024 * 1024
MAX_BLOB = 256 * 1024
MAX_RECEIPT = 8192
_OID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,99}/[A-Za-z0-9][A-Za-z0-9._-]{0,99}")


class ReceiptError(ValueError):
    """The tested candidate could not be proven."""


def _oid(value) -> str:
    if not isinstance(value, str) or not _OID.fullmatch(value) or not value.strip("0"):
        raise ReceiptError("expected full nonzero Git object ID")
    return value


def _positive(value, label: str) -> int:
    if type(value) is int:
        number = value
    elif isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,18}", value):
        number = int(value)
    else:
        raise ReceiptError(f"expected numeric {label}")
    if not 0 < number < 2 ** 63:
        raise ReceiptError(f"invalid numeric {label}")
    return number


def _repository(value) -> str:
    if not isinstance(value, str) or not _REPO.fullmatch(value):
        raise ReceiptError("invalid repository name")
    return value


def _git(repo: Path, *args: str, codes: tuple[int, ...] = (0,)) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_NO_REPLACE_OBJECTS="1", GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1",
               GIT_ALLOW_PROTOCOL="", LC_ALL="C")
    result = subprocess.run(["git", "--no-pager", "-c", "core.fsmonitor=false", "-C", str(repo), *args],
                            capture_output=True, env=env, timeout=20)
    if result.returncode not in codes:
        raise ReceiptError("Git could not verify candidate checkout and objects")
    return result


def _branch(repo: Path, value) -> str:
    if (not isinstance(value, str) or not value or len(value) > 255
            or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value)):
        raise ReceiptError("invalid branch ref in event")
    if _git(repo, "check-ref-format", "refs/heads/" + value, codes=(0, 1)).returncode:
        raise ReceiptError("invalid branch ref in event")
    return value


def _read(path: Path, limit: int) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= limit:
            raise ReceiptError("input is not a bounded regular file")
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise ReceiptError("input exceeded its size limit")
    return data


def _parse_json(data: bytes) -> dict:
    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ReceiptError("duplicate field in runner input")
        return result

    def invalid(_):
        raise ReceiptError("invalid numeric constant in runner input")

    value = json.loads(data, object_pairs_hook=unique, parse_constant=invalid)
    if not isinstance(value, dict):
        raise ReceiptError("runner input must be an object")
    return value


def _verify_commit(repo: Path, sha: str) -> None:
    if _git(repo, "cat-file", "-t", sha).stdout.strip() != b"commit":
        raise ReceiptError("expected Git commit object")


def _parents_and_tree(repo: Path, sha: str) -> tuple[list[str], str]:
    _verify_commit(repo, sha)
    raw = _git(repo, "cat-file", "commit", sha).stdout
    headers = raw.partition(b"\n\n")[0].splitlines()
    tree = [_oid(line[5:].decode("ascii")) for line in headers if line.startswith(b"tree ")]
    parents = [_oid(line[7:].decode("ascii")) for line in headers if line.startswith(b"parent ")]
    if len(tree) != 1 or len(parents) > 32:
        raise ReceiptError("invalid tested commit tree or parent inventory")
    if _git(repo, "cat-file", "-t", tree[0]).stdout.strip() != b"tree":
        raise ReceiptError("tested commit tree is unavailable")
    return parents, tree[0]


def _blob(repo: Path, sha: str, path: str) -> tuple[str, bytes]:
    raw = _git(repo, "ls-tree", "--full-tree", "-z", sha, "--", path).stdout
    fields = raw.rstrip(b"\0").split(b"\t")
    if len(fields) != 2 or fields[1] != path.encode():
        raise ReceiptError("workflow or receipt producer path is missing from the verified tree")
    mode, kind, oid = fields[0].decode("ascii").split()
    _oid(oid)
    if mode not in {"100644", "100755"} or kind != "blob":
        raise ReceiptError("workflow and receipt producer must be regular Git files")
    size = int(_git(repo, "cat-file", "-s", oid).stdout.strip())
    if not 0 < size <= MAX_BLOB:
        raise ReceiptError("workflow or receipt producer exceeds its size limit")
    return oid, _git(repo, "cat-file", "blob", oid).stdout


def _pull_candidate(repo: Path, event: dict, env: Mapping[str, str], repository: str,
                    parents: list[str]) -> dict:
    pull = event["pull_request"]
    number = _positive(event["number"], "pull request number")
    if _positive(pull["number"], "pull request number") != number:
        raise ReceiptError("pull request numbers differ in runner event")
    if env.get("GITHUB_REF") != f"refs/pull/{number}/merge" or pull.get("state") != "open":
        raise ReceiptError("expected an open pull request merge ref")
    base, head = pull["base"], pull["head"]
    if _repository(base["repo"]["full_name"]).casefold() != repository.casefold():
        raise ReceiptError("pull request base repository does not match runner repository")
    base_sha, head_sha = _oid(base["sha"]), _oid(head["sha"])
    if base_sha == head_sha or parents != [base_sha, head_sha]:
        raise ReceiptError("tested merge parents do not match the event base and head")
    for sha in (base_sha, head_sha):
        _verify_commit(repo, sha)
    return {"pull_request_number": number, "base_sha": base_sha, "head_sha": head_sha,
            "base_ref": _branch(repo, base["ref"]), "head_ref": _branch(repo, head["ref"]),
            "head_repository": _repository(head["repo"]["full_name"])}


def _push_candidate(repo: Path, event: dict, env: Mapping[str, str], commit: str) -> dict:
    ref, after = event["ref"], _oid(event["after"])
    if (not isinstance(ref, str) or not ref.startswith("refs/heads/") or ref != env.get("GITHUB_REF")
            or after != commit or event.get("deleted") is not False):
        raise ReceiptError("push event does not identify the tested branch tip")
    _branch(repo, ref.removeprefix("refs/heads/"))
    return {"ref": ref, "after_sha": after}


def _clean(repo: Path) -> None:
    if _git(repo, "diff", "--quiet", "--no-ext-diff", "HEAD", "--", codes=(0, 1)).returncode:
        raise ReceiptError("tracked checkout differs from the tested revision")
    flags = _git(repo, "ls-files", "-v", "-z").stdout.split(b"\0")
    if any(row[:1] == b"S" or row[:1].islower() for row in flags if row):
        raise ReceiptError("tracked checkout has hidden index flags")


def build_receipt(repo: Path, check_name: str, env: Mapping[str, str], *, recorded_at_unix: int) -> dict:
    """Read runner metadata and verify every Git object represented in the receipt."""
    if check_name not in CHECKS or env.get("GITHUB_JOB") != "test":
        raise ReceiptError("check must be a configured Python matrix job")
    repo = repo.resolve()
    if os.fsdecode(_git(repo, "rev-parse", "--show-toplevel").stdout.rstrip(b"\n")) != str(repo):
        raise ReceiptError("receipt requires the root of the checked out repository")
    event_name = env.get("GITHUB_EVENT_NAME")
    if event_name not in {"pull_request", "push"}:
        raise ReceiptError("unsupported event for tested-candidate attestation")
    event = _parse_json(_read(Path(env["GITHUB_EVENT_PATH"]), MAX_EVENT))
    repository = _repository(env.get("GITHUB_REPOSITORY"))
    if (_repository(event["repository"]["full_name"]).casefold() != repository.casefold()
            or _positive(event["repository"]["id"], "repository ID") !=
            _positive(env.get("GITHUB_REPOSITORY_ID"), "repository ID")):
        raise ReceiptError("runner repository does not match the event")
    commit = _oid(env.get("GITHUB_SHA"))
    if _git(repo, "rev-parse", "--verify", "--end-of-options", "HEAD^{commit}").stdout.decode().strip() != commit:
        raise ReceiptError("checked out HEAD does not match runner commit")
    parents, tree = _parents_and_tree(repo, commit)
    candidate = (_pull_candidate(repo, event, env, repository, parents) if event_name == "pull_request"
                 else _push_candidate(repo, event, env, commit))
    expected_workflow_ref = f"{repository}/{WORKFLOW}@{env['GITHUB_REF']}"
    if env.get("GITHUB_WORKFLOW_REF") != expected_workflow_ref:
        raise ReceiptError("runner workflow ref is outside the configured checkout event")
    workflow_sha = _oid(env.get("GITHUB_WORKFLOW_SHA"))
    _verify_commit(repo, workflow_sha)
    workflow_oid, workflow = _blob(repo, workflow_sha, WORKFLOW)
    if _blob(repo, commit, WORKFLOW)[0] != workflow_oid or _read(repo / WORKFLOW, MAX_BLOB) != workflow:
        raise ReceiptError("checked-out workflow differs from the runner workflow")
    producer_oid, producer = _blob(repo, commit, PRODUCER)
    if _read(repo / PRODUCER, MAX_BLOB) != producer:
        raise ReceiptError("checked-out receipt producer differs from its tested Git blob")
    _clean(repo)
    return {
        "schema_version": 1, "repository": repository, "event": event_name, "check_name": check_name,
        "run_id": _positive(env.get("GITHUB_RUN_ID"), "run ID"),
        "run_attempt": _positive(env.get("GITHUB_RUN_ATTEMPT"), "run attempt"),
        "workflow_path": WORKFLOW, "workflow_sha": workflow_sha, "workflow_blob_oid": workflow_oid,
        "workflow_sha256": hashlib.sha256(workflow).hexdigest(),
        "producer_path": PRODUCER, "producer_blob_oid": producer_oid, "producer_sha256": hashlib.sha256(producer).hexdigest(),
        "tested_sha": commit, "tested_parent_shas": parents, "tested_tree_sha": tree,
        "recorded_at_unix": _positive(recorded_at_unix, "receipt time"),
        **candidate,
    }


def encode_receipt(receipt: dict) -> bytes:
    return (json.dumps(receipt, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode("ascii")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--check-name", required=True, choices=sorted(CHECKS))
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--output", type=Path)
    mode.add_argument("--verify", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.check_name != f"Python {sys.version_info.major}.{sys.version_info.minor}":
            raise ReceiptError("runner Python version does not match the matrix check")
        previous_bytes = _read(args.verify, MAX_RECEIPT) if args.verify else None
        previous = _parse_json(previous_bytes) if previous_bytes is not None else None
        if args.verify and not previous:
            raise ReceiptError("candidate receipt is empty")
        instant = previous.get("recorded_at_unix") if previous is not None else int(time.time())
        receipt = build_receipt(args.repo, args.check_name, os.environ, recorded_at_unix=instant)
        if previous is not None:
            if previous_bytes != encode_receipt(receipt):
                raise ReceiptError("candidate receipt no longer matches the checkout")
        else:
            fd = os.open(args.output, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(encode_receipt(receipt))
    except ReceiptError as exc:
        print(f"candidate receipt rejected: {exc}", file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError, subprocess.SubprocessError):
        print("candidate receipt rejected: required runner data or Git objects are unavailable", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
