import type { Api, BriefParams, StreamHandlers } from "../lib/api";
import { applyEvent } from "../lib/events";
import type { ReviewEvent, ReviewState, SessionSummary, Stats } from "../types";
import { finalState } from "./review412";
import { mockEvents, mockInitial } from "./stream";

interface MockSession {
  state: ReviewState;
  seq: number;
  position: number;
  done: boolean;
  listeners: Set<StreamHandlers>;
}

const params = new URLSearchParams(location.search);
const speed = Number(params.get("speed") || "1") || 1;
const instant = params.get("instant") === "1";

function billingState(): ReviewState {
  const s: ReviewState = JSON.parse(JSON.stringify(finalState));
  s.id = "acme-billing-77";
  s.pr = { ...s.pr, repo: "acme/billing", number: 77, title: "Round refunds to the cent before saving", goals: [{ id: "g1", text: "Refund totals match the ledger", status: "achieved", reason: "" }] };
  s.findings = [];
  s.questions = [];
  s.verdict = { label: "Merge", rule: "No confirmed issue, coverage above 90%.", provisional: false, waiting_on: [], previous: null, change_reason: "" };
  s.scores.implementation.value = 92;
  s.scores.simplicity.value = 88;
  s.steps = s.steps.slice(0, 3);
  return s;
}

function createSession(): MockSession {
  return { state: mockInitial(), seq: 0, position: 0, done: false, listeners: new Set() };
}

