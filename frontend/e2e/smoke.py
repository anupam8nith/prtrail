"""End-to-end smoke test for the prtrail localhost UI.

Start a server first, for example:

    prtrail demo --port 8770 --no-open

then run:

    python frontend/e2e/smoke.py http://127.0.0.1:8770 [--session acme-docs-api-412] [--answer] [--chromium /path]

It walks the guided review end to end (story, every step with the keyboard),
opens each tab, the fix brief modal and the shortcut help, optionally answers
the first open question, and fails if the page logs any console error.
"""

from __future__ import annotations

import argparse
import os
import sys
import time

from playwright.sync_api import Page, expect, sync_playwright

ARGS = [
    "--no-sandbox", "--no-zygote", "--use-gl=angle", "--use-angle=swiftshader",
    "--in-process-gpu", "--disable-setuid-sandbox", "--headless=new",
]


def log(msg: str) -> None:
    print(f"[smoke] {msg}", flush=True)


def walk(page: Page, timeout_s: float) -> int:
    """Press Next until the review is finished and every step was shown."""
    seen = 0
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        verdict_link = page.get_by_role("link", name="See the verdict")
        if verdict_link.count() and verdict_link.is_visible():
            return seen
        nxt = page.locator(".stage-nav .btn.primary")
        if nxt.count() and nxt.is_enabled():
            page.keyboard.press("ArrowRight")
            page.wait_for_timeout(250)
            title = page.locator("#step-title")
            if title.count():
                expect(title).to_be_visible()
                expect(page.locator(".code tr").first).to_be_visible()
                kinds = page.locator(".box .label").all_inner_texts()
                assert kinds, "a step rendered no boxes"
                seen += 1
                log(f"step {seen}: {title.inner_text()} ({', '.join(k.split()[0] for k in kinds)})")
        else:
            page.wait_for_timeout(500)  # the next step is still being walked
    raise AssertionError("the review did not finish in time")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("url", help="server URL, e.g. http://127.0.0.1:8770")
    ap.add_argument("--session", default="acme-docs-api-412")
    ap.add_argument("--answer", action="store_true", help="also answer the first open question")
    ap.add_argument("--timeout", type=float, default=240)
    ap.add_argument("--chromium", default=os.environ.get("PRTRAIL_CHROMIUM", "/tmp/chromium"))
    args = ap.parse_args()
    base = args.url.rstrip("/")
    errors: list[str] = []

    with sync_playwright() as p:
        launch = {"args": ARGS}
        if args.chromium and os.path.exists(args.chromium):
            launch["executable_path"] = args.chromium
        browser = p.chromium.launch(**launch)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        page.on("console", lambda m: m.type == "error" and errors.append(m.text))
        page.on("pageerror", lambda e: errors.append(str(e)))

        log("sessions list")
        page.goto(base + "/")
        expect(page.get_by_role("heading", name="Your reviews")).to_be_visible()
        expect(page.locator(".session-card").first).to_be_visible(timeout=10_000)

        log("deep link /s/<id> resolves to the guided player")
        page.goto(f"{base}/s/{args.session}")
        expect(page.locator(".strip .verdict")).to_be_visible(timeout=10_000)
        page.locator('.rail-item:has-text("Story")').click()
        expect(page.locator(".story-head h1")).to_be_visible(timeout=30_000)

        n = walk(page, args.timeout)
        log(f"walked {n} steps")
        assert n > 0, "no steps were shown"

        log("back with the keyboard")
        page.keyboard.press("ArrowLeft")
        expect(page.locator("#step-title")).to_be_visible()

        for tab, check in [
            ("findings", ".finding-card, .empty"),
            ("verdict", ".verdict-hero"),
            ("live", ".live-grid"),
            ("cost", ".phase-bars"),
        ]:
            log(f"tab {tab}")
            page.goto(f"{base}/#/s/{args.session}/{tab}")
            expect(page.locator(check).first).to_be_visible(timeout=10_000)

        log("fix brief modal")
        page.goto(f"{base}/#/s/{args.session}/findings")
        page.get_by_role("button", name="Copy fix brief").first.click()
        expect(page.get_by_role("dialog")).to_be_visible()
        expect(page.locator(".brief-pre")).to_contain_text("Review findings to verify", timeout=10_000)
        page.get_by_role("button", name="JSON").click()
        expect(page.locator(".brief-pre")).to_contain_text("{", timeout=10_000)
        page.keyboard.press("Escape")
        expect(page.get_by_role("dialog")).to_have_count(0)

        log("shortcut help")
        page.keyboard.press("?")
        expect(page.get_by_role("dialog", name="Keyboard shortcuts")).to_be_visible()
        page.keyboard.press("Escape")

        if args.answer:
            log("answer the first open question")
            page.goto(f"{base}/#/s/{args.session}/verdict")
            opt = page.locator(".q .opt").first
            if opt.count():
                opt.click()
                page.get_by_role("button", name="Send answer").first.click()
                expect(page.locator(".q .answered").first).to_be_visible(timeout=15_000)
            else:
                log("no open question, skipped")

        browser.close()

    if errors:
        log("console errors:")
        for e in errors:
            log("  " + e)
        return 1
    log("ok, no console errors")
    return 0


if __name__ == "__main__":
    sys.exit(main())
