import { useEffect, useRef, useState } from "react";
import { api } from "../lib/api";
import { copyText } from "../lib/clipboard";
import { num, pct } from "../lib/format";
import { Md } from "../lib/md";
import type { Check, Finding, Question, ReviewState, Score, Severity } from "../types";
import { Icon } from "../components/Icon";
import { Ring, SevChip, VerdictChip, useToast } from "../components/ui";

interface Props {
  state: ReviewState;
  sessionId: string;
  goStep: (id: string) => void;
  flashKey?: number;
}

export function VerdictTab({ state, sessionId, goStep, flashKey }: Props) {
  const v = state.verdict;
  const impl = state.scores.implementation;
  const simp = state.scores.simplicity;
  const openQs = state.questions.filter((q) => q.status === "open");
  return (
    <main className="page">
      <div className="page-h">
        <div>
          <h2>Verdict and coverage</h2>
          <p>A fixed rule decides the verdict. Both scores are lists of yes or no checks, each tied to a line of code.</p>
        </div>
      </div>

      <section className={`card verdict-hero ${flashKey ? "flash" : ""}`} key={flashKey ?? "hero"} style={{ marginBottom: 18 }}>
        <div>
          <span className="rule-tag">Verdict</span>
          <div style={{ marginTop: 6 }}>
            <VerdictChip label={v.label} size="lg" />
          </div>
          {v.rule && (
            <p className="rule">
              <span className="muted">Rule that fired: </span>
              {v.rule}
            </p>
          )}
          {v.previous && v.previous !== v.label && v.previous !== "Pending" && (
            <p className="rule" style={{ fontSize: 13.5 }}>
              <span className="muted">Changed from </span>
              <s className="muted">{v.previous}</s>
              {v.change_reason ? <span>: {v.change_reason}</span> : null}
            </p>
          )}
          {v.provisional && (
            <div className="prov">
              <Icon name="unknown" />
              <span>
                <b>Provisional.</b> It waits on {v.waiting_on.length ? v.waiting_on.map((id) => `"${state.questions.find((q) => q.id === id)?.text || id}"`).join(" and ") : "an open question"}. Answer below and the verdict updates live.
              </span>
            </div>
          )}
        </div>
        <ScoreCell title="Implementation" score={impl} />
        <ScoreCell title="Simplicity" score={simp} />
      </section>

      <div className="grid-2 top" style={{ marginBottom: 18 }}>
        <QuestionsCard state={state} sessionId={sessionId} />
        <section className="card">
          <div className="card-h">
            <h3>Goals</h3>
            <span className="aside">from the PR description and linked issue</span>
          </div>
          <div className="card-b" style={{ paddingTop: 6 }}>
            {state.pr.goals.length === 0 && <p className="muted">No goals stated yet.</p>}
            {state.pr.goals.map((g) => (
              <div key={g.id} className={`goal ${g.status}`} style={{ padding: "12px 0" }}>
                <Icon name={g.status === "achieved" ? "checkCircle" : g.status === "partly" ? "halfCircle" : g.status === "missed" ? "xCircle" : "clock"} />
                <div>
                  <div className="t">{g.text}</div>
                  {g.reason && <div className="r">{g.reason}</div>}
                </div>
                <span className={`chip ${g.status === "achieved" ? "ok" : g.status === "partly" ? "warn" : g.status === "missed" ? "bad" : ""}`}>{g.status}</span>
              </div>
            ))}
            {impl.deductions.length > 0 && (
              <>
                <div className="divider" />
                <h4 style={{ fontSize: 13, fontWeight: 640, marginBottom: 10 }}>Top deductions</h4>
                <div className="deductions">
                  {/* Points may arrive signed either way; a deduction always reads as a loss. */}
                  {[...impl.deductions].sort((a, b) => Math.abs(b.points) - Math.abs(a.points)).slice(0, 5).map((d) => {
                    const max = Math.max(...impl.deductions.map((x) => Math.abs(x.points)), 1);
                    const pts = Math.abs(d.points);
                    return (
                      <div key={d.text} className="deduction">
                        <span className="pts">−{pts}</span>
                        <span className="grow">{d.text}</span>
                        <span className="bar"><i style={{ width: `${(pts / max) * 100}%` }} /></span>
                      </div>
                    );
                  })}
                </div>
              </>
            )}
          </div>
        </section>
      </div>

      <div className="grid-2" style={{ marginBottom: 18 }}>
        <CoverageCard state={state} />
        <UnknownsCard state={state} />
      </div>

      <div className="grid-2">
        <ChecksCard title="Implementation checks" score={impl} state={state} goStep={goStep} />
        <ChecksCard title="Simplicity checks" score={simp} state={state} goStep={goStep} />
      </div>
      {openQs.length === 0 && state.questions.length === 0 && null}
    </main>
  );
}

