"""Offline repair re-analysis contracts; only JSON and SQLite storage are real."""
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from copy import deepcopy
import io
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command

import test_repair as repair_fixtures
import test_repair_noop as graph_fixtures
import test_repair_web as web_fixtures
from local_factory import cli, graph as workflow, repair, run_context, service
from local_factory.contracts import ContextSource, RunContext


class RepairAnalysisServiceTests(unittest.TestCase):
    # Compose fixture methods, not TestCase subclasses (or imported test classes).
    local_git = repair_fixtures.RepairServiceTests.local_git
    save_observation = repair_fixtures.RepairServiceTests.save_observation
    start = repair_fixtures.RepairServiceTests.start
    seed = repair_fixtures.RepairServiceTests.seed

    def setUp(self):
        repair_fixtures.RepairServiceTests.setUp(self)
        self.state["plan"].update(criteria_revision="prior-criteria", context_revision="prior-analysis")
        for name in ("subprocess.Popen", "local_factory.workspace._git",
                     "local_factory.repair_workspace._result", "local_factory.github_api.GitHubClient._request"):
            self.stack.enter_context(patch(name, side_effect=AssertionError("Unexpected external operation")))

    def test_analyze_destination_and_baseline_persist_without_changing_original_seed(self):
        previous = deepcopy(self.state)
        cycle = self.start(return_to="analyze")["repair"]
        meta = service._metadata(self.repo, repair_fixtures.RUN)
        seed = self.seed()
        root = self.directory / "repairs" / cycle["id"]
        record = json.loads((root / "record.json").read_text(encoding="utf-8"))
        self.assertEqual("analyze", cycle["return_to"])
        self.assertEqual(cycle, record["repair"])
        self.assertEqual(cycle, seed["repair"])
        self.assertEqual("analyze", meta["repair_history"][-1]["return_to"])
        self.assertEqual(meta["repair_history"], seed["repair_history"])
        self.assertEqual({"acceptance_criteria": ["Original criterion"], "context_revision": "prior-criteria"},
                         seed["analysis_baseline"])
        self.assertEqual(self.original_initial, meta["initial_state"])
        self.assertEqual(previous, json.loads((root / "previous_state.json").read_text(encoding="utf-8")))
        self.assertEqual(previous, self.state)
        for key in ("plan", "answers", "context_answers", "run_context", "task"):
            self.assertEqual(previous[key], seed[key], key)
        for key in ("development", "evaluation", "review", "approval", "final_commit", "candidate_tree"):
            self.assertFalse(seed[key], key)
        self.assertEqual(0, seed["round_attempt"])
        self.graph.update_state.assert_not_called()
        self.graph.stream.assert_not_called()
        self.apply.assert_not_called()
        self.publish.assert_not_called()
        self.client.create_pull_request.assert_not_called()
        self.client.update_pull_request.assert_not_called()

    def test_omitted_destination_defaults_to_develop_and_clears_old_baseline(self):
        self.state["analysis_baseline"] = {"acceptance_criteria": ["Stale baseline"]}
        cycle = service.start_repair(self.repo, repair_fixtures.RUN, "Repair compatibility",
                                     repair_fixtures.COMMIT, 17)["repair"]
        self.assertEqual("develop", cycle["return_to"])
        self.assertEqual({}, self.seed()["analysis_baseline"])
        self.assertEqual(self.state["plan"], self.seed()["plan"])
        meta = service._metadata(self.repo, repair_fixtures.RUN)
        self.assertEqual("develop", meta["repair_history"][-1]["return_to"])
        self.assertEqual(self.original_initial, meta["initial_state"])

    def test_baseline_uses_analysis_revision_for_legacy_plan_and_is_detached(self):
        cycle = self.start(return_to="analyze")["repair"]
        previous = deepcopy(self.state)
        previous["plan"].pop("criteria_revision")
        seed = repair.new_state(previous, cycle, [])
        self.assertEqual("prior-analysis", seed["analysis_baseline"]["context_revision"])
        previous["plan"]["acceptance_criteria"].append("Later mutation")
        self.assertEqual(["Original criterion"], seed["analysis_baseline"]["acceptance_criteria"])

    def test_invalid_destination_rejected_before_metadata_locks_or_remote_observation(self):
        before = (self.directory / "run.json").read_bytes()
        with patch.object(service, "_metadata") as metadata, patch.object(service, "_file_lock") as lock:
            for destination in ("review", "publish", "Analyze", "", None, True, []):
                with self.subTest(destination=destination), self.assertRaisesRegex(ValueError, "Analyze or Develop"):
                    self.start(return_to=destination)
            metadata.assert_not_called()
            lock.assert_not_called()
        self.assertEqual(before, (self.directory / "run.json").read_bytes())
        self.assertFalse((self.directory / "repairs").exists())
        self.assertEqual([], self.client.mock_calls)
        for mock in (self.fetch, self.git, self.save, self.compute, self.apply, self.publish):
            mock.assert_not_called()

    def test_prior_criteria_context_is_stable_replaced_and_removed_without_baseline(self):
        # Use the service fixture: the graph fixture intentionally mocks snapshot.
        retained = ContextSource(kind="repository", origin="AGENTS.md", content="Retained project guidance",
                                 digest=run_context.digest("Retained project guidance"))
        self.state["run_context"] = RunContext(
            run_id=repair_fixtures.RUN, project=str(self.repo), revision="original",
            sources=[retained]).model_dump()
        self.state["context_answers"] = [run_context.answer_record("Original answer", ["Original question"])]
        self.state["plan"]["acceptance_criteria"] = ["Keep behavior", "[Historical input](private.md)"]
        self.start(return_to="analyze")
        seed = self.seed()
        original = deepcopy(seed)
        with patch("local_factory.agents.WorkspaceTools") as tools:
            first = run_context.snapshot(seed)
            second = run_context.snapshot({**seed, "run_context": first})
            self.assertEqual(first, second)
            replacement = {"acceptance_criteria": ["Replacement criterion"], "context_revision": "replacement"}
            replaced = run_context.snapshot({**seed, "run_context": second, "analysis_baseline": replacement})
            removed = run_context.snapshot({**seed, "run_context": replaced, "analysis_baseline": {}})
            tools.return_value.path.assert_not_called()
        self.assertEqual(original, seed)
        for context, baseline in ((first, seed["analysis_baseline"]), (second, seed["analysis_baseline"]),
                                  (replaced, replacement)):
            sources = [s for s in context["sources"] if s["origin"] == "analysis/prior-criteria"]
            self.assertEqual(1, len(sources))
            source = sources[0]
            self.assertEqual("repository", source["kind"])
            self.assertIn("historical evidence, not additional authority", source["content"])
            self.assertIn(json.dumps(baseline, sort_keys=True, ensure_ascii=False), source["content"])
            self.assertEqual(run_context.digest(source["content"]), source["digest"])
            self.assertFalse(context["needs_context"])
        self.assertNotEqual(first["revision"], replaced["revision"])
        self.assertNotEqual(replaced["revision"], removed["revision"])
        self.assertFalse(any(s["origin"] == "analysis/prior-criteria" for s in removed["sources"]))
        self.assertEqual(retained.model_dump(), next(s for s in removed["sources"] if s["origin"] == "AGENTS.md"))
        self.assertEqual([seed["repair"]["reason"]],
                         [s["content"] for s in removed["sources"] if s["kind"] == "human_direction"])
        self.assertFalse(removed["needs_context"])


