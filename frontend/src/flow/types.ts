/** Presentation contract for a real, persisted workflow. Empty evidence is never a pass. */
export type StepId = "analyze" | "develop" | "evaluate" | "agent_review" | "human_review" | "commit";
export type StepStatus = "pending" | "running" | "completed" | "failed" | "waiting" | "stopped";
export type EdgeId = "a_d" | "d_e" | "e_r" | "r_h" | "h_c" | "e_d" | "r_d" | "h_d" | "h_a";
export type CheckStatus = "passed" | "failed" | "not_run" | "running";
export type InspectorTab = "overview" | "evidence" | "attempts";

/** Versioned, sanitized operational DTO; not evaluation or approval evidence. */
export interface DevelopmentDiagnostic {
  schema_version: 1;
  invocation_id: string;
  run_id: string;
  provider: string;
  attempt: number;
  context_revision: string;
  status: "running" | "completed" | "failed" | "interrupted";
  category: string;
  summary: string;
  next_action: string;
  final_output: string;
  error: string;
  cleanup_error?: string;
  started_at?: string;
  updated_at?: string;
  finished_at?: string;
  candidate_before: string;
  candidate_after: string;
  baseline_tree: string;
  preexisting_changes: boolean | null;
  net_changes: boolean | null;
  truncated: boolean;
  tools: Array<{
    sequence: number;
    name: string;
    path: string;
    status: "running" | "succeeded" | "failed";
    changed: boolean | null;
    duration_seconds: number | null;
    error: string;
  }>;
}

export interface Evidence {
  name: string;
  status: CheckStatus;
  summary: string;
  command: string[];
  output: string;
  testsExecuted: number | null;
  durationSeconds: number | null;
}

export interface AttemptRecord {
  diagnostic?: DevelopmentDiagnostic;
  legacy?: boolean;
  id: string;
  attempt: number;
  status: StepStatus;
  title: string;
  summary: string;
  time: string;
  candidate: string;
  evidence: Evidence[];
}

export interface ActivityEvent extends AttemptRecord {
  stepId: StepId;
  kind: string;
  detail: string;
  legacy: boolean;
}

export interface WorkflowStep {
  id: StepId;
  title: string;
  purpose: string;
  role: string;
  status: StepStatus;
  statusLabel: string;
  summary: string;
  duration: string;
  tools: string[];
  highlights: string[];
  outputs: Array<{ label: string; detail: string }>;
  evidence: Evidence[];
  attempts: AttemptRecord[];
  /** Oldest first; invocation_id, not attempt, identifies a retry. */
  diagnostics?: DevelopmentDiagnostic[];
  /** Null/missing means no diagnostic is confirmed for the current generation. */
  currentDiagnosticId?: string | null;
}

export interface ReviewFile {
  path: string;
  status: string;
  additions: number | null;
  deletions: number | null;
  diff: string;
}

export interface ReviewFinding {
  id: string;
  severity: "blocking" | "warning" | "info";
  title: string;
  message: string;
  path: string;
  impact?: string;
  recommendation?: string;
}

export type AcceptanceAssessment = "satisfied" | "partial" | "not_satisfied" | "unverified" | "manual_verification";

export type AcceptanceReference =
  | { kind: "check"; reference: string; status: "passed" | "failed"; scope: "command"; name: string; testsExecuted: number | null }
  | { kind: "inspection"; reference: string; status: "inspected"; scope: "file"; digest: string;
      observedRanges?: Array<{ startLine: number; endLine: number; characters: number; characterTruncated: boolean }>;
      fullRead?: boolean; truncated?: boolean };

export interface AcceptanceCriterion {
  id: string;
  label: string;
  status: "not_mapped" | "not_checked" | "passed" | "failed" | "reviewed" | AcceptanceAssessment;
  evidence: string;
  requirementsRevision?: string;
  assessment?: AcceptanceAssessment;
  rationale?: string;
  references?: AcceptanceReference[];
  gaps?: string[];
  manualVerification?: string[];
}

export interface ReviewBrief {
  readiness: "ready" | "blocked" | "incomplete" | "pending" | "approved";
  title: string;
  summary: string;
  decisionReason: string;
  approvalAllowed: boolean;
  problem: { request: string; analysis: string };
  changes: string[];
  acceptance: AcceptanceCriterion[];
  files: ReviewFile[];
  diff: string;
  diffTruncated: boolean;
  checks: Evidence[];
  findings: ReviewFinding[];
  history: AttemptRecord[];
  limits: string[];
  diagram: { title: string; caption: string; steps: Array<{ title: string; detail: string }> } | null;
  approvalRecord: { label: string; detail: string; candidate: string; commit: string } | null;
}

export interface RunView {
  schemaVersion: 1;
  run: {
    id: string;
    project: string;
    title: string;
    cycle: string;
    profile: string;
    provider: string;
    branch: string;
    candidate: string;
    iteration: number;
    roundAttempt: number;
    maxAttempts: number;
    status: string;
    elapsed: string;
    createdAt: string;
    updatedAt: string;
    finalCommit: string;
    integrated: boolean;
    delivery?: import("../types").DeliveryState;
  };
  activeStep: StepId | null;
  activeEdge: EdgeId | null;
  steps: WorkflowStep[];
  activity: ActivityEvent[];
  activityTruncated: boolean;
  review: ReviewBrief;
}
