"""Synthetic release chain and a real, isolated code/configuration recovery."""
from __future__ import annotations

import hashlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import tarfile
import time
import zipfile
from copy import deepcopy
from dataclasses import replace
from pathlib import Path

import pytest

from aak import release_manifest as release


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def record(root: Path, name: str, body: dict) -> str:
    data = json.dumps(body, sort_keys=True).encode()
    (root / name).write_bytes(data)
    return digest(data)


def package(kind: str, distribution: str, version: str) -> bytes:
    name = distribution.replace("-", "_") + "-" + version
    metadata = f"Metadata-Version: 2.1\nName: {distribution}\nVersion: {version}\n\n".encode()
    stream = io.BytesIO()
    if kind == "wheel":
        with zipfile.ZipFile(stream, "w") as archive:
            archive.writestr(f"{name}.dist-info/METADATA", metadata)
    else:
        with tarfile.open(fileobj=stream, mode="w:gz") as archive:
            member = tarfile.TarInfo(f"{name}/PKG-INFO")
            member.size = len(metadata)
            archive.addfile(member, io.BytesIO(metadata))
    return stream.getvalue()


@pytest.fixture(scope="module")
def exercise(tmp_path_factory):
    root = tmp_path_factory.mktemp("release-fixture")
    repo, assets = root / "checkout", root / "artifacts"
    repo.mkdir()
    assets.mkdir()
    env = {**os.environ, "GIT_AUTHOR_DATE": "2026-01-01T12:00:00Z", "GIT_COMMITTER_DATE": "2026-01-01T12:00:00Z"}

    def git(*args):
        return subprocess.check_output(["git", "-C", str(repo), *args], env=env,
                                       stderr=subprocess.PIPE, timeout=5, text=True).strip()

    git("init", "-b", "main", "--template=")
    git("config", "user.name", "Release fixture")
    git("config", "user.email", "fixture@example.invalid")
    git("config", "commit.gpgsign", "false")
    git("remote", "add", "origin", "https://example.invalid/example/widget.git")
    config = repo / "release config.json"
    app = repo / "app.py"
    db = root / "synthetic.sqlite"
    query = """
import json, sqlite3, sys
from pathlib import Path
config = json.loads(Path(__file__).with_name('release config.json').read_text())
with sqlite3.connect(sys.argv[1]) as db:
    print(json.dumps({'mode': config['mode'], 'jobs': db.execute(config['query']).fetchall()}))
"""
    app.write_text(query)
    config.write_text(json.dumps({"mode": "v1", "query": "SELECT id FROM jobs"}))
    git("add", ".")
    git("commit", "-qm", "Fictional v1")
    previous = git("rev-parse", "HEAD")
    git("tag", "-a", "v1.0.0", "-m", "Previous fixture release", previous)
    git("branch", "test")
    git("switch", "-c", "task/fixture")
    migrations = repo / "migrations"
    migrations.mkdir()
    migration = migrations / "001 add note.sql"
    migration.write_text("ALTER TABLE jobs ADD COLUMN note TEXT NOT NULL DEFAULT '';\n")
    config.write_text(json.dumps({"mode": "v2", "query": "SELECT id, note FROM jobs"}))
    git("add", ".")
    git("commit", "-qm", "Fictional v2 configuration plus migration")
    source = git("rev-parse", "HEAD")
    git("switch", "test")
    git("merge", "--no-ff", "--no-edit", source)
    staged = git("rev-parse", "HEAD")
    git("switch", "main")
    git("merge", "--no-ff", "--no-edit", staged)
    delivered = git("rev-parse", "HEAD")
    git("tag", "-a", "v1.1.0", "-m", "Fixture release", delivered)

    def tag(name, sha):
        ref = "refs/tags/" + name
        return {"ref": ref, "object_sha": git("rev-parse", "--verify", "--end-of-options", ref),
                "commit_sha": sha}

    def invoke():
        return subprocess.check_output([sys.executable, str(app), str(db)], timeout=5)

    def schema(conn):
        ddl = conn.execute("SELECT name, sql FROM sqlite_master ORDER BY name").fetchall()
        return digest(json.dumps(ddl).encode())

    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE jobs(id INTEGER NOT NULL)")
        conn.execute("INSERT INTO jobs VALUES (1)")
        conn.executescript(migration.read_text())
        conn.execute("UPDATE jobs SET note='retained'")
        before_schema = schema(conn)
    before = invoke()
    assert json.loads(before) == {"mode": "v2", "jobs": [[1, "retained"]]}
    started = time.monotonic_ns()
    git("switch", "-c", "recovery/fixture")
    git("revert", "-m", "1", "--no-edit", delivered)
    recovered = git("rev-parse", "HEAD")
    after = invoke()
    assert json.loads(after) == {"mode": "v1", "jobs": [[1]]}
    elapsed = (time.monotonic_ns() - started) // 1_000_000
    with sqlite3.connect(db) as conn:
        actual = conn.execute("SELECT id, note FROM jobs").fetchall()
        after_schema = schema(conn)
    assert actual == [(1, "retained")]
    assert before_schema == after_schema
    log = before + after + repr(actual).encode()
    tree = git("rev-parse", recovered + "^{tree}")
    common = {"release_sha": delivered, "previous_sha": previous, "recovery_sha": recovered,
              "recovered_tree_oid": tree, "migration_paths": ["migrations/001 add note.sql"]}
    measured = {"result": "passed", "configuration_restored": True, "code_verified": True, "elapsed_ms": elapsed}
    db_facts = {"database_strategy": "keep-schema-after-compatibility-check",
                "schema_before_recovery_sha256": before_schema, "schema_after_recovery_sha256": after_schema}
    (assets / "private fixture evidence").mkdir()
    log_ref, compat_ref = ("private fixture evidence/recovery log.json",
                           "private fixture evidence/database probe.json")
    log_sha = record(assets, log_ref, {**common, **measured, "kind": "release-recovery", "fixture_output": log.decode()})
    compat_sha = record(assets, compat_ref, {**common, **db_facts, "kind": "database-compatibility",
                                            "data_compatible": True, "private_result": repr(actual)})

    policy = release.ReleasePolicy("example/widget", "https://example.invalid/example/widget.git",
                                   "example-widget", ("Python 3.10", "Python 3.12", "Dependency audit"),
                                   "source-smoke", ("release config.json",))
    packaged = []
    for kind, filename in (("wheel", "wheel sample.whl"), ("sdist", "source sample.tar.gz")):
        # Structural package fixtures with synthetic installation attestations.
        data = package(kind, policy.distribution, "1.1.0")
        (assets / filename).write_bytes(data)
        install_ref = f"private fixture evidence/install {kind}.json"
        install_sha = record(assets, install_ref, {"kind": "package-install", "artifact_kind": kind,
                                                  "artifact_sha256": digest(data), "source_sha": delivered,
                                                  "distribution": policy.distribution, "version": "1.1.0",
                                                  "conclusion": "success", "isolated": True,
                                                  "import_verified": True, "outside_checkout": True,
                                                  "ci_receipt_ref": "fixture-ci"})
        packaged.append({"kind": kind, "filename": filename, "bytes": len(data), "sha256": digest(data),
                         "source_sha": delivered, "distribution": policy.distribution, "version": "1.1.0",
                         "build_ref": "/fixture-private/build", "install_ref": install_ref,
                         "install_sha256": install_sha})
    checks = [
        {"name": name, "kind": "ci", "commit_sha": head, "conclusion": "success", "receipt_ref": "fixture-ci"}
        for head in (source, staged, delivered) for name in policy.required_ci
    ]
    checks.append({"name": policy.source_qa, "kind": "source-qa", "commit_sha": source, "conclusion": "success",
                   "receipt_ref": "/fixture-private/process", "output_sha256": digest(before)})
    rows = [
        {"base_ref": target, "base_sha": previous, "head_sha": head, "merge_sha": merge,
         "repo": policy.repository, "status": "merged", "pr_ref": f"pr:{number}"}
        for target, head, merge, number in (("test", source, staged, 1), ("main", staged, delivered, 2))
    ]
    observations = {"repository": policy.repository, "version": "1.1.0", "source_sha": source,
                    "tag": tag("v1.1.0", delivered), "previous": {"version": "1.0.0", "commit_sha": previous,
                    "tag": tag("v1.0.0", previous)}, "refs": {"test": staged, "main": delivered},
                    "integrations": rows, "checks": checks, "artifacts": packaged,
                    "recovery": {**common, **measured, **db_facts, "log_ref": log_ref, "log_sha256": log_sha,
                                 "database_compatibility_ref": compat_ref, "database_compatibility_sha256": compat_sha}}
    return repo, assets, policy, observations, git, log


