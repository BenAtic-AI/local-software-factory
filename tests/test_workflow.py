"""Behavioral tests of the real graph, SQLite persistence, checks and Git receipts."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from local_factory.agents import DemoWorker
from local_factory.run_view import build_run_view
from local_factory.service import execute_run, get_run, setup_project, start_run
from local_factory.workspace import finalize


PROJECT = Path(__file__).resolve().parents[1]


def git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()


class QuestionWorker(DemoWorker):
    def analyze(self, worktree, task, answers):
        if not answers:
            return {"summary": "Clarify input behavior", "acceptance_criteria": [], "plan": [],
                    "questions": ["Should missing values raise an error?"]}
        return super().analyze(worktree, task, answers)


class PersistedWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.repo = Path(self.temp.name) / "project"
        setup_project(self.repo, "# Email normalization\nStrip and lowercase text; reject missing/non-text values.", demo=True)
        self.task = "Implement normalize_email according to the existing acceptance tests."

    def start(self):
        run_id = start_run(self.repo, self.task, worker="demo")
        state = execute_run(self.repo, run_id)
        self.assertFalse(state.get("error"), state.get("error"))
        return run_id, state

    def fresh_process(self, source: str) -> dict:
        env = os.environ.copy()
        env["PYTHONPATH"] = str(PROJECT / "src")
        process = subprocess.run([sys.executable, "-c", source], cwd=PROJECT, env=env,
                                 text=True, capture_output=True, timeout=30)
        self.assertEqual(process.returncode, 0, process.stderr)
        return json.loads(process.stdout)

    def test_real_failure_repair_persistence_and_exact_approved_commit(self):
        original_head = git(self.repo, "rev-parse", "HEAD")
        run_id, state = self.start()
        self.assertEqual(state["status"], "awaiting_review")
        self.assertEqual(state["attempt"], 2)
        self.assertTrue(state["pending"])
        self.assertTrue(state["evaluation"]["passed"])
        self.assertEqual(state["evaluation"]["checks"][1]["tests_executed"], 7)
        self.assertEqual(state["candidate_tree"], state["evaluation"]["candidate_tree"])
        self.assertEqual(state["candidate_tree"], state["review"]["candidate_tree"])
        self.assertEqual(3, len(state["plan"]["criteria"]))
        self.assertEqual(3, len(state["review"]["acceptance"]))
        self.assertTrue(all(item["assessment"] == "partial" for item in state["review"]["acceptance"]))
        self.assertTrue(all(item["resolved_references"][0]["status"] == "inspected"
                            for item in state["review"]["acceptance"]))
        evaluation_root = self.repo / ".factory" / "runs" / run_id / "evaluations"
        test_logs = [path.read_text() for path in evaluation_root.glob("*/tests.log")]
        self.assertEqual(len(test_logs), 2)
        self.assertTrue(any("FAILED" in log for log in test_logs))
        self.assertTrue(any("\nOK\n" in log for log in test_logs))
        self.assertIn("FAIL", "\n".join(state["feedback"]))
        self.assertEqual(git(Path(state["worktree_path"]), "rev-parse", "HEAD"), original_head)
        # A new interpreter reconstructs the paused job using only disk state.
        restored = self.fresh_process(
            "import json\nfrom pathlib import Path\nfrom local_factory.service import get_run\n"
            f"s=get_run(Path({str(self.repo)!r}), {run_id!r})\n"
            "print(json.dumps({k:s[k] for k in ('status','pending','attempt','candidate_tree')}))\n"
        )
        self.assertEqual(restored["status"], "awaiting_review")
        self.assertEqual(restored["candidate_tree"], state["candidate_tree"])
        approved = self.fresh_process(
            "import json\nfrom pathlib import Path\nfrom local_factory.service import execute_run\n"
            f"s=execute_run(Path({str(self.repo)!r}), {run_id!r}, "
            f"{{'action':'approve','candidate_tree':{state['candidate_tree']!r}}})\n"
            "print(json.dumps({k:s[k] for k in ('status','final_commit','candidate_tree','error')}))\n"
        )
        self.assertEqual(approved["status"], "completed", approved.get("error"))
        self.assertEqual(git(Path(state["worktree_path"]), "show", "-s", "--format=%T", approved["final_commit"]),
                         state["candidate_tree"])
        again = execute_run(self.repo, run_id)
        self.assertEqual(again["final_commit"], approved["final_commit"])
        self.assertEqual(git(Path(state["worktree_path"]), "rev-list", "--count", "HEAD"), "2")
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), original_head)

    def test_changed_candidate_rejects_old_approval_and_requires_fresh_evidence(self):
        run_id, state = self.start()
        old_tree = state["candidate_tree"]
        docs = Path(state["worktree_path"]) / "docs/features/implementation.md"
        docs.write_text(docs.read_text() + "\nAdditional reviewed deployment note.\n")
        with self.assertRaisesRegex(ValueError, "Files changed after"):
            execute_run(self.repo, run_id, {"action": "approve", "candidate_tree": old_tree})
        self.assertTrue(get_run(self.repo, run_id)["pending"])
        checked = execute_run(self.repo, run_id, {"action": "recheck"})
        self.assertEqual(checked["status"], "awaiting_review", checked.get("error"))
        self.assertNotEqual(checked["candidate_tree"], old_tree)
        self.assertEqual(checked["candidate_tree"], checked["evaluation"]["candidate_tree"])
        self.assertEqual(checked["candidate_tree"], checked["review"]["candidate_tree"])
        with self.assertRaisesRegex(ValueError, "older candidate"):
            execute_run(self.repo, run_id, {"action": "approve", "candidate_tree": old_tree})
        final = execute_run(self.repo, run_id, {"action": "approve", "candidate_tree": checked["candidate_tree"]})
        self.assertEqual(final["status"], "completed", final.get("error"))

    def test_repeated_demo_after_integration_requests_direction_without_error(self):
        run_id, state = self.start()
        completed = execute_run(self.repo, run_id, {
            "action": "approve", "candidate_tree": state["candidate_tree"],
        })
        git(self.repo, "merge", "--ff-only", completed["final_commit"])
        second_id, repeated = self.start()
        self.assertEqual(repeated["status"], "blocked")
        self.assertTrue(repeated["pending"])
        self.assertIn("no candidate changes", repeated["blocked_reason"])
        self.assertIn("Run the demo", repeated["blocked_reason"])
        self.assertEqual(repeated["review"], {})
        self.assertFalse(repeated.get("approval"))
        self.assertEqual(repeated["attempt"], 2)
        stopped = execute_run(self.repo, second_id, {"action": "reject"})
        self.assertEqual(stopped["status"], "rejected")

    def test_review_drift_rechecks_once_but_repeated_drift_needs_human_direction(self):
        class MutatingReviewer(DemoWorker):
            def __init__(self, mutations):
                super().__init__({"demo": True})
                self.mutations = mutations
                self.calls = 0

            def review(self, worktree, task, plan, evaluation, diff):
                result = super().review(worktree, task, plan, evaluation, diff)
                self.calls += 1
                if self.mutations is None or self.calls <= self.mutations:
                    docs = worktree / "docs/features/implementation.md"
                    docs.write_text(docs.read_text() + f"\nConcurrent edit {self.calls}.\n")
                return result

        once = MutatingReviewer(mutations=1)
        with patch("local_factory.agents.make_worker", return_value=once):
            run_id, recovered = self.start()
        self.assertEqual(recovered["status"], "awaiting_review", recovered.get("error"))
        self.assertEqual(recovered["attempt"], 2)
        self.assertEqual(recovered["candidate_rechecks"], 1)
        self.assertEqual(once.calls, 2)
        self.assertEqual(recovered["candidate_tree"], recovered["evaluation"]["candidate_tree"])
        self.assertEqual(recovered["candidate_tree"], recovered["review"]["candidate_tree"])
        self.assertFalse(recovered["approval"])
        self.assertIn("Previous checks, review and approval were invalidated", "\n".join(recovered["feedback"]))
        self.assertEqual(len(list((self.repo / ".factory/runs" / run_id / "evaluations").glob("*/tests.log"))), 3)

        repeated = MutatingReviewer(mutations=None)
        with patch("local_factory.agents.make_worker", return_value=repeated):
            blocked_id, blocked = self.start()
        self.assertEqual(blocked["status"], "blocked", blocked.get("error"))
        self.assertEqual(blocked["candidate_rechecks"], 3)
        self.assertEqual(repeated.calls, 3)
        self.assertEqual(blocked["interrupts"][0]["kind"], "blocked")
        self.assertIn("recheck budget exhausted", blocked["interrupts"][0]["reason"])
        self.assertFalse(blocked["approval"])
        self.assertFalse(blocked["evaluation"])
        self.assertFalse(blocked["review"])
        self.assertFalse(blocked["final_commit"])
        self.assertEqual(execute_run(self.repo, blocked_id)["candidate_rechecks"], 3)
        resumed = execute_run(self.repo, blocked_id, {"action": "changes", "text": "Concurrent editing is stopped; evaluate a new candidate."})
        self.assertEqual(resumed["status"], "awaiting_review", resumed.get("error"))
        self.assertEqual(resumed["candidate_rechecks"], 0)

    def test_drift_during_finalization_invalidates_consumed_approval(self):
        run_id, state = self.start()
        old_tree = state["candidate_tree"]

        def edit_before_commit(worktree, approved_tree, run_id, task):
            docs = worktree / "docs/features/implementation.md"
            docs.write_text(docs.read_text() + "\nA change after the approval precheck.\n")
            return finalize(worktree, approved_tree, run_id, task)

        with patch("local_factory.workspace.finalize", side_effect=edit_before_commit):
            recovered = execute_run(self.repo, run_id, {"action": "approve", "candidate_tree": old_tree})
        self.assertEqual(recovered["status"], "awaiting_review", recovered.get("error"))
        self.assertFalse(recovered["error"])
        self.assertTrue(recovered["pending"])
        self.assertFalse(recovered["approval"])
        self.assertFalse(recovered["final_commit"])
        self.assertEqual(recovered["candidate_rechecks"], 1)
        self.assertNotEqual(recovered["candidate_tree"], old_tree)
        self.assertEqual(recovered["candidate_tree"], recovered["evaluation"]["candidate_tree"])
        self.assertEqual(recovered["candidate_tree"], recovered["review"]["candidate_tree"])
        self.assertEqual(git(Path(state["worktree_path"]), "rev-parse", "HEAD"), state["base_commit"])
        with self.assertRaisesRegex(ValueError, "older candidate"):
            execute_run(self.repo, run_id, {"action": "approve", "candidate_tree": old_tree})
        completed = execute_run(self.repo, run_id, {"action": "approve", "candidate_tree": recovered["candidate_tree"]})
        self.assertEqual(completed["status"], "completed", completed.get("error"))
        self.assertEqual(git(Path(state["worktree_path"]), "show", "-s", "--format=%T", completed["final_commit"]),
                         recovered["candidate_tree"])

    def test_human_change_replan_and_rejection_do_not_bypass_checks(self):
        run_id, state = self.start()
        stage_plans = []
        class ObserveCriteria(DemoWorker):
            def develop(self, worktree, task, plan, feedback, attempt):
                stage_plans.append(("develop", plan, self.run_context["revision"]))
                return super().develop(worktree, task, plan, feedback, attempt)

            def review(self, worktree, task, plan, evaluation, diff):
                stage_plans.append(("review", plan, self.run_context["revision"]))
                return super().review(worktree, task, plan, evaluation, diff)

        with patch("local_factory.agents.make_worker", return_value=ObserveCriteria({"demo": True})):
            revised = execute_run(self.repo, run_id, {"action": "changes", "text": "Review the documentation once more."})
        self.assertEqual(revised["status"], "awaiting_review", revised.get("error"))
        self.assertEqual(revised["attempt"], 3)
        self.assertEqual(revised["round_attempt"], 1)
        self.assertTrue(revised["evaluation"]["passed"])
        self.assertNotEqual(revised["candidate_tree"], state["candidate_tree"])
        old_ids = {c["id"] for c in state["plan"]["criteria"]}
        new_ids = {c["id"] for c in revised["plan"]["criteria"]}
        self.assertTrue(old_ids.isdisjoint(new_ids))
        self.assertEqual(state["plan"]["acceptance_criteria"], revised["plan"]["acceptance_criteria"])
        self.assertEqual(state["plan"]["context_revision"], revised["plan"]["context_revision"])
        self.assertNotEqual(state["run_context"]["revision"], revised["run_context"]["revision"])
        self.assertEqual(["develop", "review"], [stage for stage, _, _ in stage_plans])
        for stage, plan, revision in stage_plans:
            self.assertEqual(revision, plan["criteria_revision"], stage)
            self.assertEqual(new_ids, {c["id"] for c in plan["criteria"]}, stage)
        historical = [event["data"]["review"] for event in revised["activity"]
                      if event.get("kind") == "stage_completed" and event.get("node") == "agent_review"]
        self.assertIn(state["review"], historical)
        self.assertEqual(old_ids, {a["criterion_id"] for a in historical[0]["acceptance"]})
        brief = build_run_view(revised, project_slug="demo", active=False, allowed_actions=["approve"])["review"]
        self.assertTrue(brief["approvalAllowed"])
        self.assertEqual(new_ids, {a["id"] for a in brief["acceptance"]})
        self.assertTrue(all(a["status"] == "partial" and a["references"] for a in brief["acceptance"]))
        self.assertTrue(all(a["requirementsRevision"] == revised["run_context"]["revision"] for a in brief["acceptance"]))
        replanned = execute_run(self.repo, run_id, {"action": "replan", "text": "Confirm missing values remain errors."})
        self.assertEqual(replanned["status"], "awaiting_review", replanned.get("error"))
        self.assertEqual(replanned["attempt"], 4)
        self.assertIn("Confirm missing values remain errors.", replanned["answers"])
        rejected = execute_run(self.repo, run_id, {"action": "reject"})
        self.assertEqual(rejected["status"], "rejected")
        self.assertFalse(rejected["pending"])
        self.assertFalse(rejected["final_commit"])
        self.assertEqual(git(Path(rejected["worktree_path"]), "rev-parse", "HEAD"), rejected["base_commit"])

    def test_clarification_pauses_before_writing_and_resumes_with_answer(self):
        worker = QuestionWorker({"demo": True})
        with patch("local_factory.agents.make_worker", return_value=worker):
            run_id = start_run(self.repo, self.task, worker="demo")
            waiting = execute_run(self.repo, run_id)
            self.assertEqual(waiting["status"], "needs_context", waiting.get("error"))
            self.assertEqual(waiting["attempt"], 0)
            with self.assertRaises(ValueError):
                execute_run(self.repo, run_id, {"action": "approve", "candidate_tree": ""})
            resumed = execute_run(self.repo, run_id, {"action": "answer", "text": "Yes, raise ValueError."})
            self.assertEqual(resumed["status"], "awaiting_review", resumed.get("error"))
            self.assertEqual(resumed["answers"], ["Yes, raise ValueError."])
            self.assertTrue(resumed["evaluation"]["passed"])

    def test_exhausted_revision_budget_requires_explicit_human_direction(self):
        config_path = self.repo / ".factory/project.json"
        config = json.loads(config_path.read_text())
        config["max_attempts"] = 1
        config_path.write_text(json.dumps(config, indent=2) + "\n")
        git(self.repo, "add", ".factory/project.json")
        git(self.repo, "-c", "user.name=Factory Test", "-c", "user.email=test@localhost",
            "-c", "commit.gpgsign=false", "commit", "-m", "Set one automatic attempt for this test")
        run_id, blocked = self.start()
        self.assertEqual(blocked["status"], "blocked")
        self.assertEqual(blocked["attempt"], 1)
        self.assertEqual(blocked["interrupts"][0]["kind"], "blocked")
        resumed_without_decision = execute_run(self.repo, run_id)
        self.assertEqual(resumed_without_decision["attempt"], 1)
        with self.assertRaises(ValueError):
            execute_run(self.repo, run_id, {"action": "approve", "candidate_tree": blocked["candidate_tree"]})
        repaired = execute_run(self.repo, run_id, {"action": "changes", "text": "Apply lowercase normalization and try again."})
        self.assertEqual(repaired["status"], "awaiting_review", repaired.get("error"))
        self.assertEqual(repaired["attempt"], 2)
        self.assertEqual(repaired["round_attempt"], 1)

    def test_stale_running_flag_is_recoverable_after_a_worker_exit(self):
        run_id = start_run(self.repo, self.task, worker="demo")
        metadata_path = self.repo / ".factory/runs" / run_id / "run.json"
        metadata = json.loads(metadata_path.read_text())
        metadata.update(active=True, active_stage="developing")
        metadata_path.write_text(json.dumps(metadata))
        state = get_run(self.repo, run_id)
        self.assertFalse(state["active"])
        self.assertTrue(state["retryable"])
        self.assertEqual(state["status"], "blocked")
        recovered = execute_run(self.repo, run_id)
        self.assertEqual(recovered["status"], "awaiting_review", recovered.get("error"))
        self.assertFalse(recovered["error"])


if __name__ == "__main__":
    unittest.main()
