"""Search providers, the guarded fetcher, HTML-to-text extraction and the local fixture server."""
import asyncio
import functools
import ipaddress
import json
import os
import socket
import threading
import warnings
from dataclasses import dataclass
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit, urlunsplit

import httpx

warnings.filterwarnings("ignore", message=".*SOCKS support.*")  # urllib3 import noise from trafilatura
import trafilatura  # noqa: E402

from .config import S  # noqa: E402
from .textutil import keywords  # noqa: E402

USER_AGENT = "citecheck/0.1 (research assistant; +https://github.com/)"


class Blocked(Exception):
    """The SSRF guard refused a URL."""


class FetchError(Exception):
    pass


class SearchError(Exception):
    pass


# ----------------------------------------------------------------------------- SSRF guard

def ip_is_public(ip_text: str) -> bool:
    ip = ipaddress.ip_address(ip_text)
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


async def check_url(url: str, allow_hosts: frozenset[str] = frozenset()) -> None:
    """http/https only; every address the host resolves to must be public.
    allow_hosts holds exact 'host:port' pairs that skip the address check (used only for the
    local fixture server in fixture mode and tests)."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise Blocked(f"scheme '{parts.scheme}' is not allowed (http/https only)")
    host = parts.hostname
    if not host:
        raise Blocked("URL has no host")
    try:
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError as e:
        raise Blocked(f"bad port: {e}") from e
    if f"{host}:{port}" in allow_hosts:
        return
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as e:
        raise FetchError(f"DNS lookup failed for {host}") from e
    for info in infos:
        ip = info[4][0].split("%")[0]
        if not ip_is_public(ip):
            raise Blocked(f"{host} resolves to non-public address {ip}")


# ponytail: resolve-then-connect leaves a DNS-rebinding window between check and connect;
# pin the checked IP in a custom transport if this is ever exposed to hostile DNS.
async def fetch(url: str, allow_hosts: frozenset[str] = frozenset(), max_bytes: int | None = None,
                timeout: float | None = None, max_redirects: int | None = None) -> tuple[str, str, bytes]:
    """GET with the guard re-checked on every redirect hop. Returns (final_url, content_type, body)."""
    max_bytes = max_bytes or S.fetch_max_bytes
    timeout = timeout or S.fetch_timeout_s
    max_redirects = S.fetch_max_redirects if max_redirects is None else max_redirects

    async def go():
        nonlocal url
        async with httpx.AsyncClient(follow_redirects=False, timeout=timeout, trust_env=False,
                                     headers={"User-Agent": USER_AGENT}) as client:
            for _ in range(max_redirects + 1):
                await check_url(url, allow_hosts)
                async with client.stream("GET", url) as r:
                    if r.is_redirect:
                        url = str(r.url.join(r.headers.get("location", "")))
                        continue
                    if r.status_code >= 400:
                        raise FetchError(f"HTTP {r.status_code}")
                    body = bytearray()
                    async for chunk in r.aiter_bytes():
                        body += chunk
                        if len(body) > max_bytes:
                            raise FetchError(f"response larger than {max_bytes} bytes")
                    return str(r.url), r.headers.get("content-type", ""), bytes(body)
            raise FetchError(f"more than {max_redirects} redirects")

    try:
        return await asyncio.wait_for(go(), timeout)
    except asyncio.TimeoutError as e:
        raise FetchError(f"timed out after {timeout:.0f}s") from e
    except httpx.HTTPError as e:
        raise FetchError(f"{type(e).__name__}: {e}") from e


@dataclass
class Page:
    title: str
    published: str | None
    text: str


def extract(body: bytes, content_type: str, url: str) -> Page | None:
    """Main-text extraction. None means nothing readable (e.g. a JavaScript-only page)."""
    if content_type.startswith("text/plain"):
        text = body.decode("utf-8", errors="replace").strip()
        return Page(title=url, published=None, text=text) if text else None
    doc = trafilatura.bare_extraction(body, url=url, with_metadata=True, include_comments=False,
                                      include_tables=True)
    if not doc or not (doc.text or "").strip():
        return None
    return Page(title=doc.title or url, published=doc.date, text=doc.text.strip())


def canonical_url(url: str) -> str:
    p = urlsplit(url)
    host = (p.hostname or "").lower().removeprefix("www.")
    query = "&".join(q for q in p.query.split("&") if q and not q.startswith("utm_"))
    return urlunsplit((p.scheme.lower(), host, p.path.rstrip("/") or "/", query, ""))


def domain_of(url: str) -> str:
    return (urlsplit(url).hostname or "").lower().removeprefix("www.")


# ----------------------------------------------------------------------------- search providers

async def tavily_search(query: str, api_key: str, max_results: int = 5,
                        transport: httpx.AsyncBaseTransport | None = None) -> list[dict]:
    """Tavily Search API (POST https://api.tavily.com/search, Bearer auth). Retries 429/5xx with backoff."""
    body = {"query": query, "search_depth": "basic", "max_results": max_results,
            "include_published_date": True}
    async with httpx.AsyncClient(timeout=20, transport=transport) as client:
        for attempt in range(3):
            try:
                r = await client.post("https://api.tavily.com/search", json=body,
                                      headers={"Authorization": f"Bearer {api_key}"})
            except httpx.HTTPError as e:
                err = f"network error: {e}"
            else:
                if r.status_code == 200:
                    return [{"title": x.get("title") or x.get("url"), "url": x["url"],
                             "snippet": (x.get("content") or "")[:400], "published": x.get("published_date")}
                            for x in r.json().get("results", []) if x.get("url")]
                if r.status_code not in (429, 500, 502, 503, 504):
                    raise SearchError(f"search provider returned HTTP {r.status_code}")
                err = f"HTTP {r.status_code}"
                retry_after = r.headers.get("retry-after", "")
                if retry_after.isdigit():
                    await asyncio.sleep(min(int(retry_after), 10))
                    continue
            await asyncio.sleep(0.5 * 2 ** attempt)
        raise SearchError(f"search provider unavailable after 3 attempts ({err})")


@functools.cache
def fixture_index(fixture_dir: Path) -> list[dict]:
    return json.loads((fixture_dir / "index.json").read_text(encoding="utf-8"))


def fixture_search(query: str, max_results: int = 5) -> list[dict]:
    """Offline search over the fixture corpus: keyword overlap with title, snippet and keywords."""
    q = keywords(query)
    scored = []
    for i, e in enumerate(fixture_index(S.fixture_dir)):
        score = len(q & keywords(f"{e['title']} {e['snippet']} {' '.join(e.get('keywords', []))}"))
        if score:
            scored.append((-score, i, e))
    return [{"title": e["title"], "url": e["url"], "snippet": e["snippet"], "published": e.get("published")}
            for _, _, e in sorted(scored)[:max_results]]


async def search(query: str) -> list[dict]:
    if S.search_mode == "tavily":
        return await tavily_search(query, S.search_api_key)
    return fixture_search(query)


# ----------------------------------------------------------------------------- fixture server

def fixture_host() -> str:
    return f"127.0.0.1:{S.fixture_port}"


def resolve_fixture_url(url: str) -> str:
    """Fixture mode: corpus URLs are served by the local fixture server; anything else is unknown."""
    for e in fixture_index(S.fixture_dir):
        if canonical_url(e["url"]) == canonical_url(url):
            return f"http://{fixture_host()}/{e['file']}"
    raise FetchError("URL is not in the offline fixture corpus")


async def read_page(url: str) -> tuple[str, Page | None]:
    """Fetch + extract. In fixture mode the request goes to the fixture server through the same guard."""
    if S.search_mode == "fixture":
        target, allow = resolve_fixture_url(url), frozenset({fixture_host()})
    else:
        target, allow = url, frozenset()
    final_url, ctype, body = await fetch(target, allow_hosts=allow)
    return final_url, extract(body, ctype, url)


class _FixtureHandler(SimpleHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith("/__redirect?"):   # used by the SSRF redirect tests
            target = parse_qs(self.path.split("?", 1)[1]).get("to", [""])[0]
            self.send_response(302)
            self.send_header("Location", target)
            self.end_headers()
            return
        super().do_GET()

    def log_message(self, *args):
        pass


class _Server(ThreadingHTTPServer):
    # Windows: SO_REUSEADDR would let two servers share the port. Linux/macOS: without it, a restart cannot
    # bind for about a minute (TIME_WAIT) and the demo corpus would be unreachable.
    allow_reuse_address = os.name != "nt"
    daemon_threads = True


_server: _Server | None = None


def start_fixture_server() -> None:
    global _server
    if _server:
        return
    handler = functools.partial(_FixtureHandler, directory=str(S.fixture_dir / "pages"))
    try:
        _server = _Server(("127.0.0.1", S.fixture_port), handler)
    except OSError:
        return  # port taken: assume another citecheck process in this folder is serving the corpus
    threading.Thread(target=_server.serve_forever, daemon=True).start()


def stop_fixture_server() -> None:
    global _server
    if _server:
        _server.shutdown()
        _server.server_close()
        _server = None
