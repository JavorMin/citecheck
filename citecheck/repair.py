"""Step 10: repair. Deterministic control flow in both modes:
(a) re-cite from the evidence store, else (b) rewrite down to what the passage says, re-verify;
at most two rounds; anything still not supported is removed from the body and stays in the ledger."""
import json

from pydantic import BaseModel

from . import db, llm, prompts
from .config import S
from .textutil import keywords, norm_ws, numbers
from .verify import judge, passages, record

BAD = ("not_supported", "contradicted", "partially_supported")


class Rewrite(BaseModel):
    sentence: str


async def claude_rewrite(ctx, claim: str, rows: list[dict]) -> str:
    text = "\n".join(f"<passage>{r['quote']}</passage>" for r in rows)
    resp = await llm.call(ctx, "rewrite", lambda: llm.client().beta.messages.parse(
        model=S.model, max_tokens=16000, system=prompts.REWRITER,
        messages=[{"role": "user", "content": f"<claim>{claim}</claim>\n{text}"}],
        output_format=Rewrite, output_config={"effort": "medium"}, **llm.COMMON))
    return resp.parsed_output.sentence.strip() if resp.parsed_output else ""


async def offline_rewrite(ctx, claim: str, rows: list[dict]) -> str:
    """Stand-in: the softest faithful rewrite is the cited passage itself."""
    return norm_ws(rows[0]["quote"]) if rows else ""


def candidates(run_id: int, claim: str, exclude: list[int], top: int = 3) -> list[int]:
    """Evidence items that share terms/figures with the claim (prefilter before the verifier)."""
    ck, cn = keywords(claim), numbers(claim)
    scored, spans = [], {(e["source_id"], e["char_start"]) for e in db.query(
        f"SELECT source_id, char_start FROM evidence WHERE id IN ({','.join('?' * len(exclude))})", exclude)}
    for e in db.query("SELECT e.id, e.quote, e.source_id, e.char_start FROM evidence e JOIN sources s ON "
                      "s.id=e.source_id WHERE e.run_id=? AND s.fetch_status='ok' ORDER BY e.id", (run_id,)):
        if e["id"] in exclude or (e["source_id"], e["char_start"]) in spans:
            continue
        spans.add((e["source_id"], e["char_start"]))   # the same quote saved twice is one candidate
        score = len(ck & keywords(e["quote"])) + 2 * len(cn & numbers(e["quote"]))
        if score >= 2:
            scored.append((-score, e["id"]))
    return [eid for _, eid in sorted(scored)[:top]]


async def repair_one(ctx, steps, c: dict, round_: int) -> None:
    cited = json.loads(c["evidence_ids_json"])
    for eid in candidates(ctx.run_id, c["text"], cited):                           # (a) re-cite
        v, model = await judge(ctx, steps, c["text"], c["sentence"], [eid])
        if v.verdict == "supported":
            record(ctx, c, [eid], v, model, round_, "re-cited")
            db.update("claims", c["id"], repair_action="re-cited")
            return
        record(ctx, c, [eid], v, model, round_, "re-cite candidate rejected", apply=False)
    new_text = await steps.rewrite(ctx, c["text"], passages(cited)) if cited else ""   # (b) rewrite
    if not new_text or new_text == c["text"]:
        return
    v, model = await judge(ctx, steps, new_text, new_text, cited)
    record(ctx, c, cited, v, model, round_, "rewritten", new_text=new_text)
    db.update("claims", c["id"], repair_action="rewritten", sentence=new_text)


async def repair(ctx, steps, rounds: int = 2) -> None:
    for round_ in range(1, rounds + 1):
        bad = db.query(f"SELECT * FROM claims WHERE run_id=? AND status IN {BAD} ORDER BY idx", (ctx.run_id,))
        if not bad:
            break
        db.add_event(ctx.run_id, "stage", {"stage": "repair", "round": round_, "claims": len(bad)})
        for c in bad:
            try:
                await repair_one(ctx, steps, c, round_)
            except llm.LLMError as e:
                db.add_event(ctx.run_id, "error", {"step": "repair", "claim_idx": c["idx"], "message": str(e),
                                                   "fatal": False})
    # (c) whatever is still unsupported leaves the report body; partially supported claims stay, labelled.
    for c in db.query("SELECT * FROM claims WHERE run_id=? AND status IN ('not_supported','contradicted')",
                      (ctx.run_id,)):
        action = f"{c['repair_action']}; removed" if c["repair_action"] else "removed"
        db.update("claims", c["id"], status="removed", repair_action=action)
        db.add_event(ctx.run_id, "verdict", {"claim_idx": c["idx"], "verdict": "removed", "round": rounds,
                                             "action": action, "applied": True, "text": c["text"][:300]})
