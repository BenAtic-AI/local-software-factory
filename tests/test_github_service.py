"""Controller wiring tests; all Git, graph execution and HTTP are mocked."""
from contextlib import nullcontext
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from local_factory import cli, service
from local_factory.github_workspace import config_digest


class GitHubServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name)
        self.run_id = "a" * 12
        self.config = {"demo": False, "policy_storage": "controller"}
        self.binding = {"repository": "fixture/product", "repository_id": 1, "target_branch": "main",
                        "policy_digest": config_digest(self.config)}
        self.state = {"status": "completed", "config": self.config, "active": False}

    def wiring(self):
        from contextlib import ExitStack
        stack = ExitStack()
        stack.enter_context(patch.object(service, "_metadata", return_value={}))
        stack.enter_context(patch.object(service, "_file_lock", side_effect=lambda path: nullcontext()))
        stack.enter_context(patch.object(service, "get_run", return_value=self.state))
        stack.enter_context(patch("local_factory.github_workspace.load_binding", return_value=self.binding))
        stack.enter_context(patch("local_factory.workspace.load_config", return_value=self.config))
        return stack

    def test_publication_is_not_graph_execution_or_candidate_approval(self):
        with self.wiring(), patch("local_factory.publication.prepare", return_value={"status": "prepared"}) as prepare, \
             patch.object(service, "execute_run") as execute:
            result = service.prepare_publication(self.repo, self.run_id)
            self.assertEqual("prepared", result["status"])
            prepare.assert_called_once_with(self.repo, self.repo / ".factory/runs" / self.run_id, self.state, self.binding)
            execute.assert_not_called()

    def test_current_controller_policy_drift_blocks_writes_but_not_observation(self):
        with self.wiring(), patch("local_factory.workspace.load_config", return_value={**self.config, "changed": True}), \
             patch("local_factory.publication.publish") as publish, \
             patch("local_factory.publication.prepare") as prepare, \
             patch("local_factory.publication.refresh", return_value={"status": "pr_open"}) as refresh:
            with self.assertRaisesRegex(ValueError, "controller policy changed"):
                service.publish_run(self.repo, self.run_id, "b" * 32)
            with self.assertRaisesRegex(ValueError, "controller policy changed"):
                service.prepare_publication(self.repo, self.run_id)
            service.refresh_publication(self.repo, self.run_id)
            publish.assert_not_called()
            prepare.assert_not_called()
            refresh.assert_called_once()

    def test_active_incomplete_demo_and_unbound_runs_never_publish(self):
        for change in ({"active": True}, {"status": "awaiting_review"}, {"config": {"demo": True}}):
            with self.subTest(change=change), self.wiring(), patch.object(service, "get_run", return_value={**self.state, **change}), \
                 patch("local_factory.publication.publish") as publish:
                with self.assertRaises(ValueError):
                    service.publish_run(self.repo, self.run_id, "b" * 32)
                publish.assert_not_called()
        with self.wiring(), patch("local_factory.github_workspace.load_binding", return_value=None), \
             patch("local_factory.publication.publish") as publish:
            with self.assertRaises(ValueError):
                service.publish_run(self.repo, self.run_id, "b" * 32)
            publish.assert_not_called()

    def test_lock_conflict_prevents_remote_call(self):
        with self.wiring(), patch.object(service, "_file_lock", side_effect=RuntimeError("Another process")), \
             patch("local_factory.publication.publish") as publish:
            with self.assertRaises(RuntimeError):
                service.publish_run(self.repo, self.run_id, "b" * 32)
            publish.assert_not_called()

    def test_new_managed_setup_requires_binding_not_local_initialization(self):
        with patch("local_factory.workspace.setup_repo") as setup, \
             patch("local_factory.github_workspace.bind_repository", return_value={"github": self.binding}) as bind:
            with self.assertRaisesRegex(ValueError, "existing GitHub"):
                service.setup_project(self.repo / "missing", "Spec")
            setup.assert_not_called()
            bind.assert_not_called()
            result = service.setup_project(self.repo / "bound", "Spec", github_repository="fixture/product")
            self.assertEqual(self.binding, result["github"])
            setup.assert_not_called()
            bind.assert_called_once()

    def test_legacy_unbound_start_is_rejected_before_workspace_or_graph(self):
        with patch("local_factory.workspace.load_config", return_value=self.config), \
             patch("local_factory.github_workspace.load_binding", return_value=None), \
             patch("local_factory.workspace.create_workspace") as workspace, patch.object(service, "_graph") as graph:
            with self.assertRaisesRegex(ValueError, "no verified GitHub binding"):
                service.start_run(self.repo, "A bounded feature")
            workspace.assert_not_called()
            graph.assert_not_called()

    def test_cli_publish_requires_explicit_proposal_id_and_never_runs_graph(self):
        import io
        from contextlib import redirect_stdout
        with patch.object(service, "publish_run", return_value={"status": "pr_open"}) as publish, \
             patch.object(service, "execute_run") as execute, redirect_stdout(io.StringIO()):
            self.assertEqual(0, cli.main(["publish", "--repo", str(self.repo), "--run", self.run_id,
                                          "--authorization", "b" * 32]))
            publish.assert_called_once_with(self.repo, self.run_id, "b" * 32)
            execute.assert_not_called()


if __name__ == "__main__":
    unittest.main()
