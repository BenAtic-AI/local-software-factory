from __future__ import annotations

import asyncio
import copy
import json
import queue
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import create_autospec, patch

from openai_codex.client import CodexClient
from openai_codex.generated.v2_all import (
    GetAccountResponse,
    ItemCompletedNotification,
    ThreadStartResponse,
    TurnCompletedNotification,
    TurnStartResponse,
)
from openai_codex.models import Notification, UnknownNotification

from local_factory.agents import WorkerError, WorkspaceTools
from local_factory.codex_worker import CodexStageSession, CodexWorker
from local_factory.contracts import ReviewResult


ANALYSIS = {"summary": "Implement the bounded requirement.", "acceptance_criteria": ["Expected behavior"],
            "plan": ["Implement and test"], "questions": []}
REVIEW = {"passed": True, "summary": "The candidate satisfies the requirement.", "findings": []}


class FakeBackend:
    """Real SDK signatures and generated response models, without inference."""

    def __init__(self, scenarios: list[dict], *, account_type="chatgpt"):
        self.scenarios = copy.deepcopy(scenarios)
        self.account_type = account_type
        self.client = create_autospec(CodexClient, instance=True, spec_set=True)
        self.client.start.side_effect = self.start
        self.client.initialize.side_effect = lambda: None
        self.client.account_read.side_effect = self.account_read
        self.client.thread_start.side_effect = self.thread_start
        self.client.turn_start.side_effect = self.turn_start
        self.client.next_turn_notification.side_effect = self.next_notification
        self.client.close.side_effect = self.close
        self.events: queue.Queue = queue.Queue()
        self.closed = threading.Event()
        self.handler = None
        self.thread_params = None
        self.turn_params = []
        self.tool_responses = []
        self.created_cwd = None
        self.started = False
        self.pending_actions = []

    def make_client(self, cwd=None, approval_handler=None, **_kwargs):
        self.created_cwd = Path(cwd)
        self.handler = approval_handler
        return self.client

    def start(self):
        self.started = True

    def close(self):
        self.closed.set()
        self.events.put(RuntimeError("transport closed"))

    def account_read(self, params=None):
        account = {"type": self.account_type}
        if self.account_type == "chatgpt":
            account.update(email="test@example.invalid", planType="plus")
        return GetAccountResponse.model_validate({"account": account, "requiresOpenaiAuth": True})

    def thread_start(self, params=None):
        self.thread_params = copy.deepcopy(params)
        return ThreadStartResponse.model_validate({
            "approvalPolicy": "on-request", "approvalsReviewer": "user",
            "cwd": params["cwd"], "model": params.get("model", "account-selected-model"),
            "modelProvider": "openai", "sandbox": {"type": "readOnly", "networkAccess": False},
            "thread": {"id": "thread-one", "sessionId": "session-one", "cliVersion": "0.163.0",
                       "createdAt": 0, "updatedAt": 0, "cwd": params["cwd"], "ephemeral": True,
                       "modelProvider": "openai", "preview": "", "source": "appServer",
                       "status": {"type": "idle"}, "historyMode": "legacy", "turns": []},
        })

    def tool_call(self, action, turn_id):
        method = action.get("method", "item/tool/call")
        params = {"threadId": "thread-one", "turnId": turn_id,
                  "callId": f"call-{turn_id}-{len(self.tool_responses)}", "namespace": None,
                  "tool": "factory_list_files", "arguments": {}}
        params.update(action.get("params", {}))
        response = self.handler(method, params)
        self.tool_responses.append(response)
        return response

    def turn_start(self, thread_id, input_items, params=None):
        index = len(self.turn_params)
        self.turn_params.append((thread_id, input_items, copy.deepcopy(params)))
        scenario = self.scenarios[index]
        turn_id = f"turn-{index + 1}"
        if scenario.get("early"):
            for action in scenario.get("actions", []):
                self.tool_call(action, scenario.get("early_turn_id", turn_id))
        else:
            self.pending_actions = [(action, turn_id) for action in scenario.get("actions", [])]
        if not scenario.get("hang"):
            for item in scenario.get("items", []):
                self.events.put(Notification("item/completed", UnknownNotification(
                    {"threadId": thread_id, "turnId": turn_id, "item": item})))
            content = scenario.get("content", json.dumps(ANALYSIS))
            item = {"type": "agentMessage", "id": f"final-{index}", "phase": "final_answer", "text": content}
            self.events.put(Notification("item/completed", ItemCompletedNotification.model_validate(
                {"threadId": thread_id, "turnId": turn_id, "item": item, "completedAtMs": 0})))
            self.events.put(Notification("turn/completed", TurnCompletedNotification.model_validate({
                "threadId": thread_id,
                "turn": {"id": turn_id, "status": scenario.get("status", "completed"),
                         "items": [item], "itemsView": "full", "error": scenario.get("error")},
            })))
        return TurnStartResponse.model_validate({"turn": {"id": turn_id, "status": "inProgress", "itemsView": "full", "items": []}})

    def next_notification(self, turn_id):
        actions, self.pending_actions = self.pending_actions, []
        for action, associated_turn in actions:
            self.tool_call(action, associated_turn)
        result = self.events.get(timeout=5)
        if isinstance(result, BaseException):
            raise result
        return result


