"""The one interface between whatever produces a review and whatever stores it.

The engine (real model runs) and the replay player (fixture runs) both call
``Emitter.emit``. The store implements it: it assigns ``seq``, applies the event
to the saved state, persists both, and wakes any browser listening on SSE.
"""

from __future__ import annotations

from typing import Any, Protocol

from .models import Event, Op


class Emitter(Protocol):
    def emit(self, op: Op, path: str, value: Any, label: str = "") -> Event: ...


class ListEmitter:
    """In-memory emitter for tests and for building fixtures."""

    def __init__(self) -> None:
        self.events: list[Event] = []

    def emit(self, op: Op, path: str, value: Any, label: str = "") -> Event:
        if hasattr(value, "model_dump"):
            value = value.model_dump(mode="json")
        ev = Event(seq=len(self.events) + 1, op=op, path=path, value=value, label=label)
        self.events.append(ev)
        return ev
