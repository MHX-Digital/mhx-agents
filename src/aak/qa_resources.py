"""Task-bound QA leases for disposable Linux processes and local containers."""
from __future__ import annotations

import argparse
import contextlib
import ctypes
import fcntl
import hashlib
import json
import math
import os
import re
import secrets
import selectors
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path


_RUN = re.compile(r"aak-qa-[a-f0-9]{32}")
_TASK = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
_IMAGE = re.compile(r"sha256:[a-f0-9]{64}")
_CONTAINER = re.compile(r"[a-f0-9]{64}")
_LABEL = "org.agent-architecture-kit.qa"
_LOG_LIMIT = 64 * 1024
_STOP = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)


class ResourceError(RuntimeError):
    """Ownership or cleanup could not be established."""


def _private_directory(path: Path, *, create: bool = False) -> Path:
    path = path.absolute()
    if path.resolve() != path:
        raise ResourceError("journal and run directories must be canonical and symlink-free")
    if create:
        path.mkdir(mode=0o700, exist_ok=True)
    details = path.lstat()
    if (not stat.S_ISDIR(details.st_mode) or details.st_uid != os.geteuid()
            or details.st_mode & 0o077):
        raise ResourceError("journal and run directories require owner-only access")
    return path


def _private_open(path: Path, flags: int) -> int:
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    info = os.fstat(fd)
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
            or info.st_mode & 0o077 or info.st_nlink != 1):
        os.close(fd)
        raise ResourceError("journal files require private regular objects")
    return fd


@contextlib.contextmanager
def _lock(state: Path, *, create: bool = False):
    flags = os.O_RDWR | os.O_CREAT if create else os.O_RDONLY
    fd = _private_open(state / ".lock", flags)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ResourceError("resource journal lock is held by another operation") from exc
        yield
    finally:
        os.close(fd)


