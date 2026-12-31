/** A small switch: show only confirmed critical, high and medium findings. */
export function BlockersToggle({ on, set, className }: { on: boolean; set: (v: boolean) => void; className?: string }) {
  return (
    <button
      type="button"
      role="switch"
      aria-checked={on}
      className={`switch ${on ? "on" : ""} ${className || ""}`}
      onClick={() => set(!on)}
      title="Show only confirmed critical, high and medium findings, the ones the verdict rests on"
    >
      <span className="switch-track" aria-hidden="true">
        <span className="switch-knob" />
      </span>
      Blockers only
    </button>
  );
}
