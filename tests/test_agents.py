"""Meaningful worker policy tests; no runtime launch, credentials, or model call."""
from __future__ import annotations

import inspect
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from copilot import CopilotClient, CopilotSession, ToolInvocation
from copilot.generated.session_events import PermissionRequestCustomTool
from local_factory import agents

ANALYSIS = {"summary": "Implement normalization.", "acceptance_criteria": ["Trim and lowercase."],
            "plan": ["Update helper and docs."], "questions": []}
REVIEW = {"passed": True, "summary": "Acceptance evidence is consistent.", "findings": []}


def request(name="factory_read_file", **kwargs):
    return PermissionRequestCustomTool(tool_name=name, tool_description="Test tool", **kwargs)


class FakeSession:
    def __init__(self, results, on_send=None):
        self.results, self.on_send = list(results), on_send
        self.options, self.prompts = None, []
        self.disconnected = self.aborted = False

    async def send_and_wait(self, prompt, **kwargs):
        # A mock must not hide incompatibility with the pinned SDK signature.
        inspect.signature(CopilotSession.send_and_wait).bind(None, prompt, **kwargs)
        self.prompts.append(prompt)
        if self.on_send:
            self.on_send(self)
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return SimpleNamespace(data=SimpleNamespace(
            content=json.dumps(result) if isinstance(result, dict) else result))

    async def disconnect(self):
        self.disconnected = True

    async def abort(self):
        self.aborted = True


class FakeClient:
    def __init__(self, session=None, authenticated=True):
        self.session, self.authenticated = session or FakeSession([ANALYSIS]), authenticated
        self.options = None
        self.started = self.stopped = False
        self.status_message = "Signed in."

    async def start(self):
        self.started = True

    async def get_auth_status(self):
        return SimpleNamespace(isAuthenticated=self.authenticated, login="company-user",
                               authType="user", statusMessage=self.status_message)

    async def create_session(self, **kwargs):
        inspect.signature(CopilotClient.create_session).bind(None, **kwargs)
        self.options = self.session.options = kwargs
        return self.session

    async def list_models(self):
        return [SimpleNamespace(id="default", name="Company model", other="private")]

    async def stop(self):
        self.stopped = True


class WorkspaceToolTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "repo"
        self.root.mkdir()
        self.tools = agents.WorkspaceTools(self.root, writable=True)

    def test_paths_block_escape_internal_and_secret_access(self):
        for path in ("../outside", "/tmp/outside", "C:/secret", r"..\outside", "a\x00b",
                     ".git/config", ".factory/project.json", "src/../outside", ".env",
                     "nested/.env.production", "credentials.json", "key.pem", "id_rsa",
                     "node_modules/a.js", "bin/Debug/app.dll", "obj/cache"):
            with self.subTest(path=path):
                with self.assertRaises(ValueError):
                    self.tools.read_file(path)
                with self.assertRaises(ValueError):
                    self.tools.write_file(path, "bad")

    def test_symlinks_and_hardlinks_cannot_expose_outside_files(self):
        outside = Path(self.temp.name) / "outside"
        outside.mkdir()
        secret = outside / "data.txt"
        secret.write_text("outside contents")
        (self.root / "link").symlink_to(outside, target_is_directory=True)
        (self.root / "linkfile").symlink_to(secret)
        os.link(secret, self.root / "hardlink")
        for path in ("link/data.txt", "link/new.txt", "linkfile", "hardlink"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.tools.write_file(path, "changed")
        self.assertEqual(secret.read_text(), "outside contents")
        self.assertEqual(self.tools.list_files()["files"], [])

    def test_listing_and_literal_search_filter_secrets(self):
        self.tools.write_file("src/main.py", "Needle text\nordinary text\n")
        (self.root / ".env").write_text("needle secret")
        (self.root / ".factory").mkdir()
        (self.root / ".factory/state").write_text("needle state")
        self.assertEqual(self.tools.list_files()["files"], ["src/main.py"])
        self.assertEqual(self.tools.search_text("NEEDLE")["matches"],
                         [{"path": "src/main.py", "line": 1, "text": "Needle text"}])
        self.assertEqual(self.tools.search_text(".*")["matches"], [])

    def test_read_only_tools_and_repository_instructions_cannot_be_written(self):
        readonly = agents.WorkspaceTools(self.root, writable=False)
        self.assertNotIn("factory_write_file", [tool.name for tool in readonly.sdk_tools()])
        with self.assertRaises(ValueError):
            readonly.execute("factory_write_file", {"path": "new.py", "content": "pass"})
        with self.assertRaises(ValueError):
            readonly.write_file("new.py", "pass")
        with self.assertRaises(ValueError):
            self.tools.write_file("AGENTS.md", "replace policy")
        self.assertFalse((self.root / "new.py").exists())

    def test_limits_and_atomic_write_preserve_file_permissions(self):
        self.tools.write_file("source.py", "old")
        (self.root / "source.py").chmod(0o640)
        self.assertTrue(self.tools.write_file("source.py", "new\n" * 500)["changed"])
        self.assertEqual((self.root / "source.py").stat().st_mode & 0o777, 0o640)
        self.assertTrue(self.tools.read_file("source.py")["truncated"])
        self.assertEqual(self.tools.read_file("source.py", 499, 500)["content"], "new\nnew")
        with self.assertRaises(ValueError):
            self.tools.read_file("source.py", 1, 801)
        with self.assertRaises(ValueError):
            self.tools.write_file("large.txt", "x" * (256 * 1024 + 1))
        self.assertFalse(self.tools.write_file("source.py", "new\n" * 500)["changed"])
        self.assertEqual(list(self.root.glob(".factory-write-*")), [])

    def test_tool_budget_stops_further_writes(self):
        tools = agents.WorkspaceTools(self.root, writable=True, budget=1)
        tools.execute("factory_write_file", {"path": "first.txt", "content": "first"})
        with self.assertRaises(agents.WorkerError):
            tools.execute("factory_write_file", {"path": "second.txt", "content": "second"})
        self.assertTrue(tools.budget_exhausted)
        self.assertFalse((self.root / "second.txt").exists())
        self.assertEqual(tools.permission(request(), {}).kind, "reject")

    def test_managed_approval_is_never_automatically_granted(self):
        decision = self.tools.permission(request(managed_approval_required=True), {})
        self.assertEqual(decision.kind, "reject")
        self.assertIn("company requires interactive approval", self.tools.policy_block)
        self.assertIsNone(getattr(decision, "approved_interactively", None))

    def test_only_known_custom_tools_get_single_request_permission(self):
        self.assertEqual(self.tools.permission(request(), {}).kind, "approve-once")
        for kind, name in (("shell", "bash"), ("custom-tool", "unregistered")):
            self.assertEqual(self.tools.permission(SimpleNamespace(kind=kind, tool_name=name), {}).kind, "reject")
        readonly = agents.WorkspaceTools(self.root, writable=False)
        self.assertEqual(readonly.permission(request("factory_write_file"), {}).kind, "reject")

    def test_callback_reports_bad_path_without_file_changes(self):
        tool = next(item for item in self.tools.sdk_tools() if item.name == "factory_write_file")
        result = tool.handler(ToolInvocation(arguments={"path": "../escape", "content": "bad"}))
        self.assertEqual(result.result_type, "failure")
        self.assertIn("inside this worktree", result.text_result_for_llm)
        self.assertEqual(self.tools.changed_paths, set())


class ResultTests(unittest.TestCase):
    def test_blocking_review_cannot_claim_pass(self):
        review = {**REVIEW, "findings": [{"severity": "blocking", "message": "Missing case", "path": "a.py"}]}
        self.assertFalse(agents._parse_result(json.dumps(review), "review")["passed"])

    def test_review_requires_real_boolean_and_known_severity(self):
        for bad in ({**REVIEW, "passed": "true"}, {**REVIEW, "summary": ""},
                    {**REVIEW, "findings": [{"severity": "critical", "message": "bad", "path": "a.py"}]}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                agents._parse_result(json.dumps(bad), "review")

    def test_ready_analysis_needs_plan_and_acceptance_criteria(self):
        unclear = {"summary": "Need context", "plan": [], "acceptance_criteria": [], "questions": ["Which runtime?"]}
        self.assertEqual(agents._parse_result(json.dumps(unclear), "analyze"), unclear)
        unclear["questions"] = []
        with self.assertRaises(ValueError):
            agents._parse_result(json.dumps(unclear), "analyze")
        fenced = chr(96) * 3 + "json\n" + json.dumps(ANALYSIS) + "\n" + chr(96) * 3
        self.assertEqual(agents._parse_result(fenced, "analyze"), ANALYSIS)


class CopilotWorkerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "AGENTS.md").write_text("Company engineering instructions.")
        self.worker = agents.CopilotWorker({"model": {"name": "", "timeout_seconds": 2},
            "max_tool_rounds": 4, "context_paths": ["AGENTS.md"]})
        environment = patch.dict(os.environ, {}, clear=True)
        environment.start()
        self.addCleanup(environment.stop)

    def test_analyze_uses_pinned_sdk_with_only_custom_read_tools(self):
        client = FakeClient()
        with patch.object(agents, "_client_factory", return_value=client):
            self.assertEqual(self.worker.analyze(self.root, "Add helper", []), ANALYSIS)
        options = client.options
        self.assertEqual(options["available_tools"].to_list(), [
            "custom:factory_list_files", "custom:factory_read_file", "custom:factory_search_text"])
        self.assertEqual(options["excluded_tools"].to_list(), ["builtin:*", "mcp:*"])
        self.assertIsNone(options["model"])
        for key in ("enable_file_hooks", "enable_config_discovery", "enable_host_git_operations"):
            self.assertFalse(options[key])
        self.assertTrue(options["enforce_managed_model_defaults"])
        self.assertNotIn("enable_managed_settings", options)
        self.assertNotIn("github_token", options)
        self.assertIn("Company engineering instructions", client.session.prompts[0])
        self.assertTrue(all(tool.skip_permission is False for tool in options["tools"]))
        self.assertTrue(client.stopped and client.session.disconnected)

    def test_explicit_supported_token_opts_into_managed_settings_without_prompt_leak(self):
        client = FakeClient()
        with patch.dict(os.environ, {"COPILOT_GITHUB_TOKEN": "gho_companyToken",
                                     "GH_TOKEN": "gho_lowerPriority"}):
            with patch.object(agents, "_client_factory", return_value=client):
                self.worker.analyze(self.root, "task", [])
        self.assertEqual(client.options["github_token"], "gho_companyToken")
        self.assertTrue(client.options["enable_managed_settings"])
        self.assertNotIn("gho_companyToken", "".join(client.session.prompts))

    def test_policy_rejection_is_not_retried_with_weaker_configuration(self):
        client = FakeClient()
        original = client.create_session
        attempts = []

        async def deny(**options):
            attempts.append(options)
            await original(**options)
            raise RuntimeError("Enterprise policy prevents this operation")

        client.create_session = deny
        with patch.dict(os.environ, {"GH_TOKEN": "gho_companyToken"}):
            with patch.object(agents, "_client_factory", return_value=client):
                with self.assertRaisesRegex(agents.WorkerError, "Enterprise policy prevents"):
                    self.worker.analyze(self.root, "task", [])
        self.assertEqual(len(attempts), 1)
        self.assertTrue(attempts[0]["enable_managed_settings"])
        self.assertTrue(client.stopped)

    def test_unauthenticated_never_creates_model_session(self):
        client = FakeClient(authenticated=False)
        with patch.object(agents, "_client_factory", return_value=client):
            with self.assertRaisesRegex(agents.WorkerError, "factory login"):
                self.worker.analyze(self.root, "task", [])
        self.assertIsNone(client.options)
        self.assertEqual(client.session.prompts, [])
        self.assertTrue(client.stopped)

    def test_invalid_json_gets_one_bounded_repair(self):
        client = FakeClient(FakeSession(["not json", ANALYSIS]))
        with patch.object(agents, "_client_factory", return_value=client):
            self.assertEqual(self.worker.analyze(self.root, "task", []), ANALYSIS)
        self.assertEqual(len(client.session.prompts), 2)
        self.assertIn("Do not repeat file operations", client.session.prompts[1])
        client = FakeClient(FakeSession(["bad", "still bad"]))
        with patch.object(agents, "_client_factory", return_value=client):
            with self.assertRaisesRegex(agents.WorkerError, "invalid stage result twice"):
                self.worker.analyze(self.root, "task", [])
        self.assertTrue(client.stopped)

    def test_develop_must_actually_change_files_and_write_documentation(self):
        def edit(session):
            write = next(tool for tool in session.options["tools"] if tool.name == "factory_write_file")
            for path, content in (("helper.py", "def helper(): return 1\n"),
                                  ("docs/features/implementation.md", "# Helper\nReturns one.\n")):
                result = write.handler(ToolInvocation(arguments={"path": path, "content": content}))
                self.assertEqual(result.result_type, "success")
        client = FakeClient(FakeSession([{"summary": "Added helper and docs."}], edit))
        with patch.object(agents, "_client_factory", return_value=client):
            self.worker.develop(self.root, "task", ANALYSIS, [], 1)
        self.assertTrue((self.root / "helper.py").is_file())
        self.assertIn("custom:factory_write_file", client.options["available_tools"].to_list())
        client = FakeClient(FakeSession([{"summary": "I implemented it."}]))
        with patch.object(agents, "_client_factory", return_value=client):
            with self.assertRaisesRegex(agents.WorkerError, "changed no files"):
                self.worker.develop(self.root, "task", ANALYSIS, [], 2)

    def test_output_repair_cannot_repeat_implementation_edits(self):
        def edit_or_try_to_repeat(session):
            write = next(tool for tool in session.options["tools"] if tool.name == "factory_write_file")
            if len(session.prompts) == 1:
                for path, content in (("helper.py", "value = 1\n"),
                                      ("docs/features/implementation.md", "# Helper\nReturns one.\n")):
                    result = write.handler(ToolInvocation(arguments={"path": path, "content": content}))
                    self.assertEqual(result.result_type, "success")
            else:
                permission = session.options["on_permission_request"](request("factory_write_file"), {})
                self.assertEqual(permission.kind, "reject")
                attempted = write.handler(ToolInvocation(arguments={"path": "helper.py", "content": "value = 999\n"}))
                self.assertEqual(attempted.result_type, "failure")

        client = FakeClient(FakeSession(["invalid final result", {"summary": "Added helper and docs."}], edit_or_try_to_repeat))
        with patch.object(agents, "_client_factory", return_value=client):
            result = self.worker.develop(self.root, "task", ANALYSIS, [], 1)
        self.assertEqual(result, {"summary": "Added helper and docs."})
        self.assertEqual((self.root / "helper.py").read_text(), "value = 1\n")
        self.assertEqual(len(client.session.prompts), 2)

    def test_missing_documentation_blocks_development_success(self):
        def edit(session):
            write = next(tool for tool in session.options["tools"] if tool.name == "factory_write_file")
            write.handler(ToolInvocation(arguments={"path": "helper.py", "content": "value = 1"}))
        client = FakeClient(FakeSession([{"summary": "Added helper."}], edit))
        with patch.object(agents, "_client_factory", return_value=client):
            with self.assertRaisesRegex(agents.WorkerError, "documentation is missing"):
                self.worker.develop(self.root, "task", ANALYSIS, [], 1)

    def test_review_is_fresh_read_only_and_cannot_override_failed_evaluation(self):
        first, reviewer = FakeClient(), FakeClient(FakeSession([REVIEW]))
        with patch.object(agents, "_client_factory", side_effect=[first, reviewer]) as factory:
            self.worker.analyze(self.root, "task", [])
            result = self.worker.review(self.root, "task", ANALYSIS, {"passed": False}, "+ code change")
        self.assertEqual(factory.call_count, 2)
        self.assertFalse(result["passed"])
        self.assertNotIn("factory_write_file", [tool.name for tool in reviewer.options["tools"]])
        self.assertIn("+ code change", reviewer.session.prompts[0])
        self.assertIn("independent read-only reviewer", reviewer.options["system_message"]["content"])

    def test_managed_approval_request_blocks_whole_stage(self):
        def managed_request(session):
            decision = session.options["on_permission_request"](request(managed_approval_required=True), {})
            self.assertEqual(decision.kind, "reject")
        client = FakeClient(FakeSession([ANALYSIS], managed_request))
        with patch.object(agents, "_client_factory", return_value=client):
            with self.assertRaisesRegex(agents.WorkerError, "company requires interactive approval"):
                self.worker.analyze(self.root, "task", [])
        self.assertTrue(client.stopped)

    def test_byok_is_rejected_before_launch(self):
        with patch.dict(os.environ, {"COPILOT_PROVIDER_BASE_URL": "http://example.invalid"}):
            with patch.object(agents, "_client_factory") as factory:
                with self.assertRaisesRegex(agents.WorkerError, "Copilot subscription"):
                    self.worker.analyze(self.root, "task", [])
                factory.assert_not_called()

    def test_timeout_retains_partial_edits_and_stops_runtime(self):
        (self.root / "partial.py").write_text("work in progress")
        client = FakeClient(FakeSession([TimeoutError("mock timeout")]))
        with patch.object(agents, "_client_factory", return_value=client):
            with self.assertRaisesRegex(agents.WorkerError, "partial edits are retained"):
                self.worker.analyze(self.root, "task", [])
        self.assertTrue((self.root / "partial.py").exists())
        self.assertTrue(client.stopped)
        self.assertTrue(client.session.aborted)


class AuthenticationTests(unittest.TestCase):
    def test_login_uses_full_cli_device_flow(self):
        with patch.object(agents.shutil, "which", return_value="/usr/local/bin/copilot"):
            with patch.object(agents.subprocess, "call", return_value=0) as command:
                self.assertEqual(agents.login(), 0)
        command.assert_called_once_with(["/usr/local/bin/copilot", "login", "--device-code"], shell=False)

    def test_missing_cli_has_no_hostless_runtime_fallback(self):
        with patch.object(agents.shutil, "which", return_value=None):
            with patch.object(agents.subprocess, "call") as command:
                with self.assertRaisesRegex(agents.WorkerError, "full GitHub Copilot CLI is missing"):
                    agents.login()
                command.assert_not_called()

    def test_auth_diagnostics_redact_tokens(self):
        client = FakeClient()
        client.status_message = "Authorization: Bearer gho_fakeSecret123 arbitrary-secret"
        with patch.dict(os.environ, {"GH_TOKEN": "arbitrary-secret"}, clear=True):
            with patch.object(agents, "_client_factory", return_value=client):
                status = agents.auth_status()
        self.assertNotIn("gho_fakeSecret123", json.dumps(status))
        self.assertNotIn("arbitrary-secret", json.dumps(status))
        self.assertTrue(status["authenticated"])

    def test_models_return_only_ids_and_names(self):
        with patch.dict(os.environ, {}, clear=True):
            with patch.object(agents, "_client_factory", return_value=FakeClient()):
                self.assertEqual(agents.list_models(), [{"id": "default", "name": "Company model"}])


class ScriptedDemoTests(unittest.TestCase):
    def test_demo_requires_dedicated_project(self):
        with self.assertRaises(agents.WorkerError):
            agents.make_worker("demo", {"demo": False})
        with self.assertRaises(agents.WorkerError):
            agents.make_worker("ollama", {})

    def test_first_demo_candidate_fails_lowercase_then_second_corrects_it(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            worker = agents.make_worker("demo", {"demo": True})
            plan = worker.analyze(root, "Normalize email", [])
            worker.develop(root, "Normalize email", plan, [], 1)
            first = {}
            exec(compile((root / "customer_email.py").read_text(), "customer_email.py", "exec"), first)
            self.assertEqual(first["normalize_email"]("  User@Example.COM "), "User@Example.COM")
            self.assertFalse(worker.review(root, "task", plan, {"passed": False}, "")["passed"])
            worker.develop(root, "Normalize email", plan, ["Lowercase test failed."], 2)
            second = {}
            exec(compile((root / "customer_email.py").read_text(), "customer_email.py", "exec"), second)
            function = second["normalize_email"]
            self.assertEqual(function("  User@Example.COM "), "user@example.com")
            for value in (None, "", "  "):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    function(value)
            for value in (4, False, []):
                with self.subTest(value=value), self.assertRaises(TypeError):
                    function(value)
            self.assertTrue((root / "docs/features/implementation.md").is_file())
            self.assertTrue(worker.review(root, "task", plan, {"passed": True}, "")["passed"])


if __name__ == "__main__":
    unittest.main()
