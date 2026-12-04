"""Actual disposable subprocesses, with an opt-in local Docker proof."""
from __future__ import annotations

import json
import os
import selectors
import signal
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import Mock

import pytest

from aak import qa_resources as qa


pytestmark = pytest.mark.skipif(sys.platform != "linux" or not hasattr(os, "pidfd_open"),
                               reason="Linux with pidfd support required")
WAIT = 12


def _until(check):
    end = time.monotonic() + WAIT
    while time.monotonic() < end:
        result = check()
        if result:
            return result
        time.sleep(0.04)
    pytest.fail("disposable test resource did not reach its expected state")


def _run_dir(state, task):
    if state.is_dir():
        for root in state.glob("aak-qa-*"):
            try:
                lease = json.loads((root / "lease.json").read_text())
            except FileNotFoundError:
                continue
            if lease["task_id"] == task:
                return root
    return None


def _spawn(state, task, command, *, timeout=30, image=None, compose=False):
    options = ["--image", image] if image else []
    if compose:
        options.append("--compose")
    return subprocess.Popen(
        [sys.executable, str(Path(qa.__file__).resolve()), "--state", str(state),
         "run", "--task", task, "--timeout", str(timeout), *options, "--", *command],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )


def _result(proc):
    stdout, stderr = proc.communicate(timeout=WAIT)
    assert not stderr
    return json.loads(stdout)


def _recovered(state, directory):
    result = qa.reconcile(state, directory.name, apply=True)
    return result if result["cleanup"] == "closed" else None


def _remove_fixture_process(proc, state, task):
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.communicate(timeout=WAIT)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate(timeout=WAIT)
    if (run_dir := _run_dir(state, task)) is not None:
        _until(lambda: _recovered(state, run_dir))


def _check_closed(state, receipt, exit_code, outcome):
    assert receipt["exit_code"] == exit_code and receipt["outcome"] == outcome
    assert receipt["cleanup"] == "closed" and receipt["left"] == []
    directory = state / receipt["run_id"]
    assert (directory / "receipt.json").exists()
    assert not (directory / "scratch").exists()
    return directory


@pytest.mark.parametrize("exit_code,outcome", [(0, "passed"), (7, "failed")])
def test_process_exit_keeps_receipt_and_bounded_log(tmp_path, exit_code, outcome):
    state = tmp_path / "state"
    scratch_write = (
        "import os,pathlib,sys;"
        "pathlib.Path(os.environ['TMPDIR'],'data.txt').write_text('created');"
        f"print('a'*70000);sys.exit({exit_code})"
    )
    receipt = qa.run(state, "example-job", [sys.executable, "-c", scratch_write], timeout=5)
    directory = _check_closed(state, receipt, exit_code, outcome)
    assert (directory / "output.log").stat().st_size == 64 * 1024
    assert receipt["stdout_truncated"]
    assert qa.reconcile(state, directory.name, apply=True) == receipt


def test_timeout_terminates_a_child_that_detaches(tmp_path):
    state = tmp_path / "state"
    # The child has a new session and ignores graceful stop. Cleanup must use
    # the run identity plus pidfd, rather than only kill the main process group.
    owner = ("import subprocess,sys,time; "
             "runner=subprocess.Popen([sys.executable,'-c',"
             "'import signal,time;signal.signal(signal.SIGTERM,signal.SIG_IGN);time.sleep(30)'],"
             "start_new_session=True); print(runner.pid,flush=True);time.sleep(30)")
    receipt = qa.run(state, "timeout", [sys.executable, "-c", owner], timeout=0.5)
    directory = _check_closed(state, receipt, 124, "timeout")
    child = int((directory / "output.log").read_text())
    assert qa._identity(child) is None


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGKILL])
def test_cancel_or_reap_keeps_foreign_process_and_scratch(tmp_path, signum):
    state = tmp_path / "state"
    # Name resemblance is irrelevant. The sentinel has no run journal or token.
    sentinel = tmp_path / "aak-qa-foreign"
    sentinel.mkdir()
    payload = sentinel / "keep.txt"
    payload.write_text("separate task")
    foreign = subprocess.Popen([sys.executable, "-c", "import time;time.sleep(30)"])
    proc = _spawn(state, "interrupted", [sys.executable, "-c",
                                       "import os,time;print(os.getpid(),flush=True);time.sleep(30)"])
    try:
        directory = _until(lambda: _run_dir(state, "interrupted"))
        child = int(_until(lambda: (directory / "output.log").read_text().strip()
                           if (directory / "output.log").exists() else ""))
        assert qa.reconcile(state, directory.name, apply=True)["cleanup"] == "active"
        proc.send_signal(signum)
        if signum == signal.SIGKILL:
            proc.communicate(timeout=WAIT)
            assert proc.returncode == -signal.SIGKILL
            assert qa.reconcile(state, directory.name)["cleanup"] in {"supervisor_recovering", "closed"}
            receipt = _until(lambda: _recovered(state, directory))
            _check_closed(state, receipt, 125, "owner_lost")
            assert receipt["recovered"]
        else:
            _check_closed(state, _result(proc), 128 + signum, "cancelled")
        assert qa._identity(child) is None
        assert foreign.poll() is None and payload.read_text() == "separate task"
    finally:
        try:
            _remove_fixture_process(proc, state, "interrupted")
        finally:
            foreign.terminate()
            foreign.wait(timeout=WAIT)


