"""Show a stored second opinion (``state["compare"]``) as plain text for the terminal, or as Markdown for export.

The numbers come from the session only: run A at the top level, run B under ``other_runs.B``, and the
reconciliation in ``compare`` (see ``engine/rerun.py`` and ``engine/reconcile.py``). Nothing here calls a model.
"""

from __future__ import annotations

import re
from typing import Optional

GROUPS = ("both", "settled", "only_a", "only_b")


def short_model(model: str) -> str:
    """claude-opus-5-6 -> Opus 5.6, gpt-6.2-sol -> GPT-6.2 Sol"""
    g = re.fullmatch(r"gpt-([\d.]+)(?:-(\w+))?", model or "")
    if g:
        return f"GPT-{g.group(1)}" + (f" {g.group(2).capitalize()}" if g.group(2) else "")
    m = (model or "").removeprefix("claude-")
    parts = m.split("-")
    if not parts or not parts[0]:
        return model or "?"
    nums = [p for p in parts[1:] if p.isdigit()]
    return parts[0].capitalize() + (" " + ".".join(nums) if nums else "")


def run_label(cmp_: dict, run_id: str) -> str:
    """How a run is named in group titles: its model, or model and effort when both runs use the same model."""
    runs = {r.get("id"): r for r in cmp_.get("runs") or []}
    r = runs.get(run_id) or {}
    other = next((x for k, x in runs.items() if k != run_id), {})
    name = short_model(r.get("model", ""))
    if r.get("model") and r.get("model") == other.get("model"):
        name += f", {r.get('effort', '')} effort"
    return name


def group_title(cmp_: dict, group: str) -> str:
    a, b = cmp_.get("a", "A"), cmp_.get("b", "B")
    return {"both": "Both found", "settled": "Settled by a cross-check",
            "only_a": f"Only {run_label(cmp_, a)} (run {a})", "only_b": f"Only {run_label(cmp_, b)} (run {b})"}[group]


def agreement_line(cmp_: dict) -> str:
    c = cmp_.get("counts") or {}
    total = sum(int(v) for v in c.values())
    if not total:
        return "Neither run found anything to show, so there is nothing to disagree on."
    both, settled = int(c.get("both", 0)), int(c.get("settled", 0))
    open_ = int(c.get("only_a", 0)) + int(c.get("only_b", 0))
    return (f"The runs agreed on {both} of {total} finding{'s' if total != 1 else ''}; {settled} "
            f"disagreement{'s were' if settled != 1 else ' was'} settled by a cross-check and {open_} "
            f"{'remain' if open_ != 1 else 'remains'} open.")


def _secs(s: float) -> str:
    s = float(s or 0)
    return f"{s:.0f} s" if s < 90 else f"{s / 60:.0f} min"


def _cell(r: dict, key: str) -> str:
    if key == "model":
        return f"{r.get('model', '')}, {r.get('effort', '')}" + (" via Claude Code" if r.get("backend") == "claude-code" else " via Codex" if r.get("backend") == "codex" else "")
    if key == "verdict":
        v = r.get("verdict") or {}
        return str(v.get("label", "Pending")) + (" (provisional)" if v.get("provisional") else "")
    if key in ("implementation", "simplicity"):
        return "not scored" if r.get(key) is None else str(r.get(key))
    if key == "coverage":
        t = int(r.get("logic_lines_total") or 0)
        d = int(r.get("logic_lines_done") or 0)
        return f"{round(100 * d / t)}% ({d}/{t})" if t else "n/a"
    if key == "findings":
        return str(r.get("shown", 0))
    if key == "cost":
        return f"${float(r.get('usd') or 0):.2f}, {_secs(r.get('seconds') or 0)}"
    return ""


ROWS = [("Model", "model"), ("Verdict", "verdict"), ("Implementation", "implementation"),
        ("Simplicity", "simplicity"), ("Logic coverage", "coverage"), ("Findings shown", "findings"),
        ("Cost and time", "cost")]


def _item_line(it: dict) -> str:
    where = f"{it.get('file', '')}:{it['line']}" if it.get("line") else str(it.get("file", ""))
    status = "dropped" if it.get("status") == "demoted" else it.get("status", "")
    return f"{it.get('severity', ''):<8} {it.get('title', '')}  ({where}, {status}, {it.get('band', '')} confidence)"


