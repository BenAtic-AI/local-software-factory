"""Bounded, non-authorizing Develop receipts. Only the event journal owns storage.

At most 64 tool entries (the most recent), 2,000 final-output characters and
240 error characters are retained per snapshot. Updates are synchronous and a
failed sink is sticky: it can never turn into an unaudited successful invocation.
"""

from __future__ import annotations

import copy
import json
import os
import re
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Callable

MAX_TOOLS = 64
MAX_OUTPUT = 2000
MAX_SNAPSHOT_BYTES = 40000
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z")
_TREE = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})\Z")
_TOOLS = {"factory_list_files", "factory_read_file", "factory_search_text", "factory_write_file"}
_SAFE_ERROR_TYPES = {"RuntimeError", "ValueError", "TypeError", "OSError", "PermissionError",
                     "FileNotFoundError", "UnicodeError", "UnicodeDecodeError", "TimeoutError",
                     "WorkerError", "DiagnosticPersistenceError", "DiagnosticClosedError",
                     "CancelledError", "AssertionError", "IndexError", "ProviderError"}
_CATEGORIES = {
    "unknown_evidence": "Evidence is incomplete; inspect the candidate before retrying.",
    "no_calls": "No file tools were called; inspect provider access and the work item.",
    "read_only": "Only inspection tools were called; review the requirement before retrying.",
    "failed_writes": "Writes failed; inspect tool failures before retrying.",
    "identical_writes": "Writes reproduced existing bytes; inspect the candidate and requirement.",
    "net_no_change": "Successful writes left no net change; inspect restored bytes and scope.",
    "changed_candidate": "Candidate bytes changed; existing evaluation and review gates still apply.",
}
_TOOL_ACTIONS = {
    "Use a relative path with forward slashes.": "Use a relative POSIX path inside the candidate worktree.",
    "Path is too long.": "Shorten the relative target path; do not bypass path validation.",
    "Paths must stay inside this worktree.": "Choose a target inside the candidate worktree; do not use parent traversal or absolute paths.",
    "This path is excluded from agent access.": "Choose an allowed source or documentation path; protected paths remain inaccessible.",
    "A file path is required.": "Provide a relative file path, not the worktree root.",
    "Symlink paths are excluded from agent access.": "Choose a regular worktree file; symlink access remains prohibited.",
    "Hard-linked files are excluded from agent access.": "Choose a regular worktree file; hard-link access remains prohibited.",
    "The requested path is not a directory.": "Use a directory for listing files.",
    "The requested file does not exist.": "List the candidate files and choose an existing file to inspect.",
    "File exceeds the prototype's 256 KiB text-file limit.": "Keep file operations within the 256 KiB limit; split the work rather than bypassing the bound.",
    "Line numbers must be positive integers in order.": "Use a positive, ordered start/end line range.",
    "Request at most 800 lines at a time.": "Inspect the file in ranges of at most 800 lines.",
    "Binary files are excluded from text tools.": "Use a UTF-8 text source file; binary access remains prohibited.",
    "Provide a literal search query of 1–500 characters.": "Use a nonempty literal search query of at most 500 characters.",
    "This stage has read-only file access.": "Do not write after output repair or teardown begins; inspect the retained candidate before retrying.",
    "Content must be UTF-8 text.": "Provide UTF-8 text without binary null characters.",
    "Repository engineering instructions are read-only to workers.": "Keep AGENTS.md unchanged; choose an allowed implementation file.",
    "The requested path is not a regular file.": "Choose a regular source file, not a directory or special file.",
    "This tool is not available in the current stage.": "Use only the current stage's allowed tools; do not repeat operations during output repair.",
    "Tool arguments must be an object.": "Supply the registered tool's object-shaped input schema.",
    "The stage's host file tools are closed.": "Do not send tool calls after teardown; inspect the candidate before retrying.",
}


