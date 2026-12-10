"""Repository setup and Git operations for isolated local factory runs.

No operation in this module pushes, merges, or changes global Git configuration.
Candidate tree identifiers cover the exact tracked/new files staged for review.
"""

from __future__ import annotations

import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import tempfile
import time
from typing import Any

from . import WORKFLOW_VERSION


class WorkspaceError(RuntimeError):
    """An operation could not preserve the workspace/review contract."""


class CandidateChangedError(WorkspaceError):
    """The candidate needs fresh evaluation and approval before finalization."""


_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}\Z")
_OBJECT_ID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_COMMAND_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")
_CONFIG_PATH = ".factory/project.json"


def _git(repo: Path, *args: str, input_text: str | None = None,
         env: dict[str, str] | None = None) -> str:
    env = dict(os.environ if env is None else env)
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        result = subprocess.run(
            ["git", *args], cwd=repo, input=input_text, text=True,
            encoding="utf-8", errors="replace", stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, timeout=60, env=env, check=False,
        )
    except FileNotFoundError as exc:
        raise WorkspaceError("Git is required but was not found on PATH.") from exc
    except subprocess.TimeoutExpired as exc:
        raise WorkspaceError("Git did not finish within 60 seconds.") from exc
    if result.returncode:
        detail = result.stderr.strip() or result.stdout.strip() or "unknown Git error"
        raise WorkspaceError(f"Git {' '.join(args[:2])} failed: {detail[:2000]}")
    return result.stdout.strip()


def _repository_root(repo: Path) -> Path:
    repo = Path(repo).expanduser()
    if not repo.is_dir() or repo.is_symlink():
        raise WorkspaceError("Repository must be an existing directory, not a symbolic link.")
    repo = repo.resolve()
    actual = Path(_git(repo, "rev-parse", "--show-toplevel")).resolve()
    if actual != repo:
        raise WorkspaceError("Pass the repository root, not a subdirectory of another repository.")
    return repo


def _relative_file(value: Any) -> str:
    if not isinstance(value, str) or not value or "\\" in value or "\x00" in value:
        raise WorkspaceError("Context paths must be nonempty, relative POSIX paths.")
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts or ".git" in path.parts:
        raise WorkspaceError("Context paths must stay inside the repository.")
    return value


def validate_config(config: dict[str, Any]) -> dict[str, Any]:
    """Validate the local project's explicit commands and context contract."""
    if not isinstance(config, dict) or config.get("schema_version") != 1:
        raise WorkspaceError("Unsupported or missing project configuration schema.")
    if config.get("workflow_version") != WORKFLOW_VERSION:
        raise WorkspaceError(
            f"This harness supports {WORKFLOW_VERSION}; project workflow version differs."
        )
    if config.get("profile") not in {"python", "dotnet"}:
        raise WorkspaceError("Project profile must be python or dotnet.")
    if type(config.get("demo")) is not bool:
        raise WorkspaceError("Project demo flag must be a boolean.")
    for key, maximum in (("max_attempts", 20), ("max_tool_rounds", 200)):
        if type(config.get(key)) is not int or not 1 <= config[key] <= maximum:
            raise WorkspaceError(f"{key} must be an integer between 1 and {maximum}.")
    model = config.get("model")
    if not isinstance(model, dict) or not isinstance(model.get("name"), str):
        raise WorkspaceError("Model configuration must contain a model name string.")
    provider = model.get("provider", "copilot")
    if not isinstance(provider, str) or provider not in {"copilot", "codex"}:
        raise WorkspaceError("Model provider must be copilot or codex.")
    if len(model["name"]) > 200:
        raise WorkspaceError("Model name is too long.")
    timeout = model.get("timeout_seconds")
    if type(timeout) not in {int, float} or not 1 <= timeout <= 3600:
        raise WorkspaceError("Model timeout must be between 1 and 3600 seconds.")
    commands = config.get("commands")
    if not isinstance(commands, list) or not commands:
        raise WorkspaceError("At least one evaluation command is required.")
    names: set[str] = set()
    for command in commands:
        if not isinstance(command, dict):
            raise WorkspaceError("Each evaluation command must be an object.")
        name = command.get("name", "")
        if not isinstance(name, str) or not _COMMAND_NAME.fullmatch(name) or name in names:
            raise WorkspaceError("Evaluation command names must be unique safe names.")
        names.add(name)
        argv = command.get("argv")
        if not isinstance(argv, list) or not argv or any(
            not isinstance(arg, str) or not arg or "\x00" in arg or len(arg) > 8192
            for arg in argv
        ):
            raise WorkspaceError("Evaluation argv must be a nonempty array of argument strings.")
        timeout = command.get("timeout_seconds")
        if type(timeout) not in {int, float} or not 0 < timeout <= 3600:
            raise WorkspaceError("Check timeout must be positive and no more than 3600 seconds.")
        if type(command.get("require_tests")) is not bool:
            raise WorkspaceError("Each check must explicitly declare require_tests.")
    if not any(command["require_tests"] for command in commands):
        raise WorkspaceError("At least one evaluation command must require executed tests.")
    paths = config.get("context_paths")
    if not isinstance(paths, list) or not paths:
        raise WorkspaceError("At least one context path is required.")
    for path in paths:
        _relative_file(path)
    return config


