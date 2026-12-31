import type {
  Box,
  ChangedFile,
  Check,
  Coverage,
  Entrypoint,
  Finding,
  FlowEdge,
  FlowNode,
  GitHubPost,
  Narration,
  Question,
  ReviewState,
  RunInfo,
  Score,
  Step,
  Unknown,
} from "../types";

/**
 * A live session's first event can arrive with partial objects (the engine
 * fills the state as it goes). Every screen expects the full shape from
 * models.py, so fill in the defaults here, once, before anything renders.
 */

type Raw = Record<string, unknown>;

const obj = (v: unknown): Raw => (v && typeof v === "object" && !Array.isArray(v) ? (v as Raw) : {});
const arr = (v: unknown): Raw[] => (Array.isArray(v) ? v.filter((x) => x && typeof x === "object") as Raw[] : []);
const str = (v: unknown, d = ""): string => (typeof v === "string" ? v : v == null ? d : String(v));
const num = (v: unknown, d = 0): number => (typeof v === "number" && Number.isFinite(v) ? v : d);
const numOrNull = (v: unknown): number | null => (typeof v === "number" && Number.isFinite(v) ? v : null);
const strs = (v: unknown): string[] => (Array.isArray(v) ? v.filter((x) => typeof x === "string") : []);
const nums = (v: unknown): number[] => (Array.isArray(v) ? v.filter((x): x is number => typeof x === "number") : []);

function score(v: unknown): Score {
  const s = obj(v);
  return {
    value: numOrNull(s.value),
    cap: numOrNull(s.cap),
    cap_reason: str(s.cap_reason),
    confidence: numOrNull(s.confidence),
    range_note: str(s.range_note),
    summary: str(s.summary),
    checks: arr(s.checks).map(
      (c, i): Check => ({
        id: str(c.id, `c${i + 1}`),
        text: str(c.text),
        passed: typeof c.passed === "boolean" ? c.passed : null,
        weight: num(c.weight, 4),
        evidence: str(c.evidence),
        finding_id: (c.finding_id as string) ?? null,
      }),
    ),
    deductions: arr(s.deductions).map((d) => ({ text: str(d.text), points: num(d.points) })),
    metrics: obj(s.metrics),
  };
}

