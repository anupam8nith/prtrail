"""Re-review: review only the commits pushed since an earlier finished review of the same PR.

The top complaint about AI reviewers is the re-review loop: every push re-reviews the whole diff and
raises new nits on code that already passed. A prtrail re-review does the opposite:

* only the new commits' diff is walked (old head to new head, restricted to lines that are still part
  of the PR, so a merge from main or a rebase does not drag unrelated code in);
* each earlier shown finding is re-checked against the new head: unchanged code means still open (no
  model call), changed code gets one fix-check call, a removed file means fixed;
* a new finding on a line the new commits did not change is not shown, unless its chain says which
  changed line breaks it.

The helpers here use only local git, never a model, so the estimate can use them too.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Optional

from .diff import FileDiff, parse_diff
from .gitutil import run_git

SHOWN = ("confirmed", "potential", "disputed")
WINDOW = 5          # lines around a finding that count as "its code" when no enclosing function is known
BROKEN_BY = re.compile(r"^\s*Broken by the change at `?([^\s:`]+):(\d+)`?", re.I)


def load_direct_diff(repo_path: str, old: str, new: str) -> list[FileDiff]:
    """The tree diff from ``old`` to ``new`` (two dots, not the merge base), in new-head line numbers."""
    text = run_git(["diff", "--no-color", "--no-ext-diff", "-M", "--unified=3", old, new], repo_path)
    return parse_diff(text)


def commits_between(repo_path: str, old: str, new: str) -> int:
    out = run_git(["rev-list", "--count", f"{old}..{new}"], repo_path, check=False).strip()
    return int(out) if out.isdigit() else 0


def restrict_to_new(pr_diffs: list[FileDiff], direct: list[FileDiff]) -> list[FileDiff]:
    """The PR's diff, keeping only lines the new commits changed.

    A line counts when it is changed in the PR (base to new head) and in the new commits (old head to
    new head). Lines the new commits brought in from the base branch (a merge from main, a rebase) are
    not PR changes, so they drop out; a PR line the new commits reverted to the base drops out too.
    """
    by_path = {d.path: d for d in direct}
    out: list[FileDiff] = []
    for d in pr_diffs:
        n = by_path.get(d.path)
        if n is None:
            continue
        if d.change == "deleted" or d.binary:
            if n.change == d.change or d.binary:
                out.append(d)
            continue
        allowed = set(n.changed_head_lines())
        added = [ln for ln in d.added_lines if ln in allowed]
        pairs = [(r, a) for r, a in zip(d.removed_lines, d.removed_anchors) if a in allowed]
        if not added and not pairs:
            continue
        out.append(FileDiff(path=d.path, old_path=d.old_path, change=d.change, binary=d.binary, hunks=d.hunks,
                            added_lines=added, removed_lines=[r for r, _ in pairs],
                            removed_anchors=[a for _, a in pairs]))
    return out


def changed_lines(direct: Iterable[FileDiff]) -> dict[str, set[int]]:
    """New-head lines the new commits changed, per file (added lines and where removed lines sat)."""
    return {d.path: set(d.changed_head_lines()) for d in direct if d.change != "deleted"}


def map_line(fd: Optional[FileDiff], old_line: int) -> int:
    """Where line ``old_line`` of the old head sits at the new head. A removed line maps to where it was."""
    if fd is None or not old_line:
        return old_line
    offset = 0
    for h in fd.hunks:
        o = h.old_start if h.old_len else h.old_start + 1
        n = h.new_start if h.new_len else h.new_start + 1
        if old_line < o:
            break
        for tag, _ in h.lines:
            if tag == " ":
                if o == old_line:
                    return n
                o += 1
                n += 1
            elif tag == "-":
                if o == old_line:
                    return max(1, n)
                o += 1
            elif tag == "+":
                n += 1
        offset = n - o
    return max(1, old_line + offset)


def direct_for(direct: Iterable[FileDiff], old_path: str) -> Optional[FileDiff]:
    """The new commits' diff of the file that was at ``old_path`` in the old head (follows renames)."""
    for d in direct:
        if (d.old_path or d.path) == old_path or (d.change == "deleted" and d.path == old_path):
            return d
    return None


@dataclass
class Placement:
    """Where an earlier finding stands at the new head, before any model call."""

    kind: str                   # open | moved | check | fixed
    file: str                   # file at the new head
    line: Optional[int]         # mapped line at the new head (None when unanchored)
    reason: str = ""


