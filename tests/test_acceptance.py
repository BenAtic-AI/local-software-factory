"""Truthful per-criterion review evidence without a new approval policy."""
import copy
from pathlib import Path
import tempfile
import unittest

from local_factory.acceptance import criteria_for, validate_acceptance
from local_factory.agents import WorkspaceTools
from local_factory.run_view import _acceptance


class AcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "a.py").write_text("answer = 42\n", encoding="utf-8")
        self.plan = {"context_revision": "r1", "acceptance_criteria": ["A", "B"]}
        self.plan["criteria"] = criteria_for(self.plan, "r1")
        self.evaluation = {"candidate_tree": "tree", "context_revision": "r1", "checks": [
            {"id": "check1", "name": "tests", "passed": True, "tests_executed": 3}]}
        self.item = {"criterion_id": self.plan["criteria"][0]["id"], "assessment": "satisfied",
                     "rationale": "The check supports the behavior, but is not individual coverage proof.",
                     "references": [{"kind": "check", "reference": "check1"}]}

    def validate(self, review):
        return validate_acceptance(review, self.plan, self.evaluation, "tree", "r1", self.root)

    def test_identities_survive_reorder_and_insertion_but_not_revision(self):
        old = self.plan["criteria"]
        reordered = criteria_for({"acceptance_criteria": ["B", "new", "A"]}, "r1")
        self.assertEqual(old[0], reordered[2])
        self.assertEqual(old[1], reordered[0])
        self.assertNotEqual(old, criteria_for(self.plan, "r2"))
        duplicates = criteria_for({"acceptance_criteria": ["A", "A"]}, "r1")
        self.assertNotEqual(duplicates[0]["id"], duplicates[1]["id"])

    def test_command_support_is_not_per_test_proof_and_missing_is_explicit(self):
        result = self.validate({"acceptance": [self.item]})
        self.assertEqual("command", result[0]["resolved_references"][0]["scope"])
        self.assertEqual("unverified", result[1]["assessment"])
        self.assertTrue(result[1]["gaps"])
        self.evaluation["checks"][0]["passed"] = False
        self.assertEqual("failed", self.validate({"acceptance": [self.item]})[0]["resolved_references"][0]["status"])

    def test_unknown_duplicate_and_stale_references_rejected(self):
        for mutate in ("unknown", "duplicate", "candidate", "context", "criterion"):
            with self.subTest(mutate=mutate):
                item = copy.deepcopy(self.item)
                evaluation = copy.deepcopy(self.evaluation)
                items = [item]
                if mutate == "unknown": item["references"][0]["reference"] = "invented"
                if mutate == "duplicate": items.append(item)
                if mutate == "candidate": evaluation["candidate_tree"] = "stale"
                if mutate == "context": evaluation["context_revision"] = "stale"
                if mutate == "criterion": item["criterion_id"] = "invented"
                with self.assertRaises(ValueError):
                    validate_acceptance({"acceptance": items}, self.plan, evaluation, "tree", "r1", self.root)

    def test_inspection_requires_actual_read_and_matching_bytes_and_safe_path(self):
        self.item["references"] = [{"kind": "inspection", "reference": "a.py"}]
        with self.assertRaises(ValueError): self.validate({"acceptance": [self.item]})
        tools = WorkspaceTools(self.root, writable=False)
        tools.read_file("a.py")
        review = {"acceptance": [self.item], "inspections": tools.inspections}
        self.assertEqual("inspected", self.validate(review)[0]["resolved_references"][0]["status"])
        (self.root / "a.py").write_text("changed", encoding="utf-8")
        with self.assertRaises(ValueError): self.validate(review)
        self.item["references"][0]["reference"] = "../escape"
        with self.assertRaises(ValueError): self.validate(review)

    def test_gap_and_manual_states_require_explanations(self):
        for assessment in ("partial", "unverified", "not_satisfied", "manual_verification"):
            self.item.update(assessment=assessment, gaps=[], manual_verification=[])
            with self.assertRaises(ValueError): self.validate({"acceptance": [self.item]})
            self.item.update(gaps=["No individual coverage"], manual_verification=["Exercise boundary inputs"])
            self.assertEqual(assessment, self.validate({"acceptance": [self.item]})[0]["assessment"])

    def test_inspection_ranges_distinguish_single_line_excerpt_character_limit_and_full_read(self):
        self.item["references"] = [{"kind": "inspection", "reference": "a.py"}]
        for text, start, end, expected_range, full in (
            ("first\nsecond\nthird\n", 2, 2,
             {"startLine": 2, "endLine": 2, "characters": 6, "characterTruncated": False}, False),
            ("x" * 40000 + "\n", 1, 400,
             {"startLine": 1, "endLine": 1, "characters": 32000, "characterTruncated": True}, False),
            ("first\nsecond\nthird\n", 1, 400,
             {"startLine": 1, "endLine": 3, "characters": 18, "characterTruncated": False}, True),
            ("x" * 31999 + "\ntail\n", 1, 400,
             {"startLine": 1, "endLine": 1, "characters": 32000, "characterTruncated": True}, False),
        ):
            with self.subTest(start=start, length=len(text)):
                (self.root / "a.py").write_text(text, encoding="utf-8")
                tools = WorkspaceTools(self.root, writable=False)
                returned = tools.read_file("a.py", start, end)
                result = self.validate({"acceptance": [self.item], "inspections": tools.inspections})
                ref = result[0]["resolved_references"][0]
                self.assertEqual([expected_range], ref["observedRanges"])
                self.assertEqual(full, ref["fullRead"])
                self.assertEqual(not full, ref["truncated"])
                self.assertEqual(not full, returned["truncated"])
                self.assertEqual(len(returned["content"]), ref["observedRanges"][0]["characters"])
                state = {"plan": self.plan, "candidate_tree": "tree", "run_context": {"revision": "r1"},
                         "review": {"candidate_tree": "tree", "context_revision": "r1", "acceptance": result}}
                self.assertEqual(ref, _acceptance(state)[0]["references"][0])

    def test_multiple_inspection_reads_preserve_ranges_and_reset_on_changed_bytes(self):
        path = self.root / "a.py"
        path.write_text("first\nsecond\nthird\n", encoding="utf-8")
        tools = WorkspaceTools(self.root, writable=False)
        tools.read_file("a.py", 1, 1)
        tools.read_file("a.py", 2, 3)
        self.assertEqual(2, len(tools.inspections["a.py"]["observedRanges"]))
        self.assertFalse(tools.inspections["a.py"]["fullRead"])
        tools.read_file("a.py")
        self.assertTrue(tools.inspections["a.py"]["fullRead"])
        path.write_text("changed\nsecond\n", encoding="utf-8")
        tools.read_file("a.py", 1, 1)
        self.assertEqual(1, len(tools.inspections["a.py"]["observedRanges"]))
        self.assertFalse(tools.inspections["a.py"]["fullRead"])

    def test_old_criterion_revision_cannot_be_used_for_new_assessment(self):
        with self.assertRaisesRegex(ValueError, "requirements revision"):
            validate_acceptance({"acceptance": [self.item]}, self.plan, self.evaluation, "tree", "r2", self.root)

    def test_view_legacy_stale_and_reviewed_are_truthful(self):
        self.assertEqual("not_mapped", _acceptance({"plan": {"acceptance_criteria": ["A"]}})[0]["status"])
        review = {"candidate_tree": "tree", "context_revision": "r1",
                  "acceptance": self.validate({"acceptance": [self.item]})}
        state = {"plan": self.plan, "review": review, "candidate_tree": "tree", "run_context": {"revision": "r1"}}
        self.assertEqual("reviewed", _acceptance(state)[0]["status"])
        for key in ("candidate_tree", "context_revision"):
            stale = copy.deepcopy(state)
            stale["review"][key] = "stale"
            self.assertEqual("unverified", _acceptance(stale)[0]["status"])
        self.assertEqual([], validate_acceptance({}, {"acceptance_criteria": ["A"]}, {}, "tree", "r1", self.root))
