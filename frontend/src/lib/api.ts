import type { AskAnswer, FeedbackLabel, GitHubPlan, GitHubPost, RerunPlan, ReviewEvent, ReviewState, SessionSummary, Stats } from "../types";

export interface BriefParams {
  findings: string[];
  format: "md" | "json";
  agent: "any" | "claude-code" | "codex" | "cursor";
  demoted: boolean;
}

export interface Subscription {
  close(): void;
}

export interface StreamHandlers {
  onState(state: ReviewState, event: ReviewEvent | null): void;
  onDone(): void;
  onStatus(connected: boolean): void;
}

export interface Api {
  mock: boolean;
  listSessions(): Promise<SessionSummary[]>;
  stats(f: { repo?: string; since?: string }): Promise<Stats>;
  getSession(id: string): Promise<ReviewState>;
  subscribe(id: string, after: number, h: StreamHandlers): Subscription;
  savePosition(id: string, step: number): Promise<void>;
  answer(id: string, qid: string, body: { answer?: string; by?: "you" | "your AI"; skip?: boolean }): Promise<void>;
  rebut(id: string, fid: string, reason: string): Promise<void>;
  teach(id: string, rule: string): Promise<void>;
  /** label null clears the feedback */
  feedback(id: string, fid: string, label: FeedbackLabel | null, note: string): Promise<void>;
  brief(id: string, p: BriefParams): Promise<string>;
  ask(id: string, question: string, stepId: string | null): Promise<AskAnswer>;
  /** Continue a paused review in the server, with the same model, backend and effort. */
  resume(id: string): Promise<void>;
  /** The estimate and choices for a blind second opinion. No model call. */
  rerunPlan(id: string, p: RerunChoice): Promise<RerunPlan>;
  startRerun(id: string, p: RerunChoice): Promise<void>;
  /** What a GitHub draft review would contain. Local only: no call to GitHub. */
  githubPreview(id: string, findings: string[] | null, potential: boolean): Promise<GitHubPlan>;
  /** Post the draft review with the user's own gh. Only on their press of Post. */
  githubPost(id: string, findings: string[], potential: boolean): Promise<GitHubPost>;
}

export interface RerunChoice {
  model?: string;
  effort?: string;
  backend?: string;
}

class HttpError extends Error {
  constructor(public status: number, message: string) {
    super(message);
  }
}

async function req<T>(path: string, init?: RequestInit): Promise<T> {
  const r = await fetch(path, {
    ...init,
    headers: { "Content-Type": "application/json", ...(init?.headers || {}) },
  });
  if (!r.ok) {
    let msg = `${r.status} ${r.statusText}`;
    try {
      const j = await r.json();
      if (j && (j.detail || j.error)) msg = String(j.detail || j.error);
    } catch {
      /* not json */
    }
    throw new HttpError(r.status, msg);
  }
  const ct = r.headers.get("content-type") || "";
  if (ct.includes("application/json")) return (await r.json()) as T;
  return (await r.text()) as unknown as T;
}

const post = <T,>(path: string, body: unknown) => req<T>(path, { method: "POST", body: JSON.stringify(body) });

