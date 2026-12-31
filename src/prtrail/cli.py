"""Command line for prtrail. Run ``prtrail --help``."""

from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import threading
import time
import urllib.request
import webbrowser
from typing import Any, Optional, Sequence

from . import __version__
from .config import DEFAULT_HOST, DEFAULT_PORT, load_config
from .procutil import TEXT, pid_alive, safe_console


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _out(text: str = "") -> None:
    print(text, flush=True)


def _err(text: str) -> None:
    print(text, file=sys.stderr, flush=True)


def port_free(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((host, port))
            return True
        except OSError:
            return False


def pick_port(host: str, port: int, tries: int = 30) -> int:
    for p in range(port, port + tries):
        if port_free(host, p):
            if p != port:
                _out(f"Port {port} is busy, so prtrail uses {p} instead.")
            return p
    raise SystemExit(f"No free port between {port} and {port + tries - 1}; fix: pass --port with a free port, "
                     f"or stop the other prtrail (`lsof -i :{port}` shows who has it).")


def session_path(sid: str) -> str:
    """The URL path the UI routes to a session (it uses hash routes)."""
    return f"/#/s/{sid}"


def _open_when_ready(url: str, health: str, timeout: float = 15.0) -> None:
    def wait() -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(health, timeout=1) as r:
                    if r.status == 200:
                        break
            except Exception:
                time.sleep(0.2)
        try:
            webbrowser.open(url)
        except Exception:
            pass

    threading.Thread(target=wait, daemon=True).start()


def _raise_interrupt(signum: int, frame: Any) -> None:
    raise KeyboardInterrupt


def _route_term_signals() -> dict:
    """Make SIGTERM and SIGHUP end the server like Ctrl+C, so the review is saved as paused.

    uvicorn handles the signal, shuts down, restores this handler and raises the signal again; the
    handler turns it into KeyboardInterrupt, which ``serve`` catches.
    """
    import signal

    previous = {}
    if threading.current_thread() is not threading.main_thread():
        return previous
    for name in ("SIGTERM", "SIGHUP"):
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            previous[sig] = signal.signal(sig, _raise_interrupt)
        except (OSError, ValueError):
            pass
    return previous


def _restore_signals(previous: dict) -> None:
    import signal

    for sig, handler in previous.items():
        try:
            signal.signal(sig, handler)
        except (OSError, ValueError, TypeError):
            pass


def serve(store: Any, *, port: int, host: str = DEFAULT_HOST, path: str = "/", open_browser: bool = True,
          engine_factory: Any = None, stop: Optional[threading.Event] = None,
          on_stop: Optional[Any] = None) -> int:
    import uvicorn

    from .server import create_app

    port = pick_port(host, port)
    app = create_app(store, engine_factory=engine_factory)
    base = f"http://{host}:{port}"
    url = base + path
    _out(f"prtrail is running at {url}")
    _out("Press Ctrl+C to stop.")
    if open_browser:
        _open_when_ready(url, base + "/api/health")
    config = uvicorn.Config(app, host=host, port=port, log_level="warning", access_log=False,
                            timeout_graceful_shutdown=2)
    class _Server(uvicorn.Server):
        def handle_exit(self, sig: int, frame: Any) -> None:
            store.shutdown_listeners()  # end open live streams so Ctrl+C exits at once
            super().handle_exit(sig, frame)

    server = _Server(config)
    previous = _route_term_signals()
    try:
        server.run()
    except KeyboardInterrupt:
        pass
    finally:
        if stop is not None:
            stop.set()
        if on_stop is not None:
            try:
                on_stop()
            except Exception:
                pass
        try:
            pause_own_reviews(store)  # e.g. one resumed from the UI in this process
        except Exception:
            pass
        _restore_signals(previous)
    _out("Stopped. Your review is saved; reopen it with `prtrail open`.")
    return 0


def _store():
    from .store import Store

    return Store()


def _resolve_session(store: Any, ref: Optional[str]) -> Optional[str]:
    """Accept a full id, a PR number ("412") or a unique prefix."""
    if not ref:
        items = store.list_sessions()
        return items[0]["id"] if items else None
    if store.exists(ref):
        return ref
    items = store.list_sessions()
    by_num = [s for s in items if str(s.get("number")) == ref]
    if by_num:
        return by_num[0]["id"]
    pref = [s for s in items if s["id"].startswith(ref) or s["id"].endswith(ref)]
    if len(pref) == 1:
        return pref[0]["id"]
    return None


def _need_session(store: Any, ref: Optional[str]) -> str:
    sid = _resolve_session(store, ref)
    if sid is None:
        if ref:
            raise SystemExit(f"No saved review matches {ref!r}. See `prtrail sessions list`.")
        raise SystemExit("No saved reviews yet. Try `prtrail demo`.")
    return sid


# ---------------------------------------------------------------------------
# commands
# ---------------------------------------------------------------------------


def cmd_demo(args: argparse.Namespace) -> int:
    from .replay import DEMO_FIXTURE, EXTRA_FIXTURES, create_from_fixture, load_fixture, play, play_in_thread

    store = _store()
    try:
        fixture = load_fixture(args.fixture or DEMO_FIXTURE)
    except (FileNotFoundError, ValueError) as exc:
        _err(f"Can't start the demo: {exc}")
        return 2
    sid = create_from_fixture(store, fixture, overwrite=not args.new)
    for extra in EXTRA_FIXTURES:
        try:
            other = load_fixture(extra)
        except (FileNotFoundError, ValueError):
            continue
        osid = create_from_fixture(store, other, overwrite=True)
        play(store, osid, other, instant=True)
    stop = threading.Event()
    n = len(fixture.get("events", []))
    if args.instant:
        play(store, sid, fixture, instant=True)
        _out(f"Loaded the demo review {sid} ({n} events).")
    else:
        play_in_thread(store, sid, fixture, speed=args.speed, stop=stop)
        _out(f"Replaying the demo review {sid} ({n} events at {args.speed}x speed). No model is called.")
    return serve(store, port=args.port, path=session_path(sid), open_browser=not args.no_open, stop=stop)


def _fake_llm() -> bool:
    try:
        from prtrail.engine.scripted import fake_llm_enabled
    except Exception:
        return False
    return fake_llm_enabled()


def _claude_code_found() -> bool:
    try:
        from prtrail.engine.backends.claude_code import find_binary
    except Exception:
        return False
    return find_binary() is not None


def _codex_found() -> bool:
    try:
        from prtrail.engine.backends.codex import find_binary
    except Exception:
        return False
    return find_binary() is not None


def _engine_factory() -> Any:
    """Ask and Rebut with a model, when one is available: an API key, the Claude Code or Codex CLI (for
    reviews that ran on it, each hook uses the session's own backend), or the scripted stand-in."""
    if not (os.environ.get("ANTHROPIC_API_KEY") or _fake_llm() or _claude_code_found() or _codex_found()):
        return None
    try:
        from prtrail.engine.hooks import EngineHooks
    except Exception:
        return None
    return EngineHooks


def _pid_alive(pid: Any) -> bool:
    return pid_alive(pid)


def pause_own_reviews(store: Any) -> list[str]:
    """Mark live reviews this process was still running as paused, when it stops."""
    out = []
    for s in store.list_sessions():
        if s.get("source") != "live" or s.get("status") not in ("running", "queued"):
            continue
        run = store.get_state(s["id"]).get("run") or {}
        if str((run.get("manifest") or {}).get("pid")) != str(os.getpid()):
            continue
        store.emitter(s["id"]).emit("merge", "run", {
            "status": "paused", "phase": "paused", "stopped": "interrupted",
            "message": f"The review was stopped during the {run.get('phase', 'review')} phase. What it finished is "
                       f"saved; continue with `prtrail resume {s['id']}`.",
        }, "Review stopped")
        out.append(s["id"])
    return out


def pause_stale_reviews(store: Any) -> list[str]:
    """Mark live reviews whose process is gone (Ctrl+C, closed terminal, crash) as paused. Returns their ids."""
    paused = []
    for s in store.list_sessions():
        if s.get("source") != "live" or s.get("status") not in ("running", "queued"):
            continue
        state = store.get_state(s["id"])
        run = state.get("run") or {}
        pid = (run.get("manifest") or {}).get("pid")
        if pid is not None and int(pid) != os.getpid() and _pid_alive(pid):
            continue  # another prtrail process is still running it
        done = sum(1 for st in state.get("steps") or [] if st.get("status") == "checked")
        total = len(state.get("steps") or [])
        where = f" after {done} of {total} steps" if total else ""
        store.emitter(s["id"]).emit("merge", "run", {
            "status": "paused", "phase": "paused", "stopped": "interrupted",
            "message": f"This review was interrupted{where}. What it finished is saved; continue it with "
                       f"`prtrail resume {s['id']}`.",
        }, "Review interrupted")
        paused.append(s["id"])
    try:
        from prtrail.engine.rerun import fail_stale_compares
        fail_stale_compares(store)
    except Exception:
        pass
    return paused


def cmd_open(args: argparse.Namespace) -> int:
    store = _store()
    for sid in pause_stale_reviews(store):
        _out(f"Review {sid} was interrupted before it finished; it opens as paused with what it saved.")
    path = "/"
    if args.session:
        sid = _need_session(store, args.session)
        path = session_path(sid)
    return serve(store, port=args.port, path=path, open_browser=not args.no_open, engine_factory=_engine_factory())


def _initial_state(target: Any, model: str, effort: str, budget: float, mode: str, backend: str = "api") -> dict:
    from .store import now_iso

    try:
        from prtrail.engine.pipeline import initial_state  # type: ignore

        state = initial_state(target)
        if hasattr(state, "model_dump"):
            state = state.model_dump(mode="json")
        if isinstance(state, dict) and state.get("id"):
            run = state.setdefault("run", {})
            run.update({"model": model, "effort": effort, "budget_usd": budget, "mode": mode, "backend": backend})
            run.setdefault("manifest", {}).setdefault("repo_dir", os.getcwd())
            run["manifest"]["backend"] = backend
            return state
    except Exception:
        pass
    repo = str(getattr(target, "repo", "") or "local")
    number = getattr(target, "number", None)
    title = str(getattr(target, "title", "") or (f"PR #{number}" if number else "Local changes"))
    sid = f"{repo.replace('/', '-')}-{number}" if number else f"{repo.replace('/', '-')}-local-{int(time.time())}"
    return {
        "id": sid,
        "created_at": now_iso(),
        "pr": {"repo": repo, "number": number, "title": title, "url": str(getattr(target, "url", "") or "")},
        "run": {"id": "A", "model": model, "effort": effort, "mode": mode, "status": "queued",
                "phase": "queued", "budget_usd": budget, "backend": backend,
                "manifest": {"backend": backend, "repo_dir": str(getattr(target, "repo_dir", "") or os.getcwd())}},
    }


def pick_backend(args: argparse.Namespace, fake: bool) -> Optional[tuple[str, dict]]:
    """Choose the review backend and check it can run, printing why. None (after one error line) if not."""
    from prtrail.engine.backends import CLAUDE_CODE, CODEX, BackendError, choose_backend, normalize_backend

    auth = getattr(args, "auth", None) or "auto"
    bare = bool(getattr(args, "bare", False))
    try:
        if fake:
            backend = normalize_backend(getattr(args, "backend", None)) or "api"
            _out("PRTRAIL_FAKE_LLM=1: a scripted stand-in answers instead of a model. For tests and demos only.")
            return backend, ({"auth": auth, "bare": bare} if backend == CLAUDE_CODE else
                             {"auth": auth} if backend == CODEX else {})
        backend, why = choose_backend(getattr(args, "backend", None))
    except BackendError as exc:
        _err(str(exc))
        return None
    if backend == CODEX:
        return _pick_codex(auth, bare, why)
    if backend != CLAUDE_CODE:
        if auth != "auto" or bare:
            _err("--auth and --bare only apply to Claude Code and Codex; fix: add --backend claude-code or "
                 "--backend codex, or drop them.")
            return None
        if not os.environ.get("ANTHROPIC_API_KEY"):
            _err("ANTHROPIC_API_KEY is not set, so prtrail can't call a model; fix: run "
                 "`export ANTHROPIC_API_KEY=sk-ant-...` in your shell, or pass --backend claude-code to use your "
                 "signed-in Claude Code (or try `prtrail demo`, which needs no key).")
            return None
        _out(f"Backend: API. {why}")
        return backend, {}
    from prtrail.engine.backends.claude_code import auth_status, probe_cli

    if bare and auth != "api-key":
        _err("--bare can't use a signed-in Claude plan (in bare mode Claude Code reads only ANTHROPIC_API_KEY); "
             "fix: add --auth api-key, or drop --bare.")
        return None
    key = bool(os.environ.get("ANTHROPIC_API_KEY"))
    if auth == "api-key" and not key:
        _err("--auth api-key needs ANTHROPIC_API_KEY; fix: run `export ANTHROPIC_API_KEY=sk-ant-...`, or use "
             "--auth subscription.")
        return None
    info = probe_cli()
    if not info.path:
        _err("The Claude Code CLI (`claude`) was not found; fix: install Claude Code and sign in with "
             "`claude auth login`, or use --backend api with ANTHROPIC_API_KEY.")
        return None
    missing = info.missing_required()
    if info.error or missing:
        what = info.error or f"lacks {', '.join(missing)}"
        _err(f"Claude Code {info.version} at {info.path} {what}, which prtrail needs to run it read-only; fix: run "
             f"`claude update`.")
        return None
    uses_key = key and auth in ("auto", "api-key")
    signed = "API key" if uses_key else ""
    if not uses_key:
        st = auth_status(info)
        if st.logged_in is False:
            _err("Claude Code is not signed in; fix: run `claude auth login` in a terminal, then run this review "
                 "again (or pass --backend api with ANTHROPIC_API_KEY).")
            return None
        signed = st.method or ("signed in" if st.logged_in else "sign-in not checked")
    notes = []
    if auth == "subscription" and key:
        notes.append("ANTHROPIC_API_KEY is removed for Claude Code only, so it uses your Claude plan.")
    elif auth == "auto" and key:
        notes.append("ANTHROPIC_API_KEY is set, so Claude Code bills that key, not your Claude plan; pass "
                     "--auth subscription to use the plan.")
    else:
        notes.append("This review draws on your Claude plan's usage limits.")
    _out(f"Backend: Claude Code {info.version} at {info.path} ({signed}). {why} " + " ".join(notes))
    return backend, {"auth": auth, "bare": bare}


def _pick_codex(auth: str, bare: bool, why: str) -> Optional[tuple[str, dict]]:
    """Check the Codex CLI can run a review (found, flags, signed in). Never calls a model."""
    from prtrail.engine.backends.codex import login_status, probe_cli, uses_api_key

    if bare:
        _err("--bare only applies to Claude Code; fix: drop it for --backend codex.")
        return None
    key = bool(os.environ.get("CODEX_API_KEY") or os.environ.get("OPENAI_API_KEY"))
    if auth == "api-key" and not key:
        _err("--auth api-key needs CODEX_API_KEY or OPENAI_API_KEY; fix: run `export CODEX_API_KEY=sk-...`, or use "
             "--auth subscription to use your signed-in Codex.")
        return None
    info = probe_cli()
    if not info.path:
        _err("The Codex CLI (`codex`) was not found; fix: install it with `npm install -g @openai/codex` and sign in "
             "with `codex login`, or use another backend.")
        return None
    with_key = uses_api_key(auth)
    missing = info.missing_required() + ([] if with_key or info.supports("--ignore-user-config")
                                         else ["--ignore-user-config"])
    if info.error or missing:
        what = info.error or f"lacks {', '.join(missing)}"
        _err(f"Codex {info.version} at {info.path} {what}, which prtrail needs to run it read-only; fix: update Codex "
             f"(`npm install -g @openai/codex@latest`).")
        return None
    if with_key:
        signed = "API key"
        note = "Billed to your OpenAI API key; Codex runs with an empty CODEX_HOME made for this review."
    else:
        st = login_status(info)
        if st.logged_in is False:
            _err("Codex is not signed in; fix: run `codex login` in a terminal, then run this review again (or set "
                 "CODEX_API_KEY, or pick another backend).")
            return None
        signed = st.method or ("signed in" if st.logged_in else "sign-in not checked")
        note = ("This review draws on your ChatGPT plan's Codex usage limits." if st.method == "ChatGPT" else
                "Codex uses its own sign-in.")
    _out(f"Backend: Codex {info.version} at {info.path} ({signed}). {why} {note}")
    return "codex", {"auth": auth}


def _review_models(args: argparse.Namespace, cfg: dict, backend: str) -> Optional[tuple[str, Optional[str]]]:
    """Walk and deep model for ``backend``. A model the config names for the other vendor is swapped for this
    backend's default with a note; one named on the command line that this backend can't run is an error."""
    from prtrail.engine.pricing import is_openai_model, model_for_backend

    model = model_for_backend(args.model or cfg["model"], backend, explicit=bool(args.model))
    if args.model and (backend == "codex") != is_openai_model(model):
        _err(f"--model {args.model} is not a model the {'Codex' if backend == 'codex' else backend} backend can run; "
             f"fix: pass a {'GPT' if backend == 'codex' else 'Claude'} model, or drop --model for the default.")
        return None
    if not args.model and model != resolve_model_name(cfg["model"]):
        _out(f"Model: {model}, the {'Codex' if backend == 'codex' else backend} default (your config names "
             f"{cfg['model']}, which this backend can't run).")
    deep = getattr(args, "deep_model", None) or cfg.get("deep_model") or None
    if deep and (backend == "codex") != is_openai_model(deep):
        if getattr(args, "deep_model", None):
            _err(f"--deep-model {deep} is not a model this backend can run; fix: pass a "
                 f"{'GPT' if backend == 'codex' else 'Claude'} model, or drop --deep-model.")
            return None
        deep = None
    return model, deep


def cmd_review(args: argparse.Namespace) -> int:
    cfg = load_config()
    model = args.model or cfg["model"]
    effort = args.effort or cfg["effort"]
    deep_model = args.deep_model or cfg.get("deep_model") or None
    budget = float(args.budget if args.budget is not None else cfg["budget_usd"])
    port = args.port or int(cfg["port"])
    fast: Optional[bool] = True if args.fast else (False if args.full else None)
    repo_rules = bool(cfg.get("repo_rules", True)) and not getattr(args, "no_repo_rules", False)
    spec = args.local or args.target
    if not spec:
        _err("Give a PR to review; fix: pass a PR link, a PR number in this repo, or --local base..branch.")
        return 2
    if getattr(args, "update", False) and args.full:
        _err("--update reviews only the new commits and --full reviews everything; fix: pass one of them.")
        return 2

    try:
        from prtrail.engine.pipeline import run_review  # type: ignore
        from prtrail.engine.target import TargetError, resolve_target  # type: ignore
        from prtrail.engine.triage import estimate_counts  # type: ignore
    except Exception as exc:
        _err(f"The review engine could not be loaded ({type(exc).__name__}: {exc}); fix: reinstall prtrail "
             "(`pipx reinstall prtrail`, or `python3 -m pip install --force-reinstall prtrail`).")
        return 2
    fake = _fake_llm()
    picked = pick_backend(args, fake)
    if picked is None:
        return 2
    backend, backend_options = picked
    models = _review_models(args, cfg, backend)
    if models is None:
        return 2
    model, deep_model = models

    try:
        target = resolve_target(spec, cwd=os.getcwd(), local=bool(args.local))
    except TargetError as exc:
        _err(str(exc))
        return 2

    from .estimate import estimate, format_estimate

    store = _store()
    previous = pick_previous(store, target, args)
    counts = None
    plan = None
    try:
        if previous is not None:
            from prtrail.engine.rereview import plan_counts

            plan = plan_counts(target, previous)
            c = plan
        else:
            c = estimate_counts(target)
        counts = (c["files_total"], c["logic_files"], c["logic_lines"], c["other_lines"])
    except Exception:
        pass
    est = estimate(spec, model=model, effort=effort, fast=fast, counts=counts, cwd=os.getcwd(),
                   deep_model=deep_model, backend=backend, rereview=plan if previous is not None else None)
    est.source = ("engine triage of the new commits" if plan else "engine triage") if counts else est.source
    _out(format_estimate(est, budget))
    _out()
    if est.usd[1] > budget and not args.yes and not fake:
        if not sys.stdin.isatty():
            target.close()
            _err(f"The estimate (up to ${est.usd[1]:.2f}) is over your ${budget:.2f} budget; fix: pass "
                 f"--budget {max(budget, est.usd[1]):.0f} or --yes to go ahead anyway.")
            return 2
        try:
            reply = input(f"This may cost up to ${est.usd[1]:.2f}, over your ${budget:.2f} budget. Go ahead? [y/N] ")
        except (EOFError, KeyboardInterrupt):
            reply = ""
        if reply.strip().lower() not in ("y", "yes"):
            target.close()
            _out("Stopped before any model call. Nothing was spent.")
            return 1

    mode = "fast" if fast else "full"
    initial = _initial_state(target, model, effort, budget, mode, backend)
    initial.setdefault("run", {})["estimate"] = estimate_record(est)
    if previous is not None:
        initial["previous_session"] = previous["id"]
    sid = store.create_session(initial, "live")
    em = store.emitter(sid)

    def work() -> None:
        run_review(target, em, model=model, effort=effort, budget_usd=budget, fast=fast, client=None,
                   deep_model=deep_model, backend=backend, backend_options=backend_options,
                   repo_rules=repo_rules, previous_state=previous)

    label = {"claude-code": "Claude Code", "codex": "Codex"}.get(backend, "API")
    what = f"Re-reviewing the new commits as session {sid}" if previous is not None else f"Reviewing as session {sid}"
    _out(f"{what} with {resolve_model_name(model)} ({effort} effort) on the {label} backend.")
    return run_and_serve(store, sid, work, port=port, no_open=args.no_open)


def pick_previous(store: Any, target: Any, args: argparse.Namespace) -> Optional[dict]:
    """The finished earlier review a re-review builds on, or None for a full review.

    With ``--update`` it is used when it exists. Without it the user is asked in a terminal and told about
    ``--update`` otherwise. ``--full`` always reviews everything.
    """
    want = bool(getattr(args, "update", False))
    if getattr(args, "full", False):
        return None
    try:
        from prtrail.engine.rereview import find_previous, previous_head
        from prtrail.engine.target import ensure_commit
    except Exception:
        return None
    prev = find_previous(store, target.pr.model_dump(mode="json"))
    if prev is None:
        if want:
            _out("No finished earlier review of this PR to build on, so this is a full review.")
        return None
    old = previous_head(prev)
    if not old or old == target.head_sha:
        _out(f"Note: {prev['id']} already reviewed this exact head ({target.head_sha[:7]}); open it with "
             f"`prtrail open {prev['id']}`. This run reviews it again from the start.")
        return None
    try:
        have = ensure_commit(target.repo_path, old, target.pr.number)
    except Exception:
        have = False
    if not have:
        _out(f"The earlier review {prev['id']} was of commit {old[:7]}, which is no longer in the repo "
             f"(force-pushed away?), so this is a full review.")
        return None
    if want:
        return prev
    ask = (f"{prev['id']} already reviewed this PR at {old[:7]}. Review only the commits pushed since and "
           f"re-check its findings? [Y/n] ")
    if sys.stdin.isatty() and not getattr(args, "yes", False):
        try:
            reply = input(ask)
        except (EOFError, KeyboardInterrupt):
            reply = "n"
        if reply.strip().lower() in ("", "y", "yes"):
            return prev
        return None
    _out(f"Tip: {prev['id']} already reviewed this PR at {old[:7]}. Pass --update to review only the commits "
         f"pushed since and re-check its findings, for a fraction of the cost.")
    return None


def run_and_serve(store: Any, sid: str, work: Any, *, port: int, no_open: bool) -> int:
    """Run ``work`` (a review or a resume of session ``sid``) in a thread and serve the UI until Ctrl+C.

    A crash marks the run failed; stopping the server before it finishes marks it paused, so
    `prtrail resume` can continue it.
    """
    em = store.emitter(sid)
    finished = threading.Event()

    def runner() -> None:
        try:
            work()
        except Exception as exc:
            run = store.get_state(sid).get("run") or {}
            if run.get("status") != "failed":
                em.emit("merge", "run", {"status": "failed", "phase": "failed", "stopped": "failed",
                                         "message": f"The review stopped: {type(exc).__name__}: {exc}. Progress is "
                                                    f"saved; continue with `prtrail resume {sid}`."},
                        "Review failed")
        finally:
            finished.set()

    def on_stop() -> None:
        if finished.is_set():
            return
        run = store.get_state(sid).get("run") or {}
        if run.get("status") in ("done", "failed"):
            return
        em.emit("merge", "run", {"status": "paused", "phase": "paused", "stopped": "interrupted",
                                 "message": f"The review was stopped during the {run.get('phase', 'review')} phase. "
                                            f"What it finished is saved; continue with `prtrail resume {sid}`."},
                "Review stopped")

    threading.Thread(target=runner, daemon=True, name=f"prtrail-review-{sid}").start()
    return serve(store, port=port, path=session_path(sid), open_browser=not no_open,
                 engine_factory=_engine_factory(), on_stop=on_stop)


def cmd_resume(args: argparse.Namespace) -> int:
    store = _store()
    pause_stale_reviews(store)
    if args.session:
        sid = _need_session(store, args.session)
    else:
        waiting = [s for s in store.list_sessions() if s.get("source") == "live" and s.get("status") in ("paused", "failed")]
        if not waiting:
            _err("No paused review to resume; see `prtrail sessions list`.")
            return 1
        sid = waiting[0]["id"]
    if store.source(sid) != "live":
        _err(f"{sid} is a replayed sample, not a review prtrail ran, so there is nothing to resume.")
        return 2
    state = store.get_state(sid)
    try:
        from prtrail.engine.pipeline import resume_problem, resume_review, session_backend
        from prtrail.engine.target import TargetError, target_from_state
    except Exception as exc:
        _err(f"The review engine could not be loaded ({type(exc).__name__}: {exc}); fix: reinstall prtrail.")
        return 2
    problem = resume_problem(state, budget_usd=args.budget)
    if problem:
        _err(problem)
        return 1
    backend, options = session_backend(state)
    ns = argparse.Namespace(backend=backend, auth=options.get("auth") or None, bare=bool(options.get("bare")))
    if pick_backend(ns, _fake_llm()) is None:
        return 2
    previous = None
    if state.get("previous_session"):
        if not store.exists(state["previous_session"]):
            _err(f"This re-review builds on {state['previous_session']}, which was removed; fix: start a fresh "
                 f"review with `prtrail review <PR> --full`.")
            return 2
        previous = store.get_state(state["previous_session"])
    try:
        target = target_from_state(state)
    except TargetError as exc:
        _err(str(exc))
        return 2
    steps = state.get("steps") or []
    done = sum(1 for st in steps if st.get("narration") and not st.get("error")
               and not str(st.get("narration")).startswith("Could not review"))
    run = state.get("run") or {}
    budget = float(args.budget if args.budget is not None else run.get("budget_usd") or 5.0)
    spent = float((state.get("cost") or {}).get("usd") or 0.0)
    _out(f"Resuming {sid} with {run.get('model')} ({run.get('effort')} effort): "
         + (f"{done} of {len(steps)} steps are kept, the rest are walked. " if steps else "")
         + f"${spent:.2f} of the ${budget:.2f} budget is already spent.")
    em = store.emitter(sid)
    em.emit("merge", "run", {"status": "running", "phase": "queued", "message": "Resuming",
                             "manifest": {**(run.get("manifest") or {}), "pid": os.getpid()}}, "Resuming")

    def work() -> None:
        resume_review(state, em, budget_usd=args.budget, previous_state=previous, target=target)

    return run_and_serve(store, sid, work, port=args.port, no_open=args.no_open)


def cmd_rerun(args: argparse.Namespace) -> int:
    """A blind second review of a saved session with another model or effort, then the comparison."""
    from prtrail.engine.rerun import RerunError, check_can_rerun, default_second_model, rerun_estimate, run_rerun

    cfg = load_config()
    store = _store()
    sid = _need_session(store, args.session)
    state = store.get_state(sid)
    try:
        check_can_rerun(state, store.source(sid))
    except RerunError as exc:
        _err(str(exc))
        return 2
    run_a = state.get("run") or {}
    if not args.backend:
        args.backend = (run_a.get("manifest") or {}).get("backend") or run_a.get("backend") or None
    fake = _fake_llm()
    picked = pick_backend(args, fake)
    if picked is None:
        return 2
    backend, backend_options = picked
    model = resolve_model_name(args.model or default_second_model(state, backend))
    effort = args.effort or run_a.get("effort") or cfg["effort"]
    budget = float(args.budget if args.budget is not None else cfg["budget_usd"])
    est = rerun_estimate(state, model=model, effort=effort, backend=backend, budget_usd=budget)
    _out(f"Run A: {run_a.get('model', '')}, {run_a.get('effort', '')} effort. Run B: {model}, {effort} effort, "
         f"reviewing the same commits blind.")
    if backend != "codex":
        from prtrail.engine.rerun import second_opinion_hint
        hint = second_opinion_hint(state)
        if hint:
            _out(hint)
    _out(est["text"])
    _out()
    if est["usd"][1] > budget and not args.yes and not fake:
        if not sys.stdin.isatty():
            _err(f"The estimate (up to ${est['usd'][1]:.2f}) is over your ${budget:.2f} budget; fix: pass "
                 f"--budget {max(budget, est['usd'][1]):.0f} or --yes to go ahead anyway.")
            return 2
        try:
            reply = input(f"This may cost up to ${est['usd'][1]:.2f}, over your ${budget:.2f} budget. Go ahead? [y/N] ")
        except (EOFError, KeyboardInterrupt):
            reply = ""
        if reply.strip().lower() not in ("y", "yes"):
            _out("Stopped before any model call. Nothing was spent.")
            return 1
    if (state.get("compare") or {}).get("status") == "done":
        _out("This replaces the earlier second opinion of this review.")

    def progress(label: str) -> None:
        if label and not label.startswith("Phase: "):
            _out(f"  {label}")

    try:
        final = run_rerun(store, sid, model=model, effort=effort, backend=backend, backend_options=backend_options,
                          budget_usd=budget, progress=progress, estimate=est)
    except KeyboardInterrupt:
        store.emitter(sid, run_id="B").emit("merge", "compare", {
            "status": "failed", "message": "The second opinion was stopped before it finished."}, "Second opinion stopped")
        _out("Stopped. Run A is unchanged.")
        return 130
    except RerunError as exc:
        _err(str(exc))
        return 2
    except Exception as exc:
        _err(f"The second opinion stopped: {type(exc).__name__}: {exc}. Run A is unchanged.")
        return 1
    from .compare import format_compare

    _out()
    _out(format_compare(final))
    _out()
    _out(f"Open it with `prtrail open {sid}` and pick the Compare tab.")
    return 0


def cmd_compare(args: argparse.Namespace) -> int:
    from .compare import format_compare

    store = _store()
    sid = _need_session(store, args.session)
    state = store.get_state(sid)
    if args.json:
        _out(json.dumps(state.get("compare"), indent=2))
        return 0 if state.get("compare") else 1
    _out(format_compare(state))
    return 0 if (state.get("compare") or {}).get("status") == "done" else 1


def estimate_record(est: Any) -> dict:
    """The parts of the pre-run estimate that `prtrail stats` compares with the real cost."""
    return {"usd": [round(float(est.usd[0]), 4), round(float(est.usd[1]), 4)],
            "seconds": [int(est.seconds[0]), int(est.seconds[1])],
            "model": est.model, "deep_model": est.deep_model, "backend": est.backend, "mode": est.mode,
            "rereview": bool(getattr(est, "rereview", False)), "rechecks": int(getattr(est, "rechecks", 0)),
            "logic_lines": est.logic_lines, "source": est.source}


def resolve_model_name(model: str) -> str:
    try:
        from prtrail.engine.pricing import resolve_model

        return resolve_model(model)
    except Exception:
        return model


def cmd_sessions(args: argparse.Namespace) -> int:
    store = _store()
    if args.action == "rm":
        if not args.id:
            _err("Say which session to remove: `prtrail sessions rm <id>`.")
            return 2
        sid = _resolve_session(store, args.id)
        if sid is None:
            _err(f"No saved review matches {args.id!r}; see `prtrail sessions list`.")
            return 1
        manifest = ((store.get_state(sid).get("run") or {}).get("manifest") or {})
        if not store.delete(sid):
            _err(f"No saved review matches {args.id!r}; see `prtrail sessions list`.")
            return 1
        removed_wt = False
        wt = manifest.get("worktree_path")
        shared = any(((store.get_state(o["id"]).get("run") or {}).get("manifest") or {}).get("worktree_path") == wt
                     for o in store.list_sessions()) if wt else False
        if wt and not shared:
            try:
                from prtrail.engine.target import remove_worktree

                removed_wt = remove_worktree(manifest.get("repo_path") or manifest.get("repo_dir"), wt)
            except Exception:
                removed_wt = False
        _out(f"Removed {sid}" + (" and its review worktree." if removed_wt else "."))
        return 0
    pause_stale_reviews(store)
    items = store.list_sessions()
    if not items:
        _out("No saved reviews yet. Try `prtrail demo`.")
        return 0
    _out(f"{'Session':28} {'Verdict':18} {'Status':9} {'Step':9} Title")
    for s in grouped_sessions(items):
        step = f"{s['position']}/{s['steps_total']}"
        title = f"{s['repo']}" + (f" #{s['number']}" if s.get("number") is not None else "") + f": {s['title']}"
        rr = s.get("rereview") or {}
        if s.get("previous_session"):
            title = (f"  re-review of {s['previous_session']}: {rr.get('fixed', 0)} fixed, "
                     f"{rr.get('still_open', 0)} still open, {rr.get('new', 0)} new")
        _out(f"{s['id'][:28]:28} {s['verdict'][:18]:18} {s['status'][:9]:9} {step:9} {title}")
    return 0


def grouped_sessions(items: list[dict]) -> list[dict]:
    """Sessions with each PR's reviews together, newest PR first, newest review first within a PR."""
    groups: dict[str, list[dict]] = {}
    for s in items:
        groups.setdefault(str(s.get("group") or s["id"]), []).append(s)
    out: list[dict] = []
    for members in groups.values():
        # created_at has whole seconds; on a tie a re-review still goes above the review it re-checks
        out.extend(sorted(members, key=lambda x: (str(x.get("created_at") or ""), bool(x.get("previous_session"))),
                          reverse=True))
    return out


def cmd_brief(args: argparse.Namespace) -> int:
    from .brief import build_brief
    from .server import repo_rules

    store = _store()
    sid = _need_session(store, args.session)
    state = store.get_state(sid)
    sel = [s for s in args.findings.split(",")] if args.findings else None
    sys.stdout.write(build_brief(state, sel, fmt=args.format, agent=args.agent,
                                 include_demoted=args.demoted, rules=repo_rules(state)))
    if args.format == "json":
        sys.stdout.write("\n")
    return 0


def cmd_export(args: argparse.Namespace) -> int:
    from .export import export

    store = _store()
    sid = _need_session(store, args.session)
    sys.stdout.write(export(store.get_state(sid), args.format, blockers_only=getattr(args, "blockers_only", False)))
    if args.format == "json":
        sys.stdout.write("\n")
    return 0


def cmd_post(args: argparse.Namespace) -> int:
    """Post findings to the PR as a draft review that only the user sees until they submit it on GitHub."""
    from . import github_post as gp

    store = _store()
    sid = _need_session(store, args.session)
    sel = [x for x in args.findings.split(",") if x.strip()] if args.findings else None
    plan = gp.plan_post(store.get_state(sid), sel, include_potential=args.include_potential)
    if not plan.can_post:
        if not plan.comments and plan.skipped:
            _out(gp.format_preview(plan))
        _err(plan.problem or "Nothing to post.")
        return 1
    try:
        gp.check_head(plan)
    except gp.PostError as exc:
        _err(str(exc))
        return 1
    _out(gp.format_preview(plan))
    if not args.yes:
        if not sys.stdin.isatty():
            _err("Not posted: confirm in a terminal, or pass --yes to post this draft review.")
            return 2
        try:
            reply = input(f"Post this as a draft review on {plan.repo}#{plan.number}? [y/N] ")
        except (EOFError, KeyboardInterrupt):
            reply = ""
        if reply.strip().lower() not in ("y", "yes"):
            _out("Not posted. Nothing was sent to GitHub.")
            return 1
    try:
        result = gp.submit(plan)
    except gp.PostError as exc:
        _err(str(exc))
        return 1
    rec = gp.record(store, sid, plan, result)
    _out(f"Draft review posted, open it on GitHub to edit and submit: {rec['html_url']}")
    _out("It stays a draft that only you can see until you submit it there.")
    return 0


def cmd_questions(args: argparse.Namespace) -> int:
    from .server import AnswerBody, apply_answer

    store = _store()
    sid = _need_session(store, args.session)
    if args.action == "answer":
        if not args.n or not args.text:
            _err('Usage: prtrail questions <session> answer <n> "your answer"')
            return 2
        from fastapi import HTTPException

        try:
            res = apply_answer(store, sid, args.n, AnswerBody(answer=" ".join(args.text), by="you"))
        except HTTPException as exc:
            _err(str(exc.detail))
            return 1
        v = res["verdict"]
        prov = ", provisional" if v.get("provisional") else ""
        _out(f"Saved. Verdict is now {v.get('label')}{prov}. {v.get('rule', '')}")
        return 0
    state = store.get_state(sid)
    qs = state.get("questions") or []
    if not qs:
        _out("The reviewer asked no questions in this review.")
        return 0
    for i, q in enumerate(qs, 1):
        _out(f"{i}. [{q.get('status', 'open')}] {q.get('text', '')}")
        if q.get("why"):
            _out(f"   Why asked: {q['why']}")
        if q.get("status") == "answered":
            _out(f"   Answer ({q.get('answered_by') or 'you'}): {q.get('answer', '')}")
        elif q.get("assumption"):
            _out(f"   Assumed until answered: {q['assumption']}")
    _out("")
    _out(f'Answer one with: prtrail questions {sid} answer <n> "your answer"')
    return 0


def _repo_root() -> str:
    """The git top level of the current directory, or the directory itself outside a repo."""
    import subprocess

    try:
        out = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "rev-parse", "--show-toplevel"],
                             capture_output=True, cwd=os.getcwd(), **TEXT)
        if out.returncode == 0 and out.stdout.strip():
            return out.stdout.strip()
    except OSError:
        pass
    return os.getcwd()


