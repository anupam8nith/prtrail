import { useEffect, useMemo, useRef } from "react";
import { makePathLabel, type PathLabel } from "../lib/format";
import type { Finding, Flow, FlowNode, Step } from "../types";

/**
 * The flowchart drawn as a vertical trail for narrow panels: nodes in call
 * order, one per row, links that skip rows drawn as arcs in a side gutter.
 * Same meaning as the full chart: red outline changed, grey context, dashed
 * inferred, findings pinned on nodes.
 */
interface Props {
  flow: Flow;
  findings: Finding[];
  steps: Step[];
  currentNodeId?: string | null;
  onNodeClick?: (stepId: string) => void;
  width: number;
  /** Short, unique file labels shared with the rest of the page. */
  pathLabel?: PathLabel;
}

const ROW_H = 46;
const GAP = 16;
const LANE_W = 13;
/** Arc lanes past this share the outermost one, so a big graph keeps its node width. */
const MAX_LANES = 8;

function order(flow: Flow): FlowNode[] {
  const idx = new Map(flow.nodes.map((n, i) => [n.id, i]));
  const indeg = new Map(flow.nodes.map((n) => [n.id, 0]));
  const out = new Map<string, string[]>();
  for (const e of flow.edges) {
    if (!idx.has(e.source) || !idx.has(e.target) || e.source === e.target) continue;
    indeg.set(e.target, (indeg.get(e.target) || 0) + 1);
    out.set(e.source, [...(out.get(e.source) || []), e.target]);
  }
  const done: FlowNode[] = [];
  const ready = flow.nodes.filter((n) => !indeg.get(n.id));
  const byId = new Map(flow.nodes.map((n) => [n.id, n]));
  const taken = new Set<string>();
  while (done.length < flow.nodes.length) {
    ready.sort((a, b) => idx.get(a.id)! - idx.get(b.id)!);
    let n = ready.shift();
    if (!n) n = flow.nodes.find((x) => !taken.has(x.id))!; // cycle: take the next in arrival order
    if (taken.has(n.id)) continue;
    taken.add(n.id);
    done.push(n);
    for (const t of out.get(n.id) || []) {
      indeg.set(t, (indeg.get(t) || 0) - 1);
      if (indeg.get(t) === 0 && !taken.has(t)) ready.push(byId.get(t)!);
    }
  }
  return done;
}

function shortFile(n: FlowNode, label: PathLabel) {
  if (!n.file) return "";
  const base = label(n.file);
  return n.line ? `${base}:${n.line}` : base;
}

