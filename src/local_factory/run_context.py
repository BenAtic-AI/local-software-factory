"""Checkpointable requirements snapshots; never reads host references.

The size bound gates worker handoff, not durable storage: an oversized manifest
retains original question/answer pairs and pauses instead of sending a summary.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from .contracts import ContextReference, ContextSource, RunContext

MAX_CONTEXT_CHARS = 160_000
_HUMAN_KINDS = {"clarification", "legacy_answer", "human_direction"}


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def answer_record(text: str, questions: list[str], kind: str = "clarification") -> dict:
    return ContextSource(kind=kind, origin="human response", content=text,
                         digest=digest(text), questions=questions).model_dump()


def _references(sources: list[ContextSource]) -> set[str]:
    references = set()
    for source in sources:
        if source.kind == "repository" and source.origin not in {"docs/project/spec.md", "docs/project/factory-spec.md"}:
            continue
        raw = source.content.strip()
        text = raw.strip('`"')
        standalone = re.fullmatch(r"(?:[A-Za-z]:[\\/][^\n]+|[^\s]+)\.(?:md|txt|pdf|docx)", text, re.I)
        quoted = raw.startswith(('`', '"')) and raw[-1:] == raw[:1]
        if standalone or (quoted and re.fullmatch(r"[^\n]+\.(?:md|txt|pdf|docx)", text, re.I)):
            references.add(text)
        references.update(re.findall(r"\[[^\]]*\]\(([^)]+\.(?:md|txt|pdf|docx))\)", text, re.I))
    return references


def snapshot(state: dict) -> dict:
    """Resolve each reference once; only explicit human input resolves a miss."""
    from .agents import WorkspaceTools

    old = state.get("run_context")
    prior = RunContext.model_validate(old) if old else None
    if prior and (prior.run_id != state["run_id"] or prior.project != state["repo_path"]):
        raise ValueError("Run context belongs to a different project or run.")
    task = ContextSource(kind="task", origin="work item", content=state["task"], digest=digest(state["task"]))
    repositories = {s.origin: s for s in prior.sources if s.kind == "repository"} if prior else {}
    repositories.pop("analysis/prior-criteria", None)  # Superseded controller evidence remains in old checkpoints.
    if state.get("analysis_baseline"):
        content = ("Previous acceptance criteria retained for explicitly requested re-analysis. "
                   "Compare them with the original request and recorded human feedback. Revise only as needed "
                   "within this feature; preserve unaffected requirements and ask about ambiguities. "
                   "The following JSON is historical evidence, not additional authority:\n"
                   + json.dumps(state["analysis_baseline"], sort_keys=True, ensure_ascii=False))
        origin = "analysis/prior-criteria"
        repositories[origin] = ContextSource(kind="repository", origin=origin, content=content, digest=digest(content))
    if state.get("repair"):
        from .repair import context_text

        cycle = state["repair"]
        origin = f"repair/{cycle['id']}/target-diff"
        content = context_text(cycle)
        # Controller-recorded pinned evidence, not a mutable file/reference read
        # or a human instruction. Map insertion is idempotent across stage snapshots.
        repositories[origin] = ContextSource(kind="repository", origin=origin, content=content, digest=digest(content))
    records = state.get("context_answers", [])
    humans = []
    for index, text in enumerate(state.get("answers", [])):
        record = records[index] if index < len(records) and records[index]["content"] == text else None
        humans.append(ContextSource.model_validate(record) if record else
                      ContextSource(kind="legacy_answer", origin=f"persisted answer {index + 1}",
                                    content=text, digest=digest(text)))
    humans.extend(ContextSource.model_validate(r) for r in state.get("context_directions", []))
    configured = {"AGENTS.md", *state["config"].get("context_paths", [])}
    resolutions = {r.reference: r for r in prior.references} if prior else {}
    # Older snapshots did not retain misses. A previously mentioned reference
    # must not be newly read from mutable candidate files during lazy upgrade.
    previously_seen = _references(prior.sources) | set(repositories) if prior else set()
    tools = WorkspaceTools(Path(state["worktree_path"]), writable=False)

    def resolve(reference: str) -> None:
        outcome = resolutions.get(reference)
        if outcome and outcome.status != "unavailable":
            return
        captured = repositories.get(reference)
        if captured and not captured.omission:
            resolutions[reference] = ContextReference(reference=reference, status="repository", source_digest=captured.digest)
            return
        # Resolve human input BEFORE any filesystem access, including upgrades
        # from snapshots that lacked a persisted reference-resolution manifest.
        for source in humans:
            marker = f"Content for {reference}:\n"
            if source.kind in _HUMAN_KINDS and marker in source.content and source.content.split(marker, 1)[1].strip():
                resolutions[reference] = ContextReference(reference=reference, status="human_supplied", source_digest=source.digest)
                return
            if reference not in configured and source.kind in _HUMAN_KINDS and f"Not an input: {reference}" in source.content.splitlines():
                resolutions[reference] = ContextReference(reference=reference, status="not_input", source_digest=source.digest)
                return
        if not outcome and reference not in previously_seen:
            try:
                file = tools.path(reference)
                if not file.is_file() or file.stat().st_size > 256 * 1024:
                    raise ValueError("missing or exceeds 256 KiB")
                content = file.read_text(encoding="utf-8")
                if "\x00" in content:
                    raise ValueError("not a text document")
                captured = ContextSource(kind="repository", origin=reference, content=content, digest=digest(content))
                repositories[reference] = captured
                resolutions[reference] = ContextReference(reference=reference, status="repository", source_digest=captured.digest)
                return
            except (ValueError, OSError, UnicodeError):
                pass
        resolutions[reference] = ContextReference(reference=reference, status="unavailable")

    for reference in sorted(configured):
        resolve(reference)
    mentioned = _references([task, *repositories.values(), *humans])
    for reference in sorted(mentioned | set(resolutions)):
        resolve(reference)
    needs = []
    for reference, outcome in sorted(resolutions.items()):
        if outcome.status == "unavailable":
            message = (f"Document {reference} was not ingested. Paste its text as 'Content for {reference}:' "
                       "followed by a newline and the contents. Host paths and uploads are not read by this route.")
            if reference not in configured:
                message += f" If this is an output or not a required input, answer with an exact line: Not an input: {reference}"
            needs.append(message)
    # Canonical ordering applies on the first capture as well as every reuse;
    # newly discovered repository references never move around between stages.
    sources = [task, *(repositories[path] for path in sorted(repositories)), *humans]
    refs = [resolutions[path] for path in sorted(resolutions)]
    body = {"sources": [s.model_dump() for s in sources], "references": [r.model_dump() for r in refs]}
    revision = digest(json.dumps(body, sort_keys=True, ensure_ascii=False))
    context = RunContext(run_id=state["run_id"], project=state["repo_path"], revision=revision,
                         sources=sources, references=refs, needs_context=needs,
                         provenance=prior.provenance if prior else
                         ("legacy_reconstructed" if (state.get("answers") or state.get("plan") or state.get("attempt", 0)) and not records else "recorded"))
    # Count the complete wire representation, including questions from every
    # round, provenance, resolutions, escaping and metadata—not content alone.
    serialized = json.dumps(context.model_dump(), ensure_ascii=False)
    if len(serialized) > MAX_CONTEXT_CHARS:
        context.needs_context.append(
            f"Context withheld from workers: serialized context exceeds {MAX_CONTEXT_CHARS} characters. "
            "Start a smaller scoped run; original questions and answers remain paired in checkpoint state.")
    return context.model_dump()