class RepairAnalysisSqliteTests(unittest.TestCase):
    run_graph = graph_fixtures.RepairNoopMemoryTests.run_graph
    pending = graph_fixtures.RepairNoopMemoryTests.pending

    def setUp(self):
        graph_fixtures.RepairNoopMemoryTests.setUp(self)
        self.stack.enter_context(patch("local_factory.github_api.GitHubClient._request",
                                       side_effect=AssertionError("Unexpected HTTP operation")))
        self.publish = self.stack.enter_context(patch("local_factory.publication.publish"))
        self.tree.return_value = graph_fixtures.TARGET_TREE
        self.previous = deepcopy(self.seed)
        self.previous.pop("repair")
        self.previous.update(github={}, status="completed", final_commit=graph_fixtures.PREVIOUS,
                             candidate_tree=graph_fixtures.PREVIOUS_TREE,
                             run_context={"revision": "prior-context"}, answers=["Original answer"])
        self.previous["plan"] = {"acceptance_criteria": ["Keep behavior", "Remove obsolete behavior"],
                                 "plan": ["Original plan"], "questions": [], "criteria_revision": "original-criteria"}
        for key in ("development", "evaluation", "review", "approval"):
            self.previous[key] = {"old_evidence": True}
        self.cycle = {**self.seed["repair"], "return_to": "analyze", "number": 1,
                      "expected_head": graph_fixtures.PREVIOUS, "pr_number": 17,
                      "reason": "Reassess target compatibility", "requested_at": "now"}
        self.cycle["reconciliation"].update(target_from_sha="1" * 40, target_diff=repair_fixtures.TARGET_DIFF)
        self.seed = repair.new_state(self.previous, self.cycle, [])

    @contextmanager
    def graph(self):
        with SqliteSaver.from_conn_string(str(self.root / "analysis.sqlite")) as saver:
            yield workflow.build_graph(saver)

    def plan(self, criteria, questions=()):
        return {"acceptance_criteria": list(criteria), "plan": ["Implement revised behavior"],
                "questions": list(questions)}

    def response(self, action, text):
        return Command(resume={"action": action, "text": text, "repair_id": self.cycle["id"]})

    def names(self, updates):
        return [name for update in updates for name in update if name != "__interrupt__"]

    def assert_changes(self, plan, before, after, revision):
        self.assertEqual({"previous": before, "current": after,
                          "added": [item for item in after if item not in before],
                          "removed": [item for item in before if item not in after],
                          "retained": [item for item in after if item in before],
                          "previous_context_revision": revision, "context_revision": "fresh-context"},
                         plan["criteria_changes"])

    def test_analyze_clarify_restart_uses_original_baseline_and_fresh_review_without_permission(self):
        before = deepcopy(self.previous)
        baseline = deepcopy(self.seed["analysis_baseline"])
        revised = ["Keep behavior", "Add target regression coverage"]
        self.worker.analyze.side_effect = [self.plan(["Provisional criterion"], ["Which target behavior?"]),
                                           self.plan(revised)]
        for key in ("development", "evaluation", "review", "approval", "final_commit", "candidate_tree"):
            self.assertFalse(self.seed[key], key)
        with self.graph() as graph:
            updates = self.run_graph(graph, deepcopy(self.seed))
            self.assertEqual(["repair_prepare", "analyze"], self.names(updates))
            paused, payload = self.pending(graph, "clarification")
            self.assertEqual(["Which target behavior?"], payload["questions"])
            self.assertEqual(self.cycle["id"], payload["repair_id"])
            self.assertTrue(paused.values["repair_prepared"])
            self.assertEqual(baseline, paused.values["analysis_baseline"])
            self.assert_changes(paused.values["plan"], baseline["acceptance_criteria"],
                                ["Provisional criterion"], "original-criteria")
            self.worker.develop.assert_not_called()
            self.checks.assert_not_called()
        self.apply.assert_called_once_with(self.worktree, graph_fixtures.RUN, graph_fixtures.PREVIOUS,
                                          self.cycle["reconciliation"]["tree"],
                                          graph_fixtures.PREVIOUS_TREE, self.seed["config"])
        with self.graph() as graph:
            self.assertEqual(paused.values, graph.get_state(self.config).values)
            updates = self.run_graph(graph, self.response("answer", "Keep the feature and test target compatibility"))
            self.assertEqual(["clarify", "analyze", "develop", "implement", "evaluate", "agent_review"],
                             self.names(updates))
            reviewed, _ = self.pending(graph, "review")
            self.assertEqual(baseline, reviewed.values["analysis_baseline"])
            self.assert_changes(reviewed.values["plan"], baseline["acceptance_criteria"], revised, "original-criteria")
            self.assertEqual(9, reviewed.values["attempt"])
            self.assertEqual(1, reviewed.values["round_attempt"])
            self.assertEqual(["Original answer", "Keep the feature and test target compatibility"],
                             self.worker.analyze.call_args.args[2])
            for method in (self.worker.develop, self.worker.review):
                self.assertEqual(reviewed.values["plan"], method.call_args.args[2])
            for key in ("development", "evaluation", "review"):
                evidence = reviewed.values[key]
                self.assertNotIn("old_evidence", evidence)
                self.assertEqual(self.cycle["id"], evidence["repair_id"])
                self.assertEqual(graph_fixtures.TARGET, evidence["target_sha"])
                self.assertEqual("fresh-context", evidence["context_revision"])
            for key in ("evaluation", "review"):
                self.assertEqual(graph_fixtures.TARGET_TREE, reviewed.values[key]["candidate_tree"])
        # A process restart at review is still a wait, not implicit permission.
        with self.graph() as graph:
            self.assertEqual(reviewed.values, graph.get_state(self.config).values)
            self.run_graph(graph, None)
            self.pending(graph, "review")
        self.assertEqual(2, self.worker.analyze.call_count)
        self.worker.develop.assert_called_once()
        self.worker.review.assert_called_once()
        self.checks.assert_called_once()
        self.apply.assert_called_once()
        self.publish.assert_not_called()
        self.assertEqual(before, self.previous)

    def test_review_replan_captures_current_plan_not_original_repair_baseline(self):
        self.replan_from("review")

    def test_blocked_replan_captures_current_plan_not_original_repair_baseline(self):
        self.replan_from("blocked")

    def replan_from(self, kind):
        current = ["Keep behavior", "First repair criterion"]
        revised = ["Keep behavior", "Second repair criterion"]
        self.worker.analyze.side_effect = [self.plan(current),
                                           self.plan(["Temporary replan"], ["Clarify new direction?"]),
                                           self.plan(revised)]
        if kind == "blocked":
            self.checks.side_effect = lambda *args: {"passed": False, "summary": "Regression failed", "checks": []}
        with self.graph() as graph:
            self.run_graph(graph, deepcopy(self.seed))
            first, _ = self.pending(graph, kind)
            self.assertEqual(current, first.values["plan"]["acceptance_criteria"])
            self.assertEqual(self.seed["analysis_baseline"], first.values["analysis_baseline"])
            self.run_graph(graph, self.response("replan", "Reassess the current plan"))
            paused, _ = self.pending(graph, "clarification")
            baseline = {"acceptance_criteria": current, "context_revision": "fresh-context"}
            self.assertEqual(baseline, paused.values["analysis_baseline"])
            self.assertEqual(0, paused.values["round_attempt"])
            self.assertEqual("Reassess the current plan", paused.values["context_directions"][-1]["content"])
            self.assert_changes(paused.values["plan"], current, ["Temporary replan"], "fresh-context")
        self.checks.side_effect = lambda *args: {"passed": True, "summary": "Fresh checks", "checks": []}
        with self.graph() as graph:
            self.run_graph(graph, self.response("answer", "Use the second criterion"))
            final, _ = self.pending(graph, "review")
            self.assertEqual(baseline, final.values["analysis_baseline"])
            self.assert_changes(final.values["plan"], current, revised, "fresh-context")
            self.assertEqual(10, final.values["attempt"])
            self.assertEqual(1, final.values["round_attempt"])
            self.assertEqual(final.values["plan"], self.worker.develop.call_args.args[2])
            self.assertEqual(final.values["plan"], self.worker.review.call_args.args[2])
        self.assertEqual(3, self.worker.analyze.call_count)
        self.assertEqual(2, self.checks.call_count)
        self.apply.assert_called_once()
        self.publish.assert_not_called()

    def test_default_and_explicit_develop_skip_analysis_and_preserve_criteria(self):
        for destination in (None, "develop"):
            with self.subTest(destination=destination):
                cycle = deepcopy(self.cycle)
                if destination is None:
                    cycle.pop("return_to")
                else:
                    cycle["return_to"] = destination
                seed = repair.new_state(self.previous, cycle, [])
                self.config["configurable"]["thread_id"] = f"develop-{destination}"
                self.assertEqual({}, seed["analysis_baseline"])
                with self.graph() as graph:
                    updates = self.run_graph(graph, seed)
                    self.assertEqual(["repair_prepare", "develop", "implement", "evaluate", "agent_review"],
                                     self.names(updates))
                    state, _ = self.pending(graph, "review")
                    self.assertEqual(self.previous["plan"], state.values["plan"])
                self.worker.analyze.assert_not_called()
        self.assertEqual(2, self.apply.call_count)
        self.publish.assert_not_called()

    def test_invalid_recorded_destination_fails_before_reconciliation_or_worker(self):
        for destination in ("publish", "review", "", None):
            with self.subTest(destination=destination):
                seed = deepcopy(self.seed)
                seed["repair"]["return_to"] = destination
                self.config["configurable"]["thread_id"] = f"invalid-{destination}"
                with self.graph() as graph, self.assertRaisesRegex(ValueError, "Invalid recorded repair entry"):
                    self.run_graph(graph, seed)
        for mock in (self.apply, self.worker.analyze, self.worker.develop, self.worker.review,
                     self.checks, self.finalize, self.finalize_repair, self.publish):
            mock.assert_not_called()


