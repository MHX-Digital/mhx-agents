"""Exercise the public entry points against fictional, committed inputs."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from aak import local_git
from aak.duplication import read_json
from aak.portfolio import publish_portfolio


def git(root, *args):
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Fixture",
        "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
        "GIT_COMMITTER_NAME": "Fixture",
        "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
        "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z",
        "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z",
    }
    return subprocess.check_output(["git", "-C", str(root), *args], env=env, text=True).strip()


def put(root, name, value):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value if isinstance(value, str) else json.dumps(value), encoding="utf-8")
    return path


def commit(root):
    git(root, "add", ".")
    git(root, "commit", "-qm", "Fixture source")
    return git(root, "rev-parse", "HEAD")


def aak(*args):
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
    return subprocess.run([sys.executable, "-m", "aak", *map(str, args)], env=env, text=True,
                          capture_output=True, timeout=10)


def test_impact_from_committed_sql_and_imports(tmp_path):
    git(tmp_path, "init", "-q")
    put(tmp_path, ".agent-architecture/project.yaml", {
        "schemaVersion": "1.0", "repoId": "example/catalog", "tier": 1,
        "defaultBranch": "main", "kitVersion": "1.1.0", "sourceRoots": ["src", "db"],
    })
    put(tmp_path, "src/catalog.py", "def lookup(): pass\n")
    put(tmp_path, "src/display.py", "from catalog import lookup\nnote = 'import ghost'\n")
    put(tmp_path, "src/screen.py", "import display\n")
    put(tmp_path, "src/runtime.py", "import importlib\nimportlib.import_module('computed')\n")
    put(tmp_path, "db/001.sql", "CREATE TABLE app.catalog (id integer);")
    put(tmp_path, "db/002.sql", """
        /* /* nested */ CREATE TABLE app.ghost (id integer); */
        CREATE TABLE app.item (id integer REFERENCES app.catalog(id),
                              note text DEFAULT 'REFERENCES app.ghost');
        DO $$ BEGIN EXECUTE 'CREATE TABLE app.dynamic (id integer)'; END $$;
    """)
    put(tmp_path, "db/003.sql", "CREATE VIEW app.list AS SELECT id FROM app.item;")
    put(tmp_path, "outside/shared.py", "import catalog\n")
    (tmp_path / "src" / "linked.py").symlink_to("../outside/shared.py")
    sha = commit(tmp_path)
    put(tmp_path, "src/screen.py", "")  # Uncommitted content differs from the input.
    args = ("scan", "impact", "--repo-root", tmp_path, "--commit", sha,
            "--changed", "src/catalog.py", "--changed", "db/001.sql")
    run = aak(*args)
    assert run.returncode == 0, run.stderr
    result = json.loads(run.stdout)
    assert result["sourceSha"] == sha
    assert result["affected"] == ["db/002.sql", "db/003.sql", "src/display.py", "src/screen.py"]
    assert {(edge["from"], edge["to"], edge["kind"]) for edge in result["edges"]} == {
        ("db/002.sql", "db/001.sql", "sql"), ("db/003.sql", "db/002.sql", "sql"),
        ("src/display.py", "src/catalog.py", "import"), ("src/screen.py", "src/display.py", "import"),
    }
    assert any(gap["reason"] == "dynamic_import" for gap in result["gaps"])
    assert any(gap["reason"] == "unsupported_sql_statement" for gap in result["gaps"])
    assert "app.ghost" not in run.stdout and "outside/" not in run.stdout
    assert "linked.py" not in run.stdout
    assert aak(*args).stdout == run.stdout
    assert aak("scan", "impact", "--repo-root", tmp_path, "--commit", sha,
               "--changed", "outside/shared.py").returncode != 0
    assert aak("scan", "impact", "--repo-root", tmp_path, "--commit", "HEAD",
               "--changed", "db/001.sql").returncode != 0


def test_feedback_preserves_labels_and_rejects_regression(tmp_path):
    target = {"path": "src/catalog.py", "symbol": "lookup"}
    baseline = [{"businessTerms": ["catalog lookup"], "canonicalTarget": target}]
    candidate = {
        "schemaVersion": "1.0", "minimumComponentMatches": 2,
        "incidents": [{**baseline[0], "acceptedAliases": ["diagram index"]}],
    }
    old = put(tmp_path, "old.json", baseline)
    new = put(tmp_path, "new.json", candidate)
    architecture = put(tmp_path, "map.json", {"components": [
        {"path": "src/catalog.py", "exports": ["diagram index"]},
        {"path": "src/spare.py", "exports": ["diagram"]},
    ]})
    holdout = put(tmp_path, "holdout.json", [
        {"id": "changed", "description": "reuse diagram index", "canonicalTarget": target,
         "candidatePaths": ["src/catalog.py"]},
        {"id": "preserved", "description": "render scenery", "canonicalTarget": None,
         "candidatePaths": []},
    ])
    args = ("feedback", "evaluate", "--baseline", old, "--candidate", new,
            "--map", architecture, "--held-out", holdout)
    checked = aak(*args)
    assert checked.returncode == 0, checked.stderr
    receipt = json.loads(checked.stdout)
    assert receipt["improved"] == ["changed"] and receipt["regressions"] == []
    assert receipt["before"]["passed"] == 1 and receipt["after"]["passed"] == 2
    assert json.loads(old.read_text()) == baseline
    put(tmp_path, "new.json", {
        **candidate, "incidents": [{**candidate["incidents"][0], "acceptedAliases": ["scenery"]}],
    })
    regressed = aak(*args)
    assert regressed.returncode == 1
    assert json.loads(regressed.stdout)["regressions"] == ["preserved"]


def test_curated_portfolio_uses_commit_and_removes_stale_or_unlisted_rows(tmp_path):
    root = tmp_path / "repos"
    project = root / "catalog"
    project.mkdir(parents=True)
    git(project, "init", "-q")
    put(project, "pyproject.toml", "[project]\nname = 'demo'\n")
    put(project, "tests/test_catalog.py", "def test_example(): pass\n")
    sha = commit(project)
    put(project, "Cargo.toml", "[package]\nname = 'second'\n")  # Uncommitted.
    unrelated = root / "unrelated"
    unrelated.mkdir()
    put(unrelated, "private_marker.txt", "This sibling must never be inspected.")
    selection = {"id": "example/catalog", "path": "catalog", "owner": "maintainer",
                 "sourceSha": sha, "expiresAt": "2026-02-01T00:00:00Z"}
    allowlist = put(tmp_path, "allow.json", {"schemaVersion": "1.0", "projects": [selection]})
    index = tmp_path / "index.json"

    def publish(at):
        return aak("portfolio", "publish", "--root", root, "--allowlist", allowlist,
                   "--output", index, "--as-of", at)

    result = publish("2026-01-15T00:00:00Z")
    assert result.returncode == 0, result.stderr
    entries = json.loads(index.read_text())["entries"]
    assert len(entries) == 1 and entries[0]["sourceSha"] == sha
    assert entries[0]["language"] == "Python" and entries[0]["owner"] == "maintainer"
    assert "unrelated" not in index.read_text() and str(tmp_path) not in index.read_text()
    snapshot = index.read_bytes()
    put(tmp_path, "allow.json", {"schemaVersion": "1.0", "projects": [{**selection, "path": "../escape"}]})
    assert publish("2026-01-15T00:00:00Z").returncode != 0
    assert index.read_bytes() == snapshot
    put(tmp_path, "allow.json", {"schemaVersion": "1.0", "projects": [selection]})
    stale = publish("2026-02-01T00:00:00Z")
    assert stale.returncode == 0, stale.stderr
    assert json.loads(stale.stdout)["status"] == {"example/catalog": "stale"}
    assert json.loads(stale.stdout)["removed"] == ["example/catalog"]
    assert json.loads(index.read_text())["entries"] == []
    assert publish("2026-01-15T00:00:00Z").returncode == 0
    put(tmp_path, "allow.json", {"schemaVersion": "1.0", "projects": []})
    removed = publish("2026-01-15T00:00:00Z")
    assert json.loads(removed.stdout)["removed"] == ["example/catalog"]
    assert json.loads(index.read_text())["entries"] == []


def test_json_reports_reject_nonregular_inputs(tmp_path):
    regular = put(tmp_path, "fixture.json", {"example": True})
    link = tmp_path / "linked.json"
    link.symlink_to(regular)
    with pytest.raises(ValueError, match="regular file"):
        read_json(link)
    if hasattr(os, "mkfifo"):
        fifo = tmp_path / "unconnected.json"
        os.mkfifo(fifo, mode=0o600)
        result = aak("feedback", "evaluate", "--baseline", fifo, "--candidate", regular,
                     "--map", regular, "--held-out", regular)
        assert result.returncode == 1 and "regular file" in result.stderr


def test_portfolio_excludes_git_helpers_and_rejects_repo_output_before_read(tmp_path, monkeypatch):
    root = tmp_path / "repos"
    project = root / "catalog"
    project.mkdir(parents=True)
    git(project, "init", "-q")
    put(project, "pyproject.toml", "[project]\nname = 'demo'\n")
    sha = commit(project)
    allowlist = put(tmp_path, "allow.json", {"schemaVersion": "1.0", "projects": [{
        "id": "example/catalog", "path": "catalog", "owner": "maintainer",
        "sourceSha": sha, "expiresAt": "2026-02-01T00:00:00Z",
    }]})
    existing = put(project, "reserved.json", {"untouched": True})
    with pytest.raises(ValueError, match="outside the repository inventory root"):
        publish_portfolio(root, allowlist, existing, as_of="2026-01-15T00:00:00Z")
    assert json.loads(existing.read_text()) == {"untouched": True}
    git_bytes = local_git.git_bytes

    def verify_metadata_query(path, *args, limit):
        if args[0] == "show":
            assert {"--no-patch", "--no-show-signature", "--no-notes"} <= set(args)
        return git_bytes(path, *args, limit=limit)

    monkeypatch.setattr(local_git, "git_bytes", verify_metadata_query)
    assert publish_portfolio(root, allowlist, tmp_path / "report.json", as_of="2026-01-15T00:00:00Z")["published"] == 1
