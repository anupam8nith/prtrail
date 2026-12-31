"""Start the server, show it in a window, and stop both together."""

from __future__ import annotations

import argparse
import json
import logging
import os
import secrets
import socket
import sys
import threading
import time
import urllib.request
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Optional

from . import env, procs

log = logging.getLogger("prtrail.desktop")
FIRST_PORT = 4327   # one more than the CLI's range start, so `prtrail open` keeps its own port
STATE_FILE = "desktop.json"


def start_logging(home: Path) -> Path:
    """A windowed app has no terminal: stdout and stderr may not exist, so everything goes to a small file."""
    path = home / "desktop.log"
    handler = RotatingFileHandler(path, maxBytes=500_000, backupCount=1, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")
    sys.excepthook = lambda t, v, tb: log.error("unhandled error", exc_info=(t, v, tb))
    threading.excepthook = lambda a: log.error("unhandled error in %s", a.thread and a.thread.name,
                                               exc_info=(a.exc_type, a.exc_value, a.exc_traceback))  # type: ignore
    return path


def free_port() -> int:
    """The same port when possible, because the window keeps the theme per address."""
    for port in range(FIRST_PORT, FIRST_PORT + 20):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            if sys.platform != "win32":
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def call(port: int, token: str, path: str, *, post: bool = False, timeout: float = 3.0) -> Optional[dict]:
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", headers={"X-Prtrail-Token": token},
                                 data=b"" if post else None, method="POST" if post else "GET")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # never send this through a proxy
    try:
        with opener.open(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except (OSError, ValueError):
        return None


def focus_running_app(home: Path) -> bool:
    """If prtrail is already open, bring its window forward instead of opening a second one."""
    try:
        state = json.loads((home / STATE_FILE).read_text(encoding="utf-8"))
        port, token, pid = int(state["port"]), str(state["token"]), int(state["pid"])
    except (OSError, ValueError, KeyError, TypeError):
        return False
    from prtrail.procutil import pid_alive

    return pid_alive(pid) and call(port, token, "/desktop/api/focus", post=True) is not None


def write_state(home: Path, port: int, token: str) -> None:
    """Port and token for a second launch, readable by this user only."""
    path = home / STATE_FILE
    path.unlink(missing_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump({"port": port, "token": token, "pid": os.getpid()}, fh)


class Backend:
    """The server and everything that has to stop with it."""

    def __init__(self, home: Path) -> None:
        import uvicorn

        from prtrail import cli
        from prtrail.store import Store

        from . import reviews, web

        reviews.install_output_capture()
        self.home = home
        self.token = secrets.token_urlsafe(24)
        self.stop_event = threading.Event()
        self.store = Store()
        self.on_focus: Any = lambda: None
        for sid in cli.pause_stale_reviews(self.store):
            log.info("review %s was interrupted earlier; it is paused", sid)
        self.port = free_port()
        self.app = web.build_app(self.store, token=self.token, stop=self.stop_event, on_focus=lambda: self.on_focus())
        self.server = uvicorn.Server(uvicorn.Config(self.app, host="127.0.0.1", port=self.port, log_config=None,
                                                    access_log=False, timeout_graceful_shutdown=2))
        self.thread = threading.Thread(target=self.server.run, name="prtrail-server", daemon=True)
        self._stopped = threading.Lock()

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def start_url(self) -> str:
        return f"{self.base}/desktop#t={self.token}"

    def start(self, timeout: float = 20.0) -> None:
        self.thread.start()
        deadline = time.monotonic() + timeout
        while not self.server.started:
            if not self.thread.is_alive() or time.monotonic() > deadline:
                raise RuntimeError("prtrail's local server did not start")
            time.sleep(0.05)
        write_state(self.home, self.port, self.token)
        log.info("serving on port %d", self.port)

    def running_reviews(self) -> list[str]:
        from . import reviews

        return reviews.running_reviews(self.store)

    def stop(self) -> None:
        """Pause running reviews, stop their tools, end the server. Safe to call twice."""
        if not self._stopped.acquire(blocking=False):
            return
        from prtrail import cli

        log.info("stopping")
        self.stop_event.set()
        try:
            for sid in cli.pause_own_reviews(self.store):
                log.info("paused review %s", sid)
        except Exception:
            log.exception("could not pause the running reviews")
        n = procs.stop_children()
        if n:
            log.info("stopped %d running tool(s)", n)
        self.store.shutdown_listeners()
        self.server.should_exit = True
        self.thread.join(timeout=4)
        (self.home / STATE_FILE).unlink(missing_ok=True)
        log.info("stopped")


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="prtrail-desktop")
    parser.add_argument("--no-window", action="store_true", help="serve only and print the address (development)")
    parser.add_argument("--test-hooks", action="store_true", help=argparse.SUPPRESS)
    # macOS may add its own arguments (-psn_...) when it opens an app
    args, _ = parser.parse_known_args(sys.argv[1:] if argv is None else argv)

    env.prepare()
    from prtrail.config import ensure_home

    home = ensure_home()
    log_path = start_logging(home)
    log.info("prtrail desktop starting (pid %d, %s)", os.getpid(), sys.platform)
    os.chdir(Path.home())  # an app opened from Finder starts in /, one from the Start menu in its own folder
    if focus_running_app(home):
        log.info("already open; brought it forward")
        return 0
    procs.install()
    backend = Backend(home)
    try:
        backend.start()
        if args.no_window:
            print(backend.start_url, flush=True)
            try:
                backend.thread.join()
            except KeyboardInterrupt:
                pass
            return 0
        from .window import show

        return show(backend, log_path=log_path, test_hooks=args.test_hooks)
    except Exception as exc:
        log.exception("could not start")
        if not args.no_window:
            from .window import alert

            alert("prtrail could not start", f"{exc}\n\nDetails are in {log_path}.")
        return 1
    finally:
        backend.stop()


def run() -> None:
    code = main()
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except (AttributeError, OSError, ValueError):
            pass
    # Everything is saved and stopped by now; don't wait for a worker thread that is still inside a call.
    os._exit(code)
