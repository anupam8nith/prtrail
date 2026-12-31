"""A scripted reviewer that stands in for the model. For tests and demos only.

Set ``PRTRAIL_FAKE_LLM=1`` and ``prtrail review`` (plus Ask and Rebut) uses this
instead of the Anthropic API, so the whole real pipeline (fetch, triage,
entrypoints, walk, disprove, anchor, verdict, coverage, scores, story, cost) runs
without an API key. Nothing here is a model: the answers are canned. For the
sample repo built by ``examples/make_acme_repo.py`` (acme/docs-api, PR #412) the
script knows the code and reports its real bugs; for any other repo it gives
plain, finding-free answers so the pipeline still completes.

``PRTRAIL_FAKE_LLM_DELAY`` (seconds per call, default 0.35) slows the run down
so a person can watch it live. Tests pass ``delay=0``.
"""

from __future__ import annotations

import os
import re
import time
from typing import Any, Optional, Union

from .fake import (FakeClient, FakeMessage, FakeUsage, fix_check_reply, last_user_has_tool_result, output_tool_name,
                   prompt_text, tool_call)

ENV_FLAG = "PRTRAIL_FAKE_LLM"
ENV_DELAY = "PRTRAIL_FAKE_LLM_DELAY"
DEFAULT_DELAY = 0.35


def fake_llm_enabled() -> bool:
    return os.environ.get(ENV_FLAG, "").strip().lower() in ("1", "true", "yes", "on")


def fake_client_from_env() -> FakeClient:
    try:
        delay = float(os.environ.get(ENV_DELAY, DEFAULT_DELAY))
    except ValueError:
        delay = DEFAULT_DELAY
    return FakeClient(demo_reviewer(delay=max(0.0, delay)))


# --------------------------------------------------------------------------
# What the script knows about acme/docs-api #412
# --------------------------------------------------------------------------

