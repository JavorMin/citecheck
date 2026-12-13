"""Step 3: the agentic gather loop (one per sub-question). The loop, budgets and guards are shared code;
the 'model' is either Claude (manual tool-use loop) or a deterministic scripted stand-in."""
import asyncio
import json
import re
from dataclasses import dataclass

import anthropic

from . import db, llm, prompts
from .config import S
from .textutil import keywords, numbers, sentences
from .tools import TOOL_SCHEMAS


@dataclass
class Turn:
    content: list          # what goes back into the history (SDK blocks for Claude, dicts offline)
    blocks: list[dict]     # the same blocks as plain dicts
    stop_reason: str


async def gather_subq(ctx, subq: dict, turn_fn, max_rounds: int) -> None:
    db.update("subquestions", subq["id"], status="gathering")
    messages = [{"role": "user", "content": prompts.gatherer_user(ctx.question, subq["text"], subq["queries"],
                                                                   max_rounds)}]
    summary, stop, model_gaps = "", "", []    # `stop` is internal: it goes to the trace, never into the report
    rounds = no_new = 0
    retried_truncation = False
    while True:
        if rounds >= max_rounds:
            stop = "round limit"
            break
        why = ctx.budget.stop_reason()
        if why:
            stop = why
            break
        try:
            turn = await turn_fn(ctx, subq, messages)
        except llm.LLMError as e:
            stop = f"model call failed: {e}"
            break
        rounds += 1
        messages.append({"role": "assistant", "content": turn.content})
        if turn.stop_reason == "pause_turn":
            continue
        if turn.stop_reason == "refusal":
            stop = "refusal"
            break
        uses = [b for b in turn.blocks if b.get("type") == "tool_use"]
        if turn.stop_reason == "max_tokens" and uses:
            # A truncated tool input must not run: drop the turn and retry once.
            messages.pop()
            if retried_truncation:
                stop = "model call failed: output truncated twice"
                break
            retried_truncation = True
            continue
        if not uses:
            break
        had_read = ctx.tools.reads_by_subq.get(subq["id"], 0) > 0
        before = ctx.tools.evidence_count(subq["id"])
        # Parallel tool calls run concurrently; ALL results go back in one user message.
        results = await asyncio.gather(*(ctx.tools.run(subq, u) for u in uses))
        messages.append({"role": "user", "content": list(results)})
        fin = next((u for u in uses if u["name"] == "finish"), None)
        if fin:
            summary, stop = fin["input"].get("summary", ""), "finish"
            model_gaps = [f"{subq['text']} {g}" for g in fin["input"].get("gaps") or [] if g]
            break
        if ctx.tools.evidence_count(subq["id"]) > before:
            no_new = 0
        elif had_read:
            no_new += 1
        if no_new >= 2:
            stop = "no new evidence in two rounds"
            break
    domains = db.one("SELECT COUNT(DISTINCT s.domain) n FROM evidence e JOIN sources s ON s.id=e.source_id "
                     "WHERE e.subq_id=?", (subq["id"],))["n"]
    n = ctx.tools.evidence_count(subq["id"])
    gaps = plain_gaps(ctx, subq["text"], stop, n, domains) + model_gaps
    db.update("subquestions", subq["id"], status="done", summary=summary, gaps=json.dumps(gaps))
    db.add_event(ctx.run_id, "subquestion_done", {"subq": subq["idx"], "evidence": n, "domains": domains,
                                                   "rounds": rounds, "stop": stop, "gaps": gaps})


_WHY = {"wall-clock limit reached": "the run's time limit was reached",
        "cost ceiling reached": "the run's cost limit was reached",
        "token ceiling reached": "the run's token limit was reached",
        "refusal": "the model declined to research it",
        "round limit": "the step limit for this sub-question was reached"}


def plain_gaps(ctx, question: str, stop: str, n_evidence: int, domains: int) -> list[str]:
    """What the report says was not established, and why, in reader terms (no tool or budget messages)."""
    b = ctx.budget
    why = _WHY.get(stop) or ("the language model call failed" if stop.startswith("model call failed") else
                             "the search service was unavailable" if b.search_down else
                             "the run's search budget was used up" if b.spent["searches"] >= b.limits["searches"] else
                             "the run's page budget was used up" if b.spent["pages"] >= b.limits["pages"] else "")
    because = f", because {why}" if why else ""
    if n_evidence == 0:
        return [f"{question} Not established: no usable evidence was found{because}."]
    if domains < 2:
        return [f"{question} Only partly established: all evidence comes from a single source, so it is not "
                f"independently confirmed{because}."]
    return []


