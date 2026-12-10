"""Typed results shared by Pydantic AI stages and the persisted workflow.

These contracts describe a stage's evidence, not permission to advance the
workflow. LangGraph still decides transitions and requires actual evaluation
and an exact-candidate human decision before finalization.
"""

from __future__ import annotations

from typing import Annotated, Literal, Self

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints, model_validator


MAX_RESULT_CHARS = 200_000


def _nonblank(value: str) -> str:
    if not value.strip():
        raise ValueError("Text must contain a non-whitespace character.")
    return value


Summary = Annotated[
    str,
    StringConstraints(strict=True, min_length=1, max_length=12_000),
    AfterValidator(_nonblank),
]
Detail = Annotated[
    str,
    StringConstraints(strict=True, min_length=1, max_length=6_000),
    AfterValidator(_nonblank),
]
DetailList = Annotated[list[Detail], Field(max_length=60)]
FindingPath = Annotated[str, StringConstraints(strict=True, max_length=1_000)]


class StrictResult(BaseModel):
    """Refuse coercion and unrecognized claims at the model/workflow boundary."""

    model_config = ConfigDict(strict=True, extra="forbid")


class StageResult(StrictResult):
    summary: Summary


class ContextSource(StrictResult):
    kind: Literal["task", "repository", "clarification", "human_direction", "legacy_answer"]
    origin: str
    content: str
    digest: str
    questions: list[str] = Field(default_factory=list)
    omission: str = ""


class ContextReference(StrictResult):
    reference: str
    status: Literal["unavailable", "repository", "human_supplied", "not_input"]
    source_digest: str = ""


class RunContext(StrictResult):
    schema_version: Literal[1] = 1
    run_id: str
    project: str
    revision: str
    sources: list[ContextSource]
    references: list[ContextReference] = Field(default_factory=list)
    needs_context: list[str] = Field(default_factory=list)
    provenance: Literal["recorded", "legacy_reconstructed"] = "recorded"


class AnalysisResult(StageResult):
    acceptance_criteria: DetailList
    plan: DetailList
    questions: DetailList

    @model_validator(mode="after")
    def ready_analysis_has_a_plan(self) -> Self:
        if not self.questions and (not self.acceptance_criteria or not self.plan):
            raise ValueError("Ready analysis requires acceptance criteria and a plan.")
        return self


class DevelopmentResult(StageResult):
    """A description of edits; the worker/evaluator verify files and checks."""


class ReviewFinding(StrictResult):
    severity: Literal["blocking", "warning", "info"]
    message: Detail
    path: FindingPath


class AcceptanceReference(StrictResult):
    kind: Literal["check", "inspection"]
    reference: Detail


class AcceptanceAssessment(StrictResult):
    criterion_id: Detail
    assessment: Literal["satisfied", "partial", "unverified", "manual_verification", "not_satisfied"]
    rationale: Detail
    references: Annotated[list[AcceptanceReference], Field(max_length=60)] = Field(default_factory=list)
    gaps: DetailList = Field(default_factory=list)
    manual_verification: DetailList = Field(default_factory=list)


class ReviewResult(StageResult):
    passed: bool
    findings: Annotated[list[ReviewFinding], Field(max_length=100)]
    acceptance: Annotated[list[AcceptanceAssessment], Field(max_length=60)] = Field(default_factory=list)

    @model_validator(mode="after")
    def blocking_findings_fail_review(self) -> Self:
        if any(finding.severity == "blocking" for finding in self.findings):
            self.passed = False
        return self


STAGE_RESULTS: dict[str, type[StageResult]] = {
    "analyze": AnalysisResult,
    "develop": DevelopmentResult,
    "review": ReviewResult,
}


def parse_stage_result(content: str, phase: str) -> StageResult:
    """Validate bounded JSON (optionally fenced) into the phase's typed result.

    ``model_dump(mode="json")`` gives the plain JSON-compatible dictionary used
    by existing graph checkpoints. Pydantic ``ValidationError`` is a
    ``ValueError`` and can be handled by a bounded output-repair path.
    """
    if not isinstance(content, str) or len(content) > MAX_RESULT_CHARS:
        raise ValueError("The agent did not return a bounded JSON result.")
    try:
        result_type = STAGE_RESULTS[phase]
    except KeyError as exc:
        raise ValueError(f"Unknown stage result type: {phase!r}.") from exc

    text = content.strip()
    if text.startswith("```") and text.endswith("```"):
        if "\n" not in text:
            raise ValueError("The agent returned an empty fenced result.")
        text = text.split("\n", 1)[1].rsplit("```", 1)[0].strip()
    return result_type.model_validate_json(text)
