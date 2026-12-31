"""The version is single-sourced, `--version` prints it, and `--help` lists every command on one line each."""

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from prtrail import __version__
from prtrail.cli import COMMAND_ORDER, build_parser, main

ROOT = Path(__file__).resolve().parent.parent


def test_version_flag_prints_the_package_version(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["--version"])
    assert exc.value.code == 0
    assert capsys.readouterr().out.strip() == f"prtrail {__version__}"


def test_version_flag_from_a_subprocess():
    env = dict(os.environ, PYTHONPATH=str(ROOT / "src"))
    out = subprocess.run([sys.executable, "-m", "prtrail", "--version"], capture_output=True, text=True, timeout=60,
                         env=env)
    assert out.returncode == 0
    assert out.stdout.strip() == f"prtrail {__version__}"


def test_version_is_single_sourced():
    tomllib = pytest.importorskip("tomllib")  # Python 3.11+
    assert re.fullmatch(r"\d+\.\d+\.\d+", __version__)
    meta = tomllib.loads((ROOT / "pyproject.toml").read_text())
    assert "version" not in meta["project"], "the version lives in src/prtrail/__init__.py only"
    assert "version" in meta["project"]["dynamic"]
    assert meta["tool"]["hatch"]["version"]["path"] == "src/prtrail/__init__.py"


def test_help_lists_every_command_once_on_one_line(capsys, monkeypatch):
    monkeypatch.setenv("COLUMNS", "80")
    parser = build_parser()
    sub = next(a for a in parser._actions if a.dest == "command")
    names = list(sub.choices)
    with pytest.raises(SystemExit):
        main(["--help"])
    out = capsys.readouterr().out
    rows = re.findall(r"^    (\S+)\s{2,}(.+)$", out, flags=re.M)
    listed = [name for name, _ in rows]
    assert sorted(listed) == sorted(names)
    for name, text in rows:
        assert text.strip(), f"{name} has no help line"
    # each help row fits on one line: the next line is another command row or the end of the list
    block = out.split("\n  <command>\n", 1)[1].split("\n\n", 1)[0]  # up to the next section, any Python
    lines = [ln for ln in block.splitlines() if ln.strip()]
    assert len(lines) == len(names), "a command's help wrapped onto a second line"
    known = [n for n in listed if n in COMMAND_ORDER]
    assert known == sorted(known, key=COMMAND_ORDER.index)
    assert listed[:2] == ["demo", "doctor"]


def test_pypi_readme_rewrites_relative_links_only():
    import importlib.util

    script = ROOT / ".github" / "scripts" / "pypi_readme.py"
    if not script.exists():
        pytest.skip("release helper is in the git repo only, not the sdist")
    spec = importlib.util.spec_from_file_location("pypi_readme", script)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    text = "![shot](docs/a.png) [use](./docs/USAGE.md) [site](https://x.dev/y) [top](#install)"
    out = mod.rewrite(text, "v9.9.9")
    assert "![shot](https://raw.githubusercontent.com/anupam8nith/prtrail/v9.9.9/docs/a.png)" in out
    assert "[use](https://github.com/anupam8nith/prtrail/blob/v9.9.9/docs/USAGE.md)" in out
    assert "[site](https://x.dev/y)" in out and "[top](#install)" in out


def test_sdist_patterns_are_anchored_so_desktop_files_stay_out():
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    block = re.search(r"\[tool\.hatch\.build\.targets\.sdist\].*?include = \[(.*?)\]", text, re.S).group(1)
    patterns = re.findall(r'"([^"]+)"', block)
    assert patterns and all(p.startswith("/") for p in patterns), patterns
