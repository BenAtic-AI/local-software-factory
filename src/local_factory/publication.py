"""Explicit GitHub publication outside the development graph.

Every remote write has a durable intent first. An interrupted write must be
observed before another human authorization; neither reads nor retries publish.
The caller holds the project and run execution locks throughout each operation.
"""

from __future__ import annotations

import json
import re
import sqlite3
import uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from .github_api import GitHubClient, GitHubError, validate_branch
from .github_workspace import config_digest, fetch_main, publish_branch
from .workspace import _git, assert_policy_unchanged


class PublicationError(ValueError):
    pass


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _path(directory: Path) -> Path:
    if not directory.is_dir() or any(p.is_symlink() for p in (directory, *directory.parents)):
        raise PublicationError("Publication storage must be an existing local run directory.")
    path = directory / "publication.sqlite"
    if path.is_symlink():
        raise PublicationError("Publication storage cannot be a symbolic link.")
    return path


def read(directory: Path) -> dict:
    path = _path(directory)
    if not path.exists():
        return {}
    # A read never creates/migrates a journal or resumes a remote operation.
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        # A first writer can have created the file but not its schema yet (or
        # crashed there). No intent could be durable in an empty database.
        # Only this initialization state is harmless; corruption or foreign
        # schemas still raise rather than silently discarding delivery evidence.
        if not db.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall():
            return {}
        row = db.execute("SELECT record FROM publication_events ORDER BY sequence DESC LIMIT 1").fetchone()
    return json.loads(row[0]) if row else {}


def _save(directory: Path, record: dict) -> dict:
    with closing(sqlite3.connect(_path(directory))) as db, db:
        db.execute("PRAGMA synchronous=FULL")
        db.execute("CREATE TABLE IF NOT EXISTS publication_events (sequence INTEGER PRIMARY KEY, recorded_at TEXT NOT NULL, record TEXT NOT NULL)")
        db.execute("INSERT INTO publication_events(recorded_at, record) VALUES (?, ?)",
                   (now(), json.dumps(record, sort_keys=True)))
    return record


def readiness(state: dict, binding: dict, facts: dict) -> None:
    """Fail closed on missing/legacy evidence, drift, foreign branches or parents."""
    tree, commit, base = (state.get(key, "") for key in ("candidate_tree", "final_commit", "base_commit"))
    if any(not re.fullmatch(r"[a-f0-9]{40}", value) for value in (tree, commit, base)):
        raise PublicationError("A recorded exact candidate, local commit, and GitHub baseline are required.")
    if state.get("status") != "completed" or state.get("active") or state.get("pending"):
        raise PublicationError("Only a completed, inactive local run can be published.")
    if state.get("candidate_valid") is not True:
        raise PublicationError("The working candidate is changed or unverifiable. Publication is blocked.")
    run_binding = state.get("github") or {}
    if any(run_binding.get(key) != binding.get(key) for key in ("repository", "repository_id", "target_branch", "policy_digest")):
        raise PublicationError("This run does not match the current repository and policy binding.")
    if run_binding.get("verified_target") != base or binding.get("target_branch") != "main":
        raise PublicationError("The run lacks a verified remote main baseline. Legacy recovery is not implemented.")
    digest = config_digest(state.get("config", {}))
    revision = state.get("run_context", {}).get("revision", "")
    if not revision or digest != binding.get("policy_digest"):
        raise PublicationError("Requirements or controller policy identity is missing or changed.")
    for key in ("evaluation", "review"):
        receipt = state.get(key, {})
        if receipt.get("passed") is not True or receipt.get("candidate_tree") != tree or receipt.get("context_revision") != revision:
            raise PublicationError("Fresh passing evaluation and independent review must identify this candidate and context.")
    checks = state["evaluation"].get("checks", [])
    if not checks or any(check.get("passed") is not True for check in checks) or not any(
            type(check.get("tests_executed")) is int and check["tests_executed"] > 0 for check in checks):
        raise PublicationError("Publication requires passing checks with a nonzero recorded test count.")
    findings = state["review"].get("findings")
    if not isinstance(findings, list) or any(not isinstance(f, dict) or f.get("severity") == "blocking" for f in findings):
        raise PublicationError("The independent review has missing findings or required corrections.")
    if state.get("development", {}).get("context_revision") != revision or state["review"].get("development_context_revision") != revision:
        raise PublicationError("Implementation and review requirements revisions differ.")
    approval = state.get("approval", {})
    if (approval.get("action") != "approve" or approval.get("candidate_tree") != tree
            or approval.get("context_revision") != revision or approval.get("policy_digest") != digest):
        raise PublicationError("Exact-candidate human approval must include this context and controller policy.")
    repair = state.get("repair")
    if repair:
        if (not re.fullmatch(r"[a-f0-9]{32}", repair.get("id", ""))
                or any(not re.fullmatch(r"[a-f0-9]{40}", repair.get(key, ""))
                       for key in ("previous_commit", "target_sha", "expected_head"))
                or repair["target_sha"] != base or facts.get("published_ancestor") is not True):
            raise PublicationError("Repair ancestry or checked target is unverified.")
        for key in ("development", "evaluation", "review", "approval"):
            if (state.get(key, {}).get("repair_id") != repair["id"]
                    or state[key].get("target_sha") != base):
                raise PublicationError("Repair requires fresh development, checks, review and approval for this round and target.")
    branch = f"factory/{state['run_id']}"
    validate_branch(branch)
    if state.get("branch") != branch or facts.get("branch") != branch or facts.get("head") != commit:
        raise PublicationError("The feature branch no longer identifies the approved local commit.")
    parents = [base]
    if repair:
        parents = [repair["previous_commit"]]
        if facts.get("target_ancestor_of_previous") is not True:
            parents.append(base)
    if facts.get("tree") != tree or facts.get("parents") != parents:
        raise PublicationError("Final commit tree or parent differs from the isolated approved candidate.")
    if facts.get("reserved_paths"):
        raise PublicationError("Factory-local state must not be included in a published commit.")