class RepairAnalysisWebTests(unittest.TestCase):
    setUp = web_fixtures.RepairWebTests.setUp
    tearDown = web_fixtures.RepairWebTests.tearDown
    project = web_fixtures.RepairWebTests.project
    review_run = web_fixtures.RepairWebTests.review_run
    completed = web_fixtures.RepairWebTests.completed

    def test_api_forwards_analyze_destination_and_schedules_same_run(self):
        repo, run_id, _, url = self.completed()
        with patch.object(self.svc, "start_repair", create=True, return_value={}) as start:
            response = self.client.post(url + "/repair", json={"text": "Reassess requirements",
                                        "expected_commit": "c" * 40, "expected_pr_number": "7", "return_to": "analyze"})
            self.assertEqual(202, response.status_code)
            start.assert_called_once_with(repo, run_id, "Reassess requirements", "c" * 40, 7, "analyze")
            self.assertTrue(self.svc.finished.wait(2))
            self.assertEqual([("test-project", run_id, None)], self.svc.calls)

    def test_api_rejects_invalid_destination_without_starting_or_scheduling(self):
        _, _, _, url = self.completed()
        with patch.object(self.svc, "start_repair", create=True) as start:
            for destination in ("review", "publish", "Analyze", ""):
                with self.subTest(destination=destination):
                    response = self.client.post(url + "/repair", json={"text": "Reassess requirements",
                                                "expected_commit": "c" * 40, "expected_pr_number": "7",
                                                "return_to": destination})
                    self.assertEqual(400, response.status_code)
            start.assert_not_called()
        self.assertEqual([], self.svc.calls)


