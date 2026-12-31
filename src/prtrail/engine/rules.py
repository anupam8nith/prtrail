"""Load entrypoint rule packs: plain TOML files, one per framework.

Built-in packs live in ``prtrail/engine/rules/``. Extra packs can be dropped
into ``<repo>/.prtrail/rules/`` or passed in as directories; a pack with the
same name replaces the built-in one.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Optional

from . import tomlmini

BUILTIN_DIR = Path(__file__).parent / "rules"


@dataclass
class RulePack:
    name: str
    language: str
    framework: str
    data: dict[str, Any] = field(default_factory=dict)
    source: str = ""
    digest: str = ""

    def items(self, key: str) -> list[dict[str, Any]]:
        v = self.data.get(key) or []
        if isinstance(v, dict):
            v = [v]
        out = []
        for item in v:
            if isinstance(item, dict):
                d = dict(item)
                d.setdefault("framework", self.framework)
                out.append(d)
        return out


@dataclass
class RuleSet:
    packs: list[RulePack]

    def items(self, key: str, language: Optional[str] = None) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for p in self.packs:
            if language and p.language != language:
                continue
            out.extend(p.items(key))
        return out

    def table(self, key: str, language: Optional[str] = None) -> dict[str, Any]:
        merged: dict[str, Any] = {}
        for p in self.packs:
            if language and p.language != language:
                continue
            v = p.data.get(key)
            if isinstance(v, dict):
                for k, val in v.items():
                    if isinstance(val, list) and isinstance(merged.get(k), list):
                        merged[k] = list(dict.fromkeys(merged[k] + val))
                    else:
                        merged.setdefault(k, val)
        return merged

    def names(self) -> list[str]:
        return [p.name for p in self.packs]

    def manifest(self) -> dict[str, str]:
        return {p.name: p.digest for p in self.packs}


def _load_file(path: Path) -> Optional[RulePack]:
    try:
        text = path.read_text(encoding="utf-8")
        data = tomlmini.loads(text)
    except Exception:
        return None
    name = str(data.get("name") or path.stem)
    return RulePack(name=name, language=str(data.get("language", "python")),
                    framework=str(data.get("framework", name)), data=data, source=str(path),
                    digest=hashlib.sha256(text.encode()).hexdigest()[:12])


def load_rule_packs(extra_dirs: Iterable[str | Path] = ()) -> RuleSet:
    packs: dict[str, RulePack] = {}
    dirs = [BUILTIN_DIR, *[Path(d) for d in extra_dirs]]
    for d in dirs:
        if not d.is_dir():
            continue
        for f in sorted(d.glob("*.toml")):
            pack = _load_file(f)
            if pack:
                packs[pack.name] = pack
    return RuleSet(packs=list(packs.values()))