def cmd_feedback(args: argparse.Namespace) -> int:
    from .feedback import FeedbackError, set_feedback, teach_suggestion
    from .models import FEEDBACK_NAMES

    store = _store()
    sid = _need_session(store, args.session)
    label = None if args.label == "clear" else args.label
    note = args.note
    if note is None and label is not None:  # changing the label keeps an earlier note, as in the UI
        from .feedback import resolve_finding

        f = resolve_finding(store.get_state(sid), args.finding) or {}
        note = (f.get("feedback") or {}).get("note") or ""
    try:
        res = set_feedback(store, sid, args.finding, label, note or "")
    except FeedbackError as exc:
        _err(str(exc))
        return 1
    name = f"finding {res['n']}" if res.get("n") else f"finding {res['finding_id']}"
    fb = res["feedback"]
    if fb is None:
        _out(f"Cleared your feedback on {name}.")
        return 0
    _out(f"Saved: {name} is {FEEDBACK_NAMES[fb['label']]}. The verdict does not change; use Rebut in the UI to "
         "dispute a finding.")
    if fb["label"] == "trade-off":
        from .feedback import remember_tradeoff

        state = store.get_state(sid)
        from .server import _live_repo_dir

        saved = remember_tradeoff(state, res["finding_id"], _live_repo_dir(store, sid, state), sid)
        if saved:
            _out(f"Remembered as an intended trade-off in {saved}; later reviews of this repo will not flag it.")
            return 0
        _out("Add --note with the reason to remember this trade-off for later reviews.")
    if fb["label"] in ("trade-off", "not-useful"):
        state = store.get_state(sid)
        f = next((x for x in state.get("findings") or [] if x.get("id") == res["finding_id"]), {})
        rule = teach_suggestion(f).replace('"', "'")
        _out(f'To stop it coming back, teach a repo rule: prtrail teach "{rule}"')
    return 0


