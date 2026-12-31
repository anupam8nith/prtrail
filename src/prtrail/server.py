"""The localhost server: REST API, live SSE stream and the built UI.

``create_app(store)`` returns a FastAPI app. Every endpoint is listed in
``docs/ARCHITECTURE.md``. The browser first loads ``GET /api/sessions/{id}``
(full state plus ``_meta.seq``), then follows
``GET /api/sessions/{id}/events?after=<seq>`` for live events.
"""

from __future__ import annotations

import asyncio
import copy
import json
import os
import re
import threading
from pathlib import Path
from typing import Any, Callable, Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from . import __version__
from .brief import build_brief
from .config import web_dir as default_web_dir
from .export import export
from .feedback import FeedbackError, set_feedback
from .stats import compute_stats
from .store import Notice, SessionNotFound, Store, is_finished

SEVERE = {"critical", "high"}


# ---------------------------------------------------------------------------
# Verdict: the engine's rules if present, else a local copy of the spec's rules
# ---------------------------------------------------------------------------


def _counted(findings: list[dict]) -> list[dict]:
    """Findings that count toward the verdict. A finding the user disputed still
    counts until a fresh check runs: a rebut is not proof."""
    return [f for f in findings if f.get("status") in ("confirmed", "potential", "disputed")]


def _label_for(state: dict, findings: list[dict]) -> tuple[str, str]:
    cov = state.get("coverage") or {}
    total = cov.get("logic_lines_total") or 0
    threshold = float(cov.get("threshold", 0.9) or 0.9)
    if total:
        ratio = (cov.get("logic_lines_done") or 0) / total
        if ratio < threshold:
            return ("Can't judge",
                    f"Only {round(ratio * 100)}% of changed logic lines were reviewed; the verdict needs "
                    f"{round(threshold * 100)}%.")
    counted = _counted(findings)
    severe = [f for f in counted if f.get("severity") in SEVERE and f.get("status") in ("confirmed", "disputed")]
    if severe:
        n = len(severe)
        return ("Needs rework",
                f"{n} confirmed {'finding' if n == 1 else 'findings'} at high or critical severity.")
    potential_high = [f for f in counted if f.get("status") == "potential" and f.get("severity") in SEVERE]
    medium = [f for f in counted if f.get("status") in ("confirmed", "disputed") and f.get("severity") == "medium"]
    if potential_high or medium:
        parts = []
        if potential_high:
            parts.append(f"{len(potential_high)} potential high")
        if medium:
            parts.append(f"{len(medium)} confirmed medium")
        return ("Merge after fixes", " and ".join(parts) + " to fix before merging.")
    return ("Merge", "No confirmed high or medium findings, and coverage is above the threshold.")


def fallback_recompute_verdict(state: dict) -> dict:
    old = dict(state.get("verdict") or {})
    findings = list(state.get("findings") or [])
    run = state.get("run") or {}
    label, rule = _label_for(state, findings)

    waiting: list[str] = []
    for q in state.get("questions") or []:
        if q.get("status") != "open":
            continue
        affected = set(q.get("affects") or [])
        if not affected:
            continue
        without = [f for f in findings if f.get("id") not in affected]
        alt_label, _ = _label_for(state, without)
        if alt_label != label:
            waiting.append(q.get("id", ""))

    still_running = run.get("status") in ("queued", "running", "paused") and run.get("phase") not in ("verdict", "done")
    if still_running and old.get("label", "Pending") == "Pending":
        label, rule = "Pending", "The review is still running."

    new = {
        "label": label,
        "rule": rule,
        "provisional": bool(waiting),
        "waiting_on": waiting,
        "previous": old.get("previous"),
        "change_reason": old.get("change_reason", ""),
    }
    return new


def recompute_verdict(state: dict) -> dict:
    """Use ``prtrail.engine.verdict.recompute_verdict`` when it exists."""
    try:
        from prtrail.engine.verdict import recompute_verdict as engine_recompute  # type: ignore
    except Exception:
        engine_recompute = None
    if engine_recompute is not None:
        try:
            result = engine_recompute(copy.deepcopy(state))
        except (TypeError, AttributeError, KeyError):
            from .models import ReviewState

            try:
                result = engine_recompute(ReviewState.model_validate(state))
            except Exception:
                result = None
        except Exception:
            result = None
        if result is not None:
            if hasattr(result, "model_dump"):
                result = result.model_dump(mode="json")
            if isinstance(result, dict) and "label" in result:
                return result
    return fallback_recompute_verdict(state)


# ---------------------------------------------------------------------------
# Engine hooks (optional): ask and rebut with a model
# ---------------------------------------------------------------------------


def _hooks(engine_factory: Optional[Callable[[], Any]]) -> Any:
    if engine_factory is None:
        return None
    try:
        return engine_factory()
    except Exception:
        return None


def engine_rebut(hooks: Any, state: dict, finding_id: str, reason: str, emitter: Any) -> bool:
    """Run the engine's fresh check of a rebutted finding, if the engine offers one."""
    fn = getattr(hooks, "rebut", None) if hooks is not None else None
    if fn is None:
        return False
    fn(state, finding_id, reason, emitter)
    return True


def engine_ask(hooks: Any, state: dict, question: str, step_id: Optional[str]) -> Optional[dict]:
    fn = getattr(hooks, "ask", None) if hooks is not None else None
    if fn is None:
        return None
    result = fn(state, question, step_id)
    if isinstance(result, str):
        return {"answer": result, "model": "", "usd": 0.0}
    return result


# ---------------------------------------------------------------------------
# Answering "ask" from the stored review, no model call
# ---------------------------------------------------------------------------

_STOP = set("""a an and are as at be but by can could did do does for from had has have how i if in into is it
its me my no not of on or our should so than that the their them then there these they this to too was we
were what when where which who why will with would you your about any does just more most out over some such
only own same very s t don isn step line lines code file""".split())


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9_]+", (text or "").lower()) if len(w) > 2 and w not in _STOP}


