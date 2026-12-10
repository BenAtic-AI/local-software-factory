import { useEffect, useId, useRef, useState } from "react";
import type { FormEvent, KeyboardEvent, ReactNode } from "react";
import type { ActionPayload, RunAction, RunResponse } from "../types";
import type { AcceptanceCriterion, AttemptRecord, Evidence, ReviewBrief, ReviewFile } from "./types";
import { reviewFindingGuidance, reviewFindingLabel } from "../reviewFindingLabels";
import "./review.css";

export interface ReviewModalProps {
  /** A fixed copy taken when the reviewer opened this candidate. */
  snapshot: RunResponse | null;
  /** Used only to invalidate decisions, never to replace the displayed evidence. */
  current: RunResponse | null;
  disabled: boolean;
  busy: boolean;
  error: string | null;
  onClose: () => void;
  onAction: (payload: ActionPayload) => Promise<boolean>;
}

const tabs = [
  ["overview", "Overview"], ["changes", "Changes"], ["evidence", "Evidence"],
  ["findings", "Findings"], ["history", "Attempts"],
] as const;
type Tab = typeof tabs[number][0];
type FeedbackMode = "changes" | "replan" | null;

const labels: Record<string, string> = {
  passed: "Passed", failed: "Failed", not_run: "Not run", running: "Running",
  not_mapped: "Evidence not mapped", not_checked: "Not checked", completed: "Completed",
  waiting: "Waiting", pending: "Pending", approved: "Approved", stopped: "Stopped",
  satisfied: "Reviewer: satisfied", partial: "Reviewer: partial", not_satisfied: "Reviewer: not satisfied",
  unverified: "Unverified", manual_verification: "Manual verification required", reviewed: "Reviewed", inspected: "Inspected",
};
const paths: Record<string, ReactNode> = {
  review: <><circle cx="9" cy="7" r="3.5" /><path d="M3 20v-2a6 6 0 0 1 9-5M15 16l2 2 4-5" /></>,
  close: <path d="m6 6 12 12M6 18 18 6" />,
  check: <path d="m5 12 4 4L19 6" />,
  shield: <><path d="m12 3 8 3v5c0 5-4 8-8 10-4-2-8-5-8-10V6Z" /><path d="m8 12 3 3 5-6" /></>,
  alert: <><path d="m12 3 10 18H2Z" /><path d="M12 9v5M12 17v.1" /></>,
  clock: <><circle cx="12" cy="12" r="9" /><path d="M12 7v5l3 2" /></>,
  arrow: <path d="M4 12h15m-6-6 6 6-6 6" />,
  chevron: <path d="m9 5 7 7-7 7" />,
  file: <><path d="M14 3H6a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V9Z" /><path d="M14 3v6h6M8 13h8M8 17h5" /></>,
  loop: <path d="M20 9a8 8 0 0 0-13-3L3 9m0-5v5h5M4 15a8 8 0 0 0 13 3l4-3m0 5v-5h-5" />,
  flow: <><rect x="3" y="3" width="6" height="6" rx="1.5" /><rect x="15" y="15" width="6" height="6" rx="1.5" /><path d="M9 6h9v9M6 9v9h9" /></>,
  lock: <><rect x="5" y="10" width="14" height="11" rx="2" /><path d="M8 10V7a4 4 0 0 1 8 0v3M12 14v3" /></>,
};

function Icon({ name }: { name: string }) {
  return <svg className="fr-icon" viewBox="0 0 24 24" aria-hidden="true">{paths[name] || paths.clock}</svg>;
}

function Pill({ status }: { status: string }) {
  const good = ["passed", "completed", "approved"].includes(status);
  return <span className={`fr-pill fr-${status}`}><Icon name={good ? "check" : status === "failed" ? "alert" : "clock"} />{labels[status] || status}</span>;
}

export function CheckCard({ check }: { check: Evidence }) {
  return <details className="fr-check" open={check.status === "failed"}>
    <summary><span>{check.name}</span><Pill status={check.status} /><Icon name="chevron" /></summary>
    <div className="fr-check-content">
      <p className="fr-request">{check.summary || "No check summary was recorded."}</p>
      {(check.testsExecuted !== null || check.durationSeconds !== null) && <div className="fr-check-facts">
        {check.testsExecuted !== null && <span>{check.testsExecuted} tests executed</span>}
        {check.durationSeconds !== null && <span>{check.durationSeconds.toFixed(2)} seconds</span>}
      </div>}
      {!!check.command.length && <code className="fr-command">{check.command.map(part => /\s/.test(part) ? JSON.stringify(part) : part).join(" ")}</code>}
      {check.output ? <pre className="fr-log">{check.output}</pre> : <p className="fr-caption">{check.status === "running" ? "This check is still running. Its completed result is not available yet." : "No command output was recorded for this check."}</p>}
    </div>
  </details>;
}

