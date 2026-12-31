"""Reconcile two blind runs of the same review: where they agree, where they don't, and why.

Run B reviews the same base..head as run A without seeing anything run A wrote. Afterwards this
module compares the two, locally and without a model where it can:

1. **Match** findings across the runs: same file, overlapping or near lines, similar titles or the
   same quoted code (the similarity helpers of ``dedupe.py``). Matching is one to one, best pair first.
2. **Classify** each problem: *Both found*, *Only A* or *Only B*. Agreement raises confidence one
   step (``confidence_from_signals(..., runs_agree=True)``) and never makes a finding confirmed on
   its own; confirmation still comes from each run's disprove step and anchored evidence.
3. **Cross-check** each Only-A or Only-B finding of medium severity or above with the *other* run's
   model: one fresh disprove call that sees only the claim and the cited code, never which run raised
   it or why. The caller supplies that call (``check``), so this module stays model-free and testable.
   A clear answer settles the disagreement (real, or disproved with cited code); anything else is
   shown as a real disagreement.
4. **Reconciled verdict** by the usual rules (``verdict.recompute_verdict``) over the reconciled
   findings, beside each run's own verdict.
"""

from __future__ import annotations

import copy
import re
from typing import Any, Callable, Optional

from . import dedupe
from .verdict import SHOWN, confidence_from_signals, recompute_verdict

SEV_RANK = dedupe.SEV_RANK
CHECKED_SEVERITIES = ("critical", "high", "medium")
GROUP_ORDER = {"both": 0, "settled": 1, "only_a": 2, "only_b": 3}
STATUS_RANK = {"confirmed": 3, "potential": 2, "disputed": 2, "draft": 1, "demoted": 0}

# A check result as returned by ``disprove.disprove_one`` (or anything with the same attributes).
CheckFn = Callable[[dict, str], Any]


# --------------------------------------------------------------------------
# Which findings take part
# --------------------------------------------------------------------------

def is_live(f: dict) -> bool:
    """Shown by its run, or pushed out only by the finding budget (still a finding that run stands by)."""
    if f.get("status") in SHOWN:
        return True
    return f.get("status") == "demoted" and str(f.get("demoted_reason", "")).startswith("Over the finding budget")


def dropped_by_own_check(f: dict) -> bool:
    """Raised by the run but disproved by that run's own check (not a duplicate, trade-off or budget cut)."""
    if f.get("status") != "demoted":
        return False
    r = str(f.get("demoted_reason", ""))
    return r.startswith("Disproved") or r.startswith("Dropped after")


# --------------------------------------------------------------------------
# Matching
# --------------------------------------------------------------------------

def _lines(f: dict) -> Optional[tuple[int, int]]:
    a = f.get("line")
    if not isinstance(a, int):
        return None
    b = f.get("end_line") if isinstance(f.get("end_line"), int) else a
    return (a, max(a, b))


def _near(a: dict, b: dict, slack: int = 3) -> bool:
    la, lb = _lines(a), _lines(b)
    if la is None or lb is None:
        return False
    return la[0] - slack <= lb[1] and lb[0] - slack <= la[1]


def match_score(a: dict, b: dict) -> float:
    """How likely two findings from different runs describe the same problem. 0 means not a match."""
    title = dedupe._jaccard(dedupe._tokens(a.get("title", "")), dedupe._tokens(b.get("title", "")))
    same_file = a.get("file") == b.get("file")
    qa, qb = dedupe._norm_quote(a.get("quote", "")), dedupe._norm_quote(b.get("quote", ""))
    same_quote = bool(qa and qb and len(qa) >= 12 and (qa == qb or qa in qb or qb in qa))
    near = same_file and _near(a, b)
    if not (dedupe.is_duplicate(a, b) or (near and title >= 0.15) or (same_quote and same_file)):
        return 0.0
    return round(title + (0.5 if same_file else 0) + (0.3 if near else 0) + (0.5 if same_quote else 0), 4)


