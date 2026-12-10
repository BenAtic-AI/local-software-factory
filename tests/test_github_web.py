"""Publication transport tests with a fake service; no GitHub/Git operations."""
import unittest
from unittest.mock import patch

import test_web as web_tests


class GitHubWebTests(unittest.TestCase):
    setUp = web_tests.WebTests.setUp
    tearDown = web_tests.WebTests.tearDown
    project = web_tests.WebTests.project
    review_run = web_tests.WebTests.review_run

    def completed(self):
        repo, run_id, state = self.review_run()
        state.update(status="completed", interrupts=[], pending=False, final_commit="c" * 40)
        return repo, run_id, state, f"/api/projects/test-project/runs/{run_id}/publication"

    def test_existing_github_identity_is_required_before_setup(self):
        for value in ("", "https://github.com/fixture/product", "fixture/product.git", "fixture/../secret"):
            with self.subTest(value=value), patch.object(self.svc, "setup_project") as setup:
                result = self.client.post("/api/projects", json={"slug": "product", "spec": "Spec", "github_repository": value})
                self.assertEqual(400, result.status_code)
                setup.assert_not_called()

    def test_binding_is_exposed_without_private_binding_fields(self):
        result = self.client.post("/api/projects", json={"slug": "product", "spec": "Spec", "github_repository": "fixture/product"})
        self.assertEqual(201, result.status_code)
        self.assertEqual("fixture/product", result.json()["project"]["github"]["repository"])
        self.svc.projects["product"]["github"]["private_spec"] = "DO_NOT_EXPORT"
        self.assertNotIn("DO_NOT_EXPORT", self.client.get("/api/projects/product").text)

    def test_publication_routes_are_distinct_and_require_exact_authorization(self):
        repo, run_id, _, url = self.completed()
        with patch.object(self.svc, "prepare_publication", create=True, return_value={"status": "prepared"}) as prepare, \
             patch.object(self.svc, "publish_run", create=True, return_value={"status": "pr_open"}) as publish, \
             patch.object(self.svc, "refresh_publication", create=True, return_value={"status": "pr_open"}) as refresh:
            self.assertEqual(200, self.client.post(url + "/prepare", json={}).status_code)
            prepare.assert_called_once_with(repo, run_id)
            publish.assert_not_called()
            for body in ({}, {"authorization_id": "old"}, {"authorization_id": "a" * 32, "merge": "yes"}):
                self.assertEqual(400, self.client.post(url + "/publish", json=body).status_code)
            publish.assert_not_called()
            result = self.client.post(url + "/publish", json={"authorization_id": "a" * 32})
            self.assertEqual(200, result.status_code)
            publish.assert_called_once_with(repo, run_id, "a" * 32)
            self.assertEqual(200, self.client.post(url + "/refresh", json={}).status_code)
            refresh.assert_called_once_with(repo, run_id)
            self.assertEqual(404, self.client.post(url + "/merge", json={}).status_code)

    def test_active_runs_and_foreign_origins_cannot_publish(self):
        _, _, state, url = self.completed()
        with patch.object(self.svc, "publish_run", create=True) as publish:
            state["active"] = True
            self.assertEqual(409, self.client.post(url + "/publish", json={"authorization_id": "a" * 32}).status_code)
            state["active"] = False
            self.assertEqual(403, self.client.post(url + "/publish", json={"authorization_id": "a" * 32}, headers={"Origin": "https://elsewhere.example"}).status_code)
            publish.assert_not_called()

    def test_run_get_does_not_observe_or_publish_remotely(self):
        _, _, _, url = self.completed()
        with patch.object(self.svc, "refresh_publication", create=True) as refresh, \
             patch.object(self.svc, "publish_run", create=True) as publish:
            self.assertEqual(200, self.client.get(url.rsplit("/publication", 1)[0]).status_code)
            self.assertEqual(200, self.client.get("/api/projects/test-project").status_code)
            refresh.assert_not_called()
            publish.assert_not_called()

    def test_uncertain_operation_returns_error_without_scheduling_graph(self):
        _, _, _, url = self.completed()
        with patch.object(self.svc, "publish_run", create=True, side_effect=ValueError("Outcome unknown; refresh required")) as publish:
            result = self.client.post(url + "/publish", json={"authorization_id": "a" * 32})
            self.assertEqual(409, result.status_code)
            self.assertIn("Outcome unknown", result.text)
            self.assertEqual(1, publish.call_count)
            self.assertEqual([], self.svc.calls)


if __name__ == "__main__":
    unittest.main()
