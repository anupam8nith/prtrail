> Text copy of the prtrail spec, draft of Dec 21, 2026. The diagrams and screen mockups are in spec-page.html.

Draft spec for iteration, December 21, 2026. Figures marked "estimate" are not yet measured.

# PR Review Studio: review a pull request the way a person reads it

A pip-installed tool that opens a live page on your Mac, starts where the change is triggered, walks the code in call order while you watch, and ends with a rule-based verdict plus two scores you can trace to lines of code.

It does not post comments by default, it does not grade style, and it never shows a finding it could not anchor to a line or survive an attempt to disprove. Everything it sends leaves your machine only for the model provider you choose.

[Step through the example walk](#walk) or jump to the [open decisions](#decisions).

Red outline: changed code. Grey: unchanged context. Red fill: a finding pinned where it appears. Dashed: a link the model inferred rather than found in code. Sample PR, for illustration.

## Review is now the bottleneck, and people approve code they don't understand

AI writes more and bigger pull requests than humans can read. The numbers below come from a 2026 survey of 377 engineers and leaders, run by LeadDev and sponsored by CodeRabbit, so treat them as direction.

**45%**name code review their biggest delivery bottleneck

**70%**don't fully understand the AI-written code they approve

**18%**say reviewers have enough context to judge blast radius

**0.9 to 19%**of valid AI review comments led to a code change, against about 60% for human comments (study of 16 GitHub Actions)

## Every existing reviewer breaks in the same few places

Each row is a documented failure of a shipping tool, and the design decision that answers it.

| Bottleneck | Evidence | How this design answers it |
|---|---|---|
| Noise | 56.3% of 31,073 CodeRabbit comments were rejected; 43.3% of those were false positives | Finding budget of 7, no style comments from the model, every finding must survive a disprove step |
| Findings trickle out | Copilot raised new comments for 5 rounds on one PR; one Bugbot PR took 28 iterations | One complete pass; a new push re-checks only changed units and old findings |
| Silent partial reviews | Bugbot said "no bugs" after only 34 of 71 files fit (since fixed to label partial reviews) | Coverage shown on the verdict; below 90% the verdict is "Can't judge" |
| Missing intent | Code shows what changed, not why; reviewers rebuild intent from the PR text | Intent from PR, issue and commits, and a goal-by-goal verdict |
| No sense of impact | Only 18% say reviewers have enough context for blast radius | Entrypoint-first walk with callers and a growing flowchart |
| Wrong lines | open-code-review built a separate positioning module for this | Every finding quotes code; a deterministic step pins it to the line or marks it unanchored |
| Precision vs recall | open-code-review: recall 20.0% vs 28.9% for Claude Code, precision 33.9% vs 7.23% | Demoted drawer keeps dropped findings visible; Rebut re-checks one finding |
| Settled conventions repeat | 42% of rejected CodeRabbit comments clashed with design choices or preferences | Teach saves a convention to a repo file so it stops coming back |
| Rate limits and lost work | CodeRabbit Essentials drops to 1 review an hour after 60 in 7 days; rate-limited reviews pause | Checkpointed queue with visible backoff; optional fallback model, labelled |
| Big PRs refused | GitHub's diff API returns 406 above 3,000 lines or 300 files | Diff from local git in a worktree; triage before any model call |
| Unsafe local agents | claude -p runs a repo's own hooks and MCP servers without a trust prompt unless --bare | Own engine with read-only tools; Claude Code only as an adapter with settings off |
| Benchmarks lie | Greptile: 82% catch rate in its own test, 45% in a competitor's on the same repos | Measure on public benchmarks with open-code-review as the baseline |

### No tool is both precise and thorough

Precision is the share of comments that are real issues; recall is the share of real issues found. In one test run by Augment, a competitor of all of them, every tool traded one for the other. Use these only to see the trade-off, not to rank tools.

precisionrecall

Codex 68 / 29

Bugbot 60 / 41

Greptile 45 / 45

CodeRabbit 36 / 43

Claude Code 23 / 51

Copilot 20 / 34

Source: Augment's vendor-run test, compiled by Git AutoReview, April 2026.

### Fixed rules first cut tokens sharply, at a cost in recall

Alibaba's open-code-review decides which files and rules apply before the model runs. On the same Claude 4.6 Opus model, its paper reports:

Tokens per PR

Precision

Recall

open-code-review: 385K tokens, 33.9%, 20.0%Claude Code: 5,664K tokens, 7.23%, 28.9%

Source: OpenCodeReview paper, table 3, AACR-Bench (200 PRs). Self-reported.

That lost recall is why this design keeps rejected findings visible in a "demoted" drawer instead of deleting them.

Fast path for small PRs, full path for the rest. Each step is saved, so a rate limit pauses the review instead of losing it, and its cost is recorded.

## The pipeline: deterministic where possible, the model only where it matters

Fixed rules decide what to look at; the model reasons along the path a request takes; fixed checks decide what gets shown and the verdict.

1.  **Fetch.** `gh pr view` for title, body, linked issues and checks; `git fetch` of the PR head into an isolated worktree; the diff comes from local git, so size limits of GitHub's API don't apply.
2.  **Triage.** Files sorted into logic, tests, config and data, lockfiles, and generated or vendored, each judged by its own rules ([details](#context)). Only logic lines count toward the 20,000 limit. Config that changes behaviour is promoted into the walk.
3.  **Fast path.** Under about 250 production lines and 3 files, skip the graph and make one direct pass. A graph can cost more tokens than the diff on tiny changes.
4.  **Find entrypoints.** Walk callers up from each changed function to a route, CLI command, job, consumer, event handler or public export, using pluggable rule packs per framework.
5.  **Infer input shape.** From handler types, OpenAPI files, fixtures or the frontend call; marked "inferred" when there is no schema.
6.  **Call-order walk.** Depth-first from each entrypoint, carrying the data shape, assumptions and side effects; one lane per entrypoint, run in parallel, each with a budget by risk. Untouched callers and callees come in as context and are reviewed only when the change breaks their contract. Missing intent becomes a parked question to you, and the walk carries on.
7.  **Leftover pass.** Changed code no walk reached is still reviewed and listed as unreached, which can itself mean dead code or missing wiring.
8.  **Disprove before show.** A separate pass tries to falsify each finding with only the diff and the cited code; risky flows get three shuffled passes and keep findings seen twice. Rejected findings go to the demoted drawer.
9.  **Anchor to lines.** Each finding's quoted code is matched inside its hunk to compute the exact file and line.
10. **Whole-picture pass.** Issues that span flows, and a verdict per stated goal.
11. **Verdict and scores.** Rule-based verdict; implementation score from about 25 yes/no checks, each "no" backed by a line; simplicity 60% from local metrics and 40% from evidence-backed checks.
12. **Live page and store.** Every event streams to the browser and is saved in SQLite for replay, with tokens, cost and time per step.

### Estimates for a 20,000-line PR

About **\$8 to \$25** and **15 to 30 minutes** on the Anthropic API, depending on the model mix (estimate from published prices, not measured). Findings stream in riskiest first, so reading starts within seconds.

## Trust: every finding has to earn its place

No reviewer, human or AI, catches every mistake, and any tool that claims zero errors is overselling. The promise here is narrower and checkable: every claim can be traced to code, and every gap is disclosed with its impact.

The model proposes. Fixed rules, separate checks and recorded inputs decide what you see, so you can check a finding in seconds and know when to trust the verdict less.

### Six rules for a trustworthy finding

1.  **Evidence or it isn't shown.** Each finding carries the quoted code, the line it is anchored to, a short chain from input to consequence, and a sentence on what would prove it wrong. A finding missing any of these goes to the demoted drawer.
2.  **A separate check tries to disprove it.** A fresh pass sees only the finding and the cited code, not the reasoning that produced it, and not which model or run wrote it.
3.  **Confidence is measured, not stated.** Models are overconfident when they rate themselves, so the label comes from signals: survived the disprove step, votes across passes, agreement across runs, tool evidence such as a type checker. Each band is then checked against labelled PRs and shown with its measured hit rate.
4.  **Fixed rubric, recorded inputs.** Every review stores a manifest: tool and rubric version, rule packs, prompts (as hashes), model IDs, effort, commit SHAs and budget. Re-running a manifest reproduces the setup. The output can still vary, so the compare view shows exactly how.
5.  **Neutral prompts.** Findings are shuffled before checking and carry no model names or prior scores, because judges shift with position and presentation cues, in code tasks too.
6.  **Your pushback is evidence, not pressure.** Models drop correct answers when simply challenged. So Rebut never asks "are you sure?" in the same conversation. A fresh check gets your reason as evidence, and the finding drops only if the code supports your reason. Otherwise it stays, marked "disputed by you".

**Why this finding**sample

No idempotency on redelivered events

confirmedhighconfidence: high band

High band: real in 86% of cases on the calibration set (target figure, to be measured)

    workers/extract.py:22
    def handle(self, event):
        doc = self.load(event.document_id)
        self.extract(doc)        # runs on every delivery

Chain

Queue delivers at least once (config/queue.yaml:4) → handle() has no check for an already processed job → a redelivered event extracts and bills twice.

Would be disproved by

A dedupe key on the job, or exactly-once delivery in the queue config.

Checks passed

Disprove step: no dedupe found in 4 places searched · 3 of 3 passes · also found by run B · anchored to the exact line

Produced by Sonnet 5.5, medium effort · run manifest \#a41f

Re-review and reconcile. The new run never sees the old findings or scores, so it can't simply agree with them. The earlier review is used afterwards, as a second opinion.

### Re-review with another model or effort

You can re-run any review with a different model and effort, for the whole PR or only chosen flows (cheaper). Here is how the earlier review is used, and why.

- **Run blind first.** In a 2026 study of 185,271 judge calls, prior scores shown as context pulled new scores: Claude 4.5 Sonnet's acceptance rate fell 22 points, and the anchor flipped 10% of correct judgments. A warning or step-by-step reasoning did not reliably remove the effect, and the authors' advice is to keep prior results out of the judge's context. That study found the weakest effect on code review, but leaving prior results out costs nothing.
- **Carry over human facts only.** Your answers to questions, Teach rules and the reasons you gave in rebuttals go into the new run, since they are facts from you, not model opinions.
- **Then reconcile.** Findings both runs made move up one confidence step. Findings only one run made are marked disputed and get a fresh check that sees neither run's name nor reasoning, because models tend to favour their own output when they judge it, more so when they were wrong.
- **Agreement is a hint, not proof.** A 265,000-sample study found agreement only weakly predicts being right, and different providers sometimes share the same confident mistake. So agreement raises confidence one step and never turns a finding "confirmed" on its own. Confirmation still needs the disprove step and anchored evidence.
- **Scores are compared check by check.** Each score is a list of yes/no checks, so the compare view shows which checks changed and why, not just two numbers.

**Compare runs**acme/docs-api \#412sample data

|   | Run A: Sonnet 5.5, medium | Run B: Opus 5.5, high | Reconciled |
|---|---|---|---|
| Verdict | Merge after fixes | Needs rework | **Needs rework**: B's extra high finding survived the fresh check |
| Implementation | 72 | 58 | 58\. Changed checks: "retries are safe" yes → no; "events after commit" no in both |
| Simplicity | 81 | 79 | 80\. Within the 5-point stability target |
| Both found | Publish before commit · Status set before save | | Confidence up one step |
| Only B |   | No idempotency on redelivery | Fresh check: confirmed, shown |
| Only A | Unbounded retry loop |   | Fresh check: disproved by max_retries=3, demoted |
| Carried over | 2 answers, 1 Teach rule, 1 rebut reason | | Used as facts in run B |
| Cost and time | \$1.84, 6 min | \$5.10, 11 min | Reconcile \$0.22 |

### How we'll know it can be trusted

**80%+**of shown findings judged real by you (the signal ratio), measured on 20 to 30 of your own labelled PRs

**±5**points or less score change when the same manifest is re-run

**80%+**verdict agreement with your own call on those PRs

**Beat**open-code-review's precision on AACR-Bench, with recall reported beside it

All four are targets to measure, not results. Following the same studies, reports will use chance-corrected agreement, and three-pass voting is kept only on high-risk flows, where it pays for itself.

## Coverage and unknowns: every gap is shown, with its impact

Each review ends with a report of what was reviewed, as x/y counts and percentages per kind of file, and of what wasn't known, why, and what it could change. Coverage is counted from the tool log of what was actually loaded and checked, never from what the model says it read. Bugbot's "no bugs" after reading 34 of 71 files is the failure this prevents.

**Coverage**sample data

Changed logic reviewed **96%** 1,812 / 1,890 lines · 23 / 24 files · verdict allowed (needs 90%)

| Kind | Files | Lines | How |
|---|---|---|---|
| Core logic | 23/24 (96%) | 1,812/1,890 (96%) | walked and checked |
| Tests | 9/9 (100%) | 640/640 (100%) | checked against the logic |
| Config and data | 6/6 (100%) | 9,206/9,206 summarised | 418/418 keys diffed; 7 keys walked |
| Lockfiles | 2/2 (100%) | 31/31 dependency changes | listed, 2 major bumps |
| Generated, vendored | 0/4 | 0/3,100 (skipped) | counted, not read |
| Untouched context | 31 units | 1,240 lines read | 2 reviewed for broken contracts |

**Not reviewed:** `services/billing_legacy.py` lines 210 to 288 (78 lines). Budget reached; lowest risk score in the PR.

**Unknowns**1 answered · 2 openverdict not affected

**Should a failed extraction be retried?**

answered by you, included

"Yes, retry." Used to keep finding 2 at high.

**Can the mobile app handle a 202 with no job link?**

asked, not answered

**Why unknown:** no client code in this repo; PR text, issue \#388 and commits are silent.

**Assumed:** yes, it can.

**Impact if wrong:** adds a high finding at `routes/documents.py:31`; implementation 58 → 46; verdict stays Needs rework.

**Largest document size expected**

not asked: low impact

**Why unknown:** searched config, docs/ and saved repo memory; no limit stated.

**Assumed:** 20 MB, the upload default. **Impact if wrong:** one medium check on memory use could fail; scores move 3 points at most.

### What "reviewed" means, per kind

- **Core logic:** a changed line counts only if its unit was loaded into the model's context and its walk or leftover check finished. Seen only as a summary doesn't count.
- **Tests:** a changed test line counts once its file has been mapped to the logic it tests and checked for coverage and real assertions.
- **Config and data:** counted as keys diffed and lines summarised, never as lines reviewed. Promoted keys are counted again as walked.
- **Lockfiles:** counted as dependency changes listed.
- **Generated and vendored:** shown as skipped, kept out of the headline number but never hidden.
- **Untouched context:** lines read, with no percentage, since there is no fixed total.

### How coverage and unknowns feed the verdict

- Below 90% of changed logic lines reviewed, the verdict is **Can't judge**. Findings still show, with what was missed.
- An open unknown that could flip the verdict makes it **provisional**, naming the question it waits on.
- An unknown that only moves a score shows the range, for example "58, or 46 if the assumption is wrong".
- Every unknown lists the sources searched, so you can tell "not in the repo" from "not looked for".
- Answered questions are listed as included, with who answered: you, or your AI through you.

## What gets reviewed, what gets read, what gets skipped

A 20,000-line PR is mostly not logic. The review sorts every file first, judges each kind by its own rules, then decides how much untouched code around the change it has to read.

A 9,000-line translation JSON costs a summary, not a review. A one-line change to a timeout or a permission joins the walk at the code that reads it.

### Each kind of file has its own judge

- **Logic and migrations:** the entrypoint walk and full review. Migrations also get checks for data loss, locking and whether they can be rolled back.
- **Tests:** judged against the changed logic, not read on their own. Does each changed branch have a test that runs it, do the assertions check the result, and does a mock hide the very code that changed.
- **Config and data:** a key-level diff (added, removed, changed keys), never line by line. A key is promoted into the walk when code reads it (a search for the key name finds a use) or a rule pack marks its kind, such as feature flags, environment variables, routes, permissions and CORS, API or database schemas, timeouts and retry limits, queue topics, and prompts or model settings.
- **Lockfiles:** a list of dependency changes, with new packages and major version bumps flagged.
- **Generated and vendored:** found by path and "generated" header markers, counted and skipped. If generated code changed without its source changing, that alone is a finding.

Sample. The caller nightly_reconcile() was not in the PR, but it adds the refund without a None check, so the review reads it and reports the impact at the changed line.

### Untouched code that is still used

The call graph decides what comes in. Everything below is pulled in as context, never as new review scope, and it stays inside a budget.

- **Pulled in:** code on the path from each entrypoint to the change, plus direct callers and callees of changed functions. Two hops on high-risk flows, one hop elsewhere.
- **Reviewed, not just read:** only when the change alters its contract or breaks something it assumes. That means a changed signature, return shape, nullability, raised errors, side effects, ordering or timing, or a config key it reads.
- **Read only:** everything else, at the smallest size that answers the question, usually the signature, the docstring and the lines actually used.
- **Skipped:** code with no path from any entrypoint and no export is treated as dead. If a rule pack says it may be called by name at runtime, it is marked "possibly dead" instead of skipped.
- **Budget:** context gets a fixed share of the review's token budget, about 30% (estimate, to tune), filled riskiest first. What didn't fit is listed.

A problem found in untouched code is reported as an impact of the change and anchored to the changed line that causes it, because that line is what the author can fix in this PR.

The walk never stops for a question. Only the final verdict waits, and it is labelled "provisional" until every open question is answered or skipped.

## The reviewer can ask you, and you or your AI answer

Some issues hinge on intent no code can show, such as a business rule or whether a behaviour change was meant. Guessing turns those into false positives or missed bugs, so the review asks, within limits.

- **It asks only when** the answer would change a finding's severity or the verdict, and it isn't already in the PR description, linked issue, commits, code comments, docs, saved repo memory or an earlier answer.
- **Otherwise it proceeds** and writes the assumption on the finding, for example "Assumed refunds after 30 days are not allowed. If that's wrong, this finding drops."
- **Cap:** 3 questions per review by default, grouped, each tied to the findings it affects. Past the cap, it proceeds with stated assumptions.
- **Answer with your AI:** "Copy for my AI" copies the question with the relevant code and PR context, so you can paste it into any assistant and paste the reply back. The answer is shown as yours or your AI's in the record.
- **After an answer:** only the affected findings and flows are re-checked. Skipped or unanswered questions keep their assumption, which the verdict card lists.
- **Saved:** every answer is stored with the review for replay. "Remember for this repo" writes it to the same `.prreview/memory.toml` as Teach, so the next review doesn't ask again.

## Watch the flowchart grow as the review walks a feature

A sample PR adds asynchronous document extraction. The review finds the entrypoint, works out the request shape, then follows the call path, pinning findings where they appear. Step through it.

Previous

Next step

Show all

Step 1 of 6

Sample PR and findings, invented for illustration. File and line numbers show the anchoring format.

### Request shape, inferred at step 1

    {
      "filename": "contract.pdf",   // DocumentIn.filename (str)
      "content_url": "https://...", // DocumentIn.content_url (HttpUrl)
      "priority": "normal"          // DocumentIn.priority, default "normal"
    }

### What the review says at each step

- Found the entrypoint: a new FastAPI route. Request shape taken from the pydantic model `DocumentIn`.Narration, step 1
- The route now creates a job and returns 202 instead of extracting inline. Followed into `create_job`; `jobs.insert` is unchanged context.Narration, step 2
- **1. Potential issue, high:** the event is published before the database transaction commits, so a worker can pick up a job that doesn't exist yet. `services/jobs.py:58`Survived the disprove step; anchored to line 58
- **2. Confirmed issue, high:** no idempotency check, so a redelivered event extracts the same document twice. `workers/extract.py:22`Queue link inferred by the model, then confirmed by a search for the topic name
- **3. Confirmed issue, medium:** status is set to done before `storage.save()` returns, so a failed save still reads as done. `workers/extract.py:47`
- Whole picture: the async goal is met, but findings 1 and 3 combine into a silent data-loss path. Verdict rule fired: "confirmed high issue" gives **Needs rework**.Final pass

## Guided review: the main screen, at your own pace

The review is read like a story, then stepped through in call order. You press Next when you're ready. The verdict, scores, progress and coverage stay pinned on every screen.

Needs reworkImpl 58 · Simpl 81

Storycoverage 96%● 2 steps ahead

### Uploads no longer wait for extraction

**Before**Uploading a 200-page contract kept the request open until text extraction finished, up to about 90 seconds, and large files often timed out.

**After**The upload returns at once with a job ID. A background worker extracts the text, and the client checks the job's status.

A real request through the new code

```
POST /documents
{"filename": "contract.pdf", "content_url": "https://…"}
→ 202 {"job_id": "j_81f2", "status": "queued"}

GET /jobs/j_81f2
→ 200 {"status": "done", "pages": 200}
```

**What to watch**3 issues, all between publishing the event and saving the result. Together they can mark a job done whose text was never saved.

Step 3 of 7 · services/jobs.py:52 to 60

### publish("job.created")

```
with db.transaction():
    job = jobs.insert(doc)
    events.publish("job.created", job.id)  # line 58
return job
```

**Intent**Hand extraction to a worker so the request can return quickly.

**Finding · high**The event goes out before the transaction commits. A fast worker can look up a job that doesn't exist yet, or one that is later rolled back.

**Better way**Publish after commit. Simplest: move the publish line below the `with` block. Sturdier: write an outbox row in the same transaction and let a relay publish it.

**Evidence**Anchored to line 58 · survived the disprove step · found by 3 of 3 passes

Step 4 of 7 · workers/extract.py:18 to 31

### ExtractionWorker.handle()

```
def handle(self, event):
    doc = self.load(event.document_id)
    self.extract(doc)   # line 22
```

**Intent**Extract each queued document once, in the background.

**Finding · high**The queue can deliver the same event twice, and nothing stops a second extraction, so a document can be processed and billed twice.

**Better way**Skip jobs already marked done or in progress, using a conditional status update as the lock: `UPDATE jobs SET status='running' WHERE id=? AND status='queued'`.

**Unknown, answered**"Should failed extraction be retried?" You said yes, so retries are expected and this stays high.

**Evidence**Queue delivers at least once (config/queue.yaml:4) · no dedupe found in 4 places searched

Back

1 / 3

Next

Mock-up with sample data. Try Next and Back. The real player has one step per node of the flowchart.

### Colour-coded boxes, always in the same order

- **Intent:** what the author was trying to do, from the PR text, issue and code.
- **Finding:** the problem, with its severity.
- **Better way:** a concrete alternative, or "this is already the simple way".
- **Unknown:** a question, answered or open, and its impact.
- **Evidence:** anchored line, checks passed, which runs found it.

Each box is labelled in words too, so it reads without colour.

### Live and paced at the same time

- The review keeps running in the background. The player never moves on its own; the header shows how many steps are ready ahead of you.
- Steps not yet through the disprove step are marked "draft, still being checked", so nothing unchecked reads as final.
- If a new finding lands on a step you already passed, a banner says "1 new finding on step 2 since you passed it" with a Go there button, and it joins a Revisit list.
- If the verdict changes while you read, the header shows the old and new verdict and the reason, rather than switching silently.
- A finding demoted after you saw it is struck through with the reason, never removed without a trace.

### Sessions stay

- Every review is a saved session. Reopen it any time and resume at the step you left.
- Re-run inside the same session with another model or effort. The new run is blind, then reconciled, and the player marks steps where the runs disagree.
- Your answers, rebuttals, Teach rules and Revisit list stay with the session.

**Your reviews**

**acme/docs-api \#412**

2 runs · stopped at step 4 of 7 · verdict Needs rework

ResumeRe-run with…Compare runs

**acme/billing \#77**

1 run · finished · verdict Merge

OpenRe-run with…

## Copy a fix brief for your AI agent

When you agree with a finding, one button copies a ready-to-paste brief for Claude Code, Codex, Cursor or any other coding agent. The brief tells the agent to check the finding and find out why the code was written this way before it proposes a fix, and to change nothing until you say yes.

**Fix brief**sample

Include

- ☑ No idempotency on redelivered eventshigh
- ☑ Event published before commithigh
- ☐ Status set before save returnsmedium
- ☐ Demoted findingsoff

Format

Markdown promptJSON

Agent

Any agentClaude CodeCodexCursor

Copy fix brief (2 findings)

Also on every finding card and in the player as "Copy for my agent", and from the terminal: `prtrail brief 412 --findings 1,2`.

### What goes in

- **Context:** repo, PR, base and head commits, the PR's stated goal, the entrypoint and request shape.
- **Per finding:** file and exact lines, quoted code, severity, confidence band, reasoning chain, evidence, and what would disprove it.
- **Your input:** your answers to questions, Teach rules and rebut reasons that touch these findings.
- **Instructions:** verify first, then find the original intent from git blame and log, the linked PR or issue, comments and tests. Report back whether it agrees and why the code is this way, propose fixes with trade-offs, and wait for your yes before editing.
- **Left out:** secrets, environment values and anything you marked private. Code is quoted only where a finding needs it.

This is the manual version of the v2 bridge, which will hand approved findings to an agent automatically. The brief stays useful with any agent, and nothing runs without you pasting it.

```
## Review findings to verify: acme/docs-api PR #412
Base 3f2a9c1, head 8e41d07. Goal stated in the PR: "process
large documents without blocking the upload request".
Entrypoint: POST /documents (body: DocumentIn).

### How to work
1. Verify each finding against the code at the head commit.
   It may be wrong. Say so if it is, with the evidence.
2. Before proposing any fix, find out why the code was written
   this way: git blame and git log for these lines, the linked
   PR or issue, nearby comments, and the tests.
3. Report back to me: agree or disagree, the likely original
   intent, and one or two fixes with their trade-offs.
4. Do not change any code until I reply yes.

### Finding 1 of 2: No idempotency on redelivered events
Severity: high. Confidence: high band (3 of 3 passes, also
found by a second run).
Where: workers/extract.py lines 18 to 31, anchored at line 22.
    def handle(self, event):
        doc = self.load(event.document_id)
        self.extract(doc)
Why: the queue delivers at least once (config/queue.yaml:4).
handle() has no check for an already processed job, so a
redelivered event extracts and bills the document twice.
Evidence: no dedupe key or status check found in handle(),
load(), extract() or the job model.
Would be disproved by: a dedupe key on the job, or
exactly-once delivery in the queue config.
My input: retries are intended (my answer to the reviewer).

### Finding 2 of 2: Event published before commit
Severity: high. Confidence: medium band.
Where: services/jobs.py lines 52 to 60, anchored at line 58.
    with db.transaction():
        job = jobs.insert(doc)
        events.publish("job.created", job.id)
Why: the event can reach a worker before the transaction
commits, so the worker may read a missing or rolled-back job.
Would be disproved by: publish() deferring until after
commit (for example a post-commit hook in events/).

Generated by prtrail 0.1, review 412 run A, rubric v1.
```

Sample brief as copied. The real one is built from the review's stored evidence, never retyped by a model.

## The other localhost screens

Mock-ups of the views around the guided player. All data is sample data.

**Live review**● walkingacme/docs-api \#412Sonnet 5.5 medium, Opus 5.5 high for deep dive\$0.94 so far

#### Files

- routes/documents.py done
- services/jobs.py 1 finding
- workers/extract.py analysing
- models/document.py done
- migrations/0042_jobs.py queued
- tests/test_jobs.py test pass
- config/queue.yaml config pass
- package-lock.json skipped

#### Flow: POST /documents

#### Narration

- Entrypoint found: POST /documents, body DocumentIn.
- Route returns 202 and hands off to create_job.
- Publish happens before commit. Checking the transaction scope to confirm.
- Following the queue topic into ExtractionWorker.handle. Looking for a dedupe key.

Thinking summaries appear here only on backends that provide them.

**Findings**3 shown of a 7 budget2 demoted

**Event published before commit**

potential issuehighconfidence 0.78

`services/jobs.py:58`

OpenRebutTeachCopy for my agent

**No idempotency on redelivered events**

confirmedhighconfidence 0.91

`workers/extract.py:22`

OpenRebutTeachCopy for my agent

**Status set before save returns**

confirmedmediumconfidence 0.86

`workers/extract.py:47`

OpenRebutTeachCopy for my agent

Demoted by the disprove step (2)

**Unbounded retry loop.** Demoted: `max_retries=3` is set in `config/queue.yaml:9`.

**Missing auth on route.** Demoted: router-level dependency `require_user` applies, `routes/__init__.py:12`.

Rebut: argue with one finding; the model re-checks it with your reason. Teach: save a team convention to `.prreview/memory.toml` so it stops coming back.

**Questions**1 of 3 usedverdict provisional

Is a document that fails extraction supposed to be retried automatically?

Affects finding 2 (high) and the reliability check. Not stated in the PR, issue \#388 or the worker's docstring.

Yes, retryNo, fail onceDon't know

Or type an answer, or paste one from your AI

Copy for my AIRemember for this repo

If unanswered: assumes retries are intended, keeps finding 2 at high.

**Verdict and scores**logic coverage 96% (1,812/1,890 lines)

**Needs rework**Rule fired: a confirmed high-severity issue survived verification (finding 2).

Implementation**58**capped at 60 by a high issue · confidence 88%

Simplicity**81**complexity +4 across 6 functions · no new dependencies

Goals

Process large documents without blocking: **partly**

Report job status to the client: **achieved**

Top deductions

No idempotency (−18) · publish before commit (−14) · untested worker path (−10)

**Cost and queue**6 min 12 s · \$1.84

Triage

\$0.00

Tests, config

\$0.05

Walk

\$1.14

Disprove

\$0.29

Whole picture

\$0.36

Queue

2 flows running · 1 waiting

Rate limited by provider, retrying in 40 s. Progress is saved.

Tokens: 1.9M in (84% cache hits), 61K out. Each finding shows which model produced it.

## What ships first, what waits, what is cut

### v1

- pip package with library, CLI and localhost server
- GitHub only, macOS first, Python and TypeScript rule packs
- Own engine on the Anthropic API; Claude Code adapter
- Triage by file kind, fast path, entrypoint walk, leftover pass
- Untouched-but-used code as budgeted context, dead code skipped
- Questions to you, capped at 3, with Copy for my AI
- Disprove step, line anchoring, finding budget
- Goal verdict, rule-based verdict, two scores
- Guided review player: story first, then Next and Back in call order, verdict pinned on every screen
- Saved sessions: resume, re-run with another model or effort, compare
- Growing flowchart, live narration, replay
- Demoted drawer, Rebut, Teach memory file
- Checkpointed queue with visible backoff
- Evidence card per finding and a run manifest per review
- Coverage report (x/y and % per kind of file) and unknowns report with impact
- Re-review with another model and effort: blind run, reconcile, compare view
- Built-in cost, token and time tracking
- Model and effort per stage; capability check

### v2

- Codex SDK and LiteLLM backends, local models
- Run existing tests and linters, opt-in
- Post one curated review to GitHub
- OpenTelemetry export
- Coverage tracking of what you read
- More review areas: performance, database, observability
- Stacked PR story; MCP bridge for approved fixes to coding agents
- More frameworks and languages

### Cut or deferred indefinitely

- Auto-posting comments on every push
- Style and formatting comments from the model
- Vector database in v1
- Non-developer mode until there is evidence
- Narrated video walkthroughs
- Team server and shared accounts

## Features, commands and name

Everything in this spec, grouped by what it does for you, then the command line, then name options.

### Understand

- v1Story summary: before, after, a real example request and response, mini flowchart
- v1Guided player: Next and Back in call order, verdict pinned on every screen
- v1Colour-coded boxes per step: intent, finding, better way, unknown, evidence
- v1Growing flowchart with findings pinned to nodes, exportable as Mermaid or PNG
- v1Input shape inferred from types, schemas or fixtures
- v1Ask the review anything about a step, with the chosen model
- v1File triage view: logic, tests, config, lockfiles, generated
- v2Stacked PR story across several PRs

### Judge

- v1Entrypoint-first walk, leftover pass and whole-picture pass
- v1Goal-by-goal verdict and rule-based overall verdict
- v1Implementation and simplicity scores from evidence-backed checks
- v1Tests judged against the changed logic
- v1Key-level config diff, behaviour-changing keys walked
- v1Untouched callers and callees checked for broken contracts
- v1Python and TypeScript rule packs
- v2Run existing tests and linters as evidence
- v2Performance, database and observability checks
- v2More languages and frameworks

### Trust

- v1Evidence card: quote, anchored line, chain, what would disprove it
- v1Disprove step and demoted drawer
- v1Confidence bands measured on labelled PRs
- v1Coverage report as x/y and % per kind of file
- v1Unknowns report with sources searched, assumption and impact
- v1Run manifest for reproducibility
- v1Rebut handled by a fresh check, not by pressure
- v1Blind re-run, reconcile and compare view

### Control

- v1Model and effort per stage, budget cap with an estimate first
- v1Small-PR fast path
- v1Questions to you, capped, with Copy for my AI
- v1Teach rules saved in the repo
- v1Copy fix brief for your AI agent: verify, find intent, propose, wait for your yes
- v1Rule packs as plain TOML files
- v1Anthropic API engine, Claude Code as an optional backend
- v2Codex, LiteLLM and local models
- v2Overnight batch mode at about half the price
- v2Post one curated review to GitHub
- v2Send approved fixes to a coding agent automatically

### Observe

- v1Live narration and step queue while you read
- v1Tokens, cost and time per step and per review
- v1Rate-limit pauses shown, progress saved
- v1Replay of any past review
- v1Stats across reviews: cost, signal ratio, verdict agreement
- v2OpenTelemetry export

### Commands

| Command | What it does | Main flags | Example |
|---|---|---|---|
| `prtrail review <PR>` | Start a review and open the guided player on 127.0.0.1. Takes a PR link, a number in the current repo, or --local base..branch. | --model, --effort, --budget, --fast or --full, --port, --no-open | `prtrail review https://github.com/acme/docs-api/pull/412 --model sonnet --effort medium --budget 5` |
| `prtrail estimate <PR>` | Show the expected cost, time and coverage without calling a model. | --model, --effort | `prtrail estimate 412` |
| `prtrail open [session]` | Reopen a saved review at the step you left. With no session, opens the list. | --port | `prtrail open 412` |
| `prtrail rerun <session>` | Re-run blind with another model or effort, then reconcile into the same session. | --model, --effort, --flows, --budget | `prtrail rerun 412 --model opus --effort high` |
| `prtrail compare <session>` | Open the compare view for two runs. | --runs | `prtrail compare 412 --runs A,B` |
| `prtrail sessions` | List, delete or prune saved reviews. | list, rm, prune --older-than | `prtrail sessions list` |
| `prtrail questions <session>` | List open questions and answer one from the terminal. | answer \<n\> \<text\> | `prtrail questions 412 answer 2 "yes, retries are intended"` |
| `prtrail ask <session> <text>` | Ask the review a question about the PR. | --step, --model | `prtrail ask 412 "why is publish flagged?" --step 3` |
| `prtrail teach <rule>` | Save a repo convention so reviews stop flagging it. | --scope repo or user | `prtrail teach "We use Celery retries; don't flag missing retry loops"` |
| `prtrail memory` | Show or remove saved Teach rules and answers. | list, rm \<id\> | `prtrail memory list` |
| `prtrail label <session>` | Mark findings real or not and give your verdict, for calibration. | --verdict | `prtrail label 412 --verdict needs-rework` |
| `prtrail brief <session>` | Copy a fix brief for your coding agent, for chosen findings or all shown ones. | --findings, --format md or json, --agent | `prtrail brief 412 --findings 1,2 | pbcopy` |
| `prtrail export <session>` | Export the review. | --format md, html or json | `prtrail export 412 --format md > review.md` |
| `prtrail stats` | Cost, tokens, time, signal ratio and verdict agreement across reviews. | --since | `prtrail stats --since 30d` |
| `prtrail doctor` | Check git, gh, API key or Claude Code login, model access and rule packs. | --fix-hints | `prtrail doctor` |
| `prtrail config` | Read or set defaults, stored in .prtrail/config.toml. | get, set, init | `prtrail config set default.effort medium` |

The same actions are in the Python library, for example `Review.from_url(url).run(model="sonnet", effort="medium", budget_usd=5)`. The memory folder follows the chosen name, so `.prreview/` elsewhere on this page becomes `.prtrail/` if you pick it.

### Name options

All avoid "Claude" and "Code Review". Checked December 21, 2026: PyPI by its package API, GitHub by repository name search. I couldn't check GitHub user or org names, or domains, from here.

| Name | PyPI | GitHub | Note |
|---|---|---|---|
| prtrail | Free | 0 repos with this name | Follows the trail of a change from its entrypoint. Short and easy to type. My pick. |
| prpace | Free | 0 repos | Says "at your own pace"; less clear about what it does. |
| prunfold | Free | 0 repos | Unfolds a PR step by step; reads awkwardly as "prun fold". |
| callwalk | Free | 0 repos | Accurate about the method, but doesn't say PR. |
| reviewpath | Free | 2 small repos, unrelated | Clear, but long to type. |
| prpath | Free | 3 tiny repos, unrelated | Short; generic. |
| prstory | Free | 1 repo with the same idea (prstoryboard) | Fits the story view, but too close to an existing project. |
| prwalk, diffwalk | Free | Several small repos doing nearly the same thing | Avoid: same idea already uses these names. |

The name search also turned up small projects with similar aims, such as diffwalk, prwalk and prstoryboard. They are early and single-author, but they show the idea is not unique, so the trust and coverage features are what set this apart.

## Open decisions, most important first

Each has a default. Answer one at a time; saying nothing keeps the default.

1.  “Should the default engine be our own loop on the Anthropic API, with Claude Code as an optional backend?”
    **Default:** Yes.

    Read-only by construction, streams thinking summaries, shares one cached context across a big PR. You originally asked for Claude Code CLI, so this needs your yes.

2.  “Who is the v1 user?”
    **Default:** Developers reviewing other people's PRs and their own AI-written PRs.

    That is where the evidence of pain is; non-developers have none yet.

3.  “How should v1 users pay for model use?”
    **Default:** Their own API key by default; their installed Claude Code login as an opt-in.

    Anthropic's terms are clear for API keys and ambiguous for third-party tools driving a subscription login.

4.  “Should a re-review run blind and then reconcile with the earlier one?”
    **Default:** Yes: the new run never sees old findings or scores; your answers, Teach rules and rebut reasons carry over; then a compare step.

    Research shows prior scores pull new judgments; the earlier review still counts as a second opinion afterwards.

5.  “Will you label 20 to 30 of your own PRs to calibrate confidence?”
    **Default:** Yes, after the first spike: mark each shown finding real or not, and give your own verdict.

    Without labelled PRs, confidence bands are guesses; this is about two hours of your time (estimate).

6.  “What coverage is needed before a verdict?”
    **Default:** 90% of changed logic lines reviewed; below that the verdict is Can't judge.

    Higher is safer but makes very large PRs end in Can't judge more often.

7.  “Is the verdict and scoring design right?”
    **Default:** Rule-based verdict; implementation score from evidence-backed yes/no checks with caps; simplicity 60% local metrics, 40% checks.

    Yes/no checks agree far more across judges than 1 to 5 ratings.

8.  “Which review areas are in v1?”
    **Default:** Correctness, integration, reliability, security, tests, plus the goal verdict.

    Each extra area adds cost and noise.

9.  “Which languages and frameworks get entrypoint rules first?”
    **Default:** Python (FastAPI, Flask, Django) and TypeScript (Express, Next.js, NestJS).

    Covers your own stack and most PRs you are likely to test on.

10. “What happens above 20,000 production lines?”
    **Default:** Warn, review the riskiest units within budget, and propose a split into stacked PRs.

    Refusing helps nobody; a silent partial review misleads.

11. “What spending cap should a review have by default?”
    **Default:** Show the estimate first and ask before spending more than \$5.

    A 20,000-line review is estimated at \$8 to \$25.

12. “How many findings should show by default?”
    **Default:** 7, ranked by severity times confidence; the rest one click away.

    Noise is the top reason people mute AI reviewers.

13. “How many questions may a review ask you?”
    **Default:** 3 per review, never blocking the walk; past that it proceeds with stated assumptions.

    More questions mean fewer wrong guesses but more of your time.

14. “How far into untouched code should it read?”
    **Default:** Direct callers and callees, two hops on high-risk flows, about 30% of the token budget.

    Deeper reads catch more impact bugs and cost more; the share is an estimate to tune.

15. “Where is the small-PR threshold?”
    **Default:** About 250 production lines and 3 files, tuned after testing.

    Below that, graph context can cost more than the diff.

16. “Which license?”
    **Default:** Apache-2.0.

    Permissive with a patent grant; choose AGPL-3.0 only if a hosted business is likely.

17. “What is the name?”
    **Default:** prtrail, free on PyPI with no GitHub repos using it; options are in Features, commands and name.

    Anthropic's terms don't allow the Claude Code name in a product name.

18. “What is the ambition and the success measure?”
    **Default:** A serious tool others install; measured by time to a confident decision on a large PR and issues caught with the tool vs without.

    Sets how much polish v1 needs.

## Sources

- [LeadDev AI Code Review Report 2026, via SD Times](https://sdtimes.com/coderabbit-survey-finds-most-engineers-dont-fully-understand-the-ai-generated-code-they-approve/)
- [Does AI code review lead to code changes? (arXiv 2508.18771)](https://arxiv.org/html/2508.18771v2)
- [Mining developer feedback on CodeRabbit (arXiv 2607.03316)](https://www.alphaxiv.org/abs/2607.03316)
- [Copilot review re-review loop, GitHub community \#189767](https://github.com/orgs/community/discussions/189767)
- [Bugbot first-pass complaints, Cursor forum](https://forum.cursor.com/t/bugbot-doesnt-catch-all-issues-on-first-pass-multiple-review-cycles-needed/151367)
- [Bugbot partial review on a large branch, Cursor forum](https://forum.cursor.com/t/review-bugbot-on-a-large-local-branch-reports-bugbot-found-no-bugs/173568.md)
- [AI code review benchmark compilation (vendor)](https://gitautoreview.com/blog/ai-code-review-benchmark-2026)
- [OpenCodeReview paper](https://www.alphaxiv.org/abs/2608.09290.md) and [repository](https://github.com/alibaba/open-code-review)
- [CodeRabbit rate limits](https://docs.coderabbit.ai/management/rate-limits)
- [GitHub diff limits](https://docs.github.com/en/repositories/creating-and-managing-repositories/repository-limits) and [API 406 on large diffs](https://github.com/reviewdog/reviewdog/issues/1696)
- [Claude Code headless mode (repo hooks run without --bare)](https://code.claude.com/docs/en/headless)
- [Claude Code authentication terms](https://code.claude.com/docs/en/legal-and-compliance)
- [Claude thinking display](https://platform.claude.com/docs/en/build-with-claude/thinking.md) and [pricing](https://platform.claude.com/docs/en/about-claude/pricing.md)
- [CheckEval: checklists vs rating scales for LLM judges](https://arxiv.org/html/2403.18771v2)
- [Cognitive complexity and understandability study](https://ar5iv.labs.arxiv.org/html/2303.07722)
- [Cursor: building Bugbot (resolution rate)](https://cursor.com/blog/building-bugbot)
- [code-review-graph](https://pypi.org/project/code-review-graph) and [roborev](https://raw.githubusercontent.com/kenn-io/roborev/HEAD/README.md)
- [Anchoring bias in LLM-as-a-judge: prior scores](https://arxiv.org/pdf/2608.25869)
- [When LLMs agree, are they right? (self-consistency and cross-model agreement)](https://www.alphaxiv.org/abs/2607.08065.md)
- [Rating Roulette: self-inconsistency of LLM judges](https://arxiv.org/html/2510.27106)
- [Bias in the loop: LLM judges for software engineering](https://arxiv.org/pdf/2604.16790)
- [Do LLM evaluators prefer themselves?](https://arxiv.org/html/2504.03846v3)
- [Are you sure? The FlipFlop experiment](https://arxiv.org/html/2311.08596v2)
- [Can LLMs express their uncertainty? (verbalized confidence)](https://arxiv.org/html/2306.13063v1)