def match_findings(run_a: list[dict], run_b: list[dict]) -> tuple[list[tuple[dict, dict]], list[dict], list[dict]]:
    """One-to-one matches between two runs' findings, best pair first. Returns (pairs, only_a, only_b)."""
    cands = []
    for i, a in enumerate(run_a):
        for j, b in enumerate(run_b):
            s = match_score(a, b)
            if s > 0:
                cands.append((s, i, j))
    cands.sort(key=lambda x: (-x[0], x[1], x[2]))
    used_a: set[int] = set()
    used_b: set[int] = set()
    pairs = []
    for _, i, j in cands:
        if i in used_a or j in used_b:
            continue
        used_a.add(i)
        used_b.add(j)
        pairs.append((run_a[i], run_b[j]))
    pairs.sort(key=lambda p: run_a.index(p[0]))
    only_a = [a for i, a in enumerate(run_a) if i not in used_a]
    only_b = [b for j, b in enumerate(run_b) if j not in used_b]
    return pairs, only_a, only_b


# --------------------------------------------------------------------------
# Confidence
# --------------------------------------------------------------------------

def _votes(f: dict) -> Optional[tuple[int, int]]:
    for c in f.get("checks_passed") or []:
        m = re.match(r"^(\d+) of (\d+) passes", str(c))
        if m:
            return int(m.group(1)), int(m.group(2))
    return None


def agreed_confidence(a: dict, b: dict) -> tuple[float, str]:
    """Confidence for a problem both runs found: the stronger run's signals plus agreement."""
    def signals(f: dict) -> dict:
        checks = " ".join(f.get("checks_passed") or [])
        unchecked = "Not verified" in checks
        ev = [e for e in f.get("evidence") or [] if not str(e).startswith("Also raised at")]
        return {"survived_disprove": None if unchecked else True, "votes": _votes(f), "tool_evidence": len(ev),
                "anchored": bool(f.get("anchored")),
                "disprove_verdict": "real" if f.get("status") == "confirmed" else ""}
    best = (0.0, "low")
    for f in (a, b):
        c = confidence_from_signals(runs_agree=True, **signals(f))
        if c[0] > best[0]:
            best = c
    return best


# --------------------------------------------------------------------------
# Reconcile
# --------------------------------------------------------------------------

def _sev(*fs: dict) -> str:
    return max((f.get("severity", "low") for f in fs), key=lambda s: SEV_RANK.get(s, 1))


def _loc(f: dict) -> str:
    return f"{f.get('file', '')}:{f['line']}" if f.get("line") else str(f.get("file", ""))


def _clean(s: Any) -> str:
    t = str(s or "").replace(" \u2014 ", ", ").replace("\u2014", ", ").replace(" \u2013 ", ", ").replace("\u2013", "-")
    return re.sub(r"\s+", " ", t).strip()


def _short(s: str, n: int = 220) -> str:
    s = _clean(s)
    return s if len(s) <= n else s[: n - 3].rstrip() + "..."


def _item(n: int, group: str, f: dict, *, a: Optional[dict] = None, b: Optional[dict] = None) -> dict:
    return {"id": f"c{n}", "group": group, "title": f.get("title", ""), "severity": f.get("severity", "medium"),
            "area": f.get("area", "correctness"), "file": f.get("file", ""), "line": f.get("line"),
            "a": a.get("id") if a else None, "b": b.get("id") if b else None,
            "status": f.get("status", "potential"), "confidence": float(f.get("confidence") or 0.0),
            "band": f.get("band", "medium"), "note": "", "cross_check": None}


def _settle(item: dict, f: dict, run: str, other: str, other_model: str, r: Any) -> None:
    """Apply one cross-check result to an Only-A or Only-B item."""
    verdict = getattr(r, "verdict", "unchecked") if r is not None else "unchecked"
    reason = _clean(getattr(r, "reason", "")) if r is not None else ""
    evidence = [str(e) for e in (getattr(r, "evidence", None) or [])][:4]
    item["cross_check"] = {"model": other_model, "checked_run": run, "verdict": verdict, "reason": reason,
                           "evidence": evidence}
    who = f"run {other}'s model ({other_model})" if other_model else f"run {other}'s model"
    if verdict == "real":
        item["group"] = "settled"
        item["status"] = "confirmed" if f.get("status") != "disputed" else "disputed"
        item["confidence"], item["band"] = agreed_confidence(f, f)
        item["note"] = f"Run {other} missed it, but a fresh check by {who} found it real."
    elif verdict == "likely_real":
        item["group"] = "settled"
        item["note"] = f"Run {other} missed it, but a fresh check by {who} found it likely real."
    elif verdict == "not_real" and evidence:
        item["group"] = "settled"
        item["status"] = "demoted"
        item["confidence"], item["band"] = 0.15, "low"
        item["note"] = f"A fresh check by {who} disproved it: {_short(reason, 160)}"
    elif verdict == "not_real":
        item["status"] = "potential" if f.get("status") == "confirmed" else f.get("status", "potential")
        _step_down(item)
        item["note"] = (f"Real disagreement: a fresh check by {who} thinks it is not real but cited no code, so it "
                        f"stays shown as potential.")
    else:
        why = f" ({_short(reason, 120)})" if reason else ""
        item["note"] = f"Real disagreement: the cross-check by {who} could not run{why}, so run {run}'s own check stands."


