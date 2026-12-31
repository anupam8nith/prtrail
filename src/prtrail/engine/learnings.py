"""What the user taught prtrail, kept in ``.prtrail/learnings.toml`` so a team can commit it.

Three kinds of entry, each an array of tables:

    [[rules]]        # Teach rules: "We use Celery retries; don't flag missing retry loops"
    id = "r1"
    text = "..."
    created_at = "2026-12-24T10:00:00Z"

    [[answers]]      # question answers the user marked "remember"
    id = "a1"
    question = "Should a failed extraction be retried?"
    answer = "Yes, retry."

    [[tradeoffs]]    # findings the user labelled "Intended trade-off", with their reason; no code
    id = "t1"
    file = "app/services/jobs.py"
    title = "Event published before commit"
    reason = "The worker re-reads with retries, so early publish is fine."

Repo scope: ``<repo>/.prtrail/learnings.toml`` (commit it). User scope, used for fixture sessions and when
there is no repo on disk: ``$PRTRAIL_HOME/learnings.toml``, where each entry also names its ``repo``.

The older ``memory.toml`` files in both places are still read, so nothing taught before v2 is lost; new
entries are written only to ``learnings.toml``.
"""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from ..config import prtrail_home
from ..memory import dump_simple_toml, load_memory, memory_path, parse_simple_toml

FILE_NAME = "learnings.toml"
SECTIONS = ("rules", "answers", "tradeoffs")
PREFIX = {"rules": "r", "answers": "a", "tradeoffs": "t"}
KIND = {"rules": "rule", "answers": "answer", "tradeoffs": "trade-off"}
HEADER = ("# prtrail learnings: Teach rules, remembered answers and intended trade-offs for this repo.\n"
          "# Commit this file so everyone's reviews follow the same conventions. Safe to edit by hand.\n"
          "# Never put secrets here: every entry is sent to the model as review context.\n")


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def learnings_path(scope: str = "repo", repo_dir: Optional[str | Path] = None) -> Path:
    if scope == "repo" and repo_dir:
        return Path(repo_dir) / ".prtrail" / FILE_NAME
    return prtrail_home() / FILE_NAME


def load_learnings(path: Path) -> dict[str, list[dict]]:
    """Read a learnings file leniently; a missing or broken file reads as empty."""
    doc: dict[str, Any] = {}
    if path.is_file():
        text = path.read_text(encoding="utf-8")
        try:
            import tomllib  # type: ignore[import-not-found]

            doc = tomllib.loads(text)
        except ModuleNotFoundError:
            doc = parse_simple_toml(text)
        except Exception:
            doc = {}
    out: dict[str, list[dict]] = {}
    for s in SECTIONS:
        v = doc.get(s)
        out[s] = [dict(x) for x in v if isinstance(x, dict)] if isinstance(v, list) else []
    return out


