"""Export a stored review as a readable Markdown report or as JSON."""

from __future__ import annotations

import json
from typing import Any, Optional

from . import __version__
from .models import FEEDBACK_NAMES

BOX_NAMES = {
    "intent": "Intent",
    "finding": "Finding",
    "better_way": "Better way",
    "unknown": "Unknown",
    "evidence": "Evidence",
}


def _pct(done: int, total: int) -> str:
    if not total:
        return "n/a"
    return f"{round(100 * done / total)}%"


def _score_line(name: str, score: dict) -> str:
    val = score.get("value")
    if val is None:
        return f"- **{name}:** not scored"
    text = f"- **{name}:** {val}/100"
    if score.get("cap") is not None:
        text += f" (capped at {score['cap']}: {score.get('cap_reason', '')})"
    if score.get("range_note"):
        text += f", {score['range_note']}"
    if score.get("summary"):
        text += f". {score['summary']}"
    return text


BLOCKER_SEVERITIES = ("critical", "high", "medium")


def is_blocker(f: dict) -> bool:
    """A confirmed critical, high or medium finding: the ones the verdict rests on."""
    return f.get("status") == "confirmed" and f.get("severity") in BLOCKER_SEVERITIES


def blockers_view(state: dict) -> tuple[dict, int]:
    """A copy of ``state`` with only blocker findings (and their step boxes), and how many were hidden."""
    import copy

    out = copy.deepcopy(state)
    findings = out.get("findings") or []
    keep = [f for f in findings if is_blocker(f)]
    hidden = sum(1 for f in findings if f.get("status") in ("confirmed", "potential", "disputed") and not is_blocker(f))
    kept_ids = {f.get("id") for f in keep}
    dropped = {f.get("id") for f in findings} - kept_ids
    out["findings"] = keep
    for st in out.get("steps") or []:
        st["boxes"] = [b for b in st.get("boxes") or [] if not b.get("finding_id") or b["finding_id"] not in dropped]
    return out, hidden


def export_json(state: dict) -> str:
    return json.dumps(state, indent=2)


