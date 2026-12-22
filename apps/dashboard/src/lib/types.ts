export type AgentState =
  | "idle" | "discovering" | "scanning" | "repairing" | "reviewing" | "creating" | "working"
  | "coordinating" | "stopped";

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
  autonomy?: { mode: number; mode_name: string; default_mode: number; pending_approvals: number };
  agents?: AgentsOverview;
}

export interface AgentRoleRow {
  role: string; title: string; description: string; state: "working" | "idle";
  running: number; completed: number;
  task: { id: number; step: string; goal_id: number; target: string | null;
          since: string | null } | null;
}

export interface AgentGoalRow {
  id: number; kind: string; target: string | null; status: string; requested_by: string;
  ai_calls_used: number; ai_calls_budget: number; summary: Record<string, unknown>;
  error: string | null; created_at: string | null; finished_at: string | null;
  cancel_requested: boolean;
}

export interface AgentsOverview {
  roles: AgentRoleRow[]; active_goals: number; running_tasks: number; goals: AgentGoalRow[];
}

export interface AgentTaskRow {
  id: number; role: string; step: string; status: string; attempts: number;
  depends_on: number[]; error: string | null; output: Record<string, unknown>;
  started_at: string | null; finished_at: string | null;
}

export interface AgentMessageRow {
  id: number; type: string; from: string; to: string; task_id: number | null;
  payload: Record<string, unknown>; created_at: string | null;
}

export interface AgentGoalDetail extends AgentGoalRow {
  tasks: AgentTaskRow[]; messages: AgentMessageRow[];
}

export type MemoryKind = "architecture" | "bug" | "fix" | "failed_fix" | "decision" |
  "instruction" | "execution" | "policy";
export interface MemoryEntryRow {
  id: number; kind: MemoryKind; repository: string | null; title: string; content: string;
  source: string; source_ref: string | null; approved: boolean; created_at: string;
  updated_at: string; sources?: string[]; seen_count?: number; use_count?: number;
  superseded_by?: number | null; score?: number;
  reasons?: { similarity: number; method: string; recency: number; scope: number };
}
export interface MemoryList { mode: "search" | "list"; entries: MemoryEntryRow[] }
export interface MemoryStats {
  total: number; current: number; superseded: number; by_kind: Record<string, number>;
  embedded: number; not_embedded: number; embedding_models: string[];
  repositories: { repository: string | null; entries: number }[];
  kinds: Record<string, string>;
}

export type Permission = "allow" | "approval" | "deny";
export interface OperationDecision { permission: Permission; reasons: string[] }

export interface RepoPolicyStored {
  mode: number | null; operations: Record<string, string>; repair_categories: string[] | null;
  max_risk: string | null; max_files: number | null; max_lines: number | null;
  max_prs_per_day: number | null; rollback: string | null; note: string | null;
  updated_at: string | null; updated_by: string;
}

export interface EffectivePolicy {
  full_name: string; mode: number; mode_name: string; source: "repository" | "default" | "fixture";
  global_mode: number; write_authorized: boolean; operations: Record<string, OperationDecision>;
  repair_categories: string[]; max_risk: string; max_files: number; max_lines: number;
  max_prs_per_day: number; rollback: string; policy: RepoPolicyStored | null;
}

export interface AutonomyOverview {
  global: { mode: number; mode_name: string; default_mode: number; default_mode_name: string;
    operations: Record<string, string>; mode_before_kill: number | null; stop: boolean;
    source: string };
  create_repo: OperationDecision;
  modes: { mode: number; name: string; summary: string; operations: Record<string, Permission> }[];
  operations: string[];
  categories: string[];
  defaults: { max_risk: string; max_files: number; max_lines: number; max_prs_per_day: number;
    rollback: string; repair_categories: string[] };
  repositories: EffectivePolicy[];
}

export interface ApprovalRow {
  id: number; kind: "branch_push" | "open_pr" | "merge" | "create_repo"; repository: string;
  subject_id: number | null; pin: string; risk_tier: string | null; title: string;
  details: Record<string, unknown>; status: string; requested_by: string; created_at: string;
  expires_at: string; decided_by: string | null; decided_at: string | null; reason: string | null;
  executed_at: string | null; error: string | null; diff: string | null;
}

