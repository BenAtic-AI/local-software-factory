"""Repair HTTP/presentation contracts; fake service, no Git/model/network work."""
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

import test_web as fixtures
from local_factory.delivery import delivery_state
from local_factory.run_view import build_run_view
from local_factory import service


class RepairWebTests(unittest.TestCase):
    setUp = fixtures.WebTests.setUp
    tearDown = fixtures.WebTests.tearDown
    project = fixtures.WebTests.project
    review_run = fixtures.WebTests.review_run

    def completed(self):
        repo, run_id, state = self.review_run()
        state.update(status="completed", pending=False, interrupts=[], final_commit="c" * 40)
        return repo, run_id, state, f"/api/projects/test-project/runs/{run_id}"

    def test_only_explicit_repair_post_schedules_same_feature(self):
        repo, run_id, _, url = self.completed()
        with patch.object(self.svc, "start_repair", create=True, return_value={"run_id": run_id}) as start:
            self.client.get(url)
            start.assert_not_called()
            result = self.client.post(url + "/repair", json={"text": "Fix the regression", "expected_commit": "c" * 40, "expected_pr_number": "7"})
            self.assertEqual(202, result.status_code)
            self.assertEqual({"run_id": run_id, "url": url.removeprefix("/api")}, result.json())
            start.assert_called_once_with(repo, run_id, "Fix the regression", "c" * 40, 7, "develop")
            self.assertTrue(self.svc.finished.wait(2))
            self.assertEqual([("test-project", run_id, None)], self.svc.calls)

    def test_repair_input_origin_activity_and_failure_do_not_execute(self):
        _, _, state, url = self.completed()
        body = {"text": "Repair", "expected_commit": "c" * 40, "expected_pr_number": "7"}
        with patch.object(self.svc, "start_repair", create=True) as start:
            for changes in ({"text": ""}, {"text": "x" * 50001}, {"expected_commit": "old"}, {"expected_pr_number": "-1"}, {"merge": "yes"}):
                self.assertEqual(400, self.client.post(url + "/repair", json={**body, **changes}).status_code)
            self.assertEqual(403, self.client.post(url + "/repair", json=body, headers={"Origin": "https://elsewhere.example"}).status_code)
            state["active"] = True
            self.assertEqual(409, self.client.post(url + "/repair", json=body).status_code)
            start.assert_not_called()
            state["active"] = False
            start.side_effect = ValueError("PR is merged")
            self.assertEqual(409, self.client.post(url + "/repair", json=body).status_code)
            self.assertEqual([], self.svc.calls)

    def test_old_round_cannot_approve_identical_tree(self):
        _, run_id, state = self.review_run()
        state["repair"] = {"id": "d" * 32, "target_sha": "e" * 40}
        for key in ("development", "evaluation", "review"):
            state[key].update(repair_id="d" * 32, target_sha="e" * 40)
        url = f"/api/projects/test-project/runs/{run_id}/actions"
        for repair_id in (None, "f" * 32):
            body = {"action": "approve", "candidate_tree": "tree-current"}
            if repair_id:
                body["repair_id"] = repair_id
            self.assertEqual(409, self.client.post(url, json=body).status_code)
        self.assertEqual([], self.svc.calls)
        result = self.client.post(url, json={"action": "approve", "candidate_tree": "tree-current", "repair_id": "d" * 32})
        self.assertEqual(202, result.status_code)
        self.assertTrue(self.svc.finished.wait(2))
        self.assertEqual("d" * 32, self.svc.calls[0][2]["repair_id"])

    def test_old_round_checks_do_not_enable_current_approval(self):
        _, run_id, state = self.review_run()
        state["repair"] = {"id": "d" * 32, "target_sha": "e" * 40}
        result = self.client.get(f"/api/projects/test-project/runs/{run_id}").json()
        self.assertFalse(result["view"]["review"]["approvalAllowed"])
        self.assertNotIn("approve", result["allowed_actions"])


