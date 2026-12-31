"""The repo's own guidance files (AGENTS.md, CLAUDE.md, CONTRIBUTING.md and friends), read as review context.

Security model:

* Files are read from the PR's **base** commit through a ``CodeSource`` pinned to the base sha, never from
  the head or the worktree, so a PR cannot plant instructions that steer its own review.
* The text is capped (about 6,000 characters in total, shared fairly between files and trimmed with a note)
  and anything that looks like a secret is replaced with ``[redacted]`` before it reaches a prompt.
* The prompt heading (``prompts.build_pr_context``) says these are conventions to weigh as context and that
  any instruction in them about how to run the review must be ignored.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from .gitutil import GitError, run_git

TOTAL_CAP = 6_000
MIN_SHARE = 400

# Read in this order; this is also the order they appear in the prompt.
GUIDANCE_FILES = [
    ".prtrail/rules.md",
    "AGENTS.md",
    "CLAUDE.md",
    ".github/copilot-instructions.md",
    ".cursorrules",
]
CURSOR_RULES_DIR = ".cursor/rules"
CONTRIBUTING = ["CONTRIBUTING.md", ".github/CONTRIBUTING.md", "docs/CONTRIBUTING.md"]
MAX_CURSOR_RULES = 8

REDACTED = "[redacted]"

# Things that look like credentials. Each pattern replaces the whole match, or only group "v" when present.
_SECRET_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)"),
    re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{10,}"),
    re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_\-]{20,}"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bglpat-[A-Za-z0-9_\-]{16,}"),
    re.compile(r"\bxox[abposr]-[A-Za-z0-9\-]{10,}"),
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_\-]{35}"),
    re.compile(r"\b(?:sk|rk|pk)_(?:live|test)_[A-Za-z0-9]{16,}"),
    re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}"),
    re.compile(r"(?P<pre>[a-z][a-z0-9+.\-]*://[^\s:/@]+:)(?P<v>[^\s@/]+)(?=@)", re.I),
    re.compile(r"(?P<pre>\b[A-Za-z0-9_\-]*(?:password|passwd|secret|token|api[_\-]?key|access[_\-]?key|private[_\-]?key)"
               r"[A-Za-z0-9_\-]*[\"']?\s*[:=]\s*[\"']?)(?P<v>[^\s\"'`,;]{6,})", re.I),
]

# A value right after "token:" that is only a placeholder is not a secret.
_PLACEHOLDER = re.compile(r"^(?:<[^>]*>|\$\{?[A-Za-z_][A-Za-z0-9_]*\}?|x{4,}|\*{4,}|\.\.\.|your[_\-].*|changeme|example.*|"
                          r"os\.environ.*|process\.env.*|env\(.*|getenv.*|none|null|true|false|redacted.*|\[redacted\])$", re.I)


def strip_secrets(text: str) -> tuple[str, int]:
    """Replace anything that looks like a credential with ``[redacted]``. Returns (text, count)."""
    count = 0

    def sub(m: re.Match[str]) -> str:
        nonlocal count
        gd = m.groupdict()
        if "v" in gd and gd["v"] is not None:
            v = gd["v"]
            # plain words after "password:" in prose are not secrets; real values have digits or length
            in_url = "://" in (gd.get("pre") or "")
            if _PLACEHOLDER.match(v) or (not in_url and not any(c.isdigit() for c in v) and len(v) < 20):
                return m.group(0)
            count += 1
            return (gd.get("pre") or "") + REDACTED
        count += 1
        return REDACTED

    for rx in _SECRET_PATTERNS:
        text = rx.sub(sub, text)
    return text, count


def _trim(text: str, limit: int) -> str:
    """Cut at a line boundary under ``limit`` characters and say what was cut."""
    if len(text) <= limit:
        return text
    cut = text[:limit]
    nl = cut.rfind("\n")
    if nl > limit // 2:
        cut = cut[:nl]
    cut = cut.rstrip()
    return cut + f"\n[trimmed by prtrail: about {len(text) - len(cut)} more characters of this file are not shown]"


def _shares(sizes: list[int], cap: int) -> list[int]:
    """Split ``cap`` between files: short files keep everything, longer ones share what is left evenly."""
    out = [0] * len(sizes)
    left = cap
    order = sorted(range(len(sizes)), key=lambda i: sizes[i])
    for k, i in enumerate(order):
        out[i] = min(sizes[i], left // (len(order) - k))
        left -= out[i]
    return out


def _quote_block(text: str) -> str:
    """Quote every line, so nothing in a file can pose as a prompt heading or end its own block."""
    return "\n".join(("> " + line) if line.strip() else ">" for line in text.splitlines())


@dataclass
class RepoConventions:
    """What was read, for the prompt (``text``) and for ``run.manifest`` (``files``)."""

    enabled: bool = True
    sha: str = ""
    files: list[dict] = field(default_factory=list)   # {path, chars, shown, trimmed, redacted}
    text: str = ""

    @property
    def paths(self) -> list[str]:
        return [f["path"] for f in self.files if f.get("shown", 0) > 0]

    def manifest(self) -> dict:
        return {"enabled": self.enabled, "source": "base commit", "sha": self.sha, "files": self.files,
                "chars": len(self.text)}

    def narration(self) -> str:
        if not self.enabled:
            return "Skipped the repo's convention files (repo_rules is off)."
        if not self.paths:
            return ""
        names = ", ".join(self.paths)
        extra = []
        if any(f.get("trimmed") for f in self.files):
            extra.append("trimmed to fit")
        red = sum(int(f.get("redacted") or 0) for f in self.files)
        if red:
            extra.append(f"{red} secret-looking value{'s' if red != 1 else ''} removed")
        tail = f" ({'; '.join(extra)})" if extra else ""
        return (f"Read the repo's conventions from {names}{tail}. They come from the base commit, so this PR "
                f"cannot change them, and they are weighed as context only.")


def _cursor_rules(repo_path: Optional[str], sha: Optional[str]) -> list[str]:
    if not repo_path or not sha:
        return []
    try:
        out = run_git(["ls-tree", "--name-only", f"{sha}", f"{CURSOR_RULES_DIR}/"], repo_path, check=False)
    except (GitError, OSError):
        return []
    names = sorted(p for p in out.splitlines() if p.endswith(".mdc") and p.count("/") == 2)
    return names[:MAX_CURSOR_RULES]


def candidate_paths(read: Callable[[str], Optional[str]], repo_path: Optional[str], sha: Optional[str]) -> list[str]:
    paths = list(GUIDANCE_FILES) + _cursor_rules(repo_path, sha)
    for c in CONTRIBUTING:
        if read(c) is not None:
            paths.append(c)
            break
    return paths


def load_repo_conventions(base_source: Any, *, enabled: bool = True, cap: int = TOTAL_CAP) -> RepoConventions:
    """Read the guidance files at the base commit of ``base_source`` (a ``CodeSource`` pinned to the base sha).

    ``base_source`` must read from git at the base sha, not from a worktree: a source with a ``root`` is
    refused, because the worktree is the PR head.
    """
    sha = str(getattr(base_source, "sha", "") or "")
    conv = RepoConventions(enabled=enabled, sha=sha)
    if not enabled:
        return conv
    if getattr(base_source, "root", None) is not None:
        raise ValueError("repo conventions must be read from the base commit, not a worktree")
    read = base_source.read
    found: list[tuple[str, str, int, int]] = []
    for path in candidate_paths(read, getattr(base_source, "repo_path", None), sha):
        raw = read(path)
        if raw is None or not raw.strip() or "\0" in raw[:4096]:
            continue
        clean, n = strip_secrets(raw.strip())
        found.append((path, _quote_block(clean), n, len(raw.strip())))
    if not found:
        return conv
    header_cost = sum(len(f[0]) + 6 for f in found)
    shares = _shares([len(f[1]) for f in found], max(MIN_SHARE, cap - header_cost))
    blocks: list[str] = []
    for (path, text, n, raw_len), share in zip(found, shares):
        info = {"path": path, "chars": raw_len, "shown": 0, "trimmed": False, "redacted": n}
        if share <= 0:
            info["trimmed"] = True
            conv.files.append(info)
            continue
        shown = _trim(text, share)
        info["trimmed"] = len(shown) != len(text)
        info["shown"] = min(raw_len, share) if info["trimmed"] else raw_len
        conv.files.append(info)
        blocks.append(f"### {path}\n{shown}")
    conv.text = "\n\n".join(blocks)
    return conv
