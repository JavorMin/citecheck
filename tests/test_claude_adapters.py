"""The real Claude implementations, exercised against a stubbed HTTP transport (no API key needed):
request construction (model, effort, strict tools, betas/fallbacks, citations documents) and response
parsing (structured outputs, tool-use loop, pause_turn, refusal, streamed citations)."""
import json

import anthropic
import httpx2
import pytest

from citecheck import compare, db, gather, llm, plan, prompts, repair, verify, write
from citecheck.run import STEPS, Ctx
from citecheck.tools import Budget, ToolBox


def msg(content, stop="end_turn"):
    return {"id": "msg_test", "type": "message", "role": "assistant", "model": "claude-opus-5-5", "content": content,
            "stop_reason": stop, "stop_sequence": None, "usage": {"input_tokens": 1000, "output_tokens": 100}}


def tool_use(i, name, inp):
    return {"type": "tool_use", "id": f"toolu_{i}", "name": name, "input": inp}


class Stub:
    """Records every request body/headers; replies with queued dicts, callables(body) or httpx2.Responses."""

    def __init__(self, *responses):
        self.responses, self.bodies, self.headers = list(responses), [], []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        self.bodies.append(body)
        self.headers.append(request.headers)
        r = self.responses.pop(0)
        r = r(body) if callable(r) else r
        return r if isinstance(r, httpx2.Response) else httpx2.Response(200, json=r)


@pytest.fixture
def ctx():
    stubs = []

    def make(*responses):
        stub = Stub(*responses)
        stubs.append(stub)
        llm.set_client(anthropic.AsyncAnthropic(api_key="test-key", max_retries=0,
                                                http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(stub))))
        return stub

    run_id = db.insert("runs", question="Which vector database fits 20 million vectors?", depth="quick",
                       status="running")
    budget = Budget.for_depth("quick")
    c = Ctx(run_id=run_id, question="Which vector database fits 20 million vectors?", depth="quick", budget=budget,
            tools=ToolBox(run_id, budget), steps=STEPS["claude"])
    c.make = make
    yield c
    llm.set_client(None)


def common_request_checks(body, headers):
    assert body["model"] == "claude-opus-5-5"
    assert body["fallbacks"] == "default"
    assert "server-side-fallback-2026-07-01" in headers["anthropic-beta"]
    for banned in ("temperature", "top_p", "top_k", "tool_choice"):
        assert banned not in body
    assert headers["authorization"] == "Bearer test-key"      # SDK 2.x sends the key as a bearer token
    assert headers["anthropic-version"] == "2026-10-21"


@pytest.mark.anyio
async def test_plan_structured_output(ctx):
    p = {"restated_question": "r", "must_contain": ["x"], "prefer_sources": [], "distrust_sources": [],
         "subquestions": [{"text": f"sq{i}", "queries": ["a", "b", "c", "d"]} for i in range(8)]}
    stub = ctx.make(msg([{"type": "text", "text": json.dumps(p)}]))
    out = await plan.claude_plan(ctx, ctx.question)
    body = stub.bodies[0]
    common_request_checks(body, stub.headers[0])
    assert body["output_config"]["effort"] == "medium"
    assert body["output_config"]["format"]["type"] == "json_schema"
    assert body["system"] == prompts.PLANNER
    assert len(out.subquestions) == 6 and all(len(s.queries) == 3 for s in out.subquestions)
    assert ctx.budget.spent["llm_calls"] == 1 and ctx.budget.spent["cost_usd"] == pytest.approx((1000 * 4 + 100 * 20) / 1e6)


