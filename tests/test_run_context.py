"""SF-002 offline requirements handoff and durable restart regressions."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from local_factory.agents import CopilotWorker, DemoWorker
from local_factory.codex_worker import CodexWorker
from local_factory.run_context import MAX_CONTEXT_CHARS, answer_record, snapshot
from local_factory.service import execute_run, get_run, setup_project, start_run


RULE = "Preserve the exact reason code CONSENT_REQUIRED even when email is invalid."


class ContextTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.repo = Path(self.temp.name) / "project"
        setup_project(self.repo, "# Email\nStrip and lowercase; reject missing/non-text input.", demo=True)
        self.run = start_run(self.repo, "Implement email normalization", worker="demo")

    def state(self):
        return get_run(self.repo, self.run)

    def test_both_provider_payloads_receive_original_not_summary(self):
        state = self.state()
        state.update(answers=[RULE], context_answers=[answer_record(RULE, ["Which reason wins?"])])
        context = snapshot(state)
        payloads = []
        for cls in (CopilotWorker, CodexWorker):
            worker = cls({})
            worker.run_context = context
            captured = []
            def invoke(phase, worktree, payload):
                captured.append((phase, payload))
                return {"passed": True}
            with patch.object(worker, "_run", side_effect=invoke):
                worker.develop(self.repo, "task", {"summary": "Implement validation"}, [], 1)
                worker.review(self.repo, "task", {"summary": "Implement validation"}, {"passed": True}, "diff")
            for phase, payload in captured:
                self.assertNotIn(RULE, json.dumps(payload["analysis"]))
                self.assertIn(RULE, json.dumps(payload["run_context"]))
                self.assertEqual(payload["run_context"]["revision"], context["revision"])
            payloads.append(captured)
        self.assertEqual(*payloads)

    def test_restart_resume_and_review_receipts(self):
        class Ask(DemoWorker):
            def analyze(self, wt, task, answers):
                if not answers:
                    return {"summary": "Need rule", "plan": [], "acceptance_criteria": [],
                            "questions": ["Which reason wins?"]}
                return super().analyze(wt, task, answers)
        with patch("local_factory.agents.make_worker", return_value=Ask({"demo": True})):
            waiting = execute_run(self.repo, self.run)
        self.assertEqual(waiting["status"], "needs_context")
        # A new interpreter consumes the persisted clarification interrupt and
        # checks context at BOTH stage entry points, before returning any result.
        source = f'''
import json
from pathlib import Path
from unittest.mock import patch
from local_factory.agents import DemoWorker
from local_factory.service import execute_run
class Inspect(DemoWorker):
    def develop(self, *args):
        assert {RULE!r} in json.dumps(self.run_context)
        return super().develop(*args)
    def review(self, *args):
        assert {RULE!r} in json.dumps(self.run_context)
        return super().review(*args)
with patch("local_factory.agents.make_worker", return_value=Inspect({{"demo": True}})):
    s=execute_run(Path({str(self.repo)!r}), {self.run!r}, {{"action":"answer", "text":{RULE!r}}})
print(json.dumps(s))
'''
        result = subprocess.run([sys.executable, "-c", source], capture_output=True, text=True,
                                env=os.environ.copy(), timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        resumed = json.loads(result.stdout)
        self.assertEqual(resumed["status"], "awaiting_review", resumed.get("error"))
        revision = resumed["run_context"]["revision"]
        self.assertEqual(resumed["development"]["context_revision"], revision)
        self.assertEqual(resumed["review"]["context_revision"], revision)
        self.assertEqual(resumed["review"]["development_context_revision"], revision)
        self.assertEqual(self.state()["run_context"], resumed["run_context"])
        self.assertTrue(any(e["data"].get("run_context", {}).get("revision") == revision for e in resumed["activity"]))
        from local_factory.run_view import build_run_view
        view = build_run_view(resumed, project_slug="project", active=False, allowed_actions=["approve", "reject"])
        self.assertIn(revision, json.dumps(view["steps"]))
        self.assertIn(revision, "\n".join(view["review"]["limits"]))

    def test_original_reaches_sdk_prompts_for_both_providers_and_stages(self):
        from test_agents import FakeClient, FakeSession, ToolInvocation
        from test_codex_worker import FakeBackend, write
        state = self.state()
        state.update(answers=[RULE], context_answers=[answer_record(RULE, ["Which reason wins?"])])
        context = snapshot(state)
        for cls in (CopilotWorker, CodexWorker):
            for phase in ("develop", "review"):
                with self.subTest(provider=cls.__name__, phase=phase):
                    worker = cls({"model": {"timeout_seconds": 5}})
                    worker.run_context = context
                    output = {"summary": "Implementation completed"} if phase == "develop" else {
                        "summary": "Reviewed", "passed": True, "findings": []}
                    plan = {"summary": "Abbreviated plan"}
                    def invoke():
                        if phase == "develop":
                            return worker.develop(Path(state["worktree_path"]), "task", plan, [], 1)
                        return worker.review(Path(state["worktree_path"]), "task", plan, {"passed": True}, "diff")
                    if cls is CopilotWorker:
                        def edit(session):
                            tool = next(t for t in session.options["tools"] if t.name == "factory_write_file")
                            tool.handler(ToolInvocation(arguments={"path": "docs/features/implementation.md", "content": "Copilot docs"}))
                        client = FakeClient(FakeSession([output], edit if phase == "develop" else None))
                        with patch("local_factory.agents._client_factory", return_value=client):
                            invoke()
                        prompt = client.session.prompts[0]
                    else:
                        backend = FakeBackend([{"content": json.dumps(output), "actions":
                            [write("docs/features/implementation.md", "Codex docs")] if phase == "develop" else []}])
                        with patch("local_factory.codex_auth.make_client", side_effect=backend.make_client), \
                                patch("local_factory.codex_auth.validate_runtime_config"):
                            invoke()
                        prompt = json.dumps(backend.turn_params[0][1])
                    self.assertIn(RULE, prompt)
                    self.assertIn(context["revision"], prompt)

    def test_legacy_development_checkpoint_resumes_without_fabricated_history(self):
        from local_factory.service import _graph
        state = self.state()
        state.update(answers=[RULE], plan=DemoWorker({"demo": True}).analyze(self.repo, "task", []))
        with _graph(self.repo) as graph:
            graph.update_state({"configurable": {"thread_id": self.run}}, state, as_node="analyze")
        resumed = execute_run(self.repo, self.run)
        self.assertEqual(resumed["status"], "awaiting_review", resumed.get("error"))
        self.assertEqual(resumed["run_context"]["provenance"], "legacy_reconstructed")
        self.assertNotIn("context_revision", resumed["plan"])
        self.assertIn(RULE, json.dumps(resumed["run_context"]))
        self.assertNotIn("criteria", resumed["plan"])
        rechecked = execute_run(self.repo, self.run, {"action": "recheck"})
        self.assertEqual("awaiting_review", rechecked["status"], rechecked.get("error"))
        self.assertNotIn("criteria", rechecked["plan"])
        self.assertEqual([], rechecked["review"]["acceptance"])
        replanned = execute_run(self.repo, self.run, {"action": "replan", "text": "Revisit requirements and establish criterion identities."})
        self.assertEqual("awaiting_review", replanned["status"], replanned.get("error"))
        self.assertTrue(replanned["plan"]["criteria"])
        self.assertTrue(replanned["review"]["acceptance"])

    def test_legacy_reconstruction_and_project_isolation(self):
        state = self.state()
        state.update(answers=[RULE], attempt=1)
        context = snapshot(state)
        self.assertEqual(context["provenance"], "legacy_reconstructed")
        self.assertEqual(context["sources"][-1]["kind"], "legacy_answer")
        self.assertEqual(context["sources"][-1]["questions"], [])
        with self.assertRaisesRegex(ValueError, "different project"):
            snapshot({**state, "repo_path": "other", "run_context": context})
        other = Path(self.temp.name) / "other"
        setup_project(other, "OTHER_PROJECT_SECRET_RULE", demo=True)
        self.assertNotIn("OTHER_PROJECT_SECRET_RULE", json.dumps(context))
        # Revisions are stable snapshots, not an opportunistic reread at Review.
        (Path(state["worktree_path"]) / "docs/project/spec.md").write_text("CHANGED_SPEC")
        self.assertEqual(snapshot({**state, "run_context": context}), context)

    def test_long_original_rule_is_not_a_400_line_excerpt(self):
        state = self.state()
        spec = Path(state["worktree_path"]) / "docs/project/spec.md"
        spec.write_text("line\n" * 500 + RULE)
        context = snapshot(state)
        self.assertIn(RULE, json.dumps(context))
        self.assertFalse(context["needs_context"])
        state["answers"] = ["x" * MAX_CONTEXT_CHARS + RULE]
        bounded = snapshot(state)
        self.assertTrue(bounded["needs_context"])
        self.assertIn("Context withheld", bounded["needs_context"][-1])
        self.assertEqual(bounded["sources"][-1]["content"], state["answers"][0])
        self.assertTrue(bounded["sources"][-1]["digest"])
        self.assertEqual(state["answers"][0][-len(RULE):], RULE)

    def test_missing_host_document_pauses_and_pasted_content_resolves(self):
        reference = r"C:\Users\operator\customer-sync.md"
        run = start_run(self.repo, reference, worker="demo")
        waiting = execute_run(self.repo, run)
        self.assertEqual(waiting["status"], "needs_context", waiting.get("error"))
        self.assertEqual(waiting["attempt"], 0)
        self.assertIn("not ingested", waiting["plan"]["questions"][0])
        resumed = execute_run(self.repo, run, {"action": "answer", "text": f"Content for {reference}:\n{RULE}"})
        self.assertEqual(resumed["status"], "awaiting_review", resumed.get("error"))
        self.assertIn(RULE, json.dumps(resumed["run_context"]))

    def test_repository_reference_and_unsafe_reference(self):
        state = self.state()
        wt = Path(state["worktree_path"])
        (wt / "requirements.md").write_text(RULE)
        state["answers"] = ["[Required rules](requirements.md)"]
        context = snapshot(state)
        self.assertFalse(context["needs_context"])
        self.assertIn(RULE, json.dumps(context))
        state["answers"] = ["[Required rules](../other.md)"]
        self.assertTrue(snapshot(state)["needs_context"])
        state["answers"] = []
        state["task"] = "Update docs/features/implementation.md"
        self.assertFalse(snapshot(state)["needs_context"])

    def test_missing_configured_document_and_empty_paste_stay_explicit(self):
        state = self.state()
        state["config"]["context_paths"].append("missing.md")
        first = snapshot(state)
        self.assertTrue(first["needs_context"])
        state.update(run_context=first, answers=["Content for missing.md:\n"])
        self.assertTrue(snapshot(state)["needs_context"])
        state["answers"] = ["Content for missing.md:\n" + RULE]
        self.assertFalse(snapshot(state)["needs_context"])

    def test_oversize_context_pauses_before_worker_and_retains_original(self):
        from local_factory.service import _graph
        state = self.state()
        original = "x" * MAX_CONTEXT_CHARS + RULE
        state.update(answers=[original], decision="analyze")
        with _graph(self.repo) as graph:
            graph.update_state({"configurable": {"thread_id": self.run}}, state, as_node="clarify")
        with patch("local_factory.agents.make_worker") as worker:
            waiting = execute_run(self.repo, self.run)
            worker.assert_not_called()
        self.assertEqual(waiting["status"], "needs_context", waiting.get("error"))
        self.assertEqual(waiting["answers"], [original])
        self.assertEqual(waiting["attempt"], 0)

    def test_reference_replacement_is_frozen_through_develop_and_review(self):
        reference = "customer-rules.md"
        run = start_run(self.repo, f"Use [required rules]({reference})", worker="demo")
        waiting = execute_run(self.repo, run)
        self.assertEqual(waiting["status"], "needs_context")
        missing = next(r for r in waiting["run_context"]["references"] if r["reference"] == reference)
        self.assertEqual(missing["status"], "unavailable")
        seen = []
        class ConflictingDeveloper(DemoWorker):
            def develop(self, wt, *args):
                seen.append(self.run_context)
                result = super().develop(wt, *args)
                (wt / reference).write_text("CONFLICTING_CANDIDATE_REQUIREMENTS")
                return result

            def review(self, wt, *args):
                seen.append(self.run_context)
                return super().review(wt, *args)

        with patch("local_factory.agents.make_worker", return_value=ConflictingDeveloper({"demo": True})):
            resumed = execute_run(self.repo, run, {"action": "answer", "text": f"Content for {reference}:\n{RULE}"})
        self.assertEqual(resumed["status"], "awaiting_review", resumed.get("error"))
        for context in seen:
            self.assertEqual(context, seen[0])
            self.assertIn(RULE, json.dumps(context))
            self.assertNotIn("CONFLICTING_CANDIDATE_REQUIREMENTS", json.dumps(context))
            resolution = next(r for r in context["references"] if r["reference"] == reference)
            self.assertEqual(resolution["status"], "human_supplied")
            self.assertTrue(resolution["source_digest"])
        restored = get_run(self.repo, run)
        with patch("local_factory.agents.WorkspaceTools.path", side_effect=AssertionError("Must not re-resolve")):
            self.assertEqual(snapshot(restored), restored["run_context"])

    def test_unavailable_reference_never_becomes_candidate_input_on_retry(self):
        state = self.state()
        state["answers"] = ["missing.md"]
        state["run_context"] = snapshot(state)
        (Path(state["worktree_path"]) / "missing.md").write_text("CANDIDATE_ONLY")
        with patch("local_factory.agents.WorkspaceTools.path", side_effect=AssertionError("Must not re-resolve")):
            again = snapshot(state)
        self.assertEqual(again, state["run_context"])
        self.assertTrue(again["needs_context"])
        self.assertNotIn("CANDIDATE_ONLY", json.dumps(again))

    def test_first_reference_manifest_equals_every_repeated_snapshot(self):
        state = self.state()
        (Path(state["worktree_path"]) / "z-rules.md").write_text(RULE)
        (Path(state["worktree_path"]) / "a-rules.md").write_text("Another original rule")
        state["answers"] = ["[Z rules](z-rules.md)", "[A rules](a-rules.md)"]
        first = snapshot(state)
        self.assertFalse(first["needs_context"])
        for _ in range(3):
            state["run_context"] = json.loads(json.dumps(first))
            self.assertEqual(snapshot(state), first)

    def test_question_budget_blocks_handoff_and_keeps_all_original_pairs(self):
        from local_factory.contracts import AnalysisResult
        questions = [f"{i:02d}" + "q" * 5998 for i in range(60)]
        plan = AnalysisResult(summary="Questions", acceptance_criteria=[], plan=[], questions=questions).model_dump()
        class AskLarge(DemoWorker):
            def analyze(self, *args):
                return plan
        with patch("local_factory.agents.make_worker", return_value=AskLarge({"demo": True})):
            waiting = execute_run(self.repo, self.run)
        self.assertEqual(waiting["status"], "needs_context")
        with patch("local_factory.agents.make_worker") as worker:
            paused = execute_run(self.repo, self.run, {"action": "answer", "text": RULE})
            worker.assert_not_called()
        self.assertEqual(paused["status"], "needs_context", paused.get("error"))
        self.assertIn("Context withheld", paused["run_context"]["needs_context"][-1])
        self.assertEqual(paused["context_answers"][0]["questions"], questions)
        self.assertEqual(paused["context_answers"][0]["content"], RULE)
        self.assertEqual(paused["run_context"]["sources"][-1]["questions"], questions)
        self.assertEqual(paused["run_context"]["sources"][-1]["content"], RULE)
        self.assertEqual(snapshot(get_run(self.repo, self.run)), paused["run_context"])

    def test_serialized_budget_counts_all_rounds_and_json_escaping(self):
        state = self.state()
        state["answers"] = ["First answer", "Second answer"]
        state["context_answers"] = [answer_record(a, ['"' * 45000]) for a in state["answers"]]
        context = snapshot(state)
        self.assertTrue(context["needs_context"])
        self.assertIn("Context withheld", context["needs_context"][-1])
        self.assertEqual([s["questions"] for s in context["sources"] if s["kind"] == "clarification"],
                         [r["questions"] for r in state["context_answers"]])

    def test_output_link_can_be_explicitly_disposed_without_ingestion(self):
        reference = "docs/migration.md"
        run = start_run(self.repo, f"Create [migration guide]({reference})", worker="demo")
        waiting = execute_run(self.repo, run)
        self.assertEqual(waiting["status"], "needs_context")
        self.assertIn(f"Not an input: {reference}", "\n".join(waiting["plan"]["questions"]))
        resumed = execute_run(self.repo, run, {"action": "answer", "text": f"Not an input: {reference}"})
        self.assertEqual(resumed["status"], "awaiting_review", resumed.get("error"))
        resolution = next(r for r in resumed["run_context"]["references"] if r["reference"] == reference)
        self.assertEqual(resolution["status"], "not_input")
        self.assertTrue(resolution["source_digest"])
        self.assertFalse(any(s["origin"] == reference for s in resumed["run_context"]["sources"]))
        (Path(resumed["worktree_path"]) / reference).write_text("OUTPUT_NOT_INPUT")
        self.assertEqual(snapshot(get_run(self.repo, run)), resumed["run_context"])

    def test_not_input_cannot_waive_configured_context_or_come_from_task(self):
        state = self.state()
        state["config"]["context_paths"].append("missing.md")
        state["answers"] = ["Not an input: missing.md"]
        context = snapshot(state)
        self.assertTrue(context["needs_context"])
        self.assertEqual(next(r for r in context["references"] if r["reference"] == "missing.md")["status"], "unavailable")
        state = self.state()
        state["task"] = "[Required rules](missing.md)\nNot an input: missing.md"
        self.assertTrue(snapshot(state)["needs_context"])

    def test_older_manifest_without_resolution_records_prefers_pasted_original(self):
        state = self.state()
        state["task"] = "[Required rules](missing.md)"
        state["answers"] = [f"Content for missing.md:\n{RULE}"]
        legacy = snapshot(state)
        legacy.pop("references")
        state["run_context"] = legacy
        (Path(state["worktree_path"]) / "missing.md").write_text("CANDIDATE_ONLY")
        context = snapshot(state)
        self.assertFalse(context["needs_context"])
        self.assertNotIn("CANDIDATE_ONLY", json.dumps(context))
        self.assertEqual(next(r for r in context["references"] if r["reference"] == "missing.md")["status"], "human_supplied")

    def fail_development_then_resume_in_new_process(self, response=None):
        observed = []
        repo, run_id = self.repo, self.run
        class FailingDeveloper(DemoWorker):
            def develop(self, wt, *args):
                # An independent SQLite connection sees the prepared context
                # before even the first partial write or worker result exists.
                persisted = get_run(repo, run_id)["run_context"]
                assert persisted == self.run_context
                assert RULE in json.dumps(persisted)
                observed.append(persisted)
                (wt / "rules.md").write_text("PARTIAL_DEVELOPER_REWRITE")
                raise RuntimeError("Simulated failure after partial writes")
        with patch("local_factory.agents.make_worker", return_value=FailingDeveloper({"demo": True})):
            failed = execute_run(repo, run_id, response)
        # Provider/worker exception text is deliberately not persisted by SF-003;
        # recovery must still retain the original context and partial candidate.
        self.assertIn("Operation failed", failed["error"])
        self.assertNotIn("Simulated failure", failed["error"])
        self.assertTrue(failed["retryable"])
        self.assertEqual(len(observed), 1)
        original = observed[0]
        self.assertEqual(failed["run_context"], original)
        self.assertEqual((Path(failed["worktree_path"]) / "rules.md").read_text(), "PARTIAL_DEVELOPER_REWRITE")
        source = f'''
import json
from pathlib import Path
from unittest.mock import patch
from local_factory.agents import DemoWorker
from local_factory.service import execute_run
class Inspect(DemoWorker):
    def develop(self, *args):
        assert self.run_context["revision"] == {original["revision"]!r}
        assert {RULE!r} in json.dumps(self.run_context)
        assert "PARTIAL_DEVELOPER_REWRITE" not in json.dumps(self.run_context)
        return super().develop(*args)
    def review(self, *args):
        assert self.run_context["revision"] == {original["revision"]!r}
        assert {RULE!r} in json.dumps(self.run_context)
        return super().review(*args)
with patch("local_factory.agents.make_worker", return_value=Inspect({{"demo": True}})):
    state = execute_run(Path({str(repo)!r}), {run_id!r})
print(json.dumps(state))
'''
        process = subprocess.run([sys.executable, "-c", source], capture_output=True, text=True,
                                 env=os.environ.copy(), timeout=60)
        self.assertEqual(process.returncode, 0, process.stderr)
        resumed = json.loads(process.stdout)
        self.assertEqual(resumed["status"], "awaiting_review", resumed.get("error"))
        self.assertEqual(resumed["run_context"], original)
        self.assertEqual(resumed["development"]["context_revision"], original["revision"])
        self.assertEqual(resumed["review"]["context_revision"], original["revision"])
        self.assertFalse(any(e.get("node") == "implement" for e in resumed["activity"]))
        return resumed

    def test_human_changes_capture_new_reference_before_partial_worker_failure(self):
        reviewed = execute_run(self.repo, self.run)
        self.assertEqual(reviewed["status"], "awaiting_review")
        self.assertFalse(any(s["origin"] == "rules.md" for s in reviewed["run_context"]["sources"]))
        (Path(reviewed["worktree_path"]) / "rules.md").write_text(RULE)
        resumed = self.fail_development_then_resume_in_new_process(
            {"action": "changes", "text": "Use [the original rules](rules.md)"})
        self.assertNotEqual(resumed["run_context"]["revision"], reviewed["run_context"]["revision"])
        self.assertEqual(resumed["attempt"], reviewed["attempt"] + 1)

    def test_old_checkpoint_queued_at_develop_captures_before_partial_failure(self):
        from langgraph.checkpoint.sqlite import SqliteSaver
        from langgraph.graph import END, START, StateGraph
        from local_factory.graph import RunState
        state = self.state()
        (Path(state["worktree_path"]) / "rules.md").write_text(RULE)
        state["task"] = "Implement according to [the original rules](rules.md)"
        plan = DemoWorker({"demo": True}).analyze(self.repo, state["task"], [])
        # Produce a real old-topology checkpoint, not a migration built with
        # the new graph. Its queued develop node previously invoked the worker.
        old = StateGraph(RunState)
        old.add_node("analyze", lambda s: {"plan": plan, "status": "developing"})
        old.add_node("develop", lambda s: {})
        old.add_edge(START, "analyze")
        old.add_edge("analyze", "develop")
        old.add_edge("develop", END)
        with SqliteSaver.from_conn_string(str(self.repo / ".factory/state/checkpoints.sqlite")) as saver:
            graph = old.compile(checkpointer=saver, interrupt_before=["develop"])
            config = {"configurable": {"thread_id": self.run}}
            graph.invoke(state, config=config, durability="sync")
            saved = graph.get_state(config)
            self.assertEqual(saved.next, ("develop",))
            self.assertNotIn("run_context", saved.values)
        resumed = self.fail_development_then_resume_in_new_process()
        self.assertEqual(resumed["run_context"]["provenance"], "legacy_reconstructed")
        self.assertNotIn("context_revision", resumed["plan"])


if __name__ == "__main__":
    unittest.main()