export function normalizeState(input: unknown): ReviewState {
  const s = obj(input);
  const pr = obj(s.pr);
  const run = obj(s.run);
  const story = obj(s.story);
  const flow = obj(s.flow);
  const cov = obj(s.coverage);
  const ver = obj(s.verdict);
  const scores = obj(s.scores);
  const cost = obj(s.cost);

  const runInfo: RunInfo = {
    id: str(run.id, "A"),
    model: str(run.model),
    effort: str(run.effort, "medium"),
    mode: (run.mode as RunInfo["mode"]) || "full",
    status: (run.status as RunInfo["status"]) || "queued",
    phase: (run.phase as RunInfo["phase"]) || "queued",
    message: str(run.message),
    started_at: (run.started_at as string) ?? null,
    finished_at: (run.finished_at as string) ?? null,
    budget_usd: num(run.budget_usd, 5),
    manifest: obj(run.manifest),
  };

  const coverage: Coverage = {
    logic_lines_done: num(cov.logic_lines_done),
    logic_lines_total: num(cov.logic_lines_total),
    logic_files_done: num(cov.logic_files_done),
    logic_files_total: num(cov.logic_files_total),
    threshold: num(cov.threshold, 0.9),
    rows: arr(cov.rows).map((r) => ({
      kind: str(r.kind),
      files_done: num(r.files_done),
      files_total: num(r.files_total),
      lines_done: num(r.lines_done),
      lines_total: num(r.lines_total),
      how: str(r.how),
    })),
    gaps: arr(cov.gaps).map((g) => ({ path: str(g.path), lines: str(g.lines), count: num(g.count), reason: str(g.reason) })),
    context_units: num(cov.context_units),
    context_lines: num(cov.context_lines),
  };

  const out: ReviewState = {
    ...(s as unknown as ReviewState),
    schema_version: num(s.schema_version, 1),
    id: str(s.id),
    created_at: str(s.created_at),
    pr: {
      repo: str(pr.repo, "this repo"),
      number: numOrNull(pr.number),
      title: str(pr.title, "Untitled change"),
      url: str(pr.url),
      author: str(pr.author),
      body: str(pr.body),
      base_ref: str(pr.base_ref),
      head_ref: str(pr.head_ref),
      base_sha: str(pr.base_sha),
      head_sha: str(pr.head_sha),
      goals: arr(pr.goals).map((g, i) => ({
        id: str(g.id, `g${i + 1}`),
        text: str(g.text),
        status: (g.status as "pending") || "pending",
        reason: str(g.reason),
      })),
    },
    run: runInfo,
    story: {
      headline: str(story.headline),
      before: str(story.before),
      after: str(story.after),
      example: str(story.example),
      watch: str(story.watch),
    },
    files: arr(s.files)
      .filter((f) => typeof f.path === "string")
      .map(
        (f): ChangedFile => ({
          path: str(f.path),
          kind: (f.kind as ChangedFile["kind"]) || "logic",
          change: (f.change as ChangedFile["change"]) || "modified",
          additions: num(f.additions),
          deletions: num(f.deletions),
          review_status: (f.review_status as ChangedFile["review_status"]) || "queued",
          findings: num(f.findings),
          note: str(f.note),
        }),
      ),
    entrypoints: arr(s.entrypoints).map(
      (e, i): Entrypoint => ({
        id: str(e.id, `e${i + 1}`),
        kind: (e.kind as Entrypoint["kind"]) || "unknown",
        label: str(e.label, "entrypoint"),
        file: str(e.file),
        line: num(e.line),
        framework: str(e.framework),
        input_shape: str(e.input_shape),
        shape_source: str(e.shape_source),
      }),
    ),
    flow: {
      nodes: arr(flow.nodes)
        .filter((n) => n.id != null)
        .map(
          (n): FlowNode => ({
            id: str(n.id),
            label: str(n.label, str(n.id)),
            file: str(n.file),
            line: numOrNull(n.line),
            kind: (n.kind as FlowNode["kind"]) || "changed",
            inferred: !!n.inferred,
            step_id: (n.step_id as string) ?? null,
            finding_ids: strs(n.finding_ids),
            status: (n.status as FlowNode["status"]) || "pending",
          }),
        ),
      edges: arr(flow.edges)
        .filter((e) => e.source != null && e.target != null)
        .map(
          (e): FlowEdge => ({
            id: (e.id as string) ?? null,
            source: str(e.source),
            target: str(e.target),
            label: str(e.label),
            inferred: !!e.inferred,
          }),
        ),
    },
    steps: arr(s.steps)
      .filter((st) => st.id != null)
      .map((st, i): Step => {
        const start = num(st.start_line, 1);
        return {
          id: str(st.id),
          index: num(st.index, i + 1),
          title: str(st.title, `Step ${i + 1}`),
          entrypoint_id: (st.entrypoint_id as string) ?? null,
          node_id: (st.node_id as string) ?? null,
          file: str(st.file),
          start_line: start,
          end_line: num(st.end_line, start),
          code: str(st.code),
          highlight_lines: nums(st.highlight_lines),
          status: (st.status as Step["status"]) || "draft",
          narration: str(st.narration),
          ...(st.error ? { error: str(st.error) } : {}),
          boxes: arr(st.boxes).map(
            (b): Box => ({
              kind: (b.kind as Box["kind"]) || "evidence",
              title: str(b.title),
              body: str(b.body),
              finding_id: (b.finding_id as string) ?? null,
              severity: (b.severity as Box["severity"]) ?? null,
            }),
          ),
        };
      }),
    findings: arr(s.findings)
      .filter((f) => f.id != null)
      .map(
        (f): Finding => ({
          id: str(f.id),
          n: num(f.n),
          title: str(f.title, "Finding"),
          severity: (f.severity as Finding["severity"]) || "medium",
          status: (f.status as Finding["status"]) || "draft",
          area: (f.area as Finding["area"]) || "correctness",
          confidence: num(f.confidence),
          band: (f.band as Finding["band"]) || "medium",
          file: str(f.file),
          line: numOrNull(f.line),
          end_line: numOrNull(f.end_line),
          anchored: f.anchored === undefined ? true : !!f.anchored,
          quote: str(f.quote),
          chain: str(f.chain),
          disprove_by: str(f.disprove_by),
          better_way: str(f.better_way),
          evidence: strs(f.evidence),
          checks_passed: strs(f.checks_passed),
          step_id: (f.step_id as string) ?? null,
          demoted_reason: str(f.demoted_reason),
          disputed_reason: str(f.disputed_reason),
          model: str(f.model),
          assumption: str(f.assumption),
          feedback: f.feedback && typeof f.feedback === "object" ? (f.feedback as Finding["feedback"]) : null,
          carried: (f.carried as Finding["carried"]) || "",
          previous_line: numOrNull(f.previous_line),
        }),
      ),
    questions: arr(s.questions)
      .filter((q) => q.id != null)
      .map(
        (q): Question => ({
          id: str(q.id),
          text: str(q.text),
          why: str(q.why),
          affects: strs(q.affects),
          options: strs(q.options),
          assumption: str(q.assumption),
          status: (q.status as Question["status"]) || "open",
          answer: str(q.answer),
          answered_by: (q.answered_by as Question["answered_by"]) || "",
          effects: obj(q.effects) as Question["effects"],
        }),
      ),
    unknowns: arr(s.unknowns)
      .filter((u) => u.id != null)
      .map(
        (u): Unknown => ({
          id: str(u.id),
          question: str(u.question),
          status: (u.status as Unknown["status"]) || "open",
          why_unknown: str(u.why_unknown),
          assumed: str(u.assumed),
          impact: str(u.impact),
          sources: strs(u.sources),
          answer: str(u.answer),
        }),
      ),
    coverage,
    verdict: {
      label: (ver.label as ReviewState["verdict"]["label"]) || "Pending",
      rule: str(ver.rule),
      provisional: !!ver.provisional,
      waiting_on: strs(ver.waiting_on),
      previous: (ver.previous as string) ?? null,
      change_reason: str(ver.change_reason),
    },
    scores: { implementation: score(scores.implementation), simplicity: score(scores.simplicity) },
    cost: {
      usd: num(cost.usd),
      tokens_in: num(cost.tokens_in),
      tokens_out: num(cost.tokens_out),
      cache_read: num(cost.cache_read),
      seconds: num(cost.seconds),
      by_phase: arr(cost.by_phase).map((p) => ({
        phase: str(p.phase),
        usd: num(p.usd),
        tokens_in: num(p.tokens_in),
        tokens_out: num(p.tokens_out),
        cache_read: num(p.cache_read),
        seconds: num(p.seconds),
        model: str(p.model),
      })),
    },
    narration: arr(s.narration).map(
      (n, i): Narration => ({
        seq: num(n.seq, i),
        phase: str(n.phase),
        text: str(n.text),
        kind: (n.kind as Narration["kind"]) || "info",
      }),
    ),
    finding_budget: num(s.finding_budget, 7),
    question_cap: num(s.question_cap, 3),
    other_runs: Object.fromEntries(Object.entries(obj(s.other_runs)).map(([k, v]) => [k, normalizeState(v)])),
    compare: s.compare && typeof s.compare === "object" ? (s.compare as ReviewState["compare"]) : null,
    github_posts: arr(s.github_posts) as unknown as GitHubPost[],
    size: s.size && typeof s.size === "object" ? (s.size as ReviewState["size"]) : null,
  };
  return out;
}

/** Truthy when the run used the scripted stand-in model instead of a real one. */
export const isScripted = (s: ReviewState) => !!s.run.manifest?.fake_llm;
