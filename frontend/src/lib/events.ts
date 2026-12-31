import type { ReviewEvent } from "../types";

type Doc = Record<string, unknown>;

const KEY_FOR: Record<string, string> = { files: "path" };

function clone<T>(v: T): T {
  return v === undefined ? v : JSON.parse(JSON.stringify(v));
}

/** Same semantics as apply_event in models.py. Returns a new top-level object. */
export function applyEvent<T extends object>(state: T, ev: Pick<ReviewEvent, "op" | "path" | "value">): T {
  const next = clone(state) as unknown as Doc;
  const parts = ev.path.split(".");
  let cur: Doc = next;
  for (const p of parts.slice(0, -1)) {
    if (typeof cur[p] !== "object" || cur[p] === null) cur[p] = {};
    cur = cur[p] as Doc;
  }
  const key = parts[parts.length - 1];
  const value = clone(ev.value) as unknown;
  if (ev.op === "set") {
    cur[key] = value;
  } else if (ev.op === "merge") {
    cur[key] = { ...((cur[key] as Doc) || {}), ...(value as Doc) };
  } else if (ev.op === "append") {
    const list = (Array.isArray(cur[key]) ? cur[key] : []) as unknown[];
    cur[key] = [...list, value];
  } else if (ev.op === "upsert") {
    const list = (Array.isArray(cur[key]) ? cur[key] : []) as Doc[];
    const idKey = KEY_FOR[key] || "id";
    const v = value as Doc;
    const i = list.findIndex((it) => it[idKey] === v[idKey]);
    if (i >= 0) list[i] = { ...list[i], ...v };
    else list.push(v);
    cur[key] = list;
  }
  return next as unknown as T;
}
