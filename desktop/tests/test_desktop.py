"""The desktop app without its window. Run with `python -m pytest desktop/tests`; the window itself is driven by
desktop/ci/drive.py on the build runners."""

import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from prtrail import cli
from prtrail.store import Store
from prtrail_desktop import app as desktop_app
from prtrail_desktop import env, reviews, setup_checks, web

ROOT = Path(__file__).resolve().parents[2]
TOKEN = "test-token"
AUTH = {"X-Prtrail-Token": TOKEN}


@pytest.fixture(autouse=True)
def clean(tmp_path, monkeypatch):
    monkeypatch.setenv("PRTRAIL_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PRTRAIL_CLAUDE_BIN", str(tmp_path / "no-claude"))
    monkeypatch.setenv("PRTRAIL_CODEX_BIN", str(tmp_path / "no-codex"))
    for k in ("ANTHROPIC_API_KEY", "CODEX_API_KEY", "PRTRAIL_FAKE_LLM", env.OVERRIDE):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(cli, "_out", cli._out)
    monkeypatch.setattr(cli, "_err", cli._err)
    reviews.install_output_capture()
    (tmp_path / "home").mkdir()


@pytest.fixture()
def store():
    return Store()


@pytest.fixture()
def client(store):
    stop = threading.Event()
    app = web.build_app(store, token=TOKEN, stop=stop)
    with TestClient(app, base_url="http://127.0.0.1:4327") as c:
        yield c
    stop.set()


@pytest.fixture(scope="module")
def acme(tmp_path_factory):
    path = tmp_path_factory.mktemp("acme") / "docs-api"
    subprocess.run([sys.executable, str(ROOT / "examples" / "make_acme_repo.py"), str(path)], check=True,
                   capture_output=True)
    return path


def local(acme, **kw):
    return {"kind": "local", "folder": str(acme), "base": "main", "head": "feature/async-extraction", **kw}


# ------------------------------------------------------------------- the server around prtrail's own


def test_start_screen_uses_the_ui_stylesheet_that_exists(client):
    page = client.get("/desktop")
    assert page.status_code == 200 and "Review a pull request" in page.text and "{{" not in page.text
    css = page.text.split('rel="stylesheet" href="', 1)[1].split('"', 1)[0]
    assert css.startswith("/assets/") and client.get(css).status_code == 200
    assert client.get("/desktop/static/start.js").status_code == 200
    assert "def build_app" not in client.get("/desktop/static/..%2Fweb.py").text
    assert client.get("/desktop/static/nope.js").status_code == 404


def test_the_ui_gets_the_script_and_prtrails_api_still_answers(client):
    assert "/desktop/static/ui.js" in client.get("/").text
    assert client.get("/api/health").json()["ok"] is True
    assert client.get("/api/sessions").json() == []


@pytest.mark.parametrize("method,path", [("get", "setup"), ("get", "defaults"), ("post", "demo"), ("post", "focus")])
def test_desktop_calls_need_the_launch_token(client, method, path):
    assert getattr(client, method)(f"/desktop/api/{path}").status_code == 403
    assert getattr(client, method)(f"/desktop/api/{path}", headers={"X-Prtrail-Token": "wrong"}).status_code == 403


def test_another_host_name_is_refused(client):
    assert client.get("/api/sessions", headers={"Host": "evil.example"}).status_code == 400


# ------------------------------------------------------------------- starting reviews


def test_no_model_points_to_setup_and_names_no_shell_command(client, acme):
    r = client.post("/desktop/api/check", json=local(acme), headers=AUTH)
    assert r.status_code == 409
    assert "See Setup on this screen" in r.json()["detail"] and "export" not in r.json()["detail"]


@pytest.mark.parametrize("body,says", [
    ({"link": "https://example.com/pull/1"}, "Paste the full link"),
    ({"kind": "local"}, "Choose the folder"),
    ({"kind": "local", "folder": "/no/such/folder", "base": "a", "head": "b"}, "There is no folder"),
    ({"kind": "local", "folder": ".", "base": "main", "head": ""}, "Fill in both branches"),
    ({"kind": "local", "folder": ".", "base": "--upload-pack=x", "head": "b"}, "not a branch"),
    ({"link": "https://github.com/o/r/pull/1", "budget": 0}, "more than $0"),
])
def test_bad_input_gets_one_sentence(client, monkeypatch, body, says):
    monkeypatch.setenv("PRTRAIL_FAKE_LLM", "1")
    r = client.post("/desktop/api/check", json=body, headers=AUTH)
    assert r.status_code == 409 and says in r.json()["detail"]


def test_repo_info_guesses_the_branches(client, acme, tmp_path):
    info = client.post("/desktop/api/repo", json={"folder": str(acme)}, headers=AUTH).json()
    assert info["base"] == "main" and info["head"] == "feature/async-extraction"
    (tmp_path / "plain").mkdir()
    r = client.post("/desktop/api/repo", json={"folder": str(tmp_path / "plain")}, headers=AUTH)
    assert r.status_code == 409 and "not inside a git repository" in r.json()["detail"]