def test_actual_recovery_restores_old_config_and_preserves_applied_schema(exercise):
    repo, assets, policy, observations, _, log = exercise
    manifest = release.build_manifest(repo, assets, policy, observations)
    assert manifest["commit_sha"] == observations["refs"]["main"]
    assert manifest["recovery"]["log_sha256"] == digest((assets / observations["recovery"]["log_ref"]).read_bytes())
    assert manifest["configuration"][0]["path"] == "release config.json"
    assert {entry["filename"] for entry in manifest["artifacts"]} == {"source sample.tar.gz", "wheel sample.whl"}
    print(json.dumps({"release_sha": manifest["commit_sha"], "test_sha": observations["refs"]["test"],
                      "source_sha": manifest["source_sha"], "previous_sha": manifest["previous"]["commit_sha"],
                      "recovery_sha": manifest["recovery"]["recovery_sha"],
                      "elapsed_ms": manifest["recovery"]["elapsed_ms"], "fixture_output": log.decode()}))


@pytest.mark.parametrize("mutation,reason", [
    (lambda data: data["checks"].pop(), "required checks are missing"),
    (lambda data: data["checks"].pop(0), "required checks are missing"),
    (lambda data: data["checks"][0].update(commit_sha="a" * 40), "required checks are missing"),
    (lambda data: data["checks"][0].update(conclusion="failure"), "ambiguous, failing or missing"),
    (lambda data: data["checks"].append(dict(data["checks"][0])), "ambiguous, failing or missing"),
    (lambda data: data["integrations"][1].update(head_sha="a" * 40), "exact candidate"),
    (lambda data: data["integrations"][1].update(base_sha=data["source_sha"]), "Git merge parents"),
    (lambda data: data["refs"].update(test="a" * 40), "permanent refs changed"),
    (lambda data: data["artifacts"][1].update(source_sha="a" * 40), "source/version binding"),
    (lambda data: data["artifacts"].pop(), "one verified wheel and one verified sdist"),
    (lambda data: data["recovery"].update(database_strategy="assume-revert-reverses-schema"), "retained schema"),
    (lambda data: data["recovery"].update(schema_after_recovery_sha256="a" * 64), "retained schema"),
    (lambda data: data["recovery"].update(migration_paths=[]), "recovery rehearsal is incomplete"),
    (lambda data: data.update(version="--output=elsewhere"), "invalid release version"),
    (lambda data: data.update(source_sha="HEAD"), "full immutable digest"),
])
def test_reject_incomplete_or_inconsistent_evidence(exercise, mutation, reason):
    repo, assets, policy, observations, _, _ = exercise
    altered = deepcopy(observations)
    mutation(altered)
    with pytest.raises(release.ReleaseError, match=reason):
        release.build_manifest(repo, assets, policy, altered)


