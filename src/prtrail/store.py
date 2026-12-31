"""SQLite store for review sessions and their events.

One file, ``$PRTRAIL_HOME/sessions.db``. A session keeps its initial state, the
current state and every event in order, so any review can be replayed or
resumed. ``Store.emitter(session_id)`` returns an object that implements the
``Emitter`` protocol: each ``emit`` assigns the next ``seq``, applies the event,
saves event and state in one transaction and wakes every listener.

The engine runs in a worker thread and the server in asyncio, so all database
work is guarded by one lock, and listeners are woken with
``loop.call_soon_threadsafe``.
"""

from __future__ import annotations

import asyncio
import copy
import json
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from .config import ensure_home
from .models import Event, Op, apply_event

FINISHED_STATUSES = {"done", "failed"}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    repo TEXT NOT NULL DEFAULT '',
    number INTEGER,
    title TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    position INTEGER NOT NULL DEFAULT 0,
    state_json TEXT NOT NULL,
    initial_json TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'live'
);
CREATE TABLE IF NOT EXISTS events (
    session_id TEXT NOT NULL,
    run_id TEXT NOT NULL DEFAULT 'A',
    seq INTEGER NOT NULL,
    json TEXT NOT NULL,
    PRIMARY KEY (session_id, seq)
);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _complete(state: dict) -> dict:
    """Fill every ReviewState field the initial state leaves out, so readers always see the full shape.

    Unknown keys are kept. A state that does not validate (a hand-made test fixture) is stored as given.
    """
    from .models import ReviewState

    probe = dict(state)
    probe.setdefault("id", "review")
    probe.setdefault("created_at", now_iso())
    probe.setdefault("pr", {"repo": "", "title": ""})
    try:
        full = ReviewState.model_validate(probe).model_dump(mode="json")
    except Exception:
        return state
    for k, v in full.items():
        if k not in state:
            state[k] = v
        elif isinstance(v, dict) and isinstance(state[k], dict):
            for kk, vv in v.items():
                state[k].setdefault(kk, vv)
    return state


def review_group(pr: dict) -> str:
    """One key per PR, so the sessions list can group a PR's reviews: "owner/repo#12", or the branch pair."""
    repo = str(pr.get("repo") or "")
    if pr.get("number") is not None:
        return f"{repo}#{pr.get('number')}"
    return f"{repo}:{pr.get('base_ref') or ''}..{pr.get('head_ref') or pr.get('head_sha', '')[:8]}"


def is_finished(state: dict) -> bool:
    run = state.get("run") or {}
    return run.get("status") in FINISHED_STATUSES or run.get("phase") in FINISHED_STATUSES


class SessionNotFound(KeyError):
    pass


@dataclass
class Notice:
    """What a listener receives for each event."""

    seq: int
    data: str          # pre-serialised {"event": ..., "state": ...}
    finished: bool


class _Listener:
    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop
        self.queue: asyncio.Queue[Optional[Notice]] = asyncio.Queue()

    def push(self, notice: Optional[Notice]) -> None:
        try:
            self.loop.call_soon_threadsafe(self.queue.put_nowait, notice)
        except RuntimeError:
            pass  # loop closed, the listener is gone


class SessionEmitter:
    """Implements ``prtrail.emitter.Emitter`` for one session."""

    def __init__(self, store: "Store", session_id: str, run_id: Optional[str] = None) -> None:
        self.store = store
        self.session_id = session_id
        self.run_id = run_id

    def emit(self, op: Op, path: str, value: Any, label: str = "", delay_ms: int = 0) -> Event:
        return self.store.append_event(self.session_id, op, path, value, label, delay_ms, run_id=self.run_id)