@pytest.mark.anyio
async def test_gather_tool_loop_round_trip(ctx, fixture_server):
    sq_id = db.insert("subquestions", run_id=ctx.run_id, idx=1, text="capacity per node")
    subq = {"id": sq_id, "idx": 1, "text": "capacity per node", "queries": ["quillvec capacity"]}

    def second(body):
        results = body["messages"][-1]["content"]
        read = json.loads(next(r for r in results if "source_id" in r["content"])["content"])
        return msg([tool_use(3, "save_evidence", {"source_id": read["source_id"], "why_relevant": "capacity",
                    "stance": "", "quote": "A single Quillvec node supports up to 50 million vectors of 768 dimensions"
                                           " with the HNSW index."}),
                    tool_use(4, "save_evidence", {"source_id": read["source_id"], "why_relevant": "", "stance": "",
                                                  "quote": "Quillvec nodes hold about fifty million vectors."})],
                   "tool_use")

    stub = ctx.make(
        msg([{"type": "thinking", "thinking": "", "signature": "sig-abc"},
             tool_use(1, "search", {"query": "quillvec capacity limit"}),
             tool_use(2, "read", {"url": "https://docs.quillvec.example/operations/limits"})], "tool_use"),
        second,
        msg([tool_use(5, "finish", {"summary": "one quote saved", "gaps": ["only one domain"]})], "tool_use"))
    await gather.gather_subq(ctx, subq, gather.claude_turn, max_rounds=6)

    first = stub.bodies[0]
    common_request_checks(first, stub.headers[0])
    assert all(t["strict"] is True and t["input_schema"]["additionalProperties"] is False for t in first["tools"])
    assert [t["name"] for t in first["tools"]] == ["search", "read", "save_evidence", "finish"]
    msgs = stub.bodies[1]["messages"]
    assert [m["role"] for m in msgs] == ["user", "assistant", "user"]
    assert msgs[1]["content"][0] == {"type": "thinking", "thinking": "", "signature": "sig-abc"}  # passed back as-is
    results = msgs[2]["content"]
    assert [r["tool_use_id"] for r in results] == ["toolu_1", "toolu_2"]       # both results, one message
    third = stub.bodies[2]["messages"][-1]["content"]
    assert "is_error" not in third[0] and third[1]["is_error"] is True
    assert "not found verbatim" in third[1]["content"]
    assert ctx.tools.evidence_count(sq_id) == 1
    row = db.one("SELECT * FROM subquestions WHERE id=?", (sq_id,))
    assert row["status"] == "done" and "only one domain" in row["gaps"] and row["summary"] == "one quote saved"


@pytest.mark.anyio
async def test_gather_pause_turn_and_refusal(ctx):
    sq_id = db.insert("subquestions", run_id=ctx.run_id, idx=2, text="t")
    subq = {"id": sq_id, "idx": 2, "text": "t", "queries": ["q"]}
    stub = ctx.make(msg([{"type": "text", "text": "working"}], "pause_turn"),
                    msg([{"type": "text", "text": "done"}], "end_turn"))
    await gather.gather_subq(ctx, subq, gather.claude_turn, max_rounds=4)
    assert [m["role"] for m in stub.bodies[1]["messages"]] == ["user", "assistant"]   # paused turn re-sent

    sq2 = db.insert("subquestions", run_id=ctx.run_id, idx=3, text="t")
    ctx.make(msg([], "refusal"))
    await gather.gather_subq(ctx, {"id": sq2, "idx": 3, "text": "t", "queries": ["q"]}, gather.claude_turn, 4)
    assert "declined" in db.one("SELECT gaps FROM subquestions WHERE id=?", (sq2,))["gaps"]


def _seed_evidence(ctx):
    sq = db.insert("subquestions", run_id=ctx.run_id, idx=1, text="sq")
    texts = ["Alpha holds 50 million vectors per node. Other text.", "Beta latency was 12 ms at 10 million vectors."]
    ids = []
    for i, t in enumerate(texts):
        sid = db.insert("sources", run_id=ctx.run_id, url=f"https://s{i}.example/p", canonical_url=f"https://s{i}.example/p",
                        domain=f"s{i}.example", title=f"S{i}", text=t, fetch_status="ok")
        quote = t.split(". ")[0] + "."
        ids.append(db.insert("evidence", run_id=ctx.run_id, source_id=sid, subq_id=sq, quote=quote, char_start=0,
                             char_end=len(quote)))
    return ids


def sse(events):
    return httpx2.Response(200, headers={"content-type": "text/event-stream"},
                           content="".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode())


@pytest.mark.anyio
async def test_writer_streams_and_maps_citations_to_evidence(ctx):
    ev = _seed_evidence(ctx)
    wi = write.build_input(ctx.run_id, ctx.question, {"must_contain": ["latency"]}, ["a gap"])
    assert len(wi.docs) == 2 and wi.docs[0]["citations"] == {"enabled": True}
    assert wi.docs[0]["source"]["type"] == "content"
    cite = {"type": "content_block_location", "cited_text": "Beta latency was 12 ms at 10 million vectors.",
            "document_index": 1, "document_title": "[2] S1", "start_block_index": 0, "end_block_index": 1}
    stream = sse([
        {"type": "message_start", "message": {**msg([], None), "content": []}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "## Key findings\n\n- "}},
        {"type": "content_block_stop", "index": 0},
        {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": "", "citations": []}},
        {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "Beta's p95 latency was 12 ms."}},
        {"type": "content_block_delta", "index": 1, "delta": {"type": "citations_delta", "citation": cite}},
        {"type": "content_block_stop", "index": 1},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None}, "usage": {"output_tokens": 30}},
        {"type": "message_stop"}])
    stub = ctx.make(stream)
    blocks = await write.claude_write(ctx, wi)
    body = stub.bodies[0]
    common_request_checks(body, stub.headers[0])
    assert body["stream"] is True and body["output_config"] == {"effort": "high"}   # no format: citations + JSON = 400
    assert body["messages"][0]["content"][:2] == wi.docs and "Conflicts" not in body["messages"][0]["content"][2]["text"]
    segs = write.to_segments(blocks, wi.block_map)
    assert segs[1] == {"text": "Beta's p95 latency was 12 ms.", "evidence_ids": [ev[1]]}
    assert db.query("SELECT * FROM events WHERE run_id=? AND type='report_delta'", (ctx.run_id,))


