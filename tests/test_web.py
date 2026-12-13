"""Search adapters (real Tavily request/response against a stubbed transport; fixture search) and extraction."""
import json

import httpx
import pytest

from citecheck import web
from citecheck.web import SearchError, fixture_search, read_page, tavily_search


def tavily_transport(responses: list, seen: list):
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return responses.pop(0)
    return httpx.MockTransport(handler)


@pytest.mark.anyio
async def test_tavily_request_and_parsing():
    seen = []
    body = {"query": "q", "results": [
        {"title": "T", "url": "https://a.example/1", "content": "snippet", "score": 0.8,
         "published_date": "Tue, 11 Mar 2025 17:00:00 GMT"},
        {"title": None, "url": "https://b.example/2", "content": None, "score": 0.5}],
        "images": [], "response_time": 1.2, "answer": None}
    out = await tavily_search("vector db", "tvly-test", transport=tavily_transport([httpx.Response(200, json=body)], seen))
    req = seen[0]
    assert req.method == "POST" and str(req.url) == "https://api.tavily.com/search"
    assert req.headers["authorization"] == "Bearer tvly-test"
    sent = json.loads(req.content)
    assert sent["query"] == "vector db" and sent["include_published_date"] is True and "include_raw_content" not in sent
    assert out == [{"title": "T", "url": "https://a.example/1", "snippet": "snippet",
                    "published": "Tue, 11 Mar 2025 17:00:00 GMT"},
                   {"title": "https://b.example/2", "url": "https://b.example/2", "snippet": "", "published": None}]


@pytest.mark.anyio
async def test_tavily_retries_429_then_succeeds():
    seen = []
    responses = [httpx.Response(429, headers={"retry-after": "0"}), httpx.Response(200, json={"results": []})]
    assert await tavily_search("q", "k", transport=tavily_transport(responses, seen)) == []
    assert len(seen) == 2


@pytest.mark.anyio
async def test_tavily_gives_up_after_three_server_errors():
    seen = []
    with pytest.raises(SearchError, match="unavailable after 3 attempts"):
        await tavily_search("q", "k", transport=tavily_transport([httpx.Response(500)] * 3, seen))
    assert len(seen) == 3


@pytest.mark.anyio
async def test_tavily_bad_key_is_not_retried():
    seen = []
    with pytest.raises(SearchError, match="HTTP 401"):
        await tavily_search("q", "k", transport=tavily_transport([httpx.Response(401)], seen))
    assert len(seen) == 1


def test_fixture_search_ranks_by_overlap_and_is_deterministic():
    a = fixture_search("quillvec p95 latency 10 million vectors benchmark")
    assert a == fixture_search("quillvec p95 latency 10 million vectors benchmark")
    assert a[0]["url"] == "https://benchlab.example/reports/2026/vector-db-latency"
    assert fixture_search("sourdough bread hydration") == []


@pytest.mark.anyio
async def test_read_page_runs_real_fetch_and_extraction(fixture_server):
    _, page = await read_page("https://docs.quillvec.example/operations/limits")
    assert page.title == "Quillvec documentation: capacity and limits"
    assert page.published == "2026-06-02"
    assert "A single Quillvec node supports up to 50 million vectors" in page.text
    assert "<p>" not in page.text and "Home" not in page.text   # markup and nav stripped


@pytest.mark.anyio
async def test_javascript_only_page_is_unreadable(fixture_server):
    _, page = await read_page("https://app.vectorhub.example/compare")
    assert page is None


@pytest.mark.anyio
async def test_missing_page_is_a_fetch_error(fixture_server):
    with pytest.raises(web.FetchError, match="404"):
        await read_page("https://gone.example/reviews/vector-databases")


def test_canonical_url():
    assert web.canonical_url("HTTPS://WWW.A.example/x/?utm_source=z&b=1#frag") == "https://a.example/x?b=1"


def test_mode_selection_from_config(monkeypatch):
    from citecheck import config
    monkeypatch.setenv("FIXTURE_MODE", "0")
    monkeypatch.delenv("SEARCH_API_KEY", raising=False)
    assert config._search_mode() == "fixture"                 # no key -> offline corpus
    monkeypatch.setenv("SEARCH_API_KEY", "k")
    assert config._search_mode() == "tavily"                  # key present -> real provider
    monkeypatch.setenv("SEARCH_PROVIDER", "brave")
    with pytest.raises(ValueError, match="not implemented"):
        config._search_mode()
    monkeypatch.setenv("LLM_MODE", "auto")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    assert config._llm_mode() == "claude"
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    assert config._llm_mode() == "offline"
