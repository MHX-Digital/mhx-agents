"""Read-only release manifests from trusted checks, Git objects and artifact bytes."""
from __future__ import annotations

import argparse
import contextlib
import gzip
import hashlib
import json
import os
import re
import stat
import subprocess
import tarfile
import zipfile
from dataclasses import dataclass
from email.parser import BytesParser
from pathlib import Path


_OID = re.compile(r"[a-f0-9]{40}|[a-f0-9]{64}")
_HASH = re.compile(r"[a-f0-9]{64}")
_VERSION = re.compile(r"[0-9][0-9A-Za-z.+!_-]{0,79}")
_KINDS = {"wheel": ".whl", "sdist": ".tar.gz"}
_META_LIMIT = 64 * 1024
_FILES_LIMIT = 10_000
_ARCHIVE_LIMIT = 64 * 1024 * 1024
_TAR_EXPANDED_LIMIT = 128 * 1024 * 1024
_EVIDENCE_LIMIT = 1024 * 1024


class ReleaseError(ValueError):
    """Release evidence is incomplete, contradictory or stale."""


@dataclass(frozen=True)
class ReleasePolicy:
    repository: str
    origin: str
    distribution: str
    required_ci: tuple[str, ...]
    source_qa: str
    configuration: tuple[str, ...] = ()
    migration_roots: tuple[str, ...] = ("migrations",)
    allow_first_release: bool = False


def _hex(value, pattern=_OID) -> str:
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise ReleaseError("a full immutable digest is required")
    return value


def _path(value: str) -> str:
    if (not isinstance(value, str) or any(ch in value for ch in "\\:")
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in value)
            or any(part.casefold() in {"", ".", "..", ".git"} for part in value.split("/"))):
        raise ReleaseError("a confined relative path is required")
    return value


def _git(repo: Path, *args: str, codes: tuple[int, ...] = (0,)) -> subprocess.CompletedProcess:
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_NO_REPLACE_OBJECTS="1", GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1",
               GIT_ALLOW_PROTOCOL="", LC_ALL="C")
    result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, timeout=20, env=env)
    if result.returncode not in codes:
        raise ReleaseError(f"Git {args[0]} could not verify the requested objects")
    return result


def _commit(repo: Path, value: str) -> str:
    sha = _hex(value)
    actual = _git(repo, "rev-parse", "--verify", "--end-of-options", sha + "^{commit}").stdout.decode().strip()
    if actual != sha:
        raise ReleaseError("recorded revision is not a commit")
    return sha


def _tag(repo: Path, version: str, expected: dict | None, *, commit: str, required: bool) -> dict | None:
    if not isinstance(version, str) or not _VERSION.fullmatch(version):
        raise ReleaseError("invalid release version")
    ref = "refs/tags/v" + version
    _git(repo, "check-ref-format", ref)
    exists = _git(repo, "show-ref", "--verify", "--quiet", "--", ref, codes=(0, 1)).returncode == 0
    if expected is None:
        if required or exists:
            raise ReleaseError("tag publication status is missing or conflicts with the local ref")
        return None
    if not exists or expected.get("ref") != ref:
        raise ReleaseError("the recorded tag ref is missing")
    object_sha = _hex(expected.get("object_sha"))
    actual = _git(repo, "show-ref", "--verify", "--hash", "--", ref).stdout.decode().strip()
    peeled = _git(repo, "rev-parse", "--verify", "--end-of-options", ref + "^{commit}").stdout.decode().strip()
    if actual != object_sha or peeled != commit or expected.get("commit_sha") != commit:
        raise ReleaseError("tag object or target changed since the publication observation")
    return {"ref": ref, "object_sha": object_sha, "commit_sha": commit}


def _previous(repo: Path, previous: dict, delivered: str, policy: ReleasePolicy) -> dict:
    sha = _commit(repo, previous["commit_sha"])
    if sha == delivered or _git(repo, "merge-base", "--is-ancestor", sha, delivered, codes=(0, 1)).returncode:
        raise ReleaseError("recovery source must be a distinct ancestor of the delivery")
    version = previous.get("version")
    if version is None:
        if not policy.allow_first_release or previous.get("tag") is not None:
            raise ReleaseError("an untagged baseline requires explicit first-release policy")
        return {"kind": "baseline", "commit_sha": sha}
    tag = _tag(repo, version, previous.get("tag"), commit=sha, required=True)
    return {"kind": "release", "version": version, "commit_sha": sha, "tag": tag}


