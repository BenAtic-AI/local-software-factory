import type { RunView } from "./flow/types";

export type ProfileId = "dotnet" | "python";
export type ProviderId = "copilot" | "codex";

export interface Bootstrap {
  version: string;
  profiles: Array<{ id: ProfileId; label: string }>;
  default_profile: ProfileId;
  providers: Array<{ id: ProviderId; label: string; description: string }>;
  default_provider: ProviderId;
  demo_task: string;
}

export interface ProjectConfig {
  profile?: ProfileId;
  demo?: boolean;
  workflow_version?: string;
  max_attempts?: number;
  model?: { provider?: ProviderId; name?: string; timeout_seconds?: number };
}

export interface GitHubBinding {
  provider: "github";
  repository: string;
  repository_id: number;
  url: string;
  target_branch: "main";
  verified_target?: string;
}

export interface Publication {
  status: "prepared" | "publishing" | "branch_published" | "pr_open" | "pr_merged" | "pr_closed" | "unknown" | "blocked";
  proposal?: {
    id: string;
    operation?: "create" | "update";
    pr_number?: number;
    expected_head?: string;
    repair_id?: string;
    repository: string;
    repository_id: number;
    target_branch: "main";
    target_sha: string;
    branch: string;
    commit: string;
    candidate_tree: string;
    created_at: string;
  };
  pr?: {
    number: number;
    url: string;
    head_sha: string;
    base_sha: string;
    state: "open" | "closed";
    merged: boolean;
    mergeable: boolean | null;
  };
  observed_at?: string;
  error?: string;
  stale?: boolean;
  repair_pending?: boolean;
  published_commit?: string;
}

export interface RepairRound {
  id: string;
  number: number;
  return_to?: "develop" | "analyze";
  previous_commit: string;
  target_sha: string;
  pr_number: number;
  reason: string;
  requested_at: string;
}

export interface Project {
  slug: string;
  path: string;
  config: ProjectConfig;
  github?: GitHubBinding;
  run_count?: number;
  awaiting_input?: number;
  active_count?: number;
}

export interface AnalysisPlan {
  context_revision?: string;
  criteria_revision?: string;
  summary?: string;
  acceptance_criteria?: string[];
  plan?: string[];
  questions?: string[];
  criteria_changes?: {
    previous: string[];
    current: string[];
    added: string[];
    removed: string[];
    retained: string[];
    previous_context_revision: string;
    context_revision: string;
  };
}

export interface EvaluationCheck {
  name: string;
  argv?: string[];
  passed: boolean;
  exit_code?: number | null;
  summary?: string;
  log_excerpt?: string;
  log_path?: string;
  tests_executed?: number | null;
}

export interface Evaluation {
  passed?: boolean;
  summary?: string;
  checks?: EvaluationCheck[];
}

export interface AgentReview {
  passed?: boolean;
  summary?: string;
  findings?: Array<{
    severity: "blocking" | "warning" | "info";
    message: string;
    path?: string;
  }>;
}

export interface RunInterrupt {
  kind: string;
  questions?: string[];
  candidate_tree?: string;
  message?: string;
}

export interface DeliveryState {
  status: "not_committed" | "committed_local" | "legacy_integrated" | "unknown"
    | "branch_published" | "pr_open" | "pr_merged" | "pr_closed" | "publication_unknown" | "publication_blocked";
  label: string;
  detail: string;
  commit: string;
  publication: "unverified" | "branch_published";
  pull_request: "unverified" | "open" | "merged" | "closed";
  integration: "legacy_direct" | "unverified" | "pr_merged";
  pr_url?: string;
  observed_at?: string;
  direct_integration_allowed: false;
  policy: string;
}

export interface RunState {
  run_id: string;
  task?: string;
  status: string;
  worker?: "demo" | ProviderId;
  attempt?: number;
  round_attempt?: number;
  config?: ProjectConfig;
  branch?: string;
  candidate_tree?: string;
  final_commit?: string;
  integrated_commit?: string;
  delivery?: DeliveryState;
  github?: GitHubBinding;
  publication?: Publication;
  repair?: RepairRound & {
    expected_head?: string;
    reconciliation?: { tree: string; conflicts: string[]; previous_tree: string };
  };
  repair_history?: Array<RepairRound & { final_commit?: string }>;
  plan?: AnalysisPlan;
  /** Existing public clarification records; never infer question pairing for legacy answers. */
  answers?: string[];
  context_answers?: Array<{
    kind: string;
    content: string;
    questions?: string[];
    digest?: string;
  }>;
  evaluation?: Evaluation;
  review?: AgentReview;
  feedback?: string[];
  diff?: string;
  current_diff?: string;
  interrupts?: RunInterrupt[];
  active?: boolean;
  error?: string;
  pending?: boolean;
  retryable?: boolean;
  metadata?: {
    run_id?: string;
    task?: string;
    created_at?: string;
    updated_at?: string;
    integrated?: boolean;
    integrated_at?: string;
  };
}

export type RunAction =
  | "answer"
  | "approve"
  | "changes"
  | "replan"
  | "recheck"
  | "reject"
  | "resume";

export interface RunResponse {
  view: RunView;
  state: RunState;
  active: boolean;
  error: string | null;
  allowed_actions: RunAction[];
}

export interface ProjectResponse {
  project: Project;
  runs: RunState[];
}

export interface ActionPayload {
  action: RunAction;
  repair_id?: string;
  text?: string;
  candidate_tree?: string;
}

export interface RepairPayload {
  text: string;
  return_to: "develop" | "analyze";
  expected_commit: string;
  expected_pr_number: string;
}

export interface RunLocation {
  run_id: string;
  url: string;
  slug?: string;
}

export interface NewProject {
  slug: string;
  github_repository: string;
  spec: string;
  profile: ProfileId;
  provider: ProviderId;
  model: string;
}
