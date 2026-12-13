// A deliberately small Markdown renderer for the report: headings, bullets, tables, bold and citation chips.
// ponytail: covers what the writer is told to emit; swap for react-markdown if reports get richer.
import type { ReactNode } from "react";

const INLINE = /(\[\[\d+\]\]\(#cite-\d+-\d+\)|\*\*[^*]+\*\*)/g;

export function Markdown({ text, chip }: { text: string; chip: (claimIdx: number, n: number) => ReactNode }) {
  const inline = (s: string): ReactNode[] =>
    s.split(INLINE).map((part, i) => {
      const cite = part.match(/^\[\[(\d+)\]\]\(#cite-(\d+)-(\d+)\)$/);
      if (cite) return <span key={i}>{chip(Number(cite[2]), Number(cite[3]))}</span>;
      if (part.startsWith("**") && part.endsWith("**")) return <strong key={i}>{part.slice(2, -2)}</strong>;
      return part;
    });

  const out: ReactNode[] = [];
  const lines = text.split("\n");
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    if (line.startsWith("### ")) out.push(<h3 key={i} className="mt-4 mb-1 font-semibold text-slate-800">{inline(line.slice(4))}</h3>);
    else if (line.startsWith("## ")) out.push(<h2 key={i} className="mt-6 mb-2 text-lg font-bold border-b border-slate-200">{inline(line.slice(3))}</h2>);
    else if (/^\s*[-*] /.test(line)) {
      const items: string[] = [];
      while (i < lines.length && /^\s*[-*] /.test(lines[i])) items.push(lines[i++].replace(/^\s*[-*] /, ""));
      i--;
      out.push(<ul key={i} className="list-disc pl-6 space-y-1">{items.map((it, j) => <li key={j}>{inline(it)}</li>)}</ul>);
    } else if (line.trim().startsWith("|")) {
      const rows: string[][] = [];
      while (i < lines.length && lines[i].trim().startsWith("|")) {
        const cells = lines[i++].trim().replace(/^\||\|$/g, "").split("|").map((c) => c.trim());
        if (!cells.every((c) => /^:?-+:?$/.test(c))) rows.push(cells);
      }
      i--;
      out.push(
        <table key={i} className="my-2 text-sm border border-slate-300">
          <tbody>{rows.map((r, j) => <tr key={j} className={j === 0 ? "bg-slate-100 font-semibold" : ""}>{r.map((c, k) => <td key={k} className="border border-slate-300 px-2 py-1">{inline(c)}</td>)}</tr>)}</tbody>
        </table>,
      );
    } else if (line.trim()) out.push(<p key={i} className="my-2">{inline(line)}</p>);
  }
  return <div className="leading-relaxed">{out}</div>;
}
