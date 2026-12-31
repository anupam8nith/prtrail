"""Check and start a review from the start screen, with the command line's own building blocks.

The CLI resolves, estimates, asks, then runs and serves in one go. The window needs those apart: a free check
that says what the review will cost, then a start on the user's click.
"""

from __future__ import annotations

import argparse
import os
import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from prtrail import cli
from prtrail.config import ensure_home, load_config
from prtrail.engine.gitutil import GitError, run_git
from prtrail.engine.pipeline import run_review
from prtrail.engine.target import TargetError, resolve_target
from prtrail.engine.triage import estimate_counts
from prtrail.estimate import estimate

BACKEND_LABELS = {"api": "Anthropic API", "claude-code": "Claude Code", "codex": "Codex"}


class ReviewProblem(Exception):
    """Something the user can fix, in one sentence."""


# What the CLI helpers print is the reason they said no, so it is collected per thread and shown in the window.
_said = threading.local()


def _collect(text: str = "") -> None:
    if getattr(_said, "lines", None) is not None:
        _said.lines.append(text)


def install_output_capture() -> None:
    cli._out = _collect
    cli._err = _collect


def for_the_window(message: str) -> str:
    """The CLI's fixes name flags and shell commands; in the window the fix is the Setup card."""
    if re.search(r"`export |--(backend|auth|bare)\b", message) and "; fix:" in message:
        return message.split("; fix:", 1)[0].rstrip(".") + ". See Setup on this screen."
    return message


class _Listen:
    def __enter__(self) -> list[str]:
        _said.lines = []
        return _said.lines

    def __exit__(self, *a: Any) -> None:
        _said.lines = None


@dataclass
class Request:
    kind: str = "pr"            # "pr" (a link) or "local" (a folder and two branches)
    link: str = ""
    folder: str = ""
    base: str = ""
    head: str = ""
    model: str = ""
    effort: str = ""
    budget: Optional[float] = None
    backend: str = ""
    update: bool = False        # only the commits pushed since the last finished review

    def spec(self) -> str:
        if self.kind == "local":
            base, head = self.base.strip(), self.head.strip()
            if not self.folder.strip():
                raise ReviewProblem("Choose the folder of the repository first.")
            if not base or not head:
                raise ReviewProblem("Fill in both branches: the one you merge into and the one to review.")
            for ref in (base, head):
                if ref.startswith("-") or ".." in ref or re.search(r"\s", ref):
                    raise ReviewProblem(f"{ref!r} is not a branch or commit name.")
            return f"{base}..{head}"
        link = self.link.strip()
        if not re.match(r"^https?://(www\.)?github\.com/[^/\s]+/[^/\s]+/pull/\d+", link):
            raise ReviewProblem("Paste the full link of a GitHub pull request, like "
                                "https://github.com/owner/repo/pull/12.")
        return link

    def cwd(self) -> str:
        if self.folder.strip():
            path = Path(self.folder.strip()).expanduser()
            if not path.is_dir():
                raise ReviewProblem(f"There is no folder at {path}.")
            return str(path)
        return str(ensure_home())


def repo_info(folder: str) -> dict:
    """Branches of the repository in ``folder``, with a guess at base and head."""
    path = Path(folder.strip()).expanduser()
    if not folder.strip() or not path.is_dir():
        raise ReviewProblem(f"There is no folder at {path}." if folder.strip() else "Choose a folder first.")
    try:
        root = run_git(["rev-parse", "--show-toplevel"], path).strip()
        listed = run_git(["for-each-ref", "--sort=-committerdate", "--count=200", "--format=%(refname)",
                          "refs/heads", "refs/remotes"], root)
        current = run_git(["branch", "--show-current"], root, check=False).strip()
        remote_head = run_git(["symbolic-ref", "--short", "refs/remotes/origin/HEAD"], root, check=False).strip()
    except FileNotFoundError:
        raise ReviewProblem("git is not installed, so prtrail can't read the folder.") from None
    except GitError:
        raise ReviewProblem(f"{path} is not inside a git repository.") from None
    branches = []
    for ref in listed.split():
        name = re.sub(r"^refs/(heads|remotes)/", "", ref)
        if not name.endswith("/HEAD") and name not in branches:
            branches.append(name)
    base = next((b for b in (remote_head, "main", "master", "develop") if b and b in branches), "")
    head = current if current and current != base else next((b for b in branches if b != base), "")
    return {"folder": root, "branches": branches, "base": base, "head": head}


def _settings(req: Request, cfg: dict) -> tuple[argparse.Namespace, str, float]:
    effort = (req.effort or cfg["effort"]).strip()
    budget = float(req.budget if req.budget is not None else cfg["budget_usd"])
    if budget <= 0:
        raise ReviewProblem("The budget has to be more than $0.")
    args = argparse.Namespace(backend=req.backend or None, auth=None, bare=False, model=req.model or None,
                              deep_model=None, update=True, full=False, yes=True)
    return args, effort, budget


