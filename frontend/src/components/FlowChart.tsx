import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import dagre from "@dagrejs/dagre";
import { makePathLabel, type PathLabel } from "../lib/format";
import type { Finding, Flow, FlowEdge, FlowNode, Step } from "../types";
import { Icon } from "./Icon";

interface Props {
  flow: Flow;
  findings: Finding[];
  currentNodeId?: string | null;
  onNodeClick?: (stepId: string) => void;
  /** Steps of the walk, so the chart knows which entrypoint a node was walked under. */
  steps?: Step[];
  showSub?: boolean;
  /** Compact: no file line under labels and no edge labels, for narrow panels. */
  compact?: boolean;
  /** Short, unique file labels shared with the rest of the page. */
  pathLabel?: PathLabel;
  /** Height of the chart frame. Default: fill the parent. */
  height?: number | string;
  /** A review is running: offer the Follow control. */
  live?: boolean;
}

type Pt = { x: number; y: number };

function basis(points: Pt[]): string {
  if (points.length < 2) return "";
  if (points.length === 2) return `M${points[0].x},${points[0].y}L${points[1].x},${points[1].y}`;
  let d = "";
  let x0 = NaN, y0 = NaN, x1 = NaN, y1 = NaN, state = 0;
  const bez = (x: number, y: number) => {
    d += `C${(2 * x0 + x1) / 3},${(2 * y0 + y1) / 3},${(x0 + 2 * x1) / 3},${(y0 + 2 * y1) / 3},${(x0 + 4 * x1 + x) / 6},${(y0 + 4 * y1 + y) / 6}`;
  };
  for (const p of points) {
    const { x, y } = p;
    if (state === 0) { state = 1; d += `M${x},${y}`; }
    else if (state === 1) { state = 2; }
    else { if (state === 2) { state = 3; d += `L${(5 * x0 + x1) / 6},${(5 * y0 + y1) / 6}`; } bez(x, y); }
    x0 = x1; x1 = x; y0 = y1; y1 = y;
  }
  if (state === 3) bez(x1, y1);
  d += `L${x1},${y1}`;
  return d;
}

/* Text sizes live in styles.css (.flow.graph): label 13px mono, sub and edge labels 12px. */
const CHAR_W = 7.9;
const SUB_CHAR_W = 6.5;
const NODE_H = 52;
const NODE_H_SMALL = 36;
/** Smallest scale the chart picks by itself: 12px text stays at 11px or more. */
export const FLOOR = 0.92;
/** Below FLOOR the chart turns into a map: boxes and links, no text. */
const MIN_K = 0.35;
const MAX_K = 2;
/** Above this many nodes, a graph with several entrypoints is shown one lane per entrypoint. */
export const LANES_AT = 60;
const OTHER = "__other__";
const WHOLE = "__whole__";

const clampK = (k: number) => Math.min(MAX_K, Math.max(MIN_K, k));

function fit(label: string, px: number) {
  const max = Math.floor(px / CHAR_W);
  return label.length > max ? label.slice(0, Math.max(4, max - 1)) + "…" : label;
}

function shortFile(n: FlowNode, label: PathLabel) {
  if (!n.file) return "";
  const base = label(n.file);
  return n.line ? `${base}:${n.line}` : base;
}

export interface Lane {
  key: string;
  label: string;
  nodeIds: string[];
  edges: FlowEdge[];
}

