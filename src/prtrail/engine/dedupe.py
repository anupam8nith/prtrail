"""Merge duplicate candidate findings before the disprove step.

A walk sees the same problem from several steps: the caller that inserts a
column and the model that lacks it, or the same unchecked value read in three
places. Shown twice, one bug takes two of the few visible slots and a real
issue drops out of view; disproved twice, it costs twice.

Grouping is cheap and local first (same file and nearby lines, matching titles,
the same quoted code). An optional model pass can join groups the words alone
miss; it only ever joins candidates, never splits them, and its answer is
checked against the ids it was given.
"""

from __future__ import annotations

import re
from difflib import SequenceMatcher
from typing import Any, Callable, Iterable, Optional

SEV_RANK = {"critical": 4, "high": 3, "medium": 2, "low": 1}

_STOP = {
    "a", "an", "the", "is", "are", "be", "to", "of", "in", "on", "for", "and", "or", "not", "no", "with", "when",
    "if", "it", "its", "this", "that", "can", "may", "could", "will", "does", "do", "by", "as", "at", "from",
    "but", "so", "than", "then", "into", "before", "after", "without", "missing", "never", "any", "all",
}


def _tokens(text: str) -> set[str]:
    words = re.findall(r"[a-z0-9_]+", (text or "").lower())
    out = set()
    for w in words:
        if w in _STOP or len(w) < 2:
            continue
        # light stemming so "inserts" and "inserted" meet
        for suf in ("ing", "ed", "s"):
            if len(w) > 4 and w.endswith(suf) and not w.endswith("ss"):
                w = w[: -len(suf)]
                break
        out.add(w)
    return out


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _norm_quote(q: str) -> str:
    return re.sub(r"\s+", " ", (q or "").strip())


def _line(f: dict) -> Optional[int]:
    v = f.get("line") or f.get("_hint_line")
    return int(v) if isinstance(v, int) or (isinstance(v, str) and v.isdigit()) else None


def is_duplicate(a: dict, b: dict) -> bool:
    """True when two candidates very likely describe the same problem."""
    ta, tb = _tokens(a.get("title", "")), _tokens(b.get("title", ""))
    title_sim = _jaccard(ta, tb)
    qa, qb = _norm_quote(a.get("quote", "")), _norm_quote(b.get("quote", ""))
    same_file = a.get("file") == b.get("file")
    if qa and qb and len(qa) >= 12 and len(qb) >= 12:
        if qa == qb or (same_file and SequenceMatcher(None, qa, qb).ratio() >= 0.9):
            return title_sim >= 0.2 or same_file
    if same_file:
        la, lb = _line(a), _line(b)
        if la is not None and lb is not None and abs(la - lb) <= 3 and title_sim >= 0.3:
            return True
        if title_sim >= 0.6:
            return True
        ca, cb = _tokens(a.get("chain", "")), _tokens(b.get("chain", ""))
        if title_sim >= 0.4 and _jaccard(ca, cb) >= 0.45:
            return True
        return False
    # different files: only near-identical titles in the same area
    return title_sim >= 0.75 and a.get("area") == b.get("area")


def _find(parent: dict[str, str], x: str) -> str:
    while parent[x] != x:
        parent[x] = parent[parent[x]]
        x = parent[x]
    return x


def group(findings: list[dict], extra_pairs: Iterable[tuple[str, str]] = ()) -> list[list[dict]]:
    """Group candidates into sets of duplicates (singletons included), stable in input order."""
    ids = [f["id"] for f in findings]
    parent = {i: i for i in ids}

    def union(x: str, y: str) -> None:
        rx, ry = _find(parent, x), _find(parent, y)
        if rx != ry:
            parent[ry] = rx

    for i, a in enumerate(findings):
        for b in findings[i + 1:]:
            if is_duplicate(a, b):
                union(a["id"], b["id"])
    for x, y in extra_pairs:
        if x in parent and y in parent:
            union(x, y)
    groups: dict[str, list[dict]] = {}
    for f in findings:
        groups.setdefault(_find(parent, f["id"]), []).append(f)
    return list(groups.values())


def pick_primary(members: list[dict]) -> dict:
    """The candidate to keep: highest severity, then anchored, then the fullest reasoning."""
    return sorted(members, key=lambda f: (-SEV_RANK.get(f.get("severity", "low"), 1), not f.get("anchored"),
                                          -len(f.get("chain", "") or ""), f["id"]))[0]


def model_pairs(llm_call: Callable[..., Any], findings: list[dict], *, system: str, output_tool: dict,
                prompt: Callable[[list[dict]], str]) -> list[tuple[str, str]]:
    """Ask the model which candidates are the same underlying problem. Returns id pairs to join.

    Any failure returns no pairs: the local grouping still stands.
    """
    if len(findings) < 3:
        return []
    try:
        res = llm_call(system=system, user=prompt(findings), output_tool=output_tool)
    except Exception:
        return []
    data = getattr(res, "data", None)
    if not isinstance(data, dict):
        return []
    known = {f["id"] for f in findings}
    pairs: list[tuple[str, str]] = []
    for g in data.get("groups") or []:
        if not isinstance(g, list):
            continue
        members = [str(x) for x in g if str(x) in known]
        for other in members[1:]:
            pairs.append((members[0], other))
    return pairs