export function createMockApi(): Api {
  const sessions = new Map<string, MockSession>();
  const main = createSession();
  sessions.set(main.state.id, main);
  const bill: MockSession = { state: billingState(), seq: 40, position: 3, done: true, listeners: new Set() };
  sessions.set(bill.state.id, bill);

  const emit = (s: MockSession, e: Omit<ReviewEvent, "seq">) => {
    s.seq += 1;
    const full: ReviewEvent = { ...e, seq: s.seq };
    s.state = applyEvent(s.state, full);
    s.listeners.forEach((l) => l.onState(s.state, full));
  };

  // Play the sample review in the background, like a real run.
  const events = mockEvents();
  if (instant) {
    for (const e of events) {
      main.seq += 1;
      main.state = applyEvent(main.state, e);
    }
    main.done = true;
  } else {
    let i = 0;
    const tick = () => {
      if (i >= events.length) {
        main.done = true;
        main.listeners.forEach((l) => l.onDone());
        return;
      }
      const e = events[i++];
      emit(main, e);
      const next = events[i];
      window.setTimeout(tick, Math.max(30, (next?.delay_ms ?? 300) / speed));
    };
    window.setTimeout(tick, 600 / speed);
  }

  const get = (id: string) => {
    const s = sessions.get(id);
    if (!s) throw new Error("No such session");
    return s;
  };
  const wait = (ms = 250) => new Promise((r) => setTimeout(r, ms));

  return {
    mock: true,
    async listSessions(): Promise<SessionSummary[]> {
      await wait(120);
      return [...sessions.values()].map((s) => ({
        id: s.state.id,
        repo: s.state.pr.repo,
        number: s.state.pr.number,
        title: s.state.pr.title,
        verdict: s.state.verdict.label,
        status: s.state.run.status,
        steps_total: s.state.steps.length,
        position: s.position,
        runs: s.state.id === main.state.id ? 2 : 1,
        updated_at: new Date(Date.now() - (s === main ? 60_000 : 86_400_000 * 2)).toISOString(),
      }));
    },
    async stats(f) {
      await wait(120);
      return sampleStats(f.repo || "", f.since || "");
    },
    async getSession(id) {
      await wait(120);
      const s = get(id);
      return { ...s.state, _meta: { seq: s.seq, position: s.position } };
    },
    subscribe(id, _after, h) {
      const s = get(id);
      s.listeners.add(h);
      setTimeout(() => {
        h.onStatus(!s.done);
        h.onState(s.state, null);
        if (s.done) h.onDone();
      }, 0);
      return { close: () => s.listeners.delete(h) };
    },
    async savePosition(id, step) {
      get(id).position = step;
    },
    async answer(id, qid, body) {
      await wait();
      const s = get(id);
      const q = s.state.questions.find((x) => x.id === qid);
      if (!q) return;
      const skipped = !!body.skip;
      emit(s, {
        op: "upsert",
        path: "questions",
        value: { id: qid, status: skipped ? "skipped" : "answered", answer: body.answer || "", answered_by: skipped ? "" : body.by || "you" },
        label: "Question answered",
        delay_ms: 0,
      });
      const uid = qid === "q1" ? "u1" : "u2";
      if (!skipped) {
        emit(s, { op: "upsert", path: "unknowns", value: { id: uid, status: "answered", answer: body.answer }, label: "", delay_ms: 0 });
      }
      emit(s, { op: "append", path: "narration", value: { seq: 900 + s.seq, phase: "verdict", text: `Re-checking finding 2 with your answer: "${body.answer || "skipped"}".`, kind: "info" }, label: "", delay_ms: 0 });
      await wait(900);
      const waiting = s.state.verdict.waiting_on.filter((w) => w !== qid);
      const noRetry = /no|fail once/i.test(body.answer || "");
      if (qid === "q1" && noRetry) {
        emit(s, { op: "upsert", path: "findings", value: { id: "f2", severity: "medium", assumption: "" }, label: "", delay_ms: 0 });
        emit(s, {
          op: "set",
          path: "verdict",
          value: { label: "Merge after fixes", rule: "No confirmed high issue remains after your answer.", provisional: waiting.length > 0, waiting_on: waiting, previous: s.state.verdict.label, change_reason: "You said failed extractions are not retried, so finding 2 dropped to medium." },
          label: "Verdict changed",
          delay_ms: 0,
        });
      } else {
        emit(s, { op: "merge", path: "verdict", value: { provisional: waiting.length > 0, waiting_on: waiting }, label: "Verdict updated", delay_ms: 0 });
      }
    },
    async rebut(id, fid, reason) {
      await wait();
      emit(get(id), { op: "upsert", path: "findings", value: { id: fid, status: "disputed", disputed_reason: reason }, label: "Rebutted", delay_ms: 0 });
    },
    async teach(id) {
      await wait();
      get(id);
    },
    async feedback(id, fid, label, note) {
      await wait(120);
      const value = label ? { label, note, at: new Date().toISOString() } : null;
      emit(get(id), { op: "upsert", path: "findings", value: { id: fid, feedback: value }, label: label ? `You marked ${fid} as ${label}` : `You cleared your feedback on ${fid}`, delay_ms: 0 });
    },
    async brief(id, p) {
      await wait(150);
      return buildBrief(get(id).state, p);
    },
    async resume(id) {
      await wait();
      get(id);
      throw new Error("Sample sessions can't be resumed; run `prtrail resume` on a real review.");
    },
    async ask(id, question, stepId) {
      await wait(700);
      const s = get(id).state;
      const step = s.steps.find((x) => x.id === stepId);
      const ev = step?.boxes.find((b) => b.kind === "evidence")?.body || "No stored evidence for this step.";
      return {
        answer: `From the stored evidence for ${step ? step.title : "this review"}: ${ev}\n\nYour question was: "${question}". A live model answer needs a real run; sample sessions answer from evidence only.`,
        model: "stored evidence",
        usd: 0,
      };
    },
    async rerunPlan(id, p) {
      await wait(150);
      const s = get(id).state;
      const model = p.model || "claude-opus-5-6";
      const effort = p.effort || s.run.effort;
      const backend = p.backend || "api";
      return {
        estimate: {
          model, effort, backend, deep_model: model, mode: s.run.mode, usd: [1.4, 3.9], seconds: [240, 720],
          review_usd: [1.2, 3.4], cross_checks: { max: 8, usd: 0.5 }, run_a_usd: s.cost.usd,
          doubles: `A second opinion is a second full review, so it roughly doubles this review's ${backend === "claude-code" || backend === "codex" ? "plan usage" : "cost"}.`,
          notes: [], text: "", budget_usd: 5,
        },
        can_run: false,
        problem: "This is sample data, so it can't get a second opinion. Review a real PR with `prtrail review`, then ask for one there.",
        defaults: { model: "claude-opus-5-6", effort: s.run.effort, backend: "api", budget_usd: 5 },
        run_a: { model: s.run.model, effort: s.run.effort, backend: "api" },
        models: ["claude-sonnet-5-6", "claude-opus-5-6", "claude-haiku-5-5", "claude-fable-5-2"],
        efforts: ["low", "medium", "high", "xhigh", "max"],
        backends: ["api", "claude-code"],
      };
    },
    async startRerun() {
      await wait(150);
      throw new Error("Sample data can't get a second opinion.");
    },
    async githubPreview(id) {
      await wait(150);
      const s = get(id).state;
      return {
        repo: s.pr.repo, number: s.pr.number, head_sha: s.pr.head_sha, body: "", comments: [], skipped: [], previous: [],
        diff_checked: false, can_post: false,
        problem: "This is a replayed sample review, so there is no real PR to post to; fix: review a real PR with `prtrail review <PR link>`, then post from that review.",
      };
    },
    async githubPost() {
      await wait(150);
      throw new Error("Sample data can't be posted to GitHub.");
    },
  };
}