async def claude_turn(ctx, subq: dict, messages: list) -> Turn:
    try:
        resp = await llm.client().beta.messages.create(
            model=S.model, max_tokens=16000, system=prompts.GATHERER, tools=TOOL_SCHEMAS, messages=messages,
            output_config={"effort": "medium"}, **llm.COMMON)
    except (anthropic.APIStatusError, anthropic.APIConnectionError) as e:
        # API errors end this sub-question's loop instead of failing the run.
        raise llm.LLMError(f"gather call failed: {type(e).__name__}: {e}") from e
    llm.record(ctx, "gather", resp)
    return Turn(content=resp.content, blocks=[b.model_dump() for b in resp.content], stop_reason=resp.stop_reason)


# ----------------------------------------------------------------------------- offline stand-in

def _last_results(messages: list) -> list[tuple[str, dict, bool, object]]:
    """(tool name, input, is_error, parsed content) for the most recent round."""
    if len(messages) < 3:
        return []
    uses = {b["id"]: b for b in messages[-2]["content"] if b.get("type") == "tool_use"}
    out = []
    for r in messages[-1]["content"]:
        use = uses[r["tool_use_id"]]
        err = bool(r.get("is_error"))
        out.append((use["name"], use["input"], err, r["content"] if err else json.loads(r["content"])))
    return out


_MONTH = r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*"
# ponytail: pattern list for the two common non-claims (datelines, "this page lists ..."); a model step catches more.
NON_CLAIM = re.compile(
    rf"^(posted|published|updated|last (updated|modified|reviewed)|written)( on| in)?\s+(\d|{_MONTH}\b|by\b)"
    r"|^(this|the present) (page|article|post|guide|document|section|thread)\s+(lists|describes|covers|explains"
    r"|summari[sz]es|shows|contains|collects|gives|presents|outlines|is about)\b"
    r"|^(in|on) this (page|article|post|guide|document|section)\b", re.I)


def pick_quotes(page_text: str, terms: set[str], limit: int = 2) -> list[str]:
    """Deterministic evidence choice (offline gatherer and the baseline): sentences sharing the most terms,
    numbers preferred. Datelines and sentences describing the page itself are not claims and are skipped."""
    scored = []
    for i, s in enumerate(sentences(page_text)):
        if not 30 <= len(s) <= 400 or s[-1] not in ".!?" or NON_CLAIM.match(s):   # whole claim sentences only
            continue
        score = len(keywords(s) & terms) + (1 if numbers(s) else 0)
        if score >= 3:
            scored.append((-score, i, s))
    return [s for _, _, s in sorted(scored)[:limit]]


def _page_body(page_text: str) -> str:
    return page_text.split("\n", 1)[1].rsplit("\n</page_text>", 1)[0]


async def offline_turn(ctx, subq: dict, messages: list) -> Turn:
    """Scripted policy: search -> read top results -> save the best sentences -> finish."""
    step = sum(1 for m in messages if m["role"] == "assistant")
    results = _last_results(messages)
    calls: list[tuple[str, dict]] = []
    if step == 0:
        calls = [("search", {"query": q}) for q in subq["queries"][:2]]
    elif step == 1:
        urls: list[str] = []
        for name, _, err, out in results:
            if name == "search" and not err:
                urls += [r["url"] for r in out["results"] if r["url"] not in urls]
        calls = [("read", {"url": u}) for u in urls[:4]]
    elif step == 2:
        terms = keywords(" ".join([subq["text"], *subq["queries"]]))
        for name, _, err, out in results:
            if name == "read" and not err:
                for quote in pick_quotes(_page_body(out["page_text"]), terms):
                    calls.append(("save_evidence", {"source_id": out["source_id"], "quote": quote,
                                                    "why_relevant": "shares key terms with the sub-question",
                                                    "stance": ""}))
    if not calls:
        n = ctx.tools.evidence_count(subq["id"])
        # Gaps are derived from the facts in gather_subq; tool error texts are for the model, not the reader.
        calls = [("finish", {"summary": f"Offline stand-in saved {n} evidence items.", "gaps": []})]
    blocks = [{"type": "tool_use", "id": f"toolu_offline_{subq['idx']}_{step}_{i}", "name": n, "input": a}
              for i, (n, a) in enumerate(calls)]
    return Turn(content=blocks, blocks=blocks, stop_reason="tool_use")
