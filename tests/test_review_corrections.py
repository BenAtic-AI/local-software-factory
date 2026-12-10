"""Scripted classifications, real persisted graph/checks/Git candidate receipts.

These tests prove routing for supplied severities, not a model's ability to
classify defects. No inference, evaluator, graph, or persistence is mocked.
"""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from local_factory.agents import DemoWorker, WorkspaceTools
from local_factory.service import execute_run, get_run, setup_project, start_run


DOC_PATH = "docs/features/implementation.md"
WRONG_DOC = "`normalize_email` strips whitespace but preserves uppercase letters."
CORRECT_DOC = "`normalize_email` strips whitespace and lowercases email text."
CORRECTION = (
    "Correct the documentation's claim that uppercase letters are preserved: "
    "customer_email.py returns result.lower()."
)


def git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()


class ScriptedDocumentationWorker(DemoWorker):
    """Choose classifications explicitly; inspect and edit real candidate files."""

    def __init__(self, *, severity="blocking", reported_passed=False, repair=True):
        super().__init__({"demo": True})
        self.severity = severity
        self.reported_passed = reported_passed
        self.repair = repair
        self.develop_calls = []
        self.review_calls = []
        self.original_logs = {}

    def develop(self, worktree, task, plan, feedback, attempt):
        self.develop_calls.append({"attempt": attempt, "feedback": list(feedback)})
        # Bypass the demo's intentional source defect: every candidate must pass
        # actual checks so that only Review, not Evaluate, drives this repair.
        super().develop(worktree, task, plan, feedback, 2)
        corrected = self.severity != "blocking" or (
            self.repair and any(CORRECTION in item for item in feedback)
        )
        WorkspaceTools(worktree, writable=True).write_file(
            DOC_PATH, "# Email normalization\n\n" + (CORRECT_DOC if corrected else WRONG_DOC) + "\n"
        )
        return {"summary": "Scripted documentation candidate; no model contacted."}

    def review(self, worktree, task, plan, evaluation, diff):
        result = super().review(worktree, task, plan, evaluation, diff)
        tools = WorkspaceTools(worktree, writable=False)
        document = tools.read_file(DOC_PATH)["content"]
        result["inspections"].update(tools.inspections)
        findings = []
        if WRONG_DOC in document:
            findings.append({"severity": self.severity, "path": DOC_PATH, "message": CORRECTION})
        elif self.severity == "warning":
            findings.append({"severity": "warning", "path": DOC_PATH,
                             "message": "Optional: add another usage example; current behavior is documented correctly."})
        elif self.severity == "info":
            findings.append({"severity": "info", "path": DOC_PATH,
                             "message": "Observation: the documentation describes whitespace stripping and lowercasing."})
        result.update(
            findings=findings,
            passed=self.reported_passed if WRONG_DOC in document else True,
            summary="Scripted documentation review, not model classification evidence.",
        )
        self.review_calls.append({"evaluation": deepcopy(evaluation), "document": document,
                                  "reported_passed": result["passed"]})
        for check in evaluation["checks"]:
            path = Path(check["log_path"])
            self.original_logs.setdefault(str(path), path.read_bytes())
        return result


class PersistedReviewCorrectionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.repo = Path(temporary.name) / "project"
        setup_project(self.repo, "# Email normalization\nStrip and lowercase text; reject missing/non-text values.", demo=True)
        self.task = "Implement normalize_email and accurately document its behavior."

    def start(self, worker):
        with patch("local_factory.agents.make_worker", return_value=worker):
            run_id = start_run(self.repo, self.task, worker="demo")
            result = execute_run(self.repo, run_id)
        self.assertFalse(result.get("error"), result.get("error"))
        # Reopen the SQLite-backed service rather than relying on worker memory.
        restored = get_run(self.repo, run_id)
        for key in ("status", "attempt", "candidate_tree", "evaluation", "review", "activity"):
            self.assertEqual(restored[key], result[key], key)
        return run_id, restored

    def receipts(self, state, node):
        return [event for event in state["activity"]
                if event["kind"] == "stage_completed" and event["node"] == node]

    def assert_stages(self, state, attempts, terminal):
        started = [event["stage"] for event in state["activity"] if event["kind"] == "stage_started"]
        self.assertEqual(started, ["analyzing"] + ["developing", "evaluating", "reviewing"] * attempts + [terminal])
        completed = [event["node"] for event in state["activity"] if event["kind"] == "stage_completed"]
        self.assertEqual(completed, ["analyze"] + ["develop", "evaluate", "agent_review"] * attempts)
        self.assertEqual(state["attempt"], attempts)
        self.assertEqual(state["round_attempt"], attempts)
        self.assertFalse(state["activity_truncated"])
        self.assertFalse(any(event["kind"] == "decision_submitted" for event in state["activity"]))
        self.assertFalse(state.get("approval"))
        self.assertFalse(state.get("final_commit"))
        self.assertEqual(git(Path(state["worktree_path"]), "rev-parse", "HEAD"), state["base_commit"])

    def assert_real_evidence(self, run_id, state, worker, attempts):
        evaluations = self.receipts(state, "evaluate")
        reviews = self.receipts(state, "agent_review")
        self.assertEqual(len(evaluations), attempts)
        self.assertEqual(len(reviews), attempts)
        check_ids = []
        log_paths = []
        for index, (evaluated, reviewed) in enumerate(zip(evaluations, reviews), 1):
            evaluation = evaluated["data"]["evaluation"]
            review = reviewed["data"]["review"]
            self.assertEqual(evaluated["attempt"], index)
            self.assertEqual(reviewed["attempt"], index)
            self.assertTrue(evaluation["passed"])
            self.assertEqual(evaluated["candidate_tree"], evaluation["candidate_tree"])
            self.assertEqual(reviewed["candidate_tree"], evaluation["candidate_tree"])
            self.assertEqual(review["candidate_tree"], evaluation["candidate_tree"])
            self.assertEqual(review["context_revision"], evaluation["context_revision"])
            supplied = worker.review_calls[index - 1]["evaluation"]
            self.assertEqual(supplied["candidate_tree"], evaluation["candidate_tree"])
            self.assertEqual([check["id"] for check in supplied["checks"]],
                             [check["id"] for check in evaluation["checks"]])
            self.assertIn(DOC_PATH, review["inspections"])
            checks = {check["name"]: check for check in evaluation["checks"]}
            self.assertEqual(set(checks), {"compile", "tests"})
            self.assertEqual(checks["tests"]["tests_executed"], 7)
            self.assertIn("\nOK\n", Path(checks["tests"]["log_path"]).read_text())
            for check in checks.values():
                self.assertTrue(check["passed"])
                self.assertEqual(check["exit_code"], 0)
                check_ids.append(check["id"])
                log_paths.append(check["log_path"])
        self.assertEqual(len(set(check_ids)), len(check_ids))
        self.assertEqual(len(set(log_paths)), len(log_paths))
        root = self.repo / ".factory" / "runs" / run_id / "evaluations"
        self.assertEqual({str(path) for path in root.glob("*/*.log")}, set(log_paths))
        # Earlier evaluation logs must remain byte-for-byte intact after repair.
        self.assertEqual(set(worker.original_logs), set(log_paths))
        for path, original in worker.original_logs.items():
            self.assertEqual(Path(path).read_bytes(), original)

    def test_scripted_documentation_correction_loops_with_fresh_evidence_and_rejects_stale_approval(self):
        worker = ScriptedDocumentationWorker()
        run_id, state = self.start(worker)
        self.assertEqual(state["status"], "awaiting_review")
        self.assertTrue(state["pending"])
        self.assertEqual([item["kind"] for item in state["interrupts"]], ["review"])
        self.assert_stages(state, 2, "awaiting_review")
        self.assert_real_evidence(run_id, state, worker, 2)
        self.assertEqual([call["attempt"] for call in worker.develop_calls], [1, 2])
        self.assertEqual(worker.develop_calls[0]["feedback"], [])
        self.assertIn(CORRECTION, "\n".join(worker.develop_calls[1]["feedback"]))
        self.assertIn(DOC_PATH, "\n".join(worker.develop_calls[1]["feedback"]))
        self.assertEqual(len(worker.review_calls), 2)
        reviews = self.receipts(state, "agent_review")
        original_review = reviews[0]["data"]["review"]
        self.assertFalse(original_review["passed"])
        self.assertEqual(original_review["findings"], [
            {"severity": "blocking", "path": DOC_PATH, "message": CORRECTION}
        ])
        self.assertTrue(state["review"]["passed"])
        self.assertEqual(state["review"]["findings"], [])
        old_tree = original_review["candidate_tree"]
        new_tree = state["candidate_tree"]
        self.assertNotEqual(old_tree, new_tree)
        self.assertEqual(state["evaluation"]["candidate_tree"], new_tree)
        self.assertEqual(state["review"]["candidate_tree"], new_tree)
        worktree = Path(state["worktree_path"])
        self.assertEqual(git(worktree, "diff", "--name-only", old_tree, new_tree), DOC_PATH)
        self.assertIn(WRONG_DOC, git(worktree, "show", f"{old_tree}:{DOC_PATH}"))
        self.assertIn(CORRECT_DOC, git(worktree, "show", f"{new_tree}:{DOC_PATH}"))
        with self.assertRaisesRegex(ValueError, "older candidate"):
            execute_run(self.repo, run_id, {"action": "approve", "candidate_tree": old_tree})
        unchanged = get_run(self.repo, run_id)
        self.assertEqual(unchanged["activity"], state["activity"])
        self.assertFalse(unchanged["approval"])
        self.assertFalse(unchanged["final_commit"])
        approved = execute_run(self.repo, run_id, {"action": "approve", "candidate_tree": new_tree})
        self.assertEqual(approved["status"], "completed", approved.get("error"))
        self.assertEqual(git(worktree, "show", "-s", "--format=%T", approved["final_commit"]), new_tree)
        self.assertEqual(self.receipts(approved, "agent_review"), reviews)
        self.assert_real_evidence(run_id, approved, worker, 2)

    def test_scripted_warning_and_info_reach_human_review_without_extra_development(self):
        for severity in ("warning", "info"):
            with self.subTest(severity=severity):
                worker = ScriptedDocumentationWorker(severity=severity)
                run_id, state = self.start(worker)
                self.assertEqual(state["status"], "awaiting_review")
                self.assertEqual(state["interrupts"][0]["kind"], "review")
                self.assert_stages(state, 1, "awaiting_review")
                self.assert_real_evidence(run_id, state, worker, 1)
                self.assertEqual(len(worker.develop_calls), 1)
                self.assertEqual(len(worker.review_calls), 1)
                self.assertTrue(state["review"]["passed"])
                self.assertEqual([item["severity"] for item in state["review"]["findings"]], [severity])
                self.assertEqual(state["feedback"], [])

    def test_scripted_blocking_finding_overrides_reported_passed_true(self):
        worker = ScriptedDocumentationWorker(reported_passed=True)
        run_id, state = self.start(worker)
        self.assertTrue(worker.review_calls[0]["reported_passed"])
        first_review = self.receipts(state, "agent_review")[0]["data"]["review"]
        self.assertEqual(first_review["findings"][0]["severity"], "blocking")
        self.assertFalse(first_review["passed"])
        self.assertIn(CORRECTION, "\n".join(worker.develop_calls[1]["feedback"]))
        self.assertEqual(state["status"], "awaiting_review")
        self.assert_stages(state, 2, "awaiting_review")
        self.assert_real_evidence(run_id, state, worker, 2)

    def test_scripted_unresolved_blocker_exhausts_existing_budget_without_approval(self):
        worker = ScriptedDocumentationWorker(reported_passed=True, repair=False)
        run_id, state = self.start(worker)
        budget = state["config"]["max_attempts"]
        self.assertEqual(state["status"], "blocked")
        self.assertTrue(state["pending"])
        self.assertEqual(state["interrupts"][0]["kind"], "blocked")
        self.assertIn("budget exhausted", state["interrupts"][0]["reason"])
        self.assertNotIn("approve", state["interrupts"][0]["actions"])
        self.assert_stages(state, budget, "blocked")
        self.assert_real_evidence(run_id, state, worker, budget)
        self.assertEqual(len(worker.develop_calls), budget)
        self.assertEqual(len(worker.review_calls), budget)
        for receipt in self.receipts(state, "agent_review"):
            self.assertFalse(receipt["data"]["review"]["passed"])
            self.assertEqual(receipt["data"]["review"]["findings"][0]["message"], CORRECTION)
        for call in worker.develop_calls[1:]:
            self.assertIn(CORRECTION, "\n".join(call["feedback"]))
        paused = execute_run(self.repo, run_id)
        self.assertEqual(paused["activity"], state["activity"])
        self.assertEqual(paused["attempt"], budget)
        with self.assertRaisesRegex(ValueError, "not valid while waiting for blocked"):
            execute_run(self.repo, run_id, {"action": "approve", "candidate_tree": state["candidate_tree"]})
        restored = get_run(self.repo, run_id)
        self.assertEqual(restored["activity"], state["activity"])
        self.assertFalse(restored["approval"])
        self.assertFalse(restored["final_commit"])


if __name__ == "__main__":
    unittest.main()
