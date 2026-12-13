"""The pipeline: plan -> gather (parallel agent loops) -> dedupe/tag -> compare (+ one follow-up round)
-> write -> claims + uncited pass -> verify -> repair -> finish. Plus the P1 baseline pipeline."""
import asyncio
import json
import re
from dataclasses import dataclass, field
from types import SimpleNamespace

from . import compare, db, gather, plan, repair, verify, web, write
from .config import S
from .textutil import containment, find_verbatim, keywords, shingles
from .tools import Budget, ToolBox, ToolError

STEPS = {
    "claude": SimpleNamespace(plan=plan.claude_plan, turn=gather.claude_turn, compare=compare.claude_compare,
                              write=write.claude_write, fixup=write.claude_fixup, verify=verify.claude_verify,
                              rewrite=repair.claude_rewrite, verifier_name=S.model),
    "offline": SimpleNamespace(plan=plan.offline_plan, turn=gather.offline_turn, compare=compare.offline_compare,
                               write=write.offline_write, fixup=write.offline_fixup, verify=verify.offline_verify,
                               rewrite=repair.offline_rewrite, verifier_name="offline-lexical"),
}


@dataclass
class Ctx:
    run_id: int
    question: str
    depth: str
    budget: Budget
    tools: ToolBox
    steps: SimpleNamespace
    plan: dict = field(default_factory=dict)


def stage(ctx: Ctx, name: str, **extra) -> None:
    db.add_event(ctx.run_id, "stage", {"stage": name, **extra})
    db.update("runs", ctx.run_id, spent_json=json.dumps({**ctx.budget.spent, "seconds": round(ctx.budget.elapsed(), 1)}))


def create_run(question: str, depth: str, pipeline: str = "full") -> int:
    budget = Budget.for_depth(depth)
    return db.insert("runs", question=question, depth=depth, pipeline=pipeline, status="queued",
                     budget_json=json.dumps(budget.limits), spent_json=json.dumps(budget.spent),
                     mode_json=json.dumps(S.mode()), started_at=db.now(), model=S.model)


def _add_subq(run_id: int, idx: int, text: str, queries: list[str]) -> dict:
    sid = db.insert("subquestions", run_id=run_id, idx=idx, text=text, queries_json=json.dumps(queries),
                    status="pending")
    return {"id": sid, "idx": idx, "text": text, "queries": queries}


# ----------------------------------------------------------------------------- dedupe + tagging

def _label(domain: str) -> str:
    parts = domain.split(".")
    return re.sub(r"[^a-z0-9]", "", parts[-2] if len(parts) >= 2 else domain)


def tag(src: dict, others: list[dict]) -> tuple[str, bool]:
    """ponytail: URL/name heuristics, no model call. A site counts as a vendor (commercial interest) when its
    name is a product that other sources discuss. Upgrade to an LLM tagging call if tags matter more."""
    url, domain = src["url"].lower(), src["domain"]
    squash = lambda s: re.sub(r"[^a-z0-9]", "", (s or "").lower())  # noqa: E731
    label = _label(domain)
    vendor = len(label) > 3 and any(label in squash(o["text"]) for o in others)
    if any(k in url for k in ("forum", "/threads/", "reddit.", "stackoverflow.", "community.")):
        kind = "forum"
    elif domain.endswith(".edu") or "arxiv" in domain or "/papers/" in url:
        kind = "academic"
    elif domain.startswith("docs.") or "/docs/" in url or "/documentation/" in url:
        kind = "official docs"
    elif "news" in domain:
        kind = "news"
    elif vendor:
        kind = "vendor"
    else:
        kind = "independent"
    return kind, vendor


