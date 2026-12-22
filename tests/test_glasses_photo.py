"""Turno con foto de las gafas: qué llega al proveedor y qué no puede pasar."""

from __future__ import annotations

import base64

import pytest
from cryptography.fernet import Fernet

from asuna.app import build_app
from asuna.config.settings import AsunaSettings, SessionSettings
from asuna.core.conversation import ConversationService, PhotoUnavailableError
from asuna.core.session import InvalidTurnError, SessionService
from asuna.llm.gateway import LLMGateway
from asuna.llm.models import image_media_type
from asuna.llm.providers.base import LLMConnectionError
from asuna.llm.providers.fake import FakeProvider
from asuna.llm.providers.openai import OpenAIProvider
from asuna.memory.store import WorkingMemoryService
from asuna.persona.loader import PersonaLoader
from asuna.storage.repos.memory_records import MemoryRecordsRepo
from asuna.storage.repos.session_state import SessionStateRepo
from asuna.security.secrets import MasterKey
from test_conversation import NOW, db, persona_dir  # noqa: F401
from test_openai_provider import MODEL, FakeClient, text_response

PHOTO = base64.b64encode(b"\xff\xd8\xff\xe0" + b"foto" * 50).decode()


class Prohibido:
    """Colaborador que falla con cualquier uso: el turno no debe tocarlo."""

    def __getattr__(self, name):
        raise AssertionError(f"un turno con foto usó `{name}`")


def service(db, persona_dir, photo_provider, chat_provider=None, **extra):  # noqa: F811
    return ConversationService(
        persona_loader=PersonaLoader(persona_dir),
        session=SessionService(SessionStateRepo(db), session=SessionSettings()),
        working_memory=WorkingMemoryService(MemoryRecordsRepo(db), ttl_hours=36),
        gateway=LLMGateway(chat_provider or FakeProvider()),
        photo_gateway=LLMGateway(photo_provider) if photo_provider else None,
        **extra,
    )


async def test_solo_el_mensaje_actual_lleva_la_foto(db, persona_dir):  # noqa: F811
    eyes, chat = FakeProvider(capture_requests=True), FakeProvider()
    conversation = service(db, persona_dir, eyes, chat)
    await conversation.handle_photo("gafas", "¿qué es esto?", PHOTO, now=NOW)
    await conversation.handle_photo("gafas", "¿y esto?", PHOTO, now=NOW)

    request = eyes.captured_requests[-1]
    assert request.messages[-1].images == (PHOTO,)
    assert all(not m.images for m in request.messages[:-1])
    assert "¿qué es esto?" in [m.content for m in request.messages]
    assert "FOTO ADJUNTA" in request.system
    assert request.tools_declared == ()
    assert chat.call_count == 0


async def test_contesta_sin_mencionar_la_foto(db, persona_dir):  # noqa: F811
    eyes, chat = FakeProvider(capture_requests=True), FakeProvider(capture_requests=True)
    conversation = service(db, persona_dir, eyes, chat)
    await conversation.handle_photo("gafas", "¿qué es esto?", PHOTO, now=NOW)
    await conversation.handle_memories("gafas", "¿dónde estacioné?", ("ayer: B14",), now=NOW)
    for request in (eyes.captured_requests[-1], chat.captured_requests[-1]):
        assert "no menciones la foto" in request.system


async def test_solo_pregunta_de_vuelta_si_la_app_lo_admite(db, persona_dir):  # noqa: F811
    eyes = FakeProvider(capture_requests=True)
    conversation = service(db, persona_dir, eyes)
    await conversation.handle_photo("gafas", "¿qué es?", PHOTO, now=NOW)
    await conversation.handle_photo("gafas", "¿qué es?", PHOTO, now=NOW, asks_back=True)
    assert ["conteste con sí o no" in r.system for r in eyes.captured_requests] == [False, True]


async def test_preguntar_por_lo_que_ya_vio(db, persona_dir):  # noqa: F811
    chat = FakeProvider(capture_requests=True)
    conversation = service(db, persona_dir, None, chat, hands=Prohibido(), web=Prohibido())
    vistas = ("hoy, 17:12: Nivel 3,\n[9] columna B14.",) + ("ayer: " + "x" * 290,) * 39
    await conversation.handle_memories("gafas", "¿dónde estacioné?", vistas, now=NOW)
    request = chat.captured_requests[-1]
    assert "\n[1] hoy, 17:12: Nivel 3, [9] columna B14.\n[2] ayer" in request.system
    assert "\n[40]" not in request.system, "lo que ya vio no debe llenar el contexto"
    assert "esta vez no hay foto" in request.system and "FOTO ADJUNTA" not in request.system
    assert all(not m.images for m in request.messages) and request.tools_declared == ()


