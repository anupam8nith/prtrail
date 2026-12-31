"""Create the sample repository acme/docs-api used by prtrail's demo and tests.

The repo is a small FastAPI service. ``main`` uploads documents synchronously:
POST /documents extracts the text inline before it answers. The branch
``feature/async-extraction`` is pull request #412: the route answers 202 with a
job, and a background worker does the extraction. The PR has three real bugs
that the recorded review in ``src/prtrail/fixtures/acme_docs_api_412.json``
finds:

* ``services/jobs.py:58``   the event is published inside the db transaction
* ``workers/extract.py:22`` no idempotency check on a redelivered event
* ``workers/extract.py:47`` status is set to done before ``storage.save()``

Commits use a fixed author and date, so the SHAs are the same on every machine.

Usage::

    python examples/make_acme_repo.py [path]      # default /tmp/acme-docs-api

Prints a JSON line with the base and head SHAs.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

DEFAULT_PATH = "/tmp/acme-docs-api"
FEATURE_BRANCH = "feature/async-extraction"
AUTHOR_NAME = "Priya Shah"
AUTHOR_EMAIL = "priya@acme.example"

# --------------------------------------------------------------------------
# Files on main
# --------------------------------------------------------------------------

README = """\
# acme/docs-api

Stores uploaded documents and extracts their text for search.

    uvicorn app:app --reload

Run the tests with `pytest`.
"""

PYPROJECT = """\
[tool.poetry]
name = "docs-api"
version = "1.8.0"
description = "Document upload and text extraction service"
authors = ["Acme Platform Team <platform@acme.example>"]

[tool.poetry.dependencies]
python = "^3.11"
fastapi = "^0.115"
pydantic = "^2.9"
pyyaml = "^6.0"

[tool.poetry.group.dev.dependencies]
pytest = "^8.3"
httpx = "^0.27"
"""

APP = """\
\"\"\"FastAPI application for the docs API.\"\"\"

from fastapi import FastAPI

from routes import router

app = FastAPI(title="docs-api", version="1.8.0")
app.include_router(router)
"""

AUTH = """\
\"\"\"Request authentication.\"\"\"

from types import SimpleNamespace

from fastapi import HTTPException, Request

import db


def require_user(request: Request) -> SimpleNamespace:
    \"\"\"Resolve the bearer token to a user and keep it on request.state.\"\"\"
    header = request.headers.get("authorization", "")
    token = header.removeprefix("Bearer ").strip()
    user = db.users.by_token(token) if token else None
    if user is None:
        raise HTTPException(status_code=401, detail="sign in required")
    request.state.user = user
    return user
"""

DB = """\
\"\"\"Tiny data access layer.

Production runs on Postgres behind this same interface. Tests and local runs
use the in-memory tables below.
\"\"\"

from __future__ import annotations

import uuid
from contextlib import contextmanager
from types import SimpleNamespace


class Table:
    def __init__(self, name: str) -> None:
        self.name = name
        self.rows: dict[str, dict] = {}

    def insert(self, row: dict) -> str:
        \"\"\"Insert a row and return its id.\"\"\"
        row_id = row.get("id") or uuid.uuid4().hex[:8]
        self.rows[row_id] = {**row, "id": row_id}
        return row_id

    def get(self, row_id: str) -> SimpleNamespace | None:
        row = self.rows.get(row_id)
        return SimpleNamespace(**row) if row else None

    def update(self, row_id: str, **fields) -> None:
        self.rows[row_id].update(fields)

    def where(self, **fields) -> list[SimpleNamespace]:
        return [
            SimpleNamespace(**row)
            for row in self.rows.values()
            if all(row.get(k) == v for k, v in fields.items())
        ]


class Users(Table):
    def by_token(self, token: str) -> SimpleNamespace | None:
        found = self.where(token=token)
        return found[0] if found else None


@contextmanager
def transaction():
    \"\"\"Commit on exit, roll back on error.\"\"\"
    yield


documents = Table("documents")
jobs = Table("jobs")
users = Users("users")
"""

EVENTS = """\
\"\"\"Publish events to the job queue (see config/queue.yaml).\"\"\"

from __future__ import annotations

import json

_published: list[tuple[str, str]] = []


def publish(topic: str, payload: str) -> None:
    \"\"\"Send one event. The broker delivers it to every consumer of topic.\"\"\"
    _published.append((topic, json.dumps(payload)))
"""

STORAGE = """\
\"\"\"Blob storage for extracted text.\"\"\"

from __future__ import annotations