def _integrated(repo: Path, observations: dict, repository: str) -> tuple[str, ...]:
    if observations["repository"] != repository:
        raise ReleaseError("observed repository does not match release policy")
    source = _commit(repo, observations["source_sha"])
    head, merged = source, []
    stages = observations["integrations"]
    if [stage["base_ref"] for stage in stages] != ["test", "main"]:
        raise ReleaseError("test and main merge observations are required in order")
    for entry in stages:
        if (entry.get("status") != "merged" or entry.get("repo") != repository
                or entry.get("head_sha") != head or not entry.get("pr_ref")):
            raise ReleaseError("merge observation does not connect the exact candidate to its stage")
        base = _commit(repo, entry["base_sha"])
        merge = _commit(repo, entry["merge_sha"])
        parents = _git(repo, "rev-list", "--parents", "-n", "1", merge, "--").stdout.decode().split()
        if parents != [merge, base, head]:
            raise ReleaseError("Git merge parents do not corroborate the integration receipt")
        merged.append(merge)
        head = merge
    if observations["refs"].get("main") != merged[1] or observations["refs"].get("test") != merged[0]:
        raise ReleaseError("the observed permanent refs changed after integration")
    return source, *merged


def _public_integration(entry: dict) -> dict:
    public = {key: entry[key] for key in ("base_ref", "base_sha", "head_sha", "merge_sha", "repo", "status")}
    # Numeric PR references are portable and cannot encode a private path.
    ref = entry["pr_ref"]
    if isinstance(ref, str) and (match := re.fullmatch(r"(?:pr:)?([1-9][0-9]{0,11})", ref)):
        public["pr_number"] = int(match[1])
    return public


def _checks(observations: dict, heads: tuple[str, ...], policy: ReleasePolicy) -> list[dict]:
    if not policy.required_ci or len(set(policy.required_ci)) != len(policy.required_ci) or not policy.source_qa:
        raise ReleaseError("policy needs named source QA and required CI checks")
    if policy.source_qa in policy.required_ci:
        raise ReleaseError("source QA needs a distinct name from required CI")
    ci = {(head, name, "ci") for head in heads for name in policy.required_ci}
    source_qa = (heads[0], policy.source_qa, "source-qa")
    required = ci | {source_qa}
    checks = {}
    for entry in observations["checks"]:
        key = entry["commit_sha"], entry["name"], entry.get("kind")
        if key not in required:
            continue
        if (key in checks or entry.get("conclusion") != "success"
                or not isinstance(entry.get("receipt_ref"), str) or not entry["receipt_ref"]):
            raise ReleaseError("required check has an ambiguous, failing or missing result")
        if key == source_qa:
            _hex(entry.get("output_sha256"), _HASH)
        checks[key] = entry
    if checks.keys() != required:
        raise ReleaseError("required checks are missing at one or more exact revisions")
    return [checks[key] for key in sorted(checks)]


def _public_check(entry: dict) -> dict:
    public = {key: entry[key] for key in ("commit_sha", "name", "kind", "conclusion")}
    if entry["kind"] == "source-qa":
        public["output_sha256"] = entry["output_sha256"]
    return public


@contextlib.contextmanager
def _open_confined(root: Path, relative: str, limit: int):
    root = root.absolute()
    if root.resolve() != root:
        raise ReleaseError("release evidence directory must be canonical and symlink-free")
    flags = os.O_DIRECTORY | os.O_NOFOLLOW
    directory = os.open(root, flags)
    try:
        *components, filename = _path(relative).split("/")
        for component in components:
            child = os.open(component, flags, dir_fd=directory)
            os.close(directory)
            directory = child
        fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb") as stream:
            start = os.fstat(fd)
            if not stat.S_ISREG(start.st_mode) or not 0 < start.st_size <= limit:
                raise ReleaseError("release evidence requires a nonempty regular file within its size limit")
            yield stream
            end = os.fstat(fd)
            if (start.st_size, start.st_ctime_ns, start.st_mtime_ns) != (end.st_size, end.st_ctime_ns, end.st_mtime_ns):
                raise ReleaseError("release evidence changed while reading")
    finally:
        os.close(directory)


class _BoundedReader:
    def __init__(self, stream, limit: int):
        self.stream, self.remaining = stream, limit

    def read(self, size: int = -1) -> bytes:
        size = self.remaining + 1 if size < 0 else min(size, self.remaining + 1)
        block = self.stream.read(size)
        self.remaining -= len(block)
        if self.remaining < 0:
            raise ReleaseError("package archive exceeds expansion limit")
        return block


