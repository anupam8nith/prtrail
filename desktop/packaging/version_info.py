"""Write the Windows version resource (what Explorer shows under Details).

    python desktop/packaging/version_info.py <output file>
"""

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
version = re.search(r'__version__ = "([^"]+)"', (ROOT / "src/prtrail/__init__.py").read_text(encoding="utf-8")).group(1)
nums = tuple(([int(n) for n in re.findall(r"\d+", version)] + [0, 0, 0, 0])[:4])
fields = {"FileDescription": "prtrail", "ProductName": "prtrail", "FileVersion": version, "ProductVersion": version,
          "InternalName": "prtrail", "OriginalFilename": "prtrail.exe", "LegalCopyright": "Apache License 2.0"}
strings = ", ".join(f"StringStruct({k!r}, {v!r})" for k, v in fields.items())
Path(sys.argv[1]).write_text(
    f"VSVersionInfo(ffi=FixedFileInfo(filevers={nums}, prodvers={nums}, mask=0x3f, flags=0x0, OS=0x40004, fileType=0x1, "
    f"subtype=0x0, date=(0, 0)), kids=[StringFileInfo([StringTable('040904B0', [{strings}])]), "
    "VarFileInfo([VarStruct('Translation', [1033, 1200])])])\n", encoding="utf-8")
