// Types mirror citecheck/main.py responses.
export type Mode = { llm: string; search: string; offline: boolean };
export type Totals = Record<string, number | null>;
export type RunView = {
  id: number; question: string; depth: string; pipeline: string; status: string; model: string;
  error: string | null; mode: Mode; budget: Record<string, number>; totals: Totals;
  plan: { restated_question: string; subquestions: { text: string; queries: string[] }[] } | null;
};
export type Citation = { evidence_id: number; source_number: number | null; quote: string; url: string; domain: string; source_id: number };
export type Check = { round: number; verdict: string; action: string; uncovered_part: string; reason: string; model: string };
export type Claim = {
  idx: number; section: string; text: string; original_text: string; status: string;
  repair_action: string | null; initial_verdict: string | null; citations: Citation[]; checks: Check[];
};
export type Conflict = {
  topic: string; kind: string; explanation: string; followup: string | null;
  sides: { position: string; source_numbers: number[]; quotes: string[] }[];
};
export type Report = { markdown: string; ui_markdown: string; claims: Claim[]; conflicts: Conflict[]; totals: Totals; mode: Mode; status: string };
export type Source = {
  id: number; number: number | null; url: string; domain: string; title: string | null; published_at: string | null;
  source_type: string | null; interested_party: boolean; fetch_status: string; error: string | null;
  duplicate_of: number | null; claims_resting_on_it: number; evidence: { id: number; quote: string }[];
};
export type Snapshot = { url: string; title: string | null; text: string; highlights: { evidence_id: number; start: number; end: number; active: boolean }[] };
export type RunEvent = { seq: number; type: string; at: string; payload: Record<string, any> };
export type HistoryRow = { id: number; question: string; depth: string; pipeline: string; status: string; started_at: string; mode: Mode; support_rate_after_repair: number | null };

export async function api<T>(path: string, init?: RequestInit): Promise<T> {
  const r = await fetch(path, { headers: { "Content-Type": "application/json" }, ...init });
  if (!r.ok) throw new Error(`${r.status}: ${await r.text()}`);
  return r.json() as Promise<T>;
}

export const VERDICT_LABEL: Record<string, string> = {
  checking: "Checking", supported: "Supported", partially_supported: "Partially", not_supported: "Not supported",
  contradicted: "Contradicted", removed: "Removed",
};

export const VERDICT_STYLE: Record<string, string> = {
  checking: "bg-slate-200 text-slate-700", supported: "bg-emerald-100 text-emerald-800",
  partially_supported: "bg-amber-100 text-amber-800", not_supported: "bg-rose-100 text-rose-800",
  contradicted: "bg-rose-200 text-rose-900", removed: "bg-slate-300 text-slate-700 line-through",
};
