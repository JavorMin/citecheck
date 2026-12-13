import { useEffect, useMemo, useRef, useState } from "react";
import {
  api, VERDICT_LABEL, VERDICT_STYLE,
  type Claim, type HistoryRow, type Mode, type Report, type RunEvent, type RunView, type Snapshot, type Source,
} from "./api";
import { Icon, LOGO } from "./icons";
import { Markdown } from "./Markdown";
import { activityFeed } from "./feed";

const EXAMPLES = [
  "Which vector database fits our scale of about 20 million vectors?",
  "Which vector database has the lowest p95 latency at 10 million vectors?",
  "Is a managed vector database worth it for a small team?",
];

function useHashRoute() {
  const [hash, setHash] = useState(location.hash);
  useEffect(() => {
    const on = () => setHash(location.hash);
    addEventListener("hashchange", on);
    return () => removeEventListener("hashchange", on);
  }, []);
  return hash;
}

export default function App() {
  const hash = useHashRoute();
  const [mode, setMode] = useState<Mode | null>(null);
  useEffect(() => { api<{ mode: Mode }>("/health").then((h) => setMode(h.mode)).catch(() => setMode(null)); }, []);
  const runMatch = hash.match(/^#\/runs\/(\d+)/);
  return (
    <div className="min-h-screen flex flex-col">
      <header className="border-b-4 border-brand-500 bg-slate-900 text-white px-4 py-2 flex items-center gap-4">
        <a href="#/" className="flex items-center gap-2 font-display font-bold text-lg"><img src={LOGO} alt="" className="size-7" />citecheck</a>
        <nav className="flex gap-3 text-sm">
          <a href="#/" className="inline-flex items-center gap-1.5 hover:underline"><Icon name="ask" />Ask</a>
          <a href="#/history" className="inline-flex items-center gap-1.5 hover:underline"><Icon name="clock" />History</a>
        </nav>
        {mode?.offline && (
          <span role="status" className="ml-auto rounded bg-amber-400 text-slate-900 text-xs font-semibold px-2 py-1"
            title="No API keys configured: search uses the local fixture corpus and the LLM steps use deterministic stand-ins. Nothing here is model output or live web search.">
            OFFLINE MODE: {mode.search === "fixture" ? "fixture search" : mode.search} + {mode.llm === "offline" ? "stand-in LLM (not model output)" : mode.llm}
          </span>
        )}
      </header>
      <main className="flex-1">
        {runMatch ? <RunPage id={Number(runMatch[1])} /> : hash === "#/history" ? <History /> : <Ask />}
      </main>
    </div>
  );
}

function Ask() {
  const [question, setQuestion] = useState(EXAMPLES[0]);
  const [depth, setDepth] = useState("quick");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  async function submit(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError("");
    try {
      const r = await api<{ id: number }>("/api/runs", { method: "POST", body: JSON.stringify({ question, depth }) });
      location.hash = `#/runs/${r.id}`;
    } catch (err) {
      setError(String(err));
    } finally {
      setBusy(false);
    }
  }
  return (
    <form onSubmit={submit} className="max-w-2xl mx-auto mt-12 p-6 bg-white rounded-lg shadow space-y-4">
      <h1 className="text-2xl font-bold">Ask a research question</h1>
      <p className="text-sm text-slate-600">It plans, searches and reads, writes a cited report, checks every citation against the saved page, and shows where sources disagree.</p>
      <label className="block">
        <span className="text-sm font-medium">Question</span>
        <textarea value={question} onChange={(e) => setQuestion(e.target.value)} rows={3} minLength={5} maxLength={500} required
          className="mt-1 w-full rounded border border-slate-300 p-2" />
      </label>
      <label className="block">
        <span className="text-sm font-medium">Depth</span>
        <select value={depth} onChange={(e) => setDepth(e.target.value)} className="mt-1 block rounded border border-slate-300 p-1">
          <option value="quick">quick (8 searches, 10 pages, 3 min)</option>
          <option value="standard">standard (16 searches, 24 pages, 6 min)</option>
          <option value="deep">deep (30 searches, 45 pages, 12 min)</option>
        </select>
      </label>
      <div className="space-y-1">
        <span className="text-sm font-medium">Examples</span>
        {EXAMPLES.map((q) => (
          <button type="button" key={q} onClick={() => setQuestion(q)} className="block text-left text-sm text-brand-700 hover:underline">{q}</button>
        ))}
      </div>
      <button disabled={busy} className="inline-flex items-center gap-1.5 rounded bg-brand-700 text-white px-4 py-2 disabled:opacity-50"><Icon name="search" />{busy ? "Starting..." : "Research"}</button>
      {error && <p role="alert" className="text-rose-700 text-sm">{error}</p>}
    </form>
  );
}

function Badge({ verdict }: { verdict: string }) {
  return <span className={`rounded px-1.5 py-0.5 text-xs font-medium whitespace-nowrap ${VERDICT_STYLE[verdict] ?? "bg-slate-100"}`}>{VERDICT_LABEL[verdict] ?? verdict}</span>;
}

function describe(e: RunEvent): string {
  const p = e.payload;
  switch (e.type) {
    case "stage": return `Stage: ${p.stage}${p.round ? ` (round ${p.round})` : ""}${p.topic ? `: ${p.topic}` : ""}`;
    case "plan": return `Plan: ${p.subquestions.length} sub-questions`;
    case "search": return p.error ? `Search failed: ${p.error}` : `Searching [${p.subq}]: "${p.query}" (${p.results} results)`;
    case "read": return p.status === "ok" ? `Read [${p.subq}]: ${p.url}` : `Could not read ${p.url}: ${p.error}`;
    case "evidence": return `Evidence [${p.subq}] from ${p.domain}`;
    case "evidence_rejected": return `Evidence rejected: ${p.reason}`;
    case "subquestion_done": return `Sub-question ${p.subq} done: ${p.evidence} quotes, ${p.domains} domains`;
    case "dedupe": return `Merged duplicate: ${p.duplicate}`;
    case "conflict": return `${p.update ? "Conflict (re-checked after a follow-up search)" : "Conflict"} (${p.kind}): ${p.domains.join(" vs ")}`;
    case "claims": return `Checking ${p.claims.length} claims`;
    case "verdict": return `Claim ${p.claim_idx}: ${VERDICT_LABEL[p.verdict] ?? p.verdict} (${p.action})`;
    case "llm_call": return `LLM ${p.step}: ${p.input_tokens} in / ${p.output_tokens} out`;
    case "report_delta": return "Writing...";
    case "done": return "Done";
    case "error": return `Error: ${p.message}`;
    default: return e.type;
  }
}

function RunPage({ id }: { id: number }) {
  const [events, setEvents] = useState<RunEvent[]>([]);
  const [run, setRun] = useState<RunView | null>(null);
  const [report, setReport] = useState<Report | null>(null);
  const [sources, setSources] = useState<Source[]>([]);
  const [tab, setTab] = useState<"ledger" | "conflicts" | "sources">("ledger");
  const [snap, setSnap] = useState<{ sourceId: number; evidenceId: number } | null>(null);

  const refresh = () => {
    api<RunView>(`/api/runs/${id}`).then(setRun).catch(() => {});
  };
  const loadFinal = () => {
    refresh();
    api<Report>(`/api/runs/${id}/report`).then(setReport).catch(() => {});
    api<{ sources: Source[] }>(`/api/runs/${id}/sources`).then((r) => setSources(r.sources)).catch(() => {});
  };

  useEffect(() => {
    setEvents([]); setReport(null); setSources([]); refresh();
    const es = new EventSource(`/api/runs/${id}/events`);
    es.onmessage = (m) => {
      const e: RunEvent = JSON.parse(m.data);
      setEvents((prev) => (prev.some((x) => x.seq === e.seq) ? prev : [...prev, e]));
      if (e.type === "stage") refresh();
      if (e.type === "done" || (e.type === "error" && e.payload.fatal)) { es.close(); loadFinal(); }
    };
    return () => es.close();
  }, [id]);

  const draft = useMemo(() => events.filter((e) => e.type === "report_delta").map((e) => e.payload.text).join(""), [events]);
  const liveClaims = useMemo(() => {
    const map = new Map<number, { idx: number; text: string; verdict: string }>();
    for (const e of events) {
      if (e.type === "claims") for (const c of e.payload.claims) map.set(c.idx, { idx: c.idx, text: c.text, verdict: "checking" });
      if (e.type === "verdict" && e.payload.applied !== false)
        map.set(e.payload.claim_idx, { idx: e.payload.claim_idx, text: e.payload.text, verdict: e.payload.verdict });
    }
    return [...map.values()].sort((a, b) => a.idx - b.idx);
  }, [events]);
  const claimsByIdx = useMemo(() => new Map((report?.claims ?? []).map((c) => [c.idx, c])), [report]);
  const counters = useMemo(() => ({
    searches: events.filter((e) => e.type === "search").length,
    pages: events.filter((e) => e.type === "read" && e.payload.status === "ok").length,
    evidence: events.filter((e) => e.type === "evidence").length,
    checked: liveClaims.filter((c) => c.verdict !== "checking").length,
  }), [events, liveClaims]);
  const totals = report?.totals ?? run?.totals ?? {};
  const fatal = events.find((e) => e.type === "error" && e.payload.fatal);

  const chip = (claimIdx: number, n: number) => {
    const c = claimsByIdx.get(claimIdx);
    const cites = c?.citations.filter((x) => x.source_number === n) ?? [];
    return (
      <span className="group inline-block">
        <button type="button" onClick={() => cites[0] && setSnap({ sourceId: cites[0].source_id, evidenceId: cites[0].evidence_id })}
          className="mx-0.5 rounded bg-brand-100 text-brand-800 text-xs px-1 align-super hover:bg-brand-200" aria-label={`Source ${n}, open the saved snapshot`}>
          {n}
        </button>
        <span className="hidden group-hover:block group-focus-within:block absolute z-20 left-4 right-4 rounded border border-slate-300 bg-white p-3 text-xs shadow-lg">
          {c && <span className="mb-1 block"><Badge verdict={c.status} /> {c.repair_action && <em className="text-slate-500">{c.repair_action}</em>}</span>}
          {cites.map((x) => (
            <span key={x.evidence_id} className="block mb-1">
              <q className="italic">{x.quote}</q>
              <span className="block text-slate-500 break-all">[{n}] {x.domain} - {x.url}</span>
            </span>
          ))}
          <span className="text-slate-400">Click to open the saved snapshot</span>
        </span>
      </span>
    );
  };

  return (
    <div className="grid grid-cols-12 gap-3 p-3">
      <section className="col-span-3 bg-white rounded shadow p-3 h-[calc(100vh-8rem)] overflow-auto" aria-live="polite">
        <h2 className="flex items-center gap-2 font-semibold mb-2"><Icon name="pulse" className="size-5" />Live activity</h2>
        <p className="text-sm mb-2">Status: <strong>{run?.status ?? "..."}</strong></p>
        <dl className="grid grid-cols-2 text-xs gap-1 mb-3">
          <dt>Searches</dt><dd>{counters.searches}</dd>
          <dt>Pages read</dt><dd>{counters.pages}</dd>
          <dt>Evidence saved</dt><dd>{counters.evidence}</dd>
          <dt>Claims checked</dt><dd>{counters.checked} / {liveClaims.length}</dd>
        </dl>
        {run?.plan && (
          <div className="mb-3 text-xs">
            <h3 className="flex items-center gap-1.5 font-semibold"><Icon name="plan" />Plan</h3>
            <ol className="list-decimal pl-4">{run.plan.subquestions.map((s, i) => <li key={i}>{s.text}</li>)}</ol>
          </div>
        )}
        <ol className="text-xs space-y-1">
          {activityFeed(events).map((e) => (
            <li key={e.seq} className={e.type === "error" || e.type === "evidence_rejected" || e.type === "conflict" ? "text-rose-700" : "text-slate-700"}>{describe(e)}</li>
          ))}
        </ol>
      </section>

      <section className="relative col-span-6 bg-white rounded shadow p-4 h-[calc(100vh-8rem)] overflow-auto">
        <h1 className="text-xl font-bold mb-1">{run?.question}</h1>
        {report?.mode.offline && (
          <p className="text-xs rounded bg-amber-100 text-amber-900 p-2 mb-2">Offline mode: this report was assembled by deterministic stand-in code from a local fixture corpus of placeholder pages. It is not model output and not live web search.</p>
        )}
        {fatal && <p role="alert" className="text-rose-700">Run ended: {fatal.payload.message}</p>}
        {report ? (
          <>
            <Markdown text={report.ui_markdown.split("\n## Sources")[0]} chip={chip} />
            <h2 className="mt-6 mb-2 flex items-center gap-2 text-lg font-bold border-b border-slate-200"><Icon name="books" className="size-5" />Sources</h2>
            <ol className="text-sm space-y-1">
              {sources.filter((s) => s.number && !s.duplicate_of).sort((a, b) => a.number! - b.number!).map((s) => (
                <li key={s.id}>[{s.number}] <a className="text-brand-700 hover:underline" href={s.url} target="_blank" rel="noreferrer noopener">{s.title ?? s.domain}</a> <span className="text-slate-500">({s.source_type}, {s.published_at ?? "undated"})</span></li>
              ))}
            </ol>
            <a href={`/api/runs/${id}/export.md`} className="inline-flex items-center gap-1.5 mt-4 text-sm text-brand-700 hover:underline"><Icon name="download" />Export Markdown</a>
          </>
        ) : draft ? (
          <pre className="whitespace-pre-wrap text-sm text-slate-600">{draft}</pre>
        ) : (
          <p className="text-slate-500">Working... the report appears here when it is written and checked.</p>
        )}
      </section>

      <section className="col-span-3 bg-white rounded shadow p-3 h-[calc(100vh-8rem)] overflow-auto">
        <div role="tablist" className="flex gap-1 mb-3">
          {(["ledger", "conflicts", "sources"] as const).map((t) => (
            <button key={t} role="tab" aria-selected={tab === t} onClick={() => setTab(t)}
              className={`inline-flex items-center gap-1.5 px-2 py-1 rounded text-sm capitalize ${tab === t ? "bg-brand-700 text-white" : "bg-slate-100"}`}><Icon name={TAB_ICON[t]} />{t}</button>
          ))}
        </div>
        {tab === "ledger" && <Ledger claims={report?.claims} live={liveClaims} />}
        {tab === "conflicts" && <Conflicts report={report} />}
        {tab === "sources" && <SourcesTab sources={sources} />}
      </section>

      <footer className="col-span-12 bg-white rounded shadow px-3 py-2 text-xs flex flex-wrap gap-4">
        <span>Searches: {totals.searches ?? 0}</span>
        <span>Pages read: {totals.pages_read ?? 0} (failed {totals.pages_failed ?? 0})</span>
        <span>Tokens: {(totals.input_tokens ?? 0)} in / {(totals.output_tokens ?? 0)} out</span>
        <span>Cost: ${Number(totals.cost_usd ?? 0).toFixed(4)}</span>
        <span>Time: {totals.seconds ?? 0}s</span>
        <span>Support rate: {fmtRate(totals.support_rate_before_repair)} before repair, {fmtRate(totals.support_rate_after_repair)} after</span>
        <span>Model: {run?.mode.llm === "offline" ? "offline stand-in" : run?.model}</span>
      </footer>

      {snap && <SnapshotModal {...snap} onClose={() => setSnap(null)} />}
    </div>
  );
}

const TAB_ICON = { ledger: "ledger", conflicts: "conflict", sources: "books" } as const;
const fmtRate = (r: number | null | undefined) => (r == null ? "-" : `${Math.round(r * 100)}%`);

function Ledger({ claims, live }: { claims?: Claim[]; live: { idx: number; text: string; verdict: string }[] }) {
  if (!claims) {
    return (
      <ol className="space-y-2 text-sm">
        {live.map((c) => <li key={c.idx}><span className="text-slate-500">[{c.idx}]</span> <Badge verdict={c.verdict} /> <span>{c.text}</span></li>)}
        {!live.length && <li className="text-slate-500">Claims appear here once the report is written.</li>}
      </ol>
    );
  }
  return (
    <ol className="space-y-3 text-sm">
      {claims.map((c) => (
        <li key={c.idx} className="border-b border-slate-100 pb-2">
          <div className="flex flex-wrap items-center gap-1">
            <span className="text-slate-500">[{c.idx}]</span>
            {c.initial_verdict && <Badge verdict={c.initial_verdict} />}
            {c.initial_verdict !== c.status && <><span aria-hidden>→</span><Badge verdict={c.status} /></>}
          </div>
          <p className={c.status === "removed" ? "line-through text-slate-500" : ""}>{c.original_text}</p>
          {c.text !== c.original_text && c.status !== "removed" && <p className="text-emerald-800">Now: {c.text}</p>}
          {c.repair_action && <p className="text-xs text-slate-500">Repair: {c.repair_action}</p>}
          {c.checks.filter((k) => k.uncovered_part && k.verdict !== "supported").slice(0, 1).map((k, i) => (
            <p key={i} className="text-xs text-rose-700">Not covered: {k.uncovered_part} ({k.reason})</p>
          ))}
        </li>
      ))}
    </ol>
  );
}

function Conflicts({ report }: { report: Report | null }) {
  if (!report) return <p className="text-sm text-slate-500">Conflicts appear when the run is done.</p>;
  if (!report.conflicts.length) return <p className="text-sm">No disagreements were found.</p>;
  return (
    <ul className="space-y-3 text-sm">
      {report.conflicts.map((c, i) => (
        <li key={i} className="border border-rose-200 rounded p-2">
          <p className="font-semibold text-rose-800">Sources {c.sides.map((s) => s.source_numbers.join(", ")).join(" and ")} disagree</p>
          <p className="text-xs text-slate-500">{c.kind}: {c.topic}</p>
          {c.sides.map((s, j) => (
            <p key={j} className="mt-1"><strong>[{s.source_numbers.join(", ")}]</strong> <q className="italic">{s.quotes[0] ?? s.position}</q></p>
          ))}
          <p className="mt-1 text-slate-700">Likely reason: {c.explanation}</p>
          {c.followup && <p className="text-xs text-slate-500">{c.followup}</p>}
        </li>
      ))}
    </ul>
  );
}

function SourcesTab({ sources }: { sources: Source[] }) {
  if (!sources.length) return <p className="text-sm text-slate-500">Sources appear when the run is done.</p>;
  return (
    <ul className="space-y-2 text-sm">
      {sources.map((s) => (
        <li key={s.id} className="border-b border-slate-100 pb-1">
          <p>{s.number ? `[${s.number}] ` : ""}<span className="font-medium">{s.domain}</span></p>
          <p className="text-xs text-slate-600">
            {s.fetch_status !== "ok" ? `${s.fetch_status}: ${s.error}` : s.duplicate_of ? "duplicate copy, merged" :
              `${s.source_type ?? "?"}, ${s.published_at ?? "undated"}${s.interested_party ? ", commercial interest" : ""}, ${s.claims_resting_on_it} claims rest on it`}
          </p>
        </li>
      ))}
    </ul>
  );
}

function SnapshotModal({ sourceId, evidenceId, onClose }: { sourceId: number; evidenceId: number; onClose: () => void }) {
  const [snap, setSnap] = useState<Snapshot | null>(null);
  const active = useRef<HTMLElement>(null);
  useEffect(() => { api<Snapshot>(`/api/sources/${sourceId}/snapshot?evidence_id=${evidenceId}`).then(setSnap); }, [sourceId, evidenceId]);
  useEffect(() => { active.current?.scrollIntoView({ block: "center" }); }, [snap]);
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && onClose();
    addEventListener("keydown", onKey);
    return () => removeEventListener("keydown", onKey);
  }, [onClose]);
  const parts: React.ReactNode[] = [];
  if (snap) {
    let pos = 0;
    for (const h of snap.highlights) {
      if (h.start < pos) continue;
      parts.push(snap.text.slice(pos, h.start));
      parts.push(<mark key={h.evidence_id} ref={h.active ? active : undefined} className={h.active ? "bg-yellow-300" : "bg-yellow-100"}>{snap.text.slice(h.start, h.end)}</mark>);
      pos = h.end;
    }
    parts.push(snap.text.slice(pos));
  }
  return (
    <div className="fixed inset-0 bg-black/40 flex items-center justify-center z-30" onClick={onClose}>
      <div role="dialog" aria-modal="true" aria-label="Saved page snapshot" className="bg-white rounded-lg shadow-xl w-[min(900px,92vw)] max-h-[85vh] flex flex-col" onClick={(e) => e.stopPropagation()}>
        <div className="flex items-center gap-2 border-b p-3">
          <div className="flex-1 min-w-0">
            <p className="font-semibold truncate">{snap?.title ?? "Loading..."}</p>
            <p className="text-xs text-slate-500 truncate">Saved snapshot of {snap?.url}</p>
          </div>
          <button onClick={onClose} className="inline-flex items-center gap-1.5 rounded bg-slate-100 px-2 py-1 text-sm"><Icon name="cross" />Close</button>
        </div>
        <pre className="whitespace-pre-wrap text-sm p-4 overflow-auto">{parts}</pre>
      </div>
    </div>
  );
}

function History() {
  const [rows, setRows] = useState<HistoryRow[]>([]);
  useEffect(() => { api<{ runs: HistoryRow[] }>("/api/runs").then((r) => setRows(r.runs)); }, []);
  return (
    <div className="max-w-4xl mx-auto mt-8 bg-white rounded shadow p-4">
      <h1 className="flex items-center gap-2 text-xl font-bold mb-3"><Icon name="clock" className="size-5" />Past runs</h1>
      <table className="w-full text-sm">
        <thead><tr className="text-left border-b"><th>#</th><th>Question</th><th>Depth</th><th>Status</th><th>Mode</th><th>Support rate</th></tr></thead>
        <tbody>
          {rows.map((r) => (
            <tr key={r.id} className="border-b border-slate-100">
              <td><a className="text-brand-700 hover:underline" href={`#/runs/${r.id}`}>{r.id}</a></td>
              <td>{r.question}</td><td>{r.depth}{r.pipeline === "baseline" ? " (baseline)" : ""}</td><td>{r.status}</td>
              <td>{r.mode.offline ? "offline" : "live"}</td><td>{fmtRate(r.support_rate_after_repair)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
