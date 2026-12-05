"""Actual composition advertises UI routes using local, synthetic state only.

No model, credentials, profile, DNS or remote account is used. State changes go
through encrypted repositories and the next conversation request is inspected.
"""
import asyncio
import os
from types import SimpleNamespace

from cryptography.fernet import Fernet
import pytest

from asuna.app import build_app
from asuna.core.capabilities.render import AppFlows
from asuna.interfaces.presentation.facade import PresentationFacade
from asuna.llm.providers.fake import FakeProvider
from asuna.security.secrets import MasterKey
from test_app_composition import make_settings, persona_dir
from test_goal_agenda_composition import NOW, URL, SyntheticTransport


TOKEN = "synthetic-token-private-canary"
# Manos se anuncia solo con adaptadores reales: en Windows, sus cuatro rutas.
MANOS = ("desktop", "browser", "files", "terminal") if os.name == "nt" else ()
EVENT = "SEMINARIO-FICTICIO"


class NoRemote:
    async def call(self, *args, **kwargs):
        pytest.fail("Capabilities must not call a remote Notion account")

    async def connect(self, *args, **kwargs):
        pytest.fail("Capabilities must not initiate OAuth")


@pytest.fixture
async def composed(tmp_path, persona_dir, monkeypatch):
    active = []

    async def factory(*, enabled=True, key=True):
        settings = make_settings(tmp_path, persona_dir)
        settings.identity.owner_id = "synthetic-app-flows-owner"
        settings.memory_functional.semantic_enabled = False
        for domain in (settings.routine, settings.agenda, settings.notion, settings.actions_local, settings.hands):
            domain.enabled = enabled
        if not key:
            monkeypatch.setattr("asuna.app._resolve_key_bytes", lambda *args: None)
        provider = FakeProvider(capture_requests=True)
        master_key = MasterKey(Fernet.generate_key()) if key else None
        app = await build_app(settings, provider=provider, master_key=master_key)
        active.append(app)
        facade = PresentationFacade.from_app(app)
        facade._clock = lambda: NOW
        transport = SyntheticTransport()
        if app.agenda_service:
            app.agenda_service._clock = lambda: NOW
            app.agenda_service._fetcher = transport
        if app.notion_service:
            app.notion_service._client = NoRemote()
        return SimpleNamespace(app=app, facade=facade, settings=settings,
                               provider=provider, transport=transport)

    yield factory
    for app in reversed(active):
        await app.close()


async def snapshot(h):
    return await h.app.conversation._app_flows_provider()


async def chat_request(h):
    session = await h.facade.create_session()
    reply = await h.facade.send_message(session.session_id, "Hola, ¿qué podemos hacer juntas?")
    assert reply.completa and reply.persistida
    request = h.provider.captured_requests[-1]
    for private in (URL, TOKEN, EVENT, h.settings.identity.owner_id):
        assert private not in request.system
    assert not {tool.name for tool in request.tools_declared} & {
        "notion-create-pages", "connect_agenda", "publish", "export_note"}
    return request


async def configure(h, *, feed_failure=False):
    # Actual encrypted connection state, including a feed that may have never
    # fetched successfully and a token that is expired: neither is proof of
    # a currently usable remote account.
    from mcp.shared.auth import OAuthToken

    if feed_failure:
        h.transport.error = RuntimeError("Synthetic feed unavailable")
    await h.facade.connect_agenda(URL, 0)
    await h.app.notion_service._storage.set_tokens(OAuthToken(
        access_token=TOKEN, token_type="Bearer", expires_in=0))
    h.transport.error = AssertionError("A capability query must not fetch the feed")


async def test_unconfigured_services_reach_actual_conversation_without_remote_calls(composed):
    h = await composed()
    assert await snapshot(h) == AppFlows(rutina=True, agenda_ics="sin_configurar",
        exportar_archivo=True, notion="sin_conectar", manos=MANOS)
    request = await chat_request(h)
    assert "Hoy: tareas" in request.system
    assert "Fuente sin configurar" in request.system
    assert "Apuntes guarda archivos" in request.system
    assert "Todavía hay que conectar la cuenta" in request.system
    assert h.transport.calls == 0


@pytest.mark.parametrize("feed_failure", [False, True])
async def test_configured_is_local_evidence_and_disconnect_updates_next_turn(composed, feed_failure):
    h = await composed()
    await configure(h, feed_failure=feed_failure)
    expected = AppFlows(rutina=True, agenda_ics="configurada",
                        exportar_archivo=True, notion="conexion_configurada", manos=MANOS)
    assert await snapshot(h) == expected
    request = await chat_request(h)
    assert "Fuente configurada" in request.system
    assert "Conexión configurada: no prueba acceso vigente ni publicación" in request.system
    assert h.transport.calls == 1
    if feed_failure:
        assert (await h.facade.get_agenda_day()).last_sync is None
    before = await h.facade.get_agenda_day()
    await h.facade.disconnect_agenda(before.version)
    await h.facade.disconnect_notion()
    assert await snapshot(h) == expected.model_copy(update={
        "agenda_ics": "sin_configurar", "notion": "sin_conectar"})
    request = await chat_request(h)
    assert "Fuente configurada" not in request.system
    assert "Conexión configurada" not in request.system
    assert "Todavía hay que conectar la cuenta" in request.system
    assert h.transport.calls == 1


@pytest.mark.parametrize("case", ["disabled", "no_key"])
async def test_disabled_or_keyless_services_never_advertise_routes(composed, case):
    h = await composed(enabled=case != "disabled", key=case != "no_key")
    assert h.app.routine_service is None and h.app.agenda_service is None
    assert h.app.notion_service is None and h.app.local_notes_service is None
    assert await snapshot(h) == AppFlows()
    request = await chat_request(h)
    assert "Hoy: tareas" not in request.system
    assert "Agenda académica de Brightspace" not in request.system
    assert "Apuntes permite publicar" not in request.system
    assert "Apuntes guarda archivos" not in request.system
    assert h.transport.calls == 0


@pytest.mark.parametrize("broken", ["agenda", "notion"])
async def test_unreadable_local_state_fails_independently_without_hiding_other_routes(composed, broken):
    h = await composed()
    await configure(h)
    if broken == "agenda":
        await h.app.db.execute("UPDATE agenda_sources SET payload_ciphertext=?", (b"corrupted",))
    else:
        await h.app.db.execute("UPDATE oauth_tokens SET ciphertext=?", (b"corrupted",))
    flows = await snapshot(h)
    assert flows.rutina and flows.exportar_archivo
    assert flows.agenda_ics == ("no_disponible" if broken == "agenda" else "configurada")
    assert flows.notion == ("no_disponible" if broken == "notion" else "conexion_configurada")
    request = await chat_request(h)
    assert "Hoy: tareas" in request.system
    assert "Apuntes guarda archivos" in request.system
    assert ("Agenda académica de Brightspace" in request.system) == (broken != "agenda")
    assert ("Apuntes permite publicar en Notion" in request.system) == (broken != "notion")
    assert h.transport.calls == 1


async def test_local_status_cancellation_propagates_before_provider_call(composed, monkeypatch):
    h = await composed()

    async def cancelled():
        raise asyncio.CancelledError

    monkeypatch.setattr(h.app.agenda_service, "connected", cancelled)
    session = await h.facade.create_session()
    with pytest.raises(asyncio.CancelledError):
        await h.facade.send_message(session.session_id, "Hola, ¿qué podemos hacer juntas?")
    assert h.provider.call_count == 0