def answer_from_state(state: dict, question: str, step_id: Optional[str] = None) -> str:
    qwords = _words(question)
    candidates: list[tuple[float, str, dict]] = []
    for st in state.get("steps") or []:
        blob = " ".join([st.get("title", ""), st.get("file", ""), st.get("narration", "")]
                        + [b.get("title", "") + " " + b.get("body", "") for b in st.get("boxes") or []])
        score = len(qwords & _words(blob))
        if step_id and st.get("id") == step_id:
            score += 2.5
        candidates.append((score, "step", st))
    for f in state.get("findings") or []:
        blob = " ".join([f.get("title", ""), f.get("file", ""), f.get("chain", ""), f.get("better_way", ""),
                         f.get("disprove_by", ""), " ".join(f.get("evidence") or [])])
        score = len(qwords & _words(blob)) * 1.1
        if step_id and f.get("step_id") == step_id:
            score += 1.5
        candidates.append((score, "finding", f))
    story = state.get("story") or {}
    sblob = " ".join(str(story.get(k, "")) for k in ("headline", "before", "after", "watch"))
    candidates.append((len(qwords & _words(sblob)) * 0.9, "story", story))
    candidates.sort(key=lambda c: c[0], reverse=True)

    lines = ["Answered from the stored review, no model call."]
    if not candidates or candidates[0][0] <= 0:
        lines.append("")
        lines.append("I could not find anything in this review that matches the question. Try naming a step, "
                     "a file or a finding, for example \"why is publish flagged?\".")
        return "\n".join(lines)

    used = 0
    for score, kind, item in candidates:
        if score <= 0 or used >= 2:
            break
        lines.append("")
        if kind == "step":
            lines.append(f"Step {item.get('index')}, {item.get('title', '')} "
                         f"({item.get('file', '')} lines {item.get('start_line')} to {item.get('end_line')}):")
            if item.get("narration"):
                lines.append(item["narration"].strip())
            for b in item.get("boxes") or []:
                if b.get("body") and (qwords & _words(b.get("title", "") + " " + b.get("body", ""))):
                    title = b.get("title") or b.get("kind", "")
                    lines.append(f"{title}: {b['body'].strip()}")
        elif kind == "finding":
            where = f"{item.get('file', '')}:{item.get('line')}" if item.get("line") else item.get("file", "")
            lines.append(f"Finding {item.get('n', '')}, {item.get('title', '')} "
                         f"({item.get('severity', '')}, {item.get('status', '')}, at {where}):")
            if item.get("chain"):
                lines.append(f"Why: {item['chain']}")
            if item.get("evidence"):
                lines.append("Evidence: " + "; ".join(item["evidence"]))
            if item.get("disprove_by"):
                lines.append(f"It would be wrong if: {item['disprove_by']}")
            if item.get("better_way"):
                lines.append(f"Better way: {item['better_way']}")
        else:
            lines.append(f"From the story: {item.get('headline', '')}. {item.get('after', '')}".strip())
        used += 1
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Request bodies
# ---------------------------------------------------------------------------


class PositionBody(BaseModel):
    step: int


class AnswerBody(BaseModel):
    answer: str = ""
    by: str = "you"
    skip: bool = False
    remember: bool = False


class ResumeBody(BaseModel):
    budget: Optional[float] = None   # spend cap for the whole review, including what was already spent


class RebutBody(BaseModel):
    reason: str


class TeachBody(BaseModel):
    rule: str
    scope: str = ""


class AskBody(BaseModel):
    question: str
    step_id: Optional[str] = None


class RerunBody(BaseModel):
    model: Optional[str] = None
    effort: Optional[str] = None
    backend: Optional[str] = None     # "api" | "claude-code" | "codex"; default: run A's
    budget_usd: Optional[float] = None


class GitHubPostBody(BaseModel):
    findings: list[str] = Field(default_factory=list)   # finding ids; empty = all confirmed findings
    include_potential: bool = False


class FeedbackBody(BaseModel):
    label: Optional[str] = None    # useful | not-useful | trade-off | nit; null clears
    note: str = ""


# ---------------------------------------------------------------------------
# Helpers that turn user actions into events
# ---------------------------------------------------------------------------


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip().lower())


def find_question(state: dict, qid: str) -> Optional[dict]:
    qs = state.get("questions") or []
    for q in qs:
        if q.get("id") == qid:
            return q
    digits = qid.lstrip("qQ#")
    if digits.isdigit():
        i = int(digits) - 1
        if 0 <= i < len(qs):
            return qs[i]
    return None


def match_unknown(state: dict, q: dict) -> Optional[dict]:
    unknowns = state.get("unknowns") or []
    for u in unknowns:
        if u.get("id") == q.get("id"):
            return u
    qt = _norm(q.get("text", ""))
    for u in unknowns:
        if _norm(u.get("question", "")) == qt:
            return u
    qw = _words(q.get("text", ""))
    best, best_score = None, 0.0
    for u in unknowns:
        uw = _words(u.get("question", ""))
        if not qw or not uw:
            continue
        score = len(qw & uw) / len(qw | uw)
        if score > best_score:
            best, best_score = u, score
    return best if best_score >= 0.5 else None


def _narrate(store: Store, sid: str, text: str, phase: str = "verdict", kind: str = "info") -> None:
    seq = store.last_seq(sid) + 1
    store.emitter(sid).emit("append", "narration", {"seq": seq, "phase": phase, "text": text, "kind": kind}, text)


def _verdict_core(v: dict) -> tuple:
    return (v.get("label"), v.get("rule"), bool(v.get("provisional")), tuple(v.get("waiting_on") or []),
            v.get("previous"), v.get("change_reason", ""))


