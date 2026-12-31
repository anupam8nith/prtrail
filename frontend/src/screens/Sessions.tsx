import { useEffect, useState } from "react";
import { api, isMock } from "../lib/api";
import { href } from "../lib/route";
import { relTime } from "../lib/format";
import type { SessionSummary } from "../types";
import { BrandMark, Icon } from "../components/Icon";
import { VerdictChip } from "../components/ui";
import type { Theme } from "../lib/theme";

export function TopbarBase({ theme, toggleTheme, children }: { theme: Theme; toggleTheme: () => void; children?: React.ReactNode }) {
  return (
    <div className="topbar-row">
      <a className="brand" href={href({ name: "home" })} aria-label="prtrail, all reviews">
        <span className="brand-mark"><BrandMark /></span>
        prtrail
      </a>
      {children}
      <ThemeButton theme={theme} toggleTheme={toggleTheme} />
    </div>
  );
}

export function ThemeButton({ theme, toggleTheme }: { theme: Theme; toggleTheme: () => void }) {
  return (
    <button className="btn ghost icon" onClick={toggleTheme} aria-label={theme === "dark" ? "Switch to light theme" : "Switch to dark theme"} title="Toggle theme">
      <Icon name={theme === "dark" ? "sun" : "moon"} />
    </button>
  );
}

/** A PR's reviews together, newest PR first; each group lists its reviews newest first. */
export function groupSessions(items: SessionSummary[]): SessionSummary[][] {
  const groups = new Map<string, SessionSummary[]>();
  for (const s of items) {
    const k = s.group || s.id;
    const g = groups.get(k);
    if (g) g.push(s);
    else groups.set(k, [s]);
  }
  return [...groups.values()].map((g) => [...g].sort((a, b) => (b.created_at || "").localeCompare(a.created_at || "")));
}

function stepText(s: SessionSummary) {
  if (!s.steps_total) return s.status === "done" ? "finished" : "walking";
  if (s.position <= 0) return `not started, ${s.steps_total} step${s.steps_total === 1 ? "" : "s"}`;
  if (s.position >= s.steps_total) return s.steps_total === 1 ? "read the only step" : `read all ${s.steps_total} steps`;
  return `stopped at step ${s.position} of ${s.steps_total}`;
}

