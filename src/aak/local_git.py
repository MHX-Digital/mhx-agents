"""Bounded, read-only Git queries for explicit local source snapshots."""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path, PurePosixPath
from threading import Timer

FULL_SHA = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
GIT_TIMEOUT = 5
TREE_BYTES = 2 * 1024 * 1024
_FILE_MODES = {b"100644", b"100755"}


class SourceError(ValueError):
    pass


def git_bytes(root: Path, *args: str, limit: int) -> bytes:
    env = {
        key: value for key, value in os.environ.items()
        if key not in {"GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE",
                       "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE"}
    }
    env.update(GIT_NO_LAZY_FETCH="1", GIT_OPTIONAL_LOCKS="0", GIT_ALLOW_PROTOCOL="")
    try:
        with subprocess.Popen(
            ["git", "--no-replace-objects", "--literal-pathspecs", "-C", str(root), *args],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env,
        ) as process:
            deadline = Timer(GIT_TIMEOUT, process.kill)
            deadline.start()
            try:
                data = process.stdout.read(limit + 1)
                if len(data) > limit:
                    process.kill()
                    raise SourceError("Git source query exceeded the size limit")
                if process.wait() != 0:
                    raise SourceError("local Git source query failed or timed out")
                return data
            finally:
                deadline.cancel()
    except OSError as exc:
        raise SourceError("local Git source is unavailable") from exc


def require_root(root: Path) -> None:
    observed = Path(os.fsdecode(git_bytes(root, "rev-parse", "--show-toplevel", limit=16384).rstrip(b"\n")))
    if observed.resolve() != root.resolve():
        raise SourceError("expected the root of a local Git checkout")


def require_commit(root: Path, sha: str) -> None:
    if not isinstance(sha, str) or not FULL_SHA.fullmatch(sha):
        raise SourceError("expected a full lowercase commit SHA")
    observed = git_bytes(root, "rev-parse", "--verify", f"{sha}^{{commit}}", limit=128)
    if observed.strip() != sha.encode("ascii"):
        raise SourceError("source SHA must identify the commit itself")


def relative_path(value: object, *, allow_root: bool = False) -> str:
    if not isinstance(value, str) or not value or len(value) > 1024:
        raise SourceError("expected a relative Git path")
    path = PurePosixPath(value)
    if (path.is_absolute() or ".." in path.parts or "\\" in value or ":" in value
            or any(ord(character) < 32 for character in value) or str(path) != value
            or (not allow_root and value == ".")):
        raise SourceError("expected a normalized relative Git path")
    return value


def commit_files(root: Path, sha: str, paths: list[str] | None = None) -> dict[str, str]:
    """Return only regular file entries, without traversing symlinks/submodules."""
    raw = git_bytes(root, "ls-tree", "-r", "-z", "--full-tree", sha, "--", *(paths or []), limit=TREE_BYTES)
    files = {}
    for entry in raw.rstrip(b"\0").split(b"\0") if raw else []:
        metadata, path = entry.split(b"\t", 1)
        mode, kind, sha_bytes = metadata.split(b" ")
        if mode in _FILE_MODES and kind == b"blob":
            files[os.fsdecode(path)] = sha_bytes.decode("ascii")
    return files
