"""Language-neutral call graph and the entrypoint-first walk planner.

``pygraph`` (Python, via ``ast``) and ``tsgraph`` (TypeScript, tree-sitter) both fill
a ``CodeGraph``. ``plan_walk`` then finds which entrypoints reach the changed
code, walks each one depth first in call order, pulls in untouched callers and
callees as context, and lists changed code that no walk reached.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Iterable, Optional

from ..models import Entrypoint, FlowEdge, FlowNode
from .triage import classify_path

CONF_RANK = {"exact": 3, "likely": 2, "inferred": 1}
RISKY_CALL = re.compile(r"(publish|emit|commit|transaction|execute|delete|charge|bill|pay|refund|"
                        r"subprocess|eval|exec|send|write|save|insert|update|enqueue|delay|lock|"
                        r"token|password|secret|auth|permission|sql|query|retry)", re.I)
MAX_STEP_LINES = 320


@dataclass
class Param:
    name: str
    annotation: str = ""
    default: Optional[str] = None
    default_call: str = ""         # "Depends" for Depends(get_db)


@dataclass
class Call:
    name: str                      # text of the called expression, "events.publish"
    line: int
    targets: list[tuple[str, str]] = field(default_factory=list)  # (unit_id, confidence)
    kind: str = "call"             # call | publish | dispatch
    topic: Optional[str] = None


@dataclass
class Unit:
    id: str                        # "services/jobs.py::JobService.create"
    name: str
    qualname: str
    file: str
    start: int
    end: int
    kind: str = "function"         # function | method | class | module
    lang: str = "python"
    class_name: Optional[str] = None
    params: list[Param] = field(default_factory=list)
    signature: str = ""
    decorators: list[str] = field(default_factory=list)
    calls: list[Call] = field(default_factory=list)
    doc: str = ""
    topics: list[str] = field(default_factory=list)   # consumer topics

    @property
    def label(self) -> str:
        if self.kind == "module":
            return self.name
        if self.kind == "class":
            return self.qualname
        return f"{self.qualname}()"


@dataclass
class EntryCandidate:
    unit_id: str
    kind: str                      # http_route | cli | job | consumer | event_handler | export
    label: str
    framework: str
    file: str
    line: int
    input_shape: str = ""
    shape_source: str = ""
    topic: Optional[str] = None


@dataclass
class Edge:
    source: str
    target: str
    line: int
    confidence: str = "exact"
    label: str = ""
    inferred: bool = False
    via_topic: Optional[str] = None


class CodeGraph:
    def __init__(self) -> None:
        self.units: dict[str, Unit] = {}
        self.entrypoints: list[EntryCandidate] = []
        self.by_file: dict[str, list[Unit]] = {}
        self._callers: Optional[dict[str, list[Edge]]] = None

    # -- building ---------------------------------------------------------
    def add_unit(self, u: Unit) -> None:
        self.units[u.id] = u
        self.by_file.setdefault(u.file, []).append(u)
        self._callers = None

    def merge(self, other: "CodeGraph") -> None:
        for u in other.units.values():
            self.add_unit(u)
        self.entrypoints.extend(other.entrypoints)

    # -- queries ----------------------------------------------------------
    def consumers_for(self, topic: str) -> list[str]:
        return [u.id for u in self.units.values() if topic in u.topics]

    def callees(self, uid: str, min_conf: str = "inferred") -> list[Edge]:
        u = self.units.get(uid)
        if not u:
            return []
        out: list[Edge] = []
        seen: set[str] = set()
        for c in sorted(u.calls, key=lambda c: c.line):
            for tid, conf in c.targets:
                if tid == uid or tid not in self.units or CONF_RANK[conf] < CONF_RANK[min_conf]:
                    continue
                key = f"{tid}"
                if key in seen:
                    continue
                seen.add(key)
                out.append(Edge(uid, tid, c.line, conf, "calls" if c.kind == "call" else c.kind,
                                inferred=(conf == "inferred")))
            if c.kind == "publish" and c.topic:
                for tid in self.consumers_for(c.topic):
                    if tid == uid or ("topic:" + c.topic + tid) in seen:
                        continue
                    seen.add("topic:" + c.topic + tid)
                    out.append(Edge(uid, tid, c.line, "inferred", f'publish "{c.topic}"', inferred=True,
                                    via_topic=c.topic))
        return out

    def callers(self, uid: str) -> list[Edge]:
        if self._callers is None:
            idx: dict[str, list[Edge]] = {}
            for u in self.units.values():
                for e in self.callees(u.id):
                    idx.setdefault(e.target, []).append(e)
            self._callers = idx
        return self._callers.get(uid, [])

    def unit_at(self, file: str, line: int, kinds: tuple[str, ...] = ("function", "method", "class")) -> Optional[Unit]:
        best = None
        for u in self.by_file.get(file, []):
            if u.start <= line <= u.end and u.kind in kinds:
                if best is None or (u.end - u.start) < (best.end - best.start):
                    best = u
        return best

    def changed_units(self, file: str, lines: Iterable[int]) -> tuple[list[Unit], list[int]]:
        """Units overlapping ``lines`` (innermost: methods before their class) and lines in no unit."""
        lines = sorted(set(lines))
        hit: dict[str, Unit] = {}
        loose: list[int] = []
        for ln in lines:
            u = self.unit_at(file, ln)
            if u is None:
                loose.append(ln)
            else:
                hit[u.id] = u
        return sorted(hit.values(), key=lambda u: u.start), loose


MODULE_RUN_ALONE = 6   # module-level runs longer than this become their own step


def assign_lines(graph: CodeGraph, file: str, lines: Iterable[int], max_span: int = 150
                 ) -> tuple[dict[str, list[int]], list[int]]:
    """Give each changed line to one unit.

    Lines inside a function or method go to it. Class-body and module-level
    lines are attached to the nearest changed function in the same class or
    file when the step stays short (the import or class attribute is then read
    with the code that uses it); otherwise the class becomes its own step, and
    module-level lines become a module step.
    """
    changed: dict[str, list[int]] = {}
    class_lines: dict[str, list[int]] = {}
    loose: list[int] = []
    for ln in sorted(set(lines)):
        u = graph.unit_at(file, ln, ("function", "method"))
        if u is not None:
            changed.setdefault(u.id, []).append(ln)
            continue
        c = graph.unit_at(file, ln, ("class",))
        if c is not None:
            class_lines.setdefault(c.id, []).append(ln)
        else:
            loose.append(ln)

    def try_attach(ln: int, candidates: list[str], max_gap: int = 40) -> bool:
        best, best_d = None, None
        for uid in candidates:
            u = graph.units[uid]
            cur = changed[uid]
            a, b = min(u.start, ln, *cur), max(u.end, ln, *cur)
            if b - a + 1 > max_span:
                continue
            if u.start <= ln <= u.end:
                d = 0
            elif ln < u.start:
                d = u.start - ln          # code that follows the line reads it first
            else:
                d = (ln - u.end) + 5      # slight preference for the following unit
            if d > max_gap:
                continue
            if best_d is None or d < best_d:
                best, best_d = uid, d
        if best:
            changed[best].append(ln)
            return True
        return False

    for cid, cl in class_lines.items():
        cname = graph.units[cid].qualname
        members = [uid for uid in changed if graph.units[uid].class_name == cname and graph.units[uid].file == file]
        rest = [ln for ln in cl if not (members and try_attach(ln, members))]
        if rest:
            changed.setdefault(cid, []).extend(rest)
    file_units = [uid for uid in changed if graph.units[uid].file == file]
    # A long run of module-level lines (a new file's docstring, imports and constants) reads better as its own
    # module step than glued to the first function; a short one (an added import) goes with the code using it.
    runs: list[list[int]] = []
    for ln in loose:
        if runs and ln - runs[-1][-1] <= 3:
            runs[-1].append(ln)
        else:
            runs.append([ln])
    still_loose = []
    for run in runs:
        if len(run) > MODULE_RUN_ALONE:
            still_loose.extend(run)
        else:
            still_loose.extend(ln for ln in run if not (file_units and try_attach(ln, file_units)))
    for uid in changed:
        changed[uid] = sorted(set(changed[uid]))
    return changed, still_loose


# --------------------------------------------------------------------------
# Walk planning
# --------------------------------------------------------------------------

@dataclass
class PlannedStep:
    id: str
    index: int
    title: str
    file: str
    start: int
    end: int
    unit_id: Optional[str] = None
    entrypoint_id: Optional[str] = None
    node_id: Optional[str] = None
    lane: Optional[str] = None
    reason: str = "changed"        # changed | promoted | leftover | module | file
    highlight_lines: list[int] = field(default_factory=list)
    context_unit_ids: list[str] = field(default_factory=list)
    risk: str = "normal"
    note: str = ""


@dataclass
class WalkPlan:
    entrypoints: list[Entrypoint]
    steps: list[PlannedStep]
    nodes: list[FlowNode]
    edges: list[FlowEdge]
    lanes: dict[str, list[str]]                # entrypoint id -> step ids
    leftover_step_ids: list[str]
    context_unit_ids: list[str]
    unreached_units: list[str]


def _risk_of(graph: CodeGraph, uids: Iterable[str], entry: Optional[EntryCandidate]) -> str:
    if entry and entry.kind in ("consumer", "job"):
        return "high"
    if entry and entry.kind == "http_route" and entry.label.split(" ")[0] in ("POST", "PUT", "PATCH", "DELETE"):
        for uid in uids:
            u = graph.units.get(uid)
            if u and any(RISKY_CALL.search(c.name) for c in u.calls):
                return "high"
    for uid in uids:
        u = graph.units.get(uid)
        if u and sum(1 for c in u.calls if RISKY_CALL.search(c.name)) >= 3:
            return "high"
    return "normal"


def plan_walk(graph: CodeGraph, changed: dict[str, list[int]], *,
              loose_lines: Optional[dict[str, list[int]]] = None,
              promoted: Optional[dict[str, tuple[int, str]]] = None,
              ungraphed_files: Optional[dict[str, list[int]]] = None,
              fast: bool = False) -> WalkPlan:
    """Plan the walk.

    ``changed``: unit id -> changed head lines in that unit.
    ``loose_lines``: file -> changed lines outside any unit (module level).
    ``promoted``: unit id -> (reader line, note) for units that read a changed config key.
    ``ungraphed_files``: file -> changed lines, for logic files with no graph (other languages).
    """
    loose_lines = loose_lines or {}
    promoted = promoted or {}
    ungraphed_files = ungraphed_files or {}
    targets = set(changed) | set(promoted)

    # Units that can reach a target (reverse BFS over callers).
    reach: set[str] = set()
    frontier = [t for t in targets if t in graph.units]
    reach.update(frontier)
    while frontier:
        nxt = []
        for uid in frontier:
            for e in graph.callers(uid):
                if e.source not in reach:
                    reach.add(e.source)
                    nxt.append(e.source)
        frontier = nxt

    node_ids: dict[str, str] = {}
    nodes: dict[str, FlowNode] = {}
    edges: list[FlowEdge] = []
    edge_keys: set[tuple[str, str]] = set()

    def node_for(uid: str, kind: str) -> str:
        if uid in node_ids:
            nid = node_ids[uid]
            if kind == "entry":
                nodes[nid].kind = "entry"
            elif kind == "changed" and nodes[nid].kind == "context":
                nodes[nid].kind = "changed"
            return nid
        u = graph.units[uid]
        nid = f"n{len(node_ids) + 1}"
        node_ids[uid] = nid
        nodes[nid] = FlowNode(id=nid, label=u.label, file=u.file, line=u.start, kind=kind)  # type: ignore[arg-type]
        return nid

    def add_edge(a: str, b: str, label: str = "", inferred: bool = False) -> None:
        if (a, b) in edge_keys or a == b:
            return
        edge_keys.add((a, b))
        edges.append(FlowEdge(source=a, target=b, label=label, inferred=inferred))

    topic_nodes: dict[str, str] = {}

    def topic_node(topic: str) -> str:
        if topic not in topic_nodes:
            nid = f"t{len(topic_nodes) + 1}"
            topic_nodes[topic] = nid
            nodes[nid] = FlowNode(id=nid, label=f'queue "{topic}"', kind="data")
        return topic_nodes[topic]

    steps: list[PlannedStep] = []
    stepped: dict[str, str] = {}   # unit id -> step id
    lanes: dict[str, list[str]] = {}
    context_ids: set[str] = set()

    def new_step(uid: str, ep_id: Optional[str], lane: Optional[str], reason: str, risk: str) -> list[PlannedStep]:
        u = graph.units[uid]
        hl = sorted(set(changed.get(uid, [])))
        note = ""
        if uid in promoted:
            ln, note = promoted[uid]
            hl = sorted(set(hl) | {ln})
            if reason == "context":
                reason = "promoted"
        kind = "changed"
        nid = node_for(uid, "entry" if ep_id and any(
            e.unit_id == uid and _ep_id(e) == ep_id for e in graph.entrypoints) else kind)
        made = []
        ustart = min([u.start] + hl)
        uend = max([u.end] + hl)
        spans = [(ustart, uend)]
        if uend - ustart + 1 > MAX_STEP_LINES:
            spans = []
            s = ustart
            while s <= uend:
                spans.append((s, min(uend, s + MAX_STEP_LINES - 1)))
                s += MAX_STEP_LINES
            # keep only parts with highlights, plus the first part for the signature
            spans = [sp for i, sp in enumerate(spans) if i == 0 or any(sp[0] <= h <= sp[1] for h in hl)]
        for i, (a, b) in enumerate(spans):
            sid = f"s{len(steps) + 1}"
            title = u.label if len(spans) == 1 else f"{u.label} (part {i + 1})"
            st = PlannedStep(id=sid, index=len(steps) + 1, title=title, file=u.file, start=a, end=b,
                             unit_id=uid, entrypoint_id=ep_id, node_id=nid, lane=lane, reason=reason,
                             highlight_lines=[h for h in hl if a <= h <= b], risk=risk, note=note)
            steps.append(st)
            made.append(st)
        stepped[uid] = made[0].id
        nodes[nid].step_id = made[0].id
        return made

    entries = []
    for ep in graph.entrypoints:
        if ep.unit_id in reach:
            entries.append(ep)
    seen_ep: set[str] = set()
    uniq = []
    for ep in entries:
        k = _ep_id(ep)
        if k not in seen_ep:
            seen_ep.add(k)
            uniq.append(ep)
    entries = uniq

    def lane_units(start: str) -> set[str]:
        out, stack = set(), [start]
        while stack:
            x = stack.pop()
            if x in out:
                continue
            out.add(x)
            stack.extend(e.target for e in graph.callees(x) if e.target in reach)
        return out

    entries.sort(key=lambda ep: (0 if _risk_of(graph, lane_units(ep.unit_id), ep) == "high" else 1,
                                 ep.file, ep.line))
    entry_models: list[Entrypoint] = []

    for ep in entries:
        ep_id = _ep_id(ep)
        units_in_lane = lane_units(ep.unit_id)
        risk = _risk_of(graph, units_in_lane, ep)
        entry_models.append(Entrypoint(id=ep_id, kind=ep.kind, label=ep.label, file=ep.file, line=ep.line,  # type: ignore[arg-type]
                                       framework=ep.framework, input_shape=ep.input_shape,
                                       shape_source=ep.shape_source))
        lane_steps: list[str] = []
        visited: set[str] = set()
        entry_nid = node_for(ep.unit_id, "entry")
        nodes[entry_nid].label = ep.label

        def dfs(uid: str, parent_nid: Optional[str], via: Optional[Edge]) -> None:
            if uid in visited:
                if parent_nid and uid in node_ids:
                    add_edge(parent_nid, node_ids[uid], via.label if via else "", bool(via and via.inferred))
                return
            visited.add(uid)
            is_target = uid in targets
            if uid == ep.unit_id:
                nid = entry_nid
            else:
                nid = node_for(uid, "changed" if is_target else "context")
            if parent_nid:
                if via and via.via_topic:
                    tn = topic_node(via.via_topic)
                    add_edge(parent_nid, tn, "publish")
                    add_edge(tn, nid, "delivers (inferred)", True)
                else:
                    add_edge(parent_nid, nid, "", bool(via and via.inferred))
            if is_target and uid not in stepped:
                reason = "changed" if uid in changed else "promoted"
                for st in new_step(uid, ep_id, ep_id, reason, risk):
                    lane_steps.append(st.id)
            elif is_target and uid in stepped:
                pass
            elif not is_target:
                context_ids.add(uid)
            for e in graph.callees(uid):
                if e.target in reach:
                    dfs(e.target, nid, e)
        dfs(ep.unit_id, None, None)
        lanes[ep_id] = lane_steps

    # Leftover: targets no walk reached.
    leftover: list[str] = []
    unreached: list[str] = []
    for uid in sorted(targets, key=lambda x: (graph.units[x].file, graph.units[x].start) if x in graph.units else ("", 0)):
        if uid in stepped or uid not in graph.units:
            continue
        unreached.append(uid)
        reason = "leftover" if uid in changed else "promoted"
        for st in new_step(uid, None, None, reason, "normal"):
            leftover.append(st.id)

    # Module-level changed lines and files without a graph.
    def span_groups(lines: list[int], gap: int = 12) -> list[tuple[int, int]]:
        groups: list[tuple[int, int]] = []
        for ln in sorted(set(lines)):
            if groups and ln - groups[-1][1] <= gap:
                groups[-1] = (groups[-1][0], ln)
            else:
                groups.append((ln, ln))
        return groups

    for file, lines in sorted(loose_lines.items()):
        for a, b in span_groups(lines):
            sid = f"s{len(steps) + 1}"
            uid = f"{file}::<module:{a}>"
            nid = f"m{len(steps) + 1}"
            short = "/".join(file.split("/")[-2:])
            nodes[nid] = FlowNode(id=nid, label=f"{short} (module level)", file=file,
                                  line=a, kind="changed", step_id=sid)
            steps.append(PlannedStep(id=sid, index=len(steps) + 1,
                                     title=f"{file} module level, lines {a} to {b}" if a != b else f"{file} module level, line {a}",
                                     file=file, start=max(1, a - 2), end=b + 2, unit_id=None, node_id=nid,
                                     reason="module", highlight_lines=[l for l in lines if a <= l <= b]))
            leftover.append(sid)
    for file, lines in sorted(ungraphed_files.items()):
        for a, b in span_groups(lines, gap=25):
            sid = f"s{len(steps) + 1}"
            nid = f"f{len(steps) + 1}"
            s0, e0 = max(1, a - 5), b + 5
            nodes[nid] = FlowNode(id=nid, label=f"{file.rsplit('/', 1)[-1]} lines {a} to {b}", file=file,
                                  line=a, kind="changed", step_id=sid)
            steps.append(PlannedStep(id=sid, index=len(steps) + 1,
                                     title=f"{file} lines {a} to {b}" if a != b else f"{file} line {a}",
                                     file=file, start=s0, end=e0, node_id=nid, reason="file",
                                     highlight_lines=[l for l in lines if a <= l <= b]))
            leftover.append(sid)

    def ctx_ok(uid: str) -> bool:
        u = graph.units.get(uid)
        return bool(u) and classify_path(u.file) in ("logic", "migration")

    # Context: direct callers and callees of stepped units (2 hops on high risk).
    for st in steps:
        if not st.unit_id or st.unit_id not in graph.units:
            continue
        hops = 2 if st.risk == "high" else 1
        ctx: list[str] = []
        frontier = [st.unit_id]
        for _ in range(hops):
            nxt = []
            for uid in frontier:
                for e in graph.callees(uid):
                    if e.target not in targets and e.target not in ctx and ctx_ok(e.target) \
                            and (e.confidence != "inferred" or e.via_topic):
                        ctx.append(e.target)
                        nxt.append(e.target)
                for e in graph.callers(uid):
                    if e.source not in targets and e.source not in ctx and ctx_ok(e.source) \
                            and e.confidence != "inferred":
                        ctx.append(e.source)
                        nxt.append(e.source)
            frontier = nxt
        st.context_unit_ids = ctx[:12]
        context_ids.update(st.context_unit_ids)
        if not fast:
            src_nid = st.node_id
            for e in graph.callees(st.unit_id):
                if e.target in st.context_unit_ids and src_nid:
                    tn = node_for(e.target, "context")
                    if e.via_topic:
                        tp = topic_node(e.via_topic)
                        add_edge(src_nid, tp, "publish")
                        add_edge(tp, tn, "delivers (inferred)", True)
                    else:
                        add_edge(src_nid, tn, "", e.inferred)

    # Re-number in final order (lanes first, then leftovers) is already the creation order.
    return WalkPlan(entrypoints=entry_models, steps=steps, nodes=list(nodes.values()), edges=edges,
                    lanes=lanes, leftover_step_ids=leftover, context_unit_ids=sorted(context_ids),
                    unreached_units=unreached)


def _ep_id(ep: EntryCandidate) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", ep.label.lower()).strip("-")[:40] or "entry"
    return f"ep-{slug}"
