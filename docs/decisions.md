# Open decisions and the defaults v1 uses

These are the 18 open decisions from `docs/spec.md` ("Open decisions, most important first"). Each one is
built with its default so v1 works today. None of them has been answered yet.

**Every row is: Default, not yet confirmed.** Changing an answer later means changing the code
named in "Where it lives".

| # | Decision | Default used in v1 | Status | Where it lives |
|---|---|---|---|---|
| 1 | Default engine: our own loop on the Anthropic API, Claude Code as an optional backend? | Both, chosen per review with `--backend api` or `--backend claude-code`: our own loop on the Messages API with read-only tools, or the user's signed-in Claude Code CLI run read-only and isolated. A third, `--backend codex` (the user's signed-in OpenAI Codex CLI, read-only sandbox), was added Dec 24 as a build default; see "Codex backend defaults" below. | Confirmed, Dec 23 | `src/prtrail/engine/llm.py` (`LLM`, `make_client`), `src/prtrail/engine/pipeline.py` |
| 2 | Who is the v1 user? | Developers reviewing other people's PRs and their own AI-written PRs. | Default, not yet confirmed | Product copy: `README.md`, prompts in `src/prtrail/engine/prompts.py` |
| 3 | How do users pay for model use? | Their own `ANTHROPIC_API_KEY`, or their signed-in Claude Code, which draws on their Claude plan's usage limits. Default: the API if a key is set, else Claude Code if it is installed and signed in. | Confirmed, Dec 23 | `src/prtrail/cli.py` (`cmd_review` key check), `src/prtrail/doctor.py` |
| 4 | Re-review runs blind, then reconciles with the earlier one? | Yes. `prtrail rerun` and the Compare tab: run B never sees run A's findings, verdict, notes, questions or answers (your Teach rules and trade-offs still apply), walks the same steps, then findings are matched, one-run-only findings of medium or above get one fresh check by the other model, and a reconciled verdict uses the usual rules. Run B and the comparison live in the same session. | Default, not yet confirmed | `src/prtrail/engine/rerun.py`, `src/prtrail/engine/reconcile.py`, `src/prtrail/compare.py` |
| 5 | Label 20 to 30 of your own PRs to calibrate confidence? | Yes, after the first spike. Until then confidence bands are uncalibrated signal sums. | Default, not yet confirmed | `confidence_from_signals` in `src/prtrail/engine/verdict.py` |
| 6 | Coverage needed before a verdict | 90% of changed logic lines reviewed; below that the verdict is "Can't judge". | Default, not yet confirmed | `Coverage.threshold` in `src/prtrail/models.py`, `src/prtrail/engine/coverage.py`, rule 1 in `src/prtrail/engine/verdict.py` |
| 7 | Verdict and scoring design | Rule-based verdict. Implementation score from about 25 evidence-backed yes/no checks with caps (critical 40, high 60, missed goal 50). Simplicity 60% local metrics, 40% checks. | Default, not yet confirmed | `src/prtrail/engine/verdict.py`, `src/prtrail/engine/scoring.py` |
| 8 | Review areas in v1 | Correctness, integration, reliability, security, tests, plus the goal verdict. | Default, not yet confirmed | `AREAS` in `src/prtrail/engine/prompts.py`, `Finding.area` in `src/prtrail/models.py` |
| 9 | Languages and frameworks with entrypoint rules first | Python (FastAPI, Flask, Django) and TypeScript / JavaScript (Express, Fastify, Koa, Hono, Next.js, NestJS). Python uses `ast`; TypeScript and JavaScript use tree-sitter, with the old regex rules kept only as a fallback if tree-sitter cannot load. | Default, not yet confirmed | `src/prtrail/engine/rules/*.toml`, `src/prtrail/engine/pygraph.py`, `src/prtrail/engine/tsgraph.py`, `src/prtrail/engine/tsimports.py`, `src/prtrail/engine/tsregex.py` |
| 10 | Above 20,000 production lines | Warn in the estimate, review within the budget, list the rest as not reviewed (so the verdict is likely "Can't judge"). Proposing a split into stacked PRs is not built yet. | Default, not yet confirmed | `src/prtrail/estimate.py` (coverage note), budget stop in `src/prtrail/engine/llm.py` and `pipeline.py` (`_stop`) |
| 11 | Default spending cap | Show the estimate first and ask before spending more than $5 (`--budget`, `--yes`). Model calls stop when the cap is reached. | Default, not yet confirmed | `DEFAULTS["budget_usd"]` in `src/prtrail/config.py`, `cmd_review` in `src/prtrail/cli.py`, `CostTracker` in `src/prtrail/engine/llm.py` |
| 12 | Findings shown by default | 7, ranked by severity times confidence; the rest are in the demoted drawer. | Default, not yet confirmed | `finding_budget` in `run_review`, `rank_and_budget` in `src/prtrail/engine/verdict.py` |
| 13 | Questions a review may ask | 3 per review, never blocking the walk; past that it writes assumptions on findings. | Default, not yet confirmed | `question_cap` in `run_review`, `_handle_question` in `src/prtrail/engine/pipeline.py` |
| 14 | How far into untouched code to read | Direct callers and callees, two hops on high-risk flows, capped at about 12,000 characters of context per step. | Default, not yet confirmed | Context selection in `plan_walk` (`src/prtrail/engine/graph.py`), `CONTEXT_CHARS_PER_STEP` in `pipeline.py` |
| 15 | Small-PR threshold | About 250 changed logic lines and 3 logic files take the one-pass fast path (`--fast` / `--full` override). | Default, not yet confirmed | `FAST_MAX_LOGIC_LINES`, `FAST_MAX_LOGIC_FILES` in `src/prtrail/engine/triage.py` |
| 16 | License | Apache-2.0. | Confirmed, Dec 26 | `LICENSE`, `pyproject.toml` |
| 17 | Name | prtrail. | Default, not yet confirmed | `pyproject.toml`, package `src/prtrail/` |
| 18 | Ambition and success measure | A serious tool others install; measured by time to a confident decision on a large PR and issues caught with the tool vs without. | Default, not yet confirmed | Not in code; drives polish and the benchmark plan |