def _emit_verdict(store: Store, sid: str, reason: str, *, before: Optional[dict] = None,
                  lifted_reason: str = "") -> dict:
    """Recompute the verdict and emit it only if something about it changed.

    * The label changed: new rule, ``previous`` is the old label, ``change_reason`` is ``reason``.
    * Same label: the stored rule, ``previous`` and ``change_reason`` are kept, so the wording does
      not drift. The rule is only rewritten when the logic behind it changed (for example a
      different finding now decides it), judged by recomputing the rule for ``before``.
    * Same label and the verdict stops being provisional: ``lifted_reason`` is added to
      ``change_reason`` so the reader sees why it is now final.
    """
    state = store.get_state(sid)
    old = dict(state.get("verdict") or {})
    new = recompute_verdict(state)
    old_label = old.get("label")
    if old_label in (None, "Pending"):
        new["previous"] = old.get("previous")
        new["change_reason"] = old.get("change_reason", "")
    elif new.get("label") != old_label:
        new["previous"] = old_label
        new["change_reason"] = reason
    else:
        same_logic = True
        if before is not None:
            same_logic = recompute_verdict(before).get("rule") == new.get("rule")
        if same_logic and old.get("rule"):
            new["rule"] = old["rule"]
        new["previous"] = old.get("previous")
        new["change_reason"] = old.get("change_reason", "")
        if old.get("provisional") and not new.get("provisional") and lifted_reason:
            prior = (old.get("change_reason") or "").strip()
            new["change_reason"] = f"{prior} {lifted_reason}".strip() if prior and new.get("previous") else lifted_reason
    if _verdict_core(new) == _verdict_core(old):
        return old
    label = new.get("label", "Pending")
    note = " (provisional)" if new.get("provisional") else ""
    store.emitter(sid).emit("set", "verdict", new, f"Verdict: {label}{note}")
    return new


# ---------------------------------------------------------------------------
# Answers: map the reply to an option, apply its effects to the findings
# ---------------------------------------------------------------------------

EFFECT_FIELDS = ("severity", "status", "assumption", "demoted_reason", "chain", "better_way",
                 "confidence", "band", "title")
_DONT_KNOW = ("don't know", "dont know", "do not know", "not sure", "unsure", "no idea", "idk")


def _tokens(text: str) -> list[str]:
    return re.findall(r"[a-z0-9']+", (text or "").lower().replace("\u2019", "'"))


def match_option(q: dict, answer: str) -> Optional[str]:
    """Map a free-text answer to one of the question's options, or None.

    Exact match ignoring case and punctuation first, then "don't know" style replies,
    then a reply that starts with yes or no picks the option that starts the same way.
    """
    options = [o for o in (q.get("options") or []) if o]
    toks = _tokens(answer)
    if not toks:
        return None
    for o in options:
        if _tokens(o) == toks:
            return o
    joined = " ".join(toks)
    if any(joined.startswith(d) or joined == d for d in _DONT_KNOW):
        for o in options:
            ot = " ".join(_tokens(o))
            if any(d in ot for d in _DONT_KNOW):
                return o
        return None
    if toks[0] in ("yes", "yeah", "yep", "no", "nope"):
        want = "yes" if toks[0] in ("yes", "yeah", "yep") else "no"
        for o in options:
            ot = _tokens(o)
            if ot and ot[0] == want:
                return o
    return None


def _changed_fields(finding: dict, changes: dict) -> dict:
    out = {}
    for k, v in (changes or {}).items():
        if k in EFFECT_FIELDS and finding.get(k) != v:
            out[k] = v
    return out


def _describe(finding: dict, diff: dict) -> str:
    name = f"Finding {finding.get('n') or finding.get('id')}"
    parts = []
    if "severity" in diff:
        parts.append(f"{name} moved from {finding.get('severity')} to {diff['severity']}")
    if "status" in diff:
        parts.append(f"{name} is now {diff['status']}" if not parts else f"is now {diff['status']}")
    if not parts:
        parts.append(f"{name} keeps its severity ({finding.get('severity')})")
    return " and ".join(parts)


def _sync_step_boxes(store: Store, sid: str, diffs: dict[str, dict], q: dict, answer_line: str) -> None:
    """Keep the step boxes in line with changed findings and the answered question, one event per step."""
    state = store.get_state(sid)
    em = store.emitter(sid)
    for st in state.get("steps") or []:
        boxes = st.get("boxes") or []
        new_boxes = []
        for b in boxes:
            nb = dict(b)
            diff = diffs.get(b.get("finding_id") or "") or {}
            if "severity" in diff:
                old_sev = b.get("severity") or ""
                nb["severity"] = diff["severity"]
                if old_sev and old_sev in (b.get("title") or ""):
                    nb["title"] = b["title"].replace(old_sev, diff["severity"])
            if answer_line and b.get("kind") == "unknown" and q.get("text") and q["text"] in (b.get("body") or ""):
                nb["title"] = "Unknown, answered"
                nb["body"] = f"{q['text']} {answer_line}"
            new_boxes.append(nb)
        if new_boxes != boxes:
            em.emit("upsert", "steps", {"id": st["id"], "boxes": new_boxes}, f"Step {st.get('index')} updated")