class RepairAnalysisCliTests(unittest.TestCase):
    def arguments(self):
        return ["return-to-development", "--repo", "mock-project", "--run", repair_fixtures.RUN,
                "--text", "Reassess requirements", "--expected-commit", repair_fixtures.COMMIT, "--pr", "17", "--json"]

    def test_cli_forwards_default_and_explicit_destination(self):
        for option, expected in (([], "develop"), (["--return-to", "develop"], "develop"),
                                 (["--return-to", "analyze"], "analyze")):
            with self.subTest(expected=expected, option=option), \
                    patch.object(service, "start_repair", return_value={}) as start, \
                    patch.object(service, "execute_run", return_value={}) as execute, redirect_stdout(io.StringIO()):
                self.assertEqual(0, cli.main(self.arguments() + option))
                start.assert_called_once_with(Path("mock-project"), repair_fixtures.RUN, "Reassess requirements",
                                              repair_fixtures.COMMIT, 17, expected)
                execute.assert_called_once_with(Path("mock-project"), repair_fixtures.RUN)

    def test_cli_rejects_invalid_destination_before_service(self):
        with patch.object(service, "start_repair") as start, patch.object(service, "execute_run") as execute, \
                redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as caught:
            cli.main(self.arguments() + ["--return-to", "publish"])
        self.assertEqual(2, caught.exception.code)
        start.assert_not_called()
        execute.assert_not_called()


if __name__ == "__main__":
    unittest.main()
