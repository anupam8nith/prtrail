import { useEffect, useState } from "react";
import { api, isMock } from "../lib/api";
import { duration, shortModel, usd } from "../lib/format";
import type { SessionSummary, Stats, TargetStatus } from "../types";
import { Icon } from "../components/Icon";
import type { Theme } from "../lib/theme";
import { TopbarBase } from "./Sessions";

const SINCE = [
  { v: "", text: "All time" },
  { v: "7d", text: "Last 7 days" },
  { v: "30d", text: "Last 30 days" },
  { v: "90d", text: "Last 90 days" },
];

const pct = (x: number | null | undefined) => (x == null ? "n/a" : `${Math.round(x * 100)}%`);
const num = (x: number | null | undefined, d = 1) => (x == null ? "n/a" : String(Number(x.toFixed(d))));
const dur = (s: number | null | undefined) => (s == null ? "n/a" : duration(s));
const money = (x: number | null | undefined) => (x == null ? "n/a" : usd(x));

function TargetChip({ status, text }: { status: TargetStatus; text: string }) {
  const cls = status === "met" ? "ok" : status === "not met" ? "bad" : "outline";
  const word = status === "met" ? "on target" : status === "not met" ? "off target" : "no data yet";
  return (
    <span className={`chip ${cls}`} title={text}>
      {status === "met" && <Icon name="check" />}
      {word}
    </span>
  );
}

function Tile({ k, icon, v, s, children }: { k: string; icon: string; v: string; s?: React.ReactNode; children?: React.ReactNode }) {
  return (
    <div className="card stat stat-tile">
      <div className="k">
        <Icon name={icon} /> {k}
      </div>
      <div className="v">{v}</div>
      {s && <div className="s">{s}</div>}
      {children}
    </div>
  );
}

