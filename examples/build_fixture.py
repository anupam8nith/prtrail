"""Build the recorded review fixtures from the sample repo.

Writes two files that the UI, the replay player and the demo are built on:

* ``src/prtrail/fixtures/acme_docs_api_412.json``  the full review of PR #412
* ``src/prtrail/fixtures/acme_billing_77.json``    a small fast-path review

Each file is ``{"initial": ReviewState, "events": [Event, ...]}``. Every value
goes through the pydantic models in ``prtrail.models`` so the fixture always
matches the contract, and every step's ``code`` is read from the sample repo
at the head of ``feature/async-extraction``, so line numbers are real.

Usage::

    python examples/build_fixture.py            # builds the repo in a temp dir
    python examples/build_fixture.py --check    # build and compare, no write
"""

from __future__ import annotations

import ast
import json
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "examples"))

import make_acme_repo as acme  # noqa: E402
from prtrail.models import (  # noqa: E402
    Box,
    ChangedFile,
    Check,
    Cost,
    Coverage,
    CoverageGap,
    CoverageRow,
    Deduction,
    Entrypoint,
    Event,
    Finding,
    FlowEdge,
    FlowNode,
    Goal,
    Narration,
    PhaseCost,
    PullRequest,
    Question,
    ReviewState,
    RunInfo,
    Score,
    Scores,
    Step,
    Story,
    Unknown,
    Verdict,
    reduce_events,
)

FIXTURES = ROOT / "src" / "prtrail" / "fixtures"
MODEL = "claude-sonnet-5-6"
TARGET_MS = 78_000          # whole replay at 1x, about 78 seconds
BILLING_TARGET_MS = 24_000


# --------------------------------------------------------------------------
# Reading the sample repo
# --------------------------------------------------------------------------


class Repo:
    def __init__(self, path: str) -> None:
        self.path = Path(path)
        self.info = acme.make_repo(path)
        self._cache: dict[str, list[str]] = {}

    def git(self, *args: str) -> str:
        return subprocess.run(["git", "-C", str(self.path), *args], check=True,
                              capture_output=True, text=True).stdout

    def lines(self, rel: str) -> list[str]:
        if rel not in self._cache:
            self._cache[rel] = acme.head_file(self.path, rel).split("\n")
        return self._cache[rel]

    def code(self, rel: str, start: int, end: int) -> str:
        return "\n".join(self.lines(rel)[start - 1:end])

    def find(self, rel: str, needle: str, after: int = 0) -> int:
        """1-based line number of the first line containing needle."""
        for i, line in enumerate(self.lines(rel), start=1):
            if i > after and needle in line:
                return i
        raise LookupError(f"{needle!r} not in {rel}")

    def func_span(self, rel: str, name: str) -> tuple[int, int]:
        tree = ast.parse("\n".join(self.lines(rel)))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
                start = min([node.lineno] + [d.lineno for d in node.decorator_list])
                return start, node.end_lineno
        raise LookupError(f"{name} not in {rel}")

    def numstat(self) -> dict[str, tuple[int, int]]:
        out = {}
        for row in self.git("diff", "--numstat", "main", acme.FEATURE_BRANCH).splitlines():
            add, dele, path = row.split("\t")
            out[path] = (int(add), int(dele))
        return out

    def status(self) -> dict[str, str]:
        names = {"A": "added", "M": "modified", "D": "deleted", "R": "renamed"}
        out = {}
        for row in self.git("diff", "--name-status", "main", acme.FEATURE_BRANCH).splitlines():
            code, path = row.split("\t")[0], row.split("\t")[-1]
            out[path] = names[code[0]]
        return out

    def added_lines(self, rel: str) -> list[int]:
        """Head-side line numbers added by the PR in rel."""
        diff = self.git("diff", "-U0", "main", acme.FEATURE_BRANCH, "--", rel)
        result = []
        for line in diff.splitlines():
            if line.startswith("@@"):
                plus = line.split("+")[1].split(" ")[0]
                start, _, count = plus.partition(",")
                n = int(count) if count else 1
                result.extend(range(int(start), int(start) + n))
        return result

    @staticmethod
    def complexity(source: str) -> dict[str, int]:
        """Cyclomatic complexity per function name: 1 plus one per branch point."""
        branches = (ast.If, ast.For, ast.While, ast.ExceptHandler, ast.BoolOp, ast.IfExp,
                    ast.comprehension, ast.With)
        out = {}
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                out[node.name] = 1 + sum(isinstance(m, branches) for m in ast.walk(node))
        return out

    def branch_delta(self, touched: list[tuple[str, str, int]]) -> tuple[int, int]:
        """Branch points added by the PR across touched functions, and the highest complexity."""
        added, highest = 0, 0
        for rel, fn, _ in touched:
            head = self.complexity("\n".join(self.lines(rel)))[fn]
            try:
                base = self.complexity(self.git("show", f"main:{rel}")).get(fn)
            except subprocess.CalledProcessError:
                base = None
            added += (head - 1) - ((base - 1) if base else 0)
            highest = max(highest, head)
        return added, highest

    def touched_functions(self, rels: list[str]) -> list[tuple[str, str, int]]:
        """(file, function, length) for each function with an added line."""
        found = []
        for rel in rels:
            added = set(self.added_lines(rel))
            tree = ast.parse("\n".join(self.lines(rel)))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    span = set(range(node.lineno, node.end_lineno + 1))
                    if span & added:
                        found.append((rel, node.name, node.end_lineno - node.lineno + 1))
        return found


# --------------------------------------------------------------------------
# Event builder
# --------------------------------------------------------------------------


def dump(value: Any) -> Any:
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    return value


class Builder:
    """Collects events. Upserts always carry the whole object, so a consumer
    that validates each value against its model never sees a partial one."""

    def __init__(self) -> None:
        self.events: list[Event] = []
        self.objects: dict[tuple[str, str], Any] = {}
        self.narr = 0

    def ev(self, op: str, path: str, value: Any, label: str = "", delay: int = 300) -> None:
        self.events.append(Event(op=op, path=path, value=dump(value), label=label, delay_ms=delay))

    def up(self, path: str, obj: Any, label: str = "", delay: int = 300, **changes: Any) -> Any:
        """Upsert obj (a model). With changes, update the stored copy first."""
        key_name = "path" if path == "files" else "id"
        key = (path, getattr(obj, key_name))
        if changes:
            obj = self.objects[key].model_copy(update=changes)
        self.objects[key] = obj
        self.ev("upsert", path, obj, label, delay)
        return obj

    def get(self, path: str, key: str) -> Any:
        return self.objects[(path, key)]

    def change(self, path: str, key: str, label: str = "", delay: int = 300, **changes: Any) -> Any:
        obj = self.objects[(path, key)].model_copy(update=changes)
        self.objects[(path, key)] = obj
        self.ev("upsert", path, obj, label, delay)
        return obj

    def run(self, label: str = "", delay: int = 400, **fields: Any) -> None:
        self.ev("merge", "run", fields, label, delay)

    def phase(self, phase: str, label: str, delay: int = 500) -> None:
        self.run(label, delay, phase=phase)

    def say(self, phase: str, text: str, kind: str = "info", delay: int = 900) -> None:
        self.narr += 1
        self.ev("append", "narration", Narration(seq=self.narr, phase=phase, text=text, kind=kind),
                text if len(text) <= 80 else text[:77] + "...", delay)

    def normalise(self, target_ms: int) -> None:
        total = sum(e.delay_ms for e in self.events)
        factor = target_ms / total
        for e in self.events:
            e.delay_ms = int(round(e.delay_ms * factor / 10.0)) * 10


# --------------------------------------------------------------------------
# acme/docs-api #412
# --------------------------------------------------------------------------

FILE_KINDS = {
    "routes/documents.py": "logic",
    "routes/jobs.py": "logic",
    "routes/__init__.py": "logic",
    "models/document.py": "logic",
    "services/jobs.py": "logic",
    "workers/extract.py": "logic",
    "workers/__init__.py": "logic",
    "services/billing_legacy.py": "logic",
    "migrations/0042_jobs.py": "migration",
    "tests/test_jobs.py": "test",
    "tests/test_documents.py": "test",
    "config/queue.yaml": "config",
    "locales/en.json": "config",
    "poetry.lock": "lockfile",
    "api_client/generated.py": "generated",
}

PR_BODY = """Closes #388.

Uploading a large scanned PDF kept POST /documents open while the text was
extracted, up to about 90 seconds, and the load balancer often cut it off.

This moves extraction to a background worker. The route stores the document,
queues a job and answers 202 with the job id. Clients poll GET /jobs/{job_id}.

Goals
- Process large documents without blocking the upload request
- Report job status to the client
"""