def reconcile(state_a: dict, state_b: dict, check: Optional[CheckFn] = None, *, a: str = "A", b: str = "B") -> dict:
    """Compare two runs and return a ``Compare`` dict (see ``models.Compare``), status "done".

    ``check(finding, run_id)`` runs one fresh disprove check of ``finding`` (raised by run ``run_id``) with the
    other run's model and returns a ``DisproveResult``-like object or None. Without it nothing is cross-checked.
    """
    fa = [f for f in state_a.get("findings") or [] if is_live(f)]
    fb = [f for f in state_b.get("findings") or [] if is_live(f)]
    pairs, only_a, only_b = match_findings(fa, fb)
    # an Only finding that the other run raised but then dropped with its own check is a disagreement too
    drop_a = [f for f in state_a.get("findings") or [] if dropped_by_own_check(f)]
    drop_b = [f for f in state_b.get("findings") or [] if dropped_by_own_check(f)]
    dropped_for: dict[str, dict] = {}
    for left, others in ((only_a, drop_b), (only_b, drop_a)):
        for x, y in match_findings(left, others)[0]:
            dropped_for[x["id"]] = y
    model = {a: _deep_model(state_a), b: _deep_model(state_b)}

    items: list[dict] = []
    n = 0
    for x, y in pairs:
        n += 1
        best = x if (STATUS_RANK.get(x.get("status"), 0), x.get("confidence") or 0) >= \
            (STATUS_RANK.get(y.get("status"), 0), y.get("confidence") or 0) else y
        it = _item(n, "both", best, a=x, b=y)
        it["title"] = x.get("title") or y.get("title", "")
        it["file"], it["line"] = (x.get("file"), x.get("line")) if x.get("line") else (y.get("file"), y.get("line"))
        it["severity"] = _sev(x, y)
        it["status"] = "disputed" if x.get("status") == "disputed" else best.get("status", "potential")
        if it["status"] == "demoted":  # both pushed out by their budgets: still a finding both stand by
            it["status"] = "potential"
        it["confidence"], it["band"] = agreed_confidence(x, y)
        note = "Found by both runs on their own."
        if x.get("severity") != y.get("severity"):
            note += f" Run {a} rated it {x.get('severity')}, run {b} {y.get('severity')}; the higher one is kept."
        it["note"] = note
        items.append(it)
    for run, other, left in ((a, b, only_a), (b, a, only_b)):
        for f in left:
            n += 1
            it = _item(n, "only_a" if run == a else "only_b", f, a=f if run == a else None, b=f if run == b else None)
            if it["status"] == "demoted":
                it["status"] = "potential"
            dropped = dropped_for.get(f["id"])
            if dropped is not None:
                it["cross_check"] = {"model": model[other], "checked_run": run, "verdict": "not_real",
                                     "reason": _clean(dropped.get("demoted_reason", "")), "evidence": []}
                it["status"] = "potential" if f.get("status") == "confirmed" else it["status"]
                _step_down(it)
                it["note"] = (f"Real disagreement: run {other} raised this too, but its own check dropped it "
                              f"({_short(dropped.get('demoted_reason', ''), 140)}).")
            elif f.get("severity") not in CHECKED_SEVERITIES:
                it["note"] = f"Only run {run} found it. Low severity, so it was not cross-checked."
            elif check is None:
                it["note"] = f"Only run {run} found it. Not cross-checked."
            else:
                try:
                    r = check(f, run)
                except Exception as e:  # a failed check must not lose the comparison
                    r = _Unchecked(str(e))
                _settle(it, f, run, other, model[other], r)
            items.append(it)
    items.sort(key=lambda i: (GROUP_ORDER[i["group"]], -SEV_RANK.get(i["severity"], 1), i["file"], i["line"] or 0))
    for i, it in enumerate(items, 1):
        it["id"] = f"c{i}"

    counts = {g: sum(1 for i in items if i["group"] == g) for g in ("both", "only_a", "only_b", "settled")}
    return {
        "status": "done", "message": "", "a": a, "b": b,
        "runs": [run_summary(state_a, a), run_summary(state_b, b)],
        "items": items,
        "verdict": reconciled_verdict(state_a, state_b, items),
        "check_changes": check_changes(state_a, state_b),
        "counts": counts,
    }


