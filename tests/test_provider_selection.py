from __future__ import annotations

import copy
import json
import tempfile
import unittest
from contextlib import ExitStack, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from local_factory import github_workspace, service, workspace
from local_factory.workspace import WorkspaceError, validate_config


class ProviderSelectionTests(unittest.TestCase):
    """Persist real run metadata without Git, HTTP, models or evaluation execution."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.repo = Path(self.temp.name) / "project"
        mocks = ExitStack()
        self.addCleanup(mocks.close)
        mocks.enter_context(patch.object(github_workspace, "bind_repository", side_effect=self.bind_repository))
        mocks.enter_context(patch.object(workspace, "setup_repo", side_effect=self.setup_demo))
        mocks.enter_context(patch.object(workspace, "load_config", side_effect=self.load_config))
        mocks.enter_context(patch.object(github_workspace, "load_binding", side_effect=self.load_binding))
        mocks.enter_context(patch.object(github_workspace, "create_bound_workspace", side_effect=self.create_bound_workspace))
        mocks.enter_context(patch.object(workspace, "create_workspace", side_effect=self.create_workspace))
        graph = SimpleNamespace(get_state=lambda config: SimpleNamespace(values={}, tasks=[]))
        mocks.enter_context(patch.object(service, "_graph", side_effect=lambda repo: nullcontext(graph)))
        mocks.enter_context(patch.object(service, "_candidate_freshness", return_value=(None, "")))

    def write_config(self, repo, config):
        path = repo / ".factory" / "project.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
        return path.read_text(encoding="utf-8")

    def load_config(self, repo):
        return validate_config(json.loads((repo / ".factory" / "project.json").read_text(encoding="utf-8")))

    def load_binding(self, repo):
        config = self.load_config(repo)
        if config["demo"]:
            return None
        # Binding verification/policy drift belongs to GitHub workspace tests.
        return {"repository": "fixture/product", "repository_id": 1, "target_branch": "main",
                "policy_digest": github_workspace.config_digest(config)}

    def bind_repository(self, repo, repository, spec, profile="python", model="", provider="copilot"):
        self.assertEqual("fixture/product", repository)
        config = workspace.default_config(profile, model=model, provider=provider)
        config.update(policy_storage="controller", context_paths=["AGENTS.md", "docs/project/factory-spec.md"])
        self.write_config(repo, config)
        return {"path": str(repo), "slug": repo.name, "config": config, "github": self.load_binding(repo)}

    def setup_demo(self, repo, spec, profile="python", *, demo=False, model="", provider="copilot"):
        self.assertTrue(demo)
        config = workspace.default_config(profile, demo=demo, model=model, provider=provider)
        self.write_config(repo, config)
        return config

    def create_workspace(self, repo, run_id):
        target = repo / ".factory" / "worktrees" / run_id
        self.write_config(target, self.load_config(repo))
        return {"worktree_path": str(target), "branch": f"factory/{run_id}", "base_commit": "a" * 40}

    def create_bound_workspace(self, repo, run_id, config):
        self.assertEqual(self.load_config(repo), config)
        result = self.create_workspace(repo, run_id)
        result["github"] = {**self.load_binding(repo), "verified_target": result["base_commit"]}
        return result

    def update_policy(self, config):
        return self.write_config(self.repo, config)

    def test_legacy_config_and_saved_run_keep_copilot_without_rewriting_policy(self):
        created = service.setup_project(self.repo, "A bounded feature", github_repository="fixture/product")
        self.assertEqual("copilot", created["config"]["model"]["provider"])
        legacy = copy.deepcopy(created["config"])
        del legacy["model"]["provider"]
        before = self.update_policy(legacy)
        self.assertNotIn("provider", workspace.load_config(self.repo)["model"])

        run_id = service.start_run(self.repo, "Implement the legacy feature")
        state = service.get_run(self.repo, run_id)
        self.assertEqual("copilot", state["worker"])
        self.assertEqual(legacy, state["config"])
        self.assertEqual(before, (self.repo / ".factory" / "project.json").read_text())
        self.assertEqual(before, (Path(state["worktree_path"]) / ".factory" / "project.json").read_text())

    def test_codex_provider_is_snapshotted_and_existing_run_survives_policy_change(self):
        created = service.setup_project(self.repo, "A bounded feature", provider="codex",
                                        model="account-codex-model", github_repository="fixture/product")
        run_id = service.start_run(self.repo, "Implement with the selected ChatGPT provider")
        state = service.get_run(self.repo, run_id)
        self.assertEqual("codex", state["worker"])
        self.assertEqual("codex", state["config"]["model"]["provider"])
        self.assertEqual("account-codex-model", state["config"]["model"]["name"])

        changed = copy.deepcopy(created["config"])
        changed["model"].update(provider="copilot", name="")
        self.update_policy(changed)
        original = service.get_run(self.repo, run_id)
        self.assertEqual("codex", original["worker"])
        self.assertEqual(created["config"], original["config"])
        self.assertEqual(created["config"], workspace.load_config(Path(original["worktree_path"])))
        next_run = service.start_run(self.repo, "Implement the next feature")
        next_state = service.get_run(self.repo, next_run)
        self.assertEqual("copilot", next_state["worker"])
        self.assertEqual(changed, next_state["config"])
        self.assertEqual(changed, workspace.load_config(Path(next_state["worktree_path"])))

    def test_explicit_worker_cannot_select_another_subscription(self):
        service.setup_project(self.repo, "A bounded feature", provider="codex", github_repository="fixture/product")
        for worker in ("copilot", "demo", "unknown"):
            with self.assertRaises(ValueError):
                service.start_run(self.repo, "Implement a feature", worker=worker)
        self.assertEqual([], service.list_runs(self.repo))
        self.assertFalse((self.repo / ".factory" / "worktrees").exists())
        run_id = service.start_run(self.repo, "Implement with Codex", worker="codex")
        self.assertEqual("codex", service.get_run(self.repo, run_id)["worker"])

    def test_demo_defaults_to_scripted_worker_and_cannot_accidentally_use_a_subscription(self):
        service.setup_project(self.repo, "Demo specification", demo=True)
        for worker in ("copilot", "codex"):
            with self.assertRaises(ValueError):
                service.start_run(self.repo, "Run the demo", worker=worker)
        self.assertEqual([], service.list_runs(self.repo))
        self.assertFalse((self.repo / ".factory" / "worktrees").exists())
        run_id = service.start_run(self.repo, "Run the demo")
        self.assertEqual("demo", service.get_run(self.repo, run_id)["worker"])

    def test_invalid_provider_is_rejected_before_creating_repository(self):
        with self.assertRaisesRegex(WorkspaceError, "provider"):
            service.setup_project(self.repo, "A bounded feature", provider="openai-api",
                                  github_repository="fixture/product")
        self.assertFalse(self.repo.exists())

    def test_config_rejects_unknown_or_nonstring_provider_without_mutating_input(self):
        config = service.setup_project(self.repo, "A bounded feature", github_repository="fixture/product")["config"]
        for provider in ("", "openai-api", "demo", None, True, [], {}):
            with self.subTest(provider=provider):
                invalid = copy.deepcopy(config)
                invalid["model"]["provider"] = provider
                before = copy.deepcopy(invalid)
                with self.assertRaisesRegex(WorkspaceError, "provider"):
                    validate_config(invalid)
                self.assertEqual(before, invalid)


if __name__ == "__main__":
    unittest.main()
