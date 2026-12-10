"""Guidance delivery and finding labels, not proof of live model classification."""

import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from local_factory.agents import CopilotWorker
from local_factory.codex_worker import CodexWorker
from local_factory.run_view import build_run_view
from local_factory.workspace import setup_repo
from test_agents import FakeClient, FakeSession, ToolInvocation
from test_codex_worker import FakeBackend, write
from test_run_view import ready_state


class ReviewGuidanceTests(unittest.TestCase):
    def test_shared_guidance_reaches_both_provider_stage_requests(self):
        for worker_type in (CopilotWorker, CodexWorker):
            for phase in ("develop", "review"):
                with self.subTest(provider=worker_type.__name__, phase=phase), tempfile.TemporaryDirectory() as directory:
                    root = Path(directory) / "project"
                    setup_repo(root, "Implement the agreed requirement.")
                    worker = worker_type({"model": {"timeout_seconds": 10}})
                    output = {"summary": "Scripted stage result"}
                    if phase == "review":
                        output.update(passed=True, findings=[])

                    def invoke():
                        if phase == "develop":
                            return worker.develop(root, "Task", {"summary": "Plan"}, [], 1)
                        return worker.review(root, "Task", {"summary": "Plan"}, {"passed": True}, "diff")

                    if worker_type is CopilotWorker:
                        def edit(session):
                            tool = next(tool for tool in session.options["tools"] if tool.name == "factory_write_file")
                            tool.handler(ToolInvocation(arguments={"path": "docs/features/implementation.md",
                                                                   "content": "Delivered behavior and verification commands."}))
                        client = FakeClient(FakeSession([output], edit if phase == "develop" else None))
                        with patch("local_factory.agents._client_factory", return_value=client):
                            invoke()
                        prompt = client.session.options["system_message"]["content"]
                    else:
                        backend = FakeBackend([{"content": json.dumps(output), "actions":
                            [write("docs/features/implementation.md", "Delivered behavior and verification commands.")]
                            if phase == "develop" else []}])
                        with patch("local_factory.codex_auth.make_client", side_effect=backend.make_client), \
                                patch("local_factory.codex_auth.validate_runtime_config"):
                            invoke()
                        prompt = backend.thread_params["developerInstructions"]
                    if phase == "develop":
                        self.assertIn("Address each outstanding\nblocking review finding", prompt)
                        self.assertIn("not just\nan acknowledgment", prompt)
                        self.assertIn("Keep current\nrun/build/test outcomes in the factory's evaluation evidence", prompt)
                        self.assertIn("Preserve genuine product\nlimitations", prompt)
                    else:
                        self.assertIn("blocking means correction required before human approval", prompt)
                        self.assertIn("warning means advisory", prompt)
                        self.assertIn("info means information", prompt)
                        self.assertIn("Confidence alone is not evidence", prompt)
                        self.assertIn("require removal of the transient status paragraph", prompt)
                        self.assertIn("do not repeat a historical finding already resolved", prompt)
                        self.assertIn("Do not modify any files", prompt)

    def test_labels_change_neither_recorded_severity_nor_approval_eligibility(self):
        for severity, label, approval in (("blocking", "Correction required", False),
                                          ("warning", "Advisory", True), ("info", "Information", True)):
            with self.subTest(severity=severity):
                state = ready_state()
                state["review"]["findings"] = [{"severity": severity,
                    "message": "Original recorded message", "path": "docs/features/implementation.md"}]
                state["activity"] = [{"id": "review-event", "kind": "stage_completed", "node": "agent_review",
                                      "attempt": 2, "data": {"review": copy.deepcopy(state["review"])}}]
                original = copy.deepcopy(state)
                view = build_run_view(state, project_slug="project", active=False, allowed_actions=["approve"])
                self.assertEqual(original, state)
                self.assertEqual(severity, view["review"]["findings"][0]["severity"])
                self.assertEqual(label, view["review"]["findings"][0]["title"])
                self.assertEqual("Original recorded message", view["review"]["findings"][0]["message"])
                self.assertEqual(approval, view["review"]["approvalAllowed"])
                step = next(step for step in view["steps"] if step["id"] == "agent_review")
                self.assertTrue(any(item["label"] == label for item in step["outputs"]))
                self.assertTrue(any(item["name"] == label for item in view["activity"][0]["evidence"]))


if __name__ == "__main__":
    unittest.main()
