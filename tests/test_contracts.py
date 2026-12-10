"""Regression checks for model output crossing into durable workflow state."""

from __future__ import annotations

import json
import unittest

from pydantic import ValidationError

from local_factory.contracts import (
    MAX_RESULT_CHARS,
    AnalysisResult,
    DevelopmentResult,
    ReviewResult,
    parse_stage_result,
)


ANALYSIS = {
    "summary": "Implement normalization.",
    "acceptance_criteria": ["Trim and lowercase."],
    "plan": ["Update the helper and its tests."],
    "questions": [],
}
REVIEW = {"summary": "The evidence is consistent.", "passed": True, "findings": []}


class StageContractTests(unittest.TestCase):
    def test_legacy_review_and_nested_evidence_defaults_remain_compatible(self):
        legacy = parse_stage_result(json.dumps(REVIEW), "review")
        self.assertEqual([], legacy.acceptance)
        partial = {**REVIEW, "acceptance": [{
            "criterion_id": "AC-1", "assessment": "unverified", "rationale": "No evidence yet.",
        }]}
        parsed = parse_stage_result(json.dumps(partial), "review")
        assessment = parsed.acceptance[0]
        self.assertEqual([], assessment.references)
        self.assertEqual([], assessment.gaps)
        self.assertEqual([], assessment.manual_verification)
        self.assertEqual(parsed, ReviewResult.model_validate_json(parsed.model_dump_json()))

    def test_typed_analysis_round_trips_to_existing_checkpoint_shape(self):
        parsed = parse_stage_result(json.dumps(ANALYSIS), "analyze")
        self.assertIsInstance(parsed, AnalysisResult)
        self.assertEqual(parsed.model_dump(mode="json"), ANALYSIS)
        restored = AnalysisResult.model_validate_json(parsed.model_dump_json())
        self.assertEqual(restored, parsed)

    def test_unresolved_questions_can_pause_but_ready_analysis_needs_a_plan(self):
        question = {"summary": "Need a business rule.", "acceptance_criteria": [],
                    "plan": [], "questions": ["What happens when consent is absent?"]}
        parsed = parse_stage_result(json.dumps(question), "analyze")
        self.assertEqual(parsed.questions, question["questions"])
        for field in ("acceptance_criteria", "plan"):
            with self.subTest(field=field), self.assertRaises(ValidationError):
                parse_stage_result(json.dumps({**ANALYSIS, field: []}), "analyze")

    def test_blocking_finding_overrides_a_model_claim_that_review_passed(self):
        result = {**REVIEW, "findings": [{
            "severity": "blocking", "message": "Retries can create duplicate contacts.",
            "path": "SyncService.cs",
        }]}
        parsed = parse_stage_result(json.dumps(result), "review")
        self.assertIsInstance(parsed, ReviewResult)
        self.assertFalse(parsed.passed)
        self.assertFalse(parsed.model_dump(mode="json")["passed"])

    def test_warnings_never_turn_a_failed_review_into_a_pass(self):
        result = {**REVIEW, "passed": False, "findings": [{
            "severity": "warning", "message": "Required evidence is incomplete.", "path": "",
        }]}
        self.assertFalse(parse_stage_result(json.dumps(result), "review").passed)
        result["passed"] = True
        self.assertTrue(parse_stage_result(json.dumps(result), "review").passed)

    def test_passed_requires_a_real_boolean_on_the_json_boundary(self):
        for value in ("true", "false", 1, 0, None, []):
            with self.subTest(value=value), self.assertRaises(ValidationError):
                parse_stage_result(json.dumps({**REVIEW, "passed": value}), "review")

    def test_unknown_claims_and_unknown_severities_are_rejected(self):
        candidates = [
            ("develop", {"summary": "Implemented.", "approved": True}),
            ("analyze", {**ANALYSIS, "skip_evaluation": True}),
            ("review", {**REVIEW, "findings": [{
                "severity": "critical", "message": "Defect.", "path": "a.cs",
            }]}),
            ("review", {**REVIEW, "findings": [{
                "severity": "info", "message": "Observation.", "path": "a.cs", "resolved": True,
            }]}),
        ]
        for phase, value in candidates:
            with self.subTest(phase=phase, value=value), self.assertRaises(ValidationError):
                parse_stage_result(json.dumps(value), phase)

    def test_empty_or_coerced_text_cannot_become_a_valid_result(self):
        for value in ("", " \n\t", 12, False, None):
            with self.subTest(value=value), self.assertRaises(ValidationError):
                parse_stage_result(json.dumps({"summary": value}), "develop")
            with self.subTest(item=value), self.assertRaises(ValidationError):
                parse_stage_result(json.dumps({**ANALYSIS, "plan": [value]}), "analyze")
        with self.assertRaises(ValidationError):
            parse_stage_result(json.dumps({**ANALYSIS, "questions": "No questions."}), "analyze")

    def test_result_fields_and_collections_are_bounded(self):
        candidates = [
            ("develop", {"summary": "x" * 12_001}),
            ("analyze", {**ANALYSIS, "plan": ["x" * 6_001]}),
            ("analyze", {**ANALYSIS, "questions": ["Question?"] * 61}),
            ("review", {**REVIEW, "findings": [{
                "severity": "info", "message": "Observation.", "path": "a" * 1_001,
            }]}),
            ("review", {**REVIEW, "findings": [{
                "severity": "info", "message": "Observation.", "path": "",
            }] * 101}),
        ]
        for phase, value in candidates:
            with self.subTest(phase=phase), self.assertRaises(ValidationError):
                parse_stage_result(json.dumps(value), phase)

    def test_review_evidence_constraints_remain_enforced_after_wire_normalization(self):
        assessment = {"criterion_id": "AC-1", "assessment": "unverified", "rationale": "No evidence."}
        invalid_assessments = [
            {**assessment, "assessment": "invented"},
            {**assessment, "rationale": "x" * 6_001},
            {**assessment, "gaps": ["gap"] * 61},
            {**assessment, "manual_verification": ["verify"] * 61},
            {**assessment, "references": [{"kind": "check", "reference": "check-1"}] * 61},
            {**assessment, "references": [{"kind": "check", "reference": "x" * 6_001}]},
        ]
        for index, invalid in enumerate(invalid_assessments):
            with self.subTest(case=index), self.assertRaises(ValidationError):
                parse_stage_result(json.dumps({**REVIEW, "acceptance": [invalid]}), "review")

    def test_fenced_results_remain_compatible_without_weakening_validation(self):
        parsed = parse_stage_result(' \n```json\n{"summary": "Implemented."}\n```\n', "develop")
        self.assertIsInstance(parsed, DevelopmentResult)
        self.assertEqual(parsed.summary, "Implemented.")
        with self.assertRaises(ValidationError):
            parse_stage_result('```json\n{"summary": " "}\n```', "develop")

    def test_malformed_or_oversized_envelopes_fail_before_checkpointing(self):
        for content in (None, {}, '```', '[]', 'null', '{', '"text"'):
            with self.subTest(content=content), self.assertRaises(ValueError):
                parse_stage_result(content, "develop")
        with self.assertRaisesRegex(ValueError, "bounded JSON"):
            parse_stage_result(" " * (MAX_RESULT_CHARS + 1), "develop")
        with self.assertRaisesRegex(ValueError, "Unknown stage"):
            parse_stage_result('{"summary":"Ready."}', "approve")


if __name__ == "__main__":
    unittest.main()
