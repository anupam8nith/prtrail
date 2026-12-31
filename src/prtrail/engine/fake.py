"""A scripted stand-in for ``anthropic.Anthropic`` so the engine runs without a key.

``FakeClient(responder)`` answers each request by calling
``responder(params, n)`` with the request parameters and the call number; the
responder returns a ``FakeMessage`` (build one with ``tool_call`` /
``text_reply``) or raises an exception to simulate errors. ``FakeClient.script``
replays a fixed list instead.
"""

from __future__ import annotations

import itertools
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Optional, Union

_ids = itertools.count(1)


@dataclass
class FakeBlock:
    type: str
    text: str = ""
    thinking: str = ""
    id: str = ""
    name: str = ""
    input: Any = None


@dataclass
class FakeUsage:
    input_tokens: int = 1200
    output_tokens: int = 300
    cache_read_input_tokens: int = 0
    cache_creation_input_tokens: int = 0


@dataclass
class FakeMessage:
    content: list[FakeBlock]
    stop_reason: str = "end_turn"
    usage: FakeUsage = field(default_factory=FakeUsage)
    model: str = ""


def tool_call(name: str, args: dict, *, thinking: str = "", usage: Optional[FakeUsage] = None) -> FakeMessage:
    blocks = []
    if thinking:
        blocks.append(FakeBlock(type="thinking", thinking=thinking))
    blocks.append(FakeBlock(type="tool_use", id=f"toolu_{next(_ids)}", name=name, input=args))
    return FakeMessage(content=blocks, stop_reason="tool_use", usage=usage or FakeUsage())


def tool_calls(calls: Iterable[tuple[str, dict]]) -> FakeMessage:
    return FakeMessage(content=[FakeBlock(type="tool_use", id=f"toolu_{next(_ids)}", name=n, input=a) for n, a in calls],
                       stop_reason="tool_use")


def text_reply(text: str) -> FakeMessage:
    return FakeMessage(content=[FakeBlock(type="text", text=text)], stop_reason="end_turn")


class FakeRateLimit(Exception):
    status_code = 429

    def __init__(self, msg: str = "rate limited") -> None:
        super().__init__(msg)


class _Stream:
    def __init__(self, msg: FakeMessage) -> None:
        self._msg = msg

    def __enter__(self) -> "_Stream":
        return self

    def __exit__(self, *a: Any) -> None:
        return None

    def __iter__(self):
        return iter(())

    def get_final_message(self) -> FakeMessage:
        return self._msg


class _Messages:
    def __init__(self, client: "FakeClient", beta: bool) -> None:
        self._client = client
        self._beta = beta

    def stream(self, **params: Any) -> _Stream:
        return _Stream(self._client._respond(params, self._beta))

    def create(self, **params: Any) -> FakeMessage:
        return self._client._respond(params, self._beta)


class _Beta:
    def __init__(self, client: "FakeClient") -> None:
        self.messages = _Messages(client, True)


Responder = Callable[[dict, int], Union[FakeMessage, BaseException]]


class FakeClient:
    def __init__(self, responder: Responder) -> None:
        self._responder = responder
        self.requests: list[dict] = []
        self.messages = _Messages(self, False)
        self.beta = _Beta(self)

    @classmethod
    def script(cls, replies: list[Union[FakeMessage, BaseException]]) -> "FakeClient":
        it = iter(replies)

        def responder(params: dict, n: int) -> Union[FakeMessage, BaseException]:
            try:
                return next(it)
            except StopIteration:
                return text_reply("(script exhausted)")
        return cls(responder)

    def with_options(self, **kw: Any) -> "FakeClient":
        return self

    def _respond(self, params: dict, beta: bool) -> FakeMessage:
        self.requests.append(dict(params, _beta=beta))
        out = self._responder(params, len(self.requests))
        if isinstance(out, BaseException):
            raise out
        if not out.model:
            out.model = params.get("model", "")
        return out


def output_tool_name(params: dict) -> str:
    """Name of the structured-output tool in a request (the one that is not a read tool)."""
    for t in params.get("tools", []):
        if t.get("name") not in ("read_file", "grep", "list_files", "find_symbol"):
            return t["name"]
    return ""


def last_user_has_tool_result(params: dict) -> bool:
    msgs = params.get("messages", [])
    if not msgs:
        return False
    c = msgs[-1].get("content")
    return isinstance(c, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in c)


def prompt_text(params: dict) -> str:
    parts = []
    for m in params.get("messages", []):
        c = m.get("content")
        if isinstance(c, str):
            parts.append(c)
        elif isinstance(c, list):
            for b in c:
                if isinstance(b, dict) and b.get("type") == "text":
                    parts.append(b.get("text", ""))
    return "\n".join(parts)


# --------------------------------------------------------------------------
# A tiny sample repository and a scripted reviewer, for tests and offline demos
# --------------------------------------------------------------------------

