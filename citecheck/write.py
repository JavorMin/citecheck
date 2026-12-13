"""Steps 7-8: write the report with citations, turn cited spans into claims, and the uncited-sentence pass.
Both the Claude writer and the offline stand-in return API-shaped text blocks
({"text", "citations": [content_block_location...]}); everything after that is shared code."""
import json
import re
from collections import defaultdict
from dataclasses import dataclass, field

from . import db, llm, prompts
from .config import S
from .plan import standin_script
from .textutil import keywords, norm_ws, numbers, sentences

BODY_SECTIONS = {"Short answer", "Key findings", "Comparison", "Where sources disagree"}


def source_numbers(run_id: int) -> dict[int, int]:
    """Source id -> citation number. Primaries with evidence, ordered by the first sub-question that used them,
    then by evidence order inside that sub-question's loop (deterministic even though loops run concurrently).
    Duplicates share their primary's number."""
    first: dict[int, tuple[int, int]] = {}
    for r in db.query("SELECT COALESCE(s.duplicate_of, s.id) AS pid, q.idx AS qidx, e.id AS eid FROM evidence e "
                      "JOIN sources s ON s.id=e.source_id JOIN subquestions q ON q.id=e.subq_id "
                      "WHERE e.run_id=? AND s.fetch_status='ok'", (run_id,)):
        first[r["pid"]] = min(first.get(r["pid"], (r["qidx"], r["eid"])), (r["qidx"], r["eid"]))
    nums = {pid: i + 1 for i, pid in enumerate(sorted(first, key=first.get))}
    for d in db.query("SELECT id, duplicate_of FROM sources WHERE run_id=? AND duplicate_of IS NOT NULL", (run_id,)):
        if d["duplicate_of"] in nums:
            nums[d["id"]] = nums[d["duplicate_of"]]
    return nums


@dataclass
class WriteInput:
    question: str
    plan: dict
    nums: dict[int, int]
    docs: list[dict] = field(default_factory=list)
    block_map: dict[tuple[int, int], int] = field(default_factory=dict)   # (doc index, block index) -> evidence id
    aliases: dict[int, tuple[int, int]] = field(default_factory=dict)     # every evidence id -> its block
    conflicts: list[dict] = field(default_factory=list)
    gaps: list[str] = field(default_factory=list)


def build_input(run_id: int, question: str, plan: dict, gaps: list[str]) -> WriteInput:
    nums = source_numbers(run_id)
    wi = WriteInput(question=question, plan=plan, nums=nums, gaps=gaps)
    by_num, same_span = defaultdict(list), {}
    for e in db.query("SELECT * FROM evidence WHERE run_id=? ORDER BY id", (run_id,)):
        if e["source_id"] not in nums:
            continue
        key = (e["source_id"], e["char_start"], e["char_end"])   # one quote saved by several sub-questions
        if key in same_span:
            same_span[e["id"]] = same_span[key]
            continue
        same_span[key] = e["id"]
        by_num[nums[e["source_id"]]].append(e)
    primaries = {n: sid for sid, n in nums.items()
                 if db.one("SELECT duplicate_of FROM sources WHERE id=?", (sid,))["duplicate_of"] is None}
    for n in sorted(by_num):
        src = db.one("SELECT * FROM sources WHERE id=?", (primaries[n],))
        meta = {"domain": src["domain"], "url": src["url"], "type": src["source_type"],
                "published": src["published_at"], "commercial_interest": bool(src["interested_party"])}
        wi.docs.append({"type": "document", "title": f"[{n}] {src['title'] or src['domain']}"[:200],
                        "context": json.dumps(meta), "citations": {"enabled": True},
                        "source": {"type": "content", "content": [{"type": "text", "text": e["quote"]}
                                                                  for e in by_num[n]]}})
        for bi, e in enumerate(by_num[n]):
            wi.block_map[(n - 1, bi)] = e["id"]
            wi.aliases[e["id"]] = (n - 1, bi)
    for eid, first in same_span.items():
        if isinstance(eid, int):
            wi.aliases[eid] = wi.aliases[first]
    for c in db.query("SELECT * FROM conflicts WHERE run_id=? ORDER BY id", (run_id,)):
        sides = json.loads(c["sides_json"])
        wi.conflicts.append({**c, "sides": sides,
                             "numbers": [sorted({nums[s] for s in side["source_ids"] if s in nums}) for side in sides]})
    return wi