def dedupe_and_tag(ctx: Ctx) -> None:
    """Same canonical URL or near-identical text (>= 80% of 5-word shingles shared) = one source. The earliest-dated
    copy is the primary; evidence is re-pointed to it when the quote is verbatim there too."""
    srcs = db.query("SELECT * FROM sources WHERE run_id=? AND fetch_status='ok' AND duplicate_of IS NULL",
                    (ctx.run_id,))
    # Sources tagged in an earlier pass stay primary; among new ones the earliest-dated copy wins.
    srcs.sort(key=lambda s: (s["source_type"] is None, s["published_at"] or "9999", s["url"]))
    kept, sh = [], {}
    for s in srcs:
        sh[s["id"]] = shingles(s["text"])
        primary = next((k for k in kept if k["canonical_url"] == s["canonical_url"]
                        or containment(sh[k["id"]], sh[s["id"]]) >= 0.8), None)
        if not primary:
            kept.append(s)
            continue
        db.update("sources", s["id"], duplicate_of=primary["id"])
        db.add_event(ctx.run_id, "dedupe", {"duplicate": s["url"], "of": primary["url"]})
    # Merge evidence of every duplicate (also evidence saved on a known duplicate in a later round).
    for d in db.query("SELECT d.id, p.id AS pid, p.text AS ptext FROM sources d JOIN sources p ON p.id=d.duplicate_of "
                      "WHERE d.run_id=?", (ctx.run_id,)):
        for e in db.query("SELECT * FROM evidence WHERE source_id=?", (d["id"],)):
            span = find_verbatim(d["ptext"], e["quote"])
            if not span:
                continue
            if db.one("SELECT id FROM evidence WHERE source_id=? AND char_start=? AND char_end=? AND subq_id=?",
                      (d["pid"], *span, e["subq_id"])):
                db.execute("DELETE FROM evidence WHERE id=?", (e["id"],))
            else:
                db.update("evidence", e["id"], source_id=d["pid"], char_start=span[0], char_end=span[1],
                          quote=d["ptext"][span[0]:span[1]])
    for s in kept:
        kind, interested = tag(s, [o for o in kept if o["id"] != s["id"]])
        db.update("sources", s["id"], source_type=kind, interested_party=int(interested))


# ----------------------------------------------------------------------------- pipeline

async def _compare_all(ctx: Ctx, subqs: list[dict]) -> None:
    stage(ctx, "compare")
    for sq in subqs:
        items = compare.evidence_items(ctx.run_id, [sq["id"]])
        if len({i["primary_id"] for i in items}) >= 2:
            compare.store(ctx, sq["id"], await ctx.steps.compare(ctx, sq["text"], items), items)
    # One bounded follow-up gather round per unresolved direct contradiction (max 2), then re-compare.
    direct = db.query("SELECT * FROM conflicts WHERE run_id=? AND kind='direct contradiction' ORDER BY id LIMIT 2",
                      (ctx.run_id,))
    for c in direct:
        if ctx.budget.stop_reason():
            break
        stage(ctx, "follow-up", topic=c["topic"])
        idx = db.one("SELECT MAX(idx) n FROM subquestions WHERE run_id=?", (ctx.run_id,))["n"] + 1
        fq = _add_subq(ctx.run_id, idx, f"Is there a primary or newer source that settles the disagreement about "
                                        f"\"{c['topic']}\"?",
                       [f"{c['topic']} primary source", f"{c['topic']} latest measurements"])
        await gather.gather_subq(ctx, fq, ctx.steps.turn, max_rounds=min(3, ctx.budget.limits["rounds"]))
        dedupe_and_tag(ctx)
        sq = next(s for s in subqs if s["id"] == c["subq_id"])
        items = compare.evidence_items(ctx.run_id, [sq["id"], fq["id"]])
        compare.store(ctx, sq["id"], await ctx.steps.compare(ctx, sq["text"], items), items,
                      followup="checked with one follow-up search round")


def _gaps(ctx: Ctx) -> list[str]:
    gaps = []
    for sq in db.query("SELECT * FROM subquestions WHERE run_id=? ORDER BY idx", (ctx.run_id,)):
        gaps += json.loads(sq["gaps"] or "[]")
    if ctx.budget.search_down:
        gaps.append("The search provider failed; the report uses only what was gathered before that.")
    return gaps


async def _write_verify_repair(ctx: Ctx, do_repair: bool = True) -> None:
    stage(ctx, "write")
    wi = write.build_input(ctx.run_id, ctx.question, ctx.plan, _gaps(ctx))
    if not wi.docs:
        searched = [r["query"] for r in db.query("SELECT query FROM searches WHERE run_id=?", (ctx.run_id,))]
        md = ("## Short answer\n\nNothing reliable was found, so no answer is given (and none from memory).\n\n"
              "## What could not be established\n\nSearched for: " + "; ".join(searched or ["(no searches ran)"]) + "\n")
        save_report(ctx, 2, [{"text": md}])
        return
    blocks = await ctx.steps.write(ctx, wi)
    segs = write.to_segments(blocks, wi.block_map)
    write.make_claims(ctx, segs)
    segs = await write.uncited_pass(ctx, ctx.steps, wi, segs)
    save_report(ctx, 1, segs)
    stage(ctx, "verify")
    await verify.verify_all(ctx, ctx.steps)
    if do_repair:
        stage(ctx, "repair")
        await repair.repair(ctx, ctx.steps)
    save_report(ctx, 2, segs)


