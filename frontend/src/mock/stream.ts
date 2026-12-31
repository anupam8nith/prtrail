// Turns the finished sample review into a live-looking event stream, so the
// UI can be built and tested before the backend and fixture exist.
import type { ReviewEvent, ReviewState, Step, Finding, Narration } from "../types";
import { finalState } from "./review412";

type Ev = Omit<ReviewEvent, "seq">;

const LATE = "f6";

const clone = <T,>(v: T): T => JSON.parse(JSON.stringify(v));

export function mockInitial(): ReviewState {
  const f = finalState;
  return {
    ...clone(f),
    pr: { ...clone(f.pr), goals: f.pr.goals.map((g) => ({ ...g, status: "pending", reason: "" })) },
    run: { ...clone(f.run), status: "queued", phase: "queued", finished_at: null, mode: "replay" },
    story: { headline: "", before: "", after: "", example: "", watch: "" },
    files: [],
    entrypoints: [],
    flow: { nodes: [], edges: [] },
    steps: [],
    findings: [],
    questions: [],
    unknowns: [],
    coverage: { ...clone(f.coverage), logic_lines_done: 0, rows: [], gaps: [], context_units: 0, context_lines: 0 },
    verdict: { label: "Pending", rule: "", provisional: false, waiting_on: [], previous: null, change_reason: "" },
    scores: {
      implementation: { value: null, cap: null, cap_reason: "", confidence: null, range_note: "", summary: "", checks: [], deductions: [], metrics: {} },
      simplicity: { value: null, cap: null, cap_reason: "", confidence: null, range_note: "", summary: "", checks: [], deductions: [], metrics: {} },
    },
    cost: { usd: 0, tokens_in: 0, tokens_out: 0, cache_read: 0, seconds: 0, by_phase: [] },
    narration: [],
  };
}

