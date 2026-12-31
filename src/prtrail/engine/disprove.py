"""Disprove before show.

Each candidate finding gets a fresh call that sees only the claim and the cited
code, plus read-only tools: no step reasoning, no model name, no other
findings, and candidates are checked in shuffled order. High-risk findings can
get three passes and are kept when at least two say the claim stands.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from typing import Callable, Optional

from .gitutil import iter_numbered
from .prompts import REPORT_VERDICT, SYSTEM_DISPROVE, disprove_prompt


@dataclass
class DisproveResult:
    finding_id: str
    survived: bool
    verdict: str                     # real | likely_real | not_real | unchecked
    reason: str = ""
    evidence: list[str] = field(default_factory=list)
    searched: list[str] = field(default_factory=list)
    votes: Optional[tuple[int, int]] = None
    error: str = ""


def cited_code(read_lines: Callable[[str], list[str]], finding: dict, radius: int = 18) -> str:
    lines = read_lines(finding.get("file", ""))
    if not lines:
        return "(file not found at the head commit)"
    line = finding.get("line") or finding.get("_hint_line") or 1
    a = max(1, line - radius)
    b = min(len(lines), (finding.get("end_line") or line) + radius)
    return iter_numbered(lines[a - 1:b], a)


def _claim(f: dict) -> dict:
    """Only the claim: no ids, statuses, model names, scores or step reasoning."""
    return {k: f.get(k, "") for k in ("title", "severity", "area", "quote", "chain", "disprove_by", "line", "end_line")}


def disprove_one(llm, finding: dict, read_lines: Callable[[str], list[str]], *, model: Optional[str] = None,
                 passes: int = 1, step_id: Optional[str] = None) -> DisproveResult:
    verdicts: list[dict] = []
    err = ""
    for _ in range(max(1, passes)):
        res = llm.call(phase="disprove", system=SYSTEM_DISPROVE,
                       user=disprove_prompt(finding=_claim(finding), code_numbered=cited_code(read_lines, finding),
                                            file=finding.get("file", "")),
                       output_tool=REPORT_VERDICT, model=model, step_id=step_id, max_turns=8, max_tokens=16000)
        if res.data:
            verdicts.append(res.data)
        else:
            err = res.error or "no verdict"
    if not verdicts:
        return DisproveResult(finding["id"], survived=True, verdict="unchecked", reason=f"Disprove step failed: {err}",
                              error=err)
    standing = [v for v in verdicts if v.get("verdict") in ("real", "likely_real")]
    n = len(verdicts)
    k = len(standing)
    survived = k * 2 > n if n > 1 else k == 1
    if survived:
        real = sum(1 for v in standing if v.get("verdict") == "real")
        verdict = "real" if real * 2 >= k and real > 0 else "likely_real"
        pick = next((v for v in standing if v.get("verdict") == verdict), standing[0])
    else:
        verdict = "not_real"
        pick = next(v for v in verdicts if v.get("verdict") == "not_real")
    return DisproveResult(finding["id"], survived=survived, verdict=verdict, reason=str(pick.get("reason", "")),
                          evidence=[str(e) for e in pick.get("evidence", []) or []][:8],
                          searched=[str(s) for s in pick.get("searched", []) or []][:8],
                          votes=(k, n) if n > 1 else None)


def disprove_findings(llm, findings: list[dict], read_lines: Callable[[str], list[str]], *,
                      model: Optional[str] = None, high_risk_ids: Optional[set[str]] = None,
                      rng: Optional[random.Random] = None,
                      on_result: Optional[Callable[[dict, DisproveResult], None]] = None) -> dict[str, DisproveResult]:
    order = list(findings)
    (rng or random.Random()).shuffle(order)
    out: dict[str, DisproveResult] = {}
    for f in order:
        passes = 3 if high_risk_ids and f["id"] in high_risk_ids else 1
        r = disprove_one(llm, f, read_lines, model=model, passes=passes, step_id=f.get("step_id"))
        out[f["id"]] = r
        if on_result:
            on_result(f, r)
    return out
