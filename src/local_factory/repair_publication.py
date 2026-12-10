"""Explicit, journaled fast-forward publication to an existing feature PR only."""
from __future__ import annotations

from pathlib import Path
import uuid

from . import publication as p
from .repair_workspace import update_published_branch


def _open(pr: dict, proposal: dict, run_id: str) -> None:
    p._check_pr(pr, proposal, run_id)
    if pr.get("number") != proposal["pr_number"]:
        raise p.PublicationError("The repair must update the original PR only.")
    if pr.get("merged") or pr.get("state") != "open":
        raise p.PublicationError("This PR is merged or closed. No branch update or automatic reopening is permitted.")


def observe_update(record: dict, pr: dict, target: str, branch: str | None) -> dict:
    """Reconcile an interrupted update without ever retrying the remote write."""
    proposal = record["proposal"]
    observed = p._observed(record, pr, target)
    if pr["number"] != proposal["pr_number"]:
        raise p.PublicationError("The observed PR does not match the authorized update.")
    if pr["head_sha"] == proposal["commit"]:
        # A matching head is evidence only with this exact retained write intent.
        intent = record.get("update_intent", {})
        if any(intent.get(key) != proposal.get(key) for key in
               ("repository_id", "repository", "branch", "commit", "expected_head", "pr_number", "repair_id")):
            raise p.PublicationError("The changed head has no matching retained update intent.")
        if branch != proposal["commit"] and not pr.get("merged"):
            raise p.PublicationError("PR and branch observations disagree; refresh again before further action.")
        return {**observed, "branch_commit": proposal["commit"], "published_commit": proposal["commit"],
                "branch_receipt": p._branch_receipt(proposal), "repair_pending": False}
    if pr["head_sha"] == proposal["expected_head"] and (pr.get("merged") or pr.get("state") == "closed"):
        # GitHub may delete the branch on merge. Terminal PR evidence is still
        # valid, but it does not establish integration of the local repair.
        return {**observed, "repair_pending": True, "stale": True,
                "error": "The PR was merged or closed at the previous published commit. The local repair was not integrated; no further update is permitted."}
    if pr["head_sha"] == proposal["expected_head"] and branch == proposal["expected_head"]:
        if record.get("branch_receipt", {}).get("commit") == proposal["commit"]:
            raise p.PublicationError("The confirmed repair was externally rolled back. It will not be republished automatically or adopted as an unapplied update.")
        # The approved repair is still local. Never call the old head an approved repair.
        return {**observed, "status": observed["status"] if pr.get("merged") or pr["state"] == "closed" else "blocked",
                "repair_pending": True, "stale": True,
                "error": "The PR still has the previously published commit. The repair is local; prepare a new proposal and authorize it before another update."}
    raise p.PublicationError("The PR or branch changed outside this repair. No overwrite is permitted.")