_blobs: dict[str, str] = {}


def save(key: str, body: str) -> None:
    \"\"\"Write body under key. Raises OSError if the store is unavailable.\"\"\"
    _blobs[key] = body


def load(key: str) -> str | None:
    return _blobs.get(key)
"""

EXTRACTION = """\
\"\"\"Text extraction for uploaded documents.\"\"\"

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class Text:
    body: str
    pages: int


def extract_text(content_url: str) -> Text:
    \"\"\"Download the document and pull out its text.

    Slow for large files: about 0.4 s per page for scanned PDFs.
    \"\"\"
    body = f"text of {content_url}"
    return Text(body=body, pages=max(1, len(body) // 40))
"""

MODELS_INIT = '"""Request and response models."""\n'
SERVICES_INIT = '"""Business logic."""\n'

MODELS_DOCUMENT_MAIN = """\
\"\"\"Request and response models for documents.\"\"\"

from pydantic import BaseModel, HttpUrl


class DocumentIn(BaseModel):
    \"\"\"Body of POST /documents.\"\"\"

    filename: str
    content_url: HttpUrl


class DocumentOut(BaseModel):
    id: str
    filename: str
    status: str
    pages: int = 0
"""

ROUTES_INIT_MAIN = """\
\"\"\"HTTP routes for the docs API.

Every route hangs off one router, so the auth dependency below applies to
all of them, including routes added later. Handlers read request.state.user.
\"\"\"

from fastapi import APIRouter, Depends

from auth import require_user

router = APIRouter(
    dependencies=[Depends(require_user)],
)

from routes import documents  # noqa: E402,F401  registers the routes
"""

ROUTES_DOCUMENTS_MAIN = """\
\"\"\"Document upload routes.\"\"\"

from fastapi import HTTPException, Request

import db
from models.document import DocumentIn, DocumentOut
from routes import router
from services.extraction import extract_text


@router.post("/documents", status_code=201, response_model=DocumentOut)
def create_document(body: DocumentIn, request: Request) -> DocumentOut:
    \"\"\"Store the document and extract its text before answering.\"\"\"
    user = request.state.user
    doc_id = db.documents.insert(
        {"filename": body.filename, "owner_id": user.id, "status": "extracting"}
    )
    text = extract_text(str(body.content_url))
    db.documents.update(doc_id, status="done", pages=text.pages)
    return DocumentOut(id=doc_id, filename=body.filename, status="done", pages=text.pages)


@router.get("/documents/{doc_id}", response_model=DocumentOut)
def get_document(doc_id: str, request: Request) -> DocumentOut:
    doc = db.documents.get(doc_id)
    if doc is None or doc.owner_id != request.state.user.id:
        raise HTTPException(status_code=404, detail="document not found")
    return DocumentOut(id=doc.id, filename=doc.filename, status=doc.status, pages=doc.pages)
"""

BILLING_MAIN = """\
\"\"\"Usage billing, legacy module.

Pages extracted are billed per owner. The invoice helpers at the bottom
predate the current billing service and are kept for the monthly export.
\"\"\"

from __future__ import annotations

from collections import defaultdict

import db

PRICE_PER_PAGE_CENTS = 2
_usage: dict[str, int] = defaultdict(int)


def nightly_reconcile() -> dict[str, int]:
    \"\"\"Bill every document whose extraction finished since the last run.

    Runs from cron at 02:00 UTC. A document counts once its status is done.
    \"\"\"
    billed: dict[str, int] = defaultdict(int)
    for doc in db.documents.where(status="done"):
        if getattr(doc, "billed", False):
            continue
        billed[doc.owner_id] += doc.pages * PRICE_PER_PAGE_CENTS
        db.documents.update(doc.id, billed=True)
    return dict(billed)


def usage_for(owner_id: str) -> int:
    return _usage[owner_id]


# --------------------------------------------------------------------------
# Legacy invoice export, used by the monthly finance job.
# --------------------------------------------------------------------------


def _legacy_invoice_lines(owner_id: str, totals: dict[str, int]) -> list[str]:
    lines = []
    for doc_owner, cents in sorted(totals.items()):
        if doc_owner != owner_id:
            continue
        dollars = cents / 100
        lines.append(f"{doc_owner},pages,{cents // PRICE_PER_PAGE_CENTS}")
        lines.append(f"{doc_owner},amount,{dollars:.2f}")
    return lines


def legacy_invoice_csv(owner_id: str, totals: dict[str, int]) -> str:
    header = "owner,field,value"
    body = _legacy_invoice_lines(owner_id, totals)
    return "\\n".join([header, *body])
"""

MIGRATION_0041 = """\
\"\"\"Create documents and jobs tables.

Revision: 0041
Revises: 0040
\"\"\"

revision = "0041"
down_revision = "0040"


def upgrade(op):
    op.create_table(
        "documents",
        ("id", "text", "primary key"),
        ("filename", "text", "not null"),
        ("owner_id", "text", "not null"),
        ("status", "text", "not null"),
        ("pages", "integer", "default 0"),
    )
    op.create_table(
        "jobs",
        ("id", "text", "primary key"),
        ("kind", "text", "not null"),
        ("status", "text", "not null"),
    )


def downgrade(op):
    op.drop_table("jobs")
    op.drop_table("documents")
"""

TESTS_DOCUMENTS_MAIN = """\
from fastapi.testclient import TestClient

import db
from app import app

client = TestClient(app)
db.users.insert({"id": "u1", "token": "t1"})
AUTH = {"authorization": "Bearer t1"}


def test_upload_extracts_text():
    resp = client.post(
        "/documents",
        json={"filename": "a.pdf", "content_url": "https://files.acme.example/a.pdf"},
        headers=AUTH,
    )
    assert resp.status_code == 201
    assert resp.json()["status"] == "done"


def test_upload_requires_sign_in():
    resp = client.post("/documents", json={"filename": "a.pdf", "content_url": "https://x.example/a"})
    assert resp.status_code == 401
"""

# --------------------------------------------------------------------------
# Files changed on feature/async-extraction (PR #412)
# --------------------------------------------------------------------------

MODELS_DOCUMENT_FEATURE = """\
\"\"\"Request and response models for documents.\"\"\"

from pydantic import BaseModel, HttpUrl


class DocumentIn(BaseModel):
    \"\"\"Body of POST /documents.\"\"\"

    filename: str
    content_url: HttpUrl
    priority: str = "normal"


class DocumentOut(BaseModel):
    id: str
    filename: str
    status: str
    pages: int = 0
"""

ROUTES_INIT_FEATURE = ROUTES_INIT_MAIN.replace(
    "from routes import documents  # noqa", "from routes import documents, jobs  # noqa"
)

ROUTES_DOCUMENTS_FEATURE = """\
\"\"\"Document upload routes.

Uploading no longer waits for text extraction. The route stores the
document, queues a job and answers 202 straight away. Clients poll
GET /jobs/{job_id} until the job is done.
\"\"\"

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

import db
from models.document import DocumentIn, DocumentOut
from routes import router
from services.jobs import create_job


@router.post("/documents", status_code=202)
def create_document(body: DocumentIn, request: Request) -> JSONResponse:
    \"\"\"Queue the document for extraction and answer at once.

    Large scanned PDFs used to hold the request open for up to 90 seconds
    and often timed out at the load balancer.
    \"\"\"
    user = request.state.user
    job = create_job(body, user_id=user.id)
    return JSONResponse(
        status_code=202,
        content={"job_id": job.id, "status": job.status},
    )


@router.get("/documents/{doc_id}", response_model=DocumentOut)
def get_document(doc_id: str, request: Request) -> DocumentOut:
    doc = db.documents.get(doc_id)
    if doc is None or doc.owner_id != request.state.user.id:
        raise HTTPException(status_code=404, detail="document not found")
    return DocumentOut(id=doc.id, filename=doc.filename, status=doc.status, pages=doc.pages)
"""

ROUTES_JOBS = """\
\"\"\"Job status route, polled by clients after an upload.\"\"\"

from fastapi import HTTPException, Request

import db
from routes import router


@router.get("/jobs/{job_id}")
def get_job(job_id: str, request: Request) -> dict:
    \"\"\"Say where a document is: queued, running, done or failed.\"\"\"
    job = db.jobs.get(job_id)
    doc = db.documents.get(job.document_id) if job else None
    if doc is None or doc.owner_id != request.state.user.id:
        raise HTTPException(status_code=404, detail="job not found")
    body = {"job_id": job.id, "status": job.status}
    if job.status == "done":
        body["pages"] = doc.pages
    return body
"""

SERVICES_JOBS = """\
\"\"\"Jobs for background document extraction.

A job follows one document through the extraction worker. The upload route
creates it, workers/extract.py picks it up from the queue, and
GET /jobs/{job_id} reports its status to the client.
\"\"\"

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone

import db
import events
from models.document import DocumentIn

PRIORITIES = ("low", "normal", "high")

QUEUED = "queued"
RUNNING = "running"
DONE = "done"
FAILED = "failed"


@dataclass
class Job:
    id: str
    document_id: str
    status: str
    priority: str = "normal"
    attempts: int = 0
    kind: str = "extract"
    error: str = ""
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


def new_job_id() -> str:
    return "j_" + uuid.uuid4().hex[:4]


def create_job(doc_in: DocumentIn, user_id: str) -> Job:
    \"\"\"Store the document and queue it for extraction.\"\"\"
    if doc_in.priority not in PRIORITIES:
        raise ValueError(f"unknown priority {doc_in.priority!r}")
    doc = {
        "filename": doc_in.filename,
        "content_url": str(doc_in.content_url),
        "owner_id": user_id,
        "status": QUEUED,
        "pages": 0,
    }
    with db.transaction():
        doc_id = db.documents.insert(doc)
        job = Job(id=new_job_id(), document_id=doc_id,
                  status=QUEUED, priority=doc_in.priority)
        db.jobs.insert(vars(job))
        events.publish("job.created", job.id)
    return job


def mark_failed(job_id: str, reason: str) -> None:
    db.jobs.update(job_id, status=FAILED, error=reason)
"""

WORKERS_INIT = '"""Background workers."""\n'

WORKERS_EXTRACT = """\
\"\"\"Background worker that extracts text from queued documents.

Consumes job.created events (config/queue.yaml) and stores the text.
\"\"\"

from __future__ import annotations

import db
import storage
from services import billing_legacy
from services.extraction import extract_text
from services.jobs import DONE, RUNNING, mark_failed


class ExtractionWorker:
    topic = "job.created"

    def handle(self, event):
        \"\"\"Called for every delivery of a job.created event.\"\"\"
        job = db.jobs.get(event.job_id)
        doc = self.load(job.document_id)
        text = self.extract(doc)
        self.finish(job, doc, text)

    def load(self, document_id):
        return db.documents.get(document_id)

    def extract(self, doc):
        job_id = self.current_job_id(doc)
        db.jobs.update(job_id, status=RUNNING)
        return extract_text(doc.content_url)

    def current_job_id(self, doc):
        return db.jobs.where(document_id=doc.id)[0].id

    def run(self, queue):
        for event in queue.consume(self.topic):
            try:
                self.handle(event)
            except Exception as exc:
                mark_failed(event.job_id, str(exc))
                # nack hands the event back to the queue for another try.
                queue.nack(event)

    def finish(self, job, doc, text):
        \"\"\"Record the result and bill the pages.\"\"\"
        db.jobs.update(job.id, status=DONE)
        db.documents.update(doc.id, status=DONE, pages=text.pages)
        storage.save(f"text/{doc.id}.txt", text.body)
        billing_legacy.record_usage(doc.owner_id, text.pages)
"""

BILLING_FEATURE = """\
\"\"\"Usage billing, legacy module.

Pages extracted are billed per owner. The invoice helpers at the bottom
predate the current billing service and are kept for the monthly export.
\"\"\"

from __future__ import annotations

from collections import defaultdict

import db

PRICE_PER_PAGE_CENTS = 2
_usage: dict[str, int] = defaultdict(int)


def nightly_reconcile() -> dict[str, int]:
    \"\"\"Bill every document whose extraction finished since the last run.

    Runs from cron at 02:00 UTC. A document counts once its status is done.
    \"\"\"
    billed: dict[str, int] = defaultdict(int)
    for doc in db.documents.where(status="done"):
        if getattr(doc, "billed", False):
            continue
        billed[doc.owner_id] += doc.pages * PRICE_PER_PAGE_CENTS
        db.documents.update(doc.id, billed=True)
    return dict(billed)


def record_usage(owner_id: str, pages: int) -> None:
    \"\"\"Count pages as soon as the worker finishes a document.\"\"\"
    _usage[owner_id] += pages * PRICE_PER_PAGE_CENTS


def usage_for(owner_id: str) -> int:
    return _usage[owner_id]


# --------------------------------------------------------------------------
# Legacy invoice export, used by the monthly finance job.
# --------------------------------------------------------------------------


def _legacy_invoice_lines(owner_id: str, totals: dict[str, int]) -> list[str]:
    lines = []
    for doc_owner, cents in sorted(totals.items()):
        if doc_owner != owner_id:
            continue
        live = usage_for(doc_owner)
        if live and live != cents:
            # live usage is newer than the nightly total
            cents = max(cents, live)
        dollars = cents / 100
        lines.append(f"{doc_owner},pages,{cents // PRICE_PER_PAGE_CENTS}")
        lines.append(f"{doc_owner},amount,{dollars:.2f}")
        lines.append(f"{doc_owner},source,{'live' if live >= cents else 'nightly'}")
        lines.append(f"{doc_owner},reconciled,{str(bool(live)).lower()}")
    return lines


def legacy_invoice_csv(owner_id: str, totals: dict[str, int]) -> str:
    header = "owner,field,value"
    body = _legacy_invoice_lines(owner_id, totals)
    body.append(f"{owner_id},currency,USD")
    return "\\n".join([header, *body])
"""

MIGRATION_0042 = """\
\"\"\"Link jobs to documents for background extraction.

Revision: 0042
Revises: 0041
\"\"\"

revision = "0042"
down_revision = "0041"


def upgrade(op):
    op.add_column("jobs", "document_id", "text", nullable=True)
    op.add_column("jobs", "priority", "text", nullable=False, server_default="'normal'")
    op.add_column("jobs", "attempts", "integer", nullable=False, server_default="0")
    op.add_column("jobs", "error", "text", nullable=True)
    op.create_index("ix_jobs_document_id", "jobs", ["document_id"])


def downgrade(op):
    op.drop_index("ix_jobs_document_id")
    op.drop_column("jobs", "error")
    op.drop_column("jobs", "attempts")
    op.drop_column("jobs", "priority")
    op.drop_column("jobs", "document_id")
"""

QUEUE_YAML = """\
# Queue settings for background jobs.
# Read by events.publish() and the worker runner.
broker: redis://queue:6379/0
delivery: at-least-once
topics:
  job.created:
    consumer: workers.extract.ExtractionWorker
    visibility_timeout_s: 120
    max_retries: 3
    dead_letter: job.failed
"""

TESTS_DOCUMENTS_FEATURE = TESTS_DOCUMENTS_MAIN.replace(
    """def test_upload_extracts_text():
    resp = client.post(
        "/documents",
        json={"filename": "a.pdf", "content_url": "https://files.acme.example/a.pdf"},
        headers=AUTH,
    )
    assert resp.status_code == 201
    assert resp.json()["status"] == "done"
""",
    """def test_upload_returns_job():
    resp = client.post(
        "/documents",
        json={"filename": "a.pdf", "content_url": "https://files.acme.example/a.pdf"},
        headers=AUTH,
    )
    assert resp.status_code == 202
    assert resp.json()["status"] == "queued"
    assert resp.json()["job_id"].startswith("j_")
""",
)

TESTS_JOBS = """\
from types import SimpleNamespace

import db
import events
import storage
from models.document import DocumentIn
from services.jobs import DONE, QUEUED, create_job
from workers.extract import ExtractionWorker


def _doc_in(**kw):
    base = {"filename": "a.pdf", "content_url": "https://files.acme.example/a.pdf"}
    return DocumentIn(**{**base, **kw})


def test_create_job_queues_and_publishes():
    job = create_job(_doc_in(), user_id="u1")
    assert job.status == QUEUED
    assert ("job.created", f'"{job.id}"') in events._published


def test_worker_marks_job_done_and_saves_text():
    job = create_job(_doc_in(), user_id="u1")
    ExtractionWorker().handle(SimpleNamespace(job_id=job.id))
    assert db.jobs.get(job.id).status == DONE
    assert storage.load(f"text/{job.document_id}.txt")


def test_unknown_priority_is_rejected():
    try:
        create_job(_doc_in(priority="urgent"), user_id="u1")
    except ValueError:
        return
    raise AssertionError("expected ValueError")
"""

# --------------------------------------------------------------------------
# Big and machine-made files: lockfile, generated client, locale strings
# --------------------------------------------------------------------------

LOCK_PACKAGES_MAIN = [
    ("annotated-types", "0.7.0", "Reusable constraint types to use with typing.Annotated"),
    ("anyio", "4.6.0", "High level compatibility layer for multiple asynchronous event loop implementations"),
    ("certifi", "2024.8.30", "Python package for providing Mozilla's CA Bundle."),
    ("fastapi", "0.115.0", "FastAPI framework, high performance, easy to learn, fast to code, ready for production"),
    ("h11", "0.14.0", "A pure-Python, bring-your-own-I/O implementation of HTTP/1.1"),
    ("httpcore", "1.0.6", "A minimal low-level HTTP client."),
    ("httpx", "0.27.2", "The next generation HTTP client."),
    ("idna", "3.10", "Internationalized Domain Names in Applications (IDNA)"),
    ("iniconfig", "2.0.0", "brain-dead simple config-ini parsing"),
    ("packaging", "24.1", "Core utilities for Python packages"),
    ("pluggy", "1.5.0", "plugin and hook calling mechanisms for python"),
    ("pydantic", "2.9.1", "Data validation using Python type hints"),
    ("pydantic-core", "2.23.3", "Core functionality for Pydantic validation and serialization"),
    ("pytest", "8.3.3", "pytest: simple powerful testing with Python"),
    ("pyyaml", "6.0.2", "YAML parser and emitter for Python"),
    ("sniffio", "1.3.1", "Sniff out which async library your code is running under"),
    ("starlette", "0.38.5", "The little ASGI library that shines."),
    ("typing-extensions", "4.12.2", "Backported and Experimental Type Hints for Python 3.8+"),
]

LOCK_BUMPS = {"fastapi": "0.115.4", "starlette": "0.41.2", "pydantic": "2.9.2", "pydantic-core": "2.23.4"}


def lockfile(packages: list[tuple[str, str, str]]) -> str:
    out = ["# This file is automatically @generated by Poetry 1.8.3 and should not be changed by hand.", ""]
    for name, version, desc in packages:
        digest = hashlib.sha256(f"{name}-{version}".encode()).hexdigest()
        digest2 = hashlib.sha256(f"{name}-{version}-sdist".encode()).hexdigest()
        out += [
            "[[package]]",
            f'name = "{name}"',
            f'version = "{version}"',
            f'description = "{desc}"',
            "optional = false",
            'python-versions = ">=3.8"',
            "files = [",
            f'    {{file = "{name.replace("-", "_")}-{version}-py3-none-any.whl", hash = "sha256:{digest}"}},',
            f'    {{file = "{name.replace("-", "_")}-{version}.tar.gz", hash = "sha256:{digest2}"}},',
            "]",
            "",
        ]
    content_hash = hashlib.sha256(
        "".join(f"{n}{v}" for n, v, _ in packages).encode()
    ).hexdigest()
    out += [
        "[metadata]",
        'lock-version = "2.0"',
        'python-versions = "^3.11"',
        f'content-hash = "{content_hash}"',
        "",
    ]
    return "\n".join(out)


def lock_feature_packages() -> list[tuple[str, str, str]]:
    return [(n, LOCK_BUMPS.get(n, v), d) for n, v, d in LOCK_PACKAGES_MAIN]


CLIENT_MODELS_MAIN = [
    ("DocumentIn", [("filename", "str"), ("content_url", "str")]),
    ("DocumentOut", [("id", "str"), ("filename", "str"), ("status", "str"), ("pages", "int")]),
    ("HTTPValidationError", [("detail", "list")]),
]
CLIENT_MODELS_FEATURE = [
    ("DocumentIn", [("filename", "str"), ("content_url", "str"), ("priority", "str")]),
    ("DocumentOut", [("id", "str"), ("filename", "str"), ("status", "str"), ("pages", "int")]),
    ("JobAccepted", [("job_id", "str"), ("status", "str")]),
    ("JobStatus", [("job_id", "str"), ("status", "str"), ("pages", "int")]),
    ("HTTPValidationError", [("detail", "list")]),
]
CLIENT_OPS_MAIN = [
    ("create_document", "post", "/documents", "DocumentIn", "DocumentOut"),
    ("get_document", "get", "/documents/{doc_id}", None, "DocumentOut"),
]
CLIENT_OPS_FEATURE = [
    ("create_document", "post", "/documents", "DocumentIn", "JobAccepted"),
    ("get_document", "get", "/documents/{doc_id}", None, "DocumentOut"),
    ("get_job", "get", "/jobs/{job_id}", None, "JobStatus"),
]


def generated_client(models, ops) -> str:
    out = [
        "# Code generated by openapi-generator 7.9.0. DO NOT EDIT.",
        "# Source: openapi.json (docs-api 1.8.0)",
        "",
        "from __future__ import annotations",
        "",
        "from dataclasses import dataclass",
        "from typing import Any",
        "",
        "import httpx",
        "",
    ]
    for name, fields in models:
        out += ["", "@dataclass", f"class {name}:"]
        out += [f"    {f}: {t}" for f, t in fields]
        out += [
            "",
            "    @classmethod",
            f"    def from_dict(cls, data: dict[str, Any]) -> \"{name}\":",
            "        return cls(**{k: data.get(k) for k in cls.__dataclass_fields__})",
            "",
            "    def to_dict(self) -> dict[str, Any]:",
            "        return {k: getattr(self, k) for k in self.__dataclass_fields__}",
            "",
        ]
    out += [
        "",
        "class DocsApiClient:",
        "    def __init__(self, base_url: str, token: str) -> None:",
        "        self._http = httpx.Client(base_url=base_url, headers={\"authorization\": f\"Bearer {token}\"})",
        "",
    ]
    for op, method, path, body, result in ops:
        params = [p.strip("{}") for p in path.split("/") if p.startswith("{")]
        args = ", ".join(["self"] + [f"{p}: str" for p in params] + ([f"body: {body}"] if body else []))
        url = "f\"" + path + "\"" if params else "\"" + path + "\""
        call = f"self._http.{method}({url}" + (", json=body.to_dict())" if body else ")")
        out += [
            f"    def {op}({args}) -> {result}:",
            f"        resp = {call}",
            "        resp.raise_for_status()",
            f"        return {result}.from_dict(resp.json())",
            "",
        ]
    return "\n".join(out)


LOCALE_SECTIONS = {
    "nav": ["home", "documents", "search", "settings", "billing", "help", "sign_out", "profile", "teams", "api_keys"],
    "upload": ["title", "drop_here", "browse", "success", "failed", "too_large", "unsupported", "retry", "cancel", "progress"],
    "search": ["placeholder", "no_results", "filters", "sort_newest", "sort_oldest", "sort_relevance", "clear", "results_one", "results_many", "loading"],
    "settings": ["title", "language", "timezone", "notifications", "email", "password", "two_factor", "save", "saved", "danger_zone"],
    "billing": ["title", "plan", "usage", "invoices", "download", "card", "update_card", "pages_used", "price_per_page", "next_invoice"],
    "errors": ["generic", "network", "not_found", "forbidden", "sign_in", "rate_limited", "server", "timeout", "validation", "conflict"],
    "doc": ["title", "pages", "status", "owner", "created", "updated", "delete", "rename", "share", "download"],
    "teams": ["title", "invite", "members", "roles", "admin", "viewer", "editor", "remove", "leave", "pending"],
}
LOCALE_TONES = ["", "_short", "_tooltip", "_a11y", "_empty"]


def locale_strings(feature: bool) -> str:
    keys: dict[str, str] = {}
    for section, names in LOCALE_SECTIONS.items():
        for name in names:
            for tone in LOCALE_TONES:
                label = name.replace("_", " ").capitalize()
                if tone == "_tooltip":
                    value = f"{label} for your {section}"
                elif tone == "_a11y":
                    value = f"{label}, {section} section"
                elif tone == "_empty":
                    value = f"No {label.lower()} yet"
                elif tone == "_short":
                    value = label[:12]
                else:
                    value = label
                keys[f"{section}.{name}{tone}"] = value
    for i in range(1, 11):
        keys[f"legal.clause_{i:02d}"] = f"Clause {i} of the document processing terms."
    keys["upload.success"] = "Upload complete. Your text is ready."
    if feature:
        keys["upload.success"] = "Upload received. We're extracting the text now."
        keys["upload.progress"] = "Extracting text"
        keys.update(
            {
                "job.status.queued": "Waiting to start",
                "job.status.running": "Extracting text",
                "job.status.done": "Text ready",
                "job.status.failed": "We couldn't read this file",
                "job.poll_hint": "This page updates on its own.",
                "job.retry": "Try again",
                "job.eta": "Usually under a minute",
                "job.title": "Processing",
            }
        )
    return json.dumps(keys, indent=2, ensure_ascii=False) + "\n"


# --------------------------------------------------------------------------
# Commits
# --------------------------------------------------------------------------

MAIN_TREE: dict[str, str] = {
    "README.md": README,
    "pyproject.toml": PYPROJECT,
    "poetry.lock": lockfile(LOCK_PACKAGES_MAIN),
    "app.py": APP,
    "auth.py": AUTH,
    "db/__init__.py": DB,
    "events/__init__.py": EVENTS,
    "storage/__init__.py": STORAGE,
    "models/__init__.py": MODELS_INIT,
    "models/document.py": MODELS_DOCUMENT_MAIN,
    "routes/__init__.py": ROUTES_INIT_MAIN,
    "routes/documents.py": ROUTES_DOCUMENTS_MAIN,
    "services/__init__.py": SERVICES_INIT,
    "services/extraction.py": EXTRACTION,
    "services/billing_legacy.py": BILLING_MAIN,
    "migrations/0041_documents.py": MIGRATION_0041,
    "tests/test_documents.py": TESTS_DOCUMENTS_MAIN,
    "api_client/generated.py": generated_client(CLIENT_MODELS_MAIN, CLIENT_OPS_MAIN),
    "locales/en.json": locale_strings(feature=False),
}

COMMITS = [
    # (branch, iso date, message, {path: content})
    ("main", "2026-12-01T10:00:00+05:30", "Initial docs API: upload and extract text", MAIN_TREE),
    (
        FEATURE_BRANCH,
        "2026-12-18T11:20:00+05:30",
        "Add job service, jobs migration and queue config",
        {
            "services/jobs.py": SERVICES_JOBS,
            "migrations/0042_jobs.py": MIGRATION_0042,
            "config/queue.yaml": QUEUE_YAML,
            "models/document.py": MODELS_DOCUMENT_FEATURE,
            "poetry.lock": lockfile(lock_feature_packages()),
        },
    ),
    (
        FEATURE_BRANCH,
        "2026-12-18T16:45:00+05:30",
        "Extract text in a background worker and bill on finish",
        {
            "workers/__init__.py": WORKERS_INIT,
            "workers/extract.py": WORKERS_EXTRACT,
            "services/billing_legacy.py": BILLING_FEATURE,
            "tests/test_jobs.py": TESTS_JOBS,
        },
    ),
    (
        FEATURE_BRANCH,
        "2026-12-19T09:10:00+05:30",
        "POST /documents answers 202 with a job; add GET /jobs/{job_id}",
        {
            "routes/__init__.py": ROUTES_INIT_FEATURE,
            "routes/documents.py": ROUTES_DOCUMENTS_FEATURE,
            "routes/jobs.py": ROUTES_JOBS,
            "tests/test_documents.py": TESTS_DOCUMENTS_FEATURE,
            "api_client/generated.py": generated_client(CLIENT_MODELS_FEATURE, CLIENT_OPS_FEATURE),
            "locales/en.json": locale_strings(feature=True),
        },
    ),
]

PR = {
    "repo": "acme/docs-api",
    "number": 412,
    "title": "Extract document text in a background worker",
    "base_ref": "main",
    "head_ref": FEATURE_BRANCH,
    "author": "priya-s",
}


def _git(repo: Path, *args: str, date: str | None = None, strip: bool = True) -> str:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(repo),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_NAME": AUTHOR_NAME,
        "GIT_AUTHOR_EMAIL": AUTHOR_EMAIL,
        "GIT_COMMITTER_NAME": AUTHOR_NAME,
        "GIT_COMMITTER_EMAIL": AUTHOR_EMAIL,
        "TZ": "UTC",
    }
    if date:
        env["GIT_AUTHOR_DATE"] = date
        env["GIT_COMMITTER_DATE"] = date
    cmd = ["git", "-c", "core.hooksPath=" + os.devnull, "-c", "commit.gpgsign=false",
           "-c", "core.autocrlf=false", "-c", "init.defaultBranch=main", *args]
    out = subprocess.run(cmd, cwd=repo, env=env, check=True, capture_output=True, text=True,
                         encoding="utf-8").stdout
    return out.strip() if strip else out


def _write(repo: Path, files: dict[str, str]) -> None:
    for rel, content in files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8", newline="\n")  # same SHAs on Windows
        os.chmod(p, 0o644)


def make_repo(path: str | os.PathLike = DEFAULT_PATH) -> dict[str, str]:
    """Create (or recreate) the sample repo at path. Returns base and head SHAs."""
    repo = Path(path)
    if repo.exists():
        shutil.rmtree(repo)
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    current = "main"
    for branch, date, message, files in COMMITS:
        if branch != current:
            _git(repo, "checkout", "-q", "-b", branch)
            current = branch
        _write(repo, files)
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", message, date=date)
    base = _git(repo, "rev-parse", "main")
    head = _git(repo, "rev-parse", FEATURE_BRANCH)
    return {"path": str(repo), "base_sha": base, "head_sha": head,
            "base_ref": "main", "head_ref": FEATURE_BRANCH}


def head_file(repo: str | os.PathLike, rel: str) -> str:
    """Return a file's text at the head of the feature branch."""
    return _git(Path(repo), "show", f"{FEATURE_BRANCH}:{rel}", strip=False)


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_PATH
    print(json.dumps(make_repo(target)))
