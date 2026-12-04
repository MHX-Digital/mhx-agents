"""Synthetic repositories only. A policy file is never a sandbox."""
import hashlib
import json
import subprocess
from pathlib import Path

import pytest

from aak.development import diagnostic, evaluate
from aak.guard import evaluate_diff, evaluate_precommit, diff_paths
from aak.verify import run_verify


MANIFEST = '''schemaVersion: "1.0"
repoId: "example/widget"
tier: 1
defaultBranch: main
kitVersion: "1.0.0"
sourceRoots: [src]
protectedDomains: [src]
generatedPaths: []
'''


def git(root, *args):
    return subprocess.check_output(['git', '-C', str(root), *args], text=True).strip()


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    repo = tmp_path/'checkout'; repo.mkdir()
    git(repo, 'init', '-q', '-b', 'dev/one')
    git(repo, 'config', 'user.name', 'Example')
    git(repo, 'config', 'user.email', 'example@example.invalid')
    git(repo, 'config', 'commit.gpgsign', 'false')
    git(repo, 'remote', 'add', 'origin', 'https://example.invalid/widget.git')
    (repo/'.agent-architecture').mkdir()
    (repo/'.agent-architecture/project.yaml').write_text(MANIFEST)
    (repo/'src').mkdir(); (repo/'src/existing file.py').write_text('VALUE = 1\n')
    git(repo, 'add', '.'); git(repo, 'commit', '-qm', 'Synthetic baseline')
    state = tmp_path/'state'; state.mkdir(); monkeypatch.setenv('AAK_STATE_ROOT', str(state))
    policy = {'version':1, 'mode':'development', 'repoId':'example/widget',
              'origin':'https://example.invalid/widget.git', 'clone':str(repo),
              'worktree':str(repo), 'client':'codex', 'developmentBranches':['dev/*'],
              'protectedBranches':['release/*'], 'writePaths':['src/**','tests/**']}
    file = tmp_path/'operator'/'policy.json'; file.parent.mkdir(); file.write_text(json.dumps(policy))
    return repo, file, policy


def save(file, policy):
    file.write_text(json.dumps(policy)); return hashlib.sha256(file.read_bytes()).hexdigest()


def event(path, kind='Write'):
    return {'tool_name':kind, 'tool_input':{'file_path':str(path), 'content':'test'}}


def test_two_tasks_reopen_without_decision_and_commit(fixture):
    repo, file, p = fixture; sha = save(file,p)
    for task in ['one','two']:
        git(repo,'switch','-q','-c','dev/'+task+'-task')
        target=repo/'src'/f'{task}.py'
        allowed, reason=evaluate('codex',event(target),repo,str(file),sha)
        assert allowed,reason
        target.write_text('VALUE = 2\n'); git(repo,'add','src')
        git(repo,'commit','-qm',f'Synthetic task {task}')
        assert diagnostic('codex',repo,str(file),sha)['allowed']
    assert not (file.parent.parent/'state/decisions').exists()


@pytest.mark.parametrize('change,reason',[
    ({'version':2},'version'),({'mode':'strict'},'version'),({'client':'claude'},'client'),
    ({'worktree':'/nonexistent/example'},'worktree'),({'clone':'/nonexistent/example'},'worktree'),
    ({'origin':'https://example.invalid/other.git'},'origin'),
    ({'developmentBranches':['other/*']},'branch'),({'writePaths':['../*']},'relative'),
    ({'writePaths':[]},'field'),({'developmentBranches':'*'},'field'),
    ({'extra':True},'fields'),({'writePaths':['/etc/*']},'relative')])
def test_invalid_binding_denies(fixture,change,reason):
    repo,file,p=fixture;p.update(change);sha=save(file,p)
    allowed,detail=evaluate('codex',event(repo/'src/new.py'),repo,str(file),sha)
    assert not allowed and reason in detail


@pytest.mark.parametrize('value',['main','master','release/one','other/task'])
def test_branch_boundaries(fixture,value):
    repo,file,p=fixture;sha=save(file,p);git(repo,'switch','-q','-c',value)
    assert not evaluate('codex',event(repo/'src/new.py'),repo,str(file),sha)[0]


def test_policy_inside_checkout_and_symlink_and_digest_change(fixture):
    repo,file,p=fixture;sha=save(file,p)
    inside=repo/'policy.json';inside.write_bytes(file.read_bytes())
    assert not evaluate('codex',event(repo/'src/new.py'),repo,str(inside),sha)[0]
    link=file.parent/'alias';link.symlink_to(file)
    assert not evaluate('codex',event(repo/'src/new.py'),repo,str(link),sha)[0]
    file.write_text('{}')
    assert not evaluate('codex',event(repo/'src/new.py'),repo,str(file),sha)[0]


