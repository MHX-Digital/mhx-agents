"""Native approval is explicitly armed and scoped; strict hooks stay neutral."""
import hashlib
import json
import sys
from pathlib import Path

import pytest

from aak.cli import main


@pytest.fixture
def invoke(tmp_path, monkeypatch, capsys):
    from test_development_policy import git
    repo = tmp_path / 'repo'; repo.mkdir()
    git(repo, 'init', '-q', '-b', 'dev/fixture')
    git(repo, 'remote', 'add', 'origin', 'https://example.invalid/widget.git')
    git(repo, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
        '-c', 'commit.gpgsign=false', 'commit', '--allow-empty', '-qm', 'Synthetic baseline')
    policy = {'version': 1, 'mode': 'development', 'repoId': 'example/widget',
              'origin': 'https://example.invalid/widget.git', 'clone': str(repo),
              'worktree': str(repo), 'client': 'claude', 'developmentBranches': ['dev/*'],
              'protectedBranches': ['main', 'test'], 'writePaths': ['src/**']}
    file = tmp_path / 'operator.json'; file.write_text(json.dumps(policy))
    digest = hashlib.sha256(file.read_bytes()).hexdigest()
    monkeypatch.chdir(repo)

    def run(*, enabled=True, event='PreToolUse', tool='Edit', path=None, extra=None, client='claude', bind=True):
        payload = {'cwd': str(repo), 'hook_event_name': event, 'tool_name': tool,
                   'tool_input': {'file_path': str(path or repo / 'src/allowed.py'), 'new_string': 'x'}}
        if tool == 'Bash': payload['tool_input'] = {'command': 'git status'}
        if extra: payload['tool_input'].update(extra)
        from io import StringIO
        monkeypatch.setattr(sys, 'stdin', StringIO(json.dumps(payload)))
        args = ['guard', 'pretool', '--client', client]
        if bind: args += ['--policy-file', str(file), '--policy-sha256', digest]
        if enabled: args += ['--claude-approve-edits']
        code = main(args)
        out = capsys.readouterr()
        return code, out.out, out.err
    return run, repo


@pytest.mark.parametrize('tool', ['Edit', 'Write'])
def test_opted_in_checked_native_path_gets_explicit_approval(invoke, tool):
    run, _ = invoke
    code, stdout, _ = run(tool=tool)
    assert code == 0
    result = json.loads(stdout)['hookSpecificOutput']
    assert result['hookEventName'] == 'PreToolUse' and result['permissionDecision'] == 'allow'


def test_old_development_consumer_stays_neutral(invoke):
    run, _ = invoke
    assert run(enabled=False)[:2] == (0, '')


@pytest.mark.parametrize('tool', ['Read', 'Bash', 'NotebookEdit', 'Unknown'])
def test_no_native_approval_for_other_tool_kinds(invoke, tool):
    run, _ = invoke
    assert run(tool=tool)[:2] == (0, '')


def test_denial_and_invalid_event_never_emit_approval(invoke):
    run, repo = invoke
    assert run(path=repo / 'blocked.py')[:2] == (2, '')
    assert run(event='PostToolUse')[:2] == (2, '')
    assert run(extra={'notebook_path': str(repo / 'other.ipynb')})[:2] == (2, '')
    assert run(client='codex')[:2] == (2, '')
    assert run(bind=False)[:2] == (2, '')


@pytest.mark.parametrize('payload', [[], None, {'cwd': []}, {'cwd': 17}])
def test_malformed_envelope_fails_with_blocking_exit2(monkeypatch, capsys, payload):
    from io import StringIO
    monkeypatch.setattr(sys, 'stdin', StringIO(json.dumps(payload)))
    assert main(['guard', 'pretool', '--client', 'claude']) == 2
    assert capsys.readouterr().out == ''