export interface AutonomyEvent {
  id: number; at: string; actor: string; action: string; target: string | null;
  details: Record<string, unknown>;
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
  status: "pending" | "sending" | "sent" | "failed" | "cancelled";
  attempts: number;
  last_error: string | null;
  /** What the provider confirmed (SMTP acceptance, Telegram message id); null before 2026-12-07. */
  receipt?: string | null;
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

/** One IST day of the 12:10 AM contribution check. `error` never reaches the stored record. */
export interface ContributionDay {
  day: string; state: "fulfilled" | "pending" | "waiting" | "missed"; commits?: number;
  pull_requests?: number; by_nexus?: boolean; reason?: string | null;
}
export interface Contributions { enabled: boolean; time: string; days: ContributionDay[] }

export interface MissedSlot {
  slot_date: string;
  /** missed: never started; failed / interrupted: every run for the day ended badly */
  kind?: "missed" | "failed" | "interrupted";
  scheduled_at: string;
  grace_ended_at: string;
  catchup_until: string;
  last_run_ended_at?: string | null;
  next_attempt_at?: string;
  attempts?: number;
  max_attempts?: number;
  eligible: boolean;
  /** true when the reason clears on its own (power, internet, retry pause, a cycle running) */
  waiting?: boolean;
  blocked_reason: string | null;
}

export interface RecoveryConditions {
  on_mains: boolean | null;
  battery_percent: number | null;
  online: boolean;
  blocked_reason: string | null;
}

export interface RecoveryPlan {
  auto_recover_enabled: boolean;
  monitoring_active: boolean;
  grace_hours: number;
  catchup_hours: number;
  timezone?: string;
  /** 24-hour "HH:MM" in IST */
  scheduled_time?: string;
  retry_minutes?: number;
  max_attempts?: number;
  min_battery_percent?: number;
  conditions?: RecoveryConditions | null;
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

export type CheckStatus = "ok" | "warn" | "fail";

/** GET /api/diagnostics: the `nexus doctor` report. */
export interface DiagnosticsReport {
  generated_at: string;
  status: CheckStatus;
  checks: DiagnosticCheck[];
}
export interface DiagnosticCheck {
  name: string; status: CheckStatus; summary: string; hint?: string | null;
}

/** GET /api/integrations: status only; secrets are reported as stored / not stored, never sent. */
export interface DeliveryReceipt {
  status: string; attempts: number; delivered_at: string | null; title: string;
  error: string | null;
}
export interface IntegrationHistoryRow {
  id: number; at: string | null; action: string; target: string | null;
  details: Record<string, unknown> | null;
}
export interface IntegrationsOverview {
  generated_at: string;
  github: {
    auth_mode_setting: string; write_access: string; configure: string;
    last_discovery: { id: number; status: string; auth_mode: string; started_at: string | null;
      finished_at: string | null; repos_seen: number } | null;
  };
  notifications: {
    channels: Record<"desktop" | "email" | "telegram", boolean>; problems: string[];
    last_delivery: Record<string, DeliveryReceipt | null>;
    confirmed_arrival: Record<string, string | null>;
    telegram_min_severity: string; configure: string;
  };
  platform: { checks: DiagnosticCheck[]; configure: string };
  ai: { configure: string };
  history: IntegrationHistoryRow[];
}
export type IntegrationTarget = "github" | "ai" | "platform";
export interface IntegrationTestResult {
  target: IntegrationTarget; tested_at: string; ok: boolean;
  mode?: string; authenticated?: boolean; login?: string | null; remaining?: number;
  limit?: number; error?: string; configured?: number; healthy?: string[];
  providers?: ProviderStatus[]; failed?: string[]; warnings?: string[];
  checks?: DiagnosticCheck[];
}

export interface SelfVersion { sha: string; title: string; at: string | null }
export interface SelfUpdateStep {
  name: string; status: "running" | "passed" | "failed"; seconds?: number; detail?: string;
}
export type SelfUpdateStatus = "preparing" | "switching" | "installed" | "failed" | "rolled_back"
  | "rollback_failed";
export interface SelfUpdateRow {
  id: number; from_sha: string; to_sha: string; status: SelfUpdateStatus; error: string | null;
  requested_by: string; steps: SelfUpdateStep[]; created_at: string; finished_at: string | null;
}
export interface SelfUpdateCheck {
  state: "current" | "ready" | "waiting" | "blocked"; reason: string; checked_at: string;
  latest: (SelfVersion & { signed: boolean }) | null; commits: { sha: string; title: string }[];
}
export type SelfProblemState = "open" | "working" | "prepared" | "not_fixed" | "fixed"
  | "dismissed";
export interface SelfProblemRow {
  id: number; exception: string; message: string | null; path: string; line: number;
  function: string; frames: { path: string; line: number; function: string }[];
  occurrences: number; first_seen_at: string; last_seen_at: string;
  dismissed_reason: string | null; state: SelfProblemState; protected: string | null;
  repair: { goal_id: number; status: string | null; explanation: string | null;
    risk_tier: string | null; files: string[]; diff: string; pr_url: string | null;
    problem: string | null } | null;
}
export interface SelfCare {
  update: {
    mode: "off" | "notify" | "install"; repository: string;
    installed: { sha: string | null; title?: string; at?: string; branch?: string;
      error?: string };
    check: SelfUpdateCheck | null; blockers: string[]; updates: SelfUpdateRow[];
  };
  repair: { mode: "off" | "notify" | "prepare"; repository: string; blocked: string | null;
    problems: SelfProblemRow[] };
}
