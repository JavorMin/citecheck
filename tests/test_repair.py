"""Repair control flow (deterministic in both modes): re-cite, rewrite, remove after two rounds."""
import asyncio
import json
from types import SimpleNamespace

from citecheck import db, repair
from citecheck.run import Ctx
from citecheck.tools import Budget, ToolBox
from citecheck.verify import Verdict, lexical_verdict


def _setup(claim_text, cite_quote_index):
    rid = db.insert("runs", question="q", depth="quick", status="running")
    sq = db.insert("subquestions", run_id=rid, idx=1, text="sq")
    text = "Alpha holds 50 million vectors per node. Beta runs at 12 ms p95 latency."
    sid = db.insert("sources", run_id=rid, url="https://a.example", domain="a.example", text=text, fetch_status="ok")
    ev = []
    for q in text.split(". "):
        q = q if q.endswith(".") else q + "."
        start = text.index(q)
        ev.append(db.insert("evidence", run_id=rid, source_id=sid, subq_id=sq, quote=q, char_start=start,
                            char_end=start + len(q)))
    cid = db.insert("claims", run_id=rid, idx=1, text=claim_text, original_text=claim_text, sentence=claim_text,
                    evidence_ids_json=json.dumps([ev[cite_quote_index]]), status="not_supported")
    budget = Budget.for_depth("quick")
    return Ctx(rid, "q", "quick", budget, ToolBox(rid, budget), None), cid, ev


async def lexical(ctx, claim, sentence, rows):
    return lexical_verdict(claim, [r["quote"] for r in rows])


def test_recite_finds_the_supporting_passage():
    ctx, cid, ev = _setup("Beta runs at 12 ms p95 latency.", 0)       # cited the wrong passage
    ctx.steps = SimpleNamespace(verify=lexical, rewrite=repair.offline_rewrite, verifier_name="lexical")
    asyncio.run(repair.repair(ctx, ctx.steps))
    c = db.one("SELECT * FROM claims WHERE id=?", (cid,))
    assert c["status"] == "supported" and c["repair_action"] == "re-cited"
    assert json.loads(c["evidence_ids_json"]) == [ev[1]]


def test_rewrite_softens_to_what_the_passage_says():
    ctx, cid, _ = _setup("Alpha holds 900 million vectors per node.", 0)
    ctx.steps = SimpleNamespace(verify=lexical, rewrite=repair.offline_rewrite, verifier_name="lexical")
    asyncio.run(repair.repair(ctx, ctx.steps))
    c = db.one("SELECT * FROM claims WHERE id=?", (cid,))
    assert c["status"] == "supported" and c["repair_action"] == "rewritten"
    assert c["text"] == "Alpha holds 50 million vectors per node." and c["original_text"].startswith("Alpha holds 900")


def test_still_unsupported_after_two_rounds_is_removed_but_kept_in_ledger():
    ctx, cid, _ = _setup("Alpha holds 900 million vectors per node.", 0)
    calls = []

    async def never(ctx_, claim, sentence, rows):
        calls.append(claim)
        return Verdict(verdict="not_supported", uncovered_part="all", reason="stub")

    async def rewrite(ctx_, claim, rows):
        return claim + " (softened)"

    ctx.steps = SimpleNamespace(verify=never, rewrite=rewrite, verifier_name="stub")
    asyncio.run(repair.repair(ctx, ctx.steps))
    c = db.one("SELECT * FROM claims WHERE id=?", (cid,))
    assert c["status"] == "removed" and c["repair_action"].endswith("removed")
    rounds = {r["round"] for r in db.query("SELECT round FROM claim_checks WHERE claim_id=?", (cid,))}
    assert rounds == {1, 2}                                   # exactly two repair rounds, then removal
