// Run with `npm test` (Node's built-in runner; Node strips the types).
import { test } from "node:test";
import assert from "node:assert/strict";
import { activityFeed } from "./feed.ts";

const ev = (seq: number, type: string, payload: Record<string, unknown> = {}) => ({ seq, type, at: "", payload });

test("a re-checked conflict replaces its earlier feed entry", () => {
  const feed = activityFeed([
    ev(1, "conflict", { key: "1|3", update: false }),
    ev(2, "conflict", { key: "2|4", update: false }),
    ev(3, "read"),
    ev(4, "conflict", { key: "2|4", update: true, followup: "checked with one follow-up search round" }),
    ev(5, "report_delta", { text: "x" }),
  ]);
  assert.deepEqual(feed.map((e) => e.seq), [4, 3, 1]);
  assert.equal(feed.filter((e) => e.type === "conflict" && e.payload.key === "2|4").length, 1);
});
