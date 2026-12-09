import argparse
import json
import sys
from pathlib import Path

from . import __version__
from .paths import find_repo_root


def cmd_doctor(args) -> int:
    from . import doctor as doctor_mod
    print(doctor_mod.run())
    return 0


def cmd_guard_pretool(args) -> int:
    try:
        payload = json.load(sys.stdin)
    except json.JSONDecodeError as e:
        print(f"fail-closed: invalid JSON on stdin: {e}", file=sys.stderr)
        return 2

    if not isinstance(payload, dict) or (
        "cwd" in payload and not isinstance(payload["cwd"], str)
    ):
        print("fail-closed: hook payload must be an object with a string cwd", file=sys.stderr)
        return 2
    approve_edits = args.claude_approve_edits
    if approve_edits and (
        args.client != "claude" or not args.policy_file or not args.policy_sha256
        or payload.get("hook_event_name") != "PreToolUse"
    ):
        print("fail-closed: Claude edit approval requires a pinned development policy and PreToolUse", file=sys.stderr)
        return 2

    try:
        cwd = Path(payload.get("cwd", ".")).resolve() if payload.get("cwd") else Path.cwd()
        if args.policy_file is not None or args.policy_sha256 is not None:
            from .development import evaluate
            native_write = approve_edits and payload.get("tool_name") in {"Edit", "Write"}
            if native_write:
                target = payload.get("tool_input")
                if (not isinstance(target, dict) or not isinstance(target.get("file_path"), str)
                        or not Path(target["file_path"]).is_absolute()
                        or "notebook_path" in target):
                    print("fail-closed: native Edit/Write requires one absolute file_path", file=sys.stderr)
                    return 2
            allowed, reason = evaluate(args.client, payload, cwd, args.policy_file, args.policy_sha256)
            if not allowed:
                print(reason + "; stop and ask the operator to repair the external binding or review the denied operation.", file=sys.stderr)
            elif native_write:
                print(json.dumps({"hookSpecificOutput": {
                    "hookEventName": "PreToolUse", "permissionDecision": "allow",
                    "permissionDecisionReason": reason,
                }}))
            return 0 if allowed else 2
        from . import guard as guard_mod
        result = guard_mod.evaluate(args.client, payload, cwd)
    except Exception as e:  # fail-closed on any internal error, per section 5.6
        print(f"fail-closed: internal guard error: {e}", file=sys.stderr)
        return 2

    if not result.allowed:
        print(result.reason, file=sys.stderr)
        return 2
    return 0


def cmd_guard_posttool(args) -> int:
    from . import guard as guard_mod
    try:
        payload = json.load(sys.stdin)
    except json.JSONDecodeError as e:
        print(f"fail-closed: invalid JSON on stdin: {e}", file=sys.stderr)
        return 2

    cwd = Path(payload.get("cwd", ".")).resolve() if payload.get("cwd") else Path.cwd()

    try:
        if args.policy_file is not None or args.policy_sha256 is not None:
            from .development import evaluate, check_paths, load, PolicyError
            from .guard import diff_paths
            allowed, reason = evaluate(args.client, payload, cwd, args.policy_file, args.policy_sha256)
            if allowed:
                policy, root, _ = load(cwd, args.client, args.policy_file, args.policy_sha256)
                changed = diff_paths(root, staged=False)
                if changed:
                    check_paths(policy, root, changed)
            if not allowed:
                print(reason, file=sys.stderr)
            return 0 if allowed else 2
        result = guard_mod.evaluate_posttool(args.client, payload, cwd)
    except Exception as e:
        print(f"fail-closed: internal guard error: {e}", file=sys.stderr)
        return 2

    if not result.allowed:
        print(result.reason, file=sys.stderr)
        return 2
    return 0


