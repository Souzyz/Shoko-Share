"""La app del iPhone: platicar con Shoko y gobernar sus recuerdos, de punta a
punta con la composición real y un proveedor falso."""

from __future__ import annotations

import base64
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx
import pytest
from cryptography.fernet import Fernet

from asuna.app import build_app
from asuna.config.settings import AsunaSettings
from asuna.core.dates import in_words
from asuna.core.memory.models import MemoryClass
from asuna.core.phone import tidy_card
from asuna.interfaces.api.glasses import CAPTURES_PATH, HEALTH_PATH, create_glasses_app
from asuna.interfaces.api.shoko import (
    CORRECT_PATH, FORGET_PATH, MEMORIES_PATH, MESSAGES_PATH, PROPOSALS_PATH, SHOW_PATH,
    add_shoko_routes, split_proposal,
)
from asuna.interfaces.presentation.facade import PresentationFacade
from asuna.llm.models import LLMResponse, ToolCallRequest, UsageMetadata
from asuna.llm.providers.base import LLMConnectionError
from asuna.llm.providers.fake import FakeProvider
from asuna.security.secrets import MasterKey
from test_conversation import persona_dir  # noqa: F401
from test_presentation_facade import save

TOKEN = "k" * 43
MERIDA = ZoneInfo("America/Merida")


class Telefono:
    """Lo que hace la app, con nombres cortos."""

    def __init__(self, http: httpx.AsyncClient, app, provider: FakeProvider, door) -> None:
        self.http, self.app, self.provider, self.door = http, app, provider, door

    async def dice(self, text: str, **extra) -> dict:
        response = await self.http.post(
            MESSAGES_PATH, json={"message_id": str(uuid.uuid4()), "text": text, **extra})
        assert response.status_code == 200, response.text
        return response.json()

    async def decide(self, card: dict, accept: bool = True) -> httpx.Response:
        return await self.http.post(PROPOSALS_PATH, json={
            "id": card["id"], "version": card["version"], "accept": accept})

    async def recuerdos(self) -> list[dict]:
        return (await self.http.get(MEMORIES_PATH)).json()["memories"]


@pytest.fixture
def telefono(tmp_path, persona_dir):  # noqa: F811
    @asynccontextmanager
    async def abrir(*script, key: bool = True, **llm):
        provider = FakeProvider(script=list(script) or None, capture_requests=True)
        settings = AsunaSettings(
            _env_file=None, llm={"provider": "fake", **llm},
            paths={"data_dir": tmp_path / "data", "persona_dir": persona_dir},
            memory_functional={"semantic_enabled": False}, glasses={"token": TOKEN})
        app = await build_app(
            settings, provider=provider, for_phone=True,
            master_key=MasterKey(Fernet.generate_key()) if key else None)
        service = create_glasses_app(app.conversation, settings.glasses)
        add_shoko_routes(
            service, app.conversation, PresentationFacade.from_app(app),
            settings.glasses.session_id, memories=app.memory_service is not None, zone=MERIDA)
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=service), base_url="http://shoko",
                headers={"Authorization": f"Bearer {TOKEN}"},
            ) as http:
                yield Telefono(http, app, provider, service.state.door)
        finally:
            await app.close()
    return abrir


async def test_la_platica_sigue_y_comparte_hilo_con_las_gafas(telefono):
    async with telefono("Hola a ti.", "Era una monstera.") as t:
        assert (await t.dice("hola"))["text"] == "Hola a ti."
        reply = await t.dice("¿y la planta?")
        assert reply["status"] == "ok" and reply["mood"] == {"mode": "calma", "level": 0}
        assert "proposal" not in reply
        enviados = [m.content for m in t.provider.captured_requests[-1].messages]
        assert "hola" in enviados and "Hola a ti." in enviados
        assert t.app.settings.glasses.session_id == "gafas"


async def test_lo_dificil_va_con_un_modelo_mejor_y_lo_que_sigue_tambien(telefono):
    async with telefono(model="chico", hard_model="mediano", best_model="grande") as t:
        for text in ("hola", "Resuelve 2x + 3 = 11", "¿y por qué?", "¿estás segura?", "gracias"):
            await t.dice(text)
        assert [r.model for r in t.provider.captured_requests] == ["chico", "mediano", "mediano", "grande", "chico"]


async def test_solo_en_voz_se_pide_una_respuesta_corta(telefono):
    async with telefono("Uno.", "Dos.") as t:
        await t.dice("hola")
        await t.dice("hola", spoken=True)
        assert ["EN VOZ ALTA" in r.system for r in t.provider.captured_requests] == [False, True]