def test_reject_tag_replacement_even_when_target_is_unchanged(exercise):
    repo, assets, policy, observations, git, _ = exercise
    original = observations["tag"]["object_sha"]
    git("tag", "-fa", "v1.1.0", "-m", "Altered object, same target", observations["refs"]["main"])
    try:
        with pytest.raises(release.ReleaseError, match="tag object or target changed"):
            release.build_manifest(repo, assets, policy, observations)
    finally:
        git("update-ref", "refs/tags/v1.1.0", original)


def test_reject_artifact_bytes_and_symlink_substitution(exercise):
    repo, assets, policy, observations, _, _ = exercise
    asset = assets / "wheel sample.whl"
    original = asset.read_bytes()
    asset.write_bytes(b"wrong bytes")
    try:
        with pytest.raises(release.ReleaseError, match="bytes differ"):
            release.build_manifest(repo, assets, policy, observations)
        asset.unlink()
        substitute = assets / "sample outside.whl"
        substitute.write_bytes(original)
        asset.symlink_to(substitute)
        with pytest.raises(OSError):
            release.build_manifest(repo, assets, policy, observations)
    finally:
        asset.unlink(missing_ok=True)
        asset.write_bytes(original)


def test_explicit_first_release_candidate_needs_no_fictitious_tag(exercise):
    repo, assets, policy, observations, git, _ = exercise
    candidate = deepcopy(observations)
    candidate["tag"] = None
    candidate["previous"] = {"commit_sha": observations["previous"]["commit_sha"]}
    original = observations["tag"]
    git("update-ref", "-d", original["ref"], original["object_sha"])
    try:
        with pytest.raises(release.ReleaseError, match="first-release policy"):
            release.build_manifest(repo, assets, policy, candidate, require_tag=False)
        allowed = replace(policy, allow_first_release=True)
        result = release.build_manifest(repo, assets, allowed, candidate, require_tag=False)
        assert result["tag"] is None and result["previous"]["kind"] == "baseline"
        with pytest.raises(release.ReleaseError, match="tag publication status"):
            release.build_manifest(repo, assets, allowed, candidate)
    finally:
        git("update-ref", original["ref"], original["object_sha"])


def test_existing_tag_cannot_be_ignored_in_candidate_mode(exercise):
    repo, assets, policy, observations, _, _ = exercise
    candidate = {**observations, "tag": None}
    with pytest.raises(release.ReleaseError, match="tag publication status"):
        release.build_manifest(repo, assets, policy, candidate, require_tag=False)


def test_matching_hash_and_suffix_do_not_make_text_a_package(exercise):
    repo, assets, policy, observations, _, _ = exercise
    candidate = deepcopy(observations)
    entry = candidate["artifacts"][0]
    path = assets / entry["filename"]
    original = path.read_bytes()
    forged = b"matching digest but not an archive"
    path.write_bytes(forged)
    entry.update(bytes=len(forged), sha256=digest(forged))
    try:
        with pytest.raises(release.ReleaseError, match="archive"):
            release.build_manifest(repo, assets, policy, candidate)
    finally:
        path.write_bytes(original)