# (file, unit name) -> intent, narration, better way, optional read before judging
ACME_STEPS: dict[tuple[str, str], dict[str, Any]] = {
    ("routes/documents.py", "create_document"): {
        "intent": "Take the upload, store the document and queue a job, then answer 202 with the job id instead of waiting for extraction.",
        "narration": "POST /documents now hands the work to create_job() and answers 202 at once. The route declares no auth dependency of its own; flagged for the disprove step to check against the shared router.",
        "better_way": "This is already the simple way.",
        "read": ("read_file", {"path": "routes/__init__.py", "start": 1, "end": 15},
                 "The route reads request.state.user but declares no auth dependency. Checking the shared router before I call that a gap."),
    },
    ("services/jobs.py", "create_job"): {
        "intent": "Validate the priority, insert the document and its job in one transaction, and publish job.created so a worker picks it up.",
        "narration": "create_job() publishes job.created inside the transaction. A fast worker can read the job before the commit lands, or run for a job that rolled back.",
        "read": ("read_file", {"path": "events/__init__.py", "start": 1, "end": 12},
                 "Does publish() wait for the commit? Reading events/__init__.py to see whether it defers or sends at once."),
    },
    ("services/jobs.py", "Job"): {
        "intent": "A job record that follows one document through extraction: status, priority, attempts and the last error.",
        "narration": "The Job dataclass and the status constants are plain data. Nothing to flag.",
        "better_way": "This is already the simple way.",
    },
    ("services/jobs.py", "new_job_id"): {
        "intent": "Make a short, readable job id for clients to poll.",
        "narration": "new_job_id() uses 4 hex characters (65,536 ids). Collisions get likely after a few hundred jobs, but the insert would fail loudly, so it is a note, not a finding.",
        "better_way": "Use the full uuid4 hex, or at least 12 characters; ids are cheap.",
    },
    ("events/__init__.py", "publish"): {
        "intent": "Send one event to every consumer of the topic. Unchanged, pulled in because it reads the new queue config.",
        "narration": "publish() sends immediately; it has no on-commit hook. That confirms the ordering risk in create_job().",
        "better_way": "This is already the simple way.",
    },
    ("workers/extract.py", "handle"): {
        "intent": "For each job.created delivery, load the job and its document, extract the text and record the result.",
        "narration": "handle() never checks whether this job was already processed. The queue delivers at least once, so a redelivery extracts and bills twice.",
        "read": ("read_file", {"path": "config/queue.yaml", "start": 1, "end": 11},
                 "The handler has no status check. Checking the queue's delivery guarantee before I decide whether a second delivery can happen."),
    },
    ("workers/extract.py", "load"): {
        "intent": "Fetch the document row the job points to.",
        "narration": "load() is a thin read. Nothing to flag.",
        "better_way": "This is already the simple way.",
    },
    ("workers/extract.py", "extract"): {
        "intent": "Mark the job running, then pull the text out of the stored file.",
        "narration": "extract() looks the job up again by document id even though handle() already has it. Works, but it is an extra query and a second source of truth.",
        "better_way": "Pass the job from handle() into extract() instead of looking it up again with current_job_id().",
    },
    ("workers/extract.py", "current_job_id"): {
        "intent": "Find the job for a document.",
        "narration": "current_job_id() takes the first job for the document. With one job per document today that is right; it would pick an arbitrary job if documents are ever re-extracted.",
        "better_way": "Drop it and pass the job through from handle().",
    },
    ("workers/extract.py", "finish"): {
        "intent": "Record the result: mark the job and document done, save the text, and bill the pages.",
        "narration": "finish() marks the job done before storage.save(). If the save raises, clients see done and the nightly job bills a document with no text.",
        "read": ("read_file", {"path": "storage/__init__.py", "start": 1, "end": 15},
                 "Can storage.save() fail? Reading storage/__init__.py before deciding whether the order of these lines matters."),
    },
    ("services/billing_legacy.py", "record_usage"): {
        "intent": "Count billable pages for the owner as soon as a document finishes.",
        "narration": "record_usage() adds to an in-memory counter. Safe on its own; the double-delivery risk sits in the worker that calls it.",
        "better_way": "This is already the simple way.",
    },
    ("routes/jobs.py", "get_job"): {
        "intent": "Let the owner poll a job: queued, running, done or failed, with the page count once done.",
        "narration": "GET /jobs/{job_id} checks ownership through the document and returns 404 for both missing and foreign jobs, so it leaks nothing.",
        "better_way": "This is already the simple way.",
    },
    ("migrations/0042_jobs.py", "upgrade"): {
        "intent": "Add document_id, priority, attempts and error to jobs, plus an index on document_id.",
        "narration": "The migration adds nullable or defaulted columns, so it is safe on existing rows and has a matching downgrade.",
        "better_way": "This is already the simple way.",
    },
    ("migrations/0042_jobs.py", "downgrade"): {
        "intent": "Undo 0042 in reverse order.",
        "narration": "downgrade() drops exactly what upgrade() added, index first. Reversible.",
        "better_way": "This is already the simple way.",
    },
    ("models/document.py", "DocumentIn"): {
        "intent": "The request body of POST /documents: filename, content_url and an optional priority.",
        "narration": "priority is a free string checked later in create_job(). A Literal type would reject bad values at the edge with a 422 instead of a 500.",
        "better_way": "Declare priority as Literal[\"low\", \"normal\", \"high\"] so FastAPI validates it.",
    },
    ("services/billing_legacy.py", "_legacy_invoice_lines"): {
        "intent": "Build CSV lines for the monthly invoice export from nightly totals and live usage.",
        "narration": "Added in this PR but nothing calls it yet. Unreached code like this is either dead or missing its wiring.",
        "better_way": "Leave the invoice export out of this PR until a caller needs it.",
    },
    ("services/billing_legacy.py", "legacy_invoice_csv"): {
        "intent": "Wrap the invoice lines in a CSV with a header.",
        "narration": "Also unreached. Nothing in the repo calls legacy_invoice_csv().",
        "better_way": "Same as above: drop it from this PR.",
    },
    ("services/jobs.py", "mark_failed"): {
        "intent": "Record that a job failed and why.",
        "narration": "mark_failed() is called from the worker's run loop. Plain update, nothing to flag.",
        "better_way": "This is already the simple way.",
    },
    ("routes/__init__.py", "<module>"): {
        "intent": "Register the new jobs routes on the shared router, next to the document routes.",
        "narration": "The import now registers routes/jobs.py, so GET /jobs/{job_id} gets the router's auth dependency too.",
        "better_way": "This is already the simple way.",
    },
    ("services/jobs.py", "<module>"): {
        "intent": "Set up the new jobs module: what a job is for, the imports it needs, the allowed priorities and the four statuses.",
        "narration": "New module header. The status names match what GET /jobs/{job_id} and the worker use, so nothing drifts.",
        "better_way": "This is already the simple way.",
    },
    ("workers/extract.py", "<module>"): {
        "intent": "Set up the extraction worker module and say which events it consumes.",
        "narration": "The docstring points at config/queue.yaml for the topic; the imports pull DONE, RUNNING and mark_failed from the job service, so statuses stay in one place.",
        "better_way": "This is already the simple way.",
    },
    ("workers/__init__.py", "<module>"): {
        "intent": "Make workers a package so the queue config can name workers.extract.ExtractionWorker.",
        "narration": "Package marker only. Nothing to review.",
        "better_way": "This is already the simple way.",
    },
    ("workers/extract.py", "run"): {
        "intent": "Consume job.created events; on any error mark the job failed and hand the event back for another try.",
        "narration": "run() nacks every failure so the queue tries again. No retry cap in this file; flagged for the disprove step to check the queue config.",
        "better_way": "This is already the simple way.",
    },
}