def test_ambiguous_scratch_link_does_not_touch_foreign_target(tmp_path):
    state = tmp_path / "state"
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    (foreign / "keep.txt").write_text("preserve")
    sabotage = ("import os,pathlib; "
                "scratch=pathlib.Path(os.environ['TMPDIR']); "
                "scratch.rename(scratch.with_name('owned-original')); "
                f"scratch.symlink_to({str(foreign)!r},target_is_directory=True)")
    receipt = qa.run(state, "ambiguous", [sys.executable, "-c", sabotage], timeout=5)
    assert receipt["job_exit_code"] == 0
    assert receipt["exit_code"] == 70 and receipt["cleanup"] == "unresolved"
    assert receipt["left"][0]["kind"] == "scratch"
    directory = state / receipt["run_id"]
    assert (directory / "scratch").is_symlink()
    assert (foreign / "keep.txt").read_text() == "preserve"
    # Restore only the synthetic collision. Recovery reuses the prior process
    # closure receipt and verifies the original scratch inode again.
    (directory / "scratch").unlink()
    (directory / "owned-original").rename(directory / "scratch")
    repaired = qa.reconcile(state, directory.name, apply=True)
    _check_closed(state, repaired, 0, "passed")
    assert repaired["recovered"] and (foreign / "keep.txt").read_text() == "preserve"
    attempts = [json.loads(path.read_text()) for path in directory.glob("receipt.*.json")]
    assert {row["cleanup"] for row in attempts} == {"unresolved", "closed"}


def test_unexpected_scratch_move_blocks_closure(tmp_path):
    state = tmp_path / "state"
    move = ("import os,pathlib; "
            "scratch=pathlib.Path(os.environ['TMPDIR']); "
            "scratch.rename(scratch.with_name('original'))")
    receipt = qa.run(state, "moved", [sys.executable, "-c", move], timeout=5)
    assert receipt["cleanup"] == "unresolved"
    assert "immutable directory closure unverified" in receipt["left"][0]["reason"]
    directory = state / receipt["run_id"]
    (directory / "original").rename(directory / "scratch")
    _check_closed(state, qa.reconcile(state, directory.name, apply=True), 0, "passed")


@pytest.mark.parametrize("isolated", [False, True])
def test_recover_lease_interrupted_before_any_job_started(tmp_path, isolated):
    state = tmp_path / "state"
    module_dir = str(Path(qa.__file__).resolve().parent)
    seed = ("import sys;from pathlib import Path;"
            f"sys.path.insert(0,{module_dir!r});import qa_resources as q;"
            f"state=q._private_directory(Path({str(state)!r}),create=True);"
            "run,lease=q._new_lease(state,'partial',['fixture'],None,2);"
            "scratch=run/'scratch';scratch.mkdir(mode=0o700);"
            "q._persist(scratch,'.owner.json',{'token':lease['token']});"
            + ("scratch.rename(run/q._quarantine_name(lease));" if isolated else "")
            + "print(run.name)")
    identity = subprocess.check_output([sys.executable, "-c", seed], text=True, timeout=WAIT).strip()
    assert qa.reconcile(state, identity)["cleanup"] == "orphaned"
    assert len(list((state / identity).glob("scratch*/.owner.json"))) == 1
    closed = qa.reconcile(state, identity, apply=True)
    _check_closed(state, closed, 125, "owner_lost")
    assert qa.reconcile(state, identity, apply=True) == closed