function ScoreCell({ title, score }: { title: string; score: Score }) {
  const val = score.value;
  return (
    <div>
      <div className="score-k">{title}</div>
      <div className="score-big">
        {val ?? "…"}
        <small>/ 100</small>
      </div>
      <div className="meter" aria-hidden="true">
        <i style={{ width: `${val ?? 0}%` }} />
        {score.cap != null && <b style={{ left: `${score.cap}%` }} title={`cap ${score.cap}`} />}
      </div>
      <p className="score-note">
        {[score.cap_reason, score.summary].filter(Boolean).join(" · ") || "Scored when the walk finishes."}
        {score.confidence != null && ` · confidence ${Math.round(score.confidence * 100)}%`}
      </p>
      {score.range_note && (
        <p className="score-note" style={{ color: "var(--unknown-fg)" }}>
          <Icon name="unknown" className="" /> Range: {score.range_note}
        </p>
      )}
    </div>
  );
}

function ChecksCard({ title, score, state, goStep }: { title: string; score: Score; state: ReviewState; goStep: (id: string) => void }) {
  const [all, setAll] = useState(false);
  const order = (c: Check) => (c.passed === false ? 0 : c.passed === true ? 1 : 2);
  const sorted = [...score.checks].sort((a, b) => order(a) - order(b) || b.weight - a.weight);
  const visible = all ? sorted : sorted.filter((c) => c.passed === false).slice(0, 6);
  const passed = score.checks.filter((c) => c.passed === true).length;
  const failed = score.checks.filter((c) => c.passed === false).length;
  const na = score.checks.length - passed - failed;
  return (
    <section className="card">
      <div className="card-h">
        <h3>{title}</h3>
        <span className="aside">
          <span className="chip ok">{passed} pass</span>
          <span className="chip bad">{failed} fail</span>
          {na > 0 && <span className="chip">{na} n/a</span>}
        </span>
      </div>
      <div className="card-b" style={{ paddingTop: 8 }}>
        {score.checks.length === 0 && <p className="muted">Checks appear when the walk finishes.</p>}
        <ul className="checks">
          {visible.map((c) => {
            const f = c.finding_id ? state.findings.find((x) => x.id === c.finding_id) : null;
            return (
              <li key={c.id} className={`check ${c.passed === true ? "pass" : c.passed === false ? "fail" : "na"}`}>
                <Icon name={c.passed === true ? "checkCircle" : c.passed === false ? "xCircle" : "minusCircle"} />
                <span>
                  {c.text}
                  <span className="sr-only">{c.passed === true ? ", passed" : c.passed === false ? ", failed" : ", not applicable"}</span>
                  {c.evidence && <span className="ev">{c.evidence}</span>}
                  {f && f.step_id && (
                    <button className="expander" style={{ marginTop: 4 }} onClick={() => goStep(f.step_id!)}>
                      Finding {f.n}: {f.title} <Icon name="right" />
                    </button>
                  )}
                </span>
                <span className="w">{c.passed === false ? `−${c.weight}` : c.passed === true ? `${c.weight} pts` : "n/a"}</span>
              </li>
            );
          })}
        </ul>
        {score.checks.length > visible.length || all ? (
          <button className="expander" aria-expanded={all} onClick={() => setAll(!all)}>
            <Icon name="chev" />
            {all ? "Show failed checks only" : `Show all ${score.checks.length} checks`}
          </button>
        ) : null}
      </div>
    </section>
  );
}

