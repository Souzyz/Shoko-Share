"""Servicio HTTP de las gafas: clave, límites, reintentos y errores hablados."""

from __future__ import annotations

import asyncio
import base64
import logging
import uuid
from datetime import UTC, datetime

import httpx
import pytest
from pydantic import SecretStr, ValidationError

from asuna.config.glasses import GlassesSettings
from asuna.core import limit_notices
from asuna.core.conversation import ConversationReply, PhotoUnavailableError
from asuna.core.presence.engine import aplicar_senal, estado_inicial
from asuna.core.presence.models import PresenceSignal
from asuna.interfaces.api.glasses import (
    CAPTURES_PATH,
    HEALTH_PATH,
    MAX_MEMORIES,
    QUESTIONS_PATH,
    PREGUNTAS,
    CaptureLedger,
    create_glasses_app,
    split_follow_up,
    split_memory,
)
from asuna.interfaces.cli.main import main
from asuna.llm.budget import BudgetExceededError, BudgetUnavailableError
from asuna.llm.models import UsageMetadata
from asuna.llm.providers.base import LLMConnectionError, LLMSpendLimitError, LLMTimeoutError

TOKEN = "k" * 43
AUTH = {"Authorization": f"Bearer {TOKEN}"}
JPEG = b"\xff\xd8\xff\xe0" + b"x" * 200


class Conversacion:
    """Doble de ConversationService: solo ofrece lo que el servicio puede usar."""

    photos_available = True

    def __init__(self, *script, delay: float = 0.0) -> None:
        self.script = list(script)
        self.delay = delay
        self.calls: list[tuple[str, str, str]] = []
        self.presence = estado_inicial(datetime.now(UTC))

    def leer_presencia(self, now):
        return self.presence

    async def handle_photo(self, session_id, question, photo, *, asks_back=False, memories=()):
        self.asks_back, self.memories = asks_back, memories
        self.calls.append((session_id, question, photo))
        await asyncio.sleep(self.delay)
        item = self.script.pop(0) if self.script else "Es una taza."
        if isinstance(item, Exception):
            raise item
        return ConversationReply(
            session_id=session_id, text=item, provider="fake", latency_ms=0,
            usage=UsageMetadata(input_tokens=0, output_tokens=0))


    async def handle_memories(self, session_id, question, memories):
        return await self.handle_photo(session_id, question, "", memories=memories)


def client(conversation, budget=None, **settings) -> httpx.AsyncClient:
    app = create_glasses_app(
        conversation, GlassesSettings(token=SecretStr(TOKEN), **settings), budget=budget)
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://gafas", headers=AUTH)


def body(**changes) -> dict:
    data = {"capture_id": str(uuid.uuid4()), "photo": base64.b64encode(JPEG).decode()}
    return {**data, **changes}


async def test_una_foto_devuelve_texto_para_leer():
    shoko = Conversacion()
    async with client(shoko) as http:
        sent = body(mode="preguntar", question="¿Qué es?")
        response = await http.post(CAPTURES_PATH, json=sent)
    assert response.status_code == 200
    assert response.json() == {
        "status": "ok", "text": "Es una taza.", "capture_id": sent["capture_id"],
        "mood": {"mode": "calma", "level": 0}}
    assert shoko.calls == [("gafas", "¿Qué es?", sent["photo"])]


async def test_la_pregunta_final_va_aparte_solo_si_la_app_la_espera():
    dicho = "Es un menú. ¿Te leo los precios?"
    shoko = Conversacion(dicho, dicho)
    async with client(shoko) as http:
        nueva = (await http.post(CAPTURES_PATH, json=body(follow_up=True))).json()
        assert shoko.asks_back
        vieja = (await http.post(CAPTURES_PATH, json=body())).json()
        assert not shoko.asks_back
    assert (nueva["text"], nueva["follow_up"]) == ("Es un menú.", "¿Te leo los precios?")
    assert vieja["text"] == dicho and "follow_up" not in vieja