def build_412(repo: Repo) -> dict:
    info = repo.info
    num = repo.numstat()
    status = repo.status()
    assert set(num) == set(FILE_KINDS), sorted(set(num) ^ set(FILE_KINDS))

    # ---------------- line numbers, all read from the repo ----------------
    L = {}
    L["route_dec"] = repo.find("routes/documents.py", '@router.post("/documents"')
    L["route_job"] = repo.find("routes/documents.py", "job = create_job(")
    L["route_202"] = repo.find("routes/documents.py", "status_code=202,")
    L["route_content"] = repo.find("routes/documents.py", 'content={"job_id"')
    L["route_end"] = L["route_content"] + 1
    L["auth"] = repo.find("routes/__init__.py", "Depends(require_user)")
    L["model_in"] = repo.find("models/document.py", "class DocumentIn")
    L["model_priority"] = repo.find("models/document.py", "priority: str")
    cj = repo.func_span("services/jobs.py", "create_job")
    L["cj_start"] = cj[0]
    L["cj_prio"] = repo.find("services/jobs.py", "raise ValueError")
    L["tx"] = repo.find("services/jobs.py", "with db.transaction()")
    L["publish"] = repo.find("services/jobs.py", 'events.publish("job.created"')
    L["jobs_insert_call"] = repo.find("services/jobs.py", "db.jobs.insert(")
    L["cj_return"] = repo.find("services/jobs.py", "return job")
    L["handle"] = repo.find("workers/extract.py", "def handle(")
    L["handle_get"] = repo.find("workers/extract.py", "job = db.jobs.get(event.job_id)")
    L["extract_call"] = repo.find("workers/extract.py", "text = self.extract(doc)")
    ex = repo.func_span("workers/extract.py", "extract")
    L["extract_end"] = ex[1]
    L["mark_failed"] = repo.find("workers/extract.py", "mark_failed(event.job_id")
    L["nack"] = repo.find("workers/extract.py", "queue.nack(event)")
    fin = repo.func_span("workers/extract.py", "finish")
    L["finish"], L["finish_end"] = fin
    L["done_job"] = repo.find("workers/extract.py", "db.jobs.update(job.id, status=DONE)")
    L["done_doc"] = repo.find("workers/extract.py", "db.documents.update(doc.id, status=DONE")
    L["save"] = repo.find("workers/extract.py", "storage.save(")
    L["bill"] = repo.find("workers/extract.py", "billing_legacy.record_usage(")
    nr = repo.func_span("services/billing_legacy.py", "nightly_reconcile")
    L["nr"], L["nr_end"] = nr
    L["nr_done"] = repo.find("services/billing_legacy.py", 'where(status="done")')
    L["record_usage"] = repo.find("services/billing_legacy.py", "def record_usage")
    gj = repo.func_span("routes/jobs.py", "get_job")
    L["gj"], L["gj_end"] = gj
    L["gj_owner"] = repo.find("routes/jobs.py", "doc.owner_id != request.state.user.id")
    L["gj_done"] = repo.find("routes/jobs.py", 'if job.status == "done"')
    L["q_delivery"] = repo.find("config/queue.yaml", "delivery: at-least-once")
    L["q_topic"] = repo.find("config/queue.yaml", "job.created:")
    L["q_consumer"] = repo.find("config/queue.yaml", "consumer:")
    L["q_retries"] = repo.find("config/queue.yaml", "max_retries: 3")
    L["q_dead"] = repo.find("config/queue.yaml", "dead_letter:")
    L["mig_down"] = repo.find("migrations/0042_jobs.py", "def downgrade")
    L["t_happy"] = repo.find("tests/test_jobs.py", "def test_worker_marks_job_done")
    L["t_assert"] = repo.find("tests/test_jobs.py", "assert storage.load(")
    L["ev_publish"] = repo.find("events/__init__.py", "def publish")
    L["db_tx"] = repo.find("db/__init__.py", "def transaction")
    L["db_insert"] = repo.find("db/__init__.py", "def insert")

    # Spec anchors must hold exactly.
    assert L["publish"] == 58 and L["extract_call"] == 22 and L["done_job"] == 47, L
    assert L["auth"] == 12 and L["q_delivery"] == 4 and L["q_retries"] == 9, L

    # ---------------- coverage numbers from the diff ----------------
    logic_files = [p for p, k in FILE_KINDS.items() if k in ("logic", "migration")]
    logic_total = sum(num[p][0] for p in logic_files)
    gap_path = "services/billing_legacy.py"
    gap_start = repo.find(gap_path, "live = usage_for(doc_owner)")
    gap_end = repo.find(gap_path, 'currency,USD')
    gap_count = len([n for n in repo.added_lines(gap_path) if gap_start <= n <= gap_end])
    logic_done = logic_total - gap_count
    pct = round(100 * logic_done / logic_total)
    test_files = [p for p, k in FILE_KINDS.items() if k == "test"]
    test_lines = sum(num[p][0] for p in test_files)
    config_files = [p for p, k in FILE_KINDS.items() if k == "config"]
    config_lines = sum(len(repo.lines(p)) - 1 for p in config_files)
    base_locale = json.loads(repo.git("show", "main:locales/en.json"))
    head_locale = json.loads("\n".join(repo.lines("locales/en.json")))
    keys_total = len(set(base_locale) | set(head_locale))
    keys_added = len(set(head_locale) - set(base_locale))
    keys_changed = len([k for k in base_locale if k in head_locale and base_locale[k] != head_locale[k]])
    yaml_keys = 7
    lock_changes = len(acme.LOCK_BUMPS)
    gen_lines = num["api_client/generated.py"][0]

    context_units = [
        ("db/__init__.py", "insert"),
        ("db/__init__.py", "transaction"),
        ("events/__init__.py", "publish"),
        ("storage/__init__.py", "save"),
        ("services/extraction.py", "extract_text"),
        ("services/billing_legacy.py", "nightly_reconcile"),
        ("auth.py", "require_user"),
    ]
    context_lines = 0
    for rel, fn in context_units:
        s, e = repo.func_span(rel, fn)
        context_lines += e - s + 1

    touched = repo.touched_functions([p for p in logic_files if p.endswith(".py")])
    longest = max(touched, key=lambda t: t[2])
    branch_delta, max_cx = repo.branch_delta(touched)

    # ---------------- initial state ----------------
    goals = [
        Goal(id="g1", text="Process large documents without blocking the upload request"),
        Goal(id="g2", text="Report job status to the client"),
    ]
    pr = PullRequest(
        repo="acme/docs-api", number=412, title=acme.PR["title"],
        url="https://github.com/acme/docs-api/pull/412", author=acme.PR["author"],
        body=PR_BODY, base_ref="main", head_ref=acme.FEATURE_BRANCH,
        base_sha=info["base_sha"], head_sha=info["head_sha"], goals=goals,
    )
    manifest = {
        "id": "a41f",
        "tool": "prtrail 0.1.0",
        "rubric": "v1",
        "rule_packs": ["python", "fastapi", "queues"],
        "prompts": {"walk": "sha256:3c9e71d2", "disprove": "sha256:b08f45aa", "whole_picture": "sha256:71d0c3e9"},
        "models": {"walk": MODEL, "disprove": MODEL, "whole_picture": MODEL},
        "effort": "medium",
        "base_sha": info["base_sha"],
        "head_sha": info["head_sha"],
        "budget_usd": 5.0,
    }
    initial = ReviewState(
        id="acme-docs-api-412",
        created_at="2026-12-21T09:30:00Z",
        pr=pr,
        run=RunInfo(id="A", model=MODEL, effort="medium", mode="replay", status="queued",
                    phase="queued", budget_usd=5.0, manifest=manifest),
    )

    B = Builder()
    cost_rows: list[PhaseCost] = []

    def add_cost(row: PhaseCost, delay: int = 250) -> None:
        cost_rows.append(row)
        total = Cost(
            usd=round(sum(r.usd for r in cost_rows), 2),
            tokens_in=sum(r.tokens_in for r in cost_rows),
            tokens_out=sum(r.tokens_out for r in cost_rows),
            cache_read=sum(r.cache_read for r in cost_rows),
            seconds=sum(r.seconds for r in cost_rows),
            by_phase=list(cost_rows),
        )
        B.ev("set", "cost", total, f"Cost so far ${total.usd:.2f}", delay)

    # ================= fetch =================
    B.run("Review started", 400, status="running", phase="fetch", started_at="2026-12-21T09:30:02Z")
    B.say("fetch", "Fetching PR #412 from acme/docs-api: 15 changed files across 3 commits.", delay=1100)

    # ================= triage =================
    B.phase("triage", "Sorting files by kind")
    order = [
        "routes/documents.py", "routes/jobs.py", "routes/__init__.py", "models/document.py",
        "services/jobs.py", "workers/extract.py", "workers/__init__.py", "services/billing_legacy.py",
        "migrations/0042_jobs.py", "tests/test_jobs.py", "tests/test_documents.py",
        "config/queue.yaml", "locales/en.json", "poetry.lock", "api_client/generated.py",
    ]
    for path in order:
        add, dele = num[path]
        B.up("files", ChangedFile(path=path, kind=FILE_KINDS[path], change=status[path],
                                  additions=add, deletions=dele),
             f"{path} ({FILE_KINDS[path]})", 140)
    n_logic = len(logic_files)
    B.say("triage", f"Sorted 15 files: {n_logic} logic (one is a migration), 2 tests, 2 config, 1 lockfile, "
                    "1 generated. Logic gets the full walk; the rest is judged by its own rules.", delay=1200)
    B.change("files", "api_client/generated.py", "Generated client skipped", 300,
             review_status="skipped", note="generated, skipped")
    B.change("files", "poetry.lock", "Lockfile listed", 300, review_status="done",
             note=f"{lock_changes} version bumps, no new packages")

    # ================= entrypoints =================
    B.phase("entrypoints", "Finding where the change is triggered")
    B.say("entrypoints", "Looking for what calls the changed code: routes, workers and cron jobs.",
          "thinking", 1000)
    input_shape = (
        "{\n"
        '  "filename": "contract.pdf",     // DocumentIn.filename (str)\n'
        '  "content_url": "https://...",   // DocumentIn.content_url (HttpUrl)\n'
        '  "priority": "normal"            // DocumentIn.priority, default "normal"\n'
        "}"
    )
    B.up("entrypoints", Entrypoint(
        id="e1", kind="http_route", label="POST /documents", file="routes/documents.py",
        line=L["route_dec"], framework="fastapi", input_shape=input_shape,
        shape_source="pydantic model DocumentIn"), "Entrypoint: POST /documents", 600)
    B.up("flow.nodes", FlowNode(id="n_entry", label="POST /documents", file="routes/documents.py",
                                line=L["route_dec"], kind="entry", step_id="s1", status="visiting"),
         "Flow: POST /documents", 400)
    B.say("entrypoints", "Found the entrypoint: a FastAPI route, POST /documents. The request shape comes "
                         "straight from the pydantic model DocumentIn, so it isn't a guess.", delay=1400)
    B.up("entrypoints", Entrypoint(
        id="e2", kind="http_route", label="GET /jobs/{job_id}", file="routes/jobs.py", line=L["gj"],
        framework="fastapi", input_shape='path: job_id (str), for example "j_81f2"',
        shape_source="path parameter"), "Entrypoint: GET /jobs/{job_id}", 500)
    B.say("entrypoints", "A second entrypoint is new: GET /jobs/{job_id}, which clients poll for the result. "
                         "I'll walk the upload first, then the status route.", delay=1100)
    story = Story(
        headline="Uploads no longer wait for extraction",
        before="Uploading a 200-page contract kept the request open until text extraction finished, "
               "up to about 90 seconds, and large files often timed out at the load balancer.",
        after="The upload returns at once with a job ID. A background worker extracts the text, "
              "and the client checks the job's status at GET /jobs/{job_id}.",
        example=(
            "POST /documents\n"
            '{"filename": "contract.pdf", "content_url": "https://files.acme.example/contract.pdf"}\n'
            '-> 202 {"job_id": "j_81f2", "status": "queued"}\n'
            "\n"
            "GET /jobs/j_81f2\n"
            '-> 200 {"job_id": "j_81f2", "status": "queued"}\n'
            "\n"
            "GET /jobs/j_81f2   (about 40 s later)\n"
            '-> 200 {"job_id": "j_81f2", "status": "done", "pages": 200}'
        ),
        watch="",
    )
    B.ev("set", "story", story, "Story drafted", 700)

    # ================= walk =================
    B.phase("walk", "Walking the upload in call order")

    # ---- step 1: the route ----
    B.change("files", "routes/documents.py", "Reading routes/documents.py", 200, review_status="analysing")
    s1_start, s1_end = L["route_dec"], L["route_end"]
    s1 = Step(
        id="s1", index=1, title="POST /documents", entrypoint_id="e1", node_id="n_entry",
        file="routes/documents.py", start_line=s1_start, end_line=s1_end,
        code=repo.code("routes/documents.py", s1_start, s1_end),
        highlight_lines=[L["route_dec"], L["route_job"], L["route_content"]],
        narration="The route used to extract text before answering. Now it creates a job and answers "
                  "202 Accepted right away.",
        boxes=[
            Box(kind="intent", title="Intent",
                body="Answer the upload at once instead of holding the request open while the text is "
                     "extracted. This is the fix for issue #388."),
            Box(kind="better_way", title="Better way",
                body="This is already the simple way. Returning `202` with a job id is the standard "
                     "pattern for long work behind an HTTP call."),
            Box(kind="unknown", title="Unknown, open",
                body="Can the mobile app handle a `202` with no job link? There's no client code in this "
                     "repo. Assumed yes. If not, this line needs a `Location` header or a `status_url`."),
            Box(kind="evidence", title="Evidence",
                body=f"Auth comes from the router: `Depends(require_user)` at `routes/__init__.py:{L['auth']}`. "
                     f"Body validated by `DocumentIn` at `models/document.py:{L['model_in']}`."),
        ],
    )
    B.up("steps", s1, "Step 1: POST /documents", 1500)
    B.say("walk", "The route now creates a job and returns 202 instead of extracting inline. "
                  "That matches the first goal.", delay=1300)
    f5 = Finding(
        id="f5", n=5, title="Missing auth on route", severity="high", status="draft", area="security",
        confidence=0.0, band="low", file="routes/documents.py", line=L["route_dec"], end_line=L["route_dec"],
        quote=f'@router.post("/documents", status_code=202)',
        chain="create_document() declares no auth dependency of its own, so anyone could queue "
              "extraction jobs and run up the bill.",
        disprove_by="An auth dependency on the router or the app that covers this route.",
        better_way="Add `Depends(require_user)` to the route.",
        evidence=["routes/documents.py: no Depends() in the route signature"],
        step_id="s1", model=MODEL,
    )
    B.up("findings", f5, "Draft finding: missing auth on route (high)", 900)
    B.ev("set", "verdict", Verdict(
        label="Merge after fixes",
        rule="A high-severity finding is open but still a draft (finding 5). The disprove step may drop it.",
        previous="Pending",
        change_reason="Finding 5 (high, draft) appeared at step 1."), "Verdict: Merge after fixes", 700)
    B.say("walk", "The route has no auth dependency of its own. Noting it as a draft, and I'll check the "
                  "router before trusting it.", "warning", 1200)
    B.up("unknowns", Unknown(
        id="u_mobile", question="Can the mobile app handle a 202 with no job link?", status="open",
        why_unknown="No client code in this repo. The PR text, issue #388 and the commits are silent.",
        assumed="Yes, it can.",
        impact=f"If not, adds a high finding at routes/documents.py:{L['route_content']}; "
               "implementation 58 -> 46; the verdict stays Needs rework.",
        sources=["PR description", "issue #388", "3 commit messages", "README.md", "api_client/generated.py"]),
        "Unknown: mobile app and 202", 600)
    B.change("files", "routes/documents.py", "routes/documents.py done", 200, review_status="done")
    B.change("flow.nodes", "n_entry", "", 150, status="done")

    # ---- step 2: create_job ----
    B.change("files", "services/jobs.py", "Reading services/jobs.py", 200, review_status="analysing")
    B.up("flow.nodes", FlowNode(id="n_create_job", label="create_job()", file="services/jobs.py",
                                line=L["cj_start"], kind="changed", step_id="s2", status="visiting"),
         "Flow: create_job()", 400)
    B.ev("append", "flow.edges", FlowEdge(source="n_entry", target="n_create_job", label="body, user_id"),
         "", 200)
    s2_start, s2_end = L["cj_start"], L["tx"] - 1
    s2 = Step(
        id="s2", index=2, title="create_job()", entrypoint_id="e1", node_id="n_create_job",
        file="services/jobs.py", start_line=s2_start, end_line=s2_end,
        code=repo.code("services/jobs.py", s2_start, s2_end),
        highlight_lines=[L["cj_prio"] - 1, L["cj_prio"]],
        narration="create_job() checks the priority and builds the document row.",
        boxes=[
            Box(kind="intent", title="Intent",
                body="Turn the request body into a document row, ready to save with its job."),
            Box(kind="better_way", title="Better way",
                body="Declare `priority: Literal[\"low\", \"normal\", \"high\"]` on `DocumentIn`. FastAPI "
                     "then rejects a bad value with a 422 before this runs. Today the `ValueError` on line "
                     f"{L['cj_prio']} reaches the client as a 500."),
            Box(kind="evidence", title="Evidence",
                body=f"`models/document.py:{L['model_priority']}` declares `priority: str`. No exception "
                     "handler for `ValueError` in `app.py`."),
        ],
    )
    B.up("steps", s2, "Step 2: create_job()", 1400)
    B.say("walk", "Followed into create_job(). It validates priority by hand, which turns a typo into a 500. "
                  "Small, so it's a better-way note, not a finding.", delay=1300)
    B.up("flow.nodes", FlowNode(id="n_jobs_insert", label="db.jobs.insert()", file="db/__init__.py",
                                line=L["db_insert"], kind="context", status="done"),
         "Context: db.jobs.insert()", 400)
    B.up("flow.nodes", FlowNode(id="n_tables", label="documents, jobs tables", kind="data", status="done"),
         "", 200)
    B.ev("append", "flow.edges", FlowEdge(source="n_create_job", target="n_jobs_insert",
                                          label="inside transaction"), "", 150)
    B.ev("append", "flow.edges", FlowEdge(source="n_jobs_insert", target="n_tables", label="insert"), "", 150)
    B.change("steps", "s2", "Step 2 checked", 300, status="checked")
    B.change("flow.nodes", "n_create_job", "", 150, status="done")

    # ---- step 3: publish ----
    B.up("flow.nodes", FlowNode(id="n_publish", label='publish("job.created")', file="services/jobs.py",
                                line=L["publish"], kind="changed", step_id="s3", status="visiting"),
         'Flow: publish("job.created")', 400)
    B.ev("append", "flow.edges", FlowEdge(source="n_create_job", target="n_publish",
                                          label="inside transaction"), "", 150)
    s3_start, s3_end = L["tx"], L["cj_return"]
    f1 = Finding(
        id="f1", n=1, title="Event published before commit", severity="high", status="draft",
        area="integration", confidence=0.0, band="medium", file="services/jobs.py",
        line=L["publish"], end_line=L["publish"],
        quote='events.publish("job.created", job.id)',
        chain=f"publish() runs inside `with db.transaction()` (line {L['tx']}), so the broker can deliver "
              "job.created before the commit. A fast worker then calls db.jobs.get() and finds nothing, "
              "or reads a job that is later rolled back.",
        disprove_by="publish() deferring the send until after commit, for example a post-commit hook in "
                    "events/, or a transaction that commits before the with block ends.",
        better_way="Publish after commit. Simplest: move the publish line below the `with` block. Sturdier: "
                   "write an outbox row in the same transaction and let a relay publish it.",
        evidence=[f"events/__init__.py:{L['ev_publish']} publish() sends at once, no post-commit hook",
                  f"db/__init__.py:{L['db_tx']} transaction() commits when the with block exits",
                  f"workers/extract.py:{L['handle_get']} handle() reads the job straight away, no retry on None"],
        step_id="s3", model=MODEL,
    )
    s3 = Step(
        id="s3", index=3, title='publish("job.created")', entrypoint_id="e1", node_id="n_publish",
        file="services/jobs.py", start_line=s3_start, end_line=s3_end,
        code=repo.code("services/jobs.py", s3_start, s3_end), highlight_lines=[L["publish"]],
        narration="The document, the job and the event all happen inside one transaction block.",
        boxes=[
            Box(kind="intent", title="Intent",
                body="Hand extraction to a worker so the request can return quickly."),
            Box(kind="finding", title="Finding · high", finding_id="f1", severity="high",
                body="The event goes out before the transaction commits. A fast worker can look up a job "
                     "that doesn't exist yet, or one that is later rolled back."),
            Box(kind="better_way", title="Better way",
                body="Publish after commit. Simplest: move the publish line below the `with` block. "
                     "Sturdier: write an outbox row in the same transaction and let a relay publish it."),
            Box(kind="evidence", title="Evidence",
                body=f"Anchored to line {L['publish']}. `events.publish()` sends at once "
                     f"(`events/__init__.py:{L['ev_publish']}`); no post-commit hook in `events/` or `db/`."),
        ],
    )
    B.up("steps", s3, "Step 3: publish(\"job.created\")", 1600)
    B.up("findings", f1, "Draft finding 1: event published before commit (high)", 1000)
    B.say("walk", "Publish happens before commit. Checking the transaction scope and events/ for a "
                  "post-commit hook to confirm.", "finding", 1500)
    B.change("files", "services/jobs.py", "services/jobs.py done", 200, review_status="done", findings=1,
             note="1 finding")
    B.change("flow.nodes", "n_publish", "", 200, status="done", finding_ids=["f1"])

    # ---- rate limit ----
    B.run("Rate limited by provider", 600,
          message="Rate limited by provider, retrying in 40 s. Progress is saved.")
    B.say("walk", "The provider asked us to slow down. Waiting 40 seconds. Nothing is lost.", "warning", 2600)
    B.run("Resumed", 500, message="")

    # ---- step 4: handle ----
    B.up("flow.nodes", FlowNode(id="n_queue", label="queue: job.created", file="config/queue.yaml",
                                line=L["q_topic"], kind="external", status="done"), "Flow: queue", 400)
    B.ev("append", "flow.edges", FlowEdge(source="n_publish", target="n_queue", label="job.created"), "", 150)
    B.say("walk", "Following the queue topic. Nothing in code calls the worker directly, so I searched for "
                  "the topic name and found ExtractionWorker in config/queue.yaml.", "thinking", 1400)
    B.change("files", "workers/extract.py", "Reading workers/extract.py", 200, review_status="analysing")
    B.up("flow.nodes", FlowNode(id="n_handle", label="ExtractionWorker.handle()", file="workers/extract.py",
                                line=L["handle"], kind="changed", step_id="s4", status="visiting"),
         "Flow: ExtractionWorker.handle()", 400)
    B.ev("append", "flow.edges", FlowEdge(source="n_queue", target="n_handle",
                                          label="delivers at least once", inferred=True),
         "Inferred link: queue to worker", 300)
    s4_start, s4_end = L["handle"], L["extract_end"]
    f2 = Finding(
        id="f2", n=2, title="No idempotency on redelivered events", severity="high", status="draft",
        area="reliability", confidence=0.0, band="medium", file="workers/extract.py",
        line=L["extract_call"], end_line=L["extract_call"], quote="text = self.extract(doc)",
        chain=f"The queue delivers at least once (config/queue.yaml:{L['q_delivery']}). handle() has no check "
              "for a job that is already running or done, so a redelivered event extracts the document "
              f"again and finish() bills the pages twice (services/billing_legacy.py:{L['record_usage']}).",
        disprove_by="A dedupe key on the job, a status check before extract(), or exactly-once delivery in "
                    "the queue config.",
        better_way="Skip jobs already running or done, using a conditional status update as the lock: "
                   "`UPDATE jobs SET status='running' WHERE id=? AND status='queued'`. If no row changes, "
                   "ack the event and return.",
        evidence=[f"config/queue.yaml:{L['q_delivery']} delivery: at-least-once",
                  f"workers/extract.py:{L['handle']} to {L['handle'] + 5} no status check before extract()",
                  "No dedupe found in 4 places searched: handle(), load(), extract(), migration 0042"],
        step_id="s4", model=MODEL,
        assumption="Assumed retries are intended (question 1). If a failed document should fail once, "
                   "this drops to medium.",
    )
    f4 = Finding(
        id="f4", n=4, title="Unbounded retry loop", severity="medium", status="draft", area="reliability",
        confidence=0.0, band="low", file="workers/extract.py", line=L["nack"], end_line=L["nack"],
        quote="queue.nack(event)",
        chain="Every failure calls nack(), which hands the event back. A document that always fails "
              "would come back forever and keep a worker busy.",
        disprove_by="A retry limit or dead-letter topic in the queue config.",
        better_way="Set a retry limit and a dead-letter topic for job.created.",
        evidence=[f"workers/extract.py:{L['nack']} nack() on every exception"],
        step_id="s4", model=MODEL,
    )
    q1 = Question(
        id="q1", text="Is a document that fails extraction supposed to be retried automatically?",
        why="Affects finding 2 (high) and the reliability check. Not stated in the PR, issue #388 or the "
            "worker's docstring. If the answer is no, finding 2 drops to medium and the verdict would be "
            "Merge after fixes.",
        affects=["f2"], options=["Yes, retry", "No, fail once", "Don't know"],
        assumption="Assumes retries are intended and keeps finding 2 at high.",
        effects={
            "Yes, retry": {"f2": {
                "severity": "high",
                "assumption": "You confirmed failed documents are retried, so redelivery is expected and "
                              "this stays high.",
            }},
            "No, fail once": {"f2": {
                "severity": "medium",
                "assumption": "You said a failed document should fail once. Without retries a redelivery is "
                              "rarer, but the queue still delivers at least once, so a second extraction and "
                              "a double bill are still possible.",
                "note": "Without retries a redelivery is rarer, but at-least-once delivery still allows one, "
                        "so the fix is still worth making.",
            }},
            "Don't know": {"f2": {
                "severity": "high",
                "assumption": "Nobody could say whether failed documents retry, so it still assumes they do "
                              "and stays high.",
            }},
        },
    )
    s4 = Step(
        id="s4", index=4, title="ExtractionWorker.handle()", entrypoint_id="e1", node_id="n_handle",
        file="workers/extract.py", start_line=s4_start, end_line=s4_end,
        code=repo.code("workers/extract.py", s4_start, s4_end), highlight_lines=[L["extract_call"]],
        narration="The worker loads the job and the document, extracts, then calls finish().",
        boxes=[
            Box(kind="intent", title="Intent", body="Extract each queued document once, in the background."),
            Box(kind="finding", title="Finding · high", finding_id="f2", severity="high",
                body="The queue can deliver the same event twice, and nothing stops a second extraction, "
                     "so a document can be processed and billed twice."),
            Box(kind="better_way", title="Better way",
                body="Skip jobs already running or done, using a conditional status update as the lock: "
                     "`UPDATE jobs SET status='running' WHERE id=? AND status='queued'`."),
            Box(kind="unknown", title="Unknown, open",
                body="Is a document that fails extraction supposed to be retried automatically? Assumed yes, "
                     "so redelivery is expected and this stays high."),
            Box(kind="evidence", title="Evidence",
                body=f"Queue delivers at least once (`config/queue.yaml:{L['q_delivery']}`). No dedupe found "
                     "in 4 places searched."),
        ],
    )
    B.up("steps", s4, "Step 4: ExtractionWorker.handle()", 1600)
    B.up("findings", f2, "Draft finding 2: no idempotency (high)", 1000)
    B.say("walk", "handle() has no check for a job that's already running or done. With at-least-once "
                  "delivery, a redelivered event extracts and bills twice.", "finding", 1500)
    B.up("findings", f4, "Draft finding: unbounded retry loop (medium)", 800)
    B.up("questions", q1, "Question for you: should failed extractions retry? The walk keeps going.", 900)
    B.up("unknowns", Unknown(
        id="q1", question=q1.text, status="open",
        why_unknown="Not stated in the PR text, issue #388, the commits or the worker's docstring.",
        assumed="Retries are intended.",
        impact="If wrong, finding 2 drops to medium and the verdict becomes Merge after fixes.",
        sources=["PR description", "issue #388", "3 commit messages", "workers/extract.py docstring",
                 "config/queue.yaml"]), "", 300)
    B.change("flow.nodes", "n_handle", "", 200, status="done", finding_ids=["f2"])

    # ---- step 5: finish ----
    B.up("flow.nodes", FlowNode(id="n_finish", label="finish()", file="workers/extract.py",
                                line=L["finish"], kind="changed", step_id="s5", status="visiting"),
         "Flow: finish()", 400)
    B.ev("append", "flow.edges", FlowEdge(source="n_handle", target="n_finish", label="after extract()"),
         "", 150)
    s5_start, s5_end = L["finish"], L["finish_end"]
    f3 = Finding(
        id="f3", n=3, title="Status set before save returns", severity="medium", status="draft",
        area="correctness", confidence=0.0, band="medium", file="workers/extract.py",
        line=L["done_job"], end_line=L["done_doc"], quote="db.jobs.update(job.id, status=DONE)",
        chain=f"The job and the document are marked done (lines {L['done_job']} and {L['done_doc']}) before "
              f"storage.save() on line {L['save']}. If the save raises, run() marks the job failed but the "
              "document stays done with no text, and nightly_reconcile() bills it.",
        disprove_by="storage.save() never raising, or the status writes moving after the save.",
        better_way="Save first, then mark done: move `storage.save(...)` above both status updates, and put "
                   "the two updates in one transaction.",
        evidence=[f"storage/__init__.py: save() raises OSError when the store is unavailable",
                  f"services/billing_legacy.py:{L['nr_done']} bills every document with status done"],
        step_id="s5", model=MODEL,
    )
    s5 = Step(
        id="s5", index=5, title="ExtractionWorker.finish()", entrypoint_id="e1", node_id="n_finish",
        file="workers/extract.py", start_line=s5_start, end_line=s5_end,
        code=repo.code("workers/extract.py", s5_start, s5_end),
        highlight_lines=[L["done_job"], L["done_doc"], L["save"]],
        narration="finish() writes the status, saves the text and records usage, in that order.",
        boxes=[
            Box(kind="intent", title="Intent",
                body="Record the result, store the text and count the pages for billing."),
            Box(kind="finding", title="Finding · medium", finding_id="f3", severity="medium",
                body=f"Status is set to done before `storage.save()` returns. If the save fails, the document "
                     "still reads as done, with no text behind it."),
            Box(kind="better_way", title="Better way",
                body="Save first, then mark done. Moving one line fixes it: put `storage.save(...)` above "
                     "the two status updates."),
            Box(kind="evidence", title="Evidence",
                body=f"Anchored to lines {L['done_job']} and {L['done_doc']}. `storage.save()` documents that "
                     "it raises `OSError` when the store is down."),
        ],
    )
    B.up("steps", s5, "Step 5: ExtractionWorker.finish()", 1500)
    B.up("findings", f3, "Draft finding 3: status set before save (medium)", 900)
    B.up("flow.nodes", FlowNode(id="n_storage", label="storage.save()", file="storage/__init__.py",
                                line=repo.find("storage/__init__.py", "def save"), kind="context",
                                status="done"), "Context: storage.save()", 300)
    B.ev("append", "flow.edges", FlowEdge(source="n_finish", target="n_storage", label="save text"), "", 150)
    B.ev("append", "flow.edges", FlowEdge(source="n_finish", target="n_tables", label="status = done"), "", 150)
    B.say("walk", "Status is set to done two lines before storage.save(). If the save fails, the job looks "
                  "finished with no text.", "finding", 1400)
    B.up("unknowns", Unknown(
        id="u_size", question="Largest document size expected", status="not_asked",
        why_unknown="Searched config/, README.md and saved repo memory. No limit is stated.",
        assumed="20 MB, the upload default.",
        impact="One medium check on memory use could fail; scores move 3 points at most.",
        sources=["config/queue.yaml", "README.md", "pyproject.toml", "repo memory"]), "", 300)
    B.change("files", "workers/extract.py", "workers/extract.py done", 200, review_status="done", findings=2,
             note="2 findings")
    B.change("flow.nodes", "n_finish", "", 200, status="done", finding_ids=["f3"])

    # ---- step 6: nightly_reconcile (untouched context) ----
    B.say("walk", "finish() changes when a document counts as done. nightly_reconcile() isn't in the PR but "
                  "reads that status, so I'm reading it for a broken contract.", "thinking", 1300)
    B.up("flow.nodes", FlowNode(id="n_reconcile", label="nightly_reconcile()",
                                file="services/billing_legacy.py", line=L["nr"], kind="context",
                                step_id="s6", status="visiting"), "Context: nightly_reconcile()", 400)
    B.ev("append", "flow.edges", FlowEdge(source="n_reconcile", target="n_tables",
                                          label='reads status = "done"'), "", 150)
    s6 = Step(
        id="s6", index=6, title="nightly_reconcile() (unchanged)", entrypoint_id=None, node_id="n_reconcile",
        file="services/billing_legacy.py", start_line=L["nr"], end_line=L["nr_end"],
        code=repo.code("services/billing_legacy.py", L["nr"], L["nr_end"]), highlight_lines=[L["nr_done"]],
        narration="Unchanged code, read because the PR changes what \"done\" means.",
        boxes=[
            Box(kind="intent", title="Intent",
                body="Bill each finished document once, from cron at 02:00 UTC. Not part of this PR."),
            Box(kind="evidence", title="Evidence",
                body=f"Line {L['nr_done']} bills every document with status done. With finding 3, a document "
                     "whose save failed is still billed. That impact is reported on finding 3, at "
                     f"`workers/extract.py:{L['done_job']}`, the line the author can change in this PR."),
            Box(kind="better_way", title="Better way",
                body="Nothing to change here. Fixing finding 3 fixes this too."),
        ],
    )
    B.up("steps", s6, "Step 6: nightly_reconcile()", 1400)
    B.change("steps", "s6", "Step 6 checked", 300, status="checked")
    B.change("flow.nodes", "n_reconcile", "", 150, status="done")

    # ---- step 7: GET /jobs/{job_id} ----
    B.up("flow.nodes", FlowNode(id="n_get_job", label="GET /jobs/{job_id}", file="routes/jobs.py",
                                line=L["gj"], kind="entry", step_id="s7", status="visiting"),
         "Flow: GET /jobs/{job_id}", 400)
    B.ev("append", "flow.edges", FlowEdge(source="n_get_job", target="n_tables", label="reads status"), "", 150)
    s7 = Step(
        id="s7", index=7, title="GET /jobs/{job_id}", entrypoint_id="e2", node_id="n_get_job",
        file="routes/jobs.py", start_line=L["gj"], end_line=L["gj_end"],
        code=repo.code("routes/jobs.py", L["gj"], L["gj_end"]), highlight_lines=[L["gj_owner"], L["gj_done"]],
        narration="The status route clients poll after an upload.",
        boxes=[
            Box(kind="intent", title="Intent", body="Let the client see where its document is."),
            Box(kind="better_way", title="Better way",
                body="This is already the simple way: one read, an owner check, and pages only once done."),
            Box(kind="evidence", title="Evidence",
                body=f"Owner check on line {L['gj_owner']} returns 404 for someone else's job, so job ids "
                     "can't be probed. Meets the second goal."),
        ],
    )
    B.up("steps", s7, "Step 7: GET /jobs/{job_id}", 1300)
    B.say("walk", "GET /jobs/{job_id} checks the owner before answering and only shows pages once done. "
                  "Nothing to add.", delay=1100)
    B.change("steps", "s7", "Step 7 checked", 300, status="checked")
    B.change("files", "routes/jobs.py", "routes/jobs.py done", 200, review_status="done")
    B.change("flow.nodes", "n_get_job", "", 150, status="done")
    for path in ("routes/__init__.py", "models/document.py", "workers/__init__.py"):
        B.change("files", path, f"{path} done", 200, review_status="done")
    cost_rows.append(PhaseCost(phase="triage", usd=0.0, seconds=4, model=""))
    add_cost(PhaseCost(phase="walk", usd=1.14, tokens_in=1_236_800, tokens_out=38_600, cache_read=1_052_000,
                       seconds=236, model=MODEL))

    # ================= leftover: migration, tests, config, billing gap =================
    B.phase("leftover", "Tests, config and leftover code")
    B.change("files", "migrations/0042_jobs.py", "Migration checked", 300, review_status="done",
             note="rollback checked")
    B.change("files", "tests/test_jobs.py", "Tests checked", 300, review_status="done", note="test pass")
    B.change("files", "tests/test_documents.py", "Tests checked", 300, review_status="done", note="test pass")
    B.say("leftover", "Tests cover the happy path and assert real results. Nothing runs handle() twice, so the "
                      "redelivery path behind finding 2 is untested.", "warning", 1300)
    B.change("files", "config/queue.yaml", "Config checked", 300, review_status="done",
             note=f"config pass, {yaml_keys} keys diffed, 2 walked")
    B.change("files", "locales/en.json", "Locale strings diffed", 400, review_status="done",
             note=f"{keys_total} keys diffed")
    B.say("leftover", f"locales/en.json: {keys_total} keys diffed, {keys_added} added and {keys_changed} "
                      "changed, all upload and job status text. Summarised, not read line by line.", delay=1100)
    B.change("files", gap_path, "billing_legacy.py partly reviewed", 400, review_status="done",
             note=f"lines {gap_start} to {gap_end} not reviewed")
    B.say("leftover", f"Leftover budget reached. Skipping the legacy invoice export in billing_legacy.py "
                      f"(lines {gap_start} to {gap_end}, {gap_count} changed lines, lowest risk in the PR). "
                      "It's listed in coverage.", "warning", 1300)
    add_cost(PhaseCost(phase="tests_config", usd=0.05, tokens_in=61_200, tokens_out=2_100, cache_read=41_000,
                       seconds=18, model=MODEL))

    # ================= disprove =================
    B.phase("disprove", "A fresh check tries to disprove each finding")
    B.change("findings", "f5", "Finding demoted: missing auth on route", 900, status="demoted",
             confidence=0.08, band="low",
             demoted_reason=f"Disproved: the router-level dependency `require_user` applies to every route, "
                            f"routes/__init__.py:{L['auth']}.",
             evidence=["routes/documents.py: no Depends() in the route signature",
                       f"routes/__init__.py:{L['auth']} dependencies=[Depends(require_user)] on the router"],
             checks_passed=["Disprove step: router dependency found"])
    B.say("disprove", f"Missing auth is wrong: the router applies require_user to every route "
                      f"(routes/__init__.py:{L['auth']}). Demoted, kept in the drawer.", delay=1200)
    B.change("findings", "f4", "Finding demoted: unbounded retry loop", 900, status="demoted",
             confidence=0.12, band="low",
             demoted_reason=f"Disproved: `max_retries: 3` with a dead-letter topic is set in "
                            f"config/queue.yaml:{L['q_retries']}.",
             evidence=[f"workers/extract.py:{L['nack']} nack() on every exception",
                       f"config/queue.yaml:{L['q_retries']} max_retries: 3",
                       f"config/queue.yaml:{L['q_dead']} dead_letter: job.failed"],
             checks_passed=["Disprove step: retry limit found"])
    B.say("disprove", f"The retry loop is bounded: max_retries is 3 in config/queue.yaml:{L['q_retries']}, "
                      "then the event goes to job.failed. Demoted.", delay=1200)
    B.change("findings", "f2", "Finding 2 confirmed", 1000, status="confirmed", confidence=0.91, band="high",
             checks_passed=["Disprove step: no dedupe found in 4 places searched", "3 of 3 passes",
                            "Queue link confirmed by a search for the topic name", "Anchored to the exact line"])
    B.ev("set", "verdict", Verdict(
        label="Needs rework",
        rule="A confirmed high-severity issue survived verification (finding 2).",
        previous="Merge after fixes",
        change_reason="Finding 2 was confirmed: the queue delivers at least once and nothing stops a "
                      "second extraction."), "Verdict: Needs rework", 900)
    B.say("disprove", "Finding 2 survived: no dedupe key, no status check, at-least-once delivery. Confirmed, "
                      "and the verdict moves to Needs rework.", "finding", 1400)
    B.change("steps", "s4", "Step 4 checked", 300, status="checked")
    B.change("findings", "f1", "Finding 1 kept as potential", 900, status="potential", confidence=0.78,
             band="medium",
             checks_passed=["Disprove step: no post-commit hook in events/ or db/", "3 of 3 passes",
                            "Anchored to the exact line"])
    B.say("disprove", "Finding 1 also survived, but whether a worker really wins the race depends on broker "
                      "timing the code can't show. Kept as potential, not confirmed.", delay=1300)
    B.change("steps", "s3", "Step 3 checked", 300, status="checked")
    B.change("findings", "f3", "Finding 3 confirmed", 900, status="confirmed", confidence=0.86, band="high",
             checks_passed=["Disprove step: no try/except around the status writes", "3 of 3 passes",
                            "Anchored to the exact lines"])
    B.change("steps", "s5", "Step 5 checked", 300, status="checked")
    B.change("steps", "s1", "Step 1 checked", 300, status="checked")
    add_cost(PhaseCost(phase="disprove", usd=0.29, tokens_in=268_400, tokens_out=9_800, cache_read=236_000,
                       seconds=58, model=MODEL))

    # ================= anchor =================
    B.phase("anchor", "Anchoring findings to exact lines")
    B.say("anchor", f"All 3 shown findings are anchored to exact lines: services/jobs.py:{L['publish']}, "
                    f"workers/extract.py:{L['extract_call']} and workers/extract.py:{L['done_job']}.", delay=1100)

    # ================= whole picture =================
    B.phase("whole_picture", "Looking at the whole picture")
    B.say("whole_picture", "Whole picture: the async goal is met, and status reporting works. But findings 1 "
                           "and 3 together make a silent data-loss path.", "finding", 1600)
    B.ev("set", "story", story.model_copy(update={
        "watch": "3 issues, all between publishing the event and saving the result. Together they can mark "
                 "a job done whose text was never saved, and still bill for it."}), "Story: what to watch", 700)
    B.ev("set", "pr.goals", [
        Goal(id="g1", text=goals[0].text, status="partly",
             reason="Uploads now return at once, but a document can end up done with no saved text "
                    "(findings 1 and 3)."),
        Goal(id="g2", text=goals[1].text, status="achieved",
             reason="GET /jobs/{job_id} reports status to the owner, with pages once done."),
    ], "Goals judged", 700)
    add_cost(PhaseCost(phase="whole_picture", usd=0.36, tokens_in=336_000, tokens_out=10_800,
                       cache_read=269_000, seconds=56, model=MODEL))

    # ================= verdict =================
    B.phase("verdict", "Scoring and verdict")
    coverage = Coverage(
        logic_lines_done=logic_done, logic_lines_total=logic_total,
        logic_files_done=len(logic_files) - 1, logic_files_total=len(logic_files), threshold=0.9,
        rows=[
            CoverageRow(kind="Core logic", files_done=len(logic_files) - 1, files_total=len(logic_files),
                        lines_done=logic_done, lines_total=logic_total, how="walked and checked"),
            CoverageRow(kind="Tests", files_done=len(test_files), files_total=len(test_files),
                        lines_done=test_lines, lines_total=test_lines, how="checked against the logic"),
            CoverageRow(kind="Config and data", files_done=2, files_total=2, lines_done=config_lines,
                        lines_total=config_lines,
                        how=f"summarised; {keys_total + yaml_keys}/{keys_total + yaml_keys} keys diffed; "
                            "2 keys walked"),
            CoverageRow(kind="Lockfiles", files_done=1, files_total=1, lines_done=lock_changes,
                        lines_total=lock_changes,
                        how=f"{lock_changes} dependency changes listed, no new packages, no major bumps"),
            CoverageRow(kind="Generated, vendored", files_done=0, files_total=1, lines_done=0,
                        lines_total=gen_lines, how="counted, not read"),
            CoverageRow(kind="Untouched context", files_done=len(context_units), files_total=len(context_units),
                        lines_done=context_lines, lines_total=context_lines,
                        how=f"{len(context_units)} units read; 1 reviewed for a broken contract "
                            "(nightly_reconcile)"),
        ],
        gaps=[CoverageGap(path=gap_path, lines=f"{gap_start} to {gap_end}", count=gap_count,
                          reason="Leftover budget reached. Lowest risk score in the PR: the legacy invoice "
                                 "export has no caller on the reviewed paths.")],
        context_units=len(context_units), context_lines=context_lines,
    )
    B.ev("set", "coverage", coverage, f"Coverage: {pct}% of changed logic reviewed", 900)

    def chk(cid, text, passed, weight, evidence, finding_id=None):
        return Check(id=cid, text=text, passed=passed, weight=weight, evidence=evidence, finding_id=finding_id)

    impl_checks = [
        chk("entry_found", "Entrypoint found and request shape known", True, 4,
            f"routes/documents.py:{L['route_dec']}"),
        chk("input_validated", "Request body is validated before use", True, 4,
            f"models/document.py:{L['model_in']}"),
        chk("bad_input_4xx", "Bad input gets a 4xx, not a 500", False, 2, f"services/jobs.py:{L['cj_prio']}"),
        chk("auth", "Every route requires a signed-in user", True, 6, f"routes/__init__.py:{L['auth']}"),
        chk("owner_check", "Job status is only shown to the document's owner", True, 4,
            f"routes/jobs.py:{L['gj_owner']}"),
        chk("tx_scope", "Writes that belong together share a transaction", True, 4, f"services/jobs.py:{L['tx']}"),
        chk("publish_after_commit", "Events are published after the transaction commits", False, 12,
            f"services/jobs.py:{L['publish']}", "f1"),
        chk("retries_safe", "Retries and redeliveries are safe", False, 18,
            f"workers/extract.py:{L['extract_call']}", "f2"),
        chk("status_after_save", "Status says done only after the result is stored", False, 6,
            f"workers/extract.py:{L['done_job']}", "f3"),
        chk("retry_bounded", "Retries are bounded", True, 3, f"config/queue.yaml:{L['q_retries']}"),
        chk("dead_letter", "Failed jobs end up somewhere visible", True, 3, f"config/queue.yaml:{L['q_dead']}"),
        chk("failure_marked", "A failed extraction marks the job failed", True, 3,
            f"workers/extract.py:{L['mark_failed']}"),
        chk("status_code", "Response code matches the new behaviour (202 Accepted)", True, 3,
            f"routes/documents.py:{L['route_202']}"),
        chk("status_route", "Clients can read job status", True, 4, f"routes/jobs.py:{L['gj']}"),
        chk("client_link", "The 202 tells the client where to poll", None, 3,
            f"routes/documents.py:{L['route_content']}, waits on an open unknown"),
        chk("migration_rollback", "Migration can be rolled back", True, 3,
            f"migrations/0042_jobs.py:{L['mig_down']}"),
        chk("migration_lock", "Migration avoids long table locks", None, 2,
            "not checked: jobs table size isn't in the repo"),
        chk("happy_path_tested", "Happy path has a test", True, 3, f"tests/test_jobs.py:{L['t_happy']}"),
        chk("redelivery_tested", "Worker redelivery path has a test", False, 4,
            "tests/test_jobs.py: no test calls handle() twice"),
        chk("asserts_results", "Tests assert results, not just calls", True, 2,
            f"tests/test_jobs.py:{L['t_assert']}"),
        chk("no_mock_hides", "No mock hides the changed code", True, 2, "tests/test_jobs.py: no mocks"),
        chk("errors_recorded", "Worker errors are recorded on the job", True, 2,
            f"workers/extract.py:{L['mark_failed']}"),
        chk("no_secrets", "No secrets or tokens in code", True, 2, "15 files scanned"),
        chk("goal_nonblocking", "Upload no longer waits for extraction (goal 1)", True, 4,
            f"routes/documents.py:{L['route_job']}"),
        chk("config_read", "New config keys are read by code", True, 2, f"config/queue.yaml:{L['q_consumer']}"),
        chk("generated_in_sync", "Generated client matches the API change", True, 2, "api_client/generated.py"),
    ]
    impl_deductions = [
        Deduction(text="No idempotency on redelivered events", points=18),
        Deduction(text="Event published before commit", points=12),
        Deduction(text="Status set before save returns", points=6),
        Deduction(text="Worker redelivery path untested", points=4),
        Deduction(text="Bad priority gives a 500, not a 422", points=2),
    ]
    failed = sum(c.weight for c in impl_checks if c.passed is False)
    assert failed == sum(d.points for d in impl_deductions) == 42
    impl_value = min(100 - failed, 60)
    n_fail = sum(1 for c in impl_checks if c.passed is False)
    n_null = sum(1 for c in impl_checks if c.passed is None)
    implementation = Score(
        value=impl_value, cap=60, cap_reason="A high-severity issue caps implementation at 60.",
        confidence=0.88, range_note="58, or 46 if the mobile app can't handle a 202 with no job link",
        summary=f"{n_fail} of {len(impl_checks)} checks failed, {n_null} not checked",
        checks=impl_checks, deductions=impl_deductions,
    )
    simpl_checks = [
        chk("no_new_deps", "No new dependencies", True, 4, f"poetry.lock: {lock_changes} version bumps only"),
        chk("one_job_each", "Each new function does one thing", False, 5,
            f"workers/extract.py:{L['finish']} finish() saves, sets status and bills"),
        chk("no_double_lookup", "Data is passed along, not looked up again", False, 8,
            f"workers/extract.py:{L['extract_end'] - 2} extract() finds the job again by document id"),
        chk("validation_once", "Input is validated in one place", False, 6,
            f"services/jobs.py:{L['cj_prio']} and models/document.py:{L['model_priority']}"),
        chk("smallest_change", "Smallest change that meets the goal", True, 4, "15 files, 4 new"),
        chk("names_clear", "Names say what things do", True, 2, "create_job, mark_failed, get_job"),
        chk("no_dead_code", "No dead code added", True, 2, "every new function has a caller"),
        chk("config_not_constants", "Limits live in config, not constants", True, 2,
            f"config/queue.yaml:{L['q_retries']}"),
    ]
    simplicity = Score(
        value=81, confidence=0.84,
        summary=f"complexity +{branch_delta} across {len(touched)} functions · no new dependencies",
        checks=simpl_checks,
        deductions=[
            Deduction(text="extract() looks the job up again by document id", points=8),
            Deduction(text="Priority validated in two places", points=6),
            Deduction(text="finish() mixes saving, status and billing", points=5),
        ],
        metrics={
            "complexity_delta": branch_delta,
            "max_function_complexity": max_cx,
            "functions_touched": len(touched),
            "new_dependencies": 0,
            "longest_function": f"{longest[1]}()",
            "longest_function_lines": longest[2],
            "files_added": sum(1 for v in status.values() if v == "added"),
        },
    )
    B.ev("set", "scores", Scores(implementation=implementation, simplicity=simplicity),
         f"Scores: implementation {impl_value}, simplicity 81", 1000)
    B.say("verdict", f"Implementation {impl_value}: {n_fail} of {len(impl_checks)} checks failed, capped at 60 by a "
                     "high issue. Simplicity 81: small and readable, with a few avoidable lookups.", delay=1300)
    B.ev("set", "verdict", Verdict(
        label="Needs rework",
        rule="A confirmed high-severity issue survived verification (finding 2).",
        provisional=True, waiting_on=["q1"], previous="Merge after fixes",
        change_reason="Finding 2 was confirmed: the queue delivers at least once and nothing stops a "
                      "second extraction."), "Verdict: Needs rework (provisional)", 900)
    B.say("verdict", "Verdict: Needs rework. It's provisional until you answer whether failed documents "
                     "should retry, because a \"no\" would drop finding 2 to medium.", "warning", 1400)

    # ================= done =================
    B.run("Review finished", 500, status="done", phase="done", finished_at="2026-12-21T09:36:14Z", message="")
    B.say("done", "Done in 6 min 12 s for $1.84. 3 findings shown, 2 demoted, 1 question waiting for you.",
          delay=900)

    B.normalise(TARGET_MS)
    return {"initial": initial.model_dump(mode="json"),
            "events": [e.model_dump(mode="json", exclude={"seq"}) for e in B.events]}