def _pick(args: argparse.Namespace, cfg: dict) -> tuple[str, dict, str, Optional[str], str]:
    with _Listen() as said:
        picked = cli.pick_backend(args, cli._fake_llm())
        models = cli._review_models(args, cfg, picked[0]) if picked else None
    if picked is None or models is None:
        raise ReviewProblem(for_the_window(said[-1] if said else "No model is ready for a review."))
    return picked[0], picked[1], models[0], models[1], " ".join(s for s in said if s)


def _resolve(req: Request, *, make_worktree: bool) -> Any:
    try:
        return resolve_target(req.spec(), cwd=req.cwd(), local=req.kind == "local", make_worktree=make_worktree)
    except TargetError as exc:
        raise ReviewProblem(str(exc)) from exc


def _estimate(req: Request, target: Any, store: Any, args: argparse.Namespace, picked: tuple, effort: str) -> tuple:
    """(estimate, earlier review a re-review would build on)"""
    backend, _, model, deep, _ = picked
    with _Listen():
        previous = cli.pick_previous(store, target, args)
    plan = None
    if req.update and previous is not None:
        from prtrail.engine.rereview import plan_counts

        try:
            plan = plan_counts(target, previous)
        except Exception:
            plan = None
    try:
        c = plan or estimate_counts(target)
        counts = (c["files_total"], c["logic_files"], c["logic_lines"], c["other_lines"])
    except Exception:
        counts = None
    est = estimate(req.spec(), model=model, effort=effort, counts=counts, cwd=req.cwd(), deep_model=deep,
                   backend=backend, rereview=plan)
    return est, previous


def check(store: Any, req: Request) -> dict:
    """What this review would be and cost. Reads the PR and the code; never calls a model."""
    cfg = load_config(req.cwd())
    args, effort, budget = _settings(req, cfg)
    req.spec()
    picked = _pick(args, cfg)
    target = _resolve(req, make_worktree=False)
    try:
        est, previous = _estimate(req, target, store, args, picked, effort)
        size = est.size
        return {
            "title": target.pr.title, "repo": target.pr.repo, "number": target.pr.number,
            "base": target.pr.base_ref, "head": target.pr.head_ref,
            "files": est.files_total, "logic_lines": est.logic_lines,
            "usd": list(est.usd), "seconds": list(est.seconds), "budget": budget,
            "over_budget": est.usd[1] > budget, "model": picked[2], "effort": effort,
            "backend": picked[0], "backend_label": BACKEND_LABELS.get(picked[0], picked[0]), "backend_note": picked[4],
            "large": bool(size), "previous": previous["id"] if previous else None,
        }
    finally:
        target.close()


def start(store: Any, req: Request) -> str:
    """Start the review in this process and return its session id. Follows ``cli.cmd_review``."""
    cfg = load_config(req.cwd())
    args, effort, budget = _settings(req, cfg)
    req.spec()
    picked = _pick(args, cfg)
    backend, options, model, deep, _ = picked
    target = _resolve(req, make_worktree=True)
    try:
        est, previous = _estimate(req, target, store, args, picked, effort)
        if not req.update:
            previous = None
        initial = cli._initial_state(target, model, effort, budget, "full", backend)
        initial.setdefault("run", {})["estimate"] = cli.estimate_record(est)
        if previous is not None:
            initial["previous_session"] = previous["id"]
        sid = store.create_session(initial, "live")
    except Exception:
        target.close()
        raise
    em = store.emitter(sid)

    def work() -> None:
        try:
            run_review(target, em, model=model, effort=effort, budget_usd=budget, fast=None, client=None,
                       deep_model=deep, backend=backend, backend_options=options,
                       repo_rules=bool(cfg.get("repo_rules", True)), previous_state=previous)
        except Exception as exc:
            run = store.get_state(sid).get("run") or {}
            if run.get("status") not in ("failed", "paused"):
                em.emit("merge", "run", {"status": "failed", "phase": "failed", "stopped": "failed",
                                         "message": f"The review stopped: {type(exc).__name__}: {exc}. Progress is "
                                                    "saved; continue it with Resume."}, "Review failed")

    threading.Thread(target=work, daemon=True, name=f"prtrail-review-{sid}").start()
    return sid


def running_reviews(store: Any) -> list[str]:
    """Live reviews this process is still working on."""
    out = []
    for s in store.list_sessions():
        if s.get("source") != "live" or s.get("status") not in ("running", "queued"):
            continue
        manifest = (store.get_state(s["id"]).get("run") or {}).get("manifest") or {}
        if str(manifest.get("pid")) == str(os.getpid()):
            out.append(s["id"])
    return out


def open_demo(store: Any, stop: threading.Event) -> str:
    """Load the recorded sample reviews and replay the main one, as ``prtrail demo`` does."""
    from prtrail.replay import DEMO_FIXTURE, EXTRA_FIXTURES, create_from_fixture, load_fixture, play, play_in_thread

    fixture = load_fixture(DEMO_FIXTURE)
    sid = create_from_fixture(store, fixture, overwrite=True)
    for extra in EXTRA_FIXTURES:
        try:
            other = load_fixture(extra)
        except (FileNotFoundError, ValueError):
            continue
        play(store, create_from_fixture(store, other, overwrite=True), other, instant=True)
    play_in_thread(store, sid, fixture, stop=stop)
    return sid