@pytest.mark.parametrize(("text", "expected"), [
    ("Es un gato.", ("Es un gato.", None)),
    ("¿Qué quieres saber?", ("¿Qué quieres saber?", None)),
    ("Dice «¿Abierto?». Está cerrado.", ("Dice «¿Abierto?». Está cerrado.", None)),
    ("Uno. ¿Dos? ¿Te leo más?\n", ("Uno. ¿Dos?", "¿Te leo más?")),
    ("Es té, ¿te traduzco la caja?", ("Es té, ¿te traduzco la caja?", None)),
])
def test_separar_la_pregunta(text, expected):
    assert split_follow_up(text) == expected


RECUERDOS = [{"when": "hoy, 17:12", "text": "Nivel 3, columna B14."},
             {"when": "ayer, 9:00", "text": "Menú del café."}]


async def test_preguntar_por_lo_que_ya_vio():
    shoko = Conversacion("[1] Hoy a las 5, en la columna B14.")
    pregunta = {"question_id": str(uuid.uuid4()), "question": "¿Dónde estacioné?",
                "memories": RECUERDOS}
    async with client(shoko) as http:
        primera = await http.post(QUESTIONS_PATH, json=pregunta)
        repetida = await http.post(QUESTIONS_PATH, json=pregunta)
        sin_clave = await http.post(
            QUESTIONS_PATH, json=pregunta, headers={"Authorization": "Bearer x"})
    assert primera.json() == repetida.json() == {
        "status": "ok", "text": "Hoy a las 5, en la columna B14.", "memory": 0,
        "question_id": pregunta["question_id"], "mood": {"mode": "calma", "level": 0}}
    assert len(shoko.calls) == 1 and sin_clave.status_code == 401
    assert shoko.memories == ("hoy, 17:12: Nivel 3, columna B14.", "ayer, 9:00: Menú del café.")


@pytest.mark.parametrize("changes", [
    {"question": " "}, {"memories": []}, {"memories": RECUERDOS * MAX_MEMORIES},
    {"memories": [{"when": "hoy", "text": "a" * 301}]}, {"photo": "x"},
])
async def test_preguntas_invalidas(changes):
    shoko = Conversacion()
    async with client(shoko) as http:
        response = await http.post(QUESTIONS_PATH, json={
            "question_id": str(uuid.uuid4()), "question": "¿Qué?", "memories": RECUERDOS, **changes})
    assert response.status_code == 422 and not shoko.calls


async def test_una_foto_tambien_puede_llevar_recuerdos():
    shoko = Conversacion("[2] Costaba 45 pesos, ayer. ¿Te leo el resto?")
    async with client(shoko) as http:
        reply = (await http.post(CAPTURES_PATH, json=body(
            mode="preguntar", question="¿Cuánto costaba el café?", memories=RECUERDOS,
            follow_up=True))).json()
    assert (reply["text"], reply["memory"], reply["follow_up"]) == (
        "Costaba 45 pesos, ayer.", 1, "¿Te leo el resto?")


@pytest.mark.parametrize(("text", "expected"), [
    ("[2] Ayer.", ("Ayer.", 1)), ("Ayer.", ("Ayer.", None)), ("[9] Ayer.", ("Ayer.", None)),
    ("[0] No lo vi.", ("No lo vi.", None)), ("[1]", ("[1]", None)),
])
def test_quitar_el_numero_del_recuerdo(text, expected):
    assert split_memory(text, 2) == expected


async def test_la_respuesta_lleva_el_animo():
    shoko = Conversacion()
    shoko.presence = aplicar_senal(
        shoko.presence, PresenceSignal.LOGRO, datetime.now(UTC))
    async with client(shoko) as http:
        response = await http.post(CAPTURES_PATH, json=body())
    assert response.json()["mood"] == {"mode": "entusiasmo", "level": 1}


