import { useEffect, useState } from "react";

export type Tab = "guided" | "findings" | "verdict" | "live" | "cost" | "compare";
export type Route = { name: "home" } | { name: "stats" } | { name: "session"; id: string; tab: Tab };

const TABS: Tab[] = ["guided", "findings", "verdict", "live", "cost", "compare"];

export function parseHash(h: string): Route {
  if (/^#?\/stats\/?$/.test(h)) return { name: "stats" };
  const m = h.replace(/^#/, "").match(/^\/s\/([^/?]+)(?:\/([a-z]+))?/);
  if (m) {
    const tab = (TABS as string[]).includes(m[2] || "") ? (m[2] as Tab) : "guided";
    return { name: "session", id: decodeURIComponent(m[1]), tab };
  }
  return { name: "home" };
}

export function href(r: Route): string {
  if (r.name === "home") return "#/";
  if (r.name === "stats") return "#/stats";
  return `#/s/${encodeURIComponent(r.id)}${r.tab === "guided" ? "" : "/" + r.tab}`;
}

export function go(r: Route) {
  location.hash = href(r);
}

export function useRoute(): Route {
  const [r, setR] = useState(() => parseHash(location.hash));
  useEffect(() => {
    const on = () => setR(parseHash(location.hash));
    window.addEventListener("hashchange", on);
    return () => window.removeEventListener("hashchange", on);
  }, []);
  return r;
}
