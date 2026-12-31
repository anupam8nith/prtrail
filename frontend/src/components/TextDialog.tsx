import { useState } from "react";
import { Modal, useToast } from "./ui";

/** A small modal with one text box, used by Rebut and Teach. */
export function TextDialog(p: {
  title: string;
  sub?: string;
  label: string;
  placeholder: string;
  hint: string;
  action: string;
  done: string;
  onClose: () => void;
  onSubmit: (text: string) => Promise<void>;
  /** starting text the user can edit before saving */
  initial?: string;
}) {
  const [text, setText] = useState(p.initial || "");
  const [busy, setBusy] = useState(false);
  const toast = useToast();
  const submit = async () => {
    if (!text.trim()) return;
    setBusy(true);
    try {
      await p.onSubmit(text.trim());
      toast(p.done);
      p.onClose();
    } catch (e) {
      toast(`Failed: ${(e as Error).message}`, true);
      setBusy(false);
    }
  };
  return (
    <Modal
      title={p.title}
      sub={p.sub}
      onClose={p.onClose}
      narrow
      footer={
        <>
          <span className="muted" style={{ fontSize: 12 }}>
            <kbd className="kbd">Ctrl</kbd> <kbd className="kbd">Enter</kbd> to send
          </span>
          <button className="btn" style={{ marginLeft: "auto" }} onClick={p.onClose}>
            Cancel
          </button>
          <button className="btn primary" onClick={submit} disabled={!text.trim() || busy}>
            {p.action}
          </button>
        </>
      }
    >
      <div className="modal-b field">
        <label className="field-l" htmlFor="dlg-text">
          {p.label}
        </label>
        <textarea
          id="dlg-text"
          rows={4}
          value={text}
          placeholder={p.placeholder}
          onChange={(e) => setText(e.target.value)}
          onKeyDown={(e) => (e.ctrlKey || e.metaKey) && e.key === "Enter" && submit()}
          style={{ marginTop: 0 }}
        />
        <p className="muted" style={{ fontSize: 12.5, marginTop: 8 }}>
          {p.hint}
        </p>
      </div>
    </Modal>
  );
}