def _identity_arguments(repo: Path) -> list[str]:
    """Use existing identity if present; otherwise set fallback for this command only."""
    result: list[str] = []
    for key, fallback in (("user.name", "Local Software Factory"),
                          ("user.email", "factory@localhost")):
        try:
            value = _git(repo, "config", "--get", key)
        except WorkspaceError:
            value = ""
        if not value:
            result.extend(["-c", f"{key}={fallback}"])
    return result


def _commit_tree(repo: Path, tree: str, message: str, parent: str | None = None) -> str:
    args = [*_identity_arguments(repo), "commit-tree", tree]
    if parent:
        args += ["-p", parent]
    return _git(repo, *args, input_text=message)


_IGNORE = """# Local workflow state and isolated worktrees stay on this machine.
.factory/*
!.factory/project.json
__pycache__/
*.py[cod]
.pytest_cache/
.venv/
venv/
node_modules/
bin/
obj/
dist/
build/
TestResults/
.env
.env.*
!.env.example
.DS_Store
"""

_GUIDANCE = """# Project engineering instructions

Read `docs/project/spec.md` and relevant decisions before implementing a work item.
Keep work scoped to its acceptance criteria. Add meaningful tests for behavior.
Update `docs/features/implementation.md` with the delivered behavior, decisions,
and remaining limitations before review. Record lasting architectural decisions
in `docs/project/decisions.md`.

The factory controller owns evaluation, review decisions and completion status.
Do not change `.factory/project.json`, workflow state, or Git metadata during an
implementation run. Return factual implementation notes; evaluation results come
from the configured command runner. Ask for clarification when a requirement
cannot be resolved from the supplied context.
"""

_DEMO_TESTS = '''"""Independent acceptance examples for the scripted factory demonstration."""
import unittest

from customer_email import normalize_email


class NormalizeEmailAcceptanceTests(unittest.TestCase):
    def test_strips_outer_whitespace(self):
        self.assertEqual(normalize_email("  alice@example.com  "), "alice@example.com")

    def test_normalizes_case(self):
        self.assertEqual(normalize_email("ALICE@EXAMPLE.COM"), "alice@example.com")

    def test_preserves_internal_content(self):
        self.assertEqual(normalize_email(" Alice+CRM@Example.COM "), "alice+crm@example.com")

    def test_none_is_missing(self):
        with self.assertRaises(ValueError):
            normalize_email(None)

    def test_empty_is_missing(self):
        with self.assertRaises(ValueError):
            normalize_email("")

    def test_whitespace_is_missing(self):
        with self.assertRaises(ValueError):
            normalize_email(" \\t\\n ")

    def test_other_types_are_rejected(self):
        for value in (123, False, [], {}):
            with self.subTest(value=value):
                with self.assertRaises(TypeError):
                    normalize_email(value)


if __name__ == "__main__":
    unittest.main()
'''


