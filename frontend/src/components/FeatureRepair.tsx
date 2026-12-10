import { useEffect, useId, useRef, useState } from "react";
import { api, errorMessage } from "../api";
import type { RepairPayload, RunResponse } from "../types";
import { ErrorBanner, Fact } from "./common";

export function FeatureRepair({ slug, runId, run, disabled, onRefresh, onBusyChange }: {
  slug: string;
  runId: string;
  run: RunResponse;
  disabled: boolean;
  onRefresh: () => Promise<RunResponse | undefined>;
  onBusyChange: (busy: boolean) => void;
}) {
  const reasonId = useId();
  const consentId = useId();
  const returnToId = useId();
  const [text, setText] = useState("");
  const [returnTo, setReturnTo] = useState<RepairPayload["return_to"]>("develop");
  const [confirmedSnapshot, setConfirmedSnapshot] = useState<RunResponse | null>(null);
  const [busy, setBusy] = useState(false);
  const submitting = useRef(false);
  const [error, setError] = useState<string | null>(null);
  const [needsRefresh, setNeedsRefresh] = useState(false);
  const { github, publication, repair, plan, final_commit: finalCommit } = run.state;
  const criteriaChanges = plan?.criteria_changes;
  const pr = publication?.pr;
  const merged = publication?.status === "pr_merged" || pr?.merged;
  const closed = publication?.status === "pr_closed" || pr?.state === "closed";
  const uncertain = publication?.status === "unknown" || publication?.status === "publishing";
  const eligible = !!github && run.state.status === "completed" && !!finalCommit &&
    !!pr && Number.isSafeInteger(pr.number) && pr.number > 0 && pr.state === "open" &&
    !uncertain && !merged && !closed && !run.active && !run.state.active;
  const unavailable = disabled || busy || needsRefresh;
  const confirmed = confirmedSnapshot === run;
  useEffect(() => { setConfirmedSnapshot(null); }, [run, disabled]);

  async function start() {
    if (submitting.current || unavailable || !eligible || !confirmed || !text.trim() || text.length > 50000) return;
    submitting.current = true;
    setBusy(true); onBusyChange(true);
    setError(null); setConfirmedSnapshot(null);
    try {
      // Preconditions come only from this bound run, never from pasted feedback.
      await api.repairRun(slug, runId, {
        text, return_to: returnTo, expected_commit: finalCommit!, expected_pr_number: pr!.number.toString(),
      });
      // Repair stays on this run URL. Do not navigate to a response-supplied URL.
      setNeedsRefresh(true);
      const refreshed = await onRefresh();
      if (!refreshed) throw new Error("The request may have started. Refresh repair status before continuing.");
      setNeedsRefresh(false);
      setText("");
    } catch (failure) {
      setError(errorMessage(failure));
      setNeedsRefresh(true);
      // A failed response does not prove that the server did not start the round.
      // Reload evidence, but never automatically retry the mutation.
      try { await onRefresh(); } catch { /* Keep the original error and refresh gate. */ }
    } finally {
      submitting.current = false;
      setBusy(false); onBusyChange(false);
    }
  }

  async function refreshStatus() {
    if (submitting.current || disabled) return;
    submitting.current = true;
    setBusy(true); onBusyChange(true);
    try {
      if (await onRefresh()) { setNeedsRefresh(false); setError(null); }
    } catch (failure) { setError(errorMessage(failure)); }
    finally { submitting.current = false; setBusy(false); onBusyChange(false); }
  }

  if (!repair && (!github || !pr || run.state.status !== "completed" || !finalCommit)) return null;
  return <section className="card section" aria-label="Feature repair" aria-busy={busy} style={{ overflowWrap: "anywhere" }}>
    <h2>{returnTo === "analyze" ? "Return to Analyze" : "Return to development"}</h2>
    {repair && <div role="group" aria-label="Recorded repair round">
      <h3>{repair.return_to === "analyze" ? "Analysis" : "Development"} round {repair.number}</h3>
      <Fact label="Entry stage">{repair.return_to === "analyze" ? "Analyze" : "Develop"}</Fact>
      <Fact label="Human-provided reason">{repair.reason}</Fact>
      <Fact label="Previous commit" mono>{repair.previous_commit}</Fact>
      {repair.expected_head && <Fact label="Expected published PR head" mono>{repair.expected_head}</Fact>}
      <Fact label="Checked target main SHA" mono>{repair.target_sha}</Fact>
      <Fact label="Prior PR">#{repair.pr_number}</Fact>
      <Fact label="Requested at">{repair.requested_at}</Fact>
      <p className="hint">Previous approval, checks, and PR observations are historical evidence, not approval of this round or current merge readiness. Fresh development, evaluation, agent review, and human approval are required before separately publishing an update.</p>
    </div>}
    {criteriaChanges && <section aria-label="Acceptance criteria changes">
      <h3>Acceptance criteria changes</h3>
      {!!plan?.questions?.length && <p className="hint">Provisional: proposed criteria changes are not final while analysis questions remain unanswered.</p>}
      <h4>Added</h4>
      {criteriaChanges.added.length ? <ul>{criteriaChanges.added.map((criterion, index) => <li key={index}>{criterion}</li>)}</ul> : <p>None.</p>}
      <h4>Removed</h4>
      {criteriaChanges.removed.length ? <ul>{criteriaChanges.removed.map((criterion, index) => <li key={index}>{criterion}</li>)}</ul> : <p>None.</p>}
      <p className="hint">{!criteriaChanges.added.length && !criteriaChanges.removed.length
        ? "Acceptance criteria unchanged."
        : `${criteriaChanges.retained.length} acceptance criteria unchanged.`} These changes do not imply approval.</p>
    </section>}
    {merged ? <p>This PR is merged and terminal. Return to development or Analyze is unavailable.</p>
      : closed ? <p>This PR was closed without merging. Reopen it on GitHub yourself, then Refresh publication before returning to development or Analyze. The factory does not reopen or replace PRs.</p>
        : publication?.status === "unknown" || publication?.status === "publishing"
          ? <p>The recorded PR is historical and its current outcome is uncertain. Refresh publication before returning to development or Analyze.</p>
          : !eligible && <p>Return to development or Analyze requires an inactive, completed, bound run with a final commit and a PR observed open.</p>}
    {error && <ErrorBanner message={error} />}
    {needsRefresh && <p className="banner note">The request may have started. No automatic restart was made. Refresh repair status before trying again.</p>}
    {needsRefresh && <button type="button" className="secondary" disabled={disabled || busy} onClick={() => { void refreshStatus(); }}>Refresh repair status</button>}
    {eligible && <form onSubmit={(event) => { event.preventDefault(); void start(); }}>
      <p>Continue this same feature, run, managed branch, and PR. Target drift reconciliation happens only when you explicitly start this bounded round. Unexpected external PR heads are blocked, not adopted.</p>
      <p>Fresh development, evaluation, agent review, and human approval are required before you separately authorize publishing an update to the existing PR.</p>
      <p className="hint">Pasted review feedback is human-provided. Automatic comment ingestion is not included. This does not publish or merge; a human merges on GitHub.</p>
      <fieldset disabled={unavailable}>
        <div className="field"><label htmlFor={returnToId}>Return to</label>
          <select id={returnToId} name="return_to" value={returnTo} onChange={(event) => {
            const destination = event.target.value;
            setConfirmedSnapshot(null);
            if (destination === "develop" || destination === "analyze") setReturnTo(destination);
          }}>
            <option value="develop">Develop</option>
            <option value="analyze">Analyze</option>
          </select>
        </div>
        <div className="field"><label htmlFor={reasonId}>What needs to change?</label>
          <textarea id={reasonId} name="text" value={text} required maxLength={50000} rows={4} onChange={(event) => { setText(event.target.value); setConfirmedSnapshot(null); }} />
        </div>
        <div className="field"><label htmlFor={consentId}><input id={consentId} type="checkbox" required checked={confirmed} onChange={(event) => setConfirmedSnapshot(event.target.checked ? run : null)} /> {returnTo === "analyze"
          ? "Return to Analyze for re-analysis and refining acceptance criteria on this same run, branch, and PR, including target drift reconciliation. This does not publish or merge."
          : "Start a new bounded development round on this same run, branch, and PR, including target drift reconciliation. This does not publish or merge."}</label></div>
        <button type="submit" disabled={unavailable || !text.trim() || text.length > 50000 || !confirmed}>{returnTo === "analyze"
          ? busy ? "Starting analysis…" : "Return to Analyze"
          : busy ? "Starting development…" : "Return to development"}</button>
      </fieldset>
    </form>}
  </section>;
}
