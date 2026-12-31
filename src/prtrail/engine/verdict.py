"""Rule-based verdict, finding budget and confidence from signals.

The model never picks the verdict. These rules do, in this order:

1. Changed logic reviewed below the coverage threshold: "Can't judge".
2. A confirmed critical or high finding: "Needs rework".
3. A shown potential high or critical finding (or one disputed by the user),
   or a confirmed medium finding: "Merge after fixes".
4. Otherwise: "Merge".

An open question that affects a finding whose answer could flip the label
makes the verdict provisional, naming the questions it waits on.
"""

from __future__ import annotations

from typing import Any, Iterable, Optional

SEV_WEIGHT = {"critical": 4.0, "high": 3.0, "medium": 2.0, "low": 1.0}
SHOWN = ("confirmed", "potential", "disputed")


def _label_and_rule(findings: list[dict], coverage: dict) -> tuple[str, str]:
    total = int(coverage.get("logic_lines_total") or 0)
    done = int(coverage.get("logic_lines_done") or 0)
    threshold = float(coverage.get("threshold", 0.9) or 0.9)
    ratio = (done / total) if total else 1.0
    if total and ratio < threshold:
        return ("Can't judge",
                f"Only {ratio:.0%} of changed logic lines were reviewed ({done}/{total}); "
                f"a verdict needs {threshold:.0%}.")
    conf_hi = [f for f in findings if f.get("status") == "confirmed" and f.get("severity") in ("critical", "high")]
    if conf_hi:
        f = conf_hi[0]
        return ("Needs rework",
                f"A confirmed {f.get('severity')} issue survived verification (finding {f.get('n') or f.get('id')}).")
    pot_hi = [f for f in findings if f.get("status") in ("potential", "disputed")
              and f.get("severity") in ("critical", "high")]
    conf_med = [f for f in findings if f.get("status") == "confirmed" and f.get("severity") == "medium"]
    if pot_hi:
        f = pot_hi[0]
        kind = "disputed" if f.get("status") == "disputed" else "potential"
        return ("Merge after fixes",
                f"A {kind} {f.get('severity')} issue is open (finding {f.get('n') or f.get('id')}); "
                f"no confirmed high issue.")
    if conf_med:
        f = conf_med[0]
        return ("Merge after fixes",
                f"A confirmed medium issue should be fixed first (finding {f.get('n') or f.get('id')}).")
    return ("Merge", "No confirmed or potential high issue and no confirmed medium issue among shown findings.")


def recompute_verdict(state: dict) -> dict:
    """Return a Verdict dict for ``state`` (a ReviewState as a dict)."""
    findings = [f for f in state.get("findings", []) if f.get("status") in SHOWN]
    coverage = state.get("coverage") or {}
    label, rule = _label_and_rule(findings, coverage)

    waiting: list[str] = []
    if label != "Can't judge":
        for q in state.get("questions", []):
            if q.get("status") != "open":
                continue
            affects = set(q.get("affects") or [])
            if not affects:
                continue
            without = [f for f in findings if f.get("id") not in affects]
            worse = [dict(f, status="confirmed", severity="high") if f.get("id") in affects else f for f in findings]
            # questions may also affect demoted findings that the answer could restore
            restored = worse + [dict(f, status="confirmed", severity=f.get("severity", "high"))
                                for f in state.get("findings", [])
                                if f.get("id") in affects and f.get("status") not in SHOWN]
            alt = {_label_and_rule(without, coverage)[0], _label_and_rule(worse, coverage)[0],
                   _label_and_rule(restored, coverage)[0]}
            if any(a != label for a in alt):
                waiting.append(q["id"])

    prev = state.get("verdict") or {}
    out: dict[str, Any] = {
        "label": label,
        "rule": rule,
        "provisional": bool(waiting),
        "waiting_on": waiting,
        "previous": prev.get("previous"),
        "change_reason": prev.get("change_reason", ""),
    }
    old = prev.get("label")
    if old and old not in ("Pending", label):
        out["previous"] = old
        out["change_reason"] = rule
    return out


def confidence_from_signals(*, survived_disprove: Optional[bool], votes: Optional[tuple[int, int]] = None,
                            tool_evidence: int = 0, anchored: bool = True, runs_agree: bool = False,
                            disprove_verdict: str = "") -> tuple[float, str]:
    """Confidence 0..1 and band from verification signals, never from the model's own rating."""
    if survived_disprove is False:
        return 0.15, "low"
    c = 0.45
    if survived_disprove:
        c += 0.2
    if disprove_verdict == "real":
        c += 0.1
    if votes:
        k, n = votes
        if n:
            c += 0.12 * (k / n) - 0.04
    c += min(tool_evidence, 3) * 0.04
    if runs_agree:
        c += 0.08
    if not anchored:
        c = min(c, 0.35)
    else:
        c += 0.05
    c = max(0.0, min(0.97, c))
    band = "high" if c >= 0.8 else "medium" if c >= 0.6 else "low"
    return round(c, 2), band


AREA_WEIGHT = {"correctness": 1.0, "security": 1.0, "reliability": 0.9, "integration": 0.9, "goal": 0.9, "tests": 0.7}


def _rank_key(f: dict) -> tuple:
    score = (SEV_WEIGHT.get(f.get("severity", "low"), 1) * AREA_WEIGHT.get(f.get("area", ""), 0.85)
             * max(0.05, float(f.get("confidence") or 0.5)))
    return (-score, f.get("file", ""), f.get("line") or 0)


def rank_and_budget(findings: Iterable[dict], budget: int = 7) -> tuple[list[dict], list[dict]]:
    """Rank shown findings by severity x area x confidence; return (shown, over_budget).

    Confirmed critical, high and medium findings are never pushed out by the budget: the
    verdict counts only shown findings, so a confirmed bug out of view would let a PR read
    "Merge" while a real problem sits in the drawer. The budget trims potential and low ones.
    """
    shown = [f for f in findings if f.get("status") in SHOWN]
    shown.sort(key=_rank_key)
    keep, over = [], []
    for f in shown:
        protected = f.get("status") == "confirmed" and f.get("severity") in ("critical", "high", "medium")
        if len(keep) < budget or protected:
            keep.append(f)
        else:
            over.append(f)
    keep.sort(key=_rank_key)
    for i, f in enumerate(keep, 1):
        f["n"] = i
    for f in over:
        f["n"] = 0
    return keep, over
