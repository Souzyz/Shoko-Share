"""HTTP transport for public pages: resolve once, validate, connect to that IP.

The HTTP origin remains the hostname, preserving Host and TLS verification/SNI.
No environment proxy, local sockets, private DNS answers or credential forwarding.
"""
from __future__ import annotations

import asyncio
import ipaddress
import socket
import ssl

import httpcore
import httpx


def global_address(value: str) -> bool:
    try:
        address = ipaddress.ip_address(value)
        return (address.is_global and not address.is_multicast
                and not (isinstance(address, ipaddress.IPv6Address)
                         and (address.sixtofour is not None or address.teredo is not None)))
    except ValueError:
        return False


class PublicNetworkBackend(httpcore.AsyncNetworkBackend):
    def __init__(self, *, backend=None, resolver=None):
        self.backend = backend or httpcore.AnyIOBackend()
        self.resolver = resolver

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        if port not in (80, 443) or local_address is not None:
            raise httpcore.ConnectError("Unsupported public destination")
        try:
            async with asyncio.timeout(timeout or 5):
                resolve = self.resolver or asyncio.get_running_loop().getaddrinfo
                rows = await resolve(host, port, type=socket.SOCK_STREAM)
                addresses = list(dict.fromkeys(row[4][0] for row in rows))
                if not addresses or any(not global_address(a) for a in addresses):
                    raise httpcore.ConnectError("Non-public destination rejected")
                # Try IPv4 first on this desktop; the bounded fallback still supports IPv6.
                addresses.sort(key=lambda a: ':' in a)
                for address in addresses[:4]:
                    try:
                        return await self.backend.connect_tcp(address, port, timeout=timeout,
                            socket_options=socket_options)
                    except (httpcore.ConnectError, httpcore.ConnectTimeout):
                        continue
                raise httpcore.ConnectError("Public destination unavailable")
        except TimeoutError:
            raise httpcore.ConnectTimeout("Public connection timed out") from None
        except OSError:
            raise httpcore.ConnectError("Public DNS unavailable") from None

    async def connect_unix_socket(self, *args, **kwargs):
        raise httpcore.ConnectError("Local sockets are not public web sources")

    async def sleep(self, seconds):
        await asyncio.sleep(seconds)


class _Stream(httpx.AsyncByteStream):
    def __init__(self, response):
        self.response = response

    async def __aiter__(self):
        try:
            async for chunk in self.response.stream:
                yield chunk
        except httpcore.TimeoutException:
            raise httpx.ReadTimeout("Public page timed out") from None
        except (httpcore.NetworkError, httpcore.ProtocolError):
            raise httpx.ReadError("Public page interrupted") from None

    async def aclose(self):
        await self.response.aclose()


class PublicTransport(httpx.AsyncBaseTransport):
    def __init__(self, *, network_backend=None):
        self.pool = httpcore.AsyncConnectionPool(ssl_context=ssl.create_default_context(),
            network_backend=network_backend or PublicNetworkBackend(), max_connections=3,
            max_keepalive_connections=0, retries=0)

    async def handle_async_request(self, request):
        core_request = httpcore.Request(request.method, str(request.url),
            headers=request.headers.raw, content=request.stream, extensions=request.extensions)
        try:
            response = await self.pool.handle_async_request(core_request)
        except httpcore.TimeoutException:
            raise httpx.ConnectTimeout("Public request timed out", request=request) from None
        except (httpcore.NetworkError, httpcore.ProtocolError):
            raise httpx.ConnectError("Public request unavailable", request=request) from None
        return httpx.Response(response.status, headers=response.headers,
            stream=_Stream(response), extensions=response.extensions)

    async def aclose(self):
        await self.pool.aclose()