def _metadata_member(path: str, kind: str) -> bool:
    parts = path.split("/")
    return (len(parts) == 2 and
            (parts[0].endswith(".dist-info") and parts[1] == "METADATA"
             if kind == "wheel" else parts[1] == "PKG-INFO"))


def _package_metadata(stream, kind: str) -> bytes:
    try:
        if kind == "wheel":
            with zipfile.ZipFile(stream) as archive:
                members = archive.infolist()
                metadata = [member for member in members if _metadata_member(member.filename, kind)]
                if (len(members) > _FILES_LIMIT or len(metadata) != 1 or metadata[0].file_size > _META_LIMIT
                        or stat.S_IFMT(metadata[0].external_attr >> 16) not in {0, stat.S_IFREG}):
                    raise ReleaseError("wheel archive must have one bounded regular METADATA entry")
                _path(metadata[0].filename)
                with archive.open(metadata[0]) as reader:
                    return reader.read(_META_LIMIT + 1)
        found = None
        with gzip.GzipFile(fileobj=stream) as decompressed:
            reader = _BoundedReader(decompressed, _TAR_EXPANDED_LIMIT)
            with tarfile.open(fileobj=reader, mode="r|") as archive:
                for count, member in enumerate(archive, 1):
                    if count > _FILES_LIMIT:
                        raise ReleaseError("sdist archive exceeds entry limit")
                    if _metadata_member(member.name, kind):
                        if found is not None or not member.isfile() or member.size > _META_LIMIT:
                            raise ReleaseError("sdist archive must have one bounded regular PKG-INFO entry")
                        _path(member.name)
                        with archive.extractfile(member) as metadata:
                            found = metadata.read(_META_LIMIT + 1)
        if found is None:
            raise ReleaseError("sdist archive is missing top-level PKG-INFO")
        return found
    except (OSError, EOFError, tarfile.TarError, zipfile.BadZipFile, NotImplementedError, RuntimeError) as exc:
        raise ReleaseError("package archive cannot be inspected") from exc


def _name(value: str) -> str:
    return re.sub(r"[-_.]+", "-", value).lower()


def _verify_package(root: Path, name: str, entry: dict, distribution: str, version: str) -> None:
    expected = _hex(entry.get("sha256"), _HASH)
    with _open_confined(root, name, _ARCHIVE_LIMIT) as stream:
        digest, size = hashlib.sha256(), 0
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            size += len(block)
            if size > _ARCHIVE_LIMIT:
                raise ReleaseError("package archive exceeds size limit")
            digest.update(block)
        if digest.hexdigest() != expected or size != entry["bytes"]:
            raise ReleaseError("artifact bytes differ from the observed build")
        stream.seek(0)
        metadata = _package_metadata(stream, entry["kind"])
        if len(metadata) > _META_LIMIT:
            raise ReleaseError("package archive metadata exceeds size limit")
        fields = BytesParser().parsebytes(metadata, headersonly=True)
        names = fields.get_all("Name", [])
        if (fields.defects or len(names) != 1 or not isinstance(names[0], str)
                or _name(names[0]) != _name(distribution)
                or fields.get_all("Version", []) != [version]):
            raise ReleaseError("package archive metadata does not match the release distribution or version")


def _evidence(root: Path, ref: str, expected: str, label: str) -> dict:
    try:
        _hex(expected, _HASH)
        with _open_confined(root, ref, _EVIDENCE_LIMIT) as stream:
            payload = stream.read(_EVIDENCE_LIMIT + 1)
            if len(payload) > _EVIDENCE_LIMIT or hashlib.sha256(payload).hexdigest() != expected:
                raise ReleaseError("digest mismatch")
            return _json_object(payload)
    except (OSError, ValueError, RecursionError) as exc:
        raise ReleaseError(f"{label} evidence is missing, unconfined or inconsistent") from exc


