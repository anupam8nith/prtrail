"""Engine hooks for the server: Rebut and Ask with a model.

Each hook uses the backend the review ran on (``run.manifest.backend``): the Anthropic API, or
Claude Code through ``claude -p``.

``server.create_app(store, engine_factory=EngineHooks)`` calls
``hooks.rebut(state, finding_id, reason, emitter)`` and
``hooks.ask(state, question, step_id)`` and
``hooks.answer(state, question_id, answer, option, emitter)``. ``answer`` returns
``{"changes": {finding_id: fields}, ...}``; the server applies the changes and
recomputes the verdict, falling back to the question's stated effects if it fails.
``hooks.rerun(store, session_id, model=..., effort=..., backend=...)`` runs a blind second
review and its comparison (``engine/rerun.py``).
"""

from __future__ import annotations

import os
from typing import Any, Optional

from .backends import API
from .pipeline import engine_answer, engine_ask, engine_rebut, session_backend


class EngineHooks:
    def __init__(self, client: Any = None, model: Optional[str] = None) -> None:
        self._client = client
        self.model = model

    def _get_client(self, state: Optional[dict] = None) -> Any:
        """The API client for sessions on the ``api`` backend. A Claude Code session needs none: the
        engine runs ``claude -p`` for it, so the same backend answers Ask, Rebut and answers."""
        if self._client is not None:
            return self._client
        if state is not None and session_backend(state)[0] != API:
            from .scripted import fake_llm_enabled
            if not fake_llm_enabled():
                return None
        from .llm import make_client
        self._client = make_client()
        return self._client

    def rebut(self, state: dict, finding_id: str, reason: str, emitter: Any) -> dict:
        return engine_rebut(state, finding_id, reason, self._get_client(state), model=self.model, emitter=emitter)

    def ask(self, state: dict, question: str, step_id: Optional[str]) -> dict:
        return engine_ask(state, question, step_id, self._get_client(state), model=self.model)

    def resume_check(self, state: dict, budget_usd: Optional[float] = None) -> Optional[str]:
        """Why the session can't be resumed here, or None. Checks the run, the budget and the backend."""
        from .pipeline import resume_problem
        problem = resume_problem(state, budget_usd=budget_usd)
        if problem:
            return problem
        from .target import TargetError, target_from_state
        try:
            target_from_state(state, make_worktree=False)
        except TargetError as exc:
            return str(exc)
        backend, _ = session_backend(state)
        from .scripted import fake_llm_enabled
        if fake_llm_enabled() or self._client is not None:
            return None
        if backend == API and not os.environ.get("ANTHROPIC_API_KEY"):
            return ("This review ran on the API backend and ANTHROPIC_API_KEY is not set in the prtrail server's "
                    "shell; fix: set it and restart prtrail, or run `prtrail resume` in a shell that has it.")
        if backend == "codex":
            from .backends.codex import find_binary as find_codex
            if find_codex() is None:
                return ("This review ran on Codex and the `codex` CLI was not found; fix: install it and sign in "
                        "with `codex login`, then try again.")
        elif backend != API:
            from .backends.claude_code import find_binary
            if find_binary() is None:
                return ("This review ran on Claude Code and the `claude` CLI was not found; fix: install it and sign "
                        "in, then try again.")
        return None

    def resume(self, state: dict, emitter: Any, *, previous_state: Optional[dict] = None,
               budget_usd: Optional[float] = None) -> dict:
        """Continue a paused review in this process (the UI's Resume button)."""
        from .pipeline import resume_review
        return resume_review(state, emitter, client=self._get_client(state), budget_usd=budget_usd,
                             previous_state=previous_state)

    def answer(self, state: dict, question_id: str, answer: str, option: Optional[str] = None,
               emitter: Any = None) -> dict:
        text = answer if option is None or option == answer else f"{answer} (closest option: {option})"
        return engine_answer(state, question_id, text, self._get_client(state), model=self.model, emitter=emitter)

    def backend_problem(self, backend: str) -> Optional[str]:
        """Why a second opinion can't run on ``backend`` here, or None (always None with an injected client)."""
        if self._client is not None:
            return None
        from .rerun import backend_problem
        return backend_problem(backend)

    def rerun(self, store: Any, session_id: str, *, model: Optional[str] = None, effort: Optional[str] = None,
              backend: Optional[str] = None, budget_usd: float = 5.0, estimate: Optional[dict] = None) -> dict:
        """A blind second review of the session (run B) and its comparison with run A. Runs in the caller's thread."""
        from .rerun import run_rerun
        # no client: the engine builds the real backend (or the scripted stand-in under PRTRAIL_FAKE_LLM=1)
        return run_rerun(store, session_id, model=model, effort=effort, backend=backend, budget_usd=budget_usd,
                         client=self._client, estimate=estimate)
