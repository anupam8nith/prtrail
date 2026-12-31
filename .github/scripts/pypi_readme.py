"""Point README.md's relative links and images at GitHub, for the PyPI project page.

PyPI shows README.md as the project description but cannot resolve links like
``docs/USAGE.md`` or ``docs/screenshots/x.png``. Run this on a throwaway checkout right before
building a release (release.yml does it): it rewrites README.md in place, pinned to the release ref.

    python .github/scripts/pypi_readme.py v0.2.0

Images go to raw.githubusercontent.com and links to github.com/.../blob/<ref>/; absolute URLs and
#anchors are left alone. Do not commit the rewritten README.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

REPO = "anupam8nith/prtrail"
LINK = re.compile(r"(!?)\[([^\]]*)\]\(([^)\s]+)\)")


def rewrite(text: str, ref: str) -> str:
    def fix(m: re.Match) -> str:
        bang, label, target = m.groups()
        if re.match(r"^[a-z][a-z0-9+.-]*:", target, re.I) or target.startswith(("#", "/")):
            return m.group(0)
        path = target[2:] if target.startswith("./") else target
        if bang:
            url = f"https://raw.githubusercontent.com/{REPO}/{ref}/{path}"
        else:
            url = f"https://github.com/{REPO}/blob/{ref}/{path}"
        return f"{bang}[{label}]({url})"

    return LINK.sub(fix, text)


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: pypi_readme.py <git ref, for example v0.2.0>", file=sys.stderr)
        return 2
    readme = Path(__file__).resolve().parents[2] / "README.md"
    readme.write_text(rewrite(readme.read_text(encoding="utf-8"), argv[1]), encoding="utf-8")
    print(f"README.md links now point at github.com/{REPO} at {argv[1]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
