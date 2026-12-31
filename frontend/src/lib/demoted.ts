import type { Finding } from "../types";

/** Why a finding is not in the main list. Mirrors the demoted_reason texts written by prtrail/engine/pipeline.py. */
export type DemotedKind = "duplicate" | "disproved" | "over_budget" | "other";

export function demotedKind(f: Finding): DemotedKind {
  const r = (f.demoted_reason || "").trim().toLowerCase();
  if (r.startsWith("same problem as")) return "duplicate";
  if (r.startsWith("over the finding budget")) return "over_budget";
  if (r.startsWith("disproved") || r.startsWith("dropped after") || r.startsWith("dropped by")) return "disproved";
  return "other";
}

/** Passed the disprove step and was left out of the main list only by the finding budget. */
export const isAlsoVerified = (f: Finding) =>
  f.status === "demoted" && demotedKind(f) === "over_budget" && f.checks_passed.some((c) => /^survived the disprove step/i.test(c));

/** "7 duplicates, 2 disproved", in a fixed order, without the empty kinds. */
export function demotedSummary(findings: Finding[]): string {
  const n: Record<DemotedKind, number> = { duplicate: 0, disproved: 0, over_budget: 0, other: 0 };
  for (const f of findings) n[demotedKind(f)]++;
  return [
    n.duplicate && `${n.duplicate} duplicate${n.duplicate === 1 ? "" : "s"}`,
    n.disproved && `${n.disproved} disproved`,
    n.over_budget && `${n.over_budget} over budget`,
    n.other && `${n.other} for other reasons`,
  ]
    .filter(Boolean)
    .join(", ");
}
