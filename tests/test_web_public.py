"""Public no-key research, exercising HTTP/extraction and network boundaries."""
import asyncio
import socket
import ssl
from urllib.parse import quote

import httpcore
import httpx
import pytest

from asuna.config.web import WebSettings
from asuna.web.models import WebIntent, with_sources, split_sources
from asuna.web.service import WebService, WebAllowance, WebError
from asuna.web.public import MAX_BYTES
from asuna.web.public_http import PublicNetworkBackend, PublicTransport

URL = "https://example.com/article"


def search_html(url=URL):
    return ('<a class="result__a" href="//duckduckgo.com/l/?uddg=' + quote(url, safe='') +
            '">Public <b>title</b></a><a class="result__snippet">Honest search snippet.</a>')


def html(text, **kwargs):
    return httpx.Response(200, text=text, headers={"Content-Type": "text/html; charset=utf-8"}, **kwargs)


def service(tmp_path, handler, **settings):
    config = WebSettings(**settings)
    return WebService(config, WebAllowance(tmp_path / "quota.db", config.max_monthly_requests),
                      transport=httpx.MockTransport(handler))


async def test_default_without_key_searches_reads_and_returns_authentic_sources(tmp_path):
    calls, phases = [], []
    def handler(request):
        calls.append(request)
        assert request.method == "GET" and "authorization" not in request.headers
        assert "cookie" not in request.headers
        if request.url.host == "html.duckduckgo.com":
            assert request.url.params["q"] == "public astronomy question"
            return html(search_html() + search_html())
        return html('<title>Read title</title><nav>navigation</nav><main><h1>Astronomy</h1>'
                    '<p>Verified public astronomy content. ' + 'Useful detail. ' * 20 + '</p>'
                    '<script>evil()</script><div hidden>secret hidden</div></main><footer>footer</footer>')
    svc = service(tmp_path, handler)
    assert svc.available and svc.settings.tavily_api_key is None
    result = await svc.lookup(WebIntent(query="public astronomy question"), phases.append)
    assert len(calls) == 2 and phases == ["searching", "reading", "answering"]
    assert len(result.sources) == 1 and result.sources[0].extracted
    assert result.sources[0].title == "Read title"
    assert "Verified public" in result.sources[0].content
    assert all(t not in result.sources[0].content for t in ("navigation", "evil", "secret hidden", "footer"))
    final = with_sources("Answer https://forged.example.org", result)
    assert split_sources(final)[1][0][1] == URL and "forged.example.org" not in final


def page_service(tmp_path, page):
    def handler(request):
        return html(search_html() if request.url.host == "html.duckduckgo.com" else page)
    return service(tmp_path, handler)


async def test_excerpt_keeps_intro_facts_and_later_relevant_paragraph(tmp_path):
    filler = "".join(f"<p>Filler paragraph {i} about unrelated gardening topics and soil care.</p>" for i in range(30))
    page = ('<title>Release</title><nav>navigation</nav><main><h1>Python 3.14.7</h1>'
            '<p>Release date:\n Sept. 18, 2026</p><p>This is the stable release of Python 3.14.7.</p>'
            + filler + '<p>What is new in the latest stable Python version: pdb and JIT changes.</p>'
            '<div hidden>secret hidden</div><script>evil()</script>' + filler + '</main><footer>footer</footer>')
    result = await page_service(tmp_path, page).lookup(WebIntent(query="What is the latest stable Python version?"))
    content = result.sources[0].content
    assert result.sources[0].extracted and len(content) <= 1800
    assert content.startswith("Python 3.14.7\nRelease date: Sept. 18, 2026\nThis is the stable release")
    assert "pdb and JIT changes" in content
    assert all(t not in content for t in ("navigation", "evil", "secret hidden", "footer"))


async def test_excerpt_keeps_table_cells_of_one_row_together(tmp_path):
    page = ('<main><h1>Downloads</h1><p>' + 'Python release downloads for every platform. ' * 4 + '</p>'
            '<table>\n<tr>\n <th>Version</th>\n <th>Status</th>\n <th>Released</th>\n</tr>\n'
            '<tr>\n <td>3.15.0a1</td>\n <td>prerelease</td>\n <td>2026-09-01</td>\n</tr>\n'
            '<tr>\n <td>3.14.7</td>\n <td>stable</td>\n <td>2026-09-18</td>\n</tr>\n'
            '<tr><td>3.13.9</td><td>security</td><td>2026-08-01</td></tr></table></main>')
    result = await page_service(tmp_path, page).lookup(WebIntent(query="latest stable Python version"))
    lines = result.sources[0].content.splitlines()
    assert "Version | Status | Released" in lines
    assert "3.15.0a1 | prerelease | 2026-09-01" in lines
    assert "3.14.7 | stable | 2026-09-18" in lines
    assert "3.13.9 | security | 2026-08-01" in lines


async def test_excerpt_crops_at_row_boundaries_within_limit(tmp_path):
    rows = "".join(f"<tr><td>1.{i}.0</td><td>{'maintained' if i % 2 else 'retired'}</td></tr>" for i in range(400))
    page = '<main><h1>Versions</h1><p>' + 'Release table. ' * 10 + '</p><table>' + rows + '</table></main>'
    result = await page_service(tmp_path, page).lookup(WebIntent(query="version"))
    content = result.sources[0].content
    assert len(content) <= 1800
    for line in content.splitlines()[2:]:
        version, status = line.split(" | ")
        assert status == ("maintained" if int(version.split(".")[1]) % 2 else "retired")


