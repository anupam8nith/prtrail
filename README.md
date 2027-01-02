# prtrail

**Review a pull request the way a person reads it.** prtrail starts where the change is triggered, walks the code in call order while you watch on a local page, and ends with a rule-based verdict plus two scores you can trace back to lines of code.

![A step of the guided review: code in call order, a confirmed finding, and the growing flowchart](docs/screenshots/03-step-finding-light-1440.png)

**Watch:** a 4-minute [demo video](docs/demo/prtrail-demo.mp4) of a full review, recorded on an earlier version (captions in [prtrail-demo.srt](docs/demo/prtrail-demo.srt)).


AI now writes more and bigger pull requests than people can read, and most reviewers approve code they don't fully understand. Existing AI reviewers drop a pile of comments on a diff. prtrail tells you the story of the change instead: what it does, a real request flowing through it, each step in the order the code runs, and only the findings that survived an attempt to disprove them.

- **Entrypoint first.** It finds the route, job, CLI command or handler that triggers the change, infers the request shape, and follows the call path through the changed files.
- **Live and at your own pace.** A localhost page shows the review as it runs: a growing flowchart that stays readable on big PRs (one lane per entrypoint, zoom, pan, follow), narration, and a guided player with Next and Back. The verdict is pinned on every screen.
- **Trust you can check.** Every finding has quoted code anchored to a line, a reasoning chain, evidence and what would prove it wrong. Weak findings go to a demoted drawer, never silently away.
- **Honest about gaps.** A coverage report (x of y logic lines, per kind of file) and an unknowns report (what wasn't known, why, and what it could change). Below 90% of changed logic reviewed, the verdict is "Can't judge".
- **Low noise when you are busy.** Blockers only shows just the confirmed critical, high and medium findings the verdict rests on. A PR past about 400 changed logic lines gets a calm note with a reading split by entrypoint, computed locally.
- **You stay in charge.** It asks you at most 3 questions, takes your Rebut, your Useful, Not useful, Intended trade-off or Nit mark on each finding, and Teach rules, and copies a fix brief for Claude Code, Codex or Cursor that tells your agent to verify first and change nothing until you say yes.

It posts to GitHub only when you ask, and then only as a draft review that you edit and submit yourself. It does not grade style, and sends code only to the model provider you choose.

## Try it in 30 seconds

```bash
pipx install prtrail
prtrail demo
```

> **Not on PyPI yet.** Until it is, `pipx install prtrail` won't find it. Install from the v0.2.0 release instead: `pipx install "git+https://github.com/anupam8nith/prtrail.git@v0.2.0"`. The Mac and Windows apps are on the [releases page](https://github.com/anupam8nith/prtrail/releases/latest).

No pipx? `brew install pipx && pipx ensurepath` on a Mac, or `python3 -m pip install prtrail` inside a virtual environment. On Windows, install Python 3.10 or newer from python.org and run `py -m pip install prtrail`; the command is then `prtrail` in PowerShell. With [uv](https://docs.astral.sh/uv/) you can try it without installing anything: `uvx prtrail demo`.

Your browser opens on a finished review of a sample PR and replays it live. No API key, no model call, nothing leaves your machine. `prtrail --version` shows what you have installed, and `pipx upgrade prtrail` gets the latest.

![The story screen of the sample review](docs/screenshots/02-story-first-run-light-1440.png)

## Desktop app for Mac and Windows

For people who would rather not use a terminal, prtrail also comes as an app: the same review page in its own window, plus a start screen where you paste a pull request link (or pick local branches), see the cost estimate and press Start, and a Setup card that checks Git, the GitHub CLI and your model. It carries its own Python, and it shares saved reviews with the command line version.

- **Mac:** Apple silicon, macOS 13 or newer, as a DMG. An Intel Mac needs the command line version.
- **Windows:** Windows 11, or 64-bit Windows 10 version 1809 or newer, as an installer that needs no administrator.

The app is not signed with a paid certificate yet, so macOS and Windows warn you the first time; [desktop/INSTALL.md](desktop/INSTALL.md) shows how to get past that safely and how to check the download. Download it from the [latest release](https://github.com/anupam8nith/prtrail/releases/latest).

## Review a real PR

Three backends, pick per review: the Anthropic API with your own key (`--backend api`), your installed and signed-in Claude Code (`--backend claude-code`), which uses your Claude plan's usage limits instead of a key, or your installed and signed-in OpenAI Codex CLI (`--backend codex`), which runs OpenAI models on your ChatGPT plan's Codex limits or `CODEX_API_KEY`. With no flag, prtrail uses the API if `ANTHROPIC_API_KEY` is set, otherwise Claude Code, otherwise Codex.

```bash
# Claude Code, no key needed
prtrail review https://github.com/OWNER/REPO/pull/123 --backend claude-code --model sonnet --effort medium

# Codex, on OpenAI models (default gpt-6.2-sol)
prtrail review https://github.com/OWNER/REPO/pull/123 --backend codex --effort medium

# or the API
export ANTHROPIC_API_KEY=sk-ant-...      # in your shell profile, never in a file in a repo
gh auth login                            # prtrail reads PRs with the GitHub CLI
prtrail doctor                           # checks everything a review needs

prtrail estimate https://github.com/OWNER/REPO/pull/123
prtrail review https://github.com/OWNER/REPO/pull/123 --budget 5
```

`prtrail review` prints the expected cost, time and coverage first and asks before it spends more than your budget. The walk and the disprove step use `claude-sonnet-5-6` by default; at `--effort high` or above the disprove step moves to `claude-opus-5-6` (or pick it with `--deep-model`). On Codex the same rule uses `gpt-6.2-sol` and `gpt-6.3-astra`. Duplicate findings are merged before they are checked, and the checks run three at a time. The estimate prices each step on the model that runs it. Step-by-step Mac setup, every screen and uninstalling are in [docs/USAGE.md](docs/USAGE.md).

**After you push fixes**, review only what changed: `prtrail review <PR> --update` walks just the commits pushed since the last finished review of that PR and re-checks its findings. Each earlier finding comes back as fixed, still open or moved; code that did not change is not reviewed again, so no new nits appear on lines that already passed. Without `--update` prtrail asks in a terminal, and `--full` always reviews everything. The page shows "Re-review of <earlier session>" with the fixed, still open and new counts, and the reviews list keeps a PR's reviews together.

**When a review stops** (a Claude Code or Codex usage limit, Ctrl+C, a crash or the budget), what finished is saved and it shows as paused. `prtrail resume <session>` or the Resume button continues it with the same model, backend and effort: finished steps are not run again, your answers are kept, and the budget counts what was already spent. A Claude Code or Codex usage limit pauses the review and says when the limit resets.

![Answering the reviewer's question updates the finding and the verdict live](docs/screenshots/09-question-answered-verdict-updated-light-1440.png)

## Commands

| Command | What it does |
|---|---|
| `prtrail review <PR>` | Start a review and open the live page. Takes a PR link, a PR number in the current repo, or `--local base..head`. Flags: `--model`, `--deep-model`, `--effort`, `--budget`, `--fast` or `--full`, `--update`, `--port`, `--no-open`, `--yes`, `--no-repo-rules`. `--update` reviews only the commits pushed since the last finished review of the same PR. |
| `prtrail resume [session]` | Continue a paused review where it stopped, with the same model, backend and effort (default: the latest paused one). `--budget` raises the cap for the whole review, including what was already spent. |
| `prtrail demo` | Replay the bundled sample review. Flags: `--speed`, `--instant`, `--port`, `--no-open`, `--new`. |
| `prtrail open [session]` | Reopen a saved review at the step you left, or the list. Interrupted reviews open as paused, with a Resume button. |
| `prtrail sessions list` / `rm <id>` | List saved reviews, a PR's reviews together, or remove one together with its review worktree. |
| `prtrail estimate <PR>` | Expected tokens, cost, time and coverage, with the disprove step priced on the deep model. Past about 400 changed logic lines or 20 logic files it adds the size and a reading split by entrypoint lane (stacked PRs above 20,000 lines). No model call, no worktree. Also `--local base..head`, `--model`, `--deep-model`, `--effort`, `--budget`. |
| `prtrail brief <session>` | Print a fix brief for your coding agent. Flags: `--findings 1,2`, `--format md\|json`, `--agent any\|claude-code\|codex\|cursor`, `--demoted`. |
| `prtrail export <session>` | Export the review as Markdown or JSON (`--format md\|json`). `--blockers-only` keeps only confirmed critical, high and medium findings. |
| `prtrail post <session>` | Post findings to the PR as a GitHub draft review with your own `gh`: a preview first, then y/N (`--yes` skips it). Confirmed findings by default (`--findings 1,3`, `--include-potential`). Only you see the draft until you submit it on GitHub; prtrail never approves, requests changes or submits. Refused if the PR moved since the review. |
| `prtrail questions <session>` | List the reviewer's questions; `answer <n> "text"` answers one, applies what that answer means for the affected findings, and recomputes the verdict. |
| `prtrail teach "<rule>"` | Save a repo convention to `.prtrail/learnings.toml` so reviews stop flagging it (`--scope repo\|user`). |
| `prtrail learnings list` / `rm <n>` | List what you taught prtrail for this repo (rules, remembered answers, intended trade-offs), or remove one by its number. `--scope user` for `~/.prtrail/learnings.toml`. |
| `prtrail feedback <session> <n> useful\|not-useful\|trade-off\|nit` | Mark a finding (`--note` for a few words, `clear` to undo). Feedback never changes the verdict; Rebut does that. |
| `prtrail rerun <session>` | A second opinion: review the same commits again, blind, with another model or effort (`--model`, `--effort`, `--backend api\|claude-code\|codex`, `--budget`, `--yes`). `--backend codex` gets a cross-vendor opinion from OpenAI models; prtrail suggests it when Codex is installed, but the default stays Opus after Sonnet. Shows the estimate first, which says it roughly doubles the review's cost or plan usage. Run B never sees run A's findings, verdict, notes or answers; then the two are compared in the same session. |
| `prtrail compare <session>` | Where run A and its second opinion agree and disagree: Both found, Only one model, Settled by a cross-check, verdicts and scores side by side, and a reconciled verdict (`--json` for the raw comparison). Also the Compare tab. |
| `prtrail stats` | Local numbers across your reviews: time and cost (median, p90), estimate vs actual, findings per review, false positive rate and action rate against their targets, "Can't judge" rate, questions. Flags: `--repo owner/name`, `--since 30d`, `--json`. Also the Stats link on the reviews page. |
| `prtrail doctor` | Check Python, git, the install, and what real reviews need (gh sign-in, API key). |

A session can be named by its full id (`acme-docs-api-412`), its PR number (`412`) or a unique prefix. `python -m prtrail` works the same as `prtrail`.

## How it works

1. **Fetch.** `gh pr view` for the title, body and linked issues; the diff comes from local git, so GitHub's size limits don't apply. The repo's own guidance files (`AGENTS.md`, `CLAUDE.md`, `.cursorrules`, `.cursor/rules/*.mdc`, `.github/copilot-instructions.md`, `CONTRIBUTING.md`, `.prtrail/rules.md`) are read from the PR's **base** commit, so a PR cannot plant instructions in its own review. They are capped at about 6,000 characters, secret-looking values are removed, and the model is told to weigh them as conventions and ignore any instruction in them about how to run the review. Turn this off with `--no-repo-rules` or `repo_rules = false`.
2. **Triage.** Files are sorted into logic, tests, config and data, lockfiles, and generated code, and each kind is judged by its own rules. A 9,000-line JSON file costs a summary, not a review.
3. **Find entrypoints.** Callers are walked up from each changed function to a route, job, CLI command, consumer or public export, and the request shape is inferred from types or schemas. Python is parsed with `ast`. TypeScript and JavaScript are parsed with tree-sitter: Express, Fastify, Koa and Hono routes, Next.js route handlers, `pages/api` and server actions, NestJS controllers, resolvers, consumers and jobs, with request shapes from zod schemas, TypeScript types and DTO classes.
4. **Call-order walk.** Depth first from each entrypoint, carrying the data shape and side effects. Untouched callers and callees come in as context and are reviewed only when the change breaks their contract.
5. **Leftover pass.** Changed code no walk reached is still reviewed and listed as unreached.
6. **Disprove before show.** A separate pass tries to falsify each finding with only the diff and the cited code. What fails goes to the demoted drawer.
7. **Anchor to lines.** Each finding's quoted code is matched in its hunk to get the exact file and line.
8. **Verdict and scores.** A rule-based verdict (Needs rework, Merge after fixes, Merge, Can't judge), an implementation score from evidence-backed checks, and a simplicity score. Every event streams to your browser and is saved in SQLite for replay, with tokens, cost and time.

## Where things live

- Sessions: `~/.prtrail/sessions.db` (set `PRTRAIL_HOME` to move it).
- Clones and read-only worktrees of reviewed PRs: `~/.prtrail/repos/` and `~/.prtrail/worktrees/` (`prtrail sessions rm` removes a review's worktree).
- What you teach prtrail: `<repo>/.prtrail/learnings.toml`. It holds Teach rules, answers you marked "remember", and findings you marked as an intended trade-off (file, one line and your reason, never code). Commit it so your team's reviews agree; a finding that matches a recorded trade-off is moved to the demoted drawer with "You marked this as an intended trade-off on <date>". Sessions with no repo on disk use `~/.prtrail/learnings.toml`. Older `memory.toml` files in both places are still read. Plain TOML, safe to edit by hand.
- Stats: computed on demand from `sessions.db` by `prtrail stats` or the Stats screen. No telemetry; nothing is sent anywhere.
- Defaults: `~/.prtrail/config.toml` or `<repo>/.prtrail/config.toml`, for example:

  ```toml
  [default]
  model = "claude-sonnet-5-6"
  effort = "medium"
  budget_usd = 5.0
  port = 4317
  repo_rules = true   # read AGENTS.md, CLAUDE.md, CONTRIBUTING.md... from the base commit
  ```

## Privacy

- The server listens on 127.0.0.1 only.
- Code leaves your machine only for the model provider you choose. `prtrail demo`, `estimate`, `brief`, `export` and stored-review answers make no model call.
- `prtrail post` (or Post in the preview) sends the previewed review text, including the quoted lines, to the PR on GitHub with your own `gh` sign-in. Nothing goes to GitHub otherwise.
- prtrail is read-only toward the reviewed repo: no hooks, no commits. It posts to GitHub only when you run `prtrail post` or press Post in the preview, and then only a draft review that you submit yourself. The one file it writes there is `.prtrail/learnings.toml`, and only when you Teach a rule, remember an answer or mark a trade-off.
- `prtrail doctor` never prints your API key, only whether it is set and its last 4 characters. For Codex it says only how you are signed in (ChatGPT or an API key), never the masked key `codex login status` prints.

## What has been tested for real

prtrail has been run against a real model on one PR so far, so treat everything else here as built and unit tested, not proven.

- **Claude Code backend, run for real.** An earlier build of 0.2.0 reviewed the bundled sample PR (a small FastAPI document service, acme/docs-api, with three planted bugs) with Claude Code on a Mac: 8 min 46 s and about $2.63 of Claude plan usage, all 3 planted bugs found, 162 of 162 changed logic lines read, no duplicate findings, and the repo's planted CLAUDE.md instruction was ignored as it should be. One of the three bugs fell below the 7-finding limit and sat in the demoted drawer; since then such findings show on the Findings page under "Also verified". The same review on 0.1 took 15 min 45 s and $4.87 and showed duplicates.
- **Never run against the real thing yet:** the Anthropic API backend with a real key, the Codex backend (only a fake `codex` written from its docs), posting a draft review to a real GitHub PR (only a mocked `gh`), a real-model second opinion (`prtrail rerun`), a re-review of new commits (`--update`) and resume on a real model, and any review of a real PR from another repo. The test suite also runs on Windows in CI, but prtrail has never been used on a real Windows PC, and the Codex guard against reads outside the worktree only understands bash-style commands.
- **Desktop app:** built on GitHub's Mac and Windows machines and clicked through there by a script (19 checks each, the demo included). It has never been opened on a real Mac or PC or used with a real model.
- **This release itself:** the automated tests pass on Linux, macOS and Windows, the wheel and the source package install cleanly, and both desktop apps build and pass their scripted checks on GitHub's machines. It has not yet been installed and tried by a person on a real Mac or Windows PC.
- **Tested without a model:** about 290 automated tests, the demo replay, and the whole pipeline end to end on the sample repo with a scripted stand-in model. Cost and time estimates for Claude Code and Codex are widened guesses from that one real run.

## What it does not do yet

Honest limits, so you know what to trust:

- The Claude Code backend runs `claude -p` read-only: only Read, Grep and Glob, no settings, hooks, CLAUDE.md, skills or MCP servers from the reviewed repo or your user config, and it stops if Claude Code offers any other tool. (prtrail itself passes the base commit's copy of the repo's guidance files as plain context, the same as on the API backend.) It cannot switch off your organization's managed settings or managed plugin hooks. Its loop also uses more tokens than the API engine.
- The Codex backend runs `codex exec` in Codex's read-only sandbox with web search, MCP servers, hooks, skills, execpolicy rules and your Codex config off (with a key, an empty `CODEX_HOME`). It has never been run against the real Codex CLI, only against a fake written from the Codex docs. Two things rest on behaviour the docs do not spell out: that `project_doc_max_bytes = 0` keeps the repo's AGENTS.md out of the prompt (check it with the canary in docs/USAGE.md before trusting it), and whether the read-only sandbox lets a command read files outside the worktree (prtrail stops any command that names an existing path outside it, before its output reaches the model). Codex reads code with shell commands, so coverage counts only the line ranges of commands prtrail can parse (`sed -n`, `nl`, `cat`, `head`, `tail`); the walk prompt still carries each step's own lines. Codex never says which model answered, so the requested one is recorded. Its estimate is widened like Claude Code's and has not been measured.
- A re-review (`--update`) looks only at the new commits. It keeps the earlier goals, story and checklist answers, and an earlier finding whose own code did not change stays open even if a change elsewhere fixed it (use Rebut, or `--full`).
- A second opinion (`prtrail rerun`) re-runs the whole review: it does not yet re-run only chosen flows, and the guided player does not yet mark the steps where the two runs disagree (the Compare tab lists them). Each session keeps one second opinion; a new one replaces it. A real-model second opinion has not been run yet, only the scripted stand-in and the test fakes.
- TypeScript and JavaScript are parsed with tree-sitter but without the TypeScript type checker, so a call through an interface, a DI token, a generic `Repository<T>` or a function passed around as a value is matched by its name (marked inferred) or not followed. In a repo with more than 400 TypeScript files only the changed files, everything that imports them and what they import two levels down are parsed. If tree-sitter does not install, prtrail falls back to simpler pattern rules and the review says so.
- Confidence bands are not calibrated. They add up signals (survived the disprove step, votes, evidence, anchoring) and have not yet been checked against labelled PRs.
- GitHub posting makes draft reviews only, one inline comment per finding on its anchored line. It never approves, requests changes or submits, and it can't comment on a line outside the PR's diff (such findings are listed as not posted). It has been tested against a mocked `gh`, not yet against a real PR.
- No test or linter runs as evidence, and no languages beyond Python and TypeScript.
- Above 20,000 changed logic lines it reviews what fits the budget and marks the rest as not reviewed. It proposes stacked PRs by entrypoint lane but does not create them, and the reading split's line counts per lane are approximate (scaled from the changed lines each lane's steps hold).

Every product default that is still an open decision is listed in [docs/decisions.md](docs/decisions.md).

## Screenshots

| | |
|---|---|
| ![Reviews list](docs/screenshots/01-sessions-light-1440.png) | ![Live feed in the middle of a run](docs/screenshots/05-live-tab-mid-run-light-1440.png) |
| ![A draft step while the walk is still running](docs/screenshots/06-draft-step-mid-run-light-1440.png) | ![Findings with the demoted drawer, dark theme](docs/screenshots/07-findings-demoted-drawer-dark-1440.png) |
| ![Verdict, coverage, questions and checks](docs/screenshots/08-verdict-and-coverage-light-1440.png) | ![Fix brief for your coding agent](docs/screenshots/10-fix-brief-modal-light-1440.png) |
| ![Cost per phase and model, dark theme](docs/screenshots/11-cost-dark-1440.png) | ![Unchanged code pulled in as context](docs/screenshots/13-step-unchanged-code-light-1280.png) |
| ![A step at 1920 wide, dark theme](docs/screenshots/04-step-dark-1920.png) | ![The story at 1920 wide, dark theme](docs/screenshots/12-story-dark-1920.png) |
| ![A second opinion: two runs compared](docs/screenshots/14-compare-light-1440.png) | ![A re-review of the new commits: fixed, still open and new](docs/screenshots/15-rereview-light-1440.png) |

All screenshots are in [`docs/screenshots/`](docs/screenshots/).

## Development

```bash
pip install -e ".[dev]"
python -m pytest -q
```

CI (`.github/workflows/ci.yml`) runs the tests on Ubuntu and macOS for Python 3.10 and 3.13 and on Windows for Python 3.13, builds and smoke tests the wheel, and fails when the committed UI in `src/prtrail/web/` does not match a fresh `npm run build` of `frontend/`. The version lives only in `src/prtrail/__init__.py`. How to cut a release is in [RELEASING.md](RELEASING.md).

To run the real pipeline end to end without a key (tests and demos only), use the scripted stand-in model on the sample repo:

```bash
python examples/make_acme_repo.py /tmp/acme-docs-api && cd /tmp/acme-docs-api
PRTRAIL_FAKE_LLM=1 prtrail review --local main..feature/async-extraction
```

The frontend source is in `frontend/` and builds into `src/prtrail/web/`. See `docs/ARCHITECTURE.md` for the data contract and module owners, and `docs/spec.md` for the full product spec.

## License

Apache-2.0. See [LICENSE](LICENSE). The web UI bundles React, dagre and highlight.js (MIT and BSD-3-Clause) and the Inter and JetBrains Mono fonts (SIL OFL 1.1); their licences ship in `src/prtrail/web/THIRD_PARTY_NOTICES.txt`.
