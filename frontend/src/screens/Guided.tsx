import { useEffect, useMemo, useState } from "react";
import { api } from "../lib/api";
import { Md } from "../lib/md";
import { arrows, makePathLabel, reasonText, statePaths, type PathLabel } from "../lib/format";
import type { Box, Finding, ReviewState, SizeNotice, Step } from "../types";
import { Icon } from "../components/Icon";
import { CodeBlock, highlightHtml } from "../components/CodeBlock";
import { Flow, FlowLegend } from "../components/Flow";
import { TrailChart } from "../components/TrailChart";
import { Kbd, Modal, SevChip, StatusChip, useToast } from "../components/ui";
import { FeedbackRow } from "../components/Feedback";
import type { Revisit } from "./Session";
import { BlockersToggle } from "../components/BlockersToggle";
import { isBlocker, useBlockersOnly } from "../lib/blockers";
import { isAlsoVerified } from "../lib/demoted";

interface Props {
  state: ReviewState;
  steps: Step[];
  pos: number;
  moveTo: (p: number) => void;
  goStep: (id: string) => void;
  revisit: Revisit[];
  banner: Revisit[];
  dismissBanner: () => void;
  onBrief: (ids?: string[]) => void;
  sessionId: string;
}

const BOX_ORDER: Box["kind"][] = ["intent", "finding", "better_way", "unknown", "evidence"];
const BOX_META: Record<Box["kind"], { label: string; icon: string }> = {
  intent: { label: "Intent", icon: "intent" },
  finding: { label: "Finding", icon: "finding" },
  better_way: { label: "Better way", icon: "better" },
  unknown: { label: "Unknown", icon: "unknown" },
  evidence: { label: "Evidence", icon: "evidence" },
};

