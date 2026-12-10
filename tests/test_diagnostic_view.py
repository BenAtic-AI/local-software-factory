"""Read-only projection of retained provider diagnostics, never approval evidence."""

import copy
import json
import unittest
import tempfile
from pathlib import Path
from unittest.mock import patch

from local_factory.run_view import build_run_view


RUN = "0123456789ab"


def diagnostic(identifier="a" * 32, **changes):
    result = {
        "schema_version": 1, "invocation_id": identifier, "run_id": RUN,
        "provider": "codex", "attempt": 1, "context_revision": "b" * 64,
        "status": "failed", "category": "no_tool_calls", "summary": "No tools were called.",
        "next_action": "Inspect the task and retry deliberately.", "final_output": '{"summary":"Claimed work"}',
        "error": "No successful writes.", "candidate_before": "c" * 40, "candidate_after": "c" * 40,
        "baseline_tree": "c" * 40, "preexisting_changes": False, "net_changes": False,
        "truncated": False, "tools": [],
    }
    result.update(changes)
    return result


def event(value):
    return {"id": "event-id", "kind": "development_diagnostic", "node": "develop",
            "stage": "developing", "attempt": 0, "time": "2026-11-01T12:00:00+00:00",
            "data": {"diagnostic": value}}


class DiagnosticViewTests(unittest.TestCase):
    def view(self, events, *, active=False):
        state = {"run_id": RUN, "status": "developing", "attempt": 0,
                 "error": "Worker failed" if not active else "", "activity": events,
                 "config": {"max_attempts": 3}}
        original = copy.deepcopy(state)
        result = build_run_view(state, project_slug="project", active=active, allowed_actions=["resume"])
        self.assertEqual(original, state)
        self.assertFalse(result["review"]["approvalAllowed"])
        return result

    def test_snapshots_coalesce_but_retries_with_same_attempt_stay_distinct(self):
        events = [event(diagnostic(status="running")), event(diagnostic()),
                  event(diagnostic("d" * 32, category="writes_failed", summary="Writes failed."))]
        view = self.view(events)
        self.assertEqual(2, len(view["activity"]))
        self.assertNotEqual(view["activity"][0]["id"], view["activity"][1]["id"])
        step = next(step for step in view["steps"] if step["id"] == "develop")
        self.assertEqual([1, 1], [item["attempt"] for item in step["diagnostics"]])
        self.assertEqual("Writes failed.", step["summary"])
        self.assertEqual("d" * 32, step["currentDiagnosticId"])
        self.assertEqual(1, view["run"]["iteration"])
        self.assertEqual("Claimed work", json.loads(step["attempts"][0]["diagnostic"]["final_output"])["summary"])

    def test_inactive_running_receipt_is_interrupted_not_completed(self):
        tool = {"sequence": 1, "name": "factory_write_file", "path": "source.py", "status": "running",
                "changed": None, "duration_seconds": None, "error": ""}
        view = self.view([event(diagnostic(status="running", tools=[tool]))])
        receipt = view["activity"][0]["diagnostic"]
        self.assertEqual("interrupted", receipt["status"])
        self.assertEqual("running", receipt["tools"][0]["status"])
        self.assertIsNone(receipt["tools"][0]["changed"])
        self.assertIn("unknown", receipt["next_action"])

    def test_only_latest_invocation_can_be_running(self):
        view = self.view([event(diagnostic(status="running")),
                          event(diagnostic("d" * 32, status="running"))], active=True)
        self.assertEqual(["interrupted", "running"], [item["diagnostic"]["status"] for item in view["activity"]])

    def test_diagnostic_event_id_stays_stable_when_new_snapshot_arrives(self):
        first = event(diagnostic(status="running"))
        first["id"] = "first-journal-record"
        second = event(diagnostic())
        second["id"] = "terminal-journal-record"
        before = self.view([first], active=True)["activity"][0]
        after = self.view([first, second])["activity"][0]
        self.assertEqual(before["id"], after["id"])
        self.assertNotEqual(before["status"], after["status"])

    def test_unknown_schema_foreign_run_and_extra_fields_are_not_exported(self):
        view = self.view([event(diagnostic(schema_version=99)), event(diagnostic(run_id="another-run")),
                          event(diagnostic(config={"secret": "private"}, prompt="Unrelated context"))])
        self.assertEqual(1, len(view["activity"]))
        exported = view["activity"][0]["diagnostic"]
        self.assertNotIn("config", exported)
        self.assertNotIn("prompt", exported)

    def test_retry_start_does_not_revive_older_incomplete_invocation(self):
        events = [event(diagnostic(status="running")),
                  {"kind": "error", "node": "develop", "data": {"error": "Interrupted"}},
                  {"kind": "stage_started", "node": "develop", "stage": "developing", "attempt": 1}]
        view = self.view(events, active=True)
        self.assertEqual("interrupted", view["activity"][0]["diagnostic"]["status"])

    def test_terminal_stage_boundary_stops_running_diagnostic(self):
        for kind in ("stage_completed", "error"):
            with self.subTest(kind=kind):
                view = self.view([event(diagnostic(status="running")),
                                  {"kind": kind, "node": "develop", "stage": "developing"}], active=True)
                self.assertEqual("interrupted", view["activity"][0]["diagnostic"]["status"])

    def test_later_failure_without_diagnostic_does_not_show_previous_success(self):
        events = [event(diagnostic(status="completed", summary="Older success.")),
                  {"kind": "stage_started", "node": "develop", "stage": "developing", "attempt": 2},
                  {"kind": "error", "node": "develop", "data": {"error": "Worker failed"}}]
        view = self.view(events)
        step = next(step for step in view["steps"] if step["id"] == "develop")
        self.assertEqual("Worker failed", step["summary"])
        self.assertIsNone(step["currentDiagnosticId"])
        self.assertEqual("Older success.", step["diagnostics"][0]["summary"])

    def test_legacy_absence_does_not_invent_tool_results(self):
        view = self.view([])
        step = next(step for step in view["steps"] if step["id"] == "develop")
        self.assertEqual([], step["diagnostics"])
        self.assertTrue(any("Missing diagnostics do not establish" in item["detail"] for item in step["outputs"]))

    def test_historical_diagnostic_does_not_change_ready_candidate_checks(self):
        from test_run_view import ready_state

        state = ready_state()
        before = build_run_view(state, project_slug="project", active=False, allowed_actions=["approve"])
        state["activity"] = [event(diagnostic())]
        after = build_run_view(state, project_slug="project", active=False, allowed_actions=["approve"])
        self.assertEqual(before["review"]["readiness"], after["review"]["readiness"])
        self.assertTrue(after["review"]["approvalAllowed"])
        self.assertEqual(before["review"]["checks"], after["review"]["checks"])
        self.assertEqual(before["review"]["acceptance"], after["review"]["acceptance"])

    def test_completed_provider_diagnostic_never_replaces_missing_review(self):
        from test_run_view import ready_state

        state = ready_state()
        state["review"] = {}
        state["activity"] = [event(diagnostic(status="completed", category="changed_candidate",
                                               summary="Provider completed successfully."))]
        view = build_run_view(state, project_slug="project", active=False, allowed_actions=["approve"])
        self.assertFalse(view["review"]["approvalAllowed"])
        self.assertEqual("incomplete", view["review"]["readiness"])

    def test_another_active_stage_does_not_keep_develop_diagnostic_running(self):
        state = {"run_id": RUN, "status": "evaluating", "activity": [event(diagnostic(status="running"))]}
        view = build_run_view(state, project_slug="project", active=True, allowed_actions=[])
        self.assertEqual("interrupted", view["activity"][0]["diagnostic"]["status"])

    def test_actual_service_failure_projects_attempt_without_changing_graph_budget(self):
        from local_factory.agents import CopilotWorker
        from local_factory.github_workspace import config_digest
        from local_factory.service import execute_run, start_run
        from local_factory.workspace import create_workspace, setup_repo
        from test_agents import FakeClient, FakeSession

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "project"
            config = setup_repo(root, "A bounded requirement")
            binding = {"provider": "github", "repository": "fixture/product", "repository_id": 1,
                       "url": "https://github.com/fixture/product", "target_branch": "main",
                       "policy_digest": config_digest(config)}

            def offline_bound_workspace(repo, run_id, run_config):
                self.assertEqual(config, run_config)
                workspace = create_workspace(repo, run_id)
                return {**workspace, "github": {**binding, "verified_target": workspace["base_commit"]}}

            # Binding/remote verification is covered separately; retain real local
            # Git snapshots, graph execution and worker diagnostics without GitHub.
            with patch("local_factory.github_workspace.load_binding", return_value=binding) as load_binding, \
                    patch("local_factory.github_workspace.create_bound_workspace",
                          side_effect=offline_bound_workspace) as bound_workspace:
                run_id = start_run(root, "Implement one bounded requirement", "copilot")
            load_binding.assert_called_once_with(root.resolve())
            bound_workspace.assert_called_once_with(root.resolve(), run_id, config)
            analysis = {"summary": "Plan", "acceptance_criteria": ["Expected behavior"],
                        "plan": ["Implement the requirement"], "questions": []}
            with patch.object(CopilotWorker, "analyze", return_value=analysis), \
                    patch("local_factory.agents._client_factory", return_value=FakeClient(FakeSession([{"summary": "No edits."}]))):
                state = execute_run(root, run_id)
            self.assertEqual("blocked", state["status"])
            self.assertEqual("developing", state["metadata"]["active_stage"])
            view = build_run_view(state, project_slug="project", active=False, allowed_actions=["resume"])
            self.assertEqual(1, view["run"]["iteration"])
            self.assertEqual(1, view["run"]["roundAttempt"])
            self.assertEqual(0, state["attempt"])
            self.assertEqual(0, state["round_attempt"])
            self.assertEqual("develop", view["activeStep"])
            self.assertFalse(view["review"]["approvalAllowed"])
            step = next(step for step in view["steps"] if step["id"] == "develop")
            self.assertEqual(1, len(step["diagnostics"]))
            self.assertEqual("failed", step["diagnostics"][0]["status"])
            self.assertEqual("no_calls", step["diagnostics"][0]["category"])


if __name__ == "__main__":
    unittest.main()