def test_late_scratch_swap_is_restored_before_any_delete(tmp_path, monkeypatch):
    scratch = tmp_path / "scratch"
    scratch.mkdir(mode=0o700)
    token = "a" * 64
    qa._persist(scratch, ".owner.json", {"token": token})
    lease = {"token": token, "scratch": qa._scratch_identity(scratch)}
    foreign = tmp_path / "outside"
    foreign.mkdir(mode=0o700)
    (foreign / "keep.txt").write_text("different object")
    my_original = tmp_path / "owned-original"
    rename = qa._rename_exclusive
    delete = Mock()
    delete.avoids_symlink_attacks = True

    def race(parent, old, new):
        if old == "scratch":
            scratch.rename(my_original)
            foreign.rename(scratch)
        return rename(parent, old, new)

    monkeypatch.setattr(qa, "_rename_exclusive", race)
    monkeypatch.setattr(qa.shutil, "rmtree", delete)
    with pytest.raises(qa.ResourceError, match="changed before removal"):
        qa._remove_scratch(tmp_path, lease, None)
    delete.assert_not_called()
    assert (scratch / "keep.txt").read_text() == "different object"
    assert qa._scratch_identity(my_original) == lease["scratch"]


def test_live_supervisor_prevents_closing_or_releasing_cap_from_complete_record(tmp_path):
    state = qa._private_directory(tmp_path / "journal", create=True)
    directory, lease = qa._new_lease(state, "first", ["fixture"], None, 1)
    lease.update(supervisor_pid=os.getpid(), supervisor_start=qa._identity(os.getpid())[1])
    qa._persist(directory, "lease.json", lease)
    qa._finish(directory, lease, "passed", 0, [])
    assert qa.reconcile(state, directory.name)["cleanup"] == "active"
    with pytest.raises(qa.ResourceError, match="active or unresolved"):
        qa._new_lease(state, "second", ["fixture"], None, 1)


def test_mismatched_procfs_pid_view_prevents_ownership_inference(monkeypatch):
    readlink = Path.readlink

    def foreign_view(path):
        return Path(str(os.getpid() + 1)) if path == Path("/proc/self") else readlink(path)

    monkeypatch.setattr(Path, "readlink", foreign_view)
    with pytest.raises(qa.ResourceError, match="procfs PID view"):
        qa._host()


def test_cap_and_path_boundaries(tmp_path):
    state = tmp_path / "state"
    proc = _spawn(state, "first", [sys.executable, "-c", "import time;time.sleep(30)"])
    try:
        directory = _until(lambda: _run_dir(state, "first"))
        # The journal lock can still be held when lease.json first appears.
        # output.log opens after the supervisor launches outside that lock.
        _until(lambda: (directory / "output.log").exists())
        with pytest.raises(qa.ResourceError, match="active or unresolved"):
            qa.run(state, "second", [sys.executable, "-c", ""], timeout=1, max_active=1)
        with pytest.raises(qa.ResourceError, match="valid QA run ID"):
            qa.reconcile(state, "../first", apply=True)
        link = tmp_path / "state-link"
        link.symlink_to(state, target_is_directory=True)
        with pytest.raises(qa.ResourceError, match="canonical"):
            qa.run(link, "second", [sys.executable, "-c", ""], timeout=1)
    finally:
        _remove_fixture_process(proc, state, "first")


def _running(state, task, worker):
    run_dir = _run_dir(state, task)
    if worker.poll() is not None or (run_dir is not None and (run_dir / "receipt.json").exists()):
        if run_dir is not None and (run_dir / "receipt.json").exists():
            lease = qa._read(run_dir, "lease.json")
            receipt = qa._read_receipt(run_dir, lease)
            output = ""
            try:
                with (run_dir / "output.log").open("rb") as log:
                    output = log.read(2048).decode(errors="replace")
            except FileNotFoundError:
                pass
            pytest.fail(f"fixture {task} exited before readiness: {receipt['outcome']}, "
                        f"{receipt['stop_reason']}, job exit {receipt['job_exit_code']}, "
                        f"cleanup {receipt['cleanup']}, output {output!r}")
        stdout, stderr = worker.communicate(timeout=WAIT)
        pytest.fail(f"fixture {task} exited before recording a receipt: exit {worker.returncode}, "
                    f"stdout {stdout[-500:]!r}, stderr {stderr[-500:]!r}")
    if run_dir is None:
        return None
    lease = qa._read(run_dir, "lease.json")
    identity = lease.get("container_id") or lease.get("compose_resources", {}).get("container", {}).get("id")
    if not identity:
        return None
    if not qa._CONTAINER.fullmatch(identity):
        pytest.fail("invalid container identity in fixture lease")
    running = qa._docker("container", "ls", "--no-trunc", "--filter", f"id={identity}",
                         "--filter", "status=running", "--format", "{{.ID}}").splitlines()
    # Exact inventory makes a missing/stopped container distinguishable from a
    # failed daemon query. A terminal fixture will fail with its own reason.
    if not running:
        return None
    assert running == [identity]
    try:
        with (run_dir / "output.log").open("rb") as log:
            if b"fixture ready\n" in log.read(2048):
                return run_dir, identity
    except FileNotFoundError:
        pass
    return None


