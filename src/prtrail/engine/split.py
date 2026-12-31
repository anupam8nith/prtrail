"""Size and split notice: when a PR is past what people review well in one sitting, propose a reading split.

Thresholds come from review research: defect finding drops past 200 to 400 lines per sitting
(SmartBear and Cisco), and comment usefulness drops past about 20 files (Microsoft). The split follows
the walk plan's entrypoint lanes, so each sitting reads one flow from where it starts. Computed
locally from the plan or a stored review, with no model call and no extra cost.
"""

from __future__ import annotations

import math
from typing import Any, Iterable, Optional

from ..models import SizeNotice, Sitting

LINES_PER_SITTING = 400
MAX_LOGIC_FILES = 20
STACK_LINES = 20_000
MAX_LISTED = 6

WHY_LINES = ("Reviews catch the most defects at 200 to 400 lines per sitting (SmartBear and Cisco); past that, "
             "attention drops.")
WHY_FILES = "Past about 20 files, reviewers leave fewer useful comments (Microsoft research)."
WHY_STACK = ("Above 20,000 changed logic lines no single review holds the whole change; stacked PRs let each "
             "part get a real review.")

Lane = tuple[str, str, int]   # (lane id, label, raw changed-line count)


def over_threshold(logic_lines: int, logic_files: int) -> bool:
    return logic_lines > LINES_PER_SITTING or logic_files > MAX_LOGIC_FILES


def lanes_from_plan(plan: Any) -> list[Lane]:
    """Entrypoint lanes in walk order, then the leftover pass, from a ``WalkPlan``."""
    steps = [{"entrypoint_id": s.entrypoint_id, "file": s.file, "highlight_lines": s.highlight_lines}
             for s in plan.steps]
    eps = [{"id": e.id, "label": e.label} for e in plan.entrypoints]
    return _lanes(eps, steps)


def lanes_from_state(state: dict) -> list[Lane]:
    """The same lanes from a stored review (its entrypoints and steps)."""
    return _lanes(state.get("entrypoints") or [], state.get("steps") or [])


def lanes_from_files(rows: Iterable[tuple[str, int]]) -> list[Lane]:
    """A fallback when no walk plan can be built: group changed logic files by folder."""
    groups: dict[str, int] = {}
    for path, n in rows:
        parts = path.split("/")
        key = "/".join(parts[:2]) if len(parts) > 2 else (parts[0] if len(parts) > 1 else "(top level)")
        groups[key] = groups.get(key, 0) + int(n)
    return [(f"dir:{k}", k, v) for k, v in groups.items() if v > 0]


def _lanes(entrypoints: list[dict], steps: list[dict]) -> list[Lane]:
    seen: dict[str, set[tuple[str, int]]] = {}
    for st in steps:
        lane = st.get("entrypoint_id") or "leftover"
        bucket = seen.setdefault(lane, set())
        for ln in st.get("highlight_lines") or []:
            bucket.add((st.get("file", ""), int(ln)))
    labels = {e.get("id"): e.get("label") or e.get("id") for e in entrypoints}
    order = [e.get("id") for e in entrypoints if e.get("id") in seen]
    order += [k for k in seen if k not in order and k != "leftover"]
    out: list[Lane] = [(k, str(labels.get(k) or k), len(seen[k])) for k in order]
    if "leftover" in seen:
        out.append(("leftover", "leftover", len(seen["leftover"])))
    return [ln for ln in out if ln[2] > 0]


def _scale(lanes: list[Lane], total: int) -> list[Lane]:
    """Scale raw counts so they add up to the PR's changed logic lines (which also count removed lines)."""
    raw = sum(n for _, _, n in lanes)
    if not raw or not total:
        return lanes
    scaled = [(i, lab, max(1, round(n * total / raw))) for i, lab, n in lanes]
    drift = total - sum(n for _, _, n in scaled)
    if scaled and drift:
        k = max(range(len(scaled)), key=lambda j: scaled[j][2])
        i, lab, n = scaled[k]
        scaled[k] = (i, lab, max(1, n + drift))
    return scaled


def _join(labels: list[str]) -> str:
    if len(labels) <= 3:
        return ", ".join(labels)
    return ", ".join(labels[:3]) + f" and {len(labels) - 3} more"


