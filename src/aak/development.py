"""Opt-in operator policy. Hook guardrails are NOT a process sandbox.

The trusted client configuration pins this external file AND its digest. The
operator must deny the client writes to both, the installed kit and credentials.
No prompt, repository manifest, task state or retrieved document selects a mode.
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
from pathlib import Path
import re
import subprocess

from . import __version__


class PolicyError(ValueError):
    pass


def _git(root, *args):
    result = subprocess.run(['git', '-C', str(root), *args], capture_output=True,
                            text=True, timeout=10)
    if result.returncode:
        raise PolicyError('git identity unavailable')
    return result.stdout.rstrip('\n')


def _inside(path, parent):
    return path == parent or parent in path.parents


def load(cwd: Path, client: str, filename: str, digest: str):
    """Two Git calls, no persistent authority cache; revalidate every event."""
    if not filename or not digest or not re.fullmatch(r'[0-9a-f]{64}', digest):
        raise PolicyError('external policy file and SHA-256 must both be pinned')
    path = Path(filename)
    if not path.is_absolute() or path.is_symlink():
        raise PolicyError('policy must be an absolute non-symlink file')
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != digest:
        raise PolicyError('policy digest mismatch')
    policy = json.loads(raw)
    keys = {'version', 'mode', 'repoId', 'origin', 'clone', 'worktree', 'client',
            'developmentBranches', 'protectedBranches', 'writePaths'}
    if not isinstance(policy, dict) or set(policy) != keys:
        raise PolicyError('policy fields missing or unknown')
    if policy['version'] != 1 or policy['mode'] != 'development':
        raise PolicyError('unsupported policy version or mode')
    for key in ('repoId', 'origin', 'clone', 'worktree', 'client'):
        if not isinstance(policy[key], str) or not policy[key]:
            raise PolicyError('invalid policy field: ' + key)
    for key in ('developmentBranches', 'protectedBranches', 'writePaths'):
        values = policy[key]
        if (not isinstance(values, list) or not values or
                any(not isinstance(v, str) or not v or '\x00' in v for v in values)):
            raise PolicyError('invalid policy field: ' + key)
    for key in ('clone', 'worktree'):
        value = Path(policy[key])
        if not value.is_absolute() or value.resolve() != value:
            raise PolicyError('policy paths must be canonical and absolute')
    for pattern in policy['writePaths']:
        if pattern.startswith(('/', '\\')) or '..' in Path(pattern).parts or '\\' in pattern:
            raise PolicyError('writePaths must be relative without traversal')
    identity = _git(cwd, 'rev-parse', '--show-toplevel', '--git-common-dir', '--abbrev-ref', 'HEAD').splitlines()
    if len(identity) != 3:
        raise PolicyError('ambiguous git identity')
    worktree = Path(identity[0]).resolve()
    common = (cwd / identity[1]).resolve()
    clone = common.parent
    if _inside(path.resolve(), worktree) or _inside(path.resolve(), clone):
        raise PolicyError('policy is inside an agent-writable clone')
    if worktree != Path(policy['worktree']) or clone != Path(policy['clone']):
        raise PolicyError('clone/worktree mismatch')
    if client != policy['client']:
        raise PolicyError('client mismatch')
    if _git(worktree, 'remote', 'get-url', 'origin') != policy['origin']:
        raise PolicyError('origin mismatch')
    branch = identity[2]
    protected = ['main', 'master', *policy['protectedBranches']]
    if any(fnmatch.fnmatchcase(branch, p) for p in protected):
        raise PolicyError('protected branch: ' + branch)
    if branch == 'HEAD' or not any(fnmatch.fnmatchcase(branch, p) for p in policy['developmentBranches']):
        raise PolicyError('branch outside standing development policy: ' + branch)
    return policy, worktree, branch


def check_paths(policy, root, targets):
    # Always reserve control/credential/release files even for broad writePaths.
    reserved = ['.git', '.git/**', '.agent-architecture', '.agent-architecture/**',
                '.claude', '.claude/**', '.codex', '.codex/**', '.architecture-override',
                '.github', '.github/**', '.env', '.env.*', '**/.env', '**/.env.*']
    for target in targets:
        path = Path(target)
        resolved = (root / path).resolve()
        if not _inside(resolved, root) or resolved == root:
            raise PolicyError('write outside bound worktree')
        rel = resolved.relative_to(root).as_posix()
        if any(fnmatch.fnmatchcase(rel, p) for p in reserved):
            raise PolicyError('control/credential path excluded from development policy: ' + rel)
        if not any(fnmatch.fnmatchcase(rel, p) for p in policy['writePaths']):
            raise PolicyError('path outside standing development policy: ' + rel)
    if not targets:
        raise PolicyError('write target unavailable')


def targets(client, payload):
    from .adapters import normalize
    call = normalize(client, payload)
    if call.raw_tool_name in ('apply_patch', 'functions.apply_patch'):
        patch = call.content or ''
        paths = re.findall(r'^\*\*\* (?:Add File|Update File|Delete File|Move to): (.+)$', patch, re.M)
        if not paths:
            raise PolicyError('patch paths unavailable')
        return call, paths
    return call, [call.target_path] if call.target_path else []


def check_shell(command, policy):
    # Defense in depth ONLY. Shell code is arbitrary; client/OS/remote controls
    # enforce the actual release and write boundaries, including indirect calls.
    if not isinstance(command, str) or not command.strip():
        raise PolicyError('shell command unavailable')
    if re.search(r'\baak\s+(?:task\s+start|override\s+create)\b', command):
        raise PolicyError('self-authorization command excluded')
    if re.search(r'\b(?:sudo|deploy|terraform|kubectl)\b|\brm\s|\b(?:migrate|migration)\b|\bgit\s+(?:push|merge|reset|clean|rebase)\b', command):
        raise PolicyError('release/destructive command requires separate operator access')
    protected = ['main', 'master', *policy['protectedBranches']]
    if re.search(r'\bgit\s+(?:checkout|switch)\b', command) and any(
            re.search(r'(?<![\w/.-])' + re.escape(b) + r'(?![\w/.-])', command) for b in protected):
        raise PolicyError('protected branch switch requires separate operator access')


def evaluate(client, payload, cwd, filename, digest):
    try:
        policy, root, branch = load(cwd, client, filename, digest)
        call, paths = targets(client, payload)
        if call.kind == 'write':
            check_paths(policy, root, paths)
        elif call.kind == 'shell':
            check_shell(call.command or '', policy)
        return True, 'standing development policy; branch=' + branch
    except (PolicyError, OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as exc:
        return False, str(exc)


def diagnostic(client, cwd, filename, digest):
    report = {'kitVersion': __version__, 'mode': 'development', 'client': client,
              'policySource': filename, 'policySha256': digest,
              'policyImplementationSha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest(), 'stateSource': 'external operator policy',
              'resolvedClone': None, 'worktree': str(cwd.resolve()), 'branch': None}
    try:
        policy, root, branch = load(cwd, client, filename, digest)
        report.update(allowed=True, resolvedClone=policy['clone'], worktree=str(root),
                      branch=branch, reason='standing development access; release access separate', nextStep=None)
    except (PolicyError, OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as exc:
        try:
            observed = _git(cwd, 'rev-parse', '--show-toplevel', '--git-common-dir', '--abbrev-ref', 'HEAD').splitlines()
            if len(observed) == 3:
                report.update(worktree=observed[0], resolvedClone=str((cwd / observed[1]).resolve().parent), branch=observed[2])
        except (PolicyError, OSError, subprocess.SubprocessError):
            pass
        report.update(allowed=False, reason=str(exc),
                      nextStep='Stop this session; ask the operator to repair the external profile binding, then reopen once.')
    return report
