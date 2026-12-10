"""ChatGPT-subscription coding stages through the official Codex Python SDK.

Each stage owns one ephemeral app-server thread. Codex has no execution
environment: only the controller's bounded factory file tools can reach the
candidate. Pydantic AI validates the stage result and permits one output repair.
"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from copy import deepcopy
import hashlib
import json
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from pydantic_ai.profiles.openai import OpenAIJsonSchemaTransformer

from .agents import CopilotWorker, WorkerError, WorkspaceTools, _safe_error
from .contracts import STAGE_RESULTS
from .pydantic_model import MAX_RESPONSE_CHARS, SessionStageModel


def _wire(value: Any) -> Any:
    """Normalize SDK models without reading their private transport state."""
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json", by_alias=True)
    if hasattr(value, "params"):
        return value.params
    if isinstance(value, dict):
        return value
    raise WorkerError("Codex returned an unsupported protocol payload.")


def _tool_response(message: str, *, success: bool) -> dict:
    return {"success": success, "contentItems": [{"type": "inputText", "text": message}]}


@contextmanager
def _stage_directory(diagnostic):
    directory = tempfile.TemporaryDirectory(prefix="factory-codex-stage-")
    primary_error = None
    try:
        yield directory.name
    except BaseException as error:
        primary_error = error
        raise
    finally:
        try:
            directory.cleanup()
        except BaseException as error:
            if diagnostic:
                diagnostic.failure(error, cleanup=True)
            if primary_error is None:
                raise


class CodexStageSession:
    """Adapt one Codex thread to the common typed-stage session interface.

