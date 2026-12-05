"""Notion MCP, official SDK and PKCE; no arbitrary server or model tool loop."""
import asyncio
import inspect
import json
import logging
import secrets
import ssl
from contextlib import asynccontextmanager
from urllib.parse import parse_qs, urlsplit

from asuna.notion.errors import NotionError, NotionReconnectRequired

ENDPOINT = 'https://mcp.notion.com/mcp'
ALLOWED_TOOLS = frozenset({'notion-fetch', 'notion-create-pages'})


class _PrivateDiagnostic(logging.Filter):
    def filter(self, record):
        # Third-party validation/HTTP exceptions may embed token responses or
        # note text. Keep severity/module diagnostics, never their payloads.
        record.msg = 'Notion transport diagnostic; private details omitted.'
        record.args = ()
        record.exc_info = record.exc_text = record.stack_info = None
        return True


def _protect_sdk_logs():
    for name in ('mcp.client.auth.oauth2', 'mcp.client.streamable_http', 'mcp.client.session',
                 'httpx2', 'httpcore2.connection', 'httpcore2.http11'):
        logger = logging.getLogger(name)
        if not any(isinstance(item, _PrivateDiagnostic) for item in logger.filters):
            logger.addFilter(_PrivateDiagnostic())


class LoopbackCallback:
    def __init__(self, port):
        self.port = port
        self.redirect_uri = f'http://127.0.0.1:{port}/notion/oauth'
        self._server = None
        self._result = None
        self.expected_state = None
        self._handlers = set()

    async def __aenter__(self):
        self._result = asyncio.get_running_loop().create_future()
        self._server = await asyncio.start_server(self._handle, '127.0.0.1', self.port, limit=8192)
        return self

    async def __aexit__(self, *_):
        self._server.close()
        await self._server.wait_closed()
        for task in tuple(self._handlers):
            task.cancel()
        if self._handlers:
            await asyncio.gather(*self._handlers, return_exceptions=True)
        if not self._result.done():
            self._result.cancel()

    async def _handle(self, reader, writer):
        task = asyncio.current_task()
        self._handlers.add(task)
        try:
            async with asyncio.timeout(5):
                raw = await reader.readuntil(b'\r\n\r\n')
                lines = raw.decode('ascii').split('\r\n')
                method, target, _ = lines[0].split(' ')
                url = urlsplit(target)
                query = parse_qs(url.query)
                state = query.get('state', [''])[0]
                valid = (method == 'GET' and url.path == '/notion/oauth'
                         and not url.netloc and self.expected_state is not None
                         and secrets.compare_digest(state, self.expected_state)
                         and not self._result.done())
                if valid:
                    if 'error' in query:
                        self._result.set_exception(NotionError('La conexión con Notion se canceló.'))
                    elif len(query.get('code', [])) == 1:
                        from mcp.shared.auth import AuthorizationCodeResult
                        self._result.set_result(AuthorizationCodeResult(code=query['code'][0], state=state,
                            iss=query.get('iss', [None])[0]))
                    else:
                        valid = False
                body = (b'You can return to Shoko.' if valid else b'Invalid or expired Shoko connection.')
                writer.write(b'HTTP/1.1 ' + (b'200 OK' if valid else b'400 Bad Request') +
                    b'\r\nContent-Type: text/plain; charset=utf-8\r\nCache-Control: no-store\r\n'
                    b'Connection: close\r\nContent-Length: ' + str(len(body)).encode() + b'\r\n\r\n' + body)
                await writer.drain()
        except (ValueError, UnicodeError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError):
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            finally:
                self._handlers.discard(task)

    async def receive(self):
        return await self._result


