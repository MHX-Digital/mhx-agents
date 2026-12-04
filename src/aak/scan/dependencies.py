"""Bounded reverse impact for selected Python imports and PostgreSQL relations."""
from __future__ import annotations

import ast
from collections import defaultdict, deque
from pathlib import Path, PurePosixPath

from ..local_git import SourceError, commit_files, git_bytes, relative_path, require_commit, require_root
from ..manifest import ManifestError, parse_manifest
from .core import EXCLUDE_DIR_PARTS
from .sql import scan_sql

MANIFEST = ".agent-architecture/project.yaml"
MAX_FILE_BYTES = 256 * 1024
MAX_SOURCE_BYTES = 4 * 1024 * 1024
MAX_FILES = 256
MAX_EDGES = 10000


def _module(path: str, roots: list[str]) -> tuple[str, str]:
    for root in sorted(roots, key=len, reverse=True):
        prefix = "" if root == "." else f"{root}/"
        if path.startswith(prefix):
            names = PurePosixPath(path[len(prefix):]).with_suffix("").parts
            is_package = names[-1] == "__init__"
            module = ".".join(names[:-1] if is_package else names)
            package = module if is_package else module.rpartition(".")[0]
            return module, package
    return "", ""


def _imports(source: str, package: str, modules: dict[str, set[str]]):
    references = set()
    gaps = set()
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError):
        return set(), {"unsupported_python_syntax"}
    dynamic_names = {"__import__"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module in {"importlib", "builtins"}:
            dynamic_names.update(alias.asname or alias.name for alias in node.names
                                 if alias.name in {"import_module", "__import__"})
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            references.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            prefixes = package.split(".") if package else []
            if node.level > len(prefixes):
                gaps.add("unresolved_relative_import")
                continue
            base = ".".join(prefixes[:len(prefixes) - node.level + 1]) if node.level else ""
            base = ".".join(part for part in (base, node.module) if part)
            for alias in node.names:
                child = f"{base}.{alias.name}" if base else alias.name
                references.add(child if child in modules else base)
        elif isinstance(node, ast.Call):
            if ((isinstance(node.func, ast.Name) and node.func.id in dynamic_names)
                    or (isinstance(node.func, ast.Attribute) and node.func.attr == "import_module")):
                gaps.add("dynamic_import")
    return references, gaps


def _affected(changed: set[str], edges: set[tuple[str, str, str]]) -> list[str]:
    reverse = defaultdict(set)
    for source, target, _ in edges:
        reverse[target].add(source)
    seen = set(changed)
    queue = deque(sorted(changed))
    while queue:
        for source in sorted(reverse[queue.popleft()] - seen):
            seen.add(source)
            queue.append(source)
    return sorted(seen - changed)


def report_impact(root: Path, sha: str, changed_paths: list[str]) -> dict:
    require_root(root)
    require_commit(root, sha)
    manifest_files = commit_files(root, sha, [MANIFEST])
    if MANIFEST not in manifest_files:
        raise SourceError("the commit has no regular project manifest")
    try:
        manifest_blob = git_bytes(root, "cat-file", "blob", manifest_files[MANIFEST], limit=MAX_FILE_BYTES)
        manifest = parse_manifest(root, manifest_blob.decode("utf-8"))
    except (ManifestError, UnicodeError) as exc:
        raise SourceError("the committed project manifest is invalid") from exc
    if not manifest.source_roots or len(manifest.source_roots) > 32:
        raise SourceError("select between 1 and 32 project source roots")
    roots = [relative_path(path, allow_root=True) for path in manifest.source_roots]
    paths = commit_files(root, sha, None if "." in roots else roots)
    paths = {
        path: blob for path, blob in paths.items()
        if not (set(PurePosixPath(path).parts) & EXCLUDE_DIR_PARTS)
    }
    if len(paths) > MAX_FILES:
        raise SourceError("selected source exceeds the file limit")
    changed = {relative_path(path) for path in changed_paths}
    if not changed or changed - paths.keys():
        raise SourceError("changed paths must exist within the selected committed source roots")
    modules = defaultdict(set)
    sql_relations = defaultdict(set)
    references = []
    gaps = set()
    for path in paths:
        if path.endswith(".py"):
            module, _ = _module(path, roots)
            if module:
                modules[module].add(path)
    byte_count = 0
    for path, blob in sorted(paths.items()):
        suffix = PurePosixPath(path).suffix
        if suffix not in {".py", ".sql"}:
            gaps.add((path, "unsupported_dependency_source"))
            continue
        try:
            raw = git_bytes(root, "cat-file", "blob", blob, limit=MAX_FILE_BYTES)
            byte_count += len(raw)
            if byte_count > MAX_SOURCE_BYTES:
                raise SourceError("selected source exceeds the total byte limit")
            source = raw.decode("utf-8")
        except UnicodeError:
            gaps.add((path, "unsupported_source_encoding"))
            continue
        if suffix == ".py":
            _, package = _module(path, roots)
            targets, reasons = _imports(source, package, modules)
            references.append((path, "import", targets, modules))
        else:
            definitions, targets, reasons = scan_sql(source)
            for definition in definitions:
                sql_relations[definition].add(path)
            references.append((path, "sql", targets, sql_relations))
        gaps.update((path, reason) for reason in reasons)
    edges = set()
    for path, kind, targets, definitions in references:
        for target in targets:
            matches = definitions.get(target, set())
            if len(matches) == 1:
                match = next(iter(matches))
                if match != path:
                    edges.add((path, match, kind))
                    if len(edges) > MAX_EDGES:
                        raise SourceError("dependency report exceeds the edge limit")
            else:
                gaps.add((path, f"{'ambiguous' if matches else 'unresolved'}_{kind}_target"))
    return {
        "sourceSha": sha, "changed": sorted(changed),
        "edges": [{"from": origin, "to": target, "kind": kind} for origin, target, kind in sorted(edges)],
        "affected": _affected(changed, edges),
        "gaps": [{"path": path, "reason": reason} for path, reason in sorted(gaps)],
    }