def sanitize(value: Any, limit: int = MAX_OUTPUT) -> str:
    """Sanitize BEFORE truncation, including credentials crossing the bound."""
    if not isinstance(value, str):
        return ""
    text = value
    for key, secret in os.environ.items():
        if secret and re.search(r"TOKEN|SECRET|PASSWORD|API_KEY|CREDENTIAL", key, re.I):
            text = text.replace(secret, "[redacted]")
    text = re.sub(r"```.*?(?:```|\Z)", "[content omitted]", text, flags=re.S)
    text = re.sub(r"<(think|analysis|reasoning|tool_call|tool_result)\b[^>]*>.*?(?:</\1>|\Z)",
                  "[private content omitted]", text, flags=re.S | re.I)
    text = re.sub(r"-----BEGIN [^-]+-----.*?(?:-----END [^-]+-----|\Z)", "[redacted]", text, flags=re.S)
    text = re.sub(r"\b(?:gh[pousr]_[\w]+|github_pat_[\w]+|sk-[\w-]+|eyJ[\w-]+\.[\w-]+\.[\w-]+)\b", "[redacted]", text)
    text = re.sub(
        r'''\b(?:authorization|password|passwd|secret|token|api[_-]?key|credential)\b["']?\s*[:=]\s*(?:bearer\s+)?(?:"(?:\\.|[^"\\])*(?:"|\Z)|'(?:\\.|[^'\\])*(?:'|\Z)|[^\s,;}]+)''',
        "[redacted]", text, flags=re.I | re.S)
    text = re.sub(r"\b[a-zA-Z][a-zA-Z0-9+.-]*://\S+", "[URL omitted]", text)
    text = re.sub(r"(?<!\w)(?:[A-Za-z]:[\\/]|/)[^\s\"'<>]+", "[absolute path omitted]", text)
    return "".join(c for c in text if c in "\n\t" or (ord(c) >= 32 and ord(c) != 127))[:limit]


def safe_path(value: Any) -> str:
    if not isinstance(value, str) or not value or len(value) > 160 or sanitize(value, 160) != value:
        return ""
    if any(ord(c) < 32 for c in value) or "\\" in value or ":" in value:
        return ""
    parsed = PurePosixPath(value)
    # Import lazily: WorkspaceTools uses this module too.
    from .agents import _blocked_name
    if parsed.is_absolute() or ".." in parsed.parts or any(_blocked_name(p) for p in parsed.parts):
        return ""
    return parsed.as_posix()


def public_diagnostic(value: Any) -> dict | None:
    """Validate and allowlist schema v1 for both durable writes and projection."""
    if not isinstance(value, dict) or type(value.get("schema_version")) is not int or value["schema_version"] != 1:
        return None
    identifier = value.get("invocation_id")
    if not isinstance(identifier, str) or not _ID.fullmatch(identifier) or sanitize(identifier) != identifier:
        return None
    if not isinstance(value.get("status"), str) or value["status"] not in {"running", "completed", "failed", "interrupted"}:
        return None
    if not isinstance(value.get("provider"), str) or value["provider"] not in {"copilot", "codex"} or type(value.get("attempt")) is not int or value["attempt"] < 1:
        return None
    result = {"schema_version": 1, "invocation_id": identifier, "provider": value["provider"],
              "attempt": value["attempt"], "status": value["status"]}
    was_truncated = value.get("truncated") is True
    for key in ("run_id", "context_revision"):
        raw = value.get(key, "")
        result[key] = raw if isinstance(raw, str) and _ID.fullmatch(raw) and sanitize(raw) == raw else ""
    category = value.get("category")
    result["category"] = category if isinstance(category, str) and category in _CATEGORIES else "unknown_evidence"
    for key, limit in (("summary", 400), ("next_action", 400), ("final_output", MAX_OUTPUT), ("error", 240)):
        result[key] = sanitize(value.get(key, ""), limit)
        was_truncated |= isinstance(value.get(key), str) and len(value[key]) > limit
    for key in ("candidate_before", "candidate_after", "baseline_tree"):
        raw = value.get(key, "")
        result[key] = raw if isinstance(raw, str) and _TREE.fullmatch(raw) else ""
    for key in ("preexisting_changes", "net_changes"):
        result[key] = value.get(key) if type(value.get(key)) is bool else None
    result["truncated"] = was_truncated
    for key in ("started_at", "updated_at", "finished_at"):
        raw = value.get(key, "")
        if isinstance(raw, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}T[0-9:.+Z-]{8,32}", raw):
            result[key] = raw
    if "cleanup_error" in value:
        result["cleanup_error"] = sanitize(value["cleanup_error"], 240)
    result["tools"] = []
    tools = value.get("tools", [])
    if not isinstance(tools, list):
        tools = []
        result["truncated"] = True
    if len(tools) > MAX_TOOLS:
        result["truncated"] = True
    for item in tools[-MAX_TOOLS:]:
        if (not isinstance(item, dict) or type(item.get("sequence")) is not int or item["sequence"] < 1
                or not isinstance(item.get("name"), str) or item["name"] not in _TOOLS
                or not isinstance(item.get("status"), str) or item["status"] not in {"running", "succeeded", "failed"}):
            result["truncated"] = True
            continue
        duration = item.get("duration_seconds")
        result["tools"].append({"sequence": item["sequence"], "name": item["name"],
            "path": safe_path(item.get("path")), "status": item["status"],
            "changed": item.get("changed") if type(item.get("changed")) is bool else None,
            "duration_seconds": round(duration, 6) if type(duration) in {float, int} and 0 <= duration <= 86400 else None,
            "error": sanitize(item.get("error", ""), 240)})
    # JSON uses ensure_ascii=True here to enforce a conservative byte bound.
    while len(json.dumps(result).encode()) > MAX_SNAPSHOT_BYTES and result["tools"]:
        result["tools"].pop(0)
        result["truncated"] = True
    if len(json.dumps(result).encode()) > MAX_SNAPSHOT_BYTES:
        result["final_output"] = result["final_output"][:1000]
        result["truncated"] = True
    return result