def default_config(
    profile: str = "python", *, demo: bool = False,
    model: str = "", provider: str = "copilot",
) -> dict[str, Any]:
    """Build the shared explicit evaluation defaults without touching a repository."""
    if profile not in {"python", "dotnet"}:
        raise WorkspaceError("Choose the python or dotnet project profile.")
    if demo and profile != "python":
        raise WorkspaceError("The scripted demo uses the Python profile.")
    if profile == "python":
        commands = [
            {"name": "compile", "argv": ["{python}", "-m", "compileall", "-q", "."],
             "timeout_seconds": 120, "require_tests": False},
            {"name": "tests", "argv": ["{python}", "-m", "unittest", "discover", "-s", "tests", "-v"],
             "timeout_seconds": 120, "require_tests": True},
        ]
    else:
        commands = [
            {"name": "build", "argv": ["dotnet", "build", "--nologo"],
             "timeout_seconds": 300, "require_tests": False},
            {"name": "tests", "argv": ["dotnet", "test", "--no-build", "--nologo"],
             "timeout_seconds": 300, "require_tests": True},
        ]
    return validate_config({
        "schema_version": 1, "workflow_version": WORKFLOW_VERSION,
        "profile": profile, "demo": demo, "max_attempts": 3,
        "max_tool_rounds": 24,
        "model": {"provider": provider, "name": model, "timeout_seconds": 180},
        "commands": commands,
        "context_paths": ["AGENTS.md", "docs/project/spec.md", "docs/project/decisions.md"],
    })


def setup_repo(
    repo: Path, spec: str, profile: str = "python", *, demo: bool = False,
    model: str = "", provider: str = "copilot",
) -> dict[str, Any]:
    """Create only a new, empty project and commit its explicit starting context."""
    repo = Path(repo).expanduser()
    if repo.is_symlink():
        raise WorkspaceError("Repository location must not be a symbolic link.")
    if repo.exists() and (not repo.is_dir() or any(repo.iterdir())):
        raise WorkspaceError("Setup requires a new or empty directory; existing files are preserved.")
    if not isinstance(spec, str) or not spec.strip():
        raise WorkspaceError("A nonempty project specification is required.")
    config = default_config(profile, demo=demo, model=model, provider=provider)
    repo.mkdir(parents=True, exist_ok=True)
    repo = repo.resolve()
    # Verify Git is available before writing files.
    _git(repo, "--version")
    files = {
        ".gitignore": _IGNORE,
        "AGENTS.md": _GUIDANCE,
        _CONFIG_PATH: json.dumps(config, indent=2, ensure_ascii=False) + "\n",
        "docs/project/spec.md": spec.strip() + "\n",
        "docs/project/decisions.md": "# Architecture decisions\n\nRecord agreed decisions and their rationale here.\n",
        "docs/features/README.md": "# Feature documentation\n\nKeep behavior and implementation notes with the reviewed change.\n",
        "README.md": "# Local factory project\n\nSee `docs/project/spec.md` for requirements and `AGENTS.md` for engineering instructions.\n",
    }
    if demo:
        files["customer_email.py"] = (
            '"""Email normalization exercise for the scripted demonstration."""\n\n'
            'def normalize_email(value):\n'
            '    raise NotImplementedError("Implement the acceptance criteria.")\n'
        )
        files["tests/test_customer_email.py"] = _DEMO_TESTS
    else:
        files["tests/README.md"] = (
            "# Acceptance tests\n\nAdd tests for the work item's observable behavior.\n"
            "An empty test run does not satisfy the factory evaluation gate.\n"
        )
    for relative, content in files.items():
        path = repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    _git(repo, "init", "-b", "main")
    _git(repo, "add", "--all")
    tree = _git(repo, "write-tree")
    commit = _commit_tree(repo, tree, "Initialize local factory project\n")
    _git(repo, "update-ref", "refs/heads/main", commit)
    return config


def load_config(repo: Path) -> dict[str, Any]:
    repo = _repository_root(Path(repo))
    path = repo / _CONFIG_PATH
    if path.is_symlink() or not path.is_file():
        raise WorkspaceError("Project configuration is missing or is a symbolic link.")
    if not path.resolve().is_relative_to(repo):
        raise WorkspaceError("Project configuration must stay inside the repository.")
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise WorkspaceError(f"Cannot read project configuration: {exc}") from exc
    return validate_config(config)


