"""Actual disposable subprocesses, with an opt-in local Docker proof."""
from __future__ import annotations

import json
import os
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


def _spawn(state, task, command, *, timeout=30, image=None):
    options = ["--image", image] if image else []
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
        _until(lambda: _run_dir(state, "first"))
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


def _running(state, task):
    run_dir = _run_dir(state, task)
    if run_dir is None:
        return None
    identity = json.loads((run_dir / "lease.json").read_text()).get("container_id")
    if identity and qa._inspect_container(identity)["State"]["Running"]:
        return run_dir, identity
    return None


def test_real_docker_exit_timeout_cancel_owner_loss_preserve_control(tmp_path):
    image = os.environ.get("AAK_QA_TEST_IMAGE")
    if not image:
        pytest.skip("set AAK_QA_TEST_IMAGE to an approved local immutable image with /bin/sh")
    state, foreign_state = tmp_path / "state", tmp_path / "foreign-state"
    command = ["/bin/sh", "-c", "printf 'fixture ready\\n'; exec sleep 90"]
    before = set(qa._docker("container", "ls", "--all", "--no-trunc", "--format", "{{.ID}}").splitlines())
    foreign = _spawn(foreign_state, "control", command, image=image, timeout=90)
    try:
        _, control_id = _until(lambda: _running(foreign_state, "control"))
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
                directory, identity = _until(lambda: _running(state, task))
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