The SDK's approval callback also carries dynamic tool calls. It is deliberately
replaced: the SDK's default callback accepts native execution/file approvals.
"""

    def __init__(self, tools: WorkspaceTools, *, deadline: float) -> None:
        self.tools = tools
        self.deadline = deadline
        self.client: Any = None
        self.thread_id: str | None = None
        self.turn_id: str | None = None
        self.model_name: str | None = None
        self._starting_turn = False
        self._finished_turns: set[str] = set()
        self._receipts: dict[str, tuple[str, dict]] = {}
        self._pending_receipts: dict[str, tuple[str, threading.Event]] = {}
        self._lock = threading.RLock()
        self._operation_lock = threading.Lock()
        self._closed = False

    def guard(self) -> None:
        if self.tools.diagnostic:
            self.tools.diagnostic.guard()
        if self.tools.policy_block:
            raise WorkerError(self.tools.policy_block)
        if self.tools.budget_exhausted:
            raise WorkerError("The Codex stage exhausted its file-tool budget. Split the work item before retrying.")
        if self._closed:
            raise WorkerError("The Codex stage is closed.")
        if time.monotonic() >= self.deadline:
            raise TimeoutError("The Codex stage deadline has expired.")

    def _block(self, message: str) -> None:
        self.tools.policy_block = message

    def handle_server_request(self, method: str, params: dict | None) -> dict:
        """Execute an explicitly registered file tool or deny the request."""
        with self._lock:
            if method != "item/tool/call":
                self._block("Codex requested an operation outside this stage's factory file tools. "
                            "The request was denied; the stage cannot continue with weaker permissions.")
                if method in {"item/commandExecution/requestApproval", "item/fileChange/requestApproval"}:
                    return {"decision": "decline"}
                if method == "item/permissions/requestApproval":
                    return {"permissions": {}, "scope": "turn"}
                if method == "mcpServer/elicitation/request":
                    return {"action": "decline"}
                if method == "item/tool/requestUserInput":
                    return {"answers": {}}
                # An unknown request must not inherit a permissive default or
                # receive a success-shaped payload. The SDK fails the transport.
                raise WorkerError(self.tools.policy_block)

            try:
                self.guard()
                if not isinstance(params, dict):
                    raise ValueError("A dynamic tool request must be an object.")
                if set(params) - {"threadId", "turnId", "callId", "namespace", "tool", "arguments"}:
                    raise ValueError("The tool request has unsupported permission or protocol fields.")
                thread_id, turn_id = params.get("threadId"), params.get("turnId")
                call_id, name = params.get("callId"), params.get("tool")
                if thread_id != self.thread_id or not self.thread_id:
                    raise ValueError("The tool call belongs to another thread.")
                if not isinstance(turn_id, str) or not turn_id or turn_id in self._finished_turns:
                    raise ValueError("The tool call does not belong to the active turn.")
                if self.turn_id is None and self._starting_turn:
                    # The official server can send a tool request before the
                    # turn/start response. Waiting inside its sole reader would
                    # deadlock. Bind the first fresh ID and verify the response.
                    self.turn_id = turn_id
                if turn_id != self.turn_id:
                    raise ValueError("The tool call belongs to another turn.")
                if not isinstance(call_id, str) or not call_id or len(call_id) > 200:
                    raise ValueError("The tool call has no valid receipt ID.")
                if params.get("namespace") not in {None, ""} or name not in self.tools.names:
                    raise ValueError("The requested tool is unavailable in this stage.")
                arguments = params.get("arguments")
                if not isinstance(arguments, dict):
                    raise ValueError("Tool arguments must be an object.")
                fingerprint = json.dumps([turn_id, name, arguments], sort_keys=True, separators=(",", ":"))
                if len(fingerprint) > 2 * 1024 * 1024:
                    raise ValueError("The tool request exceeds the stage's input limit.")
                fingerprint = hashlib.sha256(fingerprint.encode("utf-8")).hexdigest()
                previous = self._receipts.get(call_id)
                if previous is not None:
                    if previous[0] != fingerprint:
                        raise ValueError("The tool receipt was reused for another operation.")
                    return previous[1]
                pending = self._pending_receipts.get(call_id)
                if pending is not None and pending[0] != fingerprint:
                    raise ValueError("The tool receipt was reused for another operation.")
                owner = pending is None
                ready = threading.Event() if owner else pending[1]
                if owner:
                    self._pending_receipts[call_id] = (fingerprint, ready)
            except (ValueError, TypeError, WorkerError, TimeoutError) as error:
                message = "Codex tool request rejected: " + _safe_error(error)
                self._block(message)
                return _tool_response(message, success=False)

        # File operations and duplicate waits must NEVER own the router lock:
        # event-loop turn correlation, timeout and teardown need that lock too.
        # Reserve the fingerprint above so concurrent duplicate delivery is still
        # exactly-once, including while the first operation is incomplete.
        if not owner:
            if not ready.wait(timeout=max(0, self.deadline - time.monotonic())):
                return _tool_response("The original tool operation is still unresolved.", success=False)
            with self._lock:
                return self._receipts[call_id][1]
        response = _tool_response("The tool operation did not complete.", success=False)
        try:
            # Preserve serial host execution without holding the event-loop's
            # correlation lock. A queued operation must recheck closure/deadline.
            with self._operation_lock:
                self.guard()
                result = self.tools.execute(name, arguments)
            response = _tool_response(json.dumps(result, ensure_ascii=False), success=True)
        except (ValueError, TypeError, OSError, UnicodeError, WorkerError, TimeoutError) as error:
            response = _tool_response(_safe_error(error), success=False)
        finally:
            with self._lock:
                self._receipts[call_id] = (fingerprint, response)
                self._pending_receipts.pop(call_id, None)
                ready.set()
        return response

    def _start_client(self) -> None:
        try:
            self.client.start()
        finally:
            # Cancelling to_thread does not stop its worker. close() may have
            # run before the SDK installed its subprocess, so late startup
            # must close again. Never hold our lock while the SDK joins its
            # reader: that reader can be waiting in handle_server_request.
            with self._lock:
                closed = self._closed
            if closed:
                self.client.close()

    async def start(self, *, scratch: Path, system_prompt: str, model: str) -> None:
        from .codex_auth import make_client, require_chatgpt_account, validate_runtime_config

        self.guard()
        self.client = make_client(cwd=scratch, approval_handler=self.handle_server_request)
        await asyncio.to_thread(self._start_client)
        self.guard()
        await asyncio.to_thread(self.client.initialize)
        await asyncio.to_thread(validate_runtime_config, self.client)
        account = await asyncio.to_thread(self.client.account_read, {"refreshToken": False})
        require_chatgpt_account(account)
        self.guard()
        definitions = [
            {"type": "function", "name": item["name"], "description": item["description"],
             "inputSchema": item["parameters"], "deferLoading": False}
            for item in self.tools.tool_definitions()
        ]
        params: dict[str, Any] = {
            "cwd": str(scratch), "ephemeral": True,
            "modelProvider": "openai", "allowProviderModelFallback": False,
            "approvalPolicy": "on-request", "approvalsReviewer": "user",
            "sandbox": "read-only", "environments": [],
            "runtimeWorkspaceRoots": [], "selectedCapabilityRoots": [],
            "dynamicTools": definitions, "developerInstructions": system_prompt,
        }
        if model:
            params["model"] = model
        started = _wire(await asyncio.to_thread(self.client.thread_start, params))
        sandbox = started.get("sandbox", {})
        if (started.get("modelProvider") != "openai"
                or started.get("approvalPolicy") != "on-request"
                or started.get("approvalsReviewer") != "user"
                or sandbox.get("type") != "readOnly"
                or sandbox.get("networkAccess", False) is not False
                or Path(started.get("cwd", "")).resolve() != scratch.resolve()
                or started.get("thread", {}).get("ephemeral") is not True
                or (model and started.get("model") != model)):
            raise WorkerError("Codex did not apply the required isolated, read-only stage settings.")
        self.thread_id = started.get("thread", {}).get("id")
        self.model_name = started.get("model")
        if not isinstance(self.thread_id, str) or not self.thread_id:
            raise WorkerError("Codex did not create a valid stage thread.")
        self.guard()

    async def send_and_wait(self, prompt: str, *, response_schema: dict, timeout: float) -> Any:
        if not self.client or not self.thread_id:
            raise WorkerError("Codex has no active stage thread.")
        self.guard()
        turn_id: str | None = None
        final_messages: list[str] = []
        legacy_messages: list[str] = []
        seen_messages: set[str] = set()

        def collect(item: dict) -> None:
            kind = item.get("type")
            if (kind in {"commandExecution", "fileChange", "mcpToolCall", "webSearch", "imageGeneration"}
                    or (isinstance(kind, str) and kind.startswith("collabAgent"))):
                raise WorkerError("Codex emitted a native operation outside the factory's permitted file tools.")
            if kind != "agentMessage":
                return
            identifier = item.get("id")
            if identifier in seen_messages:
                return
            text = item.get("text")
            if not isinstance(text, str) or len(text) > MAX_RESPONSE_CHARS:
                raise WorkerError("Codex returned an invalid or oversized stage message.")
            if isinstance(identifier, str):
                seen_messages.add(identifier)
            if item.get("phase") == "final_answer":
                final_messages.append(text)
                if self.tools.diagnostic:
                    self.tools.diagnostic.final_output(text)
            elif item.get("phase") in {None, ""}:
                legacy_messages.append(text)

        with self._lock:
            if self._starting_turn or self.turn_id is not None:
                raise WorkerError("A Codex stage cannot run concurrent turns.")
            self._starting_turn = True
        try:
            async with asyncio.timeout(min(timeout, max(0, self.deadline - time.monotonic()))):
                started = _wire(await asyncio.to_thread(
                    self.client.turn_start, self.thread_id, prompt,
                    # Codex requires OpenAI strict output, including every nested
                    # property in required. Keep defaults in the shared parser
                    # for legacy checkpoints and leave other providers untouched.
                    {"outputSchema": OpenAIJsonSchemaTransformer(
                        deepcopy(response_schema), strict=True,
                    ).walk(), "environments": [],
                     "approvalPolicy": "on-request", "approvalsReviewer": "user",
                     "sandboxPolicy": {"type": "readOnly", "networkAccess": False}},
                ))
                turn_id = started.get("turn", {}).get("id")
                if not isinstance(turn_id, str) or not turn_id or turn_id in self._finished_turns:
                    raise WorkerError("Codex returned an invalid or reused turn ID.")
                with self._lock:
                    if self.turn_id not in {None, turn_id}:
                        raise WorkerError("Codex's turn response does not match its early tool request.")
                    self.turn_id = turn_id
                    self._starting_turn = False
                self.guard()
                while True:
                    notification = await asyncio.to_thread(self.client.next_turn_notification, turn_id)
                    payload = _wire(notification.payload)
                    if payload.get("threadId") not in {None, self.thread_id}:
                        raise WorkerError("Codex returned an event from another stage thread.")
                    event_turn = payload.get("turnId", payload.get("turn", {}).get("id"))
                    if event_turn not in {None, turn_id}:
                        raise WorkerError("Codex returned an event from another turn.")
                    if notification.method in {"item/started", "item/completed"}:
                        item = payload.get("item", {})
                        if notification.method == "item/completed" or item.get("type") != "agentMessage":
                            collect(item)
                    if notification.method == "turn/completed":
                        turn = payload.get("turn", {})
                        if turn.get("id") != turn_id or turn.get("status") != "completed":
                            error = turn.get("error") or {}
                            raise WorkerError("Codex did not complete the stage: " + _safe_error(
                                RuntimeError(error.get("message") or turn.get("status") or "invalid completion")))
                        for item in turn.get("items", []):
                            collect(item)
                        self.guard()
                        candidates = final_messages or legacy_messages
                        if not candidates:
                            raise WorkerError("Codex completed the stage without a final text result.")
                        return SimpleNamespace(data=SimpleNamespace(content=candidates[-1]))
                    self.guard()
        finally:
            with self._lock:
                self._starting_turn = False
                if turn_id:
                    self._finished_turns.add(turn_id)
                if self.turn_id:
                    self._finished_turns.add(self.turn_id)
                self.turn_id = None
            if turn_id:
                self.client.unregister_turn_notifications(turn_id)

    async def close(self) -> None:
        # Stop accepting host file operations before terminating the transport.
        # Do not wait for the router lock: an admitted synchronous tool may own
        # it. Setting the closed flag first also rejects queued router requests.
        self._closed = True
        self.tools.close_admission()
        drained = await asyncio.to_thread(self.tools.wait_for_idle)
        if not drained and self.tools.diagnostic:
            self.tools.diagnostic.undrained()
        if self.client is not None:
            # Closing app-server releases the SDK's blocked response/event
            # queues, including requests cancelled by the stage deadline.
            await asyncio.to_thread(self.client.close)
        if not drained:
            raise WorkerError("Host tool operations remain unresolved; development was interrupted.")


class CodexWorker(CopilotWorker):
    """Reuse provider-neutral context/payload construction, with Codex execution."""

    def __init__(self, config: dict):
        super().__init__(config)
        self.diagnostics_context = {"provider": "codex"}

    def _run(self, phase: str, worktree: Path, payload: dict) -> dict:
        timeout = float(self.config.get("model", {}).get("timeout_seconds", 180))
        try:
            return asyncio.run(asyncio.wait_for(
                self._run_async(phase, Path(worktree), payload, timeout), timeout=timeout + 10,
            ))
        except WorkerError:
            raise
        except (TimeoutError, asyncio.TimeoutError) as error:
            raise WorkerError("Codex did not finish this stage before its time limit. "
                              "Review the worktree before retrying; partial edits are retained.") from error
        except Exception as error:
            raise WorkerError("Codex could not complete this stage: " + _safe_error(error)
                              + " Check `factory doctor --auth --provider codex`.") from error

    async def _run_async(self, phase: str, worktree: Path, payload: dict, timeout: float) -> dict:
        import pydantic_ai
        from pydantic_ai import Agent, NativeOutput
        from pydantic_ai.exceptions import UnexpectedModelBehavior
        from pydantic_ai.usage import UsageLimits

        pydantic_ai.BANNER_ENABLED = False
        deadline = time.monotonic() + timeout
        tools = WorkspaceTools(worktree, writable=phase == "develop", budget=self.config.get("max_tool_rounds", 24),
                               diagnostic=self._diagnostic)
        context = self._context(tools)
        prompt = json.dumps(payload, ensure_ascii=False) + "\n\nPROJECT CONTEXT\n" + context
        instructions = (Path(__file__).parent / "prompts" / f"{phase}.txt").read_text(encoding="utf-8")
        instructions += ("\nUse only the factory file tools. Their paths refer to the candidate repository. "
                          "No local execution environment is attached. The workflow controller owns "
                          "evaluation, approval, and Git operations. Do not claim to run commands. "
                          f"The stage permits {tools.budget} file-tool calls. Return only the required JSON result.")
        if phase == "develop":
            # Codex can produce a valid DevelopmentResult without ever invoking
            # a dynamic tool. State the controller's evidence gate before the
            # turn, rather than only rejecting its summary after completion.
            instructions += (" Before returning the final JSON, use factory_write_file to make the "
                             "required repository edits, including docs/features/implementation.md. "
                             "A development summary is accepted only after at least one successful "
                             "factory_write_file actually changes a file; describing proposed edits or "
                              "rewriting identical content does not count.")
        if self._diagnostic:
            self._diagnostic.remember_private(payload)
            self._diagnostic.remember_private(context)
            self._diagnostic.remember_private(instructions)
        session = CodexStageSession(tools, deadline=deadline)
        # Codex's own working directory is deliberately unrelated to the Git
        # candidate. Canonical context and all repository IO go through tools.
        with _stage_directory(self._diagnostic) as directory:
            primary_error = None
            try:
                async with asyncio.timeout(max(0, deadline - time.monotonic())):
                    await session.start(scratch=Path(directory), system_prompt=instructions,
                                        model=self.config.get("model", {}).get("name", ""))
                    model = SessionStageModel(
                        session, deadline=deadline, provider_name="openai-codex", provider_label="Codex",
                        model_name=session.model_name or "codex-account-default",
                        before_request=session.guard, before_repair=tools.freeze_for_repair,
                        after_request=session.guard,
                        on_output=self._diagnostic.final_output if self._diagnostic else None,
                    )
                    agent = Agent(model, output_type=NativeOutput(STAGE_RESULTS[phase]), retries=1,
                                  name=f"factory_codex_{phase}")
                    try:
                        result = await agent.run(prompt, usage_limits=UsageLimits(request_limit=2), infer_name=False)
                    except UnexpectedModelBehavior as error:
                        raise WorkerError("Codex returned an invalid stage result twice: " + _safe_error(error)) from error
                    parsed = result.output.model_dump(mode="json")
                    if phase == "review":
                        parsed["inspections"] = dict(tools.inspections)
                    session.guard()
                    if phase == "develop":
                        if not tools.changed_paths:
                            raise WorkerError("Codex reported implementation but changed no files.")
                        documentation = tools.path("docs/features/implementation.md")
                        if not documentation.is_file() or not documentation.read_text(encoding="utf-8").strip():
                            raise WorkerError("Implementation documentation is missing: docs/features/implementation.md.")
                    return parsed
            except BaseException as error:
                primary_error = error
                if self._diagnostic:
                    self._diagnostic.failure(error)
                raise
            finally:
                try:
                    await session.close()
                except BaseException as error:
                    if self._diagnostic:
                        self._diagnostic.failure(error, cleanup=True)
                    if primary_error is None:
                        raise
