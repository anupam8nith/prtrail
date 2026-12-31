import { useEffect, useRef, useState } from "react";
import { api } from "../lib/api";
import { reasonText, shortModel } from "../lib/format";
import { Md } from "../lib/md";
import type { Finding, ReviewState } from "../types";
import { Icon } from "../components/Icon";
import { SevChip, StatusChip } from "../components/ui";
import { TextDialog } from "../components/TextDialog";
import { FeedbackRow } from "../components/Feedback";
import { GitHubModal } from "./GitHubModal";
import { BlockersToggle } from "../components/BlockersToggle";
import { isBlocker, useBlockersOnly } from "../lib/blockers";
import { demotedSummary, isAlsoVerified } from "../lib/demoted";

interface Props {
  state: ReviewState;
  sessionId: string;
  goStep: (id: string) => void;
  onBrief: (ids?: string[]) => void;
  refresh: () => Promise<void>;
}

export function FindingsTab({ state, sessionId, goStep, onBrief, refresh }: Props) {
  const allShown = state.findings.filter((f) => f.status !== "demoted").sort((a, b) => (a.n || 99) - (b.n || 99));
  const [blockersOnly, setBlockersOnly] = useBlockersOnly();
  const shown = blockersOnly ? allShown.filter(isBlocker) : allShown;
  const allVerified = state.findings.filter(isAlsoVerified);
  // The budget never cuts confirmed critical, high or medium findings, so none of these is a blocker.
  const hiddenCount = allShown.length - shown.length + allVerified.length;
  const allDemoted = state.findings.filter((f) => f.status === "demoted" && !isAlsoVerified(f));
  const alsoVerified = blockersOnly ? [] : allVerified;
  const demoted = blockersOnly ? [] : allDemoted;
  const overBudget = allShown.length > state.finding_budget;
  const [rebut, setRebut] = useState<Finding | null>(null);
  const [teach, setTeach] = useState<Finding | null>(null);
  const [posting, setPosting] = useState(false);
  const lastPost = (state.github_posts || [])[(state.github_posts || []).length - 1];
  const focusRef = useRef<string | null>(sessionStorage.getItem("prtrail.focus"));

  useEffect(() => {
    const id = focusRef.current;
    if (!id) return;
    sessionStorage.removeItem("prtrail.focus");
    requestAnimationFrame(() => {
      const el = document.getElementById(`finding-${id}`);
      if (el) {
        const y = el.getBoundingClientRect().top + window.scrollY - 130;
        window.scrollTo({ top: y });
        el.style.boxShadow = "0 0 0 3px color-mix(in srgb, var(--accent) 35%, transparent)";
        setTimeout(() => (el.style.boxShadow = ""), 1600);
      }
    });
  }, []);

  return (
    <main className="page">
      <div className="page-h">
        <div>
          <h2>Findings</h2>
          <p>Each one carries the quoted code, the anchored line, a chain from input to consequence, and what would prove it wrong.</p>
        </div>
        <div className="aside">
          <BlockersToggle on={blockersOnly} set={setBlockersOnly} />
          {state.pr.number != null && (
            <button className="btn" onClick={() => setPosting(true)} disabled={!allShown.length} title="Preview first. Only you see a draft review until you submit it on GitHub.">
              <Icon name="send" /> Post to GitHub as a draft review
            </button>
          )}
          <button className="btn primary" onClick={() => onBrief(blockersOnly ? shown.map((f) => f.id) : undefined)} disabled={!shown.length}>
            <Icon name="copy" /> Copy fix brief ({shown.length})
          </button>
        </div>
      </div>
      {lastPost && (
        <div className="banner info" role="status">
          <Icon name="checkCircle" />
          <span className="grow">
            Draft review posted, open it on GitHub to edit and submit. {lastPost.comments} comment{lastPost.comments === 1 ? "" : "s"}, only you can see it until then.
          </span>
          {lastPost.html_url && (
            <a className="btn sm" href={lastPost.html_url} target="_blank" rel="noreferrer">
              Open on GitHub <Icon name="external" />
            </a>
          )}
        </div>
      )}
      <div className="two-col">
        <div>
          {blockersOnly && hiddenCount > 0 && (
            <p className="hidden-note">
              Blockers only: confirmed critical, high and medium findings. {hiddenCount} potential, disputed or low finding{hiddenCount === 1 ? "" : "s"} hidden{allDemoted.length ? ", and the demoted drawer" : ""}.
              <button className="linkish" onClick={() => setBlockersOnly(false)}>Show all</button>
            </p>
          )}
          {shown.length === 0 && blockersOnly && allShown.length > 0 && (
            <div className="card">
              <div className="empty">
                <h3>No blockers</h3>
                <p>Nothing confirmed at critical, high or medium. The other findings are hidden while Blockers only is on.</p>
              </div>
            </div>
          )}
          {allShown.length === 0 && (
            <div className="card">
              <div className="empty">
                <h3>{state.run.status === "done" ? "No findings survived verification" : "No findings yet"}</h3>
                <p>{state.run.status === "done" ? "Nothing passed the disprove step. Check the verdict and coverage tab for what was and wasn't reviewed." : "Findings appear here as the walk finds them, marked as drafts until the disprove step checks them."}</p>
              </div>
            </div>
          )}
          {shown.map((f) => (
            <FindingCard key={f.id} defaultOpen={focusRef.current === f.id} f={f} state={state} sessionId={sessionId} goStep={goStep} onBrief={onBrief} onRebut={() => setRebut(f)} onTeach={() => setTeach(f)} />
          ))}

          {alsoVerified.length > 0 && (
            <section className="card also-verified" aria-labelledby="also-verified-h">
              <div className="card-h">
                <h3 id="also-verified-h">Also verified ({alsoVerified.length})</h3>
                <span className="aside">Passed the disprove step, ranked below the {state.finding_budget} finding budget</span>
              </div>
              {alsoVerified.map((f) => (
                <div key={f.id} className="demoted-item verified" id={`finding-${f.id}`}>
                  <div>
                    <div className="t">{f.title}</div>
                    {f.chain && (
                      <div className="r">
                        <Md text={f.chain} />
                      </div>
                    )}
                    <div className="path" style={{ marginTop: 4, fontSize: 11.5 }}>
                      {f.file}
                      {f.line ? `:${f.line}` : ""}
                    </div>
                    <FeedbackRow finding={f} sessionId={sessionId} className="compact" />
                  </div>
                  <div className="row">
                    <SevChip sev={f.severity} />
                    <button className="btn sm" onClick={() => onBrief([f.id])}>
                      <Icon name="copy" /> Copy
                    </button>
                  </div>
                </div>
              ))}
            </section>
          )}

          {demoted.length > 0 && (
            <details className="card drawer">
              <summary>
                <Icon name="chev" className="chev" />
                Demoted findings ({demoted.length})
                <span className="muted" style={{ fontWeight: 400, fontSize: 13, marginLeft: "auto" }}>
                  {demotedSummary(demoted)}
                </span>
              </summary>
              {demoted.map((f) => (
                <div key={f.id} className="demoted-item" id={`finding-${f.id}`}>
                  <div>
                    <div className="t">{f.title}</div>
                    <div className="r">
                      Demoted: <Md text={reasonText(f.demoted_reason) || "no reason was recorded."} />
                    </div>
                    <div className="path" style={{ marginTop: 4, fontSize: 11.5 }}>
                      {f.file}
                      {f.line ? `:${f.line}` : ""}
                    </div>
                    <FeedbackRow finding={f} sessionId={sessionId} className="compact" />
                  </div>
                  <div className="row">
                    <SevChip sev={f.severity} />
                    <button className="btn sm" onClick={() => onBrief([f.id])}>
                      <Icon name="copy" /> Copy
                    </button>
                  </div>
                </div>
              ))}
            </details>
          )}
        </div>

        <div className="side-stack">
          <div className="card">
            <div className="card-b budget">
              <span className="eyebrow">Finding budget</span>
              <span className="big">
                {allShown.length}
                <small>{overBudget ? `shown, budget ${state.finding_budget}` : `shown of a ${state.finding_budget} budget`}</small>
              </span>
              <div className="seg" aria-hidden="true">
                {Array.from({ length: state.finding_budget }).map((_, i) => (
                  <i key={i} className={i < allShown.length ? "on" : ""} />
                ))}
              </div>
              <span className="muted" style={{ fontSize: 12.5 }}>
                {overBudget && "Confirmed critical, high and medium findings always show, even past the budget. "}
                {allVerified.length > 0 && `${allVerified.length} more verified. `}
                {allDemoted.length > 0 && `${allDemoted.length} demoted: ${demotedSummary(allDemoted)}. `}
                A short list you can act on beats a long one you skim.
              </span>
            </div>
          </div>
          <div className="card">
            <div className="card-b help-list">
              <span>
                <b>Rebut</b> argues with one finding. A fresh check gets your reason as evidence, and the finding drops only if the code supports you. Otherwise it stays, marked disputed by you.
              </span>
              <span>
                <b>Teach</b> saves a team convention to <code className="inline">.prtrail/learnings.toml</code> so it stops coming back.
              </span>
              <span>
                <b>Your take</b> marks a finding useful, not useful, an intended trade-off or a nit. It never changes the verdict; it feeds <code className="inline">prtrail stats</code>.
              </span>
              <span>
                <b>Copy for my agent</b> copies a brief that tells your coding agent to verify first and change nothing until you say yes.
              </span>
            </div>
          </div>
        </div>
      </div>

      {rebut && (
        <TextDialog
          title="Rebut this finding"
          sub={rebut.title}
          label="Why do you think it's wrong?"
          placeholder="For example: publish() is deferred until commit by the outbox in events/bus.py"
          hint="A fresh check sees your reason and the cited code, not the reasoning that produced the finding."
          action="Send rebuttal"
          onClose={() => setRebut(null)}
          onSubmit={async (text) => {
            await api.rebut(sessionId, rebut.id, text);
            await refresh().catch(() => {});
          }}
          done="Rebuttal sent. The finding is marked disputed."
        />
      )}
      {posting && <GitHubModal state={state} sessionId={sessionId} onClose={() => setPosting(false)} onPosted={() => refresh().catch(() => {})} />}
      {teach && (
        <TextDialog
          title="Teach a convention"
          sub={`From: ${teach.title}`}
          label="The rule, in your words"
          placeholder="For example: workers in this repo are idempotent through the job_runs table; don't flag missing dedupe in handle()"
          hint="Saved to .prtrail/learnings.toml for this repo. Future reviews read it before judging."
          action="Save rule"
          onClose={() => setTeach(null)}
          onSubmit={(text) => api.teach(sessionId, text)}
          done="Rule saved for this repo."
        />
      )}
    </main>
  );
}