def _facts(state: dict) -> dict:
    wt = Path(state["worktree_path"])
    commit = state.get("final_commit", "")
    if not re.fullmatch(r"[a-f0-9]{40}", commit):
        raise PublicationError("No valid final commit is recorded.")
    assert_policy_unchanged(wt, state["base_commit"], state["config"])
    names = _git(wt, "ls-tree", "-r", "--name-only", commit).splitlines()
    facts = {"branch": _git(wt, "symbolic-ref", "--short", "HEAD"),
            "head": _git(wt, "rev-parse", "HEAD"), "tree": _git(wt, "rev-parse", commit + "^{tree}"),
            "parents": _git(wt, "show", "-s", "--format=%P", commit).split(),
            "reserved_paths": any(name == ".factory" or name.startswith(".factory/") for name in names)}
    if state.get("repair"):
        repair = state["repair"]
        for key in ("previous_commit", "target_sha", "expected_head"):
            if not re.fullmatch(r"[a-f0-9]{40}", repair.get(key, "")):
                raise PublicationError("Invalid repair ancestry identity.")
        facts["target_ancestor_of_previous"] = _git(wt, "merge-base", repair["previous_commit"], repair["target_sha"]) == repair["target_sha"]
        facts["published_ancestor"] = _git(wt, "merge-base", repair["expected_head"], repair["previous_commit"]) == repair["expected_head"]
    return facts


def _client(binding: dict) -> GitHubClient:
    client = GitHubClient(binding["repository"])
    info = client.repository_info()
    if any(info.get(key) != binding.get(key) for key in ("repository_id", "repository", "target_branch")):
        raise PublicationError("GitHub repository identity changed. Rebinding requires human direction.")
    return client


def _target(client: GitHubClient, repo: Path, proposal: dict, *, fetch: bool = False) -> None:
    target = client.target_sha()
    if target != proposal["target_sha"]:
        raise PublicationError("GitHub main advanced or changed. Publication readiness is stale; reconciliation and fresh evidence are required. No automatic repair is available yet.")
    if fetch and fetch_main(repo, proposal["repository"]) != target:
        raise PublicationError("GitHub main changed during verification. Prepare again after reconciling the feature.")


def _check_pr(pr: dict, proposal: dict, run_id: str) -> None:
    if (pr.get("repository_id") != proposal["repository_id"] or pr.get("repository") != proposal["repository"]
            or pr.get("head_branch") != proposal["branch"] or pr.get("base_branch") != "main"
            or pr.get("factory_run") != run_id):
        raise PublicationError("The PR does not belong to this repository-bound feature. Human direction is required.")


def _find(client: GitHubClient, proposal: dict, run_id: str) -> dict | None:
    prs = client.find_pull_requests(proposal["branch"])
    if len(prs) > 1:
        raise PublicationError("Multiple PRs were found for the feature branch; choose a resolution on GitHub.")
    if not prs:
        return None
    pr = client.get_pull_request(prs[0]["number"])
    _check_pr(pr, proposal, run_id)
    return pr


