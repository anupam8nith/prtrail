"""Resolve what to review: a GitHub PR URL, a PR number in the current repo, or a local range.

For a PR the head is fetched with ``git fetch origin pull/<n>/head`` and checked
out as a detached worktree under ``$PRTRAIL_HOME/worktrees/``. If the current
directory is not that repository it is cloned into ``$PRTRAIL_HOME/repos/``.
Hooks never run (``core.hooksPath=/dev/null`` on every git call).
"""

from __future__ import annotations

import json
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from ..models import Goal, PullRequest
from .gitutil import GitError, prtrail_home, run_gh, run_git

class TargetError(ValueError):
    """What to review could not be resolved. ``str(e)`` is one sentence that says what went wrong and the fix."""


PR_URL = re.compile(r"^https?://(?:www\.)?github\.com/([^/\s]+)/([^/\s]+)/pull/(\d+)")


@dataclass
class ReviewTarget:
    repo_path: str
    base_sha: str
    head_sha: str
    pr: PullRequest
    worktree_path: Optional[str] = None
    cleanup: Callable[[], None] = field(default=lambda: None)
    linked_issues: list[dict] = field(default_factory=list)

    def close(self) -> None:
        try:
            self.cleanup()
        except Exception:
            pass

    def __enter__(self) -> "ReviewTarget":
        return self

    def __exit__(self, *a: Any) -> None:
        self.close()


# --------------------------------------------------------------------------
# Goals
# --------------------------------------------------------------------------

_SECTION = re.compile(r"^\s{0,3}(#{1,6}\s*)?(goals?|objectives?|what this (pr|change) does|summary|why|motivation|"
                      r"changes?|description|purpose)\s*:?\s*$", re.I)
_SKIP_BULLET = re.compile(r"^(\[[ x]\]\s*)?(tests?|test plan|screenshots?|checklist|n/?a|none|todo|wip|"
                          r"closes|fixes|resolves|related to|see)\b", re.I)


def _clean(s: str) -> str:
    s = re.sub(r"`([^`]*)`", r"\1", s)
    s = re.sub(r"\*\*([^*]+)\*\*", r"\1", s)
    s = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", s)
    return re.sub(r"\s+", " ", s).strip().rstrip(".")


def extract_goals(title: str, body: str = "", issues: Optional[list[dict]] = None, limit: int = 5) -> list[Goal]:
    """Stated goals from "Goal:" lines, bullets under a goal-like heading, then issue titles; title as fallback."""
    goals: list[str] = []
    body = (body or "").replace("\r", "")
    body = re.sub(r"<!--.*?-->", "", body, flags=re.S)
    for line in body.splitlines():
        m = re.match(r"^\s*(?:[-*]\s*)?(?:\*\*)?(goal|objective|aim)s?(?:\*\*)?\s*[:\-]\s*(.+)$", line, re.I)
        if m and len(m.group(2).strip()) > 3:
            goals.append(_clean(m.group(2)))
    if not goals:
        in_section = False
        for line in body.splitlines():
            if _SECTION.match(line):
                in_section = True
                continue
            if re.match(r"^\s{0,3}#{1,6}\s", line):
                in_section = False
                continue
            m = re.match(r"^\s*(?:[-*+]|\d+[.)])\s+(.+)$", line)
            if m and in_section:
                t = _clean(m.group(1))
                if len(t) > 6 and not _SKIP_BULLET.match(t):
                    goals.append(t)
        if not goals:
            # top-level bullets anywhere, if few and short (likely a summary list)
            bullets = [_clean(m.group(1)) for m in re.finditer(r"^(?:[-*+])\s+(.+)$", body, re.M)]
            bullets = [b for b in bullets if 6 < len(b) < 160 and not _SKIP_BULLET.match(b)]
            if 0 < len(bullets) <= 4:
                goals.extend(bullets)
    for iss in issues or []:
        t = _clean(str(iss.get("title", "")))
        if t and t.lower() not in {g.lower() for g in goals}:
            goals.append(t + (f" (issue #{iss.get('number')})" if iss.get("number") else ""))
    if not goals and title:
        goals.append(_clean(title))
    seen: set[str] = set()
    out = []
    for g in goals:
        k = g.lower()
        if k in seen:
            continue
        seen.add(k)
        out.append(Goal(id=f"g{len(out) + 1}", text=g[:200]))
        if len(out) >= limit:
            break
    return out


# --------------------------------------------------------------------------
# Resolution
# --------------------------------------------------------------------------

def _origin_slug(repo: str) -> Optional[str]:
    try:
        url = run_git(["remote", "get-url", "origin"], repo).strip()
    except GitError:
        return None
    m = re.search(r"github\.com[:/]([^/]+)/(.+?)(?:\.git)?/?$", url)
    return f"{m.group(1)}/{m.group(2)}" if m else None