def test_missing_malformed_unavailable_configuration(fixture):
    repo,file,p=fixture;sha=save(file,p)
    for name,digest in [(None,sha),(str(file),None),(str(file),'bad')]:
        assert not evaluate('codex',event(repo/'src/new.py'),repo,name,digest)[0]
    file.unlink();assert not evaluate('codex',event(repo/'src/new.py'),repo,str(file),sha)[0]
    file.write_text('[');sha=hashlib.sha256(file.read_bytes()).hexdigest()
    assert not evaluate('codex',event(repo/'src/new.py'),repo,str(file),sha)[0]


@pytest.mark.parametrize('path',['../outside.py','.codex/config.toml','.claude/settings.json',
    '.agent-architecture/project.yaml','.git/config','.env','src/../../outside.py','release/deploy.sh'])
def test_excluded_paths_and_traversal(fixture,path):
    repo,file,p=fixture;p['writePaths']=['**'];sha=save(file,p)
    if path=='release/deploy.sh':p['writePaths']=['src/**'];sha=save(file,p)
    assert not evaluate('codex',event(repo/path),repo,str(file),sha)[0]


def test_symlink_escape_and_multiple_patch_paths(fixture,tmp_path):
    repo,file,p=fixture;sha=save(file,p);(repo/'src/link').symlink_to(tmp_path,target_is_directory=True)
    assert not evaluate('codex',event(repo/'src/link/out.py'),repo,str(file),sha)[0]
    patch='*** Begin Patch\n*** Update File: src/existing file.py\n@@\n-VALUE = 1\n+VALUE = 2\n*** Add File: forbidden.py\n+x\n*** End Patch'
    assert not evaluate('codex',{'tool_name':'apply_patch','tool_input':{'command':patch}},repo,str(file),sha)[0]
    moved=patch.replace('*** Add File: forbidden.py','*** Move to: forbidden.py')
    assert not evaluate('codex',{'tool_name':'apply_patch','tool_input':moved},repo,str(file),sha)[0]


def test_worktrees_do_not_inherit_authority(fixture,tmp_path):
    repo,file,p=fixture;sha=save(file,p);other=tmp_path/'other'
    git(repo,'worktree','add','-qb','dev/other',str(other))
    assert not evaluate('codex',event(other/'src/new.py'),other,str(file),sha)[0]
    p['worktree']=str(other);sha=save(file,p)
    assert evaluate('codex',event(other/'src/new.py'),other,str(file),sha)[0]
    assert not evaluate('codex',event(repo/'src/new.py'),repo,str(file),sha)[0]


@pytest.mark.parametrize('command',['git push origin main','git merge dev/one','rm -rf src','sudo deploy','aak task start','git switch main'])
def test_obvious_release_commands_denied_as_defense_in_depth(fixture,command):
    repo,file,p=fixture;sha=save(file,p)
    assert not evaluate('codex',{'tool_name':'exec_command','tool_input':{'command':command}},repo,str(file),sha)[0]


def test_strict_default_still_requires_decision(fixture):
    repo,_,_=fixture;(repo/'src/new.py').write_text('x=1\n');git(repo,'add','src')
    assert not evaluate_precommit(repo).allowed


@pytest.mark.parametrize('operation',['modified','added','deleted','renamed'])
def test_committed_diff_never_depends_on_index(fixture,operation):
    repo,file,p=fixture;base=git(repo,'rev-parse','HEAD');old=repo/'src/existing file.py'
    if operation=='modified':old.write_text('VALUE = 9\n')
    elif operation=='added':(repo/'src/added file.py').write_text('VALUE = 9\n')
    elif operation=='deleted':old.unlink()
    else:git(repo,'mv','src/existing file.py','src/renamed file.py')
    git(repo,'add','-A');git(repo,'commit','-qm',operation);head=git(repo,'rev-parse','HEAD')
    assert not git(repo,'status','--porcelain')
    assert not evaluate_diff(repo,base,head).allowed
    sha=save(file,p)
    assert evaluate_diff(repo,base,head,policy_file=str(file),policy_sha256=sha).allowed
    paths=diff_paths(repo,base=base,head=head)
    assert all(' ' in path for path in paths)
    if operation=='renamed':assert len(paths)==2
    assert not git(repo,'diff','--cached','--name-only')


