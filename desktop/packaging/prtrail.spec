# PyInstaller recipe: one folder on Windows, prtrail.app on a Mac.
#   pyinstaller desktop/packaging/prtrail.spec --noconfirm --distpath desktop/dist --workpath desktop/build
import re
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_submodules, copy_metadata

HERE = Path(SPECPATH)
DESKTOP, ROOT = HERE.parent, HERE.parent.parent
VERSION = re.search(r'__version__ = "([^"]+)"', (ROOT / "src/prtrail/__init__.py").read_text(encoding="utf-8")).group(1)
MAC, WIN = sys.platform == "darwin", sys.platform == "win32"

datas = collect_data_files("prtrail") + [(str(DESKTOP / "prtrail_desktop" / "static"), "prtrail_desktop/static")]
licenses = DESKTOP / "build" / "THIRD-PARTY-LICENSES.txt"
if licenses.is_file():
    datas.append((str(licenses), "."))
datas.append((str(ROOT / "LICENSE"), "."))

a = Analysis(
    [str(HERE / "launch.py")],
    pathex=[str(ROOT / "src"), str(DESKTOP)],
    datas=datas,
    # prtrail imports most of its engine inside functions
    hiddenimports=collect_submodules("prtrail") + collect_submodules("prtrail_desktop")
    + ["uvicorn.logging", "uvicorn.loops.auto", "uvicorn.protocols.http.auto", "uvicorn.protocols.websockets.auto",
       "uvicorn.lifespan.on"],
    excludes=["tkinter", "PyQt6", "PySide6", "qtpy", "gi", "PIL", "numpy", "pytest", "IPython"]
    if MAC or WIN else ["tkinter", "PIL", "pytest"],
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz, a.scripts,
    # A frozen app ignores PYTHONUTF8. prtrail asks for UTF-8 where it reads text; this covers its libraries too.
    [("X utf8_mode=1", None, "OPTION")],
    exclude_binaries=True, name="prtrail", console=False, upx=False,
    icon=str(HERE / ("prtrail.icns" if MAC else "prtrail.ico")),
    version=str(DESKTOP / "build" / "version_info.txt") if WIN else None,
)
coll = COLLECT(exe, a.binaries, a.datas, name="prtrail", upx=False)

if MAC:
    app = BUNDLE(
        coll, name="prtrail.app", icon=str(HERE / "prtrail.icns"), bundle_identifier="info.anupam.prtrail",
        version=VERSION,
        info_plist={
            "CFBundleDisplayName": "prtrail", "CFBundleShortVersionString": VERSION, "CFBundleVersion": VERSION,
            "LSMinimumSystemVersion": "13.0", "LSApplicationCategoryType": "public.app-category.developer-tools",
            "NSHighResolutionCapable": True, "NSRequiresAquaSystemAppearance": False,
            "NSHumanReadableCopyright": "Apache License 2.0",
            # The window shows a page from this computer only.
            "NSAppTransportSecurity": {"NSAllowsLocalNetworking": True},
            "NSDocumentsFolderUsageDescription": "prtrail reads the repository you choose, to review it.",
            "NSDesktopFolderUsageDescription": "prtrail reads the repository you choose, to review it.",
            "NSDownloadsFolderUsageDescription": "prtrail reads the repository you choose, to review it.",
            "NSRemovableVolumesUsageDescription": "prtrail reads the repository you choose, to review it.",
        },
    )
