"""TypeScript / JavaScript static index built with tree-sitter.

The TypeScript counterpart of ``pygraph``: a real parse of ``.ts``, ``.tsx``,
``.js``, ``.jsx``, ``.mjs`` and ``.cjs`` files that finds functions, arrow
functions assigned to constants, classes and methods, object-literal services,
imports and exports (ES modules and ``require``), and call sites. Calls are
resolved through imports, re-exports, ``tsconfig`` paths and workspace packages
(``tsimports``), through ``this``, typed fields and constructor parameters
(NestJS injection), and through ``new`` instances, with the same confidences as
the Python index: exact, likely, inferred.

Entrypoints come from the TypeScript rule packs: Express, Fastify, Koa and Hono
routes (``app.get``, ``router.post``, ``router.route('/x').get``, mounted
prefixes from ``app.use('/api', router)``), Next.js app router route handlers
and ``pages/api`` handlers, Next.js server actions (``"use server"``), NestJS
controllers, resolvers, consumers and scheduled jobs, and queue or event
consumers. React components that call ``fetch`` or a server action are not
entrypoints. Request shapes come from zod schemas, TypeScript types and NestJS
DTO classes.

If tree-sitter cannot be imported or fails its self test, ``TsIndex.build``
returns the regex index from ``tsregex`` instead, with ``fallback_reason`` set,
so prtrail keeps working after an install problem.
"""

from __future__ import annotations

import os
import posixpath
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Optional, Union

from .graph import Call, CodeGraph, EntryCandidate, Param, Unit
from .rules import RuleSet, load_rule_packs
from .triage import classify_path
from .tsimports import Resolver, match_any, select_files
from .tsregex import RegexTsIndex

TS_EXT = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")
MAX_FILES = 6000
MAX_FILE_BYTES = 800_000
SMALL_REPO = 400            # below this many files every file is parsed; above it only the ones that matter

FUNC_TYPES = {"arrow_function", "function_expression", "function", "generator_function"}
WRAPPERS = {"parenthesized_expression", "as_expression", "satisfies_expression", "non_null_expression",
            "await_expression", "type_assertion"}
HTTP_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS")
COMMON_METHODS = {"get", "set", "has", "delete", "push", "pop", "shift", "map", "filter", "reduce", "forEach", "find",
                  "some", "every", "then", "catch", "finally", "json", "send", "status", "toString", "join", "split",
                  "slice", "includes", "keys", "values", "entries", "log", "error", "warn", "info", "debug", "parse",
                  "stringify", "next", "end", "write", "on", "once", "call", "apply", "bind", "add", "clear", "sort",
                  "concat", "trim", "replace", "test", "exec", "toFixed", "assign", "resolve", "reject", "all", "use",
                  "query", "flat", "flatMap", "indexOf", "startsWith", "endsWith", "toLowerCase", "toUpperCase",
                  "setHeader", "redirect", "render", "length", "create", "update", "findOne", "findMany", "save"}
GLOBAL_HINT = {"console", "JSON", "Math", "Object", "Array", "Promise", "Number", "String", "Date", "Reflect",
               "process", "window", "document", "res", "req", "reply", "ctx", "c", "request", "response", "z",
               "React", "Buffer", "crypto", "fs", "path", "axios", "fetch", "localStorage", "Symbol", "Error"}

CAPTURE_QUERY = "(call_expression) @call (new_expression) @new (variable_declarator) @var"

_LANGS: Optional[tuple[Optional[dict[str, Any]], str]] = None


def reset_parser_cache() -> None:
    global _LANGS
    _LANGS = None


def load_languages() -> tuple[Optional[dict[str, Any]], str]:
    """(grammars, "") when tree-sitter works, else (None, why not). Cached."""
    global _LANGS
    if os.environ.get("PRTRAIL_TS_PARSER", "").strip().lower() == "regex":
        return None, "PRTRAIL_TS_PARSER=regex is set"
    if _LANGS is not None:
        return _LANGS
    try:
        import tree_sitter as ts
        import tree_sitter_javascript as tsj
        import tree_sitter_typescript as tst
        langs: dict[str, Any] = {"typescript": ts.Language(tst.language_typescript()),
                                 "tsx": ts.Language(tst.language_tsx()),
                                 "javascript": ts.Language(tsj.language()),
                                 "_parser": ts.Parser, "_cursor": ts.QueryCursor}
        langs["_query"] = {k: ts.Query(langs[k], CAPTURE_QUERY) for k in ("typescript", "tsx", "javascript")}
        root = ts.Parser(langs["typescript"]).parse(b"export function f(a: number) { return g(a); }\n").root_node
        fn = root.named_children[0].named_children[0]
        name = fn.child_by_field_name("name")
        if fn.type != "function_declaration" or name is None or name.text != b"f":
            raise RuntimeError("the parser returned an unexpected tree")
        _LANGS = (langs, "")
    except Exception as e:  # noqa: BLE001  any install or ABI problem means the regex fallback
        _LANGS = (None, f"{type(e).__name__}: {e}"[:200])
    return _LANGS


def tree_sitter_status() -> tuple[bool, str]:
    langs, why = load_languages()
    return langs is not None, why


# --------------------------------------------------------------------------
# small node helpers
# --------------------------------------------------------------------------

def _t(n: Any) -> str:
    return n.text.decode("utf-8", "replace") if n is not None else ""


def _ln(n: Any) -> int:
    return n.start_point[0] + 1


def _end(n: Any) -> int:
    return n.end_point[0] + 1


def _field(n: Any, name: str) -> Any:
    return n.child_by_field_name(name) if n is not None else None


def _unwrap(n: Any) -> Any:
    while n is not None and n.type in WRAPPERS:
        nxt = None
        for c in n.named_children:
            if c.type not in ("type_annotation", "type_identifier", "generic_type", "predefined_type"):
                nxt = c
                break
        if nxt is None:
            break
        n = nxt
    return n


def _str(n: Any) -> Optional[str]:
    """Value of a string or template literal (``${...}`` becomes ``{...}``)."""
    if n is None:
        return None
    if n.type == "string":
        return "".join(_t(c) if c.type == "string_fragment" else _t(c)[1:] if c.type == "escape_sequence" else ""
                       for c in n.named_children)
    if n.type == "template_string":
        out = []
        for c in n.named_children:
            if c.type == "string_fragment":
                out.append(_t(c))
            elif c.type == "template_substitution":
                out.append("{...}")
        if not n.named_children:
            return _t(n).strip("`")
        return "".join(out)
    return None


def _args(call: Any) -> list[Any]:
    a = _field(call, "arguments")
    return [c for c in a.named_children if c.type != "comment"] if a is not None else []


def _callee_name(n: Any) -> str:
    """Dotted name of a call target: ``a.b.c``; a call in the chain keeps ``()``: ``db.select().from``."""
    n = _unwrap(n)
    if n is None:
        return ""
    t = n.type
    if t in ("identifier", "this", "super", "property_identifier", "private_property_identifier"):
        return _t(n)
    if t == "member_expression":
        base = _callee_name(_field(n, "object"))
        prop = _t(_field(n, "property"))
        return f"{base}.{prop}" if base else prop
    if t == "call_expression":
        inner = _callee_name(_field(n, "function"))
        return inner + "()" if inner else ""
    if t == "subscript_expression":
        base = _callee_name(_field(n, "object"))
        return base + "[]" if base else ""
    return ""


def _type_name(ann: Any) -> str:
    """``OrderService`` for ``: OrderService``, ``Repo<Order>`` -> ``Repo``; "" for anything else."""
    if ann is None:
        return ""
    n = ann
    if n.type == "type_annotation":
        n = n.named_children[0] if n.named_children else None
    if n is None:
        return ""
    if n.type == "generic_type":
        n = _field(n, "name") or (n.named_children[0] if n.named_children else None)
    if n is not None and n.type in ("type_identifier", "identifier", "nested_type_identifier"):
        return _t(n)
    return ""


def _ann_text(ann: Any) -> str:
    s = _t(ann).strip()
    return re.sub(r"\s+", " ", s[1:].strip() if s.startswith(":") else s)


def _decorator_name(d: Any) -> str:
    c = d.named_children[0] if d.named_children else None
    if c is None:
        return ""
    if c.type == "call_expression":
        return _callee_name(_field(c, "function"))
    return _callee_name(c)


def _decorator_args(d: Any) -> list[Any]:
    c = d.named_children[0] if d.named_children else None
    return _args(c) if c is not None and c.type == "call_expression" else []


def _directive(block: Any) -> Optional[str]:
    """The leading ``"use server"`` style directive of a program or function body."""
    if block is None:
        return None
    for c in block.named_children:
        if c.type == "comment":
            continue
        if c.type == "expression_statement" and c.named_children and c.named_children[0].type == "string":
            return _str(c.named_children[0])
        return None
    return None


def _walk(n: Any) -> Iterable[Any]:
    """Every named node under ``n``, in source order (used only on the few handlers that need a closer look)."""
    stack = [n]
    while stack:
        x = stack.pop()
        yield x
        stack.extend(reversed(x.named_children))


def _key(n: Any) -> tuple[int, int]:
    return (n.start_byte, n.end_byte)


# --------------------------------------------------------------------------
# file model
# --------------------------------------------------------------------------