# --------------------------------------------------------------------------
# acme/billing #77: a fast-path PR
# --------------------------------------------------------------------------

BILLING_BEFORE = '''def invoice_total(lines: list[Line], tax_rate: Decimal) -> Decimal:
    subtotal = sum((l.amount for l in lines), Decimal("0"))
    return subtotal * (1 + tax_rate)'''

BILLING_CODE = '''def invoice_total(lines: list[Line], tax_rate: Decimal) -> Decimal:
    """Round the subtotal to cents first, then add tax and round again."""
    subtotal = sum((l.amount for l in lines), Decimal("0"))
    subtotal = subtotal.quantize(CENTS, rounding=ROUND_HALF_UP)
    tax = (subtotal * tax_rate).quantize(CENTS, rounding=ROUND_HALF_UP)
    return subtotal + tax'''

BILLING_TEST = '''def test_total_rounds_before_tax():
    lines = [Line(amount=Decimal("10.005")), Line(amount=Decimal("0.004"))]
    assert invoice_total(lines, Decimal("0.18")) == Decimal("11.81")


def test_total_of_no_lines_is_zero():
    assert invoice_total([], Decimal("0.18")) == Decimal("0.00")'''


def build_billing_77() -> dict:
    goal = Goal(id="g1", text="Invoice totals match the finance team's rounding rule")
    pr = PullRequest(
        repo="acme/billing", number=77, title="Round invoice subtotals to cents before tax",
        url="https://github.com/acme/billing/pull/77", author="sam-k",
        body="Finance found totals off by a cent on about 1 in 300 invoices. They round the subtotal "
             "to cents first, then add tax. This matches that.\n\nGoal\n- Invoice totals match the "
             "finance team's rounding rule",
        base_ref="main", head_ref="fix/round-before-tax", base_sha="5be09c3d41a7e8f2", head_sha="c71e4a90d2b6f318",
        goals=[goal],
    )
    initial = ReviewState(
        id="acme-billing-77", created_at="2026-12-19T15:12:00Z", pr=pr,
        run=RunInfo(id="A", model=MODEL, effort="medium", mode="replay", status="queued", phase="queued",
                    budget_usd=5.0, manifest={"id": "7c02", "tool": "prtrail 0.1.0", "rubric": "v1",
                                              "path": "fast", "rule_packs": ["python"],
                                              "models": {"walk": MODEL}, "effort": "medium",
                                              "budget_usd": 5.0}),
    )
    B = Builder()
    B.run("Review started", 300, status="running", phase="fetch", started_at="2026-12-19T15:12:01Z")
    B.say("fetch", "Fetching PR #77 from acme/billing: 2 changed files, 1 commit.", delay=800)
    B.phase("triage", "Sorting files")
    B.up("files", ChangedFile(path="billing/invoice.py", kind="logic", additions=4, deletions=1),
         "billing/invoice.py (logic)", 200)
    B.up("files", ChangedFile(path="tests/test_invoice.py", kind="test", change="modified",
                              additions=7, deletions=0), "tests/test_invoice.py (test)", 200)
    B.say("triage", "Small PR: 11 changed lines in 2 files. Using the fast path, one pass with no deep dive.",
          delay=1000)
    B.phase("entrypoints", "Finding callers")
    B.up("entrypoints", Entrypoint(id="e1", kind="job", label="monthly_invoices job", file="billing/jobs.py",
                                   line=14, framework="cron", input_shape="customer_id (str), month (YYYY-MM)",
                                   shape_source="inferred"), "Entrypoint: monthly_invoices job", 500)
    B.up("flow.nodes", FlowNode(id="n_job", label="monthly_invoices", file="billing/jobs.py", line=14,
                                kind="entry", status="done"), "", 300)
    B.up("flow.nodes", FlowNode(id="n_total", label="invoice_total()", file="billing/invoice.py", line=31,
                                kind="changed", step_id="s1", status="visiting"), "Flow: invoice_total()", 300)
    B.ev("append", "flow.edges", FlowEdge(source="n_job", target="n_total", label="per customer"), "", 200)
    B.ev("set", "story", Story(
        headline="Invoice totals now round like finance does",
        before="The subtotal kept fractions of a cent until tax was added, so about 1 invoice in 300 was off "
               "by a cent from the finance export.",
        after="The subtotal is rounded to cents first, then tax is added and rounded. Totals match finance.",
        example="lines 10.005 + 0.004, tax 18%\nbefore: 11.8106 -> 11.81 after a late round, sometimes 11.82\n"
                "after:  subtotal 10.01, tax 1.80, total 11.81",
        watch="Nothing to watch. One function changed, with tests for the rounding edge."), "Story drafted", 500)
    B.phase("walk", "Walking the change")
    B.change("files", "billing/invoice.py", "", 200, review_status="analysing")
    B.up("findings", Finding(
        id="f1", n=1, title="Float rounding on totals", severity="medium", status="draft",
        area="correctness", file="billing/invoice.py", line=34, end_line=34,
        quote="subtotal = subtotal.quantize(CENTS, rounding=ROUND_HALF_UP)",
        chain="If amounts are floats, quantize() rounding can still drift by a cent.",
        disprove_by="Amounts typed as Decimal all the way from the database.",
        step_id="s1", model=MODEL), "Draft finding: float rounding (medium)", 600)
    B.up("steps", Step(
        id="s1", index=1, title="invoice_total()", entrypoint_id="e1", node_id="n_total",
        file="billing/invoice.py", start_line=31, end_line=36, code=BILLING_CODE, highlight_lines=[34, 35],
        narration="Rounds the subtotal to cents, then adds tax rounded to cents.",
        boxes=[
            Box(kind="intent", title="Intent", body="Match the finance team's rule: round the subtotal, then tax."),
            Box(kind="better_way", title="Better way", body="This is already the simple way."),
            Box(kind="evidence", title="Evidence",
                body="`Line.amount` is a `Decimal` (`billing/models.py:12`), so `quantize()` is exact."),
        ]), "Step 1: invoice_total()", 1200)
    B.change("flow.nodes", "n_total", "", 150, status="done")
    B.change("files", "billing/invoice.py", "", 200, review_status="done")
    B.up("steps", Step(
        id="s2", index=2, title="tests for invoice_total()", file="tests/test_invoice.py", start_line=40,
        end_line=46, code=BILLING_TEST, highlight_lines=[42],
        narration="Two tests: the rounding edge and an empty invoice.",
        boxes=[
            Box(kind="intent", title="Intent", body="Pin the rounding rule with the case finance reported."),
            Box(kind="better_way", title="Better way", body="This is already the simple way."),
            Box(kind="evidence", title="Evidence",
                body="The first test fails on the old code (11.82) and passes on the new code (11.81)."),
        ]), "Step 2: tests", 1000)
    B.change("files", "tests/test_invoice.py", "", 200, review_status="done", note="test pass")
    B.phase("disprove", "Checking the draft")
    B.change("findings", "f1", "Finding demoted: float rounding", 800, status="demoted", confidence=0.06,
             band="low", demoted_reason="Disproved: `Line.amount` is a `Decimal` from the database "
                                        "(billing/models.py:12), so there are no floats here.",
             evidence=["billing/models.py:12 amount: Decimal"], checks_passed=["Disprove step: type found"])
    B.say("disprove", "Float rounding was a false alarm: amounts are Decimal end to end. Demoted.", delay=900)
    B.change("steps", "s1", "", 200, status="checked")
    B.change("steps", "s2", "", 200, status="checked")
    B.phase("verdict", "Verdict")
    B.ev("set", "pr.goals", [goal.model_copy(update={
        "status": "achieved", "reason": "The reported case now gives 11.81, matching finance."})], "Goal met", 400)
    B.ev("set", "coverage", Coverage(
        logic_lines_done=4, logic_lines_total=4, logic_files_done=1, logic_files_total=1,
        rows=[CoverageRow(kind="Core logic", files_done=1, files_total=1, lines_done=4, lines_total=4,
                          how="walked and checked"),
              CoverageRow(kind="Tests", files_done=1, files_total=1, lines_done=7, lines_total=7,
                          how="checked against the logic"),
              CoverageRow(kind="Untouched context", files_done=2, files_total=2, lines_done=18, lines_total=18,
                          how="2 units read")],
        context_units=2, context_lines=18), "Coverage: 100%", 400)
    B.ev("set", "scores", Scores(
        implementation=Score(value=94, confidence=0.9, summary="1 of 10 checks failed",
                             checks=[Check(id="rounding_rule", text="Rounding matches the stated rule", passed=True,
                                           weight=10, evidence="billing/invoice.py:34"),
                                     Check(id="edge_tested", text="Rounding edge has a test", passed=True,
                                           weight=6, evidence="tests/test_invoice.py:40"),
                                     Check(id="callers_ok", text="Callers still get a Decimal", passed=True,
                                           weight=6, evidence="billing/jobs.py:14"),
                                     Check(id="docs_updated", text="Docs mention the new rule", passed=False,
                                           weight=6, evidence="docs/invoices.md unchanged")],
                             deductions=[Deduction(text="Docs still describe the old rounding", points=6)]),
        simplicity=Score(value=95, confidence=0.9, summary="complexity +1 across 1 function · no new dependencies",
                         metrics={"complexity_delta": 1, "functions_touched": 1, "new_dependencies": 0,
                                  "longest_function": "invoice_total()", "longest_function_lines": 6},
                         deductions=[Deduction(text="Rounding mode repeated twice", points=5)])),
        "Scores: implementation 94, simplicity 95", 600)
    B.ev("set", "verdict", Verdict(label="Merge", rule="No shown findings, coverage 100%, goal achieved.",
                                   previous="Pending", change_reason="Walk finished with no findings."),
         "Verdict: Merge", 700)
    B.ev("set", "cost", Cost(usd=0.21, tokens_in=148_000, tokens_out=4_900, cache_read=112_000, seconds=48,
                             by_phase=[PhaseCost(phase="triage", seconds=2),
                                       PhaseCost(phase="walk", usd=0.17, tokens_in=121_000, tokens_out=3_900,
                                                 cache_read=92_000, seconds=38, model=MODEL),
                                       PhaseCost(phase="disprove", usd=0.04, tokens_in=27_000, tokens_out=1_000,
                                                 cache_read=20_000, seconds=8, model=MODEL)]), "Cost $0.21", 300)
    B.run("Review finished", 400, status="done", phase="done", finished_at="2026-12-19T15:12:49Z")
    B.say("done", "Done in 48 s for $0.21. Nothing to fix. Safe to merge.", delay=700)
    B.normalise(BILLING_TARGET_MS)
    return {"initial": initial.model_dump(mode="json"),
            "events": [e.model_dump(mode="json", exclude={"seq"}) for e in B.events]}


# --------------------------------------------------------------------------


def build_all(repo_path: str | None = None) -> dict[str, dict]:
    with tempfile.TemporaryDirectory() as tmp:
        repo = Repo(repo_path or str(Path(tmp) / "acme-docs-api"))
        out = {"acme_docs_api_412.json": build_412(repo), "acme_billing_77.json": build_billing_77()}
    for name, data in out.items():
        state = reduce_events(data["initial"], data["events"])
        ReviewState.model_validate(state)
        text = json.dumps(data)
        assert "\u2014" not in text, f"em dash in {name}"
    return out


def main() -> None:
    check = "--check" in sys.argv
    out = build_all()
    FIXTURES.mkdir(parents=True, exist_ok=True)
    for name, data in out.items():
        path = FIXTURES / name
        text = json.dumps(data, indent=1, ensure_ascii=False) + "\n"
        total = sum(e["delay_ms"] for e in data["events"]) / 1000
        if check:
            same = path.exists() and path.read_text(encoding="utf-8") == text
            print(f"{name}: {'up to date' if same else 'DIFFERS'}")
        else:
            path.write_text(text, encoding="utf-8")
            print(f"{name}: {len(data['events'])} events, replay {total:.1f} s")


if __name__ == "__main__":
    main()