def test_container_readiness_distinguishes_running_missing_and_docker_error(tmp_path, monkeypatch):
    state = tmp_path / "state"
    run_dir = state / ("aak-qa-" + "1" * 32)
    run_dir.mkdir(parents=True)
    identity = "a" * 64
    qa._persist(run_dir, "lease.json", {"task_id": "fixture", "container_id": identity})
    (run_dir / "output.log").write_text("fixture ready\n")
    worker = Mock()
    worker.poll.return_value = None
    engine = Mock(side_effect=["", qa.ResourceError("local Docker socket access denied"), identity])
    monkeypatch.setattr(qa, "_docker", engine)
    monkeypatch.setattr(qa, "_inspect_container", Mock(side_effect=qa.ResourceError(
        "local Docker container response was unsuccessful",
    )))

    assert _running(state, "fixture", worker) is None
    with pytest.raises(qa.ResourceError, match="socket access denied"):
        _running(state, "fixture", worker)
    assert _running(state, "fixture", worker) == (run_dir, identity)
    assert engine.call_count == 3


def test_container_readiness_reports_terminal_worker_reason(tmp_path, monkeypatch):
    state = tmp_path / "state"
    run_dir = state / ("aak-qa-" + "1" * 32)
    run_dir.mkdir(parents=True)
    qa._persist(run_dir, "lease.json", {"task_id": "fixture"})
    (run_dir / "receipt.json").write_text("{}")
    (run_dir / "output.log").write_text("fixture synthetic start failed")
    worker = Mock()
    worker.poll.return_value = None
    monkeypatch.setattr(qa, "_read_receipt", lambda *_: {
        "outcome": "runner_error", "stop_reason": "fixture failure", "job_exit_code": 127,
        "cleanup": "closed",
    })

    with pytest.raises(pytest.fail.Exception, match="fixture failure.*synthetic start failed"):
        _running(state, "fixture", worker)

def test_real_docker_exit_timeout_cancel_owner_loss_preserve_control(tmp_path):
    image = os.environ.get("AAK_QA_TEST_IMAGE")
    if not image:
        pytest.skip("set AAK_QA_TEST_IMAGE to an approved local immutable image with /bin/sh")
    state, foreign_state = tmp_path / "state", tmp_path / "foreign-state"
    command = ["/bin/sh", "-c", "printf 'fixture ready\\n'; exec sleep 90"]
    before = set(qa._docker("container", "ls", "--all", "--no-trunc", "--format", "{{.ID}}").splitlines())
    foreign = _spawn(foreign_state, "control", command, image=image, timeout=90)
    try:
        _, control_id = _until(lambda: _running(foreign_state, "control", foreign))
        for exit_code, outcome in [(0, "passed"), (7, "failed")]:
            receipt = qa.run(state, f"exit-{exit_code}", ["/bin/sh", "-c", f"echo recorded; exit {exit_code}"],
                             timeout=8, image=image)
            directory = _check_closed(state, receipt, exit_code, outcome)
            assert "recorded" in (directory / "output.log").read_text()
            assert not qa._registered_container(json.loads((directory / "lease.json").read_text())["container_id"])
        receipt = qa.run(state, "docker-timeout", command, timeout=3, image=image)
        directory = _check_closed(state, receipt, 124, "timeout")
        assert not qa._registered_container(json.loads((directory / "lease.json").read_text())["container_id"])
        for signum in (signal.SIGTERM, signal.SIGKILL):
            task = "docker-signal-" + str(signum)
            proc = _spawn(state, task, command, image=image)
            try:
                directory, identity = _until(lambda: _running(state, task, proc))
                proc.send_signal(signum)
                if signum == signal.SIGKILL:
                    proc.communicate(timeout=WAIT)
                    assert proc.returncode == -signal.SIGKILL
                    assert qa.reconcile(state, directory.name)["cleanup"] in {"supervisor_recovering", "closed"}
                    receipt = _until(lambda: _recovered(state, directory))
                    _check_closed(state, receipt, 125, "owner_lost")
                else:
                    _check_closed(state, _result(proc), 128 + signum, "cancelled")
                assert not qa._registered_container(identity)
                assert qa._inspect_container(control_id)["State"]["Running"]
            finally:
                _remove_fixture_process(proc, state, task)
        after = set(qa._docker("container", "ls", "--all", "--no-trunc", "--format", "{{.ID}}").splitlines())
        assert control_id in after
        assert before <= after
    finally:
        _remove_fixture_process(foreign, foreign_state, "control")


