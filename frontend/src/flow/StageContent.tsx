import { useState } from "react";
import type { RunResponse } from "../types";
import { Fact } from "../components/common";
import { reviewFindingGuidance, reviewFindingLabel } from "../reviewFindingLabels";
import { Attempt, CheckCard, Criterion, Diff } from "./ReviewModal";

export const stageTabs = {
  analyze: [["questions", "Questions & answers"], ["plan", "Plan & criteria"]],
  develop: [["overview", "Overview"], ["changes", "Files & changes"]],
  evaluate: [["checks", "Checks"], ["coverage", "Coverage"]],
  agent_review: [["summary", "Summary"], ["findings", "Findings"], ["criteria", "Criteria"]],
  commit: [["delivery", "Delivery"], ["publication", "Publication & repair"], ["history", "Publication history"]],
  operations: [["actions", "Available actions"]],
  diagnostics: [],
} as const;
export type StageSurface = keyof typeof stageTabs;

export function clarificationIdentity(run: RunResponse) {
  return JSON.stringify([run.state.run_id, run.state.repair?.id,
    run.view.activity.filter(event => event.stepId === "analyze" && ["stage_started", "stage_completed"].includes(event.kind)).at(-1)?.id,
    run.state.plan?.context_revision, run.state.plan?.criteria_changes?.context_revision, run.state.answers?.length,
    run.state.interrupts?.find(item => item.kind === "clarification")?.questions || run.state.plan?.questions || []]);
}

function TextList({ items, empty }: { items: string[]; empty: string }) {
  return items.length ? <ul className="fr-scope-list">{items.map((item, index) => <li className="fr-request" key={index}>{item}</li>)}</ul> : <p className="fr-context-empty">{empty}</p>;
}

export function AnalysisHistory({ run }: { run: RunResponse }) {
  const events = run.view.activity.filter(event => event.stepId === "analyze");
  const records = run.state.context_answers || [];
  const answers = run.state.answers || records.map(record => record.content);
  return <section className="fr-section"><p className="fr-section-label">Previous clarification & analysis history</p>
    {answers.length ? answers.map((answer, index) => {
      const record = records[index]?.content === answer ? records[index] : undefined;
      return <article className="fs-qa" key={index}><h4>{record?.kind === "human_direction" ? "Recorded human direction" : `Recorded answer ${index + 1}`}</h4>{record?.questions?.length ? <TextList items={record.questions} empty="" /> : <p className="fr-caption">Original questions were not retained with this answer; no pairing is inferred.</p>}<p className="fr-request">{answer}</p>{record?.kind === "legacy_answer" && <p className="fr-caption">Legacy answer record.</p>}</article>;
    }) : <p className="fr-context-empty">No previous answers have been retained in this run.</p>}
    <details><summary>Analysis activity receipts</summary><p className="fr-caption">Submitted direction is not confirmation that it was applied. Activity is retained separately from the question/answer records.</p>
    {run.view.activityTruncated && <p className="fr-context-empty">Only the latest available activity is retained. Earlier clarification may be missing.</p>}
    {events.length ? events.map(event => <article className="fs-qa" key={event.id}><h4>{event.title}</h4>{event.time && <time dateTime={event.time}>{event.time}</time>}<p className="fr-request">{event.detail || event.summary || "No clarification text was retained."}</p>{event.legacy && <p className="fr-caption">Legacy record: detailed evidence is unavailable.</p>}</article>) : <p className="fr-context-empty">No previous clarification receipts are available.</p>}</details>
  </section>;
}

