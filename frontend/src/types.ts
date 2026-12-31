// Mirrors src/prtrail/models.py. Keep in sync with the Python contract.

export type FileKind = "logic" | "test" | "config" | "lockfile" | "generated" | "docs" | "migration";
export type Severity = "critical" | "high" | "medium" | "low";
export type FindingStatus = "confirmed" | "potential" | "demoted" | "disputed" | "draft";
export type BoxKind = "intent" | "finding" | "better_way" | "unknown" | "evidence";
export type VerdictLabel = "Needs rework" | "Merge after fixes" | "Merge" | "Can't judge" | "Pending";
export type Phase =
  | "queued" | "fetch" | "triage" | "entrypoints" | "walk" | "leftover"
  | "disprove" | "anchor" | "whole_picture" | "verdict" | "done" | "failed" | "paused";

export interface Goal {
  id: string;
  text: string;
  status: "achieved" | "partly" | "missed" | "unknown" | "pending";
  reason: string;
}

export interface PullRequest {
  repo: string;
  number: number | null;
  title: string;
  url: string;
  author: string;
  body: string;
  base_ref: string;
  head_ref: string;
  base_sha: string;
  head_sha: string;
  goals: Goal[];
}

export interface RunInfo {
  id: string;
  model: string;
  effort: string;
  mode: "fast" | "full" | "replay";
  status: "queued" | "running" | "paused" | "done" | "failed";
  phase: Phase;
  message: string;
  started_at: string | null;
  finished_at: string | null;
  budget_usd: number;
  manifest: Record<string, unknown>;
  /** Why a paused or stopped run did not finish: "" | "budget" | "limit" | "interrupted" | "failed". */
  stopped?: string;
  phases_done?: string[];
}

export interface Story {
  headline: string;
  before: string;
  after: string;
  example: string;
  watch: string;
}

export interface ChangedFile {
  path: string;
  kind: FileKind;
  change: "added" | "modified" | "deleted" | "renamed";
  additions: number;
  deletions: number;
  review_status: "queued" | "analysing" | "done" | "skipped";
  findings: number;
  note: string;
}

export interface Entrypoint {
  id: string;
  kind: "http_route" | "cli" | "job" | "consumer" | "event_handler" | "export" | "unknown";
  label: string;
  file: string;
  line: number;
  framework: string;
  input_shape: string;
  shape_source: string;
}

export interface FlowNode {
  id: string;
  label: string;
  file: string;
  line: number | null;
  kind: "entry" | "changed" | "context" | "external" | "data";
  inferred: boolean;
  step_id: string | null;
  finding_ids: string[];
  status: "pending" | "visiting" | "done";
}

export interface FlowEdge {
  id?: string | null;
  source: string;
  target: string;
  label: string;
  inferred: boolean;
}

export interface Flow {
  nodes: FlowNode[];
  edges: FlowEdge[];
}

export interface Box {
  kind: BoxKind;
  title: string;
  body: string;
  finding_id: string | null;
  severity: Severity | null;
}

export interface Step {
  id: string;
  index: number;
  title: string;
  entrypoint_id: string | null;
  node_id: string | null;
  file: string;
  start_line: number;
  end_line: number;
  code: string;
  highlight_lines: number[];
  status: "draft" | "checked";
  narration: string;
  boxes: Box[];
  /** Set when the step could not be reviewed; a resumed run walks it again. */
  error?: string;
}

export interface Finding {
  id: string;
  n: number;
  title: string;
  severity: Severity;
  status: FindingStatus;
  area: "correctness" | "integration" | "reliability" | "security" | "tests" | "goal";
  confidence: number;
  band: "high" | "medium" | "low";
  file: string;
  line: number | null;
  end_line: number | null;
  anchored: boolean;
  quote: string;
  chain: string;
  disprove_by: string;
  better_way: string;
  evidence: string[];
  checks_passed: string[];
  step_id: string | null;
  demoted_reason: string;
  disputed_reason: string;
  model: string;
  assumption: string;
  /** The user's mark on this finding. A measurement signal only: it never changes the verdict. */
  feedback?: Feedback | null;
  /** On a re-review: still "open", "moved" (still open elsewhere) or "fixed" (shown as demoted). "" when new. */
  carried?: "" | "open" | "moved" | "fixed";
  previous_line?: number | null;
}

export type FeedbackLabel = "useful" | "not-useful" | "trade-off" | "nit";

export interface Feedback {
  label: FeedbackLabel;
  note: string;
  at: string;
}

