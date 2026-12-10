"""Real graph receipts survive revisions/restarts; stale decisions stay blocked."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from local_factory.run_view import build_run_view
from local_factory.service import _read_events, execute_run, get_run, setup_project, start_run


class ActivityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.repo = Path(self.temp.name) / "project"
        setup_project(self.repo, "Normalize email text and reject missing/non-text input.", demo=True)

    def start(self):
        run_id = start_run(self.repo, "Implement normalize_email to pass the existing acceptance tests.", worker="demo")
        state = execute_run(self.repo, run_id)
        self.assertEqual("awaiting_review", state["status"], state.get("error"))
        return run_id, state

    def test_real_failure_and_repair_retain_distinct_candidate_evidence(self):
        run_id, state = self.start()
        evaluations = [event for event in state["activity"] if event.get("node") == "evaluate" and event["kind"] == "stage_completed"]
        self.assertEqual([1, 2], [event["attempt"] for event in evaluations])
        self.assertFalse(evaluations[0]["data"]["evaluation"]["passed"])
        self.assertTrue(evaluations[1]["data"]["evaluation"]["passed"])
        self.assertNotEqual(evaluations[0]["candidate_tree"], evaluations[1]["candidate_tree"])
        self.assertIn("FAILED", evaluations[0]["data"]["evaluation"]["checks"][1]["log_excerpt"])
        self.assertIn("OK", evaluations[1]["data"]["evaluation"]["checks"][1]["log_excerpt"])
        loaded = get_run(self.repo, run_id)
        self.assertEqual([event["id"] for event in state["activity"]], [event["id"] for event in loaded["activity"]])
        self.assertEqual(len(loaded["activity"]), len({event["id"] for event in loaded["activity"]}))
        view = build_run_view(loaded, project_slug="project", active=False, allowed_actions=["approve"])
        evaluation_step = next(step for step in view["steps"] if step["id"] == "evaluate")
        self.assertTrue(any(attempt["status"] == "failed" and attempt["evidence"] for attempt in evaluation_step["attempts"]))
        self.assertTrue(view["review"]["approvalAllowed"])

    def test_worktree_check_is_read_only_and_untracked_changes_disable_readiness(self):
        run_id, state = self.start()
        worktree = Path(state["worktree_path"])
        index_before = subprocess.check_output(["git", "-C", str(worktree), "write-tree"], text=True).strip()
        (worktree / "new-file.txt").write_text("An unreviewed change.\n")
        loaded = get_run(self.repo, run_id)
        self.assertFalse(loaded["candidate_valid"])
        index_after = subprocess.check_output(["git", "-C", str(worktree), "write-tree"], text=True).strip()
        self.assertEqual(index_before, index_after)
        view = build_run_view(loaded, project_slug="project", active=False, allowed_actions=["approve"])
        self.assertEqual("incomplete", view["review"]["readiness"])
        self.assertFalse(view["review"]["approvalAllowed"])

    def test_stale_feedback_is_rejected_when_bound_to_a_candidate(self):
        run_id, state = self.start()
        with self.assertRaisesRegex(ValueError, "older candidate"):
            execute_run(self.repo, run_id, {"action": "changes", "text": "Please revise the change.", "candidate_tree": "0" * 40})
        self.assertEqual("awaiting_review", get_run(self.repo, run_id)["status"])
        # Existing CLI calls without a candidate binding remain compatible.
        result = execute_run(self.repo, run_id, {"action": "reject"})
        self.assertEqual("rejected", result["status"])

    def test_submitted_approval_is_followed_by_actual_recorded_approval_and_commit(self):
        run_id, state = self.start()
        result = execute_run(self.repo, run_id, {"action": "approve", "candidate_tree": state["candidate_tree"]})
        self.assertEqual("completed", result["status"], result.get("error"))
        events = result["activity"]
        submitted = next(index for index, event in enumerate(events) if event["kind"] == "decision_submitted")
        recorded = next(index for index, event in enumerate(events) if event["kind"] == "stage_completed" and event.get("node") == "human_review")
        committed = next(index for index, event in enumerate(events) if event["kind"] == "stage_completed" and event.get("node") == "finalize")
        self.assertLess(submitted, recorded)
        self.assertLess(recorded, committed)
        self.assertEqual(state["candidate_tree"], events[recorded]["data"]["approval"]["candidate_tree"])
        view = build_run_view(result, project_slug="project", active=False, allowed_actions=["integrate"])
        self.assertEqual(result["final_commit"], view["review"]["approvalRecord"]["commit"])

    def test_legacy_partial_and_bounded_journal_records_are_honest(self):
        directory = Path(self.temp.name) / "journal"
        directory.mkdir()
        path = directory / "events.jsonl"
        path.write_text(json.dumps({"time": "2026-10-31T12:00:00+00:00", "stage": "analyzing"}) + "\n")
        events, truncated = _read_events(directory)
        first_id = events[0]["id"]
        self.assertEqual("legacy", events[0]["kind"])
        self.assertFalse(truncated)
        with path.open("a") as stream:
            stream.write('{"stage":')
        events, truncated = _read_events(directory)
        self.assertEqual(first_id, events[0]["id"])
        self.assertTrue(truncated)
        path.write_text("".join(json.dumps({"id": str(index), "stage": "evaluating", "kind": "stage_started"}) + "\n" for index in range(260)))
        events, truncated = _read_events(directory)
        self.assertEqual(250, len(events))
        self.assertEqual("10", events[0]["id"])
        self.assertTrue(truncated)


if __name__ == "__main__":
    unittest.main()