class NotionClient:
    def __init__(self, storage, settings):
        self._storage, self._settings = storage, settings
        self._lock = asyncio.Lock()
        _protect_sdk_logs()

    @staticmethod
    async def _check_request(request):
        # SDK discovery/auth requests use the same client. Credentials never
        # follow a metadata-supplied host outside this actual Notion endpoint.
        if request.url.scheme != 'https' or request.url.host != 'mcp.notion.com' or request.url.port not in (None, 443):
            raise NotionError('Notion devolvió un destino de conexión inesperado.')

    @asynccontextmanager
    async def _session(self, *, opener=None, callback=None):
        try:
            import httpx2
            import truststore
            from mcp import ClientSession
            from mcp.client.auth import OAuthClientProvider
            from mcp.client.streamable_http import streamable_http_client
            from mcp.shared.auth import OAuthClientMetadata
        except ImportError:
            raise NotionError('Falta instalar el componente de conexión con Notion.') from None

        async def redirect(url):
            if opener is None or callback is None:
                raise NotionReconnectRequired()
            parsed = urlsplit(url)
            if parsed.scheme != 'https' or parsed.hostname != 'mcp.notion.com' or parsed.path != '/authorize':
                raise NotionError('No pude comprobar la página de autorización de Notion.')
            values = parse_qs(parsed.query)
            callback.expected_state = values.get('state', [None])[0]
            if not callback.expected_state:
                raise NotionError('La conexión de Notion no incluyó su verificación de seguridad.')
            result = opener(url)
            if inspect.isawaitable(result):
                result = await result
            if result is False:
                raise NotionError('No pude abrir el navegador para conectar Notion.')

        async def receive():
            if callback is None:
                raise NotionReconnectRequired()
            return await callback.receive()

        auth = OAuthClientProvider(server_url=ENDPOINT,
            client_metadata=OAuthClientMetadata(client_name='Shoko · apuntes',
                redirect_uris=[f'http://127.0.0.1:{self._settings.callback_port}/notion/oauth'],
                token_endpoint_auth_method='none'), storage=self._storage,
            redirect_handler=redirect, callback_handler=receive)
        async with httpx2.AsyncClient(auth=auth, follow_redirects=False,
                verify=truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT),
                timeout=self._settings.request_timeout_s, event_hooks={'request': [self._check_request]}) as http:
            async with streamable_http_client(ENDPOINT, http_client=http) as (read, write):
                read_timeout = (self._settings.authorization_timeout_s if opener is not None
                                else self._settings.request_timeout_s)
                async with ClientSession(read, write, read_timeout_seconds=read_timeout) as session:
                    await session.initialize()
                    yield session

    async def connect(self, opener):
        async with self._lock:
            try:
                async with asyncio.timeout(self._settings.authorization_timeout_s):
                    async with LoopbackCallback(self._settings.callback_port) as callback:
                        async with self._session(opener=opener, callback=callback) as session:
                            return await self._call(session, 'notion-fetch', {'id': 'self'})
            except asyncio.CancelledError:
                raise
            except Exception:
                raise NotionError('No pude completar la conexión. Revisa el navegador y vuelve a intentarlo.') from None

    async def call(self, tool, arguments):
        if tool not in ALLOWED_TOOLS:
            raise NotionError('Esta acción de Notion no está habilitada en Shoko.')
        async with self._lock:
            if not await self._storage.connected():
                raise NotionReconnectRequired()
            try:
                async with asyncio.timeout(self._settings.request_timeout_s + 10):
                    async with self._session() as session:
                        return await self._call(session, tool, arguments)
            except asyncio.CancelledError:
                raise
            except Exception:
                raise NotionError('No pude comprobar el resultado en Notion. Conservé el estado para evitar duplicados.') from None

    async def _call(self, session, tool, arguments):
        import jsonschema
        advertised = await session.list_tools()
        schema = next((item.input_schema for item in advertised.tools if item.name == tool), None)
        if schema is None:
            raise NotionError('La conexión no ofrece esa acción de Notion.')
        jsonschema.validate(arguments, schema)
        result = await session.call_tool(tool, arguments)
        if result.is_error:
            raise NotionError('Notion no pudo completar la acción solicitada.')
        value = result.structured_content
        if value is None:
            content = '\n'.join(part.text for part in result.content if part.type == 'text')
            if len(content) > 150000:
                raise NotionError('La respuesta de Notion es demasiado grande para comprobarla.')
            try:
                value = json.loads(content)
            except ValueError:
                value = {'text': content}
        if len(json.dumps(value)) > 150000:
            raise NotionError('La respuesta de Notion es demasiado grande para comprobarla.')
        return value