async def run_full(ctx: Ctx) -> None:
    stage(ctx, "plan")
    p = await ctx.steps.plan(ctx, ctx.question)
    ctx.plan = p.model_dump()
    db.update("runs", ctx.run_id, plan_json=json.dumps(ctx.plan))
    subqs = [_add_subq(ctx.run_id, i + 1, s.text, s.queries) for i, s in enumerate(p.subquestions)]
    db.add_event(ctx.run_id, "plan", ctx.plan)
    stage(ctx, "gather")
    await asyncio.gather(*(gather.gather_subq(ctx, sq, ctx.steps.turn, ctx.budget.limits["rounds"]) for sq in subqs))
    dedupe_and_tag(ctx)
    await _compare_all(ctx, subqs)
    await _write_verify_repair(ctx)


async def run_baseline(ctx: Ctx) -> None:
    """P1 baseline, kept as the comparison point: fixed 5 searches, read top pages, deterministic quote
    picking, write with citations, verify (no plan, no agent loop, no compare, no repair)."""
    from .gather import pick_quotes
    ctx.plan = {"restated_question": ctx.question, "subquestions": [], "must_contain": []}
    sq = _add_subq(ctx.run_id, 1, ctx.question, [])
    stage(ctx, "gather")
    queries = [ctx.question, f"{ctx.question} benchmark", f"{ctx.question} comparison",
               f"{ctx.question} limits", f"{ctx.question} experience"]
    urls: list[str] = []
    for q in queries:
        try:
            urls += [r["url"] for r in (await ctx.tools.search(sq, q))["results"] if r["url"] not in urls]
        except ToolError:
            pass
    terms = keywords(ctx.question)
    for url in urls[:5]:
        try:
            page = await ctx.tools.read(sq, url)
        except ToolError:
            continue
        text = db.one("SELECT text FROM sources WHERE id=?", (page["source_id"],))["text"]
        for quote in pick_quotes(text, terms, limit=3):
            try:
                ctx.tools.save_evidence(sq, page["source_id"], quote, "baseline pick", "")
            except ToolError:
                pass
    dedupe_and_tag(ctx)
    await _write_verify_repair(ctx, do_repair=False)


# ----------------------------------------------------------------------------- report rendering

def render(segs: list[dict], run_id: int, ui: bool = False) -> str:
    nums = write.source_numbers(run_id)
    claims = {c["id"]: c for c in db.query("SELECT * FROM claims WHERE run_id=?", (run_id,))}
    ev_src = {e["id"]: e["source_id"] for e in db.query("SELECT id, source_id FROM evidence WHERE run_id=?", (run_id,))}
    out = []
    for s in segs:
        c = claims.get(s.get("claim"))
        if not c:
            out.append(s["text"])
            continue
        if c["status"] == "removed":
            continue
        marks = sorted({nums[ev_src[e]] for e in json.loads(c["evidence_ids_json"]) if ev_src.get(e) in nums})
        tags = "".join(f"[[{n}]](#cite-{c['idx']}-{n})" if ui else f"[{n}]" for n in marks)
        trail = s["text"][len(s["text"].rstrip()):]
        out.append(f"{c['text']} {tags}{trail}" if tags else s["text"])
    body = "".join(out)
    body = "\n".join(line for line in body.split("\n") if line.strip() not in ("-", "*"))   # emptied bullets
    removed = [c for c in claims.values() if c["status"] == "removed"]
    if removed:
        body = body.rstrip() + "\n" + "".join(
            f"- Removed during verification because "
            f"{'it cited no source' if (c['repair_action'] or '').startswith('uncited') else 'its cited sources did not support it, even after repair'}"
            f": \"{c['original_text']}\"\n" for c in removed)
    srcs = db.query("SELECT * FROM sources WHERE run_id=? ORDER BY id", (run_id,))
    by_num = {nums[s["id"]]: s for s in srcs if s["id"] in nums and s["duplicate_of"] is None}
    lines = [f"[{n}] {s['title'] or s['domain']} - {s['url']} ({s['source_type']}, {s['published_at'] or 'undated'}"
             f"{', commercial interest' if s['interested_party'] else ''})" for n, s in sorted(by_num.items())]
    return body.rstrip() + "\n\n## Sources\n\n" + "\n".join(lines) + "\n"