// API paths are relative so the UI also works when served under a prefix.
const base = (() => {
  const p = location.pathname.replace(/index\.html$/, "");
  return p.endsWith("/") ? p : p + "/";
})();
const u = (path: string) => base + path.replace(/^\//, "");
const enc = encodeURIComponent;

function createHttpApi(): Api {
  return {
    mock: false,
    listSessions: async () => {
      const r = await req<SessionSummary[] | { sessions: SessionSummary[] }>(u("api/sessions"));
      return Array.isArray(r) ? r : r.sessions || [];
    },
    getSession: (id) => req<ReviewState>(u(`api/sessions/${enc(id)}`)),
    stats: (f) => {
      const q = new URLSearchParams();
      if (f.repo) q.set("repo", f.repo);
      if (f.since) q.set("since", f.since);
      return req<Stats>(u(`api/stats${q.toString() ? "?" + q : ""}`));
    },
    subscribe(id, after, h) {
      let es: EventSource | null = null;
      let closed = false;
      let last = after;
      let retry: number | undefined;
      const open = () => {
        if (closed) return;
        es = new EventSource(u(`api/sessions/${enc(id)}/events?after=${last}`));
        es.onopen = () => h.onStatus(true);
        es.onmessage = (m) => {
          try {
            const d = JSON.parse(m.data) as { event?: ReviewEvent; state?: ReviewState };
            if (d.event && typeof d.event.seq === "number") last = Math.max(last, d.event.seq);
            if (d.state) h.onState(d.state, d.event || null);
          } catch {
            /* ignore malformed message */
          }
        };
        // Keep listening after "done": answers and rebuttals still emit events.
        es.addEventListener("done", () => h.onDone());
        es.onerror = () => {
          h.onStatus(false);
          es?.close();
          if (!closed) retry = window.setTimeout(open, 2500);
        };
      };
      open();
      return {
        close() {
          closed = true;
          if (retry) clearTimeout(retry);
          es?.close();
        },
      };
    },
    savePosition: async (id, step) => {
      await post(u(`api/sessions/${enc(id)}/position`), { step });
    },
    answer: async (id, qid, body) => {
      await post(u(`api/sessions/${enc(id)}/questions/${enc(qid)}`), body);
    },
    rebut: async (id, fid, reason) => {
      await post(u(`api/sessions/${enc(id)}/findings/${enc(fid)}/rebut`), { reason });
    },
    teach: async (id, rule) => {
      await post(u(`api/sessions/${enc(id)}/teach`), { rule });
    },
    feedback: async (id, fid, label, note) => {
      await post(u(`api/sessions/${enc(id)}/findings/${enc(fid)}/feedback`), { label, note });
    },
    brief: (id, p) => {
      const q = new URLSearchParams({
        findings: p.findings.join(","),
        format: p.format,
        agent: p.agent,
        demoted: p.demoted ? "1" : "0",
      });
      return req<string | object>(u(`api/sessions/${enc(id)}/brief?${q}`)).then((r) =>
        typeof r === "string" ? r : JSON.stringify(r, null, 2),
      );
    },
    ask: (id, question, stepId) => post<AskAnswer>(u(`api/sessions/${enc(id)}/ask`), { question, step_id: stepId }),
    resume: (id) => post<unknown>(u(`api/sessions/${enc(id)}/resume`), {}).then(() => undefined),
    rerunPlan: (id, p) => {
      const q = new URLSearchParams();
      if (p.model) q.set("model", p.model);
      if (p.effort) q.set("effort", p.effort);
      if (p.backend) q.set("backend", p.backend);
      return req<RerunPlan>(u(`api/sessions/${enc(id)}/rerun${q.toString() ? "?" + q : ""}`));
    },
    startRerun: async (id, p) => {
      await post(u(`api/sessions/${enc(id)}/rerun`), p);
    },
    githubPreview: (id, findings, potential) => {
      const q = new URLSearchParams({ potential: potential ? "1" : "0" });
      if (findings) q.set("findings", findings.join(","));
      return req<GitHubPlan>(u(`api/sessions/${enc(id)}/github?${q}`));
    },
    githubPost: (id, findings, potential) =>
      post<GitHubPost>(u(`api/sessions/${enc(id)}/github`), { findings, include_potential: potential }),
  };
}

export const isMock =
  new URLSearchParams(location.search).get("mock") === "1" || import.meta.env.VITE_MOCK === "1";

/** The sample-data API is loaded only when asked for, so it stays out of the main bundle. */
function lazyMockApi(): Api {
  const ready = import("../mock/mockApi").then((m) => m.createMockApi());
  return {
    mock: true,
    listSessions: () => ready.then((a) => a.listSessions()),
    getSession: (id) => ready.then((a) => a.getSession(id)),
    stats: (f) => ready.then((a) => a.stats(f)),
    subscribe(id, after, h) {
      let sub: Subscription | null = null;
      let closed = false;
      ready.then((a) => {
        if (!closed) sub = a.subscribe(id, after, h);
      });
      return {
        close() {
          closed = true;
          sub?.close();
        },
      };
    },
    savePosition: (id, step) => ready.then((a) => a.savePosition(id, step)),
    answer: (id, qid, body) => ready.then((a) => a.answer(id, qid, body)),
    rebut: (id, fid, reason) => ready.then((a) => a.rebut(id, fid, reason)),
    teach: (id, rule) => ready.then((a) => a.teach(id, rule)),
    feedback: (id, fid, label, note) => ready.then((a) => a.feedback(id, fid, label, note)),
    brief: (id, p) => ready.then((a) => a.brief(id, p)),
    ask: (id, q, s) => ready.then((a) => a.ask(id, q, s)),
    resume: (id) => ready.then((a) => a.resume(id)),
    rerunPlan: (id, p) => ready.then((a) => a.rerunPlan(id, p)),
    startRerun: (id, p) => ready.then((a) => a.startRerun(id, p)),
    githubPreview: (id, f, pot) => ready.then((a) => a.githubPreview(id, f, pot)),
    githubPost: (id, f, pot) => ready.then((a) => a.githubPost(id, f, pot)),
  };
}

export const api: Api = isMock ? lazyMockApi() : createHttpApi();
