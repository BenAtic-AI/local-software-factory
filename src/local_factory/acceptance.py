"""Controller-owned criterion identities and attributable review evidence.

Command results remain command results: no per-test coverage is inferred.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from .contracts import AcceptanceAssessment


def criteria_for(plan: dict, revision: str) -> list[dict]:
    counts: dict[str, int] = {}
    result = []
    for text in plan.get("acceptance_criteria", []):
        counts[text] = counts.get(text, 0) + 1
        identity = json.dumps([revision, text, counts[text]], ensure_ascii=False)
        result.append({"id": "AC-" + hashlib.sha256(identity.encode()).hexdigest(),
                       "label": text, "requirements_revision": revision})
    return result


def validate_acceptance(review: dict, plan: dict, evaluation: dict, candidate: str,
                        revision: str, worktree: Path) -> list[dict]:
    from .agents import WorkspaceTools

    criteria = plan.get("criteria", [])
    raw = review.get("acceptance", [])
    if not criteria:
        if raw:
            raise ValueError("Acceptance references require recorded criterion identities.")
        return []
    criteria_revision = plan.get("criteria_revision", plan.get("context_revision", ""))
    if criteria != criteria_for(plan, criteria_revision) or criteria_revision != revision:
        raise ValueError("Criterion identities do not match the requirements revision.")
    checks = {c["id"]: c for c in evaluation.get("checks", []) if c.get("id")}
    inspections = review.get("inspections", {})
    known = {c["id"] for c in criteria}
    seen = set()
    result = []
    tools = WorkspaceTools(worktree, writable=False)
    for value in raw:
        item = AcceptanceAssessment.model_validate(value).model_dump(mode="json")
        key = item["criterion_id"]
        if key not in known or key in seen:
            raise ValueError("Unknown or duplicate acceptance criterion reference.")
        seen.add(key)
        resolved = []
        for ref in item["references"]:
            identity = ref["reference"]
            if ref["kind"] == "check":
                if (identity not in checks or evaluation.get("candidate_tree") != candidate
                        or evaluation.get("context_revision") != revision):
                    raise ValueError("Check reference is unknown or belongs to another candidate/context.")
                check = checks[identity]
                resolved.append({**ref, "status": "passed" if check.get("passed") is True else "failed",
                                 "name": check["name"], "scope": "command", "testsExecuted": check.get("tests_executed")})
            else:
                path = tools.path(identity)
                receipt = inspections.get(identity, {})
                if (not isinstance(receipt, dict) or not receipt.get("observedRanges") or not path.is_file()
                        or hashlib.sha256(path.read_bytes()).hexdigest() != receipt.get("digest")):
                    raise ValueError("Inspection reference must identify a file actually read in this review.")
                resolved.append({**ref, "status": "inspected", "scope": "file",
                                 "digest": receipt["digest"], "observedRanges": receipt["observedRanges"],
                                 "fullRead": receipt["fullRead"], "truncated": receipt["truncated"]})
        if item["assessment"] == "satisfied" and not resolved:
            raise ValueError("A satisfied reviewer assessment needs attributable evidence.")
        if item["assessment"] in {"partial", "unverified", "not_satisfied"} and not item["gaps"]:
            raise ValueError("Incomplete assessments must explain their gaps.")
        if item["assessment"] == "manual_verification" and not item["manual_verification"]:
            raise ValueError("Manual verification must describe the required action.")
        item["resolved_references"] = resolved
        result.append(item)
    for criterion in criteria:
        if criterion["id"] not in seen:
            result.append({"criterion_id": criterion["id"], "assessment": "unverified",
                           "rationale": "The reviewer did not assess this criterion.", "references": [],
                           "resolved_references": [], "gaps": ["Missing reviewer assessment."],
                           "manual_verification": []})
    return result