def cmd_stats(args: argparse.Namespace) -> int:
    import json

    from .stats import compute_stats, format_stats

    store = _store()
    try:
        st = compute_stats(store, repo=args.repo, since=args.since, include_replays=args.demos)
    except ValueError as exc:
        _err(str(exc))
        return 2
    if args.json:
        _out(json.dumps(st, indent=2))
    else:
        sys.stdout.write(format_stats(st))
    return 0


def cmd_teach(args: argparse.Namespace) -> int:
    from .engine.learnings import add_rule, learnings_path

    text = " ".join(args.rule).strip()
    if not text:
        _err('Usage: prtrail teach "rule text" [--scope repo|user]')
        return 2
    if args.scope == "repo":
        rule = add_rule(text, path=learnings_path("repo", _repo_root()), scope="repo", source="cli")
        tail = " Commit it so your team's reviews follow it too."
    else:
        rule = add_rule(text, path=learnings_path("user"), scope="user", source="cli")
        tail = ""
    _out(f"Saved rule {rule['id']} to {rule['path']}. Next reviews will follow it.{tail}")
    return 0


def cmd_learnings(args: argparse.Namespace) -> int:
    from .engine.learnings import KIND, describe, entries, learnings_path, remove_entry
    from .memory import load_memory, memory_path

    repo_scope = args.scope == "repo"
    root = _repo_root() if repo_scope else None
    path = learnings_path("repo" if repo_scope else "user", root)
    if args.action == "rm":
        if not args.n:
            _err("Usage: prtrail learnings rm <n>   (the number from `prtrail learnings list`, or an id like t1)")
            return 2
        gone = remove_entry(path, args.n)
        if gone is None:
            _err(f"No entry {args.n} in {path}; fix: run `prtrail learnings list` and use a number it shows.")
            return 1
        _out(f"Removed {KIND[gone['section']]} {gone.get('id')}: {describe(gone['section'], gone)}")
        return 0
    items = entries(path)
    if items:
        _out(f"Learnings in {path}:")
        for i, (sec, it) in enumerate(items, 1):
            when = str(it.get("created_at") or "")[:10]
            _out(f"{i:3d}. [{KIND[sec]}] {describe(sec, it)}" + (f"  ({when})" if when else ""))
    else:
        _out(f"No learnings yet in {path}.")
        _out('Add one with: prtrail teach "your rule"' + ("" if repo_scope else " --scope user"))
    legacy = memory_path("repo", root) if repo_scope else memory_path("user")
    old = load_memory(legacy) if legacy.is_file() else {"rules": [], "answers": []}
    n_old = len(old.get("rules") or []) + len(old.get("answers") or [])
    if n_old:
        _out("")
        _out(f"Also read (older file, {legacy}): {n_old} entr{'ies' if n_old != 1 else 'y'}. Edit that file by hand to "
             "change them.")
    if items:
        _out("")
        _out("Remove one with: prtrail learnings rm <n>" + ("" if repo_scope else " --scope user"))
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    from .doctor import main as doctor_main

    return doctor_main()