def _observed(record: dict, pr: dict, target: str) -> dict:
    proposal = record["proposal"]
    changed = pr["head_sha"] != proposal["commit"]
    drift = target != proposal["target_sha"]
    status = "pr_merged" if pr["merged"] else "pr_closed" if pr["state"] == "closed" else "pr_open"
    return {**record, "status": status, "phase": "observed", "pr": pr, "observed_at": now(),
            "stale": changed or drift, "candidate_changed": changed, "target_changed": drift,
            "error": ("The PR head changed outside this approval; its current candidate is not approved by this run. " if changed else "")
                     + ("Target main changed; this is not a current merge-readiness assessment." if drift and not pr["merged"] else "")}


def _branch_provenance(record: dict, proposal: dict) -> bool:
    # Authorization is permission, not evidence that a push was attempted.
    # Keep a confirmed receipt independently of later proposal/consent changes.
    keys = ("repository_id", "repository", "branch", "commit")
    # A confirmed head supersedes earlier intents. Otherwise an external rollback
    # could be misclassified as our old push still awaiting completion.
    receipt = record.get("branch_receipt") or record.get("push_intent") or {}
    return all(receipt.get(key) == proposal[key] for key in keys)


def _branch_receipt(proposal: dict) -> dict:
    return {**{key: proposal[key] for key in ("repository_id", "repository", "branch", "commit")}, "observed_at": now()}


def prepare(repo: Path, directory: Path, state: dict, binding: dict) -> dict:
    if state.get("repair"):
        from .repair_publication import prepare_update
        return prepare_update(repo, directory, state, binding)
    prior = read(directory)
    if prior.get("status") in {"publishing", "unknown"}:
        raise PublicationError("Publication outcome is uncertain. Refresh GitHub observations before preparing or authorizing again.")
    if prior.get("pr"):
        raise PublicationError("This feature already has a PR. Refresh its status or explicitly return it to development.")
    readiness(state, binding, _facts(state))
    proposal = {"id": uuid.uuid4().hex, "repository": binding["repository"], "repository_id": binding["repository_id"],
                "target_branch": "main", "target_sha": state["base_commit"], "branch": state["branch"],
                "commit": state["final_commit"], "candidate_tree": state["candidate_tree"], "created_at": now()}
    client = _client(binding)
    _target(client, repo, proposal, fetch=True)
    branch = client.branch_sha(proposal["branch"])
    if branch is not None and (branch != proposal["commit"] or not _branch_provenance(prior, proposal)):
        raise PublicationError("The remote feature branch already exists without a matching publication receipt. It will not be overwritten.")
    pr = _find(client, proposal, state["run_id"])
    if pr:
        raise PublicationError("A PR already exists for this feature. Refresh its status instead of creating another.")
    return _save(directory, {"status": "prepared", "proposal": proposal,
                             "branch_commit": prior.get("branch_commit", ""),
                             "branch_receipt": prior.get("branch_receipt", {}), "push_intent": prior.get("push_intent", {}),
                             "error": "", "stale": False})