def _refresh_score_cap(store: Store, sid: str) -> None:
    """Keep the implementation score's severity cap in line with the confirmed findings.

    The cap is lifted once nothing confirmed justifies it, and put back if an answer brings a
    confirmed high or critical issue back. The stored value is only ever lowered by a cap, so a
    value below the old cap is already the uncapped score; a value equal to the cap is kept,
    since the raw score is not stored.
    """
    state = store.get_state(sid)
    scores = state.get("scores") or {}
    impl = dict(scores.get("implementation") or {})
    if impl.get("value") is None:
        return
    confirmed = {f.get("severity") for f in state.get("findings") or [] if f.get("status") == "confirmed"}
    if "critical" in confirmed:
        want, why = 40, "capped at 40 by a confirmed critical issue"
    elif "high" in confirmed:
        want, why = 60, "capped at 60 by a confirmed high issue"
    else:
        want, why = None, ""
    cap = impl.get("cap")
    reason = (impl.get("cap_reason") or "").lower()
    severity_cap = cap is not None and ("high" in reason or "critical" in reason)
    if cap is not None and not severity_cap:
        return  # a cap for another reason (a missed goal) is not ours to change
    if cap == want:
        return
    impl["cap"] = want
    impl["cap_reason"] = why
    if want is not None:
        impl["value"] = min(int(impl["value"]), want)
    label = (f"Implementation score {why}" if want is not None
             else "Implementation score cap lifted: no confirmed high issue is left")
    store.emitter(sid).emit("set", "scores", dict(scores, implementation=impl), label)


def apply_finding_changes(store: Store, sid: str, q: dict, changes: dict[str, dict], why: str,
                          answer_line: str = "") -> list[str]:
    """Emit finding upserts for ``changes`` (finding id -> fields) with a narration line each.

    Returns one sentence per finding whose severity or status changed, for the verdict's change reason.
    """
    state = store.get_state(sid)
    em = store.emitter(sid)
    material: list[str] = []
    diffs: dict[str, dict] = {}
    for fid, fields in (changes or {}).items():
        f = find_finding(state, fid)
        if f is None or not isinstance(fields, dict):
            continue
        diff = _changed_fields(f, fields)
        note = str(fields.get("note") or "").strip()
        if not diff and not note:
            continue
        diffs[f["id"]] = diff
        if diff:
            em.emit("upsert", "findings", {"id": f["id"], **diff},
                    f"Finding {f.get('n') or f['id']} updated after your answer")
        name = f"Finding {f.get('n') or f['id']}"
        if "severity" in diff or "status" in diff:
            sentence = _describe(f, diff)
            material.append(sentence)
            text = f"{sentence}, because {why}."
        else:
            text = f"{name} stays {f.get('severity')}, because {why}."
        if diff.get("assumption"):
            text += f" Assumption now: {diff['assumption']}"
        elif note:
            text += f" {note}"
        _narrate(store, sid, text, kind="finding" if "severity" in diff or "status" in diff else "info")
    _sync_step_boxes(store, sid, diffs, q, answer_line)
    return material


def _answer_why(by: str, q: dict, answer: str) -> str:
    who = "you" if by == "you" else "your AI"
    return f"{who} answered \"{answer}\" to \"{q.get('text', '')}\""


def _finish_answer(store: Store, sid: str, q: dict, before: dict, *, answer: str, option: Optional[str],
                   by: str, changes: Optional[dict], source: str) -> dict:
    """Apply the finding changes for an answer, then recompute the verdict."""
    who = "You" if by == "you" else "Your AI"
    why = _answer_why(by, q, answer)
    answer_line = f"Answered: {answer}."
    said = apply_finding_changes(store, sid, q, changes or {}, why, answer_line)
    assumption = q.get("assumption") or "none stated"
    if option is None and not changes:
        _narrate(store, sid, f"{who} answered \"{q.get('text', '')}\": {answer}. The answer did not match "
                             f"one of the options, so the assumption stands: {assumption}")
    elif not said and not changes:
        _narrate(store, sid, f"{who} answered \"{q.get('text', '')}\": {answer}. No finding changes "
                             f"({source}).")
    _refresh_score_cap(store, sid)
    if said:
        reason = f"{'; '.join(said)}, because {why}."
        reason = reason[0].upper() + reason[1:]
        lifted = f"{who} answered the open question, so the verdict is now final."
    elif option is not None and any(d in " ".join(_tokens(option)) for d in _DONT_KNOW):
        reason = f"{who} did not know, so the assumption stands: {assumption}"
        lifted = f"{who} did not know either, so the assumption stands and the verdict is now final."
    elif option is None and not changes:
        reason = f"The answer did not match an option, so the assumption stands: {assumption}"
        lifted = "The answer did not match an option, so the assumption stands and the verdict is now final."
    else:
        reason = f"{who} confirmed the assumption: {assumption}"
        lifted = ("Your answer confirmed the assumption, so the verdict is now final." if by == "you" else
                  "Your AI's answer confirmed the assumption, so the verdict is now final.")
    return _emit_verdict(store, sid, reason, before=before, lifted_reason=lifted)


def engine_answer(hooks: Any, state: dict, q: dict, answer: str, option: Optional[str],
                  emitter: Any = None) -> Optional[dict]:
    """Ask the engine to re-check the findings a question affects. Returns finding changes or None."""
    fn = getattr(hooks, "answer", None) if hooks is not None else None
    if fn is None:
        return None
    result = fn(state, q.get("id", ""), answer, option, emitter)
    if not isinstance(result, dict) or not isinstance(result.get("changes"), dict):
        return None
    return result