def test_citation_to_unknown_block_is_dropped():
    segs = write.to_segments([{"text": "x", "citations": [{"type": "content_block_location", "document_index": 7,
                                                           "start_block_index": 0, "end_block_index": 2}]}], {})
    assert segs == [{"text": "x"}]


def test_parse_fixup_lines():
    c = [{"type": "content_block_location", "document_index": 0, "start_block_index": 0, "end_block_index": 1}]
    blocks = [{"text": "1: ", "citations": []}, {"text": "Alpha holds 50 million vectors.", "citations": c},
              {"text": "\n2: REMOVE\n3: an uncited rewrite", "citations": []}]
    out = write.parse_fixup(blocks, 3)
    assert out[0] == [{"text": "Alpha holds 50 million vectors.", "citations": c}] and out[1] is None and out[2] is None


@pytest.mark.anyio
async def test_verifier_structured_output(ctx):
    ev = _seed_evidence(ctx)
    stub = ctx.make(msg([{"type": "text", "text": json.dumps(
        {"verdict": "not_supported", "uncovered_part": "500 million", "reason": "passage says 50 million"})}]))
    v = await verify.claude_verify(ctx, "Alpha holds 500 million vectors.", "s", verify.passages([ev[0]]))
    body = stub.bodies[0]
    common_request_checks(body, stub.headers[0])
    assert v.verdict == "not_supported" and body["output_config"]["effort"] == "high"
    schema = json.dumps(body["output_config"]["format"]["schema"])
    assert "contradicted" in schema and "partially_supported" in schema
    assert "<claim>Alpha holds 500 million vectors.</claim>" in body["messages"][0]["content"]


@pytest.mark.anyio
async def test_compare_parse_and_id_validation(ctx):
    ev = _seed_evidence(ctx)
    out = {"agreements": [], "conflicts": [
        {"topic": "ok", "kind": "direct contradiction", "explanation": "e",
         "side_a": {"position": "a", "evidence_ids": [ev[0]]}, "side_b": {"position": "b", "evidence_ids": [ev[1]]}},
        {"topic": "invented", "kind": "older vs newer", "explanation": "e",
         "side_a": {"position": "a", "evidence_ids": [999999]}, "side_b": {"position": "b", "evidence_ids": [ev[1]]}}]}
    ctx.make(msg([{"type": "text", "text": json.dumps(out)}]))
    sq = db.one("SELECT subq_id FROM evidence WHERE id=?", (ev[0],))["subq_id"]
    items = compare.evidence_items(ctx.run_id, [sq])
    stored = compare.store(ctx, sq, await compare.claude_compare(ctx, "sq", items), items)
    assert stored == 1
    assert [c["topic"] for c in db.query("SELECT topic FROM conflicts WHERE run_id=?", (ctx.run_id,))] == ["ok"]


@pytest.mark.anyio
async def test_rewrite_structured_output(ctx):
    stub = ctx.make(msg([{"type": "text", "text": json.dumps({"sentence": "Alpha holds 50 million vectors per node."})}]))
    out = await repair.claude_rewrite(ctx, "Alpha holds 500 million vectors.", [{"quote": "Alpha holds 50 million."}])
    assert out == "Alpha holds 50 million vectors per node." and stub.bodies[0]["system"] == prompts.REWRITER


@pytest.mark.anyio
async def test_refusal_and_truncation_are_retried_once_then_fail(ctx):
    stub = ctx.make(msg([], "refusal"), msg([{"type": "text", "text": "{\"sentence\": \"x\"}"}], "end_turn"))
    assert await repair.claude_rewrite(ctx, "c", [{"quote": "q"}]) == "x" and len(stub.bodies) == 2
    ctx.make(msg([], "refusal"), msg([], "max_tokens"))
    with pytest.raises(llm.LLMError, match="failed twice"):
        await repair.claude_rewrite(ctx, "c", [{"quote": "q"}])


@pytest.mark.anyio
async def test_api_errors_surface_as_llm_errors(ctx):
    ctx.make(httpx2.Response(529, json={"type": "error", "error": {"type": "overloaded_error", "message": "busy"}}),
             httpx2.Response(500, json={"type": "error", "error": {"type": "api_error", "message": "x"}}))
    with pytest.raises(llm.LLMError, match="InternalServerError"):
        await plan.claude_plan(ctx, "q")