function Plan({ run }: { run: RunResponse }) {
  const plan = run.state.plan;
  const delta = plan?.criteria_changes;
  return <><div className="fr-tab-heading"><div><h3>The plan & acceptance criteria</h3><p>Requirements describe intended behavior, not completed verification.</p></div></div>
    {!!plan?.questions?.length && <p className="fr-context-empty">Provisional: analysis questions remain unanswered. Proposed criteria changes are not final.</p>}
    <p className="fr-copy fr-request">{plan?.summary || run.view.review.problem.analysis || "No analysis summary has been recorded."}</p>
    <div className="fr-overview-grid"><section className="fr-section"><p className="fr-section-label">Implementation plan</p><TextList items={plan?.plan || []} empty="No implementation plan has been recorded." /></section><aside className="fr-review-brief"><p className="fr-section-label">Acceptance criteria</p><TextList items={plan?.acceptance_criteria || []} empty="No acceptance criteria have been recorded." /></aside></div>
    {delta && <section aria-label="Acceptance criteria changes"><h3>Acceptance criteria changes</h3><div className="fs-plan-delta"><section><h4>Added</h4><TextList items={delta.added} empty="None." /></section><section><h4>Removed</h4><TextList items={delta.removed} empty="None." /></section></div><h4>Retained</h4><TextList items={delta.retained} empty="None." /><details><summary>Compare recorded requirements revisions</summary><Fact label="Previous context revision" mono>{delta.previous_context_revision}</Fact><TextList items={delta.previous} empty="No previous criteria recorded." /><Fact label="Current context revision" mono>{delta.context_revision}</Fact><TextList items={delta.current} empty="No current criteria recorded." /></details></section>}
  </>;
}

function Changes({ run }: { run: RunResponse }) {
  const [path, setPath] = useState("");
  const review = run.view.review;
  const file = review.files.find(item => item.path === path) || review.files[0];
  return <><div className="fr-tab-heading"><div><h3>Files & changes</h3><p>{review.files.length} files in the recorded candidate diff. These are not invocation-specific tool results.</p></div></div>
    {review.diffTruncated && <p className="fr-context-empty">This diff is truncated. Inspect the worktree for the complete change set.</p>}
    {file ? <div className="fr-changes-layout"><nav className="fr-file-list" aria-label="Changed files">{review.files.map((item, index) => <button type="button" className="fr-file-button" key={`${item.path}:${index}`} aria-pressed={item === file} onClick={() => setPath(item.path)}><span className="fr-file-copy"><strong>{item.path}</strong><span className="fr-file-count">{item.additions !== null && <span className="fr-add-count">+{item.additions}</span>} {item.deletions !== null && <span className="fr-remove-count">−{item.deletions}</span>}</span></span></button>)}</nav><section className="fr-diff" aria-label="Selected file changes"><div className="fr-diff-header"><code>{file.path}</code><span className="fr-file-status">{file.status}</span></div><div className="fr-diff-note">Recorded candidate diff · − removed / + added</div><div className="fr-diff-scroll" tabIndex={0} aria-label="Scrollable unified diff">{file.diff ? <Diff file={file} /> : <p className="fr-context-empty">No text diff is available for this file.</p>}</div></section></div> : review.diff ? <pre className="fr-log">{review.diff}</pre> : <p className="fr-context-empty">No change set has been recorded for this candidate.</p>}
  </>;
}

function Criteria({ run }: { run: RunResponse }) {
  return <><div className="fr-tab-heading"><div><h3>Acceptance coverage</h3><p>Command-level receipts and file inspections support review, but do not establish exhaustive per-test coverage.</p></div></div><div className="fr-criteria">{run.view.review.acceptance.length ? run.view.review.acceptance.map(item => <Criterion key={item.id} criterion={item} />) : <p className="fr-context-empty">No acceptance evidence has been recorded.</p>}</div><TextList items={run.view.review.limits} empty="No additional evidence limits were recorded; this does not establish complete coverage." /></>;
}

