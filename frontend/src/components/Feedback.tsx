import { useEffect, useState } from "react";
import { api } from "../lib/api";
import type { Finding, FeedbackLabel } from "../types";
import { TextDialog } from "./TextDialog";
import { useToast } from "./ui";

const LABELS: { id: FeedbackLabel; text: string; title: string }[] = [
  { id: "useful", text: "Useful", title: "Worth acting on" },
  { id: "not-useful", text: "Not useful", title: "Wrong, or not worth your time" },
  { id: "trade-off", text: "Intended trade-off", title: "Real, but done on purpose" },
  { id: "nit", text: "Nit", title: "True but too small to matter" },
];

/** A starting point for a Teach rule. Only a draft for the Teach box: nothing is saved until the user saves it. */
export function teachDraft(f: Finding): string {
  const title = (f.title || "this pattern").trim().replace(/\.$/, "");
  const note = (f.feedback?.note || "").trim();
  return `Don't flag "${title}"${f.file ? ` in ${f.file}` : ""}${note ? `: ${note}` : ""}.`;
}

/**
 * Four quiet buttons for the user's feedback on one finding. Feedback is a measurement signal for
 * `prtrail stats`: it never changes the verdict (Rebut does that). Clicking the chosen label again clears it.
 */
export function FeedbackRow({ finding, sessionId, className = "" }: { finding: Finding; sessionId: string; className?: string }) {
  const fb = finding.feedback || null;
  const [busy, setBusy] = useState(false);
  const [noteOpen, setNoteOpen] = useState(false);
  const [note, setNote] = useState(fb?.note || "");
  const [teach, setTeach] = useState(false);
  const toast = useToast();

  useEffect(() => {
    if (!noteOpen) setNote(fb?.note || "");
  }, [fb?.note, noteOpen]);

  const send = async (label: FeedbackLabel | null, text: string) => {
    setBusy(true);
    try {
      await api.feedback(sessionId, finding.id, label, text);
    } catch (e) {
      toast(`Couldn't save feedback: ${(e as Error).message}`, true);
    } finally {
      setBusy(false);
    }
  };

  const pick = (label: FeedbackLabel) => {
    if (fb?.label === label) {
      setNoteOpen(false);
      void send(null, "");
    } else {
      void send(label, fb?.note || "");
    }
  };

  const teachable = fb && (fb.label === "trade-off" || fb.label === "not-useful");
  return (
    <div className={`fb-row ${className}`} role="group" aria-label={`Your feedback on finding ${finding.n || finding.id}`}>
      <span className="fb-q">Your take</span>
      {LABELS.map((l) => (
        <button
          key={l.id}
          type="button"
          className={`fb-btn${fb?.label === l.id ? " on" : ""}`}
          aria-pressed={fb?.label === l.id}
          title={fb?.label === l.id ? "Click again to clear" : l.title}
          disabled={busy}
          onClick={() => pick(l.id)}
        >
          {l.text}
        </button>
      ))}
      {fb && !noteOpen && (
        <button type="button" className="fb-link" onClick={() => setNoteOpen(true)}>
          {fb.note ? "Edit note" : "Add note"}
        </button>
      )}
      {teachable && (
        <button type="button" className="fb-link" onClick={() => setTeach(true)}>
          Teach this as a repo rule
        </button>
      )}
      {fb?.note && !noteOpen && <span className="fb-note">“{fb.note}”</span>}
      {noteOpen && fb && (
        <form
          className="fb-note-form"
          onSubmit={(e) => {
            e.preventDefault();
            void send(fb.label, note.trim()).then(() => setNoteOpen(false));
          }}
        >
          <input
            autoFocus
            value={note}
            maxLength={500}
            placeholder="Optional, a few words on why"
            aria-label="Note for your feedback"
            onChange={(e) => setNote(e.target.value)}
            onKeyDown={(e) => e.key === "Escape" && setNoteOpen(false)}
          />
          <button className="btn sm" type="submit" disabled={busy}>
            Save
          </button>
          <button className="btn sm ghost" type="button" onClick={() => setNoteOpen(false)}>
            Cancel
          </button>
        </form>
      )}
      {teach && (
        <TextDialog
          title="Teach a convention"
          sub={`From: ${finding.title}`}
          label="The rule, in your words"
          placeholder="For example: workers in this repo are idempotent through the job_runs table"
          hint="A draft from this finding. Edit it, then save it to .prtrail/learnings.toml for this repo. Future reviews read it before judging."
          action="Save rule"
          initial={teachDraft(finding)}
          onClose={() => setTeach(false)}
          onSubmit={(text) => api.teach(sessionId, text)}
          done="Rule saved for this repo."
        />
      )}
    </div>
  );
}