# Findings the script reports when it sees the quoted line in a step's code.
ACME_FINDINGS: list[dict[str, Any]] = [
    {
        "file": "services/jobs.py", "quote": 'events.publish("job.created", job.id)',
        "title": "Event published before commit", "severity": "high", "area": "reliability",
        "chain": "create_job() publishes job.created inside `with db.transaction()`. The broker delivers at once, so the "
                 "worker can call db.jobs.get() before the commit and find nothing, or run for a job whose transaction "
                 "rolled back.",
        "disprove_by": "publish() deferring the send until the transaction commits (an outbox table or an on-commit hook).",
        "better_way": "Move the publish below the `with db.transaction()` block, or write the event to an outbox table in "
                      "the same transaction and send it after commit.",
        "verdict": "likely_real",
        "reason": "publish() sends straight away (events/__init__.py:12) and nothing defers it to commit. Whether the worker "
                  "can see the uncommitted rows depends on the database's isolation level, which the repo does not show.",
        "evidence": ["events/__init__.py:12 publish() sends at once", "services/jobs.py:53 the publish sits inside the transaction"],
        "searched": ["events/__init__.py", "db/__init__.py", "config/queue.yaml"],
    },
    {
        "file": "workers/extract.py", "quote": "text = self.extract(doc)",
        "title": "No idempotency on redelivered events", "severity": "high", "area": "reliability",
        "chain": "config/queue.yaml sets delivery: at-least-once and run() nacks on any error, so the same job.created "
                 "event can arrive twice. handle() never checks job.status, so a second delivery extracts again and "
                 "finish() bills the pages a second time.",
        "disprove_by": "A status check or dedupe key before extraction, for example returning early when job.status is done.",
        "better_way": "At the top of handle(), return when job.status is DONE, and claim the job with a conditional update "
                      "(queued to running) so only one worker wins.",
        "verdict": "real",
        "reason": "Delivery is at-least-once (config/queue.yaml:4) and handle() goes straight from loading the job to "
                  "extracting with no status check (workers/extract.py:20 to 23). A redelivery runs the whole path again.",
        "evidence": ["config/queue.yaml:4 delivery: at-least-once", "workers/extract.py:43 queue.nack(event) redelivers",
                     "workers/extract.py:50 record_usage() bills on every pass"],
        "searched": ["config/queue.yaml", "workers/extract.py", "services/jobs.py"],
        "question": {
            "text": "Is a document that fails extraction supposed to be retried automatically?",
            "why": "Decides how serious redelivery is. The PR, its commits and the worker docstring do not say. If retries "
                   "are not intended, this finding drops to medium and the verdict could become Merge after fixes.",
            "options": ["Yes, retry", "No, fail once", "Don't know"],
            "assumption": "Retries are intended, so this finding stays high.",
            "affects": [0],
            "effects": [
                {"option": "Yes, retry", "finding": 0, "severity": "high",
                 "assumption": "You confirmed failed documents are retried, so redelivery is expected and this stays high."},
                {"option": "No, fail once", "finding": 0, "severity": "medium",
                 "assumption": "You said a failed document should fail once. Without retries a redelivery is rarer, but "
                               "the queue still delivers at least once, so a second extraction and a double bill are "
                               "still possible."},
                {"option": "Don't know", "finding": 0, "severity": "high",
                 "assumption": "Nobody could say whether failed documents retry, so it still assumes they do and stays high."},
            ],
        },
    },
    {
        "file": "workers/extract.py", "quote": "db.jobs.update(job.id, status=DONE)",
        "title": "Status set to done before the text is saved", "severity": "medium", "area": "reliability",
        "chain": "finish() marks the job and the document done, then calls storage.save(). save() raises OSError when the "
                 "store is down, so the client sees done with a page count, the text was never written, and "
                 "nightly_reconcile() still bills it.",
        "disprove_by": "storage.save() running before the status update, or a transaction that rolls the status back when "
                       "the save fails.",
        "better_way": "Save the text first, then set the status in one update, and bill last.",
        "verdict": "real",
        "reason": "storage.save() is documented to raise OSError (storage/__init__.py:9) and runs after both status updates "
                  "(workers/extract.py:47 to 49). Nothing rolls them back.",
        "evidence": ["storage/__init__.py:9 save() raises OSError if the store is unavailable",
                     "workers/extract.py:47 status set to done first"],
        "searched": ["storage/__init__.py", "workers/extract.py", "services/billing_legacy.py"],
    },
    {
        "file": "routes/documents.py", "quote": '@router.post("/documents", status_code=202)',
        "title": "Upload route has no auth check", "severity": "high", "area": "security",
        "chain": "create_document() reads request.state.user but declares no auth dependency, so an anonymous caller "
                 "could queue jobs.",
        "disprove_by": "An auth dependency on the shared router that covers this route.",
        "better_way": "Add Depends(require_user) to the route.",
        "verdict": "not_real",
        "reason": "The shared router applies Depends(require_user) to every route (routes/__init__.py:12), including this one.",
        "evidence": ["routes/__init__.py:12 dependencies=[Depends(require_user)]"],
        "searched": ["routes/__init__.py", "auth.py"],
    },
    {
        "file": "workers/extract.py", "quote": "queue.nack(event)",
        "title": "Failed events are retried forever", "severity": "medium", "area": "reliability",
        "chain": "run() nacks every failed event, which hands it back to the queue, so a document that always fails "
                 "would loop forever.",
        "disprove_by": "A retry cap or dead letter topic in the queue config.",
        "better_way": "Cap retries and send failures to a dead letter topic.",
        "verdict": "not_real",
        "reason": "config/queue.yaml caps job.created at max_retries: 3 and routes failures to the job.failed dead letter "
                  "topic, so the loop is bounded.",
        "evidence": ["config/queue.yaml:10 max_retries: 3", "config/queue.yaml:11 dead_letter: job.failed"],
        "searched": ["config/queue.yaml"],
    },
]