def publish(repo: Path, directory: Path, state: dict, binding: dict, authorization_id: str) -> dict:
    if state.get("repair"):
        from .repair_publication import publish_update
        return publish_update(repo, directory, state, binding, authorization_id)
    record = read(directory)
    proposal = record.get("proposal", {})
    if not authorization_id or authorization_id != proposal.get("id"):
        raise PublicationError("Publication authorization refers to an older or missing proposal. Prepare and inspect the exact destination again.")
    if record.get("status") != "prepared":
        raise PublicationError("This authorization has already been consumed or is unavailable. Refresh the remote outcome; no operation was retried.")
    if (proposal.get("commit") != state.get("final_commit") or proposal.get("candidate_tree") != state.get("candidate_tree")
            or proposal.get("target_sha") != state.get("base_commit") or proposal.get("repository_id") != binding.get("repository_id")):
        raise PublicationError("The approved candidate or destination changed after preparation.")
    readiness(state, binding, _facts(state))
    client = _client(binding)
    record = {**record, "authorization": {"id": authorization_id, "actor": "local_operator", "authorized_at": now(),
                                          "operations": ["publish_feature_branch", "open_pull_request"]}}
    try:
        _target(client, repo, proposal, fetch=True)
        existing = _find(client, proposal, state["run_id"])
        if existing:
            # Observation is not a new permission to modify/reopen an existing PR.
            return _save(directory, _observed(record, existing, client.target_sha()))
        branch = client.branch_sha(proposal["branch"])
        if branch is not None and (branch != proposal["commit"] or not _branch_provenance(record, proposal)):
            raise PublicationError("Remote feature branch differs or has no authorized receipt. No overwrite is permitted.")
        if branch is None:
            _target(client, repo, proposal)
            record = _save(directory, {**record, "status": "publishing", "phase": "push_intent",
                                       "push_intent": {**proposal, "authorized_at": record["authorization"]["authorized_at"]}})
            publish_branch(repo, proposal["repository"], proposal["branch"], proposal["commit"])
            if client.branch_sha(proposal["branch"]) != proposal["commit"]:
                raise PublicationError("Branch publication outcome is unknown; refresh before further action.")
            record = _save(directory, {**record, "status": "branch_published", "phase": "push_observed", "branch_commit": proposal["commit"],
                                       "branch_receipt": _branch_receipt(proposal)})
        _target(client, repo, proposal)
        if client.branch_sha(proposal["branch"]) != proposal["commit"]:
            raise PublicationError("Remote feature branch changed before PR creation. Fresh human direction is required.")
        record = _save(directory, {**record, "status": "publishing", "phase": "pr_intent"})
        body = (f"<!-- factory-run:{state['run_id']} -->\n\n"
                f"Factory feature `{state['run_id']}`\n\nApproved commit: `{proposal['commit']}`\n"
                f"Candidate tree: `{proposal['candidate_tree']}`\nChecked main: `{proposal['target_sha']}`\n\n"
                "Local evaluation, independent review, and human candidate approval are recorded. "
                "These are not GitHub check results or authorization to merge. A human must merge on GitHub.")
        title = " ".join(state.get("task", "Feature").split())[:200] or "Factory feature"
        pr = client.create_pull_request(proposal["branch"], title, body)
        _check_pr(pr, proposal, state["run_id"])
        # Observe once more: GitHub target checking and PR creation are not atomic.
        record = _save(directory, _observed(record, pr, client.target_sha()))
        return record
    except Exception as error:
        # Intent survives even an exception whose outcome cannot be determined.
        # Never serialize provider/git exception text (it may contain credentials).
        uncertain = record.get("status") == "publishing"
        message = ("Remote publication outcome is unknown. Refresh GitHub status before any new authorization."
                   if uncertain else str(error) if isinstance(error, PublicationError) else
                   "GitHub publication checks failed or access is unavailable. No automatic retry was performed.")
        _save(directory, {**record, "status": "unknown" if uncertain else "blocked", "error": message, "stale": True})
        raise PublicationError(message) from None


def refresh(repo: Path, directory: Path, state: dict, binding: dict) -> dict:
    record = read(directory)
    proposal = record.get("proposal")
    if not proposal:
        raise PublicationError("No publication proposal has been recorded for this run.")
    try:
        if (proposal["repository_id"] != binding["repository_id"] or proposal["repository"] != binding["repository"]
                or proposal["branch"] != f"factory/{state['run_id']}"):
            raise PublicationError("Publication destination no longer matches this feature's binding.")
        client = _client(binding)
        pr = client.get_pull_request(record["pr"]["number"]) if record.get("pr") else _find(client, proposal, state["run_id"])
        target = client.target_sha()
        if pr:
            _check_pr(pr, proposal, state["run_id"])
            if proposal.get("operation") == "update":
                from .repair_publication import observe_update
                return _save(directory, observe_update(record, pr, target, client.branch_sha(proposal["branch"])))
            return _save(directory, _observed(record, pr, target))
        branch = client.branch_sha(proposal["branch"])
        if branch is not None and branch != proposal["commit"]:
            raise PublicationError("Remote feature branch differs from the authorized commit; it will not be overwritten.")
        if branch is not None and not _branch_provenance(record, proposal):
            raise PublicationError("A remote branch exists without this feature's retained push intent or confirmed receipt.")
        return _save(directory, {**record, "status": "branch_published" if branch else "blocked",
                                 "phase": "observed", "branch_commit": branch or "", "observed_at": now(),
                                 "branch_receipt": _branch_receipt(proposal) if branch else {},
                                 "stale": target != proposal["target_sha"],
                                 "error": "No PR was observed. Preparing a new proposal and explicit authorization are required before any further remote writes."})
    except Exception:
        return _save(directory, {**record, "status": "unknown", "stale": True,
                                 "error": "GitHub observation is incomplete or inconsistent. Retained receipts are historical; no write or retry was performed."})
