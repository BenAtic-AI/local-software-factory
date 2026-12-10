import { useCallback, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { api, errorMessage } from "../api";
import { ErrorBanner, Loading, StatusBadge, statusLabel } from "../components/common";
import { RunDecision } from "../components/RunDecision";
import { GitHubPublication } from "../components/GitHubPublication";
import { FeatureRepair } from "../components/FeatureRepair";
import { FlowCanvas } from "../flow/FlowCanvas";
import { StepInspector } from "../flow/StepInspector";
import { ActivityStrip } from "../flow/ActivityStrip";
import { ReviewModal } from "../flow/ReviewModal";
import { StageModal } from "../flow/StageModal";
import { AnalysisHistory, clarificationIdentity, StageContent, stageTabs, stageTitle } from "../flow/StageContent";
import type { StageSurface } from "../flow/StageContent";
import { usePageTitle } from "../hooks/usePageTitle";
import { useResource } from "../hooks/useResource";
import type { ActionPayload, RunResponse } from "../types";
import type { ActivityEvent, InspectorTab, StepId } from "../flow/types";

// The open review stays pinned; polling only updates the surrounding run and
// detects whether the candidate or available decisions have changed elsewhere.
const pollRun = (value: RunResponse) => value.active || !["completed", "rejected"].includes(value.state.status);

function suggestedStep(run: RunResponse): StepId {
  if (run.view.activeStep) return run.view.activeStep;
  if (["ready", "approved", "blocked", "incomplete"].includes(run.view.review.readiness)) {
    return run.state.status === "completed" ? "commit" : "human_review";
  }
  return run.view.steps.find((step) => step.status === "failed" || step.status === "waiting")?.id || "analyze";
}

export function RunPage({ slug, runId }: { slug: string; runId: string }) {
  return <RunSession key={`${slug}:${runId}`} slug={slug} runId={runId} />;
}

function operationIdentity(run: RunResponse) {
  return JSON.stringify([clarificationIdentity(run), run.state.status, run.active, run.state.candidate_tree,
    run.view.run.iteration, run.view.steps.find(step => step.id === "develop")?.currentDiagnosticId,
    run.allowed_actions]);
}

function RunSession({ slug, runId }: { slug: string; runId: string }) {
  const loader = useCallback((signal: AbortSignal) => api.run(slug, runId, signal), [slug, runId]);
  const resource = useResource(`run:${slug}:${runId}`, loader, pollRun);
  const [busy, setBusy] = useState(false);
  const submitting = useRef(false);
  const [actionError, setActionError] = useState<string | null>(null);
  const [needsRefresh, setNeedsRefresh] = useState(false);
  const [selected, setSelected] = useState<StepId | null>(null);
  const [inspectorTab, setInspectorTab] = useState<InspectorTab>("overview");
  const [selectedEventId, setSelectedEventId] = useState<string | undefined>();
  const [reviewSnapshot, setReviewSnapshot] = useState<RunResponse | null>(null);
  const [surface, setSurface] = useState<{ stage: StageSurface; snapshot: RunResponse } | null>(null);
  const [stageTab, setStageTab] = useState<string>("overview");
  const [answerDrafts, setAnswerDrafts] = useState<Record<string, { value: string; questions: string[] }>>({});
  const run = resource.data;
  const modalRunTitle = run && run.view.run.title.length > 140 ? `${run.view.run.title.slice(0, 140)}…` : run?.view.run.title || "Development run";
  usePageTitle(run ? statusLabel(run.state.status) : "Development run");

  function setDeliveryBusy(value: boolean) {
    submitting.current = value;
    setBusy(value);
  }

  async function refresh() {
    if (submitting.current) return;
    const result = await resource.reload();
    if (result) { setNeedsRefresh(false); setActionError(null); }
  }

  async function performAction(payload: ActionPayload, evidence: RunResponse | null = run): Promise<boolean> {
    if (submitting.current || needsRefresh || resource.error || !run) return false;
    if (!evidence || evidence.state.run_id !== run.state.run_id || evidence.state.repair?.id !== run.state.repair?.id) {
      setActionError("This decision belongs to a different development round. Reopen the current review before deciding.");
      setNeedsRefresh(true);
      return false;
    }
    if (!run.allowed_actions.includes(payload.action)) {
      setActionError("That decision is no longer available. Refresh the run and open its current review.");
      setNeedsRefresh(true);
      return false;
    }
    if (payload.action === "answer" && clarificationIdentity(evidence) !== clarificationIdentity(run)) {
      setActionError("The clarification questions or analysis round changed. Reopen Analyze before answering.");
      setNeedsRefresh(true);
      return false;
    }
    submitting.current = true;
    setBusy(true); setActionError(null);
    try {
      // Send the candidate that the reviewer saw. Never replace it with a newer
      // one or automatically retry a mutation after an uncertain response.
      // Round identity is as important as the tree: identical trees can belong
      // to different repair rounds. Never upgrade an old review to the new ID.
      await api.runAction(slug, runId, { ...payload, repair_id: evidence.state.repair?.id });
      const result = await resource.reload();
      if (!result) setNeedsRefresh(true);
      setSelected(null); setSelectedEventId(undefined);
      setInspectorTab("overview");
      setSurface(null);
      return true;
    } catch (error) {
      setActionError(errorMessage(error)); setNeedsRefresh(true);
      return false;
    } finally {
      submitting.current = false; setBusy(false);
    }
  }

  function openReview() {
    if (!run || submitting.current) return;
    setSurface(null);
    setSelected("human_review"); setSelectedEventId(undefined);
    setReviewSnapshot(structuredClone(run));
  }

  function selectStep(id: StepId) {
    if (submitting.current) return;
    setSelected(id); setSelectedEventId(undefined); setInspectorTab("overview");
    if (id !== "human_review") openSurface(id);
  }

  function openSurface(stage: StageSurface) {
    if (!run || submitting.current) return;
    setReviewSnapshot(null);
    setSurface({ stage, snapshot: structuredClone(run) });
    setStageTab(stageTabs[stage][0]?.[0] || "overview");
    if (stage !== "diagnostics" && stage !== "operations") setSelected(stage);
    if (stage === "diagnostics") { setSelectedEventId(undefined); setInspectorTab("overview"); }
  }

  function selectEvent(event: ActivityEvent) {
    if (submitting.current) return;
    openSurface("diagnostics");
    setSelected(event.stepId); setSelectedEventId(event.id); setInspectorTab("attempts");
  }

  const disabled = busy || !!resource.error || needsRefresh;
  const reviewRoundChanged = !!reviewSnapshot && reviewSnapshot.state.repair?.id !== run?.state.repair?.id;
  const actionSnapshot = surface?.snapshot || run;
  const operationStale = !!run && !!actionSnapshot && operationIdentity(run) !== operationIdentity(actionSnapshot);
  const operations = actionSnapshot ? {
    ...actionSnapshot,
    allowed_actions: actionSnapshot.allowed_actions.filter(action => !["approve", "answer"].includes(action)),
  } : null;
  const answerRun = actionSnapshot ? { ...actionSnapshot, allowed_actions: actionSnapshot.allowed_actions.filter(action => action === "answer") } : null;
  const answerIdentity = answerRun ? clarificationIdentity(answerRun) : "";
  // Keep an explicitly selected receipt inspectable if the bounded live feed
  // rolls it out while the dialog is open. It remains a historical receipt.
  const retainedEvent = surface?.stage === "diagnostics" ? surface.snapshot.view.activity.find(event => event.id === selectedEventId) : undefined;
  const diagnosticsView = run && retainedEvent && !run.view.activity.some(event => event.id === retainedEvent.id)
    ? { ...run.view, activity: [...run.view.activity, retainedEvent] } : run?.view;
  const primaryStage: StageSurface | "human_review" = run?.allowed_actions.includes("answer") ? "analyze"
    : run?.allowed_actions.includes("resume") ? "operations"
    : run?.state.status === "completed" ? "commit"
    : run?.allowed_actions.some(action => ["approve", "changes", "replan", "recheck", "reject"].includes(action)) ? "human_review"
    : run ? suggestedStep(run) : "analyze";
  const primaryLabel = run?.allowed_actions.includes("answer") ? "Answer questions"
    : run?.allowed_actions.includes("resume") ? "Resume run"
    : primaryStage === "commit" ? "View delivery"
    : primaryStage === "human_review" ? run?.allowed_actions.includes("approve") ? "Review candidate" : run?.allowed_actions.length ? "Decide how to continue" : "Review context"
    : `View ${run?.view.steps.find(step => step.id === primaryStage)?.title || "run"}`;

  return <section className="flow-run" aria-label="Development run">
    <header className="flow-run-header">
      <div className="flow-run-heading">
        <p className="flow-eyebrow"><Link to={`/projects/${encodeURIComponent(slug)}`}>{slug}</Link><span>/</span>Development run</p>
        <h1 title={run?.view.run.title}>{run?.view.run.title || "Loading your run…"}</h1>
        {run && <div className="flow-run-meta">
          <span className="flow-cycle">{run.view.run.cycle}</span>
          <span>{run.view.run.profile}</span><span>{run.view.run.provider}</span>
          {run.view.run.branch && <span className="flow-branch" title={run.view.run.branch}>{run.view.run.branch}</span>}
          <span className="flow-attempt-meta">Cycle budget <strong>{run.view.run.roundAttempt} / {run.view.run.maxAttempts}</strong></span>
          {selected !== null && <button type="button" className="text-button flow-follow" onClick={() => { setSelected(null); setSelectedEventId(undefined); setInspectorTab("overview"); }}>Follow run</button>}
        </div>}
      </div>
      <div className="flow-run-controls">
        {run && <StatusBadge status={run.error ? "blocked" : run.state.status} />}
        <div className="flow-header-buttons">
          {run && <><button type="button" className="flow-open-review" disabled={busy} data-testid="primary-action" onClick={() => primaryStage === "human_review" ? openReview() : openSurface(primaryStage)}>{primaryLabel}</button>
            <details className="fs-more" data-testid="more-actions"><summary>More actions</summary><div className="fs-menu">
              <button type="button" className="secondary" disabled={busy || resource.loading} onClick={() => { void refresh(); }} aria-label="Refresh run">Refresh run</button>
              <button type="button" className="secondary" onClick={openReview} disabled={busy} data-testid="open-review-header">{run.view.review.readiness === "approved" ? "View reviewed change" : run.view.review.approvalAllowed ? "Review candidate" : "Review context"}</button>
              <button type="button" className="secondary" disabled={busy} onClick={() => openSurface("analyze")}>Inspect plan & answers</button>
              <button type="button" className="secondary" disabled={busy} onClick={() => openSurface("commit")}>Inspect delivery & publication</button>
              {!!operations?.allowed_actions.length && <button type="button" className="secondary" disabled={busy} onClick={() => openSurface("operations")}>Run actions · {run.allowed_actions.includes("resume") ? "resume / stop" : "feedback / recheck / stop"}</button>}
            </div></details>
            <button type="button" className="secondary" data-testid="diagnostics-action" disabled={busy} onClick={() => openSurface("diagnostics")}>Diagnostics</button></>}
        </div>
      </div>
    </header>
    <div className="flow-notices">
      {run && <section className="fs-delivery-summary" aria-label="Feature delivery">
        <strong>{run.view.run.delivery?.label || "Delivery status unavailable"}</strong>
        <p>{run.view.run.delivery?.detail || "Run completion does not establish publication or integration."}</p>
      </section>}
      {resource.error && <ErrorBanner message={resource.error} onRetry={() => { void refresh(); }} retryLabel="Refresh run" busy={resource.loading || busy} />}
      {actionError && <ErrorBanner message={`${actionError} Close the review and refresh before submitting another decision.`} onRetry={() => { void refresh(); }} retryLabel="Refresh run" busy={resource.loading || busy} />}
      {run?.error && <ErrorBanner message={`The run needs attention. ${run.error}`} />}
      {run?.state.worker === "demo" && <div className="flow-demo-note"><strong>Scripted demo</strong><span>The worker is scripted. Files, test results, iteration history, and review decisions are real.</span></div>}
    </div>
    {!run && resource.loading && <div className="flow-loading"><Loading>Loading the workflow and its evidence…</Loading></div>}
    {run && <>
      <label className="fs-stage-jump">Jump to stage <select data-testid="jump-stage" value="" disabled={busy} onChange={event => {
        const step = run.view.steps.find(item => item.id === event.target.value);
        if (step?.id === "human_review") openReview(); else if (step) selectStep(step.id);
      }}><option value="">Open a stage…</option>{run.view.steps.map(step => <option key={step.id} value={step.id}>{step.title}</option>)}</select></label>
      <div className="flow-workspace fs-canvas-workspace">
        <FlowCanvas view={run.view} selected={selected || suggestedStep(run)} onSelect={selectStep} onOpenReview={openReview} />
      </div>
      <section className="fs-pulse" aria-label="Run pulse"><strong><span className={`flow-live-dot${run.active ? " is-active" : ""}`} />Pulse</strong><div className="fs-pulse-events">{run.view.activity.slice(-3).map(event => <button type="button" className="text-button" key={event.id} onClick={() => selectEvent(event)}>{event.title}</button>)}{!run.view.activity.length && <span>No recorded activity yet.</span>}</div></section>
      <details className="fs-activity"><summary>Activity history · {run.view.activity.length} recorded events{run.view.activityTruncated ? " · latest available" : ""}</summary><ActivityStrip view={run.view} selectedEventId={selectedEventId} onSelectEvent={selectEvent} /></details>
      <footer className="flow-run-footer">
        <span><span className={`flow-live-dot${run.active ? " is-active" : ""}`} />{run.active ? "Updating live" : resource.error ? "Connection interrupted" : "Saved run state"}{busy && " · Saving your decision…"}</span>
        <span title={runId}>Run {runId}</span>
        <span>{run.view.run.elapsed ? `${run.view.run.elapsed} elapsed` : ""}</span>
      </footer>
      <StageModal open={!!surface} stage={surface?.stage || "analyze"} title={stageTitle(surface?.stage || "analyze", run)}
        description={`${modalRunTitle} · ${run.view.run.cycle}${surface ? ` · ${surface.snapshot.view.steps.find(step => step.id === surface.stage)?.statusLabel || statusLabel(surface.snapshot.state.status)}` : ""}. ${surface?.stage === "commit" || surface?.stage === "diagnostics" ? "Latest recorded state; observations are not live host verification." : "Pinned stage context. Close and reopen to inspect newer evidence."}`}
        tabs={stageTabs[surface?.stage || "analyze"]} tab={stageTab} onTab={setStageTab} busy={busy} onClose={() => setSurface(null)} onRefresh={() => { void refresh(); }} refreshing={resource.loading}
        footer={surface?.stage !== "diagnostics" && <><p>{surface?.stage === "commit" ? "Publishing and repair need separate, exact authorization. Host merge remains external." : "Inspect stage evidence without advancing the workflow."}</p><button type="button" className="fr-text-action" disabled={busy} onClick={() => openSurface("diagnostics")}>Inspect diagnostics & attempts</button></>}>
        {(actionError || resource.error) && <ErrorBanner message={actionError || resource.error || ""} />}
        {surface && !["commit", "diagnostics"].includes(surface.stage) && operationStale && <p className="fr-context-empty" role="status">This stage context is no longer current. Drafts are retained for their question and round. Close and reopen the stage before acting.</p>}
        {surface && ["develop", "evaluate", "agent_review"].includes(surface.stage) && ["pending", "running"].includes(surface.snapshot.view.steps.find(step => step.id === surface.stage)?.status || "pending") && <p className="fr-context-empty">This stage has not completed its current pass. Retained outputs and evidence may be historical; they do not establish a result for new work.</p>}
        {surface && surface.stage !== "diagnostics" && surface.stage !== "operations" && !(surface.stage === "commit" && stageTab === "publication") && <StageContent stage={surface.stage} tab={stageTab} run={surface.stage === "commit" ? run : surface.snapshot} />}
        <div hidden={surface?.stage !== "analyze" || stageTab !== "questions"}>
          {answerRun && <RunDecision key={`answer:${answerIdentity}`} run={answerRun} disabled={disabled || operationStale || surface?.stage !== "analyze"} onAction={payload => performAction(payload, actionSnapshot)} answerDraft={{ value: answerDrafts[answerIdentity]?.value || "", onChange: value => setAnswerDrafts(drafts => ({ ...drafts, [answerIdentity]: { value, questions: answerRun.state.interrupts?.find(item => item.kind === "clarification")?.questions || answerRun.state.plan?.questions || [] } })) }} />}
          {surface?.stage === "analyze" && <AnalysisHistory run={surface.snapshot} />}
          {surface?.stage === "analyze" && Object.entries(answerDrafts).some(([identity, draft]) => identity !== answerIdentity && draft.value.trim()) && <details className="fr-section"><summary>Retained answer drafts</summary><p className="fr-caption">These notes belong to earlier questions or rounds and are never applied to current questions automatically. If a submission response was uncertain, the server may already have accepted the answer; inspect recorded history before resubmitting.</p>{Object.entries(answerDrafts).filter(([identity, draft]) => identity !== answerIdentity && draft.value.trim()).map(([identity, draft]) => <article className="fs-qa" key={identity}><h4>Retained draft · previous question context</h4>{draft.questions.map((question, index) => <p className="fr-copy" key={index}>{question}</p>)}<p className="fr-request">{draft.value}</p></article>)}</details>}
        </div>
        <div hidden={surface?.stage !== "operations"}>
          {operations && <RunDecision key={`operations:${operations.state.repair?.id || "initial"}`} run={operations} disabled={disabled || operationStale || surface?.stage !== "operations"} onAction={payload => performAction(payload, actionSnapshot)} />}
          {!operations?.allowed_actions.length && <p className="fr-context-empty">No run actions are currently offered by the server.</p>}
        </div>
        <div hidden={surface?.stage !== "commit" || stageTab !== "publication"}>
          <GitHubPublication slug={slug} runId={runId} run={run} disabled={disabled || resource.loading || !!run.error || !!run.state.error || surface?.stage !== "commit" || stageTab !== "publication"} onRefresh={resource.reload} onBusyChange={setDeliveryBusy} />
          <FeatureRepair slug={slug} runId={runId} run={run} disabled={disabled || resource.loading || run.active || !!run.state.active || !!run.error || !!run.state.error || surface?.stage !== "commit" || stageTab !== "publication"} onRefresh={resource.reload} onBusyChange={setDeliveryBusy} />
          {(!run.state.github || ((run.state.status !== "completed" || !run.state.final_commit) && !run.state.repair)) && <p className="fr-context-empty">Publication and repair controls are unavailable for this stage. Approval and a completed bound local commit are required; opening Commit does not authorize them.</p>}
        </div>
        {surface?.stage === "diagnostics" && diagnosticsView && <div className="fs-diagnostics"><label className="fs-stage-select">Inspect stage <select value={selected || suggestedStep(run)} onChange={event => { setSelected(event.target.value as StepId); setSelectedEventId(undefined); setInspectorTab("overview"); }}>{run.view.steps.map(step => <option key={step.id} value={step.id}>{step.title}</option>)}</select></label><StepInspector view={diagnosticsView} selected={selected || suggestedStep(run)} tab={inspectorTab} onTabChange={setInspectorTab} selectedEventId={selectedEventId} onOpenReview={openReview} /></div>}
      </StageModal>
      <p className="flow-sr-only" aria-live="polite">{statusLabel(run.state.status)}. Attempt {run.view.run.iteration}. {busy ? "Saving your decision." : ""}</p>
    </>}
    <ReviewModal snapshot={reviewSnapshot} current={run} disabled={disabled || reviewRoundChanged} busy={busy} error={reviewRoundChanged ? "This review belongs to a different development round. Close it and reopen the current review before deciding." : actionError || resource.error} onClose={() => setReviewSnapshot(null)} onAction={(payload) => performAction(payload, reviewSnapshot)} />
  </section>;
}
