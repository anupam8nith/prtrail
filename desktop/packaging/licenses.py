"""Write the licenses of everything bundled into the app to one text file.

    python desktop/packaging/licenses.py <output file>
"""

import sys
from importlib import metadata
from pathlib import Path

BUILD_ONLY = {"pyinstaller", "pyinstaller-hooks-contrib", "pip", "setuptools", "wheel", "altgraph", "macholib",
              "pefile", "pywin32-ctypes", "pytest", "iniconfig", "pluggy", "pygments", "packaging", "httpx-dev"}


def main() -> None:
    parts = ["prtrail includes Python (https://docs.python.org/3/license.html) and these packages.\n"]
    for dist in sorted(metadata.distributions(), key=lambda d: d.metadata["Name"].lower()):
        name = dist.metadata["Name"]
        if name.lower() in BUILD_ONLY:
            continue
        kind = dist.metadata.get("License-Expression") or dist.metadata.get("License") or ""
        if not kind or len(kind) > 80:
            kind = ", ".join(c.rsplit(" :: ", 1)[-1] for c in dist.metadata.get_all("Classifier") or []
                             if c.startswith("License ::")) or "see below"
        parts.append(f"{'=' * 78}\n{name} {dist.version}\nLicense: {kind}\n")
        for f in dist.files or []:
            if any(k in f.name.upper() for k in ("LICENSE", "LICENCE", "COPYING", "NOTICE")) and f.suffix != ".py":
                try:
                    parts.append(Path(f.locate()).read_text(encoding="utf-8", errors="replace").strip() + "\n")
                except OSError:
                    pass
    Path(sys.argv[1]).write_text("\n".join(parts), encoding="utf-8")


if __name__ == "__main__":
    main()