function FindingCard({ f, state, sessionId, goStep, onBrief, onRebut, onTeach, defaultOpen }: { defaultOpen?: boolean; f: Finding; state: ReviewState; sessionId: string; goStep: (id: string) => void; onBrief: (ids?: string[]) => void; onRebut: () => void; onTeach: () => void }) {
  const step = state.steps.find((s) => s.id === f.step_id);
  const conf = Math.round((f.confidence || 0) * 100);
  const [open, setOpen] = useState(!!defaultOpen);
  return (
    <article className={`card finding-card ${f.status === "disputed" ? "disputed" : ""}`} id={`finding-${f.id}`} style={{ transition: "box-shadow 0.3s" }}>
      <div className="finding-top">
        <div className={`finding-n ${f.severity}`} aria-label={`Finding ${f.n}`}>
          {f.n || "!"}
        </div>
        <div style={{ minWidth: 0 }}>
          <h3>{f.title}</h3>
          <div className="chips">
            <StatusChip status={f.status} />
            <SevChip sev={f.severity} />
            <span className="chip outline">{f.area}</span>
            {state.rereview && <CarriedChip f={f} />}
            <span className="conf" title="Confidence comes from signals: the disprove step, votes across passes, agreement across runs.">
              <span className="bar"><i style={{ width: `${conf}%` }} /></span>
              {f.band} band, {conf}%
            </span>
          </div>
        </div>
        <div className="row" style={{ alignSelf: "start" }}>
          {step && (
            <button className="btn sm" onClick={() => goStep(step.id)}>
              Step {step.index} <Icon name="right" />
            </button>
          )}
        </div>
      </div>
      {f.status === "disputed" && f.disputed_reason && (
        <div className="disputed-note">
          <b>Disputed by you:</b> “{f.disputed_reason}”
        </div>
      )}
      <div className="ev-grid">
        <div className="ev-cell full">
          <h5>
            <Icon name="file" /> {f.anchored ? "Anchored" : "Not anchored"}{" "}
            <span className="path" style={{ textTransform: "none", letterSpacing: 0, fontWeight: 500, fontSize: 12 }}>
              {f.file}
              {f.line ? `:${f.line}` : ""}
              {f.end_line && f.end_line !== f.line ? ` to ${f.end_line}` : ""}
            </span>
          </h5>
          {f.quote && <pre className="quote">{f.quote}</pre>}
        </div>
        <div className="ev-cell full">
          <h5>Chain, input to consequence</h5>
          <p><Md text={f.chain} /></p>
          <button className="expander" aria-expanded={open} onClick={() => setOpen(!open)}>
            <Icon name="chev" />
            {open ? "Hide evidence and checks" : `Evidence and checks${f.checks_passed.length ? ` (${f.checks_passed.length} passed)` : ""}`}
          </button>
        </div>
        {open && (<>
        <div className="ev-cell">
          <h5>Would be disproved by</h5>
          <p>{f.disprove_by || "Not stated"}</p>
        </div>
        <div className="ev-cell">
          <h5>Checks passed</h5>
          {f.checks_passed.length ? (
            <ul>
              {f.checks_passed.map((c) => (
                <li key={c}>
                  <Icon name="check" />
                  {c}
                </li>
              ))}
            </ul>
          ) : (
            <p className="muted">Not checked yet</p>
          )}
        </div>
        {f.better_way && (
          <div className="ev-cell full">
            <h5 style={{ color: "var(--better-fg)" }}>
              <Icon name="better" /> Better way
            </h5>
            <p>
              <Md text={f.better_way} />
            </p>
          </div>
        )}
        {(f.evidence.length > 0 || f.assumption) && (
          <div className="ev-cell full">
            {f.evidence.length > 0 && (
              <>
                <h5>Evidence</h5>
                <ul>
                  {f.evidence.map((e) => (
                    <li key={e}>
                      <Icon name="evidence" />
                      <Md text={e} />
                    </li>
                  ))}
                </ul>
              </>
            )}
            {f.assumption && (
              <p style={{ marginTop: f.evidence.length ? 10 : 0, color: "var(--unknown-fg)", fontSize: 13 }}>
                <b>Assumption:</b> {f.assumption}
              </p>
            )}
          </div>
        )}
        </>)}
      </div>
      <div className="finding-foot">
        <button className="btn sm" onClick={onRebut}>
          <Icon name="reply" /> Rebut
        </button>
        <button className="btn sm" onClick={onTeach}>
          <Icon name="book" /> Teach
        </button>
        <button className="btn sm primary" onClick={() => onBrief([f.id])}>
          <Icon name="copy" /> Copy for my agent
        </button>
        <span className="muted">Produced by {f.model ? shortModel(f.model) : "the model"}</span>
      </div>
      {f.status !== "draft" && <FeedbackRow finding={f} sessionId={sessionId} />}
    </article>
  );
}

/** On a re-review, says whether a finding was already there before the new commits. */
function CarriedChip({ f }: { f: Finding }) {
  if (f.carried === "open") return <span className="chip outline" title="Found by the earlier review; the new commits did not fix it.">still open</span>;
  if (f.carried === "moved")
    return (
      <span className="chip outline" title="Found by the earlier review and still open; the new commits moved its line.">
        still open{f.previous_line ? `, was line ${f.previous_line}` : ", moved"}
      </span>
    );
  if (!f.carried) return <span className="chip info" title="Raised on the lines the new commits changed.">new</span>;
  return null;
}