function CoverageCard({ state }: { state: ReviewState }) {
  const c = state.coverage;
  const p = pct(c.logic_lines_done, c.logic_lines_total);
  const ok = !c.logic_lines_total || c.logic_lines_done / c.logic_lines_total >= c.threshold;
  const waiting = !c.logic_lines_total && (state.run.status === "running" || state.run.status === "queued");
  return (
    <section className="card">
      <div className="card-h">
        <h3>Coverage</h3>
        <span className="aside">counted from what was loaded and checked, not from what the model says</span>
      </div>
      <div className="card-b">
        <div className="cov-hero">
          <div className="cov-ring">
            <Ring value={c.logic_lines_total ? c.logic_lines_done / c.logic_lines_total : 0} color={ok ? "var(--better-solid)" : "var(--high-solid)"} />
          </div>
          <div>
            <div className="cov-pct">{c.logic_lines_total ? `${p}%` : "…"}</div>
            <div className="subtle" style={{ marginTop: 6 }}>
              {!waiting ? (
                <>
                  of changed logic reviewed: <b className="tnum">{num(c.logic_lines_done)} / {num(c.logic_lines_total)}</b> lines,{" "}
                  <b className="tnum">
                    {c.logic_files_done} / {c.logic_files_total}
                  </b>{" "}
                  files
                </>
              ) : (
                "Counted once the review has sorted the changed files."
              )}
            </div>
            <div style={{ marginTop: 6 }}>
              {waiting ? (
                <span className="chip">needs {Math.round(c.threshold * 100)}% of changed logic</span>
              ) : ok ? (
                <span className="chip ok">
                  <Icon name="check" /> verdict allowed, needs {Math.round(c.threshold * 100)}%
                </span>
              ) : (
                <span className="chip bad">below {Math.round(c.threshold * 100)}%, verdict is Can't judge</span>
              )}
            </div>
          </div>
        </div>
        {c.rows.length > 0 && (
          <table className="table">
            <thead>
              <tr>
                <th>Kind</th>
                <th>Files</th>
                <th>Lines</th>
                <th>How</th>
              </tr>
            </thead>
            <tbody>
              {c.rows.map((r) => (
                <tr key={r.kind}>
                  <td className="k">{r.kind}</td>
                  <td>
                    <span className="mini">
                      {r.files_done}/{r.files_total}
                    </span>
                  </td>
                  <td>
                    <span className="mini">
                      <span className="progress">
                        <i style={{ width: `${r.lines_total ? (r.lines_done / r.lines_total) * 100 : 0}%`, background: r.lines_done === 0 ? "transparent" : undefined }} />
                      </span>
                      {num(r.lines_done)}/{num(r.lines_total)}
                    </span>
                  </td>
                  <td className="muted">{r.how}</td>
                </tr>
              ))}
              {c.context_units > 0 && !c.rows.some((r) => /context/i.test(r.kind)) && (
                <tr>
                  <td className="k">Untouched context</td>
                  <td>{c.context_units} units</td>
                  <td>{num(c.context_lines)} read</td>
                  <td className="muted">read for broken contracts, no percentage</td>
                </tr>
              )}
            </tbody>
          </table>
        )}
        {c.gaps.map((g) => (
          <div key={g.path + g.lines} className="gap">
            <Icon name="info" />
            <span>
              <b>Not reviewed:</b> <code className="inline">{g.path}</code> lines {g.lines} ({g.count} lines). {g.reason}
            </span>
          </div>
        ))}
      </div>
    </section>
  );
}

function UnknownsCard({ state }: { state: ReviewState }) {
  const u = state.unknowns;
  const answered = u.filter((x) => x.status === "answered").length;
  const open = u.filter((x) => x.status === "open").length;
  return (
    <section className="card">
      <div className="card-h">
        <h3>Unknowns</h3>
        <span className="aside">
          <span className={`chip ${answered ? "ok" : ""}`}>{answered} answered</span>
          <span className="chip warn">{open} open</span>
        </span>
      </div>
      <div className="card-b">
        {u.length === 0 && <p className="muted">Nothing unknown so far. Each unknown lists why, what was assumed and what it could change.</p>}
        {u.map((x) => (
          <div key={x.id} className="unknown">
            <div className="row" style={{ alignItems: "flex-start" }}>
              <h4 className="grow">{x.question}</h4>
              <span className={`chip ${x.status === "answered" ? "ok" : x.status === "open" ? "warn" : ""}`}>
                {x.status === "answered" ? "answered, included" : x.status === "open" ? "asked, not answered" : "not asked: low impact"}
              </span>
            </div>
            <dl>
              {x.status === "answered" && x.answer && (
                <>
                  <dt>Answer</dt>
                  <dd>“{x.answer}”</dd>
                </>
              )}
              {x.why_unknown && (
                <>
                  <dt>Why unknown</dt>
                  <dd>{x.why_unknown}</dd>
                </>
              )}
              {x.status !== "answered" && x.assumed && (
                <>
                  <dt>Assumed</dt>
                  <dd>{x.assumed}</dd>
                </>
              )}
              {x.impact && (
                <>
                  <dt>Impact if wrong</dt>
                  <dd>
                    <Md text={x.impact} />
                  </dd>
                </>
              )}
              {x.sources.length > 0 && (
                <>
                  <dt>Searched</dt>
                  <dd className="muted">{x.sources.join(", ")}</dd>
                </>
              )}
            </dl>
          </div>
        ))}
      </div>
    </section>
  );
}