def apply_answer(store: Store, sid: str, qid: str, body: AnswerBody,
                 engine_factory: Optional[Callable[[], Any]] = None) -> dict:
    state = store.get_state(sid)
    q = find_question(state, qid)
    if q is None:
        raise HTTPException(404, f"No question {qid} in {sid}")
    before = copy.deepcopy(state)
    em = store.emitter(sid)
    by = "your AI" if body.by.strip().lower() in ("your ai", "ai", "your_ai") else "you"
    who = "You" if by == "you" else "Your AI"
    if body.skip:
        em.emit("upsert", "questions", {"id": q["id"], "status": "skipped", "answer": "", "answered_by": ""},
                f"Question skipped: {q.get('text', '')}")
        assumption = q.get("assumption") or "none stated"
        reason = f"Question skipped, so its assumption stands: {assumption}"
        _narrate(store, sid, reason)
        verdict = _emit_verdict(store, sid, reason, before=before,
                                lifted_reason="The question was skipped, so the assumption stands and the "
                                              "verdict is now final.")
        return {"ok": True, "verdict": verdict, "seq": store.last_seq(sid), "rechecking": False}

    answer = body.answer.strip()
    if not answer:
        raise HTTPException(422, "An answer is needed, or send {\"skip\": true}.")
    option = match_option(q, answer)
    em.emit("upsert", "questions", {"id": q["id"], "status": "answered", "answer": answer, "answered_by": by},
            f"Answered by {by}: {q.get('text', '')}")
    u = match_unknown(state, q)
    if u is not None:
        em.emit("upsert", "unknowns", {"id": u["id"], "status": "answered", "answer": answer},
                f"Unknown answered: {u.get('question', '')}")
    if body.remember:
        from .engine.learnings import add_answer, learnings_path

        pr = state.get("pr") or {}
        repo_dir = _live_repo_dir(store, sid, state)
        if repo_dir:
            add_answer(q.get("text", ""), answer, path=learnings_path("repo", repo_dir), by=by)
        else:
            add_answer(q.get("text", ""), answer, path=learnings_path("user"), repo=pr.get("repo", ""), by=by)
    effects = (q.get("effects") or {}).get(option or "", {}) if option else {}

    hooks = _hooks(engine_factory) if store.source(sid) == "live" else None
    if hooks is not None and getattr(hooks, "answer", None) is not None and q.get("affects"):
        fresh = store.get_state(sid)
        _narrate(store, sid, f"{who} answered \"{q.get('text', '')}\": {answer}. Re-checking the affected "
                             "findings with the model.")

        def work() -> None:
            try:
                result = engine_answer(hooks, fresh, q, answer, option, store.emitter(sid))
            except Exception as exc:  # fall back to the question's own effects
                _narrate(store, sid, f"The re-check after your answer failed ({exc}), so the question's stated "
                                     "effects were used instead.", kind="warning")
                result = None
            try:
                if result is None:
                    _finish_answer(store, sid, q, before, answer=answer, option=option, by=by,
                                   changes=effects, source="stated effects")
                else:
                    _finish_answer(store, sid, q, before, answer=answer, option=option, by=by,
                                   changes=result["changes"], source="model re-check")
            except Exception as exc:
                _narrate(store, sid, f"Updating the verdict after your answer failed: {exc}", kind="warning")

        threading.Thread(target=work, daemon=True, name=f"prtrail-answer-{sid}").start()
        return {"ok": True, "verdict": store.get_state(sid).get("verdict"), "seq": store.last_seq(sid),
                "rechecking": True}

    verdict = _finish_answer(store, sid, q, before, answer=answer, option=option, by=by,
                             changes=effects, source="stated effects")
    return {"ok": True, "verdict": verdict, "seq": store.last_seq(sid), "rechecking": False}


def find_finding(state: dict, fid: str) -> Optional[dict]:
    for f in state.get("findings") or []:
        if f.get("id") == fid or str(f.get("n")) == fid.lstrip("fF#"):
            return f
    return None


def repo_rules(state: dict) -> list[str]:
    """Teach rules for this session's repo: learnings.toml and the older memory.toml, repo and user scope."""
    from .engine.learnings import collect as collect_learnings

    repo = (state.get("pr") or {}).get("repo", "")
    repo_dir = ((state.get("run") or {}).get("manifest") or {}).get("repo_dir")
    return collect_learnings(repo_dir if repo_dir and Path(repo_dir).is_dir() else None, repo).rules


def _live_repo_dir(store: Any, sid: str, state: dict) -> Optional[str]:
    """The reviewed repo on disk for a live session, where repo-scoped learnings are written; None otherwise."""
    repo_dir = ((state.get("run") or {}).get("manifest") or {}).get("repo_dir")
    if store.source(sid) == "live" and repo_dir and Path(repo_dir).is_dir():
        return str(repo_dir)
    return None


# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------