export function SessionsScreen({ theme, toggleTheme }: { theme: Theme; toggleTheme: () => void }) {
  const [sessions, setSessions] = useState<SessionSummary[] | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    document.title = "Your reviews · prtrail";
    let alive = true;
    const load = () =>
      api
        .listSessions()
        .then((s) => alive && (setSessions(s), setError(null)))
        .catch((e: Error) => alive && setError(e.message));
    load();
    const t = window.setInterval(load, 5000);
    return () => {
      alive = false;
      clearInterval(t);
    };
  }, []);

  return (
    <>
      <header className="topbar">
        <TopbarBase theme={theme} toggleTheme={toggleTheme}>
          <span className="crumb-sep">/</span>
          <span className="subtle" style={{ fontWeight: 560, flex: 1 }}>Reviews</span>
          {isMock && <span className="chip warn">sample data</span>}
          <a className="btn ghost sm" href={href({ name: "stats" })}>
            <Icon name="gauge" /> Stats
          </a>
        </TopbarBase>
      </header>
      <main className="page" style={{ maxWidth: 1240 }}>
        <div className="sessions-hero">
          <div>
            <h1>Your reviews</h1>
            <p>Every review is saved. Pick up where you stopped, at your own pace.</p>
          </div>
        </div>

        {error && (
          <div className="banner" role="alert">
            <Icon name="plug" />
            <span className="grow">Can't reach the prtrail server ({error}). Is <code className="inline">prtrail</code> still running?</span>
          </div>
        )}

        {sessions === null && !error && (
          <div className="session-grid">
            {[0, 1].map((i) => (
              <div key={i} className="card skeleton" style={{ height: 196 }} />
            ))}
          </div>
        )}

        {sessions && sessions.length > 0 && (
          <div className="session-grid">
            {groupSessions(sessions).map(([s, ...earlier]) => {
              const total = s.steps_total || 0;
              const pos = Math.min(s.position || 0, total);
              const running = s.status === "running" || s.status === "queued";
              const paused = s.status === "paused" || s.status === "failed";
              const rr = s.rereview;
              const link = href({ name: "session", id: s.id, tab: "guided" });
              return (
                <article key={s.id} className="card session-card">
                  <div className="top">
                    <span className="repo">
                      {s.repo}
                      {s.number != null ? ` #${s.number}` : ""}
                    </span>
                    <span style={{ marginLeft: "auto" }}>
                      <VerdictChip label={s.verdict || "Pending"} size="sm" />
                    </span>
                  </div>
                  <h3>
                    <a href={link} style={{ textDecoration: "none" }}>
                      {s.title}
                    </a>
                  </h3>
                  <div>
                    <div className="row" style={{ justifyContent: "space-between", fontSize: 12.5, marginBottom: 6 }}>
                      <span className="subtle">{stepText(s)}</span>
                      <span className="muted tnum">{total ? `${pos}/${total}` : ""}</span>
                    </div>
                    <div className="progress" aria-hidden="true">
                      <i style={{ width: `${total ? (pos / total) * 100 : 0}%` }} />
                    </div>
                  </div>
                  {rr && s.previous_session && (
                    <div className="subtle rereview-line">
                      <Icon name="history" />
                      <span>
                        Re-review of the new commits: <b>{rr.fixed} fixed</b>, {rr.still_open} still open, {rr.new} new
                      </span>
                    </div>
                  )}
                  <div className="meta">
                    {running ? (
                      <span>
                        <span className="pulse on" /> review running
                      </span>
                    ) : paused ? (
                      <span title={s.message || undefined}>
                        <Icon name="clock" /> {s.status === "failed" ? "stopped" : "paused"}, can be resumed
                      </span>
                    ) : (
                      <span>
                        <Icon name="checkCircle" /> finished
                      </span>
                    )}
                    <span>
                      <Icon name="history" /> {s.runs} run{s.runs === 1 ? "" : "s"}
                    </span>
                    <span>
                      <Icon name="clock" /> updated {relTime(s.updated_at)}
                    </span>
                  </div>
                  <div className="actions">
                    <a className="btn primary" href={link}>
                      <Icon name={pos > 0 && pos < total ? "play" : "arrowRight"} />
                      {pos > 0 && pos < total ? `Continue at step ${pos}` : "Open"}
                    </a>
                    <a className="btn" href={href({ name: "session", id: s.id, tab: "findings" })}>
                      Findings
                    </a>
                    <a className="btn" href={href({ name: "session", id: s.id, tab: "verdict" })}>
                      Verdict
                    </a>
                  </div>
                  {earlier.length > 0 && (
                    <div className="earlier">
                      <span className="muted">Earlier review{earlier.length === 1 ? "" : "s"} of this PR</span>
                      {earlier.map((e) => (
                        <a key={e.id} href={href({ name: "session", id: e.id, tab: "findings" })} className="earlier-row">
                          <span className="mono">{e.head_sha ? e.head_sha.slice(0, 7) : e.id}</span>
                          <VerdictChip label={e.verdict || "Pending"} size="sm" />
                          <span className="muted">{relTime(e.updated_at)}</span>
                        </a>
                      ))}
                    </div>
                  )}
                </article>
              );
            })}
          </div>
        )}

        {sessions && sessions.length === 0 && (
          <div className="card">
            <div className="empty">
              <div style={{ width: 48, height: 48, margin: "0 auto 14px", borderRadius: 12, background: "var(--surface-2)", display: "grid", placeItems: "center" }}>
                <Icon name="pr" />
              </div>
              <h3>No reviews yet</h3>
              <p>Start one from your terminal. It opens here and you can watch it walk the code live.</p>
            </div>
          </div>
        )}

        <div className="howto">
          <div className="card">
            <div className="card-b">
              <div className="row"><Icon name="terminal" /><b>Review a pull request</b></div>
              <p className="subtle">Pass a PR link, a number in the current repo, or a local range. The review opens here and plays live.</p>
              <div className="cmd">prtrail review https://github.com/acme/docs-api/pull/412</div>
              <div className="cmd">prtrail review --local main..my-branch</div>
            </div>
          </div>
          <div className="card">
            <div className="card-b">
              <div className="row"><Icon name="sparkle" /><b>Try it with sample data</b></div>
              <p className="subtle">Replays a recorded review of a sample PR, with no model calls and no cost. Good for a first look.</p>
              <div className="cmd">prtrail demo</div>
              <div className="cmd">prtrail doctor</div>
            </div>
          </div>
        </div>
      </main>
    </>
  );
}