def brief(wi: WriteInput) -> str:
    lines = [f"Research question: {wi.question}"]
    if wi.plan.get("must_contain"):
        lines.append("A good answer must contain: " + "; ".join(wi.plan["must_contain"]))
    if wi.conflicts:
        lines.append("Conflicts found by the comparison step (source numbers match the document titles):")
        for c in wi.conflicts:
            lines.append(f"- {c['topic']} ({c['kind']}): sources {c['numbers'][0]} vs {c['numbers'][1]}. "
                         f"{c['explanation']}")
    if wi.gaps:
        lines.append("Gaps reported while gathering: " + "; ".join(wi.gaps))
    lines.append("Write the report now.")
    return "\n".join(lines)


def _blocks(resp) -> list[dict]:
    return [{"text": b.text, "citations": [c.model_dump() for c in (b.citations or [])]}
            for b in resp.content if b.type == "text"]


async def claude_write(ctx, wi: WriteInput) -> list[dict]:
    async def make():
        async with llm.client().beta.messages.stream(
                model=S.model, max_tokens=32000, system=prompts.WRITER,
                messages=[{"role": "user", "content": [*wi.docs, {"type": "text", "text": brief(wi)}]}],
                output_config={"effort": "high"}, **llm.COMMON) as stream:
            buf = ""
            async for event in stream:
                if event.type == "text":
                    buf += event.text
                    if len(buf) >= 200:
                        db.add_event(ctx.run_id, "report_delta", {"text": buf})
                        buf = ""
            if buf:
                db.add_event(ctx.run_id, "report_delta", {"text": buf})
            return await stream.get_final_message()
    return _blocks(await llm.call(ctx, "write", make))


def _cite(text: str, doc: int, block: int, quote: str) -> dict:
    return {"text": text, "citations": [{"type": "content_block_location", "cited_text": quote, "document_index": doc,
                                         "start_block_index": block, "end_block_index": block + 1}]}


async def offline_write(ctx, wi: WriteInput) -> list[dict]:
    """Deterministic stand-in: restates each evidence quote as a cited bullet, lists the detected conflicts,
    and plants the claim + uncited sentence configured in fixtures/web/standin.json so verification has
    something real to catch."""
    plant = standin_script().get("planted", {})
    where = wi.aliases
    ev = {e["id"]: e for e in db.query("SELECT * FROM evidence WHERE run_id=?", (ctx.run_id,))}
    out = [{"text": "## Short answer\n\nOffline stand-in report: assembled from the saved evidence by deterministic "
                    "code, not written by a model. ", "citations": []}]
    if plant.get("uncited_sentence"):
        out.append({"text": plant["uncited_sentence"] + " ", "citations": []})
    out.append({"text": "\n\n## Key findings\n", "citations": []})
    subqs = db.query("SELECT * FROM subquestions WHERE run_id=? ORDER BY idx", (ctx.run_id,))
    used, planted = set(), False
    for sq in subqs:
        items = [e for e in ev.values() if e["subq_id"] == sq["id"] and e["id"] in where and where[e["id"]] not in used]
        used |= {where[e["id"]] for e in items}   # each distinct quote is stated once
        if not items:
            continue
        out.append({"text": f"\n### {sq['text']}\n", "citations": []})
        for e in items:
            src = db.one("SELECT domain FROM sources WHERE id=?", (e["source_id"],))
            text = norm_ws(e["quote"])
            if not planted and plant.get("quote_contains") and plant["quote_contains"] in text:
                text, planted = plant["claim"], True
            out += [{"text": f"- {src['domain']} reports: ", "citations": []}, _cite(text, *where[e["id"]], e["quote"]),
                    {"text": "\n", "citations": []}]
    out.append({"text": "\n## Where sources disagree\n", "citations": []})
    for c in wi.conflicts:
        a, b = c["sides"][0]["evidence_ids"][0], c["sides"][1]["evidence_ids"][0]
        if a not in where or b not in where:
            continue
        out += [{"text": f"- **{c['topic']}** ({c['kind']}): ", "citations": []},
                _cite(norm_ws(ev[a]["quote"]), *where[a], ev[a]["quote"]), {"text": " versus ", "citations": []},
                _cite(norm_ws(ev[b]["quote"]), *where[b], ev[b]["quote"]),
                {"text": f" Likely reason: {c['explanation']}\n", "citations": []}]
    if not wi.conflicts:
        out.append({"text": "- No disagreements were detected between the sources.\n", "citations": []})
    out.append({"text": "\n## What could not be established\n" +
                ("".join(f"- {g}\n" for g in wi.gaps) or "- Nothing was flagged during gathering.\n"),
                "citations": []})
    return out