def prepare_update(repo: Path, directory: Path, state: dict, binding: dict) -> dict:
    prior = p.read(directory)
    if prior.get("status") in {"publishing", "unknown"}:
        raise p.PublicationError("Refresh the uncertain publication outcome before preparing an update.")
    p.readiness(state, binding, p._facts(state))
    repair = state["repair"]
    if not prior.get("pr") or prior["pr"].get("number") != repair["pr_number"]:
        raise p.PublicationError("Repair publication requires the original retained PR identity.")
    proposal = {"id": uuid.uuid4().hex, "operation": "update", "repair_id": repair["id"],
                "repository": binding["repository"], "repository_id": binding["repository_id"],
                "target_branch": "main", "target_sha": repair["target_sha"], "branch": state["branch"],
                "commit": state["final_commit"], "candidate_tree": state["candidate_tree"],
                "expected_head": repair["expected_head"], "pr_number": repair["pr_number"], "created_at": p.now()}
    old = {**proposal, "commit": proposal["expected_head"]}
    if not p._branch_provenance(prior, old):
        raise p.PublicationError("The previous published branch lacks retained provenance.")
    client = p._client(binding)
    p._target(client, repo, proposal, fetch=True)
    pr = client.get_pull_request(proposal["pr_number"])
    _open(pr, proposal, state["run_id"])
    if pr["head_sha"] != proposal["expected_head"] or client.branch_sha(proposal["branch"]) != proposal["expected_head"]:
        raise p.PublicationError("PR head changed or this repair is already published. Refresh; never overwrite it.")
    if proposal["commit"] == proposal["expected_head"]:
        raise p.PublicationError("There is no new approved repair commit to publish.")
    # Keep historical receipts, but a new proposal never inherits permission.
    return p._save(directory, {"status": "prepared", "proposal": proposal, "pr": pr,
                              "branch_receipt": prior.get("branch_receipt", {}),
                              "push_intent": prior.get("push_intent", {}),
                              # Late completion of an earlier uncertain attempt
                              # remains observable; this grants no new permission.
                              "update_intent": prior.get("update_intent", {}),
                              "branch_commit": proposal["expected_head"], "published_commit": proposal["expected_head"],
                              "observed_at": p.now(), "repair_pending": True, "error": "", "stale": False})


def publish_update(repo: Path, directory: Path, state: dict, binding: dict, authorization_id: str) -> dict:
    record = p.read(directory)
    proposal = record.get("proposal", {})
    repair = state["repair"]
    if not authorization_id or proposal.get("id") != authorization_id or record.get("status") != "prepared":
        raise p.PublicationError("An unconsumed exact update proposal authorization is required. Refresh before retrying.")
    if (proposal.get("operation") != "update" or proposal.get("repair_id") != repair["id"]
            or proposal.get("pr_number") != repair["pr_number"] or proposal.get("expected_head") != repair["expected_head"]
            or proposal.get("commit") != state.get("final_commit") or proposal.get("candidate_tree") != state.get("candidate_tree")
            or proposal.get("target_sha") != state.get("base_commit") or proposal.get("repository_id") != binding["repository_id"]
            or proposal.get("repository") != binding["repository"] or proposal.get("branch") != state["branch"]):
        raise p.PublicationError("The update proposal no longer matches this exact feature repair.")
    p.readiness(state, binding, p._facts(state))
    client = p._client(binding)
    record = {**record, "authorization": {"id": authorization_id, "actor": "local_operator", "authorized_at": p.now(),
                                          "operations": ["update_existing_feature_branch"]}}
    try:
        p._target(client, repo, proposal, fetch=True)
        pr = client.get_pull_request(proposal["pr_number"])
        _open(pr, proposal, state["run_id"])
        if pr["head_sha"] != proposal["expected_head"] or client.branch_sha(proposal["branch"]) != proposal["expected_head"]:
            raise p.PublicationError("The PR head changed after preparation; update authorization is stale.")
        p._target(client, repo, proposal)
        record = p._save(directory, {**record, "status": "publishing", "phase": "update_intent",
                                     "update_intent": {**proposal, "authorized_at": record["authorization"]["authorized_at"]}})
        update_published_branch(repo, proposal["repository"], proposal["branch"], proposal["commit"], proposal["expected_head"])
        pr = client.get_pull_request(proposal["pr_number"])
        p._check_pr(pr, proposal, state["run_id"])
        observed = observe_update(record, pr, client.target_sha(), client.branch_sha(proposal["branch"]))
        return p._save(directory, observed)
    except Exception as error:
        uncertain = record.get("status") == "publishing"
        message = ("PR update outcome is unknown. Refresh publication before any further authorization."
                   if uncertain else str(error) if isinstance(error, p.PublicationError) else
                   "PR update checks failed. No automatic retry was performed.")
        p._save(directory, {**record, "status": "unknown" if uncertain else "blocked", "stale": True, "error": message})
        raise p.PublicationError(message) from None
