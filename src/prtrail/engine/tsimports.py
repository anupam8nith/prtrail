"""Import resolution and file selection for the TypeScript / JavaScript index.

Resolves an import specifier to a repo file the way TypeScript and Node do for
the common cases: relative paths (with or without an extension, ``.js`` written
for a ``.ts`` file, ``index`` files), ``tsconfig.json`` / ``jsconfig.json``
``baseUrl`` and ``paths`` (following ``extends``), and workspace packages named
in a ``package.json``. Packages from npm are not resolved.

``select_files`` keeps large repos fast: it reads every file once with a cheap
regex scan of its import lines, then parses only the changed files, everything
that imports them (directly or through other files, which is where the callers
and entrypoints are), what they import two levels deep, and files that declare
queue or event consumers (with their own imports).
"""

from __future__ import annotations

import fnmatch
import json
import posixpath
import re
from dataclasses import dataclass, field
from typing import Callable, Iterable, Optional

RESOLVE_EXT = (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs")
JS_TO_TS = {".js": (".ts", ".tsx"), ".jsx": (".tsx",), ".mjs": (".mts",), ".cjs": (".cts",)}

SPEC_RX = re.compile(
    r"""(?:\bfrom\s*|\bimport\s*\(\s*|\brequire\s*\(\s*|^\s*import\s+|\bexport\s+\*\s+from\s*)['"]([^'"\n]+)['"]""",
    re.M)
CONSUMER_HINT = re.compile(r"@(?:EventPattern|MessagePattern|OnEvent|Process|Processor)\s*\(|new\s+Worker\s*\(|"
                           r"\.(?:subscribe|consume|process)\s*\(\s*['\"`]")


def strip_jsonc(text: str) -> str:
    """JSON with comments and trailing commas (tsconfig style) to plain JSON."""
    out: list[str] = []
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c == '"':
            j = i + 1
            while j < n and text[j] != '"':
                j += 2 if text[j] == "\\" else 1
            out.append(text[i:j + 1])
            i = j + 1
        elif text.startswith("//", i):
            j = text.find("\n", i)
            i = n if j < 0 else j
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            i = n if j < 0 else j + 2
        else:
            out.append(c)
            i += 1
    return re.sub(r",(\s*[}\]])", r"\1", "".join(out))


def _load_json(read: Callable[[str], Optional[str]], path: str) -> Optional[dict]:
    t = read(path)
    if not t:
        return None
    try:
        data = json.loads(strip_jsonc(t))
    except (ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


@dataclass
class TsConfig:
    dir: str                                   # "" for the repo root
    base_url: Optional[str] = None             # repo-relative directory
    paths: list[tuple[str, list[str]]] = field(default_factory=list)  # pattern -> repo-relative targets


def _norm(p: str) -> str:
    p = posixpath.normpath(p) if p else ""
    return "" if p in (".", "") else p.lstrip("/")


def _load_tsconfig(read: Callable[[str], Optional[str]], path: str, depth: int = 0) -> Optional[TsConfig]:
    data = _load_json(read, path)
    if data is None:
        return None
    d = posixpath.dirname(path)
    cfg = TsConfig(dir=d)
    ext = data.get("extends")
    if isinstance(ext, str) and ext.startswith(".") and depth < 4:
        target = _norm(posixpath.join(d, ext))
        if not target.endswith(".json"):
            target += ".json"
        parent = _load_tsconfig(read, target, depth + 1)
        if parent:
            cfg.base_url, cfg.paths = parent.base_url, list(parent.paths)
    co = data.get("compilerOptions") if isinstance(data.get("compilerOptions"), dict) else {}
    if isinstance(co.get("baseUrl"), str):
        cfg.base_url = _norm(posixpath.join(d, co["baseUrl"]))
    if isinstance(co.get("paths"), dict):
        root = cfg.base_url if cfg.base_url is not None else d
        cfg.paths = [(k, [_norm(posixpath.join(root, v)) for v in vs if isinstance(v, str)])
                     for k, vs in co["paths"].items() if isinstance(vs, list)]
    return cfg


class Resolver:
    """Specifier -> repo file, for files of one repo at one commit."""

    def __init__(self, files: Iterable[str], read: Callable[[str], Optional[str]],
                 all_files: Optional[Iterable[str]] = None) -> None:
        self.files = set(files)
        every = set(all_files) if all_files is not None else set(self.files)
        self.exists = every | self.files
        conf_paths = [f for f in every if posixpath.basename(f) in ("tsconfig.json", "jsconfig.json")]
        if all_files is None:
            conf_paths = ["tsconfig.json", "jsconfig.json"]
        self.configs: list[TsConfig] = []
        for p in sorted(conf_paths, key=lambda x: (-x.count("/"), x)):
            c = _load_tsconfig(read, p)
            if c is not None:
                self.exists.add(p)
                self.configs.append(c)
        # deepest first, so the nearest config wins
        self.configs.sort(key=lambda c: -(c.dir.count("/") + (1 if c.dir else 0)))
        self.packages: dict[str, str] = {}     # workspace package name -> its directory
        self.package_dirs: set[str] = {""}     # every folder with a package.json ("" is the repo root)
        self.package_main: dict[str, str] = {}
        for p in sorted(f for f in every if posixpath.basename(f) == "package.json" and "node_modules/" not in f):
            self.package_dirs.add(posixpath.dirname(p))
            data = _load_json(read, p)
            if data and isinstance(data.get("name"), str):
                d = posixpath.dirname(p)
                self.packages.setdefault(data["name"], d)
                for key in ("source", "types", "typings", "module", "main"):
                    v = data.get(key)
                    if isinstance(v, str):
                        self.package_main.setdefault(data["name"], _norm(posixpath.join(d, v)))
                        break
        self._cache: dict[tuple[str, str], Optional[str]] = {}

    def _try(self, base: str) -> Optional[str]:
        base = _norm(base)
        if base in self.exists and base.endswith(RESOLVE_EXT):
            return base
        stem, ext = posixpath.splitext(base)
        if ext in JS_TO_TS:
            for alt in JS_TO_TS[ext]:
                if stem + alt in self.exists:
                    return stem + alt
        for e in RESOLVE_EXT:
            if base + e in self.exists:
                return base + e
        for e in RESOLVE_EXT:
            cand = posixpath.join(base, "index" + e) if base else "index" + e
            if cand in self.exists:
                return cand
        return None

    def config_for(self, path: str) -> Optional[TsConfig]:
        for c in self.configs:
            if not c.dir or path.startswith(c.dir + "/"):
                return c
        return None

    def resolve(self, importer: str, spec: str) -> Optional[str]:
        key = (posixpath.dirname(importer), spec)
        if key in self._cache:
            return self._cache[key]
        r = self._resolve(importer, spec)
        self._cache[key] = r
        return r

    def _resolve(self, importer: str, spec: str) -> Optional[str]:
        spec = spec.split("?")[0]
        if not spec or spec.startswith(("node:", "http:", "https:", "data:")):
            return None
        if spec.startswith("."):
            return self._try(posixpath.join(posixpath.dirname(importer), spec))
        if spec.startswith("/"):
            return self._try(spec)
        cfg = self.config_for(importer)
        if cfg is not None:
            for pattern, targets in cfg.paths:
                if "*" in pattern:
                    pre, _, post = pattern.partition("*")
                    if spec.startswith(pre) and spec.endswith(post) and len(spec) >= len(pre) + len(post):
                        mid = spec[len(pre):len(spec) - len(post)] if post else spec[len(pre):]
                        for t in targets:
                            r = self._try(t.replace("*", mid, 1))
                            if r:
                                return r
                elif spec == pattern:
                    for t in targets:
                        r = self._try(t)
                        if r:
                            return r
            if cfg.base_url is not None:
                r = self._try(posixpath.join(cfg.base_url, spec))
                if r:
                    return r
        # workspace package: "@acme/shared" or "@acme/shared/utils"
        parts = spec.split("/")
        n = 2 if spec.startswith("@") else 1
        name, sub = "/".join(parts[:n]), "/".join(parts[n:])
        d = self.packages.get(name)
        if d is not None:
            if sub:
                for base in (posixpath.join(d, sub), posixpath.join(d, "src", sub)):
                    r = self._try(base)
                    if r:
                        return r
                return None
            main = self.package_main.get(name)
            cands = []
            if main:
                cands += [main, posixpath.splitext(main)[0], main.replace("dist/", "src/").replace("lib/", "src/")]
                cands.append(posixpath.splitext(cands[-1])[0])
            cands += [posixpath.join(d, "src", "index"), posixpath.join(d, "index")]
            for c in cands:
                r = self._try(c)
                if r:
                    return r
        return None


def scan_specifiers(text: str) -> list[str]:
    return SPEC_RX.findall(text)


def select_files(files: list[str], read: Callable[[str], Optional[str]], resolver: Resolver,
                 changed: Iterable[str], max_files: int, forward_depth: int = 2) -> list[str]:
    """The files worth parsing for a change to ``changed``, in a stable order."""
    fileset = set(files)
    seeds = [f for f in changed if f in fileset]
    if not seeds:
        return []
    imports: dict[str, set[str]] = {}
    importers: dict[str, set[str]] = {}
    consumers: list[str] = []
    stems: dict[str, list[str]] = {}
    for f in files:
        t = read(f) or ""
        deps: set[str] = set()
        for spec in scan_specifiers(t):
            r = resolver.resolve(f, spec)
            if r and r in fileset and r != f:
                deps.add(r)
            elif r is None and not spec.startswith(".") and "/" in spec:
                # an alias prtrail could not resolve: remember its last part to match by file name
                stems.setdefault(spec.rsplit("/", 1)[-1], []).append(f)
        imports[f] = deps
        for d in deps:
            importers.setdefault(d, set()).add(f)
        if CONSUMER_HINT.search(t):
            consumers.append(f)
    keep: set[str] = set(seeds)
    # everything that imports a changed file, transitively: callers and entrypoints
    frontier = list(seeds)
    while frontier:
        nxt = []
        for f in frontier:
            extra = set(importers.get(f, ()))
            stem = posixpath.splitext(posixpath.basename(f))[0]
            if stem == "index":
                stem = posixpath.basename(posixpath.dirname(f))
            extra.update(stems.get(stem, ()))
            for g in extra:
                if g not in keep:
                    keep.add(g)
                    nxt.append(g)
        frontier = nxt
    # what the changed files call, a few levels down
    frontier = list(seeds)
    for _ in range(forward_depth):
        nxt = []
        for f in frontier:
            for g in imports.get(f, ()):
                if g not in keep:
                    keep.add(g)
                    nxt.append(g)
        frontier = nxt
    # queue and event consumers, with what they call, so a published topic finds its handler
    for f in consumers:
        keep.add(f)
        keep.update(imports.get(f, ()))
    ordered = [f for f in files if f in keep]
    seed_set = set(seeds)
    if len(ordered) > max_files:
        ordered = [f for f in ordered if f in seed_set] + [f for f in ordered if f not in seed_set]
        ordered = ordered[:max_files]
    return ordered


def match_any(name: str, patterns: Iterable[str]) -> bool:
    return any(fnmatch.fnmatchcase(name, p) for p in patterns)
