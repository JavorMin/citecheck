import type { RunEvent } from "./api";

// The live activity feed, newest first. A conflict that is re-checked arrives again with the same `key`;
// only its latest state is shown, so each disagreement appears once.
export function activityFeed(events: RunEvent[]): RunEvent[] {
  const latest = new Map<string, number>();
  for (const e of events) if (e.type === "conflict") latest.set(e.payload.key, e.seq);
  return events
    .filter((e) => e.type !== "report_delta" && (e.type !== "conflict" || latest.get(e.payload.key) === e.seq))
    .reverse();
}