def _toplevel(cwd: str) -> Optional[str]:
    try:
        return run_git(["rev-parse", "--show-toplevel"], cwd).strip()
    except GitError:
        return None


def _add_worktree(repo: str, sha: str, label: str) -> tuple[str, Callable[[], None]]:
    base = prtrail_home() / "worktrees"
    base.mkdir(parents=True, exist_ok=True)
    path = base / f"{re.sub(r'[^A-Za-z0-9_.-]+', '-', label)}-{sha[:10]}"
    if path.exists():
        try:
            run_git(["worktree", "remove", "--force", str(path)], repo, check=False)
        finally:
            if path.exists():
                shutil.rmtree(path, ignore_errors=True)
    run_git(["worktree", "add", "--detach", "--force", str(path), sha], repo)

    def cleanup() -> None:
        run_git(["worktree", "remove", "--force", str(path)], repo, check=False)
        if path.exists():
            shutil.rmtree(path, ignore_errors=True)
        run_git(["worktree", "prune"], repo, check=False)
    return str(path), cleanup


def _resolve_local(spec: str, cwd: str, make_worktree: bool) -> ReviewTarget:
    repo = _toplevel(cwd)
    if not repo:
        raise TargetError(f"{cwd} is not inside a git repository; fix: cd into the repo's checkout first, "
                          "or pass a full PR link instead.")
    rng = spec.strip()
    if ".." not in rng:
        rng = f"{rng}..HEAD"
    three = "..." in rng
    base_ref, head_ref = rng.split("..." if three else "..", 1)
    base_ref = base_ref or "HEAD"
    head_ref = head_ref or "HEAD"
    base_sha = run_git(["rev-parse", "--verify", f"{base_ref}^{{commit}}"], repo).strip()
    head_sha = run_git(["rev-parse", "--verify", f"{head_ref}^{{commit}}"], repo).strip()
    log = run_git(["log", "--format=%s%n%n%b%x1e", f"{base_sha}..{head_sha}"], repo)
    commits = [c.strip() for c in log.split("\x1e") if c.strip()]   # newest first
    subjects = [c.splitlines()[0].strip() for c in commits]
    if len(commits) == 1:
        title = subjects[0]
    elif commits:
        title = subjects[0]   # the newest commit usually states the whole change; all commits are in the body
    else:
        title = f"{head_ref} vs {base_ref}"
    body = "\n\n".join(reversed(commits[:20]))
    author = run_git(["log", "-1", "--format=%an", head_sha], repo, check=False).strip()
    slug = _origin_slug(repo) or Path(repo).name
    pr = PullRequest(repo=slug, number=None, title=title[:200], body=body[:8000], author=author,
                     base_ref=base_ref, head_ref=head_ref, base_sha=base_sha, head_sha=head_sha)
    pr.goals = extract_goals(pr.title, pr.body)
    if len(subjects) > 1 and len(pr.goals) <= 1 and pr.goals and pr.goals[0].text == _clean(pr.title):
        # no stated goals: each commit subject (oldest first) is the author's own statement of a part of the change
        pr.goals = [Goal(id=f"g{i + 1}", text=_clean(t)[:200]) for i, t in enumerate(list(reversed(subjects))[:5])]
    wt, cleanup = (None, lambda: None)
    if make_worktree:
        wt, cleanup = _add_worktree(repo, head_sha, Path(repo).name)
    return ReviewTarget(repo_path=repo, base_sha=base_sha, head_sha=head_sha, pr=pr, worktree_path=wt, cleanup=cleanup)


