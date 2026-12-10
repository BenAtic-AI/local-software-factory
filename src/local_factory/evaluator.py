"""Execute configured checks and retain evidence instead of trusting model claims."""

from __future__ import annotations

import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time
from typing import Any


_SAFE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")
_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


def _executed_test_count(argv: list[str], output: str) -> int | None:
    """Count executed (not only skipped/discovered) tests for supported runners."""
    output = _ANSI.sub("", output)
    lower_args = [arg.lower() for arg in argv]
    executable = Path(argv[0]).name.lower()
    if "unittest" in lower_args:
        counts = re.findall(r"\bRan\s+(\d+)\s+tests?\s+in\b", output)
        if not counts:
            return 0
        skipped = re.findall(r"\bskipped=(\d+)", output)
        return max(0, sum(map(int, counts)) - sum(map(int, skipped)))
    if "pytest" in lower_args or executable in {"pytest", "pytest.exe", "py.test"}:
        # Collection messages and skipped-only sessions are not passing test evidence.
        counts = re.findall(r"\b(\d+)\s+(?:passed|failed|xpassed)\b", output, re.I)
        return sum(map(int, counts))
    if executable in {"dotnet", "dotnet.exe"} and "test" in lower_args:
        counts = re.findall(r"\b(?:Passed|Failed)\s*:\s*(\d+)\b", output, re.I)
        if counts:
            return sum(map(int, counts))
        # Older VSTest output may put total and skipped counts on separate lines.
        totals = re.findall(r"\bTotal tests\s*:\s*(\d+)\b", output, re.I)
        skipped = re.findall(r"\bSkipped\s*:\s*(\d+)\b", output, re.I)
        return max(0, sum(map(int, totals)) - sum(map(int, skipped)))
    return None


def _terminate_process(proc: subprocess.Popen[Any]) -> None:
    if proc.poll() is not None:
        return
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    except ProcessLookupError:
        pass
    proc.wait(timeout=10)


def _tail(path: Path, limit: int = 24000) -> str:
    with path.open("rb") as stream:
        stream.seek(0, os.SEEK_END)
        size = stream.tell()
        stream.seek(max(0, size - limit))
        return stream.read().decode("utf-8", errors="replace")


def run_checks(worktree: Path, config: dict[str, Any], artifact_dir: Path) -> dict[str, Any]:
    worktree = Path(worktree).resolve()
    artifact_dir = Path(artifact_dir)
    commands = config.get("commands")
    if not isinstance(commands, list) or not commands:
        raise ValueError("At least one evaluation command is required; an empty gate cannot pass.")
    if not worktree.is_dir():
        raise ValueError("Evaluation workspace does not exist.")
    checked: list[tuple[dict[str, Any], list[str], float]] = []
    names: set[str] = set()
    for command in commands:
        if not isinstance(command, dict):
            raise ValueError("Each check must be a command object.")
        name = command.get("name", "")
        if not isinstance(name, str) or not _SAFE_NAME.fullmatch(name) or name in names:
            raise ValueError("Check names must be unique safe filenames.")
        names.add(name)
        args = command.get("argv")
        if not isinstance(args, list) or not args or any(
            not isinstance(arg, str) or not arg or "\x00" in arg for arg in args
        ):
            raise ValueError("A check needs an explicit nonempty argv array.")
        timeout = command.get("timeout_seconds", 120)
        if type(timeout) not in {int, float} or not 0 < timeout <= 3600:
            raise ValueError("Check timeout must be positive and no more than 3600 seconds.")
        if type(command.get("require_tests", False)) is not bool:
            raise ValueError("require_tests must be a boolean.")
        argv = [sys.executable if arg == "{python}" else arg for arg in args]
        checked.append((command, argv, float(timeout)))
    artifact_dir.mkdir(parents=True, exist_ok=True)
    results: list[dict[str, Any]] = []
    for command, argv, timeout in checked:
        name = command["name"]
        log_path = artifact_dir / f"{name}.log"
        started = time.monotonic()
        timed_out = False
        execution_error = ""
        exit_code = 1
        env = os.environ.copy()
        # Check processes do not need the harness web password or Copilot token.
        for key in ("FACTORY_PASSWORD", "COPILOT_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN",
                    "OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN"):
            env.pop(key, None)
        env["PYTHONUNBUFFERED"] = "1"
        with log_path.open("wb") as log:
            try:
                proc = subprocess.Popen(
                    argv, cwd=worktree, stdout=log, stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL,
                    env=env, shell=False, start_new_session=(os.name == "posix"),
                )
                try:
                    exit_code = proc.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    timed_out = True
                    _terminate_process(proc)
                    exit_code = 124
                    execution_error = f"Timed out after {timeout:g} seconds."
                    log.write(("\n" + execution_error + "\n").encode("utf-8"))
            except FileNotFoundError:
                exit_code = 127
                execution_error = f"Executable not found: {argv[0]}"
                log.write((execution_error + "\n").encode("utf-8"))
            except OSError as exc:
                execution_error = f"Could not execute check: {exc}"
                log.write((execution_error + "\n").encode("utf-8"))
        output = _tail(log_path)
        passed = exit_code == 0 and not timed_out
        test_count: int | None = None
        reason = execution_error
        if command.get("require_tests", False):
            test_count = _executed_test_count(argv, output)
            if test_count is None:
                passed = False
                reason = reason or "Cannot verify test execution: require_tests supports unittest, pytest and dotnet test."
            elif test_count < 1:
                passed = False
                reason = reason or "No executed tests were confirmed. Empty or skipped-only runs cannot pass."
        if not reason:
            reason = "Passed" if passed else f"Exited with code {exit_code}"
        excerpt = _ANSI.sub("", output).strip()[-3000:]
        results.append({
            "name": name, "argv": argv, "exit_code": exit_code, "passed": passed,
            "log_path": str(log_path.resolve()),
            "summary": reason + ("\n" + excerpt if excerpt else ""),
            "duration_seconds": round(time.monotonic() - started, 3),
            "timed_out": timed_out, "tests_executed": test_count,
        })
    passed_count = sum(result["passed"] for result in results)
    failures = [result["name"] for result in results if not result["passed"]]
    summary = f"{passed_count}/{len(results)} checks passed."
    if failures:
        summary += " Needs attention: " + ", ".join(failures) + "."
    return {"passed": not failures, "checks": results, "summary": summary}