function Findings({ run }: { run: RunResponse }) {
  const findings = run.view.review.findings;
  return <><div className="fr-tab-heading"><div><h3>Agent findings</h3><p>{reviewFindingGuidance}</p></div></div>{findings.length ? findings.map(item => <article className={`fr-finding${item.severity === "blocking" ? "" : " fr-note"}`} key={item.id}><div className="fr-finding-top"><span className={`fr-pill${item.severity === "blocking" ? " fr-failed" : ""}`}>{reviewFindingLabel(item.severity)}</span><span className="fr-finding-id">{item.id}</span></div><h4>{item.title}</h4><p className="fr-request">{item.message}</p><dl>{item.path && <div className="fr-finding-detail"><dt>Related file</dt><dd>{item.path}</dd></div>}{item.impact && <div className="fr-finding-detail"><dt>Impact</dt><dd>{item.impact}</dd></div>}{item.recommendation && <div className="fr-finding-detail"><dt>Suggested change</dt><dd>{item.recommendation}</dd></div>}</dl></article>) : <p className="fr-context-empty">No findings are recorded in this package. An empty list alone does not establish a passed or current review.</p>}</>;
}

function Delivery({ run, history }: { run: RunResponse; history: boolean }) {
  const delivery = run.view.run.delivery;
  const publication = run.state.publication;
  const events = run.view.activity.filter(event => event.stepId === "commit");
  return history ? <><div className="fr-tab-heading"><div><h3>Publication & delivery history</h3><p>Local approval, publication, and host merge are separate receipts. Only retained observations are shown.</p></div></div>
    {publication ? <section className="fr-review-brief"><h3>Latest retained publication observation</h3><Fact label="Status">{publication.status}</Fact><Fact label="Observed at">{publication.observed_at || "Not recorded"}</Fact><Fact label="Published commit" mono>{publication.published_commit || "Not recorded"}</Fact>{publication.pr && <><Fact label="PR">#{publication.pr.number} · {publication.pr.merged ? "observed merged" : publication.pr.state}</Fact><Fact label="Observed head" mono>{publication.pr.head_sha}</Fact><Fact label="Observed base" mono>{publication.pr.base_sha}</Fact></>}<p className="fr-caption">This is not a live host observation or a complete publication audit log.</p></section> : <p className="fr-context-empty">No publication receipt has been recorded.</p>}
    <div className="fr-history">{events.map(event => <Attempt key={event.id} item={event} />)}</div>
    {!!run.state.repair_history?.length && <section><h3>Previous repair rounds</h3>{run.state.repair_history.map(round => <article className="fr-attempt" key={round.id}><h4>Round {round.number} · {round.return_to === "analyze" ? "Analyze" : "Develop"}</h4><p className="fr-request">{round.reason}</p><Fact label="Round ID" mono>{round.id}</Fact><Fact label="Previous commit" mono>{round.previous_commit}</Fact><Fact label="Target" mono>{round.target_sha}</Fact><Fact label="Final local commit" mono>{round.final_commit || "Not recorded"}</Fact><Fact label="PR">#{round.pr_number}</Fact><Fact label="Requested at">{round.requested_at}</Fact></article>)}</section>}
    {run.view.activityTruncated && <p className="fr-context-empty">The activity history is bounded; earlier receipts may be unavailable.</p>}
  </> : <><div className="fr-readiness fr-pending"><div><strong>{delivery?.label || "Delivery status unavailable"}</strong><p>{delivery?.detail || "Run completion does not establish publication or integration."}</p></div></div><div className="fr-overview-grid"><section><h3>Approval stays local. Delivery is separate.</h3><p className="fr-copy">Publication requires separate authorization. A human merges on GitHub; this workflow never performs a host merge.</p>{run.view.review.approvalRecord && <div className="fr-receipt"><div><h4>{run.view.review.approvalRecord.label}</h4><p>{run.view.review.approvalRecord.detail}</p></div></div>}<p className="fr-caption">{delivery?.policy}</p></section><aside className="fr-review-brief"><p className="fr-section-label">Recorded identities</p><Fact label="Candidate" mono>{run.view.run.candidate || "Not ready"}</Fact><Fact label="Local commit" mono>{run.state.final_commit || "Not recorded"}</Fact><Fact label="Branch" mono>{run.state.branch || "Not recorded"}</Fact>{run.state.github && <><Fact label="Repository">{run.state.github.repository}</Fact><Fact label="Feature baseline main" mono>{run.state.github.verified_target || "Not recorded"}</Fact><p className="fr-caption">Recorded start revision, not a live target observation.</p></>}</aside></div></>;
}

export function StageContent({ stage, tab, run }: { stage: StageSurface; tab: string; run: RunResponse }) {
  const step = run.view.steps.find(item => item.id === stage);
  if (stage === "analyze") return tab === "plan" ? <Plan run={run} /> : <><div className="fr-tab-heading"><div><h3>Clarify the intended behavior</h3><p className="fr-request">{run.view.review.problem.request || "No original request was recorded."}</p></div></div>{!run.allowed_actions.includes("answer") && <><h4>Recorded questions</h4><TextList items={run.state.plan?.questions || []} empty="No current questions are recorded." /></>}</>;
  if (stage === "develop") return tab === "changes" ? <Changes run={run} /> : <><div className="fr-tab-heading"><div><h3>Implementation overview</h3><p className="fr-request">{step?.summary || "No development summary was recorded."}</p></div></div><div className="fr-overview-grid"><section><p className="fr-section-label">Recorded changes</p><TextList items={run.view.review.changes} empty="No implementation summary has been recorded for this candidate." />{step?.outputs.map((output, index) => <section className="fr-section" key={index}><h4>{output.label}</h4><p className="fr-copy fr-request">{output.detail}</p></section>)}<p className="fr-caption">Persisted stage outputs may precede the latest invocation. Inspect Diagnostics for invocation attribution, tools, errors, and prior attempts.</p></section><aside className="fr-review-brief"><p className="fr-section-label">Implementation intent</p><p className="fr-copy fr-request">{run.view.review.problem.analysis || run.view.review.problem.request}</p><TextList items={run.state.plan?.plan || []} empty="No implementation plan was recorded." /><div className="fr-candidate-row"><span>Recorded candidate</span><code>{run.view.run.candidate || "Not ready"}</code></div></aside></div></>;
  if (stage === "evaluate") return tab === "coverage" ? <Criteria run={run} /> : <><div className="fr-tab-heading"><div><h3>Recorded checks</h3><p className="fr-request">{step?.summary || "No evaluation summary was recorded."}</p></div></div>{step?.evidence.length ? step.evidence.map((check, index) => <CheckCard key={`${index}:${check.name}`} check={check} />) : <p className="fr-context-empty">No completed check receipts have been recorded for this stage.</p>}<p className="fr-caption">Earlier attempts are retained in Diagnostics; their results do not verify a new candidate.</p></>;
  if (stage === "agent_review") return tab === "findings" ? <Findings run={run} /> : tab === "criteria" ? <Criteria run={run} /> : <><div className="fr-tab-heading"><div><h3>Agent review summary</h3><p className="fr-request">{step?.summary || "No review summary has been recorded."}</p></div></div><div className="fr-overview-grid"><section><p className="fr-copy fr-request">{run.state.review?.summary || "No independent review conclusion is available."}</p><TextList items={step?.highlights || []} empty="No review highlights were recorded." /></section><aside className="fr-review-brief"><h3>Evidence and judgment stay distinct</h3><p className="fr-copy">{run.view.review.decisionReason}</p><div className="fr-candidate-row"><span>Recorded candidate</span><code>{run.view.run.candidate || "Not ready"}</code></div><p className="fr-caption">Agent review does not authorize human approval, publication, or merge.</p></aside></div></>;
  if (stage === "commit") return <Delivery run={run} history={tab === "history"} />;
  return null;
}

export function stageTitle(stage: StageSurface, run: RunResponse) {
  return stage === "diagnostics" ? "Diagnostics" : stage === "operations" ? "Run actions" : run.view.steps.find(item => item.id === stage)?.title || stage;
}