def format_compare(state: dict) -> str:
    """The terminal view of ``prtrail compare``."""
    cmp_ = state.get("compare") or {}
    pr = state.get("pr") or {}
    head = f"{pr.get('repo', '')}" + (f" #{pr['number']}" if pr.get("number") is not None else "")
    if not cmp_:
        return (f"No second opinion yet for {head}. Run `prtrail rerun {state.get('id', '')}` to review it again "
                f"blind with another model, then compare.")
    if cmp_.get("status") in ("running", "reconciling"):
        b = (state.get("other_runs") or {}).get(cmp_.get("b", "B")) or {}
        phase = (b.get("run") or {}).get("phase", "")
        what = "comparing the runs" if cmp_.get("status") == "reconciling" else f"run B is in the {phase or 'first'} phase"
        return f"The second opinion for {head} is still running: {what}."
    if cmp_.get("status") == "failed":
        return f"The second opinion for {head} did not finish: {cmp_.get('message', '')}"
    runs = cmp_.get("runs") or []
    lines = [f"Second opinion for {head}", ""]
    w = 34
    lines.append(f"{'':<16}" + "".join(f"{'Run ' + str(r.get('id')):<{w}}" for r in runs))
    for name, key in ROWS:
        lines.append(f"{name:<16}" + "".join(f"{_cell(r, key)[:w - 2]:<{w}}" for r in runs))
    v = cmp_.get("verdict") or {}
    lines += ["", f"Reconciled verdict: {v.get('label', 'Pending')}" + (" (provisional)" if v.get("provisional") else "")
              + f". {v.get('rule', '')}", agreement_line(cmp_)]
    for g in GROUPS:
        items = [i for i in cmp_.get("items") or [] if i.get("group") == g]
        if not items:
            continue
        lines += ["", f"{group_title(cmp_, g)} ({len(items)})"]
        for it in items:
            lines.append(f"  {_item_line(it)}")
            if it.get("note"):
                lines.append(f"           {it['note']}")
    changes = cmp_.get("check_changes") or []
    if changes:
        lines += ["", "Score checks answered differently"]
        for c in changes:
            lines.append(f"  {c.get('text', c.get('id'))}: run A {_yn(c.get('a'))}, run B {_yn(c.get('b'))}")
    cost = cmp_.get("cost") or {}
    total = sum(float(r.get("usd") or 0) for r in runs) + float(cost.get("usd") or 0)
    lines += ["", f"Cross-checks cost ${float(cost.get('usd') or 0):.2f}. Both runs and the cross-checks: ${total:.2f}."]
    return "\n".join(lines)


def _yn(v: Optional[bool]) -> str:
    return "yes" if v is True else "no" if v is False else "not checked"


def markdown_section(state: dict) -> list[str]:
    """Lines for the export's "Second opinion" section, or [] when there is none."""
    cmp_ = state.get("compare") or {}
    if not cmp_ or cmp_.get("status") != "done":
        return []
    runs = cmp_.get("runs") or []
    out = ["## Second opinion", "",
           "Run B reviewed the same commits blind, without seeing run A's findings, verdict or notes; then the "
           "two were compared.", "",
           "| | " + " | ".join(f"Run {r.get('id')}" for r in runs) + " |",
           "|---|" + "---|" * len(runs)]
    for name, key in ROWS:
        out.append(f"| {name} | " + " | ".join(_cell(r, key) for r in runs) + " |")
    v = cmp_.get("verdict") or {}
    out += ["", f"**Reconciled verdict: {v.get('label', 'Pending')}.** {v.get('rule', '')}", "", agreement_line(cmp_)]
    for g in GROUPS:
        items = [i for i in cmp_.get("items") or [] if i.get("group") == g]
        if not items:
            continue
        out += ["", f"### {group_title(cmp_, g)} ({len(items)})", ""]
        for it in items:
            where = f"`{it.get('file', '')}:{it['line']}`" if it.get("line") else f"`{it.get('file', '')}`"
            out.append(f"- **{it.get('title', '')}** ({it.get('severity', '')}, {where}). {it.get('note', '')}")
    changes = cmp_.get("check_changes") or []
    if changes:
        out += ["", "### Score checks answered differently", ""]
        for c in changes:
            out.append(f"- {c.get('text', c.get('id'))}: run A {_yn(c.get('a'))}, run B {_yn(c.get('b'))}")
    return out + [""]
