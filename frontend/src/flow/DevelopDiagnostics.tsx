import type { DevelopmentDiagnostic } from "./types";

// Explicitly copy the operational DTO: never serialize the containing run, event,
// state or unknown API fields. String sanitization/bounds are enforced by the API.
function exportDiagnostic(d: DevelopmentDiagnostic): DevelopmentDiagnostic {
  return {
    schema_version: d.schema_version, invocation_id: d.invocation_id,
    run_id: d.run_id, provider: d.provider, attempt: d.attempt,
    context_revision: d.context_revision, status: d.status, category: d.category,
    summary: d.summary, next_action: d.next_action, final_output: d.final_output,
    error: d.error, ...(d.cleanup_error !== undefined ? { cleanup_error: d.cleanup_error } : {}),
    ...(d.started_at !== undefined ? { started_at: d.started_at } : {}),
    ...(d.updated_at !== undefined ? { updated_at: d.updated_at } : {}),
    ...(d.finished_at !== undefined ? { finished_at: d.finished_at } : {}),
    candidate_before: d.candidate_before, candidate_after: d.candidate_after,
    baseline_tree: d.baseline_tree, preexisting_changes: d.preexisting_changes,
    net_changes: d.net_changes, truncated: d.truncated,
    tools: d.tools.map(tool => ({
      sequence: tool.sequence, name: tool.name, path: tool.path, status: tool.status,
      changed: tool.changed, duration_seconds: tool.duration_seconds, error: tool.error,
    })),
  };
}

export function MissingDevelopDiagnostics() {
  return <p className="fi-empty">No invocation diagnostics were recorded for this Develop step. This may be a legacy run or a step that has not started. Tool outcomes and invocation-specific final output are unavailable.</p>;
}