def _fake_project():
    return {
        "run_id": "aak-qa-" + "1" * 32,
        "token": "2" * 64,
        "daemon": "fixture-daemon",
        "image": "sha256:" + "3" * 64,
        "compose_resources": {},
        "compose_pending": None,
    }


def test_single_log_file_disables_incompatible_default_compression(tmp_path, monkeypatch):
    lease = _fake_project()
    service = qa._compose_config(lease, ["/bin/sh"])["services"]["job"]
    assert service["logging"]["options"] == {
        "max-size": "64k", "max-file": "1", "compress": "false",
    }
    calls = []
    identity = "4" * 64

    def docker(*args, **kwargs):
        calls.append(args)
        if args[:2] == ("image", "inspect"):
            return json.dumps([{"Id": lease["image"], "Config": {}}])
        return identity

    monkeypatch.setattr(qa, "_daemon", lambda: lease["daemon"])
    monkeypatch.setattr(qa, "_container_candidates", lambda *_: [])
    monkeypatch.setattr(qa, "_docker", docker)
    monkeypatch.setattr(qa, "_owned_container", lambda *_: (identity, False))
    monkeypatch.setattr(qa, "_persist", lambda *_: None)
    qa._create_container(tmp_path, lease, ["/bin/sh"], cli_config=tmp_path)
    creation, = [args for args in calls if args[:2] == ("container", "create")]
    assert "compress=false" in creation


def test_compose_requires_local_image_and_limits_mounts(tmp_path):
    with pytest.raises(qa.ResourceError, match="pinned local image"):
        qa.run(tmp_path / "state", "fixture", ["/bin/sh"], timeout=1, compose=True)
    lease = _fake_project()
    spec = qa._compose_config(lease, ["/bin/sh", "-c", 'echo "${value}"'])
    service = spec["services"]["job"]
    assert service["command"] == ["-c", 'echo "$${value}"']
    assert service["pull_policy"] == "never" and service["read_only"] is True
    assert service["volumes"] == [{"type": "volume", "source": "qa", "target": "/qa-data",
                                   "read_only": True, "volume": {"nocopy": True}}]
    assert {"ports", "privileged", "build", "env_file", "secrets"}.isdisjoint(service)


def test_docker_uses_sterile_cli_configuration(monkeypatch, tmp_path):
    inherited = tmp_path / "operator-config"
    monkeypatch.setenv("DOCKER_CONFIG", str(inherited))
    monkeypatch.setenv("DOCKER_CONTEXT", "inherited-context")
    observed = []

    def fake_run(args, *, env, cwd, **kwargs):
        config = Path(env["DOCKER_CONFIG"])
        assert config == cwd and config != inherited
        assert config.stat().st_mode & 0o777 == 0o700 and list(config.iterdir()) == []
        assert args[:5] == ["docker", "--config", str(config), "--host", "unix:///var/run/docker.sock"]
        assert "DOCKER_CONTEXT" not in env and "HOME" not in env
        observed.append(config)
        return subprocess.CompletedProcess(args, 0, stdout="fixture", stderr="")

    monkeypatch.setattr(qa.subprocess, "run", fake_run)
    owned = tmp_path / "owned-config"
    owned.mkdir(mode=0o700)
    assert qa._docker("info") == qa._docker("compose", "version", cli_config=owned) == "fixture"
    assert len(observed) == 2 and not observed[0].exists() and observed[1] == owned