def _step_down(item: dict) -> None:
    """One confidence step down for a finding the other run's model rejects."""
    c = round(max(0.15, float(item.get("confidence") or 0.0) - 0.2), 2)
    item["confidence"], item["band"] = c, ("high" if c >= 0.8 else "medium" if c >= 0.6 else "low")


class _Unchecked:
    def __init__(self, reason: str) -> None:
        self.verdict = "unchecked"
        self.reason = reason
        self.evidence: list[str] = []
        self.survived = True


def _deep_model(state: dict) -> str:
    run = state.get("run") or {}
    return str(((run.get("manifest") or {}).get("models") or {}).get("deep") or run.get("model") or "")


def reconciled_findings(state_a: dict, state_b: dict, items: list[dict]) -> list[dict]:
    """One finding per compared problem, with the reconciled status, severity and confidence."""
    by_a = {f["id"]: f for f in state_a.get("findings") or []}
    by_b = {f["id"]: f for f in state_b.get("findings") or []}
    out = []
    for i, it in enumerate(items, 1):
        src = by_a.get(it["a"] or "") or by_b.get(it["b"] or "") or {}
        f = copy.deepcopy(src)
        # The verdict rule names a finding by number: use the number the reader sees on run A's
        # Findings screen, or say it is run B's, so "finding 2" never points at the wrong card.
        if it["a"] and src.get("n"):
            n: Any = src["n"]
        elif not it["a"] and src.get("n"):
            n = f"{src['n']} of run B"
        else:
            n = i
        f.update(id=it["a"] or f"B:{it['b']}", n=n, title=it["title"], severity=it["severity"],
                 status=it["status"], confidence=it["confidence"], band=it["band"], file=it["file"], line=it["line"])
        out.append(f)
    return out


def reconciled_verdict(state_a: dict, state_b: dict, items: list[dict]) -> dict:
    """The usual verdict rules over the reconciled findings, with the better of the two coverages."""
    st = copy.deepcopy(state_a)
    st.pop("verdict", None)
    st["findings"] = reconciled_findings(state_a, state_b, items)
    ca, cb = state_a.get("coverage") or {}, state_b.get("coverage") or {}
    st["coverage"] = ca if int(ca.get("logic_lines_done") or 0) >= int(cb.get("logic_lines_done") or 0) else cb
    return recompute_verdict(st)


def run_summary(state: dict, run_id: str) -> dict:
    run = state.get("run") or {}
    cov = state.get("coverage") or {}
    cost = state.get("cost") or {}
    scores = state.get("scores") or {}
    return {"id": run_id, "model": run.get("model", ""), "effort": run.get("effort", ""),
            "backend": (run.get("manifest") or {}).get("backend") or run.get("backend", ""),
            "status": run.get("status", ""), "verdict": copy.deepcopy(state.get("verdict") or {"label": "Pending"}),
            "implementation": (scores.get("implementation") or {}).get("value"),
            "simplicity": (scores.get("simplicity") or {}).get("value"),
            "logic_lines_done": int(cov.get("logic_lines_done") or 0),
            "logic_lines_total": int(cov.get("logic_lines_total") or 0),
            "usd": round(float(cost.get("usd") or 0.0), 6), "seconds": round(float(cost.get("seconds") or 0.0), 3),
            "cost_source": cost.get("source", ""),
            "shown": sum(1 for f in state.get("findings") or [] if f.get("status") in SHOWN)}


def check_changes(state_a: dict, state_b: dict) -> list[dict]:
    """Score checks the two runs answered differently, so the compare view shows why scores differ."""
    out = []
    for score in ("implementation", "simplicity"):
        ca = {c["id"]: c for c in ((state_a.get("scores") or {}).get(score) or {}).get("checks") or []}
        cb = {c["id"]: c for c in ((state_b.get("scores") or {}).get(score) or {}).get("checks") or []}
        for cid, c in ca.items():
            other = cb.get(cid)
            if other is None:
                continue
            pa, pb = c.get("passed"), other.get("passed")
            if pa != pb and not (pa is None and pb is None):
                out.append({"id": cid, "text": c.get("text", cid), "a": pa, "b": pb})
    return out