@dataclass
class TsFile:
    path: str
    lang: str
    root: Any
    src: bytes = b""
    calls: list[Any] = field(default_factory=list)      # every call_expression, in source order
    news: list[Any] = field(default_factory=list)       # every new_expression
    vars: list[Any] = field(default_factory=list)       # every variable_declarator
    imports: dict[str, tuple[str, str]] = field(default_factory=dict)  # local -> (specifier, name|"default"|"*")
    exports: dict[str, str] = field(default_factory=dict)              # exported name -> local name
    reexports: list[tuple[str, str, str]] = field(default_factory=list)  # (specifier, name there, name here)
    star: list[str] = field(default_factory=list)                       # export * from specifier
    top: dict[str, str] = field(default_factory=dict)                   # local name -> unit id
    objects: dict[str, dict[str, str]] = field(default_factory=dict)    # const obj -> member -> unit id
    var_class: dict[str, str] = field(default_factory=dict)             # const x = new Cls() -> "Cls"
    consts: dict[str, Any] = field(default_factory=dict)                # const name -> value node
    types: dict[str, Any] = field(default_factory=dict)                 # interface / type / class name -> node
    use_server: bool = False
    default_node: Any = None                                            # value of ``export default <expr>``


@dataclass
class _Route:
    file: TsFile
    line: int
    method: str
    path: str
    receiver: Optional[tuple[str, str]]   # router identity, see ``_router_id``
    handler: Any                  # node of the handler argument
    extra_args: list[Any]         # middleware arguments before the handler
    framework: str
    inline_uid: Optional[str] = None