@pytest.mark.parametrize(("change", "message"), [
    ({"Labels": {qa._LABEL: "an unrelated nonce"}}, "nonce"),
    ({"CreatedAt": "a different creation time"}, "identity changed"),
    ({"Options": {"type": "nfs"}}, "local driver"),
])
def test_compose_preserves_volume_that_differs_from_lease(tmp_path, monkeypatch, change, message):
    lease = _fake_project()
    name = qa._compose_name(lease, "volume")
    lease["compose_resources"]["network"] = {"name": qa._compose_name(lease, "network"), "id": "9" * 64}
    lease["compose_resources"]["volume"] = {"name": name, "created_at": "original creation time"}
    response = {"Name": name, "Driver": "local", "Scope": "local", "Options": None,
                "CreatedAt": "original creation time", "Labels": {qa._LABEL: lease["token"]}}
    response.update(change)
    calls = []

    def fake_docker(*args):
        calls.append(args)
        if args[:2] == ("volume", "ls"):
            return name
        if args[:2] == ("volume", "inspect"):
            return json.dumps([response])
        pytest.fail(f"unsafe Docker command in cleanup: {args[:2]}")

    monkeypatch.setattr(qa, "_docker", fake_docker)
    monkeypatch.setattr(qa, "_daemon", lambda: lease["daemon"])
    result = qa._cleanup_compose(tmp_path, lease)
    assert result[0]["kind"] == "volume" and message in result[0]["reason"]
    assert [args[1] for args in calls] == ["ls", "inspect"]


def test_compose_partial_creation_cleanup_tracks_exact_network(tmp_path, monkeypatch):
    lease = _fake_project()
    lease["compose_pending"] = "network"
    network_id = "9" * 64
    name = qa._compose_name(lease, "network")
    network = {"Id": network_id, "Name": name, "Driver": "bridge", "Scope": "local",
               "Internal": True, "Labels": {qa._LABEL: lease["token"]}}
    present = True
    removals = []

    def fake_docker(*args):
        nonlocal present
        if args[:2] == ("network", "ls"):
            return (name + "\n" if present else "") + name + "-foreign"
        if args[:2] == ("network", "inspect") and args[2] == name:
            return json.dumps([network])
        if args == ("network", "rm", network_id) and present:
            removals.append(args[2])
            present = False
            return network_id
        pytest.fail(f"unexpected Docker mutation or lookup: {args[:2]}")

    monkeypatch.setattr(qa, "_docker", fake_docker)
    monkeypatch.setattr(qa, "_daemon", lambda: lease["daemon"])
    assert qa._cleanup_compose(tmp_path, lease) == []
    stored = qa._read(tmp_path, "lease.json")
    assert not stored["compose_pending"]
    assert stored["compose_resources"] == {"network": {"name": name, "id": network_id}}
    assert qa._cleanup_compose(tmp_path, stored) == []
    assert removals == [network_id]


def test_compose_indeterminate_creation_keeps_reservation(tmp_path, monkeypatch):
    lease = _fake_project()
    lease["compose_resources"] = {
        "network": {"name": qa._compose_name(lease, "network"), "id": "9" * 64},
        "volume": {"name": qa._compose_name(lease, "volume"), "created_at": "fixture timestamp"},
    }
    lease["compose_pending"] = "container"
    monkeypatch.setattr(qa, "_docker", Mock(side_effect=AssertionError("unexpected daemon action")))
    monkeypatch.setattr(qa, "_daemon", lambda: lease["daemon"])
    monkeypatch.setattr(qa, "_container_candidates", lambda _: [])
    assert qa._cleanup_compose(tmp_path, lease) == [{
        "kind": "container", "reason": "Compose container creation outcome is uncertain",
    }]
    assert lease["compose_pending"] == "container"



def test_compose_rejects_unknown_journal_kind_before_daemon_call(tmp_path, monkeypatch):
    lease = _fake_project()
    lease["compose_pending"] = "other"
    monkeypatch.setattr(qa, "_daemon", Mock(side_effect=AssertionError("unexpected daemon action")))
    assert qa._cleanup_compose(tmp_path, lease) == [{
        "kind": "compose", "reason": "invalid Compose resource journal",
    }]


