"""Step 9: verify each claim against the passage(s) it cites, in isolation from the writer's context.
Code checks run first in both modes; then Claude (structured output) or the offline lexical stand-in judges."""
import asyncio
import json
from typing import Literal

from pydantic import BaseModel

from . import db, llm, prompts
from .config import S
from .textutil import keywords, numbers


class Verdict(BaseModel):
    verdict: Literal["supported", "partially_supported", "not_supported", "contradicted"]
    uncovered_part: str
    reason: str


def passages(evidence_ids: list[int], context_chars: int = 300) -> list[dict]:
    out = []
    for eid in evidence_ids:
        row = db.one("SELECT e.*, s.text AS snapshot, s.domain, s.fetch_status, s.run_id AS source_run "
                     "FROM evidence e JOIN sources s ON s.id=e.source_id WHERE e.id=?", (eid,))
        if row:
            snap = row["snapshot"] or ""
            row["context"] = snap[max(0, row["char_start"] - context_chars):row["char_end"] + context_chars]
            out.append(row)
    return out


def code_check(run_id: int, evidence_ids: list[int], rows: list[dict]) -> str | None:
    """Deterministic checks: there is a citation, every cited quote is verbatim in its snapshot, and the
    source was really fetched (status ok) in this run."""
    if not evidence_ids:
        return "the claim has no citation"
    if len(rows) != len(evidence_ids):
        return "a cited evidence item does not exist"
    for r in rows:
        if r["run_id"] != run_id or r["source_run"] != run_id:
            return "a cited source belongs to a different run"
        if r["fetch_status"] != "ok":
            return "a cited source was not fetched successfully"
        if (r["snapshot"] or "")[r["char_start"]:r["char_end"]] != r["quote"]:
            return "a cited quote is not verbatim in the saved snapshot"
    return None


async def claude_verify(ctx, claim: str, sentence: str, rows: list[dict]) -> Verdict:
    text = "\n\n".join(f"<passage source=\"{r['domain']}\">\n<quote>{r['quote']}</quote>\n"
                       f"<surrounding_text>{r['context']}</surrounding_text>\n</passage>" for r in rows)
    content = (f"<claim>{claim}</claim>\n<sentence_containing_claim>{sentence}</sentence_containing_claim>\n\n"
               f"{text}\n\nJudge whether the passages support the claim.")
    resp = await llm.call(ctx, "verify", lambda: llm.client().beta.messages.parse(
        model=S.model, max_tokens=16000, system=prompts.VERIFIER, messages=[{"role": "user", "content": content}],
        output_format=Verdict, output_config={"effort": "high"}, **llm.COMMON))
    if resp.parsed_output is None:
        raise llm.LLMError("verify: no parsed output")
    return resp.parsed_output


def lexical_verdict(claim: str, quotes: list[str]) -> Verdict:
    """Offline stand-in verifier: figures in the claim must appear in the quotes; then content-word coverage
    decides supported (>= 0.75) / partially (>= 0.5) / not supported. It never says 'contradicted'."""
    text = " ".join(quotes)
    missing = numbers(claim) - numbers(text)
    cw, pw = keywords(claim), keywords(text)
    coverage = len(cw & pw) / len(cw) if cw else 0.0
    uncovered = ", ".join(sorted(missing | (cw - pw)))
    if missing:
        return Verdict(verdict="not_supported", uncovered_part=uncovered,
                       reason=f"figures {', '.join(sorted(missing))} do not appear in the cited passage")
    if coverage >= 0.75:
        return Verdict(verdict="supported", uncovered_part=uncovered, reason=f"term coverage {coverage:.2f}")
    if coverage >= 0.5:
        return Verdict(verdict="partially_supported", uncovered_part=uncovered, reason=f"term coverage {coverage:.2f}")
    return Verdict(verdict="not_supported", uncovered_part=uncovered, reason=f"term coverage {coverage:.2f}")


async def offline_verify(ctx, claim: str, sentence: str, rows: list[dict]) -> Verdict:
    return lexical_verdict(claim, [r["quote"] for r in rows])


async def judge(ctx, steps, claim: str, sentence: str, evidence_ids: list[int]) -> tuple[Verdict, str]:
    rows = passages(evidence_ids)
    problem = code_check(ctx.run_id, evidence_ids, rows)
    if problem:
        return Verdict(verdict="not_supported", uncovered_part=claim, reason=f"code check: {problem}"), "code"
    return await steps.verify(ctx, claim, sentence, rows), steps.verifier_name


def record(ctx, claim: dict, evidence_ids: list[int], v: Verdict, model: str, round_: int, action: str,
           apply: bool = True, new_text: str | None = None) -> None:
    db.insert("claim_checks", claim_id=claim["id"], evidence_ids_json=json.dumps(evidence_ids), verdict=v.verdict,
              uncovered_part=v.uncovered_part, reason=v.reason, round=round_, action=action, verifier_model=model,
              prompt_version=prompts.PROMPT_VERSION)
    if apply:
        cols = {"status": v.verdict, "evidence_ids_json": json.dumps(evidence_ids)}
        if new_text is not None:
            cols["text"] = new_text
        db.update("claims", claim["id"], **cols)
    db.add_event(ctx.run_id, "verdict", {"claim_idx": claim["idx"], "verdict": v.verdict, "round": round_,
                                         "action": action, "applied": apply,
                                         "text": (new_text or claim["text"])[:300]})


async def verify_all(ctx, steps) -> None:
    claims = db.query("SELECT * FROM claims WHERE run_id=? AND status='checking' ORDER BY idx", (ctx.run_id,))
    db.add_event(ctx.run_id, "claims", {"claims": [{"idx": c["idx"], "text": c["text"][:300]} for c in claims]})
    sem = asyncio.Semaphore(4)

    async def one(c):
        async with sem:
            ids = json.loads(c["evidence_ids_json"])
            try:
                v, model = await judge(ctx, steps, c["text"], c["sentence"], ids)
            except llm.LLMError as e:
                v, model = Verdict(verdict="not_supported", uncovered_part="", reason=f"verifier failed: {e}"), "error"
            record(ctx, c, ids, v, model, 0, "initial check")

    await asyncio.gather(*(one(c) for c in claims))
