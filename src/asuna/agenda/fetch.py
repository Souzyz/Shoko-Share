"""Bounded HTTPS GET, public DNS pinned to the socket, no redirects or logs."""
from __future__ import annotations

import asyncio
import http.client
import ipaddress
import socket
import ssl
import threading
import time
from urllib.parse import urlsplit

from asuna.agenda.models import AgendaError
from asuna.config.agenda import AgendaSettings


def is_public(value):
    address = ipaddress.ip_address(value)
    return address.is_global and not address.is_multicast and not address.is_reserved


def validate_url(value: str):
    try:
        if not isinstance(value, str) or len(value) > 4096 or value != value.strip() or any(ord(c) < 33 for c in value):
            raise ValueError
        parsed = urlsplit(value)
        if (parsed.scheme.lower() != "https" or not parsed.hostname or parsed.username is not None
                or parsed.password is not None or parsed.fragment or parsed.port not in (None, 443)
                or "\\" in value or "%" in parsed.hostname):
            raise ValueError
        host = parsed.hostname.encode("idna").decode("ascii")
        if host.lower() == "localhost" or host.lower().endswith((".localhost", ".local", ".internal")):
            raise AgendaError("private")
        try:
            if not is_public(host):
                raise AgendaError("private")
        except ValueError:
            if "." not in host:
                raise AgendaError("private")
        return parsed, host
    except (TypeError, ValueError, UnicodeError):
        raise AgendaError("url") from None


def public_addresses(host: str, resolver=socket.getaddrinfo) -> tuple[str, ...]:
    addresses = tuple(dict.fromkeys(item[4][0] for item in resolver(host, 443, type=socket.SOCK_STREAM)))
    if not addresses or any(not is_public(value) for value in addresses):
        raise AgendaError("private")
    return addresses


class HttpsCalendarFetcher:
    def __init__(self, settings: AgendaSettings, *, resolver=socket.getaddrinfo, connection_factory=None):
        self.settings, self._resolver = settings, resolver
        self._connection_factory = connection_factory

    def _connection(self, host, address, timeout):
        if self._connection_factory is not None:
            return self._connection_factory(host, address, timeout)
        # HTTPSConnection still uses the original hostname for certificate/SNI.
        # Only the TCP address is replaced by the verified public IP; no second DNS lookup.
        connection = http.client.HTTPSConnection(host, port=443, timeout=timeout,
                                               context=ssl.create_default_context())
        connection._create_connection = lambda ignored, seconds, source_address=None: socket.create_connection(
            (address, 443), seconds, source_address)
        return connection

    async def fetch(self, url: str) -> bytes:
        stop = threading.Event()
        try:
            async with asyncio.timeout(self.settings.timeout_seconds):
                return await asyncio.to_thread(self._fetch, url, stop)
        except (TimeoutError, socket.timeout):
            raise AgendaError("timeout") from None
        except AgendaError:
            raise
        except (OSError, ValueError, http.client.HTTPException):
            raise AgendaError("unavailable") from None
        finally:
            stop.set()

    def _fetch(self, url: str, stop: threading.Event) -> bytes:
        end = time.monotonic() + self.settings.timeout_seconds

        def remaining():
            left = end - time.monotonic()
            if stop.is_set() or left <= 0:
                raise AgendaError("timeout")
            return left

        parsed, host = validate_url(url)
        addresses = public_addresses(host, self._resolver)
        connection = self._connection(host, addresses[0], remaining())
        try:
            target = parsed.path or "/"
            if parsed.query:
                target += "?" + parsed.query
            connection.request("GET", target, headers={"Accept": "text/calendar", "Accept-Encoding": "identity",
                               "User-Agent": "Shoko-Agenda/1", "Connection": "close"})
            response = connection.getresponse()
            if response.status in (401, 403):
                raise AgendaError("authentication")
            if 300 <= response.status < 400:
                raise AgendaError("redirect")
            if response.status != 200:
                raise AgendaError("unavailable")
            if response.getheader("Content-Encoding", "identity").lower() not in ("identity", ""):
                raise AgendaError("format")
            length = response.getheader("Content-Length")
            if length is not None and (not length.isdecimal() or int(length) > self.settings.max_bytes):
                raise AgendaError("limit")
            raw = bytearray()
            while True:
                left = remaining()
                if connection.sock is not None:
                    connection.sock.settimeout(left)
                chunk = response.read(min(16384, self.settings.max_bytes - len(raw) + 1))
                if not chunk:
                    break
                raw.extend(chunk)
                if len(raw) > self.settings.max_bytes:
                    raise AgendaError("limit")
            remaining()
            return bytes(raw)
        finally:
            connection.close()