class RepairDeliveryTests(unittest.TestCase):
    def state(self):
        return {"run_id": "a" * 12, "branch": "factory/" + "a" * 12, "status": "developing",
                "github": {"repository": "fixture/product", "repository_id": 1},
                "repair": {"id": "d" * 32, "pr_number": 7},
                "publication": {"status": "pr_open", "observed_at": "2026-11-02T12:00:00Z",
                                "proposal": {"repository": "fixture/product", "repository_id": 1, "branch": "factory/" + "a" * 12, "commit": "c" * 40},
                                "pr": {"number": 7, "head_sha": "c" * 40, "state": "open", "merged": False, "url": "https://github.com/fixture/product/pull/7"}}}

    def test_historical_pr_is_not_current_repair_delivery(self):
        state = self.state()
        result = delivery_state(state)
        self.assertEqual("PR open — repair in progress", result["label"])
        self.assertEqual("unverified", result["integration"])
        state["status"] = "rejected"
        self.assertEqual("PR open — local repair stopped", delivery_state(state)["label"])
        state.update(status="completed", final_commit="e" * 40)
        self.assertEqual("Repair committed locally — PR update not published", delivery_state(state)["label"])
        state["publication"]["pr"].update(state="closed", merged=True)
        result = delivery_state(state)
        self.assertEqual("PR merged — local repair not integrated", result["label"])
        self.assertEqual("unverified", result["integration"])

    def test_foreign_binding_and_uncertainty_do_not_claim_pr_success(self):
        state = self.state()
        state["publication"]["proposal"]["repository_id"] = 2
        self.assertEqual("publication_unknown", delivery_state(state)["status"])
        state = self.state()
        state["publication"]["status"] = "unknown"
        self.assertEqual("publication_unknown", delivery_state(state)["status"])

    def test_current_canvas_does_not_use_old_round_failure(self):
        state = self.state()
        state.update(status="blocked", metadata={"active_stage": "evaluating"}, activity=[
            {"id": "old", "kind": "error", "stage": "developing", "node": "develop", "data": {"error": "Old failure"}, "attempt": 1}
        ])
        view = build_run_view(state, project_slug="fixture", active=False, allowed_actions=[], error="Current reconciliation needs inspection")
        self.assertEqual("evaluate", view["activeStep"])
        self.assertEqual(1, len(view["activity"]))
        self.assertEqual("", view["activity"][0]["repairId"])

    def test_service_repair_boundary_events_reach_activity_and_review_history(self):
        state = self.state()
        cycle = {**state["repair"], "number": 1, "reason": "Repair target regression"}
        state["repair"] = cycle
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            service._append_event(root, "repair_requested", stage="queued", node="repair_prepare", state=state, data={"repair": cycle})
            service._append_event(root, "stage_completed", stage="developing", node="repair_prepare", state=state, data={"status": "developing"})
            state["activity"], _ = service._read_events(root)
        state["status"] = "queued"
        view = build_run_view(state, project_slug="fixture", active=False, allowed_actions=["resume"], error="")
        self.assertEqual("develop", view["activeStep"])
        self.assertEqual(2, len(view["activity"]))
        self.assertEqual(2, len(view["review"]["history"]))
        self.assertEqual("Return to development · round 1", view["activity"][0]["title"])
        self.assertIn("Repair target regression", view["activity"][0]["summary"])
        self.assertEqual("Repair reconciliation applied", view["activity"][1]["title"])
        self.assertTrue(all(event["repairId"] == cycle["id"] for event in view["activity"]))

    def test_analyze_return_and_criteria_changes_are_visible_in_projection(self):
        state = self.state()
        state.update(status="queued", plan={"summary": "Revised request", "acceptance_criteria": ["Keep", "New"],
                     "criteria_changes": {"added": ["New"], "removed": ["Old"], "retained": ["Keep"]}})
        state["repair"]["return_to"] = "analyze"
        view = build_run_view(state, project_slug="fixture", active=False, allowed_actions=[], error="")
        self.assertEqual("analyze", view["activeStep"])
        self.assertIn("Added: New", view["review"]["problem"]["analysis"])
        self.assertIn("Removed: Old", view["review"]["problem"]["analysis"])
        analysis = next(step for step in view["steps"] if step["id"] == "analyze")
        self.assertIn({"label": "Added acceptance criterion", "detail": "New"}, analysis["outputs"])
        self.assertIn({"label": "Removed acceptance criterion", "detail": "Old"}, analysis["outputs"])

    def test_unchanged_reanalysis_is_explicit_in_review(self):
        state = self.state()
        state["plan"] = {"criteria_changes": {"added": [], "removed": [], "retained": ["Keep"]}}
        view = build_run_view(state, project_slug="fixture", active=False, allowed_actions=[], error="")
        self.assertIn("No criterion text changed.", view["review"]["problem"]["analysis"])
