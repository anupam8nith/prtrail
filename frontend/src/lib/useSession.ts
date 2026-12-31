import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "./api";
import { normalizeState } from "./normalize";
import type { ReviewEvent, ReviewState } from "../types";

export interface SessionData {
  state: ReviewState | null;
  error: string | null;
  connected: boolean;
  initialPosition: number | null;
  lastEvent: ReviewEvent | null;
  /** Verdict label seen when the page opened, used to show old -> new if it changes while reading. */
  verdictTrail: { from: string; to: string } | null;
  refresh: () => Promise<void>;
}

export function useSession(id: string): SessionData {
  const [state, setState] = useState<ReviewState | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [connected, setConnected] = useState(false);
  const [initialPosition, setInitialPosition] = useState<number | null>(null);
  const [lastEvent, setLastEvent] = useState<ReviewEvent | null>(null);
  const [verdictTrail, setTrail] = useState<{ from: string; to: string } | null>(null);
  const lastLabel = useRef<string | null>(null);

  const track = (s: ReviewState) => {
    const label = s.verdict?.label;
    if (!label) return;
    if (lastLabel.current && lastLabel.current !== label && lastLabel.current !== "Pending") {
      setTrail({ from: lastLabel.current, to: label });
    }
    lastLabel.current = label;
  };

  const refresh = useCallback(async () => {
    const s = normalizeState(await api.getSession(id));
    track(s);
    setState(s);
  }, [id]);

  useEffect(() => {
    let cancelled = false;
    let sub: { close(): void } | null = null;
    setState(null);
    setError(null);
    lastLabel.current = null;
    setTrail(null);
    api
      .getSession(id)
      .then((raw) => {
        if (cancelled) return;
        const s = normalizeState(raw);
        track(s);
        setState(s);
        setInitialPosition(s._meta?.position ?? 0);
        sub = api.subscribe(id, s._meta?.seq ?? 0, {
          onState: (raw, ev) => {
            const ns = normalizeState(raw);
            track(ns);
            setState((prev) => ({ ...ns, _meta: prev?._meta }));
            if (ev) setLastEvent(ev);
          },
          onDone: () => {},
          onStatus: (c) => setConnected(c),
        });
      })
      .catch((e: Error) => !cancelled && setError(e.message || "Could not load this review."));
    return () => {
      cancelled = true;
      sub?.close();
    };
  }, [id]);

  return { state, error, connected, initialPosition, lastEvent, verdictTrail, refresh };
}