def to_segments(blocks: list[dict], block_map: dict) -> list[dict]:
    """Citation bookkeeping: map each cited span's (document, block range) to evidence ids.
    A citation that points at no saved evidence is dropped (the span then counts as uncited)."""
    segs = []
    for b in blocks:
        ids = []
        for c in b.get("citations") or []:
            if c.get("type") != "content_block_location":
                continue
            for bi in range(c["start_block_index"], c["end_block_index"]):
                eid = block_map.get((c["document_index"], bi))
                if eid and eid not in ids:
                    ids.append(eid)
        segs.append({"text": b["text"], "evidence_ids": ids} if ids else {"text": b["text"]})
    return segs


def _sections(segs: list[dict]) -> list[str]:
    """The '## ' section in effect at the start of each segment."""
    out, current = [], ""
    for s in segs:
        out.append(current)
        for line in s["text"].split("\n"):
            if line.startswith("## "):
                current = line[3:].strip()
    return out


def _sentence_around(full: str, start: int, end: int) -> str:
    left = max(full.rfind(". ", 0, start), full.rfind("\n", 0, start))
    left = 0 if left < 0 else left + 1
    right = [i for i in (full.find(". ", end), full.find("\n", end)) if i >= 0]
    return full[left:(min(right) + 1 if right else len(full))].strip()


def make_claims(ctx, segs: list[dict], action: str | None = None, originals: dict | None = None) -> None:
    """Create a claim row for every cited segment that has none yet (status 'checking')."""
    sections = _sections(segs)
    full, offsets = "", []
    for s in segs:
        offsets.append(len(full))
        full += s["text"]
    idx = db.one("SELECT COALESCE(MAX(idx), 0) n FROM claims WHERE run_id=?", (ctx.run_id,))["n"]
    for i, s in enumerate(segs):
        if s.get("evidence_ids") and "claim" not in s:
            idx += 1
            text = s["text"].strip()
            s["claim"] = db.insert("claims", run_id=ctx.run_id, idx=idx, section=sections[i], text=text,
                                   original_text=(originals or {}).get(i, text),
                                   sentence=_sentence_around(full, offsets[i], offsets[i] + len(s["text"])),
                                   evidence_ids_json=json.dumps(s["evidence_ids"]), status="checking",
                                   repair_action=action)


