import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { api, isMock } from "../lib/api";
import { useSession } from "../lib/useSession";
import { go, href, type Tab } from "../lib/route";
import { pct, phaseActivity, plainFix, usd } from "../lib/format";
import { isScripted } from "../lib/normalize";
import type { Theme } from "../lib/theme";
import type { Finding, ReviewState, Step } from "../types";
import { BrandMark, Icon } from "../components/Icon";
import { Kbd, Modal, VerdictChip } from "../components/ui";
import { ThemeButton } from "./Sessions";
import { Guided } from "./Guided";
import { FindingsTab } from "./Findings";
import { VerdictTab } from "./VerdictTab";
import { LiveTab } from "./Live";
import { CostTab } from "./Cost";
import { BriefModal } from "./BriefModal";
import { CompareTab } from "./Compare";

export interface Revisit {
  stepId: string;
  findingId: string;
}

export function sortedSteps(s: ReviewState): Step[] {
  return [...s.steps].sort((a, b) => a.index - b.index);
}

export const shownFindings = (s: ReviewState) => s.findings.filter((f) => f.status !== "demoted");

const TABS: { id: Tab; label: string; long?: string; icon: string; key: string }[] = [
  { id: "guided", label: "Guided", long: " review", icon: "play", key: "1" },
  { id: "findings", label: "Findings", icon: "finding", key: "2" },
  { id: "verdict", label: "Verdict", long: " and coverage", icon: "scale", key: "3" },
  { id: "live", label: "Live", icon: "activity", key: "4" },
  { id: "cost", label: "Cost", icon: "coin", key: "5" },
  { id: "compare", label: "Compare", icon: "columns", key: "6" },
];

const isTyping = (e: KeyboardEvent) => {
  const t = e.target as HTMLElement | null;
  return !!t && (t.tagName === "INPUT" || t.tagName === "TEXTAREA" || t.tagName === "SELECT" || t.isContentEditable);
};

