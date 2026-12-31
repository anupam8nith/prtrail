import { useEffect, useMemo, useState } from "react";
import { api, type BriefParams } from "../lib/api";
import { copyText } from "../lib/clipboard";
import { plainFix } from "../lib/format";
import type { ReviewState } from "../types";
import { Icon } from "../components/Icon";
import { Modal, SevChip, useToast } from "../components/ui";
import { demotedSummary } from "../lib/demoted";

const AGENTS: { id: BriefParams["agent"]; label: string }[] = [
  { id: "any", label: "Any agent" },
  { id: "claude-code", label: "Claude Code" },
  { id: "codex", label: "Codex" },
  { id: "cursor", label: "Cursor" },
];

export function BriefModal({ state, sessionId, initial, onClose }: { state: ReviewState; sessionId: string; initial: string[]; onClose: () => void }) {
  const shown = state.findings.filter((f) => f.status !== "demoted");
  const demoted = state.findings.filter((f) => f.status === "demoted");
  const [picked, setPicked] = useState<Set<string>>(() => new Set(initial));
  const [withDemoted, setWithDemoted] = useState(initial.some((id) => demoted.some((d) => d.id === id)));
  const [format, setFormat] = useState<BriefParams["format"]>("md");
  const [agent, setAgent] = useState<BriefParams["agent"]>("any");
  const [text, setText] = useState("");
  const [loading, setLoading] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const toast = useToast();

  const ids = useMemo(
    () => state.findings.filter((f) => picked.has(f.id) && (withDemoted || f.status !== "demoted")).map((f) => f.id),
    [picked, withDemoted, state.findings],
  );

  useEffect(() => {
    if (!ids.length) {
      setText("");
      return;
    }
    let alive = true;
    setLoading(true);
    const t = setTimeout(() => {
      api
        .brief(sessionId, { findings: ids, format, agent, demoted: withDemoted })
        .then((b) => alive && (setText(b), setErr(null)))
        .catch((e: Error) => alive && setErr(e.message))
        .finally(() => alive && setLoading(false));
    }, 120);
    return () => {
      alive = false;
      clearTimeout(t);
    };
  }, [ids.join(","), format, agent, withDemoted, sessionId]);

  const toggle = (id: string) =>
    setPicked((p) => {
      const n = new Set(p);
      n.has(id) ? n.delete(id) : n.add(id);
      return n;
    });

  const copy = async () => {
    const ok = await copyText(text);
    toast(ok ? `Fix brief copied (${ids.length} finding${ids.length === 1 ? "" : "s"}). Paste it into your agent.` : "Couldn't copy. Select the text and copy it by hand.", !ok);
    if (ok) onClose();
  };

  return (
    <Modal
      title="Copy a fix brief for your AI agent"
      sub="It tells the agent to verify each finding and learn why the code was written this way, then wait for your yes before editing."
      onClose={onClose}
      footer={
        <>
          <span className="muted" style={{ fontSize: 12.5 }}>
            Built from the review's stored evidence. Nothing runs until you paste it.
          </span>
          <button className="btn" style={{ marginLeft: "auto" }} onClick={onClose}>
            Cancel
          </button>
          <button className="btn primary lg" onClick={copy} disabled={!text || loading} data-autofocus>
            <Icon name="copy" />
            Copy fix brief ({ids.length} finding{ids.length === 1 ? "" : "s"})
          </button>
        </>
      }
    >
      <div className="brief-grid">
        <div className="left">
          <div>
            <span className="field-l">Include</span>
            <div className="picks">
              {shown.map((f) => (
                <label key={f.id} className={`pick ${picked.has(f.id) ? "on" : ""}`}>
                  <input type="checkbox" checked={picked.has(f.id)} onChange={() => toggle(f.id)} />
                  <span className="grow">
                    <span className="t" style={{ display: "block" }}>
                      {f.n ? `${f.n}. ` : ""}
                      {f.title}
                    </span>
                    <span className="s">
                      {f.file}
                      {f.line ? `:${f.line}` : ""}
                    </span>
                  </span>
                  <SevChip sev={f.severity} />
                </label>
              ))}
              {demoted.length > 0 && (
                <label className={`pick ${withDemoted ? "on" : "off"}`}>
                  <input type="checkbox" checked={withDemoted} onChange={(e) => {
                    setWithDemoted(e.target.checked);
                    if (e.target.checked) setPicked((p) => new Set([...p, ...demoted.map((d) => d.id)]));
                  }} />
                  <span className="grow">
                    <span className="t" style={{ display: "block" }}>Demoted findings ({demoted.length})</span>
                    <span className="s" style={{ fontFamily: "var(--font-ui)" }}>off by default: {demotedSummary(demoted)}</span>
                  </span>
                </label>
              )}
            </div>
          </div>
          <div>
            <span className="field-l">Format</span>
            <div className="seg-ctl grid2" role="group" aria-label="Format">
              <button aria-pressed={format === "md"} onClick={() => setFormat("md")}>Markdown prompt</button>
              <button aria-pressed={format === "json"} onClick={() => setFormat("json")}>JSON</button>
            </div>
          </div>
          <div>
            <span className="field-l">Agent</span>
            <div className="seg-ctl grid2" role="group" aria-label="Agent">
              {AGENTS.map((a) => (
                <button key={a.id} aria-pressed={agent === a.id} onClick={() => setAgent(a.id)}>
                  {a.label}
                </button>
              ))}
            </div>
          </div>
          <p className="muted" style={{ fontSize: 12.5 }}>
            From the terminal: <code className="inline">prtrail brief {state.pr.number ?? sessionId}</code>
          </p>
        </div>
        <div className="right">
          <div className="code-h" style={{ borderBottom: "1px solid var(--border)" }}>
            <Icon name="file" className="muted" />
            <span className="path">preview</span>
            <span className="aside">{loading ? "updating…" : text ? `${text.split("\n").length} lines` : ""}</span>
          </div>
          <div className="brief-flow" aria-label="What your agent is asked to do">
            <span className="muted">Agent will</span>
            <span className="bf">1 Verify each finding</span>
            <Icon name="right" />
            <span className="bf">2 Learn why it was built so</span>
            <Icon name="right" />
            <span className="bf">3 Report back</span>
            <Icon name="right" />
            <span className="bf strong">4 Wait for your yes</span>
          </div>
          {err ? (
            <div className="empty">Couldn't build the brief: {plainFix(err)}</div>
          ) : ids.length === 0 ? (
            <div className="empty">Pick at least one finding.</div>
          ) : (
            <pre className="brief-pre" aria-label="Fix brief preview" tabIndex={0} style={{ opacity: loading ? 0.6 : 1 }}>
              {text}
            </pre>
          )}
        </div>
      </div>
    </Modal>
  );
}