def flag_uncited(segs: list[dict]) -> list[tuple[int, str]]:
    """Uncited sentences with a figure in the body sections. ponytail: 'factual' = contains a number;
    non-numeric uncited claims pass. An LLM classifier would catch more."""
    flagged, section = [], ""
    for i, s in enumerate(segs):
        for line in s["text"].split("\n"):
            if line.startswith("## "):
                section = line[3:].strip()
                continue
            if s.get("evidence_ids") or line.startswith("#") or line.lstrip().startswith("|"):
                continue
            if section in BODY_SECTIONS:
                flagged += [(i, sent) for sent in sentences(line) if numbers(sent) and len(keywords(sent)) >= 3]
    return flagged


async def claude_fixup(ctx, wi: WriteInput, flagged: list[str]) -> list[list[dict] | None]:
    numbered = "\n".join(f"{i + 1}: {s}" for i, s in enumerate(flagged))
    resp = await llm.call(ctx, "fixup", lambda: llm.client().beta.messages.create(
        model=S.model, max_tokens=16000, system=prompts.WRITER,
        messages=[{"role": "user", "content": [*wi.docs, {"type": "text", "text": f"{prompts.FIXUP}\n\n{numbered}"}]}],
        output_config={"effort": "medium"}, **llm.COMMON))
    return parse_fixup(_blocks(resp), len(flagged))


def parse_fixup(blocks: list[dict], n: int) -> list[list[dict] | None]:
    """'N: sentence' / 'N: REMOVE' lines -> replacement blocks per flagged sentence (None = remove).
    A replacement without any citation counts as removal: it would still be uncited."""
    lines: list[list[dict]] = [[]]
    for b in blocks:
        for j, part in enumerate(b["text"].split("\n")):
            if j:
                lines.append([])
            if part:
                lines[-1].append({"text": part, "citations": b["citations"]})
    out: list[list[dict] | None] = [None] * n
    for line in lines:
        if not line:
            continue
        m = re.match(r"\s*(\d+)\s*:\s*", line[0]["text"])
        if not m or not 1 <= int(m.group(1)) <= n:
            continue
        first = {**line[0], "text": line[0]["text"][m.end():]}
        rest = [first, *line[1:]]
        joined = "".join(x["text"] for x in rest).strip()
        if joined.upper() != "REMOVE" and any(x["citations"] for x in rest):
            out[int(m.group(1)) - 1] = [x for x in rest if x["text"]]
    return out


async def offline_fixup(ctx, wi: WriteInput, flagged: list[str]) -> list[list[dict] | None]:
    return [None] * len(flagged)   # the stand-in cannot cite new text, so every flagged sentence is removed


async def uncited_pass(ctx, steps, wi: WriteInput, segs: list[dict]) -> list[dict]:
    """Send uncited factual sentences back to the writer once: each comes back cited or is removed.
    Removed ones stay visible in the ledger as claims with status 'removed'."""
    flagged = flag_uncited(segs)
    if not flagged:
        return segs
    replacements = await steps.fixup(ctx, wi, [s for _, s in flagged])
    idx = db.one("SELECT COALESCE(MAX(idx), 0) n FROM claims WHERE run_id=?", (ctx.run_id,))["n"]
    for (si, sentence), repl in sorted(zip(flagged, replacements), key=lambda x: -x[0][0]):
        segs[si] = {**segs[si], "text": segs[si]["text"].replace(sentence, "", 1)}
        if repl is None:
            idx += 1
            db.insert("claims", run_id=ctx.run_id, idx=idx, section="", text=sentence, original_text=sentence,
                      sentence=sentence, evidence_ids_json="[]", status="removed",
                      repair_action="uncited sentence removed")
            db.add_event(ctx.run_id, "verdict", {"claim_idx": idx, "verdict": "removed", "round": 0,
                                                 "action": "uncited sentence removed", "text": sentence})
        else:
            new = to_segments(repl, wi.block_map)
            segs[si + 1:si + 1] = new
            make_claims(ctx, segs, action="cited in uncited-sentence fix-up",
                        originals={si + 1 + k: sentence for k in range(len(new))})
    return segs