class TsIndex:
    """Index of a TypeScript / JavaScript codebase. Use ``TsIndex.build(read, files)``."""

    parser = "tree-sitter"

    def __init__(self, rules: Optional[RuleSet], langs: dict[str, Any], resolver: Resolver) -> None:
        self.rules = rules or load_rule_packs()
        self.langs = langs
        self.resolver = resolver
        self.graph = CodeGraph()
        self.files: dict[str, TsFile] = {}
        self.errors: list[str] = []
        self.fallback_reason = ""
        self.files_total = 0
        self.files_parsed = 0
        self.partial = False        # only some files were parsed, so "the only method with this name" proves nothing
        self.class_fields: dict[str, dict[str, str]] = {}   # class uid -> field -> type name
        self.class_bases: dict[str, list[str]] = {}
        self.methods_by_name: dict[str, list[str]] = {}
        self.unit_nodes: dict[tuple[str, int, int], str] = {}  # (file, start, end byte) -> unit id
        self.routes: list[_Route] = []
        self.mounts: list[tuple[tuple[str, str], str, tuple[str, str]]] = []   # (parent router, prefix, child)
        self.subs: list[tuple[TsFile, int, str, Any, str]] = []  # (file, line, topic, handler node, framework)
        self.global_prefixes: list[tuple[str, str]] = []   # (directory of the setGlobalPrefix call, prefix)
        self._parsers: dict[str, Any] = {}
        self._route_cfg = self._route_config()
        self._repo_framework: Optional[str] = None

    # ------------------------------------------------------------------
    @classmethod
    def build(cls, read: Callable[[str], Optional[str]], files: Iterable[str], rules: Optional[RuleSet] = None, *,
              changed: Optional[Iterable[str]] = None, all_files: Optional[Iterable[str]] = None
              ) -> Union["TsIndex", RegexTsIndex]:
        """Parse ``files`` with tree-sitter, or fall back to the regex index if tree-sitter cannot load.

        ``changed``: the PR's changed TypeScript files. In a repo with more than a few hundred files only the
        files that matter for them are parsed (see ``tsimports.select_files``).
        ``all_files``: every file in the repo, used to find ``tsconfig.json`` and workspace ``package.json``.
        """
        fl = [f for f in files if f.endswith(TS_EXT) and not f.endswith(".d.ts")]
        langs, why = load_languages()
        if langs is None:
            idx = RegexTsIndex.build(read, fl, rules)
            idx.fallback_reason = why
            return idx
        all_list = list(all_files) if all_files is not None else None
        resolver = Resolver(fl, read, all_list)
        idx = cls(rules, langs, resolver)
        idx.files_total = len(fl)
        todo = fl
        if changed is not None and len(fl) > SMALL_REPO:
            todo = select_files(fl, read, resolver, list(changed), MAX_FILES)
            idx.partial = True
        elif len(fl) > MAX_FILES:
            idx.errors.append(f"stopped indexing after {MAX_FILES} files")
            todo = fl[:MAX_FILES]
        for path in todo:
            text = read(path)
            if text is None or len(text) > MAX_FILE_BYTES:
                continue
            idx.add_file(path, text)
        idx.files_parsed = len(idx.files)
        idx.finish()
        return idx

    def _parser_for(self, path: str) -> Any:
        ext = posixpath.splitext(path)[1]
        lang = "tsx" if ext == ".tsx" else "typescript" if ext in (".ts", ".mts", ".cts") else "javascript"
        p = self._parsers.get(lang)
        if p is None:
            p = self._parsers[lang] = self.langs["_parser"](self.langs[lang])
        return lang, p

    def add_file(self, path: str, text: str) -> None:
        lang, parser = self._parser_for(path)
        src = text.encode("utf-8", "replace")
        try:
            tree = parser.parse(src)
            caps = self.langs["_cursor"](self.langs["_query"][lang]).captures(tree.root_node)
        except Exception as e:  # noqa: BLE001
            self.errors.append(f"{path}: {e}")
            return
        order = lambda n: n.start_byte  # noqa: E731
        fi = TsFile(path=path, lang=lang, root=tree.root_node, src=src,
                    calls=sorted(caps.get("call", []), key=order), news=sorted(caps.get("new", []), key=order),
                    vars=sorted(caps.get("var", []), key=order))
        self.files[path] = fi
        fi.use_server = _directive(tree.root_node) == "use server"
        for st in tree.root_node.named_children:
            try:
                self._top_statement(fi, st)
            except Exception as e:  # noqa: BLE001  one odd statement never loses the file
                self.errors.append(f"{path}:{_ln(st)}: {e}")

    # ------------------------------------------------------------------
    # units
    # ------------------------------------------------------------------
    def _add_unit(self, fi: TsFile, node: Any, name: str, qual: str, kind: str, *, span: Any = None,
                  cls: Optional[str] = None, decos: Optional[list[Any]] = None, params: Any = None,
                  extra_decos: Optional[list[str]] = None) -> Unit:
        span = span or node
        decos = decos or []
        start = min([_ln(span)] + [_ln(d) for d in decos])
        uid = f"{fi.path}::{qual}"
        if uid in self.graph.units:
            uid = f"{uid}@{start}"
        nl = fi.src.find(b"\n", span.start_byte, span.end_byte)
        first = fi.src[span.start_byte:nl if nl >= 0 else span.end_byte].decode("utf-8", "replace")
        u = Unit(id=uid, name=name, qualname=qual, file=fi.path, start=start, end=_end(span), kind=kind,
                 lang="javascript" if fi.lang == "javascript" else "typescript", class_name=cls,
                 params=self._params(params) if params is not None else [], signature=first.strip()[:200],
                 decorators=[_t(d) for d in decos] + list(extra_decos or []))
        u._node = node            # type: ignore[attr-defined]
        u._file = fi              # type: ignore[attr-defined]
        u._decos = decos          # type: ignore[attr-defined]
        u._calls = []             # type: ignore[attr-defined]  call / new / declarator nodes owned by this unit
        self.graph.add_unit(u)
        self.unit_nodes[(fi.path, *_key(node))] = uid
        if kind == "method":
            self.methods_by_name.setdefault(name, []).append(uid)
        return u

    def _params(self, fp: Any) -> list[Param]:
        out: list[Param] = []
        for c in fp.named_children:
            if c.type in ("required_parameter", "optional_parameter"):
                pat, ann, val = _field(c, "pattern"), _field(c, "type"), _field(c, "value")
                if pat is not None and pat.type == "this":
                    continue
                decos = [x for x in c.named_children if x.type == "decorator"]
                out.append(Param(name=re.sub(r"\s+", " ", _t(pat))[:60] or "arg",
                                 annotation=_ann_text(ann) if ann is not None else "",
                                 default=_t(val) if val is not None else None,
                                 default_call=_decorator_name(decos[0]) if decos else ""))
            elif c.type == "identifier":
                out.append(Param(name=_t(c)))
            elif c.type == "assignment_pattern":
                out.append(Param(name=_t(_field(c, "left")), default=_t(_field(c, "right"))))
            elif c.type in ("object_pattern", "array_pattern", "rest_pattern"):
                out.append(Param(name=re.sub(r"\s+", " ", _t(c))[:60]))
        return out

    def _top_statement(self, fi: TsFile, st: Any) -> None:
        t = st.type
        if t == "import_statement":
            self._import(fi, st)
        elif t == "export_statement":
            self._export(fi, st)
        elif t in ("function_declaration", "generator_function_declaration"):
            self._function(fi, st, st)
        elif t in ("class_declaration", "abstract_class_declaration"):
            self._class(fi, st, _t(_field(st, "name")), [], st)
        elif t in ("lexical_declaration", "variable_declaration"):
            self._declaration(fi, st, exported=False, span=st)
        elif t in ("interface_declaration", "type_alias_declaration"):
            fi.types[_t(_field(st, "name"))] = st
        elif t == "expression_statement":
            for c in st.named_children:
                if c.type == "assignment_expression":
                    self._cjs_assignment(fi, c, st)

    def _import(self, fi: TsFile, st: Any) -> None:
        spec = _str(_field(st, "source"))
        if spec is None:
            req = next((c for c in st.named_children if c.type == "import_require_clause"), None)
            if req is not None:
                ident = next((c for c in req.named_children if c.type == "identifier"), None)
                src = _str(_field(req, "source")) or next((_str(c) for c in req.named_children if c.type == "string"), None)
                if ident is not None and src:
                    fi.imports[_t(ident)] = (src, "*")
            return
        for clause in st.named_children:
            if clause.type != "import_clause":
                continue
            for c in clause.named_children:
                if c.type == "identifier":
                    fi.imports[_t(c)] = (spec, "default")
                elif c.type == "namespace_import":
                    ident = next((x for x in c.named_children if x.type == "identifier"), None)
                    if ident is not None:
                        fi.imports[_t(ident)] = (spec, "*")
                elif c.type == "named_imports":
                    for s in c.named_children:
                        if s.type == "import_specifier":
                            name, alias = _field(s, "name"), _field(s, "alias")
                            fi.imports[_t(alias or name)] = (spec, _t(name))

    def _export(self, fi: TsFile, st: Any) -> None:
        is_default = any(c.type == "default" for c in st.children)
        decos = [c for c in st.named_children if c.type == "decorator"]
        src = _str(_field(st, "source"))
        decl = _field(st, "declaration")
        value = _field(st, "value")
        if decl is not None:
            t = decl.type
            if t in ("function_declaration", "generator_function_declaration"):
                u = self._function(fi, decl, st)
                fi.exports["default" if is_default else u.name] = u.name
            elif t in ("class_declaration", "abstract_class_declaration"):
                name = _t(_field(decl, "name")) or "default"
                self._class(fi, decl, name, decos, st)
                fi.exports["default" if is_default else name] = name
            elif t in ("lexical_declaration", "variable_declaration"):
                self._declaration(fi, decl, exported=True, span=st)
            elif t in ("interface_declaration", "type_alias_declaration"):
                name = _t(_field(decl, "name"))
                fi.types[name] = decl
                fi.exports[name] = name
            return
        clause = next((c for c in st.named_children if c.type == "export_clause"), None)
        if clause is not None:
            for s in clause.named_children:
                if s.type != "export_specifier":
                    continue
                name, alias = _t(_field(s, "name")), _t(_field(s, "alias")) or _t(_field(s, "name"))
                if src is not None:
                    fi.reexports.append((src, name, alias))
                else:
                    fi.exports[alias] = name
            return
        if src is not None:
            if not any(c.type == "namespace_export" for c in st.named_children):
                fi.star.append(src)
            return
        if is_default and value is not None:
            self._default_value(fi, value, st)

    def _default_value(self, fi: TsFile, value: Any, span: Any) -> None:
        v = _unwrap(value)
        if v is None:
            return
        fi.default_node = v
        if v.type == "identifier":
            fi.exports["default"] = _t(v)
        elif v.type in FUNC_TYPES:
            self._func_unit(fi, v, "default", span)
            fi.exports["default"] = "default"
        elif v.type in ("class",):
            self._class(fi, v, _t(_field(v, "name")) or "default", [], span)
            fi.exports["default"] = _t(_field(v, "name")) or "default"
        elif v.type == "new_expression":
            fi.var_class["default"] = _type_name(_field(v, "constructor")) or _callee_name(_field(v, "constructor"))
            fi.exports["default"] = "default"
        elif v.type == "object":
            self._object(fi, v, "default")
            fi.exports["default"] = "default"
        elif v.type == "call_expression" and self._is_router_chain(v):
            fi.exports["default"] = "default"           # export default Router().use('/api', api)
        elif v.type == "call_expression":
            # export default withAuth(handler) / export default defineHandler(async (req) => ...)
            args = _args(v)
            fn = next((a for a in args if _unwrap(a).type in FUNC_TYPES), None)
            ident = next((a for a in args if a.type == "identifier"), None)
            if fn is not None:
                self._func_unit(fi, v, "default", span, extra=[_callee_name(_field(v, "function"))])
                fi.exports["default"] = "default"
            elif ident is not None:
                fi.exports["default"] = _t(ident)

    def _function(self, fi: TsFile, node: Any, span: Any) -> Unit:
        name = _t(_field(node, "name")) or "default"
        return self._func_unit(fi, node, name, span)

    def _func_unit(self, fi: TsFile, node: Any, name: str, span: Any, extra: Optional[list[str]] = None) -> Unit:
        fn = node if node.type in FUNC_TYPES or node.type.endswith("function_declaration") else \
            next((a for a in (_unwrap(x) for x in _args(node)) if a.type in FUNC_TYPES), node)
        u = self._add_unit(fi, node, name, name, "function", span=span, params=_field(fn, "parameters"),
                           extra_decos=[e for e in (extra or []) if e])
        if fn.type == "arrow_function" and _field(fn, "parameters") is None:
            p = _field(fn, "parameter")
            if p is not None:
                u.params = [Param(name=_t(p))]
        u._fn = fn  # type: ignore[attr-defined]
        fi.top[name] = u.id
        return u

    def _declaration(self, fi: TsFile, decl: Any, *, exported: bool, span: Any) -> None:
        declarators = [c for c in decl.named_children if c.type == "variable_declarator"]
        for d in declarators:
            name_node, value = _field(d, "name"), _field(d, "value")
            sp = span if len(declarators) == 1 else d
            if name_node is not None and name_node.type == "object_pattern":
                spec = self._require_spec(value)
                if spec:
                    for p in name_node.named_children:
                        if p.type == "shorthand_property_identifier_pattern":
                            fi.imports[_t(p)] = (spec, _t(p))
                        elif p.type == "pair_pattern":
                            fi.imports[_t(_field(p, "value"))] = (spec, _t(_field(p, "key")))
                continue
            if name_node is None or name_node.type != "identifier":
                continue
            name = _t(name_node)
            if exported:
                fi.exports[name] = name
            v = _unwrap(value)
            if v is None:
                ann = _field(d, "type")
                if ann is not None:
                    fi.consts[name] = d
                continue
            spec = self._require_spec(v)
            if spec:
                fi.imports[name] = (spec, "*")
            elif v.type in FUNC_TYPES:
                self._func_unit(fi, v, name, sp)
            elif v.type == "call_expression" and any(_unwrap(a).type in FUNC_TYPES for a in _args(v)) \
                    and not self._is_router_ctor(_callee_name(_field(v, "function"))):
                self._func_unit(fi, v, name, sp, extra=[_callee_name(_field(v, "function"))])
            elif v.type == "new_expression":
                fi.var_class[name] = _type_name(_field(v, "constructor")) or _callee_name(_field(v, "constructor"))
                fi.consts[name] = v
            elif v.type == "object":
                self._object(fi, v, name)
                fi.consts[name] = v
            elif v.type == "class":
                self._class(fi, v, name, [], sp)
            else:
                fi.consts[name] = v
            ann = _field(d, "type")
            if ann is not None and name not in fi.var_class and _type_name(ann):
                fi.var_class.setdefault(name, _type_name(ann))

    @staticmethod
    def _require_spec(v: Any) -> Optional[str]:
        v = _unwrap(v)
        if v is not None and v.type == "call_expression" and _t(_field(v, "function")) == "require":
            a = _args(v)
            return _str(a[0]) if a else None
        return None

    def _object(self, fi: TsFile, obj: Any, name: str) -> None:
        members: dict[str, str] = {}
        for c in obj.named_children:
            if c.type == "pair":
                key = _t(_field(c, "key")).strip("'\"")
                v = _unwrap(_field(c, "value"))
                if v is not None and v.type in FUNC_TYPES:
                    u = self._add_unit(fi, v, key, f"{name}.{key}", "method", span=c, cls=name,
                                       params=_field(v, "parameters"))
                    members[key] = u.id
            elif c.type == "method_definition":
                key = _t(_field(c, "name"))
                u = self._add_unit(fi, c, key, f"{name}.{key}", "method", cls=name, params=_field(c, "parameters"))
                members[key] = u.id
        if members:
            fi.objects[name] = members

    def _class(self, fi: TsFile, node: Any, name: str, decos: list[Any], span: Any) -> None:
        decos = list(decos) + [c for c in node.named_children if c.type == "decorator"]
        cu = self._add_unit(fi, node, name, name, "class", span=span, decos=decos)
        body_node = _field(node, "body")
        head = fi.src[span.start_byte:body_node.start_byte if body_node is not None else span.end_byte]
        cu.signature = re.sub(r"\s+", " ", head.decode("utf-8", "replace")).strip()[:200]
        fi.top[name] = cu.id
        fi.types[name] = node
        bases = []
        for h in node.named_children:
            if h.type == "class_heritage":
                for e in h.named_children:
                    if e.type == "extends_clause":
                        val = _field(e, "value")
                        if val is not None:
                            bases.append(_callee_name(val) or _t(val))
        self.class_bases[cu.id] = bases
        fields: dict[str, str] = {}
        body = _field(node, "body")
        pending: list[Any] = []
        for c in (body.named_children if body is not None else []):
            if c.type == "decorator":
                pending.append(c)
                continue
            own = [x for x in c.named_children if x.type == "decorator"]
            if c.type == "method_definition":
                mname = _t(_field(c, "name"))
                self._add_unit(fi, c, mname, f"{name}.{mname}", "method", cls=name, decos=pending + own,
                               params=_field(c, "parameters"))
                if mname == "constructor":
                    for p in (_field(c, "parameters").named_children if _field(c, "parameters") else []):
                        if any(x.type in ("accessibility_modifier", "readonly") for x in p.children) \
                                and _type_name(_field(p, "type")):
                            fields[_t(_field(p, "pattern"))] = _type_name(_field(p, "type"))
                    for sub in _walk(c):
                        if sub.type == "assignment_expression":
                            left, right = _field(sub, "left"), _unwrap(_field(sub, "right"))
                            if left is not None and _t(left).startswith("this.") and right is not None \
                                    and right.type == "new_expression":
                                fields[_t(left)[5:]] = _type_name(_field(right, "constructor")) or \
                                    _callee_name(_field(right, "constructor"))
            elif c.type == "public_field_definition":
                fname = _t(_field(c, "name"))
                v = _unwrap(_field(c, "value"))
                if v is not None and v.type in FUNC_TYPES:
                    self._add_unit(fi, v, fname, f"{name}.{fname}", "method", span=c, cls=name, decos=pending + own,
                                   params=_field(v, "parameters"))
                elif v is not None and v.type == "new_expression":
                    fields[fname] = _type_name(_field(v, "constructor")) or _callee_name(_field(v, "constructor"))
                elif _type_name(_field(c, "type")):
                    fields[fname] = _type_name(_field(c, "type"))
            pending = []
        self.class_fields[cu.id] = fields

    def _cjs_assignment(self, fi: TsFile, a: Any, span: Any) -> None:
        left, right = _t(_field(a, "left")), _unwrap(_field(a, "right"))
        if right is None:
            return
        if left == "module.exports":
            if right.type == "identifier":
                fi.exports["default"] = _t(right)
                fi.exports.setdefault("*", _t(right))
            elif right.type == "object":
                for c in right.named_children:
                    if c.type == "shorthand_property_identifier":
                        fi.exports[_t(c)] = _t(c)
                    elif c.type == "pair":
                        key = _t(_field(c, "key")).strip("'\"")
                        v = _unwrap(_field(c, "value"))
                        if v is not None and v.type == "identifier":
                            fi.exports[key] = _t(v)
                        elif v is not None and v.type in FUNC_TYPES:
                            self._func_unit(fi, v, key, c)
                            fi.exports[key] = key
                    elif c.type == "method_definition":
                        key = _t(_field(c, "name"))
                        self._func_unit(fi, c, key, c)
                        fi.exports[key] = key
            else:
                self._default_value(fi, right, span)
        else:
            m = re.fullmatch(r"(?:module\.)?exports\.([A-Za-z_$][\w$]*)", left)
            if m:
                key = m.group(1)
                if right.type == "identifier":
                    fi.exports[key] = _t(right)
                elif right.type in FUNC_TYPES:
                    self._func_unit(fi, right, key, span)
                    fi.exports[key] = key

    # ------------------------------------------------------------------
    # symbol resolution
    # ------------------------------------------------------------------
    def _resolve_file(self, fi: TsFile, spec: str) -> Optional[TsFile]:
        p = self.resolver.resolve(fi.path, spec)
        return self.files.get(p) if p else None

    def _export_target(self, fi: TsFile, name: str, depth: int = 0) -> Optional[tuple[TsFile, str]]:
        """(file, local name) that ``name`` exported from ``fi`` refers to, following re-exports."""
        if depth > 8:
            return None
        if name in fi.exports:
            local = fi.exports[name]
            if local in fi.imports and local not in fi.top and local not in fi.objects:
                return self._import_target(fi, local, depth + 1)
            return fi, local
        if name == "*":
            return None
        for spec, there, here in fi.reexports:
            if here == name:
                tf = self._resolve_file(fi, spec)
                if tf is not None:
                    return self._export_target(tf, there, depth + 1)
        for spec in fi.star:
            tf = self._resolve_file(fi, spec)
            if tf is not None:
                r = self._export_target(tf, name, depth + 1)
                if r:
                    return r
        if name in fi.top or name in fi.objects or name in fi.var_class:
            return fi, name       # a CommonJS file with ``exports.x`` resolved through ``top``
        return None

    def _import_target(self, fi: TsFile, local: str, depth: int = 0) -> Optional[tuple[TsFile, str]]:
        spec, name = fi.imports[local]
        tf = self._resolve_file(fi, spec)
        if tf is None:
            return None
        if name == "*":
            # a namespace import, or require() of a CommonJS module that exports one value
            if "*" in tf.exports:
                return tf, tf.exports["*"]
            return tf, "*"
        r = self._export_target(tf, name, depth)
        if r is None and name == "default" and "*" in tf.exports:
            return tf, tf.exports["*"]
        return r

    def _symbol(self, fi: TsFile, name: str) -> Optional[tuple[TsFile, str]]:
        """(file, local name) for a bare name seen from ``fi``."""
        if name in fi.top or name in fi.objects or name in fi.var_class or name in fi.types or name in fi.consts:
            return fi, name
        if name in fi.imports:
            return self._import_target(fi, name)
        return None

    def _class_uid(self, fi: TsFile, type_name: str) -> Optional[str]:
        if not type_name:
            return None
        head, _, rest = type_name.partition(".")
        if rest and head in fi.imports:
            tgt = self._import_target(fi, head)
            if tgt and tgt[1] == "*":
                tgt = self._export_target(tgt[0], rest)
                if tgt:
                    uid = tgt[0].top.get(tgt[1])
                    return uid if uid and self.graph.units[uid].kind == "class" else None
            return None
        s = self._symbol(fi, type_name)
        if not s:
            return None
        uid = s[0].top.get(s[1])
        return uid if uid and self.graph.units[uid].kind == "class" else None

    def _class_method(self, class_uid: str, method: str, depth: int = 0) -> Optional[str]:
        u = self.graph.units.get(class_uid)
        if u is None or depth > 5:
            return None
        cand = f"{u.file}::{u.qualname}.{method}"
        if cand in self.graph.units:
            return cand
        fi: TsFile = u._file  # type: ignore[attr-defined]
        for b in self.class_bases.get(class_uid, []):
            buid = self._class_uid(fi, b)
            if buid:
                r = self._class_method(buid, method, depth + 1)
                if r:
                    return r
        return None

    def _member_of(self, tf: TsFile, local: str, member: str) -> Optional[tuple[str, str]]:
        """``member`` of the value ``local`` in ``tf``: an object literal, an instance, a class (static)."""
        if local == "*":
            r = self._export_target(tf, member)
            if r:
                uid = r[0].top.get(r[1])
                if uid and self.graph.units[uid].kind != "class":
                    return uid, "exact"
            d = tf.exports.get("default")
            if d and d != "*":
                return self._member_of(tf, d, member)
            return None
        if local in tf.objects and member in tf.objects[local]:
            return tf.objects[local][member], "exact"
        if local in tf.var_class:
            cuid = self._class_uid(tf, tf.var_class[local])
            if cuid:
                m = self._class_method(cuid, member)
                if m:
                    return m, "likely"
        uid = tf.top.get(local)
        if uid and self.graph.units[uid].kind == "class":
            m = self._class_method(uid, member)
            if m:
                return m, "exact"
        if local in tf.imports:
            tgt = self._import_target(tf, local)
            if tgt and tgt != (tf, local):
                return self._member_of(tgt[0], tgt[1], member)
        return None

    def _callable(self, tf: TsFile, local: str) -> Optional[tuple[str, str]]:
        uid = tf.top.get(local)
        if uid is None:
            return None
        u = self.graph.units[uid]
        if u.kind == "class":
            ctor = self._class_method(uid, "constructor")
            return (ctor, "exact") if ctor else None
        return uid, "exact"

    def resolve_call(self, fi: TsFile, name: str, u: Optional[Unit] = None,
                     local_types: Optional[dict[str, str]] = None) -> list[tuple[str, str]]:
        local_types = local_types or {}
        if not name:
            return []
        clean = name.replace("()", "").replace("[]", "")
        parts = clean.split(".")
        cls_uid = None
        if u is not None and u.class_name:
            cls_uid = f"{u.file}::{u.class_name}" if f"{u.file}::{u.class_name}" in self.graph.units else None
        if parts[0] == "this" and len(parts) >= 2:
            if cls_uid and self.graph.units[cls_uid].kind == "class":
                if len(parts) == 2:
                    m = self._class_method(cls_uid, parts[1])
                    return [(m, "likely")] if m else []
                ftype = self.class_fields.get(cls_uid, {}).get(parts[1])
                if ftype is None:
                    ftype = local_types.get("this." + parts[1])
                if ftype and len(parts) == 3:
                    cu = self._class_uid(fi, ftype)
                    m = self._class_method(cu, parts[2]) if cu else None
                    if m:
                        return [(m, "likely")]
            elif u is not None and u.class_name and len(parts) == 2:
                # object literal service: this.other() inside { a() {...}, other() {...} }
                cand = f"{u.file}::{u.class_name}.{parts[1]}"
                if cand in self.graph.units:
                    return [(cand, "likely")]
        elif parts[0] == "super" and cls_uid and len(parts) == 2:
            for b in self.class_bases.get(cls_uid, []):
                buid = self._class_uid(fi, b)
                m = self._class_method(buid, parts[1]) if buid else None
                if m:
                    return [(m, "likely")]
            return []
        elif len(parts) == 1:
            s = self._symbol(fi, clean)
            if s:
                r = self._callable(*s)
                if r:
                    return [r]
            return []
        elif len(parts) == 2:
            head, member = parts
            if head in local_types:
                cu = self._class_uid(fi, local_types[head])
                m = self._class_method(cu, member) if cu else None
                if m:
                    return [(m, "likely")]
            s = self._symbol(fi, head)
            if s:
                r = self._member_of(s[0], s[1], member)
                if r:
                    return [r]
        elif len(parts) == 3 and parts[0] in fi.imports:
            tgt = self._import_target(fi, parts[0])
            if tgt and tgt[1] == "*":
                inner = self._export_target(tgt[0], parts[1])
                if inner:
                    r = self._member_of(inner[0], inner[1], parts[2])
                    if r:
                        return [r]
        last = parts[-1]
        if len(parts) >= 2 and not self.partial and last not in COMMON_METHODS and parts[0] not in GLOBAL_HINT:
            cands = [c for c in self.methods_by_name.get(last, []) if u is None or c != u.id]
            if len(cands) == 1:
                return [(cands[0], "inferred")]
        return []

    def _local_types(self, u: Unit) -> dict[str, str]:
        """Variable -> type name for typed parameters, ``x: T`` and ``x = new T()`` inside a unit."""
        out: dict[str, str] = {}
        fn = getattr(u, "_fn", None) or u._node  # type: ignore[attr-defined]
        params = _field(fn, "parameters")
        for p in (params.named_children if params is not None else []):
            if p.type in ("required_parameter", "optional_parameter"):
                tn = _type_name(_field(p, "type"))
                pat = _field(p, "pattern")
                if tn and pat is not None and pat.type == "identifier":
                    out[_t(pat)] = tn
        for sub in u._calls:  # type: ignore[attr-defined]
            if sub.type == "variable_declarator":
                nm = _field(sub, "name")
                if nm is None or nm.type != "identifier":
                    continue
                v = _unwrap(_field(sub, "value"))
                if v is not None and v.type == "new_expression":
                    out[_t(nm)] = _type_name(_field(v, "constructor")) or _callee_name(_field(v, "constructor"))
                elif _type_name(_field(sub, "type")):
                    out[_t(nm)] = _type_name(_field(sub, "type"))
        return out

    def find_symbol(self, name: str) -> list[Unit]:
        n = name.strip().replace("()", "")
        return [u for u in self.graph.units.values()
                if u.name == n or u.qualname == n or u.qualname.endswith("." + n) or u.id.endswith("::" + n)][:20]

    # ------------------------------------------------------------------
    # finish: routes, calls, entrypoints
    # ------------------------------------------------------------------
    def finish(self) -> None:
        for fi in list(self.files.values()):
            try:
                self._scan_registrations(fi)
            except Exception as e:  # noqa: BLE001
                self.errors.append(f"{fi.path}: {e}")
        for fi in self.files.values():
            self._assign_nodes(fi)
        pub = {n for r in self.rules.items("publish_call", "typescript") for n in r.get("names", [])}
        for u in list(self.graph.units.values()):
            if u.kind == "class":
                continue
            try:
                self._collect_calls(u, pub)
            except Exception as e:  # noqa: BLE001
                self.errors.append(f"{u.id}: {e}")
        eps: list[EntryCandidate] = []
        for step in (self._route_entries, self._file_route_entries, self._server_actions, self._nest_entries,
                     self._consumer_entries):
            try:
                eps.extend(step())
            except Exception as e:  # noqa: BLE001
                self.errors.append(f"entrypoints: {e}")
        seen: set[tuple[str, str]] = set()
        out = []
        for e in sorted(eps, key=lambda e: (e.file, e.line, e.label)):
            if classify_path(e.file) in ("test", "generated"):
                continue                # a handler wired up inside a test is not how the app is entered
            if (e.unit_id, e.label) not in seen:
                seen.add((e.unit_id, e.label))
                out.append(e)
        self.graph.entrypoints = out

    def _assign_nodes(self, fi: TsFile) -> None:
        """Give each call, ``new`` and declarator to the innermost unit around it (one sweep per file)."""
        units = sorted((u for u in self.graph.by_file.get(fi.path, []) if u.kind != "class"),
                       key=lambda u: (u._node.start_byte, -u._node.end_byte))  # type: ignore[attr-defined]
        nodes = sorted(fi.calls + fi.news + fi.vars, key=lambda n: (n.start_byte, -n.end_byte))
        stack: list[Unit] = []
        i = 0
        for n in nodes:
            while i < len(units) and units[i]._node.start_byte <= n.start_byte:  # type: ignore[attr-defined]
                while stack and stack[-1]._node.end_byte <= units[i]._node.start_byte:  # type: ignore[attr-defined]
                    stack.pop()
                stack.append(units[i])
                i += 1
            while stack and stack[-1]._node.end_byte < n.end_byte:  # type: ignore[attr-defined]
                stack.pop()
            if stack:
                stack[-1]._calls.append(n)  # type: ignore[attr-defined]

    def _collect_calls(self, u: Unit, pub: set[str]) -> None:
        fi: TsFile = u._file  # type: ignore[attr-defined]
        local_types = self._local_types(u)
        for sub in u._calls:  # type: ignore[attr-defined]
            if sub.type == "call_expression":
                fn = _field(sub, "function")
                if fn is None or fn.type == "import":
                    continue
                name = _callee_name(fn)
                if not name or name == "require":
                    continue
                call = Call(name=name, line=_ln(sub))
                last = name.replace("()", "").split(".")[-1]
                args = _args(sub)
                if last in pub and args:
                    topic = _str(args[0])
                    if topic:
                        call.kind, call.topic = "publish", topic
                call.targets = self.resolve_call(fi, name, u, local_types)
                u.calls.append(call)
            elif sub.type == "new_expression":
                ctor = _field(sub, "constructor")
                cname = _callee_name(ctor)
                cu = self._class_uid(fi, cname) if cname else None
                m = self._class_method(cu, "constructor") if cu else None
                if m:
                    u.calls.append(Call(name=f"new {cname}", line=_ln(sub), targets=[(m, "exact")]))
        u.calls.sort(key=lambda c: c.line)

    # -- registrations (routes, mounts, subscriptions) ---------------------
    def _route_config(self) -> list[dict[str, Any]]:
        out = []
        for r in self.rules.items("route_call", "typescript"):
            out.append({"framework": str(r.get("framework", "express")),
                        "packages": list(r.get("packages", [])),
                        "methods": [m.lower() for m in r.get("methods", [])],
                        "receivers": list(r.get("receivers", [])),
                        "ctors": list(r.get("ctors", [])),
                        "mount": list(r.get("mount", []))})
        return out

    def _is_router_ctor(self, name: str) -> bool:
        return any(match_any(name, c["ctors"]) for c in self._route_cfg)

    def _framework_for(self, fi: TsFile, receiver_ctor: str = "") -> str:
        specs = {s for s, _ in fi.imports.values()}
        for c in self._route_cfg:
            if any(s == p or s.startswith(p + "/") for s in specs for p in c["packages"]):
                return c["framework"]
        for c in self._route_cfg:
            if receiver_ctor and match_any(receiver_ctor, c["ctors"]):
                return c["framework"]
        if self._repo_framework is None:
            used = {s for f in self.files.values() for s, _ in f.imports.values()}
            self._repo_framework = next((c["framework"] for c in self._route_cfg
                                         if any(s == p or s.startswith(p + "/") for s in used for p in c["packages"])),
                                        self._route_cfg[0]["framework"] if self._route_cfg else "express")
        return self._repo_framework

    def _is_router_chain(self, n: Any) -> bool:
        """``Router()``, ``express()``, ``new Hono()``, or a ``.use(...)`` / ``.get(...)`` chain on one."""
        n = _unwrap(n)
        for _ in range(40):
            if n is None or n.type not in ("call_expression", "new_expression"):
                return False
            callee = _field(n, "function") or _field(n, "constructor")
            if self._is_router_ctor(_callee_name(callee)):
                return True
            if callee is None or callee.type != "member_expression":
                return False
            n = _unwrap(_field(callee, "object"))
        return False

    def _router_id(self, fi: TsFile, node: Any, depth: int = 0) -> Optional[tuple[str, str]]:
        """A stable identity for the router or app object ``node`` refers to, across files.

        ``(file, "@<byte>")`` names the ``Router()`` / ``express()`` call that made it, so
        ``const router = Router()`` in one file meets ``import routes from './routes'`` and ``app.use(routes)``
        in another. ``(file, name)`` names a parameter or field called like a router (``app``, ``fastify``,
        ``this.router``). Anything else is None.
        """
        n = _unwrap(node)
        if n is None or depth > 10:
            return None
        if n.type == "identifier":
            name = _t(n)
            if name in fi.consts:
                return self._router_id(fi, fi.consts[name], depth + 1)
            if name in fi.imports:
                tgt = self._import_target(fi, name)
                if tgt is None:
                    return None
                tf, local = tgt
                if local == "default" and tf.default_node is not None:
                    return self._router_id(tf, tf.default_node, depth + 1)
                if local in tf.consts:
                    return self._router_id(tf, tf.consts[local], depth + 1)
                return None
            if any(match_any(name, c["receivers"]) for c in self._route_cfg):
                return fi.path, name
            return None
        if n.type == "member_expression":
            prop = _t(_field(n, "property"))
            if any(match_any(prop, c["receivers"]) for c in self._route_cfg):
                return fi.path, _callee_name(n)
            return None
        if n.type in ("call_expression", "new_expression"):
            callee = _field(n, "function") or _field(n, "constructor")
            if self._is_router_ctor(_callee_name(callee)):
                return fi.path, f"@{n.start_byte}"
            if callee is not None and callee.type == "member_expression":
                prop = _t(_field(callee, "property"))
                chainable = {m for c in self._route_cfg for m in c["mount"] + c["methods"]} | {"routes", "middleware"}
                if prop in chainable or prop.lower() in chainable:
                    return self._router_id(fi, _field(callee, "object"), depth + 1)
        return None

    def _receiver_ok(self, fi: TsFile, recv_node: Any) -> tuple[Optional[tuple[str, str]], str]:
        """(router identity, its constructor name) when ``recv_node`` is a router or app, else (None, "")."""
        rid = self._router_id(fi, recv_node)
        if rid is None:
            return None, ""
        ctor = ""
        n = _unwrap(recv_node)
        v = _unwrap(fi.consts.get(_t(n))) if n is not None and n.type == "identifier" else None
        while v is not None and v.type in ("call_expression", "new_expression"):
            callee = _field(v, "function") or _field(v, "constructor")
            if self._is_router_ctor(_callee_name(callee)):
                ctor = _callee_name(callee)
                break
            v = _unwrap(_field(callee, "object")) if callee is not None and callee.type == "member_expression" else None
        return rid, ctor

    @staticmethod
    def _route_path(n: Any) -> Optional[str]:
        s = _str(n)
        if s is None or not (s.startswith("/") or s == "*"):
            return None
        return s

    def _scan_registrations(self, fi: TsFile) -> None:
        methods = {m for c in self._route_cfg for m in c["methods"]}
        mounts = {m for c in self._route_cfg for m in c["mount"]}
        subs = self.rules.items("subscribe_call", "typescript")
        sub_names = {n for r in subs for n in r.get("names", [])}
        workers = {n for r in self.rules.items("worker_ctor", "typescript") for n in r.get("names", [])}
        for sub in fi.news + fi.calls:
            if sub.type == "new_expression":
                cname = _callee_name(_field(sub, "constructor"))
                args = _args(sub)
                if cname.split(".")[-1] in workers and len(args) >= 2 and _str(args[0]) \
                        and self._sub_ok(fi, sub, args[1]):
                    self._add_sub(fi, sub, _str(args[0]) or "", args[1], "bullmq")
                continue
            if sub.type != "call_expression":
                continue
            fn = _field(sub, "function")
            if fn is None or fn.type != "member_expression":
                continue
            prop = _t(_field(fn, "property"))
            obj = _unwrap(_field(fn, "object"))
            args = _args(sub)
            if prop.lower() in methods and args:
                path = self._route_path(args[0])
                recv_node = obj
                if path is None and obj is not None and obj.type == "call_expression":
                    # router.route('/x').get(handler).post(handler)
                    chain = obj
                    while chain is not None and chain.type == "call_expression":
                        f2 = _field(chain, "function")
                        if f2 is not None and f2.type == "member_expression" and _t(_field(f2, "property")) == "route":
                            a2 = _args(chain)
                            path = self._route_path(a2[0]) if a2 else None
                            recv_node = _unwrap(_field(f2, "object"))
                            break
                        chain = _unwrap(_field(f2, "object")) if f2 is not None and f2.type == "member_expression" else None
                    if path is not None:
                        self._add_route(fi, sub, prop, path, recv_node, args)
                    continue
                if path is not None and len(args) >= 2:
                    self._add_route(fi, sub, prop, path, recv_node, args[1:])
                continue
            if prop == "route" and len(args) == 1 and _unwrap(args[0]).type == "object":
                # fastify.route({ method: 'POST', url: '/x', handler })
                o = _unwrap(args[0])
                vals = {}
                for p in o.named_children:
                    if p.type == "pair":
                        vals[_t(_field(p, "key"))] = _field(p, "value")
                    elif p.type == "shorthand_property_identifier":
                        vals[_t(p)] = p
                    elif p.type == "method_definition" and _t(_field(p, "name")) == "handler":
                        vals["handler"] = p
                mnode, unode, h = vals.get("method"), vals.get("url") or vals.get("path"), vals.get("handler")
                method = _str(mnode) if mnode is not None else None
                if mnode is not None and mnode.type == "array":
                    method = ",".join(_str(x) or "" for x in mnode.named_children)
                path = self._route_path(unode) if unode is not None else None
                if method and path and h is not None:
                    self._add_route(fi, sub, method, path, obj, [h])
                continue
            if prop in mounts and args and obj is not None:
                # app.use('/api', router), app.use(router), app.route('/api', sub), router.use('/x', sub.routes())
                prefix = _str(args[0]) if len(args) >= 2 else ""
                if prefix is not None:
                    parent, _ = self._receiver_ok(fi, obj)
                    for target in args[1:] if len(args) >= 2 else args:
                        child = self._router_id(fi, target)
                        if parent and child and child != parent:
                            self.mounts.append((parent, prefix, child))
                continue
            if prop == "setGlobalPrefix" and args and _str(args[0]) is not None \
                    and classify_path(fi.path) not in ("test", "generated"):
                self.global_prefixes.append((posixpath.dirname(fi.path), "/" + (_str(args[0]) or "").strip("/")))
                continue
            if prop in sub_names and len(args) >= 2 and _str(args[0]):
                last = args[-1]
                lu = _unwrap(last)
                if lu is not None and (lu.type in FUNC_TYPES or lu.type in ("identifier", "member_expression")) \
                        and self._sub_ok(fi, sub, last):
                    self._add_sub(fi, sub, _str(args[0]) or "", last, "node")

    def _add_sub(self, fi: TsFile, call: Any, topic: str, handler: Any, framework: str) -> None:
        h = _unwrap(handler)
        if h is not None and h.type in FUNC_TYPES and (fi.path, *_key(h)) not in self.unit_nodes:
            label = f'on "{topic}"'
            u = self._add_unit(fi, h, label, label, "function", params=_field(h, "parameters"))
            u._fn = h  # type: ignore[attr-defined]
        self.subs.append((fi, _ln(call), topic, handler, framework))

    def _sub_ok(self, fi: TsFile, call: Any, handler: Any) -> bool:
        """An inline handler counts only at module level, so a stream's ``.on('data', ...)`` inside a function
        never splits that function into pieces; a named handler counts anywhere."""
        h = _unwrap(handler)
        if h is not None and h.type in FUNC_TYPES:
            return self._unit_containing(fi, _ln(call)) is None
        return True

    def _add_route(self, fi: TsFile, call: Any, method: str, path: str, recv_node: Any, rest: list[Any]) -> None:
        recv, ctor = self._receiver_ok(fi, recv_node) if recv_node is not None else (None, "")
        if recv is None or not rest:
            return
        handler = rest[-1]
        h = _unwrap(handler)
        if h is None or not (h.type in FUNC_TYPES or h.type in ("identifier", "member_expression", "call_expression",
                                                                  "method_definition")):
            return
        method = method.upper()
        r = _Route(file=fi, line=_ln(call), method=method, path=path, receiver=recv, handler=handler,
                   extra_args=list(rest[:-1]), framework=self._framework_for(fi, ctor))
        if h.type in FUNC_TYPES or h.type == "method_definition":
            label = f"{method} {path}"
            u = self._add_unit(fi, h, label, label, "function", params=_field(h, "parameters"))
            u.start = _ln(call)
            u._fn = h  # type: ignore[attr-defined]
            r.inline_uid = u.id
        self.routes.append(r)

    def _unit_containing(self, fi: TsFile, line: int) -> Optional[Unit]:
        return self.graph.unit_at(fi.path, line, ("function", "method"))

    def _handler_uid(self, fi: TsFile, handler: Any) -> Optional[str]:
        h = _unwrap(handler)
        if h is None:
            return None
        if h.type == "call_expression":
            # asyncHandler(createOrder) / catchAsync(ctrl.create)
            inner = next((a for a in _args(h) if _unwrap(a).type in ("identifier", "member_expression")), None)
            return self._handler_uid(fi, inner) if inner is not None else None
        name = _callee_name(h)
        targets = self.resolve_call(fi, name)
        if targets:
            return targets[0][0]
        last = name.split(".")[-1]
        hits = [u.id for u in self.graph.units.values() if u.name == last and u.kind != "class"]
        return hits[0] if len(hits) == 1 else None

    def _prefix(self, router: Optional[tuple[str, str]], depth: int = 0) -> str:
        """Path prefix of ``router`` from where it is mounted (the first mount wins, so the label is stable)."""
        if router is None or depth > 6:
            return ""
        for parent, prefix, child in self.mounts:
            if child == router:
                inner = prefix.strip("/")
                return self._prefix(parent, depth + 1) + ("/" + inner if inner else "")
        return ""

    def _route_entries(self) -> list[EntryCandidate]:
        out = []
        for r in self.routes:
            uid = r.inline_uid or self._handler_uid(r.file, r.handler)
            if uid is None:
                continue
            prefix = self._prefix(r.receiver)
            path = "/" + "/".join(s for s in (prefix + "/" + r.path).split("/") if s) if r.path != "*" else (prefix or "") + "/*"
            if r.path.endswith("/") and len(r.path) > 1:
                path += "/"
            label = f"{r.method} {path}"
            if r.inline_uid:
                # an inline handler is named by its full route once the mount prefix is known
                self.graph.units[uid].name = self.graph.units[uid].qualname = label
            shape, src = self._route_shape(r, uid, path)
            out.append(EntryCandidate(unit_id=uid, kind="http_route", label=label, framework=r.framework,
                                      file=r.file.path, line=r.line, input_shape=shape, shape_source=src))
        return out

    def _file_route_entries(self) -> list[EntryCandidate]:
        out = []
        for rule in self.rules.items("file_route", "typescript"):
            prx = re.compile(rule["path_regex"])
            for fi in self.files.values():
                m = prx.search(fi.path)
                if not m:
                    continue
                segs = [s for s in m.group(1).split("/") if s and not (s.startswith("(") and s.endswith(")"))
                        and not s.startswith("@")]
                url = "/" + "/".join(segs)
                if rule.get("export") == "default" or rule.get("method"):
                    tgt = self._export_target(fi, "default")
                    uid = self._callable(*tgt)[0] if tgt and self._callable(*tgt) else None
                    if uid is None:
                        continue
                    method = str(rule.get("method") or "ANY")
                    found = self._compared_methods(self.graph.units[uid])
                    if method == "ANY" and len(found) == 1:
                        method = found[0]
                    u = self.graph.units[uid]
                    shape, src = self._handler_shape(u, url)
                    out.append(EntryCandidate(unit_id=uid, kind="http_route", label=f"{method} {url}",
                                              framework=str(rule.get("framework", "nextjs")), file=fi.path,
                                              line=u.start, input_shape=shape, shape_source=src))
                    continue
                for meth in rule.get("methods", list(HTTP_METHODS)):
                    tgt = self._export_target(fi, meth)
                    c = self._callable(*tgt) if tgt else None
                    if not c:
                        continue
                    u = self.graph.units[c[0]]
                    shape, src = self._handler_shape(u, url)
                    out.append(EntryCandidate(unit_id=u.id, kind="http_route", label=f"{meth} {url}",
                                              framework=str(rule.get("framework", "nextjs")), file=fi.path,
                                              line=u.start, input_shape=shape, shape_source=src))
        return out

    def _compared_methods(self, u: Unit) -> list[str]:
        found: list[str] = []
        for sub in _walk(u._node):  # type: ignore[attr-defined]
            if sub.type == "binary_expression":
                left, right = _field(sub, "left"), _field(sub, "right")
                for a, b in ((left, right), (right, left)):
                    if a is not None and _t(a).endswith(".method") and _str(b) and _str(b).upper() in HTTP_METHODS:
                        found.append((_str(b) or "").upper())
            elif sub.type == "switch_statement" and _t(_field(sub, "value")).strip("() ").endswith(".method"):
                for case in _walk(_field(sub, "body")):
                    if case.type == "switch_case":
                        v = _str(_field(case, "value"))
                        if v and v.upper() in HTTP_METHODS:
                            found.append(v.upper())
        return list(dict.fromkeys(found))

    def _server_actions(self) -> list[EntryCandidate]:
        out = []
        for fi in self.files.values():
            names: list[tuple[str, str]] = []
            if fi.use_server:
                for exp, local in fi.exports.items():
                    if exp == "*":
                        continue
                    uid = fi.top.get(local)
                    if uid and self.graph.units[uid].kind == "function":
                        names.append((exp if exp != "default" else self.graph.units[uid].name, uid))
            for local, uid in fi.top.items():
                u = self.graph.units[uid]
                fn = getattr(u, "_fn", None)
                if u.kind == "function" and fn is not None and _directive(_field(fn, "body")) == "use server":
                    names.append((local, uid))
            for name, uid in dict.fromkeys(names):
                u = self.graph.units[uid]
                shape = "\n".join(f"{p.name}: {p.annotation or 'any'}" for p in u.params)
                out.append(EntryCandidate(unit_id=uid, kind="http_route", label=f"POST server action {name}",
                                          framework="nextjs", file=fi.path, line=u.start, input_shape=shape,
                                          shape_source="action parameters" if shape else ""))
        return out

    def _nest_entries(self) -> list[EntryCandidate]:
        cfg = self.rules.table("controller", "typescript")
        if not cfg:
            return []
        route_decos = set(cfg.get("route_decorators", ["Get", "Post", "Put", "Patch", "Delete", "All", "Head", "Options"]))
        consumer_decos = set(cfg.get("consumer_decorators", ["EventPattern", "MessagePattern", "OnEvent", "Process"]))
        job_decos = set(cfg.get("job_decorators", ["Cron", "Interval", "Timeout"]))
        gql_decos = set(cfg.get("graphql_decorators", ["Query", "Mutation", "Subscription"]))
        ctl_decos = set(cfg.get("controller_decorators", ["Controller"]))
        resolver_decos = set(cfg.get("resolver_decorators", ["Resolver"]))
        processor_decos = set(cfg.get("processor_decorators", ["Processor"]))
        out: list[EntryCandidate] = []
        for cu in [u for u in self.graph.units.values() if u.kind == "class"]:
            fi: TsFile = cu._file  # type: ignore[attr-defined]
            cdecos = {_decorator_name(d): d for d in getattr(cu, "_decos", [])}
            ctl = next((cdecos[n] for n in cdecos if n in ctl_decos), None)
            prefix = ""
            if ctl is not None:
                a = _decorator_args(ctl)
                if a:
                    v = _unwrap(a[0])
                    if v.type == "object":
                        for p in v.named_children:
                            if p.type == "pair" and _t(_field(p, "key")) == "path":
                                prefix = _str(_field(p, "value")) or ""
                    else:
                        prefix = _str(v) or ""
            is_resolver = any(n in resolver_decos for n in cdecos)
            processor = next((cdecos[n] for n in cdecos if n in processor_decos), None)
            for mu in [x for x in self.graph.by_file.get(cu.file, []) if x.kind == "method" and x.class_name == cu.qualname]:
                for d in getattr(mu, "_decos", []):
                    dn = _decorator_name(d)
                    args = _decorator_args(d)
                    arg0 = _str(args[0]) if args else None
                    if dn in route_decos and ctl is not None:
                        parts = [self._global_prefix(cu.file), prefix, arg0 or ""]
                        route = "/" + "/".join(s for p in parts for s in p.split("/") if s)
                        shape, src = self._nest_shape(mu, route)
                        out.append(EntryCandidate(unit_id=mu.id, kind="http_route", label=f"{dn.upper()} {route}",
                                                  framework="nestjs", file=cu.file, line=_ln(d),
                                                  input_shape=shape, shape_source=src))
                    elif dn in gql_decos and is_resolver:
                        shape, src = self._nest_shape(mu, "")
                        out.append(EntryCandidate(unit_id=mu.id, kind="http_route",
                                                  label=f"{dn.upper()} {arg0 or mu.name}", framework="nestjs",
                                                  file=cu.file, line=_ln(d), input_shape=shape, shape_source=src))
                    elif dn in consumer_decos and arg0:
                        mu.topics.append(arg0)
                        out.append(EntryCandidate(unit_id=mu.id, kind="consumer", label=f'{mu.qualname} on "{arg0}"',
                                                  framework="nestjs", file=cu.file, line=_ln(d), topic=arg0))
                    elif dn in job_decos:
                        what = _t(args[0]) if args else ""
                        out.append(EntryCandidate(unit_id=mu.id, kind="job",
                                                  label=f"{dn.lower()} {mu.qualname}" + (f" ({what[:40]})" if what else ""),
                                                  framework="nestjs", file=cu.file, line=_ln(d)))
                if processor is not None and mu.name == "process" and not any(
                        _decorator_name(d) in consumer_decos for d in getattr(mu, "_decos", [])):
                    pa = _decorator_args(processor)
                    q = _str(pa[0]) if pa else None
                    if q:
                        mu.topics.append(q)
                        out.append(EntryCandidate(unit_id=mu.id, kind="consumer", label=f'{mu.qualname} on "{q}"',
                                                  framework="bullmq", file=cu.file, line=mu.start, topic=q))
        return out

    def _global_prefix(self, path: str) -> str:
        """NestJS ``app.setGlobalPrefix`` for the controller at ``path``: a call in the same package (the nearest
        folder with a package.json) applies, and among several the one whose folder shares most of ``path``."""
        def package_of(f: str) -> str:
            return max((d for d in self.resolver.package_dirs if not d or f.startswith(d + "/")), key=len, default="")

        mine = package_of(path)
        best, best_score = "", -1
        for d, p in self.global_prefixes:
            if package_of(d + "/x") != mine:
                continue
            score = len(posixpath.commonpath([d, path])) if d else 0
            if score > best_score:
                best, best_score = p, score
        return best

    def _consumer_entries(self) -> list[EntryCandidate]:
        out = []
        for fi, line, topic, handler, fw in self.subs:
            h = _unwrap(handler)
            uid: Optional[str]
            if h is not None and h.type in FUNC_TYPES:
                uid = self.unit_nodes.get((fi.path, *_key(h)))
            else:
                uid = self._handler_uid(fi, handler)
            if uid is None:
                continue
            u = self.graph.units[uid]
            if topic not in u.topics:
                u.topics.append(topic)
            label = u.qualname if u.qualname == f'on "{topic}"' else f'{u.qualname} on "{topic}"'
            out.append(EntryCandidate(unit_id=uid, kind="consumer", label=label,
                                      framework=fw, file=fi.path, line=line, topic=topic))
        return out

    # ------------------------------------------------------------------
    # request shapes
    # ------------------------------------------------------------------
    def _type_node(self, fi: TsFile, name: str) -> Optional[tuple[TsFile, Any]]:
        s = self._symbol(fi, name.split("<")[0].strip())
        if not s:
            return None
        tf, local = s
        if local in tf.types:
            return tf, tf.types[local]
        if local in tf.consts:
            return tf, tf.consts[local]
        return None

    def _fields_of(self, fi: TsFile, node: Any, depth: int = 0) -> tuple[list[tuple[str, str, bool]], str]:
        """[(field, type text, optional)] and a description for an interface, type, class or zod schema."""
        if node is None or depth > 3:
            return [], ""
        t = node.type
        if t == "interface_declaration":
            fields = self._prop_sigs(_field(node, "body"))
            for h in node.named_children:
                if h.type == "extends_type_clause":
                    for b in h.named_children:
                        tn = self._type_node(fi, _type_name(b) or _t(b))
                        if tn:
                            fields = self._fields_of(tn[0], tn[1], depth + 1)[0] + fields
            return fields, f"TS type {_t(_field(node, 'name'))}"
        if t == "type_alias_declaration":
            name = _t(_field(node, "name"))
            val = _field(node, "value")
            m = re.search(r"z\.(?:infer|input|output)<\s*typeof\s+([A-Za-z_$][\w$]*)\s*>", _t(val))
            if m:
                tn = self._type_node(fi, m.group(1))
                if tn:
                    f, d = self._fields_of(tn[0], tn[1], depth + 1)
                    return f, d
            return self._type_value_fields(fi, val, depth), f"TS type {name}"
        if t in ("class_declaration", "abstract_class_declaration", "class"):
            name = _t(_field(node, "name"))
            fields = []
            body = _field(node, "body")
            for c in (body.named_children if body is not None else []):
                if c.type == "public_field_definition" and not any(x.type == "static" for x in c.children):
                    opt = any(x.type == "?" for x in c.children) or any(
                        _decorator_name(x) == "IsOptional" for x in c.named_children if x.type == "decorator")
                    fields.append((_t(_field(c, "name")), _ann_text(_field(c, "type")) if _field(c, "type") else "any", opt))
            return fields, f"DTO class {name}"
        # zod: const schema = z.object({...}) (maybe with .strict() and friends)
        obj = self._zod_object(node)
        if obj is not None:
            return self._zod_fields(obj), "zod schema"
        if t in ("object_type", "intersection_type"):
            return self._type_value_fields(fi, node, depth), ""
        return [], ""

    def _type_value_fields(self, fi: TsFile, val: Any, depth: int) -> list[tuple[str, str, bool]]:
        if val is None:
            return []
        if val.type == "object_type":
            return self._prop_sigs(val)
        if val.type == "intersection_type":
            out = []
            for c in val.named_children:
                out += self._type_value_fields(fi, c, depth + 1)
            return out
        tn = _type_name(val)
        if tn:
            r = self._type_node(fi, tn)
            if r:
                return self._fields_of(r[0], r[1], depth + 1)[0]
        return []

    @staticmethod
    def _prop_sigs(body: Any) -> list[tuple[str, str, bool]]:
        out = []
        for c in (body.named_children if body is not None else []):
            if c.type == "property_signature":
                out.append((_t(_field(c, "name")), _ann_text(_field(c, "type")) if _field(c, "type") else "any",
                            any(x.type == "?" for x in c.children)))
        return out

    @staticmethod
    def _zod_object(node: Any) -> Optional[Any]:
        n = _unwrap(node)
        while n is not None and n.type == "call_expression":
            fn = _field(n, "function")
            name = _callee_name(fn)
            if name.endswith(".object") or name.endswith(".strictObject") or name == "object":
                a = _args(n)
                return _unwrap(a[0]) if a and _unwrap(a[0]).type == "object" else None
            n = _unwrap(_field(fn, "object")) if fn is not None and fn.type == "member_expression" else None
        return None

    @staticmethod
    def _zod_fields(obj: Any) -> list[tuple[str, str, bool]]:
        out = []
        for p in obj.named_children:
            if p.type != "pair":
                continue
            v = re.sub(r"\s+", "", _t(_field(p, "value")))
            opt = bool(re.search(r"\.(optional|nullish|default)\(", v))
            m = re.match(r"z\.(\w+)", v)
            kind = m.group(1) if m else v[:30]
            if kind == "string":
                for fmt in ("email", "url", "uuid", "datetime", "date"):
                    if f".{fmt}(" in v:
                        kind = fmt
                        break
            out.append((_t(_field(p, "key")).strip("'\""), kind, opt))
        return out

    def _zod_in(self, fi: TsFile, nodes: Iterable[Any]) -> Optional[tuple[list[tuple[str, str, bool]], str]]:
        """A zod schema used to parse input in these nodes: ``Schema.parse(...)``, ``validate(Schema)``."""
        for n in nodes:
            for sub in _walk(n):
                if sub.type != "call_expression":
                    continue
                name = _callee_name(_field(sub, "function"))
                cands = []
                if re.search(r"\.(parse|safeParse|parseAsync|safeParseAsync)$", name):
                    cands.append(name.rsplit(".", 1)[0])
                cands += [_t(a) for a in _args(sub) if a.type == "identifier"]
                for c in cands:
                    if "." in c or "(" in c:
                        continue
                    tn = self._type_node(fi, c)
                    if tn and self._zod_object(tn[1]) is not None:
                        return self._zod_fields(self._zod_object(tn[1])), f"zod schema {c}"
        return None

    def _body_type(self, u: Unit) -> Optional[tuple[list[tuple[str, str, bool]], str]]:
        fi: TsFile = u._file  # type: ignore[attr-defined]
        fn = getattr(u, "_fn", None) or u._node  # type: ignore[attr-defined]
        params = _field(fn, "parameters")
        for p in (params.named_children if params is not None else []):
            ann = _field(p, "type")
            tnode = ann.named_children[0] if ann is not None and ann.named_children else None
            if tnode is None or tnode.type != "generic_type":
                continue
            base = _type_name(tnode)
            targs = next((c for c in tnode.named_children if c.type == "type_arguments"), None)
            items = targs.named_children if targs is not None else []
            if base.endswith("Request") and len(items) >= 3:                   # express Request<P, Res, Body>
                f = self._type_value_fields(fi, items[2], 0)
                if f:
                    return f, f"TS type {_t(items[2])}"
            if items and items[0].type == "object_type":                        # FastifyRequest<{ Body: X }>
                for name, ttext, _ in self._prop_sigs(items[0]):
                    if name == "Body":
                        tn = self._type_node(fi, ttext)
                        if tn:
                            f, d = self._fields_of(tn[0], tn[1])
                            if f:
                                return f, d or f"TS type {ttext}"
        for sub in _walk(u._node):  # type: ignore[attr-defined]
            text = _t(sub)
            if sub.type == "as_expression" and re.search(r"(\.body\b|\.json\(\))", text):
                tn = _type_name(sub.named_children[-1]) if sub.named_children else ""
                r = self._type_node(fi, tn) if tn else None
                if r:
                    f, d = self._fields_of(r[0], r[1])
                    if f:
                        return f, d
            if sub.type == "variable_declarator":
                v = _t(_field(sub, "value"))
                if not re.search(r"(\breq(uest)?\.body\b|\.json\(\)|\bctx\.request\.body\b|\bc\.req\.json\(\))", v):
                    continue
                tn = _type_name(_field(sub, "type"))
                if tn:
                    r = self._type_node(fi, tn)
                    if r:
                        f, d = self._fields_of(r[0], r[1])
                        if f:
                            return f, d
                nm = _field(sub, "name")
                if nm is not None and nm.type == "object_pattern":
                    names = []
                    for c in nm.named_children:
                        if c.type == "shorthand_property_identifier_pattern":
                            names.append(_t(c))
                        elif c.type in ("pair_pattern", "object_assignment_pattern"):
                            k = _field(c, "key") or _field(c, "left")
                            names.append(_t(k))
                    if names:
                        return [(n, "any", False) for n in names], "inferred from the handler"
        return None

    def _render(self, fields: list[tuple[str, str, bool]], desc: str, path: str) -> str:
        body = []
        owner = desc.split(" ")[-1] if desc and not desc.startswith("inferred") else ""
        for i, (fname, ftype, opt) in enumerate(fields[:40]):
            comma = "," if i < len(fields) - 1 else ""
            note = (f"{owner}.{fname} " if owner else "") + f"({ftype})" + (", optional" if opt else ", required")
            body.append(f'  "{fname}": {_sample(fname, ftype)}{comma}'.ljust(38) + f"  // {note}")
        text = "{\n" + "\n".join(body) + "\n}" if body else ""
        return text

    def _path_params(self, path: str) -> list[str]:
        names = re.findall(r":([A-Za-z_]\w*)", path) + re.findall(r"\[(?:\.\.\.)?([A-Za-z_]\w*)\]", path)
        return [f"path {n}: string" for n in dict.fromkeys(names)]

    def _handler_shape(self, u: Unit, path: str, extra: Iterable[Any] = (), extra_file: Optional[TsFile] = None
                       ) -> tuple[str, str]:
        fi: TsFile = u._file  # type: ignore[attr-defined]
        extra = list(extra)
        found = (self._zod_in(extra_file or fi, extra) if extra else None) \
            or self._zod_in(fi, [u._node]) or self._body_type(u)  # type: ignore[attr-defined]
        text, src = "", ""
        if found and found[0]:
            text, src = self._render(found[0], found[1], path), found[1]
        pp = self._path_params(path)
        if pp:
            text = (text + "\n" if text else "") + "\n".join(pp)
        if not src:
            src = "inferred from the route" if text else ""
        return text, src

    def _route_shape(self, r: _Route, uid: str, path: str) -> tuple[str, str]:
        return self._handler_shape(self.graph.units[uid], path, r.extra_args, r.file)

    def _nest_shape(self, u: Unit, route: str) -> tuple[str, str]:
        fi: TsFile = u._file  # type: ignore[attr-defined]
        text, srcs, extra = "", [], []
        for p in u.params:
            if p.default_call in ("Body", "Args") and p.annotation:
                tn = self._type_node(fi, p.annotation.split("<")[0])
                if tn:
                    f, d = self._fields_of(tn[0], tn[1])
                    if f:
                        text = self._render(f, d, route)
                        srcs.append(d)
            elif p.default_call == "Param":
                extra.append(f"path {p.name}: {p.annotation or 'string'}")
            elif p.default_call == "Query":
                extra.append(f"query {p.name}: {p.annotation or 'any'}")
        if not srcs:
            z = self._zod_in(fi, [u._node])  # type: ignore[attr-defined]
            if z:
                text = self._render(z[0], z[1], route)
                srcs.append(z[1])
        for pp in self._path_params(route):
            if pp.split(":")[0] not in {e.split(":")[0] for e in extra}:
                extra.append(pp)
        if extra:
            text = (text + "\n" if text else "") + "\n".join(extra)
        return text, ", ".join(srcs) if srcs else ("inferred from parameters" if text else "")


def _sample(name: str, ftype: str) -> str:
    t, n = ftype.lower(), name.lower()
    if "email" in t or "email" in n:
        return '"user@example.com"'
    if "url" in t or "url" in n:
        return '"https://..."'
    if "bool" in t:
        return "false"
    if "number" in t or "int" in t or "bigint" in t:
        return "1"
    if t.endswith("[]") or "array" in t:
        return "[]"
    if "date" in t:
        return '"2026-01-01"'
    if "uuid" in t or n.endswith("id"):
        return '"id_123"'
    if "record" in t or t.startswith("{") or "object" in t:
        return "{}"
    m = re.match(r"""^['"]([^'"]*)['"]""", ftype)
    if m:
        return f'"{m.group(1)}"'
    return '"..."'


def build_ts_index(source, files: Optional[Iterable[str]] = None, rules: Optional[RuleSet] = None,
                   changed: Optional[Iterable[str]] = None) -> Union[TsIndex, RegexTsIndex]:
    all_files = source.files()
    fl = list(files) if files is not None else [f for f in all_files if f.endswith(TS_EXT)]
    return TsIndex.build(source.read, fl, rules, changed=changed, all_files=all_files)