export function mockEvents(): Ev[] {
  const f = finalState;
  const out: Ev[] = [];
  let nseq = 0;
  const ev = (op: Ev["op"], path: string, value: unknown, label = "", delay_ms = 500) =>
    out.push({ op, path, value: clone(value), label, delay_ms });
  const say = (phase: string, text: string, kind: Narration["kind"] = "info", delay = 700) =>
    ev("append", "narration", { seq: ++nseq, phase, text, kind }, text, delay);
  const phase = (p: string, label: string, message = "") =>
    ev("merge", "run", { status: "running", phase: p, message }, label, 400);
  let usd = 0;
  let tin = 0;
  let tout = 0;
  let cache = 0;
  let secs = 0;
  const spend = (d: number, ti: number, to: number) => {
    usd = Math.round((usd + d) * 100) / 100;
    tin += ti;
    tout += to;
    cache += Math.round(ti * 0.84);
    secs += Math.round(ti / 9000) + 3;
    ev("merge", "cost", { usd, tokens_in: tin, tokens_out: tout, cache_read: cache, seconds: secs }, "", 150);
  };

  ev("merge", "run", { status: "running", phase: "fetch", started_at: f.run.started_at }, "Started run A", 300);
  say("fetch", "Fetched the diff from local git: 11 files, 623 lines changed.");
  phase("triage", "Sorting files");
  for (const file of f.files) {
    ev("upsert", "files", { ...file, review_status: file.kind === "generated" ? "skipped" : "queued", findings: 0, note: file.kind === "generated" ? "generated, skipped" : "" }, `Triage: ${file.path}`, 120);
  }
  say("triage", "Sorted 11 files: 6 logic, 2 tests, 1 config, 1 lockfile, 1 generated (skipped).");
  ev("upsert", "files", { path: "config/queue.yaml", review_status: "done", note: "6 keys diffed, 2 walked" }, "", 200);
  ev("upsert", "files", { path: "poetry.lock", review_status: "done", note: "1 new package" }, "", 200);

  phase("entrypoints", "Finding entrypoints");
  ev("set", "entrypoints", f.entrypoints, "Entrypoints found", 600);
  say("entrypoints", "Entrypoint found: POST /documents, body DocumentIn. Second entrypoint: GET /jobs/{job_id}.");
  spend(0.05, 42000, 1800);
  ev("set", "story", f.story, "Story written", 500);
  ev("set", "verdict", { ...f.verdict, label: "Pending", rule: "", provisional: false, waiting_on: [], previous: null, change_reason: "" }, "", 100);

  phase("walk", "Walking in call order");
  const nodesById = new Map(f.flow.nodes.map((n) => [n.id, n]));
  const shownNodes = new Set<string>();
  const edgesFor = () => f.flow.edges.filter((e) => shownNodes.has(e.source) && shownNodes.has(e.target));
  const showNode = (id: string, status: "visiting" | "done" | "pending") => {
    const n = nodesById.get(id)!;
    shownNodes.add(id);
    ev("upsert", "flow.nodes", { ...n, finding_ids: [], status }, "", 150);
  };

  const contextAfter: Record<string, string[]> = { s2: ["n3", "n10"], s3: ["n5"] };
  f.steps.forEach((s: Step) => {
    const node = s.node_id!;
    showNode(node, "visiting");
    ev("set", "flow.edges", edgesFor(), "", 80);
    const inDiff = f.files.some((x) => x.path === s.file);
    if (inDiff) ev("upsert", "files", { path: s.file, review_status: "analysing" }, "", 100);
    say("walk", s.narration, "info", 900);
    const draft: Step = {
      ...s,
      status: "draft",
      boxes: s.boxes.filter((b) => (b.kind === "intent" || b.kind === "finding" || b.kind === "unknown") && b.finding_id !== LATE),
    };
    ev("upsert", "steps", draft, `Step ${s.index} ready: ${s.title}`, 700);
    const findings = f.findings.filter((x) => x.step_id === s.id && x.status !== "demoted" && x.id !== LATE);
    for (const fd of findings) {
      ev("upsert", "findings", { ...fd, status: "draft" } as Finding, `Draft finding: ${fd.title}`, 400);
      say("walk", `${fd.title}. Checking it before it is shown.`, "finding", 400);
    }
    spend(0.16, 170000, 5400);
    for (const extra of contextAfter[s.id] || []) {
      showNode(extra, "done");
      ev("set", "flow.edges", edgesFor(), "", 80);
    }
    ev("upsert", "flow.nodes", { id: node, status: "done", finding_ids: findings.map((x) => x.id) }, "", 150);
    const file = f.files.find((x) => x.path === s.file);
    if (file) ev("upsert", "files", { path: s.file, review_status: "done", findings: file.findings, note: file.note }, "", 150);
    if (s.index === 3) {
      ev("set", "verdict", { label: "Merge after fixes", rule: "Only potential issues so far.", provisional: true, waiting_on: [], previous: null, change_reason: "" }, "Early verdict", 200);
      ev("set", "run.message", "Rate limited by provider, retrying in 40 s. Progress is saved.", "Rate limited", 2600);
      ev("set", "run.message", "", "Resumed", 200);
    }
  });
  for (const file of f.files) {
    if (file.review_status === "done") ev("upsert", "files", { path: file.path, review_status: "done", findings: file.findings, note: file.note }, "", 60);
  }

  phase("disprove", "Trying to disprove each finding");
  say("disprove", "A fresh pass sees only each finding and the cited code, not the reasoning that produced it.", "info", 700);
  for (const fd of f.findings.filter((x) => x.id !== LATE)) {
    ev("upsert", "findings", fd, fd.status === "demoted" ? `Demoted: ${fd.title}` : `${fd.status}: ${fd.title}`, 600);
    if (fd.status === "demoted") say("disprove", `Demoted "${fd.title}": ${fd.demoted_reason}`, "warning", 300);
  }
  spend(0.29, 380000, 9600);
  for (const s of f.steps) ev("upsert", "steps", { ...s, boxes: s.boxes.filter((b) => b.finding_id !== LATE) }, "", 160);

  phase("whole_picture", "Whole picture pass");
  say("whole_picture", "Whole picture: the async goal is met, but findings 1 and 3 combine into a silent data-loss path.", "info", 900);
  spend(0.36, 280000, 11800);
  // A finding that lands late, on a step the reader has probably passed.
  const late = f.findings.find((x) => x.id === LATE)!;
  say("whole_picture", "Whole picture found one more issue on step 2: the job's priority is never checked.", "finding", 1200);
  ev("upsert", "findings", late, `New finding on step 2: ${late.title}`, 300);
  ev("upsert", "steps", f.steps.find((x) => x.id === "s2")!, "", 200);
  ev("upsert", "flow.nodes", { id: "n2", finding_ids: [LATE] }, "", 200);
  ev("set", "questions", f.questions, "2 questions for you", 500);
  say("whole_picture", "Asked 2 questions. The walk did not stop for them; only the verdict waits.", "warning", 400);
  ev("set", "unknowns", f.unknowns, "", 300);
  ev("set", "pr.goals", f.pr.goals, "Goals judged", 400);

  phase("verdict", "Verdict");
  ev("set", "coverage", f.coverage, "Coverage counted", 400);
  ev("set", "scores", f.scores, "Scores", 400);
  ev("set", "verdict", f.verdict, "Verdict: Needs rework", 600);
  say("verdict", "Verdict rule fired: a confirmed high issue gives Needs rework. Provisional until question 1 is answered.", "info", 300);
  ev("set", "cost", f.cost, "", 200);
  ev("merge", "run", { status: "done", phase: "done", finished_at: f.run.finished_at, message: "" }, "Review finished", 300);
  return out;
}
