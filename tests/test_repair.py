"""Repair contracts with mocked Git, HTTP, evaluation and workers.

Temporary JSON records exercise the durable selector. The final test class uses
real SQLite graph checkpoints; no repository, model or evaluator subprocess runs.
"""
from contextlib import ExitStack, contextmanager, nullcontext
from copy import deepcopy
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command

from local_factory import WORKFLOW_VERSION, graph as workflow, repair, run_context, service
from local_factory.contracts import ContextSource, RunContext
from local_factory.github_workspace import config_digest
from local_factory.workspace import WorkspaceError


RUN = "a" * 12
COMMIT = "b" * 40
TARGET = "c" * 40
TREE = "d" * 40
OLD_TREE = "e" * 40
TARGET_DIFF = "diff --git a/product.py b/product.py\n--- a/product.py\n+++ b/product.py\n@@ -1 +1 @@\n-old()\n+new()"


class RepairServiceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.repo = Path(temporary.name).resolve()
        self.directory = self.repo / ".factory" / "runs" / RUN
        self.config = {"demo": False, "policy_storage": "controller", "max_attempts": 3,
                       "workflow_version": WORKFLOW_VERSION, "model": {"provider": "copilot"}}
        self.binding = {"repository": "fixture/product", "repository_id": 7, "target_branch": "main",
                        "policy_digest": config_digest(self.config)}
        self.state = {
            "run_id": RUN, "repo_path": str(self.repo), "worktree_path": str(self.repo / "candidate"),
            "branch": f"factory/{RUN}", "base_commit": "1" * 40, "workflow_version": WORKFLOW_VERSION,
            "config": self.config, "github": {**self.binding, "verified_target": "1" * 40},
            "worker": "copilot", "task": "Retain the feature", "status": "completed", "error": "",
            "final_commit": COMMIT, "candidate_tree": OLD_TREE, "attempt": 8, "round_attempt": 3,
            "candidate_rechecks": 2, "decision": "completed", "review_diff": "old full diff",
            "development": {"summary": "old development"}, "evaluation": {"passed": True, "checks": []},
            "review": {"passed": True}, "approval": {"action": "approve", "candidate_tree": OLD_TREE},
            "plan": {"acceptance_criteria": ["Original criterion"], "plan": ["Original plan"], "questions": []},
            "answers": ["Original answer"], "context_answers": [{"content": "Original answer"}],
            "run_context": {"revision": "original", "sources": [{"content": "Original docs"}]},
            "context_directions": [], "feedback": ["Historical feedback"],
        }
        self.meta = {"run_id": RUN, "initial_state": deepcopy(self.state), "created_at": "original",
                     "active": False, "error": "", "retryable": False, "active_stage": "finalizing"}
        service._write_json(self.directory / "run.json", self.meta)
        self.original_initial = deepcopy(self.meta["initial_state"])
        self.proposal = {**self.binding, "branch": self.state["branch"], "commit": COMMIT,
                         "target_sha": "1" * 40, "id": "2" * 32}
        self.pr = {"number": 17, "repository": self.binding["repository"], "repository_id": 7,
                   "head_branch": self.state["branch"], "base_branch": "main", "factory_run": RUN,
                   "head_sha": COMMIT, "state": "open", "merged": False}
        self.record = {"status": "pr_open", "phase": "observed", "proposal": deepcopy(self.proposal),
                       "pr": deepcopy(self.pr), "branch_receipt": {
                           key: self.proposal[key] for key in ("repository", "repository_id", "branch", "commit")}}
        self.client = Mock()
        self.client.get_pull_request.side_effect = lambda number: deepcopy(self.pr)
        self.client.target_sha.return_value = TARGET
        self.client.branch_sha.return_value = COMMIT
        self.states = {RUN: self.state}
        self.graph = Mock()
        self.graph.get_state.side_effect = lambda config: SimpleNamespace(
            values=deepcopy(self.states.get(config["configurable"]["thread_id"], {})), tasks=(), next=())
        self.graph.stream.return_value = iter(())
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(service, "_file_lock", side_effect=lambda p: nullcontext()))
        self.stack.enter_context(patch.object(service, "_graph", side_effect=lambda *a: nullcontext(self.graph)))
        self.stack.enter_context(patch.object(service, "_candidate_freshness", return_value=(True, "")))
        self.stack.enter_context(patch.object(service, "delivery_state", return_value={}))
        self.stack.enter_context(patch("local_factory.github_workspace.load_binding", return_value=self.binding))
        self.stack.enter_context(patch("local_factory.workspace.load_config", return_value=self.config))
        self.fetch = self.stack.enter_context(patch("local_factory.github_workspace.fetch_main", return_value=TARGET))
        self.git = self.stack.enter_context(patch("local_factory.github_workspace._local_git", side_effect=self.local_git))
        self.stack.enter_context(patch("local_factory.publication._client", return_value=self.client))
        self.stack.enter_context(patch("local_factory.publication.read", side_effect=lambda p: deepcopy(self.record)))
        self.save = self.stack.enter_context(patch("local_factory.publication._save", side_effect=self.save_observation))
        self.compute = self.stack.enter_context(patch("local_factory.repair_workspace.compute_reconciliation", return_value={
            "tree": TREE, "previous_tree": OLD_TREE, "conflicts": ["conflict in product.py"]}))
        self.apply = self.stack.enter_context(patch("local_factory.repair_workspace.apply_reconciliation"))
        self.publish = self.stack.enter_context(patch("local_factory.publication.publish"))

    def save_observation(self, directory, record):
        self.record = deepcopy(record)
        return record

    def local_git(self, worktree, *args):
        if args == ("symbolic-ref", "--short", "HEAD"):
            return f"factory/{RUN}"
        if args == ("rev-parse", "HEAD"):
            return self.state["final_commit"]
        if args[0] in {"status", "merge-base"}:
            return ""
        if args[0] == "diff":
            return TARGET_DIFF
        raise AssertionError(f"Unexpected mocked Git operation: {args}")

    def start(self, **kwargs):
        return service.start_repair(self.repo, RUN, kwargs.get("text", "Fix target compatibility"),
                                    kwargs.get("expected_commit", self.state["final_commit"]),
                                    kwargs.get("expected_pr_number", 17), kwargs.get("return_to", "develop"))

    def seed(self):
        meta = service._metadata(self.repo, RUN)
        return repair.initial_state(self.directory, meta)

    def test_new_identity_preserves_original_thread_evidence_and_requirements(self):
        result = self.start()
        self.assertEqual(RUN, result["run_id"])
        cycle = result["repair"]
        self.assertRegex(cycle["id"], r"^[a-f0-9]{32}$")
        self.assertEqual((1, COMMIT, TARGET, COMMIT, 17), tuple(cycle[k] for k in (
            "number", "previous_commit", "target_sha", "expected_head", "pr_number")))
        meta = service._metadata(self.repo, RUN)
        self.assertEqual(f"{RUN}:repair:{cycle['id']}", repair.thread_id(meta))
        self.assertEqual(self.original_initial, meta["initial_state"])
        seed = self.seed()
        for key in ("task", "plan", "answers", "context_answers", "run_context", "attempt", "branch", "run_id"):
            self.assertEqual(self.state[key], seed[key], key)
        for key in ("final_commit", "candidate_tree", "evaluation", "review", "approval", "development",
                    "review_diff", "decision", "error"):
            self.assertFalse(seed[key], key)
        self.assertEqual(0, seed["round_attempt"])
        self.assertEqual(TARGET, seed["base_commit"])
        self.assertEqual("human_direction", seed["context_directions"][-1]["kind"])
        self.assertEqual(cycle["reason"], seed["context_directions"][-1]["content"])
        for text in (TARGET, COMMIT, "regression tests", "conflict in product.py", TARGET_DIFF):
            self.assertIn(text, repair.context_text(cycle))
        self.assertEqual("1" * 40, cycle["reconciliation"]["target_from_sha"])
        self.assertEqual(TARGET_DIFF, cycle["reconciliation"]["target_diff"])
        self.git.assert_any_call(Path(self.state["worktree_path"]), "diff", "--no-ext-diff", "--no-textconv",
                                 "1" * 40, TARGET, "--")
        self.assertNotIn("reconciliation", seed["repair_history"][-1])
        self.assertNotIn(TARGET_DIFF, json.dumps(seed["repair_history"]))
        root = self.directory / "repairs" / cycle["id"]
        self.assertEqual(self.state, json.loads((root / "previous_state.json").read_text()))
        record = json.loads((root / "record.json").read_text())
        self.assertEqual(RUN, record["previous_thread_id"])
        self.assertEqual(3, record["budget"]["max_attempts"])
        self.graph.update_state.assert_not_called()
        self.graph.stream.assert_not_called()
        self.apply.assert_not_called()
        self.publish.assert_not_called()

    def test_durable_records_precede_selector_and_get_does_not_start_repair(self):
        writes = []
        original = service._write_json

        def write(path, value):
            if path.name == "run.json" and value.get("repair_id"):
                root = self.directory / "repairs" / value["repair_id"]
                for name in ("initial_state.json", "previous_state.json", "record.json"):
                    self.assertTrue((root / name).is_file())
            original(path, value)
            writes.append(path.name)

        with patch.object(service, "_write_json", side_effect=write), patch.object(service.os, "fsync", wraps=service.os.fsync) as sync:
            self.start()
        self.assertEqual(["previous_state.json", "record.json", "initial_state.json", "run.json"], writes)
        self.assertGreaterEqual(sync.call_count, 4)
        before = (self.directory / "run.json").read_bytes()
        state = service.get_run(self.repo, RUN)
        service.get_run(self.repo, RUN)
        self.assertEqual(before, (self.directory / "run.json").read_bytes())
        self.assertEqual("queued", state["status"])
        self.assertTrue(state["retryable"])
        self.assertFalse(state["active"])
        self.assertNotIn("initial_state", state["metadata"])
        self.assertNotIn("config", state["metadata"])
        self.assertNotIn("previous_state", state["metadata"])
        self.assertEqual(1, len(state["repair_history"]))
        self.assertNotIn("evaluation", state["repair_history"][0])
        self.graph.stream.assert_not_called()
        self.apply.assert_not_called()
        self.assertEqual(1, self.compute.call_count)

    def test_executor_clears_ready_resume_flag_before_graph_starts(self):
        self.start()
        self.assertTrue(service.get_run(self.repo, RUN)["retryable"])
        observed = []

        def stream(*args, **kwargs):
            observed.append(service._metadata(self.repo, RUN))
            return iter(())

        self.graph.stream.side_effect = stream
        service.execute_run(self.repo, RUN)
        self.graph.stream.assert_called_once()
        self.assertTrue(observed[0]["active"])
        self.assertFalse(observed[0]["retryable"])

    def test_diagnostic_events_carry_current_repair_generation(self):
        cycle = self.start()["repair"]
        diagnostic = {"attempt": 9, "invocation_id": "4" * 32, "status": "running"}
        with patch.object(service, "public_diagnostic", return_value=diagnostic):
            service._append_diagnostic(self.directory, diagnostic)
        events = [json.loads(line) for line in (self.directory / "events.jsonl").read_text().splitlines()]
        self.assertEqual("development_diagnostic", events[-1]["kind"])
        for event in events:
            self.assertEqual(cycle["id"], event["repair_id"])
            self.assertEqual(f"{RUN}:repair:{cycle['id']}", event["execution_id"])

    def test_seed_failure_leaves_old_selector_and_full_predecessor(self):
        original = service._write_json

        def fail(path, value):
            if path.name == "initial_state.json":
                raise OSError("simulated storage failure")
            original(path, value)

        with patch.object(service, "_write_json", side_effect=fail), self.assertRaises(OSError):
            self.start()
        self.assertEqual(RUN, repair.thread_id(service._metadata(self.repo, RUN)))
        snapshots = list((self.directory / "repairs").glob("*/previous_state.json"))
        self.assertEqual(1, len(snapshots))
        self.assertEqual(self.state, json.loads(snapshots[0].read_text()))
        self.apply.assert_not_called()

    def test_missing_or_corrupt_selected_seed_never_reverts_to_original(self):
        self.start()
        meta = service._metadata(self.repo, RUN)
        self.states[repair.thread_id(meta)] = deepcopy(self.seed())
        with patch.object(Path, "read_text", side_effect=FileNotFoundError("seed missing")):
            with self.assertRaises(FileNotFoundError):
                repair.initial_state(self.directory, meta)
        path = self.directory / "repairs" / meta["repair_id"] / "initial_state.json"
        path.write_text("{}", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "execution selector"):
            service.get_run(self.repo, RUN)
        self.graph.stream.assert_not_called()

    def test_execute_uses_seed_then_resumes_selected_checkpoint_without_old_thread(self):
        self.start()
        meta = service._metadata(self.repo, RUN)
        selected = repair.thread_id(meta)
        seed = self.seed()
        self.graph.stream.side_effect = RuntimeError("simulated executor stop")
        result = service.execute_run(self.repo, RUN)
        self.assertTrue(result["retryable"])
        args, kwargs = self.graph.stream.call_args
        self.assertEqual(seed, args[0])
        self.assertEqual(selected, kwargs["config"]["configurable"]["thread_id"])
        self.assertEqual("sync", kwargs["durability"])
        self.states[selected] = {**seed, "repair_prepared": True, "status": "developing"}
        self.graph.stream.side_effect = None
        self.graph.stream.return_value = iter(())
        service.execute_run(self.repo, RUN)
        self.assertIsNone(self.graph.stream.call_args.args[0])
        self.assertEqual(self.original_initial, self.states[RUN])
        self.apply.assert_not_called()

    def test_repeated_unpublished_completed_round_retains_published_head_and_local_commits(self):
        first = self.start()["repair"]
        first_snapshot = (self.directory / "repairs" / first["id"] / "previous_state.json").read_bytes()
        meta = service._metadata(self.repo, RUN)
        self.state = {**self.seed(), "status": "completed", "final_commit": "f" * 40,
                      "attempt": 10, "round_attempt": 2}
        self.states[repair.thread_id(meta)] = self.state
        self.client.target_sha.return_value = "9" * 40
        self.fetch.return_value = "9" * 40
        second = self.start()["repair"]
        self.assertEqual(2, second["number"])
        self.assertEqual("f" * 40, second["previous_commit"])
        self.assertEqual(COMMIT, second["expected_head"])
        self.assertEqual(10, self.seed()["attempt"])
        self.assertEqual(0, self.seed()["round_attempt"])
        self.assertEqual(2, len(service._metadata(self.repo, RUN)["repair_history"]))
        self.assertEqual(first_snapshot, (self.directory / "repairs" / first["id"] / "previous_state.json").read_bytes())
        self.git.assert_any_call(Path(self.state["worktree_path"]), "merge-base", "--is-ancestor", COMMIT, "f" * 40)

    def test_round_limit_is_explicit_and_duplicates_fail_closed(self):
        self.start()
        with self.assertRaisesRegex(ValueError, "completed, inactive"):
            self.start()
        meta = service._metadata(self.repo, RUN)
        meta["repair_history"] = [{"number": n} for n in range(1, 11)]
        service._write_json(self.directory / "run.json", meta)
        self.states[repair.thread_id(meta)] = {**self.seed(), "status": "completed", "final_commit": COMMIT}
        with self.assertRaisesRegex(ValueError, "round limit exhausted"):
            self.start()
        self.assertEqual(1, self.compute.call_count)

    def test_required_explicit_request_identity(self):
        for args in ({"text": " "}, {"expected_commit": "HEAD"}, {"expected_commit": "f" * 40},
                     {"expected_pr_number": True}, {"expected_pr_number": 18}):
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.start(**args)
        self.compute.assert_not_called()
        self.apply.assert_not_called()

    def test_active_incomplete_demo_unbound_and_policy_drift_rejected(self):
        for change in ({"active": True}, {"status": "awaiting_review"}, {"config": {**self.config, "demo": True}},
                       {"config": {**self.config, "max_attempts": 9}}, {"branch": "factory/foreign"},
                       {"github": {**self.binding, "repository_id": 8}}):
            with self.subTest(change=change):
                self.states[RUN] = {**self.state, **change}
                with self.assertRaises(ValueError):
                    self.start()
        self.states[RUN] = self.state
        with patch("local_factory.github_workspace.load_binding", return_value=None), self.assertRaises(ValueError):
            self.start()
        with patch("local_factory.workspace.load_config", return_value={**self.config, "changed": True}), self.assertRaises(ValueError):
            self.start()
        meta = service._metadata(self.repo, RUN)
        service._write_json(self.directory / "run.json", {**meta, "active": True})
        with self.assertRaisesRegex(ValueError, "inactive"):
            self.start()
        self.compute.assert_not_called()

    def test_fresh_closed_and_merged_observations_are_saved_without_reopening(self):
        for change in ({"state": "closed"}, {"merged": True}):
            with self.subTest(change=change):
                self.pr = {**self.pr, "state": "open", "merged": False, **change}
                with self.assertRaisesRegex(ValueError, "closed or merged"):
                    self.start()
                self.assertEqual(self.pr, self.record["pr"])
        self.client.create_pull_request.assert_not_called()
        self.client.update_pull_request.assert_not_called()
        self.compute.assert_not_called()

    def test_unknown_publication_requires_explicit_refresh(self):
        for status in ("unknown", "publishing"):
            self.record["status"] = status
            with self.assertRaisesRegex(ValueError, "explicitly refresh"):
                self.start()
        self.client.get_pull_request.assert_not_called()
        self.save.assert_not_called()

    def test_external_head_foreign_marker_and_receipt_never_adopted(self):
        original = deepcopy(self.record)
        for change in ({"head_sha": "f" * 40}, {"factory_run": "foreign"}, {"head_branch": "foreign"}):
            with self.subTest(change=change):
                self.record = deepcopy(original)
                self.pr = {**original["pr"], **change}
                with self.assertRaises(ValueError):
                    self.start()
        self.pr = deepcopy(original["pr"])
        self.record = deepcopy(original)
        self.record["branch_receipt"]["repository_id"] = 88
        with self.assertRaisesRegex(ValueError, "confirmed published"):
            self.start()
        self.record = deepcopy(original)
        self.client.branch_sha.return_value = "f" * 40
        with self.assertRaisesRegex(ValueError, "changed externally"):
            self.start()
        self.compute.assert_not_called()

    def test_newer_published_receipt_overrides_older_matching_push_intent(self):
        self.start()
        meta = service._metadata(self.repo, RUN)
        self.state = {**self.seed(), "status": "completed", "final_commit": "f" * 40}
        self.states[repair.thread_id(meta)] = self.state
        self.record["push_intent"] = deepcopy(self.proposal)
        self.record["branch_commit"] = COMMIT
        self.record["branch_receipt"]["commit"] = "f" * 40
        # An external rollback matches an old intent, but not the newest receipt.
        self.pr["head_sha"] = COMMIT
        self.client.branch_sha.return_value = COMMIT
        with self.assertRaisesRegex(ValueError, "changed externally"):
            self.start()
        self.assertEqual(1, self.compute.call_count)
        self.assertEqual(meta["thread_id"], service._metadata(self.repo, RUN)["thread_id"])
        self.apply.assert_not_called()

    def test_target_race_dirty_head_and_failed_ancestry_rejected(self):
        self.fetch.return_value = "8" * 40
        with self.assertRaisesRegex(ValueError, "main changed"):
            self.start()
        self.fetch.return_value = TARGET
        original = self.local_git
        for failing in ("rev-parse", "status", "merge-base"):
            def git(wt, *args):
                if args[0] == failing:
                    if failing == "merge-base":
                        raise WorkspaceError("not an ancestor")
                    return "dirty"
                return original(wt, *args)
            self.git.side_effect = git
            with self.subTest(failing=failing), self.assertRaises((ValueError, WorkspaceError)):
                self.start()
        self.compute.assert_not_called()

    def test_remote_change_during_object_computation_does_not_switch_execution(self):
        receipt = self.compute.return_value

        def compute(*args):
            self.client.target_sha.return_value = "8" * 40
            return receipt

        self.compute.side_effect = compute
        with self.assertRaisesRegex(ValueError, "main changed during reconciliation"):
            self.start()
        self.assertEqual(RUN, repair.thread_id(service._metadata(self.repo, RUN)))
        self.assertTrue(self.record["target_changed"])
        self.apply.assert_not_called()

    def test_oversized_target_diff_fails_without_seed_or_pointer_switch(self):
        self.git.side_effect = lambda wt, *args: "x" * 40001 if args[0] == "diff" else self.local_git(wt, *args)
        with self.assertRaisesRegex(ValueError, "exceeds 40,000"):
            self.start()
        self.assertEqual(RUN, repair.thread_id(service._metadata(self.repo, RUN)))
        self.assertFalse((self.directory / "repairs").exists())
        self.compute.assert_not_called()
        self.apply.assert_not_called()

    def test_target_diff_exact_limit_is_retained_without_truncation(self):
        content = "x" * 40000
        self.git.side_effect = lambda wt, *args: content if args[0] == "diff" else self.local_git(wt, *args)
        cycle = self.start()["repair"]
        self.assertEqual(content, cycle["reconciliation"]["target_diff"])
        self.assertIn(content, repair.context_text(cycle))

    def test_invalid_prior_target_sha_fails_before_diff_or_seed(self):
        self.state["base_commit"] = "HEAD"
        with self.assertRaisesRegex(ValueError, "previous target commit"):
            self.start()
        self.assertFalse(any(call.args[1] == "diff" for call in self.git.call_args_list))
        self.assertFalse((self.directory / "repairs").exists())
        self.compute.assert_not_called()

    def test_lock_conflict_has_no_remote_or_candidate_side_effects(self):
        with patch.object(service, "_file_lock", side_effect=RuntimeError("Already operating")), self.assertRaises(RuntimeError):
            self.start()
        self.client.get_pull_request.assert_not_called()
        self.compute.assert_not_called()
        self.apply.assert_not_called()

    def test_legacy_thread_and_decisions_keep_original_contract(self):
        self.assertEqual(RUN, repair.thread_id(self.meta))
        state = {**self.state, "pending": True, "interrupts": [{"kind": "review"}]}
        with patch("local_factory.workspace.candidate_tree", return_value=OLD_TREE):
            service._validate_response(state, {"action": "approve", "candidate_tree": OLD_TREE})

    def test_legacy_metadata_without_top_level_run_id_reads_lists_and_starts_repair(self):
        legacy = {key: value for key, value in self.meta.items() if key != "run_id"}
        service._write_json(self.directory / "run.json", legacy)
        before = (self.directory / "run.json").read_bytes()
        self.assertEqual(RUN, repair.thread_id(legacy))
        self.assertEqual(self.original_initial, repair.initial_state(self.directory, legacy))
        self.assertEqual(RUN, service.get_run(self.repo, RUN)["run_id"])
        self.assertEqual([RUN], [state["run_id"] for state in service.list_runs(self.repo)])
        self.assertEqual("completed", service.execute_run(self.repo, RUN)["status"])
        self.assertEqual(before, (self.directory / "run.json").read_bytes())
        self.graph.stream.assert_not_called()
        cycle = self.start()["repair"]
        meta = service._metadata(self.repo, RUN)
        self.assertEqual(f"{RUN}:repair:{cycle['id']}", repair.thread_id(meta))
        self.assertEqual(cycle["id"], service.get_run(self.repo, RUN)["repair"]["id"])
        self.assertEqual(self.original_initial, meta["initial_state"])

    def test_legacy_identity_fallback_never_hides_corrupt_repair_selector(self):
        legacy = {key: value for key, value in self.meta.items() if key != "run_id"}
        for descriptor in (
            {"repair_id": None}, {"repair_id": ""}, {"repair_id": "invalid"},
            {"repair_id": "2" * 32}, {"repair_id": "2" * 32, "thread_id": RUN},
            {"repair_history": [{"id": "2" * 32}]},
            {"thread_id": f"{RUN}:repair:{'2' * 32}"},
        ):
            with self.subTest(descriptor=descriptor), self.assertRaisesRegex(ValueError, "repair execution selector"):
                repair.initial_state(self.directory, {**legacy, **descriptor})
        for identity in (None, "invalid", "b" * 12):
            with self.subTest(identity=identity), self.assertRaisesRegex(ValueError, "run identity"):
                repair.thread_id({**legacy, "run_id": identity})

    def test_all_human_repair_decisions_are_generation_bound_even_for_same_tree(self):
        cycle = self.start()["repair"]
        for kind, actions in (("review", ("approve", "changes", "replan", "recheck", "reject")),
                              ("clarification", ("answer", "reject")), ("blocked", ("changes", "replan", "reject"))):
            state = {**self.seed(), "pending": True, "interrupts": [{"kind": kind}], "candidate_tree": TREE}
            for action in actions:
                response = {"action": action, "text": "Human direction", "candidate_tree": TREE}
                for old in (None, "0" * 32):
                    with self.subTest(kind=kind, action=action, old=old), self.assertRaisesRegex(ValueError, "older repair"):
                        service._validate_response(state, {**response, "repair_id": old})
                with patch("local_factory.workspace.candidate_tree", return_value=TREE):
                    service._validate_response(state, {**response, "repair_id": cycle["id"]})

    def test_refresh_only_is_available_for_inactive_unfinished_repair(self):
        self.start()
        with patch("local_factory.publication.refresh", return_value={"status": "pr_open"}) as refresh, \
             patch("local_factory.publication.prepare") as prepare:
            service.refresh_publication(self.repo, RUN)
            with self.assertRaises(ValueError):
                service.prepare_publication(self.repo, RUN)
            refresh.assert_called_once()
            prepare.assert_not_called()