export interface Question {
  id: string;
  text: string;
  why: string;
  affects: string[];
  options: string[];
  assumption: string;
  status: "open" | "answered" | "skipped";
  answer: string;
  answered_by: "" | "you" | "your AI";
  /** answer option -> finding id -> field changes, e.g. {"No, fail once": {"f2": {"severity": "medium"}}} */
  effects?: Record<string, Record<string, Record<string, unknown>>>;
}

export interface Unknown {
  id: string;
  question: string;
  status: "answered" | "open" | "not_asked";
  why_unknown: string;
  assumed: string;
  impact: string;
  sources: string[];
  answer: string;
}

export interface CoverageRow {
  kind: string;
  files_done: number;
  files_total: number;
  lines_done: number;
  lines_total: number;
  how: string;
}

export interface CoverageGap {
  path: string;
  lines: string;
  count: number;
  reason: string;
}

export interface Coverage {
  logic_lines_done: number;
  logic_lines_total: number;
  logic_files_done: number;
  logic_files_total: number;
  threshold: number;
  rows: CoverageRow[];
  gaps: CoverageGap[];
  context_units: number;
  context_lines: number;
}

export interface Verdict {
  label: VerdictLabel;
  rule: string;
  provisional: boolean;
  waiting_on: string[];
  previous: string | null;
  change_reason: string;
}

export interface Check {
  id: string;
  text: string;
  passed: boolean | null;
  weight: number;
  evidence: string;
  finding_id: string | null;
}

export interface Deduction {
  text: string;
  points: number;
}

export interface Score {
  value: number | null;
  cap: number | null;
  cap_reason: string;
  confidence: number | null;
  range_note: string;
  summary: string;
  checks: Check[];
  deductions: Deduction[];
  metrics: Record<string, unknown>;
}

export interface Scores {
  implementation: Score;
  simplicity: Score;
}

export interface PhaseCost {
  phase: string;
  usd: number;
  tokens_in: number;
  tokens_out: number;
  cache_read: number;
  seconds: number;
  model: string;
}

export interface Cost {
  usd: number;
  tokens_in: number;
  tokens_out: number;
  cache_read: number;
  seconds: number;
  by_phase: PhaseCost[];
}

export interface Narration {
  seq: number;
  phase: string;
  text: string;
  kind: "info" | "finding" | "warning" | "thinking";
}

export interface ReviewState {
  schema_version: number;
  id: string;
  created_at: string;
  pr: PullRequest;
  run: RunInfo;
  story: Story;
  files: ChangedFile[];
  entrypoints: Entrypoint[];
  flow: Flow;
  steps: Step[];
  findings: Finding[];
  questions: Question[];
  unknowns: Unknown[];
  coverage: Coverage;
  verdict: Verdict;
  scores: Scores;
  cost: Cost;
  narration: Narration[];
  finding_budget: number;
  question_cap: number;
  /** Set on a re-review: the earlier session it builds on. */
  previous_session?: string | null;
  rereview?: ReReview | null;
  /** Runs after the first, by run id ("B"): a blind second opinion. The top-level fields stay run A. */
  other_runs?: Record<string, ReviewState>;
  /** Run A set against the second opinion, see prtrail/engine/reconcile.py. */
  compare?: Compare | null;
  /** Draft reviews posted to GitHub from this session, on the user's action. */
  github_posts?: GitHubPost[];
  /** Set when the PR is past one review sitting: the size and a reading split by entrypoint lane. */
  size?: SizeNotice | null;
  _meta?: { seq: number; position: number };
}

/** One reading sitting of a large PR: one or more entrypoint lanes, a part of one, or the leftover pass. */
export interface Sitting {
  label: string;
  lines: number;
  lanes: string[];
}

/** A calm notice for a PR past what people review well in one sitting. Computed locally, no model call. */
export interface SizeNotice {
  logic_lines: number;
  logic_files: number;
  over_lines: boolean;
  over_files: boolean;
  stacked: boolean;
  headline: string;
  why: string;
  proposal: string;
  sittings: Sitting[];
}

/** A pending (draft) review posted to the PR with the user's own gh. Only they see it until they submit it. */
export interface GitHubPost {
  review_id: number | null;
  html_url: string;
  state: string;
  at: string;
  head_sha: string;
  findings: string[];
  comments: number;
}

/** What a draft review would contain, from GET /api/sessions/{id}/github (local only, no GitHub call). */
export interface GitHubPlan {
  repo: string;
  number: number | null;
  head_sha: string;
  body: string;
  comments: { n: number | null; finding_id: string; title: string; severity: Severity; status: string; path: string; line: number; body: string }[];
  skipped: { n: number | null; finding_id: string; title: string; reason: string }[];
  problem: string;
  previous: GitHubPost[];
  diff_checked: boolean;
  can_post: boolean;
}

