"""Portfolio inventory with deterministic tier scoring for a selected directory.

The caller explicitly selects the directory; no host or organization inventory
is assumed by the package.
"""
from __future__ import annotations

import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

LANGUAGE_MARKERS = [
    ("Cargo.toml", "Rust"),
    ("pubspec.yaml", "Dart/Flutter"),
    ("Anchor.toml", "Rust/Anchor"),
    ("requirements.txt", "Python"),
    ("pyproject.toml", "Python"),
    ("package.json", "TypeScript/JavaScript"),
    ("go.mod", "Go"),
]

DOC_DIR_NAMES = ("adr", "adrs")
TEST_DIR_NAMES = ("tests", "test", "__tests__")
SCORE_WEIGHT = 20
RECENT_COMMIT_DAYS = 30


def _detect_language(path: Path) -> str:
    for marker, label in LANGUAGE_MARKERS:
        if (path / marker).is_file():
            return label
    return "unknown"


def _has_aak_manifest(path: Path) -> bool:
    return (path / ".agent-architecture" / "project.yaml").is_file()


def _has_structured_docs(path: Path) -> bool:
    docs = path / "docs"
    if any((docs / name).is_dir() for name in DOC_DIR_NAMES):
        return True
    candidates = [
        docs / "ARCHITECTURE_MAP.md",
        path / "ARCHITECTURE.md",
        path / "ARCHITECTURE_OVERVIEW.md",
    ]
    return any(c.is_file() for c in candidates)


def _has_tests(path: Path) -> bool:
    if any((path / name).is_dir() for name in TEST_DIR_NAMES):
        return True
    # Python convention: test_*.py scattered next to source, no tests/ dir.
    return any(path.glob("test_*.py")) or any(path.glob("*/test_*.py"))


def _has_ci(path: Path) -> bool:
    ci_dir = path / ".github" / "workflows"
    if not ci_dir.is_dir():
        return False
    return any(ci_dir.glob("*.yml")) or any(ci_dir.glob("*.yaml"))


def _git_last_commit_at(path: Path) -> datetime | None:
    if not (path / ".git").exists():
        return None
    try:
        result = subprocess.run(
            ["git", "-C", str(path), "log", "-1", "--format=%cI"],
            capture_output=True, text=True, timeout=10,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    if result.returncode != 0 or not result.stdout.strip():
        return None
    try:
        return datetime.fromisoformat(result.stdout.strip().replace("Z", "+00:00"))
    except ValueError:
        return None


def _has_recent_commit(path: Path, days: int = RECENT_COMMIT_DAYS) -> bool:
    last = _git_last_commit_at(path)
    if last is None:
        return False
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - last) <= timedelta(days=days)


@dataclass
class ProjectScore:
    name: str
    path: str
    language: str
    score: int
    signals: dict[str, bool] = field(default_factory=dict)


def score_project(path: Path) -> ProjectScore:
    signals = {
        "aakManifest": _has_aak_manifest(path),
        "structuredDocs": _has_structured_docs(path),
        "tests": _has_tests(path),
        "ci": _has_ci(path),
        "recentCommit": _has_recent_commit(path),
    }
    score = sum(SCORE_WEIGHT for present in signals.values() if present)
    return ProjectScore(
        name=path.name,
        path=str(path),
        language=_detect_language(path),
        score=score,
        signals=signals,
    )


def scan_portfolio(root: Path) -> list[ProjectScore]:
    if not root.is_dir():
        return []
    return [
        score_project(entry)
        for entry in sorted(root.iterdir())
        if entry.is_dir() and not entry.name.startswith(".")
    ]


def _commit_signals(files: dict[str, str], committed: datetime, checked: datetime) -> tuple[str, dict[str, bool]]:
    language = next((label for marker, label in LANGUAGE_MARKERS if marker in files), "unknown")
    signals = {
        "aakManifest": ".agent-architecture/project.yaml" in files,
        "structuredDocs": (
            any(path.startswith(tuple(f"docs/{name}/" for name in DOC_DIR_NAMES)) for path in files)
            or any(path in files for path in (
                "docs/ARCHITECTURE_MAP.md", "ARCHITECTURE.md", "ARCHITECTURE_OVERVIEW.md",
            ))
        ),
        "tests": any(
            path.split("/")[0] in TEST_DIR_NAMES
            or (path.count("/") <= 1 and path.rsplit("/", 1)[-1].startswith("test_") and path.endswith(".py"))
            for path in files
        ),
        "ci": any(
            path.startswith(".github/workflows/") and path.count("/") == 2 and path.endswith((".yaml", ".yml"))
            for path in files
        ),
        "recentCommit": timedelta(0) <= checked - committed <= timedelta(days=RECENT_COMMIT_DAYS),
    }
    return language, signals


