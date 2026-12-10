from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from local_factory.cli import _parser, main


class CliProviderTests(unittest.TestCase):
    def test_login_routes_only_to_the_explicit_provider(self):
        with patch("local_factory.codex_auth.login", return_value=0) as codex, \
                patch("local_factory.agents.login", return_value=0) as copilot:
            self.assertEqual(0, main(["login", "--provider", "codex"]))
            codex.assert_called_once_with()
            copilot.assert_not_called()
            self.assertEqual(0, main(["login"]))
            copilot.assert_called_once_with()

    def test_codex_models_uses_codex_catalog(self):
        output = io.StringIO()
        models = [{"id": "subscription-model", "name": "Subscription model"}]
        with patch("local_factory.codex_auth.list_models", return_value=models) as codex, \
                patch("local_factory.agents.list_models") as copilot, redirect_stdout(output):
            self.assertEqual(0, main(["models", "--provider", "codex"]))
        self.assertEqual(models, json.loads(output.getvalue()))
        codex.assert_called_once_with()
        copilot.assert_not_called()

    def test_codex_doctor_reports_missing_subscription_sign_in(self):
        output = io.StringIO()
        with patch("local_factory.codex_auth.auth_status", return_value={"authenticated": False}) as codex, \
                patch("local_factory.agents.auth_status") as copilot, \
                patch("local_factory.cli.shutil.which", return_value="/fixture/bin/tool"), \
                redirect_stdout(output):
            self.assertEqual(1, main(["doctor", "--auth", "--provider", "codex"]))
        result = json.loads(output.getvalue())
        self.assertEqual("codex", result["provider"])
        self.assertFalse(result["codex_auth"]["authenticated"])
        codex.assert_called_once_with()
        copilot.assert_not_called()

    def test_setup_passes_provider_without_reordering_legacy_arguments(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            spec = root / "spec.md"
            spec.write_text("Expected project behavior")
            output = io.StringIO()
            with patch("local_factory.service.setup_project", return_value={}) as setup, redirect_stdout(output):
                self.assertEqual(0, main(["setup-repo", str(root / "project"), "--spec", str(spec),
                                          "--provider", "codex", "--model", "codex-model"]))
            setup.assert_called_once_with(root / "project", "Expected project behavior", "dotnet",
                                          "codex-model", provider="codex")

    def test_start_uses_project_policy_by_default(self):
        args = _parser().parse_args(["start", "--repo", "/fixture", "--task", "A bounded change"])
        self.assertIsNone(args.worker)
        explicit = _parser().parse_args(["start", "--repo", "/fixture", "--task", "A bounded change",
                                        "--worker", "codex"])
        self.assertEqual("codex", explicit.worker)


if __name__ == "__main__":
    unittest.main()
