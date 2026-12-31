"""Fallback TypeScript / JavaScript index with regular expressions.

Used only when the tree-sitter parser (``tsgraph``) cannot load. Finds
functions (declarations, arrow functions, class methods), Express routes,
Next.js route handlers and NestJS controllers, and name-matched call sites.
It is deliberately simple: no type information, calls resolved by name within
the file first, then by unique name across the repo (inferred).
"""

from __future__ import annotations

import re
from typing import Callable, Iterable, Optional

from .graph import Call, CodeGraph, EntryCandidate, Param, Unit
from .rules import RuleSet, load_rule_packs

TS_EXT = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")

FUNC_DECL = re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s*\*?\s*([A-Za-z_$][\w$]*)\s*\(([^)]*)\)")
ARROW = re.compile(r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*(?::[^=]+)?=\s*(?:async\s+)?(?:\(([^)]*)\)|([A-Za-z_$][\w$]*))\s*(?::[^=]+)?=>")
CLASS = re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:abstract\s+)?class\s+([A-Za-z_$][\w$]*)")
METHOD = re.compile(r"^\s+(?:public\s+|private\s+|protected\s+|static\s+|async\s+|readonly\s+)*([A-Za-z_$][\w$]*)\s*\(([^)]*)\)\s*(?::\s*[^{]+)?\{\s*$")
CALL = re.compile(r"(?<![\w$.])((?:this\.)?(?:[A-Za-z_$][\w$]*\.)*[A-Za-z_$][\w$]*)\s*\(")
KEYWORDS = {"if", "for", "while", "switch", "catch", "function", "return", "typeof", "new", "await", "super",
            "import", "require", "constructor", "else", "do", "try", "async", "yield"}


def _block_end(lines: list[str], start_idx: int) -> int:
    """Index of the line closing the block opened at or after ``start_idx`` (brace counting)."""
    depth = 0
    opened = False
    for i in range(start_idx, len(lines)):
        line = re.sub(r"(['\"`]).*?\1", "", lines[i])
        line = line.split("//")[0]
        for ch in line:
            if ch == "{":
                depth += 1
                opened = True
            elif ch == "}":
                depth -= 1
        if opened and depth <= 0:
            return i
        if not opened and i > start_idx and line.strip().endswith(";"):
            return i
    return len(lines) - 1


def _params(raw: str) -> list[Param]:
    out = []
    for part in [p.strip() for p in (raw or "").split(",") if p.strip()]:
        name, _, ann = part.partition(":")
        default = None
        if "=" in name:
            name, _, default = name.partition("=")
        out.append(Param(name=name.strip().lstrip("{[ ").rstrip("}] ") or "arg", annotation=ann.strip(), default=default))
    return out