def _timestamp(value: object) -> datetime:
    if not isinstance(value, str):
        raise ValueError("expected a timestamp with timezone")
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None:
        raise ValueError("expected a timestamp with timezone")
    return result.astimezone(timezone.utc)


def publish_portfolio(root: Path, allowlist: Path, output: Path, *, as_of: str | None = None) -> dict:
    """Replace a curated export with entries from explicitly selected Git commits.

    The caller serializes publishing to an output. No siblings are enumerated,
    and no repository files, hooks, or remotes are changed.
    """
    import hashlib
    import re

    from .duplication import read_json
    from .index_lifecycle import _atomic_json
    from .local_git import FULL_SHA, SourceError, commit_files, git_bytes, relative_path, require_commit, require_root

    config, config_digest = read_json(allowlist)
    if not isinstance(config, dict) or config.get("schemaVersion") != "1.0":
        raise ValueError("expected a versioned portfolio allowlist")
    projects = config.get("projects")
    if not isinstance(projects, list) or len(projects) > 32:
        raise ValueError("expected at most 32 allowlisted projects")
    checked = _timestamp(as_of) if as_of is not None else datetime.now(timezone.utc)
    root = root.resolve(strict=True)
    if not root.is_dir():
        raise ValueError("required portfolio root is not a directory")
    if output.is_symlink() or output.resolve() == allowlist.resolve():
        raise ValueError("output must be a separate, regular export")
    if output.resolve().is_relative_to(root):
        raise ValueError("portfolio output must be outside the repository inventory root")
    previous_ids = set()
    if output.exists():
        previous, _ = read_json(output)
        if (
            not isinstance(previous, dict) or previous.get("kind") != "curated-portfolio"
            or previous.get("schemaVersion") != "1.0" or not isinstance(previous.get("entries"), list)
        ):
            raise ValueError("refusing to replace an unrecognized portfolio output")
        for row in previous["entries"]:
            if not isinstance(row, dict) or not isinstance(row.get("id"), str):
                raise ValueError("previous portfolio output contains invalid entries")
            previous_ids.add(row["id"])
    slug = re.compile(r"[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)?")
    selected = {}
    paths = set()
    for entry in projects:
        if not isinstance(entry, dict) or set(entry) != {"id", "path", "owner", "sourceSha", "expiresAt"}:
            raise ValueError("invalid portfolio allowlist entry")
        project_id = entry["id"]
        owner = entry["owner"]
        sha = entry["sourceSha"]
        if any(not isinstance(value, str) or len(value) > 100 or not slug.fullmatch(value)
               for value in (project_id, owner)):
            raise ValueError("invalid project ID or owner")
        if not isinstance(sha, str) or not FULL_SHA.fullmatch(sha):
            raise ValueError("expected a full project source SHA")
        name = relative_path(entry["path"])
        if "/" in name:
            raise ValueError("portfolio paths must name direct child checkouts")
        path = root / name
        if path.is_symlink() or path.resolve().parent != root:
            raise ValueError("portfolio selection escapes its root")
        if project_id in selected or path in paths:
            raise ValueError("duplicate project ID or repository path")
        paths.add(path)
        selected[project_id] = (path, owner, sha, _timestamp(entry["expiresAt"]))
    status = {}
    entries = []
    for project_id, (path, owner, sha, expires) in sorted(selected.items()):
        if checked >= expires:
            status[project_id] = "stale"
            continue
        if not path.is_dir():
            status[project_id] = "missing"
            continue
        try:
            require_root(path)
            require_commit(path, sha)
            head = git_bytes(path, "rev-parse", "--verify", "HEAD", limit=128).decode("ascii").strip()
            if head != sha:
                status[project_id] = "stale"
                continue
            files = commit_files(path, sha)
            committed = _timestamp(git_bytes(
                path, "show", "--no-patch", "--no-show-signature", "--no-notes", "--format=%cI", sha, "--", limit=256,
            ).decode("ascii").strip())
        except SourceError:
            status[project_id] = "unavailable"
            continue
        language, signals = _commit_signals(files, committed, checked)
        status[project_id] = "fresh"
        entries.append({
            "id": project_id, "owner": owner, "sourceSha": sha, "expiresAt": expires.isoformat(),
            "language": language, "score": sum(SCORE_WEIGHT for present in signals.values() if present),
            "signals": signals,
        })
    export = {
        "kind": "curated-portfolio", "schemaVersion": "1.0", "checkedAt": checked.isoformat(),
        "allowlistSha256": config_digest, "entries": entries,
    }
    _atomic_json(output, export)
    return {
        "status": status, "removed": sorted(previous_ids - {entry["id"] for entry in entries}),
        "published": len(entries), "outputSha256": hashlib.sha256(output.read_bytes()).hexdigest(),
    }