export function TrailChart({ flow, findings, steps, currentNodeId, onNodeClick, width, pathLabel }: Props) {
  const label = useMemo(() => pathLabel || makePathLabel([...flow.nodes.map((n) => n.file), ...steps.map((s) => s.file)]), [pathLabel, flow.nodes, steps]);
  const seen = useRef<Set<string>>(new Set());
  const wrap = useRef<HTMLDivElement>(null);
  const nodes = useMemo(() => order(flow), [flow]);
  const pos = useMemo(() => new Map(nodes.map((n, i) => [n.id, i])), [nodes]);
  const stepIndex = useMemo(() => new Map(steps.map((s) => [s.id, s.index])), [steps]);
  const byId = useMemo(() => new Map(findings.map((f) => [f.id, f])), [findings]);

  // Lanes for arcs: shorter spans hug the nodes, longer ones go further out.
  const arcs = useMemo(() => {
    const list = flow.edges
      .filter((e) => pos.has(e.source) && pos.has(e.target) && e.source !== e.target)
      .map((e) => {
        const a = pos.get(e.source)!;
        const b = pos.get(e.target)!;
        return { e, a, b, lo: Math.min(a, b), hi: Math.max(a, b), lane: -1 };
      });
    const longOnes = list.filter((x) => !(x.b === x.a + 1)).sort((x, y) => x.hi - x.lo - (y.hi - y.lo));
    const used: { lo: number; hi: number; lane: number }[] = [];
    for (const x of longOnes) {
      let lane = 0;
      while (used.some((u) => u.lane === lane && !(x.hi <= u.lo || x.lo >= u.hi))) lane++;
      x.lane = Math.min(lane, MAX_LANES - 1);
      used.push({ lo: x.lo, hi: x.hi, lane });
    }
    return list;
  }, [flow.edges, pos]);

  const lanes = Math.max(0, ...arcs.map((a) => a.lane + 1));
  const gutter = lanes ? 14 + lanes * LANE_W : 6;
  const nodeW = Math.max(180, width - gutter - 8);
  const height = nodes.length * (ROW_H + GAP) - GAP + 16;

  useEffect(() => {
    if (!currentNodeId || !wrap.current) return;
    const i = pos.get(currentNodeId);
    const box = wrap.current.parentElement;
    if (i == null || !box) return;
    const y = 8 + i * (ROW_H + GAP);
    if (y < box.scrollTop + 20 || y + ROW_H > box.scrollTop + box.clientHeight - 20) {
      box.scrollTo({ top: Math.max(0, y - box.clientHeight / 2 + ROW_H / 2), behavior: "smooth" });
    }
  }, [currentNodeId, pos]);

  if (!nodes.length) {
    return <div className="flow-empty">The flowchart appears here as the review finds the entrypoint and walks the code.</div>;
  }

  const enter = new Set(nodes.filter((n) => !seen.current.has(n.id)).map((n) => n.id));
  queueMicrotask(() => nodes.forEach((n) => seen.current.add(n.id)));
  const top = (i: number) => 8 + i * (ROW_H + GAP);

  return (
    <div className="flow trail" ref={wrap}>
      <svg width={nodeW + gutter + 4} height={height} role="img" aria-label={`Flow in call order, ${nodes.length} nodes`}>
        <defs>
          <marker id="tarrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">
            <path d="M0,0 L10,5 L0,10 z" style={{ fill: "var(--text-3)" }} />
          </marker>
        </defs>
        {arcs.map(({ e, a, b, lane }, ai) => {
          const inferred = e.inferred;
          let d: string;
          if (b === a + 1) {
            const x = 22;
            d = `M${x},${top(a) + ROW_H} L${x},${top(b) - 1}`;
          } else {
            const x0 = nodeW;
            const x1 = nodeW + 12 + lane * LANE_W + 6;
            const y0 = top(a) + ROW_H / 2 + (b > a ? 6 : -6);
            const y1 = top(b) + ROW_H / 2 + (b > a ? -6 : 6);
            const r = 6;
            const dir = y1 > y0 ? 1 : -1;
            d = `M${x0},${y0} L${x1 - r},${y0} Q${x1},${y0} ${x1},${y0 + r * dir} L${x1},${y1 - r * dir} Q${x1},${y1} ${x1 - r},${y1} L${x0 + 1},${y1}`;
          }
          return (
            <g key={e.id || `${e.source}-${e.target}-${ai}`} className={`edge ${inferred ? "inferred" : ""}`}>
              <title>{`${e.label || "calls"}${inferred ? " (inferred by the model)" : ""}`}</title>
              <path d={d} markerEnd="url(#tarrow)" />
            </g>
          );
        })}
        {nodes.map((n, i) => {
          const y = top(i);
          const shown = n.finding_ids.map((id) => byId.get(id)).filter((f): f is Finding => !!f && f.status !== "demoted");
          const clickable = !!(n.step_id && onNodeClick);
          const sIdx = n.step_id ? stepIndex.get(n.step_id) : undefined;
          const cls = [
            "node",
            n.kind,
            n.inferred ? "inferred" : "",
            shown.some((f) => f.status !== "draft") ? "has-finding" : "",
            n.id === currentNodeId ? "cur" : "",
            n.status === "pending" ? "pending" : "",
            clickable ? "clickable" : "",
          ].join(" ");
          const maxChars = Math.floor((nodeW - 52 - shown.length * 20) / 7.3);
          const text = n.label.length > maxChars ? n.label.slice(0, Math.max(4, maxChars - 1)) + "…" : n.label;
          const tag = n.kind === "context" ? "unchanged · " : n.kind === "external" ? "queue · " : n.kind === "data" ? (n.file ? "data · " : "data") : n.kind === "entry" ? "entrypoint · " : "";
          return (
            <g
              key={n.id}
              className={cls}
              style={{ transform: `translate(0px, ${y}px)`, transition: "transform 0.45s var(--ease)" }}
              onClick={clickable ? () => onNodeClick!(n.step_id!) : undefined}
              onKeyDown={clickable ? (ev) => (ev.key === "Enter" || ev.key === " ") && onNodeClick!(n.step_id!) : undefined}
              tabIndex={clickable ? 0 : undefined}
              role={clickable ? "button" : undefined}
              aria-label={`${sIdx ? `Step ${sIdx}: ` : ""}${n.label}${n.kind === "context" ? ", unchanged context" : ""}${n.inferred ? ", link inferred" : ""}${shown.length ? `, ${shown.length} finding${shown.length > 1 ? "s" : ""}` : ""}`}
            >
              <title>{`${n.label}${n.file ? ` · ${n.file}${n.line ? ":" + n.line : ""}` : ""}`}</title>
              <g className={enter.has(n.id) ? "node-enter" : undefined}>
                <rect className="ring" x={-3} y={-3} width={nodeW + 6} height={ROW_H + 6} rx={12} />
                <rect className="body" x={0.75} y={0.75} width={nodeW - 1.5} height={ROW_H - 1.5} rx={n.kind === "data" ? 4 : 9} />
                {sIdx != null ? (
                  <g className="snum" transform="translate(22, 23)">
                    <circle r={10} />
                    <text textAnchor="middle" y={3.8}>{sIdx}</text>
                  </g>
                ) : (
                  <circle className="sdot" cx={22} cy={23} r={3} />
                )}
                <text className="label" x={42} y={20}>
                  {text}
                </text>
                <text className="sub" x={42} y={35}>
                  {tag}
                  {shortFile(n, label)}
                </text>
                {n.status === "visiting" && (
                  <circle className="visiting-dot" cx={nodeW - 12} cy={ROW_H - 10} r={3.5}>
                    <animate attributeName="opacity" values="1;0.3;1" dur="1.4s" repeatCount="indefinite" />
                  </circle>
                )}
                {shown.map((f, k) => (
                  <g key={f.id} className={`pin ${f.severity} ${f.status === "draft" ? "draft" : ""}`} transform={`translate(${nodeW - 18 - k * 21}, ${ROW_H / 2})`}>
                    <title>{`Finding ${f.n || ""}: ${f.title}${f.status === "draft" ? " (draft)" : ""}`}</title>
                    <circle r={9} />
                    <text textAnchor="middle" y={3.5}>{f.n || "!"}</text>
                  </g>
                ))}
              </g>
            </g>
          );
        })}
      </svg>
    </div>
  );
}