def save_report(ctx: Ctx, version: int, segs: list[dict]) -> None:
    db.execute("INSERT OR REPLACE INTO reports(run_id, version, markdown, blocks_json, created_at) VALUES(?,?,?,?,?)",
               (ctx.run_id, version, render(segs, ctx.run_id), json.dumps(segs), db.now()))


def totals(run_id: int) -> dict:
    run = db.one("SELECT * FROM runs WHERE id=?", (run_id,))
    spent = json.loads(run["spent_json"] or "{}")
    claims = db.query("SELECT * FROM claims WHERE run_id=?", (run_id,))
    first = {r["claim_id"]: r["verdict"] for r in db.query(
        "SELECT cc.claim_id, cc.verdict FROM claim_checks cc JOIN claims c ON c.id=cc.claim_id "
        "WHERE c.run_id=? AND cc.round=0", (run_id,))}
    checked = [c for c in claims if c["id"] in first]
    kept = [c for c in claims if c["status"] != "removed"]
    srcs = db.query("SELECT * FROM sources WHERE run_id=?", (run_id,))
    ok = [s for s in srcs if s["fetch_status"] == "ok" and s["duplicate_of"] is None]
    return {
        **spent,
        "pages_read": len([s for s in srcs if s["fetch_status"] == "ok"]),
        "sources": len(ok), "domains": len({s["domain"] for s in ok}),
        "evidence": db.one("SELECT COUNT(*) n FROM evidence WHERE run_id=?", (run_id,))["n"],
        "claims": len(claims), "claims_removed": len(claims) - len(kept),
        "conflicts": db.one("SELECT COUNT(*) n FROM conflicts WHERE run_id=?", (run_id,))["n"],
        "support_rate_before_repair": round(sum(first[c["id"]] == "supported" for c in checked) / len(checked), 3)
        if checked else None,
        "support_rate_after_repair": round(sum(c["status"] == "supported" for c in kept) / len(kept), 3)
        if kept else None,
    }


# ----------------------------------------------------------------------------- entry point

TASKS: dict[int, asyncio.Task] = {}


async def execute(run_id: int) -> None:
    run = db.one("SELECT * FROM runs WHERE id=?", (run_id,))
    budget = Budget.for_depth(run["depth"])
    ctx = Ctx(run_id=run_id, question=run["question"], depth=run["depth"], budget=budget,
              tools=ToolBox(run_id, budget), steps=STEPS[json.loads(run["mode_json"])["llm"]])
    db.update("runs", run_id, status="running")
    try:
        # Hard stop well past the gather wall clock, so writing/verifying still get time to finish.
        async with asyncio.timeout(budget.limits["seconds"] * 2 + 300):
            await (run_baseline(ctx) if run["pipeline"] == "baseline" else run_full(ctx))
        stage(ctx, "done")
        db.update("runs", run_id, status="done", finished_at=db.now())
        db.add_event(run_id, "done", totals(run_id))
    except asyncio.CancelledError:
        stage(ctx, "cancelled")
        db.update("runs", run_id, status="cancelled", finished_at=db.now(), error="cancelled by user")
        db.add_event(run_id, "error", {"message": "cancelled by user", "fatal": True})
    except Exception as e:   # the run fails visibly, never silently
        stage(ctx, "failed")
        db.update("runs", run_id, status="failed", finished_at=db.now(), error=f"{type(e).__name__}: {e}")
        db.add_event(run_id, "error", {"message": f"{type(e).__name__}: {e}", "fatal": True})
    finally:
        TASKS.pop(run_id, None)


def _finalize(run_id: int) -> None:
    """A task cancelled before its first step never enters execute(); close the run here so it can't hang."""
    TASKS.pop(run_id, None)
    if db.one("SELECT status FROM runs WHERE id=?", (run_id,))["status"] in ("queued", "running"):
        db.update("runs", run_id, status="cancelled", finished_at=db.now(), error="cancelled before it started")
        db.add_event(run_id, "error", {"message": "cancelled before it started", "fatal": True})


def start(run_id: int) -> None:
    task = asyncio.create_task(execute(run_id))
    task.add_done_callback(lambda _: _finalize(run_id))
    TASKS[run_id] = task


def startup() -> None:
    db.init()
    db.execute("UPDATE runs SET status='failed', error='interrupted by a server restart' "
               "WHERE status IN ('queued','running')")
    if S.search_mode == "fixture":
        web.start_fixture_server()
