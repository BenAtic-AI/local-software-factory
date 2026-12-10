"""Presentation of persisted workflow evidence, independent of agents and UI.

The view never advances a graph or infers test success from an empty result.
Future review templates can add structured content without teaching agents how
the browser renders it. Until then, absent business context remains absent.
"""

from __future__ import annotations

from datetime import datetime, timezone
import re
from typing import Any

from .delivery import delivery_state


_STEPS = [
    ("analyze", "Analyze", "Translate the request into a plan and acceptance criteria.", "Analysis agent"),
    ("develop", "Develop", "Implement the bounded change, tests, and its documentation.", "Development agent"),
    ("evaluate", "Evaluate", "Run the configured checks against the actual candidate files.", "Evaluation runner"),
    ("agent_review", "Agent review", "Inspect the evaluated candidate and report findings.", "Review agent"),
    ("human_review", "Human review", "Understand the problem, changes, and evidence before deciding.", "Human reviewer"),
    ("commit", "Commit", "Record the exact approved candidate on its isolated working branch.", "Workflow service"),
]
_NODES = {"clarify": "analyze", "blocked": "human_review", "finalize": "commit", "repair_prepare": "develop"}
_STAGES = {
    "queued": "analyze", "analyzing": "analyze", "needs_context": "analyze",
    "developing": "develop", "evaluating": "evaluate", "reviewing": "agent_review",
    "awaiting_review": "human_review", "blocked": "human_review", "finalizing": "commit",
}
_TITLES = {step: title for step, title, _, _ in _STEPS}
_STATUS_LABELS = {"pending": "Pending", "running": "Running", "completed": "Completed",
                  "failed": "Failed", "waiting": "Waiting for approval", "stopped": "Stopped"}


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _list(value: Any) -> list:
    return value if isinstance(value, list) else []


def _strings(value: Any) -> list[str]:
    return [item for item in _list(value) if isinstance(item, str) and item.strip()]


def _integer(value: Any) -> int:
    return max(0, value) if type(value) is int else 0