## Model defaults

Not one of the 18, recorded here so it is easy to change:

* Walk model: `claude-sonnet-5-6` (`DEFAULT_MODEL` in `src/prtrail/engine/pricing.py`, `DEFAULTS["model"]` in `src/prtrail/config.py`).
* Deep model for the disprove step: the walk model, except `claude-opus-5-6` when the walk uses the default model at `--effort high` or above; `--deep-model` always wins (`deep_model_for` in `pricing.py`). Changed Dec 24: the first real review spent $3.44 of $4.87 on an Opus disprove step at low effort.
* Duplicate candidates are merged before the disprove step (`engine/dedupe.py`), and confirmed critical, high and medium findings are never pushed out of view by the finding budget (`rank_and_budget`).

## Repo conventions and learnings defaults (v2)

Not one of the 18; defaults picked while building, easy to change:

* Repo guidance files are on by default (`repo_rules = true`), read only from the PR's base commit, capped at 6,000 characters (`TOTAL_CAP` in `src/prtrail/engine/repo_rules.py`). A PR that adds or edits AGENTS.md or CLAUDE.md therefore reviews against the old copy; the edit itself is reviewed as a normal changed file.
* A recorded trade-off demotes a new finding when the file is the same and the title is similar (`titles_similar` in `src/prtrail/engine/learnings.py`: text ratio 0.75 or more, or 60% of the meaningful words shared). A different file never matches, so a moved trade-off is flagged again once.
* User-scope Teach rules and remembered answers (`~/.prtrail/learnings.toml` and the older `memory.toml`) now reach the walk for their repo. Before, only the repo file did, though the Teach message said "Next reviews will follow it".

## Re-review and resume defaults (v2)

Not one of the 18; defaults picked while building, easy to change:

* `prtrail review` with an earlier finished review of the same PR at an older head asks "Review only the commits pushed since?" in a terminal (Enter means yes) and runs a full review with a tip when not in a terminal or with `--yes`. `--update` always re-reviews, `--full` always reviews everything (`pick_previous` in `src/prtrail/cli.py`).
* An earlier finding's "code" is its enclosing function at the new head, or its lines plus 5 either side when no function is known (`WINDOW` in `src/prtrail/engine/rereview.py`). Only a change there costs a fix check; anything else keeps it open for free.
* The fix check runs on the deep model, like the disprove step. When it fails or the budget runs out, the finding stays open and says it was not re-checked.
* A re-review keeps the earlier goals, story and checklist answers instead of paying for those passes again. `--full` gives a fresh look.
* A resumed review keeps one budget for the whole review: what the interrupted part spent counts. `--budget` on `prtrail resume` sets the new cap.
* A Claude Code usage limit that resets within 15 minutes is waited out with a visible countdown; a later reset (or one that outlasts the retries) pauses the review, and so does an API rate limit that outlasts six retries.