def _resolve_pr(owner: str, name: str, number: int, cwd: str, make_worktree: bool) -> ReviewTarget:
    slug = f"{owner}/{name}"
    data = json.loads(run_gh(["pr", "view", str(number), "--repo", slug, "--json",
                              "number,title,body,author,baseRefName,headRefName,baseRefOid,headRefOid,url,closingIssuesReferences"]))
    repo = _toplevel(cwd)
    if not repo or (_origin_slug(repo) or "").lower() != slug.lower():
        repo = str(prtrail_home() / "repos" / f"{owner}__{name}")
        if not Path(repo, ".git").exists():
            Path(repo).parent.mkdir(parents=True, exist_ok=True)
            run_gh(["repo", "clone", slug, repo, "--", "-c", "core.hooksPath=/dev/null", "--no-checkout"])
    run_git(["fetch", "--no-tags", "origin", f"pull/{number}/head"], repo)
    head_sha = data.get("headRefOid") or run_git(["rev-parse", "FETCH_HEAD"], repo).strip()
    base_sha = data.get("baseRefOid") or ""
    if base_sha:
        have = run_git(["cat-file", "-t", base_sha], repo, check=False).strip()
        if have != "commit":
            run_git(["fetch", "--no-tags", "origin", data.get("baseRefName") or "HEAD"], repo)
    else:
        run_git(["fetch", "--no-tags", "origin", data.get("baseRefName") or "HEAD"], repo)
        base_sha = run_git(["rev-parse", "FETCH_HEAD"], repo).strip()
    issues = []
    for iss in data.get("closingIssuesReferences") or []:
        issues.append({"number": iss.get("number"), "title": iss.get("title", ""), "body": iss.get("body", "") or ""})
    author = (data.get("author") or {}).get("login", "") if isinstance(data.get("author"), dict) else str(data.get("author") or "")
    pr = PullRequest(repo=slug, number=int(data.get("number", number)), title=data.get("title", ""),
                     url=data.get("url", f"https://github.com/{slug}/pull/{number}"), author=author,
                     body=data.get("body") or "", base_ref=data.get("baseRefName", ""), head_ref=data.get("headRefName", ""),
                     base_sha=base_sha, head_sha=head_sha)
    pr.goals = extract_goals(pr.title, pr.body, issues)
    wt, cleanup = (None, lambda: None)
    if make_worktree:
        wt, cleanup = _add_worktree(repo, head_sha, f"{owner}-{name}-{number}")
    return ReviewTarget(repo_path=repo, base_sha=base_sha, head_sha=head_sha, pr=pr, worktree_path=wt,
                        cleanup=cleanup, linked_issues=issues)


def has_commit(repo: str, sha: str) -> bool:
    return bool(sha) and run_git(["cat-file", "-t", sha], repo, check=False).strip() == "commit"


def ensure_commit(repo: str, sha: str, pr_number: Optional[int] = None) -> bool:
    """True when ``sha`` is in the local repo, fetching it (or the PR head) from origin once if not."""
    if has_commit(repo, sha):
        return True
    run_git(["fetch", "--no-tags", "origin", sha], repo, check=False)
    if not has_commit(repo, sha) and pr_number:
        run_git(["fetch", "--no-tags", "origin", f"pull/{pr_number}/head"], repo, check=False)
    return has_commit(repo, sha)


def target_from_state(state: dict, *, make_worktree: bool = True) -> ReviewTarget:
    """The target a stored review ran on, at the same base and head commits, to resume it.

    The PR is not looked up again, so a push since the pause does not change what is resumed; the
    worktree is re-created at the stored head if it is gone.
    """
    run = state.get("run") or {}
    m = run.get("manifest") or {}
    pr = PullRequest.model_validate(state.get("pr") or {"repo": "", "title": ""})
    repo = m.get("repo_path") or m.get("repo_dir") or ""
    base_sha = m.get("base_sha") or pr.base_sha
    head_sha = m.get("head_sha") or pr.head_sha
    if not repo or not Path(repo).is_dir():
        raise TargetError(f"The repository this review ran in ({repo or 'unknown'}) is gone; fix: start a new "
                          f"review with `prtrail review`.")
    if not base_sha or not head_sha:
        raise TargetError("This review did not record its commits, so it can't be resumed; fix: start a new review "
                          "with `prtrail review`.")
    try:
        for sha in (base_sha, head_sha):
            if not ensure_commit(repo, sha, pr.number):
                raise TargetError(f"Commit {sha[:10]} is no longer in {repo} (force-pushed away?), so this review "
                                  f"can't be resumed; fix: start a new review with `prtrail review`.")
    except GitError as exc:
        raise TargetError(friendly_error(exc)) from exc
    wt, cleanup = (None, lambda: None)
    if make_worktree:
        old = m.get("worktree_path")
        if old and Path(old).is_dir() and run_git(["rev-parse", "HEAD"], old, check=False).strip() == head_sha:
            wt = old
        else:
            label = re.sub(r"[^A-Za-z0-9]+", "-", pr.repo).strip("-") + (f"-{pr.number}" if pr.number else "")
            wt, cleanup = _add_worktree(repo, head_sha, label or Path(repo).name)
    return ReviewTarget(repo_path=repo, base_sha=base_sha, head_sha=head_sha, pr=pr, worktree_path=wt,
                        cleanup=cleanup)