def write(path, content, **extra):
    return {"params": {"tool": "factory_write_file", "arguments": {"path": path, "content": content}, **extra}}


class CodexWorkerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        (self.root / "AGENTS.md").write_text("Use the company's patterns.")
        self.config = {"context_paths": ["AGENTS.md"], "max_tool_rounds": 24,
                       "model": {"provider": "codex", "name": "", "timeout_seconds": 3}}

    def tearDown(self):
        self.temp.cleanup()

    async def run_worker(self, backend, phase="analyze", timeout=3):
        with patch("local_factory.codex_auth.make_client", side_effect=backend.make_client), \
                patch("local_factory.codex_auth.validate_runtime_config"):
            worker = CodexWorker(self.config)
            return await worker._run_async(phase, self.root, {"task": "A bounded change"}, timeout)

    async def test_real_typed_agent_and_default_model_use_separate_empty_environment(self):
        backend = FakeBackend([{}])
        result = await self.run_worker(backend)
        self.assertEqual(ANALYSIS, result)
        self.assertTrue(backend.closed.is_set())
        self.assertNotEqual(self.root, backend.created_cwd)
        self.assertFalse(backend.created_cwd.exists())
        params = backend.thread_params
        self.assertNotIn("model", params)
        self.assertEqual([], params["environments"])
        self.assertEqual("read-only", params["sandbox"])
        self.assertFalse(params["allowProviderModelFallback"])
        self.assertNotIn("factory_write_file", [tool["name"] for tool in params["dynamicTools"]])
        self.assertEqual([], backend.turn_params[0][2]["environments"])
        self.assertEqual({"type": "readOnly", "networkAccess": False}, backend.turn_params[0][2]["sandboxPolicy"])
        self.assertIn("acceptance_criteria", backend.turn_params[0][2]["outputSchema"]["properties"])

    async def test_explicit_model_is_passed_and_account_check_precedes_thread(self):
        self.config["model"]["name"] = "explicit-model"
        backend = FakeBackend([{}])
        await self.run_worker(backend)
        self.assertEqual("explicit-model", backend.thread_params["model"])
        self.assertEqual({"refreshToken": False}, backend.client.account_read.call_args.args[0])

    async def test_emitted_review_schema_is_recursively_strict_without_changing_parser(self):
        original = ReviewResult.model_json_schema()
        backend = FakeBackend([{"content": json.dumps(REVIEW)}])
        result = await self.run_worker(backend, "review")
        schema = backend.turn_params[0][2]["outputSchema"]
        objects = []

        def check(node):
            if isinstance(node, list):
                for child in node:
                    check(child)
            elif isinstance(node, dict):
                if "$ref" in node:
                    target = schema
                    self.assertTrue(node["$ref"].startswith("#/"))
                    for key in node["$ref"][2:].split("/"):
                        target = target[key.replace("~1", "/").replace("~0", "~")]
                    self.assertIsInstance(target, dict)
                if node.get("type") == "object":
                    objects.append(node)
                    self.assertEqual(set(node["properties"]), set(node["required"]))
                    self.assertIs(node["additionalProperties"], False)
                self.assertNotIn("default", node)
                for child in node.values():
                    check(child)

        check(schema)
        self.assertIn("acceptance", schema["required"])
        self.assertEqual("array", schema["properties"]["acceptance"]["type"])
        assessment = next(node for node in objects if "criterion_id" in node["properties"])
        for name in ("references", "gaps", "manual_verification"):
            self.assertIn(name, assessment["required"])
            self.assertEqual("array", assessment["properties"][name]["type"])
        self.assertTrue(any("reference" in node["properties"] for node in objects))
        self.assertTrue(any("severity" in node["properties"] for node in objects))
        self.assertEqual(original, ReviewResult.model_json_schema())
        self.assertNotIn("acceptance", original["required"])
        self.assertEqual([], result["acceptance"])

    async def test_all_stage_wire_schemas_preserve_supported_constraints_and_input(self):
        send = CodexStageSession.send_and_wait
        captured = []

        async def capture(session, prompt, *, response_schema, timeout):
            # Retain the exact object supplied by NativeOutput, not a regenerated
            # model schema: mutations of this instance must be observable.
            before = copy.deepcopy(response_schema)
            captured.append((response_schema, before))
            return await send(session, prompt, response_schema=response_schema, timeout=timeout)

        def compare(source, wire):
            if source.get("type") == "object":
                self.assertEqual(set(wire["properties"]), set(wire["required"]))
                self.assertIs(wire["additionalProperties"], False)
            self.assertNotIn("default", wire)
            for key in ("type", "enum", "$ref", "minItems", "maxItems"):
                if key in source:
                    self.assertEqual(source[key], wire[key], key)
            # The pinned OpenAI transformer deliberately lowers unsupported
            # string lengths into description hints. Pydantic still enforces
            # these bounds locally; array bounds and enum values stay on wire.
            for key in ("minLength", "maxLength"):
                if key in source:
                    self.assertNotIn(key, wire)
                    self.assertIn(f"{key}={source[key]}", wire["description"])
            for key in ("properties", "$defs"):
                if key in source:
                    self.assertEqual(set(source[key]), set(wire[key]))
                    for name, child in source[key].items():
                        compare(child, wire[key][name])
            if "items" in source:
                compare(source["items"], wire["items"])
            for key in ("anyOf", "allOf"):
                if key in source:
                    self.assertEqual(len(source[key]), len(wire[key]))
                    for child, transformed in zip(source[key], wire[key]):
                        compare(child, transformed)

        scenarios = {
            "analyze": {"content": json.dumps(ANALYSIS)},
            "develop": {"content": '{"summary":"Implemented and documented."}', "actions": [
                write("example.py", "answer = 42\n"),
                write("docs/features/implementation.md", "Implemented the answer."),
            ]},
            "review": {"content": json.dumps(REVIEW)},
        }
        for phase, scenario in scenarios.items():
            with self.subTest(phase=phase):
                backend = FakeBackend([scenario])
                with patch.object(CodexStageSession, "send_and_wait", capture):
                    await self.run_worker(backend, phase)
                self.assertEqual(1, len(backend.turn_params))
                actual, before = captured[-1]
                self.assertEqual(before, actual)
                compare(before, backend.turn_params[0][2]["outputSchema"])
                self.assertEqual(12_000, actual["properties"]["summary"]["maxLength"])

    async def test_api_key_account_cannot_start_subscription_stage(self):
        backend = FakeBackend([{}], account_type="apiKey")
        with self.assertRaisesRegex(WorkerError, "ChatGPT|subscription"):
            await self.run_worker(backend)
        backend.client.thread_start.assert_not_called()
        self.assertTrue(backend.closed.is_set())

    async def test_develop_writes_only_through_scoped_tools_and_requires_docs(self):
        backend = FakeBackend([{"actions": [write("example.py", "answer = 42\n"),
                                              write("docs/features/implementation.md", "Implemented the answer.")],
                                "content": '{"summary":"Implemented and documented the answer."}'}])
        result = await self.run_worker(backend, "develop")
        self.assertEqual("answer = 42\n", (self.root / "example.py").read_text())
        self.assertEqual("Implemented and documented the answer.", result["summary"])
        self.assertTrue(all(item["success"] for item in backend.tool_responses))
        instructions = backend.thread_params["developerInstructions"]
        self.assertIn("factory_write_file", instructions)
        self.assertIn("actually changes a file", instructions)

    async def test_no_changes_or_missing_docs_cannot_satisfy_development(self):
        for actions, text in [([], "changed no files"), ([write("example.py", "x=1")], "documentation is missing")]:
            backend = FakeBackend([{"actions": actions, "content": '{"summary":"Done."}'}])
            with self.subTest(actions=actions), self.assertRaisesRegex(WorkerError, text):
                await self.run_worker(backend, "develop")

    async def test_noop_write_cannot_satisfy_development(self):
        (self.root / "existing.py").write_text("answer = 42\n")
        backend = FakeBackend([{
            "actions": [write("existing.py", "answer = 42\n")],
            "content": '{"summary":"Implemented the answer."}',
        }])
        with self.assertRaisesRegex(WorkerError, "changed no files"):
            await self.run_worker(backend, "develop")
        self.assertTrue(backend.tool_responses[0]["success"])
        self.assertEqual({"path": "existing.py", "changed": False},
                         json.loads(backend.tool_responses[0]["contentItems"][0]["text"]))

    async def test_native_typed_output_repairs_once_with_file_tools_frozen(self):
        bad = dict(REVIEW, passed="true")
        backend = FakeBackend([{"content": json.dumps(bad)}, {"content": json.dumps(REVIEW)}])
        result = await self.run_worker(backend, "review")
        self.assertEqual(REVIEW, {key: result[key] for key in REVIEW})
        self.assertEqual([], result["acceptance"])
        self.assertIn("AGENTS.md", result["inspections"])
        self.assertEqual(2, len(backend.turn_params))
        self.assertEqual("thread-one", backend.turn_params[1][0])
        self.assertIn("Do not repeat file operations", backend.turn_params[1][1])
        self.assertEqual(backend.turn_params[0][2]["outputSchema"], backend.turn_params[1][2]["outputSchema"])

    async def test_repair_cannot_call_file_tools(self):
        backend = FakeBackend([{"content": '{"summary":false}'}, {"actions": [{}]}])
        with self.assertRaisesRegex(WorkerError, "unavailable"):
            await self.run_worker(backend)
        self.assertFalse(backend.tool_responses[-1]["success"])

    async def test_second_invalid_output_fails_instead_of_third_request(self):
        backend = FakeBackend([{"content": "{}"}, {"content": "{}"}])
        with self.assertRaisesRegex(WorkerError, "invalid stage result twice"):
            await self.run_worker(backend)
        self.assertEqual(2, len(backend.turn_params))

    async def test_wrong_thread_and_native_approvals_are_denied(self):
        for action in [
            {"params": {"threadId": "foreign"}},
            {"method": "item/commandExecution/requestApproval"},
            {"method": "item/fileChange/requestApproval"},
        ]:
            backend = FakeBackend([{"actions": [action]}])
            with self.subTest(action=action), self.assertRaises(WorkerError):
                await self.run_worker(backend)
            self.assertTrue(backend.closed.is_set())
            if "method" in action:
                self.assertEqual({"decision": "decline"}, backend.tool_responses[0])

    async def test_early_call_binds_to_returned_turn_without_deadlock(self):
        backend = FakeBackend([{"early": True, "actions": [write("early.py", "x=1"),
                                                              write("docs/features/implementation.md", "Early calls work.")],
                                "content": '{"summary":"Created the early candidate."}'}])
        await self.run_worker(backend, "develop")
        self.assertEqual("x=1", (self.root / "early.py").read_text())

    async def test_mismatching_early_call_cannot_produce_success(self):
        backend = FakeBackend([{"early": True, "early_turn_id": "foreign-turn", "actions": [{}]}])
        with self.assertRaisesRegex(WorkerError, "does not match"):
            await self.run_worker(backend)

    async def test_readonly_review_rejects_write_tool(self):
        backend = FakeBackend([{"actions": [write("forbidden.py", "wrong")], "content": json.dumps(REVIEW)}])
        with self.assertRaisesRegex(WorkerError, "unavailable"):
            await self.run_worker(backend, "review")
        self.assertFalse((self.root / "forbidden.py").exists())

    async def test_native_operation_event_blocks_even_if_final_text_is_valid(self):
        backend = FakeBackend([{"items": [{"id": "native", "type": "fileChange"}]}])
        with self.assertRaisesRegex(WorkerError, "native operation"):
            await self.run_worker(backend)

    async def test_deadline_closes_sdk_and_releases_blocked_event_wait(self):
        backend = FakeBackend([{"hang": True}])
        with self.assertRaises(TimeoutError):
            await self.run_worker(backend, timeout=0.1)
        self.assertTrue(backend.closed.is_set())

    async def test_cancelled_start_closes_late_process_without_follow_on_rpc(self):
        entered = threading.Event()
        release = threading.Event()
        finished = threading.Event()

        class SlowStartBackend(FakeBackend):
            def start(self):
                entered.set()
                if not release.wait(timeout=2):
                    raise AssertionError("Test did not release delayed startup")
                self.closed.clear()  # The SDK installs its process after close().
                self.started = True

            def close(self):
                super().close()
                if self.started:
                    finished.set()

        backend = SlowStartBackend([{}])
        task = asyncio.create_task(self.run_worker(backend))
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 1))
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertTrue(backend.closed.is_set())
            self.assertFalse(backend.started)
        finally:
            release.set()
        self.assertTrue(await asyncio.to_thread(finished.wait, 1))
        self.assertTrue(backend.closed.is_set())
        self.assertEqual(2, backend.client.close.call_count)
        backend.client.initialize.assert_not_called()
        backend.client.account_read.assert_not_called()
        backend.client.thread_start.assert_not_called()
        backend.client.turn_start.assert_not_called()

    async def test_bounded_tool_budget_cannot_be_reinterpreted_as_success(self):
        self.config["max_tool_rounds"] = 1
        backend = FakeBackend([{"actions": [{}, {}]}])
        with self.assertRaisesRegex(WorkerError, "budget"):
            await self.run_worker(backend)


class CodexToolRoutingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.tools = WorkspaceTools(self.root, writable=True)
        self.session = CodexStageSession(self.tools, deadline=time.monotonic() + 30)
        self.session.thread_id = "thread"
        self.session.turn_id = "turn"

    def tearDown(self):
        self.temp.cleanup()

    def call(self, **changes):
        params = {"threadId": "thread", "turnId": "turn", "callId": "receipt", "namespace": None,
                  "tool": "factory_write_file", "arguments": {"path": "candidate.py", "content": "x=1"}}
        params.update(changes)
        return self.session.handle_server_request("item/tool/call", params)

    def test_duplicate_receipt_does_not_repeat_a_file_operation(self):
        first, second = self.call(), self.call()
        self.assertEqual(first, second)
        self.assertEqual(1, self.tools.calls)

    def test_receipt_cannot_be_reused_for_different_arguments(self):
        self.call()
        result = self.call(arguments={"path": "candidate.py", "content": "x=2"})
        self.assertFalse(result["success"])
        self.assertEqual("x=1", (self.root / "candidate.py").read_text())
        self.assertTrue(self.tools.policy_block)

    def test_scope_checks_reject_escape_and_engineering_instruction_edit(self):
        for index, path in enumerate(["../escape.py", "AGENTS.md", ".factory/project.json", ".codex/auth.json"]):
            result = self.call(callId=str(index), arguments={"path": path, "content": "wrong"})
            self.assertFalse(result["success"], path)

    def test_closed_or_expired_stage_never_executes_tools(self):
        self.session.deadline = time.monotonic() - 1
        result = self.call()
        self.assertFalse(result["success"])
        self.assertFalse((self.root / "candidate.py").exists())

    def test_unknown_request_has_no_permissive_default(self):
        with self.assertRaises(WorkerError):
            self.session.handle_server_request("unexpected/privilegedRequest", {})
        self.assertTrue(self.tools.policy_block)

    def test_unrecognized_permission_fields_cannot_authorize_a_tool(self):
        result = self.call(managedApprovalRequired=True)
        self.assertFalse(result["success"])
        self.assertFalse((self.root / "candidate.py").exists())


if __name__ == "__main__":
    unittest.main()