def _date(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(_text(value).replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _elapsed(start: Any, end: Any) -> str:
    first, last = _date(start), _date(end)
    if first is None or last is None:
        return "—"
    seconds = max(0, int((last - first).total_seconds()))
    hours, rest = divmod(seconds, 3600)
    minutes, seconds = divmod(rest, 60)
    return f"{hours:d}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes:02d}:{seconds:02d}"


def _evidence(evaluation: Any) -> list[dict]:
    checks = []
    for raw in _list(_dict(evaluation).get("checks")):
        check = _dict(raw)
        passed = check.get("passed")
        checks.append({
            "name": _text(check.get("name")) or "Unnamed check",
            "status": "passed" if passed is True else "failed" if passed is False else "not_run",
            "summary": _text(check.get("summary")), "command": _strings(check.get("argv")),
            "output": _text(check.get("log_excerpt")),
            "testsExecuted": check.get("tests_executed") if type(check.get("tests_executed")) is int else None,
            "durationSeconds": check.get("duration_seconds") if type(check.get("duration_seconds")) in {int, float} else None,
        })
    return checks


def _findings(review: dict) -> list[dict]:
    findings = []
    for index, value in enumerate(_list(review.get("findings"))):
        item = _dict(value)
        severity = item.get("severity")
        # Unexpected records cannot silently become nonblocking notes.
        if severity not in {"blocking", "warning", "info"}:
            severity = "blocking"
        findings.append({
            "id": f"finding-{index + 1}", "severity": severity,
            "title": "Correction required" if severity == "blocking" else "Advisory" if severity == "warning" else "Information",
            "message": _text(item.get("message")) or "The review returned an unrecognized finding. Inspect the original result before approval.",
            "path": _text(item.get("path")),
        })
    return findings


def _review_evidence(review: dict, *, candidate: str) -> dict:
    findings = _findings(review)
    matches = bool(candidate) and review.get("candidate_tree") == candidate
    complete = type(review.get("passed")) is bool and isinstance(review.get("findings"), list)
    status = "not_run"
    summary = "Agent review has not completed for this candidate."
    if complete and matches:
        status = "passed" if review.get("passed") is True and not any(f["severity"] == "blocking" for f in findings) else "failed"
        summary = _text(review.get("summary"))
    elif review and not matches:
        summary = "The recorded agent review belongs to another candidate. A matching review is required."
    return {"name": "Agent review", "status": status, "summary": summary, "command": [],
            "output": "\n".join(f["message"] + (f" ({f['path']})" if f["path"] else "") for f in findings),
            "testsExecuted": None, "durationSeconds": None}


def _files(diff: str) -> tuple[list[dict], bool]:
    truncated = "[Diff truncated" in diff
    chunks = re.split(r"(?m)(?=^diff --git )", diff)
    files = []
    for chunk in chunks:
        if not chunk.startswith("diff --git "):
            continue
        lines = chunk.rstrip().splitlines()
        old_path = next((line[4:] for line in lines if line.startswith("--- ")), "")
        new_path = next((line[4:] for line in lines if line.startswith("+++ ")), "")
        path = new_path if new_path and new_path != "/dev/null" else old_path
        if not path:
            # Binary/mode-only changes have no ---/+++ lines. Keep the raw header
            # when a quoted/unusual Git path cannot be decoded unambiguously.
            match = re.match(r"diff --git a/(.*?) b/(.*)$", lines[0])
            path = match.group(2) if match else lines[0][11:]
        elif path.startswith(("a/", "b/")):
            path = path[2:]
        binary = any(line.startswith("Binary files ") or line == "GIT binary patch" for line in lines)
        incomplete = "[Diff truncated" in chunk
        status = "added" if "new file mode " in chunk else "deleted" if "deleted file mode " in chunk else "renamed" if "rename to " in chunk else "modified"
        additions = deletions = 0
        in_hunk = False
        for line in lines:
            if line.startswith("@@ "):
                in_hunk = True
            elif in_hunk:
                # A code line beginning ++ is encoded as +++ inside a hunk.
                # Only the file header before a hunk is metadata.
                additions += line.startswith("+")
                deletions += line.startswith("-")
        files.append({
            "path": path, "status": status,
            "additions": None if binary or incomplete else additions,
            "deletions": None if binary or incomplete else deletions,
            "diff": chunk.rstrip(),
        })
    return files, truncated


def _activity(raw_events: Any, *, active: bool = False, run_id: str = "") -> list[dict]:
    from .diagnostics import public_diagnostic

    # Incremental durable snapshots share an invocation identity. Display only
    # its latest retained snapshot, never an invented completed tool operation.
    raw_events = _list(raw_events)
    latest: dict[str, int] = {}
    diagnostics: dict[int, dict] = {}
    for index, raw in enumerate(raw_events):
        event = _dict(raw)
        if event.get("kind") != "development_diagnostic":
            continue
        diagnostic = public_diagnostic(_dict(event.get("data")).get("diagnostic"))
        if diagnostic is not None and diagnostic["run_id"] == run_id:
            diagnostics[index] = diagnostic
            latest[diagnostic["invocation_id"]] = index
    last_invocation = max(latest.values(), default=-1)
    events = []
    for index, raw in enumerate(raw_events):
        event = _dict(raw)
        data = _dict(event.get("data"))
        node = _text(event.get("node"))
        step = _NODES.get(node, node) if node else _STAGES.get(event.get("stage"), "")
        if step not in _TITLES:
            continue
        kind = _text(event.get("kind")) or "legacy"
        diagnostic = diagnostics.get(index)
        if kind == "development_diagnostic":
            if diagnostic is None or latest[diagnostic["invocation_id"]] != index:
                continue
            later_boundary = any(
                _dict(item).get("kind") in {"stage_started", "stage_completed", "error"}
                for item in raw_events[index + 1:]
            )
            if diagnostic["status"] == "running" and (not active or index != last_invocation or later_boundary):
                diagnostic = {**diagnostic, "status": "interrupted",
                              "summary": "No terminal receipt was recorded for this invocation. " + diagnostic["summary"],
                              "next_action": "Inspect retained tool receipts and candidate files before retrying. Pending tool outcomes are unknown."}
        title = _TITLES[step]
        summary = ""
        status = "pending"
        evidence = _evidence(data.get("evaluation"))
        receipt_candidate = _text(event.get("candidate_tree"))
        if node == "evaluate":
            receipt_candidate = _text(_dict(data.get("evaluation")).get("candidate_tree")) or receipt_candidate
        elif node == "agent_review":
            receipt_candidate = _text(_dict(data.get("review")).get("candidate_tree")) or receipt_candidate
        if diagnostic is not None:
            status = {"running": "running", "completed": "completed"}.get(diagnostic["status"], "failed")
            title = "Develop · invocation " + diagnostic["status"]
            summary = diagnostic["summary"]
            receipt_candidate = diagnostic["candidate_after"]
        elif kind == "legacy":
            title += " · recorded stage"
            summary = "This older run retained the stage entry only. Its detailed result and attempt were not recorded in this event."
        elif kind == "created":
            title, summary = "Run created", "The requested work item was saved and queued."
        elif kind == "repair_requested":
            cycle = _dict(data.get("repair"))
            destination = "Analyze" if cycle.get("return_to") == "analyze" else "development"
            title = f"Return to {destination} · round {_integer(cycle.get('number'))}"
            summary = (f"Human-requested repair {_text(cycle.get('id'))} on the same PR #{_integer(cycle.get('pr_number'))}: "
                       + _text(cycle.get("reason")) + ". Previous evidence is historical; no publication was authorized.")
        elif kind == "stage_started":
            waiting = event.get("stage") in {"awaiting_review", "needs_context", "blocked"}
            status = "waiting" if waiting else "running"
            title += " · " + ("waiting for direction" if event.get("stage") == "blocked" else "waiting for input" if event.get("stage") == "needs_context" else "waiting for approval" if waiting else "started")
            summary = "The workflow is paused for an explicit human decision." if waiting else "This step started. Its completed result will be recorded separately."
        elif kind == "decision_submitted":
            title, summary = "Decision submitted", _text(data.get("text")) or f"Action: {_text(data.get('action'))}. Execution will validate this request before recording its result."
        elif kind == "error":
            status, title, summary = "failed", title + " · interrupted", _text(data.get("error"))
        elif kind == "integrated":
            status, title, summary = "completed", "Legacy direct integration recorded", f"Historical local integration of commit {_text(data.get('final_commit'))}; no PR merge provenance is recorded."
        elif kind == "stage_completed":
            status = "completed"
            if node == "repair_prepare":
                title = "Repair reconciliation applied"
                summary = (f"Pinned reconciliation candidate applied for repair {_text(event.get('repair_id'))}. "
                           "Development, evaluation, review and human approval are still required. No remote branch was updated.")
            elif node == "analyze":
                summary = _text(_dict(data.get("plan")).get("summary"))
                title += " · plan recorded"
            elif node == "develop":
                summary = _text(_dict(data.get("development")).get("summary"))
                title += " · candidate prepared"
            elif node == "evaluate":
                evaluation = _dict(data.get("evaluation"))
                status = "completed" if evaluation.get("passed") is True else "failed"
                summary = _text(evaluation.get("summary"))
                title += " · " + ("checks passed" if status == "completed" else "checks failed")
            elif node == "agent_review":
                review = _dict(data.get("review"))
                status = "completed" if review.get("passed") is True else "failed" if review.get("passed") is False else "pending"
                summary = _text(review.get("summary")) or "The candidate changed; its earlier evidence was invalidated."
                title += " · " + ("review passed" if status == "completed" else "changes needed" if status == "failed" else "recheck required")
                for finding in _findings(review):
                    evidence.append({"name": finding["title"], "status": "failed" if finding["severity"] == "blocking" else "not_run",
                                     "summary": finding["message"], "command": [], "output": finding["path"], "testsExecuted": None, "durationSeconds": None})
            elif node == "finalize":
                commit = _text(data.get("final_commit"))
                status = "completed" if commit else "pending"
                title = "Approved candidate committed" if commit else "Candidate requires recheck"
                summary = f"Local commit {commit} records the approved candidate." if commit else "The candidate changed before finalization; approval and evidence were invalidated."
            else:
                decision = _text(data.get("decision"))
                status = "stopped" if decision == "reject" else "completed"
                title = "Candidate approved" if data.get("approval") else "Work item stopped" if decision == "reject" else "Human direction recorded"
                feedback = _strings(data.get("feedback")) or _strings(data.get("answers"))
                summary = "The exact reviewed candidate was approved. Its local commit is a separate workflow step." if data.get("approval") else feedback[-1] if feedback else "The workflow recorded the decision and selected the next step."
        events.append({
            "id": "diagnostic-" + diagnostic["invocation_id"] if diagnostic else _text(event.get("id")) or f"event-{index}", "stepId": step, "kind": kind,
            "attempt": diagnostic["attempt"] if diagnostic else _integer(event.get("attempt")), "status": status, "title": title,
            "summary": summary, "detail": summary, "time": _text(event.get("time")),
            "candidate": receipt_candidate, "evidence": evidence, "legacy": kind == "legacy",
            "repairId": _text(event.get("repair_id")),
            **({"diagnostic": diagnostic} if diagnostic else {}),
        })
    return events


def _attempt_record(event: dict) -> dict:
    return {key: event[key] for key in (
        "id", "attempt", "status", "title", "summary", "time", "candidate", "evidence", "legacy", "diagnostic", "repairId",
    ) if key in event}


def _readiness(state: dict, active: bool, allowed: list[str], error: str) -> tuple[str, str, bool]:
    candidate = _text(state.get("candidate_tree"))
    evaluation, review = _dict(state.get("evaluation")), _dict(state.get("review"))
    checks = _list(evaluation.get("checks"))
    findings = _findings(review)
    matching = bool(candidate) and evaluation.get("candidate_tree") == candidate and review.get("candidate_tree") == candidate
    repair = _dict(state.get("repair"))
    if repair:
        matching = matching and all(receipt.get("repair_id") == repair.get("id") and receipt.get("target_sha") == repair.get("target_sha")
                                    for receipt in (evaluation, review, _dict(state.get("development"))))
    required = {_text(_dict(command).get("name")) for command in _list(_dict(state.get("config")).get("commands"))}
    recorded = {_text(_dict(check).get("name")) for check in checks}
    checked = bool(checks) and all(_dict(check).get("passed") is True for check in checks) and required.issubset(recorded)
    clear = evaluation.get("passed") is True and checked and review.get("passed") is True and isinstance(review.get("findings"), list) and not any(f["severity"] == "blocking" for f in findings)
    approved = _dict(state.get("approval")).get("candidate_tree") == candidate and bool(candidate)
    if repair:
        approved = approved and _dict(state.get("approval")).get("repair_id") == repair.get("id") and _dict(state.get("approval")).get("target_sha") == repair.get("target_sha")
    if approved and matching and clear and state.get("status") in {"completed", "finalizing"}:
        return "approved", "The human decision is recorded for this exact candidate. Its evidence remains available with the approval receipt.", False
    if state.get("status") == "rejected":
        return "pending", "This work item was stopped by a human decision. Its recorded evidence remains available, but this run cannot be approved or resumed. Start a new work item to continue.", False
    if active or state.get("status") in {"queued", "created", "analyzing", "needs_context", "developing", "evaluating", "reviewing", "finalizing"}:
        return "pending", "The current development cycle is not ready for approval. Earlier results, if shown, belong to their recorded candidate and attempt.", False
    if state.get("candidate_valid") is False:
        return "incomplete", _text(state.get("candidate_error")) or "Working files changed after review. Recheck them before approving.", False
    if "candidate_valid" in state and candidate and state.get("candidate_valid") is not True:
        return "incomplete", _text(state.get("candidate_error")) or "The current candidate could not be verified. Restore its worktree and recheck before approving.", False
    if evaluation.get("passed") is False or review.get("passed") is False or any(f["severity"] == "blocking" for f in findings):
        return "blocked", "A failed check or blocking review result remains. Inspect the evidence and provide focused feedback before another attempt.", False
    if error:
        return "incomplete", "The workflow stopped before it could establish a review-ready candidate. Resolve the reported error and resume the saved run.", False
    if not candidate or not matching or not clear:
        return "incomplete", "Required evidence is missing or belongs to a different candidate. No findings does not establish a clean review; complete evaluation and agent review first.", False
    if "approve" in allowed and state.get("pending") and any(_dict(i).get("kind") == "review" for i in _list(state.get("interrupts"))):
        return "ready", "The required checks and agent review passed for this candidate. Confirm that the intended behavior and scope satisfy the request before authorizing its local commit.", True
    return "pending", "This run is not currently waiting for an approval decision. The recorded evidence remains available for inspection.", False


def _acceptance(state: dict) -> list[dict]:
    plan, review = _dict(state.get("plan")), _dict(state.get("review"))
    revision = _text(plan.get("criteria_revision", plan.get("context_revision")))
    criteria = _list(plan.get("criteria"))
    if not criteria:
        return [{"id": f"AC-{i + 1}", "label": label, "status": "not_mapped",
                 "evidence": "No per-criterion verification mapping was recorded. The check results are shown separately.",
                 "requirementsRevision": "", "assessment": "unverified", "rationale": "",
                 "references": [], "gaps": ["No recorded criterion mapping (legacy)."], "manualVerification": []}
                for i, label in enumerate(_strings(plan.get("acceptance_criteria")))]
    matching = (bool(state.get("candidate_tree")) and review.get("candidate_tree") == state.get("candidate_tree")
                and bool(revision) and review.get("context_revision") == revision
                and _dict(state.get("run_context")).get("revision") == revision)
    assessments = {_dict(a).get("criterion_id"): _dict(a) for a in _list(review.get("acceptance"))} if matching else {}
    result = []
    for criterion in criteria:
        item = assessments.get(criterion["id"], {})
        assessment = item.get("assessment", "unverified")
        rationale = item.get("rationale", "No matching reviewer assessment for this candidate and requirements revision.")
        result.append({"id": criterion["id"], "label": criterion["label"],
                       "requirementsRevision": criterion["requirements_revision"],
                       "status": "reviewed" if assessment == "satisfied" else assessment,
                       "assessment": assessment, "rationale": rationale, "evidence": rationale,
                       "references": item.get("resolved_references", []),
                       "gaps": item.get("gaps", ["Missing or stale reviewer assessment."]),
                       "manualVerification": item.get("manual_verification", [])})
    return result


def build_run_view(state: dict, *, project_slug: str, active: bool,
                   allowed_actions: list[str], error: str = "") -> dict:
    """Return the versioned Flow DTO from real receipts, with no workflow writes."""
    plan = _dict(state.get("plan"))
    development = _dict(state.get("development"))
    evaluation = _dict(state.get("evaluation"))
    review = _dict(state.get("review"))
    config = _dict(state.get("config"))
    metadata = _dict(state.get("metadata"))
    candidate = _text(state.get("candidate_tree"))
    status = _text(state.get("status")) or "created"
    error = error or _text(state.get("error"))
    activity = _activity(state.get("activity"), active=active and status == "developing",
                         run_id=_text(state.get("run_id")))
    repair_id = _text(_dict(state.get("repair")).get("id"))
    current_activity = [event for event in activity if event.get("repairId", "") == repair_id]
    development_diagnostics = [event["diagnostic"] for event in activity if "diagnostic" in event]
    last_develop_start = max((i for i, item in enumerate(current_activity)
                              if item["stepId"] == "develop" and item["kind"] == "stage_started"), default=-1)
    last_diagnostic = max((i for i, item in enumerate(current_activity) if "diagnostic" in item), default=-1)
    current_diagnostic = (current_activity[last_diagnostic]["diagnostic"]
                          if last_diagnostic >= 0 and last_diagnostic > last_develop_start else None)
    iteration = _integer(state.get("attempt"))
    round_attempt = _integer(state.get("round_attempt"))
    if active and status == "developing":
        # A node's work starts before its updated attempt counter is checkpointed.
        # The start receipt identifies the active attempt without changing state.
        started = next((event for event in reversed(current_activity) if event["stepId"] == "develop" and event["kind"] == "stage_started"), None)
        in_progress = max(iteration, started["attempt"]) if started else iteration + 1
        if in_progress > iteration:
            round_attempt += 1
        iteration = in_progress
    elif error and _STAGES.get(metadata.get("active_stage"), _STAGES.get(status)) == "develop":
        # A failed invocation did not commit the graph's next attempt counter.
        # Display its recorded number without changing state or retry budgets.
        failed_attempt = (current_diagnostic["attempt"] if current_diagnostic else
                          current_activity[last_develop_start]["attempt"] if last_develop_start >= 0 else iteration)
        if failed_attempt > iteration:
            round_attempt += 1
        iteration = max(iteration, failed_attempt)
    readiness, decision_reason, approval_allowed = _readiness(state, active, allowed_actions, error)
    active_step = _STAGES.get(status) if status not in {"completed", "rejected"} else None
    if repair_id and status == "queued":
        active_step = "analyze" if _dict(state.get("repair")).get("return_to") == "analyze" else "develop"
    current_checks = _evidence(evaluation)
    findings = _findings(review)
    agent_check = _review_evidence(review, candidate=candidate)
    evaluation_matches = bool(candidate) and evaluation.get("candidate_tree") == candidate
    if current_checks and not evaluation_matches:
        tested = _text(evaluation.get("candidate_tree")) or "an unrecorded candidate"
        for check in current_checks:
            prior_status = check["status"]
            check["status"] = "not_run"
            check["summary"] = f"Not verified for the displayed candidate. The recorded {prior_status} result applies to {tested}. " + check["summary"]
    states = {
        "analyze": "completed" if plan and not _list(plan.get("questions")) else "pending",
        "develop": "completed" if development and candidate else "pending",
        "evaluate": ("completed" if evaluation.get("passed") is True and current_checks and all(c["status"] == "passed" for c in current_checks) else "failed" if evaluation.get("passed") is False else "pending") if evaluation_matches else "pending",
        "agent_review": "completed" if agent_check["status"] == "passed" else "failed" if agent_check["status"] == "failed" else "pending",
        "human_review": "completed" if readiness == "approved" else "pending",
        "commit": "completed" if state.get("final_commit") else "pending",
    }
    if active_step and (active or status in {"queued", "created", "analyzing", "developing", "evaluating", "reviewing", "finalizing"}):
        index = [item[0] for item in _STEPS].index(active_step)
        for step, *_ in _STEPS[index + 1:]:
            states[step] = "pending"
        states[active_step] = "running" if active else "pending"
    if status in {"needs_context", "awaiting_review"} and not active:
        states[active_step] = "waiting"
    if status == "blocked":
        failed_events = [event for event in current_activity if event["status"] == "failed"]
        failing = failed_events[-1]["stepId"] if failed_events else "evaluate" if evaluation.get("passed") is False else "agent_review" if review.get("passed") is False else _STAGES.get(metadata.get("active_stage"), "human_review")
        states[failing] = "failed"
        active_step = failing
        if any(action in allowed_actions for action in ("changes", "replan")):
            states["human_review"] = "waiting"
    if status == "rejected":
        states["human_review"] = "stopped"
    if error and active_step:
        states[active_step] = "failed"

    delivery = delivery_state(state)
    summaries = {
        "analyze": _text(plan.get("summary")) or "The request has not produced an analysis yet.",
        "develop": _text(development.get("summary")) or "No implementation result is recorded yet.",
        "evaluate": _text(evaluation.get("summary")) or "No completed checks are recorded for this candidate.",
        "agent_review": _text(review.get("summary")) or "Agent review has not established findings for this candidate.",
        "human_review": decision_reason,
        "commit": delivery["label"] + ". " + delivery["detail"],
    }
    outputs = {
        "analyze": [{"label": "Acceptance criteria", "detail": item} for item in _strings(plan.get("acceptance_criteria"))],
        "develop": [{"label": "Implementation summary", "detail": _text(development.get("summary"))}] if development else [],
        "evaluate": [{"label": check["name"], "detail": check["summary"]} for check in current_checks],
        "agent_review": [{"label": item["title"], "detail": item["message"]} for item in findings],
        "human_review": [{"label": "Decision scope", "detail": decision_reason}],
        "commit": [{"label": "Local commit", "detail": _text(state.get("final_commit"))}] if state.get("final_commit") else [],
    }
    outputs["commit"].append({"label": "Delivery policy", "detail": delivery["policy"]})
    criteria_changes = _dict(plan.get("criteria_changes"))
    criteria_summary = ""
    if criteria_changes:
        added, removed = _strings(criteria_changes.get("added")), _strings(criteria_changes.get("removed"))
        outputs["analyze"].extend({"label": "Added acceptance criterion", "detail": item} for item in added)
        outputs["analyze"].extend({"label": "Removed acceptance criterion", "detail": item} for item in removed)
        criteria_summary = ("\n\nAcceptance criteria changes after requested re-analysis: "
                            + ("\n".join([*("Added: " + item for item in added), *("Removed: " + item for item in removed)])
                               if added or removed else "No criterion text changed.")
                            + " Previous criteria remain in the recorded history; fresh evidence is required.")
    if states["develop"] == "failed":
        summaries["develop"] = error or "Development failed; inspect the recorded failure and retained history."
        if current_diagnostic and current_diagnostic["status"] in {"failed", "interrupted"}:
            summaries["develop"] = current_diagnostic["summary"]
    if not development_diagnostics:
        outputs["develop"].append({"label": "Provider/tool diagnostics", "detail":
                                   "Not recorded for this run's retained history (legacy, scripted, or not yet invoked). Missing diagnostics do not establish that no tools ran."})
    for step, receipt in (("analyze", plan), ("develop", development), ("agent_review", review)):
        outputs[step].append({"label": "Requirements context revision", "detail":
                              _text(receipt.get("context_revision")) or "Not recorded for this stage (legacy or not run)."})
    context = _dict(state.get("run_context"))
    if context:
        outputs["analyze"].extend({"label": "Context source", "detail":
                                   f"{_text(item.get('kind'))}: {_text(item.get('origin'))} · SHA256 {_text(item.get('digest'))}"}
                                  for item in map(_dict, _list(context.get("sources"))))
    tool_names = {"analyze": ["Repository context"], "develop": ["Repository file tools"],
                  "evaluate": [_text(_dict(item).get("name")) for item in _list(config.get("commands"))],
                  "agent_review": ["Repository context", "Evaluated diff"], "human_review": ["Review brief"], "commit": ["Git commit"]}
    steps = []
    for step_id, title, purpose, role in _STEPS:
        stage_events = [event for event in activity if event["stepId"] == step_id]
        attempts = [_attempt_record(event) for event in stage_events]
        relevant = [event for event in stage_events if event["attempt"] == iteration and not event["legacy"] and event.get("repairId", "") == repair_id]
        duration = ""
        complete = next((event for event in reversed(relevant) if event["kind"] == "stage_completed"), None)
        if complete and states[step_id] not in {"running", "pending"}:
            begin = next((event for event in reversed(relevant[:relevant.index(complete)]) if event["kind"] == "stage_started"), None)
            if begin:
                duration = _elapsed(begin["time"], complete["time"])
        highlights = _strings(plan.get("questions")) if step_id == "analyze" and status == "needs_context" else _strings(plan.get("plan")) if step_id == "analyze" else []
        evidence = current_checks if step_id == "evaluate" else [*current_checks, agent_check] if step_id == "human_review" else []
        if step_id == "agent_review" and review:
            evidence = [agent_check]
        earlier = (active or readiness == "pending") and states[step_id] == "pending" and bool(evidence)
        summary = summaries[step_id]
        if earlier:
            summary = "Earlier candidate evidence; this step has not completed in the current cycle. " + summary
        label = "Needs your input" if step_id == "analyze" and states[step_id] == "waiting" else "Needs direction" if step_id == "human_review" and status == "blocked" and states[step_id] == "waiting" else _STATUS_LABELS[states[step_id]]
        steps.append({"id": step_id, "title": title, "purpose": purpose, "role": role,
                      "status": states[step_id], "statusLabel": label, "summary": summary, "duration": duration,
                      "tools": tool_names[step_id], "highlights": highlights, "outputs": outputs[step_id],
                      "evidence": evidence, "attempts": attempts,
                      **({"diagnostics": development_diagnostics,
                          "currentDiagnosticId": current_diagnostic["invocation_id"] if current_diagnostic else None}
                         if step_id == "develop" else {})})

    active_edge = None
    if active and active_step:
        completed_events = [event for event in current_activity if event["kind"] == "stage_completed"]
        previous = completed_events[-1]["stepId"] if completed_events else None
        active_edge = {("analyze", "develop"): "a_d", ("develop", "evaluate"): "d_e",
                       ("evaluate", "agent_review"): "e_r", ("agent_review", "human_review"): "r_h",
                       ("human_review", "commit"): "h_c", ("evaluate", "develop"): "e_d",
                       ("agent_review", "develop"): "r_d", ("human_review", "develop"): "h_d",
                       ("human_review", "analyze"): "h_a"}.get((previous, active_step))
    # The brief labels its candidate_tree; a changed working diff must never
    # replace that candidate's saved review artifact under the same label.
    diff = _text(state.get("review_diff")) or _text(state.get("diff"))
    if not diff and state.get("candidate_valid") is True:
        diff = _text(state.get("current_diff"))
    files, diff_truncated = _files(diff)
    limits = ["Criterion assessments are reviewer judgments, not automated test outcomes. Supporting command passes do not establish per-test coverage; file inspection may cover only an excerpt. Review all gaps and manual verification actions."]
    limits.extend(_strings(context.get("needs_context")))
    if not review.get("context_revision"):
        limits.append("Requirements context revision was not recorded for this review; no historical revision is inferred.")
    else:
        limits.append("Review requirements revision: " + _text(review.get("context_revision")) +
                      "; implementation requirements revision: " + (_text(review.get("development_context_revision")) or "not recorded (legacy)"))
    if context.get("provenance") == "legacy_reconstructed":
        limits.append("Context reconstructed from retained legacy state and accessible repository documents; this does not establish what earlier stages received.")
    if readiness == "pending" and (current_checks or findings):
        if status != "rejected":
            limits.append("The workflow is still progressing. Evidence shown here may describe the previous candidate or attempt; it is not a current approval package.")
    if current_checks and not evaluation_matches:
        limits.append("The evaluation receipt belongs to a different candidate. Its output is retained for inspection, but it does not verify the displayed candidate.")
    if not diff:
        limits.append("No candidate diff has been recorded for display yet.")
    if diff_truncated:
        limits.append("The diff is truncated. Inspect the complete local worktree before deciding; displayed line totals may be incomplete.")
    if any(event["legacy"] for event in activity):
        limits.append("This run includes older stage-only events. Detailed results and attempt identities were not retained for those entries.")
    if state.get("activity_truncated"):
        limits.append("The activity view shows a bounded tail of the retained journal. Earlier events remain in the run's local events.jsonl file.")
    if state.get("candidate_error"):
        limits.append(_text(state["candidate_error"]))
    approval_record = None
    if readiness == "approved":
        commit = _text(state.get("final_commit"))
        approval_record = {"label": "Human approval recorded", "candidate": candidate, "commit": commit,
                           "detail": f"Candidate {candidate} was approved. " + (f"Local commit {commit} records that version." if commit else "Its local commit is being created.")}
    model = _dict(config.get("model"))
    provider_id = _text(state.get("worker")) or _text(model.get("provider")) or "copilot"
    provider = {"demo": "Scripted demo", "copilot": "GitHub Copilot", "codex": "ChatGPT (Codex)"}.get(provider_id, provider_id)
    created, updated = _text(metadata.get("created_at")), _text(metadata.get("updated_at"))
    end = datetime.now(timezone.utc).isoformat() if active else updated
    history = [_attempt_record(event) for event in activity
               if event["kind"] in {"stage_completed", "decision_submitted", "error", "integrated", "legacy", "development_diagnostic", "repair_requested"}]
    return {
        "schemaVersion": 1,
        "run": {"id": _text(state.get("run_id")), "project": project_slug, "title": _text(state.get("task")) or "Untitled work item",
                "cycle": "Feature delivery", "profile": {"dotnet": "C# / .NET", "python": "Python"}.get(config.get("profile"), _text(config.get("profile"))),
                "provider": provider, "branch": _text(state.get("branch")), "candidate": candidate,
                "iteration": iteration, "roundAttempt": round_attempt,
                "maxAttempts": _integer(config.get("max_attempts")), "status": status, "elapsed": _elapsed(created, end),
                "createdAt": created, "updatedAt": updated, "finalCommit": _text(state.get("final_commit")),
                # Inspect delivery.integration to distinguish old local receipts from PR evidence.
                "integrated": delivery["integration"] in {"legacy_direct", "pr_merged"}, "delivery": delivery},
        "activeStep": active_step, "activeEdge": active_edge, "steps": steps, "activity": activity,
        "activityTruncated": bool(state.get("activity_truncated")),
        "review": {"readiness": readiness, "title": "Review the candidate", "summary": _text(review.get("summary")) or decision_reason,
                   "decisionReason": decision_reason, "approvalAllowed": approval_allowed,
                    "problem": {"request": _text(state.get("task")), "analysis": _text(plan.get("summary")) + criteria_summary},
                   "changes": [_text(development.get("summary"))] if development.get("summary") else [],
                   "acceptance": _acceptance(state),
                   "files": files, "diff": diff, "diffTruncated": diff_truncated,
                   "checks": [*current_checks, agent_check],
                   "findings": findings, "history": history, "limits": limits, "diagram": None,
                   "approvalRecord": approval_record},
    }