export function Criterion({ criterion }: { criterion: AcceptanceCriterion }) {
  const references = criterion.references || [];
  const status = criterion.status === "not_mapped" ? "not_mapped" : criterion.assessment || criterion.status;
  return <article className="fr-criterion">
    <div className="fr-criterion-top"><span className="fr-criterion-id" title={criterion.id} aria-label={criterion.id}>{criterion.id.length > 16 ? `${criterion.id.slice(0, 11)}…` : criterion.id}</span><span className="fr-criterion-title">{criterion.label}</span><Pill status={status} /></div>
    <p className="fr-request"><strong>{criterion.assessment ? "Reviewer rationale: " : "Recorded evidence: "}</strong>{criterion.rationale || criterion.evidence || "No rationale was recorded for this criterion."}</p>
    <p className="fr-caption">Reviewer judgment is not an automated acceptance-criterion test result.</p>
    {references.length ? <ul className="fr-criterion-references" aria-label="Mapped evidence">{references.map((reference, index) => <li key={`${index}:${reference.reference}`}>
      {reference.kind === "check" ? <>
        <strong>Automated check receipt: {reference.name}</strong> <Pill status={reference.status} />
        <div>Receipt reference: <code>{reference.reference}</code></div>
        <div>{reference.testsExecuted == null ? "Test count not recorded." : `${reference.testsExecuted} tests executed.`} Command-level result; it does not establish per-test coverage of this criterion.</div>
      </> : <>
        <strong>File inspection</strong> <Pill status={reference.status} />
        <div>Path: <code>{reference.reference}</code></div>
        <div>Recorded file digest: <code>{reference.digest}</code></div>
        <div>{reference.fullRead === true ? "Full file read recorded." : reference.fullRead === false ? "Excerpt read recorded; the full file was not observed." : "Read extent not recorded: inspection may cover only an excerpt."} File inspection does not prove runtime behavior.</div>
        {reference.truncated === true && <div>Truncated file coverage: the recorded reads do not cover the full file.</div>}
        {!!reference.observedRanges?.length && <ul aria-label="Observed file ranges">{reference.observedRanges.map((range, rangeIndex) => <li key={rangeIndex}>
          Lines {range.startLine}–{range.endLine} (inclusive): {range.characters} characters returned. {range.characterTruncated ? "Character-truncated: the returned text ends before the requested range is complete." : "No character truncation recorded for this range."}
        </li>)}</ul>}
      </>}
    </li>)}</ul> : <p className="fr-context-empty">No attributable check or file-inspection references were recorded for this criterion.</p>}
    {!!criterion.gaps?.length && <div className="fr-criterion-notes"><strong>Evidence gaps</strong><ul className="fr-limit-list">{criterion.gaps.map((gap, index) => <li key={index}>{gap}</li>)}</ul></div>}
    {!!criterion.manualVerification?.length && <div className="fr-criterion-notes"><strong>Manual verification still required</strong><ul className="fr-limit-list">{criterion.manualVerification.map((action, index) => <li key={index}>{action}</li>)}</ul></div>}
  </article>;
}

function readiness(review: ReviewBrief) {
  const blockers = review.findings.filter(finding => finding.severity === "blocking").length;
  return {
    ready: { icon: "shield", title: "No required corrections remain", text: review.decisionReason },
    blocked: { icon: "alert", title: blockers === 1 ? "One issue needs attention" : blockers > 1 ? `${blockers} issues need attention` : "This candidate needs another pass", text: review.decisionReason },
    incomplete: { icon: "alert", title: "There is not enough evidence to approve", text: review.decisionReason },
    pending: { icon: "clock", title: "The review package is still being prepared", text: review.decisionReason },
    approved: { icon: "check", title: "This candidate was approved", text: review.approvalRecord?.detail || review.decisionReason },
  }[review.readiness];
}

function timestamp(value: string) {
  const parsed = new Date(value);
  return Number.isNaN(parsed.getTime()) ? value : parsed.toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
}