def place_finding(f: dict, direct: list[FileDiff],
                  unit_range: Optional[Callable[[str, int], Optional[tuple[int, int]]]] = None) -> Placement:
    """Decide what an earlier finding needs: still open as it is, moved, a fix check, or fixed (file removed).

    "Its code" is the enclosing function at the new head when ``unit_range`` knows it, otherwise the
    finding's lines plus ``WINDOW`` lines either side. Only a change inside that code costs a fix check.
    """
    old_file = f.get("file") or ""
    d = direct_for(direct, old_file)
    if d is None:
        return Placement("open", old_file, f.get("line"))
    if d.change == "deleted":
        return Placement("fixed", old_file, None, "The file was removed in the new commits, so the quoted code is gone.")
    new_file = d.path
    line = f.get("line")
    if not line:
        # unanchored earlier finding: any change in its file is worth a check
        return Placement("check", new_file, None) if d.changed_head_lines() else Placement("open", new_file, None)
    nl = map_line(d, int(line))
    span = max(0, int(f.get("end_line") or line) - int(line))
    rng = unit_range(new_file, nl) if unit_range else None
    lo, hi = rng if rng else (nl - WINDOW, nl + span + WINDOW)
    changed = set(d.changed_head_lines())
    if any(lo <= ln <= hi for ln in changed):
        return Placement("check", new_file, nl)
    moved = new_file != old_file or nl != int(line)
    return Placement("moved" if moved else "open", new_file, nl)


def touches_change(f: dict, changed: dict[str, set[int]]) -> bool:
    """True when a new finding sits on a line the new commits changed, or its chain names one that breaks it."""
    lines = changed.get(f.get("file") or "", set())
    a = f.get("line")
    if a:
        b = f.get("end_line") or a
        if any(a <= ln <= b for ln in lines):
            return True
    m = BROKEN_BY.match(f.get("chain") or "")
    if m:
        return int(m.group(2)) in changed.get(m.group(1), set())
    return False


# --------------------------------------------------------------------------
# Finding the earlier review
# --------------------------------------------------------------------------

def review_key(pr: dict) -> Optional[tuple]:
    """What makes two reviews "the same PR": repo and number, or repo and branch pair for --local."""
    repo = str(pr.get("repo") or "").lower()
    if not repo:
        return None
    if pr.get("number") is not None:
        return (repo, "pr", int(pr["number"]))
    head = str(pr.get("head_ref") or "")
    if not head or head.upper().startswith("HEAD") or re.fullmatch(r"[0-9a-f]{7,40}", head):
        return None
    return (repo, "local", str(pr.get("base_ref") or ""), head)


def find_previous(store: Any, pr: dict) -> Optional[dict]:
    """The newest finished live review of the same PR, as a state dict, or None."""
    key = review_key(pr)
    if key is None:
        return None
    best: Optional[dict] = None
    for s in store.list_sessions():
        if s.get("source") != "live" or s.get("status") != "done":
            continue
        st = store.get_state(s["id"])
        if review_key(st.get("pr") or {}) != key:
            continue
        if best is None or str(st.get("created_at") or "") > str(best.get("created_at") or ""):
            best = st
    return best


def previous_head(state: dict) -> str:
    m = (state.get("run") or {}).get("manifest") or {}
    return str(m.get("head_sha") or (state.get("pr") or {}).get("head_sha") or "")


def plan_counts(target: Any, previous: dict) -> dict[str, int]:
    """Counts for the estimate of a re-review, from local git only: no model, no worktree reads."""
    from .diff import load_diff
    from .gitutil import CodeSource
    from .triage import triage

    old = previous_head(previous)
    pr_diffs = load_diff(target.repo_path, target.base_sha, target.head_sha)
    direct = load_direct_diff(target.repo_path, old, target.head_sha)
    head = CodeSource(repo_path=target.repo_path, sha=target.head_sha)
    res = triage(restrict_to_new(pr_diffs, direct), read_head=head.read, read_base=lambda p: None, grep_code=None)
    logic = res.logic_lines
    total = sum(f.diff.additions + f.diff.deletions for f in res.files)
    shown = [f for f in previous.get("findings") or [] if f.get("status") in SHOWN]
    checks = sum(1 for f in shown if place_finding(f, direct).kind == "check")
    return {"files_total": len(res.files), "logic_files": len(res.logic_files), "logic_lines": logic,
            "other_lines": total - logic, "fast": int(res.fast), "rechecks": checks, "earlier_findings": len(shown),
            "commits": commits_between(target.repo_path, old, target.head_sha)}