@pytest.mark.parametrize("mode", ["describir", "leer"])
async def test_modos_sin_pregunta(mode):
    shoko = Conversacion()
    async with client(shoko) as http:
        await http.post(CAPTURES_PATH, json=body(mode=mode))
    assert shoko.calls[0][1] == PREGUNTAS[mode]


@pytest.mark.parametrize("header", [None, "", "Bearer", f"Bearer {TOKEN}x", TOKEN, "Bearer ñ"])
async def test_sin_la_clave_no_se_lee_el_cuerpo(header):
    shoko = Conversacion()
    leido = False

    async def chunks():
        nonlocal leido
        leido = True
        yield b"{}"

    async with client(shoko) as http:
        del http.headers["Authorization"]
        headers = {} if header is None else {"Authorization": header.encode("latin-1")}
        response = await http.post(CAPTURES_PATH, content=chunks(), headers=headers)
        health = await http.get(HEALTH_PATH, headers=headers)
    assert (response.status_code, health.status_code) == (401, 401)
    assert response.json()["text"]
    assert not leido and not shoko.calls


async def test_estado():
    async with client(Conversacion()) as http:
        assert (await http.get(HEALTH_PATH)).json() == {"status": "ok", "photos": True}
        for path in ("/docs", "/redoc", "/openapi.json"):
            assert (await http.get(path)).status_code == 404


@pytest.mark.parametrize("changes", [
    {"photo": "no es base64"},
    {"photo": base64.b64encode(b"\x89PNG\r\n\x1a\n").decode()},
    {"photo": ""},
    {"capture_id": "1"},
    {"mode": "borrar"},
    {"mode": "preguntar"},
    {"mode": "preguntar", "question": "   "},
    {"mode": "preguntar", "question": "a" * 1001},
    {"question": "sin el modo preguntar"},
    {"extra": 1},
])
async def test_peticiones_invalidas(changes):
    shoko = Conversacion()
    async with client(shoko) as http:
        response = await http.post(CAPTURES_PATH, json=body(**changes))
    assert response.status_code == 422
    assert response.json()["text"] and not shoko.calls


async def test_foto_demasiado_grande():
    shoko = Conversacion()
    grande = base64.b64encode(JPEG + b"x" * 10_000).decode()
    async with client(shoko, max_photo_bytes=10_000) as http:
        apenas = await http.post(CAPTURES_PATH, json=body(photo=grande))
        enorme = await http.post(CAPTURES_PATH, content=b"x" * 100_000)
    assert (apenas.status_code, enorme.status_code) == (413, 413)
    assert not shoko.calls


async def test_reintento_no_cobra_dos_veces():
    shoko = Conversacion(delay=0.02)
    sent = body()
    async with client(shoko) as http:
        juntas = await asyncio.gather(*[http.post(CAPTURES_PATH, json=sent) for _ in range(3)])
        despues = await http.post(CAPTURES_PATH, json=sent)
        otra_foto = await http.post(CAPTURES_PATH, json={**sent, "mode": "leer"})
    assert {r.json()["text"] for r in [*juntas, despues]} == {"Es una taza."}
    assert len(shoko.calls) == 1
    assert otra_foto.status_code == 409


async def test_un_fallo_se_puede_reintentar():
    shoko = Conversacion(LLMConnectionError("detalle privado"), "Ahora sí.")
    sent = body()
    async with client(shoko) as http:
        primero = await http.post(CAPTURES_PATH, json=sent)
        segundo = await http.post(CAPTURES_PATH, json=sent)
    assert primero.status_code == 502 and "privado" not in primero.text
    assert segundo.json()["text"] == "Ahora sí."