export function buildBrief(s: ReviewState, p: BriefParams): string {
  const picked = s.findings.filter((f) => p.findings.includes(f.id) && (p.demoted || f.status !== "demoted"));
  if (p.format === "json") {
    return JSON.stringify(
      {
        repo: s.pr.repo,
        pr: s.pr.number,
        base: s.pr.base_sha,
        head: s.pr.head_sha,
        agent: p.agent,
        instructions: ["Verify each finding first.", "Find out why the code was written this way.", "Report back, then wait for a yes before editing."],
        findings: picked.map((f) => ({ id: f.id, title: f.title, severity: f.severity, file: f.file, line: f.line, quote: f.quote, why: f.chain, disproved_by: f.disprove_by })),
      },
      null,
      2,
    );
  }
  const lines: string[] = [];
  lines.push(`## Review findings to verify: ${s.pr.repo} PR #${s.pr.number}`);
  lines.push(`Base ${s.pr.base_sha}, head ${s.pr.head_sha}. Goal stated in the PR: "${s.pr.goals[0]?.text ?? s.pr.title}".`);
  const e = s.entrypoints[0];
  if (e) lines.push(`Entrypoint: ${e.label} (${e.shape_source}).`);
  lines.push("", "### How to work");
  lines.push("1. Verify each finding against the code at the head commit. It may be wrong. Say so if it is, with the evidence.");
  lines.push("2. Before proposing any fix, find out why the code was written this way: git blame and git log for these lines, the linked PR or issue, nearby comments, and the tests.");
  lines.push("3. Report back to me: agree or disagree, the likely original intent, and one or two fixes with their trade-offs.");
  lines.push("4. Do not change any code until I reply yes.");
  if (p.agent === "claude-code") lines.push("5. Use plan mode for the proposal.");
  picked.forEach((f, i) => {
    lines.push("", `### Finding ${i + 1} of ${picked.length}: ${f.title}`);
    lines.push(`Severity: ${f.severity}. Confidence: ${f.band} band.`);
    lines.push(`Where: ${f.file}, anchored at line ${f.line}.`);
    lines.push(...f.quote.split("\n").map((l) => "    " + l));
    lines.push(`Why: ${f.chain}`);
    if (f.evidence.length) lines.push(`Evidence: ${f.evidence.join("; ")}.`);
    lines.push(`Would be disproved by: ${f.disprove_by}`);
    if (f.disputed_reason) lines.push(`My input: I disputed this: ${f.disputed_reason}`);
  });
  lines.push("", `Generated by prtrail 0.1, review ${s.pr.number} run ${s.run.id}, rubric v1.`);
  return lines.join("\n");
}

/** Made-up numbers for the sample-data UI, shaped like GET /api/stats. */
function sampleStats(repo: string, since: string): Stats {
  return {
    filters: { repo, since, include_replays: false, replays_left_out: 2 },
    reviews: 14,
    finished: 13,
    by_backend: [
      { backend: "api", model: "claude-sonnet-5-6", reviews: 9, finished: 9, median_seconds: 312, median_usd: 1.42, total_usd: 14.1 },
      { backend: "claude-code", model: "sonnet", reviews: 5, finished: 4, median_seconds: 498, median_usd: 2.05, total_usd: 8.7 },
    ],
    time_seconds: { median: 356, p90: 812, reviews: 13 },
    cost_usd: { median: 1.58, p90: 3.9, total: 22.8 },
    estimate: { reviews: 11, within: 8, over: 1, under: 2, median_actual_over_high: 0.62, median_estimate_high_usd: 2.4, median_actual_usd: 1.5 },
    findings: { shown_per_review: 3.4, shown_total: 44, duplicates_merged_total: 9, duplicates_merged_per_review: 0.69 },
    feedback: {
      counts: { useful: 19, "not-useful": 4, "trade-off": 5, nit: 3 },
      rated: 31,
      false_positive_rate: 0.226,
      trade_off_share: 0.161,
      action_rate: 0.58,
      acted: 22,
      addressed: 8,
      shown_in_measured_reviews: 38,
      measured_reviews: 11,
    },
    verdicts: { cant_judge: 1, cant_judge_rate: 0.077, mean_coverage: 0.96 },
    questions: { asked: 17, answered: 12, skipped: 2, changed_a_finding: 5 },
    targets: {
      false_positive_rate: { now: 0.2, goal: 0.1, status: "not met", goal_status: "not met" },
      action_rate: { min: 0.5, status: "met" },
    },
  };
}