/** One lane per entrypoint node: everything it reaches. Nodes no entrypoint reaches go in a last lane. */
export function buildLanes(flow: Flow): Lane[] {
  const ids = new Set(flow.nodes.map((n) => n.id));
  const out = new Map<string, string[]>();
  for (const e of flow.edges) {
    if (!ids.has(e.source) || !ids.has(e.target)) continue;
    out.set(e.source, [...(out.get(e.source) || []), e.target]);
  }
  const order = new Map(flow.nodes.map((n, i) => [n.id, i]));
  const covered = new Set<string>();
  const lanes: Lane[] = [];
  const edgesFor = (set: Set<string>) => flow.edges.filter((e) => set.has(e.source) && set.has(e.target));
  for (const entry of flow.nodes.filter((n) => n.kind === "entry")) {
    const reach = new Set<string>([entry.id]);
    const stack = [entry.id];
    while (stack.length) {
      for (const t of out.get(stack.pop()!) || []) if (!reach.has(t)) { reach.add(t); stack.push(t); }
    }
    reach.forEach((id) => covered.add(id));
    lanes.push({ key: entry.id, label: entry.label, nodeIds: [...reach].sort((a, b) => order.get(a)! - order.get(b)!), edges: edgesFor(reach) });
  }
  const rest = flow.nodes.filter((n) => !covered.has(n.id)).map((n) => n.id);
  if (rest.length && lanes.length) lanes.push({ key: OTHER, label: "Other changed code", nodeIds: rest, edges: edgesFor(new Set(rest)) });
  return lanes;
}

type Dir = "TB" | "LR";

interface Layout {
  dir: Dir;
  pos: Map<string, { x: number; y: number; width: number; height: number }>;
  edges: { v: string; w: string; points: Pt[]; x?: number; y?: number; label?: string; inferred: boolean }[];
  gw: number;
  gh: number;
}

function layoutGraph(nodes: FlowNode[], edges: FlowEdge[], opts: { showSub: boolean; compact: boolean; label: PathLabel; dir: Dir }): Layout {
  const { showSub, compact, label, dir } = opts;
  const h = showSub ? NODE_H : NODE_H_SMALL;
  const g = new dagre.graphlib.Graph();
  g.setGraph({ rankdir: dir, ...(dir === "LR" ? { align: "UL" } : {}), nodesep: compact ? 14 : 18, ranksep: compact ? 26 : dir === "LR" ? 36 : 32, marginx: 12, marginy: 14, edgesep: 10 });
  g.setDefaultEdgeLabel(() => ({}));
  const ids = new Set(nodes.map((n) => n.id));
  for (const n of nodes) {
    const subW = showSub ? (shortFile(n, label).length + 12) * SUB_CHAR_W : 0;
    const w = Math.max(compact ? 90 : 104, Math.min(compact ? 220 : 250, Math.max(n.label.length * CHAR_W, subW) + (compact ? 26 : 34)));
    g.setNode(n.id, { width: w, height: h });
  }
  const inferredEdge = new Map<string, boolean>();
  for (const e of edges) {
    if (!ids.has(e.source) || !ids.has(e.target) || e.source === e.target) continue;
    inferredEdge.set(`${e.source}>${e.target}`, e.inferred);
    // Left to right, a sized label would widen every rank gap; there it sits on the link's middle instead.
    g.setEdge(e.source, e.target, e.label && !compact ? (dir === "LR" ? { label: e.label } : { label: e.label, width: e.label.length * 6.6 + 10, height: 16, labelpos: "c" }) : {});
  }
  dagre.layout(g);
  const pos: Layout["pos"] = new Map();
  for (const n of nodes) {
    const p = g.node(n.id) as { x: number; y: number; width: number; height: number } | undefined;
    if (p) pos.set(n.id, { x: p.x, y: p.y, width: p.width, height: p.height });
  }
  const inferredNode = new Set(nodes.filter((n) => n.inferred).map((n) => n.id));
  const out: Layout["edges"] = g.edges().map((e) => {
    const ed = g.edge(e) as { points: Pt[]; x?: number; y?: number; label?: string };
    if (dir === "LR" && ed.label && ed.points.length) {
      const mid = ed.points[Math.floor(ed.points.length / 2)];
      ed.x = mid.x;
      ed.y = mid.y - 8;
    }
    return { v: e.v, w: e.w, points: ed.points, x: ed.x, y: ed.y, label: ed.label, inferred: !!inferredEdge.get(`${e.v}>${e.w}`) || inferredNode.has(e.w) };
  });
  return { dir, pos, edges: out, gw: g.graph().width || 0, gh: g.graph().height || 0 };
}

const SEV_RANK: Record<string, number> = { critical: 4, high: 3, medium: 2, low: 1 };

