"""Drive the built app the way a person would, on a GitHub runner. Standard library only.

    python desktop/ci/drive.py <app> <output folder> [--fake-claude <repo root>]

``<app>`` is prtrail.app on a Mac, prtrail.exe on Windows, or a Python command for a local check. It opens the
real window, reads what the window shows, takes pictures, quits it the way the system does, and checks that
nothing is left running. Exits 1 if any check failed; results go to <output folder>/results.json.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

MAC, WIN = sys.platform == "darwin", sys.platform == "win32"
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


# The bugs planted in the sample repo (examples/make_acme_repo.py).
PLANTED = ("services/jobs.py:58", "workers/extract.py:22", "workers/extract.py:47")


class Failed(Exception):
    pass


class App:
    def __init__(self, target: str, out: Path, env: dict[str, str], label: str) -> None:
        self.target, self.out, self.label = target, out, label
        self.home = Path(tempfile.mkdtemp(prefix="prtrail-home-"))
        self.env = {"PRTRAIL_HOME": str(self.home), **env}
        self.state: dict = {}

    def open(self) -> float:
        t0 = time.monotonic()
        if MAC and self.target.endswith(".app"):
            # Through LaunchServices, like a double click: launchd's bare environment, not this shell's.
            cmd = ["env", "-i", f"HOME={Path.home()}", f"USER={os.environ.get('USER', '')}", "/usr/bin/open", "-n"]
            for k, v in self.env.items():
                cmd += ["--env", f"{k}={v}"]
            cmd += [self.target, "--args", "--test-hooks"]
            subprocess.run(cmd, check=True)
        else:
            argv = self.target.split("|") + ["--test-hooks"]
            subprocess.Popen(argv, env={**os.environ, **self.env}, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             stdin=subprocess.DEVNULL)
        self.wait("the app to serve its page", self._load_state, 60)
        self.wait("the start screen", lambda: "Review a pull request" in self.read().get("text", ""), 60)
        return time.monotonic() - t0

    def _load_state(self) -> bool:
        try:
            self.state = json.loads((self.home / "desktop.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        return self.call("/api/health").get("ok") is True

    def call(self, path: str, post: bool = False, /, **query: str) -> dict:
        url = f"http://127.0.0.1:{self.state['port']}{path}" + ("?" + urllib.parse.urlencode(query) if query else "")
        req = urllib.request.Request(url, headers={"X-Prtrail-Token": self.state["token"]}, data=b"" if post else None)
        try:
            with OPENER.open(req, timeout=60) as r:
                return json.loads(r.read().decode("utf-8"))
        except (OSError, ValueError) as exc:
            return {"error": str(exc)}

    def read(self) -> dict:
        return self.call("/desktop/test/read")

    def visible(self, selector: str) -> str:
        """What a person can read of one element; empty if it is missing or inside a closed drawer."""
        return self.call("/desktop/test/visible", selector=selector).get("text", "")

    def click(self, selector: str) -> None:
        r = self.call("/desktop/test/click", True, selector=selector)
        if not r.get("ok"):
            raise Failed(f"could not click {selector}: {r}")

    def fill(self, selector: str, value: str) -> None:
        r = self.call("/desktop/test/fill", True, selector=selector, value=value)
        if not r.get("ok"):
            raise Failed(f"could not fill {selector}: {r}")

    def wait(self, what: str, test, seconds: float = 30) -> None:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            try:
                if test():
                    return
            except Failed:
                pass
            time.sleep(0.4)
        shown = self.read() if self.state else {}
        raise Failed(f"waited {seconds:.0f} s for {what}; the window shows {json.dumps(shown)[:1500]}")

    def wait_text(self, text: str, seconds: float = 30) -> None:
        self.wait(repr(text), lambda: text.lower() in self.read().get("text", "").lower(), seconds)

    def picture(self, name: str) -> None:
        time.sleep(0.8)
        path = self.out / f"{name}.png"
        try:
            if MAC:
                subprocess.run(["/usr/sbin/screencapture", "-x", str(path)], timeout=20, check=True)
            elif WIN:
                script = ("Add-Type -AssemblyName System.Windows.Forms,System.Drawing;"
                          "$b=[System.Windows.Forms.Screen]::PrimaryScreen.Bounds;"
                          "$i=New-Object System.Drawing.Bitmap $b.Width,$b.Height;"
                          "$g=[System.Drawing.Graphics]::FromImage($i);$g.CopyFromScreen($b.Location,"
                          "[System.Drawing.Point]::Empty,$b.Size);"
                          f"$i.Save('{path}')")
                subprocess.run(["powershell", "-NoProfile", "-Command", script], timeout=40, check=True)
            elif shutil.which("import"):
                subprocess.run(["import", "-window", "root", str(path)], timeout=20, check=True)
            print(f"  picture {name}: {path.stat().st_size // 1024} KB")
        except (OSError, subprocess.SubprocessError) as exc:
            print(f"  no picture {name}: {exc}")

    def look(self) -> str:
        """The page is styled and fits its window, as the page itself measures it."""
        r = self.read()
        if not r.get("styled") or not r.get("font"):
            raise Failed(f"the stylesheet or font did not load: {r.get('styled')}, {r.get('font')}")
        if r.get("overflow", 0) > 0:
            raise Failed(f"the page is {r['overflow']} px wider than its window")
        return f"{r['size'][0]} x {r['size'][1]} px, {r['theme']} theme"

    def alive(self) -> bool:
        pid = int(self.state["pid"])
        if WIN:
            out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True).stdout
            return str(pid) in out
        # ps, because a finished child of this script still answers kill(pid, 0)
        out = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
        return bool(out) and not out.startswith("Z")

    def quit(self) -> float:
        """Ask the app to quit as the system does: Command+Q's event on a Mac, the close button on Windows."""
        t0 = time.monotonic()
        pid = int(self.state["pid"])
        if MAC and self.target.endswith(".app"):
            js = ('ObjC.import("AppKit");'
                  f'$.NSRunningApplication.runningApplicationWithProcessIdentifier({pid}).terminate')
            subprocess.run(["osascript", "-l", "JavaScript", "-e", js], check=True, timeout=30)
        elif WIN:
            r = subprocess.run(["powershell", "-NoProfile", "-Command", f"(Get-Process -Id {pid}).CloseMainWindow()"],
                               capture_output=True, text=True, timeout=30)
            if "True" not in r.stdout:
                raise Failed(f"the window did not take the close message: {r.stdout} {r.stderr}")
        else:
            self.call("/desktop/test/close", True)
        self.wait("the app to quit", lambda: not self.alive(), 25)
        took = time.monotonic() - t0
        if self.call("/api/health").get("ok"):
            raise Failed("the server still answers after the app quit")
        if (self.home / "desktop.json").exists():
            raise Failed("the app did not clean up after itself (desktop.json is still there)")
        stamps = {k: line.split(" INFO ")[0] for line in self.log().splitlines() for k in ("stopping", "stopped")
                  if line.endswith(": " + k)}
        parse = lambda t: datetime.strptime(t, "%Y-%m-%d %H:%M:%S,%f")  # noqa: E731
        self.stop_seconds = (parse(stamps["stopped"]) - parse(stamps["stopping"])).total_seconds()
        return took

    def kill(self) -> None:
        if self.state and self.alive():
            if WIN:
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(self.state["pid"])], capture_output=True)
            else:
                subprocess.run(["kill", "-9", str(self.state["pid"])])

    def log(self) -> str:
        try:
            return (self.home / "desktop.log").read_text(encoding="utf-8", errors="replace")
        except OSError:
            return "(no log)"