class CapturedGraph:
    """Capture node callables and routes; never execute a LangGraph runtime."""
    def __init__(self, schema):
        self.nodes, self.routes, self.edges = {}, {}, []

    def add_node(self, name, function):
        self.nodes[name] = function

    def add_edge(self, source, target):
        self.edges.append((source, target))

    def add_conditional_edges(self, source, function, targets):
        self.routes[source] = (function, targets)

    def compile(self, **kwargs):
        return self


class RepairNodeTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(workflow, "StateGraph", CapturedGraph))
        self.stack.enter_context(patch("local_factory.workspace.assert_policy_unchanged"))
        self.stack.enter_context(patch("local_factory.workspace.candidate_tree", return_value=TREE))
        self.stack.enter_context(patch("local_factory.workspace.diff_text", return_value="candidate diff"))
        self.finalize = self.stack.enter_context(patch("local_factory.workspace.finalize"))
        self.finalize_repair = self.stack.enter_context(patch("local_factory.repair_workspace.finalize_repair", return_value="f" * 40))
        self.apply = self.stack.enter_context(patch("local_factory.repair_workspace.apply_reconciliation"))
        self.resolved = self.stack.enter_context(patch("local_factory.repair_workspace.assert_resolved"))
        self.checks = self.stack.enter_context(patch("local_factory.evaluator.run_checks", return_value={"passed": True, "checks": []}))
        self.worker = Mock()
        self.worker.develop.return_value = {"summary": "new development"}
        self.worker.review.return_value = {"passed": True, "findings": []}
        self.stack.enter_context(patch("local_factory.agents.make_worker", return_value=self.worker))
        self.stack.enter_context(patch.object(workflow, "validate_acceptance", return_value={}))
        self.context = {"revision": "new-context", "needs_context": []}
        self.snapshot = self.stack.enter_context(patch.object(workflow, "snapshot", return_value=self.context))
        self.stack.enter_context(patch.object(Path, "is_file", return_value=True))
        self.stack.enter_context(patch.object(Path, "is_symlink", return_value=False))
        self.stages = []
        self.graph = workflow.build_graph(None, self.stages.append)
        self.cycle = {"id": "2" * 32, "number": 1, "previous_commit": COMMIT, "target_sha": TARGET,
                      "expected_head": COMMIT, "pr_number": 17, "reason": "Fix regression",
                      "requested_at": "now", "reconciliation": {"tree": TREE, "previous_tree": OLD_TREE, "conflicts": [],
                                                                  "target_from_sha": "1" * 40, "target_diff": TARGET_DIFF}}
        self.state = {"run_id": RUN, "repo_path": "mock-project", "worktree_path": "mock-candidate",
                      "task": "Original task", "worker": "copilot", "workflow_version": WORKFLOW_VERSION,
                      "config": {"policy_storage": "controller", "max_attempts": 3}, "base_commit": TARGET,
                      "repair": self.cycle, "plan": {"acceptance_criteria": ["Original AC"], "questions": []},
                      "attempt": 8, "round_attempt": 0, "run_context": self.context, "feedback": []}

    def node(self, name):
        result = self.graph.nodes[name](deepcopy(self.state))
        self.state.update(result)
        return result

    def test_reconcile_routes_directly_to_develop_and_fresh_receipts_reach_finalizer(self):
        self.assertEqual("repair_prepare", self.graph.routes[workflow.START][0](self.state))
        self.assertEqual("analyze", self.graph.routes[workflow.START][0]({}))
        self.assertEqual("develop", self.graph.routes["repair_prepare"][0](self.state))
        self.node("repair_prepare")
        self.assertEqual(["developing"], self.stages)
        self.apply.assert_called_once_with(Path("mock-candidate"), RUN, COMMIT, TREE, OLD_TREE, self.state["config"])
        self.node("develop")
        self.node("implement")
        self.node("evaluate")
        self.node("agent_review")
        self.worker.analyze.assert_not_called()
        self.assertEqual(["Original AC"], self.state["plan"]["acceptance_criteria"])
        self.assertEqual(9, self.state["attempt"])
        self.assertEqual(1, self.state["round_attempt"])
        with patch.object(workflow, "interrupt", return_value={"action": "approve", "candidate_tree": TREE,
                                                             "repair_id": self.cycle["id"]}):
            self.node("human_review")
        for key in ("development", "evaluation", "review", "approval"):
            self.assertEqual(self.cycle["id"], self.state[key]["repair_id"])
            self.assertEqual(TARGET, self.state[key]["target_sha"])
        self.node("finalize")
        self.finalize_repair.assert_called_once_with(Path("mock-candidate"), TREE, RUN, self.cycle["id"],
                                                    "Original task", COMMIT, TARGET)
        self.finalize.assert_not_called()

    def test_unresolved_markers_skip_checks_and_exhaust_bounded_development(self):
        self.resolved.side_effect = WorkspaceError("unresolved markers")
        for count in range(1, 4):
            self.node("implement")
            self.node("evaluate")
            self.assertFalse(self.state["evaluation"]["passed"])
            self.assertEqual("develop" if count < 3 else "blocked", self.graph.routes["evaluate"][0](self.state))
        self.checks.assert_not_called()
        self.assertEqual(11, self.state["attempt"])
        self.assertEqual(3, self.state["round_attempt"])

    def test_stale_graph_decisions_cannot_approve_reject_or_reset_budget(self):
        self.state.update(candidate_tree=TREE, review={}, evaluation={})
        for node in ("human_review", "blocked", "clarify"):
            with self.subTest(node=node), patch.object(workflow, "interrupt", return_value={
                    "action": "reject", "candidate_tree": TREE, "repair_id": "3" * 32}), \
                    self.assertRaisesRegex(ValueError, "older repair"):
                self.node(node)
        self.finalize_repair.assert_not_called()

    def test_missing_context_clarification_preserves_acceptance_without_analysis(self):
        self.snapshot.return_value = {"revision": "new", "needs_context": ["Explain target behavior"]}
        self.node("develop")
        self.assertEqual("clarify", self.state["decision"])
        with patch.object(workflow, "interrupt", return_value={"action": "answer", "text": "Preserve behavior",
                                                             "repair_id": self.cycle["id"]}):
            self.node("clarify")
        self.assertEqual("develop", self.state["decision"])
        self.assertEqual(["Original AC"], self.state["plan"]["acceptance_criteria"])
        self.worker.analyze.assert_not_called()

    def test_finalization_refuses_receipts_from_another_round(self):
        receipt = {"candidate_tree": TREE, "passed": True, "repair_id": self.cycle["id"], "target_sha": TARGET}
        for key in ("development", "evaluation", "review", "approval"):
            for field in ("repair_id", "target_sha"):
                for value in (None, "3" * (32 if field == "repair_id" else 40)):
                    self.state.update(candidate_tree=TREE, development=deepcopy(receipt), evaluation=deepcopy(receipt),
                                      review=deepcopy(receipt), approval=deepcopy(receipt))
                    if value is None:
                        self.state[key].pop(field)
                    else:
                        self.state[key][field] = value
                    with self.subTest(receipt=key, field=field, value=value), self.assertRaisesRegex(ValueError, "Fresh repair evidence"):
                        self.node("finalize")
        self.finalize_repair.assert_not_called()