def _persist(run_dir: Path, name: str, body: dict) -> None:
    # Unique temporary files reach only this run directory. Rename and fsync
    # the directory so an observed lease survives loss of the runner.
    part = run_dir / (".write-" + secrets.token_hex(12))
    with os.fdopen(_private_open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL), "w") as stream:
        json.dump(body, stream, sort_keys=True, allow_nan=False)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(part, run_dir / name)
    directory = os.open(run_dir, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def _read(run_dir: Path, name: str) -> dict:
    with os.fdopen(_private_open(run_dir / name, os.O_RDONLY), "rb") as stream:
        body = stream.read(32769)
    if len(body) > 32768:
        raise ResourceError("resource journal record exceeds limit")
    value = json.loads(body)
    if not isinstance(value, dict):
        raise ResourceError("invalid resource journal record")
    return value


def _host() -> str:
    if Path("/proc/self").readlink() != Path(str(os.getpid())):
        raise ResourceError("procfs PID view does not match the current PID namespace")
    boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    namespace = Path("/proc/self/ns/pid").readlink()
    return f"{boot}:{namespace}"


def _process(pid: int) -> tuple[int, str, int, str] | None:
    proc = Path("/proc") / str(pid)
    try:
        info = proc.stat()
        fields = (proc / "stat").read_text().rsplit(")", 1)[1].split()
        return info.st_uid, fields[19], int(fields[1]), fields[0]
    except (FileNotFoundError, ProcessLookupError):
        return None


def _identity(pid: int) -> tuple[int, str] | None:
    process = _process(pid)
    return process[:2] if process and process[3] not in {"Z", "X"} else None


def _same_owner(lease: dict) -> bool:
    return _identity(lease["pid"]) == (lease["uid"], lease["pid_start"])


def _same_supervisor(lease: dict) -> bool:
    pid, start = lease.get("supervisor_pid"), lease.get("supervisor_start")
    return (type(pid) is int and pid > 0 and isinstance(start, str) and start.isdecimal()
            and lease.get("host") == _host() and _identity(pid) == (lease.get("uid"), start))


def _current_supervisor(lease: dict) -> bool:
    if lease.get("supervisor_pid") != os.getpid() or not _same_supervisor(lease):
        return False
    enabled = ctypes.c_int()
    result = ctypes.CDLL(None, use_errno=True).prctl(37, ctypes.byref(enabled), 0, 0, 0)
    return result == 0 and enabled.value == 1


def _tree(root: int):
    """Kernel ancestry includes detached descendants adopted by the subreaper."""
    children: dict[int, list[tuple[int, tuple]]] = {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isascii() or not entry.name.isdecimal():
            continue
        pid = int(entry.name)
        if process := _process(pid):
            children.setdefault(process[2], []).append((pid, process))
    pending = list(children.get(root, ()))
    seen = {root}
    while pending:
        pid, process = pending.pop()
        if pid in seen:
            continue
        seen.add(pid)
        pending.extend(children.get(pid, ()))
        yield pid, process


def _signal_owned(lease: dict, signum: int | None) -> list[int]:
    remaining = []
    root = os.getpid()
    if not _current_supervisor(lease):
        raise ResourceError("cleanup has no active subreaper ancestry")
    for pid, (uid, start, _, state) in _tree(root):
        if state in {"Z", "X"}:
            continue
        if uid != lease["uid"]:
            remaining.append(pid)
            continue
        try:
            fd = os.pidfd_open(pid)
        except ProcessLookupError:
            continue
        try:
            # Confirm identity after acquiring the pidfd. Signal the reference,
            # never the numeric PID, even if it is reassigned during cleanup.
            if _identity(pid) != (uid, start):
                continue
            if signum is not None:
                signal.pidfd_send_signal(fd, signum)
            remaining.append(pid)
        except ProcessLookupError:
            continue
        finally:
            os.close(fd)
    return remaining


def _stop_processes(lease: dict) -> list[int]:
    for signum in (signal.SIGTERM, signal.SIGKILL):
        if not _signal_owned(lease, signum):
            return []
        deadline = time.monotonic() + 0.65
        while time.monotonic() < deadline:
            if not _signal_owned(lease, None):
                return []
            time.sleep(0.03)
    return _signal_owned(lease, None)


def _enable_subreaper() -> None:
    # Linux PR_SET_CHILD_SUBREAPER, no namespace or permission change.
    if ctypes.CDLL(None, use_errno=True).prctl(36, 1, 0, 0, 0):
        raise ResourceError("Linux child subreaper could not be enabled")


def _scratch_identity(path: Path) -> list[int]:
    _private_directory(path)
    info = path.lstat()
    return [info.st_dev, info.st_ino]


def _scratch_binding(path: Path, fd: int, expected: list[int]) -> None:
    info = os.fstat(fd)
    if [info.st_dev, info.st_ino] != expected or _scratch_identity(path) != expected:
        raise ResourceError("scratch directory changed before removal")


def _quarantine_name(lease: dict) -> str:
    token = lease.get("token")
    if not isinstance(token, str) or not re.fullmatch(r"[a-f0-9]{64}", token):
        raise ResourceError("scratch lease token is not valid")
    return "scratch.cleanup-" + token[:24]


def _rename_exclusive(parent_fd: int, old: str, new: str) -> None:
    # Linux RENAME_NOREPLACE preserves any object created concurrently at the
    # destination, including an empty directory from another allocation.
    rename = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)
    if rename is None:
        raise ResourceError("atomic no-replace scratch isolation is unavailable")
    if rename(parent_fd, os.fsencode(old), parent_fd, os.fsencode(new), 1):
        errno = ctypes.get_errno()
        raise OSError(errno, os.strerror(errno))


def _isolate_scratch(run_dir: Path, source: Path, isolated: Path, fd: int, identity: list[int]) -> Path:
    if source == isolated:
        _scratch_binding(isolated, fd, identity)
        return isolated
    parent_fd = os.open(run_dir, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        _scratch_binding(source, fd, identity)
        _rename_exclusive(parent_fd, source.name, isolated.name)
        try:
            _scratch_binding(isolated, fd, identity)
        except (ResourceError, OSError):
            # The original name was raced. Restore the displaced object if
            # that name is still vacant and preserve it otherwise.
            try:
                _rename_exclusive(parent_fd, isolated.name, source.name)
            except OSError as exc:
                raise ResourceError("replacement preserved in scratch quarantine") from exc
            raise
    finally:
        os.close(parent_fd)
    return isolated


def _remove_scratch(run_dir: Path, lease: dict, scratch_fd: int | None) -> None:
    scratch = run_dir / "scratch"
    isolated = run_dir / _quarantine_name(lease)
    existing = [path for path in (scratch, isolated) if os.path.lexists(path)]
    if not existing:
        if lease.get("scratch") and (scratch_fd is None or os.fstat(scratch_fd).st_nlink):
            raise ResourceError("leased scratch path is absent; immutable directory closure unverified")
        return
    if len(existing) != 1:
        raise ResourceError("scratch and quarantine both exist; preserve both")
    scratch = existing[0]
    identity = _scratch_identity(scratch)
    fd = os.open(scratch, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        _scratch_binding(scratch, fd, identity)
        if scratch_fd is not None and not os.path.samestat(os.fstat(scratch_fd), os.fstat(fd)):
            raise ResourceError("scratch no longer matches the retained directory handle")
        try:
            marker = _read(scratch, ".owner.json")
        except FileNotFoundError as exc:
            raise ResourceError("scratch has no observed ownership marker") from exc
        if marker != {"token": lease["token"]}:
            raise ResourceError("scratch ownership marker does not match the lease")
        _scratch_binding(scratch, fd, identity)
        if lease.get("scratch") is None and os.listdir(fd) != [".owner.json"]:
            raise ResourceError("scratch initialization has unknown entries")
        if lease.get("scratch") is not None and identity != lease["scratch"]:
            raise ResourceError("scratch device and inode do not match the lease")
        if not shutil.rmtree.avoids_symlink_attacks:
            raise ResourceError("fd-based scratch removal is unavailable")
        for row in Path("/proc/self/mountinfo").read_text().splitlines():
            mount = re.sub(r"\\([0-7]{3})", lambda value: chr(int(value[1], 8)), row.split()[4])
            if Path(mount).is_relative_to(scratch):
                raise ResourceError("scratch contains a mount and must be preserved")
        # The trusted runner owns the journal, with all task processes settled.
        scratch = _isolate_scratch(run_dir, scratch, isolated, fd, identity)
        shutil.rmtree(scratch)
        if os.fstat(fd).st_nlink:
            raise ResourceError("the verified scratch directory was not removed")
    finally:
        os.close(fd)


def _docker_env(cli_config: Path | None = None) -> dict[str, str]:
    # Bind a local daemon explicitly and ignore context overrides.
    env = {"PATH": os.defpath, "LANG": "C", "LC_ALL": "C"}
    if cli_config is not None:
        env["DOCKER_CONFIG"] = str(cli_config)
    return env


def _docker_argv(*args: str, cli_config: Path) -> list[str]:
    return ["docker", "--config", str(cli_config), "--host", "unix:///var/run/docker.sock", *args]


def _docker(*args: str, cli_config: Path | None = None) -> str:
    try:
        # Keep Docker/Compose plugin discovery away from user configuration,
        # including when Docker resolves the home directory without $HOME.
        config_dir = (tempfile.TemporaryDirectory(prefix="aak-docker-") if cli_config is None
                      else contextlib.nullcontext(cli_config))
        with config_dir as directory:
            config = Path(directory).absolute()
            result = subprocess.run(_docker_argv(*args, cli_config=config), text=True, capture_output=True,
                                    timeout=8, cwd=config, env=_docker_env(config), check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ResourceError("local Docker command could not be confirmed") from exc
    if result.returncode:
        if "permission denied" in result.stderr.lower():
            raise ResourceError("local Docker socket access denied")
        raise ResourceError(f"local Docker {args[0]} response was unsuccessful")
    return result.stdout.strip()


def _daemon() -> str:
    value = _docker("info", "--format", "{{.ID}}")
    if not value or len(value) > 128:
        raise ResourceError("local Docker daemon identity unavailable")
    return value


def _container_candidates(run_id: str) -> list[str]:
    lines = _docker("container", "ls", "--all", "--no-trunc",
                    "--filter", f"name=^/{run_id}$", "--format", "{{.ID}}").splitlines()
    if len(lines) > 1 or any(not _CONTAINER.fullmatch(value) for value in lines):
        raise ResourceError("ambiguous Docker resource name")
    return lines


def _registered_container(identity: str) -> bool:
    if not _CONTAINER.fullmatch(identity):
        raise ResourceError("invalid registered container identity")
    lines = _docker("container", "ls", "--all", "--no-trunc",
                    "--filter", f"id={identity}", "--format", "{{.ID}}").splitlines()
    if lines not in ([], [identity]):
        raise ResourceError("ambiguous registered container identity")
    return bool(lines)


def _inspect_container(identity: str) -> dict:
    return json.loads(_docker("container", "inspect", identity))[0]


def _owned_container(lease: dict) -> tuple[str, bool] | None:
    if _daemon() != lease["daemon"]:
        raise ResourceError("Docker daemon changed since lease creation")
    candidates = _container_candidates(lease["run_id"])
    if not candidates:
        if lease.get("container_id") and _registered_container(lease["container_id"]):
            raise ResourceError("registered container has changed name; resource preserved")
        if lease["docker_stage"] == "create_intent":
            raise ResourceError("container creation outcome is uncertain; preserve pending lease")
        return None
    identity = candidates[0]
    info = _inspect_container(identity)
    if (lease.get("container_id") not in {None, identity} or info["Id"] != identity
            or info["Name"] != "/" + lease["run_id"]
            or info["Image"] != lease["image"]
            or info["Config"]["Labels"].get(_LABEL) != lease["token"]):
        raise ResourceError("Docker resource identity does not match lease; resource preserved")
    return identity, bool(info["State"]["Running"])


def _create_container(run_dir: Path, lease: dict, command: list[str], *, cli_config: Path) -> list[str]:
    if _daemon() != lease["daemon"] or _container_candidates(lease["run_id"]):
        raise ResourceError("container name or daemon conflicts with lease")
    image = json.loads(_docker("image", "inspect", lease["image"]))[0]
    if image["Id"] != lease["image"] or image["Config"].get("Volumes"):
        raise ResourceError("container image must be local, immutable and have no declared volumes")
    lease["docker_stage"] = "create_intent"
    _persist(run_dir, "lease.json", lease)
    identity = _docker("container", "create", "--name", lease["run_id"],
                       "--label", f"{_LABEL}={lease['token']}", "--pull", "never",
                       "--network", "none", "--read-only", "--cap-drop", "ALL",
                       "--security-opt", "no-new-privileges", "--restart", "no",
                       "--no-healthcheck", "--user", "65534:65534",
                       "--cpus", "0.25", "--memory", "64m", "--pids-limit", "16",
                       "--log-driver", "local", "--log-opt", "max-size=64k",
                       "--log-opt", "max-file=1", "--log-opt", "compress=false", "--entrypoint", command[0],
                       lease["image"], *command[1:])
    owned = _owned_container(lease)
    if not owned or identity != owned[0]:
        raise ResourceError("container create receipt failed ownership verification")
    lease.update(container_id=identity, docker_stage="created")
    _persist(run_dir, "lease.json", lease)
    return _docker_argv("container", "start", "--attach", identity, cli_config=cli_config)


_COMPOSE_KINDS = ("network", "volume", "container")
_PROJECT_LABEL = "com.docker.compose.project"


def _compose_name(lease: dict, kind: str) -> str:
    if kind not in _COMPOSE_KINDS or not _RUN.fullmatch(lease["run_id"]):
        raise ResourceError("invalid Compose resource scope")
    return lease["run_id"] if kind == "container" else f"{lease['run_id']}-{kind}"


def _listed_name(kind: str, name: str) -> bool:
    listed = _docker(kind, "ls", "--filter", f"name={name}", "--format", "{{.Name}}").splitlines()
    if listed.count(name) > 1:
        raise ResourceError(f"ambiguous Compose {kind} name")
    return name in listed


def _inspect_object(kind: str, reference: str) -> dict:
    response = json.loads(_docker(kind, "inspect", reference))
    if not isinstance(response, list) or len(response) != 1 or not isinstance(response[0], dict):
        raise ResourceError(f"ambiguous Docker {kind} inspection")
    return response[0]


def _compose_observation(lease: dict, kind: str) -> dict | None:
    name = _compose_name(lease, kind)
    if kind == "container":
        candidates = _container_candidates(name)
        if not candidates:
            return None
        info = _inspect_container(candidates[0])
        labels = info["Config"].get("Labels") or {}
        if (info["Id"] != candidates[0] or info["Name"] != "/" + name
                or info["Image"] != lease["image"] or labels.get(_PROJECT_LABEL) != lease["run_id"]
                or labels.get("com.docker.compose.service") != "job"):
            raise ResourceError("Compose container ownership does not match")
        identity = {"name": name, "id": info["Id"]}
    else:
        if not _listed_name(kind, name):
            return None
        info = _inspect_object(kind, name)
        labels = info.get("Labels") or {}
        if info["Name"] != name:
            raise ResourceError(f"Compose {kind} name does not match")
        if kind == "network":
            if (not _CONTAINER.fullmatch(info["Id"]) or info["Driver"] != "bridge"
                    or info["Internal"] is not True or info["Scope"] != "local"):
                raise ResourceError("Compose network identity or isolation does not match")
            identity = {"name": name, "id": info["Id"]}
        else:
            # Docker volumes lack immutable IDs. Use owner nonce and creation
            # metadata, and require an isolated daemon without competing writers.
            created = info.get("CreatedAt")
            if (info["Driver"] != "local" or info["Scope"] != "local" or info.get("Options")
                    or not isinstance(created, str) or not created or len(created) > 64):
                raise ResourceError("Compose volume identity or local driver does not match")
            identity = {"name": name, "created_at": created}
    if labels.get(_LABEL) != lease["token"]:
        raise ResourceError(f"Compose {kind} nonce does not match; resource preserved")
    recorded = lease["compose_resources"].get(kind)
    if recorded is not None and recorded != identity:
        raise ResourceError(f"Compose {kind} identity changed; resource preserved")
    return identity


def _compose_config(lease: dict, command: list[str]) -> dict:
    # Serialize literal argv, including dollar signs which Compose interpolates.
    escaped = [value.replace("$", "$$") for value in command]
    return {
        "services": {"job": {
            "container_name": lease["run_id"], "image": lease["image"], "pull_policy": "never",
            "labels": {_LABEL: lease["token"]}, "entrypoint": escaped[:1], "command": escaped[1:],
            "networks": ["qa"], "volumes": [{
                "type": "volume", "source": "qa", "target": "/qa-data", "read_only": True,
                "volume": {"nocopy": True},
            }],
            "read_only": True, "user": "65534:65534", "cap_drop": ["ALL"],
            "security_opt": ["no-new-privileges:true"], "restart": "no", "healthcheck": {"disable": True},
            "cpus": 0.25, "mem_limit": "64m", "pids_limit": 16,
            "logging": {"driver": "local", "options": {
                "max-size": "64k", "max-file": "1", "compress": "false",
            }},
        }},
        "networks": {"qa": {"name": _compose_name(lease, "network"), "external": True}},
        "volumes": {"qa": {"name": _compose_name(lease, "volume"), "external": True}},
    }


def _create_compose(run_dir: Path, lease: dict, command: list[str], *, cli_config: Path,
                    can_create: Callable[[], bool]) -> list[str] | None:
    if _daemon() != lease["daemon"]:
        raise ResourceError("Docker daemon changed since lease creation")
    image = _inspect_object("image", lease["image"])
    if image["Id"] != lease["image"] or image["Config"].get("Volumes"):
        raise ResourceError("Compose image must be local, immutable and have no declared volumes")
    if (_container_candidates(lease["run_id"])
            or any(_listed_name(kind, _compose_name(lease, kind)) for kind in ("network", "volume"))):
        raise ResourceError("Compose resource name conflicts with lease")
    spec = run_dir / "scratch" / "compose.json"
    spec_document = _compose_config(lease, command)
    _persist(spec.parent, spec.name, spec_document)
    spec_args = ("compose", "--project-name", lease["run_id"], "--project-directory", str(spec.parent),
                 "--env-file", "/dev/null", "--file", str(spec))
    # Resolve the generated model before creating any daemon resource.
    normalized = json.loads(_docker(*spec_args, "config", "--format", "json", cli_config=cli_config))
    service = normalized["services"]["job"]
    expected = spec_document["services"]["job"]
    # Compose v5 serializes literal dollar signs as doubled in `config`.
    for key in ("entrypoint", "command"):
        rendered = service.get(key) or []
        if rendered not in (expected[key], [value.replace("$$", "$") for value in expected[key]]):
            raise ResourceError("Compose did not preserve literal command argv")
    nonce = f"{_LABEL}={lease['token']}"
    intents = {
        "network": ("network", "create", "--driver", "bridge", "--internal", "--label", nonce,
                    _compose_name(lease, "network")),
        "volume": ("volume", "create", "--driver", "local", "--label", nonce, _compose_name(lease, "volume")),
        "container": (*spec_args, "create", "--no-build", "--no-recreate", "--pull", "never", "job"),
    }
    for kind in _COMPOSE_KINDS:
        if not can_create():
            return None
        lease["compose_pending"] = kind
        _persist(run_dir, "lease.json", lease)
        if not can_create():
            # No Docker command was issued for this durable reservation.
            lease["compose_pending"] = None
            _persist(run_dir, "lease.json", lease)
            return None
        observed = _docker(*intents[kind], cli_config=cli_config)
        identity = _compose_observation(lease, kind)
        if identity is None or (kind != "container" and observed != identity.get("id", identity["name"])):
            raise ResourceError(f"Compose {kind} creation could not be confirmed")
        lease["compose_resources"][kind] = identity
        lease["compose_pending"] = None
        _persist(run_dir, "lease.json", lease)
    identity = lease["compose_resources"]["container"]["id"]
    info = _inspect_container(identity)
    config, host = info["Config"], info["HostConfig"]
    if ((config.get("Entrypoint") or []) + (config.get("Cmd") or []) != command
            or config["User"] != "65534:65534" or host["Privileged"]
            or not host["ReadonlyRootfs"] or host.get("PortBindings") or host.get("PublishAllPorts")
            or host.get("Binds") or host.get("CapAdd") or host["CapDrop"] != ["ALL"]
            or not {"no-new-privileges", "no-new-privileges=true", "no-new-privileges:true"}.intersection(host.get("SecurityOpt") or [])
            or host["NetworkMode"] not in {_compose_name(lease, "network"),
                                           lease["compose_resources"]["network"]["id"]}
            or [(m["Type"], m.get("Name"), m["Destination"], m["RW"]) for m in info["Mounts"]]
            != [("volume", _compose_name(lease, "volume"), "/qa-data", False)]):
        raise ResourceError("Compose container does not match the bounded QA configuration")
    return _docker_argv("container", "start", "--attach", identity, cli_config=cli_config)


def _cleanup_compose(run_dir: Path, lease: dict) -> list[dict]:
    kind = "compose"
    try:
        resources = lease["compose_resources"]
        pending = lease["compose_pending"]
        if (not isinstance(resources, dict) or set(resources) != set(_COMPOSE_KINDS[:len(resources)])
                or (pending is not None and (len(resources) == len(_COMPOSE_KINDS)
                                              or pending != _COMPOSE_KINDS[len(resources)]))):
            raise ResourceError("invalid Compose resource journal")
        for registered_kind, item in resources.items():
            field = "created_at" if registered_kind == "volume" else "id"
            if (not isinstance(item, dict) or set(item) != {"name", field}
                    or item["name"] != _compose_name(lease, registered_kind)
                    or not isinstance(item[field], str) or not item[field] or len(item[field]) > 64
                    or (field == "id" and not _CONTAINER.fullmatch(item[field]))):
                raise ResourceError("invalid Compose resource identity in journal")
        if not resources and pending is None:
            return []
        if _daemon() != lease["daemon"]:
            raise ResourceError("Docker daemon changed since lease creation")
        if pending is not None:
            kind = pending
            candidate = _compose_observation(lease, kind)
            if candidate is None:
                raise ResourceError(f"Compose {kind} creation outcome is uncertain")
            resources[kind] = candidate
            lease["compose_pending"] = None
            _persist(run_dir, "lease.json", lease)
        for kind in reversed(_COMPOSE_KINDS):
            recorded = resources.get(kind)
            if recorded is None:
                continue
            identity = _compose_observation(lease, kind)
            if identity is None:
                if kind == "container" and _registered_container(recorded["id"]):
                    raise ResourceError("registered Compose container changed name; resource preserved")
                continue
            reference = identity.get("id", identity["name"])
            if kind == "container" and _inspect_container(reference)["State"]["Running"]:
                _docker("container", "stop", "--time", "1", reference)
            _docker(kind, "rm", reference)
            if (_compose_observation(lease, kind) is not None
                    or (kind == "container" and _registered_container(reference))):
                raise ResourceError(f"Compose {kind} still present after removal")
    except (ResourceError, KeyError, TypeError, ValueError, IndexError, OSError) as exc:
        return [{"kind": kind, "reason": str(exc)}]
    return []


def _cleanup(run_dir: Path, lease: dict, scratch_fd: int | None = None,
             *, processes_settled: bool = False) -> list[dict]:
    left = _cleanup_compose(run_dir, lease) if lease.get("compose") else []
    if lease["docker_stage"] != "none":
        try:
            owned = _owned_container(lease)
            if owned:
                identity, running = owned
                if running:
                    _docker("container", "stop", "--time", "1", identity)
                # No force, volume removal, recursive daemon cleanup or glob.
                _docker("container", "rm", identity)
                if _registered_container(identity) or _container_candidates(lease["run_id"]):
                    raise ResourceError("container name still present after removal")
        except (ResourceError, KeyError, TypeError, ValueError, IndexError) as exc:
            left.append({"kind": "container", "reason": str(exc)})
    if _current_supervisor(lease):
        try:
            alive = _stop_processes(lease)
            if alive:
                left.append({"kind": "process", "reason": "owned processes still active", "pids": alive})
        except (ResourceError, OSError, ValueError) as exc:
            left.append({"kind": "process", "reason": str(exc)})
    elif lease.get("job_intent") and not processes_settled:
        left.append({"kind": "process", "reason": "subreaper lost; descendant closure unverifiable"})
    if not left:
        try:
            _remove_scratch(run_dir, lease, scratch_fd)
        except (ResourceError, OSError, ValueError) as exc:
            left.append({"kind": "scratch", "reason": str(exc)})
    return left


def _lease_digest(lease: dict) -> str:
    return hashlib.sha256(json.dumps(lease, sort_keys=True, separators=(",", ":"),
                                     allow_nan=False).encode()).hexdigest()


def _read_receipt(run_dir: Path, lease: dict) -> dict:
    receipt = _read(run_dir, "receipt.json")
    left, disposition, finished = receipt.get("left"), receipt.get("cleanup"), receipt.get("finished_at")
    if (receipt.get("version") != 1 or receipt.get("task_id") != lease["task_id"]
            or receipt.get("run_id") != lease["run_id"] or receipt.get("started_at") != lease["created"]
            or receipt.get("command_sha256") != lease["command_sha256"]
            or receipt.get("lease_sha256") != _lease_digest(lease)
            or (lease.get("compose") and (receipt.get("adapter") != "compose"
                                         or receipt.get("owned_resources") != lease["compose_resources"]))
            or type(finished) is not int or finished < lease["created"]
            or type(receipt.get("job_exit_code")) is not int
            or not isinstance(left, list)
            or any(not isinstance(item, dict) or item.get("kind") not in {"container", "network", "volume", "compose", "process", "scratch"} for item in left)
            or (disposition, receipt.get("exit_code")) !=
            (("unresolved", 70) if left else ("closed", receipt["job_exit_code"]))):
        raise ResourceError("cleanup receipt is inconsistent or detached from its lease")
    try:
        retained = _read(run_dir, f"receipt.{finished}.json")
    except FileNotFoundError as exc:
        raise ResourceError("cleanup receipt is missing its retained observation") from exc
    if receipt != retained:
        raise ResourceError("cleanup receipt differs from its retained observation")
    return receipt


def _closed_run(run_dir: Path, lease: dict, receipt: dict) -> bool:
    if receipt["cleanup"] != "closed" or _same_supervisor(lease):
        return False
    if not lease.get("supervisor_pid") and _same_owner(lease):
        return False
    if any(os.path.lexists(run_dir / name) for name in ("scratch", _quarantine_name(lease))):
        raise ResourceError("closed receipt contradicts the current scratch inventory")
    return True


def _finish(run_dir: Path, lease: dict, outcome: str, code: int, left: list[dict],
            *, recovered: bool = False, truncated: bool = False, reason: str | None = None) -> dict:
    log = run_dir / "output.log"
    log_digest = None
    if os.path.lexists(log):
        with os.fdopen(_private_open(log, os.O_RDONLY), "rb") as stream:
            log_digest = hashlib.sha256(stream.read(_LOG_LIMIT)).hexdigest()
    receipt = {"version": 1, "task_id": lease["task_id"], "run_id": lease["run_id"],
               "outcome": outcome, "job_exit_code": code, "exit_code": 70 if left else code,
               "cleanup": "unresolved" if left else "closed", "left": left,
               "recovered": recovered, "stdout_sha256": log_digest,
               "stdout_capture_limit_bytes": _LOG_LIMIT, "stdout_truncated": truncated,
               "command_sha256": lease["command_sha256"], "lease_sha256": _lease_digest(lease),
               "stop_reason": reason or outcome,
               "started_at": lease["created"], "finished_at": time.time_ns(),
               "adapter": "compose" if lease.get("compose") else "docker" if lease["image"] else "process"}
    if lease.get("compose"):
        receipt["owned_resources"] = lease["compose_resources"]
    _persist(run_dir, f"receipt.{receipt['finished_at']}.json", receipt)
    _persist(run_dir, "receipt.json", receipt)
    return receipt


def _wait(child: subprocess.Popen, log, deadline: float, cancelled: list[int],
          lease: dict) -> tuple[int, str, bool]:
    captured = 0
    truncated = False
    with selectors.DefaultSelector() as selector:
        assert child.stdout is not None
        selector.register(child.stdout, selectors.EVENT_READ)
        while True:
            if cancelled:
                return 128 + cancelled[0], "cancelled", truncated
            if not _same_owner(lease):
                return 125, "owner_lost", truncated
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return 124, "timeout", truncated
            code = child.poll()
            events = selector.select(0 if code is not None else min(remaining, 0.05))
            if events:
                data = os.read(child.stdout.fileno(), 8192)
                if data:
                    saved = data[:_LOG_LIMIT - captured]
                    log.write(saved)
                    captured += len(saved)
                    truncated |= len(saved) < len(data)
                    continue
                selector.unregister(child.stdout)
            if code is not None:
                return code, "passed" if code == 0 else "failed", truncated


def _new_lease(state: Path, task_id: str, command: list[str], image: str | None,
               max_active: int, compose: bool = False) -> tuple[Path, dict]:
    with _lock(state, create=True):
        active = 0
        for run_dir in state.iterdir():
            if _RUN.fullmatch(run_dir.name):
                try:
                    run_dir = _private_directory(run_dir)
                    candidate_lease = _read(run_dir, "lease.json")
                    receipt = _read_receipt(run_dir, candidate_lease)
                    active += (candidate_lease.get("run_id") != run_dir.name
                               or candidate_lease.get("uid") != os.geteuid()
                               or candidate_lease.get("host") != _host()
                               or not _closed_run(run_dir, candidate_lease, receipt))
                except (OSError, ResourceError, ValueError, KeyError, TypeError):
                    active += 1
        if active >= max_active:
            raise ResourceError("active or unresolved QA run limit reached")
        run_id = "aak-qa-" + secrets.token_hex(16)
        run_dir = state / run_id
        identity = _identity(os.getpid())
        if identity is None:
            raise ResourceError("runner identity unavailable")
        lease = {"version": 1, "task_id": task_id, "run_id": run_id, "host": _host(),
                 "pid": os.getpid(), "uid": identity[0], "pid_start": identity[1],
                 "token": secrets.token_hex(32), "created": time.time_ns(),
                 "command_sha256": hashlib.sha256(json.dumps(command).encode()).hexdigest(),
                 "image": image, "daemon": _daemon() if image else None,
                 "docker_stage": "none", "scratch": None}
        if compose:
            lease.update(compose=True, compose_pending=None, compose_resources={})
        run_dir.mkdir(mode=0o700)
        _persist(run_dir, "lease.json", lease)
        return run_dir, lease


def run(state: Path, task_id: str, command: list[str], *, timeout: float,
        cwd: Path | None = None, image: str | None = None, max_active: int = 2,
        compose: bool = False) -> dict:
    """Run trusted argv and preserve observational receipts outside scratch."""
    if (not isinstance(task_id, str) or not _TASK.fullmatch(task_id)
            or not command or len(command) > 128
            or any(not isinstance(value, str) or "\x00" in value or len(value) > 4096 for value in command)):
        raise ResourceError("invalid task ID or argv")
    if not math.isfinite(timeout) or not 0 < timeout <= 3600 or not 1 <= max_active <= 8:
        raise ResourceError("invalid QA run budget")
    if type(compose) is not bool or (compose and not image):
        raise ResourceError("Compose requires a pinned local image ID")
    if image and not _IMAGE.fullmatch(image):
        raise ResourceError("pinned local image ID required")
    if not hasattr(os, "pidfd_open") or not hasattr(signal, "pidfd_send_signal"):
        raise ResourceError("Linux pidfd support required")
    state = _private_directory(Path(state), create=True)
    run_dir, lease = _new_lease(state, task_id, command, image, max_active, compose)
    cancelled = []
    previous = {signum: signal.signal(signum, lambda stop, _: cancelled.append(stop)) for signum in _STOP}
    try:
        request = json.dumps({"command": command, "timeout": timeout, "cwd": str(cwd) if cwd else None})
        with subprocess.Popen([sys.executable, "-I", str(Path(__file__).resolve()),
                               "--supervise", str(state), lease["run_id"]],
                              stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              start_new_session=True, env=_docker_env()) as supervisor:
            assert supervisor.stdin is not None
            supervisor.stdin.write(request.encode())
            supervisor.stdin.close()
            forwarded = False
            while supervisor.poll() is None:
                # The subreaper publishes its identity after installing signal
                # handling. Never interrupt an uninitialized supervisor.
                if cancelled and not forwarded and _read(run_dir, "lease.json").get("supervisor_pid"):
                    supervisor.send_signal(cancelled[0])
                    forwarded = True
                time.sleep(0.03)
        final_lease = _read(run_dir, "lease.json")
        receipt = _read_receipt(run_dir, final_lease)
        if receipt["cleanup"] == "closed" and not _closed_run(run_dir, final_lease, receipt):
            raise ResourceError("reported closure does not match live process state")
        return receipt
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def _supervise(state: Path, run_id: str) -> int:
    if not _RUN.fullmatch(run_id):
        raise ResourceError("valid supervisor run ID required")
    run_dir = _private_directory(_private_directory(state) / run_id)
    lease = _read(run_dir, "lease.json")
    if (lease["run_id"] != run_id or lease["pid"] != os.getppid()
            or lease["host"] != _host() or not _same_owner(lease)):
        raise ResourceError("supervisor invocation does not match live lease owner")
    request = json.loads(sys.stdin.buffer.read(530000))
    command = request["command"]
    if hashlib.sha256(json.dumps(command).encode()).hexdigest() != lease["command_sha256"]:
        raise ResourceError("supervisor argv does not match resource lease")
    _enable_subreaper()
    scratch = run_dir / "scratch"
    cancelled = []
    for signum in _STOP:
        signal.signal(signum, lambda stop, _: cancelled.append(stop))
    identity = _identity(os.getpid())
    if identity is None:
        raise ResourceError("supervisor identity unavailable")
    lease.update(supervisor_pid=os.getpid(), supervisor_start=identity[1])
    _persist(run_dir, "lease.json", lease)
    child = None
    scratch_fd = None
    reason = None
    code, outcome, truncated = 127, "not_started", False
    deadline = time.monotonic() + request["timeout"]
    try:
        scratch.mkdir(mode=0o700)
        scratch_fd = os.open(scratch, os.O_DIRECTORY | os.O_NOFOLLOW)
        _persist(scratch, ".owner.json", {"token": lease["token"]})
        lease["scratch"] = _scratch_identity(scratch)
        _persist(run_dir, "lease.json", lease)

        def can_create() -> bool:
            return not cancelled and _same_owner(lease) and time.monotonic() < deadline

        cli_config = None
        if lease["image"] and can_create():
            cli_config = scratch / "docker-cli"
            cli_config.mkdir(mode=0o700)
            if lease.get("compose"):
                command = _create_compose(run_dir, lease, command, cli_config=cli_config, can_create=can_create)
            else:
                command = _create_container(run_dir, lease, command, cli_config=cli_config)
        env = {**_docker_env(cli_config), "TMPDIR": str(scratch)}
        if cancelled:
            code, outcome = 128 + cancelled[0], "cancelled"
        elif not _same_owner(lease):
            code, outcome = 125, "owner_lost"
        elif time.monotonic() >= deadline:
            code, outcome = 124, "timeout"
        else:
            if command is None:
                raise ResourceError("Compose creation did not yield a verified start command")
            lease["job_intent"] = True
            _persist(run_dir, "lease.json", lease)
            log_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
            with os.fdopen(_private_open(run_dir / "output.log", log_flags), "wb", buffering=0) as log:
                child = subprocess.Popen(command, cwd=request["cwd"], env=env, stdin=subprocess.DEVNULL,
                                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                         start_new_session=True)
                code, outcome, truncated = _wait(child, log, deadline, cancelled, lease)
        if lease["image"] and child is not None and outcome in {"passed", "failed"}:
            if lease.get("compose"):
                owned = _compose_observation(lease, "container")
                identity = owned["id"] if owned else None
            else:
                owned = _owned_container(lease)
                identity = owned[0] if owned else None
            status = _inspect_container(identity)["State"] if identity else None
            if not status or status["Status"] != "exited" or status["Error"]:
                code = 127
                raise ResourceError("container command exit could not be confirmed")
            code = status["ExitCode"]
            outcome = "passed" if code == 0 else "failed"
    except (OSError, ResourceError, ValueError, KeyError, TypeError, IndexError) as exc:
        outcome = "runner_error"
        code = 127
        reason = str(exc) if isinstance(exc, ResourceError) else type(exc).__name__
    finally:
        try:
            left = _cleanup(run_dir, lease, scratch_fd)
        finally:
            if scratch_fd is not None:
                os.close(scratch_fd)
        if child is not None:
            if child.stdout is not None:
                child.stdout.close()
            try:
                child.wait(timeout=0.15)
            except subprocess.TimeoutExpired:
                left.append({"kind": "process", "reason": "primary child remains active"})
        # Reap exited descendants adopted by this dedicated process.
        for _ in range(128):
            try:
                if os.waitpid(-1, os.WNOHANG)[0] == 0:
                    break
            except ChildProcessError:
                break
    return _finish(run_dir, lease, outcome, code, left,
                   recovered=outcome == "owner_lost", truncated=truncated, reason=reason)["exit_code"]


def reconcile(state: Path, run_id: str, *, apply: bool = False) -> dict:
    """Inspect one exact lease or resume only its verified orphan cleanup."""
    if not _RUN.fullmatch(run_id):
        raise ResourceError("valid QA run ID required")
    state = _private_directory(Path(state))
    with _lock(state):
        run_dir = _private_directory(state / run_id)
        lease = _read(run_dir, "lease.json")
        if (lease.get("run_id") != run_id or lease.get("version") != 1
                or lease.get("host") != _host() or lease.get("uid") != os.geteuid()
                or not re.fullmatch(r"[a-f0-9]{64}", lease.get("token", ""))):
            raise ResourceError("resource lease does not match local owner, host or namespace")
        receipt = None
        try:
            receipt = _read_receipt(run_dir, lease)
            if _closed_run(run_dir, lease, receipt):
                return receipt
        except FileNotFoundError:
            pass
        supervisor_alive = _same_supervisor(lease)
        if _same_owner(lease) and (receipt is None or receipt["cleanup"] == "closed" or supervisor_alive):
            return {"task_id": lease["task_id"], "run_id": run_id, "cleanup": "active"}
        if supervisor_alive:
            return {"task_id": lease["task_id"], "run_id": run_id, "cleanup": "supervisor_recovering"}
        if not apply:
            return {"task_id": lease["task_id"], "run_id": run_id, "cleanup": "orphaned",
                    "scope": {"scratch": {"path": f"{run_id}/scratch", "device_inode": lease["scratch"],
                                          "quarantine_path": f"{run_id}/{_quarantine_name(lease)}"},
                              "container": {"name": run_id, "id": lease.get("container_id")}
                              if lease["image"] and not lease.get("compose") else None,
                              **({"compose": {"project": run_id, "pending": lease["compose_pending"],
                                               "registered": lease["compose_resources"]}}
                                 if lease.get("compose") else {}),
                              "processes": "unverified" if lease.get("job_intent") else "not_started"}}
        processes_settled = receipt is not None and not any(item["kind"] == "process" for item in receipt["left"])
        left = _cleanup(run_dir, lease, processes_settled=processes_settled)
        return _finish(run_dir, lease, receipt["outcome"] if receipt else "owner_lost",
                       receipt["job_exit_code"] if receipt else 125, left, recovered=True,
                       truncated=receipt["stdout_truncated"] if receipt else False)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, required=True)
    sub = parser.add_subparsers(dest="action", required=True)
    start = sub.add_parser("run")
    start.add_argument("--task", required=True)
    start.add_argument("--timeout", type=float, required=True)
    start.add_argument("--image")
    start.add_argument("--compose", action="store_true")
    start.add_argument("command", nargs=argparse.REMAINDER)
    recover = sub.add_parser("reconcile")
    recover.add_argument("run_id")
    recover.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.action == "run":
            command = args.command[1:] if args.command[:1] == ["--"] else args.command
            receipt = run(args.state, args.task, command, timeout=args.timeout, image=args.image,
                          compose=args.compose)
        else:
            receipt = reconcile(args.state, args.run_id, apply=args.apply)
    except (ResourceError, OSError, ValueError, KeyError, TypeError) as exc:
        print(json.dumps({"cleanup": "unresolved", "reason": str(exc), "exit_code": 70}))
        return 70
    print(json.dumps(receipt, sort_keys=True))
    if args.action == "reconcile":
        return 70 if receipt["cleanup"] == "unresolved" or (args.apply and receipt["cleanup"] != "closed") else 0
    return receipt["exit_code"]


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--supervise":
        raise SystemExit(_supervise(Path(sys.argv[2]), sys.argv[3]))
    raise SystemExit(main())
