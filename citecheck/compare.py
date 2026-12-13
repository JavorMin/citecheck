"""Step 5: compare evidence per sub-question -> agreements + conflicts. Claude or the offline stand-in.
Validation of the output (evidence ids must exist, sides must come from different sources) is shared code."""
import json
from datetime import date
from typing import Literal

from pydantic import BaseModel

from . import db, llm, prompts
from .config import S
from .textutil import entities, jaccard, keywords, numbers

Kind = Literal["direct contradiction", "different conditions", "older vs newer", "interested party vs independent"]


class Side(BaseModel):
    position: str
    evidence_ids: list[int]


class Conflict(BaseModel):
    topic: str
    kind: Kind
    side_a: Side
    side_b: Side
    explanation: str


class Comparison(BaseModel):
    agreements: list[str]
    conflicts: list[Conflict]


def evidence_items(run_id: int, subq_ids: list[int]) -> list[dict]:
    marks = ",".join("?" for _ in subq_ids)
    return db.query(
        "SELECT e.*, s.domain, s.title, s.published_at, s.source_type, s.interested_party, "
        "COALESCE(s.duplicate_of, s.id) AS primary_id FROM evidence e JOIN sources s ON s.id=e.source_id "
        f"WHERE e.run_id=? AND e.subq_id IN ({marks}) ORDER BY e.id", (run_id, *subq_ids))


async def claude_compare(ctx, subq_text: str, items: list[dict]) -> Comparison:
    listing = "\n\n".join(
        f"[evidence {it['id']}] {it['domain']} ({it['source_type'] or 'unknown type'}, "
        f"{it['published_at'] or 'undated'}{', has a commercial interest' if it['interested_party'] else ''})"
        f"{' stance: ' + it['stance'] if it['stance'] else ''}\n<quote>{it['quote']}</quote>" for it in items)
    resp = await llm.call(ctx, "compare", lambda: llm.client().beta.messages.parse(
        model=S.model, max_tokens=16000, system=prompts.COMPARER,
        messages=[{"role": "user", "content": f"Sub-question: {subq_text}\n\nEvidence items:\n\n{listing}"}],
        output_format=Comparison, output_config={"effort": "medium"}, **llm.COMMON))
    if resp.parsed_output is None:
        raise llm.LLMError("compare: no parsed output")
    return resp.parsed_output


def _date(s: str | None) -> date | None:
    try:
        return date.fromisoformat((s or "")[:10])
    except ValueError:
        return None


EXPLAIN = {
    "older vs newer": "{old} is the older page and {new} the newer one; the newer figure likely reflects a later "
                      "version, so prefer the newer source.",
    "interested party vs independent": "{interested} has a commercial interest in the answer; weigh the "
                                       "independent source more.",
    "direct contradiction": "Both describe the same measurement but report different figures; likely different "
                            "hardware, load or configuration. Neither source alone settles it.",
}


async def offline_compare(ctx, subq_text: str, items: list[dict]) -> Comparison:
    """Deterministic stand-in: two quotes from different sources that talk about the same entity and terms
    (keyword Jaccard >= 0.4) but each carry a figure the other lacks are a conflict; shared figures agree."""
    conflicts, agreements, seen = [], [], set()
    for i, a in enumerate(items):
        for b in items[i + 1:]:
            pair = tuple(sorted((a["primary_id"], b["primary_id"])))
            if a["primary_id"] == b["primary_id"] or pair in seen:
                continue
            ea, eb = entities(a["quote"]), entities(b["quote"])
            if (ea or eb) and not ea & eb:
                continue
            ka, kb = keywords(a["quote"]), keywords(b["quote"])
            if jaccard(ka, kb) < 0.4:
                continue
            na, nb = numbers(a["quote"]), numbers(b["quote"])
            if na - nb and nb - na:
                seen.add(pair)
                da, db_ = _date(a["published_at"]), _date(b["published_at"])
                if da and db_ and abs((da - db_).days) >= 365:
                    kind = "older vs newer"
                    old, new = (a, b) if da < db_ else (b, a)
                    explanation = EXPLAIN[kind].format(old=old["domain"], new=new["domain"])
                elif bool(a["interested_party"]) != bool(b["interested_party"]):
                    kind = "interested party vs independent"
                    explanation = EXPLAIN[kind].format(interested=(a if a["interested_party"] else b)["domain"])
                else:
                    kind, explanation = "direct contradiction", EXPLAIN["direct contradiction"]
                terms = ", ".join(sorted(t for t in (ka & kb) - (ea | eb) if not any(ch.isdigit() for ch in t))[:4])
                topic = f"{' / '.join(sorted(x.capitalize() for x in ea & eb)) or 'Figures'}: {terms}"
                conflicts.append(Conflict(topic=topic, kind=kind, explanation=explanation,
                                          side_a=Side(position=a["quote"], evidence_ids=[a["id"]]),
                                          side_b=Side(position=b["quote"], evidence_ids=[b["id"]])))
            elif na & nb:
                agreements.append(f"{a['domain']} and {b['domain']} agree on {', '.join(sorted(na & nb))}.")
    return Comparison(agreements=agreements, conflicts=conflicts)


def conflict_key(sides: list[dict]) -> str:
    return "|".join(sorted(",".join(map(str, s["source_ids"])) for s in sides))


def store(ctx, subq_id: int, comparison: Comparison, items: list[dict], followup: str | None = None) -> int:
    """Validate ids against the evidence actually given, then persist. Returns the number stored."""
    valid = {it["id"]: it for it in items}
    before = {conflict_key(json.loads(c["sides_json"]))
              for c in db.query("SELECT sides_json FROM conflicts WHERE run_id=? AND subq_id=?", (ctx.run_id, subq_id))}
    db.execute("DELETE FROM conflicts WHERE run_id=? AND subq_id=?", (ctx.run_id, subq_id))
    # The same disagreement found under another sub-question is not repeated.
    known = {frozenset(map(tuple, (s["source_ids"] for s in json.loads(c["sides_json"]))))
             for c in db.query("SELECT sides_json FROM conflicts WHERE run_id=?", (ctx.run_id,))}
    stored = 0
    for c in comparison.conflicts:
        sides = []
        for side in (c.side_a, c.side_b):
            ids = [i for i in side.evidence_ids if i in valid]
            sides.append({"position": side.position, "evidence_ids": ids,
                          "source_ids": sorted({valid[i]["primary_id"] for i in ids})})
        if not sides[0]["evidence_ids"] or not sides[1]["evidence_ids"] or sides[0]["source_ids"] == sides[1]["source_ids"]:
            continue   # invented ids, or both "sides" from the same source
        key = frozenset(tuple(s["source_ids"]) for s in sides)
        if key in known:
            continue
        known.add(key)
        db.insert("conflicts", run_id=ctx.run_id, subq_id=subq_id, topic=c.topic, kind=c.kind,
                  sides_json=json.dumps(sides), explanation=c.explanation, followup=followup)
        domains = [[valid[i]["domain"] for i in s["evidence_ids"]][0] for s in sides]
        k = conflict_key(sides)   # same source pair = same disagreement; a re-check updates that feed entry
        db.add_event(ctx.run_id, "conflict", {"key": k, "update": k in before, "topic": c.topic, "kind": c.kind,
                                              "domains": domains, "followup": followup})
        stored += 1
    return stored