def test_compose_rejects_unverifiable_resource_identity_before_daemon_call(tmp_path, monkeypatch):
    lease = _fake_project()
    lease["compose_resources"]["network"] = None
    monkeypatch.setattr(qa, "_daemon", Mock(side_effect=AssertionError("unexpected daemon action")))
    assert qa._cleanup_compose(tmp_path, lease) == [{
        "kind": "compose", "reason": "invalid Compose resource identity in journal",
    }]


def test_compose_cancellation_stops_new_creation_after_recording_network(tmp_path, monkeypatch):
    lease = _fake_project()
    scratch = tmp_path / "scratch"
    scratch.mkdir(mode=0o700)
    owned_config = scratch / "docker-cli"
    owned_config.mkdir(mode=0o700)
    command = ["/bin/true"]
    network = {"name": qa._compose_name(lease, "network"), "id": "9" * 64}
    effects = []

    def fake_docker(*args, cli_config):
        assert cli_config == owned_config
        if args[0] == "compose" and "config" in args:
            return json.dumps(qa._compose_config(lease, command))
        assert args[:2] == ("network", "create")
        effects.append(args[:2])
        return network["id"]

    monkeypatch.setattr(qa, "_daemon", lambda: lease["daemon"])
    monkeypatch.setattr(qa, "_inspect_object", lambda *_: {"Id": lease["image"], "Config": {}})
    monkeypatch.setattr(qa, "_container_candidates", lambda _: [])
    monkeypatch.setattr(qa, "_listed_name", lambda *_: False)
    monkeypatch.setattr(qa, "_compose_observation", lambda _, kind: network if kind == "network" else None)
    monkeypatch.setattr(qa, "_docker", fake_docker)
    assert qa._create_compose(tmp_path, lease, command, cli_config=owned_config, can_create=lambda: not effects) is None
    assert effects == [("network", "create")]
    saved = qa._read(tmp_path, "lease.json")
    assert saved["compose_pending"] is None and saved["compose_resources"] == {"network": network}


def test_real_docker_compose_lifecycle_preserves_control_project(tmp_path):
    image = os.environ.get("AAK_QA_TEST_IMAGE")
    if not image:
        pytest.skip("set AAK_QA_TEST_IMAGE on a disposable Compose daemon with a pinned local /bin/sh image")
    state, foreign_state = tmp_path / "state", tmp_path / "foreign-state"
    sleeping = ["/bin/sh", "-c", "test -d /qa-data || exit 6; printf 'fixture ready\\n'; exec sleep 120"]

    def inventory():
        return {
            "container": set(qa._docker("container", "ls", "--all", "--no-trunc", "--format", "{{.ID}}").splitlines()),
            "network": set(qa._docker("network", "ls", "--no-trunc", "--format", "{{.ID}}").splitlines()),
            "volume": set(qa._docker("volume", "ls", "--format", "{{.Name}}").splitlines()),
        }

    def current(lease):
        return {kind: qa._compose_observation(lease, kind) for kind in qa._COMPOSE_KINDS}

    def assert_closed(receipt, code, outcome):
        directory = _check_closed(state, receipt, code, outcome)
        assert receipt["adapter"] == "compose"
        lease = qa._read(directory, "lease.json")
        assert set(receipt["owned_resources"]) == set(qa._COMPOSE_KINDS)
        assert current(lease) == dict.fromkeys(qa._COMPOSE_KINDS)
        assert qa.reconcile(state, directory.name, apply=True) == receipt
        assert current(control) == control["compose_resources"]
        assert qa._inspect_container(control_id)["State"]["Running"]
        print(json.dumps({"scenario": outcome, "cleanup": receipt["cleanup"], "task": receipt["task_id"],
                          "owned_resources": receipt["owned_resources"], "foreign_control_intact": True,
                          "job_exit_code": receipt["job_exit_code"], "replayed_receipt": True}, sort_keys=True))

    baseline = inventory()
    foreign = _spawn(foreign_state, "compose-control", sleeping, image=image, compose=True, timeout=120)
    try:
        directory, control_id = _until(lambda: _running(foreign_state, "compose-control", foreign))
        control = qa._read(directory, "lease.json")
        assert current(control) == control["compose_resources"]
        for code, outcome in ((0, "passed"), (7, "failed")):
            job = ["/bin/sh", "-c", f'test -d /qa-data || exit 6; v=kept; test "$v" = kept || exit 5; exit {code}']
            receipt = qa.run(state, f"compose-exit-{code}", job, timeout=15, image=image, compose=True)
            assert_closed(receipt, code, outcome)

        receipt = qa.run(state, "compose-timeout", sleeping, timeout=8, image=image, compose=True)
        assert_closed(receipt, 124, "timeout")
        for signum, code, outcome in ((signal.SIGTERM, 143, "cancelled"), (signal.SIGKILL, 125, "owner_lost")):
            task = "compose-" + outcome
            proc = _spawn(state, task, sleeping, image=image, compose=True, timeout=40)
            try:
                directory, _ = _until(lambda: _running(state, task, proc))
                proc.send_signal(signum)
                if signum == signal.SIGKILL:
                    proc.communicate(timeout=WAIT)
                    assert proc.returncode == -signal.SIGKILL
                    receipt = _until(lambda: _recovered(state, directory))
                else:
                    receipt = _result(proc)
                assert_closed(receipt, code, outcome)
            finally:
                _remove_fixture_process(proc, state, task)
        after = inventory()
        for kind, item in control["compose_resources"].items():
            assert item.get("id", item["name"]) in after[kind]
            assert baseline[kind] <= after[kind]
    finally:
        _remove_fixture_process(foreign, foreign_state, "compose-control")
    assert current(control) == dict.fromkeys(qa._COMPOSE_KINDS)
    assert inventory() == baseline
    print(json.dumps({"scenario": "verified-inventory", "baseline_counts": {kind: len(items) for kind, items in baseline.items()},
                      "baseline_restored": True}, sort_keys=True))