export function Attempt({ item }: { item: AttemptRecord }) {
  return <article className={`fr-attempt fr-${item.status}`}>
    <div className="fr-attempt-meta"><span>{item.legacy ? "Earlier record" : item.attempt > 0 ? `Attempt ${item.attempt}` : "Preparation"}</span>{item.time && <time dateTime={item.time}>{timestamp(item.time)}</time>}<Pill status={item.status} /></div>
    <h4>{item.title}</h4>
    {item.candidate && <div className="fr-history-candidate">Candidate <code title={item.candidate}>{item.candidate.slice(0, 12)}</code></div>}
    <p className="fr-request">{item.summary}</p>
    {!!item.evidence.length && <details className="fr-attempt-evidence"><summary>Inspect retained evidence ({item.evidence.length})</summary>
      {item.evidence.map((check, index) => <CheckCard key={`${index}:${check.name}`} check={check} />)}
    </details>}
  </article>;
}

/** Render the recorded unified diff with its real hunk line numbers. */
export function Diff({ file }: { file: ReviewFile }) {
  let oldLine: number | null = null;
  let newLine: number | null = null;
  return <div className="fr-diff-lines">{file.diff.split("\n").map((line, index) => {
    const hunk = /^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/.exec(line);
    if (hunk) {
      oldLine = Number(hunk[1]); newLine = Number(hunk[2]);
      return <div className="fr-code-row fr-diff-meta" key={index}><code>{line}</code></div>;
    }
    const inHunk = oldLine !== null && newLine !== null;
    if (!inHunk || line.startsWith("\\") || !/^[ +\-]/.test(line)) {
      return <div className="fr-code-row fr-diff-meta" key={index}><code>{line || " "}</code></div>;
    }
    const added = line.startsWith("+");
    const removed = line.startsWith("-");
    const left = added ? "" : oldLine;
    const right = removed ? "" : newLine;
    if (!added) oldLine = Number(oldLine) + 1;
    if (!removed) newLine = Number(newLine) + 1;
    return <div className={`fr-code-row ${added ? "fr-added" : removed ? "fr-removed" : ""}`} key={index}>
      <span className="fr-line-number" aria-hidden="true">{left}</span><span className="fr-line-number" aria-hidden="true">{right}</span>
      <span className="fr-diff-sign" aria-label={added ? "Added" : removed ? "Removed" : "Unchanged"}>{added ? "+" : removed ? "−" : " "}</span><code>{line.slice(1) || " "}</code>
    </div>;
  })}</div>;
}

