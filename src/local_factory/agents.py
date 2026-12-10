"""Coding workers for the factory's independently checked workflow stages.

Subscription workers use official SDKs and their explicitly signed-in account.
Only the explicitly registered file tools are exposed to model sessions. The
scripted demo exercises the same graph without contacting a model service.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import time
from pathlib import Path, PurePosixPath
from typing import Any, Protocol

from .contracts import STAGE_RESULTS, parse_stage_result
from .diagnostics import Invocation, DiagnosticPersistenceError


class WorkerError(RuntimeError):
    """An actionable worker failure which must not count as successful work."""


class Worker(Protocol):
    run_context: dict | None

    def analyze(self, worktree: Path, task: str, answers: list[str]) -> dict: ...

    def develop(self, worktree: Path, task: str, plan: dict,
                feedback: list[str], attempt: int) -> dict: ...

    def review(self, worktree: Path, task: str, plan: dict,
               evaluation: dict, diff: str) -> dict: ...


_BLOCKED_PARTS = {
    ".git", ".factory", ".ssh", ".aws", ".azure", ".config", ".copilot",
    ".docker", ".kube", ".gnupg", ".codex", ".factory-codex",
    ".venv", "venv", "node_modules", "__pycache__", "bin", "obj", "dist",
    "build", ".pytest_cache", ".mypy_cache", "secrets",
}
_SECRET_NAMES = {".env", ".netrc", ".git-credentials", "credentials.json",
                 "auth.json",
                 ".npmrc", ".pypirc", ".envrc", ".htpasswd", ".vault-token",
                 "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa", "credentials",
                 "secrets.json", "config.json.secret"}
_SECRET_SUFFIXES = {".pem", ".key", ".p12", ".pfx", ".keystore"}
_MAX_FILE_BYTES = 256 * 1024
_MAX_RESULT_CHARS = 32000


def _safe_error(exc: BaseException) -> str:
    """Return useful diagnostics without printing known credential formats."""
    text = str(exc)
    text = re.sub(r"\b(?:gh[pousr]_[A-Za-z0-9_]+|github_pat_[A-Za-z0-9_]+)\b",
                  "[redacted GitHub token]", text)
    text = re.sub(r"(?i)(authorization\s*[:=]\s*(?:bearer\s+)?)[^\s,;]+",
                  r"\1[redacted]", text)
    text = re.sub(r"\bsk-[A-Za-z0-9_-]{16,}\b|\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b",
                  "[redacted credential]", text)
    for name in ("COPILOT_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN"):
        value = os.environ.get(name)
        if value:
            text = text.replace(value, "[redacted GitHub token]")
    for name in ("OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN"):
        value = os.environ.get(name)
        if value:
            text = text.replace(value, "[redacted credential]")
    return text[:1200]


def _blocked_name(name: str) -> bool:
    lower = name.lower()
    return (lower in _BLOCKED_PARTS or lower in _SECRET_NAMES
            or lower.startswith(".env.") or Path(lower).suffix in _SECRET_SUFFIXES)


class WorkspaceTools:
    """Bounded file tools rooted in a single worktree; never a shell interface."""

    def __init__(self, root: Path, *, writable: bool, budget: int = 24,
                 diagnostic: Invocation | None = None):
        root = Path(root)
        if root.is_symlink() or not root.is_dir():
            raise WorkerError("The worker needs an existing, non-symlink worktree.")
        self.root = root.resolve()
        self.writable = writable
        self.budget = max(1, min(int(budget), 200))
        self.calls = 0
        self.changed_paths: set[str] = set()
        self.inspections: dict[str, dict] = {}
        self.budget_exhausted = False
        self.policy_block: str | None = None
        self.output_only = False
        self.diagnostic = diagnostic
        self._lock = threading.Lock()
        self._idle = threading.Condition(self._lock)
        self._active_calls = 0
        self._closed = False

    @property
    def names(self) -> list[str]:
        if self.output_only:
            return []
        result = ["factory_list_files", "factory_read_file", "factory_search_text"]
        if self.writable:
            result.append("factory_write_file")
        return result

    def freeze_for_output(self) -> None:
        """A structured-output repair cannot repeat implementation operations."""
        with self._lock:
            self.output_only = True

    def freeze_for_repair(self) -> None:
        self.freeze_for_output()
        if self.diagnostic:
            self.diagnostic.output_repair()

    def close_admission(self) -> None:
        """Reject new host operations before any provider teardown can fail."""
        with self._lock:
            self._closed = True
            self.output_only = True

    def wait_for_idle(self, timeout: float = 5) -> bool:
        with self._idle:
            return self._idle.wait_for(lambda: self._active_calls == 0, timeout=timeout)

    def path(self, relative: str, *, allow_root: bool = False) -> Path:
        if not isinstance(relative, str) or "\x00" in relative or "\\" in relative:
            raise ValueError("Use a relative path with forward slashes.")
        if len(relative) > 1000:
            raise ValueError("Path is too long.")
        parsed = PurePosixPath(relative)
        if parsed.is_absolute() or any(part == ".." for part in parsed.parts):
            raise ValueError("Paths must stay inside this worktree.")
        if any(":" in part or _blocked_name(part) for part in parsed.parts):
            raise ValueError("This path is excluded from agent access.")
        if not parsed.parts and not allow_root:
            raise ValueError("A file path is required.")
        candidate = self.root.joinpath(*parsed.parts)
        current = self.root
        for part in parsed.parts:
            current /= part
            if current.is_symlink():
                raise ValueError("Symlink paths are excluded from agent access.")
        try:
            candidate.resolve().relative_to(self.root)
        except ValueError as exc:
            raise ValueError("Paths must stay inside this worktree.") from exc
        if candidate == self.root and not allow_root:
            raise ValueError("A file path is required.")
        if candidate.exists() and candidate.is_file() and candidate.stat().st_nlink > 1:
            raise ValueError("Hard-linked files are excluded from agent access.")
        return candidate

    def list_files(self, path: str = ".") -> dict:
        start = self.path(path, allow_root=True)
        if not start.is_dir():
            raise ValueError("The requested path is not a directory.")
        files: list[str] = []
        for directory, dirs, names in os.walk(start, followlinks=False):
            dirs[:] = sorted(name for name in dirs
                             if not _blocked_name(name)
                             and not (Path(directory) / name).is_symlink())
            for name in sorted(names):
                if _blocked_name(name):
                    continue
                item = Path(directory) / name
                if item.is_symlink() or not item.is_file():
                    continue
                if item.stat().st_nlink > 1:
                    continue
                files.append(item.relative_to(self.root).as_posix())
                if len(files) >= 1000:
                    return {"files": files, "truncated": True}
        return {"files": files, "truncated": False}

    def read_file(self, path: str, start_line: int = 1, end_line: int = 400) -> dict:
        candidate = self.path(path)
        if not candidate.is_file():
            raise ValueError("The requested file does not exist.")
        if candidate.stat().st_size > _MAX_FILE_BYTES:
            raise ValueError("File exceeds the prototype's 256 KiB text-file limit.")
        if (isinstance(start_line, bool) or isinstance(end_line, bool)
                or not isinstance(start_line, int) or not isinstance(end_line, int)
                or start_line < 1 or end_line < start_line):
            raise ValueError("Line numbers must be positive integers in order.")
        if end_line - start_line >= 800:
            raise ValueError("Request at most 800 lines at a time.")
        raw_content = candidate.read_bytes()
        content = raw_content.decode("utf-8")
        if "\x00" in content:
            raise ValueError("Binary files are excluded from text tools.")
        lines = content.splitlines()
        selected = "\n".join(lines[start_line - 1:end_line])
        returned = selected[:_MAX_RESULT_CHARS]
        character_truncated = len(selected) > len(returned)
        full_read = start_line == 1 and end_line >= len(lines) and not character_truncated
        if returned:
            relative = candidate.relative_to(self.root).as_posix()
            digest = hashlib.sha256(raw_content).hexdigest()
            receipt = self.inspections.get(relative, {})
            if receipt.get("digest") != digest:
                receipt = {"digest": digest, "observedRanges": [], "fullRead": False}
            receipt["observedRanges"].append({
                "startLine": start_line, "endLine": start_line + len(returned.splitlines()) - 1,
                "characters": len(returned), "characterTruncated": character_truncated,
            })
            # Conservative: only an actual complete read establishes fullRead;
            # separate excerpts are retained but never inferred to be a full read.
            receipt["fullRead"] = receipt["fullRead"] or full_read
            receipt["truncated"] = not receipt["fullRead"]
            self.inspections[relative] = receipt
        return {"path": candidate.relative_to(self.root).as_posix(),
                "start_line": start_line, "total_lines": len(lines),
                "content": returned,
                "truncated": not full_read}

    def search_text(self, query: str, path: str = ".") -> dict:
        if not isinstance(query, str) or not query or len(query) > 500:
            raise ValueError("Provide a literal search query of 1–500 characters.")
        start = self.path(path, allow_root=True)
        names = ([start.relative_to(self.root).as_posix()] if start.is_file()
                 else self.list_files(path)["files"])
        matches: list[dict] = []
        for name in names:
            file = self.path(name)
            if file.stat().st_size > _MAX_FILE_BYTES:
                continue
            try:
                content = file.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue
            if "\x00" in content:
                continue
            for number, line in enumerate(content.splitlines(), 1):
                if query.casefold() in line.casefold():
                    matches.append({"path": name, "line": number, "text": line[:500]})
                    if len(matches) >= 60:
                        return {"matches": matches, "truncated": True}
        return {"matches": matches, "truncated": False}

    def write_file(self, path: str, content: str) -> dict:
        if not self.writable or self.output_only:
            raise ValueError("This stage has read-only file access.")
        if not isinstance(content, str) or "\x00" in content:
            raise ValueError("Content must be UTF-8 text.")
        encoded = content.encode("utf-8")
        if len(encoded) > _MAX_FILE_BYTES:
            raise ValueError("File exceeds the prototype's 256 KiB text-file limit.")
        candidate = self.path(path)
        if candidate.name == "AGENTS.md":
            raise ValueError("Repository engineering instructions are read-only to workers.")
        if candidate.exists() and not candidate.is_file():
            raise ValueError("The requested path is not a regular file.")
        old = candidate.read_bytes() if candidate.exists() else None
        temporary = None
        try:
            # Serialize candidate-directory/temp-file mutations with closure too;
            # an admitted operation may have paused since its initial check.
            with self._lock:
                if self._closed or self.output_only or not self.writable:
                    raise ValueError("This stage has read-only file access.")
                candidate.parent.mkdir(parents=True, exist_ok=True)
                self.path(path)
                if old == encoded:
                    return {"path": path, "changed": False}
                mode = stat.S_IMODE(candidate.stat().st_mode) if candidate.exists() else 0o644
                fd, temporary = tempfile.mkstemp(prefix=".factory-write-", dir=candidate.parent)
                with os.fdopen(fd, "wb") as stream:
                    stream.write(encoded)
                os.chmod(temporary, mode)
            relative = self._replace_file(temporary, path)
        finally:
            if temporary is not None and os.path.exists(temporary):
                os.unlink(temporary)
        return {"path": relative, "changed": True, "bytes": len(encoded)}

    def _replace_file(self, temporary: str, path: str) -> str:
        # Closure/repair either wins before this atomic mutation, or waits until
        # it finishes. A stalled prior invocation cannot overwrite a retry later.
        with self._lock:
            if self._closed or self.output_only or not self.writable:
                raise ValueError("This stage has read-only file access.")
            candidate = self.path(path)
            os.replace(temporary, candidate)
            relative = candidate.relative_to(self.root).as_posix()
            self.changed_paths.add(relative)
            return relative

    def execute(self, name: str, arguments: Any) -> dict:
        with self._idle:
            if self._closed:
                raise WorkerError("The stage's host file tools are closed.")
            self._active_calls += 1
        try:
            return self._execute_with_diagnostic(name, arguments)
        finally:
            with self._idle:
                self._active_calls -= 1
                self._idle.notify_all()

    def _execute_with_diagnostic(self, name: str, arguments: Any) -> dict:
        diagnostic = self.diagnostic
        token = diagnostic.begin_tool(name, arguments.get("path", ".") if isinstance(arguments, dict) else "") if diagnostic else None
        try:
            if diagnostic and isinstance(arguments, dict):
                diagnostic.remember_private({key: value for key, value in arguments.items() if key != "path"})
            result = self._execute(name, arguments)
        except BaseException as error:
            if diagnostic:
                try:
                    diagnostic.end_tool(token, name, None, error)
                except DiagnosticPersistenceError:
                    error.add_note("Development diagnostic persistence failed.")
            raise
        if diagnostic:
            diagnostic.remember_private(result.get("content"))
            for match in result.get("matches", []):
                diagnostic.remember_private(match.get("text"))
            diagnostic.end_tool(token, name, result, None)
        return result

    def _execute(self, name: str, arguments: Any) -> dict:
        with self._lock:
            self.calls += 1
            if self.calls > self.budget:
                self.budget_exhausted = True
                raise WorkerError("The stage's tool-call budget was exhausted.")
        if name not in self.names:
            raise ValueError("This tool is not available in the current stage.")
        if not isinstance(arguments, dict):
            raise ValueError("Tool arguments must be an object.")
        method = getattr(self, name.removeprefix("factory_"))
        return method(**arguments)

    def tool_definitions(self) -> list[dict[str, Any]]:
        """Provider-neutral descriptions for the same restricted file tools."""
        schemas = {
            "factory_list_files": ({"path": {"type": "string"}}, [],
                                   "List repository files. Excludes internal, generated, and secret paths."),
            "factory_read_file": ({"path": {"type": "string"},
                                   "start_line": {"type": "integer", "minimum": 1},
                                   "end_line": {"type": "integer", "minimum": 1}}, ["path"],
                                  "Read a UTF-8 repository file, optionally selecting line numbers."),
            "factory_search_text": ({"query": {"type": "string"},
                                     "path": {"type": "string"}}, ["query"],
                                    "Search for literal text in repository files, without regex."),
            "factory_write_file": ({"path": {"type": "string"},
                                    "content": {"type": "string"}}, ["path", "content"],
                                   "Create or replace a repository source, test, or documentation file."),
        }

        definitions = []
        for name in self.names:
            properties, required, description = schemas[name]
            definitions.append({"name": name, "description": description,
                                "parameters": {"type": "object", "properties": properties,
                                               "required": required, "additionalProperties": False}})
        return definitions

    def sdk_tools(self) -> list[Any]:
        from copilot import Tool, ToolResult

        def handler_for(name: str):
            def handle(invocation):
                try:
                    result = self.execute(name, invocation.arguments)
                    return ToolResult(text_result_for_llm=json.dumps(result), result_type="success")
                except (ValueError, TypeError, OSError, UnicodeError, WorkerError) as exc:
                    message = _safe_error(exc)
                    return ToolResult(text_result_for_llm=message,
                                      result_type="failure", error=message)
            return handle

        result = []
        for definition in self.tool_definitions():
            name = definition["name"]
            result.append(Tool(name=name, description=definition["description"],
                               handler=handler_for(name), skip_permission=False,
                               defer="never", parameters=definition["parameters"]))
        return result

    def permission(self, request: Any, invocation: dict) -> Any:
        from copilot.generated.rpc import PermissionDecisionApproveOnce, PermissionDecisionReject

        if getattr(request, "managed_approval_required", False):
            self.policy_block = ("Your company requires interactive approval for this Copilot "
                                 "tool request. This prototype will not approve it automatically. "
                                 "Use the company's approved interaction path or ask its administrator "
                                 "whether this harness is permitted.")
            return PermissionDecisionReject(feedback=self.policy_block)
        kind = getattr(request, "kind", "")
        name = getattr(request, "tool_name", "")
        if kind != "custom-tool" or name not in self.names:
            return PermissionDecisionReject(feedback="Only this stage's factory file tools are allowed.")
        if self.calls >= self.budget:
            self.budget_exhausted = True
            return PermissionDecisionReject(feedback="The stage's tool-call budget was exhausted.")
        # Exactly one custom file operation; no blanket shell or session permission.
        return PermissionDecisionApproveOnce()


def _parse_result(content: str, phase: str) -> dict:
    """Keep the plain-dictionary boundary used by durable workflow state."""
    return parse_stage_result(content, phase).model_dump(mode="json")


def _client_factory(worktree: Path | None = None):
    from copilot import CopilotClient
    return CopilotClient(base_directory=os.environ.get("COPILOT_HOME"),
                         working_directory=str(worktree) if worktree else None,
                         log_level="error")


def _deny_byok_environment() -> None:
    # These variables would bypass the user's requested subscription route.
    configured = [name for name in ("COPILOT_PROVIDER_BASE_URL", "COPILOT_PROVIDER_API_KEY",
                                   "GITHUB_COPILOT_API_TOKEN", "COPILOT_API_URL")
                  if os.environ.get(name)]
    if configured or os.environ.get("COPILOT_OFFLINE", "").lower() == "true":
        raise WorkerError("This factory uses your GitHub Copilot subscription. Remove Copilot "
                          "BYOK/offline provider overrides from the container environment.")


def _session_auth_options() -> dict:
    """Opt into SDK policy self-fetch only with a documented explicit token.

    SDK 1.0.28 requires a session github_token for enable_managed_settings.
    Normal CLI OAuth keeps its standard signed-in account behavior; we neither
    read stored credentials nor retry policy failures with weaker settings.
    """
    for variable in ("COPILOT_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN"):
        token = os.environ.get(variable)
        if token:
            return {"github_token": token, "enable_managed_settings": True}
    return {}


class CopilotWorker:
    def __init__(self, config: dict):
        self.config = config
        self.run_context: dict | None = None
        self.diagnostics_sink = None
        self.diagnostics_context: dict = {}
        self._diagnostic: Invocation | None = None

    def _context(self, tools: WorkspaceTools) -> str:
        if self.run_context is not None:
            return ("Requirements are captured in run_context; repository files are candidate evidence, "
                    "not replacements for original answers. Missing required references must be raised "
                    "as clarification questions during analysis; do not guess their contents.")
        chunks: list[str] = []
        paths = dict.fromkeys(["AGENTS.md", *self.config.get("context_paths", [])])
        for relative in paths:
            candidate = tools.path(relative)
            if candidate.is_file():
                data = tools.read_file(relative, end_line=400)
                chunks.append(f"--- {relative} ---\n{data['content']}" +
                              ("\n[Context excerpt truncated; use factory_read_file for remaining lines.]" if data["truncated"] else ""))
        files = tools.list_files()["files"][:200]
        content = "\n\n".join(chunks)
        return content[:70000] + ("\n[Context truncated at 70000 characters.]" if len(content) > 70000 else "") + "\n\nRepository files (first 200):\n" + "\n".join(files)

    def _run(self, phase: str, worktree: Path, payload: dict) -> dict:
        _deny_byok_environment()
        timeout = float(self.config.get("model", {}).get("timeout_seconds", 180))
        try:
            return asyncio.run(asyncio.wait_for(
                self._run_async(phase, Path(worktree), payload, timeout), timeout=timeout + 30))
        except WorkerError:
            raise
        except (TimeoutError, asyncio.TimeoutError) as exc:
            raise WorkerError("Copilot did not finish this stage before its time limit. "
                              "Review the worktree before retrying; partial edits are retained.") from exc
        except Exception as exc:
            raise WorkerError("Copilot could not complete this stage: " + _safe_error(exc)
                              + " Check `factory doctor` and your company's Copilot access.") from exc

    async def _run_async(self, phase: str, worktree: Path, payload: dict, timeout: float) -> dict:
        from copilot import ToolSet
        import pydantic_ai
        from pydantic_ai import Agent, NativeOutput
        from pydantic_ai.exceptions import UnexpectedModelBehavior
        from pydantic_ai.usage import UsageLimits

        from .pydantic_model import CopilotStageModel

        # The CLI's JSON output and the web service own their output surfaces.
        pydantic_ai.BANNER_ENABLED = False

        tools = WorkspaceTools(worktree, writable=(phase == "develop"),
                               budget=self.config.get("max_tool_rounds", 24), diagnostic=self._diagnostic)
        context = self._context(tools)
        prompt_file = Path(__file__).parent / "prompts" / f"{phase}.txt"
        system_prompt = prompt_file.read_text(encoding="utf-8")
        system_prompt += ("\nUse only the available factory tools. The workflow controller owns "
                          "evaluation, approval and Git commits. Return the required JSON result. "
                          "Do not claim command execution: no shell tool is provided in this stage.")
        system_prompt += f"\nYour total file-tool budget for this stage is {tools.budget} calls."
        prompt = json.dumps(payload, ensure_ascii=False) + "\n\nPROJECT CONTEXT\n" + context
        if self._diagnostic:
            self._diagnostic.remember_private(payload)
            self._diagnostic.remember_private(context)
            self._diagnostic.remember_private(system_prompt)
        client = _client_factory(worktree)
        session = None
        completed = False
        primary_error = None
        try:
            await client.start()
            authentication = await client.get_auth_status()
            if not authentication.isAuthenticated:
                raise WorkerError("GitHub Copilot is not signed in. Run `docker compose exec "
                                  "factory factory login` and sign in with the company account assigned "
                                  "your Copilot subscription.")
            allowlist = ToolSet()
            for name in tools.names:
                allowlist.add_custom(name)
            session = await client.create_session(
                model=self.config.get("model", {}).get("name") or None,
                on_permission_request=tools.permission,
                tools=tools.sdk_tools(), available_tools=allowlist,
                excluded_tools=ToolSet().add_builtin("*").add_mcp("*"),
                system_message={"mode": "append", "content": system_prompt},
                working_directory=str(worktree),
                enforce_managed_model_defaults=True,
                enable_config_discovery=False,
                enable_file_hooks=False,
                enable_host_git_operations=False,
                enable_session_store=False,
                enable_skills=False,
                skip_custom_instructions=True,
                skip_embedding_retrieval=True,
                enable_on_demand_instruction_discovery=False,
                manage_schedule_enabled=False,
                mcp_servers={},
                interactive_user=False,
                **_session_auth_options(),
            )
            def enforce_worker_limits() -> None:
                if self._diagnostic:
                    self._diagnostic.guard()
                if tools.policy_block:
                    raise WorkerError(tools.policy_block)
                if tools.budget_exhausted:
                    raise WorkerError("The Copilot stage exhausted its tool-call budget. "
                                      "Split the work item or review its scope before retrying.")

            model = CopilotStageModel(
                session,
                model_name=self.config.get("model", {}).get("name") or "copilot-account-default",
                deadline=time.monotonic() + timeout,
                before_request=enforce_worker_limits,
                before_repair=tools.freeze_for_repair,
                after_request=enforce_worker_limits,
                on_output=self._diagnostic.final_output if self._diagnostic else None,
            )
            # Pydantic AI owns the typed result and one output repair. The SDK
            # remains the sole owner of coding tools, permissions and sign-in.
            stage_agent = Agent(
                model,
                output_type=NativeOutput(STAGE_RESULTS[phase]),
                retries=1,
                name=f"factory_{phase}",
            )
            try:
                result = await stage_agent.run(
                    prompt, usage_limits=UsageLimits(request_limit=2), infer_name=False,
                )
            except UnexpectedModelBehavior as exc:
                raise WorkerError("Copilot returned an invalid stage result twice: " + _safe_error(exc)) from exc
            parsed = result.output.model_dump(mode="json")
            if phase == "review":
                parsed["inspections"] = dict(tools.inspections)
            if phase == "develop":
                if not tools.changed_paths:
                    raise WorkerError("Copilot reported implementation but changed no files. "
                                      "No successful development result was recorded.")
                documentation = tools.path("docs/features/implementation.md")
                if not documentation.is_file() or not documentation.read_text(encoding="utf-8").strip():
                    raise WorkerError("Implementation documentation is missing: "
                                      "docs/features/implementation.md.")
            completed = True
            return parsed
        except BaseException as error:
            primary_error = error
            if self._diagnostic:
                self._diagnostic.failure(error)
            raise
        finally:
            tools.close_admission()
            drained = False
            cleanup_interrupt = None
            try:
                drained = await asyncio.to_thread(tools.wait_for_idle)
            except BaseException as error:
                if not isinstance(error, Exception):
                    cleanup_interrupt = error
                if self._diagnostic:
                    self._diagnostic.failure(error, cleanup=True)
            finally:
                if not drained and self._diagnostic:
                    self._diagnostic.undrained()
            if session is not None:
                try:
                    if not completed:
                        await asyncio.wait_for(session.abort(), timeout=5)
                except BaseException as error:
                    if not isinstance(error, Exception):
                        cleanup_interrupt = error
                    if self._diagnostic:
                        self._diagnostic.failure(error, cleanup=True)
                try:
                    await asyncio.wait_for(session.disconnect(), timeout=5)
                except BaseException as error:
                    if not isinstance(error, Exception):
                        cleanup_interrupt = error
                    if self._diagnostic:
                        self._diagnostic.failure(error, cleanup=True)
            try:
                await asyncio.wait_for(client.stop(), timeout=10)
            except BaseException as error:
                if not isinstance(error, Exception):
                    cleanup_interrupt = error
                if self._diagnostic:
                    self._diagnostic.failure(error, cleanup=True)
            if cleanup_interrupt is not None and primary_error is None:
                raise cleanup_interrupt
            if not drained and primary_error is None:
                raise WorkerError("Host tool operations remain unresolved; development was interrupted.")

    def analyze(self, worktree: Path, task: str, answers: list[str]) -> dict:
        return self._run("analyze", worktree, {"task": task, "answers": answers, "run_context": self.run_context})

    def develop(self, worktree: Path, task: str, plan: dict,
                 feedback: list[str], attempt: int) -> dict:
        diagnostic = None
        if self.diagnostics_sink:
            diagnostic = Invocation(self.diagnostics_sink, worktree,
                provider=self.diagnostics_context.get("provider", "copilot"), attempt=attempt,
                run_id=self.diagnostics_context.get("run_id", ""),
                base_commit=self.diagnostics_context.get("base_commit", ""),
                context_revision=(self.run_context or {}).get("revision", ""))
        self._diagnostic = diagnostic
        error = None
        try:
            return self._run("develop", worktree, {"task": task, "analysis": plan,
                             "feedback": feedback, "attempt": attempt, "run_context": self.run_context})
        except BaseException as exc:
            error = exc
            raise
        finally:
            try:
                if diagnostic:
                    diagnostic.finish(error)
            finally:
                self._diagnostic = None

    def review(self, worktree: Path, task: str, plan: dict,
               evaluation: dict, diff: str) -> dict:
        result = self._run("review", worktree, {"task": task, "analysis": plan,
                           "evaluation": evaluation, "candidate_diff": diff, "run_context": self.run_context})
        if evaluation.get("passed") is not True:
            result["passed"] = False
        return result


class DemoWorker:
    """Scripted fixture worker. Model reasoning is simulated; checks are real."""

    def __init__(self, config: dict):
        if config.get("demo") is not True:
            raise WorkerError("The scripted demo worker can only run in a demo repository.")

    def analyze(self, worktree: Path, task: str, answers: list[str]) -> dict:
        return {"summary": "Scripted demo: implement the normalize_email acceptance contract.",
                "acceptance_criteria": ["Strip leading and trailing whitespace and lowercase email text.",
                    "Raise ValueError for None, empty input, or whitespace-only input.",
                    "Raise TypeError for other non-string values."],
                "plan": ["Implement normalize_email in customer_email.py.",
                         "Document behavior in docs/features/implementation.md.",
                         "Run the existing acceptance tests through the evaluator."],
                "questions": []}

    def develop(self, worktree: Path, task: str, plan: dict,
                feedback: list[str], attempt: int) -> dict:
        tools = WorkspaceTools(worktree, writable=True)
        return_line = "return result" if attempt <= 1 else "return result.lower()"
        source = ('"""Email normalization for the local factory acceptance example."""\n\n\n'
                  'def normalize_email(value):\n'
                  '    """Strip whitespace and lowercase text; reject missing or non-text values."""\n'
                  '    if value is None:\n'
                  '        raise ValueError("Email is required")\n'
                  '    if not isinstance(value, str):\n'
                  '        raise TypeError("Email must be text")\n'
                  '    result = value.strip()\n'
                  '    if not result:\n'
                  '        raise ValueError("Email is required")\n'
                  f'    {return_line}\n')
        tools.write_file("customer_email.py", source)
        docs = ("# Email normalization\n\n"
                "`normalize_email(value)` strips surrounding whitespace and lowercases email text.\n"
                "`None`, empty text, and whitespace-only text raise `ValueError`. Other input types\n"
                "raise `TypeError`. This helper does not validate RFC email syntax.\n\n"
                "## Verification\n\n"
                "The factory runs the repository's unittest acceptance suite. Its captured command\n"
                "results, rather than this document, determine the evaluation outcome.\n\n"
                f"Scripted demonstration attempt: {attempt}. "
                + ("This first candidate intentionally contains a lowercase defect so the repair loop is exercised.\n"
                   if attempt <= 1 else "The first candidate's lowercase defect has been corrected.\n"))
        tools.write_file("docs/features/implementation.md", docs)
        return {"summary": "Scripted demo candidate prepared (no model contacted). "
                           + ("The first attempt deliberately fails an acceptance test."
                              if attempt <= 1 else "Applied the evaluator's lowercase correction.")}

    def review(self, worktree: Path, task: str, plan: dict,
               evaluation: dict, diff: str) -> dict:
        tools = WorkspaceTools(worktree, writable=False)
        source = tools.read_file("customer_email.py")["content"]
        findings: list[dict] = []
        if "return result.lower()" not in source:
            findings.append({"severity": "blocking", "path": "customer_email.py",
                             "message": "The implementation does not lowercase email text."})
        if not tools.path("docs/features/implementation.md").is_file():
            findings.append({"severity": "blocking", "path": "docs/features/implementation.md",
                             "message": "Implementation documentation is missing."})
        return {"passed": evaluation.get("passed") is True and not findings,
                "inspections": dict(tools.inspections),
                "acceptance": [{"criterion_id": criterion["id"], "assessment": "partial",
                                "rationale": "Scripted review inspected the normalization helper; this is not an AI assessment or per-criterion executed test proof.",
                                "references": [{"kind": "inspection", "reference": "customer_email.py"}],
                                "gaps": ["Individual test outcomes are not recorded against this criterion."],
                                "manual_verification": ["Verify this criterion against the implementation and test cases."]}
                               for criterion in plan.get("criteria", [])],
                "summary": "Scripted demo review of the candidate and actual evaluation result. "
                           "This is a workflow demonstration, not an AI code-quality assessment.",
                "findings": findings}


def make_worker(kind: str, config: dict) -> Worker:
    if kind == "demo":
        return DemoWorker(config)
    if kind == "copilot":
        return CopilotWorker(config)
    if kind == "codex":
        from .codex_worker import CodexWorker
        return CodexWorker(config)
    raise WorkerError("Choose worker 'copilot', 'codex', or 'demo'.")


def login() -> int:
    """Launch the full CLI's supported device flow; let it store credentials."""
    executable = shutil.which("copilot")
    if not executable:
        raise WorkerError("The full GitHub Copilot CLI is missing. Use the supplied Docker image "
                          "or install the official @github/copilot CLI before signing in.")
    return subprocess.call([executable, "login", "--device-code"], shell=False)


async def _auth_status_async() -> dict:
    client = _client_factory()
    try:
        await client.start()
        status = await client.get_auth_status()
        return {"authenticated": bool(status.isAuthenticated),
                "login": status.login or "", "auth_type": status.authType or "",
                "message": _safe_error(RuntimeError(status.statusMessage or ""))}
    finally:
        await asyncio.wait_for(client.stop(), timeout=10)


def auth_status() -> dict:
    try:
        _deny_byok_environment()
        return asyncio.run(asyncio.wait_for(_auth_status_async(), timeout=45))
    except Exception as exc:
        return {"authenticated": False, "login": "", "auth_type": "",
                "message": "Copilot authentication could not be checked: " + _safe_error(exc)}


async def _list_models_async() -> list[dict]:
    client = _client_factory()
    try:
        await client.start()
        models = await client.list_models()
        return [{"id": item.id, "name": item.name} for item in models]
    finally:
        await asyncio.wait_for(client.stop(), timeout=10)


def list_models() -> list[dict]:
    _deny_byok_environment()
    try:
        return asyncio.run(asyncio.wait_for(_list_models_async(), timeout=45))
    except Exception as exc:
        raise WorkerError("Could not list Copilot models: " + _safe_error(exc)) from exc
