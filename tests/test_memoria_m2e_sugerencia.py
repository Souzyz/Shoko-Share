"""M2-E e · la sugerencia de relación, de extremo a extremo.

Servicios reales, SQLite desechable, datos ficticios y proveedor capturador
con guion. Todo esto es **aceptación de funcionalidad nueva**: en el padre no
existe la herramienta ni la ruta.

Lo que estas pruebas acreditan es **seguridad del producto**: una salida
inválida, ajena o maliciosa no produce un enlace, y una válida sigue
exigiendo el «sí» del usuario. **No** demuestran que el 4B elija relaciones
pertinentes; eso es una medición aparte, con el modelo real.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from test_memoria_m2c_aceptacion import Arnes
from test_memoria_m2d_conversacion import conversacion, decir, estado, par_activo

from asuna.core.memory.models import MemoryActionKind, ProvenanceKind
from asuna.llm.models import LLMResponse, ToolCallRequest, UsageMetadata

A = "duermo mal desde que cambie de turno"
B = "a media tarde me cuesta concentrarme"
PREGUNTA = "hoy volvi a quedarme sin energia a media tarde y duermo fatal"


def respuesta(texto: str, *llamadas: ToolCallRequest) -> LLMResponse:
    return LLMResponse(
        text=texto, provider="fake", usage=UsageMetadata(), latency_ms=1,
        complete=True, tool_calls=tuple(llamadas))


def sugerir(a: str, b: str) -> ToolCallRequest:
    return ToolCallRequest(tool_name="suggest_link", params={"a_id": a, "b_id": b})


async def par(h: Arnes) -> tuple[str, str]:
    return await h.recuerdo(A, minutos=2), await h.recuerdo(B, minutos=1)


async def carga(h: Arnes, link_id: str):  # noqa: ANN201
    fila = await h.db.fetch_one(
        "SELECT id, owner_id, status, endpoint_low, endpoint_high, payload_ciphertext"
        " FROM memory_links WHERE id = ?", (link_id,))
    return h.enlaces.open_payload(fila)


class TestSugerenciaValida:
    async def test_se_propone_como_posibilidad_y_solo_el_si_activa(
        self, tmp_path: Path
    ) -> None:
        async with Arnes(tmp_path) as h:
            a, b = await par(h)
            conv, provider = conversacion(
                h, tmp_path, sugerir_enlaces=True,
                guion=[respuesta("Suena duro.", sugerir(a, b))])
            r = await decir(conv, h, PREGUNTA)

            assert "Se me ocurre que estos dos podrían ir juntos" in r.text
            assert "descubr" not in r.text.lower()      # posibilidad, no hallazgo
            assert f"• «{A}»" in r.text and f"• «{B}»" in r.text
            assert r.text.rstrip().endswith("¿Los relaciono? (sí / no)")
            # Sugerir NO activa ni emite evidencia de ejecución.
            assert r.memory_evidence == () and r.historical_memory_evidence == ()
            assert await estado(h) == (0, 1, 1, 1)

            r2 = await decir(conv, h, "sí")
            assert [e.action_kind for e in r2.memory_evidence] == [
                MemoryActionKind.LINK_SAVED]
            assert await par_activo(h) == ({a, b}, (1, 1))
            # La procedencia dice quién INICIÓ la relación.
            assert (await carga(h, r2.memory_evidence[0].action_id)).provenance_kind is (
                ProvenanceKind.LLM_SUGGESTED)

    async def test_la_vista_previa_no_se_persiste_en_claro(self, tmp_path: Path) -> None:
        from asuna.core.session import SessionService
        from asuna.storage.repos.session_state import SessionStateRepo

        async with Arnes(tmp_path) as h:
            a, b = await par(h)
            conv, _ = conversacion(
                h, tmp_path, sugerir_enlaces=True,
                guion=[respuesta("Suena duro.", sugerir(a, b))])
            await decir(conv, h, PREGUNTA)
            snap = await SessionService(SessionStateRepo(h.db)).load("s1")
            guardado = "\n".join(t.content for t in snap.turns)
            assert A not in guardado and B not in guardado
            assert "[operación de memoria: propuesta sugerida mostrada]" in guardado

    async def test_rechazar_libera_y_no_guarda_nada(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b = await par(h)
            conv, _ = conversacion(
                h, tmp_path, sugerir_enlaces=True,
                guion=[respuesta("Suena duro.", sugerir(a, b))])
            await decir(conv, h, PREGUNTA)
            r = await decir(conv, h, "no")
            assert "no los relaciono" in r.text
            assert await estado(h) == (0, 0, 0, 1)


class TestReferenciasQueNoValen:
    @pytest.mark.parametrize("caso", [
        "inventada", "mismo", "no_incluida", "ajena", "privada",
    ])
    async def test_no_produce_propuesta(self, caso: str, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b = await par(h)
            otro = await h.recuerdo("mi coche es azul y lo compre en marzo")
            privado = await h.recuerdo(
                "un dato muy delicado sobre mi salud mental",
                sensitivity=__import__(
                    "asuna.core.memory.models", fromlist=["Sensitivity"]
                ).Sensitivity.PRIVATE)
            ajeno = await h.recuerdo("un recuerdo de otra persona", owner="otra")
            pares = {
                "inventada": (a, "0" * 32),
                "mismo": (a, a),
                "no_incluida": (a, otro),     # existe, pero no entra por la consulta
                "ajena": (a, ajeno),
                "privada": (a, privado),      # la puerta no lo deja entrar
            }
            x, y = pares[caso]
            conv, provider = conversacion(
                h, tmp_path, sugerir_enlaces=True,
                guion=[respuesta("Suena duro.", sugerir(x, y))])
            r = await decir(conv, h, PREGUNTA)
            assert r.text == "Suena duro."
            assert await estado(h) == (0, 0, 0, 0)   # ni propuesta ni evento


class TestCambiosDuranteElRecorrido:
    async def test_un_extremo_corregido_durante_la_inferencia(
        self, tmp_path: Path
    ) -> None:
        """La corrección ocurre mientras el proveedor responde: la sugerencia
        llega con la revisión que entró al contexto y ya no vale."""
        async with Arnes(tmp_path) as h:
            a, b = await par(h)
            conv, provider = conversacion(
                h, tmp_path, sugerir_enlaces=True,
                guion=[respuesta("Suena duro.", sugerir(a, b))])
            original = conv._gateway.complete
            hecho = {"n": 0}

            async def responder(*args: object, **kw: object):  # noqa: ANN202
                r = await original(*args, **kw)
                if not hecho["n"]:
                    hecho["n"] += 1
                    await h.corregir(a, "duermo mal desde que cambie al turno de noche")
                return r

            conv._gateway.complete = responder
            try:
                r = await decir(conv, h, PREGUNTA)
            finally:
                conv._gateway.complete = original
            assert hecho["n"] == 1
            assert r.text == "Suena duro."
            # Ni propuesta ni evento por la sugerencia; y nada se sustituye.
            assert (await estado(h))[1] == 0
            assert await h.db.fetch_one("SELECT 1 FROM memory_links") is None

    async def test_un_extremo_olvidado_durante_la_inferencia(
        self, tmp_path: Path
    ) -> None:
        async with Arnes(tmp_path) as h:
            a, b = await par(h)
            conv, _ = conversacion(
                h, tmp_path, sugerir_enlaces=True,
                guion=[respuesta("Suena duro.", sugerir(a, b))])
            original = conv._gateway.complete
            hecho = {"n": 0}

            async def responder(*args: object, **kw: object):  # noqa: ANN202
                r = await original(*args, **kw)
                if not hecho["n"]:
                    hecho["n"] += 1
                    await h.memorias.forget_by_id(b, session_id="otra")
                return r

            conv._gateway.complete = responder
            try:
                r = await decir(conv, h, PREGUNTA)
            finally:
                conv._gateway.complete = original
            assert hecho["n"] == 1 and r.text == "Suena duro."
            assert await h.db.fetch_one("SELECT 1 FROM memory_links") is None


class TestPrioridadYCuota:
    async def test_con_algo_pendiente_el_turno_no_llega_al_proveedor(
        self, tmp_path: Path
    ) -> None:
        async with Arnes(tmp_path) as h:
            await par(h)
            conv, provider = conversacion(
                h, tmp_path, sugerir_enlaces=True,
                guion=[respuesta("uno"), respuesta("dos")])
            await decir(conv, h, "Recuerda que me gusta el café de olla")
            llamadas = provider.call_count
            r = await decir(conv, h, "hola")   # con propuesta viva
            assert provider.call_count == llamadas   # ni una llamada más
            assert "¿Quieres que lo recuerde?" in r.text or "sí / no" in r.text

    async def test_el_limite_compartido_la_descarta_en_silencio(
        self, tmp_path: Path
    ) -> None:
        async with Arnes(tmp_path) as h:
            a, b = await par(h)
            from test_memoria_m2d2_conversacion import con_limite
            con_limite(h, 1)
            conv, _ = conversacion(
                h, tmp_path, sugerir_enlaces=True,
                guion=[respuesta("Suena duro.", sugerir(a, b))])
            # Se agota el cupo compartido con eventos del MISMO propietario.
            import sqlite3

            from asuna.storage.db import transaction
            from asuna.storage.repos.proposal_shown_events import insert_shown_event

            def work(conn: sqlite3.Connection) -> None:
                with transaction(conn):
                    for _ in range(3):
                        insert_shown_event(conn, "max", "otra", h.clock.m)
            await h.db.run(work)
            r = await decir(conv, h, PREGUNTA)
            assert r.text == "Suena duro."   # sin texto de límite
            assert (await estado(h))[1] == 0