def export_markdown(state: dict, hidden: Optional[int] = None) -> str:
    """``hidden`` is set for a blockers-only export: how many shown findings were left out."""
    pr = state.get("pr") or {}
    run = state.get("run") or {}
    verdict = state.get("verdict") or {}
    scores = state.get("scores") or {}
    story = state.get("story") or {}
    cov = state.get("coverage") or {}
    cost = state.get("cost") or {}
    out: list[str] = []

    num = f" #{pr.get('number')}" if pr.get("number") is not None else ""
    out.append(f"# Review: {pr.get('repo', '')}{num}: {pr.get('title', '')}")
    meta = []
    if pr.get("url"):
        meta.append(pr["url"])
    if pr.get("author"):
        meta.append(f"by {pr['author']}")
    if pr.get("base_sha") or pr.get("head_sha"):
        meta.append(f"base {pr.get('base_sha', '')[:7]}, head {pr.get('head_sha', '')[:7]}")
    if run.get("model"):
        meta.append(f"run {run.get('id', 'A')} with {run['model']} ({run.get('effort', '')} effort)")
    if meta:
        out.append(" · ".join(meta))

    out += ["", "## Verdict", ""]
    label = verdict.get("label", "Pending")
    prov = " (provisional)" if verdict.get("provisional") else ""
    out.append(f"**{label}**{prov}")
    if verdict.get("rule"):
        out.append(f"Rule: {verdict['rule']}")
    if verdict.get("waiting_on"):
        out.append("Waiting on: " + ", ".join(verdict["waiting_on"]))
    if verdict.get("previous"):
        out.append(f"Changed from {verdict['previous']}: {verdict.get('change_reason', '')}")
    out.append("")
    out.append(_score_line("Implementation", scores.get("implementation") or {}))
    out.append(_score_line("Simplicity", scores.get("simplicity") or {}))

    goals = pr.get("goals") or []
    if goals:
        out += ["", "### Goals", ""]
        for g in goals:
            reason = f": {g['reason']}" if g.get("reason") else ""
            out.append(f"- {g.get('text', '')} ({g.get('status', 'pending')}){reason}")

    if any(story.get(k) for k in ("headline", "before", "after", "example", "watch")):
        out += ["", "## The story", ""]
        if story.get("headline"):
            out.append(f"**{story['headline']}**")
            out.append("")
        if story.get("before"):
            out.append(f"Before: {story['before']}")
            out.append("")
        if story.get("after"):
            out.append(f"After: {story['after']}")
            out.append("")
        if story.get("example"):
            out += ["Example:", "", "```", story["example"].rstrip(), "```", ""]
        if story.get("watch"):
            out.append(f"What to watch: {story['watch']}")

    eps = state.get("entrypoints") or []
    if eps:
        out += ["", "## Entrypoints", ""]
        for ep in eps:
            out.append(f"- **{ep.get('label', '')}** at `{ep.get('file', '')}:{ep.get('line', '')}`"
                       + (f" ({ep['framework']})" if ep.get("framework") else ""))
            if ep.get("input_shape"):
                src = f" from {ep['shape_source']}" if ep.get("shape_source") else ""
                out += ["", f"  Request shape{src}:", "", "  ```", *("  " + ln for ln in ep["input_shape"].splitlines()), "  ```"]

    steps = state.get("steps") or []
    if steps:
        out += ["", "## Walk, in call order", ""]
        for st in steps:
            draft = " (draft, still being checked)" if st.get("status") == "draft" else ""
            out.append(f"### Step {st.get('index')}: {st.get('title', '')}{draft}")
            out.append(f"`{st.get('file', '')}` lines {st.get('start_line')} to {st.get('end_line')}")
            out.append("")
            if st.get("code"):
                out += ["```", st["code"].rstrip("\n"), "```", ""]
            if st.get("narration"):
                out.append(st["narration"])
                out.append("")
            for box in st.get("boxes") or []:
                name = BOX_NAMES.get(box.get("kind", ""), box.get("kind", ""))
                title = box.get("title") or name
                if not title.lower().startswith(name.lower()):
                    title = f"{name}: {title}"
                body = (box.get("body") or "").strip().replace("\n", "\n> ")
                out.append(f"> **{title}**")
                if body:
                    out.append(f"> {body}")
                out.append("")

    findings = state.get("findings") or []
    shown = [f for f in findings if f.get("status") not in ("demoted", "draft")]
    demoted = [f for f in findings if f.get("status") == "demoted"]
    if hidden is not None:
        out += ["", f"## Blockers ({len(shown)})", "",
                f"Blockers only: confirmed critical, high and medium findings. {hidden} other finding"
                f"{'s' if hidden != 1 else ''} (potential, disputed or low) left out; export without "
                "--blockers-only to see them.", ""]
    else:
        out += ["", f"## Findings ({len(shown)})", ""]
    if not shown:
        out.append("No blockers." if hidden is not None else "No findings shown.")
    for f in sorted(shown, key=lambda f: f.get("n") or 999):
        where = f"`{f.get('file', '')}:{f.get('line')}`" if f.get("line") else f"`{f.get('file', '')}` (unanchored)"
        out.append(f"### {f.get('n', '')}. {f.get('title', '')}")
        out.append(f"{f.get('severity', '')}, {f.get('status', '')}, {f.get('band', '')} confidence, {f.get('area', '')} · {where}")
        out.append("")
        if f.get("quote"):
            out += ["```", f["quote"].rstrip("\n"), "```", ""]
        if f.get("chain"):
            out.append(f"Why: {f['chain']}")
        if f.get("evidence"):
            out.append("Evidence: " + "; ".join(f["evidence"]))
        if f.get("disprove_by"):
            out.append(f"Would be disproved by: {f['disprove_by']}")
        if f.get("better_way"):
            out.append(f"Better way: {f['better_way']}")
        if f.get("assumption"):
            out.append(f"Assumption: {f['assumption']}")
        if f.get("disputed_reason"):
            out.append(f"Disputed by you: {f['disputed_reason']}")
        fb = f.get("feedback") or {}
        if fb.get("label"):
            name = FEEDBACK_NAMES.get(fb["label"], fb["label"])
            out.append(f"Your feedback: {name}" + (f" ({fb['note']})" if fb.get("note") else ""))
        out.append("")

    if demoted:
        out += ["## Demoted findings", ""]
        for f in demoted:
            out.append(f"- ~~{f.get('title', '')}~~ ({f.get('severity', '')}): {f.get('demoted_reason', '')}")
        out.append("")

    for p in state.get("github_posts") or []:
        out.append(f"Draft review posted to GitHub on {str(p.get('at', ''))[:10]} with {p.get('comments', 0)} "
                   f"comments: {p.get('html_url', '')}")
        out.append("")

    out += ["## Coverage", ""]
    done, total = cov.get("logic_lines_done", 0), cov.get("logic_lines_total", 0)
    out.append(f"Changed logic reviewed: **{_pct(done, total)}** ({done}/{total} lines, "
               f"{cov.get('logic_files_done', 0)}/{cov.get('logic_files_total', 0)} files; "
               f"verdict needs {round(100 * float(cov.get('threshold', 0.9)))}%)")
    rows = cov.get("rows") or []
    if rows:
        out += ["", "| Kind | Files | Lines | How |", "|---|---|---|---|"]
        for r in rows:
            out.append(f"| {r.get('kind', '')} | {r.get('files_done', 0)}/{r.get('files_total', 0)} "
                       f"({_pct(r.get('files_done', 0), r.get('files_total', 0))}) | "
                       f"{r.get('lines_done', 0)}/{r.get('lines_total', 0)} "
                       f"({_pct(r.get('lines_done', 0), r.get('lines_total', 0))}) | {r.get('how', '')} |")
    for g in cov.get("gaps") or []:
        out.append(f"\nNot reviewed: `{g.get('path', '')}` lines {g.get('lines', '')} ({g.get('count', 0)} lines). {g.get('reason', '')}")
    size = state.get("size") or {}
    if size.get("headline"):
        out += ["", f"Size: {size['headline']}. {size.get('why', '')}"]
        if size.get("proposal"):
            out.append(size["proposal"])

    unknowns = state.get("unknowns") or []
    questions = state.get("questions") or []
    if unknowns or questions:
        out += ["", "## Questions and unknowns", ""]
        for q in questions:
            ans = f" Answer ({q.get('answered_by') or 'you'}): {q['answer']}" if q.get("answer") else ""
            out.append(f"- **{q.get('text', '')}** ({q.get('status', 'open')}).{ans}")
            if q.get("status") != "answered" and q.get("assumption"):
                out.append(f"  Assumed: {q['assumption']}")
        for u in unknowns:
            out.append(f"- **{u.get('question', '')}** ({u.get('status', '')})")
            if u.get("answer"):
                out.append(f"  Answer: {u['answer']}")
            if u.get("why_unknown"):
                out.append(f"  Why unknown: {u['why_unknown']}")
            if u.get("assumed"):
                out.append(f"  Assumed: {u['assumed']}")
            if u.get("impact"):
                out.append(f"  Impact if wrong: {u['impact']}")
            if u.get("sources"):
                out.append(f"  Sources searched: {', '.join(u['sources'])}")

    from .compare import markdown_section
    second = markdown_section(state)
    if second:
        out += [""] + second

    out += ["", "## Cost", ""]
    out.append(f"${float(cost.get('usd', 0.0)):.2f}, {cost.get('tokens_in', 0):,} tokens in, "
               f"{cost.get('tokens_out', 0):,} out, {cost.get('cache_read', 0):,} cache reads, "
               f"{float(cost.get('seconds', 0.0)):.0f} s")
    phases = cost.get("by_phase") or []
    if phases:
        out += ["", "| Phase | Model | USD | Tokens in | Tokens out | Seconds |", "|---|---|---|---|---|---|"]
        for p in phases:
            out.append(f"| {p.get('phase', '')} | {p.get('model', '')} | {float(p.get('usd', 0)):.3f} | "
                       f"{p.get('tokens_in', 0):,} | {p.get('tokens_out', 0):,} | {float(p.get('seconds', 0)):.0f} |")

    out += ["", f"Generated by prtrail {__version__}, review {state.get('id', '')} run {run.get('id', 'A')}, rubric v1."]
    return "\n".join(out) + "\n"


def export(state: dict, fmt: str = "md", blockers_only: bool = False) -> str:
    hidden: Optional[int] = None
    if blockers_only:
        state, hidden = blockers_view(state)
        state["blockers_only"] = {"hidden": hidden}
    if fmt == "json":
        return export_json(state)
    return export_markdown(state, hidden)


def as_dict(state: Any) -> dict:
    return state.model_dump(mode="json") if hasattr(state, "model_dump") else dict(state)