def friendly_error(exc: BaseException, spec: str = "") -> str:
    """One sentence for the person: what went wrong and how to fix it."""
    if isinstance(exc, TargetError):
        return str(exc)
    text = str(exc)
    low = text.lower()
    if isinstance(exc, FileNotFoundError) and "gh" in (getattr(exc, "filename", "") or text):
        return ("The GitHub CLI (gh) is not installed, so prtrail can't read the PR; "
                "fix: install it from https://cli.github.com, then run `gh auth login`.")
    if isinstance(exc, FileNotFoundError) and "git" in (getattr(exc, "filename", "") or text):
        return "git is not installed; fix: install git (https://git-scm.com/downloads) and try again."
    if "gh auth login" in low or "not logged in" in low or "authentication" in low or "http 401" in low \
            or "bad credentials" in low:
        return "The GitHub CLI is not signed in, so prtrail can't read the PR; fix: run `gh auth login`, then try again."
    if "could not resolve to a" in low or "http 404" in low or "not found" in low and text.startswith("gh "):
        what = spec or "that PR"
        return (f"GitHub could not find {what}, or your gh account can't see it; fix: check the link, "
                "and run `gh auth status` to see which account is signed in.")
    if "not a git repository" in low or "not inside a git repository" in low:
        return ("This folder is not inside a git repository; fix: cd into the repo's checkout first, "
                "or pass a full PR link instead.")
    if "unknown revision" in low or "needed a single revision" in low or "bad revision" in low:
        return (f"git could not find a commit or branch in {spec!r}; fix: check the branch names "
                "(`git branch -a`), or run `git fetch` first.")
    if "could not read from remote" in low or "repository not found" in low or "permission denied" in low:
        return ("git could not fetch from GitHub; fix: run `gh auth login` and `gh auth setup-git`, "
                "or check that you can open the repo in a browser.")
    return f"{text.rstrip('.')}; fix: check the PR link or range and try again."


def resolve_target(spec: str, cwd: str = ".", *, make_worktree: bool = True, local: bool = False) -> ReviewTarget:
    """Resolve ``spec``; any failure is raised as ``TargetError`` with a one-sentence message and fix."""
    try:
        return _resolve_target(spec, cwd, make_worktree=make_worktree, local=local)
    except TargetError:
        raise
    except (GitError, OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
        raise TargetError(friendly_error(exc, spec)) from exc


def remove_worktree(repo_path: Optional[str], worktree_path: Optional[str]) -> bool:
    """Remove a review worktree made by prtrail. Only paths under ``$PRTRAIL_HOME/worktrees`` are touched."""
    if not worktree_path:
        return False
    base = (prtrail_home() / "worktrees").resolve()
    path = Path(worktree_path).expanduser().resolve()
    try:
        path.relative_to(base)
    except ValueError:
        return False
    if path == base:
        return False
    if repo_path and Path(repo_path).is_dir():
        run_git(["worktree", "remove", "--force", str(path)], repo_path, check=False)
    if path.exists():
        shutil.rmtree(path, ignore_errors=True)
    if repo_path and Path(repo_path).is_dir():
        run_git(["worktree", "prune"], repo_path, check=False)
    return True


def _resolve_target(spec: str, cwd: str = ".", *, make_worktree: bool = True, local: bool = False) -> ReviewTarget:
    """Accepts ``https://github.com/o/r/pull/12``, ``12`` / ``#12``, ``--local base..head`` or ``base..head``.

    ``local=True`` treats ``spec`` as a local range (or a branch, compared with HEAD~1 style ``base..head``).
    """
    s = (spec or "").strip()
    if local and not s.startswith("--local"):
        return _resolve_local(s or "HEAD~1..HEAD", cwd, make_worktree)
    if s.startswith("--local"):
        s = s[len("--local"):].strip().lstrip("=").strip()
        return _resolve_local(s or "HEAD~1..HEAD", cwd, make_worktree)
    m = PR_URL.match(s)
    if m:
        return _resolve_pr(m.group(1), m.group(2).removesuffix(".git"), int(m.group(3)), cwd, make_worktree)
    if re.fullmatch(r"#?\d+", s):
        repo = _toplevel(cwd)
        if not repo:
            raise TargetError("A PR number only works inside the repository's checkout; fix: cd into the repo, "
                              "or pass the full PR link.")
        slug = _origin_slug(repo)
        if not slug:
            try:
                slug = json.loads(run_gh(["repo", "view", "--json", "nameWithOwner"], repo))["nameWithOwner"]
            except Exception as e:
                raise TargetError("Could not tell which GitHub repository this checkout belongs to; fix: pass the full "
                                  "PR link (https://github.com/owner/repo/pull/123).") from e
        owner, name = slug.split("/", 1)
        return _resolve_pr(owner, name, int(s.lstrip("#")), cwd, make_worktree)
    if ".." in s:
        return _resolve_local(s, cwd, make_worktree)
    raise TargetError(f"{spec!r} is not a PR link, a PR number or a base..head range; fix: pass something like "
                      "https://github.com/owner/repo/pull/123, 123, or --local main..my-branch.")