function QuestionsCard({ state, sessionId }: { state: ReviewState; sessionId: string }) {
  const used = state.questions.length;
  return (
    <section className="card" id="questions">
      <div className="card-h">
        <h3>Questions for you</h3>
        <span className="aside">
          {used} of {state.question_cap} used
          {state.verdict.provisional && <span className="chip warn">verdict provisional</span>}
        </span>
      </div>
      <div className="card-b">
        {state.questions.length === 0 && <p className="muted">The reviewer asks only when an answer would change a finding or the verdict and it isn't in the PR, issue, commits, code or saved repo memory.</p>}
        {state.questions.map((q, i) => (
          <QuestionItem key={q.id} q={q} n={i + 1} state={state} sessionId={sessionId} />
        ))}
      </div>
    </section>
  );
}

function QuestionItem({ q, n, state, sessionId }: { q: Question; n: number; state: ReviewState; sessionId: string }) {
  const [pick, setPick] = useState<string | null>(null);
  const [text, setText] = useState("");
  const [by, setBy] = useState<"you" | "your AI">("you");
  const [remember, setRemember] = useState(false);
  const [busy, setBusy] = useState(false);
  const toast = useToast();
  const answer = text.trim() || pick || "";
  const affects = q.affects.map((id) => state.findings.find((f) => f.id === id)).filter(Boolean) as Finding[];
  // What the affected findings looked like just before the answer went out, to show what it changed.
  const [before, setBefore] = useState<Record<string, Snap> | null>(null);

  const send = async (skip = false) => {
    if (!skip) {
      const ids = new Set([...q.affects, ...Object.keys(q.effects?.[answer] || {})]);
      const snap: Record<string, Snap> = {};
      for (const f of state.findings) if (ids.has(f.id)) snap[f.id] = { severity: f.severity, status: f.status };
      setBefore(snap);
    }
    setBusy(true);
    try {
      await api.answer(sessionId, q.id, skip ? { skip: true } : { answer, by });
      if (!skip && remember) await api.teach(sessionId, `${q.text} Answer: ${answer}`).catch(() => {});
      toast(skip ? "Skipped. The assumption stays." : "Answer saved. Re-checking the affected findings.");
    } catch (e) {
      toast(`Failed: ${(e as Error).message}`, true);
    } finally {
      setBusy(false);
    }
  };

  const copyForAi = async () => {
    const f = affects[0];
    const t = [
      `I'm reviewing ${state.pr.repo} PR #${state.pr.number}: "${state.pr.title}".`,
      `The reviewer asks: ${q.text}`,
      q.why ? `Why it matters: ${q.why}` : "",
      f ? `It affects this finding: ${f.title} at ${f.file}:${f.line}.\n${f.quote}` : "",
      q.options.length ? `Possible answers: ${q.options.join(" / ")}.` : "",
      "Answer in one or two sentences, and say how sure you are.",
    ]
      .filter(Boolean)
      .join("\n\n");
    const ok = await copyText(t);
    toast(ok ? "Question copied. Paste it into your AI, then paste the reply here." : "Couldn't copy", !ok);
    if (ok) setBy("your AI");
  };

  if (q.status !== "open") {
    return (
      <div className="q">
        <h4>
          <span className="muted">Q{n}. </span>
          {q.text}
        </h4>
        <div className="answered">
          <Icon name="checkCircle" />
          <span>
            {q.status === "skipped" ? (
              <>Skipped. Assumption kept: {q.assumption}</>
            ) : (
              <>
                “{q.answer}” <span className="muted">answered by {q.answered_by || "you"}, included in the verdict</span>
                {!state.verdict.waiting_on.includes(q.id) && (
                  <span className="effect">
                    Effect: the verdict no longer waits on this question{state.verdict.provisional ? "" : ` and is now final (${state.verdict.label})`}.
                  </span>
                )}
              </>
            )}
          </span>
        </div>
        {q.status === "answered" && <AnswerEffects q={q} state={state} before={before} />}
      </div>
    );
  }

  return (
    <div className="q">
      <h4>
        <span className="muted">Q{n}. </span>
        {q.text}
      </h4>
      {q.why && <p className="why">{q.why}</p>}
      {q.options.length > 0 && (
        <div className="opts" role="group" aria-label="Answers">
          {q.options.map((o) => (
            <button key={o} className="opt" aria-pressed={pick === o && !text.trim()} onClick={() => (setPick(o), setText(""))}>
              {o}
            </button>
          ))}
        </div>
      )}
      <textarea
        rows={2}
        value={text}
        onChange={(e) => setText(e.target.value)}
        placeholder="Or type an answer, or paste one from your AI"
        aria-label={`Answer to question ${n}`}
      />
      <div className="row wrap" style={{ marginTop: 10, gap: 10 }}>
        <div className="seg-ctl" role="group" aria-label="Answered by">
          <button aria-pressed={by === "you"} onClick={() => setBy("you")}>Me</button>
          <button aria-pressed={by === "your AI"} onClick={() => setBy("your AI")}>My AI</button>
        </div>
        <label className="check-label">
          <input type="checkbox" checked={remember} onChange={(e) => setRemember(e.target.checked)} />
          Remember for this repo
        </label>
      </div>
      <div className="row wrap" style={{ marginTop: 12 }}>
        <button className="btn primary" disabled={!answer || busy} onClick={() => send(false)}>
          <Icon name="send" /> Send answer
        </button>
        <button className="btn" onClick={copyForAi}>
          <Icon name="copy" /> Copy for my AI
        </button>
        <button className="btn ghost" disabled={busy} onClick={() => send(true)}>
          Skip
        </button>
      </div>
      {q.assumption && <p className="assume">If unanswered: {q.assumption}</p>}
    </div>
  );
}

interface Snap {
  severity: Severity;
  status: string;
}

/**
 * After an answer, list the findings it touched: what changed (from the state before the answer,
 * or from the question's declared effects after a reload) and what stayed. A severity that changed
 * while the reader watches gets a short highlight.
 */
function AnswerEffects({ q, state, before }: { q: Question; state: ReviewState; before: Record<string, Snap> | null }) {
  const declared = q.effects?.[q.answer] || {};
  const ids = Array.from(new Set([...q.affects, ...Object.keys(declared)]));
  const rows = ids
    .map((id) => ({ f: state.findings.find((x) => x.id === id), b: before?.[id], eff: declared[id] || {} }))
    .filter((r): r is { f: Finding; b: Snap | undefined; eff: Record<string, unknown> } => !!r.f);
  const [flash, setFlash] = useState<Set<string>>(new Set());
  const flashed = useRef<Set<string>>(new Set());
  const sig = rows.map((r) => `${r.f.id}:${r.f.severity}:${r.f.status}`).join("|");
  useEffect(() => {
    const fresh = rows.filter((r) => r.b && (r.b.severity !== r.f.severity || r.b.status !== r.f.status) && !flashed.current.has(r.f.id)).map((r) => r.f.id);
    if (!fresh.length) return;
    fresh.forEach((id) => flashed.current.add(id));
    setFlash((cur) => new Set([...cur, ...fresh]));
    const t = window.setTimeout(() => setFlash(new Set()), 2600);
    return () => clearTimeout(t);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sig]);
  if (!rows.length) return null;
  return (
    <div className="q-effects" aria-live="polite">
      <div className="q-effects-h">Findings this answer touched</div>
      {rows.map(({ f, b, eff }) => {
        const name = f.n ? `Finding ${f.n}` : "Draft finding";
        const sevFrom = b && b.severity !== f.severity ? b.severity : null;
        const statusFrom = b && b.status !== f.status ? b.status : null;
        const declaredSev = !b && typeof eff.severity === "string" ? (eff.severity as Severity) : null;
        const changed = !!(sevFrom || statusFrom || declaredSev);
        return (
          <div key={f.id} className={`q-effect ${changed ? "changed" : ""} ${flash.has(f.id) ? "flash" : ""}`}>
            <span className="q-effect-name">
              {name}
              <span className="muted">: {f.title}</span>
            </span>
            <span className="q-effect-what">
              {sevFrom ? (
                <>
                  <SevChip sev={sevFrom} />
                  <Icon name="arrowRight" />
                  <SevChip sev={f.severity} />
                </>
              ) : declaredSev ? (
                <>
                  <span className="muted">severity set to</span> <SevChip sev={declaredSev} />
                </>
              ) : (
                <>
                  <span className="muted">stays</span> <SevChip sev={f.severity} />
                </>
              )}
              {statusFrom && (
                <span className="muted">
                  {" "}
                  · {statusFrom} to {f.status}
                </span>
              )}
            </span>
          </div>
        );
      })}
    </div>
  );
}
