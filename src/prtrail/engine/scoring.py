"""Implementation and simplicity scores, both traceable to code.

Implementation: about 25 yes/no checks. A "no" counts only with evidence (a
file:line or a finding id); a "no" without evidence is treated as not checked.
Caps: a confirmed critical finding caps the score at 40, a confirmed high at
60, a missed stated goal at 50.

Simplicity: 60% local metrics computed with ``ast`` (complexity delta base vs
head, functions touched, longest function, nesting, new dependencies) and 40%
evidence-backed checks.
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from typing import Any, Iterable, Optional

RUBRIC_VERSION = "v1"


@dataclass(frozen=True)
class CheckDef:
    id: str
    text: str
    weight: int
    area: str
    auto: str = ""          # how it can be decided without the model, if at all


IMPLEMENTATION_CHECKS: list[CheckDef] = [
    CheckDef("goal_met", "Every stated goal is met", 8, "goal", "goals"),
    CheckDef("no_critical", "No confirmed critical issue", 8, "correctness", "findings"),
    CheckDef("no_high", "No confirmed high issue", 6, "correctness", "findings"),
    CheckDef("tests_cover", "Changed logic has tests that run it", 5, "tests", "tests"),
    CheckDef("tests_assert", "Tests assert results, not only that code runs", 3, "tests"),
    CheckDef("mocks_honest", "Mocks do not hide the changed code", 2, "tests"),
    CheckDef("errors_handled", "Errors are handled where they can occur", 4, "reliability"),
    CheckDef("retries_safe", "Retries and redelivery are safe (idempotent)", 4, "reliability"),
    CheckDef("side_effects_after_commit", "Side effects happen after the data they depend on is committed", 4, "reliability"),
    CheckDef("timeouts", "Network and queue calls have timeouts or limits", 2, "reliability"),
    CheckDef("concurrency", "No unguarded shared state or race between steps", 3, "reliability"),
    CheckDef("input_validated", "Input is validated at the entrypoint", 3, "security"),
    CheckDef("authz", "Auth and permission checks apply to new or changed entrypoints", 4, "security"),
    CheckDef("injection", "No injection risk (SQL, shell, template, path)", 4, "security"),
    CheckDef("secrets", "No secrets or credentials in code or logs", 3, "security"),
    CheckDef("callers_match", "Callers still match changed signatures", 4, "integration"),
    CheckDef("return_shapes", "Return shapes and status codes still match what callers expect", 3, "integration"),
    CheckDef("nullability", "New optional or missing values are handled", 3, "correctness"),
    CheckDef("config_defaults", "Config keys read by code exist and have safe defaults", 2, "integration"),
    CheckDef("migration_safe", "Migrations are reversible and safe on existing data", 3, "integration"),
    CheckDef("deps_justified", "No unexplained major dependency bumps", 2, "integration", "deps"),
    CheckDef("generated_in_sync", "Generated code changed together with its source", 1, "integration", "generated"),
    CheckDef("wired", "All changed code is reachable from an entrypoint or export", 2, "integration", "reach"),
    CheckDef("resources_closed", "Files, connections and locks are released", 2, "reliability"),
    CheckDef("logic_correct", "The changed logic does what its intent says on normal and edge inputs", 6, "correctness"),
]

SIMPLICITY_CHECKS: list[CheckDef] = [
    CheckDef("no_duplication", "No duplicated logic added", 4, "simplicity"),
    CheckDef("no_needless_abstraction", "No needless abstraction (single-use wrappers, layers, factories)", 4, "simplicity"),
    CheckDef("reuses_helpers", "Uses existing helpers instead of re-implementing them", 3, "simplicity"),
    CheckDef("no_speculative", "No speculative options, flags or parameters nobody uses", 3, "simplicity"),
    CheckDef("clear_names", "Names say what things do", 2, "simplicity"),
    CheckDef("minimal_change", "The change is about as small as the goal needs", 4, "simplicity"),
]

MODEL_IMPL_CHECKS = [c for c in IMPLEMENTATION_CHECKS if c.auto in ("", "tests")]
MODEL_SIMPL_CHECKS = SIMPLICITY_CHECKS

_EVIDENCE = re.compile(r"([\w./\-]+\.\w+:\d+)|(\bf\d+\b)|(finding\s+\d+)", re.I)


def has_evidence(evidence: str, finding_id: Optional[str]) -> bool:
    return bool(finding_id) or bool(_EVIDENCE.search(evidence or ""))


# --------------------------------------------------------------------------
# Complexity metrics (Python, via ast)
# --------------------------------------------------------------------------

class _Cognitive(ast.NodeVisitor):
    """Approximation of cognitive complexity: +1 per branch, plus nesting depth."""

    def __init__(self) -> None:
        self.score = 0
        self.nesting = 0
        self.max_nesting = 0

    def _branch(self, node: ast.AST, nests: bool = True) -> None:
        self.score += 1 + self.nesting
        if nests:
            self.nesting += 1
            self.max_nesting = max(self.max_nesting, self.nesting)
            self.generic_visit(node)
            self.nesting -= 1
        else:
            self.generic_visit(node)

    def visit_If(self, node: ast.If) -> None:
        self._branch(node)

    def visit_For(self, node: ast.For) -> None:
        self._branch(node)

    visit_AsyncFor = visit_For  # type: ignore[assignment]

    def visit_While(self, node: ast.While) -> None:
        self._branch(node)

    def visit_Try(self, node: ast.Try) -> None:
        self.score += len(node.handlers)
        self.nesting += 1
        self.max_nesting = max(self.max_nesting, self.nesting)
        self.generic_visit(node)
        self.nesting -= 1

    def visit_With(self, node: ast.With) -> None:
        self.nesting += 1
        self.max_nesting = max(self.max_nesting, self.nesting)
        self.generic_visit(node)
        self.nesting -= 1

    visit_AsyncWith = visit_With  # type: ignore[assignment]

    def visit_IfExp(self, node: ast.IfExp) -> None:
        self._branch(node, nests=False)

    def visit_BoolOp(self, node: ast.BoolOp) -> None:
        self.score += 1
        self.generic_visit(node)

    def visit_comprehension(self, node: ast.comprehension) -> None:
        self.score += 1 + len(node.ifs)
        self.generic_visit(node)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self.nesting += 1
        self.generic_visit(node)
        self.nesting -= 1

    visit_AsyncFunctionDef = visit_FunctionDef  # type: ignore[assignment]

    def visit_Lambda(self, node: ast.Lambda) -> None:
        self.generic_visit(node)


def function_metrics(text: Optional[str]) -> dict[str, dict[str, int]]:
    """qualname -> {complexity, nesting, lines} for every function and method in ``text``."""
    out: dict[str, dict[str, int]] = {}
    if not text:
        return out
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return out

    def visit(body: Iterable[ast.stmt], prefix: str = "") -> None:
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                v = _Cognitive()
                for stmt in node.body:
                    v.visit(stmt)
                out[prefix + node.name] = {"complexity": v.score, "nesting": v.max_nesting,
                                           "lines": (node.end_lineno or node.lineno) - node.lineno + 1,
                                           "start": node.lineno, "end": node.end_lineno or node.lineno}
            elif isinstance(node, ast.ClassDef):
                visit(node.body, prefix + node.name + ".")
    visit(tree.body)
    return out


def local_metrics(changed: dict[str, list[int]], read_base, read_head, new_dependencies: int = 0,
                  renames: Optional[dict[str, str]] = None) -> dict[str, Any]:
    """Complexity delta and size metrics over functions that overlap changed lines.

    ``changed``: head path -> changed head lines (Python files only are measured).
    """
    renames = renames or {}
    delta = 0
    touched = 0
    longest = 0
    longest_name = ""
    max_nesting = 0
    per_fn: list[tuple[str, int, int]] = []
    for path, lines in changed.items():
        if not path.endswith(".py"):
            continue
        head = function_metrics(read_head(path))
        base = function_metrics(read_base(renames.get(path, path)))
        ls = set(lines)
        for q, m in head.items():
            if not any(m["start"] <= l <= m["end"] for l in ls):
                continue
            touched += 1
            b = base.get(q, {"complexity": 0})
            d = m["complexity"] - b["complexity"]
            delta += d
            per_fn.append((f"{path}:{q}", m["complexity"], d))
            if m["lines"] > longest:
                longest, longest_name = m["lines"], f"{path}:{q}"
            max_nesting = max(max_nesting, m["nesting"])
    score = 100.0
    score -= min(40.0, 2.0 * max(0, delta))
    score -= min(10.0, max(0, touched - 6) * 1.0)
    score -= min(15.0, max(0, longest - 60) / 4.0)
    score -= min(15.0, max(0, max_nesting - 3) * 5.0)
    score -= min(20.0, new_dependencies * 4.0)
    return {
        "complexity_delta": delta,
        "functions_touched": touched,
        "longest_function": longest,
        "longest_function_name": longest_name,
        "max_nesting": max_nesting,
        "new_dependencies": new_dependencies,
        "local_score": round(max(0.0, score)),
        "per_function": sorted(per_fn, key=lambda x: -x[2])[:10],
    }


# --------------------------------------------------------------------------
# Scores
# --------------------------------------------------------------------------

def _checks_from(defs: list[CheckDef], answers: dict[str, dict], auto: dict[str, dict]) -> list[dict]:
    out = []
    for d in defs:
        a = auto.get(d.id) or answers.get(d.id) or {}
        passed = a.get("passed")
        evidence = str(a.get("evidence", "") or "")
        fid = a.get("finding_id")
        if passed is False and not has_evidence(evidence, fid):
            passed = None
            evidence = (evidence + " (marked no without a file:line or finding, so not counted)").strip()
        out.append({"id": d.id, "text": d.text, "passed": passed, "weight": d.weight,
                    "evidence": evidence, "finding_id": fid})
    return out


def _pct(checks: list[dict]) -> Optional[float]:
    tot = sum(c["weight"] for c in checks if c["passed"] is not None)
    if not tot:
        return None
    return 100.0 * sum(c["weight"] for c in checks if c["passed"]) / tot


def auto_checks(*, findings: list[dict], goals: list[dict], test_files_changed: int, logic_files_changed: int,
                major_bumps: list[str], generated_without_source: list[str], unreached: list[str]) -> dict[str, dict]:
    auto: dict[str, dict] = {}
    crit = [f for f in findings if f.get("status") == "confirmed" and f.get("severity") == "critical"]
    high = [f for f in findings if f.get("status") == "confirmed" and f.get("severity") == "high"]
    auto["no_critical"] = ({"passed": False, "evidence": f"{crit[0].get('file')}:{crit[0].get('line')}",
                            "finding_id": crit[0]["id"]} if crit else {"passed": True, "evidence": "no confirmed critical finding"})
    auto["no_high"] = ({"passed": False, "evidence": f"{high[0].get('file')}:{high[0].get('line')}",
                        "finding_id": high[0]["id"]} if high else {"passed": True, "evidence": "no confirmed high finding"})
    judged = [g for g in goals if g.get("status") in ("achieved", "partly", "missed")]
    if judged:
        missed = [g for g in judged if g["status"] in ("missed", "partly")]
        auto["goal_met"] = ({"passed": False, "evidence": f"goal {missed[0]['id']}: {missed[0].get('reason', '')}"[:200],
                             "finding_id": None} if missed else {"passed": True, "evidence": "all stated goals achieved"})
        if missed and not has_evidence(auto["goal_met"]["evidence"], None):
            auto["goal_met"]["finding_id"] = f"goal:{missed[0]['id']}"
    if logic_files_changed and test_files_changed == 0:
        auto["tests_cover"] = {"passed": False, "evidence": "no test file changed in this PR", "finding_id": "triage:no-tests"}
    auto["deps_justified"] = ({"passed": None, "evidence": "major bumps: " + ", ".join(major_bumps)[:200]}
                              if major_bumps else {"passed": True, "evidence": "no major dependency bumps"})
    auto["generated_in_sync"] = ({"passed": False, "evidence": "generated without source: " + ", ".join(generated_without_source)[:200],
                                  "finding_id": "triage:generated"} if generated_without_source
                                 else {"passed": True, "evidence": "no generated file changed alone"})
    auto["wired"] = ({"passed": False, "evidence": "not reached from any entrypoint: " + ", ".join(unreached[:5]),
                      "finding_id": "walk:unreached"} if unreached else {"passed": True, "evidence": "every changed unit was reached by a walk"})
    return auto


def implementation_score(*, findings: list[dict], goals: list[dict], answers: dict[str, dict],
                         auto: dict[str, dict], open_question_findings: Optional[set[str]] = None) -> dict:
    checks = _checks_from(IMPLEMENTATION_CHECKS, answers, auto)
    pct = _pct(checks)
    value = round(pct) if pct is not None else None
    deductions = []
    tot = sum(c["weight"] for c in checks if c["passed"] is not None) or 1
    for c in checks:
        if c["passed"] is False:
            deductions.append({"text": c["text"], "points": -round(100 * c["weight"] / tot)})
    deductions.sort(key=lambda d: d["points"])
    cap, cap_reason = None, ""
    shown = [f for f in findings if f.get("status") == "confirmed"]
    if any(f.get("severity") == "critical" for f in shown):
        cap, cap_reason = 40, "capped at 40 by a confirmed critical issue"
    elif any(f.get("severity") == "high" for f in shown):
        cap, cap_reason = 60, "capped at 60 by a confirmed high issue"
    if any(g.get("status") == "missed" for g in goals) and (cap is None or cap > 50):
        cap, cap_reason = 50, "capped at 50 because a stated goal was missed"
    if value is not None and cap is not None:
        value = min(value, cap)
    checked = sum(1 for c in checks if c["passed"] is not None)
    confidence = round(checked / len(checks), 2) if checks else None
    range_note = ""
    if open_question_findings and value is not None:
        alt_findings = [f for f in findings if f.get("id") not in open_question_findings]
        alt_auto = dict(auto)
        if not any(f.get("status") == "confirmed" and f.get("severity") == "high" for f in alt_findings):
            alt_auto["no_high"] = {"passed": True, "evidence": "assumption"}
        alt_checks = [c if c.get("finding_id") not in open_question_findings else dict(c, passed=True) for c in
                      _checks_from(IMPLEMENTATION_CHECKS, answers, alt_auto)]
        alt = _pct(alt_checks)
        if alt is not None:
            alt_v = round(alt)
            if not any(f.get("status") == "confirmed" and f.get("severity") in ("critical", "high") for f in alt_findings):
                alt_cap = 50 if any(g.get("status") == "missed" for g in goals) else None
            else:
                alt_cap = cap
            if alt_cap is not None:
                alt_v = min(alt_v, alt_cap)
            if alt_v != value:
                range_note = f"{value}, or {alt_v} if an open question's assumption is wrong"
    return {"value": value, "cap": cap, "cap_reason": cap_reason, "confidence": confidence,
            "range_note": range_note,
            "summary": f"{sum(1 for c in checks if c['passed'])} of {checked} checks passed",
            "checks": checks, "deductions": deductions[:8], "metrics": {"checks_total": len(checks), "checks_answered": checked}}


def simplicity_score(*, metrics: dict[str, Any], answers: dict[str, dict]) -> dict:
    checks = _checks_from(SIMPLICITY_CHECKS, answers, {})
    ev = _pct(checks)
    local = float(metrics.get("local_score", 100))
    if ev is None:
        value = round(local)
        note = "evidence checks not answered, local metrics only"
    else:
        value = round(0.6 * local + 0.4 * ev)
        note = ""
    d = metrics.get("complexity_delta", 0)
    summary = (f"complexity {'+' if d >= 0 else ''}{d} across {metrics.get('functions_touched', 0)} functions"
               + (f" · {metrics.get('new_dependencies')} new dependencies" if metrics.get("new_dependencies")
                  else " · no new dependencies"))
    deductions = []
    if d > 0:
        deductions.append({"text": f"complexity +{d}", "points": -round(0.6 * min(40, 2 * d))})
    if metrics.get("longest_function", 0) > 60:
        deductions.append({"text": f"longest function {metrics['longest_function']} lines ({metrics.get('longest_function_name', '')})",
                           "points": -round(0.6 * min(15, (metrics['longest_function'] - 60) / 4))})
    if metrics.get("max_nesting", 0) > 3:
        deductions.append({"text": f"nesting depth {metrics['max_nesting']}",
                           "points": -round(0.6 * min(15, (metrics['max_nesting'] - 3) * 5))})
    if metrics.get("new_dependencies"):
        deductions.append({"text": f"{metrics['new_dependencies']} new dependencies",
                           "points": -round(0.6 * min(20, metrics['new_dependencies'] * 4))})
    tot = sum(c["weight"] for c in checks if c["passed"] is not None) or 1
    for c in checks:
        if c["passed"] is False:
            deductions.append({"text": c["text"], "points": -round(0.4 * 100 * c["weight"] / tot)})
    m = {k: v for k, v in metrics.items() if k != "per_function"}
    m["per_function"] = [list(x) for x in metrics.get("per_function", [])]
    return {"value": value, "cap": None, "cap_reason": "", "confidence": None, "range_note": note,
            "summary": summary, "checks": checks, "deductions": sorted(deductions, key=lambda x: x["points"])[:8],
            "metrics": m}