export function SessionScreen({ id, tab, theme, toggleTheme }: { id: string; tab: Tab; theme: Theme; toggleTheme: () => void }) {
  const { state, error, connected, initialPosition, verdictTrail, refresh } = useSession(id);
  const [position, setPosition] = useState<number | null>(null);
  const [briefFor, setBriefFor] = useState<string[] | null>(null);
  const [help, setHelp] = useState(false);
  const [revisit, setRevisit] = useState<Revisit[]>([]);
  const [bannerFor, setBannerFor] = useState<Revisit[]>([]);
  const known = useRef<Set<string> | null>(null);
  const lastVerdict = useRef<{ label: string; provisional: boolean; impl: number | null; simp: number | null } | null>(null);
  const [verdictFlash, setVerdictFlash] = useState<{ key: number; title: string; detail: string } | null>(null);
  const posRef = useRef(0);
  const saveTimer = useRef<number | undefined>(undefined);

  useEffect(() => {
    if (initialPosition != null && position == null) setPosition(initialPosition);
  }, [initialPosition, position]);

  const steps = useMemo(() => (state ? sortedSteps(state) : []), [state]);
  const pos = Math.min(position ?? 0, steps.length);
  posRef.current = pos;

  useEffect(() => {
    if (state) document.title = `${state.pr.repo}${state.pr.number != null ? " #" + state.pr.number : ""} · ${state.pr.title} · prtrail`;
  }, [state?.pr.title, state?.pr.repo, state?.pr.number]);

  // A new finding on a step the reader already passed gets a banner and joins the Revisit list.
  useEffect(() => {
    if (!state) return;
    const ids = state.findings.filter((f) => f.status !== "demoted").map((f) => f.id);
    if (known.current === null) {
      known.current = new Set(ids);
      return;
    }
    const fresh: Revisit[] = [];
    for (const f of state.findings) {
      if (f.status === "demoted" || known.current.has(f.id)) continue;
      known.current.add(f.id);
      const st = steps.find((s) => s.id === f.step_id);
      const stepPos = st ? steps.indexOf(st) + 1 : 0;
      if (st && stepPos < posRef.current) fresh.push({ stepId: st.id, findingId: f.id });
    }
    if (fresh.length) {
      setRevisit((r) => [...r, ...fresh.filter((x) => !r.some((y) => y.findingId === x.findingId))]);
      setBannerFor((b) => [...b, ...fresh]);
    }
  }, [state, steps]);

  // When the verdict or a score changes while the reader is here (for example after answering a
  // question), say what changed and highlight it briefly instead of switching silently.
  useEffect(() => {
    if (!state) return;
    const now = {
      label: state.verdict.label,
      provisional: state.verdict.provisional,
      impl: state.scores.implementation.value,
      simp: state.scores.simplicity.value,
    };
    const prev = lastVerdict.current;
    lastVerdict.current = now;
    if (!prev || prev.label === "Pending" || now.label === "Pending") return;
    const parts: string[] = [];
    let title = "";
    if (prev.label !== now.label) title = `Verdict changed: ${prev.label} to ${now.label}`;
    else if (prev.provisional && !now.provisional) title = `Verdict is now final: ${now.label}`;
    else if (!prev.provisional && now.provisional) title = `Verdict is provisional again: ${now.label}`;
    if (prev.impl != null && now.impl != null && prev.impl !== now.impl) parts.push(`Implementation ${prev.impl} to ${now.impl}`);
    if (prev.simp != null && now.simp != null && prev.simp !== now.simp) parts.push(`Simplicity ${prev.simp} to ${now.simp}`);
    if (!title && !parts.length) return;
    if (!title) title = "Scores updated";
    const detail = [prev.label !== now.label && state.verdict.change_reason ? state.verdict.change_reason : prev.provisional && !now.provisional ? "Your answer was included, so it no longer waits on a question." : "", parts.join(" · ")]
      .filter(Boolean)
      .join(" ");
    setVerdictFlash({ key: Date.now(), title, detail });
  }, [state]);

  useEffect(() => {
    if (!verdictFlash) return;
    const t = window.setTimeout(() => setVerdictFlash(null), 7000);
    return () => clearTimeout(t);
  }, [verdictFlash]);

  const moveTo = useCallback(
    (p: number) => {
      const next = Math.max(0, Math.min(p, steps.length));
      setPosition(next);
      window.scrollTo({ top: 0 });
      const st = steps[next - 1];
      if (st) {
        setRevisit((r) => r.filter((x) => x.stepId !== st.id));
        setBannerFor((b) => b.filter((x) => x.stepId !== st.id));
      }
      clearTimeout(saveTimer.current);
      saveTimer.current = window.setTimeout(() => api.savePosition(id, next).catch(() => {}), 300);
    },
    [id, steps],
  );

  const goStep = useCallback(
    (stepId: string) => {
      const i = steps.findIndex((s) => s.id === stepId);
      if (i >= 0) {
        if (tab !== "guided") go({ name: "session", id, tab: "guided" });
        moveTo(i + 1);
      }
    },
    [steps, moveTo, tab, id],
  );

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (isTyping(e) || e.metaKey || e.ctrlKey || e.altKey) return;
      if (document.querySelector(".overlay")) return;
      if (e.key === "?") {
        e.preventDefault();
        setHelp((h) => !h);
        return;
      }
      const t = TABS.find((x) => x.key === e.key);
      if (t) {
        go({ name: "session", id, tab: t.id });
        return;
      }
      if (e.key === "c") {
        const ids = shownFindingIds(state);
        if (ids.length) setBriefFor(ids);
        return;
      }
      if (tab !== "guided") return;
      if (e.key === "ArrowRight" || e.key === "j") {
        e.preventDefault();
        moveTo(posRef.current + 1);
      } else if (e.key === "ArrowLeft" || e.key === "k") {
        e.preventDefault();
        moveTo(posRef.current - 1);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [tab, moveTo, id, state]);

  if (error) {
    return (
      <>
        <header className="topbar">
          <div className="topbar-row">
            <a className="brand" href={href({ name: "home" })}>
              <span className="brand-mark"><BrandMark /></span>prtrail
            </a>
          </div>
        </header>
        <main className="page" style={{ maxWidth: 720 }}>
          <div className="card">
            <div className="empty">
              <h3>This review couldn't be opened</h3>
              <p>{error}</p>
              <p style={{ marginTop: 16 }}>
                <a className="btn" href={href({ name: "home" })}>Back to all reviews</a>
              </p>
            </div>
          </div>
        </main>
      </>
    );
  }

  if (!state) {
    return (
      <>
        <header className="topbar">
          <div className="topbar-row">
            <a className="brand" href={href({ name: "home" })}>
              <span className="brand-mark"><BrandMark /></span>prtrail
            </a>
          </div>
          <div className="strip"><div className="skeleton" style={{ height: 28, width: 420 }} /></div>
        </header>
        <main className="page">
          <div className="skeleton" style={{ height: 40, width: "50%", marginBottom: 20 }} />
          <div className="skeleton" style={{ height: 180, marginBottom: 14 }} />
          <div className="skeleton" style={{ height: 120 }} />
        </main>
      </>
    );
  }

  const findings = shownFindings(state);
  const openBrief = (ids?: string[]) => setBriefFor(ids && ids.length ? ids : shownFindingIds(state));

  return (
    <>
      <Header
        state={state}
        tab={tab}
        id={id}
        pos={pos}
        steps={steps}
        connected={connected}
        verdictTrail={verdictTrail}
        findingsCount={findings.filter((f) => f.status !== "draft").length}
        checkingCount={findings.filter((f) => f.status === "draft").length}
        onBrief={() => openBrief()}
        onHelp={() => setHelp(true)}
        flash={verdictFlash}
        onFlashClose={() => setVerdictFlash(null)}
        theme={theme}
        toggleTheme={toggleTheme}
      />
      {tab === "guided" && (
        <Guided
          state={state}
          steps={steps}
          pos={pos}
          moveTo={moveTo}
          goStep={goStep}
          revisit={revisit}
          banner={bannerFor}
          dismissBanner={() => setBannerFor([])}
          onBrief={openBrief}
          sessionId={id}
        />
      )}
      {tab === "findings" && <FindingsTab state={state} sessionId={id} goStep={goStep} onBrief={openBrief} refresh={refresh} />}
      {tab === "verdict" && <VerdictTab state={state} sessionId={id} goStep={goStep} flashKey={verdictFlash?.key} />}
      {tab === "live" && <LiveTab state={state} goStep={goStep} />}
      {tab === "cost" && <CostTab state={state} />}
      {tab === "compare" && <CompareTab state={state} sessionId={id} goStep={goStep} />}
      {briefFor && <BriefModal state={state} sessionId={id} initial={briefFor} onClose={() => setBriefFor(null)} />}
      {help && <ShortcutHelp onClose={() => setHelp(false)} />}
    </>
  );
}