# A second reviewer for demos of `prtrail rerun`: when the walk model is an Opus model the script words one finding
# differently, misses one and raises one of its own that its own check keeps but the other model's check rejects
# without citing code. So a scripted second opinion shows every group of the Compare screen. Still canned.
SECOND_OPINION_RENAMES = {"Event published before commit": "Job event published inside the open transaction"}
SECOND_OPINION_MISSES = {"Status set to done before the text is saved"}
SECOND_OPINION_FINDINGS: list[dict[str, Any]] = [
    {
        "file": "workers/extract.py", "quote": "return db.jobs.where(document_id=doc.id)[0].id",
        "title": "Job lookup takes the first job of a document", "severity": "medium", "area": "correctness",
        "chain": "current_job_id() takes the first job row for the document. A document uploaded twice has two jobs, so "
                 "extract() can mark the older job as running while the newer one is processed.",
        "disprove_by": "One job per document enforced by a unique key, or the job id passed in from handle().",
        "better_way": "Pass job.id from handle() into extract() instead of looking it up again.",
        "verdict": "not_real",
        "reason": "Uploads create a new document each time, so one document has one job in practice.",
        "evidence": [],
        "searched": ["routes/documents.py"],
    },
]


def _second_opinion(params: dict) -> bool:
    return "opus" in str(params.get("model", "")).lower()


