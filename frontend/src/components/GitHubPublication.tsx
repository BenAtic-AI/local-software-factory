import { useEffect, useId, useRef, useState } from "react";
import { api, errorMessage } from "../api";
import type { Publication, RunResponse } from "../types";
import { ErrorBanner, Fact } from "./common";

const statusLabels: Record<Publication["status"], string> = {
  prepared: "Publication prepared — not authorized",
  publishing: "Publication in progress — outcome not yet confirmed",
  branch_published: "Feature branch published — PR not yet confirmed",
  pr_open: "Pull request observed open",
  pr_merged: "Pull request observed merged",
  pr_closed: "Pull request observed closed without merge",
  unknown: "Publication outcome unknown",
  blocked: "Publication blocked",
};

function trustedPullRequest(publication: Publication | undefined, repository: string): string | undefined {
  const pr = publication?.pr;
  if (!pr || !Number.isSafeInteger(pr.number) || pr.number < 1) return undefined;
  const match = /^https:\/\/github\.com\/([A-Za-z0-9-]+\/[A-Za-z0-9_.-]+)\/pull\/([1-9]\d*)$/.exec(pr.url);
  return match && match[1].toLowerCase() === repository.toLowerCase() && match[2] === String(pr.number)
    ? pr.url : undefined;
}

