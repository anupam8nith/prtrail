"""Python static index built with ``ast``.

Finds functions, methods and classes, imports, call sites (resolved by name
with import following, confidence exact / likely / inferred), entrypoints from
the TOML rule packs, consumer topics, and input shapes from pydantic models or
dataclasses. The walk itself is planned in ``graph.plan_walk``.
"""

from __future__ import annotations

import ast
import fnmatch
import re
from dataclasses import dataclass, field
from typing import Callable, Iterable, Optional

from .graph import Call, CodeGraph, EntryCandidate, Param, Unit, plan_walk  # noqa: F401  (re-export)
from .rules import RuleSet, load_rule_packs

MAX_FILES = 6000
MAX_FILE_BYTES = 800_000


def module_name(path: str) -> str:
    p = path[:-3] if path.endswith(".py") else path
    p = p.replace("/", ".")
    if p.endswith(".__init__"):
        p = p[: -len(".__init__")]
    return p


def _const_str(node: Optional[ast.AST]) -> Optional[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        parts = []
        for v in node.values:
            if isinstance(v, ast.Constant):
                parts.append(str(v.value))
            else:
                parts.append("{...}")
        return "".join(parts)
    return None


def _text(node: Optional[ast.AST]) -> str:
    if node is None:
        return ""
    try:
        return ast.unparse(node)
    except Exception:
        return ""


def _call_name(node: ast.AST) -> str:
    """Dotted name of a call target: ``a.b.c`` for ``a.b.c(...)``; ``A().m`` keeps ``A().m``."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _call_name(node.value)
        return f"{base}.{node.attr}" if base else node.attr
    if isinstance(node, ast.Call):
        return _call_name(node.func) + "()"
    return ""


def _match_name(name: str, patterns: Iterable[str]) -> bool:
    return any(fnmatch.fnmatch(name, p) for p in patterns)


@dataclass
class ModuleInfo:
    path: str
    name: str
    tree: ast.Module
    imports: dict[str, str] = field(default_factory=dict)      # alias -> dotted target
    var_ctor: dict[str, ast.Call] = field(default_factory=dict)  # module var -> constructor call
    classes: dict[str, ast.ClassDef] = field(default_factory=dict)
    functions: dict[str, ast.AST] = field(default_factory=dict)
    is_package: bool = False


class PyIndex:
    """Index of a Python codebase. Use ``PyIndex.build(read, files)``."""

    def __init__(self, rules: Optional[RuleSet] = None) -> None:
        self.rules = rules or load_rule_packs()
        self.modules: dict[str, ModuleInfo] = {}           # module name -> info
        self.by_path: dict[str, ModuleInfo] = {}
        self.symbols: dict[str, str] = {}                  # dotted qualname -> unit id
        self.graph = CodeGraph()
        self.class_bases: dict[str, list[str]] = {}         # unit id of class -> base names (text)
        self.methods_by_name: dict[str, list[str]] = {}
        self.errors: list[str] = []

    # ------------------------------------------------------------------
    @classmethod
    def build(cls, read: Callable[[str], Optional[str]], files: Iterable[str],
              rules: Optional[RuleSet] = None) -> "PyIndex":
        idx = cls(rules)
        n = 0
        for path in files:
            if not path.endswith(".py"):
                continue
            n += 1
            if n > MAX_FILES:
                idx.errors.append(f"stopped indexing after {MAX_FILES} files")
                break
            text = read(path)
            if text is None or len(text) > MAX_FILE_BYTES:
                continue
            idx.add_module(path, text)
        idx.finish()
        return idx

    def add_module(self, path: str, text: str) -> None:
        try:
            tree = ast.parse(text, filename=path)
        except (SyntaxError, ValueError) as e:
            self.errors.append(f"{path}: {e}")
            return
        name = module_name(path)
        mi = ModuleInfo(path=path, name=name, tree=tree, is_package=path.endswith("__init__.py"))
        self.modules[name] = mi
        if name.startswith("src."):
            self.modules.setdefault(name[4:], mi)
        self.by_path[path] = mi
        pkg = name if mi.is_package else name.rsplit(".", 1)[0] if "." in name else ""
        for node in tree.body:
            self._collect_imports(node, mi, pkg)
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
                for t in node.targets:
                    if isinstance(t, ast.Name):
                        mi.var_ctor[t.id] = node.value
            elif isinstance(node, ast.AnnAssign) and isinstance(node.value, ast.Call) and isinstance(node.target, ast.Name):
                mi.var_ctor[node.target.id] = node.value
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                mi.functions[node.name] = node
                self._add_function(mi, node, None)
            elif isinstance(node, ast.ClassDef):
                mi.classes[node.name] = node
                self._add_class(mi, node)
            elif isinstance(node, (ast.If, ast.Try)):
                for sub in ast.walk(node):
                    if isinstance(sub, (ast.Import, ast.ImportFrom)):
                        self._collect_imports(sub, mi, pkg)

    def _collect_imports(self, node: ast.AST, mi: ModuleInfo, pkg: str) -> None:
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.asname:
                    mi.imports[a.asname] = a.name
                else:
                    mi.imports[a.name.split(".")[0]] = a.name.split(".")[0]
                    mi.imports[a.name] = a.name
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                parts = pkg.split(".") if pkg else []
                up = node.level - 1
                parts = parts[: len(parts) - up] if up else parts
                base = ".".join([p for p in parts if p] + ([node.module] if node.module else []))
            for a in node.names:
                if a.name == "*":
                    continue
                mi.imports[a.asname or a.name] = f"{base}.{a.name}" if base else a.name

    def _unit_id(self, path: str, qual: str) -> str:
        return f"{path}::{qual}"

    def _params(self, fn: ast.AST) -> list[Param]:
        args = fn.args  # type: ignore[attr-defined]
        pos = list(args.posonlyargs) + list(args.args)
        defaults = [None] * (len(pos) - len(args.defaults)) + list(args.defaults)
        out = []
        for a, d in zip(pos, defaults):
            out.append(self._param(a, d))
        for a, d in zip(args.kwonlyargs, args.kw_defaults):
            out.append(self._param(a, d))
        return out

    def _param(self, a: ast.arg, d: Optional[ast.AST]) -> Param:
        ann = _text(a.annotation)
        default_call = ""
        if isinstance(d, ast.Call):
            default_call = _call_name(d.func).split(".")[-1]
        # Annotated[Type, Depends(...)]
        if isinstance(a.annotation, ast.Subscript) and _call_name(a.annotation.value).endswith("Annotated"):
            sl = a.annotation.slice
            elts = sl.elts if isinstance(sl, ast.Tuple) else [sl]
            if elts:
                ann = _text(elts[0])
                for extra in elts[1:]:
                    if isinstance(extra, ast.Call):
                        default_call = _call_name(extra.func).split(".")[-1]
        return Param(name=a.arg, annotation=ann, default=_text(d) if d is not None else None,
                     default_call=default_call)

    def _span(self, node: ast.AST) -> tuple[int, int]:
        decos = getattr(node, "decorator_list", []) or []
        start = min([node.lineno] + [d.lineno for d in decos])  # type: ignore[attr-defined]
        end = getattr(node, "end_lineno", None) or node.lineno  # type: ignore[attr-defined]
        return start, end

    def _add_function(self, mi: ModuleInfo, fn: ast.AST, cls: Optional[ast.ClassDef]) -> Unit:
        name = fn.name  # type: ignore[attr-defined]
        qual = f"{cls.name}.{name}" if cls else name
        start, end = self._span(fn)
        params = self._params(fn)
        sig = f"{'async ' if isinstance(fn, ast.AsyncFunctionDef) else ''}def {name}({_text(fn.args)})"  # type: ignore[attr-defined]
        if getattr(fn, "returns", None) is not None:
            sig += f" -> {_text(fn.returns)}"  # type: ignore[attr-defined]
        u = Unit(id=self._unit_id(mi.path, qual), name=name, qualname=qual, file=mi.path, start=start, end=end,
                 kind="method" if cls else "function", class_name=cls.name if cls else None, params=params,
                 signature=sig, decorators=[_text(d) for d in fn.decorator_list],  # type: ignore[attr-defined]
                 doc=(ast.get_docstring(fn) or "")[:400])  # type: ignore[arg-type]
        self.graph.add_unit(u)
        self.symbols[f"{mi.name}.{qual}"] = u.id
        self.methods_by_name.setdefault(name, []).append(u.id)
        u._node = fn  # type: ignore[attr-defined]
        u._module = mi  # type: ignore[attr-defined]
        u._cls = cls  # type: ignore[attr-defined]
        return u

    def _add_class(self, mi: ModuleInfo, cls: ast.ClassDef) -> None:
        start, end = self._span(cls)
        u = Unit(id=self._unit_id(mi.path, cls.name), name=cls.name, qualname=cls.name, file=mi.path,
                 start=start, end=end, kind="class", signature=f"class {cls.name}({', '.join(_text(b) for b in cls.bases)})",
                 decorators=[_text(d) for d in cls.decorator_list], doc=(ast.get_docstring(cls) or "")[:400])
        self.graph.add_unit(u)
        self.symbols[f"{mi.name}.{cls.name}"] = u.id
        self.class_bases[u.id] = [_text(b) for b in cls.bases]
        u._node = cls  # type: ignore[attr-defined]
        u._module = mi  # type: ignore[attr-defined]
        u._cls = cls  # type: ignore[attr-defined]
        for node in cls.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self._add_function(mi, node, cls)

    # ------------------------------------------------------------------
    # Resolution
    # ------------------------------------------------------------------
    def resolve_dotted(self, dotted: str) -> Optional[str]:
        """Unit id for a fully qualified dotted name, following re-exports in packages."""
        if dotted in self.symbols:
            return self.symbols[dotted]
        if dotted.startswith("src.") and dotted[4:] in self.symbols:
            return self.symbols[dotted[4:]]
        # package re-export: pkg.name where pkg/__init__ imports name from elsewhere
        if "." in dotted:
            mod, _, name = dotted.rpartition(".")
            mi = self.modules.get(mod)
            if mi and name in mi.imports and mi.imports[name] != dotted:
                return self.resolve_dotted(mi.imports[name])
            # Class.method across module: mod may be "pkg.mod.Class"
            mod2, _, cls = mod.rpartition(".")
            mi2 = self.modules.get(mod2)
            if mi2 and cls in mi2.imports:
                return self.resolve_dotted(f"{mi2.imports[cls]}.{name}")
        return None

    def _class_method(self, class_uid: str, method: str, depth: int = 0) -> Optional[str]:
        u = self.graph.units.get(class_uid)
        if not u or depth > 4:
            return None
        cand = f"{u.file}::{u.qualname}.{method}"
        if cand in self.graph.units:
            return cand
        mi: ModuleInfo = u._module  # type: ignore[attr-defined]
        for b in self.class_bases.get(class_uid, []):
            buid = self._resolve_in_module(mi, b)
            if buid and self.graph.units.get(buid, Unit("", "", "", "", 0, 0)).kind == "class":
                r = self._class_method(buid, method, depth + 1)
                if r:
                    return r
        return None

    def _resolve_in_module(self, mi: ModuleInfo, name: str) -> Optional[str]:
        """Resolve a bare or dotted name as seen from module ``mi``."""
        head, _, rest = name.partition(".")
        if not rest:
            if name in mi.functions or name in mi.classes:
                return self.symbols.get(f"{mi.name}.{name}")
            if name in mi.imports:
                return self.resolve_dotted(mi.imports[name])
            return None
        if head in mi.imports:
            return self.resolve_dotted(f"{mi.imports[head]}.{rest}")
        if head in mi.classes:
            return self.symbols.get(f"{mi.name}.{name}")
        return None

    def _local_types(self, fn: ast.AST, mi: ModuleInfo) -> dict[str, str]:
        """Variable -> class unit id for ``x = Cls(...)`` and ``x: Cls`` inside a function."""
        out: dict[str, str] = {}
        for p in getattr(fn, "args", None).args if hasattr(fn, "args") else []:  # type: ignore[union-attr]
            if p.annotation is not None:
                uid = self._resolve_in_module(mi, _text(p.annotation).split("[")[0].strip("'\""))
                if uid and self.graph.units[uid].kind == "class":
                    out[p.arg] = uid
        for node in ast.walk(fn):
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
                cuid = self._resolve_in_module(mi, _call_name(node.value.func))
                if cuid and self.graph.units[cuid].kind == "class":
                    for t in node.targets:
                        if isinstance(t, ast.Name):
                            out[t.id] = cuid
                        elif isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) and t.value.id == "self":
                            out[f"self.{t.attr}"] = cuid
        return out

    def _self_attr_types(self, cls: ast.ClassDef, mi: ModuleInfo) -> dict[str, str]:
        out: dict[str, str] = {}
        for node in ast.walk(cls):
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
                cuid = self._resolve_in_module(mi, _call_name(node.value.func))
                if cuid and self.graph.units[cuid].kind == "class":
                    for t in node.targets:
                        if isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) and t.value.id == "self":
                            out[f"self.{t.attr}"] = cuid
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                cuid = self._resolve_in_module(mi, _text(node.annotation).split("[")[0])
                if cuid and self.graph.units[cuid].kind == "class":
                    out[f"self.{node.target.id}"] = cuid
        return out

    def _resolve_call(self, name: str, u: Unit, local_types: dict[str, str]) -> list[tuple[str, str]]:
        mi: ModuleInfo = u._module  # type: ignore[attr-defined]
        if not name or name.startswith("super()"):
            if name.startswith("super()."):
                cls = u._cls  # type: ignore[attr-defined]
                if cls is not None:
                    cuid = self.symbols.get(f"{mi.name}.{cls.name}")
                    for b in self.class_bases.get(cuid or "", []):
                        buid = self._resolve_in_module(mi, b)
                        if buid:
                            m = self._class_method(buid, name.split(".")[-1])
                            if m:
                                return [(m, "likely")]
            return []
        clean = name.replace("()", "")
        parts = clean.split(".")
        # direct resolution through module scope and imports
        uid = self._resolve_in_module(mi, clean)
        if uid:
            t = self.graph.units[uid]
            if t.kind == "class":
                init = self._class_method(uid, "__init__")
                return [(init or uid, "exact")]
            return [(uid, "exact")]
        # self.method / cls.method
        cls = u._cls  # type: ignore[attr-defined]
        if parts[0] in ("self", "cls") and cls is not None and len(parts) >= 2:
            cuid = self.symbols.get(f"{mi.name}.{cls.name}")
            if len(parts) == 2 and cuid:
                m = self._class_method(cuid, parts[1])
                if m:
                    return [(m, "likely")]
            key = f"self.{parts[1]}"
            if len(parts) == 3 and key in local_types:
                m = self._class_method(local_types[key], parts[2])
                if m:
                    return [(m, "likely")]
        # local variable of a known class
        if len(parts) == 2 and parts[0] in local_types:
            m = self._class_method(local_types[parts[0]], parts[1])
            if m:
                return [(m, "likely")]
        # module-level variable created from a known class: service = JobService()
        if len(parts) == 2 and parts[0] in mi.var_ctor:
            cuid = self._resolve_in_module(mi, _call_name(mi.var_ctor[parts[0]].func))
            if cuid and self.graph.units[cuid].kind == "class":
                m = self._class_method(cuid, parts[1])
                if m:
                    return [(m, "likely")]
        # imported module-level variable: from services.store import store; store.save()
        if len(parts) == 2 and parts[0] in mi.imports:
            target = mi.imports[parts[0]]
            tmod, _, tvar = target.rpartition(".")
            tmi = self.modules.get(tmod)
            if tmi and tvar in tmi.var_ctor:
                cuid = self._resolve_in_module(tmi, _call_name(tmi.var_ctor[tvar].func))
                if cuid and self.graph.units[cuid].kind == "class":
                    m = self._class_method(cuid, parts[1])
                    if m:
                        return [(m, "likely")]
        # module.var.method(): import db; db.jobs.get() where db.jobs = Table(...)
        if len(parts) == 3 and parts[0] in mi.imports:
            tmi = self.modules.get(mi.imports[parts[0]])
            if tmi and parts[1] in tmi.var_ctor:
                cuid = self._resolve_in_module(tmi, _call_name(tmi.var_ctor[parts[1]].func))
                if cuid and self.graph.units[cuid].kind == "class":
                    m = self._class_method(cuid, parts[2])
                    if m:
                        return [(m, "likely")]
        # name-only fallback for attribute calls: unique method name in the repo
        last = parts[-1]
        if len(parts) >= 2 and not last.startswith("__") and parts[0] not in _STDLIB_HINT:
            cands = [c for c in self.methods_by_name.get(last, []) if c != u.id]
            if len(cands) == 1:
                return [(cands[0], "inferred")]
        return []

    # ------------------------------------------------------------------
    def finish(self) -> None:
        pub = self.rules.items("publish_call", "python")
        pub_names = {n for r in pub for n in r.get("names", [])}
        dispatch = {n for r in self.rules.items("dispatch_attr", "python") for n in r.get("names", [])}
        for u in list(self.graph.units.values()):
            node = getattr(u, "_node", None)
            if node is None or u.kind == "class":
                continue
            mi: ModuleInfo = u._module  # type: ignore[attr-defined]
            local_types = self._local_types(node, mi)
            cls = u._cls  # type: ignore[attr-defined]
            if cls is not None:
                local_types.update(self._self_attr_types(cls, mi))
            for sub in ast.walk(node):
                if not isinstance(sub, ast.Call):
                    continue
                name = _call_name(sub.func)
                if not name:
                    continue
                last = name.replace("()", "").split(".")[-1]
                call = Call(name=name, line=sub.lineno)
                if last in pub_names and sub.args:
                    topic = _const_str(sub.args[0])
                    if topic:
                        call.kind, call.topic = "publish", topic
                if last in dispatch and "." in name:
                    base = name.rsplit(".", 1)[0]
                    targets = self._resolve_call(base, u, local_types)
                    if targets:
                        call.kind = "dispatch"
                        call.targets = targets
                        u.calls.append(call)
                        continue
                call.targets = self._resolve_call(name, u, local_types)
                u.calls.append(call)
            u.calls.sort(key=lambda c: c.line)
        self._find_consumers()
        self._find_entrypoints()

    # ------------------------------------------------------------------
    # Entrypoints
    # ------------------------------------------------------------------
    def _router_prefixes(self) -> dict[tuple[str, str], str]:
        """(module, var) -> prefix from router constructors and include/register calls."""
        out: dict[tuple[str, str], str] = {}
        ctor_rules = self.rules.items("prefix_ctor", "python")
        inc_rules = self.rules.items("prefix_include", "python")
        for mi in self.by_path.values():
            for var, call in mi.var_ctor.items():
                cname = _call_name(call.func).split(".")[-1]
                for r in ctor_rules:
                    if cname in r.get("ctor", []):
                        for kw in call.keywords:
                            if kw.arg == r.get("kw"):
                                s = _const_str(kw.value)
                                if s:
                                    out[(mi.name, var)] = out.get((mi.name, var), "") + s
        for mi in self.by_path.values():
            for sub in ast.walk(mi.tree):
                if not isinstance(sub, ast.Call):
                    continue
                last = _call_name(sub.func).split(".")[-1]
                for r in inc_rules:
                    if last != r.get("call"):
                        continue
                    idx = int(r.get("router_arg", 0))
                    if len(sub.args) <= idx:
                        continue
                    rnode = sub.args[idx]
                    rname = _call_name(rnode)
                    prefix = ""
                    for kw in sub.keywords:
                        if kw.arg == r.get("kw"):
                            prefix = _const_str(kw.value) or ""
                    if not prefix:
                        continue
                    target = None
                    head, _, rest = rname.partition(".")
                    if not rest and head in mi.imports:
                        tm, _, tv = mi.imports[head].rpartition(".")
                        target = (tm, tv)
                    elif rest and head in mi.imports:
                        target = (mi.imports[head], rest)
                    elif not rest:
                        target = (mi.name, head)
                    if target:
                        key = target if target[0] in self.modules else (target[0][4:], target[1]) if target[0].startswith("src.") else target
                        out[key] = prefix + out.get(key, "")
        return out

    def _find_entrypoints(self) -> None:
        prefixes = self._router_prefixes()
        routes = self.rules.items("route_decorator", "python")
        jobs = self.rules.items("job_decorator", "python")
        clis = self.rules.items("cli_decorator", "python")
        found: list[EntryCandidate] = []
        for u in self.graph.units.values():
            node = getattr(u, "_node", None)
            if node is None or u.kind == "class":
                continue
            mi: ModuleInfo = u._module  # type: ignore[attr-defined]
            for d in node.decorator_list:  # type: ignore[attr-defined]
                call = d if isinstance(d, ast.Call) else None
                fn = call.func if call else d
                dname = _call_name(fn)
                last = dname.split(".")[-1]
                recv = dname.rsplit(".", 1)[0] if "." in dname else ""
                # HTTP routes
                for r in routes:
                    if last not in r.get("methods", []) or not recv or call is None:
                        continue
                    ctor = mi.var_ctor.get(recv)
                    ctor_name = _call_name(ctor.func).split(".")[-1] if ctor is not None else ""
                    if recv in mi.imports and not ctor_name:
                        tm, _, tv = mi.imports[recv].rpartition(".")
                        tmi = self.modules.get(tm)
                        if tmi and tv in tmi.var_ctor:
                            ctor_name = _call_name(tmi.var_ctor[tv].func).split(".")[-1]
                    ok = ctor_name in r.get("receivers_ctor", [])
                    if not ok and not r.get("ctor_required") and not ctor_name:
                        ok = _match_name(recv.split(".")[-1], r.get("receiver_names", []))
                    if not ok:
                        continue
                    pidx = int(r.get("path_arg", 0))
                    path = _const_str(call.args[pidx]) if len(call.args) > pidx else None
                    if path is None:
                        for kw in call.keywords:
                            if kw.arg in ("path", "rule"):
                                path = _const_str(kw.value)
                    path = path if path is not None else ""
                    methods = [last.upper()]
                    mf = str(r.get("method_from", "attr"))
                    if mf.startswith("kw:"):
                        methods = [str(r.get("default_method", "GET"))]
                        for kw in call.keywords:
                            if kw.arg == mf[3:] and isinstance(kw.value, (ast.List, ast.Tuple)):
                                ms = [_const_str(e) for e in kw.value.elts]
                                methods = [m.upper() for m in ms if m] or methods
                    key = (mi.name, recv)
                    prefix = prefixes.get(key, "")
                    if recv in mi.imports and not prefix:
                        tm, _, tv = mi.imports[recv].rpartition(".")
                        prefix = prefixes.get((tm, tv), "")
                    full = "/" + "/".join(s for s in (prefix + "/" + path).split("/") if s)
                    if path.endswith("/") and full != "/":
                        full += "/"
                    shape, src = self.input_shape(u, full)
                    for m in methods:
                        found.append(EntryCandidate(unit_id=u.id, kind="http_route", label=f"{m} {full}",
                                                    framework=str(r.get("framework", "")), file=u.file,
                                                    line=node.lineno, input_shape=shape, shape_source=src))  # type: ignore[attr-defined]
                # jobs
                for r in jobs:
                    if last in r.get("names", []):
                        name = u.name
                        if call is not None:
                            for kw in call.keywords:
                                if kw.arg == "name":
                                    name = _const_str(kw.value) or name
                        found.append(EntryCandidate(unit_id=u.id, kind="job", label=f"task {name}",
                                                    framework=str(r.get("framework", "celery")), file=u.file,
                                                    line=node.lineno, input_shape=self._params_shape(u), shape_source="function parameters"))  # type: ignore[attr-defined]
                        break
                # CLIs
                for r in clis:
                    if last in r.get("names", []) and recv and (_match_name(recv.split(".")[-1], r.get("receivers", []))):
                        name = u.name.replace("_", "-")
                        if call is not None and call.args:
                            name = _const_str(call.args[0]) or name
                        found.append(EntryCandidate(unit_id=u.id, kind="cli", label=f"command {name}",
                                                    framework=str(r.get("framework", "click")), file=u.file,
                                                    line=node.lineno, input_shape=self._params_shape(u), shape_source="command options"))  # type: ignore[attr-defined]
                        break
                # decorator-based consumers
                for r in self.rules.items("subscribe_decorator", "python"):
                    if last in r.get("names", []) and call is not None and call.args:
                        topic = _const_str(call.args[int(r.get("topic_arg", 0))]) if len(call.args) > int(r.get("topic_arg", 0)) else None
                        if topic:
                            if topic not in u.topics:
                                u.topics.append(topic)
                            found.append(EntryCandidate(unit_id=u.id, kind="consumer", label=f'consumer "{topic}"',
                                                        framework="queue", file=u.file, line=node.lineno, topic=topic,  # type: ignore[attr-defined]
                                                        input_shape=self._params_shape(u), shape_source="handler parameters"))
        # consumers by naming (handle(self, event))
        for uid in self._consumer_units:
            u = self.graph.units[uid]
            if any(e.unit_id == uid for e in found):
                continue
            label = f'{u.qualname} on "{u.topics[0]}"' if u.topics else f"{u.qualname} (consumer)"
            found.append(EntryCandidate(unit_id=uid, kind="consumer", label=label, framework="queue", file=u.file,
                                        line=u.start, topic=u.topics[0] if u.topics else None,
                                        input_shape=self._params_shape(u), shape_source="handler parameters"))
        found.extend(self._django_routes())
        found.extend(self._argparse_and_main())
        self.graph.entrypoints = found

    def _django_routes(self) -> list[EntryCandidate]:
        out: list[EntryCandidate] = []
        rules = self.rules.items("url_call", "python")
        view_rules = self.rules.items("view_class", "python")
        view_methods = {m for r in view_rules for m in r.get("methods", [])}
        for r in rules:
            globs = r.get("file_glob", ["*urls.py"])
            for path, mi in self.by_path.items():
                if not any(fnmatch.fnmatch(path, g) or fnmatch.fnmatch(path.rsplit("/", 1)[-1], g) for g in globs):
                    continue
                for sub in ast.walk(mi.tree):
                    if not isinstance(sub, ast.Call) or _call_name(sub.func).split(".")[-1] not in r.get("names", []):
                        continue
                    pi, vi = int(r.get("path_arg", 0)), int(r.get("view_arg", 1))
                    if len(sub.args) <= max(pi, vi):
                        continue
                    route = _const_str(sub.args[pi])
                    if route is None:
                        continue
                    vnode = sub.args[vi]
                    vname = _call_name(vnode).replace("()", "")
                    if vname.endswith(".as_view"):
                        vname = vname[: -len(".as_view")]
                    uid = self._resolve_in_module(mi, vname)
                    if not uid:
                        continue
                    u = self.graph.units[uid]
                    label_path = "/" + route.lstrip("^").rstrip("$")
                    if u.kind == "class":
                        for m in sorted(view_methods):
                            muid = self._class_method(uid, m)
                            if muid:
                                mu = self.graph.units[muid]
                                verb = {"list": "GET", "retrieve": "GET", "create": "POST", "update": "PUT",
                                        "destroy": "DELETE"}.get(m, m.upper())
                                out.append(EntryCandidate(unit_id=muid, kind="http_route", label=f"{verb} {label_path}",
                                                          framework="django", file=mu.file, line=mu.start,
                                                          input_shape="request (Django HttpRequest)", shape_source="inferred"))
                    else:
                        out.append(EntryCandidate(unit_id=uid, kind="http_route", label=f"ROUTE {label_path}",
                                                  framework="django", file=u.file, line=u.start,
                                                  input_shape="request (Django HttpRequest)", shape_source="inferred"))
        return out

    def _argparse_and_main(self) -> list[EntryCandidate]:
        out: list[EntryCandidate] = []
        cli_calls = self.rules.items("cli_call", "python")
        main_cfg = self.rules.table("cli_main", "python")
        for mi in self.by_path.values():
            for sub in ast.walk(mi.tree):
                if isinstance(sub, ast.Call):
                    last = _call_name(sub.func).split(".")[-1]
                    for r in cli_calls:
                        if last in r.get("names", []):
                            for kw in sub.keywords:
                                if kw.arg == r.get("kw"):
                                    uid = self._resolve_in_module(mi, _call_name(kw.value))
                                    if uid:
                                        u = self.graph.units[uid]
                                        out.append(EntryCandidate(unit_id=uid, kind="cli", label=f"command {u.name}",
                                                                  framework="argparse", file=u.file, line=u.start,
                                                                  input_shape="argparse namespace", shape_source="inferred"))
                if main_cfg.get("main_guard") and isinstance(sub, ast.If) and "__name__" in _text(sub.test) and "__main__" in _text(sub.test):
                    for inner in ast.walk(sub):
                        if isinstance(inner, ast.Call):
                            uid = self._resolve_in_module(mi, _call_name(inner.func))
                            if uid and self.graph.units[uid].kind == "function":
                                u = self.graph.units[uid]
                                out.append(EntryCandidate(unit_id=uid, kind="cli", label=f"python {mi.path}",
                                                          framework="python", file=u.file, line=u.start,
                                                          input_shape="command line arguments", shape_source="inferred"))
                                break
        return out

    def _find_consumers(self) -> None:
        self._consumer_units: list[str] = []
        rules = self.rules.items("consumer", "python")
        sub_calls = self.rules.items("subscribe_call", "python")
        for r in rules:
            mnames = set(r.get("method_names", []))
            pnames = set(r.get("param_names", []))
            tattrs = set(r.get("topic_class_attrs", []))
            hints = r.get("class_name_hints", [])
            for u in self.graph.units.values():
                if u.kind != "method" or u.name not in mnames:
                    continue
                cls: ast.ClassDef = u._cls  # type: ignore[attr-defined]
                params = [p.name for p in u.params if p.name not in ("self", "cls")]
                topics: list[str] = []
                for node in cls.body:
                    tgt_names = []
                    if isinstance(node, ast.Assign):
                        tgt_names = [t.id for t in node.targets if isinstance(t, ast.Name)]
                        val = node.value
                    elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                        tgt_names = [node.target.id]
                        val = node.value
                    else:
                        continue
                    if any(t in tattrs for t in tgt_names) and val is not None:
                        if isinstance(val, (ast.List, ast.Tuple, ast.Set)):
                            topics.extend(s for s in (_const_str(e) for e in val.elts) if s)
                        else:
                            s = _const_str(val)
                            if s:
                                topics.append(s)
                looks = bool(topics) or any(h in cls.name for h in hints)
                if looks and (not params or params[0] in pnames or topics):
                    for t in topics:
                        if t not in u.topics:
                            u.topics.append(t)
                    self._consumer_units.append(u.id)
        # subscribe("topic", handler) calls anywhere
        for mi in self.by_path.values():
            for sub in ast.walk(mi.tree):
                if not isinstance(sub, ast.Call):
                    continue
                last = _call_name(sub.func).split(".")[-1]
                for r in sub_calls:
                    if last not in r.get("names", []):
                        continue
                    ti, hi = int(r.get("topic_arg", 0)), int(r.get("handler_arg", 1))
                    if len(sub.args) <= max(ti, hi):
                        continue
                    topic = _const_str(sub.args[ti])
                    hname = _call_name(sub.args[hi])
                    if not topic or not hname:
                        continue
                    uid = self._resolve_in_module(mi, hname)
                    if uid and self.graph.units[uid].kind == "class":
                        for m in ("handle", "__call__", "on_message", "consume"):
                            muid = self._class_method(uid, m)
                            if muid:
                                uid = muid
                                break
                    if uid and self.graph.units[uid].kind != "class":
                        u = self.graph.units[uid]
                        if topic not in u.topics:
                            u.topics.append(topic)
                        if uid not in self._consumer_units:
                            self._consumer_units.append(uid)

    # ------------------------------------------------------------------
    # Input shape
    # ------------------------------------------------------------------
    def _model_fields(self, class_uid: str, depth: int = 0) -> list[tuple[str, str, Optional[str]]]:
        u = self.graph.units.get(class_uid)
        if not u or depth > 3:
            return []
        cls: ast.ClassDef = u._node  # type: ignore[attr-defined]
        mi: ModuleInfo = u._module  # type: ignore[attr-defined]
        fields: list[tuple[str, str, Optional[str]]] = []
        for b in cls.bases:
            buid = self._resolve_in_module(mi, _text(b))
            if buid and self.graph.units[buid].kind == "class":
                fields.extend(self._model_fields(buid, depth + 1))
        for node in cls.body:
            if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                name = node.target.id
                if name.startswith("_") or name in ("model_config", "Config"):
                    continue
                default = None
                if node.value is not None:
                    if isinstance(node.value, ast.Call) and _call_name(node.value.func).split(".")[-1] == "Field":
                        if node.value.args and _text(node.value.args[0]) not in ("...", "Ellipsis"):
                            default = _text(node.value.args[0])
                        for kw in node.value.keywords:
                            if kw.arg == "default":
                                default = _text(kw.value)
                            elif kw.arg == "default_factory":
                                default = f"{_text(kw.value)}()"
                    else:
                        default = _text(node.value)
                fields = [f for f in fields if f[0] != name]
                fields.append((name, _text(node.annotation), default))
        return fields

    def _is_model(self, class_uid: str) -> bool:
        bases_cfg = self.rules.table("input_shape", "python").get("model_bases", ["BaseModel"])
        u = self.graph.units.get(class_uid)
        if not u or u.kind != "class":
            return False
        if any("dataclass" in d for d in u.decorators):
            return True
        seen = 0
        frontier = [class_uid]
        while frontier and seen < 10:
            cur = frontier.pop()
            seen += 1
            for b in self.class_bases.get(cur, []):
                if b.split(".")[-1] in bases_cfg or b.split("[")[0].split(".")[-1] in bases_cfg:
                    return True
                mi = self.graph.units[cur]._module  # type: ignore[attr-defined]
                buid = self._resolve_in_module(mi, b)
                if buid:
                    frontier.append(buid)
        return False

    def input_shape(self, u: Unit, route: str = "") -> tuple[str, str]:
        cfg = self.rules.table("input_shape", "python")
        skip_types = set(cfg.get("skip_param_types", []))
        skip_calls = set(cfg.get("skip_default_calls", []))
        mi: ModuleInfo = u._module  # type: ignore[attr-defined]
        path_params = set(re.findall(r"\{(\w+)(?::[^}]*)?\}", route)) | set(re.findall(r"<(?:\w+:)?(\w+)>", route))
        lines: list[str] = []
        sources: list[str] = []
        query: list[str] = []
        for p in u.params:
            if p.name in ("self", "cls") or p.default_call in skip_calls:
                continue
            base_type = p.annotation.split("[")[0].split(".")[-1].strip("'\"")
            if base_type in skip_types:
                continue
            if p.name in path_params:
                query.append(f"path {p.name}: {p.annotation or 'str'}")
                continue
            cuid = self._resolve_in_module(mi, p.annotation.split("[")[0].strip("'\"")) if p.annotation else None
            if cuid and self._is_model(cuid):
                cls_name = self.graph.units[cuid].name
                sources.append(f"pydantic model {cls_name}" if not any("dataclass" in d for d in self.graph.units[cuid].decorators)
                               else f"dataclass {cls_name}")
                flds = self._model_fields(cuid)
                body = []
                for i, (fname, ftype, fdef) in enumerate(flds):
                    sample = _sample_value(fname, ftype, fdef)
                    comma = "," if i < len(flds) - 1 else ""
                    note = f"{cls_name}.{fname} ({ftype})" + (f", default {fdef}" if fdef is not None else ", required")
                    body.append(f'  "{fname}": {sample}{comma}'.ljust(38) + f"  // {note}")
                lines.append("{\n" + "\n".join(body) + "\n}")
            elif p.annotation or p.default is not None:
                query.append(f"query {p.name}: {p.annotation or 'any'}" + (f" = {p.default}" if p.default is not None else ""))
        text = "\n".join(lines)
        if query:
            text = (text + "\n" if text else "") + "\n".join(query)
        if sources:
            return text, ", ".join(sources)
        return text, "inferred from parameters" if text else "inferred"

    def _params_shape(self, u: Unit) -> str:
        ps = [p for p in u.params if p.name not in ("self", "cls")]
        if not ps:
            return ""
        return "\n".join(f"{p.name}: {p.annotation or 'any'}" + (f" = {p.default}" if p.default is not None else "") for p in ps)

    # ------------------------------------------------------------------
    def find_symbol(self, name: str) -> list[Unit]:
        name = name.strip().replace("()", "")
        out = []
        for u in self.graph.units.values():
            if u.name == name or u.qualname == name or u.qualname.endswith("." + name) or u.id.endswith("::" + name):
                out.append(u)
        return out[:20]


_STDLIB_HINT = {"os", "sys", "json", "re", "time", "datetime", "logging", "logger", "log", "math", "random",
                "subprocess", "pathlib", "Path", "str", "dict", "list", "set", "typing", "asyncio", "requests",
                "httpx", "np", "pd", "uuid", "hashlib", "itertools", "functools", "collections", "print"}


def _sample_value(name: str, ftype: str, default: Optional[str]) -> str:
    if default is not None and default not in ("None",) and not default.endswith("()"):
        return default.replace("'", '"')
    t = ftype.lower()
    n = name.lower()
    if "url" in t or "url" in n:
        return '"https://..."'
    if "email" in t or "email" in n:
        return '"user@example.com"'
    if "bool" in t:
        return "false"
    if "int" in t:
        return "1"
    if "float" in t or "decimal" in t:
        return "1.0"
    if "list" in t or "sequence" in t or "set" in t:
        return "[]"
    if "dict" in t or "mapping" in t:
        return "{}"
    if "uuid" in t or n.endswith("_id") or n == "id":
        return '"id_123"'
    if "date" in t:
        return '"2026-01-01"'
    if "name" in n and "file" in n:
        return '"contract.pdf"'
    return '"..."'


def build_python_index(source, files: Optional[Iterable[str]] = None, rules: Optional[RuleSet] = None) -> PyIndex:
    """Build the index from a ``CodeSource`` (or anything with ``read`` and ``files``)."""
    fl = list(files) if files is not None else [f for f in source.files() if f.endswith(".py")]
    return PyIndex.build(source.read, fl, rules)
