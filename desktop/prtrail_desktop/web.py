"""The desktop app's own pages and API, added in front of prtrail's server.

* ``GET /desktop``: the start screen. ``GET /``: prtrail's UI plus one small script (a New review button).
* ``/desktop/api/*``: needs the launch token the window was opened with, because these calls can start a paid
  review. prtrail's own API is unchanged.
* Requests with any other Host header are refused, so a web page can't reach the server through DNS rebinding.
"""

from __future__ import annotations

import re
import secrets
import threading
from pathlib import Path
from typing import Any, Callable, Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel
from starlette.middleware.trustedhost import TrustedHostMiddleware

from prtrail import __version__, cli
from prtrail.config import web_dir
from prtrail.server import create_app

from . import reviews, setup_checks

STATIC = Path(__file__).resolve().parent / "static"


class ReviewBody(BaseModel):
    kind: str = "pr"
    link: str = ""
    folder: str = ""
    base: str = ""
    head: str = ""
    model: str = ""
    effort: str = ""
    budget: Optional[float] = None
    backend: str = ""
    update: bool = False

    def request(self) -> reviews.Request:
        return reviews.Request(**self.model_dump())


class FolderBody(BaseModel):
    folder: str = ""


class KeyBody(BaseModel):
    key: str


def ui_index() -> str:
    return (web_dir() / "index.html").read_text(encoding="utf-8")


def with_script(index_html: str) -> str:
    return index_html.replace("</body>", '<script src="/desktop/static/ui.js"></script></body>', 1)


def ui_stylesheet(index_html: str) -> str:
    """The built UI's stylesheet, so the start screen shares its tokens, fonts and buttons."""
    m = re.search(r'href="\.?/?(assets/[^"]+\.css)"', index_html)
    return "/" + m.group(1) if m else ""


def engine_hooks() -> Any:
    """Looked up on each use: a key or a sign-in may arrive while the app is open."""
    factory = cli._engine_factory()
    return factory() if factory is not None else None


def build_app(store: Any, *, token: str, stop: threading.Event, on_focus: Callable[[], None] = lambda: None,
              set_key: Optional[Callable[[str], None]] = None) -> FastAPI:
    app = create_app(store, engine_factory=engine_hooks)
    inner = list(app.router.routes)
    app.router.routes.clear()
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])
    demo_lock = threading.Lock()
    demo: dict = {"sid": None}

    def guard(request: Request) -> None:
        if not secrets.compare_digest(request.headers.get("x-prtrail-token", ""), token):
            raise HTTPException(403, "This page is not the prtrail window.")

    def answer(fn: Callable[[], Any]) -> Any:
        try:
            return fn()
        except reviews.ReviewProblem as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.get("/desktop", include_in_schema=False)
    def start_screen() -> HTMLResponse:
        page = (STATIC / "start.html").read_text(encoding="utf-8")
        page = page.replace("{{css}}", ui_stylesheet(ui_index())).replace("{{version}}", __version__)
        return HTMLResponse(page, headers={"Cache-Control": "no-cache"})

    @app.get("/desktop/static/{name}", include_in_schema=False)
    def static(name: str) -> FileResponse:
        path = STATIC / name
        if name not in {p.name for p in STATIC.iterdir()} or not path.is_file():
            raise HTTPException(404)
        return FileResponse(path, headers={"Cache-Control": "no-cache"})

    @app.get("/", include_in_schema=False)
    def ui() -> HTMLResponse:
        return HTMLResponse(with_script(ui_index()), headers={"Cache-Control": "no-cache"})

    @app.get("/desktop/api/setup")
    def setup(request: Request) -> dict:
        guard(request)
        return setup_checks.run()

    @app.get("/desktop/api/defaults")
    def defaults(request: Request) -> dict:
        guard(request)
        cfg = cli.load_config(reviews.Request().cwd())
        return {"model": cfg["model"], "effort": cfg["effort"], "budget": float(cfg["budget_usd"])}

    @app.post("/desktop/api/repo")
    def repo(request: Request, body: FolderBody) -> dict:
        guard(request)
        return answer(lambda: reviews.repo_info(body.folder))

    @app.post("/desktop/api/check")
    def check(request: Request, body: ReviewBody) -> dict:
        guard(request)
        return answer(lambda: reviews.check(store, body.request()))

    @app.post("/desktop/api/start")
    def start(request: Request, body: ReviewBody) -> dict:
        guard(request)
        return {"id": answer(lambda: reviews.start(store, body.request()))}

    @app.post("/desktop/api/demo")
    def open_demo(request: Request) -> dict:
        guard(request)
        with demo_lock:  # a second click joins the replay that is already playing
            sid = demo["sid"]
            alive = any(t.name == f"prtrail-replay-{sid}" for t in threading.enumerate())
            if not (sid and alive and store.exists(sid)):
                demo["sid"] = sid = reviews.open_demo(store, stop)
        return {"id": sid}

    @app.post("/desktop/api/key")
    def key(request: Request, body: KeyBody) -> dict:
        """An API key for this run of the app only: kept in memory, never written to disk or logged."""
        guard(request)
        value = body.key.strip()
        if value and (not re.fullmatch(r"sk-ant-[\w-]{8,}", value)):
            raise HTTPException(409, "That does not look like an Anthropic API key. It starts with sk-ant-.")
        (set_key or _set_key)(value)
        return {"ok": True}

    @app.post("/desktop/api/focus")
    def focus(request: Request) -> dict:
        guard(request)
        on_focus()
        return {"ok": True}

    app.router.routes.extend(inner)
    return app


def _set_key(value: str) -> None:
    import os

    if value:
        os.environ["ANTHROPIC_API_KEY"] = value
    else:
        os.environ.pop("ANTHROPIC_API_KEY", None)