def error_summary(error: BaseException) -> str:
    # Exception strings can contain prompts, validation inputs, file bytes or RPC
    # arguments. Never persist those arbitrary strings (even after token regexes).
    raw = str(error)
    for name in _SAFE_ERROR_TYPES:
        message = f"Operation failed ({name}); inspect provider access and candidate state."
        if raw == message:
            return message  # Safe graph-boundary messages remain idempotent.
    if raw in _TOOL_ACTIONS:
        # Return only an exact controller-owned message, never arbitrary input.
        return next(message for message in _TOOL_ACTIONS if message == raw)
    text = raw.lower()
    if isinstance(error, (TimeoutError,)) or "time limit" in text:
        return "Provider time limit exceeded; partial edits are retained."
    for match, message in (("invalid stage result", "Stage output validation failed."),
                           ("not signed in", "Provider authentication is required; sign in using the configured subscription."),
                           ("chatgpt", "Codex requires an authenticated ChatGPT subscription account."),
                           ("policy", "Provider policy rejected this operation; use the approved access path, not weaker permissions."),
                           ("approval", "Interactive or native approval is not permitted; use the approved access path."),
                           ("unavailable in this stage", "Tool is unavailable in this stage; do not repeat tools during output repair."),
                           ("changed no files", "No changed-file tool receipt; development guard rejected the result."),
                           ("documentation is missing", "Required implementation documentation is missing."),
                           ("budget", "Tool-call budget exhausted."),
                           ("persist", "Diagnostic persistence failed; success is not permitted.")):
        if match in text or text == message.lower():
            return message
    # Provider wrappers may add unsafe explanatory text. Retain only their
    # allowlisted underlying exception TYPE, never cause text or a traceback.
    source = error.__cause__ if type(error).__name__ == "WorkerError" and error.__cause__ is not None else error
    name = type(source).__name__ if type(source).__name__ in _SAFE_ERROR_TYPES else "ProviderError"
    return f"Operation failed ({name}); inspect provider access and candidate state."


def next_action(error: str, category: str) -> str:
    if error in _TOOL_ACTIONS:
        return _TOOL_ACTIONS[error]
    if "validation" in error:
        return "Inspect the retained final summary and stage schema; output repair is limited to one request."
    if "time limit" in error:
        return "Inspect partial edits and pending operations before explicitly retrying."
    if "authentication" in error or "subscription" in error:
        return "Check sign-in for the configured subscription provider; do not switch authentication routes."
    if "policy" in error or "approval" in error:
        return "Resolve the policy restriction with the approved administrator or interaction path."
    if "persistence" in error:
        return "Restore journal storage before retrying; inspect retained partial edits."
    if "budget" in error:
        return "Review scope and split the work item; existing retry and tool budgets remain unchanged."
    if "documentation" in error:
        return "Review the candidate and provide the required implementation documentation."
    if error.startswith("Operation failed"):
        return "Inspect provider availability and candidate state; the recorded exception type is not proof of implementation."
    return _CATEGORIES[category]


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def interrupted(value: dict) -> dict:
    result = copy.deepcopy(value)
    result.update(status="interrupted", category="unknown_evidence", finished_at=now(), updated_at=now(),
                  summary="Previous executor stopped; pending tool outcomes are unknown.",
                  next_action=_CATEGORIES["unknown_evidence"])
    # Running tool receipts remain running: neither a failure nor success is proven.
    return result