async def test_con_alguien_mas_se_pide_no_decir_nada_privado(telefono):
    async with telefono() as t:
        await t.dice("hola", spoken=True)
        await t.dice("hola", spoken=True, company=True)
        assert ["HAY ALGUIEN MÁS" in r.system for r in t.provider.captured_requests] == [False, True]


async def test_lo_que_no_entendio_el_farol_se_lo_aclara(telefono):
    oyo = "El otro oído del farol entendió: «paga la luz a las dies»"
    async with telefono("farol: apaga la luz a las 22:00", "farol: recuérdame sacar la basura mañana a las 8:00", "Hi.") as t:
        reply = await t.dice("va para la luz a las diez", spoken=True, lantern=oyo)
        assert reply["text"] == "farol: apaga la luz a las 22:00" and "fixed" not in reply
        # El servidor no pone recordatorios, pero el farol sí: tampoco los contesta con una frase fija.
        reply = await t.dice("recuérdame lo de la basura mañana a las 8", spoken=True, lantern="")
        assert reply["text"].startswith("farol: recuérdame")
        await t.dice("hola", spoken=True)
        assert ["TU FAROL" in r.system for r in t.provider.captured_requests] == [True, True, False]
        assert [oyo in " ".join(m.content for m in r.messages) for r in t.provider.captured_requests] == [True, False, False]


async def test_lo_que_se_le_ordeno_al_farol_no_llega_a_los_demas(telefono):
    async with telefono("Hola a ti.", "farol: apaga la luz a las 22:00", "Va.", "Va.") as t:
        await t.dice("hola")
        await t.dice("paga la lus a las dies", spoken=True, lantern="")
        await t.dice("¿qué cuentas?")
        await t.dice("mejor a las once", spoken=True, lantern="")
        iphone, farol = ([m.content for m in r.messages] for r in t.provider.captured_requests[-2:])
        assert "Hola a ti." in iphone and "¿qué cuentas?" in iphone
        assert not any("farol:" in m or "paga la lus" in m for m in iphone)
        # El farol sí sabe qué pidió: «mejor a las once» habla de eso.
        assert "paga la lus a las dies" in farol and "farol: apaga la luz a las 22:00" in farol


async def test_lo_que_no_entendio_la_app_vuelve_en_una_ficha(telefono):
    apunto = "Lo último que apuntó: «Ir a cenar»."
    ficha = '{"wish":"remind","what":"comprar la leche","when":"hoy a las 6"}'
    # Con saltos de línea y comillas de código: así la revisión la tomaría por un programa.
    async with telefono(f"Sure!\n```\nficha: {ficha.replace(',', ',' + chr(10) + '  ')}\n```", f"ficha: {ficha}", "Hi.") as t:
        reply = await t.dice("oye fíjate que la leche, pues ya sabes, hoy tipo a las 6", app=apunto)
        assert reply["text"] == f"ficha: {ficha}" and "fixed" not in reply
        # El servidor no pone recordatorios, pero la app sí: tampoco los contesta con una frase fija.
        reply = await t.dice("recuérdame lo de la leche, tipo a las 6", app="")
        assert reply["text"] == f"ficha: {ficha}"
        await t.dice("hola")
        assert ["SU APP" in r.system for r in t.provider.captured_requests] == [True, True, False]
        assert [apunto in " ".join(m.content for m in r.messages) for r in t.provider.captured_requests] == [True, False, False]


async def test_las_fichas_solo_las_ve_la_app(telefono):
    ficha = 'ficha: {"wish":"remind","what":"comprar la leche"}'
    async with telefono("Hola a ti.", ficha, "farol: apaga la luz a las 22:00", "Va.", "Va.", "Va.") as t:
        await t.dice("hola")
        await t.dice("la leche, ya sabes", app="")
        await t.dice("paga la lus a las dies", spoken=True, lantern="")
        for extra in ({}, {"app": ""}, {"lantern": ""}):
            await t.dice("¿qué cuentas?", **extra)
        gafas, app, farol = ([m.content for m in r.messages] for r in t.provider.captured_requests[-3:])
        assert ["la leche, ya sabes" in seen for seen in (gafas, app, farol)] == [False, True, False]
        assert ["paga la lus a las dies" in seen for seen in (gafas, app, farol)] == [False, False, True]
        assert all("Hola a ti." in seen for seen in (gafas, app, farol))


