"""M2-D2 e · aclaración conversacional ligada a la sesión, de extremo a extremo.

Servicios reales, SQLite desechable, datos ficticios y `FakeProvider`. el usuario
pide relacionar con una referencia ambigua, ve la lista numerada y responde
«la segunda» o «la de guitarra» sin repetir la orden. Elegir NO crea el
enlace ni emite evidencia: después se muestran los dos recuerdos y se pide
el «sí» de siempre.

Este archivo solo importa nombres que ya existían en el padre, para poder
ejecutarlo allí: `TestControles` pasa en los dos árboles (conducta que no debe
cambiar); el resto es funcionalidad NUEVA y falla en el padre por conducta
(allí la ambigüedad no guarda nada y «la segunda» va al modelo), no por una
importación. `TestLimiteHeredado` fija un límite que esta fase NO corrige.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from datetime import timedelta
from pathlib import Path

import pytest

from test_memoria_m2c_aceptacion import DIGEST, Arnes
from test_memoria_m2d_conversacion import (
    PREGUNTA,
    contar,
    conversacion,
    decir,
    estado,
    par_activo,
    recordatorios,
)

from asuna.core.memory.capability import (
    _CLAR_AMBIGUOUS,
    _CLAR_CANCELLED,
    _CLAR_CHANGED,
    _CLAR_GONE,
    _CLAR_SIDE,
)
from asuna.core.memory.links import MemoryLinkService
from asuna.core.memory.models import CategoryGeneral, MemoryActionKind, Sensitivity
from asuna.core.session import SessionService
from asuna.storage.db import transaction
from asuna.storage.repos.memories import MemoriesRepo
from asuna.storage.repos.memory_links import MemoryLinksRepo
from asuna.storage.repos.proposal_reservations import ProposalReservationsRepo
from asuna.storage.repos.proposal_shown_events import insert_shown_event
from asuna.storage.repos.session_state import SessionStateRepo

GUITARRA = "clases de guitarra los martes"
INGLES = "clases de ingles los jueves"
HORARIO = "mi horario de trabajo es de nueve a seis"
GIMNASIO = "horario del gimnasio por la tarde"
ORDEN = "Relaciona lo de mis clases con mi horario de trabajo"
MARCA_MAX = "[operación de memoria: solicitud del usuario]"
MARCA = "[operación de memoria: interacción]"


async def tres(h: Arnes) -> tuple[str, str, str]:
    """El orden de la lista es el de `resolve` (coincidencias y recencia):
    marcas de tiempo distintas lo hacen determinista (guitarra, inglés)."""
    return (await h.recuerdo(GUITARRA, minutos=2), await h.recuerdo(INGLES, minutos=1),
            await h.recuerdo(HORARIO))


async def aclaracion(h: Arnes, sesion: str = "s1") -> tuple | None:
    fila = await h.db.fetch_one(
        "SELECT row_version, expires_at FROM memory_link_clarifications WHERE session_id = ?",
        (sesion,))
    return None if fila is None else tuple(fila)


async def mostradas(h: Arnes, n: int, sesion: str = "otra") -> None:
    def work(conn: sqlite3.Connection) -> None:
        with transaction(conn):
            for _ in range(n):
                insert_shown_event(conn, "max", sesion, h.clock.m)
    await h.db.run(work)


def con_limite(h: Arnes, maximo: int) -> None:
    h.enlaces = MemoryLinkService(
        MemoryLinksRepo(h.db), MemoriesRepo(h.db), ProposalReservationsRepo(h.db), h.crypto,
        DIGEST, owner_id="max", clock=h.clock, max_proposals_per_hour=maximo)


# ---------------------------------------------------------------------------
# Elegir por posición
# ---------------------------------------------------------------------------


class TestElegirPorPosicion:
    async def test_la_segunda_propone_y_solo_el_si_activa(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            _, ingles, horario = await tres(h)
            conv, provider = conversacion(h, tmp_path)
            r = await decir(conv, h, ORDEN)
            assert r.text.startswith("Tengo varios recuerdos que encajan con «mis clases»:")
            assert f"1. «{GUITARRA}»" in r.text and f"2. «{INGLES}»" in r.text
            assert "No elijo por ti" in r.text and PREGUNTA not in r.text
            assert r.memory_evidence == () and await estado(h) == (0, 0, 1, 0)
            r2 = await decir(conv, h, "la segunda")
            # Elegir no crea el enlace: la vista previa de siempre y la pregunta.
            assert r2.text.startswith("Te propongo relacionar estos dos recuerdos:")
            assert f"• «{INGLES}»" in r2.text and f"• «{HORARIO}»" in r2.text
            assert GUITARRA not in r2.text and r2.text.rstrip().endswith(PREGUNTA)
            assert r2.memory_evidence == () and await estado(h) == (0, 1, 1, 1)
            assert await aclaracion(h) is None
            r3 = await decir(conv, h, "sí")
            assert [e.action_kind for e in r3.memory_evidence] == [MemoryActionKind.LINK_SAVED]
            assert await par_activo(h) == ({ingles, horario}, (1, 1))
            assert provider.call_count == 0

    @pytest.mark.parametrize("respuesta", ["2", "la última", "no, la segunda", "La segunda, por favor."])
    async def test_otras_formas_de_la_misma_posicion(self, respuesta: str, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            _, ingles, horario = await tres(h)
            conv, _ = conversacion(h, tmp_path)
            await decir(conv, h, ORDEN)
            r = await decir(conv, h, respuesta)
            assert f"• «{INGLES}»" in r.text and r.text.rstrip().endswith(PREGUNTA)


# ---------------------------------------------------------------------------
# Elegir por palabra, solo entre los mostrados
# ---------------------------------------------------------------------------


class TestElegirPorPalabra:
    @pytest.mark.parametrize("respuesta", ["la de guitarra", "guitarra", "la que dice guitarra"])
    async def test_una_coincidencia_elige(self, respuesta: str, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            guitarra, _, horario = await tres(h)
            await h.recuerdo("guitarra electrica del vecino")  # no se mostró: no cuenta
            conv, _ = conversacion(h, tmp_path)
            await decir(conv, h, ORDEN)
            r = await decir(conv, h, respuesta)
            assert f"• «{GUITARRA}»" in r.text and "vecino" not in r.text
            await decir(conv, h, "sí")
            assert await par_activo(h) == ({guitarra, horario}, (1, 1))

    @pytest.mark.parametrize("respuesta, cabecera", [
        ("la de piano", "Ninguno de los que te mostré lleva «piano»."),
        ("la de clases", "Más de uno de los que te mostré lleva «clases»; dime el número."),
    ])
    async def test_cero_o_varias_no_cambian_nada(self, respuesta: str, cabecera: str, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            await tres(h)
            conv, provider = conversacion(h, tmp_path)
            await decir(conv, h, ORDEN)
            antes = await aclaracion(h)
            h.clock.m += timedelta(minutes=3)
            r = await decir(conv, h, respuesta)
            assert r.text.startswith(cabecera) and f"1. «{GUITARRA}»" in r.text
            assert await aclaracion(h) == antes  # misma versión, mismo vencimiento
            assert await estado(h) == (0, 0, 1, 0) and provider.call_count == 0

    @pytest.mark.parametrize("respuesta", ["elige", "Escoge.", "bien", "basta", "déjalo"])
    async def test_una_instruccion_suelta_no_se_busca(self, respuesta: str, tmp_path: Path) -> None:
        """Regresión de la revisión adversarial (bc54003): una delegación o una
        instrucción de una palabra que además aparece en un candidato mostrado
        se tomaba por referencia y elegía ese candidato."""
        async with Arnes(tmp_path) as h:
            await h.recuerdo("clases de guitarra elige bien basta dejalo escoge", minutos=2)
            await h.recuerdo(INGLES, minutos=1)
            await h.recuerdo(HORARIO)
            conv, provider = conversacion(h, tmp_path)
            await decir(conv, h, ORDEN)
            r = await decir(conv, h, respuesta)
            assert PREGUNTA not in r.text and r.memory_evidence == ()
            assert await estado(h) == (0, 0, 1, 0) and provider.call_count == 0

    async def test_lo_privado_nunca_se_lista_ni_se_elige(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            await tres(h)
            await h.recuerdo("clases de manejo cerca de mi casa en Reforma",
                             sensitivity=Sensitivity.PRIVATE, category=CategoryGeneral.UBICACION)
            conv, _ = conversacion(h, tmp_path)
            r = await decir(conv, h, ORDEN)
            assert "Reforma" not in r.text and "manejo" not in r.text and "3." not in r.text
            r2 = await decir(conv, h, "la de manejo")
            assert r2.text.startswith("Ninguno de los que te mostré lleva «manejo».")
            assert "Reforma" not in r2.text and await estado(h) == (0, 0, 1, 0)


# ---------------------------------------------------------------------------
# Dos lados ambiguos: primero A, después B, sin renovar
# ---------------------------------------------------------------------------


class TestDosLados:
    async def test_se_pregunta_cada_lado_y_luego_se_confirma(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            guitarra, _, _ = await tres(h)
            gimnasio = await h.recuerdo(GIMNASIO)
            conv, provider = conversacion(h, tmp_path)
            r = await decir(conv, h, "Relaciona lo de mis clases con lo de mi horario")
            assert f"1. «{GUITARRA}»" in r.text and GIMNASIO not in r.text
            assert "Después te pregunto por el segundo recuerdo." in r.text
            vence = (await aclaracion(h))[1]
            h.clock.m += timedelta(minutes=4)
            r2 = await decir(conv, h, "1")
            assert r2.text.startswith("Va. Ahora el segundo recuerdo:")
            assert f"«{HORARIO}»" in r2.text and f"«{GIMNASIO}»" in r2.text
            assert await aclaracion(h) == (1, vence)  # avanzó sin renovar
            assert await estado(h) == (0, 0, 1, 0) and r2.memory_evidence == ()
            r3 = await decir(conv, h, "la del gimnasio")
            assert f"• «{GUITARRA}»" in r3.text and f"• «{GIMNASIO}»" in r3.text
            await decir(conv, h, "sí")
            assert await par_activo(h) == ({guitarra, gimnasio}, (1, 1))
            assert provider.call_count == 0

    async def test_el_mismo_recuerdo_en_los_dos_lados(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            await h.recuerdo(GUITARRA, minutos=2)
            await h.recuerdo(INGLES, minutos=1)
            conv, _ = conversacion(h, tmp_path)
            r = await decir(conv, h, "Relaciona lo de mis clases con lo de guitarra")
            assert f"1. «{GUITARRA}»" in r.text and f"2. «{INGLES}»" in r.text  # sin eliminar
            r2 = await decir(conv, h, "la de guitarra")
            assert "se refieren al mismo recuerdo" in r2.text
            assert await estado(h) == (0, 0, 0, 0)


# ---------------------------------------------------------------------------
# Lo que no elige, no confirma y no cambia nada
# ---------------------------------------------------------------------------


class TestNoEligeNiConfirma:
    @pytest.mark.parametrize("respuesta, cabecera", [
        ("sí", "Todavía no hay nada que confirmar: primero dime cuál de la lista."),
        ("las dos", "Solo puedo tomar uno y no elijo por ti."),
        ("no la segunda", "No lo tomo como una elección clara, así que no elegí nada."),
        ("no, guitarra", "No lo tomo como una elección clara, así que no elegí nada."),
        ("sin guitarra", "No lo tomo como una elección clara, así que no elegí nada."),
        ("2 o 3", "No lo tomo como una elección clara, así que no elegí nada."),
        ("¿la segunda?", "No lo tomo como una elección clara, así que no elegí nada."),
        ("la tercera", "Elige un número entre 1 y 2."),
        ("hola", "Sigue pendiente elegir el primer recuerdo:"),
        ("clases de guitarra", "Sigue pendiente elegir el primer recuerdo:"),
    ])
    async def test_sin_cambios_ni_renovacion(self, respuesta: str, cabecera: str, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            await tres(h)
            conv, provider = conversacion(h, tmp_path)
            await decir(conv, h, ORDEN)
            antes = await aclaracion(h)
            h.clock.m += timedelta(minutes=2)
            r = await decir(conv, h, respuesta)
            assert r.text.startswith(cabecera) and f"2. «{INGLES}»" in r.text
            assert r.memory_evidence == () and provider.call_count == 0
            assert await aclaracion(h) == antes and await estado(h) == (0, 0, 1, 0)
            assert await contar(h, "SELECT COUNT(*) FROM memory_links") == 0


# ---------------------------------------------------------------------------
# Cancelar y sustituir
# ---------------------------------------------------------------------------


class TestCancelarYSustituir:
    @pytest.mark.parametrize("respuesta", ["cancela", "no", "mejor no", "ninguna"])
    async def test_cancelar_libera(self, respuesta: str, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            await tres(h)
            conv, provider = conversacion(h, tmp_path)
            await decir(conv, h, ORDEN)
            r = await decir(conv, h, respuesta)
            assert r.text == "Va, lo dejo así." and await estado(h) == (0, 0, 0, 0)
            assert await aclaracion(h) is None and provider.call_count == 0

    async def test_una_orden_nueva_sustituye(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            guitarra, _, horario = await tres(h)
            conv, _ = conversacion(h, tmp_path)
            await decir(conv, h, ORDEN)
            r = await decir(conv, h, "Relaciona lo de mis clases de guitarra con mi horario de trabajo")
            assert f"• «{GUITARRA}»" in r.text and r.text.rstrip().endswith(PREGUNTA)
            assert await aclaracion(h) is None and await estado(h) == (0, 1, 1, 1)
            await decir(conv, h, "sí")
            assert await par_activo(h) == ({guitarra, horario}, (1, 1))

    async def test_una_afirmacion_no_sustituye(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            await tres(h)
            conv, provider = conversacion(h, tmp_path)
            await decir(conv, h, ORDEN)
            antes = await aclaracion(h)
            r = await decir(conv, h, "Lo de mis clases de guitarra tiene que ver con mi horario de trabajo")
            assert f"1. «{GUITARRA}»" in r.text and provider.call_count == 0
            assert await aclaracion(h) == antes

    async def test_si_la_cancelacion_pierde_no_se_crea_la_nueva(self, tmp_path: Path) -> None:
        """Otro turno elige justo antes de que la sustitución cancele: la
        cancelación (id + versión) no toca nada y NO se sigue creando la
        orden nueva como si hubiera ganado."""
        async with Arnes(tmp_path) as h:
            await tres(h)
            await h.recuerdo(GIMNASIO)
            conv, _ = conversacion(h, tmp_path)
            await decir(conv, h, "Relaciona lo de mis clases con lo de mi horario")
            original = h.enlaces.cancel_clarification

            async def carrera(sesion, estado_leido):  # noqa: ANN001, ANN202
                await h.enlaces.choose_in_clarification(sesion, estado_leido, 1)  # gana el otro turno
                return await original(sesion, estado_leido)

            h.enlaces.cancel_clarification = carrera  # type: ignore[method-assign]
            r = await decir(conv, h, "Relaciona lo de mis clases de guitarra con lo del gimnasio")
            h.enlaces.cancel_clarification = original  # type: ignore[method-assign]
            assert r.text.startswith("Ya había tomado otra respuesta para esa lista.")
            assert "Sigue pendiente elegir el segundo recuerdo:" in r.text
            fila = await aclaracion(h)
            assert fila is not None and fila[0] == 1  # la del otro turno, intacta
            assert await estado(h) == (0, 0, 1, 0)  # ni propuesta ni otra aclaración


# ---------------------------------------------------------------------------
# Cambios entre mostrar y elegir
# ---------------------------------------------------------------------------


class TestCambiosEntreMostrarYElegir:
    async def test_candidato_corregido(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            _, ingles, _ = await tres(h)
            conv, _ = conversacion(h, tmp_path)
            await decir(conv, h, ORDEN)
            await h.corregir(ingles, "clases de ingles los viernes")
            r = await decir(conv, h, "la primera")  # el cambiado es el OTRO: la lista ya no es la vista
            assert r.text.startswith("Esos recuerdos cambiaron desde que te los mostré")
            # La corrección fue una propuesta de recuerdo (un evento mostrado
            # más): se comparan enlaces, propuestas y reservas.
            assert "viernes" not in r.text and (await estado(h))[:3] == (0, 0, 0)

    @pytest.mark.parametrize("modo", ["olvidado", "no_autorizado"])
    async def test_candidato_olvidado_o_no_autorizado_indistinguibles(self, modo: str, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            _, ingles, _ = await tres(h)
            conv, _ = conversacion(h, tmp_path)
            await decir(conv, h, ORDEN)
            if modo == "olvidado":
                await h.memorias.forget_by_id(ingles, session_id="otra-superficie")
            else:
                await h.db.execute("UPDATE memories SET sensitivity = 'private' WHERE id = ?", (ingles,))
            r = await decir(conv, h, "la segunda")
            assert r.text == (
                "Uno de esos recuerdos ya no está disponible; no elegí nada. Si quieres, "
                "pídemelo otra vez.")
            assert await estado(h) == (0, 0, 0, 0)

    async def test_el_lado_fijo_cambia_antes_de_proponer(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            _, _, horario = await tres(h)
            conv, _ = conversacion(h, tmp_path)
            await decir(conv, h, ORDEN)
            await h.corregir(horario, "mi horario de trabajo es de diez a siete")
            r = await decir(conv, h, "la segunda")
            assert r.text.startswith("Esos recuerdos cambiaron") and "diez a siete" not in r.text
            assert (await estado(h))[:3] == (0, 0, 0)

    async def test_al_volver_a_mostrar_no_se_revela_otra_version(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            guitarra, _, _ = await tres(h)
            conv, _ = conversacion(h, tmp_path)
            await decir(conv, h, ORDEN)
            await h.corregir(guitarra, "clases de guitarra los miercoles")
            r = await decir(conv, h, "hola")
            assert r.text.startswith("Esos recuerdos cambiaron") and "miercoles" not in r.text
            assert (await estado(h))[:3] == (0, 0, 0)


# ---------------------------------------------------------------------------
# Caducidad: limita la vigencia, no borra por sí sola
# ---------------------------------------------------------------------------


class TestCaducidad:
    async def test_vencida_no_captura_y_no_crea_nada(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            await tres(h)
            conv, provider = conversacion(h, tmp_path)
            await decir(conv, h, ORDEN)
            h.clock.m += timedelta(minutes=10)
            r = await decir(conv, h, "la segunda")
            assert r.llm_called and provider.call_count == 1 and r.memory_evidence == ()
            assert await contar(h, "SELECT COUNT(*) FROM memory_links") == 0
            # Sin más actividad de memoria, la fila vencida sigue: vencer no borra.
            assert await aclaracion(h) is not None

    async def test_vence_entre_mirar_y_atender(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            await tres(h)
            conv, provider = conversacion(h, tmp_path)
            await decir(conv, h, ORDEN)
            original = h.enlaces.has_clarification

            async def compuerta(sesion: str) -> bool:
                vigente = await original(sesion)
                h.clock.m += timedelta(minutes=11)
                return vigente

            h.enlaces.has_clarification = compuerta  # type: ignore[method-assign]
            r = await decir(conv, h, "la segunda")
            h.enlaces.has_clarification = original  # type: ignore[method-assign]
            assert r.text == "Esa lista caducó; no elegí nada. Si quieres, pídemelo otra vez."
            assert await aclaracion(h) is None and provider.call_count == 0

    async def test_vencida_y_propuesta_viva_el_si_va_a_la_propuesta(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            guitarra, _, horario = await tres(h)
            conv, _ = conversacion(h, tmp_path)
            await decir(conv, h, ORDEN)
            h.clock.m += timedelta(minutes=11)
            r = await decir(conv, h, "Relaciona lo de mis clases de guitarra con mi horario de trabajo")
            assert r.text.rstrip().endswith(PREGUNTA)
            assert await aclaracion(h) is not None  # la vencida sigue en la tabla
            r2 = await decir(conv, h, "sí")
            assert [e.action_kind for e in r2.memory_evidence] == [MemoryActionKind.LINK_SAVED]
            assert await par_activo(h) == ({guitarra, horario}, (1, 1))
            assert await aclaracion(h) is None  # se limpió al encontrarla


# ---------------------------------------------------------------------------
# Convivencia con selecciones y recordatorios
# ---------------------------------------------------------------------------


class TestConvivencia:
    async def test_con_aclaracion_viva_no_se_agenda_ni_se_selecciona(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            await tres(h)
            conv, provider = conversacion(h, tmp_path, recordatorios=recordatorios(h))
            await decir(conv, h, ORDEN)
            r = await decir(conv, h, "Recuérdame llamar a mi hermana mañana a las 8 de la mañana")
            assert f"2. «{INGLES}»" in r.text and r.tool_evidence == ()
            r2 = await decir(conv, h, "Olvida lo de clases")
            assert f"2. «{INGLES}»" in r2.text
            assert await contar(h, "SELECT COUNT(*) FROM memory_selections") == 0
            assert await contar(h, "SELECT COUNT(*) FROM pending_actions") == 0
            assert provider.call_count == 0

    async def test_un_recordatorio_pendiente_impide_la_aclaracion(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            await tres(h)
            conv, _ = conversacion(h, tmp_path, recordatorios=recordatorios(h))
            r = await decir(conv, h, "Recuérdame llamar a mi hermana mañana a las 8 de la mañana")
            assert "¿Confirmas?" in r.text
            await decir(conv, h, ORDEN)
            assert await aclaracion(h) is None
            r2 = await decir(conv, h, "sí")  # confirma el RECORDATORIO
            assert [e.action_kind.value for e in r2.tool_evidence] == ["reminder_created"]

    async def test_una_seleccion_pendiente_impide_la_aclaracion(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            await tres(h)
            conv, _ = conversacion(h, tmp_path)
            r = await decir(conv, h, "Olvida lo de clases")
            assert "¿Cuál quieres olvidar?" in r.text
            await decir(conv, h, ORDEN)
            assert await aclaracion(h) is None


# ---------------------------------------------------------------------------
# Límite de propuestas: consultivo al listar, autoritativo al proponer
# ---------------------------------------------------------------------------


class TestLimite:
    async def test_limite_agotado_no_lista(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            await tres(h)
            con_limite(h, 2)
            await mostradas(h, 2)
            conv, _ = conversacion(h, tmp_path)
            r = await decir(conv, h, ORDEN)
            assert "límite de propuestas por hora" in r.text and "1." not in r.text
            assert await aclaracion(h) is None and await estado(h) == (0, 0, 0, 2)

    async def test_limite_agotado_al_proponer_cancela(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            await tres(h)
            con_limite(h, 2)
            conv, _ = conversacion(h, tmp_path)
            await decir(conv, h, ORDEN)
            await mostradas(h, 2)  # otra superficie agotó el cupo mientras el usuario elegía
            r = await decir(conv, h, "la segunda")
            assert "límite de propuestas por hora" in r.text and r.memory_evidence == ()
            assert await aclaracion(h) is None and await estado(h) == (0, 0, 0, 2)


# ---------------------------------------------------------------------------
# Aislamiento, registro y ledger
# ---------------------------------------------------------------------------


class TestAislamientoYRegistro:
    async def test_otra_sesion_no_ve_la_aclaracion(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            await tres(h)
            conv, provider = conversacion(h, tmp_path)
            await decir(conv, h, ORDEN, sesion="s1")
            r = await decir(conv, h, "la segunda", sesion="s2")
            assert r.llm_called and provider.call_count == 1
            assert await aclaracion(h, "s1") is not None and await aclaracion(h, "s2") is None

    async def test_otro_propietario_no_la_ve(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            await tres(h)
            conv, _ = conversacion(h, tmp_path)
            await decir(conv, h, ORDEN)
            ana = MemoryLinkService(
                MemoryLinksRepo(h.db), MemoriesRepo(h.db), ProposalReservationsRepo(h.db), h.crypto,
                DIGEST, owner_id="ana", clock=h.clock)
            assert await ana.clarification_of("s1") is None
            assert not await ana.has_clarification("s1")

    async def test_la_sesion_guarda_solo_marcadores(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            await tres(h)
            conv, _ = conversacion(h, tmp_path)
            await decir(conv, h, ORDEN)
            await decir(conv, h, "la de guitarra")
            snap = await SessionService(SessionStateRepo(h.db)).load("s1")
            assert [t.content for t in snap.turns] == [MARCA_MAX, MARCA, MARCA_MAX, MARCA]

    async def test_registro_sin_ids_ni_contenido(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        async with Arnes(tmp_path) as h:
            ids = await tres(h)
            conv, _ = conversacion(h, tmp_path)
            with caplog.at_level(logging.DEBUG):
                await decir(conv, h, ORDEN)
                await decir(conv, h, "la de piano")
                await decir(conv, h, "la segunda")
                await decir(conv, h, "sí")
            for fuga in ("guitarra", "ingles", "horario", "piano", *ids):
                assert fuga not in caplog.text

    async def test_tras_cancelar_el_si_no_reproduce_otro_guardado(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            await tres(h)
            conv, _ = conversacion(h, tmp_path)
            await decir(conv, h, "Recuerda que me gusta el café de olla")
            r = await decir(conv, h, "sí")
            assert r.memory_evidence[0].action_kind is MemoryActionKind.MEMORY_SAVED
            await decir(conv, h, ORDEN)
            await decir(conv, h, "cancela")
            r2 = await decir(conv, h, "sí")
            assert r2.memory_evidence == () and "ya lo recuerdo" not in r2.text


class TestLimiteHeredado:
    async def test_un_fallo_al_mirar_lo_pendiente_deja_pasar_el_mensaje(self, tmp_path: Path) -> None:
        """Límite HEREDADO de 2a-mem (fail-open), no corregido en esta fase:
        si mirar lo pendiente falla, el turno sigue a la conversación normal y
        el mensaje puede llegar al proveedor. No se toca la aclaración."""
        async with Arnes(tmp_path) as h:
            await tres(h)
            conv, provider = conversacion(h, tmp_path)
            await decir(conv, h, ORDEN)
            antes = await aclaracion(h)

            async def falla(sesion: str) -> bool:
                raise RuntimeError("base bloqueada")

            h.enlaces.has_clarification = falla  # type: ignore[method-assign]
            r = await decir(conv, h, "la segunda")
            assert r.llm_called and provider.call_count == 1
            assert await aclaracion(h) == antes


# ---------------------------------------------------------------------------
# Controles: pasan también en el padre
# ---------------------------------------------------------------------------


class TestControles:
    async def test_una_afirmacion_ambigua_sigue_sin_estado(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            await tres(h)
            conv, provider = conversacion(h, tmp_path)
            r = await decir(conv, h, "Lo de mis clases tiene que ver con mi horario de trabajo")
            assert r.llm_called and provider.call_count == 1
            assert await estado(h) == (0, 0, 0, 0)

    async def test_mas_de_cinco_sigue_sin_estado(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            for i in range(6):
                await h.recuerdo(f"jazz numero {i} en la radio")
            await h.recuerdo(HORARIO)
            conv, _ = conversacion(h, tmp_path)
            r = await decir(conv, h, "Relaciona lo del jazz con mi horario de trabajo")
            assert "Tengo muchos recuerdos que encajan con «jazz»" in r.text
            assert await estado(h) == (0, 0, 0, 0)

    async def test_una_orden_inequivoca_propone_directo(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            await tres(h)
            conv, _ = conversacion(h, tmp_path)
            r = await decir(conv, h, "Relaciona lo de mis clases de guitarra con mi horario de trabajo")
            assert r.text.rstrip().endswith(PREGUNTA) and await estado(h) == (0, 1, 1, 1)

    async def test_la_segunda_sin_nada_pendiente_es_conversacion(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            await tres(h)
            conv, provider = conversacion(h, tmp_path)
            r = await decir(conv, h, "la segunda")
            assert r.llm_called and provider.call_count == 1


# ---------------------------------------------------------------------------
# Correctivo de integración (revisión adversarial): dos hallazgos confirmados
# ---------------------------------------------------------------------------


class TestCarrerasEnLaConversacion:
    """Dos mensajes CRUZADOS de la misma sesión, con `asyncio.gather` sobre el
    mismo servicio: las esperas se intercalan de verdad y los dos turnos leen
    la aclaración antes de que ninguno escriba. El que pierde no puede enseñar
    la lista que leyó al empezar como si siguiera siendo la pendiente."""

    async def test_elegir_mientras_llega_otra_respuesta(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            await tres(h)
            await h.recuerdo(GIMNASIO)
            conv, provider = conversacion(h, tmp_path)
            await decir(conv, h, "Relaciona lo de mis clases con lo de mi horario")
            r1, r2 = await asyncio.gather(decir(conv, h, "1"), decir(conv, h, "eh"))
            textos = [r1.text, r2.text]
            assert sum("Ahora el segundo recuerdo" in t for t in textos) == 1
            # El lado 1 ya está elegido: nadie vuelve a ofrecerlo.
            assert all(_CLAR_SIDE[0] not in t for t in textos)
            assert all(f"«{INGLES}»" not in t for t in textos)
            assert (await aclaracion(h))[0] == 1  # avanzó una sola vez
            assert await estado(h) == (0, 0, 1, 0) and provider.call_count == 0
            assert (r1.memory_evidence, r2.memory_evidence) == ((), ())

    async def test_cancelar_mientras_llega_otra_respuesta(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            await tres(h)
            conv, provider = conversacion(h, tmp_path)
            await decir(conv, h, ORDEN)
            r1, r2 = await asyncio.gather(decir(conv, h, "cancela"), decir(conv, h, "eh"))
            textos = [r1.text, r2.text]
            assert sum(t == _CLAR_CANCELLED for t in textos) == 1
            assert sum(t == _CLAR_GONE for t in textos) == 1
            assert all(f"«{GUITARRA}»" not in t for t in textos)
            assert await aclaracion(h) is None
            assert await estado(h) == (0, 0, 0, 0) and provider.call_count == 0


class TestListaCambiadaAlCompletar:
    """Completar los dos lados NO persiste nada, pero tampoco puede aceptarse
    sobre una lista distinta de la mostrada: las dos salidas que terminan sin
    consumir (mismo recuerdo, ya relacionados) contestaban sobre una lista en
    la que un candidato NO elegido había cambiado."""

    async def test_mismo_recuerdo_con_un_candidato_cambiado(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            _, ingles, _ = await tres(h)
            conv, _ = conversacion(h, tmp_path)
            r = await decir(conv, h, "Relaciona lo de mis clases con lo de guitarra")
            assert f"1. «{GUITARRA}»" in r.text and f"2. «{INGLES}»" in r.text
            await h.corregir(ingles, "clases de ingles los viernes")
            r2 = await decir(conv, h, "1")  # elegido = guitarra, el cambiado es el OTRO
            assert r2.text == _CLAR_CHANGED and "viernes" not in r2.text
            assert (await estado(h))[:3] == (0, 0, 0) and await aclaracion(h) is None

    async def test_ya_relacionados_con_un_candidato_cambiado(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            _, ingles, _ = await tres(h)
            con_limite(h, 5)
            conv, _ = conversacion(h, tmp_path)
            await decir(conv, h, "Relaciona lo de guitarra con mi horario de trabajo")
            await decir(conv, h, "sí")
            assert (await estado(h))[0] == 1
            r = await decir(conv, h, ORDEN)
            assert f"2. «{INGLES}»" in r.text
            await h.corregir(ingles, "clases de ingles los viernes")
            r2 = await decir(conv, h, "1")  # guitarra + horario: ya relacionados
            assert r2.text == _CLAR_CHANGED and "viernes" not in r2.text
            assert (await estado(h))[0] == 1 and await aclaracion(h) is None


class TestFronteraDeSignosEnLaEleccion:
    """Correctivo unificado: una elección entre comillas o con interrogación no
    elige. Las comillas de esquina no son `Pi`/`Pf` y NFKC no las convierte en
    comillas ASCII, así que `｢la segunda｣` elegía y proponía."""

    @pytest.mark.parametrize("respuesta", [
        "｢la segunda｣", "「la segunda」", "『la segunda』", "「guitarra」",
        "｢la segunda", "la segunda」", "｢2｣", "la segunda？",
    ])
    async def test_una_eleccion_citada_no_elige_ni_propone(
        self, respuesta: str, tmp_path: Path
    ) -> None:
        async with Arnes(tmp_path) as h:
            await tres(h)
            conv, provider = conversacion(h, tmp_path)
            await decir(conv, h, ORDEN)
            antes = await aclaracion(h)
            h.clock.m += timedelta(minutes=2)
            r = await decir(conv, h, respuesta)
            assert r.text.startswith(_CLAR_AMBIGUOUS)
            assert f"1. «{GUITARRA}»" in r.text and f"2. «{INGLES}»" in r.text
            # Ni selección, ni versión, ni vencimiento, ni propuesta, ni evento.
            assert await aclaracion(h) == antes
            assert await estado(h) == (0, 0, 1, 0)
            assert r.memory_evidence == () and provider.call_count == 0
            assert await contar(h, "SELECT COUNT(*) FROM memory_links") == 0
            # Una elección limpia después sigue funcionando.
            r2 = await decir(conv, h, "la segunda")
            assert f"• «{INGLES}»" in r2.text and f"• «{HORARIO}»" in r2.text
            assert r2.memory_evidence == ()
            r3 = await decir(conv, h, "sí")
            assert [e.action_kind for e in r3.memory_evidence] == [MemoryActionKind.LINK_SAVED]
            assert provider.call_count == 0

    @pytest.mark.parametrize("respuesta", ["｢cancela｣", "「no」", "´cancela´"])
    async def test_una_cancelacion_citada_tampoco_cancela(
        self, respuesta: str, tmp_path: Path
    ) -> None:
        async with Arnes(tmp_path) as h:
            await tres(h)
            conv, provider = conversacion(h, tmp_path)
            await decir(conv, h, ORDEN)
            antes = await aclaracion(h)
            r = await decir(conv, h, respuesta)
            assert r.text.startswith(_CLAR_AMBIGUOUS)
            assert await aclaracion(h) == antes and await estado(h) == (0, 0, 1, 0)
            assert provider.call_count == 0
            # Y una cancelación limpia después sí libera.
            r2 = await decir(conv, h, "cancela")
            assert r2.text == _CLAR_CANCELLED and await estado(h) == (0, 0, 0, 0)