def _artifacts(root: Path, evidence_dir: Path, entries: list[dict], delivered: str,
               policy: ReleasePolicy, version: str, successful_ci_refs: set[str]) -> list[dict]:
    kinds, filenames, verified = set(), set(), []
    for entry in entries:
        name, kind = _path(entry["filename"]), entry["kind"]
        if ("/" in name or name.casefold() in filenames or kind in kinds or kind not in _KINDS
                or not name.endswith(_KINDS[kind]) or entry.get("source_sha") != delivered
                or entry.get("distribution") != policy.distribution or entry.get("version") != version
                or not entry.get("build_ref") or type(entry.get("bytes")) is not int):
            raise ReleaseError("artifact lacks unique identity or exact source/version binding")
        filenames.add(name.casefold())
        kinds.add(kind)
        _verify_package(root, name, entry, policy.distribution, version)
        installation = _evidence(evidence_dir, entry.get("install_ref"), entry.get("install_sha256"),
                                 "isolated package installation")
        expected_identity = {"kind": "package-install", "artifact_kind": kind, "artifact_sha256": entry["sha256"],
                             "source_sha": delivered, "distribution": policy.distribution, "version": version,
                             "conclusion": "success"}
        if (any(installation.get(key) != value for key, value in expected_identity.items())
                or any(installation.get(key) is not True for key in ("isolated", "import_verified", "outside_checkout"))
                or installation.get("ci_receipt_ref") not in successful_ci_refs):
            raise ReleaseError("isolated package installation is not bound to the exact archive and delivered CI")
        verified.append({key: entry[key] for key in ("kind", "filename", "bytes", "sha256", "source_sha",
                                                     "distribution", "version", "install_sha256")})
    if kinds != _KINDS.keys():
        raise ReleaseError("one verified wheel and one verified sdist are required")
    return sorted(verified, key=lambda item: item["kind"])


def _configuration(repo: Path, delivered: str, paths: tuple[str, ...]) -> list[dict]:
    records = []
    for path in sorted({_path(name) for name in paths}):
        tree = _git(repo, "ls-tree", "-z", "--full-tree", delivered, "--", ":(literal)" + path).stdout.split(b"\0")
        if len(tree) != 2 or not tree[0]:
            raise ReleaseError("required release configuration is missing")
        meta, actual = tree[0].split(b"\t", 1)
        mode, kind, oid = meta.decode().split()
        if mode not in {"100644", "100755"} or kind != "blob" or os.fsdecode(actual) != path:
            raise ReleaseError("release configuration must be an exact regular Git object")
        records.append({"path": path, "blob_oid": _hex(oid)})
    return records


def _recovery(repo: Path, evidence_dir: Path, previous: str, delivered: str,
              observations: dict, policy: ReleasePolicy) -> dict:
    roots = tuple(_path(root) + "/" for root in policy.migration_roots)
    paths = _git(repo, "diff", "--name-only", "-z", "--no-renames", "--no-ext-diff", previous, delivered, "--").stdout
    migrations = sorted(path for raw in paths.split(b"\0") if raw
                        and (path := os.fsdecode(raw)).startswith(roots))
    receipt = observations["recovery"]
    if (receipt.get("release_sha") != delivered or receipt.get("previous_sha") != previous
            or receipt.get("migration_paths") != migrations or receipt.get("result") != "passed"
            or not receipt.get("log_ref") or receipt.get("configuration_restored") is not True
            or receipt.get("code_verified") is not True
            or type(receipt.get("elapsed_ms")) is not int or receipt["elapsed_ms"] < 0):
        raise ReleaseError("recovery rehearsal is incomplete or stale")
    revision = _commit(repo, receipt["recovery_sha"])
    tree = _git(repo, "rev-parse", "--verify", "--end-of-options", revision + "^{tree}").stdout.decode().strip()
    previous_tree = _git(repo, "rev-parse", "--verify", "--end-of-options", previous + "^{tree}").stdout.decode().strip()
    if tree != previous_tree:
        raise ReleaseError("rehearsed recovery tree differs from previous code/configuration")
    if _git(repo, "merge-base", "--is-ancestor", delivered, revision, codes=(0, 1)).returncode:
        raise ReleaseError("recovery rehearsal does not continue from the delivered revision")
    common = {"release_sha": delivered, "previous_sha": previous, "recovery_sha": revision,
              "recovered_tree_oid": tree, "migration_paths": migrations}
    measured = {"result": "passed", "configuration_restored": True, "code_verified": True,
                "elapsed_ms": receipt["elapsed_ms"]}
    log = _evidence(evidence_dir, receipt.get("log_ref"), receipt.get("log_sha256"), "recovery log")
    if (log.get("kind") != "release-recovery" or
            any(log.get(key) != value for key, value in {**common, **measured}.items())
            or log.get("configuration_restored") is not True or log.get("code_verified") is not True):
        raise ReleaseError("recovery log evidence does not bind the restored tree and smoke result")
    public = {**common, **measured, "log_sha256": receipt["log_sha256"]}
    if migrations:
        if (receipt.get("database_strategy") != "keep-schema-after-compatibility-check"
                or not receipt.get("database_compatibility_ref")
                or receipt.get("schema_before_recovery_sha256") != receipt.get("schema_after_recovery_sha256")):
            raise ReleaseError("changed migrations require evidence of retained schema and compatibility")
        _hex(receipt.get("schema_before_recovery_sha256"), _HASH)
        database = _evidence(evidence_dir, receipt.get("database_compatibility_ref"),
                             receipt.get("database_compatibility_sha256"), "database compatibility")
        db_facts = {
            "database_strategy": receipt["database_strategy"],
            "schema_before_recovery_sha256": receipt["schema_before_recovery_sha256"],
            "schema_after_recovery_sha256": receipt["schema_after_recovery_sha256"],
        }
        if (database.get("kind") != "database-compatibility" or database.get("data_compatible") is not True
                or any(database.get(key) != value for key, value in {**common, **db_facts}.items())):
            raise ReleaseError("database compatibility evidence does not bind the recovered tree and schema")
        public.update(db_facts, database_compatibility_sha256=receipt["database_compatibility_sha256"])
    return public