def create_workspace(repo: Path, run_id: str) -> dict[str, str]:
    repo = _repository_root(Path(repo))
    if not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id):
        raise WorkspaceError("Run ID must contain only letters, numbers, hyphens and underscores.")
    load_config(repo)
    if _git(repo, "status", "--porcelain=v1", "--untracked-files=all"):
        raise WorkspaceError("Commit or save pending repository changes before starting a run.")
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "cat-file", "-e", f"{base}:{_CONFIG_PATH}")
    worktrees = repo / ".factory" / "worktrees"
    worktrees.mkdir(parents=True, exist_ok=True)
    if not worktrees.resolve().is_relative_to(repo):
        raise WorkspaceError("Worktree directory must stay inside the project.")
    target = worktrees / run_id
    if target.exists() or target.is_symlink():
        raise WorkspaceError("This run already has a workspace; resume that run instead.")
    branch = f"factory/{run_id}"
    _git(repo, "worktree", "add", "-b", branch, str(target), base)
    return {"worktree_path": str(target), "branch": branch, "base_commit": base}


def candidate_tree(worktree: Path) -> str:
    worktree = _repository_root(Path(worktree))
    _git(worktree, "add", "--all")
    return _git(worktree, "write-tree")


def diagnostic_snapshot(worktree: Path, base_commit: str = "") -> tuple[str, str]:
    """Raw-byte Git tree for diagnostics ONLY; never stage the real index.

    A disposable index AND object database avoid changing candidate/review state.
    No add/clean filters, hooks, external diff or textconv are executed. Missing,
    changing, oversized or unsupported (submodule) evidence returns unknown.
    Limits: 10,000 files, 64 MiB total bytes, 20 seconds, 5 seconds per Git call.
    """
    deadline = time.monotonic() + 20
    baseline = ""
    env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0"}
    # Do not inherit alternate repository/index routing from the host.
    for key in ("GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
                "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR"):
        env.pop(key, None)

    def git(*args: str, data: bytes | None = None) -> bytes:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Diagnostic snapshot deadline exceeded")
        result = subprocess.run(["git", "-c", "core.fsmonitor=false", "-c", f"core.hooksPath={os.devnull}", *args],
                                cwd=worktree, env=env, input=data,
                                capture_output=True, timeout=min(5, remaining), check=False)
        if result.returncode:
            raise ValueError("Diagnostic snapshot unavailable")
        return result.stdout

    try:
        if not Path(worktree).is_dir() or Path(worktree).is_symlink():
            return "", ""
        if base_commit and not _OBJECT_ID.fullmatch(base_commit):
            return "", ""
        baseline = git("rev-parse", (base_commit or "HEAD") + "^{tree}").decode().strip()
        tracked = git("ls-files", "--stage", "-z")
        modes = {}
        for entry in tracked.split(b"\0"):
            if not entry:
                continue
            metadata, name = entry.split(b"\t", 1)
            mode, _, stage = metadata.split()
            if mode == b"160000" or stage != b"0":
                return "", baseline
            modes[name] = mode
        names = set(modes) | set(filter(None, git("ls-files", "--others", "--exclude-standard", "-z").split(b"\0")))
        if len(names) > 10000:
            return "", baseline
        with tempfile.TemporaryDirectory(prefix="factory-diagnostic-git-") as directory:
            scratch = Path(directory)
            (scratch / "objects").mkdir()
            env.update(GIT_INDEX_FILE=str(scratch / "index"), GIT_OBJECT_DIRECTORY=str(scratch / "objects"))
            git("read-tree", "--empty")
            entries = []
            total = 0
            for name in sorted(names):
                relative = os.fsdecode(name)
                path = Path(worktree) / relative
                if Path(relative).is_absolute() or ".." in Path(relative).parts:
                    return "", baseline
                # Never follow a replaced parent directory outside the candidate.
                if any(parent.is_symlink() for parent in path.parents if parent != Path(worktree) and Path(worktree) in parent.parents):
                    return "", baseline
                if not path.exists() and not path.is_symlink():
                    continue
                before = path.lstat()
                if path.is_symlink():
                    content, mode = os.fsencode(os.readlink(path)), b"120000"
                elif path.is_file():
                    if before.st_size + total > 64 * 1024 * 1024:
                        return "", baseline
                    content = path.read_bytes()
                    mode = modes.get(name, b"100755" if before.st_mode & 0o111 else b"100644")
                    if os.name != "nt":
                        mode = b"100755" if before.st_mode & 0o111 else b"100644"
                else:
                    return "", baseline
                after = path.lstat()
                # Reading may update atime; that is not a candidate byte change.
                if ((after.st_ino, after.st_size, after.st_mtime_ns, after.st_mode)
                        != (before.st_ino, before.st_size, before.st_mtime_ns, before.st_mode)):
                    return "", baseline
                total += len(content)
                if total > 64 * 1024 * 1024:
                    return "", baseline
                oid = git("hash-object", "-w", "--no-filters", "--stdin", data=content).strip()
                entries.append(mode + b" " + oid + b"\t" + name + b"\0")
            git("update-index", "-z", "--index-info", data=b"".join(entries))
            tree = git("write-tree").decode().strip()
            return tree, baseline
    except (OSError, ValueError, TimeoutError, subprocess.TimeoutExpired):
        return "", baseline


