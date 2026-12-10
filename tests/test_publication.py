"""Offline publication contracts; only metadata-only SQLite journals are real."""

from __future__ import annotations

import copy
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from local_factory import publication
from local_factory.delivery import delivery_state
from local_factory.github_api import GitHubError
from local_factory.github_workspace import config_digest


RUN = "012345abcdef"
BRANCH = f"factory/{RUN}"
BASE = "a" * 40
COMMIT = "b" * 40
TREE = "c" * 40
OTHER = "d" * 40
REVISION = "requirements-revision-1"


def bound_candidate():
    config = {"checks": [{"name": "unit", "command": "unused-test-command"}]}
    digest = config_digest(config)
    binding = {"repository": "Owner/Product", "repository_id": 42,
               "target_branch": "main", "policy_digest": digest}
    state = {
        "run_id": RUN, "branch": BRANCH, "status": "completed",
        "active": False, "pending": [], "candidate_valid": True,
        "base_commit": BASE, "final_commit": COMMIT, "candidate_tree": TREE,
        "config": config, "github": {**binding, "verified_target": BASE},
        "run_context": {"revision": REVISION},
        "development": {"context_revision": REVISION},
        "evaluation": {"passed": True, "candidate_tree": TREE,
                       "context_revision": REVISION,
                       "checks": [{"passed": True, "tests_executed": 3}]},
        "review": {"passed": True, "candidate_tree": TREE,
                   "context_revision": REVISION,
                   "development_context_revision": REVISION, "findings": []},
        "approval": {"action": "approve", "candidate_tree": TREE,
                     "context_revision": REVISION, "policy_digest": digest},
        "task": "Publish  the\nreviewed feature",
    }
    facts = {"branch": BRANCH, "head": COMMIT, "tree": TREE,
             "parents": [BASE], "reserved_paths": False}
    return state, binding, facts


def own_pr(**changes):
    return {"number": 7, "url": "https://github.com/Owner/Product/pull/7",
            "repository": "Owner/Product", "repository_id": 42,
            "head_branch": BRANCH, "head_sha": COMMIT, "base_branch": "main",
            "base_sha": BASE, "state": "open", "merged": False,
            "mergeable": None, "merged_at": None, "factory_run": RUN, **changes}


class PublicationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="factory-publication-")
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name).resolve()
        # Neither this product nor a Git worktree is created.
        self.repo = self.directory / "unused-product"
        self.state, self.binding, self.facts = bound_candidate()
        self.state["worktree_path"] = str(self.directory / "unused-worktree")
        self.facts_mock = self.mock("_facts", return_value=self.facts)
        self.client_type = self.mock("GitHubClient", autospec=True)
        self.client = self.client_type.return_value
        self.client.repository_info.return_value = {
            key: self.binding[key] for key in ("repository", "repository_id", "target_branch")
        }
        self.target = BASE
        self.remote_branch = None
        self.client.target_sha.side_effect = lambda: self.target
        self.client.branch_sha.side_effect = lambda branch: self.remote_branch
        self.client.find_pull_requests.return_value = []
        self.client.get_pull_request.return_value = own_pr()
        self.client.create_pull_request.return_value = own_pr()
        self.fetch = self.mock("fetch_main", return_value=BASE)
        self.push = self.mock("publish_branch", side_effect=self.push_exact_branch)
        # Fail closed even if a future publication implementation bypasses _facts.
        self.git = self.mock("_git", side_effect=AssertionError("Git is forbidden"))
        self.policy = self.mock("assert_policy_unchanged",
                                side_effect=AssertionError("Real workspace access is forbidden"))

    def mock(self, name, **kwargs):
        replacement = patch.object(publication, name, **kwargs)
        result = replacement.start()
        self.addCleanup(replacement.stop)
        return result

    def tearDown(self):
        self.git.assert_not_called()
        self.policy.assert_not_called()
        # In particular, no low-level request, merge, reopen, or repair path.
        allowed = {"repository_info", "target_sha", "branch_sha", "find_pull_requests",
                   "get_pull_request", "create_pull_request"}
        self.assertTrue(all(item[0] in allowed for item in self.client.mock_calls),
                        self.client.mock_calls)

    def prepare(self, directory=None):
        return publication.prepare(self.repo, directory or self.directory, self.state, self.binding)

    def publish(self, proposal, directory=None):
        return publication.publish(self.repo, directory or self.directory, self.state,
                                   self.binding, proposal["proposal"]["id"])

    def refresh(self, directory=None):
        return publication.refresh(self.repo, directory or self.directory, self.state, self.binding)

    def push_exact_branch(self, repo, repository, branch, commit):
        self.assertEqual((self.repo, "Owner/Product", BRANCH, COMMIT),
                         (repo, repository, branch, commit))
        self.remote_branch = commit

    def test_abandoned_empty_journal_is_read_only_and_later_preparation_succeeds(self):
        path = self.directory / "publication.sqlite"
        path.touch()
        before = path.read_bytes()
        self.assertEqual({}, publication.read(self.directory))
        self.assertEqual(before, path.read_bytes())
        # Also represents a reader between file creation and schema creation.
        connection = sqlite3.connect(path)
        try:
            self.assertEqual({}, publication.read(self.directory))
        finally:
            connection.close()
        prepared = self.prepare()
        self.assertEqual(prepared, publication.read(self.directory))

    def test_corrupt_or_foreign_journal_is_not_silently_discarded(self):
        path = self.directory / "publication.sqlite"
        path.write_bytes(b"not a sqlite database")
        with self.assertRaises(sqlite3.DatabaseError):
            publication.read(self.directory)
        path.unlink()
        connection = sqlite3.connect(path)
        try:
            connection.execute("CREATE TABLE unrelated (value TEXT)")
            connection.commit()
        finally:
            connection.close()
        with self.assertRaises(sqlite3.OperationalError):
            publication.read(self.directory)

    def assert_no_remote_writes(self):
        self.push.assert_not_called()
        self.client.create_pull_request.assert_not_called()

    def assert_branch_identity(self, receipt):
        self.assertEqual({"repository_id": 42, "repository": "Owner/Product",
                          "branch": BRANCH, "commit": COMMIT},
                         {key: receipt[key] for key in (
                             "repository_id", "repository", "branch", "commit")})

    def confirmed_branch_after_uncertain_push(self):
        proposal = self.prepare()
        self.push.side_effect = TimeoutError("offline push outcome unknown")
        with self.assertRaises(publication.PublicationError):
            self.publish(proposal)
        # The mocked transport timed out, but the remote subsequently reports
        # the exact pushed commit. Retain real journal-generated provenance.
        self.remote_branch = COMMIT
        record = self.refresh()
        self.assertEqual("branch_published", record["status"])
        self.assert_branch_identity(record["push_intent"])
        self.assert_branch_identity(record["branch_receipt"])
        return record

    def test_readiness_accepts_exact_bound_candidate_without_io_or_mutation(self):
        before = copy.deepcopy((self.state, self.binding, self.facts))
        self.assertIsNone(publication.readiness(self.state, self.binding, self.facts))
        self.assertEqual(before, (self.state, self.binding, self.facts))
        self.facts_mock.assert_not_called()
        self.client_type.assert_not_called()
        self.fetch.assert_not_called()
        self.assert_no_remote_writes()
        self.assertEqual([], list(self.directory.iterdir()))

    def test_readiness_denies_missing_and_stale_evidence(self):
        cases = [
            ("candidate_tree", ""), ("final_commit", "not-a-sha"), ("base_commit", ""),
            ("candidate_valid", False), ("evaluation", {}), ("review", {}),
            ("evaluation.passed", False), ("review.passed", False),
            ("evaluation.candidate_tree", OTHER), ("review.candidate_tree", OTHER),
            ("evaluation.context_revision", "old"), ("review.context_revision", "old"),
            ("development.context_revision", "old"),
            ("review.development_context_revision", "old"),
            ("run_context.revision", ""), ("approval", {}),
            ("approval.action", "reject"), ("approval.candidate_tree", OTHER),
            ("approval.context_revision", "old"), ("approval.policy_digest", "old"),
            ("review.findings", None), ("review.findings", ["unstructured"]),
            ("review.findings", [{"severity": "blocking"}]),
        ]
        for path, value in cases:
            with self.subTest(path=path, value=value):
                state = copy.deepcopy(self.state)
                parent = state
                parts = path.split(".")
                for key in parts[:-1]:
                    parent = parent[key]
                parent[parts[-1]] = value
                with self.assertRaises(publication.PublicationError):
                    publication.readiness(state, self.binding, self.facts)
        self.assert_no_remote_writes()

    def test_readiness_requires_real_nonzero_passing_tests(self):
        cases = [[], [{"passed": False, "tests_executed": 2}],
                 [{"passed": True}], [{"passed": True, "tests_executed": 0}],
                 [{"passed": True, "tests_executed": -1}],
                 [{"passed": True, "tests_executed": True}],
                 [{"passed": True, "tests_executed": "3"}],
                 [{"passed": True, "tests_executed": 3.0}],
                 [{"passed": True, "tests_executed": 3}, {"passed": False}]]
        for checks in cases:
            with self.subTest(checks=checks):
                state = copy.deepcopy(self.state)
                state["evaluation"]["checks"] = checks
                with self.assertRaises(publication.PublicationError):
                    publication.readiness(state, self.binding, self.facts)

    def test_readiness_denies_legacy_approval_and_unbound_policy(self):
        for field in ("context_revision", "policy_digest"):
            with self.subTest(missing_approval_field=field):
                state = copy.deepcopy(self.state)
                del state["approval"][field]
                with self.assertRaises(publication.PublicationError):
                    publication.readiness(state, self.binding, self.facts)
        for changes in ({"config": {"changed": True}}, {"github": {}},
                        {"github": {**self.state["github"], "verified_target": OTHER}}):
            with self.subTest(changes=changes), self.assertRaises(publication.PublicationError):
                publication.readiness({**self.state, **changes}, self.binding, self.facts)
        for key, value in (("repository", "Other/Product"), ("repository_id", 99),
                           ("target_branch", "release"), ("policy_digest", "changed")):
            with self.subTest(binding=key), self.assertRaises(publication.PublicationError):
                publication.readiness(self.state, {**self.binding, key: value}, self.facts)

    def test_readiness_denies_invalid_branch_parent_head_tree_and_reserved_files(self):
        for changes in ({"branch": "main"}, {"branch": "factory/abcdef012345"},
                        {"head": OTHER}, {"tree": OTHER}, {"parents": []},
                        {"parents": [OTHER]}, {"parents": [BASE, OTHER]},
                        {"reserved_paths": True}):
            with self.subTest(facts=changes), self.assertRaises(publication.PublicationError):
                publication.readiness(self.state, self.binding, {**self.facts, **changes})
        for run_id in ("ABCDEF012345", "abc", "../main", "0" * 13):
            with self.subTest(run_id=run_id), self.assertRaises(GitHubError):
                publication.readiness({**self.state, "run_id": run_id,
                                       "branch": f"factory/{run_id}"}, self.binding, self.facts)
        with self.assertRaises(publication.PublicationError):
            publication.readiness({**self.state, "branch": "main"}, self.binding, self.facts)

    def test_prepare_and_publish_reject_noncompleted_pending_or_active_runs(self):
        proposal = self.prepare()
        original = copy.deepcopy(self.state)
        cases = [{"status": value} for value in ("running", "blocked", "rejected", "pending", "")]
        cases += [{"active": True}, {"pending": ["approval"]}]
        for changes in cases:
            with self.subTest(changes=changes):
                self.state = {**original, **changes}
                with self.assertRaises(publication.PublicationError):
                    self.prepare()
                with self.assertRaises(publication.PublicationError):
                    self.publish(proposal)
                self.assertEqual(proposal, publication.read(self.directory))
        self.assert_no_remote_writes()

    def test_prepare_only_records_proposal_and_never_writes_remote(self):
        before = copy.deepcopy(self.state)
        record = self.prepare()
        self.assertEqual("prepared", record["status"])
        self.assertNotIn("authorization", record)
        self.assertEqual({"repository": "Owner/Product", "repository_id": 42,
                          "target_branch": "main", "target_sha": BASE,
                          "branch": BRANCH, "commit": COMMIT, "candidate_tree": TREE},
                         {key: record["proposal"][key] for key in (
                             "repository", "repository_id", "target_branch", "target_sha",
                             "branch", "commit", "candidate_tree")})
        self.assertTrue(record["proposal"]["id"])
        self.assertEqual(record, publication.read(self.directory))
        self.assertEqual(before, self.state)
        self.fetch.assert_called_with(self.repo, "Owner/Product")
        self.assert_no_remote_writes()
        self.assertEqual(["publication.sqlite"], [p.name for p in self.directory.iterdir()])

    def test_prepare_denies_target_or_fetch_drift_without_remote_writes(self):
        for target, fetched in ((OTHER, BASE), (BASE, OTHER)):
            with self.subTest(target=target, fetched=fetched):
                self.target = target
                self.fetch.return_value = fetched
                with self.assertRaises(publication.PublicationError):
                    self.prepare()
                self.assertEqual({}, publication.read(self.directory))
        self.assert_no_remote_writes()

    def test_repository_identity_drift_prevents_preparation(self):
        self.client.repository_info.return_value["repository_id"] = 99
        with self.assertRaises(publication.PublicationError):
            self.prepare()
        self.assertEqual({}, publication.read(self.directory))
        self.assert_no_remote_writes()

    def test_authorization_must_explicitly_identify_latest_proposal(self):
        first = self.prepare()
        second = self.prepare()
        self.assertNotEqual(first["proposal"]["id"], second["proposal"]["id"])
        for authorization in ("", "unrelated", first["proposal"]["id"]):
            with self.subTest(authorization=authorization), self.assertRaises(publication.PublicationError):
                publication.publish(self.repo, self.directory, self.state, self.binding, authorization)
        self.assertEqual(second, publication.read(self.directory))
        self.assert_no_remote_writes()

    def test_changed_candidate_after_prepare_cannot_use_authorization(self):
        proposal = self.prepare()
        for key in ("final_commit", "candidate_tree", "base_commit"):
            with self.subTest(key=key), self.assertRaises(publication.PublicationError):
                publication.publish(self.repo, self.directory, {**self.state, key: OTHER},
                                    self.binding, proposal["proposal"]["id"])
        self.assertEqual(proposal, publication.read(self.directory))
        self.assert_no_remote_writes()

    def test_happy_publication_has_durable_intents_exact_commit_marker_and_no_merge(self):
        proposal = self.prepare()
        intents = []

        def observe_intent(phase):
            # Separate SQLite connection, opened while the remote call is in flight.
            durable = publication.read(self.directory)
            self.assertEqual("publishing", durable["status"])
            self.assertEqual(phase, durable["phase"])
            self.assertEqual(proposal["proposal"], durable["proposal"])
            self.assertEqual(proposal["proposal"]["id"], durable["authorization"]["id"])
            self.assertEqual(["publish_feature_branch", "open_pull_request"],
                             durable["authorization"]["operations"])
            self.assert_branch_identity(durable["push_intent"])
            self.assertEqual(proposal["proposal"]["id"], durable["push_intent"]["id"])
            self.assertEqual(durable["authorization"]["authorized_at"],
                             durable["push_intent"]["authorized_at"])
            intents.append(phase)
            return durable

        def push(*args):
            observe_intent("push_intent")
            self.push_exact_branch(*args)

        def create(branch, title, body):
            durable = observe_intent("pr_intent")
            self.assertEqual(COMMIT, durable["branch_commit"])
            self.assert_branch_identity(durable["branch_receipt"])
            self.assertTrue(durable["branch_receipt"]["observed_at"])
            self.assertEqual(BRANCH, branch)
            self.assertEqual("Publish the reviewed feature", title)
            self.assertEqual(1, body.count(f"<!-- factory-run:{RUN} -->"))
            for label, value in (("Approved commit", COMMIT), ("Candidate tree", TREE),
                                 ("Checked main", BASE)):
                self.assertIn(f"{label}: `{value}`", body)
            self.assertIn("A human must merge on GitHub", body)
            return own_pr()

        self.push.side_effect = push
        self.client.create_pull_request.side_effect = create
        record = self.publish(proposal)
        self.assertEqual(["push_intent", "pr_intent"], intents)
        self.assertEqual("pr_open", record["status"])
        self.assertEqual(own_pr(), record["pr"])
        self.assertFalse(record["stale"])
        self.assertEqual(record, publication.read(self.directory))
        with self.assertRaises(publication.PublicationError):
            self.publish(proposal)
        with self.assertRaises(publication.PublicationError):
            self.prepare()
        self.push.assert_called_once_with(self.repo, "Owner/Product", BRANCH, COMMIT)
        self.client.create_pull_request.assert_called_once()
        delivery = delivery_state({**self.state, "publication": record})
        self.assertEqual("open", delivery["pull_request"])
        self.assertEqual("unverified", delivery["integration"])
        self.assertFalse(delivery["direct_integration_allowed"])

    def test_push_timeout_is_unknown_no_retry_and_refresh_requires_new_proposal(self):
        proposal = self.prepare()

        def timed_out_push(*args):
            self.assertEqual("push_intent", publication.read(self.directory)["phase"])
            self.push_exact_branch(*args)
            raise TimeoutError("provider-secret-do-not-persist")

        self.push.side_effect = timed_out_push
        with self.assertRaises(publication.PublicationError):
            self.publish(proposal)
        unknown = publication.read(self.directory)
        self.assertEqual("unknown", unknown["status"])
        self.assert_branch_identity(unknown["push_intent"])
        self.assertFalse(unknown["branch_receipt"])
        self.assertNotIn("provider-secret", repr(unknown))
        with self.assertRaises(publication.PublicationError):
            self.publish(proposal)
        with self.assertRaises(publication.PublicationError):
            self.prepare()
        observed = self.refresh()
        self.assertEqual("branch_published", observed["status"])
        self.assertEqual(COMMIT, observed["branch_commit"])
        self.assert_branch_identity(observed["branch_receipt"])
        self.assertEqual(unknown["push_intent"], observed["push_intent"])
        self.client.create_pull_request.assert_not_called()
        with self.assertRaises(publication.PublicationError):
            self.publish(proposal)
        replacement = self.prepare()
        self.assertNotEqual(proposal["proposal"]["id"], replacement["proposal"]["id"])
        self.assertNotIn("authorization", replacement)
        self.assertEqual(observed["branch_receipt"], replacement["branch_receipt"])
        self.assertEqual(observed["push_intent"], replacement["push_intent"])
        refreshed = self.refresh()
        self.assertEqual("branch_published", refreshed["status"])
        self.assertEqual(COMMIT, refreshed["branch_commit"])
        self.assert_branch_identity(refreshed["branch_receipt"])
        self.assertEqual(observed["push_intent"], refreshed["push_intent"])
        self.assertNotIn("authorization", refreshed)
        with self.assertRaises(publication.PublicationError):
            self.publish(replacement)
        replacement = self.prepare()
        self.client.create_pull_request.assert_not_called()
        self.assertEqual("pr_open", self.publish(replacement)["status"])
        # The exact observed branch is reused, never repushed or overwritten.
        self.push.assert_called_once_with(self.repo, "Owner/Product", BRANCH, COMMIT)
        self.client.create_pull_request.assert_called_once()

    def test_each_retained_provenance_source_survives_new_proposal_without_authorization(self):
        confirmed = self.confirmed_branch_after_uncertain_push()
        for source, absent in (("branch_receipt", "push_intent"),
                               ("push_intent", "branch_receipt")):
            with self.subTest(source=source):
                directory = self.directory / source
                directory.mkdir()
                retained = copy.deepcopy(confirmed)
                for key in (absent, "authorization", "branch_commit"):
                    retained.pop(key, None)
                publication._save(directory, retained)
                prepared = self.prepare(directory)
                self.assertNotEqual(confirmed["proposal"]["id"], prepared["proposal"]["id"])
                self.assertNotIn("authorization", prepared)
                self.assertEqual(confirmed[source], prepared[source])
                self.assertFalse(prepared[absent])
                self.assertEqual(prepared, publication.read(directory))
                observed = self.refresh(directory)
                self.assertEqual("branch_published", observed["status"])
                self.assertEqual(COMMIT, observed["branch_commit"])
                self.assert_branch_identity(observed["branch_receipt"])
                self.assertNotIn("authorization", observed)
        self.push.assert_called_once_with(self.repo, "Owner/Product", BRANCH, COMMIT)
        self.client.create_pull_request.assert_not_called()

    def test_retained_provenance_requires_every_repository_branch_and_commit_key(self):
        confirmed = self.confirmed_branch_after_uncertain_push()
        mismatches = {"repository_id": 99, "repository": "Other/Product",
                      "branch": "factory/abcdef012345", "commit": OTHER}
        self.push.reset_mock()
        for source in ("branch_receipt", "push_intent"):
            for key, wrong in mismatches.items():
                for missing in (False, True):
                    with self.subTest(source=source, key=key, missing=missing):
                        directory = self.directory / f"{source}-{key}-{missing}"
                        directory.mkdir()
                        retained = copy.deepcopy(confirmed)
                        retained["status"] = "prepared"
                        other = "push_intent" if source == "branch_receipt" else "branch_receipt"
                        retained.pop(other)
                        if missing:
                            del retained[source][key]
                        else:
                            retained[source][key] = wrong
                        # Old authorization and branch_commit must not rescue
                        # provenance bound to a different or incomplete identity.
                        publication._save(directory, retained)
                        with self.assertRaises(publication.PublicationError):
                            self.prepare(directory)
                        self.assertEqual(retained, publication.read(directory))
                        with self.assertRaises(publication.PublicationError):
                            self.publish(retained, directory)
                        self.assertEqual("blocked", publication.read(directory)["status"])
                        self.assertEqual("unknown", self.refresh(directory)["status"])
                        with self.assertRaises(publication.PublicationError):
                            self.prepare(directory)
        self.assert_no_remote_writes()

    def test_legacy_authorization_or_branch_commit_is_not_push_evidence(self):
        proposal = self.prepare()
        authorization = {"id": proposal["proposal"]["id"], "actor": "local_operator",
                         "authorized_at": "2026-11-02T10:00:00+00:00",
                         "operations": ["publish_feature_branch", "open_pull_request"]}
        cases = [{"authorization": authorization}, {"branch_commit": COMMIT},
                 {"authorization": authorization, "branch_commit": COMMIT}]
        self.remote_branch = COMMIT
        for index, legacy in enumerate(cases):
            with self.subTest(legacy=legacy):
                directory = self.directory / f"legacy-{index}"
                directory.mkdir()
                record = {**proposal, **legacy}
                publication._save(directory, record)
                with self.assertRaises(publication.PublicationError):
                    self.prepare(directory)
                with self.assertRaises(publication.PublicationError):
                    self.publish(record, directory)
                observed = self.refresh(directory)
                self.assertEqual("unknown", observed["status"])
                self.assertFalse(observed["push_intent"])
                self.assertFalse(observed["branch_receipt"])
        self.assert_no_remote_writes()

    def test_create_timeout_refresh_discovers_open_closed_or_merged_without_duplicate(self):
        for state, merged, expected in (("open", False, "pr_open"),
                                         ("closed", False, "pr_closed"),
                                         ("closed", True, "pr_merged")):
            with self.subTest(state=state, merged=merged):
                directory = self.directory / expected
                directory.mkdir()
                self.remote_branch = None
                self.client.find_pull_requests.return_value = []
                self.push.reset_mock()
                self.client.create_pull_request.reset_mock()
                proposal = self.prepare(directory)

                def timeout(*args):
                    durable = publication.read(directory)
                    self.assertEqual("publishing", durable["status"])
                    self.assertEqual("pr_intent", durable["phase"])
                    raise TimeoutError("private-provider-message")

                self.client.create_pull_request.side_effect = timeout
                with self.assertRaises(publication.PublicationError):
                    self.publish(proposal, directory)
                self.assertEqual("unknown", publication.read(directory)["status"])
                with self.assertRaises(publication.PublicationError):
                    self.publish(proposal, directory)
                pr = own_pr(state=state, merged=merged,
                            merged_at="2026-11-02T10:00:00Z" if merged else None)
                self.client.find_pull_requests.return_value = [pr]
                self.client.get_pull_request.return_value = pr
                observed = self.refresh(directory)
                self.assertEqual(expected, observed["status"])
                self.assertEqual(pr, observed["pr"])
                refreshed = self.refresh(directory)
                self.assertEqual(expected, refreshed["status"])
                self.assertEqual(pr, refreshed["pr"])
                self.assertEqual(proposal["proposal"], refreshed["proposal"])
                with self.assertRaises(publication.PublicationError):
                    self.prepare(directory)
                self.push.assert_called_once_with(self.repo, "Owner/Product", BRANCH, COMMIT)
                self.client.create_pull_request.assert_called_once()

    def test_uncertain_create_then_retargeted_pr_blocks_refresh_and_duplicate_creation(self):
        proposal = self.prepare()
        self.client.create_pull_request.side_effect = TimeoutError("offline create outcome unknown")
        with self.assertRaises(publication.PublicationError):
            self.publish(proposal)
        uncertain = publication.read(self.directory)
        self.assertEqual("unknown", uncertain["status"])
        self.assertEqual("pr_intent", uncertain["phase"])
        self.assertNotIn("pr", uncertain)
        self.assert_branch_identity(uncertain["branch_receipt"])
        # Discovery includes all bases; normalization rejects a PR retargeted
        # away from main rather than hiding it as an empty search result.
        self.client.find_pull_requests.side_effect = GitHubError("Retargeted PR has an unexpected base")
        observed = self.refresh()
        self.assertEqual("unknown", observed["status"])
        self.assertTrue(observed["stale"])
        self.assertEqual(uncertain["proposal"], observed["proposal"])
        self.assertEqual(uncertain["branch_receipt"], observed["branch_receipt"])
        self.assertEqual(uncertain["push_intent"], observed["push_intent"])
        self.assertEqual(observed, publication.read(self.directory))
        self.client.find_pull_requests.assert_called_with(BRANCH)
        with self.assertRaises(publication.PublicationError):
            self.prepare()
        with self.assertRaises(publication.PublicationError):
            self.publish(proposal)
        self.push.assert_called_once_with(self.repo, "Owner/Product", BRANCH, COMMIT)
        self.client.create_pull_request.assert_called_once()

    def test_target_drift_before_push_has_no_remote_writes(self):
        proposal = self.prepare()
        self.target = OTHER
        with self.assertRaises(publication.PublicationError):
            self.publish(proposal)
        self.assertEqual("blocked", publication.read(self.directory)["status"])
        self.assert_no_remote_writes()

    def test_target_drift_between_push_and_create_never_opens_pr(self):
        proposal = self.prepare()

        def push(*args):
            self.push_exact_branch(*args)
            self.target = OTHER

        self.push.side_effect = push
        with self.assertRaises(publication.PublicationError):
            self.publish(proposal)
        record = publication.read(self.directory)
        self.assertEqual("blocked", record["status"])
        self.assertEqual(COMMIT, record["branch_commit"])
        self.push.assert_called_once_with(self.repo, "Owner/Product", BRANCH, COMMIT)
        self.client.create_pull_request.assert_not_called()

    def test_target_drift_after_create_retains_pr_but_marks_stale(self):
        proposal = self.prepare()

        def create(*args):
            self.target = OTHER
            return own_pr()

        self.client.create_pull_request.side_effect = create
        record = self.publish(proposal)
        self.assertEqual("pr_open", record["status"])
        self.assertTrue(record["stale"])
        self.assertTrue(record["target_changed"])
        self.assertFalse(record["candidate_changed"])
        self.assertEqual(COMMIT, record["pr"]["head_sha"])
        self.push.assert_called_once()
        self.client.create_pull_request.assert_called_once()

    def test_existing_branch_without_receipt_is_never_overwritten(self):
        for branch_sha in (COMMIT, OTHER):
            with self.subTest(branch_sha=branch_sha):
                self.remote_branch = branch_sha
                with self.assertRaises(publication.PublicationError):
                    self.prepare()
                self.assertEqual({}, publication.read(self.directory))
        self.assert_no_remote_writes()

    def test_branch_appearing_after_prepare_blocks_publish_and_refresh(self):
        for branch_sha in (COMMIT, OTHER):
            with self.subTest(branch_sha=branch_sha):
                directory = self.directory / branch_sha
                directory.mkdir()
                self.remote_branch = None
                proposal = self.prepare(directory)
                self.remote_branch = branch_sha
                with self.assertRaises(publication.PublicationError):
                    self.publish(proposal, directory)
                blocked = publication.read(directory)
                self.assertEqual("blocked", blocked["status"])
                self.assertEqual(proposal["proposal"]["id"], blocked["authorization"]["id"])
                self.assertFalse(blocked["push_intent"])
                self.assertFalse(blocked["branch_receipt"])
                observed = self.refresh(directory)
                self.assertEqual("unknown", observed["status"])
                self.assertFalse(observed["push_intent"])
                self.assertFalse(observed["branch_receipt"])
                self.assertEqual("unknown", self.refresh(directory)["status"])
                with self.assertRaises(publication.PublicationError):
                    self.prepare(directory)
                with self.assertRaises(publication.PublicationError):
                    self.publish(proposal, directory)
        self.assert_no_remote_writes()

    def test_branch_changed_after_push_never_creates_pr(self):
        proposal = self.prepare()

        def push(*args):
            self.push_exact_branch(*args)
            self.remote_branch = OTHER

        self.push.side_effect = push
        with self.assertRaises(publication.PublicationError):
            self.publish(proposal)
        self.assertEqual("unknown", publication.read(self.directory)["status"])
        self.assertEqual("unknown", self.refresh()["status"])
        self.push.assert_called_once()
        self.client.create_pull_request.assert_not_called()

    def test_existing_pr_is_observed_not_created_reopened_or_pushed(self):
        proposal = self.prepare()
        pr = own_pr(state="closed")
        self.client.find_pull_requests.return_value = [pr]
        self.client.get_pull_request.return_value = pr
        record = self.publish(proposal)
        self.assertEqual("pr_closed", record["status"])
        self.assertEqual(pr, record["pr"])
        self.assert_no_remote_writes()

    def test_pr_discovery_rejects_wrong_binding_branch_base_or_marker(self):
        proposal = self.prepare()
        invalid = [{"repository_id": 99}, {"repository": "Other/Product"},
                   {"head_branch": "factory/abcdef012345"}, {"base_branch": "release"},
                   {"factory_run": "abcdef012345"}, {"factory_run": ""}]
        for changes in invalid:
            with self.subTest(changes=changes):
                pr = own_pr(**changes)
                self.client.find_pull_requests.return_value = [pr]
                self.client.get_pull_request.return_value = pr
                with self.assertRaises(publication.PublicationError):
                    self.prepare()
                self.assertEqual(proposal, publication.read(self.directory))
        self.assert_no_remote_writes()

    def test_mismatched_create_response_is_unknown_not_a_successful_receipt(self):
        proposal = self.prepare()
        self.client.create_pull_request.return_value = own_pr(factory_run="abcdef012345")
        with self.assertRaises(publication.PublicationError):
            self.publish(proposal)
        record = publication.read(self.directory)
        self.assertEqual("unknown", record["status"])
        self.assertEqual("pr_intent", record["phase"])
        self.assertNotIn("pr", record)
        with self.assertRaises(publication.PublicationError):
            self.publish(proposal)
        self.push.assert_called_once()
        self.client.create_pull_request.assert_called_once()

    def test_multiple_prs_are_ambiguous_and_never_cause_writes(self):
        self.client.find_pull_requests.return_value = [own_pr(), own_pr(number=8)]
        with self.assertRaises(publication.PublicationError):
            self.prepare()
        self.assertEqual({}, publication.read(self.directory))
        self.assert_no_remote_writes()

    def test_observation_failure_retains_prior_pr_and_time_but_is_unknown(self):
        proposal = self.prepare()
        with patch.object(publication, "now", return_value="2026-11-02T10:00:00+00:00"):
            prior = self.publish(proposal)
        failures = [GitHubError("provider-secret"), own_pr(factory_run="abcdef012345"),
                    own_pr(repository_id=99)]
        for failure in failures:
            with self.subTest(failure=failure):
                self.client.get_pull_request.side_effect = failure if isinstance(failure, Exception) else None
                if isinstance(failure, dict):
                    self.client.get_pull_request.return_value = failure
                record = self.refresh()
                self.assertEqual("unknown", record["status"])
                self.assertTrue(record["stale"])
                self.assertEqual(prior["pr"], record["pr"])
                self.assertEqual(prior["observed_at"], record["observed_at"])
                self.assertNotIn("provider-secret", repr(record))
                self.assertEqual("unverified", delivery_state(
                    {**self.state, "publication": record})["integration"])
        self.push.assert_called_once()
        self.client.create_pull_request.assert_called_once()

    def test_changed_pr_head_never_attributes_approval_or_integration(self):
        proposal = self.prepare()
        self.publish(proposal)
        for merged in (False, True):
            with self.subTest(merged=merged):
                self.client.get_pull_request.return_value = own_pr(
                    head_sha=OTHER, state="closed" if merged else "open", merged=merged,
                    merged_at="2026-11-02T10:00:00Z" if merged else None)
                record = self.refresh()
                self.assertTrue(record["stale"])
                self.assertTrue(record["candidate_changed"])
                self.assertIn("not approved", record["error"])
                self.assertEqual(COMMIT, record["proposal"]["commit"])
                delivery = delivery_state({**self.state, "publication": record})
                self.assertEqual("unverified", delivery["integration"])
                self.assertFalse(delivery["direct_integration_allowed"])
                self.assertIn("differs", delivery["detail"])
        self.push.assert_called_once()
        self.client.create_pull_request.assert_called_once()

    def test_refresh_missing_branch_requires_new_explicit_authorization(self):
        proposal = self.prepare()
        observed = self.refresh()
        self.assertEqual("blocked", observed["status"])
        self.assertEqual("", observed["branch_commit"])
        with self.assertRaises(publication.PublicationError):
            self.publish(proposal)
        self.assert_no_remote_writes()

    def test_refresh_unowned_branch_or_changed_binding_is_unknown(self):
        self.prepare()
        self.remote_branch = COMMIT
        self.assertEqual("unknown", self.refresh()["status"])
        record = publication.refresh(self.repo, self.directory, self.state,
                                     {**self.binding, "repository_id": 99})
        self.assertEqual("unknown", record["status"])
        self.assert_no_remote_writes()

    def test_read_missing_journal_and_refresh_never_create_one(self):
        self.assertEqual({}, publication.read(self.directory))
        with self.assertRaises(publication.PublicationError):
            self.refresh()
        self.assertEqual([], list(self.directory.iterdir()))
        self.client_type.assert_not_called()
        self.assert_no_remote_writes()

    def test_read_retained_record_is_read_only_and_does_not_resume(self):
        proposal = self.prepare()
        self.push.side_effect = TimeoutError("offline")
        with self.assertRaises(publication.PublicationError):
            self.publish(proposal)
        before = {p.name: p.read_bytes() for p in self.directory.iterdir()}
        calls = list(self.client.mock_calls)
        first = publication.read(self.directory)
        self.assertEqual("unknown", first["status"])
        self.assertEqual(first, publication.read(self.directory))
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.directory.iterdir()})
        self.assertEqual(calls, self.client.mock_calls)
        self.push.assert_called_once()
        self.client.create_pull_request.assert_not_called()

    def test_read_rejects_symlink_journal_directory_and_ancestor_before_sqlite(self):
        self.prepare()
        # Simulated path metadata avoids platform-specific symlink privileges.
        for link in (self.directory / "publication.sqlite", self.directory, self.directory.parent):
            with self.subTest(link=link), \
                 patch.object(Path, "is_symlink", autospec=True,
                              side_effect=lambda path: path == link), \
                 patch.object(publication.sqlite3, "connect") as connect:
                with self.assertRaises(publication.PublicationError):
                    publication.read(self.directory)
                connect.assert_not_called()
        self.assert_no_remote_writes()

    def test_read_rejects_nonexistent_directory_without_creating_storage(self):
        with self.assertRaises(publication.PublicationError):
            publication.read(self.directory / "missing")
        self.assertEqual([], list(self.directory.iterdir()))
        self.assert_no_remote_writes()

    def test_prepare_and_read_explicitly_close_real_sqlite_connections(self):
        sqlite = publication.sqlite3
        connections = []

        def connect(*args, **kwargs):
            db = sqlite.connect(*args, **kwargs)
            connections.append(db)
            return db

        # Replace only the publication module's reference, not shared sqlite3.
        with patch.object(publication, "sqlite3", wraps=sqlite) as adapter:
            adapter.connect.side_effect = connect
            prepared = self.prepare()
            self.assertEqual(prepared, publication.read(self.directory))
        self.assertGreaterEqual(len(connections), 2)
        try:
            for db in connections:
                with self.subTest(connection=db), self.assertRaises(sqlite.ProgrammingError):
                    db.execute("SELECT 1")
        finally:
            # Keep failures safe to clean up too, without relying on collection.
            for db in connections:
                db.close()
        self.assert_no_remote_writes()


if __name__ == "__main__":
    unittest.main()