function shownFindingIds(s: ReviewState | null): string[] {
  return s ? s.findings.filter((f: Finding) => f.status !== "demoted").map((f) => f.id) : [];
}

function LiveStatus({ state, pos, steps, connected }: { state: ReviewState; pos: number; steps: Step[]; connected: boolean }) {
  const r = state.run;
  const ahead = Math.max(0, steps.length - pos);
  const running = r.status === "running" || r.status === "queued";
  if (r.message) {
    // A paused or stopped review does nothing until Resume, so no pulsing dot. The Resume button
    // sits next to this, so the terminal hint at the end of the message is left to the tooltip.
    const shortMsg = running ? r.message : r.message.replace(/[;,.]?\s*(continue|resume)\b[^`]*`[^`]*`\.?\s*$/i, ".").replace(/`/g, "");
    return (
      <span className="live" role="status" title={r.message} style={{ maxWidth: 420 }}>
        <span className={`pulse warn ${running ? "on" : ""}`} />
        <span style={{ overflow: "hidden", textOverflow: "ellipsis" }}>{shortMsg}</span>
      </span>
    );
  }
  if (r.status === "failed") {
    return (
      <span className="live" role="status">
        <span className="pulse off" style={{ background: "var(--high-solid)" }} /> <b>Review failed</b>
      </span>
    );
  }
  if (running) {
    const what = phaseActivity[r.phase] || "Working";
    return (
      <span className="live" role="status" aria-live="polite">
        <span className={`pulse ${connected || isMock ? "on" : "off"}`} />
        <b>{what}</b>
        {ahead > 0 && (
          <span>
            · {ahead} step{ahead === 1 ? "" : "s"} ready ahead of you
          </span>
        )}
      </span>
    );
  }
  return (
    <span className="live" role="status">
      <Icon name="checkCircle" className="muted" />
      <span>{r.status === "paused" ? "Paused, progress saved" : "Review finished"}</span>
      {ahead > 0 && <span>· {ahead} step{ahead === 1 ? "" : "s"} left to read</span>}
    </span>
  );
}

/** On a paused or failed review: continue it in the server, with the same model, backend and effort. */
function ResumeButton({ state, id }: { state: ReviewState; id: string }) {
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const r = state.run;
  useEffect(() => {
    if (r.status !== "paused" && r.status !== "failed") setBusy(false);
  }, [r.status]);
  if (r.mode === "replay" || (r.status !== "paused" && r.status !== "failed")) return null;
  const go = () => {
    setBusy(true);
    setErr(null);
    api.resume(id).catch((e: Error) => {
      setBusy(false);
      setErr(e.message);
    });
  };
  return (
    <>
      <button
        className="btn primary sm"
        onClick={go}
        disabled={busy}
        title="Continue from where it stopped, with the same model, backend and effort. Finished steps, findings and your answers are kept."
      >
        <Icon name="play" />
        {busy ? "Resuming" : "Resume"}
      </button>
      {err && (
        <span className="chip warn resume-err" role="alert" title={plainFix(err)}>
          {plainFix(err)}
        </span>
      )}
    </>
  );
}

/** A re-review covers only the commits pushed since an earlier review; link back and say what changed. */
function ReReviewChip({ rr }: { rr: NonNullable<ReviewState["rereview"]> }) {
  const counts = `${rr.fixed} fixed, ${rr.still_open} still open, ${rr.new} new`;
  const what = rr.commits ? `the ${rr.commits} commit${rr.commits === 1 ? "" : "s"}` : "the commits";
  return (
    <a
      className="chip rereview"
      href={href({ name: "session", id: rr.previous_session, tab: "findings" })}
      title={`Re-review of ${rr.previous_session}. Only ${what} pushed since ${rr.previous_head_sha.slice(0, 7)} were reviewed, and the earlier findings were re-checked: ${counts}. ${rr.note} Opens the earlier review.`}
    >
      <Icon name="history" />
      Re-review:
      <b>{counts}</b>
    </a>
  );
}

function Header(props: {
  state: ReviewState;
  tab: Tab;
  id: string;
  pos: number;
  steps: Step[];
  connected: boolean;
  verdictTrail: { from: string; to: string } | null;
  findingsCount: number;
  checkingCount: number;
  onBrief: () => void;
  onHelp: () => void;
  flash: { key: number; title: string; detail: string } | null;
  onFlashClose: () => void;
  theme: Theme;
  toggleTheme: () => void;
}) {
  const { state, tab, id, verdictTrail } = props;
  const v = state.verdict;
  const cov = state.coverage;
  const covPct = cov.logic_lines_total ? pct(cov.logic_lines_done, cov.logic_lines_total) : null;
  const impl = state.scores.implementation;
  const simp = state.scores.simplicity;
  const prevRaw = v.previous || verdictTrail?.from || null;
  const prev = prevRaw && prevRaw !== "Pending" ? prevRaw : null;
  const waits = v.waiting_on
    .map((q) => state.questions.findIndex((x) => x.id === q))
    .filter((i) => i >= 0)
    .map((i) => `question ${i + 1}`);
  return (
    <header className="topbar">
      <div className="topbar-row">
        <a className="brand" href={href({ name: "home" })} aria-label="prtrail, all reviews">
          <span className="brand-mark"><BrandMark /></span>
          prtrail
        </a>
        <span className="crumb-sep">/</span>
        <div className="pr-title">
          <span className="repo">
            {state.pr.repo}
            {state.pr.number != null ? ` #${state.pr.number}` : ""}
          </span>
          <span className="title" title={state.pr.title}>{state.pr.title}</span>
        </div>
        <div className="topbar-actions">
          <LiveStatus state={state} pos={props.pos} steps={props.steps} connected={props.connected} />
          <ResumeButton state={state} id={id} />
          {state.rereview && <ReReviewChip rr={state.rereview} />}
          {isMock && <span className="chip warn">sample data</span>}
          {state.run.manifest?.backend === "claude-code" && (
            <span className="chip scripted" title="This review ran through your signed-in Claude Code CLI. It draws on your Claude plan's usage limits; costs shown are Claude Code's own estimate.">
              <Icon name="info" />
              via Claude Code
            </span>
          )}
          {state.run.manifest?.backend === "codex" && (
            <span className="chip scripted" title="This review ran through your signed-in Codex CLI on OpenAI models. On a ChatGPT plan it draws on your plan's Codex usage limits; costs shown are its tokens at OpenAI API prices.">
              <Icon name="info" />
              via Codex
            </span>
          )}
          {isScripted(state) && (
            <span className="chip warn scripted" title="This run used a scripted stand-in model to exercise the pipeline. Its findings are canned, not a real review of this code.">
              <Icon name="info" />
              scripted model, not a real review
            </span>
          )}
          <button className="btn" onClick={props.onBrief} disabled={!props.findingsCount && !props.checkingCount} title="Copy a fix brief for your AI agent (C)">
            <Icon name="copy" />
            Copy fix brief
          </button>
          <button className="btn ghost icon" onClick={props.onHelp} aria-label="Keyboard shortcuts" title="Keyboard shortcuts (?)">
            <Icon name="keyboard" />
          </button>
          <ThemeButton theme={props.theme} toggleTheme={props.toggleTheme} />
        </div>
      </div>
      <div className="strip">
        <div className={`strip-verdict ${props.flash ? "flash" : ""}`} key={props.flash?.key ?? "v"}>
          <VerdictChip label={v.label} />
          <div className="sub">
            {v.provisional ? (
              <>
                <span>
                  <b>Provisional</b>
                </span>
                {waits.length > 0 && (
                  <span>
                    waits on{" "}
                    <a className="waits-link" href={href({ name: "session", id, tab: "verdict" })} title="Answer it on the Verdict view">
                      {waits.join(" and ")}
                    </a>
                  </span>
                )}
              </>
            ) : v.label === "Pending" ? (
              <span>Set after the walk</span>
            ) : state.run.status === "running" || state.run.status === "queued" ? (
              <span>
                <b>Early</b>, may still change
              </span>
            ) : (
              <span>
                <b>Final</b> for run {state.run.id}
              </span>
            )}
            {prev && prev !== v.label && (
              <span className="changed" title={v.change_reason || undefined}>
                changed from <s>{prev}</s>
              </span>
            )}
          </div>
        </div>
        <div className="metric" title={impl.cap_reason || impl.summary}>
          <span className="k">Implementation</span>
          <span className="v">
            {impl.value ?? "…"}
            {impl.value != null && <small>{impl.cap != null ? `cap ${impl.cap}` : "/100"}</small>}
          </span>
        </div>
        <div className="metric" title={simp.summary}>
          <span className="k">Simplicity</span>
          <span className="v">
            {simp.value ?? "…"}
            {simp.value != null && <small>/100</small>}
          </span>
        </div>
        <div className="metric" title={covPct != null ? `${cov.logic_lines_done} of ${cov.logic_lines_total} changed logic lines reviewed` : undefined}>
          <span className="k">Logic coverage</span>
          <span className="v" style={covPct != null && covPct < cov.threshold * 100 ? { color: "var(--high-fg)" } : undefined}>
            {covPct != null ? `${covPct}%` : "…"}
            {covPct != null && <small>{cov.logic_lines_done}/{cov.logic_lines_total}</small>}
          </span>
        </div>
        <div className="metric hide-md">
          <span className="k">{state.run.status === "done" || state.run.status === "failed" ? "Cost" : "Cost so far"}</span>
          <span className="v">{usd(state.cost.usd)}</span>
        </div>
        <nav className="tabs" role="tablist" aria-label="Review views">
          {TABS.map((t) => (
            <a
              key={t.id}
              className="tab"
              role="tab"
              aria-selected={tab === t.id}
              href={href({ name: "session", id, tab: t.id })}
              title={`${t.label}${t.long || ""} (${t.key})`}
            >
              <Icon name={t.icon} />
              <span className="tab-text">
                {t.label}
                {t.long && <span className="tab-text-long">{t.long}</span>}
              </span>
              {t.id === "findings" && props.findingsCount > 0 && (
                <span className="count" title={`${props.findingsCount} finding${props.findingsCount === 1 ? "" : "s"}`}>
                  {props.findingsCount}
                </span>
              )}
              {t.id === "findings" && props.checkingCount > 0 && (
                <span className="count checking" title={`${props.checkingCount} more being checked, not counted yet`}>
                  {props.findingsCount ? "+" : ""}{props.checkingCount}
                  <span className="checking-long"> being checked</span>
                  <span className="checking-short"> checking</span>
                </span>
              )}
            </a>
          ))}
        </nav>
      </div>
      {props.flash && (
        <div className="verdict-update" role="status" aria-live="polite" key={props.flash.key}>
          <Icon name="sparkle" />
          <div className="grow">
            <b>{props.flash.title}</b>
            {props.flash.detail && <span>{props.flash.detail}</span>}
          </div>
          {tab !== "verdict" && (
            <a className="btn sm" href={href({ name: "session", id, tab: "verdict" })}>
              See why
            </a>
          )}
          <button className="btn sm ghost icon" onClick={props.onFlashClose} aria-label="Dismiss">
            <Icon name="x" />
          </button>
        </div>
      )}
    </header>
  );
}

function ShortcutHelp({ onClose }: { onClose: () => void }) {
  const rows: [string, string[]][] = [
    ["Next step", ["→", "J"]],
    ["Previous step", ["←", "K"]],
    ["Switch view", ["1", "to", "6"]],
    ["Copy fix brief", ["C"]],
    ["Show this help", ["?"]],
    ["Close a dialog", ["Esc"]],
  ];
  return (
    <Modal title="Keyboard shortcuts" sub="The player never moves on its own. You decide when to go on." onClose={onClose} narrow>
      <div className="modal-b">
        <div className="shortcuts">
          {rows.map(([label, keys]) => (
            <div key={label} style={{ display: "contents" }}>
              <span>{label}</span>
              <span className="keys">
                {keys.map((k) => (k === "to" ? <span key={k} className="muted" style={{ fontSize: 12 }}>to</span> : <Kbd key={k}>{k}</Kbd>))}
              </span>
            </div>
          ))}
        </div>
      </div>
    </Modal>
  );
}