@pytest.mark.parametrize("text, tidy", [
    ("Hi there.", "Hi there."), (None, None),
    ("Mi ficha: la tengo en la mesa.", "Mi ficha: la tengo en la mesa."),
    ('**ficha:** {"wish":"undo"}', 'ficha: {"wish":"undo"}'),
    ('ficha: {"wish":"undo"} ¡Listo!', 'ficha: {"wish":"undo"}'),
    ('ficha: {"wish":"rem', "ficha: {}"),
])
def test_de_una_ficha_solo_sale_la_ficha(text, tidy):
    assert tidy_card(text) == tidy


async def test_sin_el_farol_un_recordatorio_se_contesta_sin_modelo(telefono):
    async with telefono() as t:
        assert (await t.dice("recuérdame sacar la basura mañana a las 8", spoken=True))["fixed"] is True
        assert t.provider.call_count == 0


async def test_lo_que_contesta_sin_modelo_va_marcado(telefono):
    async with telefono() as t:
        assert "fixed" not in await t.dice("¿Qué es la entropía?")
        assert (await t.dice("Recuerda que mi casillero es el 204"))["fixed"] is True
        assert (await t.dice("sí"))["fixed"] is True


async def test_lo_que_pide_max_no_gasta_el_limite_de_shoko(telefono):
    async with telefono() as t:
        for n in range(5):
            assert "proposal" in await t.dice(f"Recuerda que el código {n} del edificio es azul")
            assert (await t.dice("sí, guárdalo"))["text"] == "Listo, ya lo recuerdo."
        assert len(await t.recuerdos()) == 5


async def test_un_si_sin_nada_pendiente_no_dice_que_guardo(telefono):
    async with telefono() as t:
        nada = "No tengo nada pendiente por guardar. Dime «recuerda que…» y lo que quieras."
        assert (await t.dice("Sí, guárdalo"))["text"] == nada
        await t.dice("Recuerda que mi casillero es el 204")
        assert (await t.dice("Sí, guárdalo"))["text"] == "Listo, ya lo recuerdo."
        # Repetir el sí se contesta igual; pero si después se rechazó otra cosa, ya no es de la de antes.
        assert (await t.dice("Sí, guárdalo"))["text"] == "Listo, ya lo recuerdo."
        assert "Ya recuerdo algo igual" in (await t.dice("Recuerda que mi casillero es el 204"))["text"]
        assert (await t.dice("Sí, guárdalo"))["text"] == nada
        assert t.provider.call_count == 0 and len(await t.recuerdos()) == 1


async def test_sabe_que_hora_es_y_de_cuando_es_cada_mensaje(telefono):
    async with telefono() as t:
        ahora = datetime.now(timezone.utc)
        await t.app.session.append_exchange(
            "gafas", "mañana tengo examen", "Suerte.", at=ahora - timedelta(days=1))
        await t.dice("¿y entonces?")
        await t.dice("¿a qué hora?")
        antes, despues = (r.messages[0].content for r in t.provider.captured_requests)
        aqui = ahora.astimezone(MERIDA)
        assert f"Ahora es {in_words(aqui)} de {aqui.year}, {aqui:%H:}" in antes
        assert f"El mensaje anterior es del {in_words(aqui - timedelta(days=1))}." in antes
        assert "solo los últimos 2 son de hoy" in despues


async def test_sabe_su_semana_pero_no_la_manda_si_hay_alguien_mas(telefono):
    async def semana():
        return "Viernes 8 de enero\n- 09:00 a 11:00, Física, salón 204."

    async with telefono() as t:
        t.door.week = semana
        await t.dice("¿me da tiempo de un café?")
        await t.dice("¿y ahora?", company=True)
        con, sin = (" ".join(m.content for m in r.messages) for r in t.provider.captured_requests)
        assert "Física, salón 204" in con and "Física" not in sin
        assert "Ahora es" in con and "Ahora es" in sin
        datos = next(m for m in t.provider.captured_requests[0].messages if "Física" in m.content)
        assert datos.content.startswith("<datos_de_referencia>"), "son datos, no instrucciones"


async def test_si_su_semana_falla_se_puede_platicar(telefono):
    async def rota():
        raise RuntimeError("no se pudo abrir")

    async with telefono("Hola.") as t:
        t.door.week = rota
        assert (await t.dice("hola"))["text"] == "Hola."


