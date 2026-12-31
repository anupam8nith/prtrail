"""TOML loading that works on Python 3.10 too.

Python 3.11+ ships ``tomllib``. On 3.10 we fall back to a small parser that
covers what prtrail itself writes and reads: tables, arrays of tables,
strings, numbers, booleans and flat arrays. It is not a full TOML parser.
"""

from __future__ import annotations

import re
from typing import Any

try:  # pragma: no cover - depends on the interpreter
    import tomllib as _tomllib  # type: ignore[import-not-found]
except ModuleNotFoundError:  # pragma: no cover
    _tomllib = None


def loads(text: str) -> dict[str, Any]:
    if _tomllib is not None:
        try:
            return _tomllib.loads(text)
        except Exception:
            pass
    return _mini_loads(text)


def _strip_comment(line: str) -> str:
    out = []
    quote = None
    for ch in line:
        if quote:
            out.append(ch)
            if ch == quote:
                quote = None
            continue
        if ch in ("'", '"'):
            quote = ch
        elif ch == "#":
            break
        out.append(ch)
    return "".join(out).strip()


def _parse_value(raw: str) -> Any:
    raw = raw.strip()
    if raw.startswith('"""') or raw.startswith("'''"):
        return raw[3:-3]
    if raw.startswith('"') and raw.endswith('"'):
        return bytes(raw[1:-1], "utf-8").decode("unicode_escape")
    if raw.startswith("'") and raw.endswith("'"):
        return raw[1:-1]
    if raw in ("true", "false"):
        return raw == "true"
    if raw.startswith("[") and raw.endswith("]"):
        inner = raw[1:-1].strip()
        if not inner:
            return []
        parts, buf, quote, depth = [], [], None, 0
        for ch in inner:
            if quote:
                buf.append(ch)
                if ch == quote:
                    quote = None
                continue
            if ch in ("'", '"'):
                quote = ch
            elif ch == "[":
                depth += 1
            elif ch == "]":
                depth -= 1
            elif ch == "," and depth == 0:
                parts.append("".join(buf))
                buf = []
                continue
            buf.append(ch)
        if "".join(buf).strip():
            parts.append("".join(buf))
        return [_parse_value(p) for p in parts if p.strip()]
    if re.fullmatch(r"[+-]?\d+", raw):
        return int(raw)
    try:
        return float(raw)
    except ValueError:
        return raw


def _mini_loads(text: str) -> dict[str, Any]:
    root: dict[str, Any] = {}
    cur = root
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        line = _strip_comment(lines[i])
        i += 1
        if not line:
            continue
        m = re.fullmatch(r"\[\[\s*([^\]]+?)\s*\]\]", line)
        if m:
            parent = root
            keys = [k.strip().strip('"') for k in m.group(1).split(".")]
            for k in keys[:-1]:
                parent = parent.setdefault(k, {})
            arr = parent.setdefault(keys[-1], [])
            cur = {}
            arr.append(cur)
            continue
        m = re.fullmatch(r"\[\s*([^\]]+?)\s*\]", line)
        if m:
            cur = root
            for k in [k.strip().strip('"') for k in m.group(1).split(".")]:
                nxt = cur.setdefault(k, {})
                if isinstance(nxt, list):
                    nxt = nxt[-1]
                cur = nxt
            continue
        if "=" in line:
            key, _, val = line.partition("=")
            val = val.strip()
            # multi-line arrays and strings
            if val.startswith("[") and val.count("[") > val.count("]"):
                while i < len(lines) and val.count("[") > val.count("]"):
                    val += " " + _strip_comment(lines[i])
                    i += 1
            elif val.startswith(('"""', "'''")) and (len(val) < 6 or not val.endswith(val[:3])):
                delim = val[:3]
                buf = [val[3:]]
                while i < len(lines):
                    nxt = lines[i]
                    i += 1
                    if delim in nxt:
                        buf.append(nxt.split(delim)[0])
                        break
                    buf.append(nxt)
                cur[key.strip().strip('"')] = "\n".join(buf).lstrip("\n")
                continue
            cur[key.strip().strip('"')] = _parse_value(val)
    return root