ACME_STORY = {
    "headline": "Uploads no longer wait for extraction",
    "before": "POST /documents extracted the text before it answered. A 200-page scanned contract kept the request open "
              "for up to 90 seconds, and large files often timed out at the load balancer.",
    "after": "The upload returns 202 at once with a job id. A background worker extracts the text and bills the pages, "
             "and the client polls GET /jobs/{job_id} until the job is done.",
    "example": ('POST /documents\n{\n  "filename": "contract.pdf",\n  "content_url": "https://files.acme.example/contract.pdf",\n'
                '  "priority": "normal"\n}\n-> 202 {"job_id": "j_81f2", "status": "queued"}\n\n'
                'GET /jobs/j_81f2\n-> 200 {"job_id": "j_81f2", "status": "running"}\n\n'
                'GET /jobs/j_81f2   (about 40 s later)\n-> 200 {"job_id": "j_81f2", "status": "done", "pages": 200}'),
}

ACME_CHECKS = {
    "tests_cover": ("yes", "tests/test_jobs.py:1"),
    "tests_assert": ("yes", "tests/test_jobs.py:1"),
    "mocks_honest": ("yes", "tests/test_jobs.py:1"),
    "errors_handled": ("no", "workers/extract.py:47", "status"),
    "retries_safe": ("no", "workers/extract.py:22", "idempotency"),
    "side_effects_after_commit": ("no", "services/jobs.py:58", "publish"),
    "timeouts": ("n/a", ""),
    "concurrency": ("unknown", ""),
    "input_validated": ("yes", "services/jobs.py:44"),
    "authz": ("yes", "routes/__init__.py:12"),
    "injection": ("yes", "routes/jobs.py:12"),
    "secrets": ("yes", "config/queue.yaml:3"),
    "callers_match": ("yes", "tests/test_documents.py:1"),
    "return_shapes": ("yes", "routes/documents.py:25"),
    "nullability": ("yes", "routes/jobs.py:13"),
    "config_defaults": ("yes", "config/queue.yaml:10"),
    "migration_safe": ("yes", "migrations/0042_jobs.py:19"),
    "resources_closed": ("n/a", ""),
    "logic_correct": ("no", "workers/extract.py:47", "status"),
    "no_duplication": ("yes", "services/jobs.py:42"),
    "no_needless_abstraction": ("no", "workers/extract.py:33"),
    "reuses_helpers": ("yes", "services/jobs.py:62"),
    "no_speculative": ("yes", "models/document.py:11"),
    "clear_names": ("yes", "workers/extract.py:15"),
    "minimal_change": ("no", "services/billing_legacy.py:45"),
}


# --------------------------------------------------------------------------
# Prompt parsing helpers
# --------------------------------------------------------------------------

_STEP_HEAD = re.compile(r"^## Step (\d+) of (\d+): (.+)$", re.M)
_CODE_AT = re.compile(r"Code at the head commit, (\S+) lines (\d+) to (\d+)")
_NUMBERED = re.compile(r"^[> ]\s*(\d+) \| (.*)$")


def _unit_name(title: str) -> str:
    if " module level" in title:
        return "<module>"
    t = title.split(" (")[0].replace("()", "").strip()
    return t.rsplit(".", 1)[-1]


def _step_code(text: str) -> tuple[str, int, int, list[tuple[int, str]]]:
    """The file, range and numbered lines of the step's own code block (not context)."""
    tail = text.split("## Step")[-1]
    m = _CODE_AT.search(tail)
    if not m:
        return "", 0, 0, []
    after = tail[m.end():]
    block = after.split("```", 2)
    body = block[1] if len(block) > 1 else ""
    lines = []
    for raw in body.splitlines():
        mm = _NUMBERED.match(raw)
        if mm:
            lines.append((int(mm.group(1)), mm.group(2)))
    return m.group(1), int(m.group(2)), int(m.group(3)), lines


def _shown_findings(text: str) -> list[dict]:
    out = []
    for m in re.finditer(r"^- (f\d+) \((\w+), (\w+)(?:, \w+)?\): (.+?) at (\S+?):(\S+?)[.\s]", text, re.M):
        out.append({"id": m.group(1), "severity": m.group(2), "status": m.group(3), "title": m.group(4),
                    "file": m.group(5), "line": m.group(6)})
    return out


