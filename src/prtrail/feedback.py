"""Per-finding feedback: Useful, Not useful, Intended trade-off or Nit, with an optional note.

Feedback is a measurement signal for ``prtrail stats`` (false positive rate, action rate). It is stored
on the finding through an ordinary ``upsert`` event, so a replay shows it, and it never changes the
verdict, the scores or the finding's status. Disagreeing with a finding so the verdict moves is what
Rebut is for.
"""

from __future__ import annotations

import re
from typing import Any, Optional

from .models import FEEDBACK_LABELS, FEEDBACK_NAMES
from .store import Store, now_iso

NOTE_MAX = 500

_ALIASES = {
    "useful": "useful",
    "good": "useful",
    "not-useful": "not-useful",
    "notuseful": "not-useful",
    "useless": "not-useful",
    "wrong": "not-useful",
    "false-positive": "not-useful",
    "trade-off": "trade-off",
    "tradeoff": "trade-off",
    "intended": "trade-off",
    "intended-trade-off": "trade-off",
    "intended-tradeoff": "trade-off",
    "nit": "nit",
    "nitpick": "nit",
}


class FeedbackError(ValueError):
    """A label or finding that can't be used. The message is one sentence with the fix."""


def normalize_label(label: Optional[str]) -> Optional[str]:
    """Map a user's label to one of ``FEEDBACK_LABELS``. None, "" or "clear" mean clear."""
    if label is None:
        return None
    key = re.sub(r"[\s_]+", "-", str(label).strip().lower())
    if key in ("", "clear", "none", "null"):
        return None
    if key in _ALIASES:
        return _ALIASES[key]
    raise FeedbackError(f"Unknown feedback {label!r}; use one of: {', '.join(FEEDBACK_LABELS)}.")


def resolve_finding(state: dict, ref: str) -> Optional[dict]:
    """A finding by id, else by its display number (shown findings first, then demoted ones)."""
    findings = state.get("findings") or []
    ref = str(ref).strip()
    for f in findings:
        if f.get("id") == ref:
            return f
    digits = ref.lstrip("fF#")
    if not digits.isdigit():
        return None
    shown = [f for f in findings if f.get("status") != "demoted"]
    demoted = [f for f in findings if f.get("status") == "demoted"]
    for f in shown + demoted:
        if str(f.get("n")) == digits:
            return f
    return None


def finding_name(f: dict) -> str:
    return f"finding {f['n']}" if f.get("n") else f"finding {f.get('id', '')}"


def set_feedback(store: Store, sid: str, ref: str, label: Optional[str], note: str = "") -> dict:
    """Save (or clear, with ``label`` None) the user's feedback on one finding. Returns the new value.

    Emits one ``upsert`` on ``findings`` with only the ``feedback`` field, so nothing else about the
    finding, and nothing about the verdict, changes.
    """
    state = store.get_state(sid)
    f = resolve_finding(state, ref)
    if f is None:
        raise FeedbackError(f"No finding {ref} in {sid}; see `prtrail export {sid}` for the numbers.")
    canon = normalize_label(label)
    note = (note or "").strip()
    if len(note) > NOTE_MAX:
        note = note[:NOTE_MAX].rstrip()
    if canon is None:
        if note:
            raise FeedbackError("A note needs a label; pick useful, not-useful, trade-off or nit.")
        value: Optional[dict[str, Any]] = None
        text = f"You cleared your feedback on {finding_name(f)}"
    else:
        value = {"label": canon, "note": note, "at": now_iso()}
        text = f"You marked {finding_name(f)} as {FEEDBACK_NAMES[canon]}"
    store.emitter(sid).emit("upsert", "findings", {"id": f["id"], "feedback": value}, text)
    return {"finding_id": f["id"], "n": f.get("n"), "feedback": value}


def teach_suggestion(f: dict) -> str:
    """A starting point for a Teach rule from a finding the user called a trade-off or not useful.

    Only a draft for the Teach box; nothing is saved until the user saves it.
    """
    title = (f.get("title") or "this pattern").strip().rstrip(".")
    where = f.get("file") or ""
    rule = f"Don't flag \"{title}\""
    if where:
        rule += f" in {where}"
    note = ((f.get("feedback") or {}).get("note") or "").strip()
    if note:
        rule += f": {note}"
    return rule + "."


def remember_tradeoff(state: dict, finding_id: str, repo_dir: Optional[str], sid: str) -> Optional[str]:
    """When a finding is marked "Intended trade-off" with a reason, save it to learnings.toml so later reviews
    of this repo do not flag it again. Returns the file written, or None when there is no reason to save."""
    f = next((x for x in state.get("findings") or [] if x.get("id") == finding_id), None)
    fb = (f or {}).get("feedback") or {}
    if not f or fb.get("label") != "trade-off" or not (fb.get("note") or "").strip():
        return None
    from .engine.learnings import record_tradeoff

    entry = record_tradeoff(repo_dir, f, fb["note"], repo=(state.get("pr") or {}).get("repo", ""), session=sid)
    return str(entry.get("path") or "")