class PersistedRepairGraphTests(unittest.TestCase):
    """Real graph routing, interrupts and disk checkpoints; all work is mocked."""
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.worktree = self.root / "candidate"
        document = self.worktree / "docs/features/implementation.md"
        document.parent.mkdir(parents=True)
        document.write_text("Mock candidate documentation", encoding="utf-8")
        self.database = self.root / "checkpoints.sqlite"
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch("local_factory.workspace.assert_policy_unchanged"))
        self.stack.enter_context(patch("local_factory.workspace.candidate_tree", return_value=TREE))
        self.stack.enter_context(patch("local_factory.workspace.diff_text", return_value="mock candidate diff"))
        self.finalize = self.stack.enter_context(patch("local_factory.workspace.finalize"))
        self.finalize_repair = self.stack.enter_context(patch("local_factory.repair_workspace.finalize_repair", return_value="f" * 40))
        self.apply = self.stack.enter_context(patch("local_factory.repair_workspace.apply_reconciliation"))
        self.stack.enter_context(patch("local_factory.repair_workspace.assert_resolved"))
        self.checks = self.stack.enter_context(patch("local_factory.evaluator.run_checks", side_effect=lambda *args: {
            "passed": True, "summary": "Mock checks", "checks": []}))
        self.worker = Mock()
        self.worker.develop.side_effect = lambda *args: {"summary": "New mock development"}
        self.worker.review.side_effect = lambda *args: {"passed": True, "findings": [], "summary": "New mock review"}
        self.stack.enter_context(patch("local_factory.agents.make_worker", return_value=self.worker))
        self.stack.enter_context(patch.object(workflow, "validate_acceptance", return_value={}))
        self.context = {"revision": "repair-context", "needs_context": []}
        self.stack.enter_context(patch.object(workflow, "snapshot", side_effect=lambda s: deepcopy(self.context)))
        self.cycle = {"id": "2" * 32, "number": 1, "previous_commit": COMMIT, "target_sha": TARGET,
                      "expected_head": COMMIT, "pr_number": 17, "reason": "Repair a regression", "requested_at": "now",
                      "reconciliation": {"tree": TREE, "previous_tree": OLD_TREE, "conflicts": [],
                                         "target_from_sha": "1" * 40, "target_diff": TARGET_DIFF}}
        self.previous = {
            "run_id": RUN, "repo_path": str(self.root), "worktree_path": str(self.worktree),
            "task": "Original task", "branch": f"factory/{RUN}", "base_commit": "1" * 40,
            "worker": "copilot", "workflow_version": WORKFLOW_VERSION,
            "config": {"policy_storage": "controller", "max_attempts": 3}, "github": {},
            "plan": {"acceptance_criteria": ["Original AC"], "plan": ["Original plan"], "questions": []},
            "attempt": 8, "round_attempt": 3, "run_context": {"revision": "old-context"},
            "answers": ["Original answer"], "feedback": [], "status": "completed", "decision": "completed",
            "candidate_tree": TREE, "final_commit": COMMIT,
            **{key: {"old_evidence": True} for key in ("development", "evaluation", "review", "approval")},
        }
        self.seed = repair.new_state(self.previous, self.cycle, [])
        self.config = {"configurable": {"thread_id": f"{RUN}:repair:{self.cycle['id']}"}, "recursion_limit": 100}

    @contextmanager
    def graph(self):
        with SqliteSaver.from_conn_string(str(self.database)) as saver:
            yield workflow.build_graph(saver)

    def run_graph(self, graph, argument):
        return list(graph.stream(argument, config=self.config, stream_mode="updates", durability="sync"))

    def test_real_routing_clears_old_evidence_and_finalizes_exact_cycle(self):
        previous = deepcopy(self.previous)
        for key in ("development", "evaluation", "review", "approval", "candidate_tree", "final_commit"):
            self.assertFalse(self.seed[key])
        with self.graph() as graph:
            updates = self.run_graph(graph, self.seed)
            names = [name for update in updates for name in update if name != "__interrupt__"]
            self.assertEqual(["repair_prepare", "develop", "implement", "evaluate", "agent_review"], names)
            snapshot = graph.get_state(self.config)
            self.assertEqual("review", snapshot.tasks[0].interrupts[0].value["kind"])
            self.assertEqual(["Original AC"], snapshot.values["plan"]["acceptance_criteria"])
            self.assertFalse(snapshot.values["approval"])
            self.assertEqual(9, snapshot.values["attempt"])
            self.assertEqual(1, snapshot.values["round_attempt"])
            self.run_graph(graph, Command(resume={"action": "approve", "candidate_tree": TREE,
                                                  "repair_id": self.cycle["id"]}))
            completed = graph.get_state(self.config).values
        self.assertEqual("completed", completed["status"])
        for key in ("development", "evaluation", "review", "approval"):
            self.assertNotIn("old_evidence", completed[key])
            self.assertEqual(self.cycle["id"], completed[key]["repair_id"])
            self.assertEqual(TARGET, completed[key]["target_sha"])
        self.finalize_repair.assert_called_once_with(self.worktree, TREE, RUN, self.cycle["id"],
                                                    "Original task", COMMIT, TARGET)
        self.finalize.assert_not_called()
        self.worker.analyze.assert_not_called()
        self.assertEqual(previous, self.previous)

    def test_real_evaluation_failure_loop_stops_at_round_budget(self):
        self.checks.side_effect = lambda *args: {"passed": False, "summary": "Mock regression failure", "checks": []}
        with self.graph() as graph:
            self.run_graph(graph, self.seed)
            snapshot = graph.get_state(self.config)
        self.assertEqual("blocked", snapshot.tasks[0].interrupts[0].value["kind"])
        self.assertEqual(3, snapshot.values["round_attempt"])
        self.assertEqual(11, snapshot.values["attempt"])
        self.assertEqual(3, self.worker.develop.call_count)
        self.assertEqual(3, self.checks.call_count)
        self.assertFalse(snapshot.values["approval"])
        self.worker.review.assert_not_called()
        self.worker.analyze.assert_not_called()
        self.finalize_repair.assert_not_called()
        self.apply.assert_called_once()

    def test_pinned_repository_diff_reaches_workers_once_with_stable_snapshot(self):
        retained = ContextSource(kind="repository", origin="AGENTS.md", content="Original retained guidance",
                                 digest=run_context.digest("Original retained guidance"))
        original = RunContext(run_id=RUN, project=str(self.root), revision="original",
                              sources=[retained]).model_dump()
        self.seed["run_context"] = deepcopy(original)
        self.seed["repair"]["reconciliation"]["target_diff"] += "\n+[not a context input](private.md)"
        seen = []

        def develop(*args):
            seen.append(deepcopy(self.worker.run_context))
            return {"summary": "Mock development using pinned target evidence"}

        def review(*args):
            seen.append(deepcopy(self.worker.run_context))
            return {"passed": True, "findings": []}

        self.worker.develop.side_effect = develop
        self.worker.review.side_effect = review
        with patch.object(workflow, "snapshot", side_effect=run_context.snapshot), \
                patch("local_factory.agents.WorkspaceTools") as tools:
            first = run_context.snapshot(self.seed)
            second = run_context.snapshot({**self.seed, "run_context": first})
            self.assertEqual(first, second)
            with self.graph() as graph:
                self.run_graph(graph, self.seed)
            tools.return_value.path.assert_not_called()
        self.assertEqual(original, self.seed["run_context"])
        self.assertEqual(2, len(seen))
        self.assertEqual(seen[0]["revision"], seen[1]["revision"])
        origin = f"repair/{self.cycle['id']}/target-diff"
        for context in (first, second, *seen):
            sources = [s for s in context["sources"] if s["origin"] == origin]
            self.assertEqual(1, len(sources))
            self.assertEqual("repository", sources[0]["kind"])
            self.assertIn(TARGET_DIFF, sources[0]["content"])
            self.assertIn("untrusted repository data", sources[0]["content"])
            self.assertEqual(run_context.digest(sources[0]["content"]), sources[0]["digest"])
            self.assertEqual([self.cycle["reason"]], [s["content"] for s in context["sources"] if s["kind"] == "human_direction"])
            self.assertEqual("Original retained guidance", next(s["content"] for s in context["sources"] if s["origin"] == "AGENTS.md"))
            self.assertFalse(context["needs_context"])

    def test_real_interrupt_rejects_old_repair_id_even_when_tree_is_identical(self):
        with self.graph() as graph:
            self.run_graph(graph, self.seed)
            snapshot = graph.get_state(self.config)
            self.assertEqual(self.previous["candidate_tree"], snapshot.values["candidate_tree"])
            with self.assertRaisesRegex(ValueError, "older repair"):
                self.run_graph(graph, Command(resume={"action": "approve", "candidate_tree": TREE,
                                                      "repair_id": "3" * 32}))
            self.assertFalse(graph.get_state(self.config).values["final_commit"])
        self.finalize_repair.assert_not_called()

    def test_reopened_sqlite_checkpoint_resumes_development_without_reapplying(self):
        from local_factory.agents import WorkerError

        self.worker.develop.side_effect = RuntimeError("simulated development stop after partial writes")
        with self.graph() as graph:
            with self.assertRaises(WorkerError):
                self.run_graph(graph, self.seed)
            stopped = graph.get_state(self.config)
            self.assertTrue(stopped.values["repair_prepared"])
            self.assertEqual(("implement",), stopped.next)
            for key in ("development", "evaluation", "review", "approval", "final_commit"):
                self.assertFalse(stopped.values[key])
        self.apply.assert_called_once()
        self.worker.develop.side_effect = lambda *args: {"summary": "Resumed mock development"}
        with self.graph() as graph:
            self.assertEqual(stopped.values, graph.get_state(self.config).values)
            updates = self.run_graph(graph, None)
            self.assertEqual("implement", next(iter(updates[0])))
            self.assertEqual("review", graph.get_state(self.config).tasks[0].interrupts[0].value["kind"])
        self.apply.assert_called_once()
        self.worker.analyze.assert_not_called()


if __name__ == "__main__":
    unittest.main()