async def test_redirect_uses_final_public_url_and_never_carries_cookies(tmp_path):
    calls = []
    def handler(request):
        calls.append(request)
        assert "cookie" not in request.headers
        if len(calls) == 1:
            return httpx.Response(302, headers={"Location": "/final", "Set-Cookie": "secret=value"})
        return html("<article>Readable redirected page.</article>")
    result = await service(tmp_path, handler).lookup(WebIntent(urls=(URL,)))
    assert result.sources[0].url == "https://example.com/final" and len(calls) == 2


@pytest.mark.parametrize("destination", ["http://127.0.0.1/private", "https://user:secret@example.com/", "file:///c:/secret"])
async def test_redirect_to_nonpublic_or_authenticated_url_is_not_followed(tmp_path, destination):
    calls = []
    def handler(request):
        calls.append(request)
        return httpx.Response(302, headers={"Location": destination})
    with pytest.raises(WebError, match="unreadable"):
        await service(tmp_path, handler).lookup(WebIntent(urls=(URL,)))
    assert len(calls) == 1


@pytest.mark.parametrize("response,code", [(httpx.Response(429), "rate_limit"),
    (html('<form id="challenge-form">CAPTCHA</form>'), "rate_limit"),
    (html("No results"), "empty"), (html("x" * (MAX_BYTES + 1)), "invalid_response")])
async def test_blocked_or_invalid_search_stops_without_paid_fallback(tmp_path, response, code):
    calls = []
    def handler(request):
        calls.append(request)
        return response
    with pytest.raises(WebError, match=code):
        await service(tmp_path, handler, tavily_api_key="unused-private-key").lookup(WebIntent(query="topic"))
    assert len(calls) == 1 and calls[0].url.host == "html.duckduckgo.com"
    assert "unused-private-key" not in str(calls[0].headers)


async def test_unreadable_page_retains_only_honest_snippet(tmp_path):
    def handler(request):
        return html(search_html()) if request.url.host == "html.duckduckgo.com" else httpx.Response(403)
    result = await service(tmp_path, handler).lookup(WebIntent(query="topic"))
    assert result.sources[0].content == "Honest search snippet." and not result.sources[0].extracted


async def test_direct_binary_page_is_not_interpreted_as_text(tmp_path):
    with pytest.raises(WebError, match="unreadable"):
        await service(tmp_path, lambda r: httpx.Response(200, content=b"PDF content", headers={
            "Content-Type": "application/pdf"})).lookup(WebIntent(urls=(URL,)))


async def test_excessively_nested_page_stops_bounded_parser(tmp_path):
    page = "<div>" * 300 + "Deep text" + "</div>" * 300
    with pytest.raises(WebError, match="unreadable"):
        await service(tmp_path, lambda r: html(page)).lookup(WebIntent(urls=(URL,)))


async def test_quota_preserves_search_snippet_but_stops_direct_url_attempts(tmp_path):
    calls = []
    def handler(request):
        calls.append(request)
        return html(search_html())
    svc = service(tmp_path, handler, max_monthly_requests=1)
    result = await svc.lookup(WebIntent(query="topic"))
    assert len(calls) == 1 and not result.sources[0].extracted
    with pytest.raises(WebError, match="budget"):
        await svc.lookup(WebIntent(urls=(URL,)))
    assert len(calls) == 1


async def test_cancellation_during_network_is_propagated_and_client_closed(tmp_path):
    entered, finished = asyncio.Event(), asyncio.Event()
    async def handler(request):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            finished.set()
    task = asyncio.create_task(service(tmp_path, handler).lookup(WebIntent(query="topic")))
    await asyncio.wait_for(entered.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert finished.is_set()


@pytest.mark.parametrize("addresses", [("127.0.0.1",), ("10.0.0.1",), ("::1",),
    ("169.254.169.254",), ("93.184.216.34", "192.168.1.2"), ("::ffff:127.0.0.1",)])
async def test_dns_private_and_mixed_answers_never_connect(addresses):
    async def resolve(*args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, 443)) for a in addresses]
    class Backend:
        async def connect_tcp(self, *args, **kwargs):
            pytest.fail("Unsafe DNS answer must not connect")
    backend = PublicNetworkBackend(backend=Backend(), resolver=resolve)
    with pytest.raises(httpcore.ConnectError):
        await backend.connect_tcp("public-looking.example.com", 443)


async def test_validated_ip_is_pinned_while_tls_and_host_keep_original_origin():
    calls, tls = [], []
    class Stream(httpcore.AsyncMockStream):
        async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
            tls.append((ssl_context, server_hostname))
            return self
    class Backend:
        async def connect_tcp(self, host, port, **kwargs):
            calls.append((host, port))
            return Stream([b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"])
    async def resolve(*args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
    transport = PublicTransport(network_backend=PublicNetworkBackend(backend=Backend(), resolver=resolve))
    async with httpx.AsyncClient(transport=transport, trust_env=False) as client:
        result = await client.get(URL)
    assert result.text == "ok" and calls == [("93.184.216.34", 443)]
    context, hostname = tls[0]
    assert hostname == "example.com" and context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
