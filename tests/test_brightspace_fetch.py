import asyncio
import socket
import ssl
import threading

import pytest

from asuna.agenda.fetch import HttpsCalendarFetcher, public_addresses, validate_url
from asuna.agenda.models import AgendaError
from asuna.config.agenda import AgendaSettings


URL = "https://campus.example.edu/private/feed?token=DO-NOT-LOG-CANARY"


def answer(address):
    return (socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 443))


@pytest.mark.parametrize("url", ["http://example.com/feed", "https://user:pass@example.com/feed",
    "https://127.0.0.1/a", "https://[::1]/a", "https://169.254.169.254/a", "https://localhost/a",
    "https://campus.local/a", "https://example.com:8443/feed", "https://224.0.0.1/a", "https://[ff02::1]/a",
    "https://example.com/a#secret", "https://example.com/a\nAuthorization: hidden"])
def test_invalid_private_or_ambiguous_urls_are_rejected(url):
    with pytest.raises(AgendaError):
        validate_url(url)


def test_dns_with_any_private_address_is_rejected_and_public_answers_are_deduplicated():
    with pytest.raises(AgendaError):
        public_addresses("campus.example.edu", lambda *a, **kw: [answer("93.184.216.34"), answer("10.0.0.1")])
    assert public_addresses("campus.example.edu", lambda *a, **kw: [answer("93.184.216.34")] * 2) == ("93.184.216.34",)


class Response:
    def __init__(self, *, status=200, body=b"BEGIN:VCALENDAR\r\nEND:VCALENDAR", headers=None):
        self.status, self.body, self.headers = status, body, headers or {}
        self.position = 0

    def getheader(self, key, default=None):
        return self.headers.get(key, default)

    def read(self, size):
        part = self.body[self.position:self.position + size]
        self.position += len(part)
        return part


class Connection:
    def __init__(self, response):
        self.response, self.sock, self.closed, self.requests = response, None, False, []

    def request(self, *args, **kwargs):
        self.requests.append((args, kwargs))

    def getresponse(self):
        return self.response

    def close(self):
        self.closed = True


def fetcher(response, **kwargs):
    connection = Connection(response)
    calls = []

    def factory(host, address, timeout):
        calls.append((host, address, timeout))
        return connection

    fetch = HttpsCalendarFetcher(AgendaSettings(**kwargs),
        resolver=lambda *args, **kw: [answer("93.184.216.34")], connection_factory=factory)
    return fetch, connection, calls


async def test_verified_public_address_is_the_connection_target_and_body_is_bounded(caplog):
    client, connection, calls = fetcher(Response())
    raw = await client.fetch(URL)
    assert raw.startswith(b"BEGIN:VCALENDAR")
    assert calls[0][:2] == ("campus.example.edu", "93.184.216.34")
    assert connection.requests[0][0][0] == "GET"
    assert connection.requests[0][1]["headers"]["Accept-Encoding"] == "identity"
    assert connection.closed and "DO-NOT-LOG" not in caplog.text


@pytest.mark.parametrize("status,headers,code", [(302, {"Location": "https://127.0.0.1/admin"}, "redirect"),
    (301, {"Location": "https://public.example.org/other"}, "redirect"), (401, {}, "authentication"),
    (503, {}, "unavailable"), (200, {"Content-Encoding": "gzip"}, "format"),
    (200, {"Content-Length": "3000000"}, "limit")])
async def test_responses_never_follow_redirects_or_leave_connections_open(status, headers, code, caplog):
    client, connection, calls = fetcher(Response(status=status, headers=headers))
    with pytest.raises(AgendaError) as error:
        await client.fetch(URL)
    assert error.value.code == code and len(calls) == 1
    assert connection.closed and "DO-NOT-LOG" not in str(error.value) + caplog.text


async def test_missing_length_header_still_enforces_byte_limit():
    client, connection, _ = fetcher(Response(body=b"X" * 1025), max_bytes=1024)
    with pytest.raises(AgendaError) as error:
        await client.fetch(URL)
    assert error.value.code == "limit" and connection.closed


async def test_cancelled_dns_does_not_connect_after_resolution():
    entered, release = threading.Event(), threading.Event()
    calls = []

    def resolve(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return [answer("93.184.216.34")]

    client = HttpsCalendarFetcher(AgendaSettings(), resolver=resolve,
        connection_factory=lambda *args: calls.append(args))
    task = asyncio.create_task(client.fetch(URL))
    await asyncio.to_thread(entered.wait, 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    release.set()
    await asyncio.sleep(.05)
    assert not calls


def test_real_connection_uses_system_tls_verification_and_pins_tcp_only(monkeypatch):
    import asuna.agenda.fetch as module
    captured = {}

    class HTTPS:
        def __init__(self, host, **kwargs):
            captured.update(host=host, **kwargs)

    monkeypatch.setattr(module.http.client, "HTTPSConnection", HTTPS)
    monkeypatch.setattr(module.socket, "create_connection", lambda *args: captured.update(tcp=args))
    connection = HttpsCalendarFetcher(AgendaSettings())._connection("campus.example.edu", "93.184.216.34", 4)
    connection._create_connection(("some-new-dns-name", 443), 4)
    assert captured["host"] == "campus.example.edu"
    assert captured["context"].verify_mode == ssl.CERT_REQUIRED and captured["context"].check_hostname
    assert captured["tcp"][0] == ("93.184.216.34", 443)
