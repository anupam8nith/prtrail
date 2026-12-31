"""Paths and defaults for prtrail.

Settings come from, in order: built-in defaults, ``$PRTRAIL_HOME/config.toml``
(default home ``~/.prtrail``), then ``./.prtrail/config.toml`` in the current
repo. Only a few flat keys are read; anything else is ignored.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

DEFAULT_PORT = 4317
DEFAULT_HOST = "127.0.0.1"

DEFAULTS: dict[str, Any] = {
    "model": "claude-sonnet-5-6",
    "deep_model": "",              # empty: the walk model; claude-opus-5-6 with the default walk model at effort high+
    "effort": "medium",
    "budget_usd": 5.0,
    "port": DEFAULT_PORT,
    "host": DEFAULT_HOST,
    "repo_rules": True,            # read the repo's AGENTS.md, CLAUDE.md, CONTRIBUTING.md... (base commit) as context
}


def as_bool(value: Any, default: bool = True) -> bool:
    """A config flag from TOML (true/false) or a string ("false", "no", "off", "0")."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        v = value.strip().lower()
        if v in ("false", "no", "off", "0"):
            return False
        if v in ("true", "yes", "on", "1"):
            return True
    return default


def prtrail_home() -> Path:
    """Where sessions.db, memory.toml and config.toml live."""
    raw = os.environ.get("PRTRAIL_HOME")
    path = Path(raw).expanduser() if raw else Path.home() / ".prtrail"
    return path


def ensure_home() -> Path:
    home = prtrail_home()
    home.mkdir(parents=True, exist_ok=True)
    return home


def package_dir() -> Path:
    return Path(__file__).resolve().parent


def web_dir() -> Path:
    return package_dir() / "web"


def fixtures_dir() -> Path:
    return package_dir() / "fixtures"


def load_toml(path: Path) -> dict[str, Any]:
    """Read a TOML file with tomllib, or the tiny fallback reader on 3.10."""
    if not path.is_file():
        return {}
    text = path.read_text(encoding="utf-8")
    try:
        import tomllib  # type: ignore[import-not-found]

        return tomllib.loads(text)
    except ModuleNotFoundError:
        from .memory import parse_simple_toml

        return parse_simple_toml(text)
    except Exception:
        return {}


def load_config(cwd: str | os.PathLike[str] | None = None) -> dict[str, Any]:
    cfg = dict(DEFAULTS)
    sources = [prtrail_home() / "config.toml"]
    base = Path(cwd) if cwd else Path.cwd()
    sources.append(base / ".prtrail" / "config.toml")
    for src in sources:
        data = load_toml(src)
        section = data.get("default", data)
        if isinstance(section, dict):
            for key in DEFAULTS:
                if key in section:
                    cfg[key] = section[key]
    cfg["repo_rules"] = as_bool(cfg.get("repo_rules"), True)
    return cfg