/** A review of only the commits pushed since an earlier finished review of the same PR. */
export interface ReReview {
  previous_session: string;
  previous_head_sha: string;
  head_sha: string;
  commits: number;
  fixed: number;
  still_open: number;
  moved: number;
  new: number;
  note: string;
}

export type CompareGroup = "both" | "only_a" | "only_b" | "settled";

export interface CrossCheck {
  model: string;
  checked_run: string;
  verdict: string; // real | likely_real | not_real | unchecked
  reason: string;
  evidence: string[];
}

export interface CompareItem {
  id: string;
  group: CompareGroup;
  title: string;
  severity: Severity;
  area: string;
  file: string;
  line: number | null;
  a: string | null;
  b: string | null;
  status: FindingStatus;
  confidence: number;
  band: "high" | "medium" | "low";
  note: string;
  cross_check: CrossCheck | null;
}

export interface CompareRun {
  id: string;
  model: string;
  effort: string;
  backend: string;
  status: string;
  verdict: Verdict;
  implementation: number | null;
  simplicity: number | null;
  logic_lines_done: number;
  logic_lines_total: number;
  usd: number;
  seconds: number;
  cost_source: string;
  shown: number;
}

export interface Compare {
  status: "running" | "reconciling" | "done" | "failed";
  message: string;
  a: string;
  b: string;
  runs: CompareRun[];
  items: CompareItem[];
  verdict: Verdict;
  check_changes: { id: string; text: string; a: boolean | null; b: boolean | null }[];
  counts: Partial<Record<CompareGroup, number>>;
  cost: { usd: number; seconds: number };
  estimate: Partial<RerunEstimate>;
  started_at: string | null;
  finished_at: string | null;
}

export interface RerunEstimate {
  model: string;
  effort: string;
  backend: string;
  deep_model: string;
  mode: string;
  usd: [number, number];
  seconds: [number, number];
  review_usd: [number, number];
  cross_checks: { max: number; usd: number };
  run_a_usd: number;
  doubles: string;
  notes: string[];
  text: string;
  budget_usd: number | null;
}

export interface RerunPlan {
  estimate: RerunEstimate;
  can_run: boolean;
  problem: string | null;
  defaults: { model: string; effort: string; backend: string; budget_usd: number };
  run_a: { model: string; effort: string; backend: string };
  models: string[];
  models_by_backend?: Record<string, string[]>;
  default_model_by_backend?: Record<string, string>;
  efforts: string[];
  backends: string[];
  hint?: string;
}

export type Op = "set" | "upsert" | "append" | "merge";

export interface ReviewEvent {
  seq: number;
  op: Op;
  path: string;
  value: unknown;
  label: string;
  delay_ms: number;
}

export interface SessionSummary {
  id: string;
  repo: string;
  number: number | null;
  title: string;
  verdict: string;
  status: string;
  steps_total: number;
  position: number;
  runs: number;
  updated_at: string;
  created_at?: string;
  head_sha?: string;
  /** One key per PR, so a PR's reviews are shown together. */
  group?: string;
  previous_session?: string | null;
  rereview?: ReReview | null;
  stopped?: string;
  message?: string;
}

export interface AskAnswer {
  answer: string;
  model: string;
  usd: number;
}

/** GET /api/stats, computed locally from ~/.prtrail/sessions.db (see src/prtrail/stats.py). */
export interface Stats {
  filters: { repo: string; since: string; include_replays: boolean; replays_left_out: number };
  reviews: number;
  finished: number;
  by_backend: { backend: string; model: string; reviews: number; finished: number; median_seconds: number | null; median_usd: number | null; total_usd: number | null }[];
  time_seconds: { median: number | null; p90: number | null; reviews: number };
  cost_usd: { median: number | null; p90: number | null; total: number | null };
  estimate: { reviews: number; within: number; over: number; under: number; median_actual_over_high: number | null; median_estimate_high_usd: number | null; median_actual_usd: number | null };
  findings: { shown_per_review: number | null; shown_total: number; duplicates_merged_total: number; duplicates_merged_per_review: number | null };
  feedback: {
    counts: Record<FeedbackLabel, number>;
    rated: number;
    false_positive_rate: number | null;
    trade_off_share: number | null;
    action_rate: number | null;
    acted: number;
    addressed: number;
    shown_in_measured_reviews: number;
    measured_reviews: number;
  };
  verdicts: { cant_judge: number; cant_judge_rate: number | null; mean_coverage: number | null };
  questions: { asked: number; answered: number; skipped: number; changed_a_finding: number };
  targets: {
    false_positive_rate: { now: number; goal: number; status: TargetStatus; goal_status: TargetStatus };
    action_rate: { min: number; status: TargetStatus };
  };
}

export type TargetStatus = "met" | "not met" | "no data";