class DiagnosticPersistenceError(RuntimeError):
    pass


class DiagnosticClosedError(RuntimeError):
    pass


class Invocation:
    def __init__(self, sink: Callable[[dict], None], worktree: Path, *, provider: str,
                 attempt: int, run_id: str = "", context_revision: str = "", base_commit: str = ""):
        self.sink, self.worktree = sink, Path(worktree)
        self.lock = threading.RLock()
        self.persistence_failed = False
        self.sequence = 0
        self.writes = self.changed = self.identical = self.failed_writes = 0
        self.pending: set[int] = set()
        self.unresolved = False
        self._private: set[str] = set()
        self._private_size = 0
        self._omit_output = False
        self.data = dict(schema_version=1, invocation_id=uuid.uuid4().hex, run_id=run_id,
            provider=provider, attempt=attempt, context_revision=context_revision, status="running",
            category="unknown_evidence", summary="Develop invocation started.", next_action=_CATEGORIES["unknown_evidence"],
            final_output="", error="", candidate_before="", candidate_after="", baseline_tree="",
            preexisting_changes=None, net_changes=None, truncated=False, tools=[], started_at=now())
        self.publish()  # Record invocation even if candidate capture is interrupted.
        from .workspace import diagnostic_snapshot
        before, baseline = diagnostic_snapshot(self.worktree, base_commit)
        self.data.update(candidate_before=before, baseline_tree=baseline,
                         preexisting_changes=(before != baseline) if before and baseline else None)
        self.publish()

    def publish(self) -> None:
        self.data["updated_at"] = now()
        public = public_diagnostic(self.data)
        if public is None:
            raise DiagnosticPersistenceError("Invalid diagnostic snapshot; cannot persist invocation.")
        try:
            self.sink(public)
        except Exception as exc:
            self.persistence_failed = True
            raise DiagnosticPersistenceError("Could not persist development diagnostics.") from exc

    def guard(self) -> None:
        if self.persistence_failed:
            raise DiagnosticPersistenceError("Could not persist development diagnostics; success is not permitted.")
        if self.data["status"] != "running":
            raise DiagnosticClosedError("The development diagnostic invocation is closed.")

    def undrained(self) -> None:
        with self.lock:
            self.unresolved = True
            self.data["cleanup_error"] = "Host tool operations did not drain; pending outcomes are unknown."
            try:
                self.publish()
            except DiagnosticPersistenceError:
                pass  # Sticky persistence failure is enforced by finish().

    def remember_private(self, value: Any) -> None:
        """Suppress echoes of known prompt/file/argument text, never serialize it.

        This redaction-only cache is bounded to 1,048,576 characters. If exhausted, omit final
        text altogether rather than risk publishing an uncatalogued echo.
        """
        with self.lock:
            if isinstance(value, dict):
                for item in value.values():
                    self.remember_private(item)
            elif isinstance(value, list):
                for item in value:
                    self.remember_private(item)
            elif isinstance(value, str):
                for text in [value, *value.splitlines()]:
                    if not text or text in self._private:
                        continue
                    if self._private_size + len(text) > 1024 * 1024:
                        self._omit_output = True
                        return
                    self._private.add(text)
                    self._private_size += len(text)

    def output_repair(self) -> None:
        with self.lock:
            self.data["error"] = "Initial stage output failed validation; one output-only repair was requested."
            self.publish()

    def begin_tool(self, name: str, path: Any) -> tuple[int, float]:
        with self.lock:
            self.guard()
            self.sequence += 1
            sequence = self.sequence
            self.pending.add(sequence)
            if name == "factory_write_file":
                self.writes += 1
            self.data["tools"].append(dict(sequence=sequence, name=name if name in _TOOLS else "unknown",
                path=safe_path(path), status="running", changed=None, duration_seconds=None, error=""))
            if len(self.data["tools"]) > MAX_TOOLS:
                self.data["tools"].pop(0)
                self.data["truncated"] = True
            self.publish()  # Must precede the operation.
            return sequence, time.monotonic()

    def end_tool(self, token: tuple[int, float], name: str, result: dict | None, error: BaseException | None) -> None:
        with self.lock:
            if self.data["status"] != "running":
                return  # Late outcomes must not rewrite an interrupted terminal receipt.
            sequence, start = token
            self.pending.discard(sequence)
            changed = result.get("changed") if result else None
            if name == "factory_write_file":
                self.failed_writes += int(error is not None)
                self.changed += int(changed is True)
                self.identical += int(changed is False)
            for item in self.data["tools"]:
                if item["sequence"] == sequence:
                    item.update(status="failed" if error else "succeeded", changed=changed,
                                duration_seconds=time.monotonic() - start, error=error_summary(error) if error else "")
            self.publish()

    def final_output(self, content: Any) -> None:
        with self.lock:
            self.guard()
            # Unknown JSON properties are not output evidence (may be reasoning,
            # source or tool arguments). Only the stage's public summary survives.
            text = content if isinstance(content, str) else ""
            self.data["truncated"] |= len(text) > 200000
            if len(text) > 200000:
                text = ""
            fenced = re.fullmatch(r"```(?:json)?[ \t]*\r?\n(.*?)\r?\n?```", text.strip(), re.S | re.I)
            if fenced:
                text = fenced.group(1).strip()
            try:
                parsed = json.loads(text)
            except ValueError:
                parsed = None
            if isinstance(parsed, dict) and isinstance(parsed.get("summary"), str):
                text = parsed["summary"]
            else:
                text = "[Final output omitted: no recognized public summary]"
            self.data["truncated"] |= len(text) > MAX_OUTPUT
            if self._omit_output:
                text = "[Final text omitted: private-content redaction bound reached]"
                self.data["truncated"] = True
            else:
                for private in sorted(self._private, key=len, reverse=True):
                    text = text.replace(private, "[private content omitted]")
            self.data["final_output"] = sanitize(text)
            self.publish()

    def failure(self, error: BaseException, *, cleanup: bool = False) -> None:
        with self.lock:
            if self.data["status"] != "running":
                return
            key = "cleanup_error" if cleanup else "error"
            if not self.data.get(key) or self.data[key].startswith("Initial stage output"):
                self.data[key] = error_summary(error)
            try:
                self.publish()
            except DiagnosticPersistenceError:
                # Keep the primary exception. guard()/finish() blocks success.
                error.add_note("Development diagnostic persistence failed.")

    def finish(self, error: BaseException | None) -> None:
        from .workspace import diagnostic_snapshot
        with self.lock:
            after, _ = diagnostic_snapshot(self.worktree)
            before = self.data["candidate_before"]
            unresolved = bool(self.pending) or self.unresolved
            net = before != after if before and after and not unresolved else None
            if net is None or unresolved:
                category = "unknown_evidence"
            elif net:
                category = "changed_candidate"
            elif not self.sequence:
                category = "no_calls"
            elif not self.writes:
                category = "read_only"
            elif self.changed:
                category = "net_no_change"
            elif self.identical:
                category = "identical_writes"
            else:
                category = "failed_writes"
            if error:
                self.failure(error)
            self.data.update(candidate_after=after, net_changes=net, category=category,
                status="interrupted" if unresolved else "failed" if error or self.persistence_failed else "completed", finished_at=now(),
                summary=_CATEGORIES[category] + (" Preexisting changes: origin unknown." if self.data["preexisting_changes"] else ""),
                next_action=next_action(self.data["error"], category))
            if self.data["error"].startswith("No changed-file tool receipt"):
                local_failure = next((tool["error"] for tool in self.data["tools"]
                                      if tool["status"] == "failed" and tool["error"] in _TOOL_ACTIONS), None)
                if local_failure:
                    self.data["next_action"] = _TOOL_ACTIONS[local_failure]
            try:
                self.publish()
                if self.persistence_failed:
                    raise DiagnosticPersistenceError("Could not persist development diagnostics; success is not permitted.")
                if unresolved and error is None:
                    raise DiagnosticClosedError("Host tool operations remain unresolved; development was interrupted.")
            except DiagnosticPersistenceError:
                if error is None:
                    raise
                error.add_note("Development diagnostic persistence failed.")
