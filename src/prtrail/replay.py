"""Play a recorded review (a fixture) into the store, paced like a live run.

A fixture is JSON: ``{"initial": <ReviewState dict>, "events": [<Event>, ...]}``.
Each event may carry ``delay_ms``, the pause before it in a live replay.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any, Optional

from .config import fixtures_dir
from .store import Store

DEMO_FIXTURE = "acme_docs_api_412"
EXTRA_FIXTURES = ("acme_billing_77",)


def fixture_path(name_or_path: str | Path) -> Optional[Path]:
    """Find a fixture by file path or by bundled name (with or without .json)."""
    p = Path(name_or_path).expanduser()
    if p.is_file():
        return p
    name = str(name_or_path)
    if not name.endswith(".json"):
        name += ".json"
    candidate = fixtures_dir() / name
    if candidate.is_file():
        return candidate
    try:
        from importlib import resources

        res = resources.files("prtrail.fixtures").joinpath(name)
        if res.is_file():
            with resources.as_file(res) as real:
                return Path(real)
    except Exception:
        pass
    return None


def load_fixture(name_or_path: str | Path) -> dict[str, Any]:
    path = fixture_path(name_or_path)
    if path is None:
        raise FileNotFoundError(f"No fixture named {name_or_path!r} (looked in {fixtures_dir()})")
    data = json.loads(path.read_text(encoding="utf-8"))
    if "initial" not in data or "events" not in data:
        raise ValueError(f"{path} is not a prtrail fixture: needs 'initial' and 'events'")
    return data


def create_from_fixture(store: Store, fixture: dict, *, overwrite: bool = False,
                        session_id: Optional[str] = None) -> str:
    return store.create_session(fixture["initial"], "replay", session_id=session_id, overwrite=overwrite)


def play(
    store: Store,
    session_id: str,
    fixture: dict,
    speed: float = 1.0,
    instant: bool = False,
    stop: Optional[threading.Event] = None,
) -> int:
    """Emit every fixture event into the session. Returns how many were emitted."""
    em = store.emitter(session_id)
    speed = speed if speed and speed > 0 else 1.0
    count = 0
    for raw in fixture.get("events", []):
        if stop is not None and stop.is_set():
            break
        delay = int(raw.get("delay_ms") or 0)
        if not instant and delay > 0:
            wait = delay / 1000.0 / speed
            if stop is not None:
                if stop.wait(wait):
                    break
            else:
                time.sleep(wait)
        em.emit(raw["op"], raw["path"], raw.get("value"), raw.get("label", ""), delay)
        count += 1
    return count


def play_in_thread(
    store: Store,
    session_id: str,
    fixture: dict,
    speed: float = 1.0,
    instant: bool = False,
    stop: Optional[threading.Event] = None,
) -> threading.Thread:
    t = threading.Thread(
        target=play, args=(store, session_id, fixture),
        kwargs={"speed": speed, "instant": instant, "stop": stop},
        name=f"prtrail-replay-{session_id}", daemon=True,
    )
    t.start()
    return t
