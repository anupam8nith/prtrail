"""Build a fix brief for a coding agent from a stored review.

Built only from the saved state, never by a model, so what the agent reads is
exactly what the review found. The brief asks the agent to verify each finding,
find out why the code was written that way, report back, and change nothing
until the user says yes.
"""

from __future__ import annotations

import json
from typing import Any, Iterable, Optional

from . import __version__

AGENT_HEADERS = {
    "any": "",
    "claude-code": "For Claude Code:",
    "codex": "For Codex:",
    "cursor": "For Cursor:",
}

HOW_TO_WORK = [
    "Verify each finding against the code at the head commit. It may be wrong. Say so if it is, with the evidence.",
    "Before proposing any fix, find out why the code was written this way: git blame and git log for these "
    "lines, the linked PR or issue, nearby comments, and the tests.",
    "Report back to me: agree or disagree, the likely original intent, and one or two fixes with their trade-offs.",
    "Do not change any code until I reply yes.",
]

SHOWN_STATUSES = {"confirmed", "potential", "disputed"}


def _short(sha: str) -> str:
    return (sha or "")[:7]


def select_findings(state: dict, selection: Optional[Iterable[str]] = None,
                    include_demoted: bool = False) -> list[dict]:
    """Pick findings by id ("f1") or display number ("1"). Default: every shown finding."""
    findings = list(state.get("findings") or [])
    allowed = set(SHOWN_STATUSES)
    if include_demoted:
        allowed.add("demoted")
    if selection:
        wanted = [s.strip() for s in selection if str(s).strip()]
        out = []
        for w in wanted:
            for f in findings:
                if f.get("id") == w or str(f.get("n")) == w:
                    if f not in out:
                        out.append(f)
        if include_demoted:
            for f in findings:
                if f.get("status") == "demoted" and f not in out:
                    out.append(f)
        return out
    shown = [f for f in findings if f.get("status") in allowed]
    shown.sort(key=lambda f: (f.get("status") == "demoted", f.get("n") or 999))
    return shown


def _step_for(state: dict, finding: dict) -> Optional[dict]:
    sid = finding.get("step_id")
    for st in state.get("steps") or []:
        if sid and st.get("id") == sid:
            return st
    line = finding.get("line")
    for st in state.get("steps") or []:
        if st.get("file") == finding.get("file") and line and st.get("start_line", 0) <= line <= st.get("end_line", 0):
            return st
    return None


def _where(state: dict, f: dict) -> str:
    path = f.get("file", "")
    line = f.get("line")
    end = f.get("end_line")
    if not f.get("anchored", True) or line is None:
        return f"{path}, not anchored to a line (the quoted code was not found at the head commit)."
    st = _step_for(state, f)
    if st and st.get("file") == path:
        return f"{path} lines {st.get('start_line')} to {st.get('end_line')}, anchored at line {line}."
    if end and end != line:
        return f"{path} lines {line} to {end}."
    return f"{path} line {line}."


def _quote(state: dict, f: dict) -> str:
    q = (f.get("quote") or "").strip("\n")
    if q:
        return q
    st = _step_for(state, f)
    line = f.get("line")
    if not st or not line or not st.get("code"):
        return ""
    lines = st["code"].splitlines()
    start = st.get("start_line", 1)
    end = f.get("end_line") or line
    lo = max(line - 1 - start, 0)
    hi = min(end + 1 - start + 1, len(lines))
    return "\n".join(lines[lo:hi])


def _confidence(f: dict) -> str:
    band = f.get("band") or "medium"
    checks = [c for c in f.get("checks_passed") or [] if c]
    text = f"{band} band"
    if checks:
        text += " (" + ", ".join(checks) + ")"
    return text


def _user_input(state: dict, f: dict) -> list[str]:
    out = []
    for q in state.get("questions") or []:
        if f.get("id") in (q.get("affects") or []):
            if q.get("status") == "answered" and q.get("answer"):
                who = "my AI's answer, passed on by me" if q.get("answered_by") == "your AI" else "my answer"
                out.append(f"{q['answer']} ({who} to the reviewer's question: \"{q.get('text', '')}\")")
            elif q.get("status") == "skipped" and q.get("assumption"):
                out.append(f"I skipped the reviewer's question \"{q.get('text', '')}\"; "
                           f"it assumed: {q['assumption']}")
    if f.get("disputed_reason"):
        out.append(f"I disputed this finding: {f['disputed_reason']}")
    if f.get("assumption"):
        out.append(f"The review assumed: {f['assumption']}")
    return out


def _context(state: dict) -> dict[str, Any]:
    pr = state.get("pr") or {}
    goals = [g.get("text", "") for g in pr.get("goals") or [] if g.get("text")]
    eps = state.get("entrypoints") or []
    ep = eps[0] if eps else None
    return {
        "repo": pr.get("repo", ""),
        "pr": pr.get("number"),
        "title": pr.get("title", ""),
        "url": pr.get("url", ""),
        "base_sha": pr.get("base_sha", ""),
        "head_sha": pr.get("head_sha", ""),
        "base_ref": pr.get("base_ref", ""),
        "head_ref": pr.get("head_ref", ""),
        "goal": "; ".join(goals) or (state.get("story") or {}).get("headline", ""),
        "entrypoint": ep.get("label", "") if ep else "",
        "entrypoint_file": f"{ep.get('file')}:{ep.get('line')}" if ep else "",
        "request_shape": ep.get("input_shape", "") if ep else "",
        "shape_source": ep.get("shape_source", "") if ep else "",
    }