def test_public_projection_omits_private_receipt_payloads(exercise):
    repo, assets, policy, observations, _, _ = exercise
    candidate = deepcopy(observations)
    for row in (candidate["integrations"][0], candidate["checks"][0],
                candidate["artifacts"][0], candidate["recovery"]):
        row["private_payload"] = "fictional-private-marker"
    result = release.build_manifest(repo, assets, policy, candidate)
    public = json.dumps(result)
    for value in ("fictional-private-marker", "/fixture-private/", "private fixture evidence", "fixture-ci"):
        assert value not in public
    assert [stage["pr_number"] for stage in result["integrations"]] == [1, 2]


def test_absent_recovery_evidence_does_not_validate(exercise):
    repo, assets, policy, observations, _, _ = exercise
    candidate = deepcopy(observations)
    candidate["recovery"].update(log_ref="absent fixture.json", log_sha256="f" * 64,
                                 database_compatibility_ref="absent companion.json")
    with pytest.raises(release.ReleaseError, match="recovery.*evidence"):
        release.build_manifest(repo, assets, policy, candidate)


def test_source_qa_name_cannot_be_satisfied_by_ci(exercise):
    repo, assets, policy, observations, _, _ = exercise
    candidate = deepcopy(observations)
    candidate["checks"].pop()
    candidate["checks"][0]["output_sha256"] = "f" * 64
    collided = replace(policy, source_qa=policy.required_ci[0])
    with pytest.raises(release.ReleaseError, match="distinct"):
        release.build_manifest(repo, assets, collided, candidate)


@pytest.mark.parametrize("kind_index", [0, 1])
def test_package_metadata_must_match_even_with_the_expected_artifact_digest(exercise, kind_index):
    repo, assets, policy, observations, _, _ = exercise
    candidate = deepcopy(observations)
    entry = candidate["artifacts"][kind_index]
    artifact = assets / entry["filename"]
    original = artifact.read_bytes()
    tampered = package(entry["kind"], policy.distribution, "9.9.9")
    artifact.write_bytes(tampered)
    entry.update(bytes=len(tampered), sha256=digest(tampered))
    try:
        with pytest.raises(release.ReleaseError, match="metadata does not match"):
            release.build_manifest(repo, assets, policy, candidate)
    finally:
        artifact.write_bytes(original)


@pytest.mark.parametrize("bad_fact", [
    {"ci_receipt_ref": "some-other-build"},
    {"artifact_sha256": "c" * 64},
    {"import_verified": False},
    {"outside_checkout": False},
])
def test_isolated_installation_proof_cannot_be_reused(exercise, bad_fact):
    repo, assets, policy, observations, _, _ = exercise
    candidate = deepcopy(observations)
    entry = candidate["artifacts"][0]
    path = assets / entry["install_ref"]
    body = {**json.loads(path.read_bytes()), **bad_fact}
    entry["install_ref"] = "private fixture evidence/unbound install.json"
    entry["install_sha256"] = record(assets, entry["install_ref"], body)
    with pytest.raises(release.ReleaseError, match="installation is not bound"):
        release.build_manifest(repo, assets, policy, candidate)


@pytest.mark.parametrize("field,hash_field,bad_fact,reason", [
    ("log_ref", "log_sha256", {"recovered_tree_oid": "c" * 40}, "recovery log evidence.*restored tree"),
    ("database_compatibility_ref", "database_compatibility_sha256",
     {"data_compatible": False}, "database compatibility evidence.*recovered tree"),
])
def test_observation_bytes_with_valid_digest_need_the_same_recovery_scope(exercise, field, hash_field, bad_fact, reason):
    repo, assets, policy, observations, _, _ = exercise
    candidate = deepcopy(observations)
    entry = candidate["recovery"]
    body = {**json.loads((assets / entry[field]).read_bytes()), **bad_fact}
    entry[field] = "private fixture evidence/unbound recovery.json"
    entry[hash_field] = record(assets, entry[field], body)
    with pytest.raises(release.ReleaseError, match=reason):
        release.build_manifest(repo, assets, policy, candidate)


def test_evidence_ref_link_is_rejected_without_reading_target(exercise):
    repo, assets, policy, observations, _, _ = exercise
    candidate = deepcopy(observations)
    entry = candidate["recovery"]
    link = assets / "private fixture evidence" / "alternate recovery link.json"
    link.symlink_to(assets / entry["log_ref"])
    entry["log_ref"] = str(link.relative_to(assets))
    with pytest.raises(release.ReleaseError, match="recovery log evidence.*unconfined"):
        release.build_manifest(repo, assets, policy, candidate)
