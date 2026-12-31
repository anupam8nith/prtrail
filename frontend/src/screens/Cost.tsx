import { duration, phaseName, shortModel, tokens, usd } from "../lib/format";
import type { ReviewState } from "../types";
import { Icon } from "../components/Icon";
import { Ring } from "../components/ui";

export function CostTab({ state }: { state: ReviewState }) {
  const c = state.cost;
  const r = state.run;
  const cacheRatio = c.tokens_in ? c.cache_read / c.tokens_in : 0;
  const maxUsd = Math.max(...c.by_phase.map((p) => p.usd), 0.01);
  const wall = r.started_at && r.finished_at ? (Date.parse(r.finished_at) - Date.parse(r.started_at)) / 1000 : 0;
  const budgetUsed = r.budget_usd ? c.usd / r.budget_usd : 0;
  return (
    <main className="page" style={{ maxWidth: 1240 }}>
      <div className="page-h">
        <div>
          <h2>Cost and queue</h2>
          <p>What this review spent, where, and on which model. Each finding also shows the model that produced it.</p>
        </div>
      </div>

      <div className="grid-3" style={{ marginBottom: 18, gridTemplateColumns: "repeat(4, minmax(0,1fr))" }}>
        <div className="card stat">
          <div className="k"><Icon name="coin" /> Total cost</div>
          <div className="v">{usd(c.usd)}</div>
          <div className="s">
            {Math.round(budgetUsed * 100)}% of a {usd(r.budget_usd)} cap
          </div>
          <div className="progress" style={{ marginTop: 10 }}>
            <i style={{ width: `${Math.min(100, budgetUsed * 100)}%`, background: budgetUsed > 0.9 ? "var(--high-solid)" : undefined }} />
          </div>
        </div>
        <div className="card stat">
          <div className="k"><Icon name="clock" /> Model time</div>
          <div className="v">{duration(c.seconds)}</div>
          <div className="s">{r.status !== "done" ? "so far, added up over parallel calls" : wall > 0 ? `added up over parallel calls, ${duration(wall)} from start to finish` : "added up over parallel calls"}</div>
        </div>
        <div className="card stat">
          <div className="k"><Icon name="layers" /> Tokens</div>
          <div className="v">{tokens(c.tokens_in)} <span style={{ fontSize: 15, color: "var(--text-3)", fontWeight: 500 }}>in</span></div>
          <div className="s">{tokens(c.tokens_out)} out</div>
        </div>
        <div className="card stat cache-ring">
          <Ring value={cacheRatio} size={64} stroke={7} color="var(--better-solid)" />
          <div>
            <div className="k">Cache hits</div>
            <div className="v" style={{ marginTop: 2 }}>{Math.round(cacheRatio * 100)}%</div>
            <div className="s">{tokens(c.cache_read)} read from cache</div>
          </div>
        </div>
      </div>

      <div className="grid-2" style={{ gridTemplateColumns: "minmax(0, 1.6fr) minmax(0, 1fr)" }}>
        <section className="card">
          <div className="card-h">
            <h3>By phase</h3>
            <span className="aside">dollars and seconds</span>
          </div>
          <div className="card-b phase-bars">
            {c.by_phase.length === 0 && <p className="muted">Phases appear as the review runs.</p>}
            {c.by_phase.map((p) => (
              <div key={p.phase} className="phase-bar">
                <span>{phaseName[p.phase] || p.phase}</span>
                <span className="track"><i style={{ width: `${(p.usd / maxUsd) * 100}%`, opacity: p.usd ? 1 : 0.25 }} /></span>
                <span className="usd">{usd(p.usd)}</span>
                <span className="sec">{duration(p.seconds)}</span>
              </div>
            ))}
          </div>
        </section>
        <section className="card">
          <div className="card-h">
            <h3>Model per phase</h3>
          </div>
          <div className="card-b" style={{ paddingTop: 6 }}>
            <table className="table">
              <thead>
                <tr><th>Phase</th><th>Model</th><th style={{ textAlign: "right" }}>Tokens in / out</th></tr>
              </thead>
              <tbody>
                {c.by_phase.map((p) => (
                  <tr key={p.phase}>
                    <td className="k">{phaseName[p.phase] || p.phase}</td>
                    <td>{p.model ? shortModel(p.model) : <span className="muted">no model, rules only</span>}</td>
                    <td style={{ textAlign: "right" }} className="muted">{p.tokens_in ? `${tokens(p.tokens_in)} / ${tokens(p.tokens_out)}` : "0"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </section>
      </div>

      <section className="card" style={{ marginTop: 18 }}>
        <div className="card-h">
          <h3>Queue</h3>
          <span className="aside">run {r.id} · {r.mode} mode · {r.effort} effort</span>
        </div>
        <div className="card-b row wrap" style={{ gap: 16 }}>
          {r.message ? (
            <span className="row"><span className="pulse on warn" /> <span style={{ color: "var(--unknown-fg)", fontWeight: 560 }}>{r.message}</span></span>
          ) : r.status === "running" ? (
            <span className="row"><span className="pulse on" /> Running: {phaseName[r.phase]}. No rate limits right now.</span>
          ) : (
            <span className="row"><Icon name="checkCircle" /> {r.status === "done" ? "Finished. Nothing waiting." : `Status: ${r.status}`}</span>
          )}
          {r.started_at && <span className="muted" style={{ marginLeft: "auto" }}>started {new Date(r.started_at).toLocaleString()}</span>}
        </div>
      </section>
    </main>
  );
}