export default function FlowChart({ flow, findings, currentNodeId, onNodeClick, steps, showSub: showSubProp = true, compact = false, pathLabel, height, live = false }: Props) {
  const label = useMemo(() => pathLabel || makePathLabel(flow.nodes.map((n) => n.file)), [pathLabel, flow.nodes]);
  const showSub = showSubProp && !compact;
  const seen = useRef<Set<string>>(new Set());
  const vp = useRef<HTMLDivElement>(null);

  // Lay out only when the shape changes, not on every status update of a live run.
  const shapeKey = useMemo(
    () =>
      flow.nodes.map((n) => `${n.id}|${n.label}|${n.kind}|${n.file}|${n.line}|${n.inferred ? 1 : 0}`).join(";") +
      "#" +
      flow.edges.map((e) => `${e.source}>${e.target}|${e.label}|${e.inferred ? 1 : 0}`).join(";"),
    [flow],
  );
  const flowRef = useRef(flow);
  flowRef.current = flow;
  // eslint-disable-next-line react-hooks/exhaustive-deps
  const lanes = useMemo(() => buildLanes(flowRef.current), [shapeKey]);
  // eslint-disable-next-line react-hooks/exhaustive-deps
  const layouts = useMemo(() => new Map<string, Layout>(), [shapeKey, showSub, compact, label]);
  const getLayout = useCallback(
    (key: string, nodeIds: string[] | null, edges: FlowEdge[], dir: Dir = "TB") => {
      const ck = `${key}|${dir}`;
      let l = layouts.get(ck);
      if (!l) {
        const all = new Map(flowRef.current.nodes.map((n) => [n.id, n]));
        const nodes = nodeIds ? nodeIds.map((id) => all.get(id)).filter((n): n is FlowNode => !!n) : flowRef.current.nodes;
        l = layoutGraph(nodes, edges, { showSub, compact, label, dir });
        layouts.set(ck, l);
      }
      return l;
    },
    [layouts, showSub, compact, label],
  );
  /**
   * Top to bottom by default. A graph that fans out too wide for the card at a
   * readable size is laid out left to right instead when that is clearly
   * narrower, so its fan-outs stack downwards and the card scrolls down, not sideways.
   */
  const pickLayout = useCallback(
    (key: string, nodeIds: string[] | null, edges: FlowEdge[], avail: number) => {
      const tb = getLayout(key, nodeIds, edges, "TB");
      if (tb.gw * FLOOR <= avail || (nodeIds ? nodeIds.length : flowRef.current.nodes.length) > 160) return tb;
      const lr = getLayout(key, nodeIds, edges, "LR");
      return lr.gw < tb.gw * 0.8 ? lr : tb;
    },
    [getLayout],
  );

  const nodesById = useMemo(() => new Map(flow.nodes.map((n) => [n.id, n])), [flow.nodes]);
  const byId = useMemo(() => new Map(findings.map((f) => [f.id, f])), [findings]);
  const stepsById = useMemo(() => new Map((steps || []).map((s) => [s.id, s])), [steps]);

  // Viewport width, for fitting.
  const [vpW, setVpW] = useState(700);
  useEffect(() => {
    const el = vp.current;
    if (!el) return;
    const ro = new ResizeObserver(() => setVpW(Math.max(240, el.clientWidth - 24)));
    ro.observe(el);
    return () => ro.disconnect();
  }, [flow.nodes.length > 0]); // eslint-disable-line react-hooks/exhaustive-deps

  // Which lane a node belongs to: the entrypoint it was walked under, else the first lane that reaches it.
  const laneOf = useCallback(
    (nodeId: string | null | undefined): string | null => {
      if (!nodeId || !lanes.length) return null;
      const n = nodesById.get(nodeId);
      const ep = n?.step_id ? stepsById.get(n.step_id)?.entrypoint_id : undefined;
      if (ep) {
        const lane = lanes.find((l) => {
          const entry = nodesById.get(l.key);
          return !!entry?.step_id && stepsById.get(entry.step_id)?.entrypoint_id === ep && l.nodeIds.includes(nodeId);
        });
        if (lane) return lane.key;
      }
      return lanes.find((l) => l.nodeIds.includes(nodeId))?.key || null;
    },
    [lanes, nodesById, stepsById],
  );

  // View: one graph, or one lane per entrypoint for big graphs.
  const [view, setView] = useState<"auto" | "lanes" | "whole">("auto");
  const canLanes = lanes.filter((l) => l.key !== OTHER).length >= 2;
  const autoLanes = useMemo(() => {
    if (!canLanes) return false;
    if (flowRef.current.nodes.length > LANES_AT) return true;
    return pickLayout(WHOLE, null, flowRef.current.edges, vpW).gw * FLOOR > vpW;
  }, [canLanes, pickLayout, vpW]);
  const byLane = canLanes && (view === "lanes" || (view === "auto" && autoLanes));

  // Open lanes: the one being walked (or the first), plus what the user opened or closed.
  const autoLane = laneOf(currentNodeId) || lanes[0]?.key || null;
  const [overrides, setOverrides] = useState<Map<string, boolean>>(new Map());
  const isOpen = (key: string) => overrides.get(key) ?? key === autoLane;
  const toggleLane = (key: string) => {
    const open = !isOpen(key);
    if (open && key !== OTHER) pendingLane.current = key;
    if (open && key !== autoLane) setFollow(false);
    setOverrides((m) => new Map(m).set(key, open));
  };
  const setAll = (open: boolean) => setOverrides(new Map(lanes.map((l) => [l.key, open])));
  const anyClosed = lanes.some((l) => !isOpen(l.key));

  // Graphs on screen and their layouts.
  const shown: { key: string; layout: Layout }[] = byLane
    ? lanes.filter((l) => isOpen(l.key)).map((l) => ({ key: l.key, layout: pickLayout(l.key, l.nodeIds, l.edges, vpW - 18) }))
    : flow.nodes.length
      ? [{ key: WHOLE, layout: pickLayout(WHOLE, null, flow.edges, vpW) }]
      : [];
  const widest = Math.max(1, ...shown.map((s) => s.layout.gw));
  const fitK = Math.min(1, Math.max(FLOOR, vpW / widest));

  // Zoom: null follows the fit; a number is what the user picked.
  const [zoom, setZoom] = useState<number | null>(null);
  const k = zoom ?? fitK;
  const kRef = useRef(k);
  kRef.current = k;
  const pendingScroll = useRef<{ left: number; top: number } | null>(null);
  const zoomAt = useCallback((k2: number, cx?: number, cy?: number) => {
    const el = vp.current;
    const k1 = kRef.current;
    k2 = clampK(k2);
    if (el) {
      const r = el.getBoundingClientRect();
      const px = cx == null ? el.clientWidth / 2 : cx - r.left;
      const py = cy == null ? el.clientHeight / 2 : cy - r.top;
      const ratio = k2 / k1;
      pendingScroll.current = { left: (el.scrollLeft + px) * ratio - px, top: (el.scrollTop + py) * ratio - py };
    }
    setZoom(k2);
  }, []);
  useLayoutEffect(() => {
    const el = vp.current;
    const p = pendingScroll.current;
    if (el && p) {
      el.scrollLeft = Math.max(0, p.left);
      el.scrollTop = Math.max(0, p.top);
      pendingScroll.current = null;
    }
  }, [k]);

  // Follow the node being visited until the user moves the view.
  const [follow, setFollow] = useState(true);
  const userScrollUntil = useRef(0);
  useEffect(() => {
    const el = vp.current;
    if (!el) return;
    const onWheel = (e: WheelEvent) => {
      if (e.ctrlKey || e.metaKey) {
        e.preventDefault();
        zoomAt(kRef.current * Math.exp(-e.deltaY * 0.0025), e.clientX, e.clientY);
      } else {
        userScrollUntil.current = Date.now() + 400;
      }
    };
    const onKey = (e: KeyboardEvent) => {
      if (["ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight", "PageUp", "PageDown", "Home", "End"].includes(e.key)) userScrollUntil.current = Date.now() + 600;
    };
    const onScroll = () => {
      if (Date.now() < userScrollUntil.current) setFollow(false);
    };
    el.addEventListener("wheel", onWheel, { passive: false });
    el.addEventListener("keydown", onKey);
    el.addEventListener("scroll", onScroll, { passive: true });
    return () => {
      el.removeEventListener("wheel", onWheel);
      el.removeEventListener("keydown", onKey);
      el.removeEventListener("scroll", onScroll);
    };
  }, [zoomAt, flow.nodes.length > 0]); // eslint-disable-line react-hooks/exhaustive-deps

  /** Bring a node into view: centred when it is off screen, untouched when it is already in view. */
  const reveal = useCallback(
    (nodeId: string, laneKey: string | null, opts: { smooth?: boolean; top?: boolean; left?: boolean } = {}) => {
      const el = vp.current;
      if (!el) return;
      const sel = `[data-nid="${CSS.escape(nodeId)}"]`;
      const target =
        (laneKey && byLane ? el.querySelector(`[data-lane="${CSS.escape(laneKey)}"] ${sel}`) : null) ||
        el.querySelector(sel) ||
        (laneKey ? el.querySelector(`[data-lane-h="${CSS.escape(laneKey)}"]`) : null);
      if (!target) return;
      const r = target.getBoundingClientRect();
      const v = el.getBoundingClientRect();
      const inside = r.left >= v.left + 16 && r.right <= v.right - 16 && r.top >= v.top + 16 && r.bottom <= v.bottom - 16;
      if (inside && !opts.top) return;
      const head = laneKey && byLane ? el.querySelector(`[data-lane-h="${CSS.escape(laneKey)}"]`) : null;
      const topAt = head ? head.getBoundingClientRect().top - 8 : r.top - 24;
      el.scrollTo({
        left: Math.max(0, opts.left ? el.scrollLeft + r.left - v.left - 24 : el.scrollLeft + r.left + r.width / 2 - (v.left + v.width / 2)),
        top: Math.max(0, opts.top ? el.scrollTop + topAt - v.top : el.scrollTop + r.top + r.height / 2 - (v.top + v.height / 2)),
        behavior: opts.smooth === false ? "auto" : "smooth",
      });
    },
    [byLane],
  );
  const scrollToCurrent = useCallback(() => {
    if (currentNodeId) reveal(currentNodeId, autoLane);
  }, [currentNodeId, autoLane, reveal]);
  /** With nothing being visited: the entrypoint of the first open graph, at the top. */
  const firstEntry = (): { id: string; lane: string | null; lr: boolean } | null => {
    const s0 = shown[0];
    if (!s0) return null;
    const lr = s0.layout.dir === "LR";
    if (byLane && s0.key !== OTHER) return { id: s0.key, lane: s0.key, lr };
    const ids = [...s0.layout.pos.keys()];
    const e = ids.find((id) => nodesById.get(id)?.kind === "entry") || ids[0];
    return e ? { id: e, lane: byLane ? s0.key : null, lr } : null;
  };
  const showStart = (smooth: boolean) => {
    const e = firstEntry();
    if (e) reveal(e.id, e.lane, { smooth, top: true, left: e.lr });
    else vp.current?.scrollTo({ left: 0, top: 0 });
  };
  const startShown = useRef(false);
  const pendingLane = useRef<string | null>(null);
  const openKey = shown.map((s) => s.key).join(",");
  useEffect(() => {
    if (!follow || !currentNodeId) return;
    const id = requestAnimationFrame(scrollToCurrent);
    return () => cancelAnimationFrame(id);
  }, [follow, currentNodeId, k, openKey, scrollToCurrent]);
  // First view of a finished review: start at the entrypoint, not at the top left corner of a wide graph.
  useEffect(() => {
    if (startShown.current || !shown.length) return;
    startShown.current = true;
    if (live && currentNodeId) return;
    const id = requestAnimationFrame(() => showStart(false));
    return () => cancelAnimationFrame(id);
  }); // eslint-disable-line react-hooks/exhaustive-deps
  // A lane the user just opened: show its entrypoint.
  useEffect(() => {
    const key = pendingLane.current;
    if (!key) return;
    pendingLane.current = null;
    const lr = shown.find((x) => x.key === key)?.layout.dir === "LR";
    const id = requestAnimationFrame(() => reveal(key, key, { top: true, left: lr }));
    return () => cancelAnimationFrame(id);
  }, [openKey, reveal]);

  // Drag to pan.
  const drag = useRef<{ x: number; y: number; l: number; t: number; moved: boolean; id: number } | null>(null);
  const swallowClick = useRef(false);
  const onPointerDown = (e: React.PointerEvent) => {
    if (e.button !== 0 || e.pointerType === "touch") return;
    if ((e.target as Element).closest("button, a, input, select, textarea")) return;
    const el = vp.current!;
    drag.current = { x: e.clientX, y: e.clientY, l: el.scrollLeft, t: el.scrollTop, moved: false, id: e.pointerId };
  };
  const onPointerMove = (e: React.PointerEvent) => {
    const d = drag.current;
    const el = vp.current;
    if (!d || !el) return;
    const dx = e.clientX - d.x;
    const dy = e.clientY - d.y;
    if (!d.moved && Math.hypot(dx, dy) > 4) {
      d.moved = true;
      el.setPointerCapture(d.id);
      el.classList.add("panning");
      setFollow(false);
    }
    if (d.moved) {
      el.scrollLeft = d.l - dx;
      el.scrollTop = d.t - dy;
    }
  };
  const endDrag = () => {
    const d = drag.current;
    const el = vp.current;
    if (d?.moved && el) {
      swallowClick.current = true;
      setTimeout(() => (swallowClick.current = false), 0);
      el.classList.remove("panning");
      if (el.hasPointerCapture(d.id)) el.releasePointerCapture(d.id);
    }
    drag.current = null;
  };

  if (!flow.nodes.length) {
    return <div className="flow-empty">The flowchart appears here as the review finds the entrypoint and walks the code.</div>;
  }

  const enter = new Set<string>();
  for (const n of flow.nodes) if (!seen.current.has(n.id)) enter.add(n.id);
  queueMicrotask(() => flow.nodes.forEach((n) => seen.current.add(n.id)));

  const renderGraph = (key: string, layout: Layout) => {
    const { pos, gw, gh } = layout;
    const ids = [...pos.keys()];
    const marker = `arrow-${key.replace(/[^a-zA-Z0-9_-]/g, "_")}`;
    return (
      <div className={`flow graph ${k < FLOOR - 0.001 ? "far" : ""}`} style={{ width: "max-content", margin: "0 auto" }}>
        <svg width={gw * k} height={gh * k} viewBox={`0 0 ${gw} ${gh}`} role="img" aria-label={`Flowchart with ${ids.length} steps`}>
          <defs>
            <marker id={marker} viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">
              <path d="M0,0 L10,5 L0,10 z" style={{ fill: "var(--text-3)" }} />
            </marker>
          </defs>
          {layout.edges.map((ed) => (
            <g key={`${ed.v}-${ed.w}`} className={`edge ${ed.inferred ? "inferred" : ""}`}>
              <path d={basis(ed.points)} markerEnd={`url(#${marker})`} />
              {ed.label && ed.x != null && ed.y != null && (
                <text x={ed.x} y={ed.y + 4} textAnchor="middle">
                  {ed.label}
                </text>
              )}
            </g>
          ))}
          {ids.map((id) => {
            const n = nodesById.get(id);
            const p = pos.get(id)!;
            if (!n) return null;
            const shownF = n.finding_ids.map((fid) => byId.get(fid)).filter((f): f is Finding => !!f && f.status !== "demoted");
            const clickable = !!(n.step_id && onNodeClick);
            const cls = [
              "node",
              n.kind,
              n.inferred ? "inferred" : "",
              shownF.some((f) => f.status !== "draft") ? "has-finding" : "",
              n.id === currentNodeId ? "cur" : "",
              n.status === "pending" ? "pending" : "",
              clickable ? "clickable" : "",
            ].join(" ");
            const x = p.x - p.width / 2;
            const y = p.y - p.height / 2;
            const others = byLane ? lanes.filter((l) => l.key !== key && l.nodeIds.includes(id)).length : 0;
            const tag = n.kind === "context" ? "unchanged · " : n.kind === "external" ? "queue · " : n.kind === "data" ? (n.file ? "data · " : "data") : "";
            return (
              <g
                key={id}
                data-nid={id}
                className={cls}
                style={{ transform: `translate(${x}px, ${y}px)`, transition: "transform 0.45s var(--ease)" }}
                onClick={clickable ? () => !swallowClick.current && onNodeClick!(n.step_id!) : undefined}
                onKeyDown={clickable ? (ev) => (ev.key === "Enter" || ev.key === " ") && onNodeClick!(n.step_id!) : undefined}
                tabIndex={clickable ? 0 : undefined}
                role={clickable ? "button" : undefined}
                aria-label={`${n.label}${n.kind === "context" ? ", unchanged context" : ""}${n.inferred ? ", link inferred" : ""}${shownF.length ? `, ${shownF.length} finding${shownF.length > 1 ? "s" : ""}` : ""}`}
              >
                <title>{`${n.label}${n.file ? ` · ${n.file}${n.line ? ":" + n.line : ""}` : ""}${others ? `\nAlso reached from ${others} other entrypoint${others > 1 ? "s" : ""}` : ""}`}</title>
                <g className={enter.has(id) ? "node-enter" : undefined}>
                  <rect className="ring" x={-4} y={-4} width={p.width + 8} height={p.height + 8} rx={12} />
                  <rect className="body" width={p.width} height={p.height} rx={n.kind === "data" ? 4 : 9} />
                  <text className="label" x={p.width / 2} y={showSub ? 21 : p.height / 2 + 4.5} textAnchor="middle">
                    {fit(n.label, p.width - (compact ? 20 : 26) - Math.max(0, shownF.length - 1) * 12)}
                  </text>
                  {showSub && (
                    <text className="sub" x={p.width / 2} y={39} textAnchor="middle">
                      {fit(tag + shortFile(n, label), (p.width - 20) * (CHAR_W / SUB_CHAR_W))}
                    </text>
                  )}
                  {n.status === "visiting" && <circle className="visiting-dot" cx={10} cy={10} r={3.5}><animate attributeName="opacity" values="1;0.3;1" dur="1.4s" repeatCount="indefinite" /></circle>}
                  {shownF.map((f, i) => (
                    <g key={f.id} className={`pin ${f.severity} ${f.status === "draft" ? "draft" : ""}`} transform={`translate(${p.width - 4 - i * 22}, 0)`}>
                      <title>{`Finding ${f.n || ""}: ${f.title}`}</title>
                      <circle r={10} />
                      <text textAnchor="middle" y={4}>
                        {f.n || "!"}
                      </text>
                    </g>
                  ))}
                </g>
              </g>
            );
          })}
        </svg>
      </div>
    );
  };

  const laneMeta = (l: Lane) => {
    const ns = l.nodeIds.map((id) => nodesById.get(id)).filter((n): n is FlowNode => !!n);
    const fs = new Map<string, Finding>();
    for (const n of ns)
      for (const fid of n.finding_ids) {
        const f = byId.get(fid);
        if (f && f.status !== "demoted" && f.status !== "draft") fs.set(f.id, f);
      }
    const worst = [...fs.values()].sort((a, b) => (SEV_RANK[b.severity] || 0) - (SEV_RANK[a.severity] || 0))[0];
    // Unchanged context and data nodes are never walked, so they do not count as left to walk.
    const walkable = ns.filter((n) => n.kind === "entry" || n.kind === "changed");
    const pending = walkable.filter((n) => n.status === "pending").length;
    const visiting = ns.some((n) => n.status === "visiting");
    return { count: ns.length, walkable: walkable.length, findings: fs.size, worst: worst?.severity, pending, visiting };
  };

  return (
    <div className="flow-frame" style={{ height }}>
      <div className="flow-tools" role="toolbar" aria-label="Flowchart view">
        {canLanes && (
          <div className="seg-ctl" role="group" aria-label="Layout">
            <button aria-pressed={byLane} onClick={() => setView("lanes")} title="One lane per entrypoint, each opens on click">
              By entrypoint
            </button>
            <button aria-pressed={!byLane} onClick={() => setView("whole")} title="Every node in one graph">
              Whole graph
            </button>
          </div>
        )}
        {byLane && (
          <button className="btn sm ghost" onClick={() => setAll(anyClosed)}>
            {anyClosed ? "Open all" : "Close all"}
          </button>
        )}
        <span className="grow" />
        {live && (
          <button className={`btn sm ${follow ? "" : "ghost"}`} aria-pressed={follow} onClick={() => setFollow((f) => !f)} title="Keep the node being visited in view" aria-label={follow ? "Following" : "Follow"}>
            <Icon name="target" /> <span className="lbl">{follow ? "Following" : "Follow"}</span>
          </button>
        )}
        <div className="zoom" role="group" aria-label="Zoom">
          <button className="btn sm icon ghost" onClick={() => zoomAt(k / 1.2)} disabled={k <= MIN_K + 0.001} aria-label="Zoom out" title="Zoom out (Ctrl or ⌘ and scroll)">
            <Icon name="minus" />
          </button>
          <button className="zoom-n" onClick={() => zoomAt(1)} title="Actual size">
            {Math.round(k * 100)}%
          </button>
          <button className="btn sm icon ghost" onClick={() => zoomAt(k * 1.2)} disabled={k >= MAX_K - 0.001} aria-label="Zoom in" title="Zoom in (Ctrl or ⌘ and scroll)">
            <Icon name="plus" />
          </button>
        </div>
        <button
          className="btn sm"
          onClick={() => {
            setZoom(null);
            if (currentNodeId) setFollow(true);
            else requestAnimationFrame(() => showStart(true));
          }}
          title="Fit the card width at a readable size"
          aria-label="Fit"
        >
          <Icon name="fit" /> <span className="lbl">Fit</span>
        </button>
      </div>
      <div
        className="flow-vp"
        ref={vp}
        tabIndex={0}
        aria-label="Flowchart. Drag to move around, Ctrl or ⌘ and scroll to zoom."
        style={{ ["--vpw" as string]: `${vpW}px` }}
        onPointerDown={onPointerDown}
        onPointerMove={onPointerMove}
        onPointerUp={endDrag}
        onPointerCancel={endDrag}
        onClickCapture={(e) => {
          if (swallowClick.current) {
            e.stopPropagation();
            e.preventDefault();
          }
        }}
      >
        {byLane ? (
          <div className="flow-lanes">
            {lanes.map((l) => {
              const open = isOpen(l.key);
              const m = laneMeta(l);
              const lay = open ? shown.find((s) => s.key === l.key)?.layout : undefined;
              return (
                <section key={l.key} className={`flow-lane ${open ? "open" : ""} ${l.key === OTHER ? "other" : ""}`} data-lane={l.key}>
                  <button className="lane-h" data-lane-h={l.key} aria-expanded={open} onClick={() => toggleLane(l.key)} title={l.label}>
                    <Icon name={open ? "down" : "chev"} />
                    <span className="lane-name">{l.label}</span>
                    {m.visiting && <span className="chip ok dot lane-chip">walking</span>}
                    <span className="lane-meta">
                      {m.pending ? `${m.walkable - m.pending} of ${m.walkable} walked` : `${m.count} node${m.count === 1 ? "" : "s"}`}
                    </span>
                    {m.findings > 0 && (
                      <span className={`lane-pin ${m.worst || ""}`} title={`${m.findings} finding${m.findings > 1 ? "s" : ""}`}>
                        {m.findings}
                      </span>
                    )}
                  </button>
                  {lay && <div className="lane-b">{renderGraph(l.key, lay)}</div>}
                </section>
              );
            })}
          </div>
        ) : (
          shown.map((s) => <div key={s.key}>{renderGraph(s.key, s.layout)}</div>)
        )}
      </div>
    </div>
  );
}