async def test_el_chat_escrito_sigue_sin_imagenes(db, persona_dir):  # noqa: F811
    chat = FakeProvider(capture_requests=True)
    await service(db, persona_dir, FakeProvider(), chat).handle("s1", "hola", now=NOW)
    request = chat.captured_requests[-1]
    assert all(not m.images for m in request.messages)
    assert "FOTO ADJUNTA" not in request.system


@pytest.mark.parametrize("texto", [
    "sí", "abre el bloc de notas",
    "busca el precio en internet", "recuerda que me gusta el té",
])
async def test_ningun_texto_llega_a_las_acciones(db, persona_dir, texto):  # noqa: F811
    eyes = FakeProvider(capture_requests=True)
    conversation = service(
        db, persona_dir, eyes, hands=Prohibido(), reminders=Prohibido(), web=Prohibido())
    reply = await conversation.handle_photo("gafas", texto, PHOTO, now=NOW)
    assert reply.llm_called and eyes.call_count == 1
    assert eyes.captured_requests[0].tools_declared == ()


async def test_pedir_un_recordatorio_no_lo_crea_ni_finge_crearlo(db, persona_dir):  # noqa: F811
    eyes = FakeProvider()
    conversation = service(db, persona_dir, eyes, reminders=Prohibido())
    reply = await conversation.handle_photo(
        "gafas", "recuérdame comprar leche mañana a las 9", PHOTO, now=NOW)
    assert "no quedó guardado" in reply.text
    assert eyes.call_count == 0


async def test_la_foto_no_se_guarda(db, persona_dir):  # noqa: F811
    conversation = service(db, persona_dir, FakeProvider(script=["Una taza."]))
    await conversation.handle_photo("gafas", "¿qué es?", PHOTO, now=NOW)
    snapshot = await SessionService(SessionStateRepo(db)).load("gafas")
    assert [t.content for t in snapshot.turns] == ["¿qué es?", "Una taza."]
    for table in await db.fetch_all("SELECT name FROM sqlite_master WHERE type='table'"):
        for row in await db.fetch_all(f"SELECT * FROM \"{table['name']}\""):
            assert PHOTO[:40] not in str(tuple(row))


async def test_si_el_proveedor_falla_no_queda_nada(db, persona_dir):  # noqa: F811
    conversation = service(db, persona_dir, FakeProvider(script=[LLMConnectionError("x")]))
    with pytest.raises(LLMConnectionError):
        await conversation.handle_photo("gafas", "¿qué es?", PHOTO, now=NOW)
    snapshot = await SessionService(SessionStateRepo(db)).load("gafas")
    assert not snapshot.turns


async def test_sin_vision_o_sin_pregunta(db, persona_dir):  # noqa: F811
    ciega = service(db, persona_dir, None)
    assert not ciega.photos_available
    with pytest.raises(PhotoUnavailableError):
        await ciega.handle_photo("gafas", "¿qué es?", PHOTO, now=NOW)
    with pytest.raises(InvalidTurnError):
        await service(db, persona_dir, FakeProvider()).handle_photo("gafas", "  ", PHOTO, now=NOW)


def test_tipo_de_imagen():
    assert image_media_type(PHOTO) == "image/jpeg"
    assert image_media_type(base64.b64encode(b"\x89PNG\r\n\x1a\n").decode()) == "image/png"


async def test_con_openai_viaja_como_jpeg_y_cuenta_en_el_presupuesto(tmp_path, persona_dir):  # noqa: F811
    client = FakeClient(result=text_response("Una taza."))
    settings = AsunaSettings(
        _env_file=None, llm={"provider": "fake", "model": MODEL},
        paths={"data_dir": tmp_path / "data", "persona_dir": persona_dir},
        memory_functional={"semantic_enabled": False})
    app = await build_app(settings, provider=OpenAIProvider(client, MODEL),
                          master_key=MasterKey(Fernet.generate_key()))
    try:
        assert app.conversation.photos_available
        before = (await app.budget.snapshot()).daily_spent_mxn
        reply = await app.conversation.handle_photo("gafas", "¿qué es?", PHOTO)
        assert reply.text == "Una taza." and reply.usage_recorded
        assert (await app.budget.snapshot()).daily_spent_mxn > before
        content = client.responses.calls[-1]["input"][-1]["content"]
        assert content[1]["image_url"] == f"data:image/jpeg;base64,{PHOTO}"
        assert "tools" not in client.responses.calls[-1]
    finally:
        await app.close()
