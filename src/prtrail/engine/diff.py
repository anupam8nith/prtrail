"""Diff from local git, parsed into files and hunks.

The diff always comes from ``git diff base...head`` in the local repo, so the
size limits of GitHub's diff API never apply.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

from .gitutil import run_git


@dataclass
class Hunk:
    old_start: int
    old_len: int
    new_start: int
    new_len: int
    header: str = ""
    lines: list[tuple[str, str]] = field(default_factory=list)  # ("+"|"-"|" ", text)


@dataclass
class FileDiff:
    path: str                      # path at head (or base path for deletions)
    old_path: Optional[str] = None
    change: str = "modified"       # added | modified | deleted | renamed
    binary: bool = False
    hunks: list[Hunk] = field(default_factory=list)
    added_lines: list[int] = field(default_factory=list)    # head line numbers
    removed_lines: list[int] = field(default_factory=list)  # base line numbers
    removed_anchors: list[int] = field(default_factory=list)  # head line where each removed line sat

    @property
    def additions(self) -> int:
        return len(self.added_lines)

    @property
    def deletions(self) -> int:
        return len(self.removed_lines)

    def changed_head_lines(self) -> list[int]:
        """Head lines that are new, plus the head positions of removed lines."""
        return sorted(set(self.added_lines) | set(self.removed_anchors))


_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(.*)$")


def _unquote(p: str) -> str:
    p = p.strip()
    if p.startswith('"') and p.endswith('"'):
        p = bytes(p[1:-1], "utf-8").decode("unicode_escape").encode("latin-1").decode("utf-8", "replace")
    return p


def parse_diff(text: str) -> list[FileDiff]:
    files: list[FileDiff] = []
    cur: Optional[FileDiff] = None
    hunk: Optional[Hunk] = None
    old_no = new_no = 0
    for raw in text.splitlines():
        if raw.startswith("diff --git "):
            m = re.match(r'^diff --git (?:"?a/(.+?)"?) (?:"?b/(.+?)"?)$', raw)
            a = _unquote(m.group(1)) if m else ""
            b = _unquote(m.group(2)) if m else ""
            cur = FileDiff(path=b or a, old_path=a or None)
            files.append(cur)
            hunk = None
            continue
        if cur is None:
            continue
        if hunk is None or not (raw[:1] in ("+", "-", " ", "\\") and not raw.startswith(("+++ ", "--- "))):
            if raw.startswith("new file mode"):
                cur.change = "added"
                continue
            if raw.startswith("deleted file mode"):
                cur.change = "deleted"
                continue
            if raw.startswith("rename from "):
                cur.old_path = _unquote(raw[len("rename from "):])
                cur.change = "renamed"
                continue
            if raw.startswith("rename to "):
                cur.path = _unquote(raw[len("rename to "):])
                cur.change = "renamed"
                continue
            if raw.startswith("Binary files ") or raw.startswith("GIT binary patch"):
                cur.binary = True
                continue
            if raw.startswith("--- "):
                continue
            if raw.startswith("+++ "):
                tgt = raw[4:].strip()
                if tgt != "/dev/null":
                    tgt = _unquote(tgt)
                    cur.path = tgt[2:] if tgt.startswith("b/") else tgt
                continue
            m = _HUNK.match(raw)
            if m:
                hunk = Hunk(old_start=int(m.group(1)), old_len=int(m.group(2) or 1),
                            new_start=int(m.group(3)), new_len=int(m.group(4) or 1),
                            header=m.group(5).strip())
                cur.hunks.append(hunk)
                old_no, new_no = hunk.old_start, hunk.new_start
                continue
            continue
        tag, body = raw[:1], raw[1:]
        if tag == "\\":
            continue
        hunk.lines.append((tag, body))
        if tag == "+":
            cur.added_lines.append(new_no)
            new_no += 1
        elif tag == "-":
            cur.removed_lines.append(old_no)
            cur.removed_anchors.append(max(1, new_no))
            old_no += 1
        else:
            old_no += 1
            new_no += 1
    for f in files:
        if f.change == "modified" and f.old_path and f.old_path != f.path:
            f.change = "renamed"
        if f.change == "deleted" and f.old_path:
            f.path = f.old_path
        if f.change == "deleted":
            f.removed_anchors = []
    return files


def git_diff(repo_path: str, base: str, head: str) -> str:
    return run_git(["diff", "--no-color", "--no-ext-diff", "-M", "--unified=3", f"{base}...{head}"], repo_path)


def numstat(repo_path: str, base: str, head: str) -> dict[str, tuple[int, int]]:
    out = run_git(["diff", "--numstat", "-M", f"{base}...{head}"], repo_path)
    res: dict[str, tuple[int, int]] = {}
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) >= 3:
            a, d, p = parts[0], parts[1], parts[-1]
            if "=>" in p:
                m = re.match(r"(.*)\{(.*) => (.*)\}(.*)", p)
                p = (m.group(1) + m.group(3) + m.group(4)).replace("//", "/") if m else p.split(" => ")[-1]
            res[p] = (int(a) if a.isdigit() else 0, int(d) if d.isdigit() else 0)
    return res


def load_diff(repo_path: str, base: str, head: str) -> list[FileDiff]:
    return parse_diff(git_diff(repo_path, base, head))