export function DevelopDiagnostics({ diagnostic: d, evidence = false }: {
  diagnostic: DevelopmentDiagnostic;
  evidence?: boolean;
}) {
  const partial = d.status === "running" || d.status === "interrupted" || d.truncated || d.tools.some(tool => tool.status === "running");
  function download() {
    const safeId = (value: string) => value.replace(/[^a-zA-Z0-9_-]/g, "_").slice(0, 80) || "unknown";
    const link = document.createElement("a");
    link.download = `develop-diagnostics-${safeId(d.run_id)}-${safeId(d.invocation_id)}${partial ? "-partial-snapshot" : ""}.json`;
    link.href = `data:application/json;charset=utf-8,${encodeURIComponent(JSON.stringify(exportDiagnostic(d), null, 2))}`;
    link.click();
  }
  return <section className="fi-diagnostic" data-invocation-id={d.invocation_id} aria-label={`Develop invocation ${d.invocation_id}`}>
    <h3 className="fi-section-title">{evidence ? "Recorded tool receipts" : "Develop outcome"} · {d.status}</h3>
    <p className="fi-copy">Operational diagnostics only — not evaluation, acceptance, or approval.</p>
    <dl className="fi-diagnostic-facts">
      <div><dt>Invocation</dt><dd><code>{d.invocation_id}</code></dd></div>
      <div><dt>Attempt / provider</dt><dd>{d.attempt} / {d.provider || "Not recorded"}</dd></div>
      <div><dt>Context revision</dt><dd><code>{d.context_revision || "Not recorded"}</code></dd></div>
      <div><dt>Category</dt><dd>{d.category || "Not recorded"}</dd></div>
      {d.started_at && <div><dt>Started</dt><dd><time dateTime={d.started_at}>{d.started_at}</time></dd></div>}
      {d.finished_at && <div><dt>Finished</dt><dd><time dateTime={d.finished_at}>{d.finished_at}</time></dd></div>}
    </dl>
    <p className="fi-copy fi-preserve">{d.summary || "No outcome summary was recorded."}</p>
    {d.error && <div className="fi-diagnostic-message"><h4>Failure explanation</h4><p className="fi-preserve">{d.error}</p></div>}
    {d.cleanup_error && <div className="fi-diagnostic-message"><h4>Cleanup error</h4><p className="fi-preserve">{d.cleanup_error}</p></div>}
    <div className="fi-diagnostic-message"><h4>Next action</h4><p className="fi-preserve">{d.next_action || "No next action was recorded."}</p></div>
    {d.truncated && <p className="fi-diagnostic-warning">Truncated: some diagnostic text or tool receipts were omitted. This is not a complete record.</p>}
    {partial && <p className="fi-diagnostic-warning">Snapshot / partial diagnostics: this invocation is running, incomplete, or has a bounded record. The download contains only the currently recorded snapshot, not a final or complete result.</p>}
    <button type="button" className="secondary fi-diagnostic-download" onClick={download}>Download diagnostics</button>
    <p className="fi-copy">JSON for this invocation only; no full run state, configuration, task, context content, or authentication data.</p>
    {!evidence && <div className="fi-diagnostic-message"><h4>Final output from this invocation</h4>{d.final_output ? <pre className="fi-preserve">{d.final_output}</pre> : <p>No final output was recorded for this invocation.</p>}</div>}
    {evidence && <>
      <dl className="fi-diagnostic-facts">
        <div><dt>Candidate before invocation</dt><dd><code>{d.candidate_before || "Not recorded"}</code></dd></div>
        <div><dt>Candidate after invocation</dt><dd><code>{d.candidate_after || "Not recorded"}</code></dd></div>
        <div><dt>Baseline tree</dt><dd><code>{d.baseline_tree || "Not recorded"}</code></dd></div>
        <div><dt>Preexisting changes</dt><dd>{d.preexisting_changes === true ? "Present before this invocation; provenance unknown. Do not attribute them to this invocation." : d.preexisting_changes === false ? "No preexisting changes recorded." : "Unknown; preexisting change provenance is not established."}</dd></div>
        <div><dt>Net changes</dt><dd>{d.net_changes === true ? "Net changes recorded for this invocation." : d.net_changes === false ? "No net changes recorded for this invocation." : "Unknown / unconfirmed."}</dd></div>
      </dl>
      <p className="fi-copy">Tree identities describe the recorded baseline and before/after state. They do not establish correctness or approval. A tool succeeding does not mean its changes were accepted.</p>
      {d.tools.length ? <ol className="fi-diagnostic-tools">{d.tools.map((tool, index) => <li key={`${tool.sequence}-${index}`}>
        <h4>#{tool.sequence} {tool.name || "Unnamed tool"}</h4>
        <p>Outcome: {tool.status === "running" ? "Unconfirmed — no terminal outcome recorded (running)." : tool.status === "succeeded" ? "Succeeded" : "Failed"}</p>
        <p>Path: <code>{tool.path || "Not recorded"}</code></p>
        <p>Changed: {tool.changed === null ? "Unknown / unconfirmed" : tool.changed ? "Yes (reported by tool)" : "No (reported by tool)"}</p>
        <p>Duration: {tool.duration_seconds === null ? "Not recorded" : `${tool.duration_seconds} s`}</p>
        {tool.error && <p className="fi-preserve">Tool error: {tool.error}</p>}
      </li>)}</ol> : <p className="fi-empty">No tool receipts were recorded. This does not confirm that no tools ran.</p>}
    </>}
  </section>;
}

export function DevelopDiagnosticHistory({ diagnostic, selected = false }: { diagnostic: DevelopmentDiagnostic; selected?: boolean }) {
  return <details className="fi-attempt-evidence" open={selected || undefined}>
    <summary>Develop diagnostics · invocation {diagnostic.invocation_id}</summary>
    <DevelopDiagnostics diagnostic={diagnostic} />
    <details className="fi-attempt-evidence"><summary>Tool receipts and tree identities for this invocation</summary><DevelopDiagnostics diagnostic={diagnostic} evidence /></details>
  </details>;
}
