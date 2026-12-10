"""Subscription/auth policy tests with the pinned SDK types; no real credentials."""
from __future__ import annotations

import inspect
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from openai_codex.client import CodexClient, CodexConfig
from openai_codex.generated.v2_all import ConfigReadResponse, GetAccountResponse, ModelListResponse

from local_factory import codex_auth
from local_factory.agents import WorkerError


ACCOUNT = {"account": {"type": "chatgpt", "email": "developer@example.test", "planType": "team"},
           "requiresOpenaiAuth": True}


def effective_config(**changes):
    values = {
        "model_provider": "openai", "forced_login_method": "chatgpt",
        "cli_auth_credentials_store": "file", "sandbox_mode": "read-only",
        "approval_policy": "on-request", "approvals_reviewer": "user",
        "web_search": "disabled", "project_doc_max_bytes": 0,
        "features": {**dict.fromkeys(codex_auth.DISABLED_FEATURES, False), "code_mode_host": True},
        "mcp_servers": {}, "chatgpt_base_url": "https://chatgpt.com/backend-api/",
    }
    values.update(changes)
    return ConfigReadResponse.model_validate({"config": values, "origins": {}})


def model_page(model="model-for-this-account", cursor=None, *, hidden=False):
    return ModelListResponse.model_validate({"data": [{
        "id": "catalog-entry-" + model, "model": model, "displayName": "Account model " + model,
        "description": "Available in the runtime catalog.", "hidden": hidden, "isDefault": True,
        "defaultReasoningEffort": "medium", "supportedReasoningEfforts": [],
    }], "nextCursor": cursor})


class FakeClient:
    def __init__(self, *, account=None, config=None, pages=None):
        self.account = GetAccountResponse.model_validate(ACCOUNT if account is None else account)
        self.effective = config or effective_config()
        self.pages = list(pages or [model_page()])
        self.started = self.initialized = False
        self.closed = threading.Event()
        self.calls = []
        self.close_count = 0

    def start(self):
        inspect.signature(CodexClient.start).bind(self)
        self.started = True

    def initialize(self):
        inspect.signature(CodexClient.initialize).bind(self)
        self.initialized = True

    def account_read(self, params):
        inspect.signature(CodexClient.account_read).bind(self, params)
        self.calls.append(("account/read", params))
        return self.account

    def request(self, method, params, *, response_model):
        inspect.signature(CodexClient.request).bind(self, method, params, response_model=response_model)
        self.calls.append((method, params))
        if method == "config/read":
            assert response_model is ConfigReadResponse
            return self.effective
        if method == "model/list":
            assert response_model is ModelListResponse
            return self.pages.pop(0)
        raise AssertionError(method)

    def close(self):
        self.close_count += 1
        self.closed.set()


class ClientConfigurationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.environment = patch.dict(os.environ, {
            "FACTORY_CODEX_HOME": str(self.root / "factory-profile"),
            "CODEX_HOME": str(self.root / "existing-profile"),
        }, clear=True)
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def test_client_uses_isolated_profile_and_denies_native_approvals(self):
        previous = os.environ["CODEX_HOME"]
        client = codex_auth.make_client()
        inspect.signature(CodexConfig).bind(**{
            "cwd": client.config.cwd, "env": client.config.env,
            "config_overrides": client.config.config_overrides,
            "client_name": client.config.client_name, "experimental_api": True,
        })
        self.assertEqual(client.config.env, {"CODEX_HOME": str(self.root / "factory-profile")})
        self.assertEqual(os.environ["CODEX_HOME"], previous)
        self.assertFalse((self.root / "existing-profile").exists())
        self.assertEqual((self.root / "factory-profile").stat().st_mode & 0o777, 0o700)
        for required in ('forced_login_method="chatgpt"', 'model_provider="openai"',
                         "features.stable_environment_tools=false", "features.shell_tool=false",
                          "skills.include_instructions=false", "features.hooks=false",
                          "features.code_mode=false", "features.code_mode_host=true"):
            self.assertIn(required, client.config.config_overrides)
        for method in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval"):
            self.assertEqual(client._approval_handler(method, {}), {"decision": "decline"})

    def test_external_auth_is_rejected_by_name_without_exposing_value(self):
        for name in codex_auth._EXTERNAL_AUTH_ENV:
            with self.subTest(name=name), patch.dict(os.environ, {name: "a-secret-or-endpoint"}):
                with self.assertRaises(WorkerError) as caught:
                    codex_auth.make_client()
                self.assertIn(name, str(caught.exception))
                self.assertNotIn("a-secret-or-endpoint", str(caught.exception))

    def test_existing_host_profile_and_symlink_profile_are_rejected(self):
        for profile in (os.environ["CODEX_HOME"], os.environ["CODEX_HOME"] + "/child/..", "/"):
            with self.subTest(profile=profile), \
                    patch.dict(os.environ, {"FACTORY_CODEX_HOME": profile}):
                with self.assertRaisesRegex(WorkerError, "dedicated"):
                    codex_auth.make_client()
        target = self.root / "target"
        target.mkdir()
        link = self.root / "link"
        link.symlink_to(target, target_is_directory=True)
        with patch.dict(os.environ, {"FACTORY_CODEX_HOME": str(link / "child")}):
            with self.assertRaisesRegex(WorkerError, "symlink"):
                codex_auth.make_client()
        self.assertFalse((target / "child").exists())

    def test_optional_overrides_cannot_weaken_auth_or_tool_policy(self):
        allowed = codex_auth.make_client(config_overrides=('model_reasoning_effort="high"',))
        self.assertIn('model_reasoning_effort="high"', allowed.config.config_overrides)
        for value in ('features.shell_tool=true', 'forced_login_method="api"',
                      'features.code_mode_host=false',
                      'model_providers.other.base_url="https://example.test"'):
            with self.subTest(value=value), self.assertRaises(WorkerError):
                codex_auth.make_client(config_overrides=(value,))

    def test_device_login_uses_bundled_cli_and_factory_profile(self):
        binary = Path(__file__).resolve()
        with patch.object(codex_auth, "_control_request") as preflight, \
                patch.object(codex_auth, "bundled_codex_path", return_value=binary), \
                patch.object(codex_auth.subprocess, "call", return_value=0) as call:
            self.assertEqual(codex_auth.login(), 0)
        preflight.assert_called_once()
        args, kwargs = call.call_args
        self.assertEqual(args[0][0], str(binary))
        self.assertEqual(args[0][-2:], ["login", "--device-auth"])
        self.assertIn('forced_login_method="chatgpt"', args[0])
        self.assertFalse(kwargs["shell"])
        self.assertEqual(kwargs["env"]["CODEX_HOME"], str(self.root / "factory-profile"))
        self.assertEqual(os.environ["CODEX_HOME"], str(self.root / "existing-profile"))


class RuntimePolicyTests(unittest.TestCase):
    def test_dynamic_tool_host_must_be_explicitly_enabled(self):
        for value in (False, None):
            features = dict.fromkeys(codex_auth.DISABLED_FEATURES, False)
            if value is not None:
                features["code_mode_host"] = value
            with self.subTest(value=value), self.assertRaisesRegex(WorkerError, "code_mode_host"):
                codex_auth.validate_runtime_config(FakeClient(config=effective_config(features=features)))

    def test_effective_config_must_keep_native_capabilities_disabled(self):
        codex_auth.validate_runtime_config(FakeClient())
        for feature in codex_auth.DISABLED_FEATURES:
            values = {**dict.fromkeys(codex_auth.DISABLED_FEATURES, False), "code_mode_host": True}
            values[feature] = True
            with self.subTest(feature=feature), self.assertRaisesRegex(WorkerError, feature):
                codex_auth.validate_runtime_config(FakeClient(config=effective_config(features=values)))

    def test_enabled_mcp_and_external_config_fail_closed(self):
        for field, value in (
            ("mcp_servers", {"azure": {"command": "some-command"}}),
            ("openai_base_url", "https://example.test"),
            ("chatgpt_base_url", "https://example.test"),
            ("model_instructions_file", "/outside/instructions.md"),
            ("model_catalog_json", "/outside/models.json"),
            ("notify", ["some-command"]),
        ):
            with self.subTest(field=field), self.assertRaisesRegex(WorkerError, field):
                codex_auth.validate_runtime_config(FakeClient(config=effective_config(**{field: value})))
        codex_auth.validate_runtime_config(FakeClient(config=effective_config(
            mcp_servers={"azure": {"enabled": False, "command": "unused-command"}})))

    def test_account_read_accepts_subscription_and_rejects_other_auth(self):
        result = codex_auth.require_chatgpt_account(GetAccountResponse.model_validate(ACCOUNT))
        self.assertEqual(result["auth_type"], "chatgpt")
        self.assertEqual(result["plan_type"], "team")
        self.assertEqual(result["login"], "developer@example.test")
        for account in (None, {"type": "apiKey"}, {"type": "amazonBedrock"}):
            with self.subTest(account=account), self.assertRaises(WorkerError):
                codex_auth.require_chatgpt_account({"account": account, "requiresOpenaiAuth": True})
        with self.assertRaises(WorkerError):
            codex_auth.require_chatgpt_account({**ACCOUNT, "requiresOpenaiAuth": False})


