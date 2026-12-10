"""Behavioral presentation checks: evidence, candidate identity and honest states."""

from __future__ import annotations

import copy
import unittest

from local_factory.run_view import build_run_view


TREE = "a" * 40


def ready_state() -> dict:
    return {
        "run_id": "0123456789ab", "task": "Normalize email without losing the original input.",
        "status": "awaiting_review", "pending": True, "candidate_tree": TREE,
        "candidate_valid": True, "candidate_error": "", "attempt": 2, "round_attempt": 2,
        "config": {"max_attempts": 3, "profile": "dotnet", "model": {"provider": "codex"}},
        "interrupts": [{"kind": "review"}], "branch": "factory/0123456789ab",
        "plan": {"summary": "Implement normalization.", "acceptance_criteria": ["Preserve original input."], "plan": ["Add normalization."], "questions": []},
        "development": {"summary": "Normalize before validation; add regression coverage."},
        "evaluation": {"candidate_tree": TREE, "passed": True, "summary": "1/1 checks passed.", "checks": [
            {"name": "tests", "passed": True, "summary": "Seven tests executed.", "tests_executed": 7, "argv": ["dotnet", "test"], "log_excerpt": "Passed: 7", "duration_seconds": 1.2}]},
        "review": {"candidate_tree": TREE, "passed": True, "summary": "No blocking findings.", "findings": []},
        "approval": {}, "metadata": {"created_at": "2026-10-31T12:00:00+00:00", "updated_at": "2026-10-31T12:02:04+00:00"},
        "diff": "diff --git a/example.cs b/example.cs\n--- a/example.cs\n+++ b/example.cs\n@@ -1 +1 @@\n-old\n+new\n",
    }


