import { useEffect, useMemo, useRef, useState } from "react";
import { arrows, makePathLabel, phaseActivity, phaseName, shortModel, statePaths, usd } from "../lib/format";
import type { Phase } from "../types";
import type { ChangedFile, ReviewState } from "../types";
import { Icon } from "../components/Icon";
import { Flow, FlowLegend } from "../components/Flow";

const WIDE_KEY = "prtrail.liveFlowWide";

/** The progress bar's segments. Each covers one or more engine phases, in pipeline order. */
const SEGMENTS: { label: string; covers: Phase[] }[] = [
  { label: "Fetch", covers: ["fetch"] },
  { label: "Triage", covers: ["triage"] },
  { label: "Entrypoints", covers: ["entrypoints"] },
  { label: "Walk", covers: ["walk", "leftover"] },
  { label: "Disprove", covers: ["disprove", "anchor"] },
  { label: "Whole picture", covers: ["whole_picture"] },
  { label: "Verdict", covers: ["verdict"] },
];

/** Smaller step shown under its segment while it runs. */
const SUB_PHASE: Partial<Record<Phase, string>> = {
  leftover: "leftover code",
  anchor: "anchoring lines",
};

const segmentOf = (p: string) => SEGMENTS.findIndex((s) => (s.covers as string[]).includes(p));

/**
 * Where the progress bar stands. A paused or failed run no longer says which phase it was in,
 * so take the furthest phase the run reported in its narration or cost.
 */
export function progress(state: ReviewState): { idx: number; sub: string; kind: "" | "paused" | "failed" | "done" } {
  const r = state.run;
  if (r.status === "done" || r.phase === "done") return { idx: SEGMENTS.length, sub: "", kind: "done" };
  const stopped = r.status === "paused" || r.status === "failed" || r.phase === "paused" || r.phase === "failed";
  if (!stopped) {
    if (r.phase === "queued") return { idx: -1, sub: "", kind: "" };
    return { idx: Math.max(0, segmentOf(r.phase)), sub: SUB_PHASE[r.phase] || "", kind: "" };
  }
  const seen = [...state.narration.map((n) => n.phase), ...state.cost.by_phase.map((p) => p.phase)].map(segmentOf);
  const idx = Math.max(0, ...seen);
  const failed = r.status === "failed" || r.phase === "failed";
  return { idx, sub: failed ? "stopped here" : "paused here", kind: failed ? "failed" : "paused" };
}

function fileChip(f: ChangedFile) {
  if (f.review_status === "skipped") return <span className="chip">skipped</span>;
  if (f.review_status === "analysing") return <span className="chip info dot">analysing</span>;
  if (f.review_status === "queued") return <span className="chip outline">queued</span>;
  if (f.findings > 0) return <span className="chip bad">{f.findings} finding{f.findings > 1 ? "s" : ""}</span>;
  if (f.kind === "test") return <span className="chip ok">test pass</span>;
  if (f.kind === "config") return <span className="chip ok">config pass</span>;
  return <span className="chip ok">done</span>;
}