class ControlRequestTests(unittest.TestCase):
    def test_auth_status_closes_process_before_success_and_failure_return(self):
        for account, authenticated in ((ACCOUNT, True), ({"account": None, "requiresOpenaiAuth": True}, False)):
            client = FakeClient(account=account)
            with self.subTest(authenticated=authenticated), \
                    patch.object(codex_auth, "make_client", return_value=client):
                result = codex_auth.auth_status()
                self.assertEqual(result["authenticated"], authenticated)
                self.assertTrue(client.closed.is_set())
                self.assertEqual(client.calls[:2], [("config/read", {"includeLayers": False}),
                                                   ("account/read", {"refreshToken": False})])

    def test_model_catalog_is_authenticated_paginated_and_returns_model_slug(self):
        client = FakeClient(pages=[model_page("first", "next-page"), model_page("second")])
        with patch.object(codex_auth, "make_client", return_value=client):
            result = codex_auth.list_models()
        self.assertEqual([model["id"] for model in result], ["first", "second"])
        self.assertEqual(client.calls[-1], ("model/list", {
            "includeHidden": False, "limit": 100, "cursor": "next-page"}))
        self.assertTrue(client.closed.is_set())
        signed_out = FakeClient(account={"account": None, "requiresOpenaiAuth": True})
        with patch.object(codex_auth, "make_client", return_value=signed_out), self.assertRaises(WorkerError):
            codex_auth.list_models()
        self.assertFalse(any(method == "model/list" for method, _ in signed_out.calls))

    def test_repeated_catalog_cursor_is_a_failure(self):
        client = FakeClient(pages=[model_page("first", "same"), model_page("second", "same")])
        with patch.object(codex_auth, "make_client", return_value=client), \
                self.assertRaisesRegex(WorkerError, "repeated"):
            codex_auth.list_models()
        self.assertTrue(client.closed.is_set())

    def test_stalled_rpc_is_closed_at_deadline(self):
        class StalledClient(FakeClient):
            def account_read(self, params):
                if not self.closed.wait(timeout=2):
                    raise AssertionError("Deadline did not close the client")
                raise RuntimeError("transport closed")
        client = StalledClient()
        with patch.object(codex_auth, "make_client", return_value=client), \
                patch.object(codex_auth, "_CONTROL_TIMEOUT_SECONDS", 0.03):
            result = codex_auth.auth_status()
        self.assertFalse(result["authenticated"])
        self.assertIn("did not respond", result["message"])
        self.assertTrue(client.closed.is_set())

    def test_timeout_during_start_prevents_follow_on_rpc_and_closes_late_process(self):
        release = threading.Event()
        finished = threading.Event()
        class SlowStartClient(FakeClient):
            def start(self):
                release.wait(timeout=2)
                self.closed.clear()  # A process becomes available after the deadline.
                self.started = True

            def close(self):
                super().close()
                if self.started:
                    finished.set()
        client = SlowStartClient()
        with patch.object(codex_auth, "make_client", return_value=client), \
                patch.object(codex_auth, "_CONTROL_TIMEOUT_SECONDS", 0.03):
            self.assertFalse(codex_auth.auth_status()["authenticated"])
        release.set()
        self.assertTrue(finished.wait(timeout=1))
        self.assertTrue(client.closed.is_set())
        self.assertFalse(client.initialized)
        self.assertEqual(client.calls, [])


if __name__ == "__main__":
    unittest.main()
