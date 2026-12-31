"""Used only with --test-hooks: lets the build's test drive the real window and read what it shows."""

from __future__ import annotations

import json
from typing import Any

from fastapi import HTTPException, Request

READ = """(function () { return JSON.stringify({url: location.href, title: document.title,
  text: document.body.innerText.slice(0, 6000), theme: document.documentElement.dataset.theme || "",
  size: [innerWidth, innerHeight], overflow: document.documentElement.scrollWidth - innerWidth,
  font: document.fonts.check('14px "Inter Variable"'), styled: getComputedStyle(document.body).fontFamily.indexOf("Inter") >= 0,
  bridge: !!(window.pywebview && window.pywebview.api && window.pywebview.api.pick_folder)}); })()"""


# The text of one element, but only if a person can see it: nothing inside a closed drawer counts.
VISIBLE = """(function (e) { if (!e || !e.getClientRects().length || e.closest("details:not([open])")) return "";
  return e.innerText; })(document.querySelector(%s))"""


def add_routes(backend: Any, window: Any) -> None:
    app = backend.app

    def guard(request: Request) -> None:
        if request.headers.get("x-prtrail-token") != backend.token:
            raise HTTPException(403)

    def read(request: Request) -> dict:
        guard(request)
        return json.loads(window.evaluate_js(READ) or "{}")

    def visible(request: Request, selector: str) -> dict:
        guard(request)
        return {"text": window.evaluate_js(VISIBLE % json.dumps(selector)) or ""}

    def click(request: Request, selector: str) -> dict:
        guard(request)
        js = f"(function(){{var e=document.querySelector({json.dumps(selector)}); if(!e) return false; e.click(); return true;}})()"
        return {"ok": bool(window.evaluate_js(js))}

    def fill(request: Request, selector: str, value: str) -> dict:
        guard(request)
        js = (f"(function(){{var e=document.querySelector({json.dumps(selector)}); if(!e) return false; "
              f"e.value={json.dumps(value)}; e.dispatchEvent(new Event('input',{{bubbles:true}})); return true;}})()")
        return {"ok": bool(window.evaluate_js(js))}

    def open_path(request: Request, path: str) -> dict:
        guard(request)
        window.load_url(backend.base + path)
        return {"ok": True}

    def close(request: Request) -> dict:
        guard(request)
        window.destroy()
        return {"ok": True}

    before = len(app.router.routes)
    app.add_api_route("/desktop/test/read", read, methods=["GET"])
    app.add_api_route("/desktop/test/visible", visible, methods=["GET"])
    app.add_api_route("/desktop/test/click", click, methods=["POST"])
    app.add_api_route("/desktop/test/fill", fill, methods=["POST"])
    app.add_api_route("/desktop/test/open", open_path, methods=["POST"])
    app.add_api_route("/desktop/test/close", close, methods=["POST"])
    added = app.router.routes[before:]
    del app.router.routes[before:]
    app.router.routes[0:0] = added
