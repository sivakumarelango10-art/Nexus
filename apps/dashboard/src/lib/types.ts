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
  notifications?: NotificationSummary;
}

export type Severity = "INFO" | "SUCCESS" | "WARNING" | "ERROR" | "CRITICAL";

export interface NotificationSummary {
  unread: number;
  by_severity: Partial<Record<Severity, number>>;
  highest: Severity | null;
  channels?: Record<string, Severity>;
  muted?: string[];
}

export interface DeliveryRow {
  channel: string;
  status: "pending" | "sent" | "failed" | "cancelled";
  attempts: number;
  last_error: string | null;
}

export interface NotificationRow {
  id: number;
  category: string;
  severity: Severity;
  title: string;
  message: string;
  source: string;
  repository: string | null;
  job_id: number | null;
  occurrences: number;
  created_at: string;
  last_seen_at: string;
  acknowledged_at: string | null;
  deliveries: DeliveryRow[];
}

export interface CycleRow {
  id: number;
  trigger: string;
  status: string;
  started_at: string;
  finished_at: string | null;
  heartbeat_at: string;
  error: string;
  summary: { jobs?: Record<string, number>; paused_minutes?: number[] };
}

export interface MissedSlot {
  slot_date: string;
  scheduled_at: string;
  grace_ended_at: string;
  catchup_until: string;
  eligible: boolean;
  blocked_reason: string | null;
}

export interface RecoveryPlan {
  auto_recover_enabled: boolean;
  monitoring_active: boolean;
  grace_hours: number;
  catchup_hours: number;
  cycle_running: boolean;
  interrupted_runs: { run_id: number; trigger: string; scheduled_slot: string | null;
    started_at: string; finished_at: string | null }[];
  missed_slots: MissedSlot[];
  recommended_slot: string | null;
  requested_at: string | null;
  emergency_stop: boolean;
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

export type CheckState = "passed" | "failed" | "timed_out" | "skipped" | "not_applicable";

export interface ScanSummary {
  phase?: string;
  result?: "clean" | "findings" | "partial" | "empty" | "failed";
  coverage?: number;
  confidence?: "high" | "medium" | "low" | "none";
  total?: number;
  raw_health?: number | null;
  checks?: { applicable: number; completed: number; skipped: number; timed_out: number;
    failed_prerequisites: string[] };
  categories?: Record<string, CheckState>;
}

export interface ScanRow {
  id: number;
  started_at: string;
  finished_at: string | null;
  status: string;
  health_score: number | null;
  summary: ScanSummary | null;
  error: string | null;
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
  evidence?: string | null;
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