class RunViewTests(unittest.TestCase):
    def view(self, state=None, *, active=False, actions=None, error=""):
        return build_run_view(state or ready_state(), project_slug="customer-sync", active=active,
                              allowed_actions=actions if actions is not None else ["approve", "changes", "recheck"], error=error)

    def test_ready_view_uses_actual_results_without_fabricating_criterion_proof(self):
        view = self.view()
        self.assertEqual("ready", view["review"]["readiness"])
        self.assertTrue(view["review"]["approvalAllowed"])
        self.assertEqual("not_mapped", view["review"]["acceptance"][0]["status"])
        self.assertEqual(7, view["review"]["checks"][0]["testsExecuted"])
        self.assertIsNone(view["review"]["diagram"])
        self.assertEqual("ChatGPT (Codex)", view["run"]["provider"])
        self.assertEqual("02:04", view["run"]["elapsed"])
        self.assertEqual(1, view["review"]["files"][0]["additions"])
        self.assertEqual(1, view["review"]["files"][0]["deletions"])

    def test_empty_missing_or_mismatched_evidence_never_allows_approval(self):
        for change in ("empty_checks", "missing_review", "missing_findings", "stale_evaluation", "stale_review", "unverified_worktree"):
            with self.subTest(change=change):
                state = ready_state()
                if change == "empty_checks": state["evaluation"]["checks"] = []
                if change == "missing_review": state["review"] = {}
                if change == "missing_findings": state["review"].pop("findings")
                if change == "stale_evaluation": state["evaluation"]["candidate_tree"] = "b" * 40
                if change == "stale_review": state["review"]["candidate_tree"] = "b" * 40
                if change == "unverified_worktree": state["candidate_valid"] = None
                brief = self.view(state)["review"]
                self.assertEqual("incomplete", brief["readiness"])
                self.assertFalse(brief["approvalAllowed"])

    def test_working_files_changed_after_review_explains_the_missing_gate(self):
        state = ready_state()
        state.update(candidate_valid=False, candidate_error="Working files changed. Recheck them.")
        brief = self.view(state)["review"]
        self.assertEqual("incomplete", brief["readiness"])
        self.assertIn("Working files changed", brief["decisionReason"])
        self.assertFalse(brief["approvalAllowed"])

    def test_old_passes_are_not_current_while_a_new_iteration_is_running(self):
        state = ready_state()
        state.update(status="developing", attempt=3, pending=False, interrupts=[])
        view = self.view(state, active=True, actions=[])
        self.assertEqual("pending", view["review"]["readiness"])
        self.assertFalse(view["review"]["approvalAllowed"])
        self.assertEqual("running", next(s for s in view["steps"] if s["id"] == "develop")["status"])
        evaluation = next(s for s in view["steps"] if s["id"] == "evaluate")
        self.assertEqual("pending", evaluation["status"])
        self.assertIn("Earlier candidate evidence", evaluation["summary"])

    def test_active_development_uses_start_receipt_attempt_and_no_old_duration(self):
        for previous in (0, 1):
            with self.subTest(previous=previous):
                state = ready_state()
                state.update(status="developing", attempt=previous, round_attempt=previous, pending=False, interrupts=[])
                state["activity"] = [
                    {"id": "old-start", "time": "2026-10-31T12:00:01+00:00", "kind": "stage_started", "node": "develop", "stage": "developing", "attempt": previous, "candidate_tree": TREE},
                    {"id": "old-complete", "time": "2026-10-31T12:00:22+00:00", "kind": "stage_completed", "node": "develop", "stage": "developing", "attempt": previous, "candidate_tree": TREE, "data": {"development": {"summary": "Earlier implementation."}}},
                    {"id": "current-start", "time": "2026-10-31T12:01:00+00:00", "kind": "stage_started", "node": "develop", "stage": "developing", "attempt": previous + 1, "candidate_tree": TREE},
                ]
                view = self.view(state, active=True, actions=[])
                self.assertEqual(previous + 1, view["run"]["iteration"])
                self.assertEqual(previous + 1, view["run"]["roundAttempt"])
                self.assertEqual("", next(step for step in view["steps"] if step["id"] == "develop")["duration"])
                self.assertEqual(previous, state["attempt"])

    def test_failed_checks_and_findings_are_blocked_without_clean_review_claim(self):
        state = ready_state()
        state["evaluation"]["passed"] = False
        state["evaluation"]["checks"][0]["passed"] = False
        self.assertEqual("blocked", self.view(state)["review"]["readiness"])
        state = ready_state()
        state["review"]["findings"] = [{"severity": "blocking", "message": "Original input is overwritten.", "path": "example.cs"}]
        brief = self.view(state)["review"]
        self.assertEqual("blocked", brief["readiness"])
        self.assertFalse(brief["approvalAllowed"])
        self.assertNotIn("impact", brief["findings"][0])

    def test_approval_receipt_requires_recorded_approval_not_submitted_event(self):
        state = ready_state()
        state["activity"] = [{"id": "submitted", "time": "2026-10-31T12:02:05+00:00", "kind": "decision_submitted", "node": "human_review", "stage": "awaiting_review", "attempt": 2, "candidate_tree": TREE, "data": {"action": "approve"}}]
        self.assertIsNone(self.view(state)["review"]["approvalRecord"])
        state.update(status="completed", pending=False, interrupts=[], final_commit="c" * 40,
                     approval={"action": "approve", "candidate_tree": TREE})
        brief = self.view(state, actions=["integrate"])["review"]
        self.assertEqual("approved", brief["readiness"])
        self.assertFalse(brief["approvalAllowed"])
        self.assertEqual(TREE, brief["approvalRecord"]["candidate"])
        self.assertEqual("c" * 40, brief["approvalRecord"]["commit"])

    def test_old_events_are_labeled_without_fake_attempt_evidence(self):
        state = ready_state()
        state["activity"] = [{"id": "legacy-0", "time": "2026-10-31T12:00:01+00:00", "stage": "evaluating", "kind": "legacy"}]
        state["activity_truncated"] = True
        view = self.view(state)
        event = view["activity"][0]
        self.assertTrue(event["legacy"])
        self.assertEqual("pending", event["status"])
        self.assertEqual([], event["evidence"])
        self.assertEqual(0, event["attempt"])
        self.assertTrue(view["activityTruncated"])
        self.assertTrue(any("older stage-only" in limit for limit in view["review"]["limits"]))

    def test_truncated_diff_does_not_claim_exact_line_totals(self):
        state = ready_state()
        state["diff"] += "\n[Diff truncated for display; inspect the full worktree before approval.]"
        brief = self.view(state)["review"]
        self.assertTrue(brief["diffTruncated"])
        self.assertIsNone(brief["files"][0]["additions"])
        self.assertIsNone(brief["files"][0]["deletions"])

    def test_review_diff_stays_bound_to_recorded_candidate_after_worktree_drift(self):
        state = ready_state()
        original = state["diff"]
        state.update(review_diff=original, current_diff="diff --git a/unreviewed.txt b/unreviewed.txt\n+unreviewed working change", candidate_valid=False,
                     candidate_error="Working files changed. Recheck them.")
        brief = self.view(state)["review"]
        self.assertEqual(original, brief["diff"])
        self.assertNotIn("unreviewed.txt", brief["diff"])
        self.assertEqual("incomplete", brief["readiness"])

    def test_review_evidence_reports_actual_agent_result_and_missing_result(self):
        brief = self.view()["review"]
        check = next(item for item in brief["checks"] if item["name"] == "Agent review")
        self.assertEqual("passed", check["status"])
        self.assertEqual("No blocking findings.", check["summary"])
        state = ready_state()
        state["review"] = {}
        check = next(item for item in self.view(state)["review"]["checks"] if item["name"] == "Agent review")
        self.assertEqual("not_run", check["status"])
        self.assertIn("has not completed", check["summary"])

    def test_diff_counts_triple_prefix_content_inside_hunks(self):
        state = ready_state()
        state["diff"] = "diff --git a/counter.cs b/counter.cs\n--- a/counter.cs\n+++ b/counter.cs\n@@ -1,2 +1,2 @@\n---counter;\n+++counter;\n context\n"
        file = self.view(state)["review"]["files"][0]
        self.assertEqual(1, file["additions"])
        self.assertEqual(1, file["deletions"])

    def test_evaluation_receipt_names_the_tree_tested_before_files_changed(self):
        state = ready_state()
        before = "b" * 40
        state["evaluation"]["candidate_tree"] = before
        state["activity"] = [{"id": "evaluated", "time": "2026-10-31T12:00:01+00:00", "kind": "stage_completed", "node": "evaluate", "stage": "evaluating", "attempt": 2,
                              "candidate_tree": TREE, "data": {"evaluation": copy.deepcopy(state["evaluation"])}}]
        view = self.view(state)
        self.assertEqual(before, view["activity"][0]["candidate"])
        self.assertEqual("passed", view["activity"][0]["evidence"][0]["status"])
        self.assertEqual("not_run", view["review"]["checks"][0]["status"])
        self.assertIn(before, view["review"]["checks"][0]["summary"])
        self.assertFalse(view["review"]["approvalAllowed"])

    def test_stopped_run_explains_terminal_state_without_inviting_approval(self):
        state = ready_state()
        state.update(status="rejected", pending=False, interrupts=[])
        view = self.view(state, actions=[])
        self.assertFalse(view["review"]["approvalAllowed"])
        self.assertIn("stopped by a human decision", view["review"]["decisionReason"])
        self.assertIn("cannot be approved or resumed", view["review"]["decisionReason"])
        self.assertFalse(any("still progressing" in limit for limit in view["review"]["limits"]))

    def test_input_state_is_unchanged_by_presentation(self):
        state = ready_state()
        original = copy.deepcopy(state)
        self.view(state)
        self.assertEqual(original, state)


if __name__ == "__main__":
    unittest.main()
