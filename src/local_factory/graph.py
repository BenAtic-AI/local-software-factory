"""The company's delivery workflow. Agents cannot choose its transitions."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.errors import GraphBubbleUp
from langgraph.types import interrupt

from . import WORKFLOW_VERSION
from .run_context import answer_record, snapshot
from .acceptance import criteria_for, validate_acceptance


# A separate bound prevents concurrent edits from creating an evaluate/review loop
# that never consumes the development-attempt budget.
MAX_CANDIDATE_RECHECKS = 2


class RunState(TypedDict, total=False):
    run_id: str
    repo_path: str
    worktree_path: str
    branch: str
    base_commit: str
    workflow_version: str
    config: dict
    github: dict
    task: str
    worker: str
    attempt: int
    round_attempt: int
    candidate_rechecks: int
    blocked_reason: str
    plan: dict
    answers: list[str]
    run_context: dict
    context_answers: list[dict]
    context_directions: list[dict]
    feedback: list[str]
    development: dict
    evaluation: dict
    review: dict
    review_diff: str
    candidate_tree: str
    approval: dict
    decision: str
    status: str
    error: str
    final_commit: str
    repair: dict
    repair_history: list[dict]
    repair_prepared: bool
    analysis_baseline: dict
    clarification_route: str


def build_graph(checkpointer: Any, on_stage: Callable[[str], None] | None = None,
                diagnostics_sink: Callable[[dict], None] | None = None):
    from .agents import WorkerError, make_worker
    from .diagnostics import error_summary
    from .evaluator import run_checks
    from .workspace import (
        CandidateChangedError,
        assert_policy_unchanged,
        candidate_tree,
        diff_text,
        finalize,
    )

    def mark(stage: str) -> None:
        if on_stage:
            on_stage(stage)

    def check_policy(s: RunState) -> None:
        args = (Path(s["worktree_path"]), s["base_commit"])
        if s["config"].get("policy_storage") == "controller":
            assert_policy_unchanged(*args, s["config"])
        else:
            assert_policy_unchanged(*args)

    def worker(s: RunState, context: dict):
        if s.get("workflow_version") != WORKFLOW_VERSION:
            raise ValueError("This run requires a different workflow version.")
        result = make_worker(s["worker"], s["config"])
        result.run_context = context
        return result

    def feedback(s: RunState, message: str) -> list[str]:
        return [*s.get("feedback", []), message][-8:]

    def repair_receipt(s: RunState) -> dict:
        cycle = s.get("repair")
        return {"repair_id": cycle["id"], "target_sha": cycle["target_sha"]} if cycle else {}

    def check_repair_decision(s: RunState, decision: dict) -> None:
        if s.get("repair") and decision.get("repair_id") != s["repair"]["id"]:
            raise ValueError("This decision refers to an older repair; reload the current repair.")

    def repair_prepare(s: RunState) -> dict:
        mark("developing")  # Reconciliation is part of the existing development stage.
        from .repair_workspace import apply_reconciliation
        cycle = s["repair"]
        destination = cycle.get("return_to", "develop")
        if destination not in {"analyze", "develop"}:
            raise ValueError("Invalid recorded repair entry stage.")
        receipt = cycle["reconciliation"]
        # A checkpoint follows this node before development can edit anything.
        # Crash replay accepts only the exact prior or exact applied tree.
        apply_reconciliation(Path(s["worktree_path"]), s["run_id"], cycle["previous_commit"],
                             receipt["tree"], receipt["previous_tree"], s["config"])
        return {"repair_prepared": True, "status": "analyzing" if destination == "analyze" else "developing", "error": ""}

    def recorded_answers(s: RunState) -> list[dict]:
        records = s.get("context_answers", [])
        return [records[i] if i < len(records) and records[i]["content"] == text
                else answer_record(text, [], "legacy_answer")
                for i, text in enumerate(s.get("answers", []))]

    def candidate_changed(s: RunState, message: str) -> dict:
        wt = Path(s["worktree_path"])
        # A policy edit is not an ordinary candidate revision and remains blocked.
        check_policy(s)
        count = s.get("candidate_rechecks", 0) + 1
        exhausted = count > MAX_CANDIDATE_RECHECKS
        reason = (
            "Candidate kept changing during review or finalization. Automatic recheck "
            "budget exhausted; stop concurrent edits before allowing another attempt."
            if exhausted else ""
        )
        return {
            "candidate_tree": candidate_tree(wt), "candidate_rechecks": count,
            "evaluation": {}, "review": {}, "approval": {}, "review_diff": "",
            "decision": "blocked" if exhausted else "evaluate",
            "status": "blocked" if exhausted else "evaluating", "blocked_reason": reason,
            "feedback": feedback(s, message + " Previous checks, review and approval were invalidated."),
            "error": "",
        }

    def analyze(s: RunState) -> dict:
        mark("analyzing")
        context = snapshot(s)
        if context["needs_context"]:
            return {"run_context": context, "plan": {"summary": "Required context is unavailable.",
                    "acceptance_criteria": [], "plan": [], "questions": context["needs_context"]},
                    "status": "needs_context", "approval": {}, "error": "", "clarification_route": "analyze"}
        plan = worker(s, context).analyze(Path(s["worktree_path"]), s["task"], s.get("answers", []))
        if not isinstance(plan, dict):
            raise ValueError("Analysis must produce a structured plan.")
        for key in ("acceptance_criteria", "plan", "questions"):
            if not isinstance(plan.get(key), list) or any(not isinstance(x, str) for x in plan[key]):
                raise ValueError(f"Analysis requires a list of strings for {key}.")
        if not plan["acceptance_criteria"] and not plan["questions"]:
            raise ValueError("Analysis must define acceptance criteria or ask a blocking question.")
        plan["context_revision"] = context["revision"]
        plan["criteria_revision"] = context["revision"]
        plan["criteria"] = criteria_for(plan, context["revision"])
        baseline = s.get("analysis_baseline")
        if baseline:
            before = list(baseline.get("acceptance_criteria", []))
            after = list(plan["acceptance_criteria"])
            plan["criteria_changes"] = {
                "previous": before, "current": after,
                "added": [item for item in after if item not in before],
                "removed": [item for item in before if item not in after],
                "retained": [item for item in after if item in before],
                "previous_context_revision": baseline.get("context_revision", ""),
                "context_revision": context["revision"],
            }
        return {"run_context": context, "plan": plan, "status": "needs_context" if plan["questions"] else "developing", "error": "",
                "clarification_route": "analyze"}

    def clarify(s: RunState) -> dict:
        mark("needs_context")
        answer = interrupt({"kind": "clarification", "questions": s["plan"]["questions"], "run_id": s["run_id"],
                            **repair_receipt(s)})
        check_repair_decision(s, answer)
        if answer.get("action") == "reject":
            return {"status": "rejected", "decision": "reject"}
        if answer.get("action") != "answer" or not str(answer.get("text", "")).strip():
            raise ValueError("Clarification needs a nonempty answer.")
        records = recorded_answers(s)
        route = s.get("clarification_route", "develop") if s.get("repair") else "analyze"
        return {"answers": [*s.get("answers", []), answer["text"].strip()],
                "context_answers": [*records, answer_record(answer["text"].strip(), s["plan"]["questions"])],
                "decision": route, "status": "developing" if route == "develop" else "analyzing"}

    def develop(s: RunState) -> dict:
        # Keep this entry-point name for old checkpoints queued at develop.
        # Its update must commit before the separate mutable worker node runs.
        context = snapshot(s)
        if context["needs_context"]:
            return {"run_context": context, "plan": {**s["plan"], "questions": context["needs_context"]},
                    "status": "needs_context", "approval": {}, "decision": "clarify", "clarification_route": "develop"}
        plan = s["plan"]
        if plan.get("criteria"):
            # Request Changes retains criterion text, but starts a new requirements
            # revision. Bind NEW identities before workers consume this checkpoint.
            # Preserve the original analysis revision and all prior review receipts.
            plan = {**plan, "criteria_revision": context["revision"],
                    "criteria": criteria_for(plan, context["revision"])}
        return {"run_context": context, "plan": plan, "status": "developing", "decision": "", "error": ""}

    def implement(s: RunState) -> dict:
        mark("developing")
        # Do not resolve references here: retries must use the checkpoint that
        # preceded all partial writes, including runs entering from old state.
        context = s["run_context"]
        if context["needs_context"]:
            raise ValueError("Development requires a prepared, complete context checkpoint.")
        attempt = s.get("attempt", 0) + 1
        round_attempt = s.get("round_attempt", 0) + 1
        if round_attempt > s["config"]["max_attempts"]:
            raise ValueError("Automatic revision limit reached; a human decision is needed.")
        wt = Path(s["worktree_path"])
        check_policy(s)
        developer = worker(s, context)
        if diagnostics_sink is not None and s["worker"] in {"copilot", "codex"}:
            developer.diagnostics_sink = diagnostics_sink
            developer.diagnostics_context = {"run_id": s["run_id"], "provider": s["worker"],
                                             "base_commit": s["base_commit"]}
        try:
            result = developer.develop(wt, s["task"], s["plan"], s.get("feedback", []), attempt)
        except GraphBubbleUp:
            raise  # LangGraph control interrupts are not provider failures.
        except Exception as error:
            # LangGraph checkpoints ERROR writes before the service sees this
            # exception. Never let raw SDK/validation text or its cause escape
            # the mutable Develop node into that durable error channel.
            raise WorkerError(error_summary(error)) from None
        result["context_revision"] = context["revision"]
        result.update(repair_receipt(s))
        check_policy(s)
        tree = candidate_tree(wt)
        return {
            "run_context": context, "decision": "", "attempt": attempt, "round_attempt": round_attempt, "development": result,
            "candidate_tree": tree, "evaluation": {}, "review": {}, "approval": {},
            "review_diff": "", "status": "evaluating", "blocked_reason": "", "error": "",
        }

    def evaluate(s: RunState) -> dict:
        mark("evaluating")
        wt = Path(s["worktree_path"])
        check_policy(s)
        before = candidate_tree(wt)
        # Keep each evaluation's evidence; recheck must not overwrite earlier receipts.
        import uuid
        artifacts = Path(s["repo_path"]) / ".factory" / "runs" / s["run_id"] / "evaluations" / uuid.uuid4().hex[:10]
        resolution_error = ""
        if s.get("repair"):
            from .repair_workspace import assert_resolved
            from .workspace import WorkspaceError
            try:
                assert_resolved(wt)
            except WorkspaceError:
                resolution_error = "Repair resolution check failed. Resolve conflict markers and unmerged entries before evaluation."
        result = ({"passed": False, "summary": resolution_error, "checks": []} if resolution_error
                  else run_checks(wt, s["config"], artifacts))
        after = candidate_tree(wt)
        check_policy(s)
        if before != after:
            result["passed"] = False
            result["summary"] = "Evaluation changed candidate files. Changes must be evaluated again. " + result.get("summary", "")
        doc = wt / "docs" / "features" / "implementation.md"
        if not doc.is_file() or doc.is_symlink():
            result["passed"] = False
            result["summary"] = "Missing docs/features/implementation.md. Include documentation in the candidate. " + result.get("summary", "")
        result["candidate_tree"] = before
        result["context_revision"] = s.get("run_context", {}).get("revision", "")
        result.update(repair_receipt(s))
        for index, check in enumerate(result.get("checks", [])):
            check["id"] = f"{artifacts.name}:{index}:{check['name']}"
        failed = not result.get("passed", False)
        details = "\n\n".join(
            f"{c.get('name', 'check')}: {c.get('summary', '')}"
            for c in result.get("checks", []) if not c.get("passed")
        )[-9000:]
        return {
            "candidate_tree": after, "evaluation": result, "approval": {}, "review": {},
            "status": "developing" if failed else "reviewing",
            "feedback": feedback(s, "Evaluation: " + result.get("summary", "Checks failed.") + "\n" + details) if failed else s.get("feedback", []),
            "error": "",
        }

    def agent_review(s: RunState) -> dict:
        mark("reviewing")
        wt = Path(s["worktree_path"])
        check_policy(s)
        if candidate_tree(wt) != s["evaluation"]["candidate_tree"]:
            return candidate_changed(s, "Candidate changed after evaluation.")
        diff = diff_text(wt, s["base_commit"])
        reason = ""
        cycle = s.get("repair")
        if cycle and (s["candidate_tree"] == cycle["reconciliation"]["previous_tree"] or not diff.strip()):
            from .repair_workspace import repair_parents

            parents = repair_parents(cycle["previous_commit"], cycle["target_sha"], wt)
            if (s["candidate_tree"] == cycle["reconciliation"]["previous_tree"]
                    and parents == [cycle["previous_commit"]]):
                reason = (
                    "There are no new repair changes: the candidate tree is unchanged from the "
                    "previous commit and the target is already incorporated. Any remaining diff "
                    "against the target is existing work, not a new repair. Request changes with "
                    "new direction or reject this repair."
                )
            elif not diff.strip() and parents == [cycle["previous_commit"], cycle["target_sha"]]:
                # This is review evidence, not a fabricated code diff. Finalization
                # independently verifies the exact ordered parents and approved tree.
                diff = (
                    "Ancestry-only reconciliation (not a code diff).\n"
                    "The target-relative diff is empty; there are no file changes compared "
                    "with the target. A two-parent repair commit is required to reconcile ancestry.\n"
                    f"First parent (previous commit): {parents[0]}\n"
                    f"Second parent (target commit): {parents[1]}\n"
                    f"Previous commit tree: {cycle['reconciliation']['previous_tree']}\n"
                    f"Candidate tree (identical to target tree): {s['candidate_tree']}\n"
                    "Evaluate and review this exact tree and reconciliation; human approval is still required."
                )
        if not reason and not diff.strip():
            reason = (
                "There are no candidate changes compared with this run's starting commit. "
                "The requested work may already be implemented. Stop this work item or "
                "provide a different requirement. For a fresh scripted demonstration, "
                "use Run the demo on the dashboard to create a new project."
            )
        if reason:
            return {
                "review": {}, "review_diff": "", "approval": {},
                "decision": "blocked", "status": "blocked", "blocked_reason": reason,
                "feedback": feedback(s, reason), "error": "",
            }
        context = snapshot(s)
        if context["needs_context"]:
            return {"run_context": context, "plan": {**s["plan"], "questions": context["needs_context"]},
                    "review": {}, "approval": {}, "status": "needs_context", "decision": "clarify", "clarification_route": "develop"}
        review = worker(s, context).review(wt, s["task"], s["plan"], s["evaluation"], diff)
        if not isinstance(review, dict) or type(review.get("passed")) is not bool or not isinstance(review.get("findings"), list):
            raise ValueError("Reviewer must return a boolean passed field and structured findings.")
        blocking = any(
            not isinstance(f, dict)
            or f.get("severity", "").lower() in {"blocking", "blocker", "critical", "high"}
            or f.get("blocking") is True
            for f in review["findings"]
        )
        review["passed"] = review["passed"] and not blocking
        review["candidate_tree"] = s["candidate_tree"]
        review["context_revision"] = context["revision"]
        review["development_context_revision"] = s.get("development", {}).get("context_revision", "")
        review.update(repair_receipt(s))
        if candidate_tree(wt) != s["candidate_tree"]:
            return candidate_changed(s, "Candidate changed during review.")
        review["acceptance"] = validate_acceptance(
            review, s["plan"], s["evaluation"], s["candidate_tree"], context["revision"], wt)
        return {
            "run_context": context, "review": review, "review_diff": diff,
            "decision": "",
            "status": "awaiting_review" if review["passed"] else "developing",
            "feedback": s.get("feedback", []) if review["passed"] else feedback(s, "Reviewer: " + str(review)),
            "error": "",
        }

    def human_review(s: RunState) -> dict:
        mark("awaiting_review")
        decision = interrupt({
            "kind": "review", "run_id": s["run_id"], "candidate_tree": s["candidate_tree"],
            "summary": s["review"].get("summary", ""), "evaluation": s["evaluation"].get("summary", ""),
            "actions": ["approve", "changes", "replan", "recheck", "reject"],
            **repair_receipt(s),
        })
        check_repair_decision(s, decision)
        action = decision.get("action")
        if action == "approve":
            if decision.get("candidate_tree") != s["candidate_tree"]:
                raise ValueError("Approval must identify the exact reviewed candidate.")
            if s["config"].get("policy_storage") == "controller":
                from .github_workspace import config_digest

                decision = {**decision, "context_revision": s["run_context"]["revision"],
                            "policy_digest": config_digest(s["config"])}
            decision = {**decision, **repair_receipt(s)}
            return {"approval": decision, "decision": "finalize", "status": "finalizing", "error": ""}
        if action == "reject":
            return {"decision": "reject", "status": "rejected", "approval": {}}
        if action == "recheck":
            return {"decision": "evaluate", "status": "evaluating", "approval": {},
                    "candidate_rechecks": 0, "blocked_reason": "", "error": ""}
        if action not in {"changes", "replan"} or not str(decision.get("text", "")).strip():
            raise ValueError("Request changes with nonempty feedback, or approve/reject the candidate.")
        return {
            "decision": "analyze" if action == "replan" else "develop",
            "analysis_baseline": ({"acceptance_criteria": list(s["plan"].get("acceptance_criteria", [])),
                                   "context_revision": s["plan"].get("criteria_revision", s["plan"].get("context_revision", ""))}
                                  if action == "replan" else s.get("analysis_baseline", {})),
            "status": "analyzing" if action == "replan" else "developing",
            "feedback": feedback(s, "Human feedback: " + decision["text"]),
            "context_directions": [*s.get("context_directions", []), answer_record(decision["text"], [], "human_direction")],
            "answers": [*s.get("answers", []), decision["text"]] if action == "replan" else s.get("answers", []),
            "context_answers": [*recorded_answers(s), answer_record(decision["text"], [], "human_direction")] if action == "replan" else recorded_answers(s),
            "round_attempt": 0, "candidate_rechecks": 0, "blocked_reason": "", "approval": {}, "error": "",
        }

    def blocked(s: RunState) -> dict:
        mark("blocked")
        decision = interrupt({
            "kind": "blocked", "run_id": s["run_id"],
            "reason": s.get("blocked_reason") or "Automatic revision budget exhausted. Review the evidence before allowing another attempt.",
            "feedback": s.get("feedback", [])[-2:], "actions": ["changes", "replan", "reject"],
            **repair_receipt(s),
        })
        check_repair_decision(s, decision)
        action = decision.get("action")
        if action == "reject":
            return {"decision": "reject", "status": "rejected"}
        if action not in {"changes", "replan"} or not str(decision.get("text", "")).strip():
            raise ValueError("A new revision budget needs human feedback, or reject this run.")
        return {
            "decision": "analyze" if action == "replan" else "develop", "round_attempt": 0,
            "analysis_baseline": ({"acceptance_criteria": list(s.get("plan", {}).get("acceptance_criteria", [])),
                                   "context_revision": s.get("plan", {}).get("criteria_revision", s.get("plan", {}).get("context_revision", ""))}
                                  if action == "replan" else s.get("analysis_baseline", {})),
            "candidate_rechecks": 0, "blocked_reason": "", "approval": {},
            "feedback": feedback(s, "Human direction after blocked run: " + decision["text"]),
            "context_directions": [*s.get("context_directions", []), answer_record(decision["text"], [], "human_direction")],
            "answers": [*s.get("answers", []), decision["text"]] if action == "replan" else s.get("answers", []),
            "context_answers": [*recorded_answers(s), answer_record(decision["text"], [], "human_direction")] if action == "replan" else recorded_answers(s),
            "status": "analyzing" if action == "replan" else "developing", "error": "",
        }

    def finish(s: RunState) -> dict:
        mark("finalizing")
        tree = s["candidate_tree"]
        if not s.get("approval") or s["approval"].get("candidate_tree") != tree:
            raise ValueError("An exact-candidate human approval is required.")
        if not s["evaluation"].get("passed") or s["evaluation"].get("candidate_tree") != tree:
            raise ValueError("Passing evaluation does not match the approved candidate.")
        if not s["review"].get("passed") or s["review"].get("candidate_tree") != tree:
            raise ValueError("Passing review does not match the approved candidate.")
        if s.get("repair"):
            for key in ("development", "evaluation", "review", "approval"):
                if any(s.get(key, {}).get(k) != value for k, value in repair_receipt(s).items()):
                    raise ValueError("Fresh repair evidence and approval must identify this repair and target.")
        wt = Path(s["worktree_path"])
        check_policy(s)
        try:
            if s.get("repair"):
                from .repair_workspace import finalize_repair
                cycle = s["repair"]
                commit = finalize_repair(wt, tree, s["run_id"], cycle["id"], s["task"],
                                         cycle["previous_commit"], cycle["target_sha"])
            else:
                commit = finalize(wt, tree, s["run_id"], s["task"])
        except CandidateChangedError:
            return candidate_changed(s, "Candidate changed after human approval.")
        return {"final_commit": commit, "status": "completed", "decision": "completed", "error": ""}

    def after_evaluation(s: RunState) -> str:
        if s["evaluation"].get("passed"):
            return "agent_review"
        return "develop" if s.get("round_attempt", 0) < s["config"]["max_attempts"] else "blocked"

    def after_review(s: RunState) -> str:
        if s.get("decision") in {"evaluate", "blocked", "clarify"}:
            return s["decision"]
        if s["review"].get("passed"):
            return "human_review"
        return "develop" if s.get("round_attempt", 0) < s["config"]["max_attempts"] else "blocked"

    g = StateGraph(RunState)
    for name, function in {
        "repair_prepare": repair_prepare, "analyze": analyze, "clarify": clarify, "develop": develop, "implement": implement, "evaluate": evaluate,
        "agent_review": agent_review, "human_review": human_review, "blocked": blocked, "finalize": finish,
    }.items():
        g.add_node(name, function)
    g.add_conditional_edges(START, lambda s: "repair_prepare" if s.get("repair") else "analyze",
                            {"repair_prepare": "repair_prepare", "analyze": "analyze"})
    g.add_conditional_edges("repair_prepare", lambda s: s["repair"].get("return_to", "develop"),
                            {"analyze": "analyze", "develop": "develop"})
    g.add_conditional_edges("analyze", lambda s: "clarify" if s["plan"]["questions"] else "develop", {"clarify": "clarify", "develop": "develop"})
    g.add_conditional_edges("clarify", lambda s: s["decision"], {"analyze": "analyze", "develop": "develop", "reject": END})
    g.add_conditional_edges("develop", lambda s: "clarify" if s.get("decision") == "clarify" else "implement", {"clarify": "clarify", "implement": "implement"})
    g.add_edge("implement", "evaluate")
    g.add_conditional_edges("evaluate", after_evaluation, {"agent_review": "agent_review", "develop": "develop", "blocked": "blocked"})
    g.add_conditional_edges("agent_review", after_review, {"human_review": "human_review", "develop": "develop", "blocked": "blocked", "evaluate": "evaluate", "clarify": "clarify"})
    g.add_conditional_edges("human_review", lambda s: s["decision"], {"finalize": "finalize", "develop": "develop", "analyze": "analyze", "evaluate": "evaluate", "reject": END})
    g.add_conditional_edges("blocked", lambda s: s["decision"], {"develop": "develop", "analyze": "analyze", "reject": END})
    g.add_conditional_edges("finalize", lambda s: s["decision"], {"completed": END, "evaluate": "evaluate", "blocked": "blocked"})
    return g.compile(checkpointer=checkpointer)
