"""resolve_target parsing (URL, number, --local) with mocked git and gh, and its one-sentence errors."""

import json

import pytest

from prtrail.engine import target as T
from prtrail.engine.fake import make_sample_repo
from prtrail.engine.gitutil import GitError

PR_JSON = {
    "number": 12, "title": "Retry token refresh", "body": "## Summary\n- Add retry to token refresh\n\nCloses #3",
    "author": {"login": "priya"}, "baseRefName": "main", "headRefName": "fix/retry", "baseRefOid": "a" * 40,
    "headRefOid": "b" * 40, "url": "https://github.com/acme/api/pull/12",
    "closingIssuesReferences": [{"number": 3, "title": "Login fails after an hour"}],
}


class FakeTools:
    """Records git and gh calls and answers them like a repo that is not checked out here."""

    def __init__(self, *, toplevel=None, origin=None, gh_error=None):
        self.git_calls, self.gh_calls = [], []
        self.toplevel, self.origin, self.gh_error = toplevel, origin, gh_error

    def run_git(self, args, cwd, check=True, input=None):
        self.git_calls.append(list(args))
        if args[:2] == ["rev-parse", "--show-toplevel"]:
            if self.toplevel:
                return self.toplevel + "\n"
            raise GitError("git rev-parse --show-toplevel failed: fatal: not a git repository")
        if args[:3] == ["remote", "get-url", "origin"]:
            if self.origin:
                return self.origin + "\n"
            raise GitError("no origin")
        if args[0] == "cat-file":
            return "commit\n"
        return ""

    def run_gh(self, args, cwd=None):
        self.gh_calls.append(list(args))
        if self.gh_error is not None:
            raise self.gh_error
        if args[:2] == ["pr", "view"]:
            return json.dumps(PR_JSON)
        if args[:2] == ["repo", "view"]:
            return json.dumps({"nameWithOwner": "acme/api"})
        return ""


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("PRTRAIL_HOME", str(tmp_path / "home"))
    return tmp_path


def _install(monkeypatch, tools):
    monkeypatch.setattr(T, "run_git", tools.run_git)
    monkeypatch.setattr(T, "run_gh", tools.run_gh)


def test_url_form_clones_into_home_and_reads_pr(home, monkeypatch):
    tools = FakeTools()
    _install(monkeypatch, tools)
    t = T.resolve_target("https://github.com/acme/api/pull/12", cwd=str(home), make_worktree=False)
    assert t.pr.repo == "acme/api" and t.pr.number == 12 and t.pr.author == "priya"
    assert t.base_sha == "a" * 40 and t.head_sha == "b" * 40 and t.worktree_path is None
    assert t.repo_path.replace("\\", "/").endswith("repos/acme__api")
    assert [g.text for g in t.pr.goals] == ["Add retry to token refresh", "Login fails after an hour (issue #3)"]
    assert tools.gh_calls[0][:4] == ["pr", "view", "12", "--repo"] and tools.gh_calls[0][4] == "acme/api"
    assert any(c[:1] == ["repo"] and c[1] == "clone" for c in tools.gh_calls)
    assert ["fetch", "--no-tags", "origin", "pull/12/head"] in tools.git_calls


def test_url_form_with_trailing_parts(home, monkeypatch):
    _install(monkeypatch, FakeTools())
    t = T.resolve_target("https://github.com/acme/api/pull/12/files", cwd=str(home), make_worktree=False)
    assert t.pr.number == 12


@pytest.mark.parametrize("spec", ["12", "#12"])
def test_number_form_uses_the_checkout_origin(home, monkeypatch, spec):
    tools = FakeTools(toplevel=str(home), origin="git@github.com:acme/api.git")
    _install(monkeypatch, tools)
    t = T.resolve_target(spec, cwd=str(home), make_worktree=False)
    assert t.pr.repo == "acme/api" and t.pr.number == 12
    assert t.repo_path == str(home)          # reuses the checkout, no clone
    assert not any(c[:2] == ["repo", "clone"] for c in tools.gh_calls)


def test_number_form_outside_a_repo_says_what_to_do(home, monkeypatch):
    _install(monkeypatch, FakeTools())
    with pytest.raises(T.TargetError) as exc:
        T.resolve_target("12", cwd=str(home))
    msg = str(exc.value)
    assert "fix:" in msg and "\n" not in msg and "full PR link" in msg


def test_local_forms_on_a_real_repo(home):
    repo = home / "repo"
    make_sample_repo(str(repo))
    for spec, kw in [("--local main..feature", {}), ("main..feature", {}), ("main..feature", {"local": True})]:
        t = T.resolve_target(spec, cwd=str(repo), make_worktree=False, **kw)
        assert t.pr.number is None and t.pr.base_ref == "main" and t.pr.head_ref == "feature"
        assert t.worktree_path is None and t.base_sha != t.head_sha
        assert t.pr.title == "Process documents asynchronously"


def test_local_multi_commit_title_and_goals(home):
    import subprocess
    repo = home / "repo"
    make_sample_repo(str(repo))
    env = {"GIT_AUTHOR_NAME": "T", "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "T", "GIT_COMMITTER_EMAIL": "t@x",
           "PATH": "/usr/bin:/bin"}
    subprocess.run(["git", "checkout", "-q", "feature"], cwd=repo, check=True)
    (repo / "app" / "extra.py").write_text("def extra():\n    return 1\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "Add an extra helper"], cwd=repo, check=True, env=env)
    t = T.resolve_target("--local main..feature", cwd=str(repo), make_worktree=False)
    assert t.pr.title == "Add an extra helper"       # newest commit
    assert "Process documents asynchronously" in t.pr.body


@pytest.mark.parametrize("error,needle", [
    (FileNotFoundError(2, "No such file or directory", "gh"), "cli.github.com"),
    (GitError("gh pr view 12 failed: To get started with GitHub CLI, please run:  gh auth login"), "gh auth login"),
    (GitError("gh pr view 12 failed: GraphQL: Could not resolve to a Repository with the name 'acme/nope'."),
     "could not find"),
])
def test_gh_errors_are_one_sentence_with_a_fix(home, monkeypatch, error, needle):
    _install(monkeypatch, FakeTools(gh_error=error))
    with pytest.raises(T.TargetError) as exc:
        T.resolve_target("https://github.com/acme/nope/pull/12", cwd=str(home), make_worktree=False)
    msg = str(exc.value)
    assert needle in msg and "fix:" in msg and "\n" not in msg and "\u2014" not in msg


def test_bad_spec_and_bad_range(home):
    repo = home / "repo"
    make_sample_repo(str(repo))
    with pytest.raises(T.TargetError, match="not a PR link"):
        T.resolve_target("hello", cwd=str(repo))
    with pytest.raises(T.TargetError, match="git could not find"):
        T.resolve_target("main..nope", cwd=str(repo), make_worktree=False)


def test_remove_worktree_only_touches_prtrail_home(home):
    outside = home / "elsewhere"
    outside.mkdir()
    assert T.remove_worktree(None, str(outside)) is False and outside.exists()
    repo = home / "repo"
    make_sample_repo(str(repo))
    t = T.resolve_target("--local main..feature", cwd=str(repo))
    assert t.worktree_path and T.remove_worktree(t.repo_path, t.worktree_path) is True
    from pathlib import Path
    assert not Path(t.worktree_path).exists()