def assert_policy_unchanged(worktree: Path, base_commit: str, config: dict | None = None) -> None:
    controller = config is not None and config.get("policy_storage") == "controller"
    if controller:
        from .github_workspace import assert_no_factory_paths, config_digest, _root, _safe_path

        worktree = _root(Path(worktree))
    else:
        worktree = _repository_root(Path(worktree))
    if not _OBJECT_ID.fullmatch(base_commit):
        raise WorkspaceError("Invalid base commit identifier.")
    path = worktree / _CONFIG_PATH
    if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(worktree):
        raise WorkspaceError("The project evaluation policy was removed or replaced.")
    if controller:
        _safe_path(path)
        assert_no_factory_paths(worktree, base_commit)
        try:
            actual_config = json.loads(path.read_text(encoding="utf-8"))
            unchanged = config_digest(actual_config) == config_digest(config)
        except (OSError, ValueError) as exc:
            raise WorkspaceError("The controller evaluation policy is unreadable.") from exc
        if not unchanged:
            raise WorkspaceError("Implementation changed .factory/project.json; restore the run's approved policy.")
        return
    # Git's text output strips trailing whitespace, so normalize only final newlines.
    original = _git(worktree, "show", f"{base_commit}:{_CONFIG_PATH}")
    actual = path.read_text(encoding="utf-8").strip()
    if actual != original:
        raise WorkspaceError("Implementation changed .factory/project.json; restore the run's approved policy.")


def diff_text(worktree: Path, base_commit: str, limit: int = 40000) -> str:
    worktree = _repository_root(Path(worktree))
    if not _OBJECT_ID.fullmatch(base_commit):
        raise WorkspaceError("Invalid base commit identifier.")
    if type(limit) is not int or limit < 1:
        raise WorkspaceError("Diff limit must be a positive integer.")
    candidate_tree(worktree)
    diff = _git(worktree, "diff", "--no-ext-diff", "--no-textconv", "--cached", base_commit, "--")
    if len(diff) > limit:
        return diff[:limit] + "\n\n[Diff truncated for display; inspect the full worktree before approval.]"
    return diff


def finalize(worktree: Path, approved_tree: str, run_id: str, task: str) -> str:
    worktree = _repository_root(Path(worktree))
    if not _RUN_ID.fullmatch(run_id) or not _OBJECT_ID.fullmatch(approved_tree):
        raise WorkspaceError("Invalid run or approved candidate identifier.")
    if _git(worktree, "symbolic-ref", "--short", "HEAD") != f"factory/{run_id}":
        raise WorkspaceError("The workspace is no longer on the run's isolated branch.")
    if candidate_tree(worktree) != approved_tree:
        raise CandidateChangedError("Candidate changed after review. Evaluate and review the new version before approval.")
    head = _git(worktree, "rev-parse", "HEAD")
    trailer = f"Factory-Run: {run_id}"
    # A successful commit may outlive a crashed checkpoint write. Reuse its receipt.
    candidates = _git(worktree, "log", "--format=%H", "--fixed-strings", f"--grep={trailer}").splitlines()
    for commit in candidates:
        message = _git(worktree, "show", "-s", "--format=%B", commit)
        if trailer in message.splitlines() and _git(worktree, "rev-parse", f"{commit}^{{tree}}") == approved_tree:
            return commit
    if _git(worktree, "rev-parse", "HEAD^{tree}") == approved_tree:
        raise WorkspaceError("The candidate has no changes to finalize.")
    title = " ".join(str(task).split())[:160] or "Complete work item"
    message = f"Factory: {title}\n\n{trailer}\nFactory-Tree: {approved_tree}\n"
    commit = _commit_tree(worktree, approved_tree, message, parent=head)
    # Compare-and-swap the branch reference: another process cannot silently move it.
    _git(worktree, "update-ref", "HEAD", commit, head)
    return commit
