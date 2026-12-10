"""Real checkpointed graph routing with no Git, model or evaluator execution."""
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from langgraph.checkpoint.memory import MemorySaver
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command

from local_factory import WORKFLOW_VERSION, graph as workflow


RUN = "a" * 12
REPAIR = "2" * 32
PREVIOUS = "b" * 40
TARGET = "c" * 40
PREVIOUS_TREE = "d" * 40
TARGET_TREE = "e" * 40
FINAL = "f" * 40


class RepairNoopMemoryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.worktree = self.root / "candidate"
        document = self.worktree / "docs/features/implementation.md"
        document.parent.mkdir(parents=True)
        document.write_text("Mock candidate documentation", encoding="utf-8")
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)

        # Fail closed if a future graph path escapes the workspace mocks.
        for name in ("local_factory.workspace._git", "local_factory.github_workspace._local_git",
                     "local_factory.repair_workspace._result", "subprocess.Popen"):
            self.stack.enter_context(patch(name, side_effect=AssertionError("Unexpected external operation")))
        self.stack.enter_context(patch("local_factory.workspace.assert_policy_unchanged"))
        self.tree = self.stack.enter_context(patch("local_factory.workspace.candidate_tree", return_value=PREVIOUS_TREE))
        self.diff = self.stack.enter_context(patch("local_factory.workspace.diff_text", return_value="Original feature diff"))
        self.parents = self.stack.enter_context(patch("local_factory.repair_workspace.repair_parents", return_value=[PREVIOUS]))
        self.apply = self.stack.enter_context(patch("local_factory.repair_workspace.apply_reconciliation"))
        self.resolved = self.stack.enter_context(patch("local_factory.repair_workspace.assert_resolved"))
        self.finalize = self.stack.enter_context(patch("local_factory.workspace.finalize"))
        self.finalize_repair = self.stack.enter_context(patch("local_factory.repair_workspace.finalize_repair", return_value=FINAL))
        self.checks = self.stack.enter_context(patch("local_factory.evaluator.run_checks", side_effect=lambda *args: {
            "passed": True, "summary": "Fresh mocked checks", "checks": []}))
        self.worker = Mock()
        self.worker.analyze.side_effect = lambda *args: {
            "acceptance_criteria": ["Retain feature"], "plan": ["Implement"], "questions": []}
        self.worker.develop.side_effect = lambda *args: {"summary": "Fresh mocked development"}
        self.worker.review.side_effect = lambda *args: {
            "passed": True, "summary": "Fresh mocked review", "findings": []}
        self.stack.enter_context(patch("local_factory.agents.make_worker", return_value=self.worker))
        self.stack.enter_context(patch.object(workflow, "snapshot", side_effect=lambda state: {
            "revision": "fresh-context", "needs_context": []}))
        self.stack.enter_context(patch.object(workflow, "validate_acceptance", return_value={}))
        self.seed = {
            "run_id": RUN, "repo_path": str(self.root), "worktree_path": str(self.worktree),
            "task": "Retain feature", "worker": "copilot", "workflow_version": WORKFLOW_VERSION,
            "config": {"policy_storage": "controller", "max_attempts": 1}, "base_commit": TARGET,
            "plan": {"acceptance_criteria": ["Retain feature"], "plan": ["Implement"], "questions": []},
            "attempt": 8, "round_attempt": 0, "feedback": [], "answers": [],
            "development": {}, "evaluation": {}, "review": {}, "approval": {}, "final_commit": "",
            "repair": {"id": REPAIR, "previous_commit": PREVIOUS, "target_sha": TARGET,
                       "reconciliation": {"tree": PREVIOUS_TREE, "previous_tree": PREVIOUS_TREE, "conflicts": []}},
        }
        self.config = {"configurable": {"thread_id": f"{RUN}:repair:{REPAIR}"}}

    @contextmanager
    def graph(self):
        yield workflow.build_graph(MemorySaver())

    def run_graph(self, graph, argument):
        return list(graph.stream(argument, config=self.config, stream_mode="updates", durability="sync"))

    def pending(self, graph, kind):
        state = graph.get_state(self.config)
        payload = state.tasks[0].interrupts[0].value
        self.assertEqual(kind, payload["kind"])
        self.assertFalse(state.values["approval"])
        self.assertFalse(state.values["final_commit"])
        self.finalize.assert_not_called()
        self.finalize_repair.assert_not_called()
        return state, payload

    def ancestry_only(self):
        self.tree.return_value = TARGET_TREE
        self.diff.return_value = ""
        self.parents.return_value = [PREVIOUS, TARGET]
        self.seed["repair"]["reconciliation"]["tree"] = TARGET_TREE

    def test_original_diff_does_not_make_unchanged_single_parent_repair_approvable(self):
        with self.graph() as graph:
            updates = self.run_graph(graph, deepcopy(self.seed))
            state, payload = self.pending(graph, "blocked")
            self.assertEqual(("blocked",), state.next)
            self.assertEqual("blocked", state.values["status"])
            self.assertIn("no new repair changes", payload["reason"])
            self.assertIn("target is already incorporated", payload["reason"])
            self.assertEqual(REPAIR, payload["repair_id"])
            self.assertEqual(TARGET, payload["target_sha"])
            self.assertIn("changes", payload["actions"])
            self.assertIn("reject", payload["actions"])
            self.assertNotIn("approve", payload["actions"])
            self.assertFalse(state.values["review"])
            self.assertEqual("", state.values["review_diff"])
            self.assertNotIn("finalize", {name for update in updates for name in update})
            self.run_graph(graph, Command(resume={"action": "reject", "repair_id": REPAIR}))
            self.assertEqual("rejected", graph.get_state(self.config).values["status"])
        self.parents.assert_called_once_with(PREVIOUS, TARGET, self.worktree)
        self.checks.assert_called_once()
        self.worker.review.assert_not_called()
        self.finalize_repair.assert_not_called()

    def test_unchanged_single_parent_empty_diff_is_also_explicitly_blocked(self):
        self.diff.return_value = " \n"
        with self.graph() as graph:
            self.run_graph(graph, deepcopy(self.seed))
            _, payload = self.pending(graph, "blocked")
        self.assertIn("no new repair changes", payload["reason"])
        self.worker.review.assert_not_called()

    def test_blocked_repair_accepts_generation_bound_direction_and_fresh_work(self):
        with self.graph() as graph:
            self.run_graph(graph, deepcopy(self.seed))
            self.pending(graph, "blocked")
            self.tree.return_value = TARGET_TREE
            self.diff.return_value = "New repair diff"
            self.run_graph(graph, Command(resume={
                "action": "changes", "text": "Add the missing regression fix", "repair_id": REPAIR}))
            state, payload = self.pending(graph, "review")
        self.assertEqual(REPAIR, payload["repair_id"])
        self.assertEqual(10, state.values["attempt"])
        self.assertEqual(1, state.values["round_attempt"])
        self.assertEqual("Add the missing regression fix", state.values["context_directions"][-1]["content"])
        self.assertEqual("New repair diff", state.values["review_diff"])
        self.assertEqual(2, self.checks.call_count)
        self.assertEqual(2, self.worker.develop.call_count)
        self.parents.assert_called_once_with(PREVIOUS, TARGET, self.worktree)
        self.apply.assert_called_once()

    def test_blocked_repair_rejects_stale_direction(self):
        with self.graph() as graph:
            self.run_graph(graph, deepcopy(self.seed))
            with self.assertRaisesRegex(ValueError, "older repair"):
                self.run_graph(graph, Command(resume={
                    "action": "changes", "text": "Try again", "repair_id": "3" * 32}))
            self.assertEqual(9, graph.get_state(self.config).values["attempt"])
        self.worker.develop.assert_called_once()
        self.finalize_repair.assert_not_called()

    def test_target_equal_two_parent_tree_requires_review_and_exact_approval(self):
        self.ancestry_only()
        with self.graph() as graph:
            self.run_graph(graph, deepcopy(self.seed))
            state, payload = self.pending(graph, "review")
            evidence = state.values["review_diff"]
            self.assertIn("Ancestry-only reconciliation (not a code diff)", evidence)
            self.assertIn("no file changes compared with the target", evidence)
            for line in (f"First parent (previous commit): {PREVIOUS}",
                         f"Second parent (target commit): {TARGET}",
                         f"Previous commit tree: {PREVIOUS_TREE}",
                         f"Candidate tree (identical to target tree): {TARGET_TREE}"):
                self.assertIn(line, evidence)
            self.assertEqual(evidence, self.worker.review.call_args.args[-1])
            self.assertEqual(REPAIR, payload["repair_id"])
            self.assertEqual(TARGET_TREE, payload["candidate_tree"])
            self.checks.assert_called_once()
            self.worker.review.assert_called_once()
            self.run_graph(graph, Command(resume={
                "action": "approve", "candidate_tree": TARGET_TREE, "repair_id": REPAIR}))
            completed = graph.get_state(self.config).values
        self.assertEqual("completed", completed["status"])
        self.assertEqual(FINAL, completed["final_commit"])
        for key in ("development", "evaluation", "review", "approval"):
            self.assertEqual(REPAIR, completed[key]["repair_id"])
            self.assertEqual(TARGET, completed[key]["target_sha"])
        self.parents.assert_called_once_with(PREVIOUS, TARGET, self.worktree)
        self.finalize_repair.assert_called_once_with(
            self.worktree, TARGET_TREE, RUN, REPAIR, "Retain feature", PREVIOUS, TARGET)
        self.finalize.assert_not_called()

    def test_two_parent_reconciliation_can_retain_previous_tree(self):
        self.parents.return_value = [PREVIOUS, TARGET]
        with self.graph() as graph:
            self.run_graph(graph, deepcopy(self.seed))
            state, _ = self.pending(graph, "review")
        self.assertEqual("Original feature diff", state.values["review_diff"])
        self.assertEqual("Original feature diff", self.worker.review.call_args.args[-1])
        self.parents.assert_called_once_with(PREVIOUS, TARGET, self.worktree)

    def test_identical_previous_and_target_trees_still_allow_two_parent_reconciliation(self):
        self.ancestry_only()
        self.seed["repair"]["reconciliation"]["previous_tree"] = TARGET_TREE
        with self.graph() as graph:
            self.run_graph(graph, deepcopy(self.seed))
            state, _ = self.pending(graph, "review")
        self.assertIn("Ancestry-only reconciliation", state.values["review_diff"])
        self.parents.assert_called_once_with(PREVIOUS, TARGET, self.worktree)

    def test_ancestry_only_rejects_approval_for_another_tree(self):
        self.ancestry_only()
        with self.graph() as graph:
            self.run_graph(graph, deepcopy(self.seed))
            self.pending(graph, "review")
            with self.assertRaisesRegex(ValueError, "exact reviewed candidate"):
                self.run_graph(graph, Command(resume={
                    "action": "approve", "candidate_tree": PREVIOUS_TREE, "repair_id": REPAIR}))
            self.assertFalse(graph.get_state(self.config).values["approval"])
        self.finalize_repair.assert_not_called()

    def test_ancestry_only_does_not_bypass_failed_evaluation(self):
        self.ancestry_only()
        self.checks.side_effect = lambda *args: {"passed": False, "summary": "Regression failed", "checks": []}
        with self.graph() as graph:
            self.run_graph(graph, deepcopy(self.seed))
            state, _ = self.pending(graph, "blocked")
        self.assertFalse(state.values["evaluation"]["passed"])
        self.worker.review.assert_not_called()
        self.parents.assert_not_called()

    def test_ancestry_only_does_not_bypass_blocking_review(self):
        self.ancestry_only()
        self.worker.review.side_effect = lambda *args: {
            "passed": True, "findings": [{"severity": "blocking", "summary": "Regression risk"}]}
        with self.graph() as graph:
            self.run_graph(graph, deepcopy(self.seed))
            state, _ = self.pending(graph, "blocked")
        self.assertFalse(state.values["review"]["passed"])
        self.checks.assert_called_once()
        self.worker.review.assert_called_once()

    def test_ordinary_empty_diff_still_blocks_without_ancestry_lookup(self):
        self.seed.pop("repair")
        self.diff.return_value = " \n"
        with self.graph() as graph:
            self.run_graph(graph, deepcopy(self.seed))
            state, payload = self.pending(graph, "blocked")
        self.assertIn("no candidate changes", payload["reason"])
        self.assertNotIn("repair_id", payload)
        self.assertEqual("", state.values["review_diff"])
        self.parents.assert_not_called()
        self.apply.assert_not_called()
        self.worker.review.assert_not_called()


class RepairNoopSqliteTests(RepairNoopMemoryTests):
    @contextmanager
    def graph(self):
        with SqliteSaver.from_conn_string(str(self.root / "checkpoints.sqlite")) as saver:
            yield workflow.build_graph(saver)


if __name__ == "__main__":
    unittest.main()
