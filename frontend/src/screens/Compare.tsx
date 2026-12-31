import { useEffect, useMemo, useState } from "react";
import { api, type RerunChoice } from "../lib/api";
import { go } from "../lib/route";
import { duration, pct, phaseActivity, shortModel, usd } from "../lib/format";
import { Md } from "../lib/md";
import type { Compare, CompareGroup, CompareItem, CompareRun, Finding, RerunPlan, ReviewState } from "../types";
import { Icon } from "../components/Icon";
import { SevChip, StatusChip, VerdictChip } from "../components/ui";

const GROUPS: CompareGroup[] = ["both", "settled", "only_a", "only_b"];

const backendLabel = (b: string) => (b === "api" ? "API key" : b === "codex" ? "Codex" : b === "claude-code" ? "Claude Code" : b);

const EFFORT_TEXT: Record<string, string> = { low: "Low", medium: "Medium", high: "High", xhigh: "Extra high", max: "Max" };

function runName(c: Compare, id: string): string {
  const r = c.runs.find((x) => x.id === id);
  const other = c.runs.find((x) => x.id !== id);
  if (!r) return `run ${id}`;
  let n = shortModel(r.model);
  if (other && other.model === r.model) n += `, ${r.effort}`;
  return n;
}

function groupTitle(c: Compare, g: CompareGroup): string {
  if (g === "both") return "Both found";
  if (g === "settled") return "Settled by a cross-check";
  if (g === "only_a") return `Only ${runName(c, c.a)}`;
  return `Only ${runName(c, c.b)}`;
}

function groupHelp(c: Compare, g: CompareGroup): string {
  if (g === "both") return "Each run found these on its own, so confidence goes up one step. Agreement is a hint, not proof: each still needs its own check.";
  if (g === "settled") return "Only one run found these. The other run's model checked each one fresh, seeing only the claim and the code, and gave a clear answer.";
  const run = g === "only_a" ? c.a : c.b;
  return `Only run ${run} found these, and no cross-check settled them. Read them yourself: this is where the two models really disagree.`;
}

export function CompareTab({ state, sessionId, goStep }: { state: ReviewState; sessionId: string; goStep: (id: string) => void }) {
  const c = state.compare || null;
  const [asking, setAsking] = useState(false);
  const running = c && (c.status === "running" || c.status === "reconciling");
  const showForm = !running && (asking || !c || c.status === "failed");

  return (
    <main className="page" style={{ maxWidth: 1240 }}>
      <div className="page-h">
        <div>
          <h2>Second opinion</h2>
          <p>Review the same commits again with another model or effort. The second run is blind: it never sees this review's findings, verdict or notes. Then see where the two agree and where they don't.</p>
        </div>
        {c && c.status === "done" && !asking && (
          <div className="aside">
            <button className="btn" onClick={() => setAsking(true)}>
              <Icon name="history" /> New second opinion
            </button>
          </div>
        )}
      </div>
      {c && c.status === "failed" && (
        <div className="callout cmp-callout warn" role="status">
          <Icon name="info" />
          <span>{c.message || "The last second opinion did not finish."} Run A is unchanged.</span>
        </div>
      )}
      {showForm && <SecondOpinionForm state={state} sessionId={sessionId} replaces={!!c && c.status === "done"} onCancel={c && c.status === "done" ? () => setAsking(false) : undefined} onStarted={() => setAsking(false)} />}
      {running && <Running state={state} c={c} />}
      {c && c.status === "done" && !asking && <Comparison state={state} c={c} sessionId={sessionId} goStep={goStep} />}
    </main>
  );
}

// ---------------------------------------------------------------------------
// Ask for a second opinion: choose, see the estimate, then start
// ---------------------------------------------------------------------------

