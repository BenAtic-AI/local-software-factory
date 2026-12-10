"""Local project/run service shared by CLI and browser UI."""

from __future__ import annotations

import json
import os
import re
import subprocess
import uuid
from contextlib import contextmanager
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command

from . import WORKFLOW_VERSION
from .graph import build_graph
from .diagnostics import public_diagnostic, interrupted, error_summary
from .delivery import DIRECT_INTEGRATION_BLOCKED, delivery_state


_EVENT_LIMIT = 250
_EVENT_BYTES = 4 * 1024 * 1024
_EVENT_SCAN_BYTES = 64 * 1024 * 1024
_STAGE_NODES = {
    "analyzing": "analyze", "needs_context": "clarify", "developing": "develop",
    "evaluating": "evaluate", "reviewing": "agent_review", "awaiting_review": "human_review",
    "blocked": "blocked", "finalizing": "finalize", "queued": "analyze", "reconciling": "repair_prepare",
}


def _append_event(directory: Path, kind: str, *, stage: str = "", node: str = "",
                  state: dict | None = None, data: dict | None = None) -> None:
    """Retain observable execution receipts; never infer a completed stage."""
    current = state or {}
    event = {
        "id": uuid.uuid4().hex, "time": _now(), "kind": kind, "stage": stage,
        "node": node or _STAGE_NODES.get(stage, ""),
        "attempt": int(current.get("attempt", 0)),
        "candidate_tree": current.get("candidate_tree", ""), "data": data or {},
    }
    cycle = current.get("repair", {}).get("id", "")
    event["repair_id"] = cycle
    event["execution_id"] = f"{directory.name}:repair:{cycle}" if cycle else directory.name
    with (directory / "events.jsonl").open("a+b") as stream:
        # Recover the append boundary after a process died mid-record.
        if stream.tell():
            stream.seek(-1, os.SEEK_END)
            if stream.read(1) != b"\n":
                stream.write(b"\n")
        stream.write((json.dumps(event, ensure_ascii=False) + "\n").encode("utf-8"))
        if kind == "development_diagnostic":
            stream.flush()
            os.fsync(stream.fileno())


def _append_diagnostic(directory: Path, value: dict) -> None:
    diagnostic = public_diagnostic(value)
    if diagnostic is None:
        raise ValueError("Cannot persist invalid development diagnostics.")
    metadata_path = directory / "run.json"
    meta = json.loads(metadata_path.read_text(encoding="utf-8")) if metadata_path.is_file() else {}
    _append_event(directory, "development_diagnostic", node="develop", stage="developing",
                  state={"attempt": diagnostic["attempt"], "repair": {"id": meta.get("repair_id", "")}},
                  data={"diagnostic": diagnostic})


def _read_events(directory: Path) -> tuple[list[dict], bool]:
    """Coalesce incremental invocation snapshots BEFORE the 250/4MiB tail bound.

    Scan at most 64MiB of the append-only journal so one tool-heavy invocation
    does not evict stage history merely by repeating its snapshot. Memory and
    returned evidence remain bounded, and omitted history is explicitly marked.
    """
    path = directory / "events.jsonl"
    if not path.is_file() or path.is_symlink():
        return [], False
    events: OrderedDict[str, tuple[dict, int]] = OrderedDict()
    retained_bytes = 0
    truncated = False
    with path.open("rb") as stream:
        size = path.stat().st_size
        offset = max(0, size - _EVENT_SCAN_BYTES)
        if offset:
            stream.seek(offset)
            line = stream.readline(_EVENT_BYTES + 1)  # Ignore a partial first record.
            while line and not line.endswith(b"\n"):
                line = stream.readline(_EVENT_BYTES + 1)
            truncated = True
        while True:
            position = stream.tell()
            line = stream.readline(_EVENT_BYTES + 1)
            if not line:
                break
            if len(line) > _EVENT_BYTES:
                truncated = True
                while line and not line.endswith(b"\n"):
                    line = stream.readline(_EVENT_BYTES + 1)
                continue
            try:
                event = json.loads(line)
                if not isinstance(event, dict) or not isinstance(event.get("stage", ""), str):
                    truncated = True
                    continue
                # Original files had only {time, stage}. The byte position is a
                # stable identity as the journal grows; no evidence is invented.
                if not event.get("id"):
                    event["id"] = f"legacy-{position}"
                event.setdefault("kind", "legacy")
                key = f"event-{position}"
                if event["kind"] == "development_diagnostic":
                    data = event.get("data")
                    diagnostic = public_diagnostic(data.get("diagnostic") if isinstance(data, dict) else None)
                    if diagnostic is None:
                        truncated = True
                        continue
                    event["data"] = {"diagnostic": diagnostic}
                    key = "invocation-" + diagnostic["invocation_id"]
                if key in events:
                    retained_bytes -= events.pop(key)[1]
                length = len(json.dumps(event, ensure_ascii=False).encode())
                events[key] = (event, length)
                retained_bytes += length
                while len(events) > _EVENT_LIMIT or retained_bytes > _EVENT_BYTES:
                    _, (_, length) = events.popitem(last=False)
                    retained_bytes -= length
                    truncated = True
            except (ValueError, UnicodeError):
                # A writer may still be appending its last record. Poll again;
                # malformed/incomplete records never become successful stages.
                truncated = True
    return [item[0] for item in events.values()], truncated


