import { useCallback, useEffect, useState } from "react";
import type { Finding } from "../types";

const KEY = "prtrail.blockersOnly";
const EVENT = "prtrail-blockers";

/** A confirmed critical, high or medium finding: the ones the verdict rests on. Mirrors prtrail/export.py. */
export const isBlocker = (f: Finding) =>
  f.status === "confirmed" && (f.severity === "critical" || f.severity === "high" || f.severity === "medium");

const read = () => {
  try {
    return localStorage.getItem(KEY) === "1";
  } catch {
    return false;
  }
};

/** The Blockers only choice, remembered in localStorage and shared by the Findings screen and the player. */
export function useBlockersOnly(): [boolean, (on: boolean) => void] {
  const [on, setOn] = useState(read);
  useEffect(() => {
    const sync = () => setOn(read());
    window.addEventListener(EVENT, sync);
    window.addEventListener("storage", sync);
    return () => {
      window.removeEventListener(EVENT, sync);
      window.removeEventListener("storage", sync);
    };
  }, []);
  const set = useCallback((v: boolean) => {
    try {
      localStorage.setItem(KEY, v ? "1" : "0");
    } catch {
      /* private mode: the choice lasts for this page only */
    }
    setOn(v);
    window.dispatchEvent(new Event(EVENT));
  }, []);
  return [on, set];
}
