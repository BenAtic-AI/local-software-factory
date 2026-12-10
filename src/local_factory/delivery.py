"""Read-only delivery projection for one managed-product feature/run.

Run completion is not delivery. Only persisted, repository-bound host receipts
describe publication or PR state; an absent receipt is not a negative result.
Old direct-integration receipts stay historical. Projection performs no I/O.
"""

from __future__ import annotations


DIRECT_INTEGRATION_BLOCKED = (
    "Direct integration is disabled for managed products. Each work item requires "
    "its own pull request targeting product main, merged by a human on the host. "
    "Local candidate approval does not authorize publication or merge. "
    "GitHub publication and repaired-branch updates require separate explicit authorization. "
    "Return to development is human-initiated for the same open feature PR; legacy recovery is not available."
)


def delivery_state(state: dict) -> dict:
    """Derive from retained receipts only; perform no Git, network, or state writes."""
    metadata = state.get("metadata") or {}
    commit = state.get("final_commit") or ""
    legacy_commit = state.get("integrated_commit") or ""
    legacy_time = metadata.get("integrated_at") or ""
    legacy_event = next((event for event in reversed(state.get("activity") or [])
                         if event.get("kind") == "integrated"), None)
    if legacy_commit or legacy_time or legacy_event:
        status = "legacy_integrated"
        label = "Legacy direct integration recorded"
        detail = ("A historical local integration receipt is retained. This is not evidence of "
                  "a PR merge or verification of the current product main.")
    elif commit:
        status = "committed_local"
        label = "Committed locally — delivery unverified"
        detail = ("A local commit is recorded for this work item. Publication, PR status, and "
                  "integration are unverified; run completion does not establish delivery.")
    elif state.get("status") == "completed":
        status = "unknown"
        label = "Delivery unknown — commit receipt missing"
        detail = "The run is marked completed, but no local commit receipt is available. Delivery cannot be established."
    else:
        status = "not_committed"
        label = "No local commit recorded"
        detail = "This run has no final local commit receipt. Candidate approval and feature delivery are separate."
    result = {
        "status": status, "label": label, "detail": detail,
        "commit": commit, "publication": "unverified", "pull_request": "unverified",
        "integration": "legacy_direct" if status == "legacy_integrated" else "unverified",
        "direct_integration_allowed": False, "policy": DIRECT_INTEGRATION_BLOCKED,
    }
    publication = state.get("publication") or {}
    proposal = publication.get("proposal") or {}
    binding = state.get("github") or {}
    if not proposal or not binding or status == "legacy_integrated":
        return result
    if (proposal.get("repository_id") != binding.get("repository_id")
            or proposal.get("repository") != binding.get("repository")
            or proposal.get("branch") != state.get("branch")):
        return {**result, "status": "publication_unknown", "label": "Publication evidence does not match this feature",
                "detail": "Retained publication records cannot establish delivery of the displayed candidate."}
    repair = state.get("repair") or {}
    pr = publication.get("pr") or {}
    if (repair and pr.get("number") == repair.get("pr_number")
            and (not commit or proposal.get("commit") != commit or pr.get("head_sha") != commit)
            and publication.get("status") not in {"publishing", "unknown"}):
        closed = pr.get("state") == "closed"
        merged = pr.get("merged") is True
        return {**result, "status": "pr_merged" if merged else "pr_closed" if closed else "committed_local" if commit else "not_committed",
                "label": ("PR merged — local repair not integrated" if merged else
                          "PR closed without merge — awaiting human direction" if closed else
                          "Repair committed locally — PR update not published" if commit else
                          "PR open — local repair stopped" if state.get("status") == "rejected" else "PR open — repair in progress"),
                "pull_request": "merged" if merged else "closed" if closed else "open", "integration": "unverified",
                "pr_url": pr.get("url", ""), "observed_at": publication.get("observed_at", ""),
                "detail": "The existing PR observation refers to a previously published commit, not this repair. Fresh checks, review, candidate approval and separate update authorization are required. " + publication.get("error", "")}
    if proposal.get("commit") != commit:
        return {**result, "status": "publication_unknown", "label": "Publication evidence does not match the current candidate",
                "detail": "The current repair has not been verified on GitHub; retained publication receipts are historical."}
    observed = publication.get("observed_at", "")
    receipt_status = publication.get("status")
    if receipt_status in {"publishing", "unknown"}:
        result.update(status="publication_unknown", label="Publication outcome unverified",
                      detail="Refresh GitHub observations before any new publication authorization. Prior receipts are historical; no automatic retry is performed.")
    elif receipt_status == "blocked":
        result.update(status="publication_blocked", label="Publication blocked — human direction needed",
                      detail=publication.get("error") or "Publication readiness could not be established.")
    elif receipt_status == "branch_published":
        result.update(status="branch_published", label="Feature branch published — no PR observed",
                      publication="branch_published", detail="The authorized branch was observed on GitHub. PR creation requires a prepared proposal and explicit authorization.")
    elif receipt_status in {"pr_open", "pr_closed", "pr_merged"} and publication.get("pr"):
        pr = publication["pr"]
        actual = "pr_merged" if pr.get("merged") is True else "pr_closed" if pr.get("state") == "closed" else "pr_open"
        exact = pr.get("head_sha") == commit
        result.update(status=actual, publication="branch_published",
                      pull_request={"pr_open": "open", "pr_closed": "closed", "pr_merged": "merged"}[actual],
                      integration="pr_merged" if actual == "pr_merged" and exact else "unverified",
                      label={"pr_open": "PR open — not merged", "pr_closed": "PR closed without merge — awaiting human direction",
                             "pr_merged": "Integrated through GitHub PR" if exact else "PR merged — approved candidate not verified"}[actual],
                      detail=(f"GitHub observation at {observed or 'an unrecorded time'}. "
                              + ("The current PR head differs from this run's approved commit. " if not exact else "")
                              + ("Target changed after readiness was checked. " if publication.get("target_changed") else "")
                              + "This is a host-state receipt, not a current merge-readiness guarantee. Human decisions and merges remain on GitHub."),
                      pr_url=pr.get("url", ""))
    if observed:
        result["observed_at"] = observed
    return result
