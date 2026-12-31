"""The native window (WKWebView on macOS, WebView2 on Windows), its menu and what happens on close."""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import webbrowser
from pathlib import Path
from typing import Any, Optional

log = logging.getLogger("prtrail.desktop")

QUIT_TITLE = "A review is still running"
QUIT_TEXT = "Quit prtrail? The review is saved as paused, and you can resume it later."
WEBVIEW2_LINK = "https://developer.microsoft.com/microsoft-edge/webview2/"
_WEBVIEW2_KEY = r"Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"


def webview2_version() -> Optional[str]:
    """The installed WebView2 runtime (Windows only), from the registry keys Microsoft documents."""
    import winreg

    for root, key in ((winreg.HKEY_LOCAL_MACHINE, "SOFTWARE\\WOW6432Node\\" + _WEBVIEW2_KEY),
                      (winreg.HKEY_LOCAL_MACHINE, "SOFTWARE\\" + _WEBVIEW2_KEY),
                      (winreg.HKEY_CURRENT_USER, "Software\\" + _WEBVIEW2_KEY)):
        try:
            with winreg.OpenKey(root, key) as k:
                value = str(winreg.QueryValueEx(k, "pv")[0])
        except OSError:
            continue
        if value and value != "0.0.0.0":
            return value
    return None


def alert(title: str, text: str) -> None:
    """A native message box that works before, or without, the web view."""
    log.warning("%s: %s", title, text)
    try:
        if sys.platform == "win32":
            import ctypes

            ctypes.windll.user32.MessageBoxW(None, text, title, 0x10 | 0x10000)
        elif sys.platform == "darwin":
            import AppKit

            a = AppKit.NSAlert.alloc().init()
            a.setMessageText_(title)
            a.setInformativeText_(text)
            a.runModal()
        else:
            print(f"{title}: {text}", file=sys.stderr)
    except Exception:
        log.exception("could not show a message box")


def confirm(title: str, text: str) -> bool:
    """A yes or no question, asked on the UI thread from inside the close event."""
    if sys.platform == "win32":
        import ctypes

        # OK and Cancel, question mark, task modal, in front
        return ctypes.windll.user32.MessageBoxW(None, text, title, 0x1 | 0x20 | 0x2000 | 0x10000) == 1
    if sys.platform == "darwin":
        import AppKit

        a = AppKit.NSAlert.alloc().init()
        a.setMessageText_(title)
        a.setInformativeText_(text)
        a.addButtonWithTitle_("Quit")
        a.addButtonWithTitle_("Cancel")
        return a.runModal() == AppKit.NSAlertFirstButtonReturn
    return True


class Bridge:
    """What the page can call natively."""

    def __init__(self) -> None:
        self._window: Any = None

    def pick_folder(self) -> Optional[str]:
        import webview

        picked = self._window.create_file_dialog(webview.FileDialog.FOLDER)
        return str(picked[0]) if picked else None


def _open_folder(path: Path) -> None:
    if sys.platform == "win32":
        os.startfile(path)  # type: ignore[attr-defined]
    else:
        subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", str(path)])


def show(backend: Any, *, log_path: Path, test_hooks: bool = False) -> int:
    """Open the window and block until it is closed."""
    if sys.platform == "win32" and not webview2_version():
        alert("prtrail needs the WebView2 runtime",
              "Windows 11 includes it and this computer does not have it. The download page opens next: install the "
              "Evergreen Bootstrapper, then open prtrail again.")
        webbrowser.open(WEBVIEW2_LINK)
        return 1

    import webview
    from webview.menu import Menu, MenuAction, MenuSeparator

    bridge = Bridge()
    window = webview.create_window("prtrail", backend.start_url, js_api=bridge, width=1360, height=880,
                                   min_size=(720, 560), text_select=True, zoomable=True,
                                   background_color="#F7F7F5")
    bridge._window = window

    minimized = {"now": False}
    window.events.minimized += lambda: minimized.update(now=True)
    window.events.restored += lambda: minimized.update(now=False)

    def focus() -> None:
        if minimized["now"]:  # restoring a maximized window would shrink it
            window.restore()
        window.show()
        if sys.platform == "darwin":
            import AppKit
            from PyObjCTools import AppHelper

            AppHelper.callAfter(AppKit.NSApp.activateIgnoringOtherApps_, True)

    def closing() -> bool:
        if backend.running_reviews():
            if test_hooks:
                log.info("test hooks: would ask before quitting")
            elif not confirm(QUIT_TITLE, QUIT_TEXT):
                return False
        if sys.platform == "win32":
            window.hide()  # stopping can take a few seconds, and a frozen window looks like a crash
        # Here and not after the event loop: Command+Q ends the process from inside AppKit.
        backend.stop()
        return True

    backend.on_focus = focus
    window.events.closing += closing
    if test_hooks:
        from .test_hooks import add_routes

        add_routes(backend, window)

    menu = [
        Menu("Reviews", [MenuAction("New review", lambda: window.load_url(backend.start_url)),
                         MenuAction("All reviews", lambda: window.load_url(backend.base + "/#/")),
                         MenuAction("Stats", lambda: window.load_url(backend.base + "/#/stats"))]),
        Menu("Help", [MenuAction("prtrail on GitHub", lambda: webbrowser.open("https://github.com/anupam8nith/prtrail")),
                      MenuSeparator(),
                      MenuAction("Show the log file", lambda: _open_folder(log_path.parent))]),
    ]
    if sys.platform == "win32" and getattr(sys, "frozen", False):
        # PyInstaller points the DLL search at the app's folder and children inherit it; git must not load ours.
        import ctypes

        ctypes.windll.kernel32.SetDllDirectoryW(None)
    storage = backend.home / "desktop-webview"
    webview.start(menu=menu, private_mode=False, storage_path=str(storage),
                  gui={"win32": "edgechromium", "darwin": "cocoa"}.get(sys.platform))
    return 0
