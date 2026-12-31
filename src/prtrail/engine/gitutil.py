"""Small, safe wrappers around git and gh, plus read-only access to code at a commit.

Every git call passes ``-c core.hooksPath=/dev/null`` so the reviewed repo's
own hooks never run.
"""

from __future__ import annotations

import fnmatch
import os
import re
import subprocess
from pathlib import Path
from typing import Iterable, Optional

from ..procutil import TEXT

SAFE = ["-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", "-c", "protocol.file.allow=always"]

SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "env", "__pycache__", ".mypy_cache",
             ".pytest_cache", ".tox", "dist", "build", ".next", ".prtrail", "site-packages"}


class GitError(RuntimeError):
    pass


def run_git(args: list[str], cwd: str | os.PathLike, *, check: bool = True, input: str | None = None) -> str:
    cmd = ["git", *SAFE, *args]
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env.pop("GIT_DIR", None)
    proc = subprocess.run(cmd, cwd=str(cwd), capture_output=True, input=input, env=env,
                          **TEXT)
    if check and proc.returncode != 0:
        raise GitError(f"git {' '.join(args)} failed: {proc.stderr.strip()[:500]}")
    return proc.stdout


def run_gh(args: list[str], cwd: str | os.PathLike | None = None, *, input: str | None = None) -> str:
    """Run the user's own ``gh`` (their GitHub identity). ``input`` is sent on stdin, for ``gh api --input -``."""
    proc = subprocess.run(["gh", *args], cwd=str(cwd) if cwd else None, capture_output=True,
                          input=input, **TEXT)
    if proc.returncode != 0:
        raise GitError(f"gh {' '.join(args)} failed: {proc.stderr.strip()[:500]}")
    return proc.stdout


def prtrail_home() -> Path:
    return Path(os.environ.get("PRTRAIL_HOME") or Path.home() / ".prtrail")


class CodeSource:
    """Read-only view of the repository at one commit.

    Uses the worktree on disk when it exists, otherwise ``git show`` /
    ``git grep`` against ``repo_path`` at ``sha``. All paths are repo-relative and
    may not escape the root.
    """

    def __init__(self, *, root: str | None = None, repo_path: str | None = None, sha: str | None = None):
        self.root = Path(root).resolve() if root and Path(root).is_dir() else None
        self.repo_path = repo_path
        self.sha = sha
        self._cache: dict[str, Optional[str]] = {}
        self._files: Optional[list[str]] = None

    # -- safety ---------------------------------------------------------
    def safe_rel(self, path: str) -> str:
        if not isinstance(path, str) or not path.strip():
            raise ValueError("empty path")
        p = path.strip().replace("\\", "/")
        if p.startswith("/") or re.match(r"^[A-Za-z]:", p):
            if self.root and p.startswith(str(self.root) + "/"):
                p = p[len(str(self.root)) + 1:]
            else:
                raise ValueError("absolute paths are not allowed")
        parts = []
        for part in p.split("/"):
            if part in ("", "."):
                continue
            if part == "..":
                raise ValueError("path escapes the repository")
            parts.append(part)
        if not parts:
            raise ValueError("empty path")
        rel = "/".join(parts)
        if self.root:
            full = (self.root / rel).resolve()
            if full != self.root and self.root not in full.parents:
                raise ValueError("path escapes the repository")
        return rel

    # -- reading --------------------------------------------------------
    def read(self, path: str) -> Optional[str]:
        try:
            rel = self.safe_rel(path)
        except ValueError:
            return None
        if rel in self._cache:
            return self._cache[rel]
        text: Optional[str] = None
        if self.root:
            f = self.root / rel
            if f.is_file():
                try:
                    data = f.read_bytes()
                    text = None if b"\0" in data[:4096] else data.decode("utf-8", errors="replace")
                except OSError:
                    text = None
        elif self.repo_path and self.sha:
            try:
                text = run_git(["show", f"{self.sha}:{rel}"], self.repo_path)
            except GitError:
                text = None
        self._cache[rel] = text
        return text

    def lines(self, path: str) -> list[str]:
        t = self.read(path)
        return t.splitlines() if t is not None else []

    def files(self) -> list[str]:
        if self._files is not None:
            return self._files
        out: list[str] = []
        if self.root:
            for dirpath, dirnames, filenames in os.walk(self.root):
                dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")]
                for fn in filenames:
                    full = Path(dirpath) / fn
                    out.append(str(full.relative_to(self.root)).replace("\\", "/"))
                if len(out) > 50000:
                    break
        elif self.repo_path and self.sha:
            try:
                txt = run_git(["ls-tree", "-r", "--name-only", self.sha], self.repo_path)
                out = [l for l in txt.splitlines()
                       if l and not any(seg in SKIP_DIRS for seg in l.split("/")[:-1])]
            except GitError:
                out = []
        out.sort()
        self._files = out
        return out

    def glob(self, pattern: str) -> list[str]:
        pattern = (pattern or "**/*").strip().lstrip("./") or "**/*"
        res = []
        for f in self.files():
            if _glob_match(f, pattern):
                res.append(f)
        return res

    def grep(self, pattern: str, path_glob: str = "**/*", max_matches: int = 200) -> list[tuple[str, int, str]]:
        try:
            rx = re.compile(pattern)
        except re.error:
            rx = re.compile(re.escape(pattern))
        hits: list[tuple[str, int, str]] = []
        for f in self.glob(path_glob or "**/*"):
            text = self.read(f)
            if text is None or len(text) > 2_000_000:
                continue
            for i, line in enumerate(text.splitlines(), 1):
                if rx.search(line):
                    hits.append((f, i, line[:300]))
                    if len(hits) >= max_matches:
                        return hits
        return hits


def _glob_match(path: str, pattern: str) -> bool:
    if fnmatch.fnmatch(path, pattern):
        return True
    if pattern.startswith("**/") and fnmatch.fnmatch(path, pattern[3:]):
        return True
    if "/" not in pattern and fnmatch.fnmatch(path.rsplit("/", 1)[-1], pattern):
        return True
    # translate ** to match across directories
    rx = re.escape(pattern).replace(r"\*\*/", "(?:.*/)?").replace(r"\*\*", ".*").replace(r"\*", "[^/]*").replace(r"\?", "[^/]")
    return re.fullmatch(rx, path) is not None


def iter_numbered(lines: Iterable[str], start: int) -> str:
    out = []
    n = start
    for line in lines:
        out.append(f"{n:5d} | {line}")
        n += 1
    return "\n".join(out)