async def test_reintentar_no_vuelve_a_preguntar(telefono):
    async with telefono("Una sola vez.") as t:
        mensaje = {"message_id": str(uuid.uuid4()), "text": "hola"}
        primera = await t.http.post(MESSAGES_PATH, json=mensaje)
        assert (await t.http.post(MESSAGES_PATH, json=mensaje)).json() == primera.json()
        # Al reintentar, lo último que apuntó la app ya puede ser otra cosa.
        assert (await t.http.post(MESSAGES_PATH, json={**mensaje, "app": "Apuntó otra cosa."})).json() == primera.json()
        assert t.provider.call_count == 1
        otra = await t.http.post(MESSAGES_PATH, json={**mensaje, "text": "otra"})
        assert otra.status_code == 409


async def test_un_fallo_se_puede_reintentar(telefono):
    async with telefono(LLMConnectionError("x"), "Dime.") as t:
        mensaje = {"message_id": str(uuid.uuid4()), "text": "hola"}
        fallo = await t.http.post(MESSAGES_PATH, json=mensaje)
        assert fallo.status_code == 502 and fallo.json()["text"]
        assert (await t.http.post(MESSAGES_PATH, json=mensaje)).json()["text"] == "Dime."


async def test_guardar_un_recuerdo_desde_la_tarjeta(telefono):
    async with telefono() as t:
        reply = await t.dice("recuerda que me gusta el té sin azúcar")
        card = reply["proposal"]
        assert "té sin azúcar" in card["text"] and card["kind"] == "create"
        assert reply["text"] == "", "la tarjeta ya lo dice"
        assert await t.recuerdos() == [], "sin el sí no se guarda nada"
        assert (await t.decide(card)).json()["status"] == "ok"
        assert (await t.decide(card)).json()["status"] == "ok", "un reintento no falla"
        [guardado] = await t.recuerdos()
        assert guardado["text"] == card["text"] and guardado["class"] == "preference"


async def test_ahora_no(telefono):
    async with telefono() as t:
        card = (await t.dice("recuerda que me gusta el té"))["proposal"]
        for _ in range(2):
            assert (await t.decide(card, accept=False)).status_code == 200
        assert await t.recuerdos() == []
        assert (await t.decide(card)).status_code == 409


async def test_contestar_en_voz_tambien_vale(telefono):
    async with telefono() as t:
        await t.dice("recuerda que me gusta el té")
        reply = await t.dice("sí")
        assert "proposal" not in reply and "recuerdo" in reply["text"]
        assert len(await t.recuerdos()) == 1


async def test_seguir_platicando_retira_la_propuesta_sin_repetirla(telefono):
    async with telefono("Está nublado.") as t:
        await t.dice("recuerda que me gusta el té")
        reply = await t.dice("¿cómo está el clima hoy?")
        assert reply["text"] == "Está nublado." and "proposal" not in reply
        # No contó como un no: se puede volver a proponer.
        assert "proposal" in await t.dice("recuerda que me gusta el té")


def con_sugerencia(text: str, contenido: str) -> LLMResponse:
    return LLMResponse(
        text=text, provider="fake", latency_ms=0,
        usage=UsageMetadata(input_tokens=0, output_tokens=0),
        tool_calls=(ToolCallRequest(tool_name="suggest_memory", params={"content": contenido}),))


async def test_lo_que_propone_shoko_va_en_la_tarjeta_y_se_puede_apagar(telefono):
    async with telefono(
        con_sugerencia("Qué rico.", "Me gusta el café de olla"), "Qué rico."
    ) as t:
        reply = await t.dice("me gusta el café de olla")
        assert reply["text"] == "Qué rico."
        assert reply["proposal"]["text"] == "Me gusta el café de olla"
        await t.decide(reply["proposal"], accept=False)
        await t.dice("me gusta el pan dulce", suggest_memory=False)
        declaradas = [[h.name for h in r.tools_declared] for r in t.provider.captured_requests]
        assert "suggest_memory" in declaradas[0] and "suggest_memory" not in declaradas[1]


async def test_corregir_y_olvidar(telefono):
    async with telefono() as t:
        await save(t.app.memory_service, "s", "me gusta el té", MemoryClass.PREFERENCE)
        [uno] = await t.recuerdos()
        ref = {"id": uno["id"], "version": uno["version"]}
        cambio = await t.http.post(CORRECT_PATH, json={**ref, "text": "me gusta el té verde"})
        assert cambio.json()["status"] == "ok"
        [dos] = await t.recuerdos()
        assert dos["text"] == "me gusta el té verde"
        viejo = await t.http.post(CORRECT_PATH, json={**ref, "text": "otra cosa"})
        assert viejo.status_code in (404, 409) and viejo.json()["text"]
        ref = {"id": dos["id"], "version": dos["version"]}
        for _ in range(2):
            assert (await t.http.post(FORGET_PATH, json=ref)).status_code == 200
        assert await t.recuerdos() == []