def cmd_estimate(args: argparse.Namespace) -> int:
    from .estimate import estimate, format_estimate

    cfg = load_config()
    model = args.model or cfg["model"]
    effort = args.effort or cfg["effort"]
    budget = float(args.budget if args.budget is not None else cfg["budget_usd"])
    spec = args.local or args.target
    if not spec:
        _err("Give a PR to estimate; fix: pass a PR link, a PR number in this repo, or --local base..branch.")
        return 2
    counts = None
    size_target = None
    try:
        from prtrail.engine.target import TargetError, resolve_target
        from prtrail.engine.triage import estimate_counts
    except Exception:
        resolve_target = None  # type: ignore[assignment]
    if resolve_target is not None:
        try:
            target = resolve_target(spec, cwd=os.getcwd(), make_worktree=False, local=bool(args.local))
        except TargetError as exc:
            _err(str(exc))
            return 2
        try:
            c = estimate_counts(target)
            counts = (c["files_total"], c["logic_files"], c["logic_lines"], c["other_lines"])
        except Exception:
            counts = None
        size_target = target   # closed after the size notice below
    deep_model = getattr(args, "deep_model", None) or cfg.get("deep_model") or None
    try:
        from prtrail.engine.backends import BackendError, normalize_backend

        backend = normalize_backend(getattr(args, "backend", None))
    except BackendError as exc:
        _err(str(exc))
        return 2
    if backend is None:
        if os.environ.get("ANTHROPIC_API_KEY"):
            backend = "api"
        elif _claude_code_found():
            backend = "claude-code"
        elif _codex_found():
            backend = "codex"
        else:
            backend = "api"
    models = _review_models(args, cfg, backend)
    if models is None:
        return 2
    model, deep_model = models
    est = estimate(spec, model=model, effort=effort, cwd=os.getcwd(), counts=counts, deep_model=deep_model,
                   backend=backend)
    if counts:
        est.source = "engine triage"
    if size_target is not None and est.size:
        # Past one sitting: plan the walk locally (no model call) to propose a reading split by entrypoint.
        try:
            from prtrail.engine.split import notice_for_target

            n = notice_for_target(size_target)
            if n is not None:
                est.size = n.model_dump(mode="json")
        except Exception:
            pass
    if size_target is not None:
        size_target.close()
    _out(format_estimate(est, budget))
    return 0