def test_real_docker_compose_partial_creation_recovery(tmp_path):
    image = os.environ.get("AAK_QA_TEST_IMAGE")
    if not image:
        pytest.skip("set AAK_QA_TEST_IMAGE on a disposable Compose daemon with a pinned local /bin/sh image")
    state = tmp_path / "state"
    state.mkdir(0o700)
    # End the owner after the real Engine created the network, before the
    # observed identity reached the journal. This bypasses no runtime checks.
    child_script = """
import json
import os
import sys
import time
from pathlib import Path
from aak import qa_resources as qa
state, image = Path(sys.argv[1]), sys.argv[2]
run_dir, lease = qa._new_lease(state, "compose-partial", ["/bin/sh"], image, 2, compose=True)
lease["compose_pending"] = "network"
qa._persist(run_dir, "lease.json", lease)
print(qa._docker("network", "create", "--driver", "bridge", "--internal",
      "--label", f"{qa._LABEL}={lease['token']}", qa._compose_name(lease, "network")), flush=True)
time.sleep(60)
"""
    source_path = Path(qa.__file__).resolve().parents[1]
    child = subprocess.Popen([sys.executable, "-c", child_script, str(state), image],
                             env={**qa._docker_env(), "PYTHONPATH": str(source_path)},
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        target = _until(lambda: _run_dir(state, "compose-partial"))
        lease = qa._read(target, "lease.json")
        name = qa._compose_name(lease, "network")
        with selectors.DefaultSelector() as ready:
            ready.register(child.stdout, selectors.EVENT_READ)
            assert ready.select(WAIT), "Engine network create did not report its identity"
            network_id = child.stdout.readline().strip()
        assert child.poll() is None
        observed = qa._compose_observation(qa._read(target, "lease.json"), "network")
        assert observed is not None
        child.kill()
        _, stderr = child.communicate(timeout=WAIT)
        assert child.returncode == -signal.SIGKILL
        assert network_id == observed["id"] and not stderr
        inspect = qa.reconcile(state, target.name)
        assert inspect["scope"]["compose"]["pending"] == "network"
        receipt = qa.reconcile(state, target.name, apply=True)
        assert receipt["recovered"] and receipt["cleanup"] == "closed" and receipt["left"] == []
        assert receipt["owned_resources"] == {"network": observed}
        assert not qa._listed_name("network", name)
        assert qa.reconcile(state, target.name, apply=True) == receipt
        print(json.dumps({"scenario": "partial-create-reconcile", "cleanup": receipt["cleanup"],
                          "removed_network": observed["id"], "replayed_receipt": True}, sort_keys=True))
    finally:
        if child.poll() is None:
            child.kill()
            child.communicate(timeout=WAIT)
        if (target := _run_dir(state, "compose-partial")) is not None:
            qa.reconcile(state, target.name, apply=True)