/** A readable rail title: drop long call arguments and the "(unchanged)" tag, keep the name. */
export function railTitle(t: string): string {
  let x = t.replace(/\s*\(unchanged\)\s*$/i, "");
  x = x.replace(/\(([^()]{18,})\)/, (_m, inner: string) => `(${inner.slice(0, 14).trimEnd()}…)`);
  // Soft break points after dots and before brackets so long names wrap at a sensible place.
  // Only outside quoted strings, so "job.created" stays whole.
  return x
    .split(/("[^"]*"|'[^']*')/)
    .map((part, i) => (i % 2 ? part : part.replace(/\./g, ".\u200b").replace(/\(/g, "\u200b(")))
    .join("");
}

function stepFindings(state: ReviewState, step: Step): Finding[] {
  return state.findings.filter((f) => f.step_id === step.id);
}

export function Guided(p: Props) {
  const { state, steps, pos } = p;
  const step = pos > 0 ? steps[pos - 1] : null;
  const entryLabel = state.entrypoints[0]?.label;
  const running = state.run.status === "running" || state.run.status === "queued";
  const atEnd = pos >= steps.length;
  const [bigFlow, setBigFlow] = useState(false);
  const panelW = usePanelWidth();
  const pathLabel = useMemo(() => makePathLabel(statePaths(state)), [state.files, state.steps, state.flow.nodes, state.findings, state.entrypoints]);
  const [blockersOnly, setBlockersOnly] = useBlockersOnly();
  const visible = (f: Finding) => f.status !== "demoted" && (!blockersOnly || isBlocker(f));
  const chartFindings = useMemo(() => (blockersOnly ? state.findings.filter(isBlocker) : state.findings), [state.findings, blockersOnly]);

  return (
    <div className="guided">
      <aside className="rail" aria-label="Steps">
        <div className="rail-h">
          <span className="eyebrow">Call order</span>
          <span className="muted tnum" style={{ fontSize: 12 }}>
            {steps.length ? `${steps.length} step${steps.length === 1 ? "" : "s"}` : ""}
          </span>
        </div>
        {state.findings.some((f) => f.status !== "demoted") && (
          <div style={{ padding: "0 8px 10px" }}>
            <BlockersToggle on={blockersOnly} set={setBlockersOnly} className="sm" />
          </div>
        )}
        <ol className="rail-list">
          <li style={{ position: "relative" }}>
            {steps.length > 0 && <span className="rail-line" aria-hidden="true" />}
            <button className={`rail-item ${pos > 0 ? "seen" : ""}`} aria-current={pos === 0 ? "step" : undefined} onClick={() => p.moveTo(0)}>
              <span className="rail-num"><Icon name="book" /></span>
              <span className="rail-text">
                <span className="rail-title">Story</span>
                <span className="rail-sub" style={{ fontFamily: "var(--font-ui)" }}>What changed and why</span>
              </span>
              <span />
            </button>
          </li>
          {steps.map((s, i) => {
            const fs = stepFindings(state, s).filter(visible);
            const isCur = pos === i + 1;
            const seen = pos > i + 1;
            const flagged = p.revisit.some((r) => r.stepId === s.id);
            return (
              <li key={s.id} style={{ position: "relative" }}>
                {i < steps.length - 1 && <span className="rail-line" aria-hidden="true" />}
                <button
                  className={`rail-item ${seen ? "seen" : ""} ${s.status === "draft" ? "pending" : ""}`}
                  aria-current={isCur ? "step" : undefined}
                  onClick={() => p.moveTo(i + 1)}
                  title={`${s.title} · ${s.file}`}
                >
                  <span className="rail-num">{seen && !fs.length ? <Icon name="check" /> : s.index}</span>
                  <span className="rail-text">
                    <span className="rail-title mono-title">{railTitle(s.title)}</span>
                    <span className="rail-sub" title={`${s.file}:${s.start_line}`}>
                      {pathLabel(s.file)}:{s.start_line}
                    </span>
                    {(/\(unchanged\)\s*$/i.test(s.title) || s.status === "draft") && (
                      <span className="rail-tags">
                        {/\(unchanged\)\s*$/i.test(s.title) && <span>unchanged code</span>}
                        {s.status === "draft" && <span className="draft">draft</span>}
                      </span>
                    )}
                  </span>
                  <span className="rail-badges">
                    {flagged && <span className="chip warn" style={{ height: 18, fontSize: 10.5, padding: "0 6px" }}>new</span>}
                    {fs.map((f) => (
                      <span key={f.id} className={`sev-dot ${f.severity} ${f.status === "draft" ? "draft" : ""}`} title={`${f.severity} finding${f.status === "draft" ? ", draft" : ""}: ${f.title}`} />
                    ))}
                  </span>
                </button>
              </li>
            );
          })}
          {running && (
            <li>
              <div className="rail-item" style={{ cursor: "default" }}>
                <span className="rail-num" style={{ borderStyle: "dashed" }}>
                  <Icon name="loader" className="spin" />
                </span>
                <span className="rail-text">
                  <span className="rail-title muted" style={{ fontWeight: 500 }}>Walking…</span>
                  <span className="rail-sub" style={{ fontFamily: "var(--font-ui)" }}>more steps on the way</span>
                </span>
              </div>
            </li>
          )}
        </ol>
        {p.revisit.length > 0 && (
          <div className="revisit" style={{ marginTop: 14 }}>
            <b>Revisit ({p.revisit.length})</b>
            {p.revisit.map((r) => {
              const f = state.findings.find((x) => x.id === r.findingId);
              const s = steps.find((x) => x.id === r.stepId);
              return (
                <div key={r.findingId}>
                  <button onClick={() => p.goStep(r.stepId)}>
                    Step {s?.index}: {f?.title}
                  </button>
                </div>
              );
            })}
          </div>
        )}
        <div className="rail-foot">
          <span className="row" style={{ whiteSpace: "nowrap", gap: 5 }}>
            <Kbd>←</Kbd>
            <Kbd>→</Kbd> move
            <span style={{ width: 8 }} />
            <Kbd>?</Kbd> help
          </span>
        </div>
      </aside>

      <main className="stage" id="main">
        <div className="stage-inner">
          {p.banner.length > 0 && <NewFindingBanner state={state} steps={steps} banner={p.banner} goStep={p.goStep} onDismiss={p.dismissBanner} />}
          {step ? (
            <StepView key={step.id} state={state} step={step} steps={steps} pathLabel={pathLabel} goStep={p.goStep} total={steps.length} sessionId={p.sessionId} onBrief={p.onBrief} onShowFlow={() => setBigFlow(true)} blockersOnly={blockersOnly} showAll={() => setBlockersOnly(false)} />
          ) : (
            <StoryView state={state} onStart={() => p.moveTo(1)} canStart={steps.length > 0} goStep={p.goStep} sessionId={p.sessionId} pathLabel={pathLabel} blockersOnly={blockersOnly} />
          )}
        </div>
        <nav className="stage-nav" aria-label="Step navigation">
          <div className="stage-nav-inner">
            <button className="btn lg" onClick={() => p.moveTo(pos - 1)} disabled={pos === 0} aria-keyshortcuts="ArrowLeft">
              <Icon name="left" />
              Back
            </button>
            <div className="where">
              <div className="dots" aria-hidden="true">
                {(() => {
                  // At most DOTS dots, a window around the current step, so a long walk never runs into the buttons.
                  const DOTS = 19;
                  const total = steps.length + 1;
                  const from = total <= DOTS ? 0 : Math.max(0, Math.min(pos - Math.floor(DOTS / 2), total - DOTS));
                  const to = Math.min(total, from + DOTS);
                  const out = [];
                  if (from > 0) out.push(<i key="before" className="more">…</i>);
                  for (let k = from; k < to; k++) {
                    if (k === 0) {
                      out.push(<i key="story" className={pos === 0 ? "cur" : "seen"} onClick={() => p.moveTo(0)} />);
                      continue;
                    }
                    const s = steps[k - 1];
                    const cur = pos === k;
                    const hasF = stepFindings(state, s).some(visible);
                    out.push(<i key={s.id} className={cur ? "cur" : pos > k ? (hasF ? "seen f" : "seen") : hasF ? "f" : "ahead"} onClick={() => p.moveTo(k)} />);
                  }
                  if (to < total) out.push(<i key="after" className="more">…</i>);
                  return out;
                })()}
              </div>
              <span className="where-label">
                {pos === 0 ? "Story" : `Step ${pos} of ${steps.length}`}
                {running ? " so far" : ""}
              </span>
            </div>
            {atEnd ? (
              running ? (
                <button className="btn lg" disabled>
                  <Icon name="loader" className="spin" />
                  Next step is being walked
                </button>
              ) : (
                <a className="btn lg primary" href={`#/s/${encodeURIComponent(p.sessionId)}/verdict`}>
                  See the verdict
                  <Icon name="right" />
                </a>
              )
            ) : (
              <button className="btn lg primary" onClick={() => p.moveTo(pos + 1)} aria-keyshortcuts="ArrowRight">
                {pos === 0 ? (entryLabel ? `Start at ${entryLabel}` : "Start the walk") : "Next"}
                <Kbd>→</Kbd>
              </button>
            )}
          </div>
        </nav>
      </main>

      <aside className="flowpanel" aria-label="Flowchart">
        <div className="flowpanel-h">
          <h3>
            <Icon name="flow" />
            Flow{entryLabel ? `: ${entryLabel}` : ""}
            <button className="btn sm ghost" style={{ marginLeft: "auto" }} onClick={() => setBigFlow(true)} disabled={!state.flow.nodes.length}>
              <Icon name="external" /> Expand
            </button>
          </h3>
          <span className="muted" style={{ fontSize: 12 }}>
            In call order, growing as the review walks. Arcs on the right are links that skip ahead. Click a step to jump there.
          </span>
        </div>
        <div className="flowpanel-body">
          <TrailChart flow={state.flow} findings={chartFindings} steps={steps} currentNodeId={step?.node_id} onNodeClick={p.goStep} width={panelW} pathLabel={pathLabel} />
        </div>
        <FlowLegend />
      </aside>
      {bigFlow && (
        <Modal title={`Flow${entryLabel ? `: ${entryLabel}` : ""}`} sub="Click a node to jump to its step." onClose={() => setBigFlow(false)}>
          <div className="modal-b" style={{ overflow: "hidden", padding: 0 }}>
            <Flow
              flow={state.flow}
              findings={chartFindings}
              currentNodeId={step?.node_id}
              onNodeClick={(id) => {
                setBigFlow(false);
                p.goStep(id);
              }}
              steps={steps}
              height="min(640px, calc(100vh - 230px))"
              pathLabel={pathLabel}
            />
          </div>
          <FlowLegend />
        </Modal>
      )}
    </div>
  );
}

function usePanelWidth() {
  const calc = () => (window.innerWidth >= 1700 ? 500 : window.innerWidth >= 1500 ? 440 : 396) - 30;
  const [w, setW] = useState(calc);
  useEffect(() => {
    const on = () => setW(calc());
    window.addEventListener("resize", on);
    return () => window.removeEventListener("resize", on);
  }, []);
  return w;
}

function NewFindingBanner({ state, steps, banner, goStep, onDismiss }: { state: ReviewState; steps: Step[]; banner: Revisit[]; goStep: (id: string) => void; onDismiss: () => void }) {
  const first = banner[0];
  const s = steps.find((x) => x.id === first.stepId);
  const sameStep = banner.filter((b) => b.stepId === first.stepId).length;
  const f = state.findings.find((x) => x.id === first.findingId);
  return (
    <div className="banner" role="status">
      <Icon name="bell" />
      <span className="grow">
        <b>
          {sameStep} new finding{sameStep > 1 ? "s" : ""} on step {s?.index} since you passed it
        </b>
        {f ? <span className="muted">: {f.title}</span> : null}
        {banner.length > sameStep ? <span className="muted"> (and {banner.length - sameStep} more)</span> : null}
      </span>
      <button className="btn sm" onClick={() => goStep(first.stepId)}>
        Go there
      </button>
      <button className="btn sm ghost icon" onClick={onDismiss} aria-label="Dismiss">
        <Icon name="x" />
      </button>
    </div>
  );
}

function ExampleBlock({ text }: { text: string }) {
  const lines = text.split("\n");
  return (
    <pre className="example mono">
      {lines.map((l, i) => {
        const t = l.trimStart();
        let cls = "";
        let body: React.ReactNode = l;
        if (/^(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s/.test(t)) cls = "req";
        else if (t.startsWith("->") || t.startsWith("→")) {
          body = (
            <>
              <span className="arrow">→</span>
              <span className="resp">{t.replace(/^(->|→)/, "")}</span>
            </>
          );
        }
        return (
          <span key={i} className={cls}>
            {body}
            {"\n"}
          </span>
        );
      })}
    </pre>
  );
}

function StoryView({ state, onStart, canStart, goStep, sessionId, pathLabel, blockersOnly }: { state: ReviewState; onStart: () => void; canStart: boolean; goStep: (id: string) => void; sessionId: string; pathLabel: PathLabel; blockersOnly: boolean }) {
  const st = state.story;
  const files = state.files;
  const adds = files.reduce((a, f) => a + (f.additions || 0), 0);
  const dels = files.reduce((a, f) => a + (f.deletions || 0), 0);
  const entry = state.entrypoints[0];
  const anyShown = state.findings.some((f) => f.status !== "demoted");
  const shown = state.findings.filter((f) => f.status !== "demoted" && (!blockersOnly || isBlocker(f)));
  const openQs = state.questions.filter((q) => q.status === "open");
  if (!st.headline) {
    return (
      <div className="fade-in">
        <div className="story-head">
          <div className="eyebrow">
            <Icon name="book" /> The story
          </div>
          <h1>{state.pr.title}</h1>
        </div>
        {state.size && <SizeNote size={state.size} steps={state.steps} goStep={goStep} />}
        <div className="writing" role="status" aria-live="polite">
          {state.run.status === "running" || state.run.status === "queued" ? (
            <div className="writing-h">
              <Icon name="loader" className="spin" />
              <div>
                <b>Writing the story</b>
                <p>Reading the diff and finding where the change starts. The story lands here in a moment, and steps join the list on the left as the walk goes.</p>
              </div>
            </div>
          ) : (
            <div className="writing-h">
              <Icon name="info" />
              <div>
                <b>{state.run.status === "failed" ? "The review stopped before the story was written" : "Paused before the story was written"}</b>
                <p>
                  {state.steps.length
                    ? "The steps it finished are on the left and you can read them now. Press Resume at the top to finish the walk and write the story."
                    : "Press Resume at the top to continue. Nothing finished is run again."}
                </p>
              </div>
            </div>
          )}
          {(state.run.status === "running" || state.run.status === "queued") && (
            <>
              <div className="ba" aria-hidden="true">
                <div className="ba-card">
                  <h4>
                    <Icon name="history" /> Before
                  </h4>
                  <div className="skeleton line" />
                  <div className="skeleton line" style={{ width: "82%" }} />
                  <div className="skeleton line" style={{ width: "64%" }} />
                </div>
                <div className="ba-card">
                  <h4>
                    <Icon name="sparkle" /> After
                  </h4>
                  <div className="skeleton line" />
                  <div className="skeleton line" style={{ width: "76%" }} />
                  <div className="skeleton line" style={{ width: "58%" }} />
                </div>
              </div>
              <div className="skeleton" style={{ height: 120, borderRadius: 12 }} aria-hidden="true" />
            </>
          )}
        </div>
      </div>
    );
  }
  return (
    <article className="fade-in">
      <ReadingHint entryLabel={entry?.label} />
      <div className="story-head">
        <div className="eyebrow">
          <Icon name="book" /> The story
        </div>
        <h1>{st.headline}</h1>
        <div className="lede">
          {state.pr.author && (
            <span>
              <Icon name="pr" />
              {state.pr.author} wants to merge <code className="inline">{state.pr.head_ref}</code> into <code className="inline">{state.pr.base_ref}</code>
            </span>
          )}
          {files.length > 0 && (
            <span>
              {files.length} file{files.length === 1 ? "" : "s"} <span className="add">+{adds}</span> <span className="del">−{dels}</span>
            </span>
          )}
        </div>
      </div>

      {state.size && <SizeNote size={state.size} steps={state.steps} goStep={goStep} />}

      <div className="ba">
        <div className="ba-card">
          <h4>
            <Icon name="history" /> Before
          </h4>
          <p>{st.before}</p>
        </div>
        <div className="ba-card after">
          <h4>
            <Icon name="sparkle" /> After
          </h4>
          <p>{st.after}</p>
        </div>
      </div>

      {st.example && (
        <section className="story-block">
          <h2 className="section-label">
            <Icon name="terminal" /> A real request through the new code
          </h2>
          <ExampleBlock text={st.example} />
        </section>
      )}

      {st.watch && (
        <div className={`watch ${anyShown ? "" : "calm"}`}>
          <Icon name={anyShown ? "finding" : "checkCircle"} />
          <div>
            <h4>What to watch</h4>
            <p>{arrows(st.watch)}</p>
            {shown.length > 0 && (
              <div className="row wrap" style={{ marginTop: 10, gap: 6 }}>
                {shown.map((f) => (
                  <button key={f.id} className="btn sm" onClick={() => f.step_id && goStep(f.step_id)}>
                    <span className={`sev-dot ${f.severity}`} />
                    {f.n ? `${f.n}. ` : ""}
                    {f.title}
                  </button>
                ))}
              </div>
            )}
          </div>
        </div>
      )}

      {openQs.length > 0 && (
        <div className="ask-you">
          <Icon name="unknown" />
          <div className="grow">
            <h4>
              The reviewer has {openQs.length === 1 ? "a question" : `${openQs.length} questions`} for you
            </h4>
            <p>“{openQs[0].text}”</p>
            {openQs[0].why && <p className="muted" style={{ fontSize: 12.5, marginTop: 4 }}>{openQs[0].why}</p>}
          </div>
          <a className="btn sm" href={`#/s/${encodeURIComponent(sessionId)}/verdict`}>
            Answer it
            <Icon name="right" />
          </a>
        </div>
      )}

      <div className="inline-flow card" style={{ padding: 12 }}>
        <TrailChart flow={state.flow} findings={blockersOnly ? state.findings.filter(isBlocker) : state.findings} steps={[...state.steps].sort((a, b) => a.index - b.index)} onNodeClick={goStep} width={680} pathLabel={pathLabel} />
      </div>

      {entry && (
        <section className="story-block">
          <h2 className="section-label">
            <Icon name="target" /> Where it starts
          </h2>
          <div className="entry-shape">
            <div className="ba-card">
              <h4>Entrypoint</h4>
              <p className="mono" style={{ fontSize: 15, fontWeight: 600 }}>{entry.label}</p>
              <p className="muted" style={{ fontSize: 12.5, marginTop: 4 }}>
                {entry.file}:{entry.line}
                {entry.framework ? ` · ${entry.framework}` : ""}
              </p>
              {state.entrypoints.length > 1 && (
                <p className="muted" style={{ fontSize: 12.5, marginTop: 8 }}>
                  Also: {state.entrypoints.slice(1).map((e) => e.label).join(", ")}
                </p>
              )}
            </div>
            <div className="ba-card" style={{ padding: 0, overflow: "hidden" }}>
              <h4 style={{ padding: "14px 16px 0" }}>Request shape {entry.shape_source ? <span style={{ textTransform: "none", letterSpacing: 0, fontWeight: 500 }}>· {entry.shape_source === "inferred" ? "inferred from the code" : `from ${entry.shape_source}`}</span> : null}</h4>
              <pre
                className="mono shape"
                dangerouslySetInnerHTML={{ __html: highlightHtml(entry.input_shape, /^\s*[{\[]/.test(entry.input_shape) ? "typescript" : null) }}
              />
            </div>
          </div>
        </section>
      )}

      {state.pr.goals.length > 0 && (
        <section className="story-block">
          <h2 className="section-label">
            <Icon name="flag" /> Goals from the PR
          </h2>
          <div className="goals">
            {state.pr.goals.map((g) => (
              <div key={g.id} className={`goal ${g.status}`}>
                <Icon name={g.status === "achieved" ? "checkCircle" : g.status === "partly" ? "halfCircle" : g.status === "missed" ? "xCircle" : "clock"} />
                <div>
                  <div className="t">{g.text}</div>
                  {g.reason && <div className="r">{g.reason}</div>}
                </div>
                <span className={`chip ${g.status === "achieved" ? "ok" : g.status === "partly" ? "warn" : g.status === "missed" ? "bad" : ""}`}>
                  {g.status === "pending" ? "not judged yet" : g.status}
                </span>
              </div>
            ))}
          </div>
        </section>
      )}

      <div className="start-cta">
        <div>
          <b>Ready to walk it?</b>
          <p>Each step shows the code, what the author meant, any finding, a better way and the evidence.</p>
        </div>
        <button className="btn lg primary" onClick={onStart} disabled={!canStart}>
          {canStart ? "Start the walk" : "Waiting for step 1"}
          <Icon name="right" />
        </button>
      </div>
    </article>
  );
}

const HINT_KEY = "prtrail.hint.howToRead";

/** A calm size notice: the PR is past one review sitting, with a reading split by entrypoint lane. */
function SizeNote({ size, steps, goStep }: { size: SizeNotice; steps: Step[]; goStep: (id: string) => void }) {
  const firstStep = (lanes: string[]) =>
    steps.find((s) => lanes.includes(s.entrypoint_id || "leftover"));
  const shown = size.sittings.slice(0, 8);
  return (
    <section className="size-note" aria-label="PR size">
      <Icon name="layers" />
      <div className="grow">
        <h4>
          {size.stacked ? "Very large PR" : "Large PR"}: {size.headline}
        </h4>
        <p>{size.why}</p>
        {size.sittings.length >= 2 && (
          <>
            <p className="size-lead">{size.stacked ? "Split it into stacked PRs by lane:" : `Read in ${size.sittings.length} sittings:`}</p>
            <ol className="sittings">
              {shown.map((s, i) => {
                const st = size.stacked ? undefined : firstStep(s.lanes);
                return (
                  <li key={i}>
                    <span className="sit">
                      {st ? (
                        <button className="linkish" onClick={() => goStep(st.id)} title={`Start at step ${st.index}`}>
                          {s.label}
                        </button>
                      ) : (
                        <span>{s.label}</span>
                      )}
                      <span className="muted tnum">{s.lines.toLocaleString()} lines</span>
                    </span>
                  </li>
                );
              })}
              {size.sittings.length > shown.length && <li className="muted">and {size.sittings.length - shown.length} more</li>}
            </ol>
          </>
        )}
      </div>
    </section>
  );
}

/** First-run help on the story screen. Dismissed once, remembered in localStorage. */
function ReadingHint({ entryLabel }: { entryLabel?: string }) {
  const [open, setOpen] = useState(() => {
    try {
      return localStorage.getItem(HINT_KEY) !== "dismissed";
    } catch {
      return true;
    }
  });
  if (!open) return null;
  const close = () => {
    try {
      localStorage.setItem(HINT_KEY, "dismissed");
    } catch {
      /* private mode: just hide it for now */
    }
    setOpen(false);
  };
  return (
    <aside className="hint" aria-label="How to read this review">
      <div className="hint-h">
        <Icon name="info" />
        <b>How to read this</b>
        <button className="btn sm ghost icon" onClick={close} aria-label="Dismiss how to read this" title="Got it, don't show again">
          <Icon name="x" />
        </button>
      </div>
      <ol className="hint-steps">
        <li>
          <span className="hint-n">1</span>
          <span>
            <b>Read the story.</b> What the PR changes, a real request through it, and what to watch.
          </span>
        </li>
        <li>
          <span className="hint-n">2</span>
          <span>
            <b>Press Next</b> <Kbd>→</Kbd> to walk the code in call order{entryLabel ? `, starting at ${entryLabel}` : ""}. Nothing moves until you do.
          </span>
        </li>
        <li>
          <span className="hint-n">3</span>
          <span>
            <b>Each step has labelled boxes:</b>{" "}
            <span className="hint-kinds">
              <i className="k-intent">Intent</i>
              <i className="k-finding">Finding</i>
              <i className="k-better">Better way</i>
              <i className="k-unknown">Unknown</i>
              <i className="k-evidence">Evidence</i>
            </span>
          </span>
        </li>
      </ol>
      <div className="hint-f">
        <span className="muted">
          The verdict stays pinned at the top. Press <Kbd>?</Kbd> for all shortcuts.
        </span>
        <button className="btn sm" onClick={close}>
          Got it
        </button>
      </div>
    </aside>
  );
}

function StepView({
  state,
  step,
  steps,
  pathLabel,
  goStep,
  total,
  sessionId,
  onBrief,
  onShowFlow,
  blockersOnly,
  showAll,
}: {
  state: ReviewState;
  step: Step;
  steps: Step[];
  pathLabel: PathLabel;
  goStep: (id: string) => void;
  total: number;
  sessionId: string;
  onBrief: (ids?: string[]) => void;
  onShowFlow: () => void;
  blockersOnly: boolean;
  showAll: () => void;
}) {
  const findingsById = useMemo(() => new Map(state.findings.map((f) => [f.id, f])), [state.findings]);
  // Blockers only hides boxes of findings that are not confirmed critical, high or medium, and says how many.
  const hiddenIds = new Set(
    blockersOnly ? state.findings.filter((f) => f.step_id === step.id && !isBlocker(f)).map((f) => f.id) : [],
  );
  const allBoxes = [...step.boxes].sort((a, b) => BOX_ORDER.indexOf(a.kind) - BOX_ORDER.indexOf(b.kind));
  const boxes = allBoxes.filter((b) => !(b.finding_id && hiddenIds.has(b.finding_id)));
  const draft = step.status === "draft";
  // Demoted findings for this step stay visible: struck through, or marked also verified when only the budget cut them.
  const demotedHere = blockersOnly ? [] : state.findings.filter((f) => f.step_id === step.id && f.status === "demoted" && !boxes.some((b) => b.finding_id === f.id));
  const hiddenHere = state.findings.filter((f) => hiddenIds.has(f.id)).length;
  const anchorFindings = useMemo(() => state.findings.filter((f) => !hiddenIds.has(f.id)), [state.findings, blockersOnly, step.id]);
  const anchor = useMemo(() => anchorInfo(anchorFindings, step), [anchorFindings, step]);
  return (
    <article className="fade-in" aria-labelledby="step-title">
      <header className="step-head">
        <div className="step-meta">
          <span className="eyebrow" style={{ color: "var(--text-2)" }}>
            Step {step.index} of {total}
          </span>
          <span className="sep">·</span>
          <span className="path">
            {step.file}, lines {step.start_line} to {step.end_line}
          </span>
          {draft ? (
            <span className="draft-pill">
              <Icon name="loader" /> draft, still being checked
            </span>
          ) : (
            <span className="chip ok" style={{ height: 20, fontSize: 11 }}>
              <Icon name="check" /> checked
            </span>
          )}
          <button className="btn sm only-narrow" style={{ marginLeft: "auto" }} onClick={onShowFlow}>
            <Icon name="flow" /> Flow
          </button>
        </div>
        <h1 id="step-title">{step.title}</h1>
        {step.narration && <p className="step-narr">{arrows(step.narration)}</p>}
      </header>

      <CodeBlock
        code={step.code}
        file={step.file}
        startLine={step.start_line}
        highlight={step.highlight_lines}
        strong={anchor.lines}
        aside={<span className={anchor.lines.size ? `anchor-aside s-${[...anchor.lines.values()][0].sev}` : undefined}>{anchor.text}</span>}
      />

      {hiddenHere > 0 && (
        <p className="hidden-note">
          {hiddenHere} finding{hiddenHere === 1 ? "" : "s"} at this step hidden by Blockers only.
          <button className="linkish" onClick={showAll}>Show all</button>
        </p>
      )}
      <div className="boxes">
        {boxes.map((b, i) => (
          <BoxView key={i} box={b} finding={b.finding_id ? findingsById.get(b.finding_id) : undefined} draft={draft} onBrief={onBrief} sessionId={sessionId} answered={b.kind === "unknown" && unknownAnswered(state, b)} />
        ))}
        {demotedHere.map((f) => (
          <BoxView key={f.id} box={{ kind: "finding", title: "Finding", body: f.title, finding_id: f.id, severity: f.severity }} finding={f} draft={false} onBrief={onBrief} sessionId={sessionId} />
        ))}
      </div>

      <details className="step-flow card" open>
        <summary>
          <Icon name="flow" />
          <span>Where this step sits in the flow</span>
          <Icon name="right" className="chev" />
        </summary>
        <div style={{ padding: "4px 12px 12px" }}>
          <TrailChart flow={state.flow} findings={anchorFindings} steps={steps} currentNodeId={step.node_id} onNodeClick={goStep} width={640} pathLabel={pathLabel} />
        </div>
      </details>

      <AskBox sessionId={sessionId} stepId={step.id} stepTitle={step.title} />
    </article>
  );
}

const span = (a: number, b: number) => (a === b ? `line ${a}` : `lines ${a} to ${b}`);

function listLines(ls: number[]): string {
  // 22, 23, 24, 47 -> "22 to 24 and 47"
  const runs: [number, number][] = [];
  for (const l of [...ls].sort((x, y) => x - y)) {
    const last = runs[runs.length - 1];
    if (last && l === last[1] + 1) last[1] = l;
    else if (!last || l !== last[1]) runs.push([l, l]);
  }
  const parts = runs.map(([a, b]) => (a === b ? `${a}` : `${a} to ${b}`));
  const word = ls.length > 1 ? "lines" : "line";
  return `${word} ${parts.length > 1 ? parts.slice(0, -1).join(", ") + " and " + parts[parts.length - 1] : parts[0]}`;
}

/** Which lines of this step its findings are anchored to, and how to say so in the code header. */
export function anchorInfo(findings: Finding[], step: Step): { lines: Map<number, { tag: string; sev: string }>; text: string } {
  const mine = findings.filter((f) => f.step_id === step.id && f.status !== "demoted");
  const lines = new Map<number, { tag: string; sev: string }>();
  const named: string[] = [];
  const loose: string[] = [];
  for (const f of mine) {
    const name = f.n ? `Finding ${f.n}` : "Draft finding";
    const inStep = f.line != null && f.anchored !== false && (!f.file || f.file === step.file);
    if (!inStep) {
      loose.push(name);
      continue;
    }
    const a = Math.max(step.start_line, f.line!);
    const b = Math.min(step.end_line, Math.max(f.line!, f.end_line ?? f.line!));
    if (a > b) {
      loose.push(name);
      continue;
    }
    for (let l = a; l <= b; l++) if (!lines.has(l)) lines.set(l, { tag: name, sev: f.severity });
    named.push(name);
  }
  let text: string;
  if (!lines.size) {
    text = span(step.start_line, step.end_line);
    if (loose.length) text += ` · ${loose.join(", ")} not anchored to a line`;
  } else {
    const who = named.length === 1 ? named[0] : "Findings";
    text = `${who} anchored at ${listLines([...lines.keys()])}`;
  }
  return { lines, text };
}

function BoxView({ box, finding, draft, onBrief, sessionId, answered }: { box: Box; finding?: Finding; draft: boolean; onBrief: (ids?: string[]) => void; sessionId: string; answered?: boolean }) {
  const meta = BOX_META[box.kind];
  const sev = box.severity || finding?.severity || null;
  const verified = !!finding && isAlsoVerified(finding);
  const demoted = finding?.status === "demoted" && !verified;
  const unchecked = box.kind === "finding" && (draft || finding?.status === "draft");
  return (
    <section
      className={`box k-${box.kind} ${sev ? "s-" + sev : ""} ${demoted ? "demoted" : ""} ${unchecked ? "draft" : ""}`}
      aria-label={`${meta.label}${sev ? ", " + sev : ""}${unchecked ? ", draft, still being checked" : ""}`}
    >
      <span className="box-icon">
        <Icon name={meta.icon} />
      </span>
      <div style={{ minWidth: 0 }}>
        <div className="box-h">
          <span className="label">
            {meta.label}
            {finding?.n ? ` ${finding.n}` : ""}
          </span>
          {box.kind === "finding" && sev && <SevChip sev={sev} />}
          {finding && !unchecked && (verified ? <span className="chip">also verified</span> : <StatusChip status={finding.status} />)}
          {unchecked && (
            <span className="draft-pill">
              <Icon name="loader" /> draft, still being checked
            </span>
          )}
          {box.kind === "unknown" && answered && <span className="chip ok">answered</span>}
        </div>
        <div className="box-body">
          <Md text={box.body} />
        </div>
        {demoted && finding?.demoted_reason && (
          <p className="why-demoted">
            Demoted: <Md text={reasonText(finding.demoted_reason)} />
          </p>
        )}
        {verified && <p className="why-demoted">Passed the disprove step, but ranked below the finding budget. It is listed under Also verified.</p>}
        {finding?.status === "disputed" && finding.disputed_reason && (
          <p className="why-demoted">You disputed this: “{finding.disputed_reason}”. A fresh check will weigh your reason.</p>
        )}
        {box.kind === "finding" && finding && !demoted && (
          <div className="box-actions">
            <a className="btn sm" href={`#/s/${encodeURIComponent(sessionId)}/findings`} onClick={() => sessionStorage.setItem("prtrail.focus", finding.id)}>
              <Icon name="evidence" /> Why this finding
            </a>
            <button className="btn sm" onClick={() => onBrief([finding.id])}>
              <Icon name="copy" /> Copy for my agent
            </button>
          </div>
        )}
        {box.kind === "finding" && finding && !unchecked && <FeedbackRow finding={finding} sessionId={sessionId} className="in-box" />}
      </div>
    </section>
  );
}

function AskBox({ sessionId, stepId, stepTitle }: { sessionId: string; stepId: string; stepTitle: string }) {
  const [q, setQ] = useState("");
  const [busy, setBusy] = useState(false);
  const [answer, setAnswer] = useState<{ q: string; a: string; model: string; usd: number } | null>(null);
  const toast = useToast();
  useEffect(() => {
    setAnswer(null);
    setQ("");
  }, [stepId]);
  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!q.trim() || busy) return;
    setBusy(true);
    try {
      const r = await api.ask(sessionId, q.trim(), stepId);
      setAnswer({ q: q.trim(), a: r.answer, model: r.model, usd: r.usd });
      setQ("");
    } catch (err) {
      toast(`Couldn't ask: ${(err as Error).message}`, true);
    } finally {
      setBusy(false);
    }
  };
  return (
    <div className="ask">
      <form onSubmit={submit}>
        <span className="ask-icon">
          <Icon name="message" />
        </span>
        <input
          value={q}
          onChange={(e) => setQ(e.target.value)}
          placeholder={`Ask about ${stepTitle.length > 36 ? "this step" : stepTitle}…`}
          aria-label="Ask a question about this step"
        />
        <button className="btn primary" type="submit" disabled={!q.trim() || busy}>
          {busy ? <Icon name="loader" className="spin" /> : <Icon name="send" />}
          {busy ? "Asking" : "Ask"}
        </button>
      </form>
      {answer && (
        <div className="answer fade-in">
          <b style={{ display: "block", marginBottom: 4 }}>{answer.q}</b>
          <Md text={answer.a} />
          <span className="muted">
            Answered by {answer.model || "the model"}
            {answer.usd ? ` · $${answer.usd.toFixed(3)}` : ""}
          </span>
        </div>
      )}
    </div>
  );
}

/** An Unknown box is answered when its question is, by the live question list (the box text can be older). */
function unknownAnswered(state: ReviewState, box: Box): boolean {
  const q = state.questions.find((x) => x.text && box.body.includes(x.text));
  if (q) return q.status === "answered";
  return /\banswered\b/i.test(box.title) || /\byou said\b/i.test(box.body);
}
