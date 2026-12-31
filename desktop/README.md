# The desktop app

prtrail's server and UI in a native window, for people who don't want a terminal. It adds a start screen (pick a pull
request, see the cost, start), a setup check, and a clean quit. The engine, the UI and the saved reviews are prtrail's own.

- To install a build: [INSTALL.md](INSTALL.md).
- Why it is built this way: the desktop section of [docs/decisions.md](../docs/decisions.md).

| Path | What |
|---|---|
| `prtrail_desktop/app.py` | starts the server, one app at a time, stops everything on quit |
| `prtrail_desktop/env.py` | the PATH and keys a terminal would have |
| `prtrail_desktop/procs.py` | git, gh, claude and codex as child processes of a windowed app |
| `prtrail_desktop/reviews.py`, `web.py` | check the cost, start a review, the demo; the start screen's API |
| `prtrail_desktop/setup_checks.py` | the Setup card |
| `prtrail_desktop/window.py` | the window, menu and close question |
| `prtrail_desktop/static/` | the start screen; it borrows the built UI's stylesheet |
| `packaging/` | PyInstaller recipe, Windows installer, icons, licenses |
| `ci/drive.py` | opens the built app on a runner and uses it like a person |

## Work on it

```sh
pip install -e ".[dev]" pywebview
cd desktop
python -m prtrail_desktop               # the window (macOS, Windows, or Linux with GTK or Qt)
python -m prtrail_desktop --no-window   # serve only, and print the address to open in a browser
python -m pytest tests
```

## Build it

Run **Desktop apps** from the repo's Actions tab, or push a branch named `desktop-build/windows` or
`desktop-build/macos`. The installer and the DMG are workflow artifacts for two weeks. It does not run by itself, because
building and checking both apps takes about 20 minutes, and on a private copy a Mac minute counts as ten Linux minutes. To build on your own machine, follow the steps
in `.github/workflows/desktop.yml`.