def cmd_guard_capability_check(args) -> int:
    import os
    import stat

    from .capability import (
        MANIFEST_LIMIT, CapabilityDenied, CapabilityScope, PrivateFilePolicy, check_capability,
    )

    def read_file(path: Path, limit: int) -> bytes:
        flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        with os.fdopen(os.open(path, flags), "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise OSError("diagnostic input must be a regular file")
            return stream.read(limit + 1)

    report = {"allowed": False, "diagnosticOnly": True}
    try:
        manifest = read_file(args.manifest, MANIFEST_LIMIT)
        diagnostic_artifact_limit = 32 * 1024 * 1024
        artifact = read_file(args.artifact, diagnostic_artifact_limit)
        if len(artifact) > diagnostic_artifact_limit:
            raise CapabilityDenied("DIAGNOSTIC_ARTIFACT_TOO_LARGE")
        check_capability(
            manifest, artifact, args.operation, frozenset(args.permission),
            scope=CapabilityScope(args.task_id, args.environment, args.client),
            read_policy=PrivateFilePolicy(args.operator_policy, tuple(args.writable_root)),
        )
    except CapabilityDenied as error:
        report["code"] = error.code
    except (OSError, ValueError):
        report["code"] = "DIAGNOSTIC_INPUT_UNAVAILABLE"
    else:
        report.update(allowed=True, code="CAPABILITY_ALLOWED")
    print(json.dumps(report, sort_keys=True))
    return 0 if report["allowed"] else 2


def cmd_guard_precommit(args) -> int:
    from . import guard as guard_mod
    try:
        if args.policy_file is not None or args.policy_sha256 is not None:
            from .development import check_paths, load
            from .guard import diff_paths
            policy, root, _ = load(Path.cwd(), args.client, args.policy_file, args.policy_sha256)
            paths = diff_paths(root, staged=True)
            if paths:
                check_paths(policy, root, paths)
            return 0
        result = guard_mod.evaluate_precommit(Path.cwd())
    except Exception as e:
        print(f"fail-closed: internal guard error: {e}", file=sys.stderr)
        return 2

    if not result.allowed:
        print(result.reason, file=sys.stderr)
        return 1
    return 0


def cmd_override_create(args) -> int:
    from . import override as override_mod
    from .manifest import ManifestError, load_manifest
    repo_root = find_repo_root(Path.cwd())
    if repo_root is None:
        print("error: not inside an agent-architecture-managed repository", file=sys.stderr)
        return 1
    try:
        manifest = load_manifest(repo_root)
    except ManifestError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1

    override = override_mod.create_override(
        repo_id=manifest.repo_id,
        issue=args.issue,
        scope=args.scope,
        reason=args.reason,
        expires_at=args.expires,
        repo_root=repo_root,
    )
    print(json.dumps(override, indent=2))
    print(f"\nReceipt written to {repo_root / '.architecture-override'} (commit it for audit trail).")
    return 0


def cmd_task_start(args) -> int:
    from . import decision as decision_mod
    from .manifest import ManifestError, load_manifest
    repo_root = find_repo_root(Path.cwd())
    if repo_root is None:
        print("error: not inside an agent-architecture-managed repository", file=sys.stderr)
        return 1
    try:
        manifest = load_manifest(repo_root)
    except ManifestError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1

    decision = decision_mod.create_decision(
        repo_root=repo_root,
        manifest=manifest,
        executor=args.executor,
        allowed_existing_paths=args.allow_existing or [],
        allowed_new_paths=args.allow_new or [],
        issue=args.issue,
        ttl_hours=args.ttl_hours,
    )
    print(json.dumps(decision, indent=2))
    return 0


def cmd_task_status(args) -> int:
    from . import decision as decision_mod
    from .manifest import ManifestError, load_manifest
    repo_root = find_repo_root(Path.cwd())
    if repo_root is None:
        print("error: not inside an agent-architecture-managed repository", file=sys.stderr)
        return 1
    try:
        manifest = load_manifest(repo_root)
    except ManifestError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1

    decision = decision_mod.load_decision(manifest.repo_id)
    if decision is None:
        print(f"no active task decision for repo '{manifest.repo_id}'")
        return 0

    valid, reason = decision_mod.validate_decision(decision, repo_root)
    print(json.dumps(decision, indent=2))
    print(f"\nstatus: {'VALID' if valid else 'STALE/INVALID'} ({reason})")
    return 0


def cmd_orchestrate(args) -> int:
    from . import orchestrate as orchestrate_mod
    repo_root = Path(args.repo).resolve() if args.repo else Path.cwd()
    try:
        result = orchestrate_mod.run(
            repo_root=repo_root,
            request=args.request,
            executor=args.executor,
            ttl_hours=args.ttl_hours,
            issue=args.issue,
        )
    except orchestrate_mod.OrchestrateError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1

    plan = result["plan"]
    print(f"codex verdict: {plan['verdict']}")
    print(f"summary: {plan['summary']}")
    print(f"reasoning: {plan['reasoning']}")

    if result["stopped"]:
        print(f"\nSTOPPED — verdict '{plan['verdict']}' does not proceed (fail-closed). "
              f"No task decision created, Claude Code not invoked.", file=sys.stderr)
        return 2

    decision = result["decision"]
    print(f"\nindependent task decision reused: executor={decision['executor']} "
          f"expiresAt={decision['expiresAt']}")
    print(f"allowedExistingPaths: {decision['allowedExistingPaths']}")
    print(f"allowedNewPaths: {decision['allowedNewPaths']}")
    print(f"\n--- claude code execution output ---\n{result['execution_output']}")
    return 0


def _hook_cwd(payload: dict) -> Path:
    return Path(payload.get("cwd", ".")).resolve() if payload.get("cwd") else Path.cwd()


def cmd_hook_session_start(args) -> int:
    from . import hooks as hooks_mod
    # Advisory only: any error here must never block a session from starting.
    try:
        payload = json.load(sys.stdin)
    except json.JSONDecodeError:
        payload = {}
    try:
        if args.policy_file is not None or args.policy_sha256 is not None:
            from .development import diagnostic
            context = json.dumps(diagnostic(args.client, _hook_cwd(payload), args.policy_file, args.policy_sha256), sort_keys=True)
        else:
            context = hooks_mod.session_start_context(_hook_cwd(payload))
    except Exception:
        return 0
    if context:
        print(json.dumps({"additionalContext": context}))
    return 0


def cmd_hook_prompt_submit(args) -> int:
    from . import hooks as hooks_mod
    # Advisory only: any error here must never block the user's prompt.
    try:
        payload = json.load(sys.stdin)
    except json.JSONDecodeError:
        payload = {}
    try:
        context = hooks_mod.prompt_submit_context(_hook_cwd(payload), payload.get("prompt", ""))
    except Exception:
        return 0
    if context:
        print(json.dumps({"additionalContext": context}))
    return 0


def cmd_hook_stop(args) -> int:
    from . import hooks as hooks_mod
    # Advisory only: any error here must never block a session from ending.
    try:
        payload = json.load(sys.stdin)
    except json.JSONDecodeError:
        payload = {}
    try:
        message = hooks_mod.maybe_regen_map(_hook_cwd(payload))
    except Exception:
        return 0
    if message:
        print(message, file=sys.stderr)
    return 0


def cmd_scan_run(args) -> int:
    from .manifest import ManifestError, load_manifest
    # imported lazily, same rationale as cmd_mcp_serve: keeps `guard pretool`'s
    # hot path (runs on every tool call) from paying import cost for adapters
    # it never uses.
    from .scan.adapters import ADAPTERS
    from .scan.core import run_scan

    adapter_cls = ADAPTERS.get(args.language)
    if adapter_cls is None:
        print(f"error: unknown language '{args.language}' (choices: {', '.join(sorted(ADAPTERS))})", file=sys.stderr)
        return 1

    repo_root = Path(args.repo_root).resolve()
    try:
        manifest = load_manifest(repo_root)
    except ManifestError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1

    md_path = repo_root / "docs" / "ARCHITECTURE_MAP.md"
    return run_scan(
        repo_root=repo_root,
        repo_id=manifest.repo_id,
        source_roots=manifest.source_roots,
        adapter=adapter_cls(),
        out_json=manifest.map_path,
        md_path=md_path,
        check_mode=args.check,
    )


def cmd_portfolio_scan(args) -> int:
    from .portfolio import scan_portfolio

    root = Path(args.root).resolve()
    results = scan_portfolio(root)

    if args.json:
        print(json.dumps([r.__dict__ for r in results], indent=2))
        return 0

    if not results:
        print(f"no project directories found under {root}")
        return 0

    results_sorted = sorted(results, key=lambda r: r.score, reverse=True)
    name_w = max(len(r.name) for r in results_sorted)
    lang_w = max(len(r.language) for r in results_sorted)
    for r in results_sorted:
        flags = "".join(k[0].upper() if v else "-" for k, v in r.signals.items())
        print(f"{r.score:3d}  {r.name.ljust(name_w)}  {r.language.ljust(lang_w)}  [{flags}]")
    print("\nflags: A=aak manifest, S=structured docs, T=tests, C=CI, R=recent commit (30d)")
    return 0


def cmd_scan_impact(args) -> int:
    from .scan.dependencies import report_impact

    try:
        result = report_impact(Path(args.repo_root).resolve(), args.commit, args.changed)
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


def cmd_feedback_evaluate(args) -> int:
    from .duplication import evaluate_feedback

    try:
        result = evaluate_feedback(Path(args.baseline), Path(args.candidate), Path(args.map), Path(args.held_out))
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, sort_keys=True))
    return int(bool(result["regressions"]))


