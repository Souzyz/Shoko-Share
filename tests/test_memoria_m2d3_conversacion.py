"""M2-D3 d/e · recordar una confirmación de enlace, de extremo a extremo.

Servicios reales, SQLite desechable, datos ficticios y `FakeProvider`.
Funcionalidad NUEVA: en el padre, repetir «sí» tras confirmar un enlace va al
modelo y en una carrera el turno perdedor recibe «No hay ninguna propuesta
pendiente» —literalmente cierto, pero poco informativo—.

Tres cosas distintas y probadas por separado: la operación confirmada (el
registro), la repetición de su respuesta (la MISMA evidencia, por el canal
histórico) y el estado ACTUAL del enlace, releído en cada recuerdo.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from pathlib import Path

import pytest

from test_memoria_m2c_aceptacion import Arnes
from test_memoria_m2d_conversacion import (
    ESTUDIAR,
    HORARIO,
    ORDEN,
    conversacion,
    decir,
    dos_recuerdos,
    estado,
)

from asuna.core.memory.models import MemoryActionKind

CAFE = "Recuerda que me gusta el café de olla"


async def ledger(h: Arnes, sesion: str = "s1") -> tuple | None:
    fila = await h.db.fetch_one(
        "SELECT action_kind, action_id, link_operation, link_version, occurred_at,"
        " expires_at FROM memory_confirm_ledger WHERE session_id = ?", (sesion,))
    return None if fila is None else tuple(fila)


async def confirmar_enlace(h: Arnes, tmp_path: Path):  # noqa: ANN201
    conv, provider = conversacion(h, tmp_path)
    await decir(conv, h, ORDEN)
    r = await decir(conv, h, "sí")
    assert [e.action_kind for e in r.memory_evidence] == [MemoryActionKind.LINK_SAVED]
    return conv, provider, r.memory_evidence[0]


class TestRecordarUnaConfirmacionDeEnlace:
    async def test_repetir_si_recuerda_sin_ejecutar(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            await dos_recuerdos(h)
            conv, provider, evidencia = await confirmar_enlace(h, tmp_path)
            registro = await ledger(h)
            assert registro[:4] == ("link_saved", evidencia.action_id, "created", 1)
            antes = await estado(h)

            h.clock.m += timedelta(minutes=2)
            r = await decir(conv, h, "sí")

            assert r.text == "Sí, ya los relacioné hace un momento; la relación sigue ahí."
            assert r.memory_evidence == ()
            assert r.historical_memory_evidence == (evidencia,)
            assert r.llm_called is False and provider.call_count == 0
            # Ni segunda activación, ni evento, ni renovación de la ventana.
            assert await estado(h) == antes
            assert await ledger(h) == registro

    async def test_repetirlo_tres_veces_es_igual(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            await dos_recuerdos(h)
            conv, provider, evidencia = await confirmar_enlace(h, tmp_path)
            registro, antes = await ledger(h), await estado(h)
            for _ in range(3):
                h.clock.m += timedelta(seconds=30)
                r = await decir(conv, h, "sí")
                assert r.historical_memory_evidence == (evidencia,)
                assert r.memory_evidence == ()
            assert await estado(h) == antes and await ledger(h) == registro
            assert provider.call_count == 0

    async def test_fuera_de_la_ventana_va_al_flujo_normal(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            await dos_recuerdos(h)
            conv, provider, _ = await confirmar_enlace(h, tmp_path)
            h.clock.m += timedelta(minutes=11)
            r = await decir(conv, h, "sí")
            assert r.llm_called and provider.call_count == 1
            assert r.memory_evidence == () and r.historical_memory_evidence == ()

    async def test_otra_sesion_no_lo_recuerda(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            await dos_recuerdos(h)
            conv, provider, _ = await confirmar_enlace(h, tmp_path)
            r = await decir(conv, h, "sí", sesion="s2")
            assert r.llm_called and r.historical_memory_evidence == ()


class TestEstadoActual:
    async def test_un_extremo_corregido_lo_dice(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, _ = await dos_recuerdos(h)
            conv, _, evidencia = await confirmar_enlace(h, tmp_path)
            await h.corregir(a, "me gusta estudiar por las tardes")
            r = await decir(conv, h, "sí")
            assert "queda desactualizada" in r.text
            assert r.historical_memory_evidence == (evidencia,)
            assert r.memory_evidence == ()

    async def test_tras_desvincular_no_se_recuerda_ni_se_recrea(self, tmp_path: Path) -> None:
        """Política del olvido: al desaparecer el enlace desaparece su
        registro. Sin registro no se reproduce la confirmación anterior ni se
        inventa el hecho perdido."""
        async with Arnes(tmp_path) as h:
            await dos_recuerdos(h)
            conv, provider, evidencia = await confirmar_enlace(h, tmp_path)
            await h.enlaces.unlink(evidencia.action_id)
            assert await ledger(h) is None
            r = await decir(conv, h, "sí")
            assert r.llm_called and provider.call_count == 1
            assert r.historical_memory_evidence == ()
            assert (await estado(h))[0] == 0  # nada recreado

    async def test_tras_olvidar_un_extremo_tampoco(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            _, b = await dos_recuerdos(h)
            conv, provider, _ = await confirmar_enlace(h, tmp_path)
            await h.memorias.forget_by_id(b, session_id="otra")
            assert await ledger(h) is None
            r = await decir(conv, h, "sí")
            assert r.llm_called and r.historical_memory_evidence == ()
            assert (await estado(h))[0] == 0

    async def test_el_olvido_en_curso_conserva_su_respuesta(self, tmp_path: Path) -> None:
        """Distinto del anterior: el resultado ya estaba en curso cuando
        ocurrió el olvido. Esa es la ruta VIVA, con evidencia de ejecución
        real, y no cambia."""
        async with Arnes(tmp_path) as h:
            _, b = await dos_recuerdos(h)
            conv, _ = conversacion(h, tmp_path)
            await decir(conv, h, ORDEN)
            original = h.enlaces._links.get

            async def olvidar_y_leer(owner, link_id):  # noqa: ANN001, ANN202
                if not getattr(olvidar_y_leer, "hecho", False):
                    olvidar_y_leer.hecho = True
                    await h.memorias.forget_by_id(b, session_id="otra")
                return await original(owner, link_id)

            h.enlaces._links.get = olvidar_y_leer
            try:
                r = await decir(conv, h, "sí")
            finally:
                h.enlaces._links.get = original
            assert "se olvidó justo después" in r.text
            assert [e.action_kind for e in r.memory_evidence] == [
                MemoryActionKind.LINK_SAVED]  # ejecución real, no recuerdo


class TestReconfirmacion:
    async def test_recuerda_QUE_operacion_fue(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, _ = await dos_recuerdos(h)
            conv, _, evidencia = await confirmar_enlace(h, tmp_path)
            await h.corregir(a, "me gusta estudiar por las tardes")
            await decir(conv, h, "Relaciona lo de estudiar por las tardes con mi horario de trabajo")
            r2 = await decir(conv, h, "sí")
            assert [e.action_kind for e in r2.memory_evidence] == [
                MemoryActionKind.LINK_SAVED]
            registro = await ledger(h)
            assert registro[:4] == ("link_saved", evidencia.action_id, "reconfirmed", 2)
            r3 = await decir(conv, h, "sí")
            assert "ya había reconfirmado" in r3.text
            assert r3.memory_evidence == () and r3.historical_memory_evidence


class TestPrioridadYTipo:
    async def test_una_propuesta_nueva_gana(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            await dos_recuerdos(h)
            conv, _, _ = await confirmar_enlace(h, tmp_path)
            await decir(conv, h, CAFE)          # propuesta de recuerdo
            assert await ledger(h) is None      # la ventana anterior se cerró
            r = await decir(conv, h, "sí")      # confirma la NUEVA
            assert [e.action_kind for e in r.memory_evidence] == [
                MemoryActionKind.MEMORY_SAVED]
            assert r.historical_memory_evidence == ()

    async def test_una_propuesta_rechazada_no_devuelve_la_ventana(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            await dos_recuerdos(h)
            conv, provider, _ = await confirmar_enlace(h, tmp_path)
            await decir(conv, h, CAFE)
            await decir(conv, h, "no")
            r = await decir(conv, h, "sí")
            assert r.llm_called and r.historical_memory_evidence == ()

    @pytest.mark.parametrize("texto", [
        "¿sí?", "sí, no", "sí mañana", "«sí»", "sí？", "｢sí｣", "no",
    ])
    async def test_lo_que_no_es_un_si_limpio_no_recuerda_un_enlace(
        self, texto: str, tmp_path: Path
    ) -> None:
        """El gate de enlaces es `clasificar_respuesta`, no el helper débil."""
        async with Arnes(tmp_path) as h:
            await dos_recuerdos(h)
            conv, _, _ = await confirmar_enlace(h, tmp_path)
            r = await decir(conv, h, texto)
            assert r.historical_memory_evidence == () and r.memory_evidence == ()

    async def test_el_gate_heredado_de_recuerdos_no_cambia(self, tmp_path: Path) -> None:
        """Control: con un registro de RECUERDO, «¿sí?» sigue recuperando,
        como en M1. La conducta heredada se conserva, no se extiende."""
        async with Arnes(tmp_path) as h:
            conv, _ = conversacion(h, tmp_path)
            await decir(conv, h, CAFE)
            r1 = await decir(conv, h, "sí")
            r2 = await decir(conv, h, "¿sí?")
            assert r2.historical_memory_evidence == (r1.memory_evidence[0],)

    async def test_un_registro_de_enlace_no_lo_atiende_la_ruta_de_recuerdos(
        self, tmp_path: Path
    ) -> None:
        async with Arnes(tmp_path) as h:
            await dos_recuerdos(h)
            conv, _, _ = await confirmar_enlace(h, tmp_path)
            assert await h.memorias.replay_available("s1") is False
            assert await h.memorias.confirm_reference("s1") is None
            assert await h.memorias.recover_confirmation("s1") is None
            r = await decir(conv, h, "sí")
            assert "ya los relacioné" in r.text  # la ruta de ENLACES

    async def test_un_registro_de_recuerdo_no_lo_atiende_la_ruta_de_enlaces(
        self, tmp_path: Path
    ) -> None:
        async with Arnes(tmp_path) as h:
            await dos_recuerdos(h)
            conv, _ = conversacion(h, tmp_path)
            await decir(conv, h, CAFE)
            await decir(conv, h, "sí")
            r = await decir(conv, h, "sí")
            assert r.text == "Listo, ya lo recuerdo."


class TestCarreras:
    async def test_dos_si_a_la_vez_una_sola_operacion(self, tmp_path: Path) -> None:
        """El perdedor deja de recibir la respuesta poco informativa «No hay
        ninguna propuesta pendiente»: recuerda la operación que sí ocurrió."""
        async with Arnes(tmp_path) as h:
            await dos_recuerdos(h)
            conv, provider = conversacion(h, tmp_path)
            await decir(conv, h, ORDEN)
            r1, r2 = await asyncio.gather(decir(conv, h, "sí"), decir(conv, h, "sí"))
            ejecutadas = [r for r in (r1, r2) if r.memory_evidence]
            recordadas = [r for r in (r1, r2) if r.historical_memory_evidence]
            assert len(ejecutadas) == 1 and len(recordadas) == 1
            assert recordadas[0].historical_memory_evidence == ejecutadas[0].memory_evidence
            assert "No hay ninguna propuesta pendiente" not in recordadas[0].text
            assert (await estado(h))[0] == 1 and provider.call_count == 0