def _sittings(lanes: list[Lane]) -> list[Sitting]:
    """Pack lanes into sittings of about 400 lines, in reading order.

    Neighbouring small lanes share a sitting; a lane bigger than a sitting is read in parts, in call
    order. The leftover pass is always its own sitting, since its code shares no entrypoint.
    """
    out: list[Sitting] = []
    cur: list[Lane] = []

    def flush() -> None:
        if cur:
            out.append(Sitting(label=_join([lab for _, lab, _ in cur]), lines=sum(n for _, _, n in cur),
                               lanes=[i for i, _, _ in cur]))
            cur.clear()

    for lane in lanes:
        lid, label, n = lane
        if n > LINES_PER_SITTING:
            flush()
            parts = math.ceil(n / LINES_PER_SITTING)
            for k in range(parts):
                size = n // parts + (1 if k < n % parts else 0)
                out.append(Sitting(label=f"{label}, part {k + 1} of {parts}", lines=size, lanes=[lid]))
            continue
        if lid == "leftover":
            flush()
            out.append(Sitting(label=label, lines=n, lanes=[lid]))
            continue
        if cur and sum(x[2] for x in cur) + n > LINES_PER_SITTING:
            flush()
        cur.append(lane)
    flush()
    return out


def _listing(items: list[tuple[str, int]]) -> str:
    shown = [f"{i}) {lab} ({n:,} lines)" for i, (lab, n) in enumerate(items[:MAX_LISTED], 1)]
    more = len(items) - MAX_LISTED
    text = ", ".join(shown)
    if more > 0:
        text += f", and {more} more"
    return text


def size_notice(logic_lines: int, logic_files: int, lanes: list[Lane]) -> Optional[SizeNotice]:
    """The notice for a PR of this size, or None when it fits one sitting."""
    if not over_threshold(logic_lines, logic_files):
        return None
    n = SizeNotice(logic_lines=logic_lines, logic_files=logic_files,
                   over_lines=logic_lines > LINES_PER_SITTING, over_files=logic_files > MAX_LOGIC_FILES,
                   stacked=logic_lines > STACK_LINES)
    n.headline = (f"{logic_lines:,} changed logic line{'s' if logic_lines != 1 else ''} in {logic_files} "
                  f"file{'s' if logic_files != 1 else ''}")
    n.why = WHY_STACK if n.stacked else WHY_LINES if n.over_lines else WHY_FILES
    lanes = _scale(lanes, logic_lines)
    if n.stacked:
        n.sittings = [Sitting(label=lab, lines=c, lanes=[i]) for i, lab, c in lanes]
        if len(lanes) >= 2:
            n.proposal = "Split it into stacked PRs by lane: " + _listing([(lab, c) for _, lab, c in lanes]) + "."
        return n
    n.sittings = _sittings(lanes)
    if len(n.sittings) >= 2:
        n.proposal = (f"Read in {len(n.sittings)} sittings: "
                      + _listing([(s.label, s.lines) for s in n.sittings]) + ".")
    return n


def notice_for_plan(plan: Any, logic_lines: int, logic_files: int) -> Optional[SizeNotice]:
    if not over_threshold(logic_lines, logic_files):
        return None
    return size_notice(logic_lines, logic_files, lanes_from_plan(plan))


def notice_for_state(state: dict) -> Optional[SizeNotice]:
    """For a stored review that has no notice yet: the PR's changed logic lines from its files list."""
    files = [f for f in state.get("files") or [] if f.get("kind") == "logic"]
    lines = sum(int(f.get("additions") or 0) + int(f.get("deletions") or 0) for f in files)
    return size_notice(lines, len(files), lanes_from_state(state)) if over_threshold(lines, len(files)) else None


def notice_for_target(target: Any, counts: Optional[dict] = None) -> Optional[SizeNotice]:
    """For ``prtrail estimate``: build the walk plan locally (only when the PR is over the thresholds).

    Falls back to a split by folder when the plan can't be built.
    """
    from .diff import load_diff
    from .gitutil import CodeSource
    from .triage import triage

    head = CodeSource(repo_path=target.repo_path, sha=target.head_sha)
    diffs = load_diff(target.repo_path, target.base_sha, target.head_sha)
    tri = triage(diffs, read_head=head.read, read_base=lambda p: None, grep_code=None)
    lines, files = tri.logic_lines, len(tri.logic_files)
    if not over_threshold(lines, files):
        return None
    try:
        from pathlib import Path

        from .pipeline import index_and_plan
        from .rules import load_rule_packs

        rules = load_rule_packs([Path(target.repo_path) / ".prtrail" / "rules"])
        lanes = lanes_from_plan(index_and_plan(head, tri, rules).plan)
    except Exception:
        lanes = []
    if not lanes:
        lanes = lanes_from_files((f.path, f.diff.additions + f.diff.deletions) for f in tri.logic_files)
    return size_notice(lines, files, lanes)


def format_notice(n: Optional[SizeNotice], indent: str = "  ") -> list[str]:
    """Lines for the terminal estimate."""
    if n is None:
        return []
    out = [f"{indent}Size            {n.headline}. {n.why}"]
    if n.proposal:
        out.append(f"{indent}                {n.proposal}")
    return out