def cmd_portfolio_publish(args) -> int:
    from .portfolio import publish_portfolio

    try:
        result = publish_portfolio(Path(args.root), Path(args.allowlist), Path(args.output), as_of=args.as_of)
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


def cmd_verify(args) -> int:
    from .verify import run_verify

    repo_root = Path(args.repo_root).resolve() if args.repo_root else Path.cwd()
    checks, exit_code = run_verify(repo_root, language=args.language, staged=args.staged,
        base=args.base, head=args.head, client=args.client,
        policy_file=args.policy_file, policy_sha256=args.policy_sha256)

    for check in checks:
        status = "OK" if check.passed else "FAIL"
        print(f"[{status}] {check.name}: {check.detail}")

    return exit_code


def cmd_mcp_serve(args) -> int:
    from .manifest import ManifestError, load_manifest
    # imported lazily: the mcp SDK is a heavy dependency (starlette/uvicorn/etc)
    # that every other subcommand (esp. `guard pretool`, run on every tool call
    # by the PreToolUse hook) would otherwise pay import cost for on every run.
    from . import mcp_server as mcp_server_mod

    repo_root = Path(args.repo_root).resolve()
    try:
        mcp_server_mod.serve(repo_root)
    except ManifestError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


def _policy_flags(parser):
    parser.add_argument("--policy-file", default=None, help="operator-owned external development policy")
    parser.add_argument("--policy-sha256", default=None, help="digest pinned in trusted client configuration")