@pytest.mark.parametrize('base,head',[('missing','HEAD'),('HEAD','missing'),('', 'HEAD'),(None,'HEAD'),('HEAD',None),('--all','HEAD'),('HEAD','--all')])
def test_invalid_refs_fail_closed(fixture,base,head):
    repo,_,_=fixture
    assert not evaluate_diff(repo,base,head).allowed


def test_allowed_unprotected_change_and_prohibited_rename(fixture):
    repo,_,_=fixture;base=git(repo,'rev-parse','HEAD')
    (repo/'notes.txt').write_text('synthetic\n');git(repo,'add','.');git(repo,'commit','-qm','Allowed')
    assert evaluate_diff(repo,base,'HEAD').allowed
    git(repo,'mv','src/existing file.py','elsewhere.py');git(repo,'commit','-qm','Move out of protected domain')
    assert not evaluate_diff(repo,base,'HEAD').allowed


def test_cli_contract_and_single_actionable_diagnostic(fixture):
    repo,file,p=fixture;sha=save(file,p)
    d=diagnostic('codex',repo,str(file),sha)
    assert d['allowed'] and d['branch']=='dev/one' and d['resolvedClone']==str(repo)
    d=diagnostic('claude',repo,str(file),sha)
    assert not d['allowed'] and d['reason']=='client mismatch' and d['nextStep'].count('operator')==1
    checks,code=run_verify(repo,None,False,base='HEAD',head='missing')
    assert code==1 and not next(c for c in checks if c.name=='scope-verification').passed


def test_consumer_template_has_explicit_refs_and_no_index_reconstruction():
    text=Path('ci/github/architecture-gate.yml').read_text()
    assert 'add --intent-to-add' not in text
    assert 'github.event.pull_request.base.sha' in text
    assert 'github.event.pull_request.head.sha' in text
    assert '--base "$PR_BASE" --head "$PR_HEAD"' in text


def test_native_command_contracts_pre_post_staged_and_startup(fixture):
    import os
    import sys
    repo,file,p=fixture;sha=save(file,p)
    flags=['--policy-file',str(file),'--policy-sha256',sha]
    env={**os.environ,'PYTHONPATH':str(Path(__file__).resolve().parents[1]/'src')}
    payload=json.dumps({'cwd':str(repo),**event(repo/'src/new.py')})
    def cli(*args,stdin=None):
        return subprocess.run([sys.executable,'-m','aak',*args],input=stdin,capture_output=True,text=True,cwd=repo,env=env)
    assert cli('guard','pretool','--client','codex',*flags,stdin=payload).returncode==0
    assert cli('guard','posttool','--client','codex',*flags,stdin=payload).returncode==0
    (repo/'src/new.py').write_text('VALUE = 1\n');git(repo,'add','src')
    assert cli('guard','precommit','--client','codex',*flags).returncode==0
    assert cli('verify','--staged',*flags).returncode==0
    started=cli('hook','session-start','--client','codex',*flags,stdin=json.dumps({'cwd':str(repo)}))
    report=json.loads(json.loads(started.stdout)['additionalContext'])
    assert report['mode']=='development' and report['allowed']
    (repo/'outside.py').write_text('VALUE = 1\n')
    denied=cli('guard','posttool','--client','codex',*flags,stdin=payload)
    assert denied.returncode==2 and 'outside standing' in denied.stderr
    git(repo,'add','outside.py')
    assert cli('guard','precommit','--client','codex',*flags).returncode==2


def test_strict_diagnostic_reports_valid_and_expired_state(fixture):
    import os
    import sys
    from aak.decision import create_decision
    from aak.manifest import load_manifest
    repo,_,_=fixture
    env={**os.environ,'PYTHONPATH':str(Path(__file__).resolve().parents[1]/'src')}
    args=[sys.executable,'-m','aak','policy','diagnose','--client','codex']
    def diagnostic_run():
        return subprocess.run(args,cwd=repo,env=env,capture_output=True,text=True)
    p=diagnostic_run();assert p.returncode==2 and 'no active strict decision' in json.loads(p.stdout)['reason']
    create_decision(repo,load_manifest(repo),'codex',['src/existing file.py'],[])
    p=diagnostic_run();assert p.returncode==0 and json.loads(p.stdout)['mode']=='strict'
    create_decision(repo,load_manifest(repo),'codex',['src/existing file.py'],[],ttl_hours=-1)
    p=diagnostic_run();assert p.returncode==2 and 'expired' in json.loads(p.stdout)['reason']