class RegexTsIndex:
    parser = "regex"
    fallback_reason = ""

    def __init__(self, rules: Optional[RuleSet] = None) -> None:
        self.rules = rules or load_rule_packs()
        self.graph = CodeGraph()
        self.text: dict[str, list[str]] = {}

    @classmethod
    def build(cls, read: Callable[[str], Optional[str]], files: Iterable[str], rules: Optional[RuleSet] = None) -> "RegexTsIndex":
        idx = cls(rules)
        for f in files:
            if not f.endswith(TS_EXT) or f.endswith(".d.ts"):
                continue
            t = read(f)
            if t is None or len(t) > 800_000:
                continue
            idx._index_file(f, t)
        idx._resolve_calls()
        idx._find_entrypoints()
        return idx

    def _index_file(self, path: str, text: str) -> None:
        lines = text.splitlines()
        self.text[path] = lines
        current_class: Optional[tuple[str, int]] = None
        i = 0
        while i < len(lines):
            line = lines[i]
            if current_class and i > current_class[1]:
                current_class = None
            m = CLASS.match(line)
            if m:
                end = _block_end(lines, i)
                current_class = (m.group(1), end)
                self.graph.add_unit(Unit(id=f"{path}::{m.group(1)}", name=m.group(1), qualname=m.group(1), file=path,
                                         start=i + 1, end=end + 1, kind="class", lang="typescript",
                                         signature=line.strip()))
                i += 1
                continue
            m = FUNC_DECL.match(line) or ARROW.match(line)
            name, params = None, ""
            kind = "function"
            if m:
                name = m.group(1)
                params = m.group(2) or (m.group(3) if m.lastindex and m.lastindex >= 3 else "") or ""
            elif current_class:
                mm = METHOD.match(line)
                if mm and mm.group(1) not in KEYWORDS:
                    name, params, kind = mm.group(1), mm.group(2), "method"
            if name:
                end = _block_end(lines, i)
                qual = f"{current_class[0]}.{name}" if kind == "method" and current_class else name
                # decorators directly above
                start = i
                decos = []
                while start > 0 and lines[start - 1].strip().startswith("@"):
                    start -= 1
                    decos.insert(0, lines[start].strip())
                self.graph.add_unit(Unit(id=f"{path}::{qual}", name=name, qualname=qual, file=path, start=start + 1,
                                         end=end + 1, kind=kind, lang="typescript",
                                         class_name=current_class[0] if kind == "method" and current_class else None,
                                         params=_params(params), signature=line.strip()[:200], decorators=decos))
                if kind == "function":
                    i = end + 1 if end > i else i + 1
                    continue
            i += 1

    def _resolve_calls(self) -> None:
        by_name: dict[str, list[str]] = {}
        for u in self.graph.units.values():
            if u.kind != "class":
                by_name.setdefault(u.name, []).append(u.id)
        pub = {n for r in self.rules.items("publish_call", "python") for n in r.get("names", [])}
        for u in self.graph.units.values():
            if u.kind == "class":
                continue
            lines = self.text.get(u.file, [])
            for ln in range(u.start, min(u.end, len(lines)) + 1):
                code = lines[ln - 1].split("//")[0]
                if ln == u.start:
                    code = code.split("(", 1)[-1] if "(" in code else ""
                for m in CALL.finditer(code):
                    name = m.group(1)
                    last = name.split(".")[-1]
                    if last in KEYWORDS:
                        continue
                    call = Call(name=name, line=ln)
                    if last in pub:
                        tm = re.match(r"\s*['\"`]([^'\"`]+)['\"`]", code[m.end():])
                        if tm:
                            call.kind, call.topic = "publish", tm.group(1)
                    same_file = [c for c in by_name.get(last, []) if self.graph.units[c].file == u.file and c != u.id]
                    if name.startswith("this.") and u.class_name:
                        cand = f"{u.file}::{u.class_name}.{last}"
                        if cand in self.graph.units:
                            call.targets = [(cand, "likely")]
                    elif same_file and "." not in name:
                        call.targets = [(same_file[0], "exact")]
                    else:
                        cands = [c for c in by_name.get(last, []) if c != u.id]
                        if len(cands) == 1:
                            call.targets = [(cands[0], "likely" if "." not in name else "inferred")]
                    u.calls.append(call)

    def _find_entrypoints(self) -> None:
        eps: list[EntryCandidate] = []
        for r in self.rules.items("route_regex", "typescript"):
            rx = re.compile(r["pattern"])
            for path, lines in self.text.items():
                for i, line in enumerate(lines, 1):
                    m = rx.search(line)
                    if not m:
                        continue
                    method = m.group(int(r.get("method_group", 2))).upper()
                    route = m.group(int(r.get("path_group", 3)))
                    handlers = m.group(int(r.get("handlers_group", 4))) if r.get("handlers_group") else ""
                    target = None
                    names = re.findall(r"([A-Za-z_$][\w$.]*)", handlers or "")
                    for n in reversed(names):
                        last = n.split(".")[-1]
                        hits = [u for u in self.graph.units.values() if u.name == last and u.kind != "class"]
                        if hits:
                            target = hits[0].id
                            break
                    if target is None:
                        u = self.graph.unit_at(path, i, ("function", "method"))
                        if u is None:
                            # inline arrow handler: make a unit for the route body
                            end = _block_end(lines, i - 1)
                            uid = f"{path}::{method} {route}"
                            self.graph.add_unit(Unit(id=uid, name=f"{method} {route}", qualname=f"{method} {route}",
                                                     file=path, start=i, end=end + 1, kind="function", lang="typescript"))
                            target = uid
                        else:
                            target = u.id
                    eps.append(EntryCandidate(unit_id=target, kind="http_route", label=f"{method} {route}",
                                              framework=str(r.get("framework", "express")), file=path, line=i,
                                              shape_source="inferred"))
        for r in self.rules.items("file_route", "typescript"):
            prx = re.compile(r["path_regex"])
            erx = re.compile(r["export_regex"])
            for path, lines in self.text.items():
                pm = prx.search(path)
                if not pm:
                    continue
                url = "/" + pm.group(1).strip("/")
                for i, line in enumerate(lines, 1):
                    em = erx.search(line)
                    if em:
                        method = str(r.get("method") or em.group(1)).upper()
                        u = self.graph.unit_at(path, i, ("function", "method"))
                        if u:
                            eps.append(EntryCandidate(unit_id=u.id, kind="http_route", label=f"{method} {url}",
                                                      framework="nextjs", file=path, line=i, shape_source="inferred"))
        nest = self.rules.table("controller", "typescript")
        if nest:
            crx = re.compile(nest["class_regex"])
            mrx = re.compile(nest["method_regex"])
            qrx = re.compile(nest.get("consumer_regex", r"$^"))
            for path, lines in self.text.items():
                prefix = ""
                for i, line in enumerate(lines, 1):
                    cm = crx.search(line)
                    if cm:
                        prefix = cm.group(1) or ""
                        continue
                    mm = mrx.search(line)
                    qm = qrx.search(line)
                    if mm or qm:
                        # the method is the next unit below the decorator
                        u = next((x for x in sorted(self.graph.by_file.get(path, []), key=lambda x: x.start)
                                  if x.start <= i <= x.end and x.kind == "method"), None)
                        if u is None:
                            u = next((x for x in sorted(self.graph.by_file.get(path, []), key=lambda x: x.start)
                                      if x.start > i and x.kind == "method"), None)
                        if not u:
                            continue
                        if mm:
                            route = "/" + "/".join(s for s in (prefix + "/" + (mm.group(2) or "")).split("/") if s)
                            eps.append(EntryCandidate(unit_id=u.id, kind="http_route", label=f"{mm.group(1).upper()} {route}",
                                                      framework="nestjs", file=path, line=i, shape_source="inferred"))
                        else:
                            u.topics.append(qm.group(2))
                            eps.append(EntryCandidate(unit_id=u.id, kind="consumer", label=f'{u.qualname} on "{qm.group(2)}"',
                                                      framework="nestjs", file=path, line=i, topic=qm.group(2)))
        self.graph.entrypoints = eps

    def find_symbol(self, name: str) -> list[Unit]:
        n = name.replace("()", "").strip()
        return [u for u in self.graph.units.values()
                if u.name == n or u.qualname == n or u.qualname.endswith("." + n)][:20]