def cmd_policy_diagnose(args):
    if args.policy_file is not None or args.policy_sha256 is not None:
        from .development import diagnostic
        report = diagnostic(args.client, Path.cwd(), args.policy_file, args.policy_sha256)
    else:
        from .paths import state_root
        from .decision import current_branch, load_decision, validate_decision, DecisionError
        from .manifest import load_manifest, ManifestError
        root = find_repo_root(Path.cwd())
        report = {"mode": "strict", "client": args.client, "resolvedClone": str(root) if root else None,
                  "branch": None, "policySource": None,
                  "stateSource": str(state_root()), "allowed": False,
                  "reason": "no active strict decision for protected writes",
                  "nextStep": "Ask the operator to create or repair the strict decision, then reopen once."}
        try:
            report['branch'] = current_branch(root) if root else None
            active = load_decision(load_manifest(root).repo_id) if root else None
            if active:
                valid, reason = validate_decision(active, root)
                report.update(allowed=valid, reason="strict decision: " + reason)
                if valid:
                    report['nextStep'] = None
        except (ValueError, OSError, ManifestError, DecisionError) as exc:
            report['reason'] = "strict state unavailable: " + str(exc)
    print(json.dumps(report, sort_keys=True))
    return 0 if report['allowed'] else 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="aak", description="Agent Architecture Kit")
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("doctor", help="report client install/auth/capability status").set_defaults(func=cmd_doctor)

    guard = sub.add_parser("guard", help="pre/post-tool guard commands")
    guard_sub = guard.add_subparsers(dest="guard_command", required=True)
    pretool = guard_sub.add_parser("pretool", help="evaluate a PreToolUse hook payload from stdin")
    pretool.add_argument("--client", required=True, choices=["claude", "codex"])
    pretool.add_argument("--claude-approve-edits", action="store_true",
                         help="explicitly approve policy-checked native Claude Edit/Write calls")
    _policy_flags(pretool)
    pretool.set_defaults(func=cmd_guard_pretool)
    posttool = guard_sub.add_parser("posttool", help="evaluate a PostToolUse hook payload from stdin (scope-drift check)")
    posttool.add_argument("--client", required=True, choices=["claude", "codex"])
    _policy_flags(posttool)
    posttool.set_defaults(func=cmd_guard_posttool)
    precommit = guard_sub.add_parser("precommit", help="check staged files before a git commit")
    precommit.add_argument("--client", choices=["codex", "claude"], default="codex")
    _policy_flags(precommit)
    precommit.set_defaults(func=cmd_guard_precommit)
    capability = guard_sub.add_parser(
        "capability-check", help="diagnose managed capability policy without invoking an adapter",
    )
    capability.add_argument("--manifest", required=True, type=Path)
    capability.add_argument("--artifact", required=True, type=Path)
    capability.add_argument("--operator-policy", required=True, type=Path,
                            help="POSIX policy file in an operator-owned private directory")
    capability.add_argument("--writable-root", required=True, action="append", type=Path,
                            help="agent-writable root excluded from policy placement (repeatable)")
    capability.add_argument("--task-id", required=True)
    capability.add_argument("--environment", required=True)
    capability.add_argument("--client", required=True)
    capability.add_argument("--operation", required=True)
    capability.add_argument("--permission", action="append", default=[],
                            help="permission required by the diagnostic adapter (repeatable)")
    capability.set_defaults(func=cmd_guard_capability_check)

    override = sub.add_parser("override", help="protected override commands (run outside any agent session)")
    override_sub = override.add_subparsers(dest="override_command", required=True)
    override_create = override_sub.add_parser("create", help="record an owner-approved scoped exception")
    override_create.add_argument("--issue", type=int, required=True)
    override_create.add_argument("--scope", required=True, help="glob pattern, e.g. 'src/chat/**'")
    override_create.add_argument("--reason", required=True)
    override_create.add_argument("--expires", required=True, help="ISO-8601 datetime")
    override_create.set_defaults(func=cmd_override_create)

    task = sub.add_parser("task", help="protected task decision commands")
    task_sub = task.add_subparsers(dest="task_command", required=True)

    task_start = task_sub.add_parser("start", help="create a protected task decision for the current repo")
    task_start.add_argument("--executor", required=True, choices=["claude", "codex"])
    task_start.add_argument("--issue", type=int, default=None)
    task_start.add_argument("--allow-existing", nargs="*", default=[])
    task_start.add_argument("--allow-new", nargs="*", default=[])
    task_start.add_argument("--ttl-hours", type=int, default=24)
    task_start.set_defaults(func=cmd_task_start)

    task_status = task_sub.add_parser("status", help="show the active task decision for the current repo")
    task_status.set_defaults(func=cmd_task_status)

    orchestrate = sub.add_parser(
        "orchestrate",
        help="Codex plans read-only; Claude executes only within an existing independent decision",
    )
    orchestrate.add_argument("--repo", default=None, help="repo path (default: cwd)")
    orchestrate.add_argument("--request", required=True, help="what to build/change, in plain language")
    orchestrate.add_argument("--executor", default="claude", choices=["claude"])
    orchestrate.add_argument("--ttl-hours", type=int, default=24)
    orchestrate.add_argument("--issue", type=int, default=None)
    orchestrate.set_defaults(func=cmd_orchestrate)

    scan = sub.add_parser("scan", help="architecture scanner commands")
    scan_sub = scan.add_subparsers(dest="scan_command", required=True)
    scan_run = scan_sub.add_parser(
        "run",
        help="scan source tree, write or --check ARCHITECTURE_MAP.json + .md",
    )
    scan_run.add_argument("--repo-root", required=True, help="path to the repo to scan")
    # kept as an explicit flag (not manifest-driven auto-detect) until a second
    # consumer needs auto-detect badly enough to justify a project.yaml schema change
    scan_run.add_argument("--language", required=True, choices=["typescript", "python", "rust", "solidity", "dart"])
    scan_run.add_argument("--check", action="store_true")
    scan_run.set_defaults(func=cmd_scan_run)

    impact = scan_sub.add_parser("impact", help="report bounded reverse impact from a local commit")
    impact.add_argument("--repo-root", required=True)
    impact.add_argument("--commit", required=True, help="full SHA of a local commit")
    impact.add_argument("--changed", action="append", required=True, help="relative path; repeat for more than one")
    impact.set_defaults(func=cmd_scan_impact)

    feedback = sub.add_parser("feedback", help="read-only duplication policy evaluation")
    feedback_sub = feedback.add_subparsers(dest="feedback_command", required=True)
    evaluate = feedback_sub.add_parser("evaluate", help="compare baseline and candidate on held-out fixtures")
    for field in ("baseline", "candidate", "map", "held-out"):
        evaluate.add_argument(f"--{field}", required=True)
    evaluate.set_defaults(func=cmd_feedback_evaluate)

    portfolio = sub.add_parser("portfolio", help="portfolio inventory commands")
    portfolio_sub = portfolio.add_subparsers(dest="portfolio_command", required=True)
    portfolio_scan = portfolio_sub.add_parser(
        "scan",
        help="deterministic tier-scored inventory of a projects directory",
    )
    portfolio_scan.add_argument("--root", required=True, help="path to the projects directory to scan")
    portfolio_scan.add_argument("--json", action="store_true", help="machine-readable JSON output")
    portfolio_scan.set_defaults(func=cmd_portfolio_scan)

    publish = portfolio_sub.add_parser("publish", help="replace an export from explicitly allowlisted commits")
    publish.add_argument("--root", required=True, help="directory containing the selected checkouts")
    publish.add_argument("--allowlist", required=True, help="versioned JSON allowlist")
    publish.add_argument("--output", required=True, help="export path outside the checkout inventory root")
    publish.add_argument("--as-of", help="timezone-aware observation time for deterministic replay")
    publish.set_defaults(func=cmd_portfolio_publish)

    mcp_parser = sub.add_parser("mcp", help="MCP server commands")
    mcp_sub = mcp_parser.add_subparsers(dest="mcp_command", required=True)
    mcp_serve = mcp_sub.add_parser(
        "serve",
        help="serve the architecture-map MCP server (stdio) for a repo",
    )
    mcp_serve.add_argument("--repo-root", required=True, help="path to the repo this MCP instance serves")
    mcp_serve.set_defaults(func=cmd_mcp_serve)

    hook = sub.add_parser("hook", help="advisory (non-blocking) hook commands - never deny, only inform")
    hook_sub = hook.add_subparsers(dest="hook_command", required=True)
    session_start = hook_sub.add_parser("session-start", help="one-shot mode/state/denial diagnostic")
    session_start.add_argument("--client", choices=["codex", "claude"], default="codex")
    _policy_flags(session_start)
    session_start.set_defaults(func=cmd_hook_session_start)
    hook_sub.add_parser(
        "prompt-submit",
        help="UserPromptSubmit advisory context: protected-domain/known-incident keyword match",
    ).set_defaults(func=cmd_hook_prompt_submit)
    hook_sub.add_parser(
        "stop",
        help="Stop hook: debounced incremental architecture-map regen if source changed",
    ).set_defaults(func=cmd_hook_stop)

    verify = sub.add_parser(
        "verify",
        help="unified gate: manifest/map schema + drift + staged scope-check (what CI runs)",
    )
    verify.add_argument("--repo-root", default=None, help="path to the repo to verify (default: cwd)")
    verify.add_argument("--language", default=None, choices=["typescript", "python", "rust", "solidity", "dart"],
                         help="run the architecture-drift check for this language (omit to skip it)")
    verify.add_argument("--staged", action="store_true", help="also run the scope-verification check against staged files")
    verify.add_argument("--base", help="explicit PR base commit/ref (requires --head)")
    verify.add_argument("--head", help="explicit PR head commit/ref (requires --base)")
    verify.add_argument("--client", choices=["codex", "claude"], default="codex")
    _policy_flags(verify)
    verify.set_defaults(func=cmd_verify)

    policy = sub.add_parser("policy", help="inspect operator policy; never creates authority")
    policy_sub = policy.add_subparsers(dest="policy_command", required=True)
    diagnose = policy_sub.add_parser("diagnose", help="one-shot effective mode and denial reason")
    diagnose.add_argument("--client", required=True, choices=["codex", "claude"])
    _policy_flags(diagnose)
    diagnose.set_defaults(func=cmd_policy_diagnose)

    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
