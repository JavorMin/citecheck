// Icons drawn for citecheck. Each one is a single line path in a 24x24 box.
const PATHS = {
  ask: "M4 4h16v12h-8l-5 4v-4H4z M10 8.3a2 2 0 1 1 2.7 1.9c-.5.2-.7.5-.7 1 M12 13.3v.1",
  books: "M4 4h4v16H4z M8 4h4v16H8z M13.2 5.2l3.9-1 4 15.4-3.9 1z",
  clock: "M3 12a9 9 0 1 0 18 0a9 9 0 1 0 -18 0 M12 7v5.5l3.5 2",
  conflict: "M3 8h11 M10 4l4 4-4 4 M21 16H10 M14 12l-4 4 4 4",
  cross: "M6 6l12 12 M18 6L6 18",
  download: "M12 4v11 M8 11l4 4 4-4 M4 15v5h16v-5",
  ledger: "M4 3h16v18H4z M8 3v18 M11 8l1.5 1.5L16 6.5 M11 13.5h6 M11 17.5h6",
  plan: "M4 6h1.5 M4 12h1.5 M4 18h1.5 M9 6h11 M9 12h11 M9 18h7",
  pulse: "M3 12h4l2.5-7 4 14L16 12h5",
  search: "M4 10.5a6.5 6.5 0 1 0 13 0a6.5 6.5 0 1 0 -13 0 M15.3 15.3L21 21",
} as const;

export type IconName = keyof typeof PATHS;
export const LOGO = new URL("./logo.svg", import.meta.url).href;

export function Icon({ name, className = "size-4" }: { name: IconName; className?: string }) {
  return (
    <svg viewBox="0 0 24 24" className={`inline-block shrink-0 ${className}`} fill="none" stroke="currentColor" strokeWidth={1.8} strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d={PATHS[name]} />
    </svg>
  );
}