export function LiveTab({ state, goStep }: { state: ReviewState; goStep: (id: string) => void }) {
  const r = state.run;
  const prog = progress(state);
  const pathLabel = useMemo(() => makePathLabel(statePaths(state)), [state.files, state.steps, state.flow.nodes, state.findings, state.entrypoints]);
  const feedRef = useRef<HTMLDivElement>(null);
  const [follow, setFollow] = useState(true);
  useEffect(() => {
    const el = feedRef.current;
    if (el && follow) el.scrollTop = el.scrollHeight;
  }, [state.narration.length, follow]);
  const running = r.status === "running" || r.status === "queued";
  const models = Array.from(new Set(state.cost.by_phase.map((p) => p.model).filter(Boolean)));
  const visiting = state.flow.nodes.find((n) => n.status === "visiting");
  // Wide flow: the chart takes the full row, files and narration sit under it. Remembered in this browser.
  const [wide, setWide] = useState(() => {
    try {
      return localStorage.getItem(WIDE_KEY) === "1";
    } catch {
      return false;
    }
  });
  const toggleWide = () => {
    setWide((w) => {
      try {
        localStorage.setItem(WIDE_KEY, w ? "0" : "1");
      } catch {
        /* private mode: not remembered */
      }
      return !w;
    });
  };
  return (
    <main className="page" style={{ maxWidth: 1680 }}>
      <div className="page-h">
        <div>
          <h2 className="row">
            Live review
            {running ? (
              <span className="chip ok dot" style={{ fontSize: 12 }}>{(phaseActivity[r.phase] || "working").toLowerCase()}</span>
            ) : r.status === "failed" ? (
              <span className="chip bad">failed</span>
            ) : r.status === "paused" ? (
              <span className="chip warn">paused, progress saved</span>
            ) : (
              <span className="chip">finished</span>
            )}
          </h2>
          <p>
            Run {r.id} · {models.length ? models.map(shortModel).join(", ") : shortModel(r.model || "")} {r.effort} effort · {usd(state.cost.usd)}{r.status === "done" || r.status === "failed" ? "" : " so far"}
          </p>
        </div>
      </div>

      <div className="phases" aria-label="Phase progress">
        {SEGMENTS.map((seg, i) => {
          const cur = i === prog.idx;
          return (
            <div key={seg.label} className={`phase ${i < prog.idx ? "done" : cur ? `cur ${prog.kind}` : ""}`} aria-current={cur ? "step" : undefined}>
              <div className="bar" />
              <div className="n">
                {seg.label}
                {cur && prog.sub ? <span className="phase-sub"> · {prog.sub}</span> : null}
              </div>
            </div>
          );
        })}
      </div>

      {r.message && (
        <div className="banner" role="status">
          <Icon name="pause" />
          <span className="grow">{r.message}</span>
        </div>
      )}

      <div className={`live-grid ${wide ? "wide-flow" : ""}`}>
        <section className="card">
          <div className="card-h">
            <h3>Files</h3>
            <span className="aside">{state.files.length} changed</span>
          </div>
          <div style={{ padding: "6px 0" }}>
            {state.files.length === 0 && <p className="muted" style={{ padding: "8px 18px" }}>Fetching the diff…</p>}
            {state.files.map((f) => (
              <div key={f.path} className="file-row" title={f.note}>
                <div style={{ minWidth: 0 }}>
                  <div className="p">{f.path}</div>
                  <div className="n">
                    <span className="kind">{f.kind}</span>
                    <span className="add" style={{ marginLeft: 8 }}>+{f.additions}</span> <span className="del">−{f.deletions}</span>
                    {f.note ? <span> · {f.note}</span> : null}
                  </div>
                </div>
                {fileChip(f)}
              </div>
            ))}
          </div>
        </section>

        <section className="card live-flow-card">
          <div className="card-h">
            <h3>Flow{state.entrypoints.length === 1 ? `: ${state.entrypoints[0].label}` : ""}</h3>
            <span className="aside" title={visiting?.label}>
              {visiting
                ? `visiting ${visiting.label}`
                : `${state.flow.nodes.length} nodes${state.entrypoints.length > 1 ? ` · ${state.entrypoints.length} entrypoints` : ""}`}
            </span>
            <button className="btn sm ghost wide-btn" onClick={toggleWide} aria-pressed={wide} title={wide ? "Put files and narration back beside the chart" : "Give the chart the full width, files and narration go below"}>
              <Icon name="columns" /> {wide ? "Narrow" : "Wide"}
            </button>
          </div>
          <div className="live-flow-body">
            <Flow flow={state.flow} findings={state.findings} steps={state.steps} currentNodeId={visiting?.id} onNodeClick={goStep} pathLabel={pathLabel} live={running} />
          </div>
          <FlowLegend />
        </section>

        <section className="card">
          <div className="card-h">
            <h3>Narration</h3>
            <span className="aside">
              <label className="check-label" style={{ fontSize: 12 }}>
                <input type="checkbox" checked={follow} onChange={(e) => setFollow(e.target.checked)} /> follow
              </label>
            </span>
          </div>
          <div className="feed" ref={feedRef} aria-live="polite">
            {state.narration.length === 0 && <p className="muted" style={{ padding: "8px 18px" }}>Narration appears here as the review works.</p>}
            {state.narration.map((n) => (
              <div key={n.seq} className={`feed-item ${n.kind}`}>
                <Icon name={n.kind === "finding" ? "finding" : n.kind === "warning" ? "info" : n.kind === "thinking" ? "sparkle" : "arrowRight"} />
                <div>
                  <div className="ph">{phaseName[n.phase] || n.phase}</div>
                  {arrows(n.text)}
                </div>
              </div>
            ))}
          </div>
          <p className="muted" style={{ padding: "10px 18px 14px", fontSize: 12, borderTop: "1px solid var(--border)" }}>
            Thinking summaries appear here only on backends that provide them.
          </p>
        </section>
      </div>
    </main>
  );
}