## Second opinion defaults (v2)

Not one of the 18; defaults picked while building, easy to change:

* Default second model: Opus 5.6 after a Sonnet review, else Sonnet 5.6; run A's effort and backend (`default_second_model` in `src/prtrail/engine/rerun.py`).
* The spec said to carry the user's answers to questions and rebut reasons into the new run. Run B gets neither, because a question's text and a rebutted finding are run A's model output and would anchor run B. Answers you save with "remember" (learnings.toml) still reach it.
* Run B asks no questions (`question_cap=0`); it writes assumptions, since the questions screen belongs to run A.
* Cross-checks only for one-run-only findings of medium severity or above, one pass, on the other run's deep model. A "not real" without cited code does not settle a disagreement.
* Run A's verdict, findings and header stay as they were; the reconciled verdict is shown on the Compare tab and in `prtrail compare`, not swapped into the header.
* One second opinion per session; a new one replaces it.

## Codex backend defaults (v2)

Not one of the 18; picked while building the Codex backend (Dec 24), easy to change. Built from the Codex docs and
tested only against a fake `codex`; nothing here has run against the real CLI yet.

* Backend choice: a third backend, `--backend codex`, beside the API and Claude Code. With no `--backend`, Codex is
  used only when neither `ANTHROPIC_API_KEY` nor a signed-in Claude Code is there, so nothing changes for anyone who
  has those (`choose_backend` in `src/prtrail/engine/backends/__init__.py`).
* Models: `gpt-6.2-sol` for the walk, `gpt-6.3-astra` for the disprove step at `--effort high` or above, the same
  rule as Sonnet and Opus (`CODEX_DEFAULT_MODEL`, `CODEX_DEEP_MODEL`, `deep_model_for` in `pricing.py`). The config's
  Claude model is swapped for the Codex default with a note; a Claude model passed with `--model` is an error.
* Second opinion: the default stays Opus after Sonnet on the same backend. Codex is offered (CLI hint, Compare tab
  button) only when it is installed; picking it defaults run B to GPT-6.2 Sol, or GPT-6.3 Astra after a Sol review
  (`default_second_model`, `second_opinion_backends` in `src/prtrail/engine/rerun.py`).
* Auth: `auto` uses `CODEX_API_KEY` when set (billed to the key, empty private `CODEX_HOME`), else the Codex login
  in your own `CODEX_HOME` with `--ignore-user-config`. prtrail never copies `auth.json`, because a refreshed token
  in a copy could sign you out of Codex.
* Prices: OpenAI standard tier, short context, from the API pricing page on Dec 24 (`PRICES` in `pricing.py`).
  Requests over 272,000 input tokens cost more and are not modelled. On a ChatGPT plan the number is the API price
  of the same tokens, not a bill.
* Coverage: only the line ranges of read commands prtrail can parse count; the walk prompt already carries each
  step's own lines, so a normal review still reaches full coverage.

## GitHub draft review, size notice and Blockers only (v2)

Not one of the 18; picked while building these before-launch features (Dec 24), easy to change.

* GitHub posting: drafts only (no `event`, so GitHub keeps the review pending); confirmed findings by default, potential
  ones only when asked; demoted and disputed never. Findings whose line is outside the PR's diff are skipped up front
  when the repo is on disk, because one bad line makes GitHub refuse the whole draft. The comment says the severity
  (and "potential" when it is), which the brief did not ask for, so the reader can triage at a glance.
* A moved PR head refuses the post instead of re-anchoring, since a line in an older commit may not exist any more.
* Size thresholds: 400 changed logic lines (SmartBear and Cisco, 200 to 400 lines per sitting) or 20 logic files
  (Microsoft), 20,000 for stacked PRs. A sitting holds up to 400 lines; a bigger lane is read in parts.
* Blockers only follows the brief literally: confirmed critical, high and medium. A potential or disputed high
  finding also moves the verdict to "Merge after fixes" but is hidden by the switch; the hidden count line says so.

## Desktop app (Dec 26)

