import { useEffect, useId, useRef } from "react";
import type { KeyboardEvent } from "react";
import { FlowIcon } from "./icons";
import { DevelopDiagnosticHistory, DevelopDiagnostics, MissingDevelopDiagnostics } from "./DevelopDiagnostics";
import type { AttemptRecord, Evidence, InspectorTab, RunView, StepId, WorkflowStep } from "./types";

const statusNames: Record<string, string> = { passed: "Passed", completed: "Completed", failed: "Failed", running: "Running", waiting: "Waiting for input", pending: "Pending", stopped: "Stopped", not_run: "Not run" };
const statusIcons: Record<string, string> = { passed: "check", completed: "check", failed: "failed", running: "clock", waiting: "waiting", pending: "pending", stopped: "stopped", not_run: "pending" };
const tabNames: Array<[InspectorTab, string]> = [["overview", "Overview"], ["evidence", "Evidence"], ["attempts", "Attempts"]];
const timeLabel = (value: string) => { const date = new Date(value); return Number.isNaN(date.valueOf()) ? value : date.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" }); };

function Status({ status, label }: { status: string; label?: string }) {
  return <span className="fi-status" data-status={status}><FlowIcon name={statusIcons[status] || "clock"} className="fi-icon" />{label || statusNames[status] || status}</span>;
}

function EvidenceCard({ item }: { item: Evidence }) {
  return <article className="fi-evidence-card"><div className="fi-evidence-top"><h3>{item.name}</h3><Status status={item.status} /></div><p className="fi-evidence-detail">{item.summary || "No result summary was recorded."}</p>
    {(item.testsExecuted !== null || item.durationSeconds !== null) && <div className="fi-check-metrics">{item.testsExecuted !== null && <span>{item.testsExecuted} tests executed</span>}{item.durationSeconds !== null && <span>{item.durationSeconds.toFixed(2)} s</span>}</div>}
    {(item.command.length > 0 || item.output) && <details className="fi-log"><summary>Inspect recorded output</summary>{item.command.length > 0 && <div className="fi-command">{item.command.join(" ")}</div>}{item.output ? <pre>{item.output}</pre> : <p className="fi-evidence-detail">No output was recorded.</p>}</details>}
  </article>;
}

function RecordedStageOutputs({ step }: { step: WorkflowStep }) {
  if (!step.outputs.length) return null;
  return <details className="fi-attempt-evidence fi-section">
    <summary>Recorded stage outputs (may precede this invocation)</summary>
    <p className="fi-copy">These persisted stage outputs are retained for reference, not attributed to the latest invocation.</p>
    {step.outputs.map((output, index) => <div className="fi-output" key={index}><FlowIcon name="file" className="fi-icon" /><div><strong>{output.label}</strong><p className="fi-preserve">{output.detail}</p></div></div>)}
  </details>;
}

function Context({ view, step }: { view: RunView; step: WorkflowStep }) {
  return <details className="fi-context"><summary>Step context <FlowIcon name="chevron" className="fi-icon" /></summary><dl><div><dt>Responsibility</dt><dd>{step.role}</dd></div><div><dt>Cycle</dt><dd>{view.run.cycle}</dd></div><div><dt>Candidate</dt><dd>{view.run.candidate || "Not ready"}</dd></div>{step.tools.length > 0 && <div><dt>Capabilities</dt><dd><span className="fi-tool-list">{step.tools.map((tool) => <span className="fi-tool" key={tool}>{tool}</span>)}</span></dd></div>}</dl></details>;
}

function HumanOverview({ view, step }: { view: RunView; step: WorkflowStep }) {
  const review = view.review;
  const titles = { ready: "Ready for your decision", blocked: "A result needs attention", incomplete: "The evidence is incomplete", pending: "Review is not ready yet", approved: "Your decision is recorded" };
  const blockers = review.findings.filter((finding) => finding.severity === "blocking").length;
  const assessed = ["ready", "approved"].includes(review.readiness);
  const clean = assessed && !blockers && review.checks.length > 0 && review.checks.every((check) => check.status === "passed");
  return <>
    <section className="fi-decision" data-readiness={review.readiness}><div className="fi-decision-kicker"><FlowIcon name={review.readiness === "approved" ? "check" : review.readiness === "blocked" ? "failed" : "person"} className="fi-icon" />{review.readiness === "approved" ? "Decision recorded" : "Human review"}</div><h3>{view.run.status === "rejected" ? "Work item stopped" : titles[review.readiness]}</h3><p>{review.decisionReason || review.summary}</p><dl className="fi-review-facts"><div><dt>Candidate</dt><dd><code title={view.run.candidate}>{view.run.candidate ? view.run.candidate.slice(0, 12) : "Not ready"}</code></dd></div><div><dt>Required corrections</dt><dd>{blockers ? `${blockers} reported` : assessed ? "None reported" : "Not yet established"}</dd></div></dl></section>
    <section className="fi-section"><h3 className="fi-section-title">The original request</h3><p className="fi-copy fi-preserve">{review.problem.request || "The original request is unavailable."}</p></section>
    {review.problem.analysis && <section className="fi-section"><h3 className="fi-section-title">Recorded analysis</h3><p className="fi-copy fi-preserve">{review.problem.analysis}</p></section>}
    <section className="fi-section"><h3 className="fi-section-title">{review.readiness === "pending" ? "Recorded implementation" : "What changed"}</h3>{review.changes.length > 0 ? <ul className="fi-highlight-list">{review.changes.map((change, i) => <li key={i}><span className="fi-bullet" aria-hidden="true" /><span>{change}</span></li>)}</ul> : <p className="fi-copy">No implementation summary has been recorded yet.</p>}
      {clean && <div className="fi-outcome"><FlowIcon name="check" className="fi-icon" /><span>{review.readiness === "approved" ? "No required corrections remained at approval. The decision is retained with its evidence." : "No required corrections remain. Confirm the intended behavior and scope before deciding."}</span></div>}
    </section><Context view={view} step={step} />
  </>;
}

function Attempt({ item, selected }: { item: AttemptRecord; selected: boolean }) {
  return <article className={`fi-attempt${selected ? " is-selected-event" : ""}`} data-status={item.status} data-attempt-id={item.id}><span className="fi-attempt-dot" aria-hidden="true" /><div className="fi-attempt-meta"><span>{item.legacy ? "Earlier record" : item.attempt > 0 ? `Attempt ${item.attempt}` : "Preparation"}</span>{item.time && <time dateTime={item.time} title={item.time}>{timeLabel(item.time)}</time>}</div><h3>{item.title}</h3><p className="fi-preserve">{item.summary || "No additional detail was recorded."}</p>{item.candidate && <p className="fi-attempt-candidate">Candidate <code title={item.candidate}>{item.candidate.slice(0, 12)}</code></p>}<Status status={item.status} />{item.diagnostic && <DevelopDiagnosticHistory diagnostic={item.diagnostic} selected={selected} />}{item.evidence.length > 0 && <details className="fi-attempt-evidence"><summary>Evidence from this attempt <span>{item.evidence.length}</span></summary>{item.evidence.map((evidence, index) => <EvidenceCard key={`${evidence.name}-${index}`} item={evidence} />)}</details>}</article>;
}

export function StepInspector({ view, selected, tab, onTabChange, selectedEventId, onOpenReview }: {
  view: RunView;
  selected: StepId;
  tab: InspectorTab;
  onTabChange: (tab: InspectorTab) => void;
  selectedEventId?: string;
  onOpenReview: () => void;
}) {
  const uid = useId();
  const panel = useRef<HTMLDivElement>(null);
  const tabs = useRef<Array<HTMLButtonElement | null>>([]);
  const step = view.steps.find((item) => item.id === selected) || view.steps[0];
  const selectedEvent = view.activity.find((event) => event.id === selectedEventId && event.stepId === selected);
  useEffect(() => {
    if (!panel.current) return;
    panel.current.scrollTop = 0;
    if (tab === "attempts" && selectedEventId && !matchMedia("(max-width:900px)").matches) {
      const item = Array.from(panel.current.querySelectorAll<HTMLElement>("[data-attempt-id]")).find((entry) => entry.dataset.attemptId === selectedEventId);
      if (item) panel.current.scrollTop = item.offsetTop - panel.current.offsetTop - 14;
    }
  }, [selected, tab, selectedEventId]);
  if (!step) return <aside className="fi-panel"><div className="fi-body"><p className="fi-empty">Step information is not available.</p></div></aside>;

  function keyTabs(event: KeyboardEvent<HTMLButtonElement>, index: number) {
    let target = index;
    if (event.key === "ArrowRight") target = (index + 1) % tabNames.length;
    else if (event.key === "ArrowLeft") target = (index + tabNames.length - 1) % tabNames.length;
    else if (event.key === "Home") target = 0;
    else if (event.key === "End") target = tabNames.length - 1;
    else return;
    event.preventDefault(); onTabChange(tabNames[target][0]); tabs.current[target]?.focus();
  }
  const human = step.id === "human_review";
  const develop = step.id === "develop";
  const diagnostics = develop ? step.diagnostics || [] : [];
  const latestDiagnostic = diagnostics.at(-1);
  const diagnosticAttribution = latestDiagnostic && step.currentDiagnosticId === latestDiagnostic.invocation_id
    ? "This invocation is attributed to the current Develop generation."
    : "No retained diagnostic is confirmed here for the current Develop generation. The retained invocation below must not be treated as the current outcome.";
  // Retain invocations even when the bounded event history no longer contains
  // their event. Never infer identity from attempt numbers (retries share them).
  const unattachedDiagnostics = diagnostics.filter(diagnostic =>
    !step.attempts.some(item => item.diagnostic?.invocation_id === diagnostic.invocation_id) &&
    selectedEvent?.diagnostic?.invocation_id !== diagnostic.invocation_id);
  const counts = { overview: 0, evidence: step.evidence.length + (latestDiagnostic?.tools.length || 0), attempts: step.attempts.length + unattachedDiagnostics.length };
  return <aside className="fi-panel" aria-label="Selected step details" data-testid="step-inspector">
    <header className="fi-head"><div className="fi-eyebrow-row"><span className="fi-eyebrow">Step {String(view.steps.indexOf(step) + 1).padStart(2, "0")} / {String(view.steps.length).padStart(2, "0")}</span><span className="fi-iteration">{view.run.iteration > 0 ? `Attempt ${view.run.iteration}` : "Preparation"}</span></div><div className="fi-title-row"><span className="fi-stage-icon" data-status={step.status}><FlowIcon name={step.id} className="fi-icon" /></span><h2 className="fi-title">{step.title}</h2></div><div className="fi-status-row"><Status status={step.status} label={step.statusLabel} />{step.duration && <span className="fi-duration">{step.duration}</span>}</div><p className="fi-purpose">{step.purpose}</p></header>
    <div className="fi-tabs" role="tablist" aria-label="Step information">{tabNames.map(([key, label], index) => <button key={key} ref={(element) => { tabs.current[index] = element; }} type="button" className="fi-tab" role="tab" id={`${uid}-${key}`} aria-controls={`${uid}-panel`} aria-selected={tab === key} tabIndex={tab === key ? 0 : -1} onKeyDown={(event) => keyTabs(event, index)} onClick={() => onTabChange(key)}>{label}{counts[key] > 0 && <span className="fi-count">{counts[key]}</span>}</button>)}</div>
    <div className="fi-body" ref={panel} id={`${uid}-panel`} role="tabpanel" aria-labelledby={`${uid}-${tab}`} tabIndex={0}>
      {tab === "overview" && (human ? <HumanOverview view={view} step={step} /> : develop ? <><h3 className="fi-section-title">Step summary</h3><p className="fi-lead fi-preserve">{step.summary || "No step summary was recorded."}</p>{latestDiagnostic ? <><p className="fi-copy">Latest retained invocation. Earlier invocations remain in Attempts.</p><p className="fi-copy">{diagnosticAttribution}</p><DevelopDiagnostics diagnostic={latestDiagnostic} /></> : <MissingDevelopDiagnostics />}<RecordedStageOutputs step={step} /><Context view={view} step={step} /></> : <><p className="fi-lead fi-preserve">{step.summary}</p>{step.highlights.length > 0 && <section className="fi-section"><h3 className="fi-section-title">{step.status === "pending" ? "What happens here" : step.status === "running" ? "In progress" : "At a glance"}</h3><ul className="fi-highlight-list">{step.highlights.map((highlight, index) => <li key={index}><span className="fi-bullet" aria-hidden="true" /><span>{highlight}</span></li>)}</ul></section>}<section className="fi-section"><h3 className="fi-section-title">Step outputs</h3>{step.outputs.length ? step.outputs.map((output, index) => <div className="fi-output" key={index}><FlowIcon name="file" className="fi-icon" /><div><strong>{output.label}</strong><p className="fi-preserve">{output.detail}</p></div></div>) : <div className="fi-empty">No outputs have been recorded for this step yet.</div>}</section><Context view={view} step={step} /></>)}
      {tab === "evidence" && <>{develop ? <><p className="fi-lead">Tool receipts for the latest retained invocation only. Inspect Attempts for earlier invocations.</p>{latestDiagnostic ? <><p className="fi-copy">{diagnosticAttribution}</p><DevelopDiagnostics diagnostic={latestDiagnostic} evidence /></> : <MissingDevelopDiagnostics />}</> : <p className="fi-lead">Evidence is recorded against the candidate examined by this step.</p>}{step.evidence.length ? step.evidence.map((item, index) => <EvidenceCard key={`${item.name}-${index}`} item={item} />) : !develop && <div className="fi-empty">No completed evidence has been recorded for this step. Inspect Attempts for earlier results.</div>}<Context view={view} step={step} /></>}
      {tab === "attempts" && <><p className="fi-lead">{develop ? "Diagnostics stay attached to their invocation. Retries can share an attempt number; invocation IDs distinguish them. Diagnostics are not evaluation, acceptance, or approval." : "Recorded results and feedback stay attached to their attempt."}</p>{selectedEvent && <section className="fi-selected-event" aria-label="Selected activity receipt"><h3>{selectedEvent.title}</h3><p className="fi-preserve">{selectedEvent.detail || selectedEvent.summary}</p><p>Event <code>{selectedEvent.id}</code> · {selectedEvent.kind} · {selectedEvent.status}</p>{selectedEvent.time && <p><time dateTime={selectedEvent.time}>{selectedEvent.time}</time></p>}{selectedEvent.candidate && <p>Recorded candidate <code>{selectedEvent.candidate}</code></p>}{selectedEvent.diagnostic && !step.attempts.some(item => item.id === selectedEvent.id) && <DevelopDiagnosticHistory diagnostic={selectedEvent.diagnostic} selected />}{selectedEvent.evidence.map((item, index) => <EvidenceCard key={index} item={item} />)}{selectedEvent.legacy && <p>Detailed evidence was not recorded for this earlier event.</p>}</section>}{step.attempts.length ? <div className="fi-history">{step.attempts.map((item) => <Attempt key={item.id} item={item} selected={item.id === selectedEventId} />)}</div> : !diagnostics.length && <div className="fi-empty">No attempt receipts are available for this step yet. Older runs may contain stage timings without detailed evidence.</div>}{unattachedDiagnostics.map(diagnostic => <DevelopDiagnosticHistory key={diagnostic.invocation_id} diagnostic={diagnostic} />)}</>}
    </div>
    <footer className="fi-footer">{human ? <><button type="button" className="fi-open-review" data-testid="open-review" onClick={onOpenReview}><span>{view.review.readiness === "approved" ? "View reviewed candidate" : view.review.readiness === "ready" ? "Open review" : "Inspect review context"}</span><FlowIcon name="external" className="fi-icon" /></button><p className="fi-footer-note">{view.review.readiness === "approved" ? "Problem, change, evidence and recorded decision." : "Understand the request, change and evidence together."}</p></> : <div className="fi-role-note"><FlowIcon name="person" className="fi-icon" /><span><strong>{step.role}</strong><br />{step.status === "pending" ? "This step has not started." : step.status === "running" ? "Working on the current attempt." : "Recorded outputs remain available for inspection."}</span></div>}</footer>
  </aside>;
}