SAMPLE_BASE = {
    "app/__init__.py": "",
    "app/main.py": 'from fastapi import FastAPI\nfrom app.routes import documents\n\napp = FastAPI()\napp.include_router(documents.router, prefix="/v1")\n',
    "app/models.py": ('from pydantic import BaseModel, HttpUrl, Field\n\n\nclass DocumentIn(BaseModel):\n'
                      '    filename: str\n    content_url: HttpUrl\n    priority: str = "normal"\n'
                      '    tags: list[str] = Field(default_factory=list)\n'),
    "app/routes/__init__.py": "",
    "app/routes/documents.py": ('from fastapi import APIRouter, Depends\nfrom app.models import DocumentIn\nfrom app.services import jobs\n\n'
                                'router = APIRouter(prefix="/documents")\n\n\ndef get_db():\n    return None\n\n\n'
                                '@router.post("")\ndef create_document(doc: DocumentIn, db=Depends(get_db)):\n'
                                '    text = extract_inline(doc)\n    return {"text": text}\n\n\n'
                                'def extract_inline(doc):\n    return "x"\n'),
    "app/services/__init__.py": "",
    "app/services/jobs.py": "from app import events\n\n\ndef create_job(doc):\n    return {\"id\": 1}\n",
    "app/events.py": "def publish(topic, payload):\n    pass\n",
    "app/workers/__init__.py": "",
    "app/workers/extract.py": ('class ExtractionWorker:\n    topic = "job.created"\n\n    def handle(self, event):\n'
                               '        doc = self.load(event)\n        return doc\n\n    def load(self, event):\n        return event\n'),
    "config/queue.yaml": "queue:\n  delivery: at_least_once\n  max_retries: 3\n",
    "tests/test_jobs.py": "def test_nothing():\n    assert True\n",
}

SAMPLE_HEAD = {
    "app/routes/documents.py": ('from fastapi import APIRouter, Depends\nfrom app.models import DocumentIn\nfrom app.services import jobs\n\n'
                                'router = APIRouter(prefix="/documents")\n\n\ndef get_db():\n    return None\n\n\n'
                                '@router.post("", status_code=202)\ndef create_document(doc: DocumentIn, db=Depends(get_db)):\n'
                                '    job = jobs.create_job(doc)\n    return {"job_id": job["id"], "status": "queued"}\n'),
    "app/services/jobs.py": ('from app import events\nfrom app.db import db\n\n\ndef create_job(doc):\n'
                             '    with db.transaction():\n        job = {"id": 1, "doc": doc}\n'
                             '        events.publish("job.created", job["id"])\n    return job\n'),
    "app/db.py": "class DB:\n    def transaction(self):\n        return self\n\n\ndb = DB()\n",
    "app/workers/extract.py": ('class ExtractionWorker:\n    topic = "job.created"\n\n    def handle(self, event):\n'
                               '        doc = self.load(event)\n        self.extract(doc)\n        return doc\n\n'
                               '    def load(self, event):\n        return event\n\n'
                               '    def extract(self, doc):\n        return len(str(doc))\n'),
    "app/unused.py": "def orphan(x):\n    return x * 2\n",
    "config/queue.yaml": "queue:\n  delivery: at_least_once\n  max_retries: 5\n",
    "tests/test_jobs.py": ("from app.services.jobs import create_job\n\n\ndef test_create_job():\n"
                           "    assert create_job({})[\"id\"] == 1\n"),
}


def make_sample_repo(path: str, *, extra_base: Optional[dict] = None,
                     extra_head: Optional[dict] = None) -> tuple[str, str]:
    """Create a git repo with branches main and feature; returns (base_sha, head_sha).

    ``extra_base`` and ``extra_head`` add or change files in the base and head commits (for tests).
    """
    import os
    import subprocess
    from pathlib import Path

    from ..procutil import TEXT

    root = Path(path)
    root.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ, GIT_AUTHOR_NAME="Test", GIT_AUTHOR_EMAIL="t@example.com", GIT_COMMITTER_NAME="Test",
               GIT_COMMITTER_EMAIL="t@example.com", GIT_AUTHOR_DATE="2026-12-01T10:00:00Z",
               GIT_COMMITTER_DATE="2026-12-01T10:00:00Z")

    def git(*args: str) -> str:
        return subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "core.autocrlf=false", *args],
                              cwd=root, env=env, check=True, capture_output=True, **TEXT).stdout.strip()

    def write(files: dict) -> None:
        for rel, text in files.items():
            p = root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text, encoding="utf-8", newline="\n")

    git("init", "-q", "-b", "main")
    write({**SAMPLE_BASE, **(extra_base or {})})
    git("add", "-A")
    git("commit", "-qm", "Initial docs API")
    base = git("rev-parse", "HEAD")
    git("checkout", "-qb", "feature")
    write({**SAMPLE_HEAD, **(extra_head or {})})
    git("add", "-A")
    git("commit", "-qm", "Process documents asynchronously\n\nGoal: uploads return at once with a job id\n- Goal: a worker extracts text in the background")
    head = git("rev-parse", "HEAD")
    git("checkout", "-q", "main")
    return base, head