Not one of the 18. The maintainer asked for a Windows app and a Mac DMG, unsigned for now. The code is in `desktop/`.

**Pick: PyInstaller for the bundle, pywebview for the window**, with Inno Setup for the Windows installer and `hdiutil`
for the DMG. The app starts prtrail's own server on `127.0.0.1` and shows it in the system's web view (WKWebView on a Mac,
WebView2 on Windows). Why, against the other realistic ways:

| Option | Why not |
|---|---|
| Tauri with prtrail as a sidecar | Still needs PyInstaller for the Python half, plus Rust and a second language to maintain, for a window that uses the same system web view. |
| Electron with a sidecar | The same two halves, and it ships a whole browser with every download. |
| Briefcase, py2app, Nuitka | One tool for both systems is the point. py2app is Mac only; Briefcase and Nuitka would work, with less proof for packages with compiled parts such as pydantic and tree-sitter. |
| PyInstaller and the user's browser, no window | Smallest, but there is nothing to close, so the server has no clear end. |
| A web app or PWA | prtrail reads local repos and runs git, gh and the model CLIs on the user's computer. |

Choices inside it:

* **A start screen.** The browser UI could only show reviews; starting one needed the terminal. The app adds its own page
  (`/desktop`) to pick a pull request or two branches, see the cost, and start. It lives in `desktop/` and borrows the
  built UI's stylesheet, so `frontend/` is unchanged.
* **Finding git, gh, claude and codex.** An app opened from Finder gets a bare PATH. On a Mac the app asks the login shell
  once for its PATH and a fixed list of variables; on Windows it re-reads the PATH from the registry. Both add the usual
  install folders.
* **Money.** Checking the cost is free and always comes first. Starting needs a click. The calls that can start a review
  need a token only the window has, and requests with another Host header are refused.
* **API key.** One pasted in the app is kept in memory until it quits. Saving it would need the system keychain, which is
  a separate decision.
* **Windows.** The app hides the console window every git or model call would flash. What else Windows needs (UTF-8 output,
  running the program behind `claude.cmd`, a safe liveness check) started here and moved to `prtrail/procutil.py`, so the
  command line version has it too.
* **Quitting** pauses running reviews and stops the model CLIs they started. It asks first when a review is running.
* **Mac build is Apple silicon only.** An Intel build doubles the most expensive minutes in the plan. Add one once the repo
  is public, when standard runners are free.
* **Unsigned.** A Mac shows a warning that is passed in System Settings; Windows shows SmartScreen, and Smart App Control
  blocks the app outright. `desktop/INSTALL.md` has the steps. Signing would be:
  * **Mac:** the Apple Developer Program, $99 a year. With a Developer ID signature and notarization the app opens with one
    ordinary question.
  * **Windows:** a certificate from a commercial authority, $150 to $300 a year by Microsoft's figures. Azure's cheaper
    signing service (about $10 a month) does not take individuals or organizations in India. A signature shows the
    publisher's name and satisfies Smart App Control, but SmartScreen still warns until enough people have installed it.
    The Microsoft Store route (MSIX) is free and has no warning, and would need the app repackaged.
  * Sources: [Apple](https://developer.apple.com/programs/whats-included/),
    [Microsoft on signing options](https://learn.microsoft.com/en-us/windows/apps/package-and-deploy/code-signing-options),
    read Dec 26.
* **Builds are started by hand** and stay workflow artifacts for two weeks. On the Free plan a private repo gets $12 of runner
  time a month; a Mac minute costs $0.062, a Windows one $0.010, a Linux one $0.006
  ([GitHub](https://docs.github.com/en/billing/reference/actions-minute-multipliers), read Dec 26).

What was checked, last on Dec 28 IST (run 52156046267, commit c4d60c2), on GitHub's own Windows Server 2025 and macOS 26
(Apple silicon) machines, with the installed app: it opens, the page is styled and fits, the setup check names what is
missing, the demo plays, a second launch joins the first, a review of the sample repo runs start to end through a
scripted `claude`, all 3 planted bugs show on the Findings tab with the demoted drawer closed, also when the finding
budget cut one of them, and quitting mid-review saves it as paused with nothing left running (19 of 19 checks on both).
Not checked: a real person's PC or Mac, the security warnings, a real model, a pull request link with a signed-in `gh`,
the folder picker and the question before quitting.
