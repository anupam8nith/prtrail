import { createContext, useCallback, useContext, useEffect, useRef, useState, type ReactNode } from "react";
import { Icon } from "./Icon";
import type { Severity, VerdictLabel } from "../types";

export function verdictClass(label: string): string {
  switch (label as VerdictLabel) {
    case "Needs rework": return "v-rework";
    case "Merge after fixes": return "v-fixes";
    case "Merge": return "v-merge";
    case "Can't judge": return "v-cant";
    default: return "v-pending";
  }
}

const verdictIcon = (label: string) =>
  label === "Merge" ? "checkCircle" : label === "Needs rework" ? "xCircle" : label === "Merge after fixes" ? "halfCircle" : label === "Can't judge" ? "minusCircle" : "clock";

export function VerdictChip({ label, size, provisional }: { label: string; size?: "sm" | "lg"; provisional?: boolean }) {
  return (
    <span className={`verdict ${verdictClass(label)} ${size || ""}`} title={provisional ? `${label} (provisional)` : label}>
      <Icon name={verdictIcon(label)} />
      {label === "Pending" ? "Verdict pending" : label}
      {provisional && <span style={{ fontWeight: 500, opacity: 0.8 }}>· provisional</span>}
    </span>
  );
}

export function SevChip({ sev }: { sev: Severity }) {
  return <span className={`chip sev-${sev}`}>{sev}</span>;
}

const statusText: Record<string, string> = {
  confirmed: "confirmed",
  potential: "potential issue",
  demoted: "demoted",
  disputed: "disputed by you",
  draft: "draft, still being checked",
};

export function StatusChip({ status }: { status: string }) {
  const cls = status === "confirmed" ? "bad" : status === "potential" ? "warn" : status === "disputed" ? "warn" : status === "draft" ? "outline" : "";
  return <span className={`chip ${cls}`}>{statusText[status] || status}</span>;
}

export function Kbd({ children }: { children: ReactNode }) {
  return <kbd className="kbd">{children}</kbd>;
}

export function Modal({
  title,
  sub,
  onClose,
  children,
  footer,
  narrow,
  labelId = "modal-title",
}: {
  title: string;
  sub?: string;
  onClose: () => void;
  children: ReactNode;
  footer?: ReactNode;
  narrow?: boolean;
  labelId?: string;
}) {
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const prev = document.activeElement as HTMLElement | null;
    const first = ref.current?.querySelector<HTMLElement>("[data-autofocus]") || ref.current?.querySelector<HTMLElement>("textarea, input[type=text], button.primary");
    (first || ref.current)?.focus();
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.stopPropagation();
        onClose();
      }
    };
    window.addEventListener("keydown", onKey, true);
    return () => {
      window.removeEventListener("keydown", onKey, true);
      prev?.focus?.();
    };
  }, [onClose]);
  return (
    <div className="overlay" onMouseDown={(e) => e.target === e.currentTarget && onClose()}>
      <div className={`modal ${narrow ? "narrow" : ""}`} role="dialog" aria-modal="true" aria-labelledby={labelId} ref={ref} tabIndex={-1}>
        <div className="modal-h">
          <div>
            <h2 id={labelId}>{title}</h2>
            {sub && <p>{sub}</p>}
          </div>
          <button className="btn ghost icon" onClick={onClose} aria-label="Close">
            <Icon name="x" />
          </button>
        </div>
        {children}
        {footer && <div className="modal-f">{footer}</div>}
      </div>
    </div>
  );
}

interface Toast { id: number; text: string; err?: boolean }
const ToastCtx = createContext<(text: string, err?: boolean) => void>(() => {});
export const useToast = () => useContext(ToastCtx);

export function ToastProvider({ children }: { children: ReactNode }) {
  const [toasts, setToasts] = useState<Toast[]>([]);
  const push = useCallback((text: string, err?: boolean) => {
    const id = Date.now() + Math.random();
    setToasts((t) => [...t, { id, text, err }]);
    setTimeout(() => setToasts((t) => t.filter((x) => x.id !== id)), 2600);
  }, []);
  return (
    <ToastCtx.Provider value={push}>
      {children}
      <div className="toasts" role="status" aria-live="polite">
        {toasts.map((t) => (
          <div key={t.id} className={`toast ${t.err ? "err" : ""}`}>
            <Icon name={t.err ? "xCircle" : "checkCircle"} />
            {t.text}
          </div>
        ))}
      </div>
    </ToastCtx.Provider>
  );
}

export function Ring({ value, size = 76, stroke = 8, color = "var(--ink)" }: { value: number; size?: number; stroke?: number; color?: string }) {
  const r = (size - stroke) / 2;
  const c = 2 * Math.PI * r;
  const v = Math.max(0, Math.min(1, value));
  return (
    <svg width={size} height={size} viewBox={`0 0 ${size} ${size}`} aria-hidden="true">
      <circle cx={size / 2} cy={size / 2} r={r} fill="none" stroke="var(--surface-3)" strokeWidth={stroke} />
      <circle
        cx={size / 2}
        cy={size / 2}
        r={r}
        fill="none"
        stroke={color}
        strokeWidth={stroke}
        strokeDasharray={`${c * v} ${c}`}
        strokeLinecap="round"
        transform={`rotate(-90 ${size / 2} ${size / 2})`}
        style={{ transition: "stroke-dasharray 0.6s var(--ease)" }}
      />
    </svg>
  );
}