@pytest.mark.parametrize(("error", "status"), [
    (BudgetExceededError("x"), 503),
    (PhotoUnavailableError("x"), 503),
    (LLMTimeoutError("x"), 504),
    (RuntimeError("SECRETO"), 500),
])
async def test_errores_hablados_y_logs_sin_contenido(error, status, caplog):
    caplog.set_level(logging.DEBUG)
    sent = body(mode="preguntar", question="PREGUNTA-PRIVADA")
    async with client(Conversacion(error)) as http:
        response = await http.post(CAPTURES_PATH, json=sent)
    assert response.status_code == status and response.json()["text"]
    propios = "".join(r.getMessage() for r in caplog.records if r.name.startswith("asuna"))
    assert type(error).__name__ in propios
    for privado in ("SECRETO", "PREGUNTA-PRIVADA", sent["photo"], TOKEN):
        assert privado not in propios and privado not in response.text


@pytest.mark.parametrize(("error", "code", "text"), [
    (BudgetExceededError("x", period="dia"), "presupuesto", limit_notices.DAY_SPENT),
    (BudgetExceededError("x", period="mes"), "presupuesto", limit_notices.MONTH_SPENT),
    (LLMSpendLimitError("x"), "presupuesto", limit_notices.ACCOUNT_SPENT),
    (BudgetUnavailableError("x"), "contabilidad", limit_notices.UNTRACKED),
])
async def test_al_llegar_al_tope_dice_por_que(error, code, text):
    async with client(Conversacion(error)) as http:
        response = await http.post(CAPTURES_PATH, json=body())
    assert response.status_code == 503
    assert response.json() == {"status": code, "text": text}


async def test_avisa_que_se_acerca_al_tope_antes_de_la_pregunta():
    class Budget:
        due = True

        def take_warning(self):
            due, self.due = self.due, False
            return due

    dicho = "Es un menú. ¿Te leo los precios?"
    async with client(Conversacion(dicho, dicho), Budget()) as http:
        first = (await http.post(CAPTURES_PATH, json=body(follow_up=True))).json()
        again = (await http.post(CAPTURES_PATH, json=body(follow_up=True))).json()
    assert first["text"] == f"Es un menú. {limit_notices.ALMOST_SPENT}"
    assert first["follow_up"] == "¿Te leo los precios?"
    assert again["text"] == "Es un menú."


async def test_si_el_telefono_se_va_la_respuesta_queda_lista():
    ledger, calls = CaptureLedger(), 0

    async def work():
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.03)
        return "lista"

    key = uuid.uuid4()
    request = asyncio.create_task(ledger.run(key, b"d", work))
    await asyncio.sleep(0)
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request
    assert await ledger.run(key, b"d", work) == "lista"
    assert calls == 1


async def test_el_registro_tiene_tope_y_se_cierra():
    ledger = CaptureLedger(limit=3)

    async def work():
        return "ok"

    for _ in range(10):
        await ledger.run(uuid.uuid4(), b"d", work)
    assert len(ledger._entries) <= 3
    pendiente = asyncio.create_task(ledger.run(uuid.uuid4(), b"d", lambda: asyncio.sleep(60)))
    await asyncio.sleep(0)
    await ledger.close()
    with pytest.raises(asyncio.CancelledError):
        await pendiente


def test_la_clave_debe_ser_fuerte_y_no_se_filtra():
    for debil in ("corta", "con espacios " * 5, "ñ" * 40):
        with pytest.raises(ValidationError) as caught:
            GlassesSettings(token=SecretStr(debil))
        assert debil not in str(caught.value)
    assert GlassesSettings(token=SecretStr("")).token is None
    assert TOKEN not in repr(GlassesSettings(token=SecretStr(TOKEN)))
    with pytest.raises(ValueError):
        create_glasses_app(Conversacion(), GlassesSettings())


def test_el_comando_token_imprime_una_clave_valida(capsys):
    assert main(["glasses", "token"]) == 0
    first = capsys.readouterr().out.strip()
    assert GlassesSettings(token=SecretStr(first)).token is not None
    main(["glasses", "token"])
    assert capsys.readouterr().out.strip() != first
