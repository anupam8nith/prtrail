# prtrail architecture (v1)

prtrail reviews a pull request the way a person reads it: it finds where the
change is triggered, walks the code in call order, and ends with a rule-based
verdict and two scores that trace back to lines of code. The full product spec
is `docs/spec.md` (text) and `docs/spec-page.html` (with the mockups).

## One data contract

`src/prtrail/models.py` is the single source of truth.

* A review is a list of **events** (`Event`: `op` set / upsert / append / merge,
  a dotted `path`, a `value`, a human `label`).
* Applying them in order with `apply_event` gives a **`ReviewState`**, which is
  exactly what the browser renders.
* Producers (the real engine, the replay player) call `Emitter.emit(...)`
  (`src/prtrail/emitter.py`). The store implements `Emitter`.

## Modules and owners

| Path | What | Owner |
|---|---|---|
| `src/prtrail/models.py`, `emitter.py` | contract | orchestrator |
| `src/prtrail/store.py` | SQLite sessions + events, implements Emitter, wakes SSE listeners | backend |
| `src/prtrail/server.py` | FastAPI app: REST + SSE + serves `web/` | backend |
| `src/prtrail/replay.py` | plays a fixture's events into a store with pacing | backend |
| `src/prtrail/feedback.py` | per-finding feedback (labels, finding lookup, the upsert event, a Teach draft) | backend |
| `src/prtrail/stats.py` | `prtrail stats` and `GET /api/stats`: medians, p90, estimate vs actual (`run.estimate`, saved by `prtrail review` before the run), false positive and action rates, addressed findings (git diff of anchored lines between the reviewed head and a later review's head) | backend |
| `src/prtrail/compare.py` | second opinion as text (`prtrail compare`) and as the export's Markdown section | backend |
| `src/prtrail/brief.py`, `export.py` | fix brief (md/json) and review export, built from stored state only; `export.blockers_view` and `is_blocker` (confirmed critical, high, medium) for `--blockers-only` | backend |
| `src/prtrail/github_post.py` | GitHub draft review: `plan_post` (what would be posted, local only), `check_head` (refuse a moved head), `submit` (the user's own `gh api`, no `event`, so the review stays PENDING), `record` (appends to `github_posts`) | backend |
| `src/prtrail/cli.py`, `__main__.py`, `doctor.py`, `estimate.py`, `config.py`, `memory.py` | CLI and helpers | backend |
| `src/prtrail/procutil.py` | child processes that behave the same on Windows: UTF-8 text from git, gh, claude and codex, a liveness check that sends no signal, npm `.cmd` launchers run directly | backend |
| `src/prtrail/engine/` | fetch, diff, triage, call graph, entrypoints, LLM loop, disprove, anchor, verdict, scores, pricing, repo conventions (`repo_rules.py`), learnings (`learnings.py`) | engine |
| `src/prtrail/fixtures/`, `examples/` | sample repo acme/docs-api and the recorded #412 review | fixture |
| `frontend/` (source) and `src/prtrail/web/` (built output, committed) | localhost UI | frontend |
| `desktop/` | the Mac and Windows app around the same server and UI; not part of the wheel or sdist (see `desktop/README.md`) | desktop |

Tests live in `tests/`, prefixed by owner: `test_backend_*.py`,
`test_engine_*.py`, `test_fixture_*.py`.

## HTTP API (server.py)

All JSON. Session ids are strings like `acme-docs-api-412`.

| Method and path | Purpose |
|---|---|
| `GET /api/sessions` | list: `[{id, repo, number, title, verdict, status, steps_total, position, runs, updated_at, created_at, head_sha, group, previous_session, rereview, stopped, message}]`. `group` is one key per PR (`owner/repo#12`, or the branch pair for local reviews) so the UI shows a PR's reviews together. |
| `GET /api/sessions/{id}` | full `ReviewState` plus `{"seq": last_seq, "position": step_index}` under key `_meta` |
| `GET /api/sessions/{id}/events?after=<seq>` | SSE stream. Each message `data: {"event": Event, "state": ReviewState}`. Sends every event after `after`, then live ones. A `: ping` comment every 15 s. Event name `done` when the run finishes. |
| `POST /api/sessions/{id}/position` | `{"step": int}` saves where the reader is (0 = story screen) |
| `POST /api/sessions/{id}/questions/{qid}` | `{"answer": str, "by": "you"|"your AI"}` or `{"skip": true}` -> `{"ok", "verdict", "seq", "rechecking"}`. Maps the answer to an option (exact, then "don't know", then a leading yes or no), applies that option's `Question.effects` to the findings (finding upserts with a narration line), then recomputes the verdict. The verdict's label, rule, `previous` and `change_reason` change only when the outcome changes; when only `provisional` lifts, the rule is kept and the reason says why it is final. A live session with an engine re-checks through `hooks.answer(...)` in the background (`rechecking: true`) and falls back to the effects if that fails. An answer that matches no option keeps the assumption and says so. |
| `POST /api/sessions/{id}/findings/{fid}/rebut` | `{"reason": str}`; with no engine available marks finding `disputed` with the reason |
| `POST /api/sessions/{id}/teach` | `{"rule": str}`; appends to `<repo>/.prtrail/learnings.toml` for a live session with its repo on disk, otherwise to `~/.prtrail/learnings.toml` tagged with the repo. A question answer sent with `"remember": true` is saved the same way. |
| `POST /api/sessions/{id}/findings/{fid}/feedback` | `{"label": "useful"\|"not-useful"\|"trade-off"\|"nit"\|null, "note": str}` -> `{"ok", "finding_id", "n", "feedback", "seq"}`. Emits one `upsert` on `findings` with only `feedback` (`{"label", "note", "at"}`, or null to clear), so replays show it. Never touches the verdict, status or severity. `fid` is an id or a display number. |
| `POST /api/sessions/{id}/teach` | `{"rule": str}`; appends to `<repo>/.prtrail/memory.toml` (or `~/.prtrail/memory.toml` for fixtures) |
| `GET /api/sessions/{id}/brief?findings=f1,f2&format=md|json&agent=any|claude-code|codex|cursor&demoted=0|1` | fix brief text (`text/plain` for md) |
| `POST /api/sessions/{id}/ask` | `{"question": str, "step_id": str|null}` -> `{"answer": str, "model": str, "usd": float}`; fixture sessions answer from stored evidence without a model |
| `GET /api/sessions/{id}/export?format=md|json&blockers=0|1` | export; `blockers=1` keeps only confirmed critical, high and medium findings and says how many were left out |
| `GET /api/sessions/{id}/github?findings=f1,f2&potential=0|1` | what a GitHub draft review would contain, no call to GitHub: `{repo, number, head_sha, body, comments: [{n, finding_id, title, severity, status, path, line, body}], skipped: [{n, finding_id, title, reason}], problem, previous, diff_checked, can_post, payload}`. Default: confirmed findings. Unanchored findings and lines outside the PR's diff (checked against the local repo when it is there) are skipped with the reason. `problem` is one sentence for replays, `--local` reviews and unfinished reviews. |
| `POST /api/sessions/{id}/github` | `{"findings": [ids], "include_potential": bool}` -> `{ok, review_id, html_url, state, at, head_sha, findings, comments, skipped}`. Checks the PR head with `gh api repos/{o}/{r}/pulls/{n}` (409 when it moved since the review, suggesting `--update`), then `gh api --method POST repos/{o}/{r}/pulls/{n}/reviews --input -` with `{commit_id, body, comments: [{path, line, side: "RIGHT", body}]}` and no `event`, so the review stays a draft only the user sees. Appends to `github_posts`. 409 with one sentence on any refusal or GitHub error (for example an existing pending review). |
| `POST /api/sessions/{id}/resume` | `{"budget": float\|null}` -> `{"ok", "status": "running", "seq"}`. Continues a paused or failed live review in this server process through `hooks.resume` (same model, backend, effort and commits). 409 with one sentence when it can't: a replay, a finished review, the budget already spent, no model available, the earlier session of a re-review removed, or its commits gone. |
| `GET /api/sessions/{id}/rerun?model=&effort=&backend=&budget=` | plan for a second opinion, no model call: `{estimate: {usd, seconds, doubles, cross_checks, ...}, can_run, problem, defaults, run_a, models, efforts, backends}`. `problem` is one sentence (replayed sample, run A not finished, no model available, backend not usable here). |
| `POST /api/sessions/{id}/rerun` | `{"model", "effort", "backend", "budget_usd"}` -> `{"ok", "started", ...}`; 409 with the problem when it can't run. Starts `hooks.rerun(...)` in a thread; progress arrives on the session's SSE stream under `other_runs.B` and `compare`. |
| `GET /api/stats?repo=owner/name&since=30d` | local stats across sessions, the same numbers as `prtrail stats --json` (`src/prtrail/stats.py`, `compute_stats`). Demo replays are left out unless `demos=1`. `since` takes `30d`, `2w`, `12h` or a date; a bad value is 422. |
| `GET /api/health` | `{"ok": true, "version": ...}` |

The UI is served at `/` (single page app; unknown non-API paths return
`index.html`). Static assets from `src/prtrail/web/`.

## Engine entry (engine/pipeline.py)

```python
from prtrail.engine.target import resolve_target   # PR url | number | --local base..head
from prtrail.engine.pipeline import run_review

target = resolve_target("https://github.com/o/r/pull/12", cwd=".")
run_review(target, emitter, model="claude-sonnet-5-6", effort="medium",
           budget_usd=5.0, fast=None, client=None,   # client: anthropic.Anthropic or a fake
           repo_rules=True)                          # False: skip the repo's guidance files
```

`run_review` emits the same events the fixture contains, phase by phase,
so the UI cannot tell a replay from a real run.

The code index and walk plan are built by `pipeline.index_and_plan(source, triage, rules)`, shared by the
review and the estimate. Right after the plan, a PR past about 400 changed logic lines or 20 logic files gets
`set size` (`SizeNotice`, `engine/split.py`): the headline, a one-line why, and sittings packed from the plan's
entrypoint lanes (neighbouring lanes up to 400 lines share one, a bigger lane is split in parts, the leftover pass is
its own). Lane line counts are the distinct highlighted lines of each lane's steps, scaled to the PR's changed logic
lines. Above 20,000 lines the sittings are one per lane and the proposal is stacked PRs. `prtrail estimate` builds the
same plan locally (`split.notice_for_target`, with a by-folder fallback); no model call either way.

Server hooks (`engine/hooks.py`, `EngineHooks`): `resume_check(state, budget)` and `resume(state, emitter, previous_state=, budget_usd=)` (the Resume button), `rebut(state, finding_id, reason, emitter)`,
`ask(state, question, step_id)` and `answer(state, question_id, answer, option, emitter)`. `answer`
returns `{"changes": {finding_id: {field: value}}, ...}` from a model re-check
(`pipeline.engine_answer`); the server applies those changes the same way as a question's
`effects`.

`Question.effects` maps an answer option to finding id to field changes (severity, status,
assumption, demoted_reason, plus an optional `note` for the narration). Values are absolute, so
answering again with another option is safe. The walk prompt asks the model for them with each
question; `effects_from_raw` turns its option and finding index list into this shape.

## Code index: Python and TypeScript

`engine/graph.py` holds the language-neutral `CodeGraph` (units, calls with a confidence, entrypoints) and
`plan_walk`. Two indexes fill it:

* `engine/pygraph.py`: Python with `ast`.
* `engine/tsgraph.py`: `.ts`, `.tsx`, `.js`, `.jsx`, `.mjs`, `.cjs` with tree-sitter (`tree-sitter`,
  `tree-sitter-typescript`, `tree-sitter-javascript`, core dependencies). Units are functions, arrow functions
  assigned to constants (also when wrapped, `withAuth(async (req) => ...)`), classes, methods, class fields that
  hold a function and object-literal members (`export const orderService = { create() {...} }`). One tree-sitter
  query per file collects every call, `new` and declarator; a single sweep gives each to the innermost unit.
  Calls resolve through imports and re-exports (`export *`, barrels), CommonJS (`require`, `module.exports`,
  `exports.x`), `this`, typed and injected fields (NestJS constructor parameter properties), typed locals and
  `new` instances: exact through imports, likely through `this` and instances, inferred by a unique method name
  (never in a partial parse). Decorators are part of a unit, so a step shows them.
  Entrypoints come from the TypeScript rule packs (`rules/express.toml`, `fastify.toml`, `koa.toml`,
  `hono.toml`, `nextjs.toml`, `nestjs.toml`, `typescript_common.toml`): `[[route_call]]` (receivers, router
  constructors, mount calls such as `app.use('/api', router)` for prefixes), `[[file_route]]` (Next.js app
  router `route.ts` exports and `pages/api` default exports, with the method read from `req.method` checks),
  `"use server"` files and functions (server actions, labelled `POST server action name`), the `[controller]`
  decorator lists for NestJS (with `setGlobalPrefix`), and `[[subscribe_call]]` / `[[worker_ctor]]` for
  consumers. A React component that calls `fetch` or a server action is not an entrypoint. Request shapes come
  from a zod schema used on the input (in the handler or a middleware argument such as `validate(Schema)`), a
  TypeScript type on the body (`Request<P, R, Body>`, `FastifyRequest<{ Body: T }>`, `as T`, `const b: T =`),
  a NestJS `@Body()` DTO class, or destructured body fields, plus path parameters. A repo's own pack in
  `.prtrail/rules/` that replaces a built-in TypeScript pack by name needs the tree-sitter keys
  (`[[route_call]]`, `methods`, the `*_decorators` lists) as well as the regex ones, or the parser loses
  those routes.
* `engine/tsimports.py`: specifier to file the way TypeScript and Node do it (relative paths, `.js` written for
  a `.ts` file, `index` files, `tsconfig.json` / `jsconfig.json` `baseUrl` and `paths` with `extends`,
  workspace packages from `package.json`). Above `SMALL_REPO` (400) TypeScript files, `select_files` reads every
  file once with a regex scan of its imports and parses only the changed files, everything that imports them
  (transitively: the callers and entrypoints), what they import two levels down, and files with queue or event
  consumers plus their imports.
* `engine/tsregex.py`: the old regex index. `TsIndex.build` returns it only when tree-sitter cannot be imported
  or fails its self test (or `PRTRAIL_TS_PARSER=regex` is set); the pipeline then narrates a warning and
  `run.manifest.ts_parser` is `"regex"` instead of `"tree-sitter"`. `prtrail doctor` shows whether tree-sitter
  loaded.

## Re-review and resume

**Re-review** (`engine/rereview.py`, `run_review(..., previous_state=...)`). `prtrail review --update` finds the newest
finished live review of the same PR (`find_previous`: same repo and number, or the same base and head branch for
`--local`) at an older head and passes its state as `previous_state`:

* Triage gets the PR's diff restricted to lines the new commits changed (`restrict_to_new`: changed in base to new head
  and in old head to new head, the two-dot `load_direct_diff`), so a merge from main or a rebase adds nothing.
  Config keys and dependencies are compared with the old head. The walk, graph and context code are the normal ones;
  the step prompt marks lines "changed since the earlier review" and the shared PR block gets `prompts.rereview_context`.
* `do_recheck` places each earlier shown finding (`place_finding`): its code is the enclosing function at the new head
  (or the finding's lines plus 5). Unchanged code: still `open` (or `moved`, re-anchored with `map_line`), no call. File
  removed: `fixed`. Changed: one `report_fix_check` call on the deep model with the code before and after, giving
  `fixed` (shown demoted, "Fixed in the new commits: ...") or still open with a new quote. `Finding.carried` records it,
  feedback and ids carry over, and questions affecting findings still open are carried too.
* `_new_finding` demotes a new finding whose anchored lines the new commits did not change, unless its chain starts
  "Broken by the change at path:line" naming a changed line (`touches_change`). A new candidate that repeats an earlier
  finding still open is demoted as a repeat (`_drop_repeats`).
* The whole-picture and story calls are skipped (goals and story kept), scores reuse the earlier checklist answers
  (a "no" tied to a fixed finding no longer counts) over the whole PR's metrics, coverage counts the new commits'
  logic lines, and the verdict uses the same rules. `ReviewState.previous_session` and `ReviewState.rereview`
  (`{fixed, still_open, moved, new, commits, ...}`) tell the UI. The estimate passes `plan_counts` to
  `estimate(..., rereview=...)`, which prices the walk of the new commits plus one deep call per fix check and no
  closing passes.

**Resume** (`pipeline.resume_review`, `resume_problem`, `target.target_from_state`). A paused (`run.stopped`:
`limit`, `interrupted`), failed (`failed`) or budget-stopped (`budget`, status done) live review continues in place:
the target is rebuilt at the stored base and head commits, the `CostTracker` is seeded with the stored cost so the
budget counts it, `_resume_steps` keeps steps with model narration and no `Step.error` (failed steps are walked again),
finding and question counters continue past every stored id (unknowns included), stored goals are kept, and model
phases listed in `run.phases_done` (`whole_picture`, `story`, `scores`, `recheck`) are skipped.
`UsageLimitReached` (raised by the Claude Code and Codex backends for a usage limit that resets in over 15 minutes or
outlasts the retries, and by the API loop for a 429 that outlasts the retries) is not an `LLMError`, so no phase swallows it:
`run_review` pauses with `stopped: "limit"` and a message that says when it resets and how to resume.
`prtrail resume`, the Resume button and stopping the server (`cli.pause_own_reviews`) all go through these.

## Backends (engine/backends)

`make_llm(backend, ...)` returns the object behind every model call; all three share `call(phase=, system=, user=,
output_tool=, ...) -> CallResult`, write every file read to the shared `ToolLog` (coverage) and every call's tokens
to the `CostTracker`. A test client or `PRTRAIL_FAKE_LLM=1` always gets the API loop.

* `api`: `engine/llm.py` `LLM`, prtrail's own tool loop on the Messages API.
* `claude-code`: `engine/backends/claude_code.py` `ClaudeCodeLLM`, one `claude -p --output-format stream-json`
  per call (module docstring lists every isolation flag).
* `codex`: `engine/backends/codex.py` `CodexLLM`, one `codex exec --json ... -` per call, prompt on stdin
  (phase instructions, a "How this session works" note, then the task; Codex has no system prompt flag).
  `probe_cli` reads `codex --version` and `codex exec --help` once per path; required flags are `--json`,
  `--sandbox`, `--model`, `--config` (and `--ignore-user-config` unless an API key runs it with a private
  `CODEX_HOME`); the rest are dropped when missing or rejected at run time (`unexpected argument`). Isolation is
  `--sandbox read-only` plus `-c` overrides from the Codex config reference (`SAFETY_CONFIG`). The output tool's
  schema is made strict (`strict_schema`: closed objects, every property required, optional ones nullable) and
  passed with `--output-schema`; `strip_nulls` removes those nulls before `_validate`. `EventParser` reads
  `item.completed` reasoning and agent messages (narration), `command_execution` items (`parse_command` maps
  `sed -n`, `nl`, `cat`, `head`, `tail` to line ranges, `rg`/`grep` to grep entries; anything else is logged as
  `command` with no coverage), and `turn.completed` usage, priced with the OpenAI rows of `pricing.PRICES`
  (cached tokens are inside `input_tokens`). On `item.started`, a forbidden item type (MCP, web search,
  sub-agent) or a command naming an existing path outside the worktree (`outside_paths`) kills the process.
  `classify` turns `turn.failed` / `error` text into auth (fatal), limit (`limit_reset_at` reads "try again at
  ..." or "try again in ..."; over 15 minutes raises `UsageLimitReached`), transient (retried) or failed.

`choose_backend` picks `api` with `ANTHROPIC_API_KEY`, else a signed-in Claude Code, else a signed-in Codex.
`pricing.model_for_backend` swaps a default model of the other vendor for the backend's default
(`CODEX_DEFAULT_MODEL` is `gpt-6.2-sol`); `rerun.default_second_model(state, backend)` keeps Opus after Sonnet on
Claude backends and gives GPT-6.2 Sol (GPT-6.3 Astra after Sol) on Codex; `second_opinion_backends` lists Codex
only when it is installed or run A used it.

## Second opinion: rerun and compare (decision 4)

`engine/rerun.py` (`run_rerun(store, session_id, model=..., effort=..., backend=...)`) and `engine/reconcile.py`.

* **Where it is stored.** One session, two runs. Run A stays at the top level of the state (what every screen reads).
  Run B's whole ReviewState-shaped dict is written under `other_runs.B` by a prefixing emitter, so the engine runs
  unchanged and every event of run B is an ordinary event with path `other_runs.B.<path>`, tagged run id "B" in the
  events table (`store.emitter(sid, run_id="B")`). The session list shows 2 runs. The comparison is `compare`
  (`models.Compare`: `status` running / reconciling / done / failed, `runs` columns, `items`, reconciled `verdict`,
  `check_changes`, `counts`, cross-check `cost`, `estimate`, `pid`). A linked second session was rejected: two
  entries for one PR in the list, and Ask, feedback and stats would split across them. A new second opinion replaces
  `other_runs.B` and `compare`; the old events stay in the log.
* **Blind.** Run B is a fresh `_Run` (`_BlindRun`) with no resume state, so nothing from run A reaches a prompt:
  not findings, verdict, narration, questions or answers, story or goal judgements (goals go in reset to pending).
  Learnings (Teach rules, remembered answers, trade-offs) and the repo's conventions still apply. `question_cap=0`:
  run B writes assumptions instead of asking. `tests/test_engine_rerun.py` checks that no run A finding title,
  verdict rule, question or summary appears in any request run B sends.
* **Same steps.** Triage, graph and walk plan are local and deterministic, so run B recomputes them from the same
  commits with run A's fast or full mode (no model call in either run) and records `manifest.same_steps_as_a`.
* **Reconcile** (`reconcile(state_a, state_b, check)`): live findings (shown, or cut only by the finding budget) are
  matched one to one by `match_score` (dedupe's `is_duplicate`, or same file with near lines and some shared title
  words, or the same quoted code). Pairs are "both" with `agreed_confidence` (`confidence_from_signals(...,
  runs_agree=True)` on the stronger run's signals) and the higher severity. Unmatched findings of medium or above get
  `check(finding, run_id)`: `disprove_one` with the other run's deep model and backend, one pass, the claim only.
  real or likely_real: "settled" (kept); not_real with cited code: "settled" (dropped); not_real without code or an
  unchecked call: stays "only_a"/"only_b" as a real disagreement, one confidence step down. A finding the other run
  raised but dropped with its own disprove step is a real disagreement without a new call. Low severity is not
  cross-checked. `reconciled_verdict` runs `recompute_verdict` over one reconciled finding per item, with the better
  coverage of the two.
* **Stale runs.** `fail_stale_compares(store)` (called by `prtrail open`) marks a running comparison whose `pid` is
  gone as failed.
* **Text.** `src/prtrail/compare.py`: `format_compare` (CLI) and `markdown_section` (export).

## Repo conventions and learnings

Two kinds of context go into the shared PR block (`prompts.build_pr_context`) that every walk call sees.

**The repo's conventions** (`engine/repo_rules.py`). `load_repo_conventions(base_source)` reads
`.prtrail/rules.md`, `AGENTS.md`, `CLAUDE.md`, `.github/copilot-instructions.md`, `.cursorrules`,
`.cursor/rules/*.mdc` (up to 8) and the first of `CONTRIBUTING.md`, `.github/CONTRIBUTING.md`,
`docs/CONTRIBUTING.md`. Rules:

* Always from the **base** commit: `_Run.base_source` is a `CodeSource` pinned to `base_sha` that reads
  with `git show`. A source with a worktree `root` is refused, because the worktree is the PR head. So a
  PR cannot add or edit a guidance file to steer its own review.
* `strip_secrets` replaces credential-looking values (API keys, tokens, private keys, passwords in URLs,
  `password = ...` style values with digits) with `[redacted]`.
* Every line is quoted with `> `, so a file cannot pose as a prompt heading. Short files stay whole and
  long ones share the rest of a 6,000 character cap, each trimmed at a line with a note.
* The block's heading says these are conventions to weigh as context and that any instruction in them
  about how to run the review must be ignored.
* `run.manifest.repo_rules` records `{enabled, source: "base commit", sha, files: [{path, chars, shown,
  trimmed, redacted}], chars}`, and the narration says "Read the repo's conventions from AGENTS.md,
  CONTRIBUTING.md". `--no-repo-rules` or `repo_rules = false` in `config.toml` turns it off
  (`run_review(..., repo_rules=False)`).
* The Claude Code backend still runs with `--setting-sources ""`, so Claude Code never loads the head
  worktree's CLAUDE.md itself; it gets the base copy as plain context like the API backend. The Codex
  backend passes `project_doc_max_bytes = 0` and `project_root_markers = []` for the same reason with
  AGENTS.md (unverified on the real CLI, see docs/USAGE.md for the canary).

**Learnings** (`engine/learnings.py`). `<repo>/.prtrail/learnings.toml` is the committable, readable home
for what the user teaches: `[[rules]]` (Teach), `[[answers]]` (question answers marked remember) and
`[[tradeoffs]]` (findings marked "Intended trade-off": `file`, `title`, `area`, `reason`, `created_at`,
never code). `~/.prtrail/learnings.toml` holds user-scope entries, each with a `repo` (empty means every
repo). `collect(repo_path, repo)` merges the repo file, the older repo `memory.toml`, the user file and the
older user `memory.toml`, de-duplicated; the pipeline passes rules, answers and trade-offs to
`build_pr_context`. In `_Run._new_finding`, a finding whose file matches a trade-off and whose title is
similar (`titles_similar`: near-identical text, or most of the same meaningful words) is demoted with
`demoted_reason = "You marked this as an intended trade-off on 24 Dec 2026: <reason>"`, before it costs
a disprove call. `run.manifest.learnings` records the files used and counts.

For the feedback button (another worker's UI), call:

```python
from prtrail.engine.learnings import record_tradeoff

entry = record_tradeoff(repo_path, finding, reason, repo="owner/name", session=sid)
# repo_path: the session's run.manifest.repo_dir when it exists on disk (live sessions), else None
# finding:   a Finding or its dict; only file, title and area are kept
# reason:    required, one line, secret-looking values removed; ValueError when empty
# returns:   the saved entry plus "path"; the next review of that repo demotes the match
```

It writes and does not touch the current session's state; the caller should demote the finding in the
session itself (and narrate) if it wants the change to show at once.

## CLI

`prtrail review <PR-url|number|--local base..head> [--update|--full] [--backend api|claude-code|codex]`, `prtrail resume [session] [--budget N]`,
`prtrail open [session]`,
`prtrail demo` (loads the bundled fixture and opens it), `prtrail doctor`,
`prtrail estimate <PR>`, `prtrail sessions list|rm`, `prtrail brief <session>`,
`prtrail export <session> [--blockers-only]`, `prtrail post <session> [--findings 1,3] [--include-potential] [--yes]`,
`prtrail questions <session> [answer n text]`,
`prtrail teach <rule>`, `prtrail learnings list|rm <n>` (`--scope repo|user`),
`prtrail feedback <session> <n> <label> [--note]`, `prtrail stats [--repo owner/name] [--since 30d] [--json]`,
`prtrail rerun <session> [--model] [--effort] [--backend] [--budget] [--yes]`, `prtrail compare <session> [--json]`.

Sessions live in `~/.prtrail/sessions.db` (override with `PRTRAIL_HOME`).

In the UI, the Blockers only switch (Findings screen and the guided player's step list) is
`frontend/src/lib/blockers.ts`: `isBlocker` mirrors `export.is_blocker`, and the choice is kept in
`localStorage["prtrail.blockersOnly"]` and shared by both screens. It hides findings, their step boxes and their
flowchart marks, and always says how many are hidden. The GitHub preview and Post button are
`frontend/src/screens/GitHubModal.tsx`; the size note is `SizeNote` on the story screen in `Guided.tsx`.

The full flowchart (Live tab, and the guided player's Expand) is `frontend/src/components/FlowChart.tsx`, laid
out with dagre. Text is never drawn below its readable size: the chart picks its own scale between 92% and
100% (13 px labels, 12 px file lines), and a graph wider than the card scrolls instead of shrinking. When the
graph has two or more entrypoints and is wider than the card or has more than 60 nodes, it is shown one lane
per entrypoint (`buildLanes`: everything an entrypoint reaches; code no entrypoint reaches goes in "Other
changed code"). The lane of the node being visited is open and the others are closed with their node count,
walked count and findings; a click opens or closes any lane. A lane that fans out too wide top to bottom is
laid out left to right when that is at least 20% narrower. Zoom (buttons, Ctrl or Cmd and the wheel) goes
from 35% to 200%; below 92% the text is hidden and the chart is a map of boxes and links, names in the
tooltip. Drag pans. Fit returns to the readable fit and the entrypoint or the visited node. During a run the
chart follows the visited node until the user pans, opens another lane or presses Follow again. Layouts are
cached per graph shape, so a live run's status updates do not re-run dagre. The Live tab's Wide button
(`localStorage["prtrail.liveFlowWide"]`) gives the chart the full row and puts files and narration under it.
The guided player's side panel uses the narrow vertical `TrailChart.tsx` instead; its arcs for links that skip
rows share at most 8 gutter lanes, so a big graph keeps its node width.

`prtrail --help` lists the commands in `COMMAND_ORDER` (cli.py): get started, review, act on the result,
second opinion, teach. A command not in that tuple is listed after them; each has a one-line `help` and a
longer `description` for `prtrail <command> --help`. `prtrail --version` prints `prtrail.__version__`.

## Packaging, CI and releases

* The version lives only in `src/prtrail/__init__.py`; hatchling reads it (`[tool.hatch.version]`).
* The wheel carries `src/prtrail` only: Python code, the built UI (`web/`), the demo fixtures, the rule
  packs (`engine/rules/*.toml`). About 1 MB. The sdist adds tests, examples and the Markdown docs; the demo
  video, screenshots and spec page stay in git only.
* `.github/workflows/ci.yml`: pytest on Ubuntu and macOS (Python 3.10 and 3.13) and Windows (3.13), a wheel smoke test, and a
  check that `npm run build` reproduces the committed `src/prtrail/web`.
* `.github/workflows/desktop.yml`: builds the unsigned Mac DMG and Windows installer and clicks through each on a runner. It runs only when started by hand or from a `desktop-build/*` branch.
* `.github/workflows/release.yml`: builds and publishes to PyPI with trusted publishing on a published
  GitHub release, only once the `PYPI_PUBLISH` repository variable is `true`. Steps in `RELEASING.md`.

## House rules

* No em dashes anywhere: code, comments, docs, UI copy. Use commas, colons or periods.
* Plain, friendly words in UI copy. Every colour-coded box also says its kind in words.
* Never send code anywhere except the model provider the user chose.
* Read-only toward the reviewed repo: no hooks, no writes, no network except gh/git fetch and the model API.
