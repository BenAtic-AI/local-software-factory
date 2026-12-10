"""SF-005A slice 1: offline receipts and denied operations; no Git execution."""

from __future__ import annotations

import copy
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from local_factory import cli, service
from local_factory.delivery import DIRECT_INTEGRATION_BLOCKED, delivery_state
from local_factory.run_view import build_run_view


class DeliveryTests(unittest.TestCase):
    def test_receipt_matrix_never_infers_remote_delivery(self):
        cases = [
            ({}, "not_committed"),
            ({"status": "rejected", "candidate_tree": "tree"}, "not_committed"),
            ({"status": "completed"}, "unknown"),
            ({"status": "completed", "final_commit": "a" * 40}, "committed_local"),
            ({"status": "blocked", "final_commit": "a" * 40}, "committed_local"),
            ({"integrated_commit": "a" * 40}, "legacy_integrated"),
            ({"metadata": {"integrated_at": "2026-11-01T00:00:00Z"}}, "legacy_integrated"),
            ({"activity": [{"kind": "integrated", "data": {"final_commit": "a" * 40}}]}, "legacy_integrated"),
            ({"metadata": {"integrated": True}}, "not_committed"),
            ({"status": "completed", "delivery": {"status": "integrated_through_pr"}}, "unknown"),
        ]
        for state, expected in cases:
            with self.subTest(state=state):
                before = copy.deepcopy(state)
                delivery = delivery_state(state)
                self.assertEqual(expected, delivery["status"])
                self.assertEqual("unverified", delivery["publication"])
                self.assertEqual("unverified", delivery["pull_request"])
                self.assertFalse(delivery["direct_integration_allowed"])
                self.assertEqual(before, state)

    def test_service_denies_before_reading_or_mutating_any_project(self):
        with patch.object(service, "get_run") as read, \
             patch.object(service, "_file_lock") as lock, \
             patch.object(service, "_write_json") as write, \
             patch.object(service, "_append_event") as event, \
             patch.object(service.subprocess, "run") as git:
            for run in ("a" * 12, "invalid", ""):
                with self.subTest(run=run), self.assertRaisesRegex(ValueError, "Direct integration is disabled"):
                    service.integrate_run(Path("unused-product"), run)
            for call in (read, lock, write, event, git):
                call.assert_not_called()

    def test_cli_stale_command_is_nonzero_and_never_invokes_git(self):
        output = io.StringIO()
        with patch.object(service.subprocess, "run") as git, redirect_stderr(output):
            result = cli.main(["integrate", "--repo", "unused-product", "--run", "a" * 12])
        self.assertNotEqual(0, result)
        self.assertIn(DIRECT_INTEGRATION_BLOCKED, output.getvalue())
        git.assert_not_called()

    def test_cli_text_does_not_equate_completion_with_delivery(self):
        state = {"run_id": "a" * 12, "status": "completed", "worktree_path": "unused",
                 "branch": "factory/feature", "final_commit": "b" * 40}
        for legacy in (False, True):
            if legacy:
                state["metadata"] = {"integrated_at": "2026-11-01T00:00:00Z"}
            output = io.StringIO()
            with redirect_stdout(output):
                cli._print_run(state)
            self.assertIn(delivery_state(state)["label"], output.getvalue())
            self.assertNotIn("Integrated into project: yes", output.getvalue())

    def test_read_restart_and_list_preserve_three_separate_feature_receipts(self):
        # Metadata-only fixtures: no repositories, Git commands or graph execution.
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            for index in range(1, 4):
                run_id = str(index) * 12
                root = repo / ".factory" / "runs" / run_id
                root.mkdir(parents=True)
                initial = {"run_id": run_id, "repo_path": str(repo), "status": "completed", "base_commit": "0" * 40,
                           "final_commit": str(index) * 40, "branch": f"factory/{run_id}"}
                meta = {"initial_state": initial, "created_at": str(index), "active": False}
                if index == 1:
                    meta["integrated_at"] = "2026-11-01T00:00:00Z"
                (root / "run.json").write_text(json.dumps(meta), encoding="utf-8")
                if index == 2:
                    # An interrupted first publication journal initialization
                    # must not break run/project listing or write schema on GET.
                    (root / "publication.sqlite").touch()
            before = {p: p.read_bytes() for p in repo.rglob("*") if p.is_file()}
            with patch.object(service, "_graph") as graph, \
                 patch.object(service, "_candidate_freshness", return_value=(None, "")), \
                 patch.object(service.subprocess, "run") as git:
                graph.return_value.__enter__.return_value.get_state.return_value = SimpleNamespace(values={}, tasks=[])
                first = service.list_runs(repo)
                restarted = service.list_runs(repo)
                self.assertEqual(first, restarted)
                self.assertEqual(["committed_local", "committed_local", "legacy_integrated"],
                                 [run["delivery"]["status"] for run in first])
                self.assertEqual(3, len({run["delivery"]["commit"] for run in first}))
                self.assertEqual(3, len({run["branch"] for run in first}))
                git.assert_not_called()
            self.assertEqual(before, {p: p.read_bytes() for p in repo.rglob("*") if p.is_file()})

    def test_cli_list_distinguishes_completed_delivery_receipts(self):
        runs = [
            {"run_id": "a" * 12, "task": "First", "status": "completed", "final_commit": "a" * 40},
            {"run_id": "b" * 12, "task": "Second", "status": "completed", "metadata": {"integrated_at": "recorded"}},
            {"run_id": "c" * 12, "task": "Third", "status": "completed"},
        ]
        output = io.StringIO()
        with patch.object(service, "list_runs", return_value=runs), redirect_stdout(output):
            result = cli.main(["status", "--repo", "unused-product"])
        self.assertEqual(0, result)
        for run, line in zip(runs, output.getvalue().splitlines(), strict=True):
            self.assertIn(run["run_id"], line)
            self.assertIn(delivery_state(run)["label"], line)

    def test_commit_step_and_history_label_legacy_provenance(self):
        state = {"status": "completed", "final_commit": "a" * 40,
                 "activity": [{"id": "receipt", "kind": "integrated", "node": "finalize",
                               "data": {"final_commit": "a" * 40}}]}
        view = build_run_view(state, project_slug="product", active=False, allowed_actions=[])
        self.assertEqual("legacy_integrated", view["run"]["delivery"]["status"])
        self.assertIn("no PR merge provenance", view["activity"][0]["summary"])
        commit = next(step for step in view["steps"] if step["id"] == "commit")
        self.assertIn("Legacy direct integration recorded", commit["summary"])
        self.assertIn("legacy recovery is not available", commit["outputs"][-1]["detail"])


if __name__ == "__main__":
    unittest.main()
