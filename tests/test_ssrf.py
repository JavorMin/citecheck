"""SSRF guard (section 12): schemes, private/loopback/link-local/metadata ranges, redirects, caps.
The fixture host passes only through an explicit allow-list of one exact host:port."""
import pytest

from citecheck import web
from citecheck.web import Blocked, FetchError, check_url, fetch, ip_is_public

ALLOW = frozenset({"127.0.0.1:8114"})


@pytest.mark.parametrize("ip", ["127.0.0.1", "10.1.2.3", "172.16.0.5", "192.168.1.1", "169.254.169.254",
                                "100.64.0.1", "0.0.0.0", "::1", "fe80::1", "fd00:ec2::254", "::ffff:127.0.0.1",
                                "224.0.0.1"])
def test_non_public_addresses(ip):
    assert not ip_is_public(ip)


def test_public_address():
    assert ip_is_public("93.184.215.14")


@pytest.mark.anyio
@pytest.mark.parametrize("url", ["file:///etc/passwd", "ftp://example.com/x", "gopher://x", "javascript:alert(1)",
                                 "http://127.0.0.1/", "http://localhost:8104/", "http://[::1]/", "http://10.0.0.1/",
                                 "http://169.254.169.254/latest/meta-data/", "http://192.168.0.1:8080/",
                                 "http://127.0.0.1:8115/"])
async def test_blocked_urls(url):
    with pytest.raises(Blocked):
        await check_url(url, ALLOW)


@pytest.mark.anyio
async def test_integer_ip_host_never_passes():
    # glibc resolves 2130706433 to 127.0.0.1 (-> Blocked); Windows fails the lookup (-> FetchError).
    with pytest.raises((Blocked, FetchError)):
        await check_url("http://2130706433/", ALLOW)


@pytest.mark.anyio
async def test_allow_list_is_exact_and_optional(fixture_server):
    await check_url("http://127.0.0.1:8114/x", ALLOW)
    with pytest.raises(Blocked):
        await check_url("http://127.0.0.1:8114/x")           # no allow-list -> loopback blocked
    with pytest.raises(Blocked):
        await check_url("http://localhost:8114/x", ALLOW)    # different host string -> resolved and blocked


@pytest.mark.anyio
async def test_fetch_allowed_fixture_page(fixture_server):
    url, ctype, body = await fetch(f"{fixture_server}/benchlab-latency.html", allow_hosts=ALLOW)
    assert ctype.startswith("text/html") and b"p95 query latency" in body


@pytest.mark.anyio
@pytest.mark.parametrize("target", ["http://169.254.169.254/latest/meta-data/", "http://10.0.0.1/",
                                    "http://127.0.0.1:8104/health", "file:///etc/passwd"])
async def test_redirect_to_internal_address_is_blocked(fixture_server, target):
    with pytest.raises(Blocked):
        await fetch(f"{fixture_server}/__redirect?to={target}", allow_hosts=ALLOW)


@pytest.mark.anyio
async def test_redirect_within_allowed_host_is_followed(fixture_server):
    url, _, body = await fetch(f"{fixture_server}/__redirect?to=/tips-notes.html", allow_hosts=ALLOW)
    assert url.endswith("/tips-notes.html") and b"vector search" in body


@pytest.mark.anyio
async def test_redirect_cap(fixture_server):
    loop = f"{fixture_server}/__redirect?to=/__redirect%3Fto%3D/benchlab-latency.html"
    with pytest.raises(FetchError, match="redirects"):
        await fetch(loop, allow_hosts=ALLOW, max_redirects=1)


@pytest.mark.anyio
async def test_size_cap_and_http_errors(fixture_server):
    with pytest.raises(FetchError, match="larger than"):
        await fetch(f"{fixture_server}/benchlab-latency.html", allow_hosts=ALLOW, max_bytes=100)
    with pytest.raises(FetchError, match="HTTP 404"):
        await fetch(f"{fixture_server}/missing-page.html", allow_hosts=ALLOW)


def test_fixture_urls_only_resolve_inside_the_corpus():
    assert web.resolve_fixture_url("https://benchlab.example/reports/2026/vector-db-latency").endswith(
        "/benchlab-latency.html")
    with pytest.raises(FetchError, match="not in the offline fixture corpus"):
        web.resolve_fixture_url("http://169.254.169.254/")