def build_manifest(repo: Path, artifact_dir: Path, policy: ReleasePolicy, observations: dict,
                   *, require_tag: bool = True, evidence_dir: Path | None = None) -> dict:
    """Materialize a manifest from independent host observations and actual bytes."""
    repo = repo.resolve()
    if (_git(repo, "rev-parse", "--show-toplevel").stdout.decode().strip() != str(repo)
            or _git(repo, "remote", "get-url", "origin").stdout.decode().strip() != policy.origin):
        raise ReleaseError("release checkout and origin do not match the operator binding")
    heads = _integrated(repo, observations, policy.repository)
    version = observations["version"]
    tag = _tag(repo, version, observations.get("tag"), commit=heads[-1], required=require_tag)
    previous = _previous(repo, observations["previous"], heads[-1], policy)
    evidence_dir = evidence_dir if evidence_dir is not None else artifact_dir
    checks = _checks(observations, heads, policy)
    delivered_ci_refs = {entry["receipt_ref"] for entry in checks
                         if entry["commit_sha"] == heads[-1] and entry["kind"] == "ci"}
    return {
        "manifest_version": 1, "repository": policy.repository, "distribution": policy.distribution,
        "version": version, "commit_sha": heads[-1], "tag": tag, "previous": previous,
        "source_sha": heads[0], "integrations": [_public_integration(row) for row in observations["integrations"]],
        "checks": [_public_check(row) for row in checks],
        "artifacts": _artifacts(artifact_dir, evidence_dir, observations["artifacts"], heads[-1], policy, version,
                                delivered_ci_refs),
        "configuration": _configuration(repo, heads[-1], policy.configuration),
        "recovery": _recovery(repo, evidence_dir, previous["commit_sha"], heads[-1], observations, policy),
    }


def _json_object(data: bytes) -> dict:
    def pairs(items):
        obj = dict(items)
        if len(obj) != len(items):
            raise ReleaseError("duplicate field in release input")
        return obj
    def invalid(_):
        raise ReleaseError("nonfinite value in release input")
    value = json.loads(data, object_pairs_hook=pairs, parse_constant=invalid)
    if not isinstance(value, dict):
        raise ReleaseError("release input must be an object")
    return value


def _load(path: Path) -> dict:
    with path.open("rb") as stream:
        data = stream.read(4 * 1024 ** 2 + 1)
    if len(data) > 4 * 1024 ** 2:
        raise ReleaseError("release input exceeds 4 MiB")
    return _json_object(data)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--artifact-dir", type=Path, required=True)
    parser.add_argument("--evidence-dir", type=Path, help="private root for referenced observations (default: artifact root)")
    parser.add_argument("--policy", type=Path, required=True)
    parser.add_argument("--observations", type=Path, required=True)
    parser.add_argument("--verify", type=Path)
    parser.add_argument("--candidate", action="store_true", help="allow a release candidate without a tag")
    args = parser.parse_args(argv)
    try:
        manifest = build_manifest(args.repo, args.artifact_dir, ReleasePolicy(**_load(args.policy)),
                                  _load(args.observations), require_tag=not args.candidate, evidence_dir=args.evidence_dir)
        if args.verify and _load(args.verify) != manifest:
            raise ReleaseError("recorded manifest differs from independently recomputed observations")
        print(json.dumps(manifest, indent=2, sort_keys=True, allow_nan=False))
    except (ReleaseError, OSError, subprocess.SubprocessError, AttributeError, KeyError, TypeError, ValueError) as exc:
        print(json.dumps({"verified": False, "reason": str(exc) if isinstance(exc, ReleaseError) else type(exc).__name__}))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
