export const usd = (n: number | undefined | null) =>
  n == null ? "$0.00" : n < 0.01 && n > 0 ? "<$0.01" : `$${n.toFixed(2)}`;

export function tokens(n: number | undefined | null): string {
  if (!n) return "0";
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(n >= 10_000_000 ? 0 : 1)}M`;
  if (n >= 1_000) return `${(n / 1_000).toFixed(n >= 100_000 ? 0 : 1)}K`;
  return String(n);
}

export function duration(sec: number | undefined | null): string {
  const s = Math.round(sec || 0);
  if (s < 60) return `${s} s`;
  const m = Math.floor(s / 60);
  const r = s % 60;
  if (m < 60) return r ? `${m} min ${r} s` : `${m} min`;
  return `${Math.floor(m / 60)} h ${m % 60} min`;
}

export function pct(done: number, total: number): number {
  if (!total) return 100;
  return Math.round((done / total) * 100);
}

export const num = (n: number) => n.toLocaleString("en-US");

export function relTime(iso: string | null | undefined): string {
  if (!iso) return "";
  const t = new Date(iso).getTime();
  if (Number.isNaN(t)) return "";
  const d = (Date.now() - t) / 1000;
  if (d < 45) return "just now";
  if (d < 3600) return `${Math.round(d / 60)} min ago`;
  if (d < 86400) return `${Math.round(d / 3600)} h ago`;
  const days = Math.round(d / 86400);
  if (days < 14) return `${days} day${days === 1 ? "" : "s"} ago`;
  return new Date(iso).toLocaleDateString(undefined, { month: "short", day: "numeric" });
}

/** "->" in engine text reads better as an arrow. */
export const arrows = (s: string) => s.replace(/\s->\s/g, " → ");

export const phaseName: Record<string, string> = {
  queued: "Queued",
  fetch: "Fetch",
  triage: "Triage",
  entrypoints: "Entrypoints",
  walk: "Walk",
  tests_config: "Tests, config",
  tests: "Tests",
  config: "Config",
  leftover: "Leftover code",
  disprove: "Disprove",
  anchor: "Anchor",
  whole_picture: "Whole picture",
  verdict: "Verdict",
  done: "Done",
  failed: "Failed",
  paused: "Paused",
  ask: "Your questions",
  checks: "Score checks",
  context: "Context",
  dedupe: "Duplicates",
  fix_check: "Fix checks",
  rebut: "Rebuttals",
  recheck: "Re-checks",
  story: "Story",
  cross_check: "Cross-checks",
};

export const shortModel = (m: string) =>
  /^gpt-[\d.]+/.test(m)
    ? m.replace(/^gpt-([\d.]+)(?:-(\w+))?$/, (_x, v: string, n?: string) => `GPT-${v}${n ? " " + n[0].toUpperCase() + n.slice(1) : ""}`)
    : m
    .replace(/^claude-/, "")
    .replace(/-(\d+)-(\d+)$/, " $1.$2")
    .replace(/^./, (c) => c.toUpperCase());

/** Engine reasons often start with "Disproved:"; the UI already says that. */
export const reasonText = (s: string) => s.replace(/^\s*(disproved|demoted)\s*:\s*/i, "");

/** What the run is doing right now, in words, for status lines. */
export const phaseActivity: Record<string, string> = {
  queued: "Queued",
  fetch: "Fetching the diff",
  triage: "Sorting the files",
  entrypoints: "Finding entrypoints",
  walk: "Walking",
  leftover: "Walking leftover code",
  disprove: "Trying to disprove findings",
  anchor: "Anchoring findings to lines",
  whole_picture: "Whole picture pass",
  verdict: "Deciding the verdict",
  done: "Done",
  failed: "Failed",
  paused: "Paused",
};

/**
 * The shortest trailing part of each path that no other path in the set ends
 * with, so "routes/__init__.py" and "events/__init__.py" stay apart while
 * "jobs.py" stays short.
 */
export function shortPaths(paths: Iterable<string>): Map<string, string> {
  const uniq = Array.from(new Set(Array.from(paths).filter(Boolean)));
  const parts = new Map(uniq.map((p) => [p, p.split("/").filter(Boolean)]));
  const out = new Map<string, string>();
  for (const p of uniq) {
    const segs = parts.get(p)!;
    let k = 1;
    for (; k < segs.length; k++) {
      const tail = segs.slice(-k).join("/");
      const clash = uniq.some((o) => o !== p && (o === tail || o.endsWith("/" + tail)));
      if (!clash) break;
    }
    out.set(p, segs.slice(-k).join("/") || p);
  }
  return out;
}

export type PathLabel = (path: string) => string;

export function makePathLabel(paths: Iterable<string>): PathLabel {
  const m = shortPaths(paths);
  return (p: string) => m.get(p) || p.split("/").pop() || p;
}

/** Every file path the review mentions, for consistent short labels across views. */
export function statePaths(s: {
  files: { path: string }[];
  steps: { file: string }[];
  flow: { nodes: { file: string }[] };
  findings: { file: string }[];
  entrypoints: { file: string }[];
}): string[] {
  return [
    ...s.files.map((f) => f.path),
    ...s.steps.map((x) => x.file),
    ...s.flow.nodes.map((n) => n.file),
    ...s.findings.map((f) => f.file),
    ...s.entrypoints.map((e) => e.file),
  ];
}

/**
 * The engine words errors for the terminal as "what happened; fix: what to do". On screen that reads
 * better as two sentences: "What happened. What to do."
 */
export function plainFix(text: string): string {
  const m = /^(.*?);\s*fix:\s*(.*)$/s.exec(text || "");
  if (!m) return text || "";
  const what = m[1].trim().replace(/[.;,]$/, "");
  const fix = m[2].trim();
  return `${what}. ${fix.charAt(0).toUpperCase()}${fix.slice(1)}`;
}