def test_check_then_start_runs_a_whole_review(client, store, acme, monkeypatch):
    monkeypatch.setenv("PRTRAIL_FAKE_LLM", "1")
    monkeypatch.setenv("PRTRAIL_FAKE_LLM_DELAY", "0")
    plan = client.post("/desktop/api/check", json=local(acme), headers=AUTH).json()
    assert plan["logic_lines"] > 0 and plan["usd"][0] < plan["usd"][1] and not plan["over_budget"]
    assert store.list_sessions() == []                 # checking the cost starts nothing
    sid = client.post("/desktop/api/start", json=local(acme), headers=AUTH).json()["id"]
    deadline = time.time() + 60
    while store.get_state(sid)["run"]["status"] not in ("done", "failed") and time.time() < deadline:
        time.sleep(0.1)
    st = store.get_state(sid)
    assert st["run"]["status"] == "done" and st["verdict"]["label"] == "Needs rework"
    assert reviews.running_reviews(store) == []


def test_demo_needs_nothing_and_a_second_click_joins_it(client, store):
    a = client.post("/desktop/api/demo", headers=AUTH).json()["id"]
    assert client.post("/desktop/api/demo", headers=AUTH).json()["id"] == a
    assert store.source(a) == "replay" and reviews.running_reviews(store) == []


def test_key_is_checked_and_kept_in_memory_only(client, tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    assert client.post("/desktop/api/key", json={"key": "hello"}, headers=AUTH).status_code == 409
    key = "sk-ant-" + "x" * 20
    assert client.post("/desktop/api/key", json={"key": key}, headers=AUTH).json()["ok"]
    assert os.environ["ANTHROPIC_API_KEY"] == key
    assert not any(key.encode() in p.read_bytes() for p in (tmp_path / "home").rglob("*") if p.is_file())


# ------------------------------------------------------------------- finding tools


def test_setup_says_what_is_missing(monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path))
    s = setup_checks.run()
    assert not s["ready"] and s["summary"].startswith("Git is missing and no model is ready")
    assert s["summary"].endswith("The demo works now.")
    assert s["tools"][0]["state"] == "missing" and s["tools"][0]["link"]


def test_env_block_ignores_what_rc_files_print():
    text = f"Welcome!\n{env._BEGIN}PATH=/a:/b\0MULTI=x\ny\0EMPTY=\0{env._END}bye"
    assert env.parse_env0(text) == {"PATH": "/a:/b", "MULTI": "x\ny", "EMPTY": ""}
    assert env.parse_env0("no markers") == {}


@pytest.mark.skipif(sys.platform == "win32", reason="login shells")
def test_path_comes_from_the_login_shell(tmp_path, monkeypatch):
    shell = tmp_path / "sh"
    shell.write_text('#!/bin/sh\necho noise\nPATH=/from/shell:/usr/bin ANTHROPIC_API_KEY=from-shell '
                     'SECRET_OTHER=no exec /bin/sh -c "$4"\n')
    shell.chmod(0o755)
    monkeypatch.setenv("SHELL", str(shell))
    got = {"PATH": "/usr/bin:/bin"}
    env.prepare(got)
    dirs = got["PATH"].split(":")
    assert dirs[0] == "/from/shell" and "/bin" in dirs and dirs.count("/usr/bin") == 1
    assert got["ANTHROPIC_API_KEY"] == "from-shell" and "SECRET_OTHER" not in got


@pytest.mark.skipif(sys.platform == "win32", reason="login shells")
def test_a_shell_that_hangs_is_given_up_on(tmp_path):
    shell = tmp_path / "sh"
    shell.write_text("#!/bin/sh\nsleep 30\n")
    shell.chmod(0o755)
    t0 = time.monotonic()
    assert env.login_shell_env(str(shell), timeout=0.5) == {} and time.monotonic() - t0 < 5


def test_exact_path_override():
    got = {"PATH": "/usr/bin", env.OVERRIDE: "/only/this"}
    env.prepare(got)
    assert got["PATH"] == "/only/this"


# ------------------------------------------------------------------- child processes

def test_quitting_stops_children_and_refuses_new_ones():
    code = ("import subprocess, sys, time\nfrom prtrail_desktop import procs\nprocs.install()\n"
            "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], start_new_session=True)\n"
            "assert len(procs.running()) == 1\nassert procs.stop_children() == 1 and p.poll() is not None\n"
            "try:\n    subprocess.run([sys.executable, '-V'])\nexcept OSError:\n    print('refused')\n")
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30,
                       env={**os.environ, "PYTHONPATH": os.pathsep.join([str(ROOT / "desktop"), str(ROOT / "src")])})
    assert r.stdout.strip() == "refused", r.stderr


# ------------------------------------------------------------------- one app at a time


def test_a_stale_state_file_does_not_block_a_start(tmp_path):
    home = tmp_path / "home"
    assert not desktop_app.focus_running_app(home)
    (home / desktop_app.STATE_FILE).write_text('{"port": 1, "token": "t", "pid": 999999999}')
    assert not desktop_app.focus_running_app(home)
    desktop_app.write_state(home, 4327, "secret")
    if sys.platform != "win32":
        assert (home / desktop_app.STATE_FILE).stat().st_mode & 0o777 == 0o600
