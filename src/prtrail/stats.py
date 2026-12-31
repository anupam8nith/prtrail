"""Local review stats, computed from ``~/.prtrail/sessions.db``. Nothing is sent anywhere.

``compute_stats`` reads every saved review and returns plain numbers: how many reviews, time and cost
per review, estimate against actual cost, findings per review, the user's feedback with the effective
false positive rate and action rate, "Can't judge" rate and coverage, questions, and merged duplicates.
``format_stats`` prints them as a compact table for ``prtrail stats``.

Demo replays are left out by default, because they are the same recorded review every time.

A finding counts as **addressed** when a later review of the same PR (same repo and number, newer head
commit) exists and the finding's anchored lines changed between the two heads. That needs both commits
in a local clone; when git or a commit is missing it is skipped silently.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Optional

from .models import FEEDBACK_LABELS
from .store import Store

TARGETS = {
    "false_positive_rate": {"now": 0.20, "goal": 0.10},
    "action_rate": {"min": 0.50},
}
SHOWN = ("confirmed", "potential", "disputed")
DUPLICATE_PREFIX = "same problem as"
CHANGED_BY_ANSWER = "after your answer"


# ---------------------------------------------------------------------------
# small math
# ---------------------------------------------------------------------------


def percentile(values: Iterable[float], p: float) -> Optional[float]:
    """Linear interpolation between closest ranks (the usual spreadsheet and numpy default)."""
    xs = sorted(float(v) for v in values)
    if not xs:
        return None
    if len(xs) == 1:
        return xs[0]
    k = (len(xs) - 1) * (p / 100.0)
    lo = int(k)
    hi = min(lo + 1, len(xs) - 1)
    return xs[lo] + (xs[hi] - xs[lo]) * (k - lo)


def median(values: Iterable[float]) -> Optional[float]:
    return percentile(values, 50)


def mean(values: Iterable[float]) -> Optional[float]:
    xs = [float(v) for v in values]
    return sum(xs) / len(xs) if xs else None


def ratio(num: float, den: float) -> Optional[float]:
    return num / den if den else None


def parse_since(text: Optional[str], now: Optional[datetime] = None) -> Optional[datetime]:
    """``30d``, ``2w``, ``12h`` or a date like ``2026-12-01``. None for no limit."""
    if not text:
        return None
    now = now or datetime.now(timezone.utc)
    t = text.strip().lower()
    m = re.fullmatch(r"(\d+)\s*([hdw])", t)
    if m:
        n, unit = int(m.group(1)), m.group(2)
        return now - {"h": timedelta(hours=n), "d": timedelta(days=n), "w": timedelta(weeks=n)}[unit]
    try:
        dt = datetime.fromisoformat(text.strip())
    except ValueError:
        raise ValueError(f"Can't read --since {text!r}; use 30d, 2w, 12h or a date like 2026-12-01.")
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _when(iso: Any) -> Optional[datetime]:
    if not iso:
        return None
    try:
        dt = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def review_seconds(state: dict) -> Optional[float]:
    run = state.get("run") or {}
    start, end = _when(run.get("started_at")), _when(run.get("finished_at"))
    if start and end and end >= start:
        return (end - start).total_seconds()
    secs = float((state.get("cost") or {}).get("seconds") or 0)
    return secs or None


def shown_findings(state: dict) -> list[dict]:
    """Findings this review showed. A re-review's findings carried from the earlier review are counted there,
    not again here."""
    return [f for f in state.get("findings") or [] if f.get("status") in SHOWN and not f.get("carried")]


def feedback_label(f: dict) -> Optional[str]:
    fb = f.get("feedback")
    if isinstance(fb, dict) and fb.get("label") in FEEDBACK_LABELS:
        return fb["label"]
    return None


def is_duplicate(f: dict) -> bool:
    return (f.get("demoted_reason") or "").strip().lower().startswith(DUPLICATE_PREFIX)


# ---------------------------------------------------------------------------
# addressed: anchored lines changed in a later review's head
# ---------------------------------------------------------------------------

_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+\d+(?:,\d+)? @@")


def parse_old_ranges(diff_text: str) -> dict[str, list[tuple[int, int]]]:
    """Old-side line ranges touched per file in ``git diff -U0`` output.

    ``(a, 0)`` is a pure insertion after old line ``a``.
    """
    out: dict[str, list[tuple[int, int]]] = {}
    path: Optional[str] = None
    for line in diff_text.splitlines():
        if line.startswith("--- "):
            raw = line[4:].strip()
            path = raw[2:] if raw.startswith("a/") else (None if raw == "/dev/null" else raw)
            if path is not None:
                out.setdefault(path, [])
        elif line.startswith("@@") and path is not None:
            m = _HUNK.match(line)
            if m:
                start = int(m.group(1))
                count = int(m.group(2)) if m.group(2) is not None else 1
                out[path].append((start, count))
    return out


def lines_touched(ranges: list[tuple[int, int]], first: int, last: int) -> bool:
    for start, count in ranges:
        if count == 0:
            # an insertion right before, inside or right after the anchored lines
            if first - 1 <= start <= last:
                return True
        elif start <= last and start + count - 1 >= first:
            return True
    return False


def _git_diff(repo_dirs: list[str], old: str, new: str) -> Optional[str]:
    try:
        from .engine.gitutil import run_git
    except Exception:
        return None
    import os

    for d in repo_dirs:
        if not d or not os.path.isdir(d):
            continue
        try:
            for sha in (old, new):
                run_git(["cat-file", "-e", f"{sha}^{{commit}}"], d)
            return run_git(["diff", "-U0", "--no-color", "--no-ext-diff", "--no-renames", old, new], d)
        except Exception:
            continue
    return None


def _repo_dirs(*states: dict) -> list[str]:
    out: list[str] = []
    for st in states:
        m = ((st.get("run") or {}).get("manifest") or {})
        for k in ("repo_path", "repo_dir"):
            v = m.get(k)
            if v and v not in out:
                out.append(str(v))
    return out


def addressed_findings(states: list[dict], all_states: Optional[list[dict]] = None,
                       diff: Any = None) -> dict[str, set[str]]:
    """Session id -> ids of findings whose anchored lines changed in a later review of the same PR.

    Sessions with no later review, or whose commits can't be compared, are left out, so the result
    also says which reviews could be measured this way. ``diff(repo_dirs, old, new)`` is injectable
    for tests; by default it runs ``git diff -U0`` in the cached clone.
    """
    diff = diff or _git_diff
    pool = all_states if all_states is not None else states
    cache: dict[tuple[str, str], Optional[dict[str, list[tuple[int, int]]]]] = {}
    out: dict[str, set[str]] = {}
    for st in states:
        pr = st.get("pr") or {}
        repo, number, head = pr.get("repo"), pr.get("number"), pr.get("head_sha")
        if not repo or number is None or not head:
            continue
        created = _when(st.get("created_at"))
        later = [o for o in pool if o is not st
                 and (o.get("pr") or {}).get("repo") == repo and (o.get("pr") or {}).get("number") == number
                 and (o.get("pr") or {}).get("head_sha") and (o.get("pr") or {}).get("head_sha") != head
                 and created is not None and (_when(o.get("created_at")) or created) > created]
        if not later:
            continue
        newest = max(later, key=lambda o: _when(o.get("created_at")) or created)
        new_head = newest["pr"]["head_sha"]
        key = (head, new_head)
        if key not in cache:
            text = diff(_repo_dirs(st, newest), head, new_head)
            cache[key] = parse_old_ranges(text) if text is not None else None
        ranges = cache[key]
        if ranges is None:
            continue
        hit: set[str] = set()
        for f in st.get("findings") or []:
            line = f.get("line")
            if not f.get("anchored", True) or not isinstance(line, int) or not f.get("file"):
                continue
            last = f.get("end_line") if isinstance(f.get("end_line"), int) else line
            if lines_touched(ranges.get(f["file"], []), line, max(line, last)):
                hit.add(f["id"])
        out[st.get("id", "")] = hit
    return out


# ---------------------------------------------------------------------------
# questions: which answers changed a finding
# ---------------------------------------------------------------------------


def question_counts(state: dict, events: list[dict]) -> dict[str, int]:
    qs = state.get("questions") or []
    changed: set[str] = set()
    current: Optional[str] = None
    for ev in events:
        path, value = ev.get("path"), ev.get("value")
        if path == "questions" and isinstance(value, dict) and value.get("status") == "answered":
            current = value.get("id")
        elif path == "findings" and current and CHANGED_BY_ANSWER in (ev.get("label") or ""):
            changed.add(current)
    answered = {q.get("id") for q in qs if q.get("status") == "answered"}
    return {
        "asked": len(qs),
        "answered": len(answered),
        "skipped": sum(1 for q in qs if q.get("status") == "skipped"),
        "changed_a_finding": len(changed & answered),
    }


# ---------------------------------------------------------------------------
# the whole report
# ---------------------------------------------------------------------------


def _target_status(value: Optional[float], *, at_most: Optional[float] = None,
                   above: Optional[float] = None) -> str:
    if value is None:
        return "no data"
    if at_most is not None:
        return "met" if value <= at_most else "not met"
    if above is not None:
        return "met" if value > above else "not met"
    return ""


def _round(x: Optional[float], n: int = 4) -> Optional[float]:
    return None if x is None else round(x, n)


def compute_stats(store: Store, *, repo: Optional[str] = None, since: Optional[str] = None,
                  include_replays: bool = False, now: Optional[datetime] = None,
                  diff: Any = None) -> dict[str, Any]:
    cutoff = parse_since(since, now)
    everything: list[tuple[dict, dict]] = []
    for row in store.list_sessions():
        everything.append((row, store.get_state(row["id"])))
    pool = [st for row, st in everything if include_replays or row.get("source") == "live"]
    picked: list[tuple[dict, dict]] = []
    skipped_replays = 0
    for row, st in everything:
        if not include_replays and row.get("source") != "live":
            skipped_replays += 1
            continue
        if repo and (st.get("pr") or {}).get("repo") != repo:
            continue
        if cutoff is not None:
            created = _when(st.get("created_at"))
            if created is None or created < cutoff:
                continue
        picked.append((row, st))
    states = [st for _, st in picked]
    finished = [st for st in states if (st.get("run") or {}).get("status") == "done"]

    # time and cost
    secs = [s for s in (review_seconds(st) for st in finished) if s is not None]
    costs = [float((st.get("cost") or {}).get("usd") or 0) for st in finished]

    groups: dict[tuple[str, str], list[dict]] = {}
    for st in states:
        run = st.get("run") or {}
        backend = run.get("backend") or ("replay" if run.get("mode") == "replay" else "unknown")
        groups.setdefault((backend, run.get("model") or "unknown"), []).append(st)
    by_backend = []
    for (backend, model), items in sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        done = [st for st in items if (st.get("run") or {}).get("status") == "done"]
        g_secs = [s for s in (review_seconds(st) for st in done) if s is not None]
        g_costs = [float((st.get("cost") or {}).get("usd") or 0) for st in done]
        by_backend.append({
            "backend": backend, "model": model, "reviews": len(items), "finished": len(done),
            "median_seconds": _round(median(g_secs), 1), "median_usd": _round(median(g_costs)),
            "total_usd": _round(sum(g_costs)),
        })

    # estimate against actual
    est_rows = []
    for st in finished:
        e = (st.get("run") or {}).get("estimate") or {}
        usd = e.get("usd")
        if not (isinstance(usd, (list, tuple)) and len(usd) == 2):
            continue
        lo, hi = float(usd[0]), float(usd[1])
        actual = float((st.get("cost") or {}).get("usd") or 0)
        est_rows.append((lo, hi, actual))
    estimate = {
        "reviews": len(est_rows),
        "within": sum(1 for lo, hi, a in est_rows if lo <= a <= hi),
        "over": sum(1 for lo, hi, a in est_rows if a > hi),
        "under": sum(1 for lo, hi, a in est_rows if a < lo),
        "median_actual_over_high": _round(median(a / hi for lo, hi, a in est_rows if hi > 0), 3),
        "median_estimate_high_usd": _round(median(hi for _, hi, _ in est_rows)),
        "median_actual_usd": _round(median(a for _, _, a in est_rows)),
    }

    # findings and feedback
    counts = {label: 0 for label in FEEDBACK_LABELS}
    for st in states:
        for f in st.get("findings") or []:
            label = feedback_label(f)
            if label:
                counts[label] += 1
    rated = sum(counts.values())
    addressed = addressed_findings(states, pool, diff)
    measured = shown_total = acted = addressed_total = 0
    for st in states:
        sid = st.get("id", "")
        shown = shown_findings(st)
        has_feedback = any(feedback_label(f) for f in st.get("findings") or [])
        if not (has_feedback or sid in addressed):
            continue
        measured += 1
        shown_total += len(shown)
        hit = addressed.get(sid, set())
        addressed_total += sum(1 for f in shown if f["id"] in hit)
        acted += sum(1 for f in shown if feedback_label(f) == "useful" or f["id"] in hit)
    fp = ratio(counts["not-useful"] + counts["nit"], rated)
    action = ratio(acted, shown_total)

    shown_per = [len(shown_findings(st)) for st in finished]
    dupes = [sum(1 for f in st.get("findings") or [] if is_duplicate(f)) for st in finished]

    # verdicts and coverage
    cant = sum(1 for st in finished if (st.get("verdict") or {}).get("label") == "Can't judge")
    cov = []
    for st in finished:
        c = st.get("coverage") or {}
        total = c.get("logic_lines_total") or 0
        if total:
            cov.append(min(1.0, (c.get("logic_lines_done") or 0) / total))

    # questions
    q = {"asked": 0, "answered": 0, "skipped": 0, "changed_a_finding": 0}
    for row, st in picked:
        try:
            events = store.events_after(row["id"], 0)
        except Exception:
            events = []
        for k, v in question_counts(st, events).items():
            q[k] += v

    return {
        "filters": {"repo": repo or "", "since": since or "", "include_replays": include_replays,
                    "replays_left_out": skipped_replays},
        "reviews": len(states),
        "finished": len(finished),
        "by_backend": by_backend,
        "time_seconds": {"median": _round(median(secs), 1), "p90": _round(percentile(secs, 90), 1),
                         "reviews": len(secs)},
        "cost_usd": {"median": _round(median(costs)), "p90": _round(percentile(costs, 90)),
                     "total": _round(sum(costs))},
        "estimate": estimate,
        "findings": {
            "shown_per_review": _round(mean(shown_per), 2),
            "shown_total": sum(shown_per),
            "duplicates_merged_total": sum(dupes),
            "duplicates_merged_per_review": _round(mean(dupes), 2),
        },
        "feedback": {
            "counts": counts,
            "rated": rated,
            "false_positive_rate": _round(fp),
            "trade_off_share": _round(ratio(counts["trade-off"], rated)),
            "action_rate": _round(action),
            "acted": acted,
            "addressed": addressed_total,
            "shown_in_measured_reviews": shown_total,
            "measured_reviews": measured,
        },
        "verdicts": {"cant_judge": cant, "cant_judge_rate": _round(ratio(cant, len(finished))),
                     "mean_coverage": _round(mean(cov))},
        "questions": q,
        "targets": {
            "false_positive_rate": {**TARGETS["false_positive_rate"],
                                    "status": _target_status(fp, at_most=TARGETS["false_positive_rate"]["now"]),
                                    "goal_status": _target_status(fp, at_most=TARGETS["false_positive_rate"]["goal"])},
            "action_rate": {**TARGETS["action_rate"],
                            "status": _target_status(action, above=TARGETS["action_rate"]["min"])},
        },
    }


# ---------------------------------------------------------------------------
# text output
# ---------------------------------------------------------------------------


def _pct(x: Optional[float]) -> str:
    return "n/a" if x is None else f"{round(x * 100)}%"


def _usd(x: Optional[float]) -> str:
    return "n/a" if x is None else f"${x:.2f}"


def _dur(s: Optional[float]) -> str:
    if s is None:
        return "n/a"
    s = int(round(s))
    return f"{s // 60}m {s % 60:02d}s" if s >= 60 else f"{s}s"


def format_stats(st: dict) -> str:
    f = st["filters"]
    scope = []
    if f["repo"]:
        scope.append(f["repo"])
    if f["since"]:
        scope.append(f"since {f['since']}")
    head = "prtrail stats" + (f" ({', '.join(scope)})" if scope else "") + ", local only"
    lines = [head, ""]
    if not st["reviews"]:
        lines.append("No reviews match yet. Run `prtrail review <PR>`; demo replays are not counted.")
        return "\n".join(lines) + "\n"

    def row(label: str, value: str, note: str = "") -> None:
        lines.append(f"  {label:<24} {value:<18} {note}".rstrip())

    lines.append("Reviews")
    row("reviews", f"{st['reviews']}", f"{st['finished']} finished")
    t, c = st["time_seconds"], st["cost_usd"]
    row("review time", f"{_dur(t['median'])} median", f"p90 {_dur(t['p90'])}")
    row("cost", f"{_usd(c['median'])} median", f"p90 {_usd(c['p90'])}, total {_usd(c['total'])}")
    e = st["estimate"]
    if e["reviews"]:
        row("estimate vs actual", f"{e['within']} of {e['reviews']} in range",
            f"{e['over']} over, {e['under']} under, actual is {_pct(e['median_actual_over_high'])} of the high end")
    else:
        row("estimate vs actual", "n/a", "estimates are saved from now on")
    lines.append("")
    lines.append("By backend and model")
    for b in st["by_backend"]:
        lines.append(f"  {b['backend'] + ', ' + b['model']:<42} {b['reviews']} reviews, median "
                     f"{_dur(b['median_seconds'])}, {_usd(b['median_usd'])}")
    lines.append("")
    fd, fb = st["findings"], st["feedback"]
    tg = st["targets"]
    lines.append("Findings and feedback")
    row("shown per review", f"{fd['shown_per_review'] if fd['shown_per_review'] is not None else 'n/a'}",
        f"{fd['shown_total']} shown in finished reviews")
    row("duplicates merged", f"{fd['duplicates_merged_per_review'] if fd['duplicates_merged_per_review'] is not None else 'n/a'} per review",
        f"{fd['duplicates_merged_total']} in all")
    cn = fb["counts"]
    row("feedback given", f"{fb['rated']}",
        f"useful {cn['useful']}, not useful {cn['not-useful']}, trade-off {cn['trade-off']}, nit {cn['nit']}")
    row("false positive rate", _pct(fb["false_positive_rate"]),
        f"target 20% or less now, 10% goal: {tg['false_positive_rate']['status']}")
    row("action rate", _pct(fb["action_rate"]),
        f"target over 50%: {tg['action_rate']['status']} "
        f"({fb['acted']} of {fb['shown_in_measured_reviews']} shown, {fb['addressed']} addressed later)")
    row("trade-off share", _pct(fb["trade_off_share"]))
    lines.append("")
    v, q = st["verdicts"], st["questions"]
    lines.append("Verdicts and questions")
    row("Can't judge", _pct(v["cant_judge_rate"]), f"{v['cant_judge']} of {st['finished']} finished")
    row("mean logic coverage", _pct(v["mean_coverage"]))
    row("questions", f"{q['answered']} of {q['asked']} answered",
        f"{q['skipped']} skipped, {q['changed_a_finding']} answers changed a finding")
    lines.append("")
    if f["replays_left_out"] and not f["include_replays"]:
        lines.append(f"{f['replays_left_out']} demo replay(s) left out. Action rate counts reviews you gave "
                     "feedback on or reviewed again.")
    else:
        lines.append("Action rate counts reviews you gave feedback on or reviewed again.")
    return "\n".join(lines) + "\n"