def fix_check_reply(text: str, usage: Optional[FakeUsage] = None) -> FakeMessage:
    """Scripted answer to a re-review's fix check: still open when the quoted code is still in the new code."""
    import re

    q = re.search(r"Quoted code then:\n```\n(.*?)\n```", text, re.S)
    new = re.search(r"Code around the same place at the new head \((.+?)\):\n```\n(.*?)\n```", text, re.S)
    quote = (q.group(1) if q else "").strip()
    body = "\n".join(re.sub(r"^[> ]?\s*\d+ \| ?", "", ln) for ln in (new.group(2) if new else "").splitlines())
    if quote and all(ln.strip() in body for ln in quote.splitlines() if ln.strip()):
        return tool_call("report_fix_check", {"status": "still_open", "quote": quote,
                                              "reason": "The quoted code is still there and still runs on the same path.",
                                              "evidence": []}, usage=usage)
    where = new.group(1) if new else "the file"
    return tool_call("report_fix_check", {"status": "fixed", "quote": "",
                                          "reason": f"The quoted code is gone from {where} and nothing else does the same.",
                                          "evidence": []}, usage=usage)


def sample_reviewer(*, flag: str = "events.publish", disprove: str = "real", rate_limit_on: tuple[int, ...] = ()) -> Responder:
    """A scripted reviewer: reads the step's code once, then reports a finding on any line containing ``flag``."""
    import re

    def responder(params: dict, n: int) -> Union[FakeMessage, BaseException]:
        if n in rate_limit_on:
            return FakeRateLimit()
        name = output_tool_name(params)
        text = prompt_text(params)
        if name == "report_step":
            step = text.split("## Step")[-1]
            m = re.search(r"Code at the head commit, (\S+) lines (\d+) to (\d+)", step)
            if m and not last_user_has_tool_result(params):
                return tool_call("read_file", {"path": m.group(1), "start": int(m.group(2)), "end": int(m.group(3))},
                                 thinking="Reading the whole unit before judging it.")
            findings, question = [], None
            for line in step.splitlines():
                mm = re.match(r"^[> ]\s*\d+ \| (.*)$", line)
                if mm and flag in mm.group(1):
                    findings.append({"title": "Event published before commit", "severity": "high", "area": "reliability",
                                     "quote": mm.group(1).strip(), "chain": "publish runs inside the transaction, so a fast "
                                     "worker reads a job that is not committed yet",
                                     "disprove_by": "publish() deferring until after commit",
                                     "better_way": "Move the publish below the with block."})
                    question = {"text": "Should a failed extraction be retried?", "why": "Changes the severity of the "
                                "redelivery risk; not in the PR text.", "options": ["Yes", "No"],
                                "assumption": "Retries are intended.", "affects": [0]}
                    break
            return tool_call("report_step", {"intent": "Hand the work to the next step.", "narration": "Checked the step.",
                                             "findings": findings, "question": question, "carry": "job dict with id"})
        if name == "report_review":
            ids = re.findall(r"^### (s\d+):", text, re.M)
            return tool_call("report_review", {"steps": [{"step_id": i, "intent": "Does its part.", "narration": "Fine.",
                                                          "findings": []} for i in ids], "question": None})
        if name == "report_verdict":
            return tool_call("report_verdict", {"verdict": disprove, "reason": "Traced the chain in the code.",
                                                "evidence": ["app/services/jobs.py:8"], "searched": ["app/events.py"]})
        if name == "report_whole_picture":
            return tool_call("report_whole_picture", {"summary": "The async path works but publishes too early.",
                                                      "goals": [{"id": "g1", "status": "achieved", "reason": "app/routes/documents.py:14"},
                                                                {"id": "g2", "status": "partly", "reason": "finding f1"}],
                                                      "findings": []})
        if name == "report_story":
            return tool_call("report_story", {"headline": "Uploads no longer wait for extraction", "before": "Waited.",
                                              "after": "Returns a job.", "example": "POST /v1/documents -> 202",
                                              "watch": "Publishing before commit."})
        if name == "report_checks":
            return tool_call("report_checks", {"checks": [
                {"id": "side_effects_after_commit", "answer": "no", "evidence": "app/services/jobs.py:8", "finding_id": "f1"},
                {"id": "logic_correct", "answer": "yes", "evidence": "app/services/jobs.py:5"},
                {"id": "retries_safe", "answer": "no", "evidence": "no line given"},
                {"id": "no_duplication", "answer": "yes", "evidence": "app/services/jobs.py:5"}]})
        if name == "report_rebut":
            return tool_call("report_rebut", {"code_supports_reason": "deferred" in text, "reason": "Checked publish().",
                                              "evidence": ["app/events.py:1"]})
        if name == "report_answer":
            return tool_call("report_answer", {"answer": "Because publish runs inside the transaction.",
                                               "evidence": ["app/services/jobs.py:8"]})
        if name == "report_fix_check":
            return fix_check_reply(text)
        return text_reply("unknown request")
    return responder
