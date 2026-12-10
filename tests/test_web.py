from __future__ import annotations

import base64
import copy
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from local_factory.web import MAX_JSON_BYTES, create_app


PASSWORD = "test-local-password-12345"
AUTH = "Basic " + base64.b64encode(f"factory:{PASSWORD}".encode()).decode()


class FakeService:
    def __init__(self):
        self.projects = {}
        self.runs = {}
        self.calls = []
        self.hold = False
        self.entered = threading.Event()
        self.release = threading.Event()
        self.finished = threading.Event()
        self.failure = None

    def setup_project(self, repo, spec, profile="python", model="", demo=False, *, provider="copilot", github_repository=""):
        repo.mkdir(parents=True)
        config = {"profile": profile, "model": {"provider": provider, "name": model}, "demo": demo, "workflow_version": "delivery-v1", "max_attempts": 3}
        self.projects[repo.name] = {"slug": repo.name, "path": str(repo), "config": config, "spec": spec}
        if github_repository:
            self.projects[repo.name]["github"] = {"provider": "github", "repository": github_repository,
                                                "repository_id": 123, "url": f"https://github.com/{github_repository}", "target_branch": "main"}
        return {"slug": repo.name, "path": str(repo), "config": config}

    def list_projects(self, root):
        return copy.deepcopy(list(self.projects.values()))

    def start_run(self, repo, task, worker=None):
        config = self.projects[repo.name]["config"]
        worker = worker or ("demo" if config.get("demo") else config["model"].get("provider", "copilot"))
        run_id = f"run-{len(self.runs) + 1}"
        self.runs[(repo.name, run_id)] = {
            "run_id": run_id, "task": task, "worker": worker,
            "status": "analyzing", "attempt": 0, "pending": True,
            "config": self.projects[repo.name]["config"],
            "metadata": {}, "interrupts": [],
        }
        return run_id

    def execute_run(self, repo, run_id, response=None):
        self.calls.append((repo.name, run_id, response))
        self.entered.set()
        try:
            if self.hold:
                self.release.wait(timeout=4)
            if self.failure:
                raise self.failure
            state = self.runs[(repo.name, run_id)]
            if response and response.get("action") == "approve":
                state.update(status="completed", pending=False, interrupts=[], final_commit="abc123")
            elif response and response.get("action") == "reject":
                state.update(status="rejected", pending=False, interrupts=[])
            else:
                state.update(status="awaiting_review", candidate_tree="tree-current", attempt=2,
                             interrupts=[{"kind": "review"}], pending=True)
            return state
        finally:
            self.finished.set()

    def get_run(self, repo, run_id):
        return copy.deepcopy(self.runs[(repo.name, run_id)])

    def list_runs(self, repo):
        return copy.deepcopy([state for (slug, _), state in self.runs.items() if slug == repo.name])

    def integrate_run(self, repo, run_id):
        self.runs[(repo.name, run_id)]["integrated_commit"] = "abc123"


class WebTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.static = self.root / "built-frontend"
        (self.static / "assets").mkdir(parents=True)
        (self.static / "index.html").write_text(
            '<!doctype html><html><head><script type="module" src="/assets/app.js"></script>'
            '<link rel="stylesheet" href="/assets/app.css"></head><body><div id="root"></div></body></html>'
        )
        (self.static / "assets" / "app.js").write_text('document.getElementById("root").textContent = "Software Factory";')
        (self.static / "assets" / "app.css").write_text("body { color: #182727; }")
        self.svc = FakeService()
        self.app = create_app(self.root, service_module=self.svc, password=PASSWORD, static_dir=self.static)
        self.client = TestClient(self.app, headers={"Authorization": AUTH})
        self.client.__enter__()

    def tearDown(self):
        self.svc.release.set()
        self.app.state.executor.shutdown(wait=True)
        self.client.__exit__(None, None, None)
        self.tmp.cleanup()

    def project(self, slug="test-project"):
        repo = self.root / "projects" / slug
        self.svc.setup_project(repo, "Test spec")
        return repo

    def review_run(self, status="awaiting_review", kind="review"):
        repo = self.project()
        run_id = self.svc.start_run(repo, "Implement a bounded feature")
        state = self.svc.runs[(repo.name, run_id)]
        state.update(status=status, candidate_tree="tree-current", interrupts=[{"kind": kind}],
                     plan={"summary": "Plan", "plan": ["Implement"], "acceptance_criteria": ["Expected behavior"]},
                     development={"summary": "Implemented the requested behavior."},
                     evaluation={"passed": True, "candidate_tree": "tree-current", "checks": [
                         {"name": "Tests", "passed": True, "exit_code": 0, "tests_executed": 2, "summary": "Two tests passed."}]},
                     review={"passed": True, "candidate_tree": "tree-current", "summary": "No blocking findings.", "findings": []})
        return repo, run_id, state

    def test_live_view_has_real_evidence_and_honest_acceptance_mapping(self):
        _, run_id, state = self.review_run()
        state["activity"] = [{"id": "legacy-0", "stage": "developing", "time": "2026-10-31T12:00:00+00:00"}]
        response = self.client.get(f"/api/projects/test-project/runs/{run_id}")
        self.assertEqual(200, response.status_code)
        data = response.json()
        view = data["view"]
        self.assertEqual(1, view["schemaVersion"])
        self.assertEqual("tree-current", view["run"]["candidate"])
        self.assertEqual("ready", view["review"]["readiness"])
        self.assertTrue(view["review"]["approvalAllowed"])
        self.assertEqual("not_mapped", view["review"]["acceptance"][0]["status"])
        self.assertTrue(any(item["name"] == "Agent review" for item in view["review"]["checks"]))
        self.assertTrue(view["activity"][0]["legacy"])
        self.assertNotIn("activity", data["state"])
        self.assertEqual("waiting", next(step for step in view["steps"] if step["id"] == "human_review")["status"])

    def test_missing_or_changed_evidence_blocks_approval_in_api_as_well_as_ui(self):
        _, run_id, state = self.review_run()
        url = f"/api/projects/test-project/runs/{run_id}"
        original = copy.deepcopy(state)
        mutations = [
            {"evaluation": {}},
            {"review": {}},
            {"evaluation": {"passed": True, "candidate_tree": "tree-current", "checks": []}},
            {"candidate_valid": False, "candidate_error": "The worktree changed."},
            {"review": {"passed": True, "candidate_tree": "old-tree", "findings": []}},
        ]
        for mutation in mutations:
            with self.subTest(mutation=mutation):
                state.clear(); state.update(copy.deepcopy(original)); state.update(mutation)
                data = self.client.get(url).json()
                self.assertFalse(data["view"]["review"]["approvalAllowed"])
                self.assertNotIn("approve", data["allowed_actions"])
                result = self.client.post(url + "/actions", json={"action": "approve", "candidate_tree": "tree-current"})
                self.assertEqual(409, result.status_code)
        self.assertEqual([], self.svc.calls)

    def test_review_feedback_keeps_optional_candidate_binding(self):
        _, run_id, _ = self.review_run()
        url = f"/api/projects/test-project/runs/{run_id}/actions"
        for candidate in ("old-tree", ""):
            response = self.client.post(url, json={"action": "changes", "text": "Handle whitespace.", "candidate_tree": candidate})
            self.assertEqual(409, response.status_code)
        self.assertEqual([], self.svc.calls)
        response = self.client.post(url, json={"action": "changes", "text": "Handle whitespace.", "candidate_tree": "tree-current"})
        self.assertEqual(202, response.status_code)
        self.assertTrue(self.svc.finished.wait(timeout=2))
        self.assertEqual("tree-current", self.svc.calls[0][2]["candidate_tree"])

    def test_development_diagnostics_are_authenticated_scoped_and_not_approval(self):
        from test_diagnostic_view import diagnostic, event

        _, run_id, state = self.review_run()
        state.update(status="developing", pending=False, interrupts=[], error="Worker failed", retryable=True)
        secret = "gho_" + "z" * 40
        state["activity"] = [event(diagnostic(run_id=run_id, final_output="Provider final " + secret,
                                               config={"secret": "not-for-export"}, prompt="private-context"))]
        url = f"/api/projects/test-project/runs/{run_id}"
        denied = self.client.get(url, headers={"Authorization": "Basic invalid"})
        self.assertEqual(401, denied.status_code)
        response = self.client.get(url)
        self.assertEqual(200, response.status_code)
        data = response.json()
        step = next(item for item in data["view"]["steps"] if item["id"] == "develop")
        self.assertEqual(1, len(step["diagnostics"]))
        self.assertNotIn(secret, response.text)
        self.assertNotIn("private-context", response.text)
        self.assertNotIn("not-for-export", response.text)
        self.assertNotIn("activity", data["state"])
        self.assertFalse(data["view"]["review"]["approvalAllowed"])
        self.assertNotIn("approve", data["allowed_actions"])
        rejected = self.client.post(url + "/actions", json={"action": "approve", "candidate_tree": "tree-current"})
        self.assertEqual(409, rejected.status_code)
        self.assertEqual([], self.svc.calls)

    def test_view_redacts_credentials_in_retained_event_evidence(self):
        _, run_id, state = self.review_run()
        token = "gho_" + "a" * 40
        state["activity"] = [{"id": "event-1", "kind": "stage_completed", "node": "evaluate", "stage": "evaluating", "attempt": 1, "data": {
            "evaluation": {"passed": False, "summary": "Failed " + token, "checks": [{"name": "Check", "passed": False, "log_excerpt": token}]}
        }}]
        result = self.client.get(f"/api/projects/test-project/runs/{run_id}")
        self.assertNotIn(token, result.text)
        self.assertIn("[credential redacted]", result.text)

    def test_every_route_requires_local_login_including_assets_api_and_unknown(self):
        with TestClient(self.app) as client:
            for url in ("/", "/projects/new", "/assets/app.js", "/api/bootstrap", "/api/projects", "/api/unknown", "/openapi.json", "/docs", "/unknown"):
                response = client.get(url)
                self.assertEqual(401, response.status_code, url)
                self.assertIn("Basic", response.headers["www-authenticate"])
                self.assertEqual("no-store", response.headers["cache-control"])
            response = client.get("/api/bootstrap")
            self.assertIsInstance(response.json()["detail"], str)
        response = self.client.get("/")
        self.assertEqual(200, response.status_code)
        self.assertNotIn(PASSWORD, response.text)

    def test_compiled_assets_and_deep_links_use_same_authenticated_origin(self):
        _, run_id, _ = self.review_run()
        for url in ("/", "/projects/new", "/projects/test-project", f"/projects/test-project/runs/{run_id}"):
            response = self.client.get(url)
            self.assertEqual(200, response.status_code, url)
            self.assertIn('<div id="root">', response.text)
            self.assertIn('/assets/app.js', response.text)
            self.assertIn("text/html", response.headers["content-type"])
        script = self.client.get("/assets/app.js")
        self.assertEqual(200, script.status_code)
        self.assertIn("javascript", script.headers["content-type"])
        self.assertEqual("no-store", script.headers["cache-control"])
        self.assertEqual(200, self.client.get("/assets/app.css").status_code)
        policy = script.headers["content-security-policy"]
        for directive in ("script-src 'self'", "style-src 'self'", "connect-src 'self'", "frame-ancestors 'none'"):
            self.assertIn(directive, policy)
        self.assertNotIn("unsafe-inline", policy)
        self.assertNotIn("unsafe-eval", policy)

    def test_unknown_routes_assets_and_path_escapes_do_not_return_spa(self):
        for url in ("/unknown", "/docs", "/api/unknown", "/assets/missing.js", "/assets/%2e%2e/index.html", "/assets/%2e%2e%2findex.html", "/projects/missing"):
            response = self.client.get(url)
            self.assertEqual(404, response.status_code, url)
            self.assertNotIn('<div id="root">', response.text)
        self.assertIsInstance(self.client.get("/api/unknown").json()["detail"], str)

    def test_static_symlinks_cannot_expose_files_outside_assets(self):
        secret = self.root / "private.txt"
        secret.write_text("PRIVATE_CONTENT")
        (self.static / "assets" / "linked.js").symlink_to(secret)
        response = self.client.get("/assets/linked.js")
        self.assertEqual(404, response.status_code)
        self.assertNotIn("PRIVATE_CONTENT", response.text)

    def test_missing_frontend_build_has_actionable_error_but_api_still_works(self):
        (self.static / "index.html").unlink()
        response = self.client.get("/")
        self.assertEqual(503, response.status_code)
        self.assertIn("npm run build", response.text)
        self.assertIn("docker compose", response.text)
        self.assertEqual(200, self.client.get("/api/bootstrap").status_code)

    def test_password_is_generated_once_and_private(self):
        directory = self.root / "separate"
        with patch.dict(os.environ, {"FACTORY_PASSWORD": ""}):
            first = create_app(directory, service_module=FakeService())
            generated = (directory / "ui-password").read_text().strip()
            second = create_app(directory, service_module=FakeService())
        self.assertGreaterEqual(len(generated), 24)
        self.assertEqual(generated, (directory / "ui-password").read_text().strip())
        self.assertEqual(0o600, (directory / "ui-password").stat().st_mode & 0o777)
        first.state.executor.shutdown(wait=True)
        second.state.executor.shutdown(wait=True)

    def test_foreign_or_null_origin_cannot_start_a_project(self):
        for origin in ("https://attacker.example", "null", "http://testserver:81"):
            response = self.client.post("/api/projects", json={"slug": "new-project", "spec": "Spec"}, headers={"Origin": origin})
            self.assertEqual(403, response.status_code)
            self.assertIsInstance(response.json()["detail"], str)
        response = self.client.post("/api/projects", json={"slug": "new-project", "spec": "Spec"}, headers={"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(403, response.status_code)
        self.assertEqual({}, self.svc.projects)

    def test_same_origin_project_setup_and_no_origin_cli_request_work(self):
        response = self.client.post("/api/projects", json={"slug": "customer-sync", "spec": "Expected behavior", "profile": "dotnet", "model": "my-model", "github_repository": "fixture/product"}, headers={"Origin": "http://testserver"})
        self.assertEqual(201, response.status_code)
        self.assertEqual("/projects/customer-sync", response.json()["url"])
        self.assertEqual("dotnet", response.json()["project"]["config"]["profile"])
        self.assertEqual("my-model", response.json()["project"]["config"]["model"]["name"])
        self.assertEqual("copilot", response.json()["project"]["config"]["model"]["provider"])
        second = self.client.post("/api/projects", json={"slug": "another-project", "spec": "Spec", "github_repository": "fixture/other"})
        self.assertEqual(201, second.status_code)
        self.assertEqual("dotnet", second.json()["project"]["config"]["profile"])
        self.assertEqual(409, self.client.post("/api/projects", json={"slug": "customer-sync", "spec": "Spec", "github_repository": "fixture/product"}).status_code)

    def test_api_rejects_wrong_content_type_malformed_duplicate_and_nonstring_fields(self):
        response = self.client.post("/api/projects", data={"slug": "example", "spec": "Spec"})
        self.assertEqual(415, response.status_code)
        for body in ('[]', '{"slug":"one","slug":"two","spec":"Spec"}', '{"slug":"example","spec":true}', '{"slug":"example","spec":"Spec","env":"secret"}', '{'):
            response = self.client.post("/api/projects", content=body, headers={"Content-Type": "application/json"})
            self.assertEqual(400, response.status_code, body)
            self.assertIsInstance(response.json()["detail"], str)
        self.assertEqual({}, self.svc.projects)

    def test_body_limit_applies_to_declared_and_streamed_size(self):
        oversized = b'x' * (MAX_JSON_BYTES + 1)
        for content in (oversized, iter((oversized[:100000], oversized[100000:]))):
            response = self.client.post("/api/projects", content=content, headers={"Content-Type": "application/json"})
            self.assertEqual(413, response.status_code)
            self.assertIsInstance(response.json()["detail"], str)
        self.assertEqual({}, self.svc.projects)

    def test_project_names_cannot_escape_root_or_use_symlinks(self):
        for slug in ("../escape", "/tmp/escape", "a/b", "UPPER", "x-", "-x"):
            response = self.client.post("/api/projects", json={"slug": slug, "spec": "Spec", "github_repository": "fixture/product"})
            self.assertEqual(400, response.status_code, slug)
        outside = self.root / "outside"
        outside.mkdir()
        (self.root / "projects" / "linked").symlink_to(outside, target_is_directory=True)
        self.svc.projects["linked"] = {"slug": "linked", "config": {}}
        self.assertEqual(404, self.client.get("/api/projects/linked").status_code)
        self.assertEqual([], self.client.get("/api/projects").json()["projects"])

    def test_bootstrap_and_dashboard_expose_profile_and_run_counts(self):
        bootstrap = self.client.get("/api/bootstrap").json()
        self.assertEqual("dotnet", bootstrap["default_profile"])
        self.assertEqual({"python", "dotnet"}, {p["id"] for p in bootstrap["profiles"]})
        self.assertEqual("copilot", bootstrap["default_provider"])
        self.assertEqual({"copilot", "codex"}, {p["id"] for p in bootstrap["providers"]})
        self.assertIn("normalize_email", bootstrap["demo_task"])
        _, run_id, _ = self.review_run()
        response = self.client.get("/api/projects")
        item = response.json()["projects"][0]
        self.assertEqual((1, 1, 0), (item["run_count"], item["awaiting_input"], item["active_count"]))
        detail = self.client.get("/api/projects/test-project").json()
        self.assertEqual(run_id, detail["runs"][0]["run_id"])

    def test_codex_project_selection_is_exposed_and_used_for_new_runs(self):
        response = self.client.post("/api/projects", json={
            "slug": "chatgpt-project", "spec": "Expected behavior", "provider": "codex", "model": "chosen-codex-model", "github_repository": "fixture/product",
        })
        self.assertEqual(201, response.status_code)
        model = response.json()["project"]["config"]["model"]
        self.assertEqual("codex", model["provider"])
        self.assertEqual("chosen-codex-model", model["name"])
        response = self.client.post("/api/projects/chatgpt-project/runs", json={"task": "Implement the first bounded feature"})
        self.assertEqual(202, response.status_code)
        self.assertTrue(self.svc.finished.wait(timeout=2))
        state = self.svc.runs[("chatgpt-project", response.json()["run_id"])]
        self.assertEqual("codex", state["worker"])
        self.assertEqual("codex", self.client.get("/api/projects").json()["projects"][0]["config"]["model"]["provider"])

    def test_invalid_provider_is_rejected_and_legacy_projects_default_to_copilot(self):
        for provider in ("openai", "api", "", "other"):
            response = self.client.post("/api/projects", json={"slug": "invalid", "spec": "Spec", "provider": provider, "github_repository": "fixture/product"})
            self.assertEqual(400, response.status_code)
        self.assertEqual({}, self.svc.projects)
        self.project()
        del self.svc.projects["test-project"]["config"]["model"]["provider"]
        response = self.client.get("/api/projects/test-project")
        self.assertEqual("copilot", response.json()["project"]["config"]["model"]["provider"])
        self.assertNotIn("provider", self.svc.projects["test-project"]["config"]["model"])
        response = self.client.post("/api/projects/test-project/runs", json={"task": "Implement a legacy project feature"})
        self.assertEqual(202, response.status_code)
        self.assertEqual("copilot", self.svc.runs[("test-project", response.json()["run_id"])]["worker"])

    def test_api_keeps_model_text_as_data_and_never_interpolates_it_into_html(self):
        _, run_id, state = self.review_run()
        payload = '<script>alert("task")</script>'
        state.update(task=payload, diff='</pre><img src=x onerror="bad()">')
        response = self.client.get(f"/api/projects/test-project/runs/{run_id}")
        self.assertEqual("application/json", response.headers["content-type"])
        self.assertEqual(payload, response.json()["state"]["task"])
        self.assertFalse(response.json()["active"])
        self.assertIn("approve", response.json()["allowed_actions"])
        html = self.client.get(f"/projects/test-project/runs/{run_id}").text
        self.assertNotIn(payload, html)
        self.assertNotIn("onerror", html)

    def test_stale_or_nonascii_candidate_cannot_approve_a_different_version(self):
        _, run_id, _ = self.review_run()
        url = f"/api/projects/test-project/runs/{run_id}/actions"
        for candidate in ("old-tree", "", "not-a-tree-ø"):
            response = self.client.post(url, json={"action": "approve", "candidate_tree": candidate})
            self.assertEqual(409, response.status_code)
        self.assertEqual([], self.svc.calls)
        response = self.client.post(url, json={"action": "approve", "candidate_tree": "tree-current"})
        self.assertEqual(202, response.status_code)
        self.assertTrue(self.svc.finished.wait(timeout=2))
        self.assertEqual({"action": "approve", "candidate_tree": "tree-current"}, self.svc.calls[0][2])

    def test_one_active_operation_per_run_and_polling_only_while_active(self):
        _, run_id, _ = self.review_run()
        self.svc.hold = True
        url = f"/api/projects/test-project/runs/{run_id}"
        response = self.client.post(url + "/actions", json={"action": "recheck"})
        self.assertEqual(202, response.status_code)
        self.assertTrue(self.svc.entered.wait(timeout=2))
        state = self.client.get(url).json()
        self.assertTrue(state["active"])
        self.assertEqual([], state["allowed_actions"])
        duplicate = self.client.post(url + "/actions", json={"action": "recheck"})
        self.assertEqual(409, duplicate.status_code)
        self.assertEqual(1, len(self.svc.calls))
        self.svc.release.set()

    def test_cli_active_state_also_blocks_actions_and_is_visible_on_dashboard(self):
        _, run_id, state = self.review_run()
        state["active"] = True
        url = f"/api/projects/test-project/runs/{run_id}"
        result = self.client.get(url).json()
        self.assertTrue(result["active"])
        self.assertEqual([], result["allowed_actions"])
        self.assertEqual(409, self.client.post(url + "/actions", json={"action": "approve", "candidate_tree": "tree-current"}).status_code)
        self.assertEqual(1, self.client.get("/api/projects").json()["projects"][0]["active_count"])
        self.assertEqual([], self.svc.calls)

    def test_clarification_and_blocked_states_have_no_approval_shortcut(self):
        _, run_id, state = self.review_run(status="needs_context", kind="clarification")
        url = f"/api/projects/test-project/runs/{run_id}"
        self.assertEqual(["answer", "reject"], self.client.get(url).json()["allowed_actions"])
        response = self.client.post(url + "/actions", json={"action": "approve", "candidate_tree": "tree-current"})
        self.assertEqual(409, response.status_code)
        state.update(status="blocked", interrupts=[{"kind": "blocked"}])
        self.assertEqual(["changes", "replan", "reject"], self.client.get(url).json()["allowed_actions"])
        self.assertEqual(409, self.client.post(url + "/actions", json={"action": "approve", "candidate_tree": "tree-current"}).status_code)
        self.assertEqual(400, self.client.post(url + "/actions", json={"action": "changes", "text": " "}).status_code)

    def test_clarification_answer_and_start_task_use_json_fields(self):
        _, run_id, _ = self.review_run(status="needs_context", kind="clarification")
        url = f"/api/projects/test-project/runs/{run_id}"
        response = self.client.post(url + "/actions", json={"action": "answer", "text": "  Use CRM contacts.  "})
        self.assertEqual(202, response.status_code)
        self.assertTrue(self.svc.finished.wait(timeout=2))
        self.assertEqual({"action": "answer", "text": "Use CRM contacts."}, self.svc.calls[0][2])
        response = self.client.post("/api/projects/test-project/runs", json={"task": "Implement another bounded change"})
        self.assertEqual(202, response.status_code)
        self.assertTrue(response.json()["url"].endswith(response.json()["run_id"]))

    def test_background_error_is_visible_without_token_or_traceback(self):
        _, run_id, _ = self.review_run()
        token = "gho_" + "a" * 40
        self.svc.failure = RuntimeError("Authentication failed for " + token)
        url = f"/api/projects/test-project/runs/{run_id}"
        self.client.post(url + "/actions", json={"action": "recheck"})
        self.assertTrue(self.svc.finished.wait(timeout=2))
        self.app.state.executor.shutdown(wait=True)
        response = self.client.get(url)
        self.assertIn("Authentication failed", response.json()["error"])
        self.assertNotIn(token, response.text)
        self.assertNotIn("Traceback", response.text)

    def test_service_errors_are_redacted_and_private_config_is_not_exposed(self):
        _, run_id, state = self.review_run()
        token = "gho_" + "z" * 40
        state.update(error="Provider refused " + token, metadata={"error": "Provider refused " + token})
        state["config"].update(env={"secret": "DO_NOT_EXPOSE"}, connection={"token": "DO_NOT_EXPOSE"})
        state["config"]["model"]["api_key"] = "DO_NOT_EXPOSE"
        for url in (f"/api/projects/test-project/runs/{run_id}", "/api/projects/test-project", "/api/projects"):
            response = self.client.get(url)
            self.assertEqual(200, response.status_code)
            self.assertNotIn(token, response.text)
            self.assertNotIn("DO_NOT_EXPOSE", response.text)

    def test_retryable_run_resumes_without_approval_or_new_feedback(self):
        _, run_id, state = self.review_run()
        state.update(status="blocked", interrupts=[], pending=False, error="Worker disconnected", retryable=True)
        url = f"/api/projects/test-project/runs/{run_id}"
        self.assertEqual(["resume"], self.client.get(url).json()["allowed_actions"])
        response = self.client.post(url + "/actions", json={"action": "resume"})
        self.assertEqual(202, response.status_code)
        self.assertTrue(self.svc.finished.wait(timeout=2))
        self.assertIsNone(self.svc.calls[0][2])

    def test_demo_uses_scripted_worker_but_cannot_bypass_pr_only_delivery(self):
        response = self.client.post("/api/demo", json={})
        self.assertEqual(202, response.status_code)
        self.assertTrue(self.svc.finished.wait(timeout=2))
        state = next(iter(self.svc.runs.values()))
        self.assertEqual("demo", state["worker"])
        url = "/api" + response.json()["url"]
        state.update(status="completed", interrupts=[], pending=False, final_commit="abc123")
        self.assertEqual([], self.client.get(url).json()["allowed_actions"])
        response = self.client.post(url + "/actions", json={"action": "integrate"})
        self.assertEqual(409, response.status_code)
        self.assertIn("Direct integration is disabled", response.text)
        self.assertNotIn("integrated_commit", state)
        self.assertEqual([], self.client.get(url).json()["allowed_actions"])

    def test_stale_integration_requests_are_rejected_without_service_access(self):
        _, run_id, state = self.review_run()
        url = f"/api/projects/test-project/runs/{run_id}/actions"
        for status in ("completed", "rejected", "awaiting_review", "developing"):
            with self.subTest(status=status):
                state["status"] = status
                before = copy.deepcopy(self.svc.runs)
                with patch.object(self.svc, "get_run") as read, patch.object(self.svc, "integrate_run") as integrate:
                    result = self.client.post(url, json={"action": "integrate"})
                self.assertEqual(409, result.status_code)
                self.assertIn("pull request targeting product main", result.text)
                read.assert_not_called()
                integrate.assert_not_called()
                self.assertEqual(before, self.svc.runs)
        self.assertEqual([], self.svc.calls)

    def test_delivery_is_consistent_in_detail_view_and_project_list(self):
        _, run_id, state = self.review_run()
        url = f"/api/projects/test-project/runs/{run_id}"
        state.update(status="completed", interrupts=[], pending=False, final_commit="abc123")
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                if legacy:
                    state["metadata"]["integrated_at"] = "2026-11-01T12:00:00Z"
                before = copy.deepcopy(state)
                response = self.client.get(url).json()
                delivery = response["state"]["delivery"]
                self.assertEqual("legacy_integrated" if legacy else "committed_local", delivery["status"])
                self.assertEqual("unverified", delivery["pull_request"])
                self.assertEqual(delivery, response["view"]["run"]["delivery"])
                self.assertEqual(delivery, self.client.get("/api/projects/test-project").json()["runs"][0]["delivery"])
                self.assertEqual([], response["allowed_actions"])
                self.assertEqual(before, state)


if __name__ == "__main__":
    unittest.main()
