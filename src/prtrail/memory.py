"""The v1 memory file (``memory.toml``) and the tiny TOML reader and writer.

Since v2 new entries go to ``learnings.toml`` (``prtrail.engine.learnings``); ``memory.toml`` is still read
so nothing taught earlier is lost. The helpers here (``parse_simple_toml``, ``dump_simple_toml``) serve both.

Repo scope: ``<repo>/.prtrail/memory.toml``. User scope (and fixture sessions):
``$PRTRAIL_HOME/memory.toml``. The file holds arrays of tables:

    [[rules]]
    id = "r1"
    text = "We use Celery retries; don't flag missing retry loops"
    scope = "repo"
    repo = "acme/docs-api"
    created_at = "2026-12-22T10:00:00+00:00"

    [[answers]]
    id = "a1"
    question = "Should a failed extraction be retried?"
    answer = "Yes, retry."
    ...

Reading uses ``tomllib`` when present and a tiny parser for this shape on 3.10.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

from .config import prtrail_home


def memory_path(scope: str = "user", repo_dir: Optional[str | Path] = None) -> Path:
    if scope == "repo" and repo_dir:
        return Path(repo_dir) / ".prtrail" / "memory.toml"
    return prtrail_home() / "memory.toml"


# ---------------------------------------------------------------- tiny TOML


def _parse_value(raw: str) -> Any:
    raw = raw.strip()
    if raw.startswith('"') and raw.endswith('"') and len(raw) >= 2:
        body = raw[1:-1]
        out, i = [], 0
        while i < len(body):
            ch = body[i]
            if ch == "\\" and i + 1 < len(body):
                nxt = body[i + 1]
                out.append({"n": "\n", "t": "\t", '"': '"', "\\": "\\", "r": "\r"}.get(nxt, nxt))
                i += 2
                continue
            out.append(ch)
            i += 1
        return "".join(out)
    if raw in ("true", "false"):
        return raw == "true"
    try:
        return int(raw)
    except ValueError:
        pass
    try:
        return float(raw)
    except ValueError:
        return raw


def parse_simple_toml(text: str) -> dict[str, Any]:
    """Parse flat keys, [tables] and [[arrays of tables]] with scalar values."""
    doc: dict[str, Any] = {}
    cur: dict[str, Any] = doc
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if s.startswith("[[") and s.endswith("]]"):
            name = s[2:-2].strip()
            cur = {}
            doc.setdefault(name, []).append(cur)
        elif s.startswith("[") and s.endswith("]"):
            name = s[1:-1].strip()
            cur = doc.setdefault(name, {})
        elif "=" in s:
            key, _, val = s.partition("=")
            cur[key.strip().strip('"')] = _parse_value(val)
    return doc


def _quote(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    s = str(value)
    s = s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\t", "\\t").replace("\r", "\\r")
    return f'"{s}"'


def dump_simple_toml(doc: dict[str, Any]) -> str:
    lines: list[str] = []
    for key, val in doc.items():
        if not isinstance(val, (list, dict)):
            lines.append(f"{key} = {_quote(val)}")
    for key, val in doc.items():
        if isinstance(val, dict):
            lines.append("")
            lines.append(f"[{key}]")
            for k, v in val.items():
                lines.append(f"{k} = {_quote(v)}")
        elif isinstance(val, list):
            for item in val:
                if isinstance(item, dict):
                    lines.append("")
                    lines.append(f"[[{key}]]")
                    for k, v in item.items():
                        lines.append(f"{k} = {_quote(v)}")
    return "\n".join(lines).lstrip("\n") + "\n"


# ---------------------------------------------------------------- read and write


def load_memory(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {"rules": [], "answers": []}
    text = path.read_text(encoding="utf-8")
    try:
        import tomllib  # type: ignore[import-not-found]

        doc = tomllib.loads(text)
    except ModuleNotFoundError:
        doc = parse_simple_toml(text)
    doc.setdefault("rules", [])
    doc.setdefault("answers", [])
    return doc


def _next_id(items: list[dict], prefix: str) -> str:
    nums = []
    for it in items:
        ident = str(it.get("id", ""))
        if ident.startswith(prefix) and ident[len(prefix):].isdigit():
            nums.append(int(ident[len(prefix):]))
    return f"{prefix}{max(nums, default=0) + 1}"


def _save(path: Path, doc: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    header = "# prtrail memory: Teach rules and remembered answers. Safe to edit by hand.\n"
    path.write_text(header + dump_simple_toml(doc), encoding="utf-8")


def add_rule(text: str, *, scope: str = "user", repo: str = "", path: Optional[Path] = None,
             created_at: str = "", source: str = "") -> dict[str, Any]:
    from .store import now_iso

    path = path or memory_path(scope)
    doc = load_memory(path)
    rule = {
        "id": _next_id(doc["rules"], "r"),
        "text": text.strip(),
        "scope": scope,
        "repo": repo,
        "created_at": created_at or now_iso(),
    }
    if source:
        rule["source"] = source
    doc["rules"].append(rule)
    _save(path, doc)
    rule["path"] = str(path)
    return rule


def add_answer(question: str, answer: str, *, repo: str = "", by: str = "you",
               path: Optional[Path] = None) -> dict[str, Any]:
    from .store import now_iso

    path = path or memory_path("user")
    doc = load_memory(path)
    item = {"id": _next_id(doc["answers"], "a"), "question": question, "answer": answer,
            "by": by, "repo": repo, "created_at": now_iso()}
    doc["answers"].append(item)
    _save(path, doc)
    return item


def remove(item_id: str, path: Optional[Path] = None) -> bool:
    path = path or memory_path("user")
    doc = load_memory(path)
    before = len(doc["rules"]) + len(doc["answers"])
    doc["rules"] = [r for r in doc["rules"] if r.get("id") != item_id]
    doc["answers"] = [a for a in doc["answers"] if a.get("id") != item_id]
    if len(doc["rules"]) + len(doc["answers"]) == before:
        return False
    _save(path, doc)
    return True