export function ReviewModal({ snapshot, current, disabled, busy, error, onClose, onAction }: ReviewModalProps) {
  const uid = useId();
  const dialogRef = useRef<HTMLDialogElement>(null);
  const bodyRef = useRef<HTMLElement>(null);
  const feedbackRef = useRef<HTMLTextAreaElement>(null);
  const drafts = useRef(new Map<string, string>());
  const [tab, setTab] = useState<Tab>("overview");
  const [fileIndex, setFileIndex] = useState(0);
  const [feedbackMode, setFeedbackMode] = useState<FeedbackMode>(null);
  const [feedback, setFeedback] = useState("");
  const [stopConfirm, setStopConfirm] = useState(false);
  const [invalidated, setInvalidated] = useState(false);
  const [localError, setLocalError] = useState("");
  const view = snapshot?.view;
  const draftKey = view ? `${view.run.id}:${view.run.candidate}` : "";

  useEffect(() => {
    if (!snapshot || !dialogRef.current) return;
    const dialog = dialogRef.current;
    const opener = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    const previousOverflow = document.body.style.overflow;
    setTab("overview"); setFileIndex(0); setFeedbackMode(null); setStopConfirm(false);
    setInvalidated(false); setLocalError("");
    setFeedback(drafts.current.get(`${snapshot.view.run.id}:${snapshot.view.run.candidate}`) || "");
    document.body.style.overflow = "hidden";
    if (!dialog.open) dialog.showModal();
    dialog.querySelector<HTMLButtonElement>("[data-review-close]")?.focus({ preventScroll: true });
    return () => {
      if (dialog.open) dialog.close();
      document.body.style.overflow = previousOverflow;
      if (opener?.isConnected && opener.getClientRects().length) opener.focus({ preventScroll: true });
    };
  }, [snapshot]);

  useEffect(() => { if (bodyRef.current) bodyRef.current.scrollTop = 0; }, [tab]);
  useEffect(() => { if (feedbackMode) feedbackRef.current?.focus({ preventScroll: true }); }, [feedbackMode]);

  if (!snapshot || !view) return null;
  const { run, review } = view;
  const ready = run.status === "rejected" ? { icon: "clock", title: "This work item was stopped", text: review.decisionReason } : readiness(review);
  const approved = review.readiness === "approved";
  const currentReview = current?.view.review;
  const changed = !current || current.view.run.id !== run.id || current.view.run.candidate !== run.candidate
    || currentReview?.readiness !== review.readiness
    || JSON.stringify([currentReview?.checks, currentReview?.findings, currentReview?.diff, currentReview?.acceptance]) !== JSON.stringify([review.checks, review.findings, review.diff, review.acceptance]);
  const stale = invalidated || (!busy && changed);
  const permissionsChanged = !busy && snapshot.allowed_actions.some(action => ["approve", "changes", "replan", "recheck", "reject"].includes(action) && !current?.allowed_actions.includes(action));
  const locked = disabled || busy || stale || permissionsChanged || !!current?.active;
  const permits = (action: RunAction) => snapshot.allowed_actions.includes(action) && !!current?.allowed_actions.includes(action);
  const canApprove = permits("approve") && review.approvalAllowed && !!currentReview?.approvalAllowed && !!run.candidate;
  const clean = ["ready", "approved"].includes(review.readiness) && review.checks.length > 0 && review.checks.every(check => check.status === "passed") && !review.findings.some(finding => finding.severity === "blocking");
  const blockCount = review.findings.filter(finding => finding.severity === "blocking").length;
  const findingsAssessed = ["ready", "approved", "blocked"].includes(review.readiness);
  const selectedFile = review.files[Math.min(fileIndex, Math.max(0, review.files.length - 1))];
  const visibleError = localError || error;

  function chooseTab(next: Tab, focus = false) {
    setTab(next);
    if (focus) requestAnimationFrame(() => document.getElementById(`${uid}-tab-${next}`)?.focus());
  }

  function onTabKey(event: KeyboardEvent<HTMLButtonElement>) {
    const index = tabs.findIndex(([key]) => key === tab);
    const next = event.key === "ArrowRight" ? (index + 1) % tabs.length : event.key === "ArrowLeft" ? (index + tabs.length - 1) % tabs.length : event.key === "Home" ? 0 : event.key === "End" ? tabs.length - 1 : -1;
    if (next >= 0) { event.preventDefault(); chooseTab(tabs[next][0], true); }
  }

  function editFeedback(value: string) {
    setFeedback(value); drafts.current.set(draftKey, value);
  }

  function openFeedback(mode: Exclude<FeedbackMode, null>, text = "") {
    if (locked || !permits(mode)) return;
    if (text) editFeedback(feedback.trim() ? `${feedback.trim()}\n\n${text}` : text);
    setStopConfirm(false); setFeedbackMode(mode); setLocalError("");
  }

  async function submit(action: RunAction, text?: string) {
    if (locked || !permits(action) || (action === "approve" && !canApprove)) return;
    if ((action === "changes" || action === "replan") && !text?.trim()) return;
    setLocalError("");
    try {
      const accepted = await onAction({ action, ...(text ? { text: text.trim() } : {}), candidate_tree: run.candidate });
      if (accepted) {
        drafts.current.delete(draftKey); onClose();
      } else {
        setInvalidated(true); setLocalError("The decision was not confirmed. Your feedback is saved. Return to the run, refresh it, and reopen the current review before submitting again.");
      }
    } catch {
      setInvalidated(true); setLocalError("The decision could not be confirmed. Your feedback is saved. Refresh the run before making another decision.");
    }
  }

  function submitFeedback(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (feedbackMode) void submit(feedbackMode, feedback);
  }

  const overview = <>
    <div className={`fr-readiness fr-${review.readiness}`}><Icon name={ready.icon} /><div><strong>{ready.title}</strong><p>{ready.text}</p></div><button className="fr-text-action" type="button" onClick={() => chooseTab("findings", true)}>Inspect findings <Icon name="arrow" /></button></div>
    <div className="fr-overview-grid"><div>
      <section className="fr-section"><p className="fr-section-label">Why this change exists</p><h3 className="fr-problem-title">The requested change</h3><p className="fr-copy fr-request">{review.problem.request || "No original task was recorded for this run."}</p>
        {review.problem.analysis && <div className="fr-impact"><span><strong>Analysis of the requirement</strong><br /><span className="fr-request">{review.problem.analysis}</span></span></div>}
      </section>
      <section className="fr-section"><p className="fr-section-label">What this candidate changes</p>
        {review.changes.length ? <ul className="fr-change-list">{review.changes.map((change, index) => <li key={index}><Icon name="arrow" /><span className="fr-request">{change}</span></li>)}</ul> : <p className="fr-context-empty">A development summary has not been recorded for this candidate. Inspect the available files and evidence before drawing a conclusion.</p>}
      </section>
      {review.diagram && <details className="fr-diagram"><summary><Icon name="flow" /><span>{review.diagram.title}</span><Icon name="chevron" /></summary><div className="fr-diagram-content"><ol className="fr-diagram-steps">{review.diagram.steps.map((step, index) => <li className="fr-diagram-step" key={index}><strong>{step.title}</strong><span>{step.detail}</span></li>)}</ol><p className="fr-caption">{review.diagram.caption}</p></div></details>}
      {!!snapshot.state.plan?.plan?.length && <section className="fr-section fr-recorded-scope"><p className="fr-section-label">Recorded implementation plan</p><ol className="fr-scope-list">{snapshot.state.plan.plan.map((item, index) => <li key={index}>{item}</li>)}</ol></section>}
    </div><aside className="fr-review-brief" aria-label="Decision brief"><p className="fr-section-label">The decision</p><h3>{approved ? "Review the recorded decision" : review.approvalAllowed ? "Approve this exact candidate" : "Understand what is needed next"}</h3><p className="fr-copy">{review.summary}</p>
      <div className="fr-candidate-row"><span>Candidate under review</span><code>{run.candidate || "Not ready"}</code></div>
      <ul className="fr-brief-checks">{review.checks.slice(0, 5).map((check, index) => <li key={index}><span className={check.status === "passed" ? "fr-good" : check.status === "failed" ? "fr-bad" : "fr-neutral"}><Icon name={check.status === "passed" ? "check" : check.status === "failed" ? "alert" : "clock"} /></span><span>{check.name} · {labels[check.status]}</span></li>)}</ul>
      <button className="fr-text-action" type="button" onClick={() => chooseTab("evidence", true)}>Read the supporting evidence <Icon name="arrow" /></button>
      <div className="fr-brief-divider" /><p className="fr-section-label">Acceptance criteria</p>{review.acceptance.length ? <ul className="fr-scope-list">{review.acceptance.slice(0, 5).map(item => <li key={item.id}>{item.label}</li>)}</ul> : <p className="fr-copy">No acceptance criteria have been recorded yet.</p>}
      {review.acceptance.length > 5 && <button className="fr-text-action" type="button" onClick={() => chooseTab("evidence", true)}>View all {review.acceptance.length} criteria <Icon name="arrow" /></button>}
    </aside></div>
  </>;

  const changes = <>
    <div className="fr-tab-heading"><div><h3>Inspect the proposed changes</h3><p>{review.files.length ? `${review.files.length} files in the recorded diff. Select a file to inspect the change.` : "There is no recorded file diff to inspect yet."}</p></div>
      {!!review.files.length && review.files.every(file => file.additions !== null && file.deletions !== null) && <div className="fr-diff-total" aria-label="Line changes in recorded diff"><span className="fr-add-count">+{review.files.reduce((sum, file) => sum + (file.additions || 0), 0)}</span><span className="fr-remove-count">−{review.files.reduce((sum, file) => sum + (file.deletions || 0), 0)}</span></div>}
    </div>
    {review.diffTruncated && <p className="fr-context-empty">This recorded diff is truncated. The excerpt does not cover every change; inspect the candidate in its local worktree before approving.</p>}
    {selectedFile ? <div className="fr-changes-layout"><nav className="fr-file-list" aria-label="Changed files">{review.files.map((file, index) => {
      const parts = file.path.split("/"); const name = parts.pop();
      return <button type="button" className="fr-file-button" key={`${file.path}:${index}`} aria-pressed={index === fileIndex} onClick={() => setFileIndex(index)}><Icon name="file" /><span className="fr-file-copy"><strong>{name}</strong>{!!parts.length && <small>{parts.join("/")}/</small>}<span className="fr-file-count">{file.additions !== null && <span className="fr-add-count">+{file.additions}</span>}{file.deletions !== null && <span className="fr-remove-count">−{file.deletions}</span>}</span></span></button>;
    })}</nav><section className="fr-diff" aria-label="Selected file changes"><div className="fr-diff-header"><code>{selectedFile.path}</code><span className="fr-file-status">{selectedFile.status}</span></div><div className="fr-diff-note">{review.diffTruncated ? "Recorded excerpt" : "Recorded candidate diff"} · − removed / + added</div><div className="fr-diff-scroll">{selectedFile.diff ? <Diff file={selectedFile} /> : <p className="fr-caption">No text diff is available for this file.</p>}</div></section></div> : review.diff ? <pre className="fr-log">{review.diff}</pre> : <div className="fr-empty"><Icon name="file" /><h3>No recorded change set</h3><p>The overview still provides the original request and available analysis. The workflow must prepare a candidate before its changes can be reviewed.</p><button className="fr-text-action" type="button" onClick={() => chooseTab("overview", true)}>Return to the problem <Icon name="arrow" /></button></div>}
  </>;

  const evidence = <>
    <div className="fr-tab-heading"><div><h3>The evidence behind the decision</h3><p>Acceptance criteria describe the requested behavior. Check receipts record what was executed for this candidate.</p></div></div>
    <div className="fr-evidence-grid"><section><p className="fr-section-label">Acceptance criteria</p><div className="fr-criteria">
      {review.acceptance.length ? review.acceptance.map(criterion => <Criterion key={criterion.id} criterion={criterion} />) : <article className="fr-criterion"><p>No acceptance criteria are available yet.</p></article>}
    </div></section><section className="fr-evidence-side"><p className="fr-section-label">Checks and review</p>{review.checks.map((check, index) => <CheckCard key={`${index}:${check.name}`} check={check} />)}
      {!review.checks.length && <p className="fr-context-empty">No check receipts have been recorded for this candidate.</p>}
      {!!review.limits.length && <div className="fr-limits"><p className="fr-section-label">What this evidence does not cover</p><ul className="fr-limit-list">{review.limits.map((limit, index) => <li key={index}>{limit}</li>)}</ul></div>}
    </section></div>
  </>;

  const findings = review.findings.length ? <>
    <div className="fr-tab-heading"><div><h3>{blockCount === 1 ? "One required correction recorded" : blockCount > 1 ? `${blockCount} required corrections recorded` : "Review notes to consider"}</h3><p>{reviewFindingGuidance}</p></div></div>
    {review.findings.map(finding => <article className={`fr-finding ${finding.severity === "blocking" ? "" : "fr-note"}`} key={finding.id}>
      <div className="fr-finding-top"><span className={`fr-pill ${finding.severity === "blocking" ? "fr-failed" : ""}`}><Icon name={finding.severity === "blocking" ? "alert" : "clock"} />{reviewFindingLabel(finding.severity)}</span><span className="fr-finding-id">{finding.id}</span></div>
      <h4>{finding.title}</h4><p className="fr-request">{finding.message}</p>
      {(finding.path || finding.impact || finding.recommendation) && <dl>{finding.path && <div className="fr-finding-detail"><dt>Related file</dt><dd>{finding.path}</dd></div>}{finding.impact && <div className="fr-finding-detail"><dt>Impact</dt><dd>{finding.impact}</dd></div>}{finding.recommendation && <div className="fr-finding-detail"><dt>Suggested change</dt><dd>{finding.recommendation}</dd></div>}</dl>}
      <div className="fr-finding-actions">{finding.path && review.files.some(file => file.path === finding.path) && <button className="fr-text-action" type="button" onClick={() => { setFileIndex(review.files.findIndex(file => file.path === finding.path)); chooseTab("changes", true); }}>Inspect related change <Icon name="arrow" /></button>}
        {permits("changes") && <button className="fr-text-action" type="button" disabled={locked} onClick={() => openFeedback("changes", `${finding.title}\n${finding.message}${finding.path ? `\nFile: ${finding.path}` : ""}${finding.recommendation ? `\nRequested change: ${finding.recommendation}` : ""}`)}>Include in change request <Icon name="loop" /></button>}
      </div>
    </article>)}
  </> : run.status === "rejected" ? <div className="fr-empty"><Icon name="clock" /><h3>This work item was stopped</h3><p>The recorded evidence remains available. No approval decision is requested.</p><button className="fr-text-action" type="button" onClick={() => chooseTab("evidence", true)}>Inspect recorded evidence <Icon name="arrow" /></button></div> : clean ? <>
    <div className="fr-empty fr-clean"><Icon name="shield" /><h3>No required corrections remain</h3><p>Checks and agent review have completed for this candidate. No unresolved issues were reported in this review package.</p><button className="fr-text-action" type="button" onClick={() => chooseTab("evidence", true)}>See what was checked <Icon name="arrow" /></button></div>
    <div className="fr-clean-explanation"><section><h4>What the workflow has established</h4><ul className="fr-scope-list">{review.checks.map((check, index) => <li key={index}>{check.name}: {labels[check.status]}. {check.summary}</li>)}</ul></section><section><h4>{approved ? "The recorded decision" : "Why your review is still needed"}</h4><p>{approved ? review.approvalRecord?.detail || review.decisionReason : review.decisionReason}</p>{!approved && <p className="fr-recorded-scope">Confirm that the intended behavior and scope fit the requirement before this exact candidate is committed.</p>}</section></div>
  </> : <>
    <div className="fr-tab-heading"><div><h3>Findings are not yet established</h3><p>An empty findings list does not mean this candidate has passed review.</p></div></div><div className="fr-empty"><Icon name="clock" /><h3>{ready.title}</h3><p>{ready.text}</p><button className="fr-text-action" type="button" onClick={() => chooseTab("evidence", true)}>Inspect missing or unfinished evidence <Icon name="arrow" /></button></div>
  </>;

  const history = <>
    <div className="fr-tab-heading"><div><h3>How this candidate evolved</h3><p>Recorded attempts retain the results and feedback that moved the work through another iteration.</p></div></div>
    {review.approvalRecord && <div className="fr-receipt"><Icon name="check" /><div><h4>{review.approvalRecord.label}</h4><p>{review.approvalRecord.detail}</p></div></div>}
    <div className="fr-history">{review.history.length ? review.history.map(item => <Attempt key={item.id} item={item} />) : <p className="fr-copy">No attempt receipts have been recorded yet.</p>}</div>
  </>;

  return <dialog ref={dialogRef} className="fr-modal" data-testid="review-modal" aria-labelledby={`${uid}-title`} aria-describedby={`${uid}-description`}
    onCancel={event => { event.preventDefault(); if (!busy) onClose(); }}
    onClick={event => {
      if (busy || event.target !== event.currentTarget) return;
      const box = event.currentTarget.getBoundingClientRect();
      if (event.clientX < box.left || event.clientX > box.right || event.clientY < box.top || event.clientY > box.bottom) onClose();
    }}>
    <header className="fr-header"><span className="fr-header-mark"><Icon name="review" /></span><div className="fr-heading"><p className="fr-eyebrow">Human review · {run.cycle}</p><h2 id={`${uid}-title`}>{review.title}</h2><div className="fr-header-meta"><span>{run.project} / {run.id}</span><span>Attempt {run.iteration}</span><span>Cycle attempt {run.roundAttempt} of {run.maxAttempts}</span><span>Candidate <code>{run.candidate || "Not ready"}</code></span></div></div><button type="button" className="fr-close" data-review-close aria-label="Close review" disabled={busy} onClick={onClose}><Icon name="close" /></button></header>
    <p id={`${uid}-description`} className="fr-sr-only">{approved ? "Inspect the problem, changes, evidence and recorded decision for this approved candidate." : "Review the original problem, changes, evidence and findings before deciding on this exact candidate."}</p>
    {(stale || permissionsChanged) && <div className="fr-readiness fr-incomplete fr-stale" role="status"><Icon name="alert" /><div><strong>This review is no longer current</strong><p>The run or its evidence changed. Your displayed review and draft feedback have been kept. Return to the run, refresh it, and reopen the current candidate before deciding.</p></div></div>}
    <nav className="fr-tabs" role="tablist" aria-label="Review information">{tabs.map(([key, label]) => {
      const count = key === "changes" ? review.files.length : key === "findings" ? findingsAssessed ? review.findings.length : "—" : key === "history" ? new Set(review.history.map(item => item.attempt)).size : null;
      return <button type="button" className="fr-tab" id={`${uid}-tab-${key}`} key={key} role="tab" aria-controls={`${uid}-panel`} aria-selected={tab === key} tabIndex={tab === key ? 0 : -1} data-testid={`review-tab-${key}`} onClick={() => chooseTab(key)} onKeyDown={onTabKey}>{label}{count !== null && <span className="fr-tab-count" aria-hidden="true">{count}</span>}</button>;
    })}</nav>
    <section className="fr-body" ref={bodyRef} id={`${uid}-panel`} role="tabpanel" aria-labelledby={`${uid}-tab-${tab}`} tabIndex={0}>{tab === "overview" ? overview : tab === "changes" ? changes : tab === "evidence" ? evidence : tab === "findings" ? findings : history}</section>
    <footer className="fr-footer">
      {feedbackMode ? <form className="fr-feedback" onSubmit={submitFeedback}><div className="fr-feedback-field"><label htmlFor={`${uid}-feedback`}>{feedbackMode === "replan" ? "What should be reconsidered in the requirements?" : "What should change before approval?"}</label><textarea ref={feedbackRef} id={`${uid}-feedback`} value={feedback} onChange={event => editFeedback(event.target.value)} required maxLength={30000} disabled={locked} aria-describedby={`${uid}-feedback-help ${uid}-error`} placeholder="Describe the issue and the result you expect…" /><p className="fr-feedback-help" id={`${uid}-feedback-help`}>Your feedback is kept with this run. {feedbackMode === "replan" ? "The workflow returns to analysis." : "The workflow returns to development for a new candidate."}</p></div><div className="fr-feedback-actions"><button className="fr-button" type="button" disabled={busy} onClick={() => setFeedbackMode(null)}>Cancel</button><button className="fr-button fr-primary" type="submit" disabled={locked || !feedback.trim()} data-testid="review-send-feedback">{busy ? "Recording…" : feedbackMode === "replan" ? "Send to analysis" : "Send to development"}<Icon name="loop" /></button></div></form>
        : stopConfirm ? <><div className="fr-decision-info"><strong>Stop this work item?</strong><p>Its files and recorded evidence will remain available. This ends the current workflow.</p></div><div className="fr-decision-actions"><button className="fr-button" type="button" disabled={busy} onClick={() => setStopConfirm(false)}>Cancel</button><button className="fr-button fr-danger" type="button" disabled={locked} onClick={() => { void submit("reject"); }}>Stop this work item</button></div></>
        : <><div className="fr-decision-info"><strong><Icon name={approved ? "check" : canApprove ? "lock" : "clock"} />{stale || permissionsChanged ? "Reopen the current candidate to continue" : approved ? "Decision recorded for this candidate" : canApprove ? "Approve the reviewed candidate" : ready.title}</strong><p id={`${uid}-decision-help`}>{approved ? review.approvalRecord?.detail || review.decisionReason : canApprove ? <>Candidate <code>{run.candidate}</code> will be committed locally. Integration is a separate decision.</> : review.decisionReason}</p></div><div className="fr-decision-actions">
          {approved || stale || permissionsChanged ? <button className="fr-button" type="button" disabled={busy} onClick={onClose}>Return to run <Icon name="arrow" /></button> : <>
            {permits("changes") && <button className="fr-button" type="button" disabled={locked} data-testid="review-request-changes" onClick={() => openFeedback("changes")}>Request changes</button>}
            <button className="fr-button fr-primary" type="button" disabled={locked || !canApprove} data-testid="review-approve" aria-describedby={`${uid}-decision-help`} onClick={() => { void submit("approve"); }}><Icon name="check" />{busy ? "Recording…" : "Approve candidate"}</button>
            {(permits("replan") || permits("recheck") || permits("reject")) && <details className="fr-more"><summary>Other actions</summary><div className="fr-more-menu">{permits("replan") && <button className="fr-button" type="button" disabled={locked} onClick={() => openFeedback("replan")}>Revisit requirements</button>}{permits("recheck") && <button className="fr-button" type="button" disabled={locked} onClick={() => { void submit("recheck"); }}>Evaluate current changes</button>}{permits("reject") && <button className="fr-button fr-danger" type="button" disabled={locked} onClick={() => setStopConfirm(true)}>Stop this work item</button>}</div></details>}
          </>}
        </div></>}
      {visibleError && <p className="fr-error" id={`${uid}-error`} role="alert">{visibleError}</p>}
    </footer>
  </dialog>;
}
