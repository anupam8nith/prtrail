import { lazy, Suspense, type ComponentProps } from "react";

const FlowChart = lazy(() => import("./FlowChart"));

export function Flow(props: ComponentProps<typeof FlowChart>) {
  return (
    <Suspense fallback={<div className="skeleton" style={{ height: 240, margin: 12 }} />}>
      <FlowChart {...props} />
    </Suspense>
  );
}

export function FlowLegend() {
  return (
    <div className="legend" aria-label="Flowchart legend">
      <span><i className="entry" /> entrypoint</span>
      <span><i className="changed" /> changed</span>
      <span><i className="context" /> unchanged context</span>
      <span><i className="inferred" /> inferred link</span>
      <span><b className="pin">1</b> finding</span>
      <span><i className="cur" /> you are here</span>
    </div>
  );
}