def _interrupt_diagnostics(directory: Path) -> None:
    """Call only while owning execution.lock; never guess a pending tool outcome."""
    events, _ = _read_events(directory)
    for event in events:
        if event.get("kind") == "development_diagnostic":
            diagnostic = event["data"]["diagnostic"]
            if diagnostic["status"] == "running":
                _append_diagnostic(directory, interrupted(diagnostic))


def _attach_log_excerpts(evaluation: dict, root: Path, limit: int) -> None:
    for check in evaluation.get("checks", []):
        try:
            log = Path(check.get("log_path", "")).resolve()
            if log.is_relative_to(root) and log.is_file() and not log.is_symlink():
                with log.open("rb") as stream:
                    stream.seek(max(0, log.stat().st_size - limit))
                    check["log_excerpt"] = stream.read().decode("utf-8", errors="replace")
        except (OSError, TypeError, ValueError):
            pass


def _candidate_freshness(state: dict) -> tuple[bool | None, str]:
    """Inspect paused working files without staging them or changing the index."""
    tree = state.get("candidate_tree", "")
    if state.get("active") or not tree:
        return None, ""
    if not re.fullmatch(r"(?:[a-f0-9]{40}|[a-f0-9]{64})", tree):
        return None, "The recorded candidate identity is invalid."
    worktree = Path(state.get("worktree_path", ""))
    if not worktree.is_dir() or worktree.is_symlink():
        return None, "The candidate worktree is unavailable. Restore it before reviewing."
    env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0"}
    try:
        result = subprocess.run(
            ["git", "-C", str(worktree), "diff", "--quiet", "--no-ext-diff", "--no-textconv", tree, "--"],
            env=env, capture_output=True, timeout=10, check=False,
        )
        if result.returncode == 1:
            return False, "Working files changed after this candidate was recorded. Recheck them before approval."
        if result.returncode != 0:
            return None, "Current working files could not be compared with the recorded candidate."
        untracked = subprocess.run(
            ["git", "-C", str(worktree), "ls-files", "--others", "--exclude-standard", "-z"],
            env=env, capture_output=True, timeout=10, check=False,
        )
        if untracked.returncode:
            return None, "Untracked working files could not be checked."
        if untracked.stdout:
            return False, "New untracked files are outside the reviewed candidate. Recheck them before approval."
        return True, ""
    except (OSError, subprocess.TimeoutExpired):
        return None, "Current working files could not be verified. Retry after the worktree is available."


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _write_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    with temporary.open("w", encoding="utf-8") as stream:
        stream.write(json.dumps(value, indent=2, ensure_ascii=False))
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)
    if os.name != "nt":
        # Persist the rename and newly created round directories as well as bytes.
        for parent in (path.parent, path.parent.parent):
            descriptor = os.open(parent, os.O_RDONLY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)


def _run_dir(repo: Path, run_id: str) -> Path:
    if not re.fullmatch(r"[a-f0-9]{12}", run_id):
        raise ValueError("Invalid run ID.")
    return repo.resolve() / ".factory" / "runs" / run_id


