"""Offline Develop evidence tests through both real typed provider adapters."""
from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from copilot import ToolInvocation

from local_factory.agents import CopilotWorker, WorkerError, WorkspaceTools
from local_factory.codex_worker import CodexStageSession, CodexWorker
from local_factory.diagnostics import (
    DiagnosticClosedError, DiagnosticPersistenceError, Invocation, MAX_SNAPSHOT_BYTES, MAX_TOOLS,
    error_summary, public_diagnostic,
)
from local_factory.service import _append_diagnostic, _append_event, _read_events, execute_run, start_run
from local_factory.workspace import _git, diagnostic_snapshot, setup_repo
from test_agents import FakeClient, FakeSession
from test_codex_worker import FakeBackend


def write(path="example.py", content="changed bytes\n"):
    return ("factory_write_file", {"path": path, "content": content})


class DevelopmentDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "repo"
        setup_repo(self.root, "A bounded requirement")
        (self.root / "example.py").write_text("original bytes\n")
        (self.root / "docs/features/implementation.md").write_text("Existing documentation\n")
        _git(self.root, "add", "--all")
        _git(self.root, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-m", "Fixture")
        self.directory = Path(self.temp.name) / "events"
        self.directory.mkdir()
        self.receipts = []
        self.config = {"context_paths": [], "max_tool_rounds": 24,
                       "model": {"name": "", "timeout_seconds": 10}}
        self.close_observer = None

    def sink(self, value):
        _append_diagnostic(self.directory, value)
        self.receipts.append(value)

    def invoke(self, provider, scenarios, *, sink=None, cleanup_error=False, authenticated=True):
        worker = (CopilotWorker if provider == "copilot" else CodexWorker)(self.config)
        worker.diagnostics_sink = sink or self.sink
        worker.diagnostics_context = {"provider": provider, "run_id": "run-1",
                                      "base_commit": _git(self.root, "rev-parse", "HEAD")}
        worker.run_context = {"revision": "revision-1"}
        if provider == "copilot":
            def actions(session):
                for name, args in scenarios[len(session.prompts) - 1].get("actions", []):
                    tool = next(item for item in session.options["tools"] if item.name == name)
                    tool.handler(ToolInvocation(arguments=args))

            session = FakeSession([TimeoutError("provider private timeout text") if s.get("hang")
                                   else s.get("content", '{"summary":"Completed candidate."}') for s in scenarios], actions)
            client = FakeClient(session, authenticated=authenticated)

            async def close():
                if self.close_observer:
                    self.close_observer()
                client.stopped = True
                if cleanup_error:
                    raise RuntimeError("cleanup secret details")

            client.stop = close
            with patch("local_factory.agents._client_factory", return_value=client):
                return worker.develop(self.root, "PRIVATE TASK TEXT", {}, [], 1)
        translated = [{"content": '{"summary":"Completed candidate."}', **s, "actions": [{"params": {"tool": name, "arguments": args}}
                                       for name, args in s.get("actions", [])]} for s in scenarios]
        backend = FakeBackend(translated, account_type="chatgpt" if authenticated else "apiKey")
        original_close = backend.close

        def close():
            if self.close_observer:
                self.close_observer()
            original_close()
            if cleanup_error:
                raise RuntimeError("cleanup secret details")

        backend.client.close.side_effect = close
        with patch("local_factory.codex_auth.make_client", side_effect=backend.make_client), \
                patch("local_factory.codex_auth.validate_runtime_config"):
            return worker.develop(self.root, "PRIVATE TASK TEXT", {}, [], 1)

    def test_both_providers_classify_no_calls_reads_identical_and_failed_writes(self):
        cases = [([], "no_calls"),
                 ([("factory_list_files", {}), ("factory_read_file", {"path": "example.py"}),
                   ("factory_search_text", {"query": "original", "path": "example.py"})], "read_only"),
                 ([write(content="original bytes\n")], "identical_writes"),
                 ([write("../escape.py")], "failed_writes")]
        ids = set()
        for provider in ("copilot", "codex"):
            for actions, category in cases:
                with self.subTest(provider=provider, category=category):
                    with self.assertRaisesRegex(WorkerError, "changed no files"):
                        self.invoke(provider, [{"actions": actions}])
                    receipt = self.receipts[-1]
                    ids.add(receipt["invocation_id"])
                    self.assertEqual(category, receipt["category"])
                    self.assertEqual("failed", receipt["status"])
                    self.assertEqual("Completed candidate.", receipt["final_output"])
                    self.assertEqual(1, receipt["attempt"])
                    self.assertEqual("run-1", receipt["run_id"])
                    self.assertEqual("revision-1", receipt["context_revision"])
                    self.assertFalse(receipt["net_changes"])
                    self.assertFalse(receipt["preexisting_changes"])
                    for tool in receipt["tools"]:
                        self.assertIsInstance(tool["duration_seconds"], float)
                    if category == "failed_writes":
                        self.assertEqual("", receipt["tools"][0]["path"])
                        self.assertEqual("failed", receipt["tools"][0]["status"])
        self.assertEqual(8, len(ids))  # Failed retries retain attempt, NOT invocation ID.

    def test_final_output_and_errors_are_durable_before_close_terminal_is_after(self):
        for provider in ("copilot", "codex"):
            def observed():
                events, _ = _read_events(self.directory)
                current = events[-1]["data"]["diagnostic"]
                self.assertEqual("running", current["status"])
                self.assertEqual("Completed candidate.", current["final_output"])
                self.assertIn("guard rejected", current["error"])
            self.close_observer = observed
            with self.subTest(provider=provider), self.assertRaisesRegex(WorkerError, "changed no files"):
                self.invoke(provider, [{}], cleanup_error=True)
            self.assertEqual("failed", self.receipts[-1]["status"])
            self.assertIn("RuntimeError", self.receipts[-1]["cleanup_error"])
            self.assertNotIn("cleanup secret details", json.dumps(self.receipts))

    def test_timeout_partial_writes_survive_with_cleanup_error(self):
        self.config["model"]["timeout_seconds"] = 1
        for provider in ("copilot", "codex"):
            (self.root / "example.py").write_text("original bytes\n")
            with self.subTest(provider=provider), self.assertRaisesRegex(WorkerError, "time limit"):
                self.invoke(provider, [{"actions": [write()], "hang": True}], cleanup_error=True)
            receipt = self.receipts[-1]
            self.assertEqual("changed_candidate", receipt["category"], receipt)
            self.assertTrue(receipt["net_changes"])
            self.assertEqual("changed bytes\n", (self.root / "example.py").read_text())
            self.assertTrue(receipt["tools"][0]["changed"])
            self.assertIn("time limit", receipt["error"])
            self.assertIn("partial edits", receipt["next_action"])

    def test_restored_bytes_and_preexisting_changes_are_not_claimed_as_progress(self):
        for provider in ("copilot", "codex"):
            (self.root / "example.py").write_text("original bytes\n")
            # Existing guard uses changed_paths; diagnostics must NOT change it.
            result = self.invoke(provider, [{"actions": [write(), write(content="original bytes\n")]}])
            self.assertIn("summary", result)
            receipt = self.receipts[-1]
            self.assertEqual("net_no_change", receipt["category"])
            self.assertFalse(receipt["net_changes"])
            self.assertEqual(receipt["baseline_tree"], receipt["candidate_after"])
            (self.root / "example.py").write_text("preexisting bytes\n")
            with self.assertRaises(WorkerError):
                self.invoke(provider, [{"actions": [write(content="preexisting bytes\n")]}])
            receipt = self.receipts[-1]
            self.assertTrue(receipt["preexisting_changes"])
            self.assertFalse(receipt["net_changes"])
            self.assertIn("origin unknown", receipt["summary"])
            self.assertEqual("identical_writes", receipt["category"])

    def test_output_repair_is_recorded_without_repeating_operations(self):
        for provider in ("copilot", "codex"):
            (self.root / "example.py").write_text("original bytes\n")
            start = len(self.receipts)
            self.invoke(provider, [{"actions": [write()], "content": "invalid result"},
                                   {"content": '{"summary":"Repaired result."}'}])
            current = self.receipts[start:]
            self.assertTrue(any("no recognized public summary" in s["final_output"] for s in current))
            self.assertTrue(any("output-only repair" in s["error"] for s in current))
            self.assertEqual("Repaired result.", current[-1]["final_output"])
            self.assertEqual(1, len(current[-1]["tools"]))
            self.assertEqual("completed", current[-1]["status"])

    def test_repair_cannot_write_and_invalid_schema_is_not_hidden_by_no_calls(self):
        for provider in ("copilot", "codex"):
            with self.assertRaises(WorkerError):
                self.invoke(provider, [{"content": "{}"}, {"content": "{}"}])
            self.assertEqual("no_calls", self.receipts[-1]["category"])
            self.assertIn("validation", self.receipts[-1]["error"])
            self.assertIn("schema", self.receipts[-1]["next_action"])
            with self.assertRaises(WorkerError):
                self.invoke(provider, [{"content": "{}"}, {"actions": [write()]}])
            self.assertEqual("original bytes\n", (self.root / "example.py").read_text())

    def test_authentication_failure_has_specific_action(self):
        for provider in ("copilot", "codex"):
            with self.assertRaises(WorkerError):
                self.invoke(provider, [{}], authenticated=False)
            self.assertEqual("no_calls", self.receipts[-1]["category"])
            self.assertIn("sign-in", self.receipts[-1]["next_action"])
            self.assertTrue(self.receipts[-1]["error"])

    def test_sanitization_excludes_inputs_contents_unknown_json_and_credentials(self):
        for provider in ("copilot", "codex"):
            content = json.dumps({"summary": "PRIVATE TASK TEXT original bytes\n gho_SECRET123 password=hunter2 "
                                  "https://user:password@example.invalid/path <think>PRIVATE REASONING</think> "
                                  "```python\nPRIVATE CODE\n```"})
            with self.assertRaises(WorkerError):
                self.invoke(provider, [{"actions": [("factory_read_file", {"path": "example.py"})], "content": content}])
            encoded = (self.directory / "events.jsonl").read_text()
            for forbidden in ("PRIVATE TASK TEXT", "original bytes", "gho_SECRET123", "hunter2", "PRIVATE REASONING", "PRIVATE CODE", "user:password"):
                self.assertNotIn(forbidden, encoded)
            invocation = Invocation(self.sink, self.root, provider=provider, attempt=1)
            invocation.final_output('{"summary":"Public summary", "reasoning":"HIDDEN REASONING", "content":"HIDDEN FILE"}')
            self.assertNotIn("HIDDEN", (self.directory / "events.jsonl").read_text())

    def test_persistence_failure_prevents_success_and_preserves_primary(self):
        for provider in ("copilot", "codex"):
            calls = []

            def broken(value):
                calls.append(value)
                if any(t["status"] == "succeeded" for t in value["tools"]):
                    raise OSError("disk full with private details")
                self.sink(value)

            (self.root / "example.py").write_text("original bytes\n")
            with self.assertRaisesRegex((WorkerError, DiagnosticPersistenceError), "persist"):
                self.invoke(provider, [{"actions": [write()]}], sink=broken)
            self.assertEqual("changed bytes\n", (self.root / "example.py").read_text())
            self.assertTrue(all(s["status"] != "completed" for s in calls))

    def test_snapshot_is_raw_byte_comparison_without_real_index_or_filter_changes(self):
        index = (self.root / ".git/index").read_bytes()
        objects_before = sorted(str(p.relative_to(self.root)) for p in (self.root / ".git/objects").rglob("*"))
        first, baseline = diagnostic_snapshot(self.root)
        self.assertEqual(first, baseline)
        (self.root / "example.py").write_text("different bytes\n")
        (self.root / "new.py").write_text("new bytes\n")
        second, _ = diagnostic_snapshot(self.root)
        self.assertNotEqual(first, second)
        self.assertEqual(index, (self.root / ".git/index").read_bytes())
        self.assertEqual(objects_before, sorted(str(p.relative_to(self.root)) for p in (self.root / ".git/objects").rglob("*")))
        # A clean filter configured on a new file must never execute.
        (self.root / ".gitattributes").write_text("*.py filter=forbidden\n")
        _git(self.root, "config", "filter.forbidden.clean", "this-command-must-not-run")
        _git(self.root, "config", "filter.forbidden.required", "true")
        self.assertTrue(diagnostic_snapshot(self.root)[0])

    def test_journal_coalesces_before_tail_limit_and_recovers_partial_record(self):
        _append_event(self.directory, "stage_completed", stage="analyzing")
        invocation = Invocation(self.sink, self.root, provider="codex", attempt=1)
        for _ in range(270):
            invocation.publish()
        events, truncated = _read_events(self.directory)
        self.assertFalse(truncated)
        self.assertEqual(["stage_completed", "development_diagnostic"], [e["kind"] for e in events])
        with (self.directory / "events.jsonl").open("ab") as stream:
            stream.write(b'{"partial":')
        invocation.final_output('{"summary":"Result after partial record"}')
        events, truncated = _read_events(self.directory)
        self.assertTrue(truncated)
        self.assertEqual("Result after partial record", events[-1]["data"]["diagnostic"]["final_output"])

    def test_fresh_process_interruption_retains_pending_receipt_and_does_not_stage(self):
        code = """
import os, sys
from pathlib import Path
from local_factory.diagnostics import Invocation
from local_factory.service import _append_diagnostic
directory, root = map(Path, sys.argv[1:])
invocation = Invocation(lambda value: _append_diagnostic(directory, value), root, provider='codex', attempt=1)
invocation.begin_tool('factory_write_file', 'example.py')
(root / 'example.py').write_text('partial write retained')
os._exit(0)
"""
        subprocess.run([sys.executable, "-c", code, str(self.directory), str(self.root)], check=True, timeout=30)
        index = (self.root / ".git/index").read_bytes()
        recover = """
import json, sys
from pathlib import Path
from local_factory.service import _read_events, _interrupt_diagnostics, _file_lock
directory = Path(sys.argv[1])
with _file_lock(directory / 'execution.lock'):
    _interrupt_diagnostics(directory)
print(json.dumps(_read_events(directory)[0][-1]['data']['diagnostic']))
"""
        result = subprocess.run([sys.executable, "-c", recover, str(self.directory)], capture_output=True,
                                text=True, check=True, timeout=30)
        receipt = json.loads(result.stdout)
        self.assertEqual("interrupted", receipt["status"])
        self.assertEqual("running", receipt["tools"][0]["status"])
        self.assertIsNone(receipt["tools"][0]["changed"])
        self.assertIsNone(receipt["net_changes"])
        self.assertEqual(index, (self.root / ".git/index").read_bytes())
        self.assertEqual("partial write retained", (self.root / "example.py").read_text())

    def test_bounded_public_schema_rejects_invalid_inputs_and_drops_unknown_keys(self):
        invocation = Invocation(self.sink, self.root, provider="copilot", attempt=1)
        value = self.receipts[-1]
        for invalid in (None, {}, {**value, "schema_version": 2}, {**value, "invocation_id": "../bad"},
                        {**value, "status": []}, {**value, "provider": []}, {**value, "attempt": True}):
            self.assertIsNone(public_diagnostic(invalid))
        tool = {"sequence": 1, "name": "factory_write_file", "path": ".env", "status": "failed",
                "changed": False, "duration_seconds": float("nan"), "error": "token=SECRET", "arguments": "HIDDEN"}
        result = public_diagnostic({**value, "tools": [tool] * 200, "prompt": "HIDDEN",
                                    "final_output": "😀" * 5000, "summary": "token=SECRET"})
        self.assertNotIn("HIDDEN", json.dumps(result))
        self.assertNotIn("SECRET", json.dumps(result))
        self.assertTrue(result["truncated"])
        self.assertLessEqual(len(result["tools"]), MAX_TOOLS)
        self.assertLessEqual(len(json.dumps(result).encode()), MAX_SNAPSHOT_BYTES)
        self.assertEqual("", result["tools"][0]["path"])
        self.assertIsNone(result["tools"][0]["duration_seconds"])

    def test_service_graph_retry_reuses_attempt_not_invocation_and_never_evaluates(self):
        run_id = start_run(self.root, "A bounded implementation", "copilot")
        analysis = {"summary": "Plan", "acceptance_criteria": ["Expected behavior"],
                    "plan": ["Implement the requirement"], "questions": []}
        with patch.object(CopilotWorker, "analyze", return_value=analysis), \
                patch("local_factory.agents._client_factory", side_effect=[
                    FakeClient(FakeSession([{"summary": "No edits performed."}])),
                    FakeClient(FakeSession([{"summary": "No edits performed."}]))]), \
                patch("local_factory.evaluator.run_checks") as checks:
            first = execute_run(self.root, run_id)
            second = execute_run(self.root, run_id)
        checks.assert_not_called()
        for state in (first, second):
            self.assertTrue(state["retryable"])
            self.assertEqual(0, state["attempt"])
            self.assertFalse(state.get("approval"))
            self.assertFalse(state.get("evaluation"))
        receipts = [e["data"]["diagnostic"] for e in second["activity"]
                    if e["kind"] == "development_diagnostic"]
        self.assertEqual(2, len(receipts))
        self.assertEqual([1, 1], [d["attempt"] for d in receipts])
        self.assertEqual(2, len({d["invocation_id"] for d in receipts}))
        self.assertTrue(all(d["category"] == "no_calls" and d["status"] == "failed" for d in receipts))
        self.assertTrue(all(d["context_revision"] for d in receipts))

    def test_prefixed_fenced_and_malformed_reasoning_never_reaches_disk_on_repair_exhaustion(self):
        malformed = ['Result: {"reasoning":"PRIVATE_NOTES_SENTINEL"}',
                     '```json\n{"reasoning":"PRIVATE_NOTES_SENTINEL"\n```',
                     'Unstructured PRIVATE_NOTES_SENTINEL',
                     '{"reasoning":"PRIVATE_NOTES_SENTINEL"}']
        for provider in ("copilot", "codex"):
            for output in malformed:
                with self.subTest(provider=provider, output=output), self.assertRaisesRegex(WorkerError, "invalid stage result twice"):
                    self.invoke(provider, [{"content": output}, {"content": output}])
                self.assertIn("no recognized public summary", self.receipts[-1]["final_output"])
                self.assertIn("validation", self.receipts[-1]["error"])
        self.assertNotIn("PRIVATE_NOTES_SENTINEL", (self.directory / "events.jsonl").read_text())

    def test_service_error_events_and_metadata_cannot_echo_invalid_output(self):
        output = 'Result: {"reasoning":"PRIVATE_SERVICE_SENTINEL"}'
        analysis = {"summary": "Plan", "acceptance_criteria": ["Expected behavior"],
                    "plan": ["Implement the requirement"], "questions": []}
        for provider in ("copilot", "codex"):
            # Both providers exercise the actual graph, output repair, metadata
            # error handler and journal; only subscription transports are mocked.
            config_path = self.root / ".factory/project.json"
            config = json.loads(config_path.read_text())
            config["model"]["provider"] = provider
            config_path.write_text(json.dumps(config))
            _git(self.root, "add", "--all")
            _git(self.root, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "--allow-empty", "-m", "Provider fixture")
            run_id = start_run(self.root, "A bounded implementation", provider)
            backend = FakeBackend([{"content": output}, {"content": output}])
            with patch.object(CopilotWorker, "analyze", return_value=analysis), \
                    patch("local_factory.agents._client_factory", return_value=FakeClient(FakeSession([output, output]))), \
                    patch("local_factory.codex_auth.make_client", side_effect=backend.make_client), \
                    patch("local_factory.codex_auth.validate_runtime_config"):
                result = execute_run(self.root, run_id)
            self.assertIn("validation", result["error"])
            self.assertTrue(result["retryable"])
            directory = self.root / ".factory/runs" / run_id
            for name in ("events.jsonl", "run.json"):
                self.assertNotIn("PRIVATE_SERVICE_SENTINEL", (directory / name).read_text())
            self.assert_checkpoint_omits("PRIVATE_SERVICE_SENTINEL")

    def assert_checkpoint_omits(self, *markers):
        state = self.root / ".factory/state"
        database = state / "checkpoints.sqlite"
        with sqlite3.connect(database) as connection:
            tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertIn("writes", tables)
            self.assertIn("checkpoints", tables)
            errors = connection.execute("SELECT value FROM writes WHERE channel='__error__'").fetchall()
            self.assertTrue(errors, "Exercise real LangGraph ERROR checkpoint writes")
            for table in ("writes", "checkpoints", "blobs"):
                if table in tables:
                    rows = repr(connection.execute(f'SELECT * FROM "{table}"').fetchall())
                    for marker in markers:
                        self.assertNotIn(marker, rows)
        for path in state.iterdir():
            if path.is_file():
                for marker in markers:
                    self.assertNotIn(marker.encode(), path.read_bytes(), path.name)

    def test_provider_exceptions_are_sanitized_before_checkpoint_error_writes(self):
        private = 'CHECKPOINT_PRIVATE_SENTINEL password="FIRST_CHECKPOINT_SECRET SECOND_CHECKPOINT_SECRET"'
        analysis = {"summary": "Plan", "acceptance_criteria": ["Expected behavior"],
                    "plan": ["Implement the requirement"], "questions": []}
        for provider in ("copilot", "codex"):
            config_path = self.root / ".factory/project.json"
            config = json.loads(config_path.read_text())
            config["model"]["provider"] = provider
            config_path.write_text(json.dumps(config))
            _git(self.root, "add", "--all")
            _git(self.root, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "--allow-empty", "-m", "Provider fixture")
            run_id = start_run(self.root, "A bounded implementation", provider)
            backend = FakeBackend([{"content": '{"summary":"Public summary"}'}])
            backend.client.next_turn_notification.side_effect = RuntimeError(private)
            with patch.object(CopilotWorker, "analyze", return_value=analysis), \
                    patch("local_factory.agents._client_factory", return_value=FakeClient(FakeSession([RuntimeError(private)]))), \
                    patch("local_factory.codex_auth.make_client", side_effect=backend.make_client), \
                    patch("local_factory.codex_auth.validate_runtime_config"):
                result = execute_run(self.root, run_id)
            self.assertTrue(result["retryable"])
            self.assertIn("Operation failed", result["error"])
            self.assertIn("RuntimeError", result["error"])
            directory = self.root / ".factory/runs" / run_id
            markers = ("CHECKPOINT_PRIVATE_SENTINEL", "FIRST_CHECKPOINT_SECRET", "SECOND_CHECKPOINT_SECRET")
            for name in ("events.jsonl", "run.json"):
                for marker in markers:
                    self.assertNotIn(marker, (directory / name).read_text())
            self.assert_checkpoint_omits(*markers)
        safe = error_summary(RuntimeError(private))
        self.assertIn("RuntimeError", safe)
        self.assertEqual(safe, error_summary(WorkerError(safe)))

    def test_develop_graph_boundary_preserves_control_interrupts(self):
        from langgraph.types import interrupt
        run_id = start_run(self.root, "A bounded implementation", "copilot")
        analysis = {"summary": "Plan", "acceptance_criteria": ["Expected behavior"],
                    "plan": ["Implement the requirement"], "questions": []}

        def pause(*args, **kwargs):
            interrupt({"kind": "clarification", "questions": ["Confirm the scope."]})

        with patch.object(CopilotWorker, "analyze", return_value=analysis), patch.object(CopilotWorker, "develop", side_effect=pause):
            result = execute_run(self.root, run_id)
        self.assertTrue(result["pending"])
        self.assertEqual("Confirm the scope.", result["interrupts"][0]["questions"][0])
        self.assertFalse(result["error"])

    def test_quoted_multiline_credentials_are_removed_before_disk(self):
        for provider in ("copilot", "codex"):
            summary = ('password="FIRST_FRAGMENT SECOND_FRAGMENT\nTHIRD_FRAGMENT" '
                       "secret='FOURTH_FRAGMENT FIFTH_FRAGMENT' "
                       'Authorization: Bearer "SIXTH_FRAGMENT SEVENTH_FRAGMENT" '
                       'api_key="EIGHTH_FRAGMENT \\"NINTH_FRAGMENT\\" TENTH_FRAGMENT"')
            with self.assertRaises(WorkerError):
                self.invoke(provider, [{"content": json.dumps({"summary": summary})}])
        self.assertNotIn("_FRAGMENT", (self.directory / "events.jsonl").read_text())
        invocation = Invocation(self.sink, self.root, provider="codex", attempt=1)
        invocation.final_output(json.dumps({"summary": 'password="UNTERMINATED_FRAGMENT\nTAIL_FRAGMENT'}))
        self.assertNotIn("_FRAGMENT", (self.directory / "events.jsonl").read_text())

    def test_copilot_failed_teardown_rejects_delayed_and_post_terminal_callbacks(self):
        ready, release = threading.Event(), threading.Event()
        callbacks, responses, threads = [], [], []

        def send(session):
            handler = next(tool.handler for tool in session.options["tools"] if tool.name == "factory_write_file")
            callbacks.append(handler)

            def late():
                ready.set()
                if release.wait(5):
                    responses.append(handler(ToolInvocation(arguments={"path": "late.py", "content": "late write"})))
            thread = threading.Thread(target=late)
            thread.start()
            threads.append(thread)
            self.assertTrue(ready.wait(2))

        session = FakeSession([{"summary": "No writes."}], send)
        client = FakeClient(session)

        async def disconnect():
            release.set()
            threads[0].join(2)
            raise RuntimeError("disconnect failed")

        async def stop():
            responses.append(callbacks[0](ToolInvocation(arguments={"path": "late.py", "content": "late write"})))
            raise RuntimeError("stop failed")

        session.disconnect, client.stop = disconnect, stop
        worker = CopilotWorker(self.config)
        worker.diagnostics_sink = self.sink
        with patch("local_factory.agents._client_factory", return_value=client), self.assertRaisesRegex(WorkerError, "changed no files"):
            worker.develop(self.root, "task", {}, [], 1)
        encoded = (self.directory / "events.jsonl").read_bytes()
        responses.append(callbacks[0](ToolInvocation(arguments={"path": "late.py", "content": "late write"})))
        self.assertTrue(all(response.result_type == "failure" for response in responses))
        self.assertFalse((self.root / "late.py").exists())
        self.assertEqual(encoded, (self.directory / "events.jsonl").read_bytes())
        self.assertEqual("failed", self.receipts[-1]["status"])
        self.assertIn("guard rejected", self.receipts[-1]["error"])
        self.assertTrue(self.receipts[-1]["cleanup_error"])

    def test_pending_tools_cannot_complete_and_late_outcomes_cannot_rewrite_terminal(self):
        invocation = Invocation(self.sink, self.root, provider="copilot", attempt=1)
        tools = WorkspaceTools(self.root, writable=True, diagnostic=invocation)
        entered, release = threading.Event(), threading.Event()
        outcomes = []
        original = tools.write_file

        def delayed(**arguments):
            result = original(**arguments)
            entered.set()
            release.wait(5)
            return result

        tools.write_file = delayed
        thread = threading.Thread(target=lambda: outcomes.append(tools.execute(*write())))
        thread.start()
        try:
            self.assertTrue(entered.wait(2))
            tools.close_admission()
            self.assertFalse(tools.wait_for_idle(timeout=0))
            invocation.undrained()
            with self.assertRaises(DiagnosticClosedError):
                invocation.finish(None)
            self.assertEqual("interrupted", self.receipts[-1]["status"])
            self.assertEqual("unknown_evidence", self.receipts[-1]["category"])
            self.assertIsNone(self.receipts[-1]["net_changes"])
            self.assertEqual("running", self.receipts[-1]["tools"][0]["status"])
            encoded = (self.directory / "events.jsonl").read_bytes()
            with self.assertRaises(WorkerError):
                tools.execute(*write("late.py"))
            with self.assertRaises(DiagnosticClosedError):
                invocation.begin_tool("factory_write_file", "late.py")
        finally:
            release.set()
            thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertTrue(tools.wait_for_idle(timeout=0))
        self.assertEqual(encoded, (self.directory / "events.jsonl").read_bytes())
        self.assertFalse((self.root / "late.py").exists())
        self.assertEqual(1, len(outcomes))

    def test_snapshot_never_executes_configured_fsmonitor(self):
        marker = Path(self.temp.name) / "fsmonitor-executed"
        hook = Path(self.temp.name) / "fsmonitor.py"
        hook.write_text("from pathlib import Path\nPath(" + repr(str(marker)) + ").write_text('executed')\nprint('token')\n")
        _git(self.root, "config", "core.fsmonitor", f'"{sys.executable}" "{hook}"')
        tree, baseline = diagnostic_snapshot(self.root)
        self.assertEqual(tree, baseline)
        self.assertTrue(tree)
        self.assertFalse(marker.exists())
        # Prove the fixture is executable by ordinary Git, not a vacuous test.
        _git(self.root, "status", "--porcelain")
        self.assertTrue(marker.exists())

    def test_close_or_repair_before_atomic_replacement_prevents_late_write(self):
        for freeze in ("close_admission", "freeze_for_output"):
            invocation = Invocation(self.sink, self.root, provider="copilot", attempt=1)
            tools = WorkspaceTools(self.root, writable=True, diagnostic=invocation)
            entered, release = threading.Event(), threading.Event()
            failures = []
            original = tools._replace_file

            def paused(temporary, path):
                entered.set()
                release.wait(10)
                return original(temporary, path)

            tools._replace_file = paused

            def call():
                try:
                    tools.execute(*write())
                except ValueError as error:
                    failures.append(error)

            thread = threading.Thread(target=call)
            thread.start()
            try:
                self.assertTrue(entered.wait(2))
                getattr(tools, freeze)()
                self.assertFalse(tools.wait_for_idle(timeout=0.01))
                invocation.undrained()
                with self.assertRaises(DiagnosticClosedError):
                    invocation.finish(None)
                self.assertEqual("interrupted", self.receipts[-1]["status"])
                encoded = (self.directory / "events.jsonl").read_bytes()
                self.assertEqual("original bytes\n", (self.root / "example.py").read_text())
            finally:
                release.set()
                thread.join(2)
            self.assertFalse(thread.is_alive())
            self.assertEqual(1, len(failures))
            self.assertEqual("original bytes\n", (self.root / "example.py").read_text())
            self.assertEqual(encoded, (self.directory / "events.jsonl").read_bytes())
            self.assertFalse(list(self.root.glob(".factory-write-*")))
            self.assertFalse(tools.changed_paths)

    def test_closed_admitted_write_cannot_create_parent_directories(self):
        tools = WorkspaceTools(self.root, writable=True)
        original = tools.path

        def close_after_validation(path, **kwargs):
            result = original(path, **kwargs)
            tools.close_admission()
            return result

        tools.path = close_after_validation
        with self.assertRaisesRegex(ValueError, "read-only"):
            tools.execute(*write("new/parent/file.py"))
        self.assertFalse((self.root / "new").exists())

    def test_known_tool_failures_keep_safe_reasons_in_both_adapters(self):
        actions = [write("../escape.py"), write(".env"), write("AGENTS.md"), write(content="x" * (256 * 1024 + 1)),
                   ("factory_read_file", {"path": "example.py", "start_line": 2, "end_line": 1})]
        messages = ["Paths must stay inside this worktree.", "This path is excluded from agent access.",
                    "Repository engineering instructions are read-only to workers.",
                    "File exceeds the prototype's 256 KiB text-file limit.",
                    "Line numbers must be positive integers in order."]
        for provider in ("copilot", "codex"):
            with self.assertRaises(WorkerError):
                self.invoke(provider, [{"actions": actions}])
            receipt = self.receipts[-1]
            self.assertEqual(messages, [tool["error"] for tool in receipt["tools"]])
            self.assertIn("inside the candidate worktree", receipt["next_action"])
            original = WorkspaceTools._replace_file

            def repair_before_replace(tools, temporary, path):
                tools.freeze_for_output()
                return original(tools, temporary, path)

            with patch.object(WorkspaceTools, "_replace_file", repair_before_replace), self.assertRaises(WorkerError):
                self.invoke(provider, [{"actions": [write()]}])
            self.assertEqual("This stage has read-only file access.", self.receipts[-1]["tools"][0]["error"])
            self.assertIn("output repair", self.receipts[-1]["next_action"])
        self.assertNotIn("EXTRA_PRIVATE", error_summary(ValueError(messages[0] + " EXTRA_PRIVATE")))

    def test_codex_concurrent_duplicate_call_is_still_exactly_once(self):
        tools = WorkspaceTools(self.root, writable=True)
        session = CodexStageSession(tools, deadline=time.monotonic() + 10)
        session.thread_id, session.turn_id = "thread", "turn"
        entered, release = threading.Event(), threading.Event()
        original = tools._replace_file

        def paused(temporary, path):
            entered.set()
            release.wait(5)
            return original(temporary, path)

        tools._replace_file = paused
        params = {"threadId": "thread", "turnId": "turn", "callId": "same-call", "namespace": None,
                  "tool": "factory_write_file", "arguments": write()[1]}
        results = []
        first = threading.Thread(target=lambda: results.append(session.handle_server_request("item/tool/call", params)))
        second = threading.Thread(target=lambda: results.append(session.handle_server_request("item/tool/call", params)))
        first.start()
        try:
            self.assertTrue(entered.wait(2))
            second.start()
            # Correlation bookkeeping remains available while the file tool stalls.
            self.assertTrue(session._lock.acquire(timeout=0.5))
            session._lock.release()
        finally:
            release.set()
            first.join(2)
            second.join(2)
        self.assertEqual(1, tools.calls)
        self.assertEqual(2, len(results))
        self.assertEqual(results[0], results[1])
        different = {**params, "arguments": write(content="different")[1]}
        self.assertFalse(session.handle_server_request("item/tool/call", different)["success"])

    def test_codex_stalled_router_tool_times_out_even_before_turn_start_response(self):
        for early in (True, False):
            entered, release = threading.Event(), threading.Event()
            original = WorkspaceTools._replace_file

            def paused(tools, temporary, path):
                entered.set()
                release.wait(15)
                return original(tools, temporary, path)

            class StalledBackend(FakeBackend):
                def __init__(self):
                    super().__init__([{"hang": True}])
                    self.reader = None

                def dispatch(self):
                    self.reader = threading.Thread(target=lambda: self.tool_call(
                        {"params": {"tool": "factory_write_file", "arguments": write()[1]}}, "turn-1"))
                    self.reader.start()
                    if not entered.wait(2):
                        raise AssertionError("The host operation did not reach replacement")

                def turn_start(self, *args, **kwargs):
                    if early:
                        self.dispatch()
                    return super().turn_start(*args, **kwargs)

                def next_notification(self, turn_id):
                    if not early and self.reader is None:
                        self.dispatch()
                    # Real SDK notifications unblock when transport closes; the
                    # admitted host callback runs on its separate reader thread.
                    if not self.closed.wait(12):
                        raise AssertionError("Transport cleanup never ran")
                    raise RuntimeError("transport closed")

            backend = StalledBackend()
            worker = CodexWorker({**self.config, "model": {"name": "", "timeout_seconds": 0.4}})
            worker.diagnostics_sink = self.sink
            start = time.monotonic()
            try:
                with patch("local_factory.codex_auth.make_client", side_effect=backend.make_client), \
                        patch("local_factory.codex_auth.validate_runtime_config"), \
                        patch.object(WorkspaceTools, "_replace_file", paused), \
                        self.assertRaisesRegex(WorkerError, "time limit"):
                    worker.develop(self.root, "task", {}, [], 1)
                self.assertLess(time.monotonic() - start, 9)
                self.assertTrue(backend.closed.is_set())
                receipt = self.receipts[-1]
                self.assertEqual("interrupted", receipt["status"])
                self.assertEqual("unknown_evidence", receipt["category"])
                self.assertEqual("running", receipt["tools"][0]["status"])
                self.assertEqual("original bytes\n", (self.root / "example.py").read_text())
                encoded = (self.directory / "events.jsonl").read_bytes()
            finally:
                release.set()
                if backend.reader:
                    backend.reader.join(2)
            self.assertFalse(backend.reader.is_alive())
            self.assertEqual("original bytes\n", (self.root / "example.py").read_text())
            self.assertEqual(encoded, (self.directory / "events.jsonl").read_bytes())


if __name__ == "__main__":
    unittest.main()