def _docstring(lines: list[tuple[int, str]]) -> str:
    joined = "\n".join(t for _, t in lines)
    m = re.search(r'"""\s*(.+?)(?:\n|""")', joined)
    if m:
        return m.group(1).strip().rstrip(".") + "."
    m = re.search(r"^\s*(?://|#)\s*(.{12,})$", joined, re.M)
    return (m.group(1).strip().rstrip(".") + ".") if m else ""


def _usage(text: str, n: int, out_tokens: int) -> FakeUsage:
    size = max(800, len(text) // 4)
    cached = int(size * 0.6) if n > 1 else 0
    return FakeUsage(input_tokens=size - cached, output_tokens=out_tokens, cache_read_input_tokens=cached)


# --------------------------------------------------------------------------
# The responder
# --------------------------------------------------------------------------

def demo_reviewer(*, delay: float = 0.0) -> Any:
    """Return a ``FakeClient`` responder that reviews like a person would, from a script."""
    reported: set[str] = set()

    def finding_for(f: dict) -> dict:
        return {k: f[k] for k in ("title", "severity", "area", "quote", "chain", "disprove_by", "better_way")}

    def by_quote(text: str) -> Optional[dict]:
        m = re.search(r"Quoted code:\n```\n(.*?)\n```", text, re.S)
        q = (m.group(1).strip() if m else "")
        for f in ACME_FINDINGS + SECOND_OPINION_FINDINGS:
            if q and (q == f["quote"] or f["quote"] in q):
                return f
        return None

    def step(params: dict, text: str, n: int) -> FakeMessage:
        head = _STEP_HEAD.findall(text)
        title = head[-1][2] if head else ""
        file, a, b, lines = _step_code(text)
        info = ACME_STEPS.get((file, _unit_name(title)))
        if info and info.get("read") and not last_user_has_tool_result(params):
            tool, args, thought = info["read"]
            return tool_call(tool, args, thinking=thought, usage=_usage(text, n, 180))
        if not info and lines and not last_user_has_tool_result(params) and b - a > 6:
            return tool_call("read_file", {"path": file, "start": a, "end": b},
                             thinking=f"Reading all of {title} before judging it.", usage=_usage(text, n, 120))
        findings, question = [], None
        second = _second_opinion(params)
        known = ACME_FINDINGS + (SECOND_OPINION_FINDINGS if second else [])
        for f in known:
            if f["file"] != file or f["quote"] in reported:
                continue
            if second and f["title"] in SECOND_OPINION_MISSES:
                continue
            if any(t.strip() == f["quote"] for _, t in lines):
                reported.add(f["quote"])
                findings.append(finding_for(f))
                if second and f["title"] in SECOND_OPINION_RENAMES:
                    findings[-1]["title"] = SECOND_OPINION_RENAMES[f["title"]]
                if f.get("question") and question is None:
                    idx = len(findings) - 1
                    question = dict(f["question"], affects=[idx],
                                    effects=[dict(e, finding=idx) for e in f["question"].get("effects", [])])
        if info:
            intent, narration = info["intent"], info["narration"]
            better = info.get("better_way", "")
        else:
            doc = _docstring(lines)
            intent = doc or f"Implements {title} as changed in this PR."
            what = f"the changed lines in {file}" if " module level" in title else f"{title} in {file}"
            narration = f"Read {what}, lines {a} to {b}. Nothing a reviewer needs to act on."
            better = "This is already the simple way."
        data: dict[str, Any] = {"intent": intent, "narration": narration, "findings": findings,
                                "better_way": better, "carry": intent[:280]}
        if question is not None:
            data["question"] = question
        return tool_call("report_step", data, usage=_usage(text, n, 600 + 250 * len(findings)))

    def fast(params: dict, text: str, n: int) -> FakeMessage:
        ids = re.findall(r"^### (s\d+): (.+?) \((\S+) lines (\d+) to (\d+)\)$", text, re.M)
        steps = []
        for sid, title, file, a, b in ids:
            info = ACME_STEPS.get((file, _unit_name(title)))
            steps.append({"step_id": sid, "intent": info["intent"] if info else f"Implements {title}.",
                          "narration": info["narration"] if info else f"Checked {title}. Nothing to flag.",
                          "findings": [], "better_way": (info or {}).get("better_way", "")})
        return tool_call("report_review", {"steps": steps}, usage=_usage(text, n, 900))

    def verdict(params: dict, text: str, n: int) -> FakeMessage:
        f = by_quote(text)
        if f is not None and f in SECOND_OPINION_FINDINGS and _second_opinion(params):
            # the second reviewer stands by its own finding; the other model's check (below) rejects it
            f = dict(f, verdict="real", reason="current_job_id() reads the first row with no order or filter.",
                     evidence=["workers/extract.py:34 takes [0] of an unordered query"])
        if f is None:
            return tool_call("report_verdict", {"verdict": "likely_real", "reason": "Could not find a guard that rules it out.",
                                                "evidence": [], "searched": []}, usage=_usage(text, n, 250))
        return tool_call("report_verdict", {"verdict": f["verdict"], "reason": f["reason"], "evidence": f["evidence"],
                                            "searched": f["searched"]},
                         thinking="Looking for the guard that would make this a non-issue.", usage=_usage(text, n, 380))

    def whole(text: str, n: int) -> FakeMessage:
        shown = _shown_findings(text)
        goals = re.findall(r"^- (g\d+): (.+)$", text, re.M)
        acme = "workers/extract.py" in text
        out = []
        for gid, gtext in goals:
            low = gtext.lower()
            hit = [f for f in shown if any(w in low for w in ("worker", "bill", "extract")) and "workers/" in f["file"]]
            if hit:
                out.append({"id": gid, "status": "partly",
                            "reason": f"The worker runs, but {hit[0]['id']} ({hit[0]['title'].lower()}) can bill a document twice."})
            elif acme and "202" in low:
                out.append({"id": gid, "status": "achieved", "reason": "routes/documents.py:24 answers 202 with the job id; routes/jobs.py:12 serves the status."})
            elif acme and ("job service" in low or "migration" in low):
                out.append({"id": gid, "status": "achieved", "reason": "services/jobs.py:42 creates the job; migrations/0042_jobs.py:11 adds the columns."})
            else:
                out.append({"id": gid, "status": "achieved", "reason": "The walk found the code that does this and no finding against it."})
        summary = ("The async upload path works end to end, but the three steps between publishing the event and saving the "
                   "result are fragile together: an early publish, no idempotency and a status set before the save."
                   if acme else "The change does what its description says. No problem appears only when the steps combine.")
        return tool_call("report_whole_picture", {"summary": summary, "goals": out, "findings": []},
                         thinking="Checking whether any two steps combine into a problem neither shows alone.",
                         usage=_usage(text, n, 700))

    def story(text: str, n: int) -> FakeMessage:
        shown = _shown_findings(text)
        if "routes/documents.py" in text or "POST /documents" in text:
            d = dict(ACME_STORY)
        else:
            m = re.search(r"^Change: (.+)$", text, re.M) or re.search(r"^Title: (.+)$", text, re.M)
            head = (m.group(1) if m else "This change").strip()
            d = {"headline": head[:70], "before": "Before this change the code behaved as on the base branch.",
                 "after": f"After it, {head[:1].lower() + head[1:]}.", "example": "See the first step of the walk for the entry point."}
        if shown:
            parts = ", ".join(f"{f['title'].lower()} ({f['file']}:{f['line']})" for f in shown[:3])
            d["watch"] = f"{len(shown)} issue{'s' if len(shown) != 1 else ''} to look at: {parts}."
            if "workers/extract.py" in text:
                d["watch"] += " Together they decide whether a job can end up done, unsaved and billed twice."
        else:
            d["watch"] = "Nothing stood out. Read the steps marked as changed and the coverage card before you merge."
        return tool_call("report_story", d, usage=_usage(text, n, 650))

    def checks(text: str, n: int) -> FakeMessage:
        ids = re.findall(r"^- ([a-z_]+): ", text, re.M)
        shown = _shown_findings(text)
        acme = "workers/extract.py" in text

        def fid(key: str) -> str:
            want = {"publish": "published", "idempotency": "idempotency", "status": "status"}.get(key, key)
            for f in shown:
                if want in f["title"].lower():
                    return f["id"]
            return ""
        out = []
        for cid in ids:
            if acme and cid in ACME_CHECKS:
                spec = ACME_CHECKS[cid]
                item = {"id": cid, "answer": spec[0], "evidence": spec[1]}
                if len(spec) > 2 and fid(spec[2]):
                    item["finding_id"] = fid(spec[2])
            else:
                item = {"id": cid, "answer": "n/a", "evidence": ""}
            out.append(item)
        return tool_call("report_checks", {"checks": out}, usage=_usage(text, n, 900))

    def rebut(text: str, n: int) -> FakeMessage:
        m = re.search(r'The developer disputes it: "(.*)"', text)
        reason = (m.group(1) if m else "").lower()
        supports = any(w in reason for w in ("after commit", "outbox", "deferred", "on commit", "dedupe", "idempot"))
        return tool_call("report_rebut", {
            "code_supports_reason": supports,
            "reason": ("The code does what you describe, so the finding no longer holds." if supports else
                       "The code at the cited lines does not show what your reason describes, so the finding stands."),
            "evidence": [],
        }, usage=_usage(text, n, 300))

    def recheck(text: str, n: int) -> FakeMessage:
        """Re-check after an answer: use the scripted question's own effects for the matching option."""
        m = re.search(r"^Answer: (.+)$", text, re.M)
        ans = (m.group(1) if m else "").strip().lower()
        out = []
        for fid, title, sev in re.findall(r"^### (f\d+): (.+) \((\w+), \w+\)$", text, re.M):
            src = next((f for f in ACME_FINDINGS if f["title"] == title and f.get("question")), None)
            effect = None
            if src is not None:
                first = (re.findall(r"[a-z']+", ans) or [""])[0]
                for e in src["question"].get("effects", []):
                    opt = e["option"].lower()
                    opt_first = (re.findall(r"[a-z']+", opt) or [""])[0]
                    if ans.startswith(opt) or f"closest option: {opt}" in ans or (first in ("yes", "no") and first == opt_first):
                        effect = e
                        break
            if effect is None:
                out.append({"id": fid, "severity": sev, "drop": False,
                            "reason": "The answer does not change what the code does here, so the finding stays as it was."})
            else:
                out.append({"id": fid, "severity": effect.get("severity", sev), "drop": False,
                            "assumption": effect.get("assumption", ""),
                            "reason": "config/queue.yaml:4 still delivers at least once, so the answer changes how "
                                      "often this happens, not whether it can."})
        return tool_call("report_recheck", {"findings": out}, usage=_usage(text, n, 260))

    def answer(text: str, n: int) -> FakeMessage:
        m = re.search(r"^Question: (.+)$", text, re.M)
        q = m.group(1) if m else ""
        def stems(t: str) -> set[str]:
            return {w[:6] for w in re.findall(r"[a-z]{4,}", t.lower())} - {"there", "where", "which", "about", "would"}
        words = stems(q)
        best, score = None, 0
        for line in re.findall(r"^- f\d+ .+$", text, re.M):
            s = len(words & stems(line))
            if s > score:
                best, score = line, s
        if best:
            body = best[2:]
            ans = f"From the review: {body}"
        else:
            ans = ("The review does not answer that directly. The steps list shows where each part of the change lives; "
                   "open the step and read its narration and code.")
        return tool_call("report_answer", {"answer": ans, "evidence": []}, usage=_usage(text, n, 300))

    def responder(params: dict, n: int) -> Union[FakeMessage, BaseException]:
        if delay:
            time.sleep(delay)
        name = output_tool_name(params)
        text = prompt_text(params)
        if name == "report_step":
            return step(params, text, n)
        if name == "report_review":
            return fast(params, text, n)
        if name == "report_verdict":
            return verdict(params, text, n)
        if name == "report_whole_picture":
            return whole(text, n)
        if name == "report_story":
            return story(text, n)
        if name == "report_checks":
            return checks(text, n)
        if name == "report_rebut":
            return rebut(text, n)
        if name == "report_answer":
            return answer(text, n)
        if name == "report_recheck":
            return recheck(text, n)
        if name == "report_duplicates":
            return tool_call("report_duplicates", {"groups": []}, usage=_usage(text, n, 40))
        if name == "report_fix_check":
            return fix_check_reply(text, usage=_usage(text, n, 220))
        return FakeMessage(content=[], stop_reason="end_turn")

    return responder