@contextmanager
def _file_lock(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as stream:
        try:
            if os.name == "nt":
                import msvcrt
                if stream.tell() == 0:
                    stream.write(b"0")
                    stream.flush()
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (OSError, BlockingIOError) as exc:
            raise RuntimeError("Another process is already operating on this project/run.") from exc
        try:
            yield
        finally:
            if os.name == "nt":
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def _metadata(repo: Path, run_id: str) -> dict:
    path = _run_dir(repo, run_id) / "run.json"
    if not path.is_file():
        raise ValueError("Run not found.")
    result = json.loads(path.read_text(encoding="utf-8"))
    if Path(result["initial_state"]["repo_path"]).resolve() != repo.resolve():
        raise ValueError("Run metadata does not belong to this repository.")
    return result


@contextmanager
def _graph(repo: Path, on_stage=None, diagnostics_sink=None):
    state_dir = repo.resolve() / ".factory" / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    with SqliteSaver.from_conn_string(str(state_dir / "checkpoints.sqlite")) as saver:
        saver.conn.execute("PRAGMA busy_timeout = 10000")
        yield build_graph(saver, on_stage, diagnostics_sink)


def setup_project(
    repo: Path, spec: str, profile: str = "python", model: str = "",
    demo: bool = False, *, provider: str = "copilot", github_repository: str = "",
) -> dict:
    from .workspace import setup_repo
    repo = Path(repo).resolve()
    if not spec.strip():
        raise ValueError("A project specification is required.")
    with _file_lock(repo.parent / ".factory-setup.lock"):
        if not demo:
            if not github_repository:
                raise ValueError("Managed products must bind to an existing GitHub repository with main. Supply github_repository as owner/name.")
            from .github_workspace import bind_repository
            return bind_repository(repo, github_repository, spec, profile, model, provider)
        if github_repository:
            raise ValueError("Scripted demos cannot bind or publish to GitHub.")
        config = setup_repo(repo, spec, profile, demo=demo, model=model, provider=provider)
    return {"path": str(repo), "slug": repo.name, "config": config}


def start_run(repo: Path, task: str, worker: str | None = None) -> str:
    from .workspace import create_workspace, load_config
    repo = Path(repo).resolve()
    if worker is not None and worker not in {"copilot", "codex", "demo"}:
        raise ValueError("Worker must be copilot, codex, or demo.")
    if not task.strip():
        raise ValueError("Describe one bounded work item before starting.")
    if len(task) > 50000:
        raise ValueError("Work item is too large; keep the task below 50,000 characters.")
    with _file_lock(repo / ".factory" / "project.lock"):
        config = load_config(repo)
        from .github_workspace import load_binding, create_bound_workspace
        binding = load_binding(repo)
        if not config.get("demo") and not binding:
            raise ValueError("This legacy project has no verified GitHub binding. Existing runs are retained; binding/recovery of legacy projects requires separate human direction.")
        if config.get("workflow_version") != WORKFLOW_VERSION:
            raise ValueError("Project workflow version is not supported by this harness.")
        configured_worker = "demo" if config.get("demo") else config["model"].get("provider", "copilot")
        if worker is None:
            worker = configured_worker
        elif worker == "demo" and not config.get("demo"):
            raise ValueError("The scripted demo worker can only run in demo projects.")
        elif worker != configured_worker:
            raise ValueError(
                f"This project uses the {configured_worker} worker. "
                "Select the configured provider or update and commit the project policy first."
            )
        run_id = uuid.uuid4().hex[:12]
        # SqliteSaver initializes WAL/schema lazily. Finish that first-use work
        # while the existing project lock is held, before an executor and its
        # first polling GET can race to initialize the same empty database.
        # Reading an unknown thread creates no workflow checkpoint or model call.
        with _graph(repo) as graph:
            graph.get_state({"configurable": {"thread_id": run_id}})
        workspace = create_bound_workspace(repo, run_id, config) if binding else create_workspace(repo, run_id)
        initial = {
            "run_id": run_id, "repo_path": str(repo), **workspace,
            "workflow_version": WORKFLOW_VERSION, "config": config, "task": task.strip(),
            "worker": worker, "attempt": 0, "round_attempt": 0, "plan": {}, "answers": [],
            "feedback": [], "evaluation": {}, "review": {}, "approval": {},
            "candidate_tree": "", "review_diff": "", "status": "queued", "error": "", "final_commit": "",
        }
        _write_json(_run_dir(repo, run_id) / "run.json", {
            "run_id": run_id, "created_at": _now(), "updated_at": _now(), "initial_state": initial,
            "active": False, "active_stage": "queued", "error": "", "retryable": False,
        })
        _append_event(_run_dir(repo, run_id), "created", stage="queued", state=initial)
        return run_id


def _interrupts(snapshot) -> list[dict]:
    result = []
    for task in snapshot.tasks:
        for item in task.interrupts:
            value = item.value
            result.append(value if isinstance(value, dict) else {"kind": "input", "message": str(value)})
    return result


def start_repair(repo: Path, run_id: str, text: str, expected_commit: str,
                 expected_pr_number: int, return_to: str = "develop") -> dict:
    """Explicitly start a new execution of the same feature, never publish it."""
    from . import repair
    repo = Path(repo).resolve()
    repair.validate_request(text, expected_commit, expected_pr_number, return_to)
    directory = _run_dir(repo, run_id)
    _metadata(repo, run_id)  # Do not create locks for fabricated runs.
    with _file_lock(repo / ".factory" / "project.lock"), _file_lock(directory / "execution.lock"):
        meta = _metadata(repo, run_id)
        if meta.get("active"):
            raise ValueError("Return to development requires a completed, inactive run.")
        seed = repair.initial_state(directory, meta)
        with _graph(repo) as graph:
            previous = graph.get_state({"configurable": {"thread_id": repair.thread_id(meta)}})
        state = dict(previous.values) if previous.values else seed
        if _interrupts(previous) or getattr(previous, "next", ()):
            raise ValueError("Return to development requires a completed, inactive run.")
        cycle, observed = repair.prepare(repo, directory, state, meta, text, expected_commit, expected_pr_number, return_to)
        initial = repair.persist(directory, meta, state, cycle, observed, _write_json)
        # No graph update of the old thread. The immutable initial state precedes
        # this one atomic pointer switch; a crash cannot resurrect completed work.
        # Resume remains available if the host dies before scheduling execution.
        meta.update(thread_id=f"{run_id}:repair:{cycle['id']}", repair_id=cycle["id"],
                    repair_history=initial["repair_history"], active=False, active_stage="queued",
                    error="", retryable=True, updated_at=_now())
        _write_json(directory / "run.json", meta)
        _append_event(directory, "repair_requested", stage="queued", node="repair_prepare", state=initial,
                      data={"repair": cycle, "max_attempts": state["config"]["max_attempts"]})
        return {"run_id": run_id, "repair": cycle}


def get_run(repo: Path, run_id: str) -> dict:
    from . import repair
    repo = Path(repo).resolve()
    meta = _metadata(repo, run_id)
    if meta.get("active"):
        # Process locks disappear when a worker exits. Reconcile durable UI state
        # so a Docker restart leaves an explicit recoverable run, not a spinner.
        try:
            with _file_lock(_run_dir(repo, run_id) / "execution.lock"):
                latest = _metadata(repo, run_id)
                if latest.get("active"):
                    _interrupt_diagnostics(_run_dir(repo, run_id))
                    latest.update(active=False, error="Previous worker stopped. Resume to continue from the last checkpoint.", retryable=True, updated_at=_now())
                    _write_json(_run_dir(repo, run_id) / "run.json", latest)
                meta = latest
        except RuntimeError:
            pass  # The live executor still owns the lock.
    seed = repair.initial_state(_run_dir(repo, run_id), meta)
    with _graph(repo) as graph:
        snapshot = graph.get_state({"configurable": {"thread_id": repair.thread_id(meta)}})
    state = dict(snapshot.values) if snapshot.values else seed
    state["repair_history"] = meta.get("repair_history", [])
    pending = _interrupts(snapshot)
    state["metadata"] = {k: v for k, v in meta.items() if k != "initial_state"}
    state["interrupts"] = pending
    state["pending"] = bool(pending)
    state["active"] = bool(meta.get("active"))
    state["retryable"] = bool(meta.get("retryable"))
    state["integrated_commit"] = state.get("final_commit", "") if meta.get("integrated_at") else ""
    if pending:
        state["status"] = {"review": "awaiting_review", "clarification": "needs_context", "blocked": "blocked"}.get(pending[0].get("kind"), "needs_context")
    elif meta.get("error"):
        state["status"] = "blocked"
    elif meta.get("active"):
        state["status"] = meta.get("active_stage", state.get("status", "running"))
    state["error"] = meta.get("error") or state.get("error", "")
    state["diff"] = state.get("review_diff", "")
    state["current_diff"] = state["diff"]
    state["candidate_valid"], state["candidate_error"] = _candidate_freshness(state)
    # Only expose logs already referenced by this run, and only from its artifact directory.
    root = _run_dir(repo, run_id).resolve()
    _attach_log_excerpts(state.get("evaluation", {}), root, 12000)
    events, truncated = _read_events(root)
    for event in events:
        _attach_log_excerpts(event.get("data", {}).get("evaluation", {}), root, 4000)
    state["activity"] = events
    state["activity_truncated"] = truncated
    from .publication import read as read_publication
    publication = read_publication(root)
    if publication:
        state["publication"] = publication
    else:
        state.pop("publication", None)
    state["delivery"] = delivery_state(state)
    return state


def _validate_response(state: dict, response: dict) -> None:
    if not state.get("pending"):
        raise ValueError("This run is not waiting for a human decision.")
    if state.get("repair") and response.get("repair_id") != state["repair"]["id"]:
        raise ValueError("This decision refers to an older repair. Reload the current repair before responding.")
    action = response.get("action")
    kind = state["interrupts"][0].get("kind")
    allowed = {
        "clarification": {"answer", "reject"},
        "review": {"approve", "changes", "replan", "recheck", "reject"},
        "blocked": {"changes", "replan", "reject"},
    }.get(kind, set())
    if action not in allowed:
        raise ValueError(f"Action {action!r} is not valid while waiting for {kind}.")
    if action in {"answer", "changes", "replan"} and not str(response.get("text", "")).strip():
        raise ValueError("Provide feedback before continuing.")
    if action == "approve" or (action in {"changes", "replan", "recheck", "reject"} and "candidate_tree" in response):
        expected = state.get("candidate_tree")
        if response.get("candidate_tree") != expected:
            raise ValueError("This decision refers to an older candidate. Reload the review.")
    if action == "approve":
        from .workspace import candidate_tree
        expected = state.get("candidate_tree")
        if candidate_tree(Path(state["worktree_path"])) != expected:
            raise ValueError("Files changed after evaluation/review. Use Recheck to evaluate the current candidate before approval.")


def execute_run(repo: Path, run_id: str, response: dict | None = None) -> dict:
    from . import repair
    repo = Path(repo).resolve()
    directory = _run_dir(repo, run_id)
    with _file_lock(directory / "execution.lock"):
        meta = _metadata(repo, run_id)
        _interrupt_diagnostics(directory)
        state = get_run(repo, run_id)
        if state.get("status") in {"completed", "rejected"}:
            if response is not None:
                raise ValueError("This run is already finished.")
            return state
        if response is not None:
            _validate_response(state, response)
        elif state.get("pending"):
            return state  # Resume must never silently approve or skip an interrupt.
        if state["workflow_version"] != WORKFLOW_VERSION:
            raise ValueError("Run requires a different workflow version.")
        meta.update(active=True, error="", retryable=False, updated_at=_now())
        _write_json(directory / "run.json", meta)
        latest = dict(state)
        if response is not None:
            _append_event(directory, "decision_submitted", stage=meta.get("active_stage", ""),
                          state=state, data={key: response[key] for key in ("action", "text", "candidate_tree", "repair_id") if key in response})
        resumed_stage = meta.get("active_stage") if response is not None else None

        def mark(stage: str) -> None:
            nonlocal resumed_stage
            meta.update(active_stage=stage, updated_at=_now())
            _write_json(directory / "run.json", meta)
            # LangGraph re-enters an interrupted node before consuming resume.
            # Do not pretend that this is another human wait in the activity log.
            if stage == resumed_stage:
                resumed_stage = None
                return
            context = dict(latest)
            if stage == "developing":
                context["attempt"] = int(latest.get("attempt", 0)) + 1
            _append_event(directory, "stage_started", stage=stage, state=context)

        try:
            with _graph(repo, mark, lambda value: _append_diagnostic(directory, value)) as graph:
                config = {"configurable": {"thread_id": repair.thread_id(meta)}, "recursion_limit": 100}
                snapshot = graph.get_state(config)
                if response is not None:
                    argument = Command(resume=response)
                elif snapshot.values:
                    argument = None
                else:
                    argument = repair.initial_state(directory, meta)
                # Preparation checkpoints must reach SQLite before a mutable
                # worker starts; async durability can overlap those operations.
                for update in graph.stream(argument, config=config, stream_mode="updates", durability="sync"):
                    for node, result in update.items():
                        if node == "__interrupt__" or not isinstance(result, dict):
                            continue
                        latest.update(result)
                        if node == "develop":
                            # Internal context preparation is not a completed
                            # development attempt. Its state is checkpointed.
                            continue
                        if node == "implement":
                            node = "develop"  # Preserve the public activity contract.
                        # Keep result fields only. Credentials, full config and
                        # unrelated service metadata never enter the journal.
                        receipt = {key: result[key] for key in (
                            "plan", "development", "evaluation", "review", "review_diff",
                            "approval", "feedback", "answers", "decision", "final_commit",
                            "blocked_reason", "error", "status", "run_context", "context_answers", "context_directions",
                        ) if key in result}
                        _append_event(directory, "stage_completed", stage=meta.get("active_stage", ""),
                                      node=node, state=latest, data=receipt)
            meta.update(active=False, error="", retryable=False, updated_at=_now())
            _write_json(directory / "run.json", meta)
        except Exception as exc:
            # Preserve checkpoints and the workspace. Retry re-enters the failed node.
            # Develop validation/SDK errors can echo raw final output or tool
            # arguments. The ordinary error event/metadata must not bypass the
            # diagnostic retention boundary, even when output repair is exhausted.
            message = error_summary(exc) if meta.get("active_stage") == "developing" else f"{type(exc).__name__}: {exc}"
            meta.update(active=False, error=message, retryable=True, updated_at=_now())
            _write_json(directory / "run.json", meta)
            _append_event(directory, "error", stage=meta.get("active_stage", ""),
                          state=latest, data={"error": meta["error"]})
            return get_run(repo, run_id)
    return get_run(repo, run_id)


def list_runs(repo: Path) -> list[dict]:
    repo = Path(repo).resolve()
    root = repo / ".factory" / "runs"
    if not root.exists():
        return []
    result = []
    for path in sorted(root.iterdir(), reverse=True):
        if path.is_dir() and re.fullmatch(r"[a-f0-9]{12}", path.name) and (path / "run.json").is_file():
            result.append(get_run(repo, path.name))
    return sorted(result, key=lambda r: r["metadata"]["created_at"], reverse=True)


def list_projects(data_root: Path) -> list[dict]:
    from .workspace import WorkspaceError, load_config
    from .github_workspace import load_binding
    root = Path(data_root).resolve() / "projects"
    if not root.exists():
        return []
    result = []
    for path in sorted(root.iterdir()):
        if path.is_dir() and not path.is_symlink() and re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", path.name):
            try:
                binding = load_binding(path)
                result.append({"slug": path.name, "path": str(path.resolve()), "config": load_config(path),
                               **({"github": binding} if binding else {})})
            except (ValueError, OSError, WorkspaceError):
                continue
    return result


def _publication_operation(repo: Path, run_id: str, operation: str, authorization_id: str = "") -> dict:
    from . import publication
    from .github_workspace import load_binding, config_digest
    from .workspace import load_config
    repo = Path(repo).resolve()
    directory = _run_dir(repo, run_id)
    # Validate existence before creating lock files for a fabricated run ID.
    _metadata(repo, run_id)
    with _file_lock(repo / ".factory" / "project.lock"), _file_lock(directory / "execution.lock"):
        state = get_run(repo, run_id)
        binding = load_binding(repo)
        if not binding or state.get("config", {}).get("demo"):
            raise ValueError("GitHub publication requires a bound non-demo feature. Legacy recovery is not implemented.")
        if state.get("active") or (state.get("status") != "completed" and not (operation == "refresh" and state.get("repair"))):
            raise ValueError("GitHub publication actions require a completed, inactive run.")
        if operation != "refresh" and config_digest(load_config(repo)) != binding.get("policy_digest"):
            raise ValueError("The controller policy changed after repository binding. Fresh policy binding and evidence are required.")
        if operation == "prepare":
            return publication.prepare(repo, directory, state, binding)
        if operation == "publish":
            return publication.publish(repo, directory, state, binding, authorization_id)
        if operation == "refresh":
            return publication.refresh(repo, directory, state, binding)
        raise ValueError("Unsupported publication operation.")


def prepare_publication(repo: Path, run_id: str) -> dict:
    return _publication_operation(repo, run_id, "prepare")


def publish_run(repo: Path, run_id: str, authorization_id: str) -> dict:
    return _publication_operation(repo, run_id, "publish", authorization_id)


def refresh_publication(repo: Path, run_id: str) -> dict:
    return _publication_operation(repo, run_id, "refresh")


def integrate_run(repo: Path, run_id: str) -> dict:
    """Retired managed-product operation; fail before any reads, locks or writes.

    All callers of the project/run service are managed-product operations,
    including CLI and demo projects. This does not govern development of the
    factory's own source repository. Keep the entry point for stale clients.
    """
    raise ValueError(DIRECT_INTEGRATION_BLOCKED)