# ---------------------------------------------------------------------------
# parser
# ---------------------------------------------------------------------------


class _HelpFormatter(argparse.HelpFormatter):
    """Line up command help in one column on every Python. Before 3.13, argparse measured the command
    names without their extra indent, so a 9-letter name like `questions` pushed its help onto a second
    line. This counts that indent; on 3.13 and later it changes nothing."""

    def add_argument(self, action: argparse.Action) -> None:
        super().add_argument(action)
        subs = getattr(action, "_choices_actions", None)
        if action.help is not argparse.SUPPRESS and subs:
            longest = max(len(self._format_action_invocation(a)) for a in subs)
            self._action_max_length = max(self._action_max_length,
                                          longest + self._current_indent + self._indent_increment)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="prtrail",
        formatter_class=_HelpFormatter,
        description="Review a pull request the way a person reads it: entrypoint first, in call order, "
                    "with a verdict you can trace to lines of code.",
        epilog="Start with `prtrail demo` (no API key needed), then `prtrail doctor`.",
    )
    p.add_argument("--version", action="version", version=f"prtrail {__version__}",
                   help="print the installed prtrail version and exit")
    sub = p.add_subparsers(dest="command", metavar="<command>")

    r = sub.add_parser("review", help="review a PR and open the live guided view")
    r.add_argument("target", nargs="?", help="PR link, PR number in this repo")
    r.add_argument("--local", metavar="BASE..HEAD", help="review local commits instead of a PR")
    r.add_argument("--model", help="model id or alias for the walk (default claude-sonnet-5-6)")
    r.add_argument("--deep-model", help="model for the disprove step (default: the walk model; claude-opus-5-6 when the "
                                         "walk uses the default model at --effort high or above; on Codex "
                                         "gpt-6.3-astra after gpt-6.2-sol by the same rule)")
    r.add_argument("--effort", choices=["low", "medium", "high", "xhigh", "max"])
    r.add_argument("--budget", type=float, help="spend cap in USD (default 5)")
    g = r.add_mutually_exclusive_group()
    g.add_argument("--fast", action="store_true", help="force the small-PR fast path")
    g.add_argument("--full", action="store_true",
                   help="force the full walk of the whole PR, even when an earlier review of it exists")
    r.add_argument("--update", action="store_true",
                   help="when an earlier review of this PR finished, review only the commits pushed since and "
                        "re-check its findings (asked in a terminal otherwise)")
    r.add_argument("--port", type=int, help=f"port on 127.0.0.1 (default {DEFAULT_PORT})")
    r.add_argument("--no-open", action="store_true", help="don't open the browser")
    r.add_argument("--yes", "-y", action="store_true", help="don't ask when the estimate is over budget")
    r.add_argument("--backend", choices=["api", "claude-code", "codex"],
                   help="api: prtrail's engine on the Anthropic API (needs ANTHROPIC_API_KEY). claude-code: your "
                        "installed, signed-in Claude Code CLI, read-only (uses your Claude plan limits). codex: your "
                        "installed, signed-in OpenAI Codex CLI in its read-only sandbox (OpenAI models, uses your "
                        "ChatGPT plan limits or CODEX_API_KEY). Default: api when ANTHROPIC_API_KEY is set, else "
                        "claude-code when it is signed in, else codex when it is signed in")
    r.add_argument("--auth", choices=["auto", "subscription", "api-key"], default=None,
                   help="Claude Code and Codex only. subscription: remove the API key variables for the CLI so it "
                        "uses your plan. api-key: use ANTHROPIC_API_KEY (Claude Code) or CODEX_API_KEY / "
                        "OPENAI_API_KEY (Codex). auto (default): Claude Code uses a set key; Codex uses CODEX_API_KEY "
                        "when set, else its sign-in")
    r.add_argument("--bare", action="store_true",
                   help="Claude Code with --auth api-key only: also pass claude --bare (skips more local config)")
    r.add_argument("--no-repo-rules", action="store_true",
                   help="don't read the repo's AGENTS.md, CLAUDE.md, CONTRIBUTING.md and similar files as context "
                        "(config: repo_rules = false). When read, they come from the PR's base commit")
    r.set_defaults(func=cmd_review)

    rr = sub.add_parser("rerun", help="review a saved session again, blind, then compare",
                        description="Review a saved session again, blind, with another model or effort, then compare.")
    rr.add_argument("session")
    rr.add_argument("--model", help="model for run B (default: Opus after a Sonnet review, else Sonnet; on Codex "
                                    "GPT-6.2 Sol, or GPT-6.3 Astra after a Sol review)")
    rr.add_argument("--effort", choices=["low", "medium", "high", "xhigh", "max"], help="default: run A's effort")
    rr.add_argument("--backend", choices=["api", "claude-code", "codex"],
                    help="default: the backend run A used. codex gives a cross-vendor second opinion on OpenAI models")
    rr.add_argument("--auth", choices=["auto", "subscription", "api-key"], default=None, help=argparse.SUPPRESS)
    rr.add_argument("--bare", action="store_true", help=argparse.SUPPRESS)
    rr.add_argument("--budget", type=float, help="spend cap in USD for run B and its cross-checks (default 5)")
    rr.add_argument("--yes", "-y", action="store_true", help="don't ask when the estimate is over budget")
    rr.set_defaults(func=cmd_rerun)

    cp = sub.add_parser("compare", help="where a review and its second opinion agree and disagree",
                        description="Show where the first review and its second opinion agree and disagree.")
    cp.add_argument("session")
    cp.add_argument("--json", action="store_true", help="print the stored comparison as JSON")
    cp.set_defaults(func=cmd_compare)

    d = sub.add_parser("demo", help="replay the bundled sample review (no API key, no model call)")
    d.add_argument("--speed", type=float, default=1.0, help="replay speed, 2 = twice as fast")
    d.add_argument("--instant", action="store_true", help="load the finished review at once")
    d.add_argument("--port", type=int, default=DEFAULT_PORT)
    d.add_argument("--no-open", action="store_true")
    d.add_argument("--new", action="store_true", help="keep the earlier demo session and replay into a new one")
    d.add_argument("--fixture", help=argparse.SUPPRESS)
    d.set_defaults(func=cmd_demo)

    rs = sub.add_parser("resume", help="continue a paused review where it stopped",
                        description="Continue a paused review (usage limit, Ctrl+C, crash or budget) where it stopped.")
    rs.add_argument("session", nargs="?", help="session id, PR number or prefix (default: the latest)")
    rs.add_argument("--budget", type=float, help="spend cap in USD for the whole review, including what was already "
                                                 "spent (default: the review's own budget)")
    rs.add_argument("--port", type=int, default=DEFAULT_PORT)
    rs.add_argument("--no-open", action="store_true")
    rs.set_defaults(func=cmd_resume)

    o = sub.add_parser("open", help="reopen a saved review where you left it")
    o.add_argument("session", nargs="?")
    o.add_argument("--port", type=int, default=DEFAULT_PORT)
    o.add_argument("--no-open", action="store_true")
    o.set_defaults(func=cmd_open)

    s = sub.add_parser("sessions", help="list or remove saved reviews")
    s.add_argument("action", nargs="?", choices=["list", "rm"], default="list")
    s.add_argument("id", nargs="?")
    s.set_defaults(func=cmd_sessions)

    b = sub.add_parser("brief", help="print a fix brief for your coding agent")
    b.add_argument("session")
    b.add_argument("--findings", help="comma separated finding numbers or ids, default all shown")
    b.add_argument("--format", choices=["md", "json"], default="md")
    b.add_argument("--agent", choices=["any", "claude-code", "codex", "cursor"], default="any")
    b.add_argument("--demoted", action="store_true", help="include demoted findings")
    b.set_defaults(func=cmd_brief)

    e = sub.add_parser("export", help="export a review as Markdown or JSON")
    e.add_argument("session")
    e.add_argument("--format", choices=["md", "json"], default="md")
    e.add_argument("--blockers-only", action="store_true",
                   help="only confirmed critical, high and medium findings (the ones the verdict rests on)")
    e.set_defaults(func=cmd_export)

    po = sub.add_parser("post", help="post findings as a GitHub draft review only you can see")
    po.add_argument("session")
    po.add_argument("--findings", help="comma separated finding numbers or ids (default: all confirmed findings)")
    po.add_argument("--include-potential", action="store_true", help="also post potential findings")
    po.add_argument("--yes", "-y", action="store_true", help="post without asking after the preview")
    po.set_defaults(func=cmd_post)

    q = sub.add_parser("questions", help="list the reviewer's questions, or answer one")
    q.add_argument("session")
    q.add_argument("action", nargs="?", choices=["list", "answer"], default="list")
    q.add_argument("n", nargs="?", help="question number or id")
    q.add_argument("text", nargs="*", help="your answer")
    q.set_defaults(func=cmd_questions)

    fb = sub.add_parser("feedback", help="mark a finding useful, not-useful, trade-off or nit",
                        description="Mark a finding useful, not-useful, trade-off or nit. Never changes the verdict.")
    fb.add_argument("session")
    fb.add_argument("finding", help="finding number as shown, or its id")
    fb.add_argument("label", choices=["useful", "not-useful", "trade-off", "nit", "clear"])
    fb.add_argument("--note", help="optional short note, kept with the feedback")
    fb.set_defaults(func=cmd_feedback)

    st = sub.add_parser("stats", help="local stats: time, cost, false positive and action rates",
                        description="Local stats across your reviews: time, cost, false positive and action rates.")
    st.add_argument("--repo", help="only this repo, owner/name")
    st.add_argument("--since", help="only reviews started in this window: 30d, 2w, 12h or a date")
    st.add_argument("--json", action="store_true", help="print the raw numbers as JSON")
    st.add_argument("--demos", action="store_true", help=argparse.SUPPRESS)
    st.set_defaults(func=cmd_stats)

    t = sub.add_parser("teach", help="save a repo convention so reviews stop flagging it",
                       description="Save a repo convention to .prtrail/learnings.toml so reviews stop flagging it.")
    t.add_argument("rule", nargs="+")
    t.add_argument("--scope", choices=["repo", "user"], default="repo")
    t.set_defaults(func=cmd_teach)

    lr = sub.add_parser("learnings", help="list or remove what you taught prtrail",
                        description="List or remove what you taught prtrail (.prtrail/learnings.toml).")
    lr.add_argument("action", nargs="?", choices=["list", "rm"], default="list")
    lr.add_argument("n", nargs="?", help="entry number from the list, or an id like r1, a1, t1")
    lr.add_argument("--scope", choices=["repo", "user"], default="repo",
                    help="repo: <repo>/.prtrail/learnings.toml (default). user: ~/.prtrail/learnings.toml")
    lr.set_defaults(func=cmd_learnings)

    dr = sub.add_parser("doctor", help="check git, gh, the install and the backends",
                        description="Check git, gh, the install and the backends (API key, Claude Code, Codex).")
    dr.set_defaults(func=cmd_doctor)

    es = sub.add_parser("estimate", help="expected cost, time and coverage, no model call")
    es.add_argument("target", nargs="?", help="PR link, PR number in this repo")
    es.add_argument("--local", metavar="BASE..HEAD", help="estimate local commits instead of a PR")
    es.add_argument("--budget", type=float, help="compare against this budget in USD")
    es.add_argument("--model")
    es.add_argument("--deep-model", dest="deep_model", help="model for the disprove step (priced separately)")
    es.add_argument("--effort", choices=["low", "medium", "high", "xhigh", "max"])
    es.add_argument("--backend", choices=["api", "claude-code", "codex"],
                    help="price for this backend (default as for review)")
    es.set_defaults(func=cmd_estimate)
    _order_commands(sub)
    return p


# The order `prtrail --help` lists commands in: get started, review, act on the result, get a second
# opinion, teach. A command missing here is listed after these, in the order it was added.
COMMAND_ORDER = (
    "demo", "doctor",
    "estimate", "review", "resume", "open", "sessions",
    "questions", "feedback", "brief", "export", "post",
    "rerun", "compare",
    "teach", "learnings", "stats",
)


def _order_commands(sub: Any) -> None:
    rank = {name: i for i, name in enumerate(COMMAND_ORDER)}
    actions = list(sub._choices_actions)  # argparse keeps the help rows here, in add order
    sub._choices_actions[:] = sorted(actions, key=lambda a: (rank.get(a.dest, len(rank)), actions.index(a)))


def main(argv: Optional[Sequence[str]] = None) -> int:
    safe_console()
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 0
    try:
        return int(args.func(args) or 0)
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