function SecondOpinionForm({ state, sessionId, replaces, onCancel, onStarted }: { state: ReviewState; sessionId: string; replaces: boolean; onCancel?: () => void; onStarted: () => void }) {
  const [choice, setChoice] = useState<RerunChoice>({});
  const [plan, setPlan] = useState<RerunPlan | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [starting, setStarting] = useState(false);

  useEffect(() => {
    let live = true;
    setLoading(true);
    const t = window.setTimeout(() => {
      api
        .rerunPlan(sessionId, choice)
        .then((p) => {
          if (!live) return;
          setPlan(p);
          setError(null);
        })
        .catch((e: Error) => live && setError(e.message || "Could not get an estimate."))
        .finally(() => live && setLoading(false));
    }, 150);
    return () => {
      live = false;
      clearTimeout(t);
    };
  }, [sessionId, choice.model, choice.effort, choice.backend]);

  const est = plan?.estimate;
  const backend = choice.backend || plan?.defaults.backend || "api";
  const model = choice.model || plan?.default_model_by_backend?.[backend] || plan?.defaults.model || "";
  const effort = choice.effort || plan?.defaults.effort || state.run.effort;
  const models = plan?.models_by_backend?.[backend] || plan?.models || [model];
  const cli = backend === "claude-code" || backend === "codex";
  const sameAsA = plan && model === plan.run_a.model && effort === plan.run_a.effort;

  const start = async () => {
    setStarting(true);
    setError(null);
    try {
      await api.startRerun(sessionId, { model, effort, backend });
      onStarted();
    } catch (e) {
      setError((e as Error).message || "Could not start the second opinion.");
    } finally {
      setStarting(false);
    }
  };

  return (
    <section className="card cmp-form">
      <div className="card-h">
        <h3>Ask for a second opinion</h3>
        {plan && <span className="aside">run A: {shortModel(plan.run_a.model)}, {plan.run_a.effort} effort</span>}
      </div>
      <div className="card-b cmp-form-b">
        <div className="cmp-choices">
          <div>
            <label className="field-l" htmlFor="cmp-model">Model</label>
            <select id="cmp-model" className="cmp-select" value={model} onChange={(e) => setChoice((c) => ({ ...c, model: e.target.value }))} disabled={!plan}>
              {models.map((m) => (
                <option key={m} value={m}>
                  {shortModel(m)}
                  {plan && m === plan.run_a.model ? " (same as run A)" : ""}
                </option>
              ))}
            </select>
          </div>
          <div>
            <span className="field-l">Effort</span>
            <div className="seg-ctl" role="group" aria-label="Effort">
              {(plan?.efforts || ["low", "medium", "high"]).map((e) => (
                <button key={e} aria-pressed={effort === e} onClick={() => setChoice((c) => ({ ...c, effort: e }))} disabled={!plan}>
                  {EFFORT_TEXT[e] || e}
                </button>
              ))}
            </div>
          </div>
          <div>
            <span className="field-l">Runs on</span>
            <div className="seg-ctl" role="group" aria-label="Backend">
              {(plan?.backends || ["api", "claude-code"]).map((b) => (
                <button key={b} aria-pressed={backend === b} onClick={() => setChoice((c) => ({ ...c, backend: b, model: undefined }))} disabled={!plan}>
                  {backendLabel(b)}
                </button>
              ))}
            </div>
          </div>
        </div>

        <div className={`cmp-estimate ${loading ? "loading" : ""}`} aria-live="polite">
          <span className="eyebrow"><Icon name="coin" /> Estimate, before anything is spent</span>
          {est ? (
            <>
              <div className="cmp-est-row">
                <span className="big">
                  {usd(est.usd[0])} to {usd(est.usd[1])}
                  {cli && <small> at API prices</small>}
                </span>
                <span className="muted">
                  <Icon name="clock" /> {duration(est.seconds[0])} to {duration(est.seconds[1])}
                </span>
              </div>
              <p className="cmp-doubles">{est.doubles}</p>
              {backend === "claude-code" && <p className="muted cmp-small">On a Claude plan this draws on your plan's usage limits instead of billing you.</p>}
              {backend === "codex" && <p className="muted cmp-small">Runs on OpenAI models through your Codex CLI. On a ChatGPT plan this draws on your plan's Codex usage limits instead of billing you.</p>}
              {plan?.hint && backend !== "codex" && <p className="muted cmp-small">{plan.hint}</p>}
              {sameAsA && <p className="muted cmp-small">Same model and effort as run A: useful to see how stable the review is, but a different model disagrees more usefully.</p>}
            </>
          ) : (
            <span className="muted">{error ? "" : "Working out the estimate..."}</span>
          )}
        </div>

        {plan && !plan.can_run && plan.problem && (
          <div className="callout cmp-callout warn">
            <Icon name="info" />
            <span>{plan.problem}</span>
          </div>
        )}
        {error && (
          <div className="callout cmp-callout warn" role="alert">
            <Icon name="info" />
            <span>{error}</span>
          </div>
        )}

        <div className="row cmp-actions">
          <button className="btn primary" onClick={start} disabled={!plan || !plan.can_run || loading || starting || !est}>
            <Icon name="play" />
            {starting ? "Starting..." : `Start second opinion${est ? `, up to ${usd(est.usd[1])}` : ""}`}
          </button>
          {onCancel && (
            <button className="btn ghost" onClick={onCancel}>
              Cancel
            </button>
          )}
          {replaces && <span className="muted cmp-small">This replaces the comparison below. Run A stays as it is.</span>}
        </div>
        <p className="muted cmp-small">
          From the terminal: <code className="inline">prtrail rerun {state.pr.number ?? sessionId} --model {model.replace(/^claude-/, "").split("-")[0] || "opus"} --effort {effort}</code>
        </p>
      </div>
    </section>
  );
}

// ---------------------------------------------------------------------------
// While run B works
// ---------------------------------------------------------------------------

function Running({ state, c }: { state: ReviewState; c: Compare }) {
  const b = state.other_runs?.[c.b];
  const steps = b?.steps || [];
  const done = steps.filter((s) => s.status === "checked").length;
  const planned = Number(b?.run.manifest?.steps_planned) || steps.length;
  const lines = (b?.narration || []).slice(-4);
  const what = c.status === "reconciling" ? "Comparing the two runs and cross-checking disagreements" : phaseActivity[b?.run.phase || ""] || "Working";
  return (
    <section className="card">
      <div className="card-h">
        <span className="pulse on" />
        <h3>{what}</h3>
        <span className="aside">
          run {c.b}: {b ? `${shortModel(b.run.model)}, ${b.run.effort} effort` : "starting"} · {usd(b?.cost.usd || 0)} so far
        </span>
      </div>
      <div className="card-b">
        {planned > 0 && (
          <>
            <div className="row" style={{ justifyContent: "space-between", fontSize: 13 }}>
              <span>
                {done} of {planned} steps reviewed
              </span>
              <span className="muted">same steps as run A</span>
            </div>
            <div className="progress" style={{ marginTop: 8 }}>
              <i style={{ width: `${Math.min(100, (done / Math.max(planned, 1)) * 100)}%` }} />
            </div>
          </>
        )}
        {b?.run.message && <p className="cmp-small" style={{ color: "var(--unknown-fg)", marginTop: 12 }}>{b.run.message}</p>}
        {lines.length > 0 && (
          <ul className="cmp-feed">
            {lines.map((n) => (
              <li key={n.seq} className={n.kind}>
                {n.text}
              </li>
            ))}
          </ul>
        )}
        <p className="muted cmp-small" style={{ marginTop: 12 }}>You can keep reading run A while this runs. Nothing here changes it.</p>
      </div>
    </section>
  );
}

// ---------------------------------------------------------------------------
// The comparison
// ---------------------------------------------------------------------------

function Comparison({ state, c, sessionId, goStep }: { state: ReviewState; c: Compare; sessionId: string; goStep: (id: string) => void }) {
  const counts = c.counts || {};
  const total = GROUPS.reduce((n, g) => n + (counts[g] || 0), 0);
  const both = counts.both || 0;
  const open = (counts.only_a || 0) + (counts.only_b || 0);
  const totalUsd = c.runs.reduce((n, r) => n + (r.usd || 0), 0) + (c.cost?.usd || 0);
  return (
    <>
      <section className="card cmp-summary">
        <div className="card-b cmp-summary-b">
          <div>
            <span className="eyebrow">Reconciled verdict</span>
            <div style={{ marginTop: 8 }}>
              <VerdictChip label={c.verdict.label} size="lg" provisional={c.verdict.provisional} />
            </div>
            <p className="cmp-rule">{c.verdict.rule}</p>
          </div>
          <div className="cmp-agree">
            <span className="eyebrow">Agreement</span>
            <span className="big">
              {total ? `${both} of ${total}` : "Nothing to compare"}
              {total > 0 && <small>findings found by both runs</small>}
            </span>
            {total > 0 && (
              <div className="cmp-bar" aria-hidden="true">
                {GROUPS.map((g) => (counts[g] ? <i key={g} className={`g-${g}`} style={{ flex: counts[g] }} title={`${groupTitle(c, g)}: ${counts[g]}`} /> : null))}
              </div>
            )}
            <span className="muted cmp-small">
              {counts.settled || 0} settled by a cross-check · {open} still open
            </span>
          </div>
        </div>
      </section>

      <div className="cmp-cols">
        {c.runs.map((r) => (
          <RunColumn key={r.id} r={r} c={c} />
        ))}
      </div>

      {GROUPS.map((g) => {
        const items = c.items.filter((i) => i.group === g);
        if (!items.length) return null;
        return (
          <section key={g} className={`card cmp-group g-${g}`}>
            <div className="card-h">
              <span className={`cmp-dot g-${g}`} aria-hidden="true" />
              <h3>
                {groupTitle(c, g)} <span className="muted">({items.length})</span>
              </h3>
            </div>
            <p className="cmp-group-help">{groupHelp(c, g)}</p>
            <div>
              {items.map((it) => (
                <ItemRow key={it.id} it={it} c={c} state={state} goStep={goStep} />
              ))}
            </div>
          </section>
        );
      })}
      {total === 0 && (
        <div className="card">
          <div className="empty">
            <h3>Neither run showed a finding</h3>
            <p>Both reviews passed the code. Check coverage on each run before you trust that.</p>
          </div>
        </div>
      )}

      {c.check_changes.length > 0 && (
        <section className="card" style={{ marginTop: 18 }}>
          <div className="card-h">
            <h3>Score checks answered differently</h3>
            <span className="aside">why the scores differ</span>
          </div>
          <div className="card-b" style={{ paddingTop: 6 }}>
            <table className="table">
              <thead>
                <tr>
                  <th>Check</th>
                  <th>{runName(c, c.a)}</th>
                  <th>{runName(c, c.b)}</th>
                </tr>
              </thead>
              <tbody>
                {c.check_changes.map((x) => (
                  <tr key={x.id}>
                    <td className="k">{x.text}</td>
                    <td>{yn(x.a)}</td>
                    <td>{yn(x.b)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </section>
      )}

      <p className="muted cmp-small" style={{ marginTop: 16 }}>
        Cross-checks cost {usd(c.cost?.usd || 0)}. Both runs and the cross-checks together: {usd(totalUsd)}. Terminal: <code className="inline">prtrail compare {state.pr.number ?? sessionId}</code>
      </p>
    </>
  );
}

const yn = (v: boolean | null) => (v === true ? "yes" : v === false ? "no" : <span className="muted">not checked</span>);

function RunColumn({ r, c }: { r: CompareRun; c: Compare }) {
  const cov = r.logic_lines_total ? pct(r.logic_lines_done, r.logic_lines_total) : null;
  return (
    <section className="card cmp-run">
      <div className="card-h">
        <span className="cmp-run-id">{r.id}</span>
        <h3>{runName(c, r.id)}</h3>
        <span className="aside">
          {r.effort} effort{r.backend === "claude-code" || r.backend === "codex" ? ` · ${backendLabel(r.backend)}` : ""}
        </span>
      </div>
      <div className="card-b">
        <VerdictChip label={r.verdict.label} provisional={r.verdict.provisional} />
        <dl className="cmp-kv">
          <dt>Implementation</dt>
          <dd>{r.implementation ?? "not scored"}</dd>
          <dt>Simplicity</dt>
          <dd>{r.simplicity ?? "not scored"}</dd>
          <dt>Logic coverage</dt>
          <dd>{cov != null ? `${cov}% (${r.logic_lines_done}/${r.logic_lines_total})` : "n/a"}</dd>
          <dt>Findings shown</dt>
          <dd>{r.shown}</dd>
          <dt>Cost and time</dt>
          <dd>
            {usd(r.usd)}
            {r.backend === "claude-code" || r.backend === "codex" ? " (estimate)" : ""}, {duration(r.seconds)}
          </dd>
        </dl>
      </div>
    </section>
  );
}

function ItemRow({ it, c, state, goStep }: { it: CompareItem; c: Compare; state: ReviewState; goStep: (id: string) => void }) {
  const [open, setOpen] = useState(false);
  const fa = useMemo(() => (it.a ? state.findings.find((f) => f.id === it.a) : undefined), [state.findings, it.a]);
  const fb = useMemo(() => (it.b ? state.other_runs?.[c.b]?.findings.find((f) => f.id === it.b) : undefined), [state.other_runs, c.b, it.b]);
  const openInA = () => {
    if (!fa) return;
    sessionStorage.setItem("prtrail.focus", fa.id);
    go({ name: "session", id: state.id, tab: "findings" });
  };
  const where = it.line ? `${it.file}:${it.line}` : it.file;
  const xc = it.cross_check;
  return (
    <div className={`cmp-item ${it.status === "demoted" ? "dropped" : ""}`}>
      <div className="cmp-item-main">
        <div className="cmp-item-head">
          <SevChip sev={it.severity} />
          <span className="t">{it.title}</span>
        </div>
        <div className="path">{where}</div>
        <p className="cmp-note">{it.note}</p>
        <div className="row wrap cmp-item-meta">
          <StatusChip status={it.status} />
          <span className="chip outline" title={`Confidence ${Math.round(it.confidence * 100)}%`}>
            {it.band} confidence
          </span>
          {it.a && <span className="chip outline">found by {runName(c, c.a)}</span>}
          {it.b && <span className="chip outline">found by {runName(c, c.b)}</span>}
        </div>
      </div>
      <div className="cmp-item-actions">
        {fa && (
          <button className="btn sm" onClick={openInA} title="Open this finding in run A's Findings view">
            <Icon name="finding" /> Run {c.a}'s finding
          </button>
        )}
        {fa?.step_id && (
          <button className="btn sm ghost" onClick={() => goStep(fa.step_id!)} title="Go to the step in the guided review">
            <Icon name="play" /> Step
          </button>
        )}
        {(fb || xc) && (
          <button className="btn sm ghost" onClick={() => setOpen((o) => !o)} aria-expanded={open}>
            <Icon name={open ? "down" : "chev"} /> {fb ? `Run ${c.b}'s finding` : "Cross-check"}
          </button>
        )}
      </div>
      {open && (
        <div className="cmp-detail">
          {fb && <FindingDetail f={fb} label={`Run ${c.b}, ${runName(c, c.b)}`} />}
          {xc && (
            <div className="cmp-xc">
              <span className="eyebrow">Cross-check by {shortModel(xc.model) || "the other model"}</span>
              <p>
                <b>{xcText(xc.verdict)}.</b> {xc.reason}
              </p>
              {xc.evidence.length > 0 && (
                <ul>
                  {xc.evidence.map((e) => (
                    <li key={e} className="path">{e}</li>
                  ))}
                </ul>
              )}
            </div>
          )}
        </div>
      )}
    </div>
  );
}

const xcText = (v: string) =>
  v === "real" ? "Real" : v === "likely_real" ? "Likely real" : v === "not_real" ? "Not real" : "Could not check";

function FindingDetail({ f, label }: { f: Finding; label: string }) {
  return (
    <div className="cmp-finding">
      <span className="eyebrow">{label}</span>
      <div className="t">{f.title}</div>
      {f.chain && (
        <div className="cmp-chain">
          <Md text={f.chain} />
        </div>
      )}
      {f.quote && <pre className="cmp-quote">{f.quote}</pre>}
      {f.status === "demoted" && f.demoted_reason && <p className="muted cmp-small">Not shown by run B: {f.demoted_reason}</p>}
      {f.checks_passed.length > 0 && <p className="muted cmp-small">{f.checks_passed.join(" · ")}</p>}
    </div>
  );
}