def _footer(state: dict) -> str:
    run = (state.get("run") or {}).get("id", "A")
    return f"Generated by prtrail {__version__}, review {state.get('id', '')} run {run}, rubric v1."


def _indent(text: str, pad: str = "    ") -> str:
    return "\n".join(pad + line if line.strip() else "" for line in text.splitlines())


def build_brief(
    state: dict,
    findings: Optional[Iterable[str]] = None,
    *,
    fmt: str = "md",
    agent: str = "any",
    include_demoted: bool = False,
    rules: Optional[list[str]] = None,
) -> str:
    """Return the brief as Markdown text or as a JSON string."""
    picked = select_findings(state, findings, include_demoted)
    ctx = _context(state)
    agent = (agent or "any").lower()
    header = AGENT_HEADERS.get(agent, f"For {agent}:" if agent not in ("", "any") else "")
    rules = [r for r in (rules or []) if r]

    if fmt == "json":
        items = []
        for i, f in enumerate(picked, 1):
            items.append({
                "index": i,
                "id": f.get("id"),
                "title": f.get("title"),
                "severity": f.get("severity"),
                "status": f.get("status"),
                "confidence_band": f.get("band"),
                "checks_passed": f.get("checks_passed") or [],
                "where": _where(state, f),
                "file": f.get("file"),
                "line": f.get("line"),
                "end_line": f.get("end_line"),
                "anchored": f.get("anchored", True),
                "code": _quote(state, f),
                "why": f.get("chain", ""),
                "evidence": f.get("evidence") or [],
                "disprove_by": f.get("disprove_by", ""),
                "better_way": f.get("better_way", ""),
                "user_input": _user_input(state, f),
                "demoted_reason": f.get("demoted_reason", ""),
            })
        doc = {
            "for": header.rstrip(":").replace("For ", "") if header else "any agent",
            "context": ctx,
            "repo_conventions": rules,
            "how_to_work": HOW_TO_WORK,
            "findings": items,
            "footer": _footer(state),
        }
        return json.dumps(doc, indent=2)

    out: list[str] = []
    if header:
        out += [header, ""]
    pr_part = f"PR #{ctx['pr']}" if ctx["pr"] is not None else "local changes"
    out.append(f"## Review findings to verify: {ctx['repo']} {pr_part}")
    head_line = []
    if ctx["base_sha"] or ctx["head_sha"]:
        head_line.append(f"Base {_short(ctx['base_sha']) or ctx['base_ref']}, head {_short(ctx['head_sha']) or ctx['head_ref']}.")
    if ctx["title"]:
        head_line.append(f"Title: \"{ctx['title']}\".")
    if ctx["goal"]:
        head_line.append(f"Goal stated in the PR: \"{ctx['goal']}\".")
    if head_line:
        out.append(" ".join(head_line))
    if ctx["entrypoint"]:
        line = f"Entrypoint: {ctx['entrypoint']}"
        if ctx["entrypoint_file"]:
            line += f" at {ctx['entrypoint_file']}"
        if ctx["shape_source"]:
            line += f" (request shape from {ctx['shape_source']})"
        out.append(line + ".")
        shape = ctx["request_shape"].strip("\n")
        if shape and len(shape.splitlines()) <= 16:
            out.append(_indent(shape))
    if rules:
        out += ["", "Repo conventions I taught the reviewer:"]
        out += [f"- {r}" for r in rules]

    out += ["", "### How to work"]
    out += [f"{i}. {t}" for i, t in enumerate(HOW_TO_WORK, 1)]

    if not picked:
        out += ["", "No findings were selected. Nothing to verify."]
    total = len(picked)
    for i, f in enumerate(picked, 1):
        out += ["", f"### Finding {i} of {total}: {f.get('title', '')}"]
        sev = f.get("severity", "")
        status = f.get("status", "")
        status_note = {"potential": " Potential, not confirmed.", "disputed": " Disputed by me.",
                       "demoted": " Demoted by the review."}.get(status, "")
        out.append(f"Severity: {sev}. Confidence: {_confidence(f)}.{status_note}")
        out.append(f"Where: {_where(state, f)}")
        code = _quote(state, f)
        if code:
            out.append(_indent(code))
        if f.get("chain"):
            out.append(f"Why: {f['chain']}")
        if f.get("evidence"):
            out.append("Evidence: " + "; ".join(f["evidence"]))
        if f.get("disprove_by"):
            out.append(f"Would be disproved by: {f['disprove_by']}")
        if f.get("better_way"):
            out.append(f"Suggested direction: {f['better_way']}")
        if f.get("demoted_reason"):
            out.append(f"Why it was demoted: {f['demoted_reason']}")
        for line in _user_input(state, f):
            out.append(f"My input: {line}")

    out += ["", _footer(state)]
    return "\n".join(out) + "\n"
