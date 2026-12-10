"""Offline existing-PR repair contracts; only temporary SQLite storage is real."""

from __future__ import annotations

import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import call, patch

from local_factory import publication as p
from local_factory import repair_publication
from local_factory.delivery import delivery_state
from local_factory.workspace import WorkspaceError

from test_publication import BASE, BRANCH, COMMIT, OTHER, TREE, bound_candidate, own_pr


PREVIOUS = "e" * 40
REPAIR_ID = "1" * 32
NEXT_REPAIR_ID = "2" * 32
NEXT_COMMIT = "f" * 40
NEXT_TREE = "9" * 40


def repaired_candidate():
    # Reuse the ordinary publication evidence, including the real config_digest.
    state, binding, facts = bound_candidate()
    state["repair"] = {"id": REPAIR_ID, "previous_commit": PREVIOUS,
                       "target_sha": BASE, "expected_head": PREVIOUS, "pr_number": 7}
    for key in ("development", "evaluation", "review", "approval"):
        state[key].update(repair_id=REPAIR_ID, target_sha=BASE)
    facts.update(parents=[PREVIOUS, BASE], published_ancestor=True,
                 target_ancestor_of_previous=False)
    return state, binding, facts


class RepairPublicationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="factory-repair-publication-")
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name).resolve()
        self.repo = self.directory / "unused-product"
        self.state, self.binding, self.facts = repaired_candidate()
        self.state["worktree_path"] = str(self.directory / "unused-worktree")
        self.facts_mock = self.mock(p, "_facts", return_value=self.facts)
        self.client_type = self.mock(p, "GitHubClient", autospec=True)
        self.client = self.client_type.return_value
        self.client.repository_info.return_value = {
            key: self.binding[key] for key in ("repository", "repository_id", "target_branch")
        }
        self.target = BASE
        self.remote_branch = PREVIOUS
        self.remote_pr = own_pr(head_sha=PREVIOUS)
        self.client.target_sha.side_effect = lambda: self.target
        self.client.branch_sha.side_effect = lambda branch: self.remote_branch
        self.client.get_pull_request.side_effect = lambda number: copy.deepcopy(self.remote_pr)
        self.client.create_pull_request.side_effect = AssertionError("Never create a repair PR")
        self.fetch = self.mock(p, "fetch_main", return_value=BASE)
        self.update = self.mock(repair_publication, "update_published_branch",
                                side_effect=self.update_exact_branch)
        self.push = self.mock(p, "publish_branch", side_effect=AssertionError("No initial push"))
        self.git = self.mock(p, "_git", side_effect=AssertionError("Git is forbidden"))
        self.policy = self.mock(p, "assert_policy_unchanged",
                                side_effect=AssertionError("No workspace access"))

    def mock(self, module, name, **kwargs):
        replacement = patch.object(module, name, **kwargs)
        result = replacement.start()
        self.addCleanup(replacement.stop)
        return result

    def tearDown(self):
        self.client.create_pull_request.assert_not_called()
        self.client.find_pull_requests.assert_not_called()
        self.push.assert_not_called()
        self.git.assert_not_called()
        self.policy.assert_not_called()
        allowed = {"repository_info", "target_sha", "branch_sha", "get_pull_request"}
        self.assertTrue(all(item[0] in allowed for item in self.client.mock_calls),
                        self.client.mock_calls)

    def seed_published(self):
        proposal = {"id": "historical-publication", "repository": "Owner/Product",
                    "repository_id": 42, "target_branch": "main", "target_sha": BASE,
                    "branch": BRANCH, "commit": PREVIOUS, "candidate_tree": OTHER}
        return p._save(self.directory, {
            "status": "pr_open", "proposal": proposal, "pr": own_pr(head_sha=PREVIOUS),
            "branch_commit": PREVIOUS, "published_commit": PREVIOUS,
            "branch_receipt": p._branch_receipt(proposal), "push_intent": dict(proposal),
            "authorization": {"id": proposal["id"], "actor": "local_operator",
                              "operations": ["publish_feature_branch", "open_pull_request"]},
            "observed_at": "2026-11-02T10:00:00+00:00", "stale": False,
        })

    def prepare(self):
        return p.prepare(self.repo, self.directory, self.state, self.binding)

    def publish(self, prepared):
        return p.publish(self.repo, self.directory, self.state, self.binding,
                         prepared["proposal"]["id"])

    def refresh(self):
        return p.refresh(self.repo, self.directory, self.state, self.binding)

    def update_exact_branch(self, repo, repository, branch, commit, expected_head):
        self.assertEqual((self.repo, "Owner/Product", BRANCH, self.state["final_commit"],
                          self.state["repair"]["expected_head"]),
                         (repo, repository, branch, commit, expected_head))
        self.assertEqual(expected_head, self.remote_branch)
        self.remote_branch = commit
        self.remote_pr["head_sha"] = commit

    def uncertain_update(self, *, applied=False):
        self.seed_published()
        prepared = self.prepare()

        def timeout(*args):
            if applied:
                self.update_exact_branch(*args)
            raise TimeoutError("private-transport-detail")

        self.update.side_effect = timeout
        with self.assertRaises(p.PublicationError):
            self.publish(prepared)
        self.assertEqual("unknown", p.read(self.directory)["status"])
        return prepared

    def assert_not_integrated(self, record):
        delivery = delivery_state({**self.state, "publication": record})
        self.assertEqual("unverified", delivery["integration"])
        self.assertFalse(delivery["direct_integration_allowed"])

    def assert_pure_readiness(self):
        before = copy.deepcopy((self.state, self.binding, self.facts))
        self.assertIsNone(p.readiness(self.state, self.binding, self.facts))
        self.assertEqual(before, (self.state, self.binding, self.facts))
        self.facts_mock.assert_not_called()
        self.client_type.assert_not_called()
        self.fetch.assert_not_called()
        self.update.assert_not_called()
        self.assertEqual([], list(self.directory.iterdir()))

    def test_pure_readiness_accepts_previous_then_target_parents(self):
        self.assert_pure_readiness()

    def test_pure_readiness_accepts_previous_only_when_target_already_ancestor(self):
        self.facts.update(parents=[PREVIOUS], target_ancestor_of_previous=True)
        self.assert_pure_readiness()

    def test_readiness_requires_each_receipt_for_exact_repair_and_target(self):
        for receipt in ("development", "evaluation", "review", "approval"):
            for field, wrong in (("repair_id", NEXT_REPAIR_ID), ("target_sha", OTHER)):
                for missing in (False, True):
                    with self.subTest(receipt=receipt, field=field, missing=missing):
                        state = copy.deepcopy(self.state)
                        if missing:
                            del state[receipt][field]
                        else:
                            state[receipt][field] = wrong
                        with self.assertRaises(p.PublicationError):
                            p.readiness(state, self.binding, self.facts)

    def test_readiness_requires_verified_ancestry_and_target_equal_to_base(self):
        for field, value in (("id", "invalid"), ("previous_commit", "invalid"),
                             ("expected_head", "invalid"), ("target_sha", OTHER)):
            with self.subTest(field=field):
                state = copy.deepcopy(self.state)
                state["repair"][field] = value
                with self.assertRaises(p.PublicationError):
                    p.readiness(state, self.binding, self.facts)
        for value in (False, None, 1):
            with self.subTest(published_ancestor=value), self.assertRaises(p.PublicationError):
                p.readiness(self.state, self.binding, {**self.facts, "published_ancestor": value})
        facts = {key: value for key, value in self.facts.items() if key != "published_ancestor"}
        with self.assertRaises(p.PublicationError):
            p.readiness(self.state, self.binding, facts)

    def test_readiness_rejects_wrong_parent_shape_in_both_ancestry_cases(self):
        for ancestor, invalid in (
                (False, [[], [PREVIOUS], [BASE], [BASE, PREVIOUS], [PREVIOUS, OTHER]]),
                (True, [[], [BASE], [PREVIOUS, BASE], [OTHER]])):
            for parents in invalid:
                with self.subTest(ancestor=ancestor, parents=parents), self.assertRaises(p.PublicationError):
                    p.readiness(self.state, self.binding, {**self.facts, "parents": parents,
                                                          "target_ancestor_of_previous": ancestor})

    def test_incomplete_or_active_repair_cannot_prepare_or_publish(self):
        self.seed_published()
        prepared = self.prepare()
        original = copy.deepcopy(self.state)
        for changes in ({"status": "running"}, {"status": "rejected"},
                        {"active": True}, {"pending": ["approval"]}):
            with self.subTest(changes=changes):
                self.state = {**original, **changes}
                with self.assertRaises(p.PublicationError):
                    self.prepare()
                with self.assertRaises(p.PublicationError):
                    self.publish(prepared)
                self.assertEqual(prepared, p.read(self.directory))
        self.update.assert_not_called()

    def test_historical_candidate_approval_cannot_authorize_a_fresh_repair(self):
        self.seed_published()
        prepared = self.prepare()
        # Tree/context/policy still match: the old round alone must invalidate it.
        self.state["approval"]["repair_id"] = NEXT_REPAIR_ID
        with self.assertRaises(p.PublicationError):
            self.prepare()
        with self.assertRaises(p.PublicationError):
            self.publish(prepared)
        self.assertEqual(prepared, p.read(self.directory))
        self.update.assert_not_called()

    def test_prepare_preserves_same_pr_but_never_inherits_consent_or_writes_remote(self):
        prior = self.seed_published()
        before = copy.deepcopy(self.state)
        prepared = self.prepare()
        self.assertEqual("prepared", prepared["status"])
        self.assertEqual({"operation": "update", "repair_id": REPAIR_ID, "pr_number": 7,
                          "repository": "Owner/Product", "repository_id": 42,
                          "target_branch": "main", "target_sha": BASE, "branch": BRANCH,
                          "commit": COMMIT, "candidate_tree": TREE, "expected_head": PREVIOUS},
                         {key: value for key, value in prepared["proposal"].items()
                          if key not in {"id", "created_at"}})
        self.assertNotEqual(prior["proposal"]["id"], prepared["proposal"]["id"])
        self.assertEqual(prior["pr"], prepared["pr"])
        self.assertEqual(prior["branch_receipt"], prepared["branch_receipt"])
        self.assertEqual(prior["push_intent"], prepared["push_intent"])
        self.assertEqual(PREVIOUS, prepared["published_commit"])
        self.assertTrue(prepared["repair_pending"])
        self.assertNotIn("authorization", prepared)
        self.assertEqual({}, prepared["update_intent"])
        self.assertEqual(prepared, p.read(self.directory))
        self.assertEqual(before, self.state)
        self.fetch.assert_called_once_with(self.repo, "Owner/Product")
        self.client.get_pull_request.assert_called_once_with(7)
        self.update.assert_not_called()
        self.assertEqual(["publication.sqlite"], [path.name for path in self.directory.iterdir()])

    def test_prepare_rejects_missing_or_mismatched_previous_provenance(self):
        original = self.seed_published()
        for changes in ({"branch_receipt": {}, "push_intent": {}},
                        {"branch_receipt": {**original["branch_receipt"], "commit": OTHER},
                         "push_intent": {}},
                        {"branch_receipt": {},
                         "push_intent": {**original["push_intent"], "repository_id": 99}}):
            with self.subTest(changes=changes):
                retained = p._save(self.directory, {**original, **changes})
                with self.assertRaises(p.PublicationError):
                    self.prepare()
                self.assertEqual(retained, p.read(self.directory))
        self.client_type.assert_not_called()
        self.update.assert_not_called()

    def test_prepare_requires_original_retained_pr_identity(self):
        original = self.seed_published()
        for pr in ({}, own_pr(number=8, head_sha=PREVIOUS)):
            with self.subTest(pr=pr):
                retained = p._save(self.directory, {**original, "pr": pr})
                with self.assertRaises(p.PublicationError):
                    self.prepare()
                self.assertEqual(retained, p.read(self.directory))
        self.update.assert_not_called()

    def test_remote_pr_number_cannot_be_substituted_during_prepare_or_publish(self):
        self.seed_published()
        self.remote_pr["number"] = 8
        with self.assertRaises(p.PublicationError):
            self.prepare()
        self.remote_pr["number"] = 7
        prepared = self.prepare()
        self.remote_pr["number"] = 8
        with self.assertRaises(p.PublicationError):
            self.publish(prepared)
        self.assertEqual("blocked", p.read(self.directory)["status"])
        self.update.assert_not_called()

    def test_only_latest_explicit_proposal_authorizes_update(self):
        prior = self.seed_published()
        first = self.prepare()
        second = self.prepare()
        self.assertNotEqual(first["proposal"]["id"], second["proposal"]["id"])
        for authorization in ("", "unrelated", prior["proposal"]["id"], first["proposal"]["id"]):
            with self.subTest(authorization=authorization), self.assertRaises(p.PublicationError):
                p.publish(self.repo, self.directory, self.state, self.binding, authorization)
        self.assertEqual(second, p.read(self.directory))
        self.update.assert_not_called()

    def test_changed_repair_identity_or_candidate_invalidates_authorization(self):
        self.seed_published()
        prepared = self.prepare()
        original = copy.deepcopy(self.state)
        for field, value in (("repair.id", NEXT_REPAIR_ID), ("repair.pr_number", 8),
                             ("repair.expected_head", OTHER), ("repair.target_sha", OTHER),
                             ("final_commit", OTHER), ("candidate_tree", OTHER),
                             ("base_commit", OTHER)):
            with self.subTest(field=field):
                self.state = copy.deepcopy(original)
                parent = self.state
                parts = field.split(".")
                for part in parts[:-1]:
                    parent = parent[part]
                parent[parts[-1]] = value
                with self.assertRaises(p.PublicationError):
                    self.publish(prepared)
                self.assertEqual(prepared, p.read(self.directory))
        self.update.assert_not_called()

    def test_target_or_fetch_drift_denies_prepare_and_publish(self):
        prior = self.seed_published()
        for target, fetched in ((OTHER, BASE), (BASE, OTHER)):
            with self.subTest(target=target, fetched=fetched):
                p._save(self.directory, prior)
                self.target, self.fetch.return_value = target, fetched
                with self.assertRaises(p.PublicationError):
                    self.prepare()
                self.assertEqual(prior, p.read(self.directory))
                self.target, self.fetch.return_value = BASE, BASE
                prepared = self.prepare()
                self.target, self.fetch.return_value = target, fetched
                with self.assertRaises(p.PublicationError):
                    self.publish(prepared)
                blocked = p.read(self.directory)
                self.assertEqual("blocked", blocked["status"])
                self.assertEqual({}, blocked["update_intent"])
        self.update.assert_not_called()

    def test_head_or_branch_drift_denies_prepare_and_publish(self):
        prior = self.seed_published()
        for head, branch in ((OTHER, PREVIOUS), (PREVIOUS, OTHER),
                             (OTHER, OTHER), (PREVIOUS, None), (COMMIT, COMMIT)):
            with self.subTest(head=head, branch=branch):
                p._save(self.directory, prior)
                self.remote_pr["head_sha"], self.remote_branch = head, branch
                with self.assertRaises(p.PublicationError):
                    self.prepare()
                self.assertEqual(prior, p.read(self.directory))
                self.remote_pr["head_sha"], self.remote_branch = PREVIOUS, PREVIOUS
                prepared = self.prepare()
                self.remote_pr["head_sha"], self.remote_branch = head, branch
                with self.assertRaises(p.PublicationError):
                    self.publish(prepared)
                self.assertEqual("blocked", p.read(self.directory)["status"])
        self.update.assert_not_called()

    def test_closed_or_merged_pr_denies_prepare_and_publish_without_reopening(self):
        prior = self.seed_published()
        for merged in (False, True):
            with self.subTest(merged=merged):
                p._save(self.directory, prior)
                self.remote_pr.update(state="closed", merged=merged)
                with self.assertRaises(p.PublicationError):
                    self.prepare()
                self.assertEqual(prior, p.read(self.directory))
                self.remote_pr.update(state="open", merged=False)
                prepared = self.prepare()
                self.remote_pr.update(state="closed", merged=merged)
                with self.assertRaises(p.PublicationError):
                    self.publish(prepared)
                self.assertEqual("blocked", p.read(self.directory)["status"])
        self.update.assert_not_called()

    def test_update_intent_is_durable_inside_remote_call_and_updates_exact_same_pr(self):
        prior = self.seed_published()
        prepared = self.prepare()
        seen = []

        def update(*args):
            # p.read opens a separate read-only SQLite connection during the write.
            durable = p.read(self.directory)
            self.assertEqual("publishing", durable["status"])
            self.assertEqual("update_intent", durable["phase"])
            self.assertEqual(prepared["proposal"], durable["proposal"])
            self.assertEqual(prepared["proposal"]["id"], durable["authorization"]["id"])
            self.assertEqual(["update_existing_feature_branch"], durable["authorization"]["operations"])
            self.assertEqual("local_operator", durable["authorization"]["actor"])
            self.assertEqual({**prepared["proposal"],
                              "authorized_at": durable["authorization"]["authorized_at"]},
                             durable["update_intent"])
            self.assertEqual(prior["pr"], durable["pr"])
            self.assertEqual(PREVIOUS, durable["published_commit"])
            seen.append(durable)
            self.update_exact_branch(*args)

        self.update.side_effect = update
        record = self.publish(prepared)
        self.assertEqual(1, len(seen))
        self.assertEqual("pr_open", record["status"])
        self.assertEqual(7, record["pr"]["number"])
        self.assertEqual(prior["pr"]["url"], record["pr"]["url"])
        for value in (record["pr"]["head_sha"], record["published_commit"],
                      record["branch_commit"], record["branch_receipt"]["commit"]):
            self.assertEqual(COMMIT, value)
        self.assertFalse(record["repair_pending"])
        self.assertFalse(record["stale"])
        self.assertFalse(record["candidate_changed"])
        self.assertEqual(record, p.read(self.directory))
        self.assert_not_integrated(record)
        with self.assertRaises(p.PublicationError):
            self.publish(prepared)
        self.update.assert_called_once_with(self.repo, "Owner/Product", BRANCH, COMMIT, PREVIOUS)
        self.assertTrue(all(item == call(7) for item in self.client.get_pull_request.call_args_list))

    def test_lease_failure_is_unknown_with_retained_intent_and_never_retried(self):
        self.seed_published()
        prepared = self.prepare()
        self.update.side_effect = WorkspaceError("private-lease-rejection")
        with self.assertRaises(p.PublicationError):
            self.publish(prepared)
        unknown = p.read(self.directory)
        self.assertEqual("unknown", unknown["status"])
        self.assertTrue(unknown["stale"])
        self.assertEqual("update_intent", unknown["phase"])
        self.assertEqual(prepared["proposal"]["id"], unknown["update_intent"]["id"])
        self.assertEqual(PREVIOUS, unknown["branch_receipt"]["commit"])
        self.assertNotIn("private-lease", repr(unknown))
        with self.assertRaises(p.PublicationError):
            self.publish(prepared)
        with self.assertRaises(p.PublicationError):
            self.prepare()
        self.assertEqual(unknown, p.read(self.directory))
        self.update.assert_called_once()

    def test_refresh_unknown_reconciles_exact_updated_branch_without_retry(self):
        prepared = self.uncertain_update(applied=True)
        unknown = p.read(self.directory)
        record = self.refresh()
        self.assertEqual("pr_open", record["status"])
        self.assertEqual(COMMIT, record["pr"]["head_sha"])
        self.assertEqual(COMMIT, record["branch_receipt"]["commit"])
        self.assertEqual(COMMIT, record["published_commit"])
        self.assertEqual(unknown["update_intent"], record["update_intent"])
        self.assertFalse(record["repair_pending"])
        self.assertFalse(record["stale"])
        self.assertNotIn("private-transport", repr(record))
        self.assert_not_integrated(record)
        self.assertEqual("pr_open", self.refresh()["status"])
        with self.assertRaises(p.PublicationError):
            self.publish(prepared)
        with self.assertRaises(p.PublicationError):
            self.prepare()
        self.update.assert_called_once()

    def test_absent_update_old_branch_blocks_until_new_proposal_and_authorization(self):
        prepared = self.uncertain_update()
        observed = self.refresh()
        self.assertEqual("blocked", observed["status"])
        self.assertTrue(observed["repair_pending"])
        self.assertTrue(observed["stale"])
        self.assertTrue(observed["candidate_changed"])
        self.assertEqual(PREVIOUS, observed["pr"]["head_sha"])
        self.assertEqual(PREVIOUS, observed["published_commit"])
        self.assertEqual(COMMIT, observed["proposal"]["commit"])
        self.assertIn("new proposal", observed["error"])
        self.assert_not_integrated(observed)
        with self.assertRaises(p.PublicationError):
            self.publish(prepared)
        self.assertEqual("blocked", self.refresh()["status"])
        replacement = self.prepare()
        self.assertNotEqual(prepared["proposal"]["id"], replacement["proposal"]["id"])
        self.assertNotIn("authorization", replacement)
        self.assertEqual(observed["update_intent"], replacement["update_intent"])
        with self.assertRaises(p.PublicationError):
            self.publish(prepared)
        self.update.assert_called_once()
        self.update.side_effect = self.update_exact_branch
        self.assertEqual("pr_open", self.publish(replacement)["status"])
        self.assertEqual(2, self.update.call_count)

    def test_foreign_head_or_branch_refresh_stays_unknown_without_adoption(self):
        prepared = self.uncertain_update()
        retained = p.read(self.directory)
        for head, branch in ((OTHER, OTHER), (OTHER, PREVIOUS), (PREVIOUS, OTHER),
                             (COMMIT, OTHER), (OTHER, COMMIT), (COMMIT, None)):
            with self.subTest(head=head, branch=branch):
                self.remote_pr["head_sha"], self.remote_branch = head, branch
                record = self.refresh()
                self.assertEqual("unknown", record["status"])
                self.assertTrue(record["stale"])
                for key in ("proposal", "pr", "branch_receipt", "published_commit", "update_intent"):
                    self.assertEqual(retained[key], record[key])
                self.assert_not_integrated(record)
                with self.assertRaises(p.PublicationError):
                    self.prepare()
                with self.assertRaises(p.PublicationError):
                    self.publish(prepared)
        self.update.assert_called_once()

    def test_exact_remote_head_without_matching_update_intent_is_not_adopted(self):
        self.seed_published()
        prepared = self.prepare()
        self.remote_pr["head_sha"] = self.remote_branch = COMMIT
        changes = {"repository_id": 99, "repository": "Other/Product", "branch": "factory/abcdef012345",
                   "commit": OTHER, "expected_head": OTHER, "pr_number": 8, "repair_id": NEXT_REPAIR_ID}
        intents = [{}] + [{**prepared["proposal"], key: value} for key, value in changes.items()]
        for intent in intents:
            with self.subTest(intent=intent):
                p._save(self.directory, {**prepared, "status": "unknown", "update_intent": intent})
                record = self.refresh()
                self.assertEqual("unknown", record["status"])
                self.assertEqual(PREVIOUS, record["published_commit"])
                self.assertEqual(PREVIOUS, record["branch_receipt"]["commit"])
                self.assertEqual(PREVIOUS, record["pr"]["head_sha"])
                self.assert_not_integrated(record)
        self.update.assert_not_called()

    def test_postpush_target_advance_retains_update_but_never_claims_merge_readiness(self):
        self.seed_published()
        prepared = self.prepare()

        def update(*args):
            self.update_exact_branch(*args)
            self.target = OTHER

        self.update.side_effect = update
        record = self.publish(prepared)
        self.assertEqual("pr_open", record["status"])
        self.assertTrue(record["stale"])
        self.assertTrue(record["target_changed"])
        self.assertFalse(record["candidate_changed"])
        self.assertFalse(record["repair_pending"])
        self.assertEqual(COMMIT, record["published_commit"])
        self.assertEqual(BASE, record["proposal"]["target_sha"])
        self.assertIn("not a current merge-readiness", record["error"])
        self.assertFalse(record["pr"]["merged"])
        self.assert_not_integrated(record)
        self.assertTrue(self.refresh()["stale"])
        self.update.assert_called_once()

    def next_round(self, *, expected_head):
        self.state["repair"] = {**self.state["repair"], "id": NEXT_REPAIR_ID,
                                "previous_commit": COMMIT, "expected_head": expected_head}
        self.state.update(final_commit=NEXT_COMMIT, candidate_tree=NEXT_TREE)
        for key in ("development", "evaluation", "review", "approval"):
            self.state[key].update(repair_id=NEXT_REPAIR_ID, target_sha=BASE)
            if "candidate_tree" in self.state[key]:
                self.state[key]["candidate_tree"] = NEXT_TREE
        self.facts.update(head=NEXT_COMMIT, tree=NEXT_TREE, parents=[COMMIT],
                          target_ancestor_of_previous=True, published_ancestor=True)

    def test_repeated_local_round_keeps_old_observed_pr_until_latest_approved_final_is_updated(self):
        self.seed_published()
        first = self.prepare()
        pending = self.refresh()
        self.assertEqual("blocked", pending["status"])
        self.assertTrue(pending["repair_pending"])
        self.assertEqual(PREVIOUS, pending["pr"]["head_sha"])
        self.next_round(expected_head=PREVIOUS)
        self.assertIsNone(p.readiness(self.state, self.binding, self.facts))
        second = self.prepare()
        self.assertEqual(PREVIOUS, second["pr"]["head_sha"])
        self.assertEqual(PREVIOUS, second["published_commit"])
        self.assertTrue(second["repair_pending"])
        self.assertEqual(NEXT_COMMIT, second["proposal"]["commit"])
        self.assertEqual(NEXT_TREE, second["proposal"]["candidate_tree"])
        self.assertNotIn("authorization", second)
        with self.assertRaises(p.PublicationError):
            self.publish(first)
        self.update.assert_not_called()
        record = self.publish(second)
        self.assertEqual(NEXT_COMMIT, record["pr"]["head_sha"])
        self.assertEqual(NEXT_COMMIT, record["published_commit"])
        self.assertEqual(NEXT_TREE, self.state["approval"]["candidate_tree"])
        self.assertEqual(NEXT_REPAIR_ID, record["update_intent"]["repair_id"])
        self.assertEqual(7, record["pr"]["number"])
        self.assertFalse(record["repair_pending"])
        self.assertFalse(record["stale"])
        self.assert_not_integrated(record)
        self.update.assert_called_once_with(self.repo, "Owner/Product", BRANCH, NEXT_COMMIT, PREVIOUS)

    def test_second_published_round_requires_fresh_consent_and_latest_branch_receipt(self):
        self.seed_published()
        first = self.prepare()
        published = self.publish(first)
        self.next_round(expected_head=COMMIT)
        second = self.prepare()
        self.assertEqual(published["branch_receipt"], second["branch_receipt"])
        self.assertEqual(COMMIT, second["published_commit"])
        self.assertEqual(COMMIT, second["pr"]["head_sha"])
        self.assertEqual(COMMIT, second["proposal"]["expected_head"])
        self.assertNotIn("authorization", second)
        self.assertEqual(published["update_intent"], second["update_intent"])
        with self.assertRaises(p.PublicationError):
            self.publish(first)
        self.assertEqual(1, self.update.call_count)
        record = self.publish(second)
        self.assertEqual("pr_open", record["status"])
        self.assertEqual(NEXT_COMMIT, record["branch_receipt"]["commit"])
        self.assertEqual(NEXT_COMMIT, record["pr"]["head_sha"])
        self.assertEqual(7, record["pr"]["number"])
        self.assertFalse(record["repair_pending"])
        self.assert_not_integrated(record)
        self.assertEqual([call(self.repo, "Owner/Product", BRANCH, COMMIT, PREVIOUS),
                          call(self.repo, "Owner/Product", BRANCH, NEXT_COMMIT, COMMIT)],
                         self.update.call_args_list)

    def test_confirmed_branch_receipt_overrides_old_push_intent_in_pure_provenance(self):
        old = {"repository_id": 42, "repository": "Owner/Product",
               "branch": BRANCH, "commit": PREVIOUS}
        latest = {**old, "commit": COMMIT}
        record = {"branch_receipt": latest, "push_intent": old}
        before = copy.deepcopy((record, old, latest))
        self.assertTrue(p._branch_provenance(record, latest))
        self.assertFalse(p._branch_provenance(record, old))
        # Intent remains useful only when there is no confirmed receipt.
        for fallback in ({"push_intent": old}, {"branch_receipt": {}, "push_intent": old}):
            with self.subTest(fallback=fallback):
                self.assertTrue(p._branch_provenance(fallback, old))
                self.assertFalse(p._branch_provenance(fallback, latest))
        self.assertEqual(before, (record, old, latest))
        self.facts_mock.assert_not_called()
        self.client_type.assert_not_called()
        self.fetch.assert_not_called()
        self.update.assert_not_called()
        self.assertEqual([], list(self.directory.iterdir()))

    def test_confirmed_update_then_external_rollback_stays_unknown_and_cannot_resend(self):
        self.seed_published()
        prepared = self.prepare()
        published = self.publish(prepared)
        self.assertEqual(COMMIT, published["branch_receipt"]["commit"])
        self.assertEqual(PREVIOUS, published["push_intent"]["commit"])
        self.remote_pr["head_sha"] = self.remote_branch = PREVIOUS
        # Even before refresh, the old initial intent cannot authorize provenance.
        with self.assertRaises(p.PublicationError):
            self.prepare()
        self.assertEqual(published, p.read(self.directory))
        for _ in range(2):
            observed = self.refresh()
            self.assertEqual("unknown", observed["status"])
            self.assertTrue(observed["stale"])
            for key in ("proposal", "pr", "branch_receipt", "push_intent", "update_intent",
                        "published_commit", "branch_commit"):
                self.assertEqual(published[key], observed[key])
            self.assert_not_integrated(observed)
            with self.assertRaises(p.PublicationError):
                self.prepare()
            with self.assertRaises(p.PublicationError):
                self.publish(prepared)
            self.assertEqual(observed, p.read(self.directory))
        self.update.assert_called_once_with(self.repo, "Owner/Product", BRANCH, COMMIT, PREVIOUS)

    def test_terminal_old_pr_with_deleted_branch_never_integrates_unpublished_repair(self):
        for merged, expected in ((True, "pr_merged"), (False, "pr_closed")):
            with self.subTest(merged=merged):
                self.seed_published()
                self.remote_pr = own_pr(head_sha=PREVIOUS)
                self.remote_branch = PREVIOUS
                prepared = self.prepare()
                self.remote_pr.update(state="closed", merged=merged,
                                      merged_at="2026-11-02T11:00:00Z" if merged else None)
                self.remote_branch = None
                record = self.refresh()
                self.assertEqual(expected, record["status"])
                self.assertEqual(self.remote_pr, record["pr"])
                self.assertTrue(record["repair_pending"])
                self.assertTrue(record["stale"])
                self.assertTrue(record["candidate_changed"])
                self.assertEqual(PREVIOUS, record["published_commit"])
                self.assertEqual(PREVIOUS, record["branch_receipt"]["commit"])
                self.assertEqual(COMMIT, record["proposal"]["commit"])
                self.assertIn("local repair was not integrated", record["error"])
                delivery = delivery_state({**self.state, "publication": record})
                self.assertEqual(expected, delivery["status"])
                self.assertEqual("merged" if merged else "closed", delivery["pull_request"])
                self.assertEqual("PR merged — local repair not integrated" if merged else
                                 "PR closed without merge — awaiting human direction", delivery["label"])
                self.assert_not_integrated(record)
                self.assertEqual(record, p.read(self.directory))
                with self.assertRaises(p.PublicationError):
                    self.prepare()
                with self.assertRaises(p.PublicationError):
                    self.publish(prepared)
                self.assertEqual(record, p.read(self.directory))
        self.update.assert_not_called()

    def test_late_uncertain_completion_after_reprepare_uses_old_intent_not_old_consent(self):
        first = self.uncertain_update()
        unknown = p.read(self.directory)
        observed = self.refresh()
        self.assertEqual("blocked", observed["status"])
        self.assertEqual(PREVIOUS, observed["pr"]["head_sha"])
        second = self.prepare()
        self.assertNotEqual(first["proposal"]["id"], second["proposal"]["id"])
        self.assertEqual(COMMIT, second["proposal"]["commit"])
        self.assertEqual(unknown["update_intent"], second["update_intent"])
        self.assertEqual(first["proposal"]["id"], second["update_intent"]["id"])
        self.assertNotIn("authorization", second)
        with self.assertRaises(p.PublicationError):
            self.publish(first)
        self.assertEqual(second, p.read(self.directory))
        self.update.assert_called_once()
        # The original timed-out operation completes remotely, not a new push.
        self.remote_pr["head_sha"] = self.remote_branch = COMMIT
        reconciled = self.refresh()
        self.assertEqual("pr_open", reconciled["status"])
        self.assertEqual(second["proposal"], reconciled["proposal"])
        self.assertEqual(unknown["update_intent"], reconciled["update_intent"])
        self.assertNotIn("authorization", reconciled)
        self.assertEqual(COMMIT, reconciled["pr"]["head_sha"])
        self.assertEqual(COMMIT, reconciled["published_commit"])
        self.assertEqual(COMMIT, reconciled["branch_receipt"]["commit"])
        self.assertFalse(reconciled["repair_pending"])
        self.assertFalse(reconciled["stale"])
        self.assert_not_integrated(reconciled)
        for prepared in (first, second):
            with self.subTest(proposal=prepared["proposal"]["id"]), self.assertRaises(p.PublicationError):
                self.publish(prepared)
        self.assertEqual(reconciled, p.read(self.directory))
        self.update.assert_called_once_with(self.repo, "Owner/Product", BRANCH, COMMIT, PREVIOUS)
