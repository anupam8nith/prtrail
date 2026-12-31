"""Coverage, computed from the tool log and finished steps, never from what the model says.

A changed logic line counts as reviewed only if the lines were loaded into a
model call for a step (the step prompt or a read_file call during that step)
and that step finished with a parsed report. Tests count once their changed
lines were loaded into the checklist call. Config is counted as keys diffed and
lines summarised; lockfiles as dependency changes listed; generated files are
shown as skipped.
"""

from __future__ import annotations

from typing import Optional

from ..models import Coverage, CoverageGap, CoverageRow
from .llm import ToolLog
from .triage import TriageResult


def _ranges(lines: list[int]) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    for ln in sorted(set(lines)):
        if out and ln == out[-1][1] + 1:
            out[-1] = (out[-1][0], ln)
        else:
            out.append((ln, ln))
    return out


def counted_lines(tf, read_head) -> list[int]:
    """Changed head lines of a file that count toward coverage (blank lines are not counted)."""
    head = (read_head(tf.path) or "").splitlines() if tf.diff.change != "deleted" else []
    out = []
    for ln in tf.diff.added_lines:
        if 1 <= ln <= len(head) and not head[ln - 1].strip():
            continue
        out.append(ln)
    for ln in tf.diff.removed_anchors:
        out.append(-ln)  # negative marks a deletion anchored at this head line
    return out


def compute_coverage(triage: TriageResult, log: ToolLog, finished_steps: dict[str, dict], read_head, *,
                     gap_reasons: Optional[dict[str, str]] = None, threshold: float = 0.9,
                     context_units: int = 0, context_lines: int = 0, tests_phase: str = "checks") -> Coverage:
    """``finished_steps``: step id -> {"file", "start_line", "end_line"} for steps whose report parsed."""
    gap_reasons = gap_reasons or {}
    by_file: dict[str, list[tuple[str, int, int]]] = {}
    for sid, s in finished_steps.items():
        by_file.setdefault(s["file"], []).append((sid, s["start_line"], s["end_line"]))

    def reviewed(path: str, line: int) -> bool:
        for sid, a, b in by_file.get(path, []):
            if a <= line <= b and log.loaded(path, line, step_id=sid):
                return True
        return False

    gaps: list[CoverageGap] = []
    logic_total = logic_done = 0
    lf_total = lf_done = 0
    for tf in triage.logic_files:
        lines = counted_lines(tf, read_head)
        if tf.diff.change == "deleted":
            # whole-file deletion: reviewed when the file's removal was looked at by any step or check
            total = len(tf.diff.removed_lines)
            done = total if any(e.detail == f"deleted:{tf.path}" for e in log.entries) else 0
            logic_total += total
            logic_done += done
            lf_total += 1
            lf_done += 1 if done == total else 0
            if done < total:
                gaps.append(CoverageGap(path=tf.path, lines=f"whole file ({total} lines removed)", count=total,
                                        reason=gap_reasons.get(tf.path, "deleted file not checked")))
            continue
        missed = []
        done = 0
        for ln in lines:
            if reviewed(tf.path, abs(ln)):
                done += 1
            else:
                missed.append(abs(ln))
        logic_total += len(lines)
        logic_done += done
        lf_total += 1
        if not missed:
            lf_done += 1
        for a, b in _ranges(missed):
            cnt = sum(1 for m in missed if a <= m <= b)
            gaps.append(CoverageGap(path=tf.path, lines=f"{a} to {b}" if a != b else str(a), count=cnt,
                                    reason=gap_reasons.get(f"{tf.path}:{a}") or gap_reasons.get(tf.path)
                                    or "not loaded by a finished step"))

    rows = [CoverageRow(kind="Core logic", files_done=lf_done, files_total=lf_total, lines_done=logic_done,
                        lines_total=logic_total, how="walked and checked")]
    tests = triage.of_kind("test")
    if tests:
        tf_done = tl_done = tl_total = 0
        for tf in tests:
            lines = [abs(x) for x in counted_lines(tf, read_head)]
            d = sum(1 for ln in lines if log.loaded(tf.path, ln, phases={tests_phase}))
            tl_total += len(lines)
            tl_done += d
            tf_done += 1 if lines and d == len(lines) else 0
        rows.append(CoverageRow(kind="Tests", files_done=tf_done, files_total=len(tests), lines_done=tl_done,
                                lines_total=tl_total, how="checked against the logic"))
    cfg = triage.of_kind("config")
    if cfg:
        lines = sum(f.diff.additions + f.diff.deletions for f in cfg)
        keys = sum(f.config_diff.count for f in cfg if f.config_diff)
        walked = sum(len(f.promoted) for f in cfg)
        rows.append(CoverageRow(kind="Config and data", files_done=len(cfg), files_total=len(cfg), lines_done=lines,
                                lines_total=lines, how=f"summarised; {keys} keys diffed; {walked} keys walked"))
    locks = triage.of_kind("lockfile")
    if locks:
        deps = sum(len(f.deps) for f in locks)
        majors = sum(1 for f in locks for d in f.deps if d.major_bump)
        rows.append(CoverageRow(kind="Lockfiles", files_done=len(locks), files_total=len(locks), lines_done=deps,
                                lines_total=deps, how=f"dependency changes listed, {majors} major bumps"))
    gen = triage.of_kind("generated")
    if gen:
        lines = sum(f.diff.additions + f.diff.deletions for f in gen)
        rows.append(CoverageRow(kind="Generated, vendored", files_done=0, files_total=len(gen), lines_done=0,
                                lines_total=lines, how="counted, not read"))
    docs = triage.of_kind("docs")
    if docs:
        lines = sum(f.diff.additions + f.diff.deletions for f in docs)
        rows.append(CoverageRow(kind="Docs", files_done=0, files_total=len(docs), lines_done=0, lines_total=lines,
                                how="listed, not reviewed"))
    if context_units:
        rows.append(CoverageRow(kind="Untouched context", files_done=context_units, files_total=context_units,
                                lines_done=context_lines, lines_total=context_lines,
                                how=f"{context_units} units, {context_lines} lines read"))
    return Coverage(logic_lines_done=logic_done, logic_lines_total=logic_total, logic_files_done=lf_done,
                    logic_files_total=lf_total, threshold=threshold, rows=rows, gaps=gaps,
                    context_units=context_units, context_lines=context_lines)
