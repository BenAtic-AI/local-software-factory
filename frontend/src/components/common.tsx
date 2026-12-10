import type { ReactNode } from "react";
import { Link } from "react-router-dom";
import type { RunState } from "../types";

const statusLabels: Record<string, string> = {
  created: "Ready to start",
  analyzing: "Analyzing requirements",
  needs_context: "Needs your input",
  developing: "Developing the change",
  evaluating: "Running checks",
  reviewing: "Agent review",
  awaiting_review: "Ready for your review",
  blocked: "Needs attention",
  rejected: "Stopped",
  completed: "Run completed",
};

export const statusLabel = (status: string) => statusLabels[status] || status.replaceAll("_", " ");

export function StatusBadge({ status }: { status: string }) {
  const tone = status === "completed" ? "good"
    : ["needs_context", "awaiting_review"].includes(status) ? "attention"
      : ["blocked", "rejected"].includes(status) ? "bad" : "blue";
  return <span className={`badge ${tone}`}>{statusLabel(status)}</span>;
}

export function ErrorBanner({ message, onRetry, retryLabel = "Try again", busy = false }: {
  message: string;
  onRetry?: () => void;
  retryLabel?: string;
  busy?: boolean;
}) {
  return <div className="banner error" role="alert">
    <p>{message}</p>
    {onRetry && <button type="button" className="secondary" onClick={onRetry} disabled={busy}>{busy ? "Refreshing…" : retryLabel}</button>}
  </div>;
}

export function Loading({ children = "Loading your workspace…" }: { children?: ReactNode }) {
  return <div className="loading-state" role="status"><span className="spinner" aria-hidden="true" />{children}</div>;
}

export function Fact({ label, children, mono = false }: { label: string; children: ReactNode; mono?: boolean }) {
  return <div className="fact"><div className="label">{label}</div><div className={mono ? "mono" : undefined}>{children}</div></div>;
}

export function ItemList({ items, ordered = false }: { items?: string[]; ordered?: boolean }) {
  if (!items?.length) return <p className="muted small">No items recorded yet.</p>;
  const Tag = ordered ? "ol" : "ul";
  return <Tag>{items.map((item, index) => <li key={index}>{item}</li>)}</Tag>;
}

const stages = [
  ["analyzing", "Analyze"],
  ["developing", "Develop + document"],
  ["evaluating", "Evaluate"],
  ["reviewing", "Agent review"],
  ["awaiting_review", "Human review"],
  ["completed", "Finalize"],
] as const;

export function WorkflowSteps({ status }: { status: string }) {
  const normalized = status === "needs_context" ? "analyzing" : status;
  const position = stages.findIndex(([key]) => key === normalized);
  return <ol className="step-list" aria-label="Workflow stages">
    {stages.map(([key, label], index) => {
      const done = status === "completed" || (position >= 0 && index < position);
      const current = index === position && !done;
      return <li key={key} className={`step ${current ? "current" : done ? "done" : ""}`} aria-current={current ? "step" : undefined}>
        <span className="step-number" aria-hidden="true">{done ? "✓" : index + 1}</span>{label}
      </li>;
    })}
  </ol>;
}

export function RunTable({ slug, runs }: { slug: string; runs: RunState[] }) {
  if (!runs.length) return <p className="muted">No work items yet. Start a task to enter the shared development workflow.</p>;
  return <div className="table-wrap"><table>
    <thead><tr><th scope="col">Work item</th><th scope="col">Run status</th><th scope="col">Delivery</th><th scope="col">Attempts</th></tr></thead>
    <tbody>{runs.map((run) => {
      const runId = run.run_id || run.metadata?.run_id || "";
      const task = run.task || run.metadata?.task || "Untitled work item";
      return <tr key={runId}>
        <td><Link to={`/projects/${encodeURIComponent(slug)}/runs/${encodeURIComponent(runId)}`}>{task.length > 150 ? `${task.slice(0, 150)}…` : task}</Link><div className="small muted mono">{runId}</div></td>
        <td className="nowrap"><StatusBadge status={run.status} />{run.active && <span className="working-label">Working</span>}</td>
        <td title={run.delivery?.detail}>{run.delivery?.label || "Delivery status unavailable"}</td>
        <td>{run.attempt || 0}</td>
      </tr>;
    })}</tbody>
  </table></div>;
}
