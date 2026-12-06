export type AgentState =
  | "idle" | "discovering" | "scanning" | "repairing" | "reviewing" | "creating" | "working"
  | "stopped";

export interface JobRow {
  id: number;
  kind: string;
  target: string | null;
  status: string;
  attempts: number;
  error: string;
  updated_at: string;
}

export interface RepairRow {
  id: number;
  repository: string | null;
  status: string;
  risk: string | null;
  pr_url: string | null;
  model: string | null;
  updated_at: string;
}

export interface IdeaRow {
  id: number;
  name: string;
  title: string;
  score: number;
  status: string;
  repository: string | null;
}

export interface NexusState {
  version: string;
  agent: { state: AgentState; job: string | null; target: string | null; since: string | null };
  stop: boolean;
  queue: Record<string, number>;
  jobs: JobRow[];
  repairs: RepairRow[];
  ideas: IdeaRow[];
  portfolio: {
    repositories: number;
    scanned: number;
    average_health: number | null;
    by_category: Record<string, number>;
  };
}

export interface Repository {
  id: number;
  full_name: string;
  name: string;
  visibility: string;
  primary_language: string | null;
  category: string;
  effective_class: string;
  health_score?: number | null;
  open_pr_count: number | null;
  open_issues: number | null;
  last_commit_at: string | null;
  html_url: string;
}

export interface Finding {
  id: number;
  tool: string;
  rule: string;
  severity: string;
  confidence: string;
  message: string;
  path: string | null;
  line: number | null;
}

export interface ProviderStatus {
  provider: string;
  configured: boolean;
  healthy?: boolean;
  models?: number;
  quota_group?: string;
  cooldown_s?: number | null;
  error?: string | null;
}
