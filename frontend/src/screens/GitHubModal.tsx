import { useEffect, useMemo, useState } from "react";
import { api } from "../lib/api";
import type { GitHubPlan, GitHubPost, ReviewState } from "../types";
import { Icon } from "../components/Icon";
import { Modal, SevChip, useToast } from "../components/ui";
import { Md } from "../lib/md";
import { plainFix } from "../lib/format";

/**
 * Preview, then post, a GitHub draft review. Nothing reaches GitHub until the user presses Post, and the
 * review stays pending: only they see it, and they submit it on GitHub.
 */
export function GitHubModal({ state, sessionId, onClose, onPosted }: { state: ReviewState; sessionId: string; onClose: () => void; onPosted: (p: GitHubPost) => void }) {
  const [potential, setPotential] = useState(false);
  const candidates = state.findings
    .filter((f) => f.status === "confirmed" || (potential && f.status === "potential"))
    .sort((a, b) => (a.n || 99) - (b.n || 99));
  const [unpicked, setUnpicked] = useState<Set<string>>(new Set());
  const ids = useMemo(() => candidates.filter((f) => !unpicked.has(f.id)).map((f) => f.id), [candidates.map((f) => f.id).join(","), unpicked]);
  const [plan, setPlan] = useState<GitHubPlan | null>(null);
  const [loading, setLoading] = useState(true);
  const [err, setErr] = useState<string | null>(null);
  const [posting, setPosting] = useState(false);
  const toast = useToast();

  useEffect(() => {
    let alive = true;
    if (!ids.length) {
      setPlan(null);
      setLoading(false);
      return;
    }
    setLoading(true);
    const t = setTimeout(() => {
      api
        .githubPreview(sessionId, ids, potential)
        .then((p) => alive && (setPlan(p), setErr(null)))
        .catch((e: Error) => alive && setErr(e.message))
        .finally(() => alive && setLoading(false));
    }, 120);
    return () => {
      alive = false;
      clearTimeout(t);
    };
  }, [ids.join(","), potential, sessionId]);

  const toggle = (id: string) =>
    setUnpicked((p) => {
      const n = new Set(p);
      n.has(id) ? n.delete(id) : n.add(id);
      return n;
    });

  const postIt = async () => {
    if (!plan?.can_post) return;
    setPosting(true);
    setErr(null);
    try {
      const res = await api.githubPost(sessionId, plan.comments.map((c) => c.finding_id), potential);
      toast("Draft review posted. Open it on GitHub to edit and submit.");
      onPosted(res);
      onClose();
    } catch (e) {
      setErr((e as Error).message);
    } finally {
      setPosting(false);
    }
  };

  const skipped = plan?.skipped || [];
  const where = state.pr.number != null ? `${state.pr.repo}#${state.pr.number}` : state.pr.repo;
  return (
    <Modal
      title="Post to GitHub as a draft review"
      sub="A draft review is visible only to you. Open it on GitHub to edit and submit it. prtrail never submits, approves or requests changes."
      onClose={onClose}
      footer={
        <>
          <span className="muted" style={{ fontSize: 12.5 }}>
            Posts with your own GitHub CLI sign-in to {where}.
          </span>
          <button className="btn" style={{ marginLeft: "auto" }} onClick={onClose} data-autofocus>
            Cancel
          </button>
          <button className="btn primary lg" onClick={postIt} disabled={!plan?.can_post || loading || posting}>
            {posting ? <Icon name="loader" className="spin" /> : <Icon name="send" />}
            Post draft review{plan?.can_post ? ` (${plan.comments.length} comment${plan.comments.length === 1 ? "" : "s"})` : ""}
          </button>
        </>
      }
    >
      <div className="brief-grid">
        <div className="left">
          <div>
            <span className="field-l">Comments</span>
            <div className="picks">
              {candidates.length === 0 && <p className="muted" style={{ fontSize: 13 }}>No confirmed findings in this review.</p>}
              {candidates.map((f) => (
                <label key={f.id} className={`pick ${unpicked.has(f.id) ? "" : "on"}`}>
                  <input type="checkbox" checked={!unpicked.has(f.id)} onChange={() => toggle(f.id)} />
                  <span className="grow">
                    <span className="t" style={{ display: "block" }}>
                      {f.n ? `${f.n}. ` : ""}
                      {f.title}
                    </span>
                    <span className="s">
                      {f.file}
                      {f.line ? `:${f.line}` : ", no line"}
                      {f.status === "potential" ? " · potential" : ""}
                    </span>
                  </span>
                  <SevChip sev={f.severity} />
                </label>
              ))}
              <label className={`pick ${potential ? "on" : ""}`}>
                <input type="checkbox" checked={potential} onChange={(e) => setPotential(e.target.checked)} />
                <span className="grow">
                  <span className="t" style={{ display: "block" }}>Include potential findings</span>
                  <span className="s" style={{ fontFamily: "var(--font-ui)" }}>off by default, only confirmed findings are posted</span>
                </span>
              </label>
            </div>
          </div>
          <p className="muted" style={{ fontSize: 12.5 }}>
            Each comment sits on the finding's line in the reviewed commit. From the terminal: <code className="inline">prtrail post {state.pr.number ?? sessionId}</code>
          </p>
        </div>
        <div className="right">
          <div className="code-h" style={{ borderBottom: "1px solid var(--border)" }}>
            <Icon name="file" className="muted" />
            <span className="path">exactly what will be posted</span>
            <span className="aside">{loading ? "updating…" : plan?.head_sha ? `head ${plan.head_sha.slice(0, 7)}` : ""}</span>
          </div>
          {err && <div className="banner" role="alert" style={{ margin: "14px 18px 0" }}><Icon name="finding" /><span className="grow"><Md text={plainFix(err)} /></span></div>}
          {!ids.length ? (
            <div className="empty">Pick at least one finding.</div>
          ) : plan && !plan.can_post && plan.problem ? (
            <div className="empty"><Md text={plainFix(plan.problem)} /></div>
          ) : plan ? (
            <div className="brief-pre" tabIndex={0} aria-label="Draft review preview" style={{ opacity: loading ? 0.6 : 1 }}>
              {plan.previous.map((p) => (
                <p key={p.at} className="muted" style={{ margin: "0 0 12px", fontFamily: "var(--font-ui)" }}>
                  A draft review was already posted from this review on {p.at.slice(0, 10)}. Posting again adds the comments again.
                </p>
              ))}
              <b>Summary</b>
              {"\n" + plan.body + "\n\n"}
              {plan.comments.map((c) => (
                <span key={c.finding_id}>
                  <b>
                    {c.path}:{c.line}
                  </b>
                  {"\n" + c.body + "\n\n"}
                </span>
              ))}
              {skipped.length > 0 && (
                <>
                  <b>Not posted</b>
                  {"\n" + skipped.map((s) => `${s.n ? s.n + ". " : ""}${s.title || s.finding_id}: ${s.reason}`).join("\n")}
                </>
              )}
              {!plan.diff_checked && plan.comments.length > 0 && (
                <p className="muted" style={{ marginTop: 12, fontFamily: "var(--font-ui)" }}>
                  The repo is not on this machine, so the lines were not checked against the diff. GitHub refuses the whole draft if one is outside it.
                </p>
              )}
            </div>
          ) : (
            <div className="empty">Building the preview…</div>
          )}
        </div>
      </div>
    </Modal>
  );
}