class Store:
    def __init__(self, path: str | Path | None = None) -> None:
        if path is None:
            path = ensure_home() / "sessions.db"
        self.path = Path(path)
        if str(self.path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            try:
                self._conn.execute("PRAGMA journal_mode=WAL")
            except sqlite3.DatabaseError:
                pass
            self._conn.executescript(_SCHEMA)
        self._states: dict[str, dict] = {}
        self._seqs: dict[str, int] = {}
        self._listeners: dict[str, list[_Listener]] = {}
        self.shutting_down = False

    # ------------------------------------------------------------------ sessions

    def exists(self, session_id: str) -> bool:
        with self._lock:
            row = self._conn.execute("SELECT 1 FROM sessions WHERE id=?", (session_id,)).fetchone()
            return row is not None

    def _free_id(self, base: str) -> str:
        if not self.exists(base):
            return base
        n = 2
        while self.exists(f"{base}-{n}"):
            n += 1
        return f"{base}-{n}"

    def create_session(
        self,
        initial_state: dict,
        source: str = "live",
        *,
        session_id: Optional[str] = None,
        overwrite: bool = False,
    ) -> str:
        """Save a new session and return its id.

        The id defaults to ``initial_state["id"]``. If that id is taken, a fresh
        one is used (``acme-docs-api-412-2``) unless ``overwrite`` is set, which
        deletes the old session first.
        """
        initial = _complete(copy.deepcopy(initial_state))
        base = session_id or initial.get("id") or "review"
        with self._lock:
            if overwrite and self.exists(base):
                self.delete(base)
            sid = base if overwrite else self._free_id(base)
            initial["id"] = sid
            initial.setdefault("created_at", now_iso())
            pr = initial.get("pr") or {}
            ts = now_iso()
            blob = json.dumps(initial)
            with self._tx():
                self._conn.execute(
                    "INSERT INTO sessions (id, repo, number, title, created_at, updated_at, position,"
                    " state_json, initial_json, source) VALUES (?,?,?,?,?,?,0,?,?,?)",
                    (sid, pr.get("repo", ""), pr.get("number"), pr.get("title", ""),
                     initial["created_at"], ts, blob, blob, source),
                )
            self._states[sid] = initial
            self._seqs[sid] = 0
        return sid

    def emitter(self, session_id: str, run_id: Optional[str] = None) -> SessionEmitter:
        """``run_id`` tags the saved events (a second run writes under ``other_runs.B`` with run id "B")."""
        if not self.exists(session_id):
            raise SessionNotFound(session_id)
        return SessionEmitter(self, session_id, run_id)

    def _row(self, session_id: str) -> sqlite3.Row:
        row = self._conn.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
        if row is None:
            raise SessionNotFound(session_id)
        return row

    def _load(self, session_id: str) -> dict:
        state = self._states.get(session_id)
        if state is None:
            row = self._row(session_id)
            state = _complete(json.loads(row["state_json"]))
            self._states[session_id] = state
            seq = self._conn.execute(
                "SELECT COALESCE(MAX(seq), 0) FROM events WHERE session_id=?", (session_id,)
            ).fetchone()[0]
            self._seqs[session_id] = int(seq)
        return state

    def _fresh(self, session_id: str) -> dict:
        """``_load``, but first drop the cached state if another process (a CLI command such as
        ``prtrail rerun`` while ``prtrail open`` runs) has saved events since, so seqs never clash."""
        if session_id in self._states:
            seq = self._conn.execute(
                "SELECT COALESCE(MAX(seq), 0) FROM events WHERE session_id=?", (session_id,)
            ).fetchone()[0]
            if int(seq) != self._seqs.get(session_id):
                self._states.pop(session_id, None)
        return self._load(session_id)

    def get_state(self, session_id: str) -> dict:
        with self._lock:
            return copy.deepcopy(self._fresh(session_id))

    def get_initial(self, session_id: str) -> dict:
        with self._lock:
            return json.loads(self._row(session_id)["initial_json"])

    def last_seq(self, session_id: str) -> int:
        with self._lock:
            self._load(session_id)
            return self._seqs[session_id]

    def get_meta(self, session_id: str) -> dict:
        with self._lock:
            row = self._row(session_id)
            self._load(session_id)
            runs = [r[0] for r in self._conn.execute(
                "SELECT DISTINCT run_id FROM events WHERE session_id=? ORDER BY run_id", (session_id,))]
            return {
                "seq": self._seqs[session_id],
                "position": row["position"],
                "source": row["source"],
                "runs": runs,
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            }

    def source(self, session_id: str) -> str:
        with self._lock:
            return self._row(session_id)["source"]

    def set_position(self, session_id: str, step: int) -> None:
        with self._lock:
            self._row(session_id)
            with self._tx():
                self._conn.execute(
                    "UPDATE sessions SET position=?, updated_at=? WHERE id=?",
                    (int(step), now_iso(), session_id),
                )

    def delete(self, session_id: str) -> bool:
        with self._lock:
            existed = self.exists(session_id)
            with self._tx():
                self._conn.execute("DELETE FROM events WHERE session_id=?", (session_id,))
                self._conn.execute("DELETE FROM sessions WHERE id=?", (session_id,))
            self._states.pop(session_id, None)
            self._seqs.pop(session_id, None)
            return existed

    def list_sessions(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM sessions ORDER BY updated_at DESC, id").fetchall()
            out = []
            for row in rows:
                state = self._load(row["id"])
                runs = self._conn.execute(
                    "SELECT COUNT(DISTINCT run_id) FROM events WHERE session_id=?", (row["id"],)
                ).fetchone()[0]
                pr = state.get("pr") or {}
                run = state.get("run") or {}
                out.append({
                    "id": row["id"],
                    "repo": pr.get("repo", row["repo"]),
                    "number": pr.get("number", row["number"]),
                    "title": pr.get("title", row["title"]),
                    "verdict": (state.get("verdict") or {}).get("label", "Pending"),
                    "status": run.get("status", "queued"),
                    "steps_total": len(state.get("steps") or []),
                    "position": row["position"],
                    "runs": max(int(runs), 1),
                    "updated_at": row["updated_at"],
                    "source": row["source"],
                    "created_at": state.get("created_at") or row["created_at"],
                    "head_sha": pr.get("head_sha", ""),
                    "group": review_group(pr),
                    "previous_session": state.get("previous_session"),
                    "rereview": state.get("rereview"),
                    "stopped": run.get("stopped", ""),
                    "message": run.get("message", ""),
                })
            return out

    # ------------------------------------------------------------------ events

    def _tx(self):
        store = self

        class _Tx:
            def __enter__(self_inner):
                store._conn.execute("BEGIN")

            def __exit__(self_inner, exc_type, exc, tb):
                if exc_type is None:
                    store._conn.execute("COMMIT")
                else:
                    store._conn.execute("ROLLBACK")
                return False

        return _Tx()

    def append_event(
        self, session_id: str, op: Op, path: str, value: Any, label: str = "", delay_ms: int = 0,
        *, run_id: Optional[str] = None,
    ) -> Event:
        if hasattr(value, "model_dump"):
            value = value.model_dump(mode="json")
        with self._lock:
            state = self._fresh(session_id)
            seq = self._seqs[session_id] + 1
            ev = Event(seq=seq, op=op, path=path, value=value, label=label, delay_ms=delay_ms)
            new_state = apply_event(copy.deepcopy(state), ev)
            run_id = run_id or str((new_state.get("run") or {}).get("id") or "A")
            ev_json = ev.model_dump(mode="json")
            state_blob = json.dumps(new_state)
            with self._tx():
                self._conn.execute(
                    "INSERT INTO events (session_id, run_id, seq, json) VALUES (?,?,?,?)",
                    (session_id, run_id, seq, json.dumps(ev_json)),
                )
                pr = new_state.get("pr") or {}
                self._conn.execute(
                    "UPDATE sessions SET state_json=?, updated_at=?, repo=?, number=?, title=? WHERE id=?",
                    (state_blob, now_iso(), pr.get("repo", ""), pr.get("number"),
                     pr.get("title", ""), session_id),
                )
            self._states[session_id] = new_state
            self._seqs[session_id] = seq
            listeners = list(self._listeners.get(session_id, ()))
        if listeners:
            data = '{"event": %s, "state": %s}' % (json.dumps(ev_json), state_blob)
            notice = Notice(seq=seq, data=data, finished=is_finished(new_state))
            for lst in listeners:
                lst.push(notice)
        return ev

    def events_after(self, session_id: str, seq: int = 0) -> list[dict]:
        with self._lock:
            self._row(session_id)
            rows = self._conn.execute(
                "SELECT json FROM events WHERE session_id=? AND seq>? ORDER BY seq", (session_id, int(seq))
            ).fetchall()
            return [json.loads(r[0]) for r in rows]

    def history_after(self, session_id: str, seq: int = 0) -> list[Notice]:
        """Events after ``seq``, each with the state right after it, ready for SSE."""
        with self._lock:
            state = self.get_initial(session_id)
            events = self.events_after(session_id, 0)
        out: list[Notice] = []
        for ev in events:
            apply_event(state, ev)
            if ev["seq"] > seq:
                data = '{"event": %s, "state": %s}' % (json.dumps(ev), json.dumps(state))
                out.append(Notice(seq=ev["seq"], data=data, finished=is_finished(state)))
        return out

    # ------------------------------------------------------------------ listeners

    def subscribe(self, session_id: str) -> _Listener:
        """Call from inside a running event loop."""
        loop = asyncio.get_running_loop()
        lst = _Listener(loop)
        with self._lock:
            self._listeners.setdefault(session_id, []).append(lst)
        return lst

    def unsubscribe(self, session_id: str, listener: _Listener) -> None:
        with self._lock:
            items = self._listeners.get(session_id, [])
            if listener in items:
                items.remove(listener)
            if not items:
                self._listeners.pop(session_id, None)

    def shutdown_listeners(self) -> None:
        """Wake every open stream with a stop marker so the server can exit quickly."""
        with self._lock:
            self.shutting_down = True
            listeners = [lst for items in self._listeners.values() for lst in items]
        for lst in listeners:
            lst.push(None)  # type: ignore[arg-type]

    def close(self) -> None:
        with self._lock:
            self._conn.close()