/** Publication is a separate authorization, never a candidate-review RunAction. */
export function GitHubPublication({ slug, runId, run, disabled, onRefresh, onBusyChange }: {
  slug: string;
  runId: string;
  run: RunResponse;
  disabled: boolean;
  onRefresh: () => Promise<RunResponse | undefined>;
  onBusyChange?: (busy: boolean) => void;
}) {
  const checkboxId = useId();
  const [authorizedSnapshot, setAuthorizedSnapshot] = useState<RunResponse | null>(null);
  const [busy, setBusy] = useState<"prepare" | "publish" | "refresh" | null>(null);
  const submitting = useRef(false);
  const [error, setError] = useState<string | null>(null);
  const [needsRefresh, setNeedsRefresh] = useState(false);
  const { github, publication, repair, final_commit: finalCommit } = run.state;
  const proposal = publication?.proposal;
  const eligible = !!github && run.state.status === "completed" && !!finalCommit && !run.active && !run.state.active;
  const unavailable = disabled || !!busy;
  const uncertain = publication?.status === "unknown" || publication?.status === "publishing";
  const hasPullRequest = !!publication?.pr || ["pr_open", "pr_merged", "pr_closed"].includes(publication?.status || "");
  const pr = publication?.pr;
  const terminal = publication?.status === "pr_merged" || publication?.status === "pr_closed" || !!pr?.merged || pr?.state === "closed";
  const update = !!repair && !!pr && !!finalCommit && finalCommit !== pr.head_sha;
  const publicationControls = update || (!hasPullRequest && !repair);
  const proposalMatches = !!proposal && !!github && !!proposal.id &&
    proposal.repository === github.repository && proposal.repository_id === github.repository_id &&
    proposal.target_branch === "main" && proposal.branch === run.state.branch &&
    /^factory\/[a-f0-9]{12}$/.test(proposal.branch) && proposal.commit === finalCommit &&
    !!proposal.target_sha && !!proposal.candidate_tree &&
    (!run.state.candidate_tree || proposal.candidate_tree === run.state.candidate_tree) &&
    (repair
      ? !!pr && proposal.operation === "update" && proposal.repair_id === repair.id &&
        proposal.pr_number === pr.number && repair.pr_number === pr.number &&
        !!proposal.expected_head && (proposal.expected_head === pr.head_sha || proposal.commit === pr.head_sha) &&
        (!repair.expected_head || proposal.expected_head === repair.expected_head)
      : proposal.operation === undefined || proposal.operation === "create");
  const canPrepare = eligible && !unavailable && !needsRefresh && !uncertain && !terminal && publicationControls;
  const canPublish = canPrepare && publication?.status === "prepared" && !publication.stale && !publication.error && proposalMatches;
  // Tie consent to the full fetched snapshot, not just an ID. A poll or manual
  // refresh invalidates it even when the server returns the same proposal ID.
  const authorized = authorizedSnapshot === run && canPublish;
  useEffect(() => { setAuthorizedSnapshot(null); }, [run, disabled]);

  async function perform(action: "prepare" | "publish" | "refresh") {
    if (submitting.current || unavailable) return;
    if (action === "refresh" && (!github || !publication || (!eligible && !repair))) return;
    if (action === "prepare" && !canPrepare) return;
    if (action === "publish" && (!canPublish || !authorized || !proposal)) return;
    submitting.current = true;
    setBusy(action);
    onBusyChange?.(true);
    setAuthorizedSnapshot(null);
    setError(null);
    try {
      if (action === "prepare") await api.preparePublication(slug, runId);
      else if (action === "publish") await api.publishRun(slug, runId, proposal!.id);
      else await api.refreshPublication(slug, runId);
      // Re-fetch all run evidence; endpoint receipts alone do not replace it.
      const refreshed = await onRefresh();
      if (!refreshed) throw new Error("The full run could not be refreshed. Refresh the run, then refresh publication before continuing.");
      if (action === "refresh") setNeedsRefresh(false);
    } catch (failure) {
      setError(errorMessage(failure));
      setNeedsRefresh(action === "publish" || !!publication?.proposal);
      setAuthorizedSnapshot(null);
    } finally {
      submitting.current = false;
      setBusy(null);
      onBusyChange?.(false);
    }
  }

  if (!github || (!eligible && !(repair && publication))) return null;
  const prUrl = trustedPullRequest(publication, github.repository);
  return <section className="card section" aria-label="GitHub publication" aria-busy={!!busy} style={{ overflowWrap: "anywhere" }}>
    <h2>GitHub publication</h2>
    <p>Candidate approval saved a local commit; it did not authorize GitHub writes. Each feature keeps the same factory/&lt;12hex&gt; branch and its own PR into main. A human merges on GitHub. The factory never auto-merges.</p>
    <p role="status"><strong>{publication ? statusLabels[publication.status] : "Not prepared for publication"}</strong></p>
    <Fact label="Bound repository" mono>{github.repository}</Fact>
    <p className="hint">PR observations are historical{publication?.observed_at ? <> — as of <time dateTime={publication.observed_at}>{publication.observed_at}</time></> : "; no observation timestamp recorded"}. They do not establish current merge readiness. Check current checks, conflicts, and merge eligibility on GitHub.</p>
    {publication?.stale && <p className="banner note">This proposal or observation is stale. Refresh publication to inspect the host state. Changed candidates or targets need fresh evidence through an explicitly started development round.</p>}
    {publication?.error && <ErrorBanner message={publication.error} />}
    {error && <ErrorBanner message={error} />}
    {needsRefresh && <p className="banner note">No automatic retry was made. Refresh publication to reconcile the remote state before preparing or authorizing another attempt.</p>}
    {uncertain && <p>Use read-only refresh to reconcile the remote outcome. Publishing is unavailable while the outcome is unknown or in progress.</p>}
    {publication?.status === "pr_closed" && <p>Reopen this closed-unmerged PR on GitHub yourself, then Refresh publication before returning to development. No factory reopen or replacement action is available.</p>}
    {publication?.status === "pr_merged" && <p>This merged PR is terminal. It cannot return to development.</p>}
    {publication?.pr?.mergeable === false && <p>GitHub reported merge conflicts or non-mergeability at the observation time. Target drift reconciliation requires an explicit return to development and fresh review; it does not merge the PR.</p>}
    {publication?.pr?.mergeable === null && <p>Mergeability was unknown at the observation time. Check on GitHub; the factory never merges it.</p>}
    {(publication?.repair_pending || update) && <p>A development round does not update GitHub automatically. The recorded PR head and prior publication receipt are historical until a separately authorized update is observed.</p>}
    {prUrl && <p><a href={prUrl} target="_blank" rel="noopener noreferrer">View pull request #{publication!.pr!.number} on GitHub</a></p>}
    {publication?.pr && !prUrl && <p>PR link unavailable: the recorded URL is not a trusted GitHub pull request for this repository.</p>}
    {proposal && <div role="group" aria-label="Exact publication proposal">
      <h3>Exact publication proposal</h3>
      <Fact label="Authorization ID" mono>{proposal.id}</Fact>
      <Fact label="Operation">{proposal.operation || "create"}</Fact>
      {proposal.operation === "update" && <>
        <Fact label="Existing PR">#{proposal.pr_number}</Fact>
        <Fact label="Expected previous PR head" mono>{proposal.expected_head}</Fact>
        <Fact label="Repair ID" mono>{proposal.repair_id}</Fact>
      </>}
      <Fact label="Repository" mono>{proposal.repository}</Fact>
      <Fact label="Repository ID">{proposal.repository_id}</Fact>
      <Fact label="Feature branch" mono>{proposal.branch}</Fact>
      <Fact label="Target branch" mono>{proposal.target_branch}</Fact>
      <Fact label="Target main SHA" mono>{proposal.target_sha}</Fact>
      <Fact label="Commit" mono>{proposal.commit}</Fact>
      <Fact label="Candidate tree" mono>{proposal.candidate_tree}</Fact>
      <Fact label="Prepared at">{proposal.created_at}</Fact>
      {!proposalMatches && <p className="banner note">This proposal does not match the bound feature and local commit. Publication is disabled; refresh and prepare again.</p>}
    </div>}
    {publicationControls && <>
      <p className="hint">Prepare checks the proposal only. It authorizes no remote writes.</p>
      <div className="field"><label htmlFor={checkboxId}><input id={checkboxId} type="checkbox" checked={authorized} disabled={!canPublish} onChange={(event) => setAuthorizedSnapshot(event.target.checked ? run : null)} /> {update
        ? `I authorize publishing this exact commit and candidate tree to the same repository ${github.repository}, branch ${run.state.branch}, and existing PR #${pr!.number}, against target main SHA ${proposal?.target_sha || "(not prepared)"} with expected previous head ${proposal?.expected_head || "(not prepared)"}. This updates the existing PR; it does not create, reopen, or merge a PR.`
        : "I authorize publishing this exact repository, branch, target main SHA, commit, and candidate tree to GitHub and opening this feature’s PR."}</label></div>
    </>}
    <div className="button-row">
      {publicationControls && !uncertain && !terminal && <button type="button" className="secondary" disabled={!canPrepare} onClick={() => { void perform("prepare"); }}>{busy === "prepare" ? "Preparing…" : update ? "Prepare PR update" : "Prepare publication"}</button>}
      {publicationControls && !uncertain && !terminal && <button type="button" disabled={!authorized} onClick={() => { void perform("publish"); }}>{busy === "publish" ? "Publishing…" : update ? "Publish update to existing PR" : "Publish branch and open PR"}</button>}
      <button type="button" className="secondary" disabled={unavailable || !publication} onClick={() => { void perform("refresh"); }}>{busy === "refresh" ? "Refreshing publication…" : "Refresh publication"}</button>
    </div>
    <p className="hint">Refresh publication is read-only remote reconciliation; it does not publish, retry writes, or merge.</p>
  </section>;
}
