"""Post a review's findings to GitHub as a draft review, only when the user asks for it.

The review is created with the user's own ``gh`` (``gh api``), so it is theirs, under their GitHub
identity. It is sent with no ``event`` field, which makes GitHub keep it PENDING: only the user can
see it, and they edit and submit it on GitHub. prtrail never approves, requests changes or submits.

Each selected finding becomes one inline comment at its anchored line, on the RIGHT side of the
reviewed head commit. If the PR head moved since the review, posting is refused: the line numbers
may no longer match.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Optional

from .engine.gitutil import GitError, run_gh

FOOTER = "Found by prtrail, a local review assistant"
QUOTE_MAX_LINES = 8
SHOWN = ("confirmed", "potential", "disputed")


class PostError(Exception):
    """Posting is not possible or failed. ``str(e)`` is one sentence with the fix."""


@dataclass
class PlannedComment:
    n: Optional[int]
    finding_id: str
    title: str
    severity: str
    status: str
    path: str
    line: int
    body: str


@dataclass
class PostPlan:
    repo: str = ""
    number: Optional[int] = None
    head_sha: str = ""
    body: str = ""
    comments: list[PlannedComment] = field(default_factory=list)
    skipped: list[dict[str, Any]] = field(default_factory=list)   # {"n", "finding_id", "title", "reason"}
    problem: str = ""              # set when nothing can be posted; one sentence with the fix
    previous: list[dict[str, Any]] = field(default_factory=list)  # earlier posts from this session
    diff_checked: bool = False     # True when every line was checked against the PR's diff locally

    @property
    def can_post(self) -> bool:
        return not self.problem and bool(self.comments)

    def payload(self) -> dict[str, Any]:
        """The exact JSON sent to ``POST /repos/{owner}/{repo}/pulls/{n}/reviews``. No ``event``: a draft."""
        return {
            "commit_id": self.head_sha,
            "body": self.body,
            "comments": [{"path": c.path, "line": c.line, "side": "RIGHT", "body": c.body} for c in self.comments],
        }

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["can_post"] = self.can_post
        d["payload"] = self.payload() if self.head_sha else None
        return d


# --------------------------------------------------------------------------
# What would be posted (local only, no network)
# --------------------------------------------------------------------------


def _one_paragraph(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip())


def _fence(code: str) -> str:
    lines = (code or "").rstrip("\n").splitlines()
    if len(lines) > QUOTE_MAX_LINES:
        lines = lines[:QUOTE_MAX_LINES] + ["..."]
    text = "\n".join(lines)
    ticks = "~~~~" if "```" in text else "```"
    return f"{ticks}\n{text}\n{ticks}"


def comment_body(f: dict) -> str:
    """Title, a one-paragraph reason with the quoted line, the suggested fix if any, and the footer."""
    sev = f.get("severity") or ""
    tag = sev + (", potential" if f.get("status") == "potential" else "")
    parts = [f"**{f.get('title', '').strip()}**" + (f" ({tag})" if tag else "")]
    reason = _one_paragraph(f.get("chain") or "")
    if reason:
        parts.append(reason)
    if (f.get("quote") or "").strip():
        parts.append(_fence(f["quote"]))
    fix = _one_paragraph(f.get("better_way") or "")
    if fix:
        parts.append(f"Suggested fix: {fix}")
    parts.append(FOOTER)
    return "\n\n".join(parts)


def summary_body(state: dict, comments: int) -> str:
    verdict = state.get("verdict") or {}
    cov = state.get("coverage") or {}
    done, total = int(cov.get("logic_lines_done") or 0), int(cov.get("logic_lines_total") or 0)
    label = verdict.get("label") or "Pending"
    head = f"**prtrail verdict: {label}**" + (" (provisional)" if verdict.get("provisional") else "")
    detail = []
    if verdict.get("rule"):
        detail.append(_one_paragraph(verdict["rule"]))
    if total:
        detail.append(f"Coverage: {done} of {total} changed logic lines reviewed ({round(100 * done / total)}%).")
    detail.append(f"{comments} finding{'s' if comments != 1 else ''} as inline comment{'s' if comments != 1 else ''}.")
    return f"{head}\n\n" + "\n".join(detail) + f"\n\n{FOOTER}"


def reviewed_head(state: dict) -> str:
    m = (state.get("run") or {}).get("manifest") or {}
    return str((state.get("pr") or {}).get("head_sha") or m.get("head_sha") or "")


def diff_ranges(state: dict) -> Optional[dict[str, list[tuple[int, int]]]]:
    """Head-side line ranges of the PR's diff hunks per file, from the local repo; None if it isn't there.

    GitHub can only place an inline comment on a line inside a hunk, so this lets the preview skip a
    finding up front instead of the whole post failing.
    """
    from pathlib import Path

    m = (state.get("run") or {}).get("manifest") or {}
    pr = state.get("pr") or {}
    repo = m.get("repo_path") or m.get("repo_dir") or ""
    base = pr.get("base_sha") or m.get("base_sha") or ""
    head = reviewed_head(state)
    if not repo or not base or not head or not Path(repo).is_dir():
        return None
    try:
        from .engine.diff import load_diff

        diffs = load_diff(repo, base, head)
    except Exception:
        return None
    out: dict[str, list[tuple[int, int]]] = {}
    for d in diffs:
        if d.change == "deleted":
            continue
        out[d.path] = [(h.new_start, h.new_start + max(h.new_len, 1) - 1) for h in d.hunks]
    return out


def plan_post(state: dict, selection: Optional[list[str]] = None, include_potential: bool = False,
              ranges: Optional[dict[str, list[tuple[int, int]]]] = None, check_diff: bool = True) -> PostPlan:
    """What a draft review from this session would contain. No network call.

    Default: confirmed findings, in the order shown. ``selection`` (numbers or ids) narrows it;
    ``include_potential`` also takes potential findings. Findings with no anchored line, or a line
    outside the PR's diff, are skipped and listed with the reason.
    """
    from .feedback import resolve_finding

    pr = state.get("pr") or {}
    run = state.get("run") or {}
    plan = PostPlan(repo=str(pr.get("repo") or ""), number=pr.get("number"), head_sha=reviewed_head(state),
                    previous=list(state.get("github_posts") or []))
    if run.get("mode") == "replay":
        plan.problem = ("This is a replayed sample review, so there is no real PR to post to; fix: review a real "
                        "PR with `prtrail review <PR link>`, then post from that review.")
        return plan
    if plan.number is None:
        plan.problem = ("This review is of local commits (--local), so there is no PR to post to; fix: open a PR "
                        "and review it with `prtrail review <PR link>`.")
        return plan
    if "/" not in plan.repo:
        plan.problem = "This review does not say which GitHub repository it is from, so it can't be posted."
        return plan
    if run.get("status") != "done":
        plan.problem = ("The review has not finished, so its findings are not final yet; fix: wait for it to "
                        "finish (or `prtrail resume` it), then post.")
        return plan
    if not plan.head_sha:
        plan.problem = "This review did not record the head commit it reviewed, so the lines can't be placed."
        return plan

    findings = state.get("findings") or []
    if selection:
        picked: list[dict] = []
        for ref in selection:
            f = resolve_finding(state, ref)
            if f is None:
                plan.skipped.append({"n": None, "finding_id": str(ref), "title": "", "reason": f"no finding {ref}"})
            elif f not in picked:
                picked.append(f)
        explicit = True
    else:
        picked = [f for f in findings if f.get("status") in SHOWN]
        explicit = False
    picked.sort(key=lambda f: (f.get("n") or 999, f.get("id", "")))

    if ranges is None and check_diff:
        ranges = diff_ranges(state)
    plan.diff_checked = ranges is not None

    for f in picked:
        status = f.get("status")
        skip = {"n": f.get("n"), "finding_id": f.get("id", ""), "title": f.get("title", "")}
        if status == "potential" and not include_potential:
            plan.skipped.append({**skip, "reason": "potential, not posted unless you include potential findings"})
            continue
        if status == "disputed":
            plan.skipped.append({**skip, "reason": "disputed by you"})
            continue
        if status not in ("confirmed", "potential"):
            if explicit:
                plan.skipped.append({**skip, "reason": f"{status}, only confirmed or potential findings are posted"})
            continue
        line = f.get("line")
        if not f.get("anchored", True) or not line or not f.get("file"):
            plan.skipped.append({**skip, "reason": "not anchored to a line, so it can't be an inline comment"})
            continue
        if ranges is not None:
            spans = ranges.get(f["file"]) or []
            if not any(a <= int(line) <= b for a, b in spans):
                plan.skipped.append({**skip, "reason": f"line {line} is outside the PR's diff, so GitHub can't "
                                                       "place an inline comment there"})
                continue
        plan.comments.append(PlannedComment(n=f.get("n"), finding_id=f.get("id", ""), title=f.get("title", ""),
                                            severity=f.get("severity", ""), status=status or "", path=f["file"],
                                            line=int(line), body=comment_body(f)))
    plan.body = summary_body(state, len(plan.comments))
    if not plan.comments and not plan.problem:
        plan.problem = ("No finding can be posted" + (": see why each was skipped." if plan.skipped else
                                                      ": this review has no confirmed findings.")
                        + ("" if include_potential or explicit else
                           " Include potential findings to post those too."))
    return plan


def format_preview(plan: PostPlan) -> str:
    """The plain text the CLI shows before it asks."""
    out = [f"Draft review for {plan.repo}#{plan.number} at head {plan.head_sha[:7]}",
           "It stays a draft that only you can see until you submit it on GitHub.", ""]
    for p in plan.previous:
        out.append(f"Note: a draft review was already posted from this review on {str(p.get('at', ''))[:10]} "
                   f"({p.get('html_url', '')}). Posting again adds the comments again.")
    if plan.previous:
        out.append("")
    out.append("Summary:")
    out += ["  " + ln if ln else "" for ln in plan.body.splitlines()]
    out.append("")
    out.append(f"Inline comments ({len(plan.comments)}):")
    for c in plan.comments:
        out.append(f"  {c.n or '-'}. {c.path}:{c.line}")
        out += ["     " + ln if ln else "" for ln in c.body.splitlines()]
        out.append("")
    if plan.skipped:
        out.append("Not posted:")
        for s in plan.skipped:
            name = f"{s['n']}. {s['title']}" if s.get("n") else (s.get("title") or s.get("finding_id"))
            out.append(f"  {name}: {s['reason']}")
    if not plan.diff_checked and plan.comments:
        out.append("The repo is not on this machine, so the lines were not checked against the diff; GitHub "
                   "refuses the whole draft if one is outside it.")
    return "\n".join(out).rstrip() + "\n"


# --------------------------------------------------------------------------
# GitHub (the user's own gh, only on an explicit action)
# --------------------------------------------------------------------------


def friendly_gh_error(exc: BaseException) -> str:
    text = str(exc)
    low = text.lower()
    if isinstance(exc, FileNotFoundError):
        return ("The GitHub CLI (gh) is not installed, so prtrail can't post; fix: install it from "
                "https://cli.github.com, then run `gh auth login`.")
    if "one pending review" in low or "pending review" in low:
        return ("You already have a draft review on this PR on GitHub, and GitHub allows one per person; fix: "
                "submit or delete that draft on GitHub, then post again.")
    if "could not be resolved" in low or "pull_request_review_thread" in low or "line must be part of the diff" in low:
        return ("GitHub could not place one of the comments on its line (it is outside the PR's diff); fix: "
                "post without that finding (--findings), or post from a review of the current head.")
    if "gh auth login" in low or "not logged in" in low or "http 401" in low or "bad credentials" in low:
        return "The GitHub CLI is not signed in; fix: run `gh auth login`, then post again."
    if "http 403" in low or "resource not accessible" in low:
        return ("Your GitHub sign-in can't write reviews on this repository; fix: check your access, or run "
                "`gh auth refresh -s repo` to grant the repo scope.")
    if "http 404" in low or "not found" in low:
        return ("GitHub could not find that PR, or your gh account can't see it; fix: run `gh auth status` to "
                "see which account is signed in.")
    return f"GitHub refused the draft review ({text[:300].rstrip('.')}); fix: check `gh auth status` and try again."


def current_head(repo: str, number: int) -> str:
    try:
        return run_gh(["api", f"repos/{repo}/pulls/{number}", "--jq", ".head.sha"]).strip()
    except (GitError, OSError) as exc:
        raise PostError(friendly_gh_error(exc)) from exc


def check_head(plan: PostPlan) -> None:
    """Refuse when the PR has new commits since the review: the anchored lines may not match any more."""
    now = current_head(plan.repo, int(plan.number or 0))
    if now and now != plan.head_sha:
        raise PostError(f"The PR has new commits since this review (reviewed {plan.head_sha[:7]}, now {now[:7]}), "
                        f"so the lines may not match; fix: run `prtrail review {plan.number} --update` and post "
                        "from that review.")


def submit(plan: PostPlan) -> dict[str, Any]:
    """Create the pending review. Returns ``{"review_id", "html_url", "state"}``."""
    if not plan.can_post:
        raise PostError(plan.problem or "Nothing to post.")
    payload = plan.payload()
    assert "event" not in payload
    try:
        out = run_gh(["api", "--method", "POST", f"repos/{plan.repo}/pulls/{plan.number}/reviews", "--input", "-"],
                     input=json.dumps(payload))
    except (GitError, OSError) as exc:
        raise PostError(friendly_gh_error(exc)) from exc
    try:
        data = json.loads(out or "{}")
    except ValueError:
        data = {}
    return {"review_id": data.get("id"), "html_url": data.get("html_url") or "", "state": data.get("state") or ""}


def record(store: Any, sid: str, plan: PostPlan, result: dict[str, Any]) -> dict[str, Any]:
    """Save what was posted in the session, so the UI and export show it."""
    from .store import now_iso

    value = {"review_id": result.get("review_id"), "html_url": result.get("html_url") or "",
             "state": result.get("state") or "PENDING", "at": now_iso(), "head_sha": plan.head_sha,
             "findings": [c.finding_id for c in plan.comments], "comments": len(plan.comments)}
    store.emitter(sid).emit("append", "github_posts", value,
                            f"Draft review posted to GitHub with {len(plan.comments)} comment"
                            f"{'s' if len(plan.comments) != 1 else ''}")
    return value


def post(store: Any, sid: str, selection: Optional[list[str]] = None, include_potential: bool = False) -> dict:
    """Check the head, post the draft, record it. Raises ``PostError`` with one sentence when it can't."""
    plan = plan_post(store.get_state(sid), selection, include_potential)
    if not plan.can_post:
        raise PostError(plan.problem or "Nothing to post.")
    check_head(plan)
    result = submit(plan)
    rec = record(store, sid, plan, result)
    return {"ok": True, **rec, "skipped": plan.skipped}