def _save(path: Path, doc: dict[str, list[dict]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    body = {s: doc.get(s) or [] for s in SECTIONS if doc.get(s)}
    path.write_text(HEADER + ("\n" + dump_simple_toml(body) if body else ""), encoding="utf-8")


def _next_id(items: list[dict], prefix: str) -> str:
    nums = [int(str(it.get("id", ""))[len(prefix):]) for it in items
            if str(it.get("id", "")).startswith(prefix) and str(it.get("id", ""))[len(prefix):].isdigit()]
    return f"{prefix}{max(nums, default=0) + 1}"


def _one_line(s: Any, n: int) -> str:
    t = " ".join(str(s or "").split())
    return t if len(t) <= n else t[: n - 3].rstrip() + "..."


def _add(path: Path, section: str, item: dict) -> dict:
    doc = load_learnings(path)
    entry = {"id": _next_id(doc[section], PREFIX[section]), **{k: v for k, v in item.items() if v not in (None, "")}}
    entry.setdefault("created_at", _now())
    doc[section].append(entry)
    _save(path, doc)
    return {**entry, "path": str(path)}


def add_rule(text: str, *, path: Path, repo: str = "", source: str = "", scope: str = "") -> dict:
    return _add(path, "rules", {"text": text.strip(), "scope": scope, "repo": repo, "source": source})


def add_answer(question: str, answer: str, *, path: Path, by: str = "you", repo: str = "") -> dict:
    return _add(path, "answers", {"question": _one_line(question, 300), "answer": answer.strip(), "by": by,
                                  "repo": repo})


def record_tradeoff(repo_path: Optional[str | Path], finding: Any, reason: str, *, repo: str = "",
                    session: str = "") -> dict:
    """Save a finding the user labelled "Intended trade-off", so later reviews of this repo do not flag it again.

    ``finding`` is a ``Finding`` or its dict; only its file, title and area are kept, never its code. With a
    ``repo_path`` on disk the entry goes to ``<repo>/.prtrail/learnings.toml``; otherwise to the user file,
    tagged with ``repo``. Returns the saved entry with ``path``.
    """
    f = finding.model_dump() if hasattr(finding, "model_dump") else dict(finding or {})
    reason = _one_line(reason, 300)
    if not reason:
        raise ValueError("A trade-off needs a reason.")
    from .repo_rules import strip_secrets

    reason, _ = strip_secrets(reason)
    on_disk = bool(repo_path) and Path(str(repo_path)).is_dir()
    path = learnings_path("repo" if on_disk else "user", repo_path if on_disk else None)
    return _add(path, "tradeoffs", {"file": str(f.get("file") or ""), "title": _one_line(f.get("title"), 120),
                                    "area": str(f.get("area") or ""), "reason": reason,
                                    "repo": "" if on_disk else repo, "session": session})


# ---------------------------------------------------------------- listing and removing


def entries(path: Path) -> list[tuple[str, dict]]:
    """All entries of one file in a stable order (rules, answers, trade-offs), for numbering."""
    doc = load_learnings(path)
    return [(s, it) for s in SECTIONS for it in doc[s]]


def describe(section: str, item: dict) -> str:
    if section == "rules":
        return str(item.get("text", ""))
    if section == "answers":
        return f"Q: {item.get('question', '')}  A: {item.get('answer', '')}"
    return f"{item.get('file', '')}: {item.get('title', '')}. Reason: {item.get('reason', '')}"


def remove_entry(path: Path, key: str) -> Optional[dict]:
    """Remove by list number (1-based, as ``prtrail learnings list`` shows) or by id (r1, a2, t3)."""
    items = entries(path)
    target: Optional[tuple[str, dict]] = None
    k = str(key).strip()
    if k.isdigit() and 1 <= int(k) <= len(items):
        target = items[int(k) - 1]
    else:
        target = next((x for x in items if str(x[1].get("id")) == k), None)
    if target is None:
        return None
    doc = load_learnings(path)
    sec, it = target
    doc[sec] = [x for x in doc[sec] if x.get("id") != it.get("id")]
    _save(path, doc)
    return {"section": sec, **it}


# ---------------------------------------------------------------- what a review uses


@dataclass
class Learned:
    rules: list[str] = field(default_factory=list)
    answers: list[tuple[str, str]] = field(default_factory=list)
    tradeoffs: list[dict] = field(default_factory=list)
    files: list[str] = field(default_factory=list)   # which files held something

    def manifest(self) -> dict:
        return {"files": self.files, "rules": len(self.rules), "answers": len(self.answers),
                "tradeoffs": len(self.tradeoffs)}


def _legacy_rules(doc: dict) -> list[dict]:
    out = []
    for key in ("rules", "rule", "teach", "conventions"):
        v = doc.get(key)
        for item in (v if isinstance(v, list) else [v] if v else []):
            if isinstance(item, str):
                out.append({"text": item})
            elif isinstance(item, dict) and (item.get("text") or item.get("rule")):
                out.append({**item, "text": item.get("text") or item.get("rule")})
    return out


def _read_legacy(path: Path) -> dict[str, list[dict]]:
    if not path.is_file():
        return {"rules": [], "answers": [], "tradeoffs": []}
    try:
        doc = load_memory(path)
    except Exception:
        return {"rules": [], "answers": [], "tradeoffs": []}
    answers = [a for a in doc.get("answers") or [] if isinstance(a, dict)]
    return {"rules": _legacy_rules(doc), "answers": answers, "tradeoffs": []}


def collect(repo_path: Optional[str], repo: str = "") -> Learned:
    """Everything a review of ``repo`` should know: repo files first, then the user files' entries for this repo.

    Entries in a user file apply when their ``repo`` is empty (a global rule) or equals ``repo``.
    """
    out = Learned()
    sources: list[tuple[Path, dict, bool]] = []
    if repo_path:
        rp = learnings_path("repo", repo_path)
        sources.append((rp, load_learnings(rp), False))
        mp = memory_path("repo", repo_path)
        sources.append((mp, _read_legacy(mp), False))
    up = learnings_path("user")
    sources.append((up, load_learnings(up), True))
    um = memory_path("user")
    sources.append((um, _read_legacy(um), True))
    seen_rules: set[str] = set()
    seen_q: set[tuple[str, str]] = set()
    seen_t: set[tuple[str, str]] = set()
    for path, doc, user_scope in sources:
        used = False

        def applies(it: dict) -> bool:
            r = str(it.get("repo") or "")
            return not user_scope or not r or r == repo

        for it in doc.get("rules") or []:
            t = str(it.get("text") or "").strip()
            if t and applies(it) and t not in seen_rules:
                seen_rules.add(t)
                out.rules.append(t)
                used = True
        for it in doc.get("answers") or []:
            q, a = str(it.get("question") or "").strip(), str(it.get("answer") or "").strip()
            if q and a and applies(it) and (q, a) not in seen_q:
                seen_q.add((q, a))
                out.answers.append((q, a))
                used = True
        for it in doc.get("tradeoffs") or []:
            key = (str(it.get("file") or ""), str(it.get("title") or ""))
            if key[1] and applies(it) and key not in seen_t:
                seen_t.add(key)
                out.tradeoffs.append(dict(it))
                used = True
        if used:
            out.files.append(str(path))
    return out


# ---------------------------------------------------------------- trade-off matching

_STOP = {"a", "an", "the", "is", "are", "be", "of", "to", "in", "on", "for", "and", "or", "not", "no", "with",
         "before", "after", "when", "this", "that", "it", "its", "may", "can", "could", "might"}


def _words(s: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9_]+", s.lower()) if w not in _STOP}


def titles_similar(a: str, b: str) -> bool:
    """Close enough to be the same finding: most of the meaningful words, or nearly the same text."""
    a, b = " ".join(a.lower().split()), " ".join(b.lower().split())
    if not a or not b:
        return False
    if a == b or difflib.SequenceMatcher(None, a, b).ratio() >= 0.75:
        return True
    wa, wb = _words(a), _words(b)
    if not wa or not wb:
        return False
    return len(wa & wb) / len(wa | wb) >= 0.6


def match_tradeoff(finding: dict, tradeoffs: list[dict]) -> Optional[dict]:
    file = str(finding.get("file") or "").strip("/")
    title = str(finding.get("title") or "")
    for t in tradeoffs:
        if str(t.get("file") or "").strip("/") == file and titles_similar(title, str(t.get("title") or "")):
            return t
    return None


def tradeoff_reason(t: dict) -> str:
    raw = str(t.get("created_at") or "")
    when = raw[:10]
    try:
        when = datetime.strptime(raw[:10], "%Y-%m-%d").strftime("%d %b %Y").lstrip("0")
    except ValueError:
        pass
    return f"You marked this as an intended trade-off on {when}" if when else "You marked this as an intended trade-off"