export function StatsScreen({ theme, toggleTheme }: { theme: Theme; toggleTheme: () => void }) {
  const [repo, setRepo] = useState("");
  const [since, setSince] = useState("");
  const [repos, setRepos] = useState<string[]>([]);
  const [stats, setStats] = useState<Stats | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    document.title = "Stats · prtrail";
    api
      .listSessions()
      .then((items: SessionSummary[]) => setRepos([...new Set(items.map((s) => s.repo).filter(Boolean))].sort()))
      .catch(() => {});
  }, []);

  useEffect(() => {
    let alive = true;
    setError(null);
    api
      .stats({ repo, since })
      .then((s) => alive && setStats(s))
      .catch((e: Error) => alive && setError(e.message));
    return () => {
      alive = false;
    };
  }, [repo, since]);

  const s = stats;
  return (
    <>
      <header className="topbar">
        <TopbarBase theme={theme} toggleTheme={toggleTheme}>
          <span className="crumb-sep">/</span>
          <span className="subtle" style={{ fontWeight: 560, flex: 1 }}>Stats</span>
          {isMock && <span className="chip warn">sample data</span>}
        </TopbarBase>
      </header>
      <main className="page" style={{ maxWidth: 1240 }}>
        <div className="sessions-hero">
          <div>
            <h1>Your stats</h1>
            <p>Computed on this machine from your saved reviews. Nothing is sent anywhere. Demo replays are not counted.</p>
          </div>
          <div className="row stats-filters">
            <label className="sr-only" htmlFor="stats-repo">Repo</label>
            <select id="stats-repo" value={repo} onChange={(e) => setRepo(e.target.value)}>
              <option value="">All repos</option>
              {repos.map((r) => (
                <option key={r} value={r}>{r}</option>
              ))}
            </select>
            <label className="sr-only" htmlFor="stats-since">Time window</label>
            <select id="stats-since" value={since} onChange={(e) => setSince(e.target.value)}>
              {SINCE.map((o) => (
                <option key={o.v} value={o.v}>{o.text}</option>
              ))}
            </select>
          </div>
        </div>

        {error && (
          <div className="banner" role="alert">
            <Icon name="plug" />
            <span className="grow">Can't load stats ({error}). Is <code className="inline">prtrail</code> still running?</span>
          </div>
        )}

        {!s && !error && (
          <div className="stat-grid">
            {[0, 1, 2, 3].map((i) => (
              <div key={i} className="card skeleton" style={{ height: 118 }} />
            ))}
          </div>
        )}

        {s && s.reviews === 0 && (
          <div className="card">
            <div className="empty">
              <h3>No reviews to count yet</h3>
              <p>
                Stats start with your first real review: <code className="inline">prtrail review &lt;PR&gt;</code>. Mark findings Useful, Not useful,
                Intended trade-off or Nit as you read, and the false positive and action rates fill in here.
              </p>
            </div>
          </div>
        )}

        {s && s.reviews > 0 && (
          <>
            <h2 className="stats-h">Quality</h2>
            <div className="stat-grid">
              <Tile k="False positive rate" icon="target" v={pct(s.feedback.false_positive_rate)}
                s={<>Not useful plus Nit, of {s.feedback.rated} finding{s.feedback.rated === 1 ? "" : "s"} you rated. Target 20% or less now, 10% goal.</>}>
                <div className="tile-foot">
                  <TargetChip status={s.targets.false_positive_rate.status} text="20% or less" />
                  {s.targets.false_positive_rate.status === "met" && s.targets.false_positive_rate.goal_status !== "met" && (
                    <span className="muted">goal is 10%</span>
                  )}
                </div>
              </Tile>
              <Tile k="Action rate" icon="checkCircle" v={pct(s.feedback.action_rate)}
                s={<>Useful or addressed in a later review: {s.feedback.acted} of {s.feedback.shown_in_measured_reviews} shown, {s.feedback.addressed} addressed. Target over 50%.</>}>
                <div className="tile-foot">
                  <TargetChip status={s.targets.action_rate.status} text="over 50%" />
                </div>
              </Tile>
              <Tile k="Intended trade-offs" icon="scale" v={pct(s.feedback.trade_off_share)} s="Of the findings you rated. Real, but done on purpose: a Teach rule may help." />
              <Tile k="Can't judge" icon="halfCircle" v={pct(s.verdicts.cant_judge_rate)}
                s={<>{s.verdicts.cant_judge} of {s.finished} finished. Mean logic coverage {pct(s.verdicts.mean_coverage)}.</>} />
            </div>

            <h2 className="stats-h">Time and cost</h2>
            <div className="stat-grid">
              <Tile k="Reviews" icon="pr" v={String(s.reviews)} s={`${s.finished} finished`} />
              <Tile k="Review time" icon="clock" v={dur(s.time_seconds.median)} s={`median, p90 ${dur(s.time_seconds.p90)}`} />
              <Tile k="Cost per review" icon="coin" v={money(s.cost_usd.median)} s={`median, p90 ${money(s.cost_usd.p90)}, ${money(s.cost_usd.total)} in all`} />
              <Tile k="Estimate vs actual" icon="gauge"
                v={s.estimate.reviews ? `${s.estimate.within} of ${s.estimate.reviews}` : "n/a"}
                s={s.estimate.reviews
                  ? <>in the estimated range; {s.estimate.over} over, {s.estimate.under} under. Actual is {pct(s.estimate.median_actual_over_high)} of the high end.</>
                  : "Estimates are saved with each new review."} />
            </div>

            <h2 className="stats-h">Findings and questions</h2>
            <div className="stat-grid">
              <Tile k="Shown per review" icon="finding" v={num(s.findings.shown_per_review)} s={`${s.findings.shown_total} shown in finished reviews`} />
              <Tile k="Duplicates merged" icon="layers" v={num(s.findings.duplicates_merged_per_review)} s={`per review, ${s.findings.duplicates_merged_total} in all`} />
              <Tile k="Questions answered" icon="message" v={`${s.questions.answered} of ${s.questions.asked}`}
                s={`${s.questions.skipped} skipped, ${s.questions.changed_a_finding} answer${s.questions.changed_a_finding === 1 ? "" : "s"} changed a finding`} />
              <Tile k="Feedback given" icon="reply" v={String(s.feedback.rated)}
                s={`Useful ${s.feedback.counts.useful}, Not useful ${s.feedback.counts["not-useful"]}, Trade-off ${s.feedback.counts["trade-off"]}, Nit ${s.feedback.counts.nit}`} />
            </div>

            <section className="card" style={{ marginTop: 18 }}>
              <div className="card-h">
                <h3>By backend and model</h3>
                <span className="aside">medians over finished reviews</span>
              </div>
              <div className="card-b table-scroll" style={{ paddingTop: 6 }}>
                <table className="table">
                  <thead>
                    <tr>
                      <th>Backend</th>
                      <th>Model</th>
                      <th style={{ textAlign: "right" }}>Reviews</th>
                      <th style={{ textAlign: "right" }}>Median time</th>
                      <th style={{ textAlign: "right" }}>Median cost</th>
                      <th style={{ textAlign: "right" }}>Total</th>
                    </tr>
                  </thead>
                  <tbody>
                    {s.by_backend.map((b) => (
                      <tr key={`${b.backend}-${b.model}`}>
                        <td className="k">{b.backend === "claude-code" ? "Claude Code" : b.backend === "codex" ? "Codex" : b.backend === "api" ? "API" : b.backend}</td>
                        <td>{b.model === "unknown" ? <span className="muted">unknown</span> : shortModel(b.model)}</td>
                        <td style={{ textAlign: "right" }} className="tnum">{b.reviews}</td>
                        <td style={{ textAlign: "right" }} className="tnum">{dur(b.median_seconds)}</td>
                        <td style={{ textAlign: "right" }} className="tnum">{money(b.median_usd)}</td>
                        <td style={{ textAlign: "right" }} className="tnum muted">{money(b.total_usd)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </section>

            <p className="muted stats-note">
              Action rate counts the {s.feedback.measured_reviews} review{s.feedback.measured_reviews === 1 ? "" : "s"} you gave feedback on or reviewed again.
              A finding is addressed when its lines changed before a later review of the same PR.
              {s.filters.replays_left_out ? ` ${s.filters.replays_left_out} demo replay${s.filters.replays_left_out === 1 ? "" : "s"} left out.` : ""} Same numbers
              in the terminal: <code className="inline">prtrail stats</code>.
            </p>
          </>
        )}
      </main>
    </>
  );
}
