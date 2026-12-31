// Small stroke icon set (24px grid), drawn by hand to keep the bundle light.
const P: Record<string, string> = {
  intent: "M12 3v2M12 19v2M3 12h2M19 12h2M12 8a4 4 0 1 0 0 8 4 4 0 0 0 0-8Zm0 3a1 1 0 1 0 0 2 1 1 0 0 0 0-2Z",
  finding: "M12 4 2.8 19.5h18.4L12 4Zm0 6v4.5m0 2.6v.2",
  better: "M9 18h6M10 21h4M12 3a6 6 0 0 0-3.6 10.8c.6.5 1 1.2 1 2V16h5.2v-.2c0-.8.4-1.5 1-2A6 6 0 0 0 12 3Z",
  unknown: "M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18Zm-2.6-11.5a2.7 2.7 0 0 1 5.2 1c0 1.8-2.6 2.2-2.6 3.8m0 2.7v.2",
  evidence: "M11 4a7 7 0 1 0 0 14 7 7 0 0 0 0-14Zm9 16-4-4M8 11l2 2 4-4",
  left: "M15 5l-7 7 7 7",
  right: "M9 5l7 7-7 7",
  chev: "M9 6l6 6-6 6",
  down: "M6 9l6 6 6-6",
  copy: "M9 9h10v11H9zM5 15H4V4h11v1",
  sun: "M12 7a5 5 0 1 0 0 10 5 5 0 0 0 0-10ZM12 1v2M12 21v2M4.2 4.2l1.4 1.4M18.4 18.4l1.4 1.4M1 12h2M21 12h2M4.2 19.8l1.4-1.4M18.4 5.6l1.4-1.4",
  moon: "M20 14.5A8 8 0 0 1 9.5 4a8 8 0 1 0 10.5 10.5Z",
  keyboard: "M3 6h18v12H3zM7 10h.01M11 10h.01M15 10h.01M7 14h10",
  pr: "M6 3a2 2 0 1 0 0 4 2 2 0 0 0 0-4Zm0 4v10m0 0a2 2 0 1 0 0 4 2 2 0 0 0 0-4ZM18 17a2 2 0 1 0 0 4 2 2 0 0 0 0-4Zm0 0V9a3 3 0 0 0-3-3h-4m0 0 3-3m-3 3 3 3",
  check: "M5 12.5l4.5 4.5L19 7.5",
  checkCircle: "M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18Zm-4-9 3 3 5-6",
  x: "M6 6l12 12M18 6 6 18",
  xCircle: "M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18ZM9 9l6 6m0-6-6 6",
  minusCircle: "M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18ZM8 12h8",
  halfCircle: "M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18Zm0-18v18",
  clock: "M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18Zm0-13v4l3 2",
  coin: "M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18Zm2.8-11.6c-.4-.9-1.5-1.4-2.8-1.4-1.7 0-2.8.8-2.8 2s1.1 1.7 2.8 2c1.7.3 2.8.9 2.8 2.1S13.7 16 12 16c-1.4 0-2.5-.6-2.9-1.5M12 6.5V8m0 8v1.5",
  play: "M7 5v14l11-7z",
  arrowRight: "M5 12h14m-6-6 6 6-6 6",
  flag: "M5 21V4m0 0h11l-2 4 2 4H5",
  message: "M4 5h16v11H8l-4 4V5Z",
  sparkle: "M12 3l1.8 5.2L19 10l-5.2 1.8L12 17l-1.8-5.2L5 10l5.2-1.8L12 3Zm7 12 .8 2.2L22 18l-2.2.8L19 21l-.8-2.2L16 18l2.2-.8L19 15Z",
  book: "M4 5a2 2 0 0 1 2-2h13v15H6a2 2 0 0 0-2 2V5Zm0 15a2 2 0 0 0 2 2h13v-4",
  reply: "M10 8V4l-7 7 7 7v-4c5 0 8 1.5 11 5-1-6-4-11-11-11Z",
  file: "M14 3H6v18h12V7l-4-4Zm0 0v4h4",
  flow: "M5 3h6v5H5zM13 16h6v5h-6zM8 8v4a2 2 0 0 0 2 2h6v2",
  list: "M8 6h13M8 12h13M8 18h13M3.5 6h.01M3.5 12h.01M3.5 18h.01",
  gauge: "M12 21a9 9 0 1 1 9-9M12 12l4-4",
  activity: "M3 12h4l3-8 4 16 3-8h4",
  scale: "M12 3v18M7 21h10M5 7h14M5 7l-3 7a3 3 0 0 0 6 0L5 7Zm14 0-3 7a3 3 0 0 0 6 0l-3-7Z",
  layers: "M12 3 2 8l10 5 10-5-10-5Zm-10 10 10 5 10-5",
  loader: "M12 3a9 9 0 1 0 9 9",
  bell: "M6 8a6 6 0 1 1 12 0c0 7 3 8 3 8H3s3-1 3-8m4.3 12a2 2 0 0 0 3.4 0",
  search: "M11 4a7 7 0 1 0 0 14 7 7 0 0 0 0-14Zm9 16-4-4",
  send: "M4 12 20 4l-6 16-3-7-7-1Z",
  terminal: "M4 5h16v14H4zM8 10l2 2-2 2m4 0h4",
  history: "M3 12a9 9 0 1 0 3-6.7L3 8m0-5v5h5m4-1v5l3 2",
  repo: "M5 4a2 2 0 0 1 2-2h12v16H7a2 2 0 0 0-2 2V4Zm0 16a2 2 0 0 0 2 2h12M9 6h6",
  target: "M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18Zm0-4a5 5 0 1 0 0-10 5 5 0 0 0 0 10Zm0-4a1 1 0 1 0 0-2 1 1 0 0 0 0 2Z",
  info: "M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18Zm0-10v5m0-8v.2",
  external: "M14 4h6v6m0-6-9 9M18 14v6H4V6h6",
  plug: "M9 2v5M15 2v5M6 7h12v4a6 6 0 0 1-12 0V7Zm6 10v5",
  pause: "M8 5v14M16 5v14",
  columns: "M4 4h7v16H4zM13 4h7v16h-7z",
  plus: "M12 5v14M5 12h14",
  minus: "M5 12h14",
  fit: "M4 9V4h5M15 4h5v5M20 15v5h-5M9 20H4v-5",
};

export function Icon({ name, title, className }: { name: keyof typeof P | string; title?: string; className?: string }) {
  const d = P[name] || P.info;
  return (
    <svg
      viewBox="0 0 24 24"
      width={16}
      height={16}
      fill="none"
      stroke="currentColor"
      strokeWidth={1.8}
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden={title ? undefined : true}
      role={title ? "img" : undefined}
      className={className}
    >
      {title && <title>{title}</title>}
      <path d={d} />
    </svg>
  );
}

export function BrandMark() {
  return (
    <svg viewBox="0 0 32 32" aria-hidden="true">
      <circle cx="9" cy="9" r="3.2" fill="var(--ink-fg)" />
      <circle cx="23" cy="16" r="3.2" fill="var(--ink-fg)" />
      <circle cx="11" cy="24" r="3.2" fill="#f97366" />
      <path d="M11.8 10.6 20.4 14.6M20.6 17.8 13.6 22.4" stroke="var(--ink-fg)" strokeWidth="2.2" strokeLinecap="round" fill="none" />
    </svg>
  );
}
