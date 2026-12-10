"""Terminal entry points for the same workflow used by the local dashboard."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path

from . import __version__


def _json(value: object) -> None:
    print(json.dumps(value, indent=2, ensure_ascii=False))


def _print_run(state: dict, *, details: bool = False) -> None:
    print(f"Run:       {state['run_id']}")
    print(f"Status:    {state.get('status', 'unknown')}")
    print(f"Attempts:  {state.get('attempt', 0)}")
    print(f"Workspace: {state['worktree_path']}")
    print(f"Branch:    {state['branch']}")
    if state.get("repair"):
        print(f"Repair:    {state['repair']['id']} (round {state['repair']['number']})")
        print("Include --repair-id with this ID on human decisions for this round.")
    if state.get("candidate_tree"):
        print(f"Candidate: {state['candidate_tree']}")
    for label, key in (("Checks", "evaluation"), ("Review", "review")):
        value = state.get(key, {})
        if value:
            print(f"{label + ':':11}{'PASS' if value.get('passed') else 'FAIL'} — {value.get('summary', '')}")
    if state.get("error"):
        from .agents import _safe_error
        print("Error:     " + _safe_error(RuntimeError(state["error"])))
    if state.get("final_commit"):
        print(f"Commit:    {state['final_commit']}")
    from .delivery import delivery_state
    delivery = delivery_state(state)
    print(f"Delivery:  {delivery['label']}")
    print(delivery["detail"])
    print(delivery["policy"])
    for pending in state.get("interrupts", []):
        if pending.get("kind") == "clarification":
            print("\nQuestions:")
            for question in pending.get("questions", []):
                print(f"  - {question}")
            print("Use factory answer with --repo, --run, and --text.")
        elif pending.get("kind") == "review":
            print("\nWaiting for your decision. Inspect with factory review; then approve,")
            print("revise, recheck, or reject. Approval requires the displayed candidate ID.")
        elif pending.get("kind") == "blocked":
            print("\nAutomatic revision budget exhausted. Use factory revise with new")
            print("direction, or factory reject. Approval is unavailable at this stage.")
    if details:
        plan = state.get("plan", {})
        for label, key in (("Acceptance criteria", "acceptance_criteria"), ("Plan", "plan")):
            print(f"\n{label}:")
            for item in plan.get(key, []):
                print(f"  - {item}")
        for check in state.get("evaluation", {}).get("checks", []):
            print(f"\nCheck: {check.get('name')} — exit {check.get('exit_code')}")
            print(check.get("log_excerpt") or check.get("summary", ""))
        if state.get("review", {}).get("findings"):
            print("\nAgent findings:")
            _json(state["review"]["findings"])
        print("\nCandidate diff (may be truncated for large changes):")
        print(state.get("diff") or "No reviewed diff is available yet.")


def _result(state: dict, as_json: bool = False, *, details: bool = False) -> int:
    _json(state) if as_json else _print_run(state, details=details)
    return 1 if state.get("error") else 0


def _repo_run(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--repo", type=Path, required=True, help="Project repository path")
    parser.add_argument("--run", required=True, help="Run ID shown by start or status")
    parser.add_argument("--json", action="store_true", help="Print the full run as JSON")
    parser.add_argument("--repair-id", help="Current repair round ID; required for human decisions on a repaired feature")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="A local software factory using Copilot or ChatGPT through Codex.")
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", required=True)

    setup = commands.add_parser("setup-repo", help="Clone and bind an existing GitHub repository with main and a local specification")
    setup.add_argument("path", type=Path)
    setup.add_argument("--spec", type=Path, required=True, help="UTF-8 project specification file")
    setup.add_argument("--profile", choices=("dotnet", "python"), default="dotnet")
    setup.add_argument("--provider", choices=("copilot", "codex"), default="copilot", help="Subscription provider for this project")
    setup.add_argument("--model", default="", help="Model ID from the selected provider; omit to use its default")
    setup.add_argument("--github-repository", required=True, help="Existing GitHub owner/name with main; clone without initializing product main")

    start = commands.add_parser("start", help="Execute one bounded work item until a human decision is needed")
    start.add_argument("--repo", type=Path, required=True)
    task = start.add_mutually_exclusive_group(required=True)
    task.add_argument("--task")
    task.add_argument("--task-file", type=Path)
    start.add_argument("--worker", choices=("copilot", "codex", "demo"), default=None,
                       help="Defaults to the project's configured provider; explicit values must match")
    start.add_argument("--json", action="store_true")

    status = commands.add_parser("status", help="Inspect saved state without running the agent")
    status.add_argument("--repo", type=Path, required=True)
    status.add_argument("--run")
    status.add_argument("--json", action="store_true")
    _repo_run(commands.add_parser("review", help="Show acceptance criteria, actual checks, findings, and diff"))
    answer = commands.add_parser("answer", help="Answer the analyzer's blocking questions")
    _repo_run(answer)
    answer.add_argument("--text", required=True)
    approve = commands.add_parser("approve", help="Approve the exact reviewed candidate and create a local commit")
    _repo_run(approve)
    approve.add_argument("--candidate", required=True, help="Candidate tree ID printed by review")
    revise = commands.add_parser("revise", help="Request changes and grant a new bounded revision budget")
    _repo_run(revise)
    revise.add_argument("--text", required=True)
    revise.add_argument("--replan", action="store_true", help="Return to analysis before development")
    for name, help_text in (
        ("recheck", "Evaluate and review files edited while awaiting human review"),
        ("reject", "Stop a run waiting for human input"),
        ("resume", "Retry an interrupted or failed stage; never bypass human review"),
        ("integrate", "Disabled: managed products require a human-merged PR into main"),
    ):
        _repo_run(commands.add_parser(name, help=help_text))

    _repo_run(commands.add_parser("prepare-publication", help="Check the GitHub destination and prepare an exact publication proposal; does not publish"))
    publish = commands.add_parser("publish", help="Explicitly authorize the prepared feature branch publication and PR creation; never merge")
    _repo_run(publish)
    publish.add_argument("--authorization", required=True, help="Exact proposal ID from prepare-publication")
    _repo_run(commands.add_parser("refresh-publication", help="Observe GitHub branch/PR status; never push, create, reopen or merge"))
    repair = commands.add_parser("return-to-development", help="Explicitly start a bounded repair on the same open feature PR; reconcile locally, never publish or merge the PR")
    _repo_run(repair)
    repair.add_argument("--text", required=True, help="Human direction; Develop keeps current criteria, Analyze may revise them")
    repair.add_argument("--expected-commit", required=True, help="Exact completed local commit being returned")
    repair.add_argument("--pr", required=True, type=int, help="Existing PR number in the bound repository")
    repair.add_argument("--return-to", choices=("develop", "analyze"), default="develop",
                        help="Develop against current criteria, or Analyze the request and revise criteria first")

    demo = commands.add_parser("demo", help="Run a scripted repair-loop demonstration without contacting a model")
    demo.add_argument("path", type=Path, help="A new empty project path")
    demo.add_argument("--json", action="store_true")
    doctor = commands.add_parser("doctor", help="Check installed runtimes and optionally the selected provider's sign-in")
    doctor.add_argument("--auth", action="store_true", help="Check account authentication through the official SDK")
    doctor.add_argument("--provider", choices=("copilot", "codex"), default="copilot")
    login = commands.add_parser("login", help="Sign into the selected provider using its official device flow")
    login.add_argument("--provider", choices=("copilot", "codex"), default="copilot")
    models = commands.add_parser("models", help="List models offered by the selected provider")
    models.add_argument("--provider", choices=("copilot", "codex"), default="copilot")
    serve = commands.add_parser("serve", help="Start the password-protected local dashboard")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8080)
    serve.add_argument("--data-dir", type=Path, help="Project/state directory; defaults to FACTORY_DATA_DIR or factory-data")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "serve":
            import uvicorn
            from .web import create_app
            app = create_app(args.data_dir)
            print("Local dashboard username: factory")
            if os.environ.get("FACTORY_PASSWORD"):
                print("Use the password supplied in FACTORY_PASSWORD.")
            else:
                print(f"Read your local password from: {app.state.password_path}")
            uvicorn.run(app, host=args.host, port=args.port, log_level="info", access_log=False)
            return 0
        if args.command == "login":
            if args.provider == "codex":
                from .codex_auth import login
            else:
                from .agents import login
            return login()
        if args.command == "models":
            if args.provider == "codex":
                from .codex_auth import list_models
            else:
                from .agents import list_models
            _json(list_models())
            return 0
        if args.command == "doctor":
            checks = {name: shutil.which(name) for name in ("git", "dotnet", "copilot")}
            checks["python"] = sys.executable
            try:
                from codex_cli_bin import bundled_codex_path
                codex_binary = bundled_codex_path()
                checks["codex"] = str(codex_binary) if codex_binary.is_file() else None
            except ImportError:
                checks["codex"] = None
            result: dict = {"version": __version__, "provider": args.provider, "executables": checks}
            if args.auth:
                if args.provider == "codex":
                    from .codex_auth import auth_status
                else:
                    from .agents import auth_status
                result[f"{args.provider}_auth"] = auth_status()
            _json(result)
            missing = not checks["git"] or (args.auth and not result[f"{args.provider}_auth"]["authenticated"])
            return 1 if missing else 0

        from . import service
        if args.command == "setup-repo":
            spec = args.spec.read_text(encoding="utf-8")
            _json(service.setup_project(args.path, spec, args.profile, args.model, provider=args.provider,
                                        github_repository=args.github_repository))
            print("Next: start one bounded work item, or open the project in the dashboard.")
            return 0
        if args.command == "demo":
            from .web import DEMO_TASK
            service.setup_project(args.path, DEMO_TASK, "python", demo=True)
            run_id = service.start_run(args.path, DEMO_TASK, worker="demo")
            return _result(service.execute_run(args.path, run_id), args.json)
        if args.command == "start":
            task = args.task or args.task_file.read_text(encoding="utf-8")
            run_id = service.start_run(args.repo, task, args.worker)
            if not args.json:
                print(f"Executing run {run_id}; checkpoints will be saved in the project.")
            return _result(service.execute_run(args.repo, run_id), args.json)
        if args.command == "status":
            if args.run:
                return _result(service.get_run(args.repo, args.run), args.json)
            runs = service.list_runs(args.repo)
            if args.json:
                _json(runs)
            elif not runs:
                print("No runs yet.")
            else:
                from .delivery import delivery_state
                for run in runs:
                    print(f"{run['run_id']}  {run['status']:18}  {delivery_state(run)['label']}  {run['task'][:95]}")
            return 0
        if args.command == "review":
            return _result(service.get_run(args.repo, args.run), args.json, details=True)
        if args.command == "integrate":
            _json(service.integrate_run(args.repo, args.run))
            return 0
        if args.command == "return-to-development":
            service.start_repair(args.repo, args.run, args.text, args.expected_commit, args.pr, args.return_to)
            return _result(service.execute_run(args.repo, args.run), args.json)
        if args.command in {"prepare-publication", "publish", "refresh-publication"}:
            if args.command == "prepare-publication":
                receipt = service.prepare_publication(args.repo, args.run)
            elif args.command == "publish":
                receipt = service.publish_run(args.repo, args.run, args.authorization)
            else:
                receipt = service.refresh_publication(args.repo, args.run)
            _json(receipt)
            return 0
        responses = {
            "answer": lambda: {"action": "answer", "text": args.text},
            "approve": lambda: {"action": "approve", "candidate_tree": args.candidate},
            "revise": lambda: {"action": "replan" if args.replan else "changes", "text": args.text},
            "recheck": lambda: {"action": "recheck"},
            "reject": lambda: {"action": "reject"},
            "resume": lambda: None,
        }
        response = responses[args.command]()
        if response is not None and args.repair_id:
            response["repair_id"] = args.repair_id
        return _result(service.execute_run(args.repo, args.run, response), args.json)
    except KeyboardInterrupt:
        print("\nStopped. Saved checkpoints and worktree files remain; inspect status before resuming.", file=sys.stderr)
        return 130
    except Exception as exc:
        from .agents import _safe_error
        print("Factory: " + _safe_error(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