PLACEHOLDER_HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>prtrail</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
body{font-family:system-ui,-apple-system,Segoe UI,sans-serif;max-width:760px;margin:48px auto;padding:0 20px;color:#1d2433;background:#fafaf7}
h1{font-size:28px;margin:0 0 4px} p{color:#4a5468;line-height:1.5}
a{color:#2554c7} li{margin:10px 0} code{background:#eef0f4;padding:2px 5px;border-radius:4px}
.v{font-size:13px;padding:2px 8px;border-radius:10px;background:#eef0f4;margin-left:8px}
</style></head><body>
<h1>prtrail</h1>
<p>The UI has not been built into this install yet, so this is a plain page. The API is running:
try <a href="/api/sessions">/api/sessions</a> or <a href="/api/health">/api/health</a>.</p>
<h2>Your reviews</h2><ul id="list"><li>Loading...</li></ul>
<script>
fetch('/api/sessions').then(r=>r.json()).then(items=>{
  const ul=document.getElementById('list'); ul.innerHTML='';
  if(!items.length){ul.innerHTML='<li>No reviews yet. Run <code>prtrail demo</code>.</li>';return;}
  for(const s of items){const li=document.createElement('li');
    const a=document.createElement('a'); a.href='/api/sessions/'+encodeURIComponent(s.id);
    a.textContent=s.repo+(s.number!=null?' #'+s.number:'')+': '+s.title; li.appendChild(a);
    const v=document.createElement('span'); v.className='v'; v.textContent=s.verdict+', '+s.status; li.appendChild(v);
    ul.appendChild(li);}
});
</script></body></html>
"""


def _sse(notice: Notice) -> str:
    return f"id: {notice.seq}\ndata: {notice.data}\n\n"


def create_app(
    store: Store,
    *,
    engine_factory: Optional[Callable[[], Any]] = None,
    web_dir: Optional[Path] = None,
    ping_seconds: float = 15.0,
) -> FastAPI:
    app = FastAPI(title="prtrail", version=__version__, docs_url="/api/docs", openapi_url="/api/openapi.json")
    app.state.store = store
    app.state.engine_factory = engine_factory
    static_root = Path(web_dir) if web_dir else default_web_dir()

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://localhost:5173", "http://127.0.0.1:5173",
                       "http://localhost:4173", "http://127.0.0.1:4173"],
        allow_origin_regex=r"http://(localhost|127\.0\.0\.1)(:\d+)?",
        allow_methods=["*"],
        allow_headers=["*"],
    )

    def _state(sid: str) -> dict:
        try:
            return store.get_state(sid)
        except SessionNotFound:
            raise HTTPException(404, f"No session {sid}")

    @app.get("/api/health")
    def health() -> dict:
        return {"ok": True, "version": __version__}

    @app.get("/api/sessions")
    def sessions() -> list[dict]:
        return store.list_sessions()

    @app.get("/api/sessions/{sid}")
    def session(sid: str) -> dict:
        state = _state(sid)
        state["_meta"] = store.get_meta(sid)
        return state

    @app.delete("/api/sessions/{sid}")
    def delete_session(sid: str) -> dict:
        if not store.delete(sid):
            raise HTTPException(404, f"No session {sid}")
        return {"ok": True}

    @app.get("/api/sessions/{sid}/events")
    async def events(sid: str, request: Request, after: Optional[int] = None, once: int = 0):
        if not store.exists(sid):
            raise HTTPException(404, f"No session {sid}")
        if after is None:
            last_id = request.headers.get("last-event-id", "")
            after = int(last_id) if last_id.isdigit() else 0

        async def gen():
            listener = store.subscribe(sid)
            try:
                yield "retry: 3000\n\n"
                backlog = await run_in_threadpool(store.history_after, sid, after)
                last = after
                done_sent = False
                for n in backlog:
                    yield _sse(n)
                    last = n.seq
                finished = backlog[-1].finished if backlog else is_finished(store.get_state(sid))
                if finished:
                    yield f"event: done\ndata: {json.dumps({'seq': last})}\n\n"
                    done_sent = True
                if once:
                    return
                while not store.shutting_down:
                    if await request.is_disconnected():
                        break
                    try:
                        n = await asyncio.wait_for(listener.queue.get(), timeout=ping_seconds)
                    except asyncio.TimeoutError:
                        yield ": ping\n\n"
                        continue
                    if n is None:
                        break
                    if n.seq <= last:
                        continue
                    yield _sse(n)
                    last = n.seq
                    if n.finished and not done_sent:
                        yield f"event: done\ndata: {json.dumps({'seq': last})}\n\n"
                        done_sent = True
                    elif not n.finished:
                        done_sent = False
            finally:
                store.unsubscribe(sid, listener)

        return StreamingResponse(
            gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"},
        )

    @app.post("/api/sessions/{sid}/position")
    def position(sid: str, body: PositionBody) -> dict:
        try:
            store.set_position(sid, body.step)
        except SessionNotFound:
            raise HTTPException(404, f"No session {sid}")
        return {"ok": True, "position": body.step}

    @app.post("/api/sessions/{sid}/questions/{qid}")
    def answer_question(sid: str, qid: str, body: AnswerBody) -> dict:
        _state(sid)
        return apply_answer(store, sid, qid, body, engine_factory)

    @app.post("/api/sessions/{sid}/findings/{fid}/rebut")
    def rebut(sid: str, fid: str, body: RebutBody) -> dict:
        state = _state(sid)
        f = find_finding(state, fid)
        if f is None:
            raise HTTPException(404, f"No finding {fid} in {sid}")
        reason = body.reason.strip()
        if not reason:
            raise HTTPException(422, "Say why you disagree, so a fresh check can test it.")
        em = store.emitter(sid)
        em.emit("upsert", "findings", {"id": f["id"], "status": "disputed", "disputed_reason": reason},
                f"You disputed finding {f.get('n', '')}: {f.get('title', '')}")
        hooks = _hooks(engine_factory)
        live = store.source(sid) == "live"
        rechecking = False
        if live and hooks is not None and getattr(hooks, "rebut", None) is not None:
            fresh = store.get_state(sid)

            def work() -> None:
                try:
                    engine_rebut(hooks, fresh, f["id"], reason, store.emitter(sid))
                    _emit_verdict(store, sid, f"Fresh check of finding {f.get('n', '')} after your rebut.",
                                  before=fresh)
                except Exception as exc:  # keep the server alive, say what happened
                    _narrate(store, sid, f"The fresh check of finding {f.get('n', '')} failed: {exc}", kind="warning")

            threading.Thread(target=work, daemon=True, name=f"prtrail-rebut-{sid}").start()
            rechecking = True
            _narrate(store, sid, f"You disputed finding {f.get('n', '')}: \"{reason}\". A fresh check is running "
                                 "with a model that has not seen the first verdict.")
        else:
            _narrate(store, sid, f"You disputed finding {f.get('n', '')}: \"{reason}\". It stays counted in the "
                                 "verdict until a fresh check runs, because a rebut on its own is not proof.")
        return {"ok": True, "status": "disputed", "rechecking": rechecking, "seq": store.last_seq(sid)}

    resuming: set[str] = set()
    resume_lock = threading.Lock()

    @app.post("/api/sessions/{sid}/resume")
    def resume(sid: str, body: Optional[ResumeBody] = None) -> dict:
        """Continue a paused review in this server process, with the same model, backend and effort."""
        state = _state(sid)
        budget = body.budget if body is not None else None
        if store.source(sid) != "live":
            raise HTTPException(409, "This is a replayed sample, not a review prtrail ran, so there is nothing to resume.")
        hooks = _hooks(engine_factory)
        if hooks is None or getattr(hooks, "resume", None) is None:
            raise HTTPException(409, f"Resuming needs a model, and this prtrail has none: set ANTHROPIC_API_KEY or "
                                     f"sign in to Claude Code, or run `prtrail resume {sid}` in a terminal.")
        check = getattr(hooks, "resume_check", None)
        problem = check(state, budget) if check is not None else None
        if problem:
            raise HTTPException(409, problem)
        previous = None
        if state.get("previous_session"):
            if not store.exists(state["previous_session"]):
                raise HTTPException(409, f"This re-review builds on {state['previous_session']}, which was removed; "
                                         f"start a fresh review with `prtrail review --full`.")
            previous = store.get_state(state["previous_session"])
        with resume_lock:
            if sid in resuming:
                raise HTTPException(409, "This review is already resuming.")
            resuming.add(sid)
        em = store.emitter(sid)
        manifest = {**((state.get("run") or {}).get("manifest") or {}), "pid": os.getpid()}
        em.emit("merge", "run", {"status": "running", "phase": "queued", "message": "Resuming", "manifest": manifest},
                "Resuming")

        def work() -> None:
            try:
                hooks.resume(state, em, previous_state=previous, budget_usd=budget)
            except Exception as exc:  # keep the server alive, say what happened
                run = store.get_state(sid).get("run") or {}
                if run.get("status") in ("running", "queued"):
                    em.emit("merge", "run", {"status": "failed", "phase": "failed", "stopped": "failed",
                                             "message": f"Resuming failed: {exc}. Progress is saved."}, "Resume failed")
            finally:
                with resume_lock:
                    resuming.discard(sid)

        threading.Thread(target=work, daemon=True, name=f"prtrail-resume-{sid}").start()
        return {"ok": True, "status": "running", "seq": store.last_seq(sid)}

    @app.post("/api/sessions/{sid}/findings/{fid}/feedback")
    def feedback(sid: str, fid: str, body: FeedbackBody) -> dict:
        _state(sid)
        try:
            result = set_feedback(store, sid, fid, body.label, body.note)
        except FeedbackError as exc:
            code = 404 if str(exc).startswith("No finding") else 422
            raise HTTPException(code, str(exc))
        from .feedback import remember_tradeoff

        state = store.get_state(sid)
        try:
            saved = remember_tradeoff(state, result["finding_id"], _live_repo_dir(store, sid, state), sid)
        except (OSError, ValueError):
            saved = None
        return {"ok": True, **result, "tradeoff_saved": saved, "seq": store.last_seq(sid)}

    @app.get("/api/stats")
    def stats(repo: str = "", since: str = "", demos: int = 0) -> dict:
        try:
            return compute_stats(store, repo=repo or None, since=since or None, include_replays=bool(demos))
        except ValueError as exc:
            raise HTTPException(422, str(exc))

    @app.post("/api/sessions/{sid}/teach")
    def teach(sid: str, body: TeachBody) -> dict:
        state = _state(sid)
        text = body.rule.strip()
        if not text:
            raise HTTPException(422, "The rule is empty.")
        from .engine.learnings import add_rule, learnings_path

        pr = state.get("pr") or {}
        repo_dir = _live_repo_dir(store, sid, state)
        if repo_dir and body.scope != "user":
            rule = add_rule(text, scope="repo", path=learnings_path("repo", repo_dir), source=sid)
        else:
            rule = add_rule(text, scope="user", repo=pr.get("repo", ""), path=learnings_path("user"), source=sid)
        _narrate(store, sid, f"Saved a Teach rule: \"{text}\". Next reviews of {pr.get('repo', 'this repo')} "
                             "will follow it.", phase="teach")
        return {"ok": True, "rule": rule}

    @app.get("/api/sessions/{sid}/brief")
    def brief(sid: str, findings: str = "", format: str = "md", agent: str = "any", demoted: int = 0):
        state = _state(sid)
        sel = [s for s in findings.split(",") if s.strip()] if findings else None
        text = build_brief(state, sel, fmt=format, agent=agent, include_demoted=bool(demoted),
                           rules=repo_rules(state))
        if format == "json":
            return Response(text, media_type="application/json")
        return PlainTextResponse(text)

    @app.post("/api/sessions/{sid}/ask")
    async def ask(sid: str, body: AskBody) -> dict:
        state = _state(sid)
        q = body.question.strip()
        if not q:
            raise HTTPException(422, "Ask a question.")
        if store.source(sid) == "live":
            hooks = _hooks(engine_factory)
            if hooks is not None and getattr(hooks, "ask", None) is not None:
                try:
                    result = await run_in_threadpool(engine_ask, hooks, state, q, body.step_id)
                    if result:
                        return {"answer": result.get("answer", ""), "model": result.get("model", ""),
                                "usd": float(result.get("usd", 0.0) or 0.0)}
                except Exception as exc:
                    text = answer_from_state(state, q, body.step_id)
                    return {"answer": f"The model call failed ({exc}).\n\n{text}", "model": "none", "usd": 0.0}
        return {"answer": answer_from_state(state, q, body.step_id), "model": "none (stored review)", "usd": 0.0}

    def _rerun_plan(sid: str, model: Optional[str], effort: Optional[str], backend: Optional[str],
                    budget: Optional[float]) -> dict:
        from .config import load_config
        from .engine.backends import normalize_backend
        from .engine.pricing import ALIASES, EFFORTS
        from .engine.pricing import CODEX_DEEP_MODEL, CODEX_DEFAULT_MODEL, OPENAI_MODELS
        from .engine.rerun import (RerunError, backend_problem, check_can_rerun, default_second_model, rerun_estimate,
                                   second_opinion_backends, second_opinion_hint)
        from .engine.pipeline import session_backend

        state = _state(sid)
        run = state.get("run") or {}
        try:
            backend = normalize_backend(backend) or session_backend(state)[0]
        except ValueError as exc:
            raise HTTPException(422, str(exc))
        if effort and effort not in EFFORTS:
            raise HTTPException(422, f"Effort must be one of {', '.join(EFFORTS)}.")
        if budget is None:
            budget = float(load_config().get("budget_usd", 5.0))
        problem = None
        try:
            check_can_rerun(state, store.source(sid))
        except RerunError as exc:
            problem = str(exc)
        if problem is None:
            hooks = _hooks(engine_factory)
            if hooks is None or getattr(hooks, "rerun", None) is None:
                problem = ("No model is available to this server; fix: set ANTHROPIC_API_KEY or sign in to Claude Code, "
                           "then reopen with `prtrail open`.")
            else:
                problem = getattr(hooks, "backend_problem", backend_problem)(backend)
        claude_models = [m for m in dict.fromkeys(ALIASES.values()) if m not in OPENAI_MODELS]
        codex_models = list(dict.fromkeys([CODEX_DEFAULT_MODEL, CODEX_DEEP_MODEL, *OPENAI_MODELS]))
        if model and backend == "codex" and model not in codex_models and not model.startswith("gpt"):
            model = None  # a Claude model left in the form when the user switched to Codex
        if model and backend != "codex" and model in OPENAI_MODELS:
            model = None
        est = rerun_estimate(state, model=model, effort=effort, backend=backend, budget_usd=budget)
        return {"estimate": {k: v for k, v in est.items() if k != "record"}, "record": est.get("record", {}),
                "can_run": problem is None, "problem": problem,
                "defaults": {"model": default_second_model(state), "effort": run.get("effort") or "medium",
                             "backend": session_backend(state)[0], "budget_usd": budget},
                "run_a": {"model": run.get("model", ""), "effort": run.get("effort", ""),
                          "backend": session_backend(state)[0]},
                "models": claude_models if backend != "codex" else codex_models,
                "models_by_backend": {"api": claude_models, "claude-code": claude_models, "codex": codex_models},
                "default_model_by_backend": {b: default_second_model(state, b) for b in ("api", "claude-code", "codex")},
                "efforts": list(EFFORTS), "backends": second_opinion_backends(state),
                "hint": second_opinion_hint(state) if backend != "codex" else ""}

    @app.get("/api/sessions/{sid}/rerun")
    def rerun_estimate_route(sid: str, model: str = "", effort: str = "", backend: str = "",
                             budget: Optional[float] = None) -> dict:
        plan = _rerun_plan(sid, model or None, effort or None, backend or None, budget)
        plan.pop("record", None)
        return plan

    @app.post("/api/sessions/{sid}/rerun")
    def rerun_start(sid: str, body: RerunBody) -> dict:
        plan = _rerun_plan(sid, body.model, body.effort, body.backend, body.budget_usd)
        if not plan["can_run"]:
            raise HTTPException(409, plan["problem"])
        est = dict(plan["estimate"], record=plan["record"])
        hooks = _hooks(engine_factory)
        args = dict(model=est["model"], effort=est["effort"], backend=est["backend"],
                    budget_usd=float(plan["defaults"]["budget_usd"]), estimate=est)

        def work() -> None:
            try:
                hooks.rerun(store, sid, **args)
            except Exception as exc:  # run_rerun already marked the comparison failed; keep the server alive
                _narrate(store, sid, f"The second opinion stopped: {exc}", phase="done", kind="warning")

        threading.Thread(target=work, daemon=True, name=f"prtrail-rerun-{sid}").start()
        return {"ok": True, "started": True, "model": est["model"], "effort": est["effort"],
                "backend": est["backend"], "estimate": plan["estimate"]}

    @app.get("/api/sessions/{sid}/github")
    def github_preview(sid: str, findings: str = "", potential: int = 0) -> dict:
        """What a draft review would contain. Local only: no call to GitHub."""
        from .github_post import plan_post

        state = _state(sid)
        sel = [x for x in findings.split(",") if x.strip()] if findings else None
        return plan_post(state, sel, include_potential=bool(potential)).to_dict()

    @app.post("/api/sessions/{sid}/github")
    def github_post(sid: str, body: GitHubPostBody) -> dict:
        """Post the draft review with the user's own gh. Only on the user's press of Post in the preview."""
        from . import github_post as gp

        _state(sid)
        try:
            return gp.post(store, sid, body.findings or None, include_potential=body.include_potential)
        except gp.PostError as exc:
            raise HTTPException(409, str(exc))

    @app.get("/api/sessions/{sid}/export")
    def export_session(sid: str, format: str = "md", blockers: int = 0):
        state = _state(sid)
        text = export(state, format, blockers_only=bool(blockers))
        if format == "json":
            return Response(text, media_type="application/json")
        return PlainTextResponse(text, media_type="text/markdown; charset=utf-8")

    @app.api_route("/api/{rest:path}", methods=["GET", "POST", "PUT", "DELETE"])
    def api_not_found(rest: str):
        return JSONResponse({"detail": f"Unknown API path /api/{rest}"}, status_code=404)

    @app.get("/{path:path}", include_in_schema=False)
    def spa(path: str):
        root = static_root.resolve()
        if path:
            candidate = (root / path).resolve()
            try:
                candidate.relative_to(root)
            except ValueError:
                raise HTTPException(404)
            if candidate.is_file():
                return FileResponse(candidate)
        index = root / "index.html"
        if index.is_file():
            return FileResponse(index, headers={"Cache-Control": "no-cache"})
        return HTMLResponse(PLACEHOLDER_HTML)

    return app