async def test_corregir_no_gasta_las_propuestas_de_shoko(telefono):
    async with telefono() as t:
        await save(t.app.memory_service, "s", "me gusta el té", MemoryClass.PREFERENCE)
        for texto in ("me gusta el té verde", "me gusta el té negro", "me gusta el té blanco"):
            [actual] = await t.recuerdos()
            cambio = await t.http.post(CORRECT_PATH, json={
                "id": actual["id"], "version": actual["version"], "text": texto})
            assert cambio.status_code == 200, cambio.text
        assert "proposal" in await t.dice("recuerda que juego ajedrez")


async def test_lo_privado_va_velado_hasta_pedirlo(telefono):
    async with telefono() as t:
        largo = "me gusta " + "el té " * 30
        await save(t.app.memory_service, "s", largo.strip(), MemoryClass.PREFERENCE)
        await save(t.app.memory_service, "s", "tomo medicina para la presión",
                   MemoryClass.LIFE_CONTEXT)
        lista = await t.recuerdos()
        assert {r["text"] for r in lista} == {largo.strip(), None}
        [privado] = [r for r in lista if r["text"] is None]
        ref = {"id": privado["id"], "version": privado["version"]}
        visto = (await t.http.post(SHOW_PATH, json=ref)).json()
        if visto["status"] == "confirmar":
            visto = (await t.http.post(SHOW_PATH, json={**ref, "sure": True})).json()
        assert visto == {"status": "ok", "text": "tomo medicina para la presión"}


async def test_un_dato_muy_personal_pide_dos_veces(telefono):
    async with telefono() as t:
        card = (await t.dice("recuerda que tomo medicina para la presión"))["proposal"]
        assert card["sensitive"] and not card["last_step"]
        primera = (await t.decide(card)).json()
        assert primera["status"] == "confirmar" and primera["proposal"]["last_step"]
        assert await t.recuerdos() == []
        assert (await t.decide(primera["proposal"])).json()["status"] == "ok"
        [guardado] = await t.recuerdos()
        ref = {"id": guardado["id"], "version": guardado["version"],
               "text": "tomo medicina para dormir"}
        assert (await t.http.post(CORRECT_PATH, json=ref)).json()["status"] == "confirmar"
        assert (await t.http.post(CORRECT_PATH, json={**ref, "sure": True})).json()["status"] == "ok"


async def test_pedir_un_aviso_dice_la_verdad(telefono):
    async with telefono() as t:
        reply = await t.dice("recuérdame comprar leche mañana a las 9")
        assert "no quedó guardado" in reply["text"] and "proposal" not in reply
        assert t.provider.call_count == 0


async def test_sin_clave_maestra_el_chat_sigue(telefono):
    async with telefono("Aquí estoy.", key=False) as t:
        estado = (await t.http.get(HEALTH_PATH)).json()
        assert estado["chat"] and not estado["memories"]
        assert (await t.dice("hola"))["text"] == "Aquí estoy."
        assert (await t.http.get(MEMORIES_PATH)).status_code == 503


@pytest.mark.parametrize("path", [
    MESSAGES_PATH, PROPOSALS_PATH, SHOW_PATH, CORRECT_PATH, FORGET_PATH])
async def test_sin_clave_o_mal_formado(telefono, path):
    async with telefono() as t:
        assert (await t.http.post(path, json={}, headers={
            "Authorization": "Bearer x"})).status_code == 401
        malo = await t.http.post(path, json={"text": "PRIVADO"})
        assert malo.status_code == 422 and "PRIVADO" not in malo.text


async def test_una_foto_de_las_gafas_se_sigue_platicando(telefono):
    async with telefono("Es una monstera.", "Agua cada semana.") as t:
        foto = base64.b64encode(b"\xff\xd8\xff\xe0" + b"x" * 200).decode()
        await t.http.post(CAPTURES_PATH, json={"capture_id": str(uuid.uuid4()), "photo": foto})
        await t.dice("¿cuánta agua necesita?")
        assert "Es una monstera." in [
            m.content for m in t.provider.captured_requests[-1].messages]


def test_quitar_la_vista_previa():
    assert split_proposal("Hola.\n\nOperación: x\nContenido: y\n(sí)",
                          ("Operación: x", "Contenido: y")) == "Hola."
    assert split_proposal("Hola.", ("Operación: x",)) == "Hola."
    assert split_proposal("Hola.", ()) == "Hola."