def fake_claude(root: Path) -> str:
    """Install a scripted ``claude`` where the real installers put it. Returns where."""
    if WIN:
        # npm's layout: claude.cmd next to node_modules, which cmd.exe must not be asked to run
        folder = Path(os.environ["APPDATA"]) / "npm"
        cli = folder / "node_modules" / "@anthropic-ai" / "claude-code" / "cli.js"
        cli.parent.mkdir(parents=True, exist_ok=True)
        cli.write_text("const r=require('child_process').spawnSync(" + json.dumps(sys.executable) + ",["
                       + json.dumps(str(root / "desktop" / "ci" / "claude_stub.py"))
                       + ",...process.argv.slice(2)],{stdio:'inherit'});process.exit(r.status);", encoding="utf-8")
        shim = folder / "claude.cmd"
        shim.write_text('@ECHO off\r\nGOTO start\r\n:find_dp0\r\nSET dp0=%~dp0\r\nEXIT /b\r\n:start\r\nSETLOCAL\r\n'
                        'CALL :find_dp0\r\nIF EXIST "%dp0%\\node.exe" (\r\n  SET "_prog=%dp0%\\node.exe"\r\n) ELSE (\r\n'
                        '  SET "_prog=node"\r\n)\r\n"%_prog%"  "%dp0%\\node_modules\\@anthropic-ai\\claude-code\\cli.js" %*\r\n',
                        encoding="utf-8")
        return str(shim)
    folder = Path.home() / ".local" / "bin"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "claude"
    path.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{root / "desktop" / "ci" / "claude_stub.py"}" "$@"\n')
    path.chmod(0o755)
    return str(path)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("app")
    ap.add_argument("out")
    ap.add_argument("--fake-claude", metavar="REPO", help="also review the sample repo through a scripted claude")
    args = ap.parse_args()
    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    results: list[dict] = []
    current: list[App] = []

    def check(name: str, fn) -> bool:
        t0 = time.monotonic()
        try:
            detail = fn() or ""
            ok = True
        except Exception as exc:  # noqa: BLE001
            detail, ok = f"{type(exc).__name__}: {exc}", False
        results.append({"check": name, "ok": ok, "detail": str(detail), "seconds": round(time.monotonic() - t0, 1)})
        print(f"[{'ok' if ok else 'FAIL'}] {name} ({results[-1]['seconds']} s) {detail}", flush=True)
        return ok

    def session(label: str, env: dict[str, str], steps: list) -> None:
        app = App(args.app, out, env, label)
        current.append(app)
        try:
            if check(f"{label}: opens", lambda: f"start screen after {app.open():.1f} s"):
                for name, fn in steps:
                    if not check(f"{label}: {name}", lambda: fn(app)):
                        app.picture(f"{label}-failed")
                check(f"{label}: quits cleanly", lambda: f"gone after {app.quit():.1f} s, of which the app needed {app.stop_seconds:.1f} s")
        finally:
            app.kill()
            (out / f"{label}.log").write_text(app.log(), encoding="utf-8")

    # 1. A first-time user: no model, so the setup card says so and the demo still opens.
    def setup_seen(app: App) -> str:
        app.wait("the setup check", lambda: app.call("/desktop/api/setup").get("summary") is not None, 60)
        app.wait_text("Not found on this computer", 60)
        app.picture("1-start-screen")
        s = app.call("/desktop/api/setup")
        if s["ready"]:
            raise Failed(f"nothing is signed in here, yet setup says ready: {s}")
        if not app.read().get("bridge"):
            raise Failed("the folder picker is not connected")
        return s["summary"] + " " + "; ".join(f"{t['name']}: {t['state']}" for t in s["tools"] + s["models"])

    def no_model(app: App) -> str:
        app.fill("#link", "https://github.com/owner/repo/pull/12")
        app.click("#check")
        app.wait_text("See Setup on this screen", 60)
        return "says that no model is ready, and where to fix it"

    def demo(app: App) -> str:
        app.click("#demo")
        app.wait("the demo", lambda: "acme/docs-api #412" in app.read().get("text", ""), 30)
        app.wait("the demo's first findings", lambda: "finding" in app.read().get("text", "").lower(), 60)
        app.picture("2-demo")
        return app.read()["url"].split("#", 1)[1]

    def second_launch(app: App) -> str:
        if MAC:
            subprocess.run([str(Path(args.app) / "Contents" / "MacOS" / "prtrail")] if args.app.endswith(".app")
                           else args.app.split("|"), env={**os.environ, **app.env}, timeout=60)
        else:
            subprocess.run(args.app.split("|"), env={**os.environ, **app.env}, timeout=60)
        if "already open" not in app.log():
            raise Failed("the second launch did not hand over to the first")
        return "a second launch hands over to the open window"

    session("first-run", {}, [("setup card", setup_seen), ("looks right", App.look), ("review without a model is refused clearly", no_model),
                              ("demo opens", demo), ("demo looks right", App.look), ("one window only", second_launch)])

    # 2. No git at all: the PATH holds nothing.
    def no_git(app: App) -> str:
        app.wait_text("Git is not installed", 60)
        app.picture("3-no-git")
        s = app.call("/desktop/api/setup")
        if s["tools"][0]["state"] != "missing":
            raise Failed(str(s["tools"][0]))
        return s["summary"]

    empty = tempfile.mkdtemp(prefix="empty-path-")
    keep = os.environ.get("SystemRoot", "") + "\\System32" if WIN else empty
    session("no-git", {"PRTRAIL_DESKTOP_PATH": keep}, [("says that git is missing", no_git)])

    # 3. claude installed only where a terminal would find it, and a whole review through it.
    if args.fake_claude:
        root = Path(args.fake_claude).resolve()
        where = fake_claude(root)
        repo = Path(tempfile.mkdtemp(prefix="acme-")) / "docs-api"
        subprocess.run([sys.executable, str(root / "examples" / "make_acme_repo.py"), str(repo)], check=True,
                       stdout=subprocess.DEVNULL)

        def found(app: App) -> str:
            app.wait_text("signed in. Reviews draw on", 60)
            return f"found at {where}" + ("" if WIN else ", which is not on the PATH a Mac gives an app")

        def review(app: App) -> str:
            app.click("#kind-local")
            app.fill("#folder", str(repo))
            app.fill("#base", "main")
            app.fill("#head", "feature/async-extraction")
            app.click("#check")
            app.wait_text("Estimated cost", 60)
            app.picture("4-estimate")
            app.click("#start")
            app.wait("the live view", lambda: "/live" in app.read().get("url", ""), 60)
            sid = urllib.parse.unquote(app.read()["url"].split("#/s/")[1].split("/")[0])

            def done() -> bool:
                run = app.call(f"/api/sessions/{sid}").get("run") or {}
                if run.get("status") in ("failed", "paused"):
                    raise RuntimeError(f"the review {run['status']}: {run.get('message')}")
                return run.get("status") == "done"

            app.wait("the review to finish", done, 150)
            st = app.call(f"/api/sessions/{sid}")
            app.picture("5-review")
            shown = [f for f in st["findings"] if f["status"] in ("confirmed", "potential")]
            app.sid = sid
            cov = st["coverage"]
            if not shown or cov["logic_lines_done"] != cov["logic_lines_total"]:
                raise Failed(f"{len(shown)} findings, coverage {cov['logic_lines_done']}/{cov['logic_lines_total']}")
            return (f"{len(shown)} findings, {cov['logic_lines_done']}/{cov['logic_lines_total']} lines, verdict "
                    f"{st['verdict']['label']}")

        def show_findings(app: App, sid: str) -> str:
            """Open a review's Findings tab and wait until each planted bug can be seen without the drawer."""
            app.call("/desktop/test/open", True, path="/desktop")
            app.wait_text("Review a pull request", 30)
            app.call("/desktop/test/open", True, path=f"/#/s/{urllib.parse.quote(sid)}/findings")
            all_ = app.call(f"/api/sessions/{sid}")["findings"]
            seen = []
            for place in PLANTED:
                ids = [f["id"] for f in all_ if f"{f['file']}:{f['line']}" == place]
                app.wait(f"the planted bug at {place}",
                         lambda: any(place in app.visible(f"#finding-{i}") for i in ids), 30)  # noqa: B023
                f = next(f for f in all_ if f["id"] in ids and app.visible(f"#finding-{f['id']}"))
                seen.append(f"{place} ({f['severity']}, {f['status']})")
            # The other side of the check: what the drawer holds must not count as seen.
            hidden = [f["id"] for f in all_ if f["status"] == "demoted" and not app.visible(f"#finding-{f['id']}")]
            if "Demoted findings" not in app.read().get("text", "") or not hidden:
                raise Failed("expected a closed drawer with the disproved findings")
            return "seen: " + ", ".join(seen) + f"; {len(hidden)} disproved findings stay in the closed drawer"

        def three_bugs(app: App) -> str:
            said = show_findings(app, app.sid)
            app.picture("6-findings")
            return said

        def cut_by_budget(app: App) -> str:
            """On Dec 26 a real model ranked a planted bug below the finding budget, and it ended up in the drawer.
            The scripted review never does, so save a copy of the review with one bug cut that way and open it."""
            sid = app.sid + "-budget"
            db = sqlite3.connect(app.home / "sessions.db", timeout=30)
            db.row_factory = sqlite3.Row
            row = dict(db.execute("select * from sessions where id = ?", (app.sid,)).fetchone())
            st = json.loads(row["state_json"].replace(app.sid, sid))
            bug = next(f for f in st["findings"] if f"{f['file']}:{f['line']}" == PLANTED[0])
            bug.update(status="demoted", demoted_reason=f"Over the finding budget of {st['finding_budget']}; ranked lower "
                                                        "by severity and confidence.")
            row.update(id=sid, state_json=json.dumps(st))
            db.execute(f"insert into sessions ({','.join(row)}) values ({','.join('?' * len(row))})", list(row.values()))
            db.execute("insert into events select ?, run_id, seq, json from events where session_id = ?", (sid, app.sid))
            db.commit()
            db.close()
            said = show_findings(app, sid)
            if bug["title"] not in app.visible(".also-verified"):
                raise Failed("the bug the budget cut is not under Also verified")
            app.picture("7-findings-over-budget")
            return said + f"; {PLANTED[0]} is under Also verified"

        def quit_running(app: App) -> str:
            app.call("/desktop/test/open", True, path="/desktop")
            app.wait_text("Review a pull request", 30)
            app.click("#kind-local")
            for sel, val in (("#folder", str(repo)), ("#base", "main"), ("#head", "feature/async-extraction")):
                app.fill(sel, val)
            app.click("#check")
            app.wait_text("Estimated cost", 60)
            app.click("#start")
            app.wait("a second review to run", lambda: any(s.get("status") == "running" and s.get("source") == "live"
                                                          for s in app.call("/api/sessions") or []), 60)
            time.sleep(2)
            return "a second review is running; the next check quits in the middle of it"

        session("with-claude", {"FAKE_CLAUDE_DELAY": "0.2"},
                [("finds claude outside its PATH", found), ("reviews a repo end to end", review),
                 ("shows all 3 planted bugs, drawer closed", three_bugs),
                 ("shows a bug the finding budget cut, drawer closed", cut_by_budget),
                 ("starts another review", quit_running)])
        app = current[-1]

        def paused() -> str:
            left = subprocess.run(["ps", "-A", "-o", "command="], capture_output=True, text=True).stdout if not WIN else \
                subprocess.run(["powershell", "-NoProfile", "-Command",
                                "Get-CimInstance Win32_Process | ForEach-Object CommandLine"], capture_output=True,
                               text=True).stdout
            if "claude_stub.py" in left:
                raise Failed("a claude process is still running after the app quit")
            if "paused review" not in app.log():
                raise Failed("the running review was not saved as paused")
            db = sqlite3.connect(app.home / "sessions.db")
            n = db.execute("select count(*) from sessions").fetchone()[0]
            db.close()
            return f"the review was saved as paused, {n} sessions kept, no claude process left"

        check("with-claude: quitting mid-review pauses it", paused)

    (out / "results.json").write_text(json.dumps(results, indent=1), encoding="utf-8")
    bad = [r for r in results if not r["ok"]]
    print(f"{len(results) - len(bad)} of {len(results)} checks passed")
    if bad:
        for a in current:
            print(f"--- log of {a.label}\n{a.log()[-6000:]}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
